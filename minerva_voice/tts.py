"""Texto → fala: Kokoro local (pf_dora, pt-BR) ou um endpoint HTTP compatível com /v1/audio/speech."""

from __future__ import annotations

import asyncio
import io
import os
import threading
import wave

import numpy as np

from minerva_voice.config import Settings

KOKORO_RATE = 24000
_KOKORO_REPO = 'hexgrad/Kokoro-82M'


class Speaker:
    def __init__(self, settings: Settings, log) -> None:
        self.s = settings
        self.log = log
        self._pipeline = None
        self._lock = threading.Lock()

    @property
    def backend(self) -> str:
        return self.s.tts

    def warm(self) -> None:
        """Carrega o Kokoro (alguns segundos, ~1 GB) enquanto o Mestre ainda fala."""
        if self.s.tts != 'kokoro':
            return
        with self._lock:
            if self._pipeline is None:
                os.environ.setdefault('HF_HUB_OFFLINE', '1')  # modelo já está no cache local
                from kokoro import KPipeline

                lang = self.s.kokoro_voice[:1] or 'p'
                self._pipeline = KPipeline(lang_code=lang, repo_id=_KOKORO_REPO)

    async def synthesize(self, text: str) -> tuple[np.ndarray, int]:
        if self.s.tts == 'none' or not text:
            return np.zeros(0, dtype=np.float32), KOKORO_RATE
        if self.s.tts == 'http':
            return await self._http(text)
        return await asyncio.to_thread(self._kokoro, text)

    def _kokoro(self, text: str) -> tuple[np.ndarray, int]:
        self.warm()
        parts = []
        with self._lock:
            for result in self._pipeline(text, voice=self.s.kokoro_voice, speed=self.s.kokoro_speed):
                audio = result.audio if hasattr(result, 'audio') else result[2]
                if audio is not None:
                    parts.append(np.asarray(audio, dtype=np.float32).reshape(-1))
        audio = np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)
        return audio, KOKORO_RATE

    async def _http(self, text: str) -> tuple[np.ndarray, int]:
        import httpx

        headers = {'Authorization': f'Bearer {self.s.tts_http_key}'} if self.s.tts_http_key else {}
        body = {'input': text, 'response_format': 'wav', 'model': 'tts-1'}
        if self.s.tts_http_voice:
            body['voice'] = self.s.tts_http_voice
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            resp = await client.post(self.s.tts_http_url, json=body, headers=headers)
            resp.raise_for_status()
        with wave.open(io.BytesIO(resp.content)) as w:
            rate, width, channels = w.getframerate(), w.getsampwidth(), w.getnchannels()
            raw = w.readframes(w.getnframes())
        if width != 2:
            raise ValueError('WAV do TTS precisa ser PCM 16 bits')
        audio = np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0
        if channels > 1:
            audio = audio.reshape(-1, channels).mean(axis=1)
        return audio, rate
