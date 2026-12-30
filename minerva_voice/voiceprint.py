"""Perfil de voz do Mestre para a palavra de ativação: o "Minerva" dele como molde acústico.

As gravações vêm de scripts/minerva_wake_calibrate.py (~/.local/share/auren/wake/amostras):
`nome-*.wav` são o nome dito do jeito dele; `outras-*.wav`, frases sem o nome (inclusive
parecidas, como "mineração" e "minha"). O começo de cada fala é comparado com os moldes pelo
formato do som (MFCC + DTW), não pelo texto — assim:
- muito parecido com o jeito dele → é ele chamando (dá até para abrir o orbe na hora);
- na dúvida → o Whisper confere de novo, agora sem a dica do nome, que o faz ouvir "Minerva"
  em "mineração" ou "minha".
Os limites saem das próprias gravações: abaixo do não-nome mais parecido que ele gravou.
Tudo local; nada sai do computador.
"""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

from minerva_voice.audio import MIC_RATE

SAMPLES = Path.home() / '.local/share/auren/wake/amostras'
HEAD_S = 1.5  # o nome vem no começo da fala
_WIN, _HOP, _NFFT = 400, 160, 512  # 25 ms / 10 ms a 16 kHz
_MAX_WORD_FRAMES = 95  # ~0,95 s a partir do início da voz (evita o pedido seguinte distorcer o MFCC)


def _mel_bank(n_mels: int = 40, fmin: float = 60, fmax: float = 7600) -> np.ndarray:
    mel = lambda f: 2595 * np.log10(1 + f / 700)  # noqa: E731
    inv = lambda m: 700 * (10 ** (m / 2595) - 1)  # noqa: E731
    pts = inv(np.linspace(mel(fmin), mel(fmax), n_mels + 2))
    bins = np.floor((_NFFT + 1) * pts / MIC_RATE).astype(int)
    bank = np.zeros((n_mels, _NFFT // 2 + 1))
    for i in range(n_mels):
        a, b, c = bins[i], bins[i + 1], bins[i + 2]
        bank[i, a:b] = (np.arange(a, b) - a) / max(1, b - a)
        bank[i, b:c] = (c - np.arange(b, c)) / max(1, c - b)
    return bank


_BANK = _mel_bank()
_DCT = np.cos(np.pi / 40 * (np.arange(40)[None, :] + 0.5) * np.arange(1, 14)[:, None])  # c1..c13


def features(audio: np.ndarray) -> np.ndarray:
    """MFCC (13, sem a energia) + deltas, normalizados por fala, a partir do início da voz."""
    x = np.asarray(audio, dtype=np.float32)
    if x.size < _WIN * 4:
        return np.zeros((0, 26), np.float32)
    x = x - x.mean()
    frames = np.lib.stride_tricks.sliding_window_view(x, _WIN)[::_HOP] * np.hamming(_WIN)
    energy = (frames ** 2).mean(1)
    peak_e = float(np.percentile(energy, 95))
    noise_e = float(np.percentile(energy, 15))
    thresh = max(peak_e * 0.03, noise_e * 5.0)
    above = energy > thresh
    start = 0
    if len(above) >= 3:
        run3 = above[:-2] & above[1:-1] & above[2:]
        if np.any(run3):
            start = max(0, int(np.argmax(run3)) - 2)
        elif np.any(above):
            start = int(np.argmax(above))
    elif np.any(above):
        start = int(np.argmax(above))
    frames = frames[start : start + _MAX_WORD_FRAMES]  # pula silêncio inicial e corta fala após o nome
    if len(frames) < 4:
        return np.zeros((0, 26), np.float32)
    power = np.abs(np.fft.rfft(frames, _NFFT)) ** 2
    mfcc = np.log(power @ _BANK.T + 1e-8) @ _DCT.T
    mfcc = (mfcc - mfcc.mean(0)) / (mfcc.std(0) + 1e-5)
    return np.hstack([mfcc, 0.5 * np.gradient(mfcc, axis=0)]).astype(np.float32)


def distance(template: np.ndarray, cand: np.ndarray, flex_start: int = 8) -> float:
    """Custo de alinhar o molde inteiro ao começo da fala (o fim da fala é livre), por quadro.
    DTW com passos (1,0), (1,1), (1,2): a fala pode ser até 2x mais rápida ou bem mais lenta."""
    if len(template) == 0 or len(cand) == 0:
        return float('inf')
    cost = np.sqrt(((template[:, None, :] - cand[None, :, :]) ** 2).sum(-1))
    acc = np.full(len(cand), np.inf)
    fs = min(max(1, flex_start), len(cand))
    acc[:fs] = cost[0, :fs]
    for i in range(1, len(template)):
        prev = acc
        shift1 = np.concatenate(([np.inf], prev[:-1]))
        shift2 = np.concatenate(([np.inf, np.inf], prev[:-2]))
        acc = cost[i] + np.minimum(prev, np.minimum(shift1, shift2))
    return float(acc.min() / len(template))


def _load(path: Path) -> np.ndarray:
    with wave.open(str(path)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), '<i2').astype(np.float32) / 32768


def _signature(mfcc: np.ndarray) -> np.ndarray:
    # Doze intervalos preservam a ordem das sílabas independentemente da duração.
    frames = mfcc[:72, :13]
    if len(frames) < 24:
        return np.zeros(156)
    v = np.concatenate([part.mean(axis=0) for part in np.array_split(frames, 12)])
    return v / max(float(np.linalg.norm(v)), 1e-6)


class VoicePrint:
    def __init__(self, names: list[np.ndarray], others: list[np.ndarray]) -> None:
        self.templates = [features(a) for a in names]
        own = [self._score(features(a[: int(HEAD_S * MIC_RATE)]), skip=i) for i, a in enumerate(names)]
        alien = [self.score(a) for a in others]
        self.keyword_weights = None
        if len(names) >= 6 and len(others) >= 4:
            # Regressão ridge local. Os pedidos não participam do treino.
            x = np.stack([_signature(f) for f in self.templates + [features(a) for a in others]])
            y = np.r_[np.ones(len(names)), -np.ones(len(others))]
            self.keyword_weights = x.T @ np.linalg.solve(x @ x.T + 0.25 * np.eye(len(x)), y)
        self.own = own
        self.closest_other = min(alien) if alien else float('inf')
        # aceita direto só bem abaixo do não-nome mais parecido; instantâneo, mais abaixo ainda
        if alien:
            self.accept = self.closest_other - 0.08
            self.instant = self.closest_other - 0.25
            # Para dupla confirmação (quando o Vosk 'strong' já descartou todas as confusáveis):
            # cobre variações naturais da voz do Mestre (~2.80–3.18) ficando bem abaixo da fala casual (3.38–4.16).
            self.strong_accept = min(self.closest_other + 0.18, self.accept * 1.10)
        else:  # sem frases sem o nome gravadas: só aceita o que for tão parecido quanto os moldes entre si
            self.accept = float(np.median(own))
            self.instant = float(np.min(own))
            self.strong_accept = self.accept

    def _score(self, cand: np.ndarray, skip: int | None = None) -> float:
        ds = sorted(distance(t, cand) for i, t in enumerate(self.templates) if i != skip)
        return float(np.mean(ds[:3])) if ds else float('inf')

    def keyword_margin(self, audio: np.ndarray) -> float:
        if self.keyword_weights is None:
            return 0.0
        return float(_signature(features(audio[:int(HEAD_S * MIC_RATE)])) @ self.keyword_weights)

    def score(self, audio: np.ndarray) -> float:
        """Distância do começo da fala até o jeito do Mestre dizer "Minerva" (menor = mais parecido)."""
        return self._score(features(np.asarray(audio)[: int(HEAD_S * MIC_RATE)]))

    @classmethod
    def load(cls, folder: Path = SAMPLES) -> 'VoicePrint | None':
        """None sem gravações suficientes (fica a detecção de sempre)."""
        names = sorted(folder.glob('nome-*.wav'))
        if len(names) < 6:
            return None
        try:
            return cls([_load(p) for p in names], [_load(p) for p in sorted(folder.glob('outras-*.wav'))])
        except (OSError, wave.Error, ValueError):
            return None
