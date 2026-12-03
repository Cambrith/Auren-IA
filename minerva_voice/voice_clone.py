"""Conversor de timbre local (OpenVoice V2) para voz personalizada na Minerva Voz.

Recebe o áudio gerado pelo Kokoro local (pt-BR) e aplica o timbre da voz de
referência do usuário (.mp3/.wav) 100% offline em CPU, com cache em disco dos
speaker embeddings (source_se e target_se).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import soundfile as sf
import torch

from minerva_voice.openvoice_v2.mel_processing import spectrogram_torch
from minerva_voice.openvoice_v2.models import SynthesizerTrn

DEFAULT_MODEL_DIR = Path('~/.local/share/auren/voice_clone/openvoice_v2').expanduser()
EMBEDDINGS_DIR = Path('~/.local/share/auren/voice_clone/embeddings').expanduser()


def _resample(audio: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    """Reamostragem band-limited via FFT (zero dependências extras, sem aliasing)."""
    audio = np.asarray(audio, dtype=np.float32).reshape(-1)
    if src_sr == dst_sr or audio.size == 0:
        return audio
    dst_len = max(1, int(round(audio.size * dst_sr / src_sr)))
    spec = np.fft.rfft(audio)
    dst_bins = dst_len // 2 + 1
    out_spec = np.zeros(dst_bins, dtype=spec.dtype)
    copy_bins = min(spec.size, dst_bins)
    out_spec[:copy_bins] = spec[:copy_bins]
    out = np.fft.irfft(out_spec, n=dst_len).astype(np.float32)
    out *= dst_len / audio.size
    return out


def load_audio_mono(path: Path, target_sr: int) -> np.ndarray:
    """Carrega .wav/.flac/.ogg/.mp3/.m4a como float32 mono na taxa desejada."""
    path = Path(path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f'Arquivo de voz de referência não encontrado: {path}')
    if path.suffix.lower() in ('.wav', '.flac', '.ogg'):
        data, sr = sf.read(str(path), dtype='float32', always_2d=False)
        if data.ndim > 1:
            data = data.mean(axis=1)
        return _resample(data, sr, target_sr)

    # Decodifica MP3/M4A/outros com ffmpeg direto para PCM float32 mono em memória
    cmd = [
        'ffmpeg',
        '-hide_banner',
        '-loglevel',
        'error',
        '-i',
        str(path),
        '-ac',
        '1',
        '-ar',
        str(target_sr),
        '-f',
        'f32le',
        'pipe:1',
    ]
    proc = subprocess.run(cmd, capture_output=True, check=True)
    return np.frombuffer(proc.stdout, dtype='<f4').copy()


def _file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()[:16]


class VoiceToneConverter:
    """Converte o timbre do áudio-base (Kokoro) para a voz personalizada do usuário."""

    def __init__(
        self,
        model_dir: Path | str = DEFAULT_MODEL_DIR,
        tau: float = 0.3,
        device: str = 'cpu',
    ) -> None:
        self.model_dir = Path(model_dir).expanduser()
        self.tau = float(tau)
        self.device = device
        self._model: SynthesizerTrn | None = None
        self._hps = None
        self._target_se: torch.Tensor | None = None
        self._source_se: torch.Tensor | None = None
        self._target_key: str = ''
        self._source_key: str = ''

    @property
    def sample_rate(self) -> int:
        if self._hps is not None:
            return int(self._hps.data.sampling_rate)
        return 22050

    def is_available(self) -> bool:
        return (self.model_dir / 'config.json').is_file() and (
            self.model_dir / 'checkpoint.pth'
        ).is_file()

    def load(self) -> None:
        if self._model is not None:
            return
        cfg_path = self.model_dir / 'config.json'
        ckpt_path = self.model_dir / 'checkpoint.pth'
        if not cfg_path.is_file() or not ckpt_path.is_file():
            raise FileNotFoundError(
                f'Modelo OpenVoice V2 não encontrado em {self.model_dir}'
            )

        raw = json.loads(cfg_path.read_text(encoding='utf-8'))
        hps = SimpleNamespace(
            data=SimpleNamespace(**raw['data']),
            model=raw['model'],
            symbols=raw.get('symbols', []),
        )
        model = SynthesizerTrn(
            len(hps.symbols),
            hps.data.filter_length // 2 + 1,
            n_speakers=hps.data.n_speakers,
            **hps.model,
        ).to(self.device)
        model.eval()

        ckpt = torch.load(str(ckpt_path), map_location=self.device, weights_only=False)
        model.load_state_dict(ckpt['model'], strict=False)
        self._hps = hps
        self._model = model

    def extract_embedding_from_array(self, audio: np.ndarray, sr: int) -> torch.Tensor:
        self.load()
        assert self._model is not None and self._hps is not None
        target_sr = int(self._hps.data.sampling_rate)
        wav = _resample(audio, sr, target_sr)
        if wav.size < target_sr // 4:
            raise ValueError('Áudio de referência muito curto para extrair timbre')

        # Normaliza pico suavemente para evitar distorção na extração
        peak = float(np.max(np.abs(wav)))
        if peak > 0:
            wav = wav / max(peak, 1.0)

        # Divide em janelas de até 8 s para média estável do timbre (como no OpenVoice V2)
        chunk_len = target_sr * 8
        chunks = [
            wav[i : i + chunk_len]
            for i in range(0, wav.size, chunk_len)
            if wav[i : i + chunk_len].size >= target_sr // 2
        ]
        if not chunks:
            chunks = [wav]

        gs = []
        with torch.no_grad():
            for chunk in chunks:
                y = torch.from_numpy(chunk).float().unsqueeze(0).to(self.device)
                spec = spectrogram_torch(
                    y,
                    self._hps.data.filter_length,
                    target_sr,
                    self._hps.data.hop_length,
                    self._hps.data.win_length,
                    center=False,
                ).to(self.device)
                g = self._model.ref_enc(spec.transpose(1, 2)).unsqueeze(-1)
                gs.append(g.detach())
        return torch.stack(gs).mean(0)

    def load_target_embedding(self, ref_path: Path | str) -> torch.Tensor:
        path = Path(ref_path).expanduser()
        key = f'target_{_file_hash(path)}'
        if self._target_se is not None and self._target_key == key:
            return self._target_se

        EMBEDDINGS_DIR.mkdir(parents=True, exist_ok=True)
        cache_path = EMBEDDINGS_DIR / f'{key}.pt'
        if cache_path.is_file():
            se = torch.load(str(cache_path), map_location=self.device, weights_only=True)
        else:
            self.load()
            wav = load_audio_mono(path, self.sample_rate)
            se = self.extract_embedding_from_array(wav, self.sample_rate)
            torch.save(se.cpu(), str(cache_path))

        self._target_se = se.to(self.device)
        self._target_key = key
        return self._target_se

    def load_source_embedding(
        self,
        source_key: str,
        sample_audio: np.ndarray | None = None,
        sample_sr: int = 24000,
    ) -> torch.Tensor:
        key = f'source_{source_key}'
        if self._source_se is not None and self._source_key == key:
            return self._source_se

        EMBEDDINGS_DIR.mkdir(parents=True, exist_ok=True)
        cache_path = EMBEDDINGS_DIR / f'{key}.pt'
        if cache_path.is_file():
            se = torch.load(str(cache_path), map_location=self.device, weights_only=True)
        else:
            if sample_audio is None or sample_audio.size == 0:
                raise ValueError(f'Embedding fonte {source_key} não está em cache e sem amostra')
            self.load()
            se = self.extract_embedding_from_array(sample_audio, sample_sr)
            torch.save(se.cpu(), str(cache_path))

        self._source_se = se.to(self.device)
        self._source_key = key
        return self._source_se

    def convert(
        self,
        audio: np.ndarray,
        src_sr: int,
        src_se: torch.Tensor,
        tgt_se: torch.Tensor,
    ) -> tuple[np.ndarray, int]:
        self.load()
        assert self._model is not None and self._hps is not None
        target_sr = int(self._hps.data.sampling_rate)
        wav = _resample(audio, src_sr, target_sr)
        if wav.size == 0:
            return wav, target_sr

        with torch.no_grad():
            y = torch.from_numpy(wav).float().unsqueeze(0).to(self.device)
            spec = spectrogram_torch(
                y,
                self._hps.data.filter_length,
                target_sr,
                self._hps.data.hop_length,
                self._hps.data.win_length,
                center=False,
            ).to(self.device)
            spec_lengths = torch.LongTensor([spec.size(-1)]).to(self.device)
            out = (
                self._model.voice_conversion(
                    spec,
                    spec_lengths,
                    sid_src=src_se.to(self.device),
                    sid_tgt=tgt_se.to(self.device),
                    tau=self.tau,
                )[0][0, 0]
                .data.cpu()
                .float()
                .numpy()
            )
        # Normaliza volume suavemente para ficar no nível confortável de fala
        peak = float(np.max(np.abs(out))) if out.size else 0.0
        if peak > 1e-4:
            gain = min(0.85 / peak, 3.5)
            out = np.clip(out * gain, -0.98, 0.98)
        return out.astype(np.float32), target_sr
