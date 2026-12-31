"""Palavra de ativação ("Minerva"), 100% local.

Em espera, o microfone passa pelo VAD; cada fala curta é transcrita pelo Whisper local
(faster-whisper, CPU) e a Minerva só acorda se o nome dela estiver nas primeiras palavras.
Nada sai do computador antes disso. O resto da frase ("Minerva, abre a calculadora")
vira o primeiro pedido, sem precisar repetir.
"""

from __future__ import annotations

import difflib
import gc
import json
import math
import re
import threading
import time
import unicodedata

from pathlib import Path

import numpy as np

from minerva_voice.audio import MIC_RATE

# Variações que o Whisper costuma escrever para "Minerva".
_KNOWN = {
    'minerva', 'minerba', 'menerva', 'minerv', 'minelva', 'miniva',
    'mineva', 'minerve', 'minervas',
}
_NOT_NAME = {
    'minera', 'minerar', 'mineral', 'minerais', 'minerau', 'mineira', 'mineiro', 'minerio',
    'menina', 'menino', 'minuto', 'minutos', 'minha', 'minhas', 'nirvana', 'ninguem',
    'nervo', 'nervosa', 'nervoso', 'enerva', 'enervar', 'meenerva',
    'conserva', 'reserva', 'observa', 'preserva', 'conversa',
}
_LEADING = {'ei', 'ey', 'hey', 'oi', 'ok', 'okay', 'o', 'a', 'e', 'em', 'eh', 'alo', 'ola', 'vem'}
MAX_WAKE_AUDIO_S = 2.4  # o nome vem no começo: só os primeiros segundos de cada fala são analisados
_OFF_BLOCKED_OBJECTS = {
    'computador', 'pc', 'sistema', 'notebook', 'maquina', 'tela', 'som', 'audio', 'musica',
    'player', 'widget', 'app', 'aplicativo', 'programa', 'janela', 'navegador', 'firefox',
    'chrome', 'spotify', 'whatsapp', 'chuva', 'relogio', 'pomodoro', 'luz', 'volume',
    'microfone', 'servico', 'processo',
}
_OFF = re.compile(
    r'^(?:(?:minerva|ei|ok|pode|por favor|agora|voce|vai|ja|se|pra|para|ta bom|tudo bem|obrigado|obrigada|valeu)\s+)*'
    r'(?:desliga|desligue|desligar|desligada|desativa|desative|desativar|desativada|'
    r'encerra|encerre|encerrar|dorme|durma|dormir|dispensada|tchau|ate logo|ate mais|'
    r'para de ouvir|pare de ouvir|parar de ouvir|pode ir|pode descansar|pode fechar|fecha|feche|'
    r'cale se|cala se|silencio)'
    r'(?:\s+(?:se|voce|agora|por favor|ai|minerva|a escuta|a conversa|a sessao|ja|obrigado|obrigada))*$'
)


def is_off_command(text: str) -> bool:
    """'Minerva, desligue' / 'Encerre-se' (só isso): encerra e volta à espera. Nunca desliga o PC/apps."""
    tokens = _norm(text)
    if not tokens or any(tok in _OFF_BLOCKED_OBJECTS for tok in tokens):
        return False
    return bool(_OFF.match(' '.join(tokens)))


def _norm(text: str) -> list[str]:
    text = unicodedata.normalize('NFKD', text.lower())
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return re.findall(r"[a-z]+", text)


def _is_name(word: str, words: tuple[str, ...], cutoff: float = 0.86) -> bool:
    if word in _NOT_NAME:
        return False
    if word in _KNOWN or any(word == w for w in words):
        return True
    if word.startswith('a') and word[1:] in _KNOWN:  # "Aminerva" (artigo grudado)
        return True
    if len(word) < 6 or not (word.startswith('m') or word.startswith('am')):
        return False
    return any(difflib.SequenceMatcher(None, word, w).ratio() >= cutoff for w in words)


def _lead_ok(tokens: list[str]) -> bool:
    """O que vem antes do nome só pode ser chamamento curto da whitelist vocativa ("ei", "ok", "oi"…)
    ou o caso clássico de "Ok Minerva" transcrito como "O que é Minerva"."""
    return tokens == ['o', 'que', 'e'] or (len(tokens) <= 2 and all(t in _LEADING for t in tokens))


def match(text: str, words: tuple[str, ...] = ('minerva',)) -> tuple[bool, str]:
    """(acordou?, resto da frase). O nome precisa vir no começo: "Minerva…", "Ei, Minerva…"."""
    tokens = _norm(text)
    raw = re.split(r'\s+', text.strip())
    for i, tok in enumerate(tokens[:4]):
        prefix = tokens[:i]
        if not _lead_ok(prefix):
            if prefix == ['o', 'que']:
                continue
            break
        span = 0
        if _is_name(tok, words):
            span = 1
        elif (
            i + 1 < len(tokens)
            and tok not in _NOT_NAME
            and tokens[i + 1] not in _NOT_NAME
            and _is_name(tok + tokens[i + 1], words, 0.88)
        ):
            span = 2  # nome partido em duas palavras: "Mi nerva"
        if span:
            # recupera o resto com a pontuação original, a partir da palavra seguinte ao nome
            rest = ' '.join(raw[i + span:]).lstrip(' ,.!?;:-') if len(raw) > i + span else ''
            return True, rest.strip()
    return False, ''


def _trim_silence(audio: np.ndarray, pad_s: float = 0.12) -> np.ndarray:
    """Remove silêncio morto nas bordas antes do Whisper, preservando falas curtas."""
    x = np.asarray(audio, dtype=np.float32)
    if x.size < 640:
        return x
    win = 320
    e = np.array([float(np.mean(x[i : i + win] ** 2)) for i in range(0, x.size - win + 1, win)])
    if e.size == 0:
        return x
    thr = max(float(np.percentile(e, 95)) * 0.02, float(np.percentile(e, 15)) * 4.0)
    idx = np.where(e > thr)[0]
    if not idx.size:
        return x
    pad = int(pad_s * MIC_RATE)
    start = max(0, int(idx[0]) * win - pad)
    end = min(x.size, (int(idx[-1]) + 1) * win + pad)
    return x[start:end] if end > start else x


def _normalize_audio(audio: np.ndarray, target_peak: float = 0.5, max_gain: float = 15.0) -> np.ndarray:
    """Amplifica falas baixas sem estourar picos e sem amplificar silêncio puro."""
    x = np.asarray(audio, dtype=np.float32)
    if x.size == 0:
        return x
    peak = float(np.max(np.abs(x)))
    if peak < 1e-4:
        return x
    gain = min(max_gain, max(1.0, target_peak / peak))
    return np.clip(x * gain, -0.98, 0.98).astype(np.float32)


class AdaptivePreGain:
    """Pré-ganho adaptativo para o VAD: eleva voz baixa/distante em microfones limpos
    sem amplificar o piso de ruído em ambientes barulhentos."""

    def __init__(self, noise_cap: float = 0.0045, max_gain: float = 25.0, init_noise: float = 0.0004) -> None:
        self.noise_cap = noise_cap
        self.max_gain = max_gain
        self._init_noise = init_noise
        self.noise_floor = init_noise

    def reset(self) -> None:
        self.noise_floor = self._init_noise

    def observe_noise(self, frame: np.ndarray) -> None:
        x = np.asarray(frame, dtype=np.float32)
        rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
        if rms <= 1e-6:
            return
        alpha = 0.15 if rms < self.noise_floor else 0.02
        self.noise_floor += (rms - self.noise_floor) * alpha

    @property
    def gain(self) -> float:
        return min(self.max_gain, max(1.0, self.noise_cap / max(self.noise_floor, 1e-5)))

    def apply(self, frame: np.ndarray) -> np.ndarray:
        x = np.asarray(frame, dtype=np.float32)
        g = self.gain
        if g <= 1.01 or not x.size:
            return x
        peak = float(np.max(np.abs(x)))
        if peak * g > 0.85:
            g = max(1.0, 0.85 / max(peak, 1e-6))
        return np.clip(x * g, -0.98, 0.98).astype(np.float32)


class FrameAGC:
    """Ganho automático quadro a quadro (32 ms) para falas baixas ou distantes do microfone."""

    def __init__(self, target: float = 0.10, max_gain: float = 30.0, min_rms: float = 0.00035) -> None:
        self.target = target
        self.max_gain = max_gain
        self.min_rms = min_rms
        self.gain = 3.0

    def reset(self) -> None:
        self.gain = 3.0

    def apply(self, frame: np.ndarray, noise_floor: float = 0.0) -> np.ndarray:
        x = np.asarray(frame, dtype=np.float32)
        rms = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
        eff_min = max(self.min_rms, noise_floor * 2.0)
        max_g = max(3.0, min(self.max_gain, 0.020 / max(noise_floor, 1e-5))) if noise_floor > 0 else self.max_gain
        if rms >= eff_min:
            want = min(max_g, max(1.0, self.target / rms))
            alpha = 0.55 if want < self.gain else 0.35
            self.gain += (want - self.gain) * alpha
        elif self.gain > max_g:
            self.gain = max_g
        return np.clip(x * self.gain, -0.98, 0.98).astype(np.float32)


class WakeDetector:
    """Transcreve falas curtas no próprio computador e procura o nome da Minerva."""

    def __init__(self, model: str = 'base', words: tuple[str, ...] = ('minerva',), threads: int = 0) -> None:
        self.model_name = model
        self.words = tuple(w.lower() for w in words)
        self.threads = threads or 4  # mais threads disputam o processador com o resto e ficam mais lentas
        self._model = None
        self._last_used = 0.0
        self._lock = threading.Lock()
        self.voiceprint = None  # perfil de voz do Mestre (minerva_voice.voiceprint), se gravado

    def warm(self) -> None:
        with self._lock:
            self._last_used = time.monotonic()
            if self._model is None:
                from faster_whisper import WhisperModel

                self._model = WhisperModel(
                    self.model_name, device='cpu', compute_type='int8_float32', cpu_threads=self.threads
                )

    def unload_if_idle(self, idle_s: float = 300.0) -> bool:
        """Libera o modelo Whisper se ficou ocioso por `idle_s` (devolve RAM ao sistema)."""
        with self._lock:
            if self._model is None or time.monotonic() - self._last_used < idle_s:
                return False
            self._model = None
        gc.collect()
        return True

    def transcribe(self, audio: np.ndarray, max_s: float = MAX_WAKE_AUDIO_S, hint: bool = True) -> str:
        self.warm()
        audio = _normalize_audio(_trim_silence(audio[: int(max_s * MIC_RATE)]))
        with self._lock:
            self._last_used = time.monotonic()
            segments, _ = self._model.transcribe(
                audio,
                language='pt',
                beam_size=1,
                best_of=1,
                vad_filter=False,
                without_timestamps=True,
                condition_on_previous_text=False,
                hotwords='Minerva' if hint else None,  # a dica ajuda a ouvir o nome, mas também o inventa
            )
            return ' '.join(
                s.text
                for s in segments
                if getattr(s, 'no_speech_prob', 0.0) < 0.70 and getattr(s, 'avg_logprob', 0.0) >= -1.35
            ).strip()

    def check(
        self, audio: np.ndarray, max_s: float = MAX_WAKE_AUDIO_S, *, strict_verify: bool | None = None
    ) -> tuple[bool, str, str]:
        """(acordou?, resto do pedido, transcrição inteira)."""
        if strict_verify is True:
            # Uma única passagem sem dica: corta pela metade a latência quando já sabemos ser estrito.
            text = self.transcribe(audio, max_s, hint=False)
            ok, rest = match(text, self.words)
            return ok, rest, text
        if strict_verify is False:
            # Uma única passagem com dica, sem re-checagem pelo perfil de voz (modo liberal).
            text = self.transcribe(audio, max_s, hint=True)
            ok, rest = match(text, self.words)
            return ok, rest, text
        text = self.transcribe(audio, max_s)
        ok, rest = match(text, self.words)
        vp = self.voiceprint
        if ok and vp is not None and vp.score(audio) >= vp.accept:
            # não soa como o jeito do Mestre: confere sem a dica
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
    - rígida: o nome disputa com ~40 distratores fonéticos reais do português; exige
      estabilidade por quadros consecutivos ou confiança/duração válida em `Result()`;
    - solta: só "minerva" contra o resto; pega quase tudo, mas só serve de gatilho 'weak' para
      conferência do VoicePrint + Whisper.
    """

    STRICT = [
        'minerva', 'ei', 'oi', 'ok',
        'menina', 'menino', 'mineral', 'mineração', 'minério', 'mineiro', 'mineira',
        'minuto', 'minutos', 'minha', 'minhas', 'mínimo', 'ministro', 'miranda',
        'mídia', 'milênio', 'milhão',
        'nirvana', 'ninguém', 'nervoso', 'nervosa', 'enerva',
        'reserva', 'observa', 'preserva', 'conversa', 'inverso', 'universo', 'inverno', 'interno',
        'moderno', 'governo', 'moderna', 'melhoria', 'maneira', 'melhor', 'primeiro', 'vem', 'venha',
        # Palavras curtas e inícios de frase frequentes em PT-BR (evitam que frases comuns caiam em 'minerva').
        'eu', 'você', 'ele', 'ela', 'nós', 'que', 'não', 'sim', 'mas', 'então',
        'agora', 'aqui', 'isso', 'como', 'para', 'com', 'por', 'de', 'do', 'da',
        'se', 'quando', 'porque', 'muito', 'mais', 'tem', 'vai', 'vou', 'está', 'tá',
        'fazer', 'ver', 'bom', 'tudo', 'bem', 'me', 'meu', 'leva', 'deixa', 'deixar',
        'fala', 'falar', 'olha', 'quero', 'queria', 'pode', 'acho', 'tipo', 'cara',
        'pessoa', 'coisa', 'qualquer', 'sempre', 'nunca', 'onde', 'qual',
        '[unk]',
    ]
    LOOSE = ['minerva', '[unk]']
    CONFUSABLES = {
        'menina', 'menino', 'mineral', 'mineração', 'minério', 'mineiro', 'mineira',
        'minuto', 'minutos', 'minha', 'minhas', 'mínimo', 'ministro', 'miranda',
        'mídia', 'milênio', 'milhão',
        'nirvana', 'ninguém', 'nervoso', 'nervosa', 'enerva',
        'reserva', 'observa', 'preserva', 'conversa', 'inverso', 'universo', 'inverno', 'interno',
        'moderno', 'governo', 'melhoria', 'maneira', 'melhor', 'primeiro', 'vem', 'venha',
    }
    STRICT_STABLE_FRAMES = 2
    STRICT_MIN_CONF = 0.58
    STRICT_MIN_DUR_S = 0.25
    STRICT_MAX_DUR_S = 1.20
    STRICT_ISOLATED_MIN_CONF = 0.46
    STRICT_ISOLATED_MIN_DUR_S = 0.22
    STRICT_ISOLATED_MAX_DUR_S = 1.40

    def __init__(self, model_dir: Path = VOSK_MODEL) -> None:
        import vosk

        vosk.SetLogLevel(-1)
        self._vosk = vosk
        self._model = vosk.Model(str(model_dir))
        self._strict = self._rec(self.STRICT)
        self._loose = self._rec(self.LOOSE)
        self._agc = FrameAGC()
        self._strict_fired = False
        self._loose_fired = False
        self._strict_streak = 0
        self.saw_confusable = False
        self.saw_lead = False
        self.isolated = False
        self.has_trailing = False

    @classmethod
    def create(cls) -> 'FastSpotter | None':
        """None se o Vosk ou o modelo não estiverem instalados (fica só o Whisper)."""
        try:
            return cls() if VOSK_MODEL.is_dir() else None
        except Exception:
            return None

    def _rec(self, words: list[str]):
        rec = self._vosk.KaldiRecognizer(self._model, MIC_RATE, json.dumps(words, ensure_ascii=False))
        if hasattr(rec, 'SetWords'):
            rec.SetWords(True)
        return rec

    @staticmethod
    def _name_first(text: str, allow_unk_lead: bool = False) -> bool:
        lead = 0
        for word in text.split()[:3]:
            if word == 'minerva':
                return True
            if word in _SPOT_LEAD or (allow_unk_lead and word == '[unk]' and lead == 0):
                lead += 1
                continue
            return False
        return False

    @classmethod
    def _analyze_tokens(cls, text: str) -> tuple[bool, bool]:
        """(é_isolada, tem_frase_depois) para a saída da gramática STRICT."""
        tokens = text.split()
        if not cls._name_first(text, allow_unk_lead=False):
            return False, False
        if tokens == ['minerva'] or (len(tokens) == 2 and tokens[0] in _SPOT_LEAD and tokens[1] == 'minerva'):
            return True, False
        return False, True

    def _note_confusable(self, text: str) -> None:
        tokens = text.split()[:3]
        if 'minerva' not in tokens and any(t in self.CONFUSABLES for t in tokens):
            self.saw_confusable = True

    def _check_word_result(self, payload: dict, *, from_final: bool = False) -> str:
        text = payload.get('text', '')
        if not self._name_first(text, allow_unk_lead=False):
            return ''
        tokens = text.split()
        if tokens and tokens[0] in _SPOT_LEAD:
            self.saw_lead = True
        iso, trailing = self._analyze_tokens(text)
        self.isolated, self.has_trailing = iso, trailing
        res = payload.get('result')
        if not res:
            return 'strong'
        use_iso = from_final and iso
        min_dur = self.STRICT_ISOLATED_MIN_DUR_S if use_iso else self.STRICT_MIN_DUR_S
        max_dur = self.STRICT_ISOLATED_MAX_DUR_S if use_iso else self.STRICT_MAX_DUR_S
        min_conf = self.STRICT_ISOLATED_MIN_CONF if use_iso else self.STRICT_MIN_CONF
        for item in res[:2]:
            if item.get('word') == 'minerva':
                dur = float(item.get('end', 0.0)) - float(item.get('start', 0.0))
                conf = float(item.get('conf', 0.0))
                if min_dur <= dur <= max_dur:
                    if conf >= min_conf:
                        return 'strong'
                    if conf >= 0.36:
                        return 'weak'
                return ''
        return ''

    def _heard(self, rec, pcm: bytes, track_confusable: bool = False, allow_unk_lead: bool = False) -> bool:
        done = rec.AcceptWaveform(pcm)
        text = json.loads(rec.Result())['text'] if done else json.loads(rec.PartialResult())['partial']
        if track_confusable:
            self._note_confusable(text)
        return self._name_first(text, allow_unk_lead=allow_unk_lead)

    def push(self, frame: np.ndarray, noise_floor: float = 0.0) -> str:
        """'strong' (é ela), 'weak' (talvez: confira já) ou '' — weak nunca bloqueia strong."""
        agc = getattr(self, '_agc', None)
        if agc is not None:
            try:
                scaled = agc.apply(frame, noise_floor) if noise_floor > 0.0 else agc.apply(frame)
            except TypeError:
                scaled = agc.apply(frame)
        else:
            scaled = frame
        pcm = (np.clip(scaled, -1, 1) * 32767).astype('<i2').tobytes()
        if self._strict_fired:
            if self._strict.AcceptWaveform(pcm):
                text = json.loads(self._strict.Result()).get('text', '')
            else:
                text = json.loads(self._strict.PartialResult()).get('partial', '')
            if text:
                iso, trailing = self._analyze_tokens(text)
                if trailing or not iso:
                    self.has_trailing = True
                    self.isolated = False
            return ''
        strict_res = ''
        if not self._strict_fired:
            if self._strict.AcceptWaveform(pcm):
                payload = json.loads(self._strict.Result())
                self._note_confusable(payload.get('text', ''))
                self._strict_streak = 0
                strict_res = self._check_word_result(payload)
            else:
                partial = json.loads(self._strict.PartialResult()).get('partial', '')
                self._note_confusable(partial)
                if self._name_first(partial, allow_unk_lead=False):
                    tokens = partial.split()
                    if tokens and tokens[0] in _SPOT_LEAD:
                        self.saw_lead = True
                    iso, trailing = self._analyze_tokens(partial)
                    self.isolated, self.has_trailing = iso, trailing
                    self._strict_streak = getattr(self, '_strict_streak', 0) + 1
                    if self._strict_streak >= self.STRICT_STABLE_FRAMES:
                        strict_res = 'strong'
                else:
                    self._strict_streak = 0
                    self.isolated = False
                    if partial and 'minerva' in partial.split():
                        self.has_trailing = True
        if strict_res == 'strong':
            self._strict_fired = True
            self._loose_fired = True
            self.saw_confusable = False
            return 'strong'
        if strict_res == 'weak' and not self._loose_fired:
            self._loose_fired = True
            return 'weak'
        if not self._loose_fired and self._heard(self._loose, pcm, allow_unk_lead=True):
            self._loose_fired = True
            return 'weak'
        return ''

    def finish(self) -> str:
        """Fecha a fala atual no Kaldi para capturar o nome caso o último frame não tenha fechado."""
        if self._strict_fired:
            text = json.loads(self._strict.FinalResult()).get('text', '')
            if text and not self._analyze_tokens(text)[0]:
                self.has_trailing = True
                self.isolated = False
            return ''
        if not self._strict_fired:
            payload = json.loads(self._strict.FinalResult())
            self._note_confusable(payload.get('text', ''))
            res = self._check_word_result(payload, from_final=True)
            if res == 'strong':
                self._strict_fired = True
                self._loose_fired = True
                self.saw_confusable = False
                return 'strong'
            if res == 'weak' and not self._loose_fired:
                self._loose_fired = True
                return 'weak'
        if not self._loose_fired:
            loose_text = json.loads(self._loose.FinalResult()).get('text', '')
            if self._name_first(loose_text, allow_unk_lead=True):
                self._loose_fired = True
                return 'weak'
        return ''

    def reset(self) -> None:
        """Fim da fala: a próxima começa do zero."""
        self._strict.Reset()
        self._loose.Reset()
        self._strict_fired = False
        self._loose_fired = False
        self._strict_streak = 0
        self.saw_confusable = False
        self.saw_lead = False
        self.isolated = False
        self.has_trailing = False
        agc = getattr(self, '_agc', None)
        if agc is not None:
            agc.reset()


def chime(rate: int = 24000, down: bool = False) -> np.ndarray:
    """Dois tons suaves e curtos (ré → lá), para o Mestre saber que ela ouviu; `down` toca um
    trinado descendente suave de 3 notas para avisar claramente que ela encerrou."""
    out = []
    if down:
        tones = ((880.0, 0.085), (739.99, 0.085), (587.33, 0.22))
        for freq, dur in tones:
            t = np.arange(int(rate * dur)) / rate
            env = np.minimum(1.0, t / 0.010) * np.exp(-t * 6.5)
            tone = np.sin(2 * math.pi * freq * t) + 0.22 * np.sin(4 * math.pi * freq * t)
            out.append((tone * env * 0.26).astype(np.float32))
        out.append(np.zeros(int(rate * 0.06), dtype=np.float32))
        return np.concatenate(out)
    for freq, dur in ((587.33, 0.09), (880.0, 0.14)):
        t = np.arange(int(rate * dur)) / rate
        env = np.minimum(1.0, t / 0.012) * np.exp(-t * 9.0)
        tone = np.sin(2 * math.pi * freq * t) + 0.25 * np.sin(4 * math.pi * freq * t)
        out.append((tone * env * 0.16).astype(np.float32))
    return np.concatenate(out)
