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
    # Microfone: vazio = fonte padrão do PipeWire; ou o nome de `pactl list short sources`
    mic_source: str = ''
    # VAD (detecta fala para a palavra de ativação)
    vad_threshold: float = 0.42
    # Conversa: Gemini Live (fala → fala, voz natural)
    gemini_api_key: str = field(default='', repr=False)
    live_model: str = 'gemini-4-live'
    live_voice: str = 'Kore'
    live_barge_in: bool = True
    # Ciclo de vida: sem nenhum cliente por watchdog_s, o pipeline encerra (modelos saem da memória)
    watchdog_s: float = 600
    startup_grace_s: float = 20
    # Palavra de ativação: em espera, o microfone fica aberto só localmente até ouvir o nome
    wake: bool = False
    wake_words: tuple = ('minerva',)
    wake_model: str = 'base'
    wake_speaker_gate: bool = False  # False = liberal (não bloqueia/descarta pelo perfil de voz)
    wake_isolated_only: bool = True  # True = ativa apenas quando o nome vem isolado (fora de frases longas)
    conversation_idle_s: float = 25  # sem conversa por esse tempo, volta para a espera


def load_settings() -> Settings:
    load_dotenv(PACKAGE_DIR / '.env')
    groq_key = _env('GROQ_API_KEY') or _auren_key('groq.com')
    stt = _env('MINERVA_STT', 'groq').lower()
    if stt == 'groq' and not groq_key:
        stt = 'local'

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
        mic_source=_env('MINERVA_MIC_SOURCE'),
        vad_threshold=_float('MINERVA_VAD_THRESHOLD', 0.42),
        watchdog_s=_float('MINERVA_VOICE_WATCHDOG_S', 600),
        gemini_api_key=_env('GEMINI_API_KEY') or _env('GOOGLE_API_KEY') or _auren_key('generativelanguage.googleapis.com'),
        live_model=_env('MINERVA_LIVE_MODEL', 'gemini-4-live'),
        live_voice=_env('MINERVA_LIVE_VOICE', 'Kore'),
        live_barge_in=_env('MINERVA_LIVE_BARGE_IN', '1').lower() in ('1', 'true', 'yes', 'on'),
        wake=_env('MINERVA_WAKE', '0').lower() in ('1', 'true', 'yes', 'on'),
        wake_words=tuple(w.strip().lower() for w in _env('MINERVA_WAKE_WORDS', 'minerva').split(',') if w.strip()),
        wake_model=_env('MINERVA_WAKE_MODEL', 'base'),
        wake_speaker_gate=_env('MINERVA_WAKE_SPEAKER_GATE', '0').lower() in ('1', 'true', 'yes', 'on'),
        wake_isolated_only=_env('MINERVA_WAKE_ISOLATED_ONLY', '1').lower() in ('1', 'true', 'yes', 'on'),
        conversation_idle_s=_float('MINERVA_CONVERSATION_IDLE_S', 25),
    )
