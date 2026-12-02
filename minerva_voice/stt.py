"""Fala → texto: Groq Whisper (padrão) com reserva local faster-whisper `base` int8."""

from __future__ import annotations

import asyncio
import io
import wave

import numpy as np

from minerva_voice.audio import MIC_RATE
from minerva_voice.config import Settings

GROQ_URL = 'https://api.groq.com/openai/v1/audio/transcriptions'


def to_wav(audio: np.ndarray, rate: int = MIC_RATE) -> bytes:
    pcm = (np.clip(audio, -1, 1) * 32767).astype('<i2').tobytes()
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


class Transcriber:
    def __init__(self, settings: Settings, log) -> None:
        self.s = settings
        self.log = log
        self._local = None

    @property
    def backend(self) -> str:
        return self.s.stt

    async def transcribe(self, audio: np.ndarray) -> str:
        if self.s.stt == 'groq':
            try:
                return await self._groq(audio)
            except Exception as exc:  # rede, cota, chave inválida…
                self.log('warn', f'Groq STT falhou ({type(exc).__name__}); usando o modelo local.')
        return await asyncio.to_thread(self._local_transcribe, audio)

    async def _groq(self, audio: np.ndarray) -> str:
        import httpx

        async with httpx.AsyncClient(timeout=20, trust_env=False) as client:
            resp = await client.post(
                GROQ_URL,
                headers={'Authorization': f'Bearer {self.s.groq_api_key}'},
                data={
                    'model': self.s.groq_model,
                    'language': self.s.language,
                    'response_format': 'json',
                    'temperature': '0',
                },
                files={'file': ('fala.wav', to_wav(audio), 'audio/wav')},
            )
            resp.raise_for_status()
            return (resp.json().get('text') or '').strip()

    def warm_local(self) -> None:
        if self._local is None:
            from faster_whisper import WhisperModel

            self._local = WhisperModel(self.s.local_stt_model, device='cpu', compute_type='int8', cpu_threads=4)

    def _local_transcribe(self, audio: np.ndarray) -> str:
        self.warm_local()
        segments, _info = self._local.transcribe(
            audio.astype(np.float32), language=self.s.language, beam_size=1, vad_filter=False
        )
        return ' '.join(seg.text.strip() for seg in segments).strip()
