"""Entrada e saída de áudio pelo PipeWire (via pipewire-pulse: parecord/paplay).

Cada stream é um processo filho: encerrá-lo remove o nó do PipeWire na hora,
o que dá a garantia de "microfone desligado" fora da escuta.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import os
import time
from typing import Awaitable, Callable

import numpy as np

MIC_RATE = 16000
FRAME = 512  # 32 ms a 16 kHz (tamanho de janela do silero-vad)
BINS = 16
_LOW_HZ, _HIGH_HZ = 80.0, 7500.0
_C_ENV = {**os.environ, 'LC_ALL': 'C'}
_ZERO_FRAME = b'\x00' * (FRAME * 2)


def _source_desc(src: dict) -> str:
    return str(src.get('description') or src.get('name') or 'padrão')


def _port_unavailable(src: dict) -> bool:
    active = src.get('active_port')
    if not active:
        return False
    for port in src.get('ports') or ():
        if port.get('name') == active:
            return str(port.get('availability', '')).lower() == 'not available'
    return False


async def list_real_sources() -> list[dict]:
    """Fontes reais de captura no PipeWire (exclui monitores de saída)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            'pactl', '--format=json', 'list', 'sources',
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=_C_ENV,
        )
        raw, _ = await asyncio.wait_for(proc.communicate(), timeout=2.0)
        sources = json.loads(raw or b'[]')
    except (OSError, ValueError, asyncio.TimeoutError):
        return []
    out = []
    for src in sources:
        name = str(src.get('name') or '')
        props = src.get('properties') or {}
        if src.get('monitor_source') or name.endswith('.monitor') or props.get('device.class') == 'monitor':
            continue
        out.append(src)
    return out


async def resolve_source(configured: str = '') -> tuple[bool, str, str]:
    """Resolve a fonte ativa (ok, nome_pipewire, descrição legível)."""
    sources = await list_real_sources()
    by_name = {str(s.get('name') or ''): s for s in sources if s.get('name')}
    if configured:
        src = by_name.get(configured)
        return (True, configured, _source_desc(src)) if src is not None else (False, configured, configured)

    default_name = ''
    try:
        proc = await asyncio.create_subprocess_exec(
            'pactl', 'get-default-source',
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=_C_ENV,
        )
        raw, _ = await asyncio.wait_for(proc.communicate(), timeout=2.0)
        default_name = raw.decode(errors='ignore').strip()
    except (OSError, asyncio.TimeoutError):
        pass

    available = [s for s in sources if not _port_unavailable(s)]
    if default_name in by_name:
        cur = by_name[default_name]
        if len(sources) > 1 and _port_unavailable(cur) and available:
            pick = available[0]
            return True, str(pick['name']), _source_desc(pick)
        return True, default_name, _source_desc(cur)

    if available:
        pick = available[0]
        return True, str(pick['name']), _source_desc(pick)
    if sources:
        pick = sources[0]
        return True, str(pick['name']), _source_desc(pick)
    return False, '', 'nenhum microfone'


def analyze(samples: np.ndarray, rate: int) -> tuple[float, list[float]]:
    """Volume (0..1) e espectro em BINS faixas logarítmicas (0..1) de um trecho float32."""
    if samples.size == 0:
        return 0.0, [0.0] * BINS
    rms = float(np.sqrt(np.mean(samples * samples)))
    level = min(1.0, (rms * 6.0) ** 0.8)
    window = samples * np.hanning(samples.size)
    mag = np.abs(np.fft.rfft(window)) / max(1, samples.size) * 4.0
    freqs = np.fft.rfftfreq(samples.size, 1.0 / rate)
    edges = _LOW_HZ * (_HIGH_HZ / _LOW_HZ) ** (np.arange(BINS + 1) / BINS)
    bins = []
    for lo, hi in zip(edges[:-1], edges[1:]):
        sel = mag[(freqs >= lo) & (freqs < hi)]
        peak = float(sel.max()) if sel.size else 0.0
        bins.append(round(min(1.0, (peak * 8.0) ** 0.7), 3))
    return round(level, 3), bins


class MicStream:
    """Microfone do PipeWire, mono 16 kHz, em quadros de FRAME amostras."""

    STALL_S = 2.0  # o microfone entrega um quadro a cada 32 ms: 2 s sem nada = travado
    DEAD_ZERO_S = 3.0  # 3 s seguidos de zeros absolutos = fonte possivelmente morta/desligada
    DEAD_ZERO_FRAMES = int(DEAD_ZERO_S / (FRAME / MIC_RATE))

    def __init__(self, source: str = '') -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.source = source
        self.active_source = ''
        self.stalled = False  # a última leitura parou por falta de áudio (não por fechar)
        self.reopening = False  # pedido explícito de troca/reconexão imediata
        self.last_error = ''
        self._zero_frames = 0

    @property
    def open(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def check_available(self) -> tuple[bool, str, str]:
        """Verifica se há microfone real utilizável no PipeWire."""
        return await resolve_source(self.source)

    async def describe(self) -> str:
        """Nome legível da fonte em uso (ou da padrão do PipeWire)."""
        if self.open and self.active_source:
            for src in await list_real_sources():
                if src.get('name') == self.active_source:
                    return _source_desc(src)
        _, _, desc = await self.check_available()
        return desc or self.source or 'padrão'

    async def start(self) -> None:
        if self.open:
            return
        self.stalled = False
        self._zero_frames = 0
        self.last_error = ''
        ok, target, _ = await self.check_available()
        self.active_source = target if ok else self.source
        device = [f'--device={self.active_source}'] if self.active_source else []
        self.proc = await asyncio.create_subprocess_exec(
            'parecord',
            *device,
            '--raw',
            '--format=s16le',
            f'--rate={MIC_RATE}',
            '--channels=1',
            '--latency-msec=30',
            '--client-name=Minerva',
            '--stream-name=Minerva Voz (microfone)',
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    async def _capture_stderr(self) -> None:
        if self.proc is None or self.proc.stderr is None:
            return
        with contextlib.suppress(Exception):
            raw = await asyncio.wait_for(self.proc.stderr.read(512), timeout=0.1)
            msg = raw.decode(errors='ignore').strip()
            if msg:
                self.last_error = msg

    async def read(self) -> np.ndarray | None:
        """Próximo quadro (float32 -1..1) ou None se o stream fechou, travou ou precisa trocar.

        Depois de suspender e voltar, ou de trocar de fone, o parecord pode seguir vivo sem
        entregar nada (ou preso em zeros digitais): sem este limite a escuta ficaria surda."""
        if not self.open or self.proc.stdout is None:
            return None
        try:
            raw = await asyncio.wait_for(self.proc.stdout.readexactly(FRAME * 2), self.STALL_S)
        except asyncio.TimeoutError:
            self.stalled = True
            return None
        except (asyncio.IncompleteReadError, ConnectionError):
            await self._capture_stderr()
            return None

        if raw == _ZERO_FRAME:
            self._zero_frames += 1
            if self._zero_frames >= self.DEAD_ZERO_FRAMES:
                self._zero_frames = 0
                sources = await list_real_sources()
                muted = any(s.get('name') == self.active_source and s.get('mute') for s in sources)
                ok, cur_src, _ = await self.check_available()
                if not muted and (not ok or (cur_src and cur_src != self.active_source)
                                  or time.monotonic() - getattr(self, '_zero_retry', -90) >= 60):
                    self._zero_retry = time.monotonic()
                    self.reopening = True
                    return None
        else:
            self._zero_frames = 0
        return np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0

    async def trigger_reopen(self) -> None:
        """Força a leitura atual a desbloquear e reabrir na fonte certa."""
        self.reopening = True
        await self.stop()

    async def stop(self) -> None:
        proc, self.proc = self.proc, None
        await _terminate(proc)


class AudioWatcher:
    """Observa eventos de entrada/saída de fontes no PipeWire (`pactl subscribe`)."""

    def __init__(self, on_change: Callable[[], Awaitable[None]], debounce_s: float = 0.15) -> None:
        self.on_change = on_change
        self.debounce_s = debounce_s
        self.proc: asyncio.subprocess.Process | None = None
        self._stopping = False
        self._debounce: asyncio.TimerHandle | None = None
        self._task: asyncio.Task | None = None

    def _schedule(self) -> None:
        if self._stopping:
            return
        if self._debounce is not None:
            self._debounce.cancel()
        loop = asyncio.get_running_loop()
        self._debounce = loop.call_later(self.debounce_s, self._dispatch)

    def _dispatch(self) -> None:
        self._debounce = None
        if not self._stopping:
            self._task = asyncio.ensure_future(self.on_change())

    async def run(self) -> None:
        while not self._stopping:
            try:
                self.proc = await asyncio.create_subprocess_exec(
                    'pactl', 'subscribe',
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=_C_ENV,
                )
                assert self.proc.stdout is not None
                while not self._stopping:
                    raw = await self.proc.stdout.readline()
                    if not raw:
                        break
                    line = raw.decode(errors='ignore')
                    if ' on source ' in line or ('change' in line and ' on server ' in line):
                        self._schedule()
            except asyncio.CancelledError:
                raise
            except OSError:
                pass
            finally:
                proc, self.proc = self.proc, None
                await _terminate(proc)
            if not self._stopping:
                await asyncio.sleep(1.0)

    async def stop(self) -> None:
        self._stopping = True
        if self._debounce is not None:
            self._debounce.cancel()
            self._debounce = None
        if self._task is not None and not self._task.done():
            self._task.cancel()
        proc, self.proc = self.proc, None
        await _terminate(proc)


class Player:
    """Toca PCM float32 mono no dispositivo padrão, publicando o volume em tempo real."""

    CHUNK_S = 0.02
    AHEAD_S = 0.2  # quanto o envio fica à frente do som: aguenta o programa travar um pouco
    PREBUFFER_S = 0.3  # reserva antes de começar a falar
    MAX_BUFFER_S = 1.2  # reserva máxima depois de a rede atrasar
    FADE_S = 0.01  # fade-out/in nas pausas forçadas (sem estalo)

    def __init__(self, on_level: Callable[[float, list[float]], None]) -> None:
        self.on_level = on_level
        self.proc: asyncio.subprocess.Process | None = None
        self.rate = 0

    async def _ensure(self, rate: int) -> None:
        if self.proc is not None and self.proc.returncode is None and self.rate == rate:
            return
        await self.stop()
        self.rate = rate
        self.proc = await asyncio.create_subprocess_exec(
            'paplay',
            '--raw',
            '--format=float32le',
            f'--rate={rate}',
            '--channels=1',
            '--latency-msec=60',
            '--client-name=Minerva',
            '--stream-name=Minerva Voz (fala)',
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

    async def play(self, audio: np.ndarray, rate: int) -> None:
        """Toca um trecho inteiro; cancelável (interrupção corta o som na hora)."""

        async def one():
            yield audio, rate

        await self.play_stream(one())

    async def play_stream(self, chunks, on_start: Callable[[], None] | None = None) -> None:
        """Toca pedaços (float32, taxa) à medida que chegam, com um buffer contra a variação da rede.

        O Gemini manda o áudio quase no ritmo do tempo real e às vezes para por meio segundo. Tocar
        cada pedaço assim que chega faz a voz picotar (buraco no PipeWire = estalo). Aqui:
        - começa a tocar com uma reserva pequena (PREBUFFER_S), para a primeira fala sair rápido;
        - se a reserva acabar mesmo assim, termina com um fade-out curto (pausa limpa, sem estalo),
          dobra a reserva (até MAX_BUFFER_S) e volta com fade-in quando ela se refizer;
        - o envio fica AHEAD_S à frente do som; o volume do orbe sai sincronizado com o som.
        Cancelável a qualquer momento (interrupção corta na hora).
        """
        loop = asyncio.get_running_loop()
        queue: collections.deque[tuple[np.ndarray, int]] = collections.deque()
        st = {'done': False, 'secs': 0.0}
        arrived = asyncio.Event()

        async def pump():
            try:
                async for audio, rate in chunks:
                    if audio.size:
                        queue.append((np.asarray(audio, dtype=np.float32), rate))
                        st['secs'] += audio.size / rate
                        arrived.set()
            finally:
                st['done'] = True
                arrived.set()

        async def wait_arrival(timeout: float) -> None:
            """Espera o próximo pedaço (cede a vez ao leitor do Gemini; nunca gira em falso)."""
            if st['done']:
                return
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(arrived.wait(), timeout)
            arrived.clear()

        feeder = asyncio.create_task(pump())
        self.gaps, self.gap_s, self.lag_max = 0, 0.0, 0.0  # diagnóstico da última fala
        dbg = os.environ.get('MINERVA_AUDIO_DEBUG')
        rec: list[np.ndarray] | None = [] if dbg else None
        target = self.PREBUFFER_S
        start: float | None = None  # relógio do som: start + sent = quando o último byte enviado toca
        sent = 0.0
        tail: np.ndarray | None = None  # últimos ms guardados para um fade-out limpo se faltar áudio
        fade_in = False
        stalled_at: float | None = None
        rate = 0
        try:
            while True:
                if start is None or stalled_at is not None:
                    # junta a reserva antes de (re)começar; espera no máximo 1,5 s
                    t0 = time.monotonic()
                    while not st['done'] and st['secs'] < target and time.monotonic() - t0 < 1.5:
                        await wait_arrival(0.1)
                    if not queue:
                        break
                    if stalled_at is not None:
                        self.gap_s += time.monotonic() - stalled_at
                        stalled_at, fade_in = None, True
                        start = time.monotonic() - sent  # recomeça a linha do tempo daqui
                if not queue:
                    if st['done']:
                        break
                    lead = sent - (time.monotonic() - start) if start is not None else 0.0
                    if lead > self.FADE_S * 2:
                        await wait_arrival(lead - self.FADE_S * 2)
                        continue
                    # vai faltar áudio: fecha a frase com fade-out em vez de cortar no meio da onda
                    if tail is not None:
                        await self._write(tail * np.linspace(1.0, 0.0, tail.size, dtype=np.float32), rate)
                        sent += tail.size / rate
                        tail = None
                    self.gaps += 1
                    stalled_at = time.monotonic()
                    target = min(self.MAX_BUFFER_S, max(target * 2, 0.5))
                    continue
                audio, r = queue.popleft()
                st['secs'] -= audio.size / r
                if rec is not None:
                    rec.append(audio)
                if self.proc is None or self.proc.returncode is not None or self.rate != r:
                    if start is not None:  # troca de taxa: espera tocar o que já foi enviado
                        rest = sent - (time.monotonic() - start)
                        if rest > 0:
                            await asyncio.sleep(rest)
                    await self._ensure(r)
                    start, sent, tail = None, 0.0, None
                rate = r
                if tail is not None:
                    audio = np.concatenate([tail, audio])
                    tail = None
                if fade_in:
                    n = min(audio.size, int(rate * self.FADE_S))
                    audio = audio.copy()
                    audio[:n] *= np.linspace(0.0, 1.0, n, dtype=np.float32)
                    fade_in = False
                keep = int(rate * self.FADE_S)
                if not queue and not st['done'] and audio.size > keep * 2:
                    audio, tail = audio[:-keep], audio[-keep:].copy()
                step = max(1, int(rate * self.CHUNK_S))
                for i in range(0, audio.size, step):
                    chunk = np.ascontiguousarray(audio[i : i + step], dtype=np.float32)
                    now = time.monotonic()
                    if start is None:
                        start = now
                        if on_start:
                            on_start()
                    elif sent < now - start - 0.005:  # o laço atrasou e o som esvaziou
                        self.gaps += 1
                        self.gap_s += (now - start) - sent
                        start = now - sent
                    await self._write(chunk, rate)
                    sent += chunk.size / rate
                    ahead = sent - (time.monotonic() - start)
                    level = analyze(chunk, rate)
                    loop.call_later(max(0.0, ahead - chunk.size / rate), self.on_level, *level)
                    if ahead > self.AHEAD_S:
                        want = ahead - self.AHEAD_S
                        t_sleep = time.monotonic()
                        await asyncio.sleep(want)
                        self.lag_max = max(self.lag_max, time.monotonic() - t_sleep - want)
            if tail is not None and rate:
                await self._write(tail, rate)
                sent += tail.size / rate
            if start is not None:
                rest = sent - (time.monotonic() - start)
                if rest > 0:
                    await asyncio.sleep(rest)
        finally:
            await cancel_task(feeder, timeout=0.5)
        if rec:
            import wave

            pcm = (np.clip(np.concatenate(rec), -1, 1) * 32767).astype('<i2')
            with wave.open(f'{dbg}/fala-{int(time.time())}.wav', 'wb') as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(self.rate or 24000)
                w.writeframes(pcm.tobytes())

    async def _write(self, chunk: np.ndarray, rate: int) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        self.proc.stdin.write(np.ascontiguousarray(chunk, dtype=np.float32).tobytes())
        await self.proc.stdin.drain()

    async def stop(self) -> None:
        proc, self.proc = self.proc, None
        await _terminate(proc)


class RemoteMicStream:
    """Microfone remoto (Minerva Remote / PWA Android): recebe PCM16 LE 16 kHz mono via WebSocket."""

    def __init__(self, max_frames: int = 200) -> None:
        self.open = False
        self.reopening = False
        self.stalled = False
        self.last_error = ''
        self.active_source = 'remote'
        self._buf = bytearray()
        self._q: asyncio.Queue[np.ndarray | None] = asyncio.Queue(maxsize=max_frames)

    async def check_available(self) -> tuple[bool, str, str]:
        return True, 'remote', 'Microfone remoto (Mobile)'

    async def describe(self) -> str:
        return 'Microfone remoto (Mobile)'

    async def start(self) -> None:
        self.open = True
        self.reopening = False
        self.stalled = False
        self._buf.clear()
        while not self._q.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._q.get_nowait()

    def push_pcm16(self, raw: bytes) -> None:
        """Enfileira PCM16 LE 16 kHz mono fatiado em quadros exatos de `FRAME` amostras (32 ms)."""
        if not self.open or not raw:
            return
        self._buf.extend(raw)
        frame_bytes = FRAME * 2
        while len(self._buf) >= frame_bytes:
            chunk = bytes(self._buf[:frame_bytes])
            del self._buf[:frame_bytes]
            frame = np.frombuffer(chunk, dtype='<i2').astype(np.float32) / 32768.0
            if self._q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    self._q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                self._q.put_nowait(frame)

    async def read(self) -> np.ndarray | None:
        if not self.open:
            return None
        return await self._q.get()

    async def trigger_reopen(self) -> None:
        self.reopening = True
        with contextlib.suppress(asyncio.QueueFull):
            self._q.put_nowait(None)

    async def stop(self) -> None:
        self.open = False
        self._buf.clear()
        with contextlib.suppress(asyncio.QueueFull):
            self._q.put_nowait(None)


class RemotePlayer:
    """Saída de voz remota (Minerva Remote): envia PCM16 LE 24 kHz mono para o celular sem tocar no PC."""

    def __init__(
        self,
        on_chunk: Callable[[bytes, int], None],
        on_level: Callable[[float, list[float]], None] | None = None,
    ) -> None:
        self._on_chunk = on_chunk
        self._on_level = on_level
        self._stop = False
        self.gaps = 0
        self.gap_s = 0.0
        self.lag_max = 0.0

    async def play_stream(self, chunks, on_start=None) -> None:
        self._stop = False
        started = False
        try:
            async for samples, rate in chunks:
                if self._stop:
                    break
                if samples is None or len(samples) == 0:
                    continue
                if not started:
                    started = True
                    if on_start:
                        on_start()
                arr = np.asarray(samples, dtype=np.float32)
                pcm = (np.clip(arr, -1.0, 1.0) * 32767.0).astype('<i2').tobytes()
                self._on_chunk(pcm, int(rate))
                if self._on_level is not None:
                    lvl, bins = analyze(arr[: min(arr.size, 2048)], int(rate))
                    self._on_level(lvl, bins)
        finally:
            if self._on_level is not None:
                self._on_level(0.0, [])

    async def play(self, samples: np.ndarray, rate: int) -> None:
        async def _one():
            yield samples, rate

        await self.play_stream(_one())

    async def stop(self) -> None:
        self._stop = True
        if self._on_level is not None:
            self._on_level(0.0, [])


async def cancel_task(task: asyncio.Task | None, timeout: float = 1.5) -> None:
    """Cancela `task` e espera encerrar sem nunca engolir o CancelledError da tarefa atual."""
    if task is None or task.done() or task is asyncio.current_task():
        return
    task.cancel()
    me = asyncio.current_task()
    try:
        await asyncio.wait_for(task, timeout=timeout)
    except asyncio.CancelledError:
        if me is not None and me.cancelling() > 0:
            raise
    except (asyncio.TimeoutError, Exception):
        pass


async def _terminate(proc: asyncio.subprocess.Process | None) -> None:
    if proc is None or proc.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=1.5)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
