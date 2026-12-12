"""Entrada e saída de áudio pelo PipeWire (via pipewire-pulse: parecord/paplay).

Cada stream é um processo filho: encerrá-lo remove o nó do PipeWire na hora,
o que dá a garantia de "microfone desligado" fora da escuta.
"""

from __future__ import annotations

import asyncio
import contextlib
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

    async def read(self) -> np.ndarray | None:
        """Próximo quadro (float32 -1..1) ou None se o stream fechou."""
        if not self.open or self.proc.stdout is None:
            return None
        try:
            raw = await self.proc.stdout.readexactly(FRAME * 2)
        except (asyncio.IncompleteReadError, ConnectionError):
            return None
        return np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0

    async def stop(self) -> None:
        proc, self.proc = self.proc, None
        await _terminate(proc)


class Player:
    """Toca PCM float32 mono no dispositivo padrão, publicando o volume em tempo real."""

    CHUNK_S = 0.02
    AHEAD_S = 0.12  # quanto o envio fica à frente do som (latência do paplay)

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
        """Toca pedaços (float32, taxa) à medida que chegam, sem buracos entre eles.

        Mantém uma linha do tempo única: se o gerador atrasar (buffer vazio), ela é
        empurrada para a frente em vez de acumular atraso. Cancelável a qualquer momento.
        """
        start: float | None = None
        sent = 0.0
        async for audio, rate in chunks:
            if audio.size == 0:
                continue
            if self.proc is None or self.proc.returncode is not None or self.rate != rate:
                if start is not None:  # troca de taxa no meio: espera o que já foi enviado
                    rest = sent - (time.monotonic() - start)
                    if rest > 0:
                        await asyncio.sleep(rest)
                await self._ensure(rate)
                start, sent = None, 0.0
            assert self.proc is not None and self.proc.stdin is not None
            step = max(1, int(rate * self.CHUNK_S))
            for i in range(0, audio.size, step):
                chunk = np.ascontiguousarray(audio[i : i + step], dtype=np.float32)
                now = time.monotonic()
                if start is None:
                    start = now
                    if on_start:
                        on_start()
                elif sent < now - start:  # faltou áudio: o som parou, recomeça a contagem daqui
                    start = now - sent
                self.proc.stdin.write(chunk.tobytes())
                await self.proc.stdin.drain()
                sent += chunk.size / rate
                ahead = sent - (time.monotonic() - start)
                if ahead > self.AHEAD_S:
                    await asyncio.sleep(ahead - self.AHEAD_S)
                self.on_level(*analyze(chunk, rate))
        if start is not None:
            rest = sent - (time.monotonic() - start)
            if rest > 0:
                await asyncio.sleep(rest)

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
