"""Configuração do pipeline: variáveis de ambiente, `minerva_voice/.env` e padrões."""

from __future__ import annotations

import json
import os
import sqlite3
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
AUREN_DB = Path('~/.local/share/auren/data/webui.db').expanduser()
JARVIS_CONFIG = Path('~/.openjarvis/config.toml').expanduser()
DEFAULT_VOICE_REF = Path('~/.local/share/auren/voices/eva_ref.mp3').expanduser()
DEFAULT_VOICE_CLONE_DIR = Path('~/.local/share/auren/voice_clone/openvoice_v2').expanduser()


def load_dotenv(path: Path) -> None:
    """Carrega KEY=VALUE sem sobrescrever o que já veio do ambiente."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip().removeprefix('export ').strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def runtime_dir() -> Path:
    base = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    return Path(base) / 'minerva'


def voice_socket_path() -> Path:
    override = os.environ.get('MINERVA_VOICE_SOCKET')
    return Path(override) if override else runtime_dir() / 'voice.sock'


def _auren_key(host_fragment: str) -> str:
    """Chave de um provedor já cadastrado na Minerva (somente leitura; nunca registrada em log)."""
    if not AUREN_DB.is_file():
        return ''
    try:
        con = sqlite3.connect(f'file:{AUREN_DB}?mode=ro', uri=True, timeout=2)
    except sqlite3.Error:
        return ''
    try:
        def value(key):
            row = con.execute('SELECT value FROM config WHERE key = ?', (key,)).fetchone()
            if row is None:
                return None
            return json.loads(row[0]) if isinstance(row[0], (str, bytes)) else row[0]

        urls = value('openai.api_base_urls') or []
        keys = value('openai.api_keys') or []
    except (sqlite3.Error, ValueError):
        return ''
    finally:
        con.close()
    for url, key in zip(urls, keys):
        if host_fragment in (url or '') and key:
            return key
    return ''


def _jarvis_default_model() -> str:
    try:
        data = tomllib.loads(JARVIS_CONFIG.read_text(encoding='utf-8'))
    except (OSError, tomllib.TOMLDecodeError):
        return ''
    return str(data.get('intelligence', {}).get('default_model', ''))


def _env(name: str, default: str = '') -> str:
    return os.environ.get(name, default).strip()


def _float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


@dataclass
class Settings:
    socket_path: Path = field(default_factory=voice_socket_path)
    # Cérebro (OpenJarvis `jarvis serve`)
    jarvis_url: str = 'http://127.0.0.1:8000'
    jarvis_model: str = ''
    jarvis_api_key: str = field(default='', repr=False)
    jarvis_mode: str = ''
    # STT
    stt: str = 'groq'  # groq | local
    groq_api_key: str = field(default='', repr=False)
    groq_model: str = 'whisper-large-v3-turbo'
    local_stt_model: str = 'base'
    language: str = 'pt'
    # TTS
    tts: str = 'kokoro'  # pocket | edge | piper | kokoro | http | none
    pocket_language: str = 'portuguese'
    pocket_voice: str = 'alba'  # alba | estelle | cosette | vera | rafael | eva
    pocket_quantize: bool = True
    edge_voice: str = 'pt-BR-FranciscaNeural'
    edge_rate: str = '+6%'
    edge_pitch: str = '-3Hz'
    piper_voice: str = 'pt_BR-faber-medium'
    piper_dir: str = ''
    kokoro_voice: str = 'pf_dora'
    kokoro_speed: float = 1.05
    voice_ref: str = ''  # caminho .mp3/.wav da voz personalizada (vazio = padrão se existir, 'none' desliga)
    voice_clone_model_dir: str = ''
    voice_clone_tau: float = 0.3
    tts_http_url: str = ''  # endpoint compatível com /v1/audio/speech (OpenAI)
    tts_http_voice: str = ''
    tts_http_key: str = field(default='', repr=False)
    # Microfone: vazio = fonte padrão do PipeWire; ou o nome de `pactl list short sources`
    mic_source: str = ''
    # VAD
    vad_threshold: float = 0.5
    silence_ms: float = 500
    min_speech_ms: float = 250
    max_utterance_s: float = 30
    # Motor da conversa: local (VAD → STT → OpenJarvis → TTS) | gemini (Gemini Live, fala → fala)
    engine: str = 'local'
    gemini_api_key: str = field(default='', repr=False)
    live_model: str = 'gemini-4-live'
    live_voice: str = 'Kore'
    live_barge_in: bool = False
    # Atalhos locais ("abre o Firefox") executados na hora, sem passar pelo LLM
    quick_actions: bool = True
    # Ciclo de vida: sem nenhum cliente por watchdog_s, o pipeline encerra (modelos saem da memória)
    watchdog_s: float = 600
    startup_grace_s: float = 20
    # Palavra de ativação: em espera, o microfone fica aberto só localmente até ouvir o nome
    wake: bool = False
    wake_words: tuple = ('minerva',)
    wake_model: str = 'base'
    conversation_idle_s: float = 25  # sem conversa por esse tempo, volta para a espera


def load_settings() -> Settings:
    load_dotenv(PACKAGE_DIR / '.env')
    groq_key = _env('GROQ_API_KEY') or _auren_key('groq.com')
    stt = _env('MINERVA_STT', 'groq').lower()
    if stt == 'groq' and not groq_key:
        stt = 'local'
    voice_ref_env = _env('MINERVA_TTS_VOICE_REF')
    if voice_ref_env.lower() in ('none', 'off', 'false', '0'):
        voice_ref = ''
    elif voice_ref_env:
        voice_ref = str(Path(voice_ref_env).expanduser())
    elif DEFAULT_VOICE_REF.is_file():
        voice_ref = str(DEFAULT_VOICE_REF)
    else:
        voice_ref = ''

    return Settings(
        jarvis_url=_env('MINERVA_JARVIS_URL', 'http://127.0.0.1:8000').rstrip('/'),
        jarvis_model=_env('MINERVA_JARVIS_MODEL') or _jarvis_default_model(),
        jarvis_api_key=_env('OPENJARVIS_API_KEY'),
        jarvis_mode=_env('MINERVA_JARVIS_MODE'),
        stt=stt,
        groq_api_key=groq_key,
        groq_model=_env('MINERVA_GROQ_STT_MODEL', 'whisper-large-v3-turbo'),
        local_stt_model=_env('MINERVA_LOCAL_STT_MODEL', 'base'),
        language=_env('MINERVA_LANGUAGE', 'pt'),
        tts=_env('MINERVA_TTS', 'kokoro').lower(),
        pocket_language=_env('MINERVA_POCKET_LANGUAGE', 'portuguese'),
        pocket_voice=_env('MINERVA_POCKET_VOICE', 'alba'),
        pocket_quantize=_env('MINERVA_POCKET_QUANTIZE', '1').lower() not in ('0', 'false', 'no', 'off'),
        edge_voice=_env('MINERVA_EDGE_VOICE', 'pt-BR-FranciscaNeural'),
        edge_rate=_env('MINERVA_EDGE_RATE', '+6%'),
        edge_pitch=_env('MINERVA_EDGE_PITCH', '-3Hz'),
        piper_voice=_env('MINERVA_PIPER_VOICE', 'pt_BR-faber-medium'),
        piper_dir=_env('MINERVA_PIPER_DIR', str(Path('~/.local/share/auren/piper_voices').expanduser())),
        kokoro_voice=_env('MINERVA_KOKORO_VOICE', 'pf_dora'),
        kokoro_speed=_float('MINERVA_KOKORO_SPEED', 1.05),
        voice_ref=voice_ref,
        voice_clone_model_dir=_env('MINERVA_VOICE_CLONE_MODEL_DIR', str(DEFAULT_VOICE_CLONE_DIR)),
        voice_clone_tau=_float('MINERVA_VOICE_CLONE_TAU', 0.3),
        tts_http_url=_env('MINERVA_TTS_HTTP_URL'),
        tts_http_voice=_env('MINERVA_TTS_HTTP_VOICE'),
        tts_http_key=_env('MINERVA_TTS_HTTP_KEY'),
        mic_source=_env('MINERVA_MIC_SOURCE'),
        vad_threshold=_float('MINERVA_VAD_THRESHOLD', 0.5),
        silence_ms=_float('MINERVA_VAD_SILENCE_MS', 500),
        min_speech_ms=_float('MINERVA_VAD_MIN_SPEECH_MS', 250),
        max_utterance_s=_float('MINERVA_MAX_UTTERANCE_S', 30),
        watchdog_s=_float('MINERVA_VOICE_WATCHDOG_S', 600),
        engine=_env('MINERVA_ENGINE', 'local').lower(),
        gemini_api_key=_env('GEMINI_API_KEY') or _env('GOOGLE_API_KEY') or _auren_key('generativelanguage.googleapis.com'),
        live_model=_env('MINERVA_LIVE_MODEL', 'gemini-4-live'),
        live_voice=_env('MINERVA_LIVE_VOICE', 'Kore'),
        live_barge_in=_env('MINERVA_LIVE_BARGE_IN', '0').lower() in ('1', 'true', 'yes', 'on'),
        quick_actions=_env('MINERVA_QUICK_ACTIONS', '1').lower() not in ('0', 'false', 'no', 'off'),
        wake=_env('MINERVA_WAKE', '0').lower() in ('1', 'true', 'yes', 'on'),
        wake_words=tuple(w.strip().lower() for w in _env('MINERVA_WAKE_WORDS', 'minerva').split(',') if w.strip()),
        wake_model=_env('MINERVA_WAKE_MODEL', 'base'),
        conversation_idle_s=_float('MINERVA_CONVERSATION_IDLE_S', 25),
    )
