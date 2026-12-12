"""Entrada e saída de áudio pelo PipeWire (via pipewire-pulse: parecord/paplay).

Cada stream é um processo filho: encerrá-lo remove o nó do PipeWire na hora,
o que dá a garantia de "microfone desligado" fora da escuta.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import os
import time
from typing import Callable

import numpy as np

MIC_RATE = 16000
FRAME = 512  # 32 ms a 16 kHz (tamanho de janela do silero-vad)
BINS = 16
_LOW_HZ, _HIGH_HZ = 80.0, 7500.0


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
    """Microfone padrão do PipeWire, mono 16 kHz, em quadros de FRAME amostras."""

    def __init__(self, source: str = '') -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.source = source
        self.stalled = False  # a última leitura parou por falta de áudio (não por fechar)

    @property
    def open(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def describe(self) -> str:
        """Nome legível da fonte que será usada (a configurada ou a padrão do PipeWire)."""
        name = self.source
        try:
            if not name:
                proc = await asyncio.create_subprocess_exec(
                    'pactl', 'get-default-source', stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
                )
                name = (await proc.communicate())[0].decode().strip()
            proc = await asyncio.create_subprocess_exec(
                'pactl', '--format=json', 'list', 'sources', stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
            )
            import json

            for src in json.loads((await proc.communicate())[0] or b'[]'):
                if src.get('name') == name:
                    return src.get('description') or name
        except (OSError, ValueError):
            pass
        return name or 'padrão'

    async def start(self) -> None:
        if self.open:
            return
        device = [f'--device={self.source}'] if self.source else []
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
            stderr=asyncio.subprocess.DEVNULL,
        )

    STALL_S = 4.0  # o microfone entrega um quadro a cada 32 ms: 4 s sem nada = travado

    async def read(self) -> np.ndarray | None:
        """Próximo quadro (float32 -1..1) ou None se o stream fechou ou travou.

        Depois de suspender e voltar, ou de trocar de fone, o parecord pode seguir vivo sem
        entregar nada: sem este limite a escuta ficaria esperando para sempre (ativa, mas surda)."""
        if not self.open or self.proc.stdout is None:
            return None
        try:
            raw = await asyncio.wait_for(self.proc.stdout.readexactly(FRAME * 2), self.STALL_S)
        except asyncio.TimeoutError:
            self.stalled = True
            return None
        except (asyncio.IncompleteReadError, ConnectionError):
            return None
        return np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0

    async def stop(self) -> None:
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
            feeder.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await feeder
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
