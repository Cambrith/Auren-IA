"""Palavra de ativação ("Minerva"), 100% local.

Em espera, o microfone passa pelo VAD; cada fala curta é transcrita pelo Whisper local
(faster-whisper, CPU) e a Minerva só acorda se o nome dela estiver nas primeiras palavras.
Nada sai do computador antes disso. O resto da frase ("Minerva, abre a calculadora")
vira o primeiro pedido, sem precisar repetir.
"""

from __future__ import annotations

import difflib
import json
import math
import re
import threading
import unicodedata

from pathlib import Path

import numpy as np

from minerva_voice.audio import MIC_RATE

# Variações que o Whisper costuma escrever para "Minerva".
_KNOWN = {'minerva', 'minerba', 'menerva', 'minerv', 'minerval', 'minelva', 'miniva'}
_LEADING = {'ei', 'ey', 'hey', 'oi', 'ok', 'okay', 'o', 'a', 'e', 'alo', 'ola'}
MAX_WAKE_AUDIO_S = 2.4  # o nome vem no começo: só os primeiros segundos de cada fala são analisados
_OFF = re.compile(
    r'^(?:(?:pode|por favor|agora|voce|vai)\s+)*'
    r'(?:desliga|desligue|desligar|desligada|desativa|desative|desativar|dorme|durma|dormir)'
    r'(?:\s+(?:se|voce|agora|por favor|ai|minerva|a escuta))*$'
)


def is_off_command(text: str) -> bool:
    """'Minerva, desligue' (só isso): para de ouvir o nome. 'Desliga o computador' não conta."""
    return bool(_OFF.match(' '.join(_norm(text))))


def _norm(text: str) -> list[str]:
    text = unicodedata.normalize('NFKD', text.lower())
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return re.findall(r"[a-z]+", text)


def _is_name(word: str, words: tuple[str, ...], cutoff: float = 0.84) -> bool:
    if word in _KNOWN or any(word == w for w in words):
        return True
    if word.startswith('a') and word[1:] in _KNOWN:  # "Aminerva" (artigo grudado)
        return True
    return any(difflib.SequenceMatcher(None, word, w).ratio() >= cutoff for w in words)


def _lead_ok(tokens: list[str]) -> bool:
    """O que vem antes do nome só pode ser chamamento curto ("ei", "ok", "oi"…), do jeito que o
    Whisper escreve: "Em Minerva", "Vem Minerva", "O que é Minerva" (= "Ok Minerva")."""
    return all(t in _LEADING or len(t) <= 3 for t in tokens)


def match(text: str, words: tuple[str, ...] = ('minerva',)) -> tuple[bool, str]:
    """(acordou?, resto da frase). O nome precisa vir no começo: "Minerva…", "Ei, Minerva…"."""
    tokens = _norm(text)
    raw = re.split(r'\s+', text.strip())
    for i, tok in enumerate(tokens[:4]):
        if not _lead_ok(tokens[:i]):
            break
        span = 0
        if _is_name(tok, words):
            span = 1
        elif i + 1 < len(tokens) and _is_name(tok + tokens[i + 1], words, 0.8):
            span = 2  # nome partido em duas palavras: "Mi nerva", "Me enerva"
        if span:
            # recupera o resto com a pontuação original, a partir da palavra seguinte ao nome
            rest = ' '.join(raw[i + span:]).lstrip(' ,.!?;:-') if len(raw) > i + span else ''
            return True, rest.strip()
    return False, ''


class WakeDetector:
    """Transcreve falas curtas no próprio computador e procura o nome da Minerva."""

    def __init__(self, model: str = 'base', words: tuple[str, ...] = ('minerva',), threads: int = 0) -> None:
        self.model_name = model
        self.words = tuple(w.lower() for w in words)
        self.threads = threads or 4  # mais threads disputam o processador com o resto e ficam mais lentas
        self._model = None
        self._lock = threading.Lock()
        self.voiceprint = None  # perfil de voz do Mestre (minerva_voice.voiceprint), se gravado

    def warm(self) -> None:
        with self._lock:
            if self._model is None:
                from faster_whisper import WhisperModel

                self._model = WhisperModel(
                    self.model_name, device='cpu', compute_type='int8_float32', cpu_threads=self.threads
                )

    def transcribe(self, audio: np.ndarray, max_s: float = MAX_WAKE_AUDIO_S, hint: bool = True) -> str:
        self.warm()
        audio = audio[: int(max_s * MIC_RATE)].astype(np.float32)
        with self._lock:
            segments, _ = self._model.transcribe(
                audio,
                language='pt',
                beam_size=1,
                vad_filter=False,
                without_timestamps=True,
                condition_on_previous_text=False,
                hotwords='Minerva' if hint else None,  # a dica ajuda a ouvir o nome, mas também o inventa
            )
            return ' '.join(s.text for s in segments).strip()

    def check(self, audio: np.ndarray, max_s: float = MAX_WAKE_AUDIO_S) -> tuple[bool, str, str]:
        """(acordou?, resto do pedido, transcrição inteira)."""
        text = self.transcribe(audio, max_s)
        ok, rest = match(text, self.words)
        vp = self.voiceprint
        if ok and vp is not None and vp.score(audio) >= vp.accept:
            # não soa como o jeito do Mestre dizer o nome: confere de novo sem a dica, que faz o
            # Whisper ouvir "Minerva" em "mineração", "minha"…
            plain = self.transcribe(audio, max_s, hint=False)
            ok = match(plain, self.words)[0]
            if not ok:
                text = plain
        return ok, rest, text


VOSK_MODEL = Path.home() / '.local/share/auren/vosk/vosk-model-small-pt-0.3'
_SPOT_LEAD = {'ei', 'oi', 'ok'}


class FastSpotter:
    """Primeira etapa, em tempo real (Vosk/Kaldi local, ~1 ms por quadro de 32 ms): reconhece
    "Minerva" enquanto o nome ainda está sendo falado, sem esperar a fala acabar.

    Duas gramáticas fechadas rodam juntas:
    - rígida: o nome disputa com palavras parecidas ("menina", "minuto"…); quando ainda assim
      dá "minerva", é ela (0 alarmes falsos nos testes) → o orbe abre na hora;
    - solta: só "minerva" contra o resto; pega quase tudo, mas também parecidas → só serve de
      gatilho para o Whisper conferir imediatamente.
    """

    STRICT = ['minerva', 'ei', 'oi', 'ok', 'menina', 'mineração', 'minuto', 'ninguém', 'vem', 'venha', '[unk]']
    LOOSE = ['minerva', '[unk]']

    def __init__(self, model_dir: Path = VOSK_MODEL) -> None:
        import vosk

        vosk.SetLogLevel(-1)
        self._vosk = vosk
        self._model = vosk.Model(str(model_dir))
        self._strict = self._rec(self.STRICT)
        self._loose = self._rec(self.LOOSE)
        self._spent = False  # já deu sinal nesta fala

    @classmethod
    def create(cls) -> 'FastSpotter | None':
        """None se o Vosk ou o modelo não estiverem instalados (fica só o Whisper)."""
        try:
            return cls() if VOSK_MODEL.is_dir() else None
        except Exception:
            return None

    def _rec(self, words: list[str]):
        return self._vosk.KaldiRecognizer(self._model, MIC_RATE, json.dumps(words, ensure_ascii=False))

    @staticmethod
    def _name_first(text: str) -> bool:
        lead = 0
        for word in text.split()[:3]:
            if word == 'minerva':
                return True
            if word in _SPOT_LEAD or (word == '[unk]' and lead == 0):
                lead += 1
                continue
            return False
        return False

    def _heard(self, rec, pcm: bytes) -> bool:
        done = rec.AcceptWaveform(pcm)
        text = json.loads(rec.Result())['text'] if done else json.loads(rec.PartialResult())['partial']
        return self._name_first(text)

    def push(self, frame: np.ndarray) -> str:
        """'strong' (é ela), 'weak' (talvez: confira já) ou '' — no máximo um sinal por fala."""
        pcm = (np.clip(frame, -1, 1) * 32767).astype('<i2').tobytes()
        strong = self._heard(self._strict, pcm)
        weak = self._heard(self._loose, pcm)
        if self._spent or not (strong or weak):
            return ''
        self._spent = True
        return 'strong' if strong else 'weak'

    def reset(self) -> None:
        """Fim da fala: a próxima começa do zero."""
        self._strict.Reset()
        self._loose.Reset()
        self._spent = False


def chime(rate: int = 24000, down: bool = False) -> np.ndarray:
    """Dois tons suaves e curtos (ré → lá), para o Mestre saber que ela ouviu; `down` (lá → ré)
    avisa que ela desligou."""
    out = []
    tones = ((587.33, 0.09), (880.0, 0.14))
    for freq, dur in (((880.0, 0.09), (587.33, 0.16)) if down else tones):
        t = np.arange(int(rate * dur)) / rate
        env = np.minimum(1.0, t / 0.012) * np.exp(-t * 9.0)
        tone = np.sin(2 * math.pi * freq * t) + 0.25 * np.sin(4 * math.pi * freq * t)
        out.append((tone * env * 0.16).astype(np.float32))
    return np.concatenate(out)
