"""silero-vad em streaming (modelo ONNX que já vem com o faster-whisper) e segmentador de falas."""

from __future__ import annotations

import importlib.util
import os
from dataclasses import dataclass, field

import numpy as np

from minerva_voice.audio import FRAME, MIC_RATE

_CONTEXT = 64


def model_path() -> str:
    override = os.environ.get('MINERVA_VAD_MODEL')
    if override:
        return override
    # Acha o .onnx dentro do pacote faster_whisper sem disparar o import pesado de ctranslate2 (~520 MB).
    spec = importlib.util.find_spec('faster_whisper')
    if spec is not None and spec.origin:
        candidate = os.path.join(os.path.dirname(spec.origin), 'assets', 'silero_vad_v6.onnx')
        if os.path.exists(candidate):
            return candidate
    import faster_whisper.vad as fw_vad  # fallback se empacotado diferente

    return os.path.join(fw_vad.get_assets_path(), 'silero_vad_v6.onnx')


class SileroVAD:
    """Probabilidade de fala por quadro de 512 amostras, mantendo o estado entre quadros."""

    def __init__(self, path: str | None = None) -> None:
        import onnxruntime

        opts = onnxruntime.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.enable_cpu_mem_arena = False
        opts.log_severity_level = 4
        self.session = onnxruntime.InferenceSession(
            path or model_path(), providers=['CPUExecutionProvider'], sess_options=opts
        )
        self.reset()

    def reset(self) -> None:
        self.h = np.zeros((1, 1, 128), dtype=np.float32)
        self.c = np.zeros((1, 1, 128), dtype=np.float32)
        self.context = np.zeros(_CONTEXT, dtype=np.float32)

    def __call__(self, frame: np.ndarray) -> float:
        x = np.concatenate([self.context, frame.astype(np.float32)])[None, :]
        out, self.h, self.c = self.session.run(None, {'input': x, 'h': self.h, 'c': self.c})
        self.context = frame[-_CONTEXT:].astype(np.float32)
        return float(np.asarray(out).reshape(-1)[0])


@dataclass
class Segmenter:
    """Junta quadros em uma fala: começa com voz, termina após `silence_ms` de silêncio."""

    threshold: float = 0.5
    silence_ms: float = 700
    min_speech_ms: float = 250
    max_utterance_s: float = 30
    preroll_frames: int = 10  # ~320 ms antes do início, para não cortar a 1ª sílaba
    _frames: list = field(default_factory=list)
    _preroll: list = field(default_factory=list)
    _speech_frames: int = 0
    _silent_frames: int = 0
    in_speech: bool = False

    @property
    def frame_ms(self) -> float:
        return FRAME / MIC_RATE * 1000

    @property
    def speech_s(self) -> float:
        """Duração da fala em andamento (com o pré-rolo), em segundos; 0 fora de fala."""
        return len(self._frames) * self.frame_ms / 1000 if self.in_speech else 0.0

    def partial(self, max_s: float) -> np.ndarray:
        """Os primeiros `max_s` segundos da fala em andamento."""
        n = int(max_s * 1000 / self.frame_ms)
        return np.concatenate(self._frames[:n]) if self._frames else np.zeros(0, np.float32)

    def reset(self) -> None:
        self._frames, self._preroll = [], []
        self._speech_frames = self._silent_frames = 0
        self.in_speech = False

    def push(self, frame: np.ndarray, prob: float) -> np.ndarray | None:
        """Devolve a fala completa (float32) quando ela termina; senão None."""
        voiced = prob >= self.threshold
        if not self.in_speech:
            self._preroll.append(frame)
            if len(self._preroll) > self.preroll_frames:
                self._preroll.pop(0)
            if voiced:
                self.in_speech = True
                self._frames = list(self._preroll)
                self._preroll = []
                self._speech_frames = 1
                self._silent_frames = 0
            return None
        self._frames.append(frame)
        if voiced:
            self._speech_frames += 1
            self._silent_frames = 0
        else:
            # Histerese: um pouco abaixo do limiar ainda conta como continuação.
            self._silent_frames += 1 if prob < self.threshold - 0.15 else 0
        too_long = len(self._frames) * self.frame_ms >= self.max_utterance_s * 1000
        if self._silent_frames * self.frame_ms >= self.silence_ms or too_long:
            enough = self._speech_frames * self.frame_ms >= self.min_speech_ms
            audio = np.concatenate(self._frames) if enough else None
            self.reset()
            return audio
        return None
