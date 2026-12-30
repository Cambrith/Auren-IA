"""Integração da Minerva com os widgets da área de trabalho KDE Plasma (cambrith.wallpaper.interativo),
player de música do desktop (MPRIS2 + biblioteca local) e painel de agentes de IA + Computer Use.

Só biblioteca padrão. Nunca altera nem comita arquivos do projeto wallpaper-interativo nem reinicia plasmashell.
"""

from __future__ import annotations

import configparser
import difflib
import fcntl
import json
import os
import random
import re
import shutil
import subprocess
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

WALLPAPER_PLUGIN = 'cambrith.wallpaper.interativo'
MPRIS_PLAYER = 'cambrith_wallpaper'
WALLPAPER_DIR = Path.home() / '.local' / 'share' / 'plasma' / 'wallpapers' / WALLPAPER_PLUGIN / 'contents'
POMODORO_STATE_FILE = Path.home() / '.local' / 'share' / 'cambrith-wallpaper' / 'pomodoro' / 'estado.json'
MPRIS_STATE_FILE = Path.home() / '.cache' / 'cambrith-wallpaper' / 'mpris.json'
WEATHER_CACHE_FILE = Path.home() / '.cache' / 'cambrith-wallpaper' / 'clima.json'
WEATHER_CURRENT_FILE = Path.home() / '.cache' / 'cambrith-wallpaper' / 'clima_atual.json'
TAGS_CACHE_FILE = Path.home() / '.cache' / 'cambrith-wallpaper' / 'tags.json'
FAVORITES_FILE = Path.home() / '.config' / 'cambrith-wallpaper' / 'favorites.json'
DEFAULT_MUSIC_DIR = Path.home() / 'Músicas' / 'Papel de Parede'
KCMINPUTRC = Path.home() / '.config' / 'kcminputrc'
COMPUTER_USE_AGENTS_CFG = Path.home() / '.config' / 'computer-use-linux' / 'agentes.json'
COMPUTER_USE_PREV_CURSOR = Path.home() / '.local' / 'state' / 'computer-use-linux' / 'prev-cursor-theme'

AUDIO_EXTS = {'.mp3', '.flac', '.ogg', '.opus', '.m4a', '.wav', '.aac', '.wma'}

# Schema tipado espelhando contents/config/main.xml de cambrith.wallpaper.interativo:
# chave -> (tipo, default, bounds/allowed)
WIDGET_SCHEMA: dict[str, tuple[type, object, object]] = {
    # Relógio e Clima
    'ShowClock': (bool, True, None),
    'ClockSize': (int, 96, (48, 180)),
    'ClockWeight': (int, 200, (100, 900)),
    'ClockSeconds': (bool, False, None),
    'ClockShowDate': (bool, True, None),
    'ClockOpacity': (float, 0.92, (0.1, 1.0)),
    'Clock12h': (bool, False, None),
    'ClockGreeting': (bool, False, None),
    'ClockDateFormat': (str, 'completa', None),
    'ClockDateCase': (str, 'inicial', None),
    'ClockColor': (str, 'branco', None),
    'ClockShadow': (bool, True, None),
    'ClockAlign': (str, 'centro', {'esquerda', 'centro', 'direita'}),
    'ClockShowSystem': (bool, False, None),
    'ClockShowWeather': (bool, True, None),
    'WeatherCity': (str, '', None),
    'WeatherProvider': (str, 'consenso', {'consenso', 'ecmwf', 'metno', 'openmeteo', 'icon', 'gfs'}),
    'WeatherRefreshMin': (int, 15, (5, 180)),
    'WeatherShowAlerts': (bool, True, None),
    # Player de música
    'ShowPlayer': (bool, True, None),
    'PlayerStyle': (str, 'completo', {'completo', 'compacto'}),
    'PlayerHideWhenIdle': (bool, False, None),
    'ShowVisualizer': (bool, True, None),
    'VisualizerHeight': (int, 0, (0, 240)),
    'VisualizerBold': (bool, False, None),
    'PlayerWidth': (int, 0, (0, 800)),
    'MusicFolder': (str, 'file:///home/cambrith/Músicas/Papel de Parede', None),
    'MusicPlaylist': (str, '', None),
    'MusicVolume': (int, 60, (0, 100)),
    'Shuffle': (bool, True, None),
    'RepeatCount': (int, 0, (-1, 99)),
    'AutoplayMusic': (bool, False, None),
    'Normalize': (bool, True, None),
    'Crossfade': (int, 0, (0, 12)),
    'SmoothPause': (bool, True, None),
    'ResumePlayback': (bool, True, None),
    'CoverColors': (bool, True, None),
    'ShowLyrics': (bool, True, None),
    'LyricsOnline': (bool, False, None),
    'LyricsKaraoke': (bool, True, None),
    'LyricsShowNext': (bool, True, None),
    'MprisEnabled': (bool, True, None),
    'EqEnabled': (bool, False, None),
    'EqPreset': (str, 'padrao', {'padrao', 'graves', 'voz', 'noite', 'rock', 'custom'}),
    'EqBands': (str, '0,0,0,0,0', None),
    # Pomodoro e Foco
    'ShowPomodoro': (bool, True, None),
    'PomodoroFocusMin': (int, 25, (1, 180)),
    'PomodoroShortMin': (int, 5, (1, 60)),
    'PomodoroLongMin': (int, 15, (1, 90)),
    'PomodoroLongEvery': (int, 4, (1, 12)),
    'PomodoroShowEnd': (bool, True, None),
    'PomodoroNotify': (bool, True, None),
    'PomodoroAutoFocusMode': (bool, True, None),
    'PomodoroAutoBreak': (bool, False, None),
    'PomodoroAutoFocus': (bool, False, None),
    'PomodoroSoundStart': (bool, True, None),
    'PomodoroSoundEnd': (bool, True, None),
    'PomodoroSoundStyle': (str, 'sino', None),
    'PomodoroSoundVolume': (int, 70, (0, 100)),
    'PomodoroSoundRepeat': (int, 1, (1, 5)),
    'PomodoroWhiteNoise': (bool, False, None),
    'PomodoroNoiseVolume': (int, 40, (0, 100)),
    'PomodoroNoiseType': (str, 'ruido', {'ruido', 'grave', 'tique-lento', 'tique-rapido'}),
    'FocusDim': (float, 0.42, (0.0, 0.85)),
    'FocusHidePlayer': (bool, True, None),
    'FocusDoNotDisturb': (bool, True, None),
    # Cartão do sistema
    'ShowStats': (bool, True, None),
    'StatsStyle': (str, 'completo', {'completo', 'compacto'}),
    'StatsInterval': (int, 3, (1, 60)),
    'StatsHideIp': (bool, True, None),
    # Estúdio de agentes de IA
    'ShowAgents': (bool, True, None),
    'AgentsStyle': (str, 'completo', {'completo', 'compacto'}),
    'AgentsHideWhenIdle': (bool, False, None),
    # Vídeo e efeitos
    'VideoMode': (str, 'unico', {'unico', 'horario', 'playlist'}),
    'PlaybackRate': (float, 1.0, (0.25, 2.0)),
    'Brightness': (float, 0.0, (-1.0, 1.0)),
    'Saturation': (float, 0.0, (-1.0, 1.0)),
    'Blur': (float, 0.0, (0.0, 1.0)),
    'PauseWhenMaximized': (bool, True, None),
    'Vignette': (bool, True, None),
    'VignetteStrength': (float, 0.6, (0.0, 1.0)),
    'TimeTint': (bool, True, None),
    'TintStrength': (float, 1.0, (0.0, 1.0)),
    'Rain': (bool, False, None),
    'RainAmount': (int, 60, (10, 200)),
    'Grain': (bool, False, None),
    'GrainStrength': (float, 0.06, (0.0, 0.3)),
    'MusicReactive': (bool, True, None),
    'MusicReactiveStrength': (float, 0.55, (0.0, 1.0)),
    'MusicReactiveMode': (str, 'teclado', None),
    'AccentColor': (str, '#7fc4ff', None),
    'CornerPos': (str, 'inferior', {'inferior', 'superior'}),
}

EQ_PRESETS: dict[str, str] = {
    'padrao': '0,0,0,0,0',
    'graves': '5,3,0,1,2',
    'voz': '-2,1,4,3,0',
    'noite': '3,1,0,-2,-3',
    'rock': '4,2,-1,3,4',
}

_SCHEMA_CI = {k.lower(): k for k in WIDGET_SCHEMA}

_MAIN_WIDGET_KEYS = ('ShowClock', 'ShowPlayer', 'ShowPomodoro', 'ShowStats', 'ShowAgents')

_WIDGET_ALIASES: dict[str, tuple[str, ...]] = {
    'relogio': ('ShowClock',),
    'clock': ('ShowClock',),
    'hora': ('ShowClock',),
    'horas': ('ShowClock',),
    'clima': ('ClockShowWeather',),
    'tempo': ('ClockShowWeather',),
    'previsao': ('ClockShowWeather',),
    'weather': ('ClockShowWeather',),
    'data': ('ClockShowDate',),
    'calendario': ('ClockShowDate',),
    'segundos': ('ClockSeconds',),
    'saudacao': ('ClockGreeting',),
    'musica': ('ShowPlayer',),
    'player': ('ShowPlayer',),
    'tocador': ('ShowPlayer',),
    'player de musica': ('ShowPlayer',),
    'widget de musica': ('ShowPlayer',),
    'visualizador': ('ShowVisualizer',),
    'barras': ('ShowVisualizer',),
    'espectro': ('ShowVisualizer',),
    'visualizer': ('ShowVisualizer',),
    'letras': ('ShowLyrics',),
    'letra': ('ShowLyrics',),
    'lyrics': ('ShowLyrics',),
    'karaoke': ('LyricsKaraoke',),
    'equalizador': ('EqEnabled',),
    'eq': ('EqEnabled',),
    'aleatorio': ('Shuffle',),
    'shuffle': ('Shuffle',),
    'pomodoro': ('ShowPomodoro',),
    'timer': ('ShowPomodoro',),
    'ruido branco': ('PomodoroWhiteNoise',),
    'ruido': ('PomodoroWhiteNoise',),
    'white noise': ('PomodoroWhiteNoise',),
    'som de foco': ('PomodoroWhiteNoise',),
    'sistema': ('ShowStats',),
    'stats': ('ShowStats',),
    'hardware': ('ShowStats',),
    'desempenho': ('ShowStats',),
    'monitor': ('ShowStats',),
    'cartao do sistema': ('ShowStats',),
    'agentes': ('ShowAgents',),
    'agentes de ia': ('ShowAgents',),
    'painel de agentes': ('ShowAgents',),
    'estudio de agentes': ('ShowAgents',),
    'ia': ('ShowAgents',),
    'agents': ('ShowAgents',),
    'chuva': ('Rain',),
    'rain': ('Rain',),
    'vinheta': ('Vignette',),
    'vignette': ('Vignette',),
    'grao': ('Grain',),
    'granulado': ('Grain',),
    'grain': ('Grain',),
    'luz ambiente': ('TimeTint',),
    'tonalidade': ('TimeTint',),
    'time tint': ('TimeTint',),
    'luz reativa': ('MusicReactive',),
    'reativo': ('MusicReactive',),
    'music reactive': ('MusicReactive',),
    'todos': _MAIN_WIDGET_KEYS,
    'tudo': _MAIN_WIDGET_KEYS,
    'all': _MAIN_WIDGET_KEYS,
}

_WIDGET_LABELS: dict[str, str] = {
    'ShowClock': 'Relógio',
    'ClockShowWeather': 'Clima',
    'ClockShowDate': 'Data',
    'ClockSeconds': 'Segundos no relógio',
    'ClockGreeting': 'Saudação no relógio',
    'ShowPlayer': 'Player de música',
    'ShowVisualizer': 'Visualizador de áudio',
    'ShowLyrics': 'Letras',
    'LyricsKaraoke': 'Karaokê',
    'EqEnabled': 'Equalizador',
    'Shuffle': 'Modo aleatório',
    'ShowPomodoro': 'Pomodoro',
    'PomodoroWhiteNoise': 'Ruído branco',
    'ShowStats': 'Cartão do sistema',
    'ShowAgents': 'Painel de agentes de IA',
    'Rain': 'Chuva',
    'Vignette': 'Vinheta',
    'Grain': 'Granulado',
    'TimeTint': 'Tonalidade por horário',
    'MusicReactive': 'Luz reativa à música',
}

_DND_ALIASES = {'nao perturbe', 'não perturbe', 'dnd', 'modo foco', 'foco'}

_SETTING_ALIASES: dict[str, str] = {
    'cidade': 'WeatherCity',
    'city': 'WeatherCity',
    'provedor': 'WeatherProvider',
    'provedor_clima': 'WeatherProvider',
    'provedor clima': 'WeatherProvider',
    'provider': 'WeatherProvider',
    'intervalo_clima': 'WeatherRefreshMin',
    'alertas_clima': 'WeatherShowAlerts',
    'canto': 'CornerPos',
    'posicao_canto': 'CornerPos',
    'tamanho_relogio': 'ClockSize',
    'tamanho relogio': 'ClockSize',
    'cor_relogio': 'ClockColor',
    'estilo_player': 'PlayerStyle',
    'estilo player': 'PlayerStyle',
    'estilo_sistema': 'StatsStyle',
    'estilo sistema': 'StatsStyle',
    'intervalo_sistema': 'StatsInterval',
    'estilo_agentes': 'AgentsStyle',
    'estilo agentes': 'AgentsStyle',
    'cor': 'AccentColor',
    'cor_destaque': 'AccentColor',
    'accent': 'AccentColor',
    'foco_min': 'PomodoroFocusMin',
    'pausa_curta': 'PomodoroShortMin',
    'pausa_longa': 'PomodoroLongMin',
    'ciclos_pausa_longa': 'PomodoroLongEvery',
    'volume_ruido': 'PomodoroNoiseVolume',
    'tipo_ruido': 'PomodoroNoiseType',
    'equalizador': 'EqPreset',
    'eq_preset': 'EqPreset',
    'preset': 'EqPreset',
    'chuva_intensidade': 'RainAmount',
    'brilho': 'Brightness',
    'saturacao': 'Saturation',
    'desfoque': 'Blur',
    'velocidade': 'PlaybackRate',
    'volume_musica': 'MusicVolume',
    'playlist': 'MusicPlaylist',
}

_SUMMARY_KEYS = [
    'ShowClock', 'ClockShowWeather', 'WeatherCity', 'WeatherProvider', 'WeatherRefreshMin', 'WeatherShowAlerts', 'ClockSize',
    'ShowPlayer', 'PlayerStyle', 'ShowVisualizer', 'ShowLyrics', 'EqEnabled', 'EqPreset',
    'MusicFolder', 'MusicPlaylist', 'MusicVolume', 'Shuffle', 'RepeatCount',
    'ShowPomodoro', 'PomodoroFocusMin', 'PomodoroShortMin', 'PomodoroLongMin',
    'PomodoroWhiteNoise', 'PomodoroNoiseType', 'PomodoroNoiseVolume', 'FocusDoNotDisturb',
    'ShowStats', 'StatsStyle',
    'ShowAgents', 'AgentsStyle',
    'Rain', 'RainAmount', 'Vignette', 'TimeTint', 'Grain', 'MusicReactive', 'AccentColor', 'CornerPos',
]

WEATHER_PROVIDERS: dict[str, str] = {
    'consenso': 'Consenso (ECMWF · Open-Meteo · MET Norway)',
    'ecmwf': 'Open-Meteo (ECMWF IFS)',
    'metno': 'MET Norway (Yr.no)',
    'openmeteo': 'Open-Meteo (Automático)',
    'icon': 'Open-Meteo (DWD ICON)',
    'gfs': 'Open-Meteo (NOAA GFS)',
}

WEATHER_PROVIDER_ALIASES: dict[str, str] = {
    'consenso': 'consenso',
    'multi': 'consenso',
    'multi-fonte': 'consenso',
    'multifonte': 'consenso',
    'ecmwf': 'ecmwf',
    'europeu': 'ecmwf',
    'metno': 'metno',
    'met norway': 'metno',
    'yr': 'metno',
    'yr.no': 'metno',
    'norway': 'metno',
    'noruega': 'metno',
    'openmeteo': 'openmeteo',
    'open-meteo': 'openmeteo',
    'auto': 'openmeteo',
    'automatico': 'openmeteo',
    'icon': 'icon',
    'dwd': 'icon',
    'alemao': 'icon',
    'gfs': 'gfs',
    'noaa': 'gfs',
    'americano': 'gfs',
}


class DesktopWidgetError(Exception):
    pass


def _norm(text: str) -> str:
    text = unicodedata.normalize('NFKD', str(text or '').lower())
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9_+.\-# ]+', ' ', text).strip()


def _parse_bool(val: object) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val or '').strip().lower()
    if s in ('1', 'true', 'yes', 'sim', 'on', 'ativado', 'ativo'):
        return True
    if s in ('0', 'false', 'no', 'nao', 'não', 'off', 'desativado', 'inativo'):
        return False
    raise DesktopWidgetError(f'Valor booleano inválido: {val!r}')


def _coerce_value(key: str, raw: object) -> tuple[type, object]:
    if key not in WIDGET_SCHEMA:
        raise DesktopWidgetError(f'Configuração desconhecida: {key}')
    typ, default, bounds = WIDGET_SCHEMA[key]
    if raw is None or raw == '':
        return typ, default
    if typ is bool:
        return bool, _parse_bool(raw)
    if typ is int:
        try:
            v = int(round(float(raw)))
        except (TypeError, ValueError) as exc:
            raise DesktopWidgetError(f'Valor inteiro inválido para {key}: {raw!r}') from exc
        if isinstance(bounds, tuple):
            lo, hi = bounds
            v = max(int(lo), min(int(hi), v))
        return int, v
    if typ is float:
        try:
            v = float(raw)
        except (TypeError, ValueError) as exc:
            raise DesktopWidgetError(f'Valor numérico inválido para {key}: {raw!r}') from exc
        if isinstance(bounds, tuple):
            lo, hi = bounds
            v = max(float(lo), min(float(hi), v))
        return float, round(v, 3)
    s = str(raw).strip()
    if isinstance(bounds, set):
        s_norm = _norm(s)
        matched = next((opt for opt in bounds if _norm(opt) == s_norm), None)
        if matched is None:
            raise DesktopWidgetError(f'Valor inválido para {key}: {s!r} (opções: {", ".join(sorted(bounds))})')
        return str, matched
    return str, s


# -- Ponte KDE Plasma KConfig ------------------------------------------------------------------


def _eval_plasma(script: str, timeout: float = 8.0) -> str:
    if not shutil.which('qdbus6'):
        raise DesktopWidgetError('qdbus6 não está instalado.')
    try:
        res = subprocess.run(
            ['qdbus6', 'org.kde.plasmashell', '/PlasmaShell', 'org.kde.PlasmaShell.evaluateScript', script],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise DesktopWidgetError('Plasma demorou para responder.') from exc
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        raise DesktopWidgetError(err or 'Falha ao conversar com o KDE Plasma.')
    return (res.stdout or '').strip()


def _find_wallpaper_js() -> str:
    return (
        'var ds = desktops(); var target = ds[0]; '
        'for (var i = 0; i < ds.length; i++) { '
        f'if (ds[i].wallpaperPlugin === {json.dumps(WALLPAPER_PLUGIN)}) {{ target = ds[i]; break; }} '
        '} '
        'if (!target) { throw new Error("Desktop Plasma não encontrado"); } '
        f'target.currentConfigGroup = ["Wallpaper", {json.dumps(WALLPAPER_PLUGIN)}, "General"]; '
    )


def _decode_read_value(key: str, raw: object) -> object:
    typ, default, _ = WIDGET_SCHEMA[key]
    if raw is None or raw == '':
        return default
    if typ is bool:
        try:
            return _parse_bool(raw)
        except DesktopWidgetError:
            return default
    if typ is int:
        try:
            return int(round(float(raw)))
        except (TypeError, ValueError):
            return default
    if typ is float:
        try:
            return float(raw)
        except (TypeError, ValueError):
            return default
    return str(raw)


def read_wallpaper_config(keys: list[str] | tuple[str, ...] | None = None) -> dict[str, object]:
    selected = [k for k in (keys or _SUMMARY_KEYS) if k in WIDGET_SCHEMA]
    if not selected:
        return {}
    js_lines = [_find_wallpaper_js(), 'var out = {};']
    for k in selected:
        _, default, _ = WIDGET_SCHEMA[k]
        js_lines.append(f'out[{json.dumps(k)}] = String(target.readConfig({json.dumps(k)}, {json.dumps(default)}));')
    js_lines.append('print(JSON.stringify(out));')
    raw_out = _eval_plasma('\n'.join(js_lines))
    try:
        parsed = json.loads(raw_out) if raw_out else {}
    except ValueError as exc:
        raise DesktopWidgetError('Resposta inválida ao ler configurações do Plasma.') from exc
    return {k: _decode_read_value(k, parsed.get(k)) for k in selected}


def write_wallpaper_config(updates: dict[str, object]) -> dict[str, object]:
    if not updates:
        return {}
    coerced: dict[str, object] = {}
    for key, val in updates.items():
        _, clean = _coerce_value(key, val)
        coerced[key] = clean

    js_lines = [_find_wallpaper_js()]
    for key, clean in coerced.items():
        js_lines.append(f'target.writeConfig({json.dumps(key)}, {json.dumps(clean)});')
    js_lines.append('print("ok");')
    _eval_plasma('\n'.join(js_lines))
    return coerced


def list_plasma_widgets() -> str:
    js = (
        'var lines = [];'
        'var ps = panels();'
        'for (var i = 0; i < ps.length; i++) {'
        '  var p = ps[i];'
        '  var ws = p.widgets();'
        '  var names = [];'
        '  for (var j = 0; j < ws.length; j++) names.push(ws[j].type);'
        '  lines.push("Painel " + (p.location || i) + ": " + (names.join(", ") || "vazio"));'
        '}'
        'var ds = desktops();'
        'for (var i = 0; i < ds.length; i++) {'
        '  var d = ds[i];'
        '  var ws = d.widgets();'
        '  var names = [];'
        '  for (var j = 0; j < ws.length; j++) names.push(ws[j].type);'
        '  lines.push("Tela " + d.screen + " (wallpaper " + d.wallpaperPlugin + "): " + (names.join(", ") || "sem applets soltos"));'
        '}'
        'print(lines.join("\\n"));'
    )
    out = _eval_plasma(js)
    return out or 'Nenhum painel ou widget listado.'


# -- Foco / Não Perturbe & Pomodoro -----------------------------------------------------------


def _foco_script() -> Path:
    return WALLPAPER_DIR / 'code' / 'foco.py'


def _run_foco(flag: str) -> dict:
    script = _foco_script()
    if not script.is_file():
        return {'ok': False, 'erro': 'foco.py não encontrado'}
    try:
        res = subprocess.run(
            ['python3', '-I', str(script), flag],
            capture_output=True, text=True, timeout=5, check=False,
        )
        return json.loads(res.stdout.strip() or '{}')
    except (OSError, subprocess.SubprocessError, ValueError):
        return {'ok': False, 'erro': 'falha ao consultar foco.py'}


def _read_pomodoro_state() -> dict | None:
    try:
        data = json.loads(POMODORO_STATE_FILE.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _onoff(flag: object) -> str:
    return 'ligado' if bool(flag) else 'desligado'


def desktop_widgets(action: str, widget: str | None = None, settings: dict | str | None = None) -> str:
    """Consulta, liga/desliga e configura widgets e efeitos da área de trabalho do KDE Plasma."""
    act = _norm(action)
    if act == 'list_plasma':
        return list_plasma_widgets()

    if act == 'status':
        cfg = read_wallpaper_config(_SUMMARY_KEYS)
        pomo = _read_pomodoro_state()
        foco = _run_foco('--status')
        dnd_active = bool(foco.get('active') or foco.get('dbus_inhibited'))

        if widget and _norm(widget):
            keys, dnd_req = _resolve_widget_targets(widget)
            parts = [f'{_WIDGET_LABELS.get(k, k)}: {_onoff(cfg.get(k))}' for k in keys if k in cfg]
            if dnd_req:
                parts.append(f'Modo Foco / Não Perturbe: {_onoff(dnd_active)}')
            return '; '.join(parts) + '.' if parts else f'Widget "{widget}" não reconhecido.'

        city = str(cfg.get('WeatherCity') or '').strip() or 'automática'
        w_prov = str(cfg.get('WeatherProvider') or 'consenso').strip() or 'consenso'
        w_snap = _read_weather_snapshot(city, w_prov)
        w_extra = ''
        if w_snap:
            w_extra = f', leitura: {w_snap.get("temp")}°C ({w_snap.get("desc")}) via {w_snap.get("fonte")}'
        pl = str(cfg.get('MusicPlaylist') or '').strip() or 'todas as músicas'
        pomo_txt = ''
        if pomo:
            phase = {'focus': 'foco', 'short': 'pausa curta', 'long': 'pausa longa'}.get(pomo.get('phase'), 'foco')
            rem_min = max(0, round(float(pomo.get('remainingMs') or 0) / 60000))
            pomo_txt = f' ({phase}, {"rodando" if pomo.get("running") else "pausado"}, {rem_min} min restantes, {pomo.get("completedToday", 0)} hoje)'
        lines = [
            f'Relógio: {_onoff(cfg["ShowClock"])} (tamanho {cfg["ClockSize"]}px) | Clima: {_onoff(cfg["ClockShowWeather"])} (cidade: {city}, provedor: {w_prov}{w_extra})',
            f'Player de música: {_onoff(cfg["ShowPlayer"])} ({cfg["PlayerStyle"]}), playlist "{pl}", volume {cfg["MusicVolume"]}%, visualizador {_onoff(cfg["ShowVisualizer"])}, letras {_onoff(cfg["ShowLyrics"])}, equalizador {_onoff(cfg["EqEnabled"])} ({cfg["EqPreset"]})',
            f'Pomodoro: {_onoff(cfg["ShowPomodoro"])}{pomo_txt} | Ruído branco: {_onoff(cfg["PomodoroWhiteNoise"])} ({cfg["PomodoroNoiseType"]}, {cfg["PomodoroNoiseVolume"]}%) | Não Perturbe: {_onoff(dnd_active)}',
            f'Cartão do sistema: {_onoff(cfg["ShowStats"])} ({cfg["StatsStyle"]}) | Painel de agentes de IA: {_onoff(cfg["ShowAgents"])} ({cfg["AgentsStyle"]})',
            f'Efeitos: chuva {_onoff(cfg["Rain"])}, vinheta {_onoff(cfg["Vignette"])}, luz ambiente {_onoff(cfg["TimeTint"])}, granulado {_onoff(cfg["Grain"])}, luz reativa {_onoff(cfg["MusicReactive"])}, cor {cfg["AccentColor"]}',
        ]
        return '\n'.join(lines)

    if act in ('enable', 'disable', 'toggle'):
        if not widget or not str(widget).strip():
            raise DesktopWidgetError('Informe qual widget ativar, desativar ou alternar.')
        keys, dnd_req = _resolve_widget_targets(widget)
        if not keys and not dnd_req:
            raise DesktopWidgetError(f'Widget não reconhecido: {widget}')

        msgs: list[str] = []
        if dnd_req:
            if act == 'toggle':
                cur_foco = _run_foco('--status')
                active = bool(cur_foco.get('active') or cur_foco.get('dbus_inhibited'))
                flag = '--disable' if active else '--enable'
            else:
                flag = '--enable' if act == 'enable' else '--disable'
            res_foco = _run_foco(flag)
            msgs.append(f'Modo Foco / Não Perturbe {_onoff(bool(res_foco.get("active") or flag == "--enable"))}')

        if keys:
            updates: dict[str, object] = {}
            if act == 'toggle':
                cur = read_wallpaper_config(keys)
                for k in keys:
                    updates[k] = not bool(cur.get(k))
            else:
                val = act == 'enable'
                for k in keys:
                    updates[k] = val
            # Ao ligar clima/visualizador/letras, garante que o widget pai fique visível quando pedido
            if updates.get('ClockShowWeather') is True and 'ShowClock' not in updates:
                if not read_wallpaper_config(['ShowClock']).get('ShowClock'):
                    updates['ShowClock'] = True
            applied = write_wallpaper_config(updates)
            for k in keys:
                msgs.append(f'{_WIDGET_LABELS.get(k, k)} {_onoff(applied[k])}')
        return '; '.join(msgs) + '.'

    if act == 'configure':
        raw_settings: dict = {}
        if isinstance(settings, dict):
            raw_settings = settings
        elif isinstance(settings, str) and settings.strip():
            try:
                loaded = json.loads(settings)
                if not isinstance(loaded, dict):
                    raise DesktopWidgetError('settings precisa ser um objeto JSON.')
                raw_settings = loaded
            except ValueError as exc:
                raise DesktopWidgetError('JSON inválido em settings.') from exc
        else:
            raise DesktopWidgetError('Informe settings em JSON com os ajustes desejados.')

        updates: dict[str, object] = {}
        for k, v in raw_settings.items():
            resolved_key = _resolve_setting_key(k)
            if resolved_key == 'EqPreset' and isinstance(v, bool):
                updates['EqEnabled'] = v
                continue
            if resolved_key == 'EqPreset':
                p_norm = _norm(str(v))
                if p_norm in ('off', 'desligar', 'desligado', 'false'):
                    updates['EqEnabled'] = False
                    continue
                updates['EqPreset'] = p_norm
                if p_norm in EQ_PRESETS:
                    updates['EqBands'] = EQ_PRESETS[p_norm]
                    if 'EqEnabled' not in updates:
                        updates['EqEnabled'] = p_norm != 'padrao'
                continue
            updates[resolved_key] = v
        if not updates:
            raise DesktopWidgetError('Nenhum ajuste válido informado.')
        applied = write_wallpaper_config(updates)
        summary = ', '.join(f'{k}={v}' for k, v in applied.items())
        return f'Ajustes aplicados: {summary}.'

    raise DesktopWidgetError(f'Ação desconhecida para widgets: {action}')


def _resolve_widget_targets(raw: str) -> tuple[list[str], bool]:
    tokens = [t.strip() for t in re.split(r'[,;]+|\be\b', str(raw)) if t.strip()]
    keys: list[str] = []
    dnd = False
    for tok in tokens:
        nt = _norm(tok)
        if nt in _DND_ALIASES:
            dnd = True
            continue
        if nt in _WIDGET_ALIASES:
            for k in _WIDGET_ALIASES[nt]:
                if k not in keys:
                    keys.append(k)
            continue
        exact_ci = _SCHEMA_CI.get(nt)
        if exact_ci and WIDGET_SCHEMA[exact_ci][0] is bool:
            if exact_ci not in keys:
                keys.append(exact_ci)
            continue
        best = difflib.get_close_matches(nt, list(_WIDGET_ALIASES) + list(_DND_ALIASES), n=1, cutoff=0.72)
        if best:
            if best[0] in _DND_ALIASES:
                dnd = True
            else:
                for k in _WIDGET_ALIASES[best[0]]:
                    if k not in keys:
                        keys.append(k)
    return keys, dnd


def _resolve_setting_key(raw_key: str) -> str:
    nk = _norm(raw_key)
    if nk in _SETTING_ALIASES:
        return _SETTING_ALIASES[nk]
    nk_under = nk.replace(' ', '_')
    if nk_under in _SETTING_ALIASES:
        return _SETTING_ALIASES[nk_under]
    if nk in _SCHEMA_CI:
        return _SCHEMA_CI[nk]
    best = difflib.get_close_matches(nk, list(_SETTING_ALIASES) + list(_SCHEMA_CI), n=1, cutoff=0.78)
    if best:
        return _SETTING_ALIASES.get(best[0]) or _SCHEMA_CI[best[0]]
    raise DesktopWidgetError(f'Configuração desconhecida: {raw_key}')


# -- Música do Widget da Área de Trabalho (MPRIS2 + Biblioteca Local) -------------------------


@dataclass
class Track:
    path: Path
    uri: str
    name: str
    playlist: str
    title: str = ''
    artist: str = ''
    album: str = ''
    duration: float = 0.0
    lufs: float | None = None
    favorite: bool = False

    def payload(self) -> dict[str, object]:
        return {'url': self.uri, 'name': self.name, 'lufs': self.lufs}


def path_to_wallpaper_url(path: Path) -> str:
    """Codifica Path exatamente como DesktopLayer.qml (`encodeURIComponent` por segmento)."""
    parts = str(path.resolve()).split('/')
    return 'file://' + '/'.join(urllib.parse.quote(seg, safe="-_.!~*'()") for seg in parts)


def _wallpaper_url_to_path(url: str) -> Path | None:
    if not url or not url.startswith('file://'):
        return None
    parsed = urllib.parse.urlparse(url)
    p = Path(urllib.parse.unquote(parsed.path))
    return p if p.exists() else None


def _load_json_dict(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def get_music_folder() -> Path:
    try:
        folder = str(read_wallpaper_config(['MusicFolder']).get('MusicFolder') or '')
    except DesktopWidgetError:
        folder = ''
    if folder.startswith('file://'):
        folder = urllib.parse.unquote(urllib.parse.urlparse(folder).path)
    p = Path(folder).expanduser() if folder else DEFAULT_MUSIC_DIR
    return p if p.is_dir() else DEFAULT_MUSIC_DIR


def _build_track(path: Path, playlist: str, tags_cache: dict, favorites: dict) -> Track:
    key = str(path.resolve())
    entry = tags_cache.get(key) or tags_cache.get(str(path)) or {}
    tdict = entry.get('tags') if isinstance(entry.get('tags'), dict) else {}
    title = str(tdict.get('title') or '').strip()
    artist = str(tdict.get('artist') or '').strip()
    album = str(tdict.get('album') or '').strip()
    dur = float(entry.get('duration') or 0.0)
    raw_lufs = entry.get('lufs')
    lufs = float(raw_lufs) if isinstance(raw_lufs, (int, float)) else None
    fav_val = favorites.get(key)
    if fav_val is None:
        fav_val = favorites.get(str(path))
    is_fav = bool(fav_val) if fav_val is not None else (str(tdict.get('wp_favorite') or '') == '1')
    return Track(
        path=path,
        uri=path_to_wallpaper_url(path),
        name=path.stem,
        playlist=playlist,
        title=title,
        artist=artist,
        album=album,
        duration=dur,
        lufs=lufs,
        favorite=is_fav,
    )


def scan_music_library(
    music_dir: Path | None = None,
    *,
    tags_file: Path | None = None,
    favorites_file: Path | None = None,
) -> dict[str, object]:
    base = Path(music_dir) if music_dir is not None else get_music_folder()
    tags_cache = _load_json_dict(tags_file or TAGS_CACHE_FILE)
    favorites = _load_json_dict(favorites_file or FAVORITES_FILE)
    playlists: dict[str, list[Track]] = {}
    root_tracks: list[Track] = []
    all_tracks: list[Track] = []
    if not base.is_dir():
        return {'dir': base, 'playlists': playlists, 'root_tracks': root_tracks, 'all_tracks': all_tracks, 'favorites': []}

    for entry in sorted(base.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith('.'):
            continue
        if entry.is_dir():
            items: list[Track] = []
            for f in sorted(entry.rglob('*'), key=lambda p: p.name.lower()):
                if f.is_file() and f.suffix.lower() in AUDIO_EXTS and not f.name.startswith('.'):
                    tr = _build_track(f, entry.name, tags_cache, favorites)
                    items.append(tr)
                    all_tracks.append(tr)
            if items:
                playlists[entry.name] = items
        elif entry.is_file() and entry.suffix.lower() in AUDIO_EXTS:
            tr = _build_track(entry, '', tags_cache, favorites)
            root_tracks.append(tr)
            all_tracks.append(tr)

    favs = [t for t in all_tracks if t.favorite]
    return {'dir': base, 'playlists': playlists, 'root_tracks': root_tracks, 'all_tracks': all_tracks, 'favorites': favs}


def _playerctl(*args: str, timeout: float = 4.0) -> str:
    if not shutil.which('playerctl'):
        raise DesktopWidgetError('playerctl não está instalado.')
    res = subprocess.run(
        ['playerctl', '-p', MPRIS_PLAYER, *args],
        capture_output=True, text=True, timeout=timeout, check=False,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        raise DesktopWidgetError(err or 'Player do papel de parede não respondeu.')
    return res.stdout.strip()


def _mpris_http(path: str, payload: dict | None = None, timeout: float = 1.5) -> dict:
    info = _load_json_dict(MPRIS_STATE_FILE)
    port = info.get('port')
    token = str(info.get('token') or '')
    if not port or not token:
        raise DesktopWidgetError('Serviço MPRIS do wallpaper indisponível.')
    method = 'POST' if payload is not None else 'GET'
    data = json.dumps(payload).encode('utf-8') if payload is not None else None
    req = urllib.request.Request(
        f'http://127.0.0.1:{int(port)}{path}',
        data=data,
        method=method,
        headers={'X-Token': token, 'Content-Type': 'application/json'},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except (OSError, urllib.error.URLError, ValueError) as exc:
        raise DesktopWidgetError(f'Falha na ponte MPRIS: {exc}') from exc


def _ensure_mpris_ready(wait_s: float = 2.5) -> None:
    cfg = read_wallpaper_config(['MprisEnabled'])
    if not cfg.get('MprisEnabled'):
        write_wallpaper_config({'MprisEnabled': True})
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            res = _mpris_http('/health', timeout=0.8)
            if res.get('ok'):
                return
        except DesktopWidgetError:
            pass
        time.sleep(0.15)


def _get_player_state() -> dict:
    try:
        res = _mpris_http('/state', timeout=1.2)
        if res.get('ok') and isinstance(res.get('state'), dict):
            return res['state']
    except DesktopWidgetError:
        pass
    try:
        st = _playerctl('status', timeout=1.5)
        url = _playerctl('metadata', '--format', '{{xesam:url}}', timeout=1.5)
        title = _playerctl('metadata', '--format', '{{title}}', timeout=1.5)
        artist = _playerctl('metadata', '--format', '{{artist}}', timeout=1.5)
        return {
            'playing': st.lower() == 'playing',
            'status': st,
            'url': url,
            'title': title,
            'artist': artist,
            'current_pos': 0.0,
            'dur': 0.0,
        }
    except DesktopWidgetError:
        return {}


def _send_player_cmd(cmd: str, arg: object = None) -> None:
    try:
        res = _mpris_http('/command', {'cmd': cmd, 'arg': arg}, timeout=1.5)
        if res.get('ok'):
            return
    except DesktopWidgetError:
        pass
    # Fallback via playerctl quando HTTP direto não responder
    if cmd == 'playUrl' and isinstance(arg, dict) and arg.get('url'):
        _playerctl('open', str(arg['url']))
        return
    pctl_map = {
        'play': 'play',
        'pause': 'pause',
        'toggle': 'play-pause',
        'stop': 'stop',
        'next': 'next',
        'prev': 'previous',
    }
    if cmd in pctl_map:
        _playerctl(pctl_map[cmd])
        return
    raise DesktopWidgetError(f'Não foi possível enviar o comando "{cmd}" ao player.')


def _wait_player_state(predicate, timeout: float = 2.0, interval: float = 0.12) -> dict:
    deadline = time.monotonic() + timeout
    last: dict = {}
    while True:
        last = _get_player_state()
        if last and predicate(last):
            return last
        if time.monotonic() >= deadline:
            return last
        time.sleep(interval)


def _format_state_track(st: dict, fallback: str = '') -> str:
    artist = str(st.get('artist') or '').strip()
    title = str(st.get('title') or '').strip()
    if artist and title:
        return f'{artist} — {title}'
    if title:
        return title
    url = str(st.get('url') or '').strip()
    if url.startswith('file://'):
        return Path(urllib.parse.unquote(urllib.parse.urlparse(url).path)).stem
    return fallback


def _fmt_mmss(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f'{h}:{m:02d}:{s:02d}' if h else f'{m}:{s:02d}'


def _match_playlist(query: str, playlists: dict[str, list[Track]]) -> tuple[str, str]:
    """Retorna (config_value, label_legivel)."""
    nq = _norm(query)
    if nq in ('todas', 'todas as musicas', 'geral', 'tudo', 'all'):
        return '', 'todas as músicas'
    if nq in ('favoritas', 'favorita', 'curtidas'):
        return '__favoritas__', 'Favoritas'
    names = list(playlists.keys())
    for n in names:
        if _norm(n) == nq:
            return n, n
    subs = [n for n in names if nq in _norm(n) or _norm(n) in nq]
    if len(subs) == 1:
        return subs[0], subs[0]
    scored = sorted(
        ((difflib.SequenceMatcher(None, nq, _norm(n)).ratio(), n) for n in names),
        reverse=True,
    )
    if scored and scored[0][0] >= 0.45:
        return scored[0][1], scored[0][1]
    avail = ', '.join(names) or 'nenhuma'
    raise DesktopWidgetError(f'Não encontrei a playlist "{query}". Disponíveis: {avail}.')


def _match_track(query: str, tracks: list[Track], preferred_playlist: str = '') -> Track:
    if not tracks:
        raise DesktopWidgetError('Nenhuma música encontrada na pasta configurada.')
    nq = _norm(query)
    qtokens = [t for t in nq.split() if len(t) > 1]
    best_track: Track | None = None
    best_score = 0.0
    for tr in tracks:
        candidates = [
            _norm(tr.name),
            _norm(tr.title),
            _norm(f'{tr.artist} {tr.title}'.strip()),
            _norm(tr.album),
        ]
        candidates = [c for c in candidates if c]
        if any(c == nq for c in candidates[:3]):
            return tr
        score = max((difflib.SequenceMatcher(None, nq, c).ratio() for c in candidates), default=0.0)
        for c in candidates:
            if nq in c:
                score = max(score, 0.91)
            elif qtokens:
                hits = sum(1 for tok in qtokens if tok in c)
                if hits:
                    score = max(score, 0.55 + 0.35 * (hits / len(qtokens)))
        if preferred_playlist and _norm(tr.playlist) == _norm(preferred_playlist):
            score += 0.06
        if score > best_score:
            best_score = score
            best_track = tr
    if best_track is not None and best_score >= 0.45:
        return best_track
    raise DesktopWidgetError(f'Não encontrei a música "{query}" na biblioteca da área de trabalho.')


def _parse_seek_arg(position: str, dur: float) -> tuple[str, float, str]:
    raw = str(position or '').strip()
    if not raw:
        raise DesktopWidgetError('Informe a posição (ex.: "+30", "-15", "1:30", "50%").')
    if raw.endswith('%'):
        try:
            pct = float(raw[:-1].replace(',', '.'))
        except ValueError as exc:
            raise DesktopWidgetError(f'Porcentagem inválida: {raw!r}') from exc
        frac = max(0.0, min(1.0, pct / 100.0))
        return 'seek', frac, f'{round(frac * 100)}%'
    if raw[0] in '+-':
        try:
            delta = float(raw.replace(',', '.'))
        except ValueError as exc:
            raise DesktopWidgetError(f'Deslocamento inválido: {raw!r}') from exc
        return 'seekOffset', delta, f'{delta:+.0f}s'
    if ':' in raw:
        parts = raw.split(':')
        if not 2 <= len(parts) <= 3 or not all(p.isdigit() for p in parts):
            raise DesktopWidgetError(f'Tempo inválido: {raw!r}')
        secs = 0.0
        for p in parts:
            secs = secs * 60 + int(p)
        if dur > 0:
            secs = min(dur, secs)
        return 'setPos', max(0.0, secs), _fmt_mmss(secs)
    try:
        secs = float(raw.replace(',', '.'))
    except ValueError as exc:
        raise DesktopWidgetError(f'Posição inválida: {raw!r}') from exc
    if dur > 0:
        secs = min(dur, secs)
    return 'setPos', max(0.0, secs), _fmt_mmss(secs)


def _organizar_script() -> Path:
    return WALLPAPER_DIR / 'code' / 'organizar.py'


def _set_favorite_track(track_path: Path, value: bool) -> dict:
    script = _organizar_script()
    if not script.is_file():
        raise DesktopWidgetError('organizar.py não encontrado para favoritar.')
    res = subprocess.run(
        ['python3', '-I', str(script), 'favoritar', str(track_path), '--valor', '1' if value else '0'],
        capture_output=True, text=True, timeout=5, check=False,
    )
    try:
        data = json.loads(res.stdout.strip() or '{}')
    except ValueError as exc:
        raise DesktopWidgetError('Resposta inválida ao atualizar favorita.') from exc
    if not data.get('ok'):
        raise DesktopWidgetError(str(data.get('erro') or 'Não foi possível atualizar favorita.'))
    return data


def wallpaper_music(
    action: str,
    query: str | None = None,
    playlist: str | None = None,
    volume: int | None = None,
    shuffle: bool | None = None,
    repeat: str | int | None = None,
    preset: str | None = None,
    position: str | None = None,
    seconds: int | None = None,
    music_dir: Path | None = None,
) -> str:
    """Controla e toca músicas no widget de música da área de trabalho com verificação em malha fechada."""
    act = _norm(action)

    if act == 'status':
        cfg = read_wallpaper_config([
            'ShowPlayer', 'MusicPlaylist', 'MusicVolume', 'Shuffle', 'RepeatCount', 'EqEnabled', 'EqPreset',
        ])
        st = _get_player_state()
        status_label = str(st.get('status') or ('Playing' if st.get('playing') else 'Stopped'))
        track_name = _format_state_track(st)
        pos_s = float(st.get('current_pos') or st.get('pos') or 0.0)
        dur_s = float(st.get('dur') or 0.0)
        time_part = f' ({_fmt_mmss(pos_s)} / {_fmt_mmss(dur_s)})' if dur_s > 0 else ''
        pl = str(cfg.get('MusicPlaylist') or '') or 'todas as músicas'
        rep = int(cfg.get('RepeatCount') or 0)
        rep_txt = 'repetir faixa' if rep < 0 else (f'repetir {rep}x' if rep > 0 else 'sem repetição')
        track_part = f' — {track_name}{time_part}' if track_name else ''
        return (
            f'Player: {status_label}{track_part}. Playlist "{pl}", volume {cfg["MusicVolume"]}%, '
            f'aleatório {"ligado" if cfg["Shuffle"] else "desligado"}, {rep_txt}, '
            f'equalizador {"ligado (" + str(cfg["EqPreset"]) + ")" if cfg["EqEnabled"] else "desligado"}, '
            f'widget {"visível" if cfg["ShowPlayer"] else "oculto"}.'
        )

    if act == 'list':
        lib = scan_music_library(music_dir)
        pls: dict[str, list[Track]] = lib['playlists']  # type: ignore[assignment]
        all_tracks: list[Track] = lib['all_tracks']  # type: ignore[assignment]
        favs: list[Track] = lib['favorites']  # type: ignore[assignment]
        if playlist:
            cfg_val, label = _match_playlist(playlist, pls)
            subset = all_tracks if not cfg_val else (favs if cfg_val == '__favoritas__' else pls.get(cfg_val, []))
            names = [t.name for t in subset[:30]]
            extra = f' (e mais {len(subset) - 30})' if len(subset) > 30 else ''
            return f'Playlist "{label}" ({len(subset)} faixas): ' + '; '.join(names) + extra + '.'
        if query:
            nq = _norm(query)
            matches = [
                t for t in all_tracks
                if nq in _norm(t.name) or nq in _norm(t.title) or nq in _norm(t.artist) or nq in _norm(t.playlist)
            ]
            if not matches:
                return f'Nenhuma faixa encontrada para "{query}".'
            return f'{len(matches)} faixa(s) encontrada(s): ' + '; '.join(
                f'{t.name} [{t.playlist or "raiz"}]' for t in matches[:25]
            ) + '.'
        pl_summary = [f'{name} ({len(items)})' for name, items in pls.items()]
        if favs:
            pl_summary.append(f'Favoritas ({len(favs)})')
        return (
            f'{len(all_tracks)} músicas em {lib["dir"]}. '
            f'Playlists: {", ".join(pl_summary) or "nenhuma"}.'
        )

    if act in ('pause', 'stop'):
        _ensure_mpris_ready()
        _send_player_cmd(act)
        _wait_player_state(lambda s: not s.get('playing'), timeout=1.0)
        return 'Música pausada.' if act == 'pause' else 'Reprodução parada.'

    if act == 'toggle':
        _ensure_mpris_ready()
        before = _get_player_state()
        was_playing = bool(before.get('playing'))
        if not was_playing and not before.get('url'):
            _send_player_cmd('playFromPlaylist')
        else:
            _send_player_cmd('toggle')
        after = _wait_player_state(lambda s: bool(s.get('playing')) != was_playing, timeout=1.3)
        track_lbl = _format_state_track(after)
        if after.get('playing'):
            return f'Tocando {track_lbl}.' if track_lbl else 'Tocando música na área de trabalho.'
        return f'Pausado ({track_lbl}).' if track_lbl else 'Música pausada.'

    if act in ('next', 'previous'):
        _ensure_mpris_ready()
        before = _get_player_state()
        before_url = str(before.get('url') or '')
        before_pos = float(before.get('current_pos') or before.get('pos') or 0.0)
        cmd = 'prev' if act == 'previous' else 'next'
        _send_player_cmd(cmd)
        after = _wait_player_state(
            lambda s: (
                (str(s.get('url') or '') != before_url and bool(s.get('url')))
                or (act == 'previous' and before_pos > 4.0 and float(s.get('current_pos') or 0.0) < 3.5)
            ),
            timeout=1.8,
        )
        track_lbl = _format_state_track(after)
        prefix = 'Próxima música' if act == 'next' else 'Música anterior'
        return f'{prefix}: {track_lbl}.' if track_lbl else f'{prefix}.'

    if act == 'play':
        if query and str(query).strip():
            return wallpaper_music('play_track', query=query, playlist=playlist, music_dir=music_dir)
        if playlist and str(playlist).strip():
            return wallpaper_music('play_playlist', playlist=playlist, music_dir=music_dir)
        _ensure_mpris_ready()
        before = _get_player_state()
        _send_player_cmd('play' if before.get('url') else 'playFromPlaylist')
        after = _wait_player_state(lambda s: bool(s.get('playing')), timeout=1.2)
        if not after.get('playing'):
            _send_player_cmd('playFromPlaylist')
            after = _wait_player_state(lambda s: bool(s.get('playing')), timeout=1.2)
        track_lbl = _format_state_track(after)
        return f'Tocando {track_lbl}.' if track_lbl else 'Tocando música na área de trabalho.'

    if act == 'play_playlist':
        target_q = (playlist or query or '').strip()
        if not target_q:
            raise DesktopWidgetError('Informe o nome da playlist.')
        lib = scan_music_library(music_dir)
        pls: dict[str, list[Track]] = lib['playlists']  # type: ignore[assignment]
        all_tracks: list[Track] = lib['all_tracks']  # type: ignore[assignment]
        favs: list[Track] = lib['favorites']  # type: ignore[assignment]
        cfg_val, label = _match_playlist(target_q, pls)

        if cfg_val == '__favoritas__':
            target_tracks = favs
            if not target_tracks:
                raise DesktopWidgetError('Nenhuma música marcada como favorita ainda.')
        elif cfg_val == '':
            target_tracks = all_tracks
        else:
            target_tracks = pls.get(cfg_val, [])
        if not target_tracks:
            raise DesktopWidgetError(f'A playlist "{label}" está vazia.')
        target_urls = {t.uri for t in target_tracks}

        cur_cfg = read_wallpaper_config(['MusicPlaylist', 'ShowPlayer', 'MprisEnabled', 'Shuffle'])
        updates: dict[str, object] = {}
        need_mpris_wait = not bool(cur_cfg.get('MprisEnabled'))
        if need_mpris_wait:
            updates['MprisEnabled'] = True
        if not cur_cfg.get('ShowPlayer'):
            updates['ShowPlayer'] = True
        same_pl = str(cur_cfg.get('MusicPlaylist') or '') == cfg_val
        if not same_pl:
            updates['MusicPlaylist'] = cfg_val
        if updates:
            write_wallpaper_config(updates)
        if need_mpris_wait:
            _ensure_mpris_ready()
        if not same_pl:
            time.sleep(0.28)

        cur_state = _get_player_state()
        if not cur_state.get('playing') or cur_state.get('url') not in target_urls:
            _send_player_cmd('playFromPlaylist')
        verified = _wait_player_state(
            lambda s: bool(s.get('playing')) and s.get('url') in target_urls,
            timeout=1.2,
        )
        if not (verified.get('playing') and verified.get('url') in target_urls):
            chosen = random.choice(target_tracks) if cur_cfg.get('Shuffle') else target_tracks[0]
            _send_player_cmd('playUrl', chosen.payload())
            verified = _wait_player_state(
                lambda s: bool(s.get('playing')) and s.get('url') == chosen.uri,
                timeout=1.5,
            )

        if not (verified.get('playing') and (not target_urls or verified.get('url') in target_urls)):
            raise DesktopWidgetError(f'A playlist "{label}" foi selecionada, mas o player não confirmou reprodução.')

        track_lbl = _format_state_track(verified)
        return f'Tocando a playlist "{label}": {track_lbl}.' if track_lbl else f'Tocando a playlist "{label}".'

    if act in ('next_playlist', 'previous_playlist'):
        lib = scan_music_library(music_dir)
        pls: dict[str, list[Track]] = lib['playlists']  # type: ignore[assignment]
        favs: list[Track] = lib['favorites']  # type: ignore[assignment]
        order: list[str] = [''] + (['__favoritas__'] if favs else []) + sorted(pls.keys(), key=lambda n: n.lower())
        cur_pl = str(read_wallpaper_config(['MusicPlaylist']).get('MusicPlaylist') or '')
        idx = order.index(cur_pl) if cur_pl in order else 0
        step = 1 if act == 'next_playlist' else -1
        nxt = order[(idx + step) % len(order)]
        pl_arg = 'todas' if nxt == '' else ('favoritas' if nxt == '__favoritas__' else nxt)
        return wallpaper_music('play_playlist', playlist=pl_arg, music_dir=music_dir)

    if act == 'play_track':
        q = (query or '').strip()
        if not q:
            raise DesktopWidgetError('Informe o nome da música.')
        lib = scan_music_library(music_dir)
        all_tracks: list[Track] = lib['all_tracks']  # type: ignore[assignment]
        pref_pl = ''
        if playlist:
            try:
                pref_pl, _ = _match_playlist(playlist, lib['playlists'])  # type: ignore[arg-type]
            except DesktopWidgetError:
                pref_pl = ''
        tr = _match_track(q, all_tracks, preferred_playlist=pref_pl)

        cur_cfg = read_wallpaper_config(['MusicPlaylist', 'ShowPlayer', 'MprisEnabled'])
        updates: dict[str, object] = {}
        need_mpris_wait = not bool(cur_cfg.get('MprisEnabled'))
        if need_mpris_wait:
            updates['MprisEnabled'] = True
        if not cur_cfg.get('ShowPlayer'):
            updates['ShowPlayer'] = True
        pl_changed = bool(tr.playlist) and str(cur_cfg.get('MusicPlaylist') or '') != tr.playlist
        if pl_changed:
            updates['MusicPlaylist'] = tr.playlist
        if updates:
            write_wallpaper_config(updates)
        if need_mpris_wait:
            _ensure_mpris_ready()
        if pl_changed:
            time.sleep(0.28)

        _send_player_cmd('playUrl', tr.payload())
        verified = _wait_player_state(
            lambda s: bool(s.get('playing')) and s.get('url') == tr.uri,
            timeout=1.2,
        )
        if not (verified.get('playing') and verified.get('url') == tr.uri):
            _send_player_cmd('playUrl', tr.payload())
            verified = _wait_player_state(
                lambda s: bool(s.get('playing')) and s.get('url') == tr.uri,
                timeout=1.5,
            )
        if not (verified.get('playing') and verified.get('url') == tr.uri):
            raise DesktopWidgetError(f'Não consegui confirmar a reprodução de "{tr.name}".')

        pl_info = f' (playlist {tr.playlist})' if tr.playlist else ''
        label = _format_state_track(verified, fallback=tr.name)
        return f'Tocando "{label}"{pl_info}.'

    if act in ('queue_next', 'queue_add'):
        q = (query or '').strip()
        if not q:
            raise DesktopWidgetError('Informe qual música colocar na fila.')
        lib = scan_music_library(music_dir)
        all_tracks: list[Track] = lib['all_tracks']  # type: ignore[assignment]
        tr = _match_track(q, all_tracks, preferred_playlist=(playlist or ''))
        _ensure_mpris_ready()
        cmd = 'enqueueNext' if act == 'queue_next' else 'enqueueEnd'
        _send_player_cmd(cmd, tr.payload())
        pos_txt = 'para tocar a seguir' if act == 'queue_next' else 'no fim da fila'
        return f'"{tr.name}" adicionada {pos_txt}.'

    if act == 'queue_clear':
        _ensure_mpris_ready()
        _send_player_cmd('clearQueue')
        return 'Fila de reprodução limpa.'

    if act == 'seek':
        pos_raw = str(position or query or '').strip()
        _ensure_mpris_ready()
        st = _get_player_state()
        dur = float(st.get('dur') or 0.0)
        cmd, val, desc = _parse_seek_arg(pos_raw, dur)
        _send_player_cmd(cmd, val)
        time.sleep(0.18)
        after = _get_player_state()
        now_pos = float(after.get('current_pos') or after.get('pos') or 0.0)
        if dur > 0:
            return f'Posição ajustada ({desc}): {_fmt_mmss(now_pos)} / {_fmt_mmss(dur)}.'
        return f'Posição ajustada ({desc}).'

    if act == 'sleep_fade':
        _ensure_mpris_ready()
        secs = max(1, min(600, int(seconds if seconds is not None else 12)))
        _send_player_cmd('sleepFade', secs)
        return f'Fade-out suave iniciado ({secs} s).'

    if act in ('favorite', 'unfavorite'):
        want = act == 'favorite'
        lib = scan_music_library(music_dir)
        all_tracks: list[Track] = lib['all_tracks']  # type: ignore[assignment]
        tr: Track | None = None
        if query and str(query).strip():
            tr = _match_track(query, all_tracks, preferred_playlist=(playlist or ''))
        else:
            st = _get_player_state()
            cur_url = str(st.get('url') or '')
            tr = next((t for t in all_tracks if t.uri == cur_url), None)
            if tr is None and cur_url:
                p = _wallpaper_url_to_path(cur_url)
                if p is not None:
                    _set_favorite_track(p, want)
                    return f'"{p.stem}" {"adicionada às favoritas" if want else "removida das favoritas"}.'
        if tr is None:
            raise DesktopWidgetError('Nenhuma música tocando ou informada para favoritar.')
        _set_favorite_track(tr.path, want)
        return f'"{tr.name}" {"adicionada às favoritas" if want else "removida das favoritas"}.'

    if act == 'volume':
        if volume is None and query and str(query).strip():
            cur_vol = int(read_wallpaper_config(['MusicVolume']).get('MusicVolume') or 60)
            qraw = str(query).strip().rstrip('%')
            qn = _norm(qraw)
            if qn in ('up', 'subir', 'aumentar', 'mais'):
                volume = min(100, cur_vol + 10)
            elif qn in ('down', 'descer', 'baixar', 'diminuir', 'menos'):
                volume = max(0, cur_vol - 10)
            elif qraw[0] in '+-':
                try:
                    volume = max(0, min(100, cur_vol + int(qraw)))
                except ValueError as exc:
                    raise DesktopWidgetError(f'Volume inválido: {query!r}') from exc
            else:
                try:
                    volume = int(qraw)
                except ValueError as exc:
                    raise DesktopWidgetError(f'Volume inválido: {query!r}') from exc
        if volume is None:
            raise DesktopWidgetError('Informe o volume (0 a 100).')
        applied = write_wallpaper_config({'MusicVolume': volume})
        return f'Volume do player da área de trabalho em {applied["MusicVolume"]}%.'

    if act == 'shuffle':
        if shuffle is None:
            cur = bool(read_wallpaper_config(['Shuffle']).get('Shuffle'))
            target = not cur
        else:
            target = _parse_bool(shuffle)
        write_wallpaper_config({'Shuffle': target})
        return f'Modo aleatório {"ligado" if target else "desligado"}.'

    if act == 'repeat':
        if repeat is None:
            cur = int(read_wallpaper_config(['RepeatCount']).get('RepeatCount') or 0)
            target_rep = -1 if cur == 0 else 0
        elif isinstance(repeat, bool):
            target_rep = -1 if repeat else 0
        else:
            rn = _norm(str(repeat))
            if rn in ('off', 'nao', 'desligado', 'none', '0'):
                target_rep = 0
            elif rn in ('track', 'loop', 'sempre', 'infinito', 'on', 'sim', '-1'):
                target_rep = -1
            else:
                try:
                    target_rep = int(rn)
                except ValueError as exc:
                    raise DesktopWidgetError(f'Valor de repetição inválido: {repeat!r}') from exc
        applied = write_wallpaper_config({'RepeatCount': target_rep})
        val = int(applied['RepeatCount'])  # type: ignore[arg-type]
        if val < 0:
            return 'Repetição da faixa atual ligada (contínua).'
        if val == 0:
            return 'Repetição desligada.'
        return f'Repetição configurada para {val}x.'

    if act == 'eq':
        p = _norm(str(preset or 'padrao'))
        if p in ('off', 'desligar', 'desligado', 'false'):
            write_wallpaper_config({'EqEnabled': False})
            return 'Equalizador desligado.'
        if p not in EQ_PRESETS:
            raise DesktopWidgetError(f'Preset inválido: {preset!r}. Use: {", ".join(EQ_PRESETS)} ou desligar.')
        write_wallpaper_config({'EqPreset': p, 'EqBands': EQ_PRESETS[p], 'EqEnabled': True})
        return f'Equalizador ligado no preset "{p}".'

    raise DesktopWidgetError(f'Ação desconhecida em wallpaper_music: {action}')


# -- Painel de Agentes de IA + Computer Use ---------------------------------------------------


def _agentes_script() -> Path:
    return WALLPAPER_DIR / 'code' / 'agentes.py'


def _load_cu_agents_cfg(path: Path | None = None) -> tuple[dict[str, str], list[tuple[str, str, list[str]]]]:
    cfg_path = path or COMPUTER_USE_AGENTS_CFG
    id_to_name: dict[str, str] = {}
    entries: list[tuple[str, str, list[str]]] = []
    try:
        raw = json.loads(cfg_path.read_text(encoding='utf-8'))
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                aid = str(item.get('id') or '').strip().lower()
                nome = str(item.get('nome') or aid).strip()
                pads = [str(p).lower() for p in (item.get('padroes') or []) if p]
                if aid:
                    id_to_name[aid] = nome
                    entries.append((aid, nome, pads))
    except (OSError, ValueError):
        pass
    return id_to_name, entries


def _read_active_cursor_theme(kcminputrc: Path | None = None) -> str:
    ini_path = kcminputrc or KCMINPUTRC
    try:
        cp = configparser.ConfigParser(interpolation=None)
        cp.read(ini_path, encoding='utf-8')
        return (cp.get('Mouse', 'cursorTheme', fallback='') or '').strip()
    except (OSError, configparser.Error):
        return ''


def _is_capture_locked(runtime_dir: Path | None = None) -> bool:
    rt = runtime_dir or Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}')
    cap = rt / 'computer-use-linux-indicator.capture'
    if not cap.exists():
        return False
    try:
        with cap.open('rb') as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                return False
            except BlockingIOError:
                return True
    except OSError:
        return False


def _read_proc_info(proc_root: Path, pid: int) -> tuple[int, str, str]:
    """Retorna (ppid, comm, cmdline)."""
    pdir = proc_root / str(pid)
    ppid = 0
    comm = ''
    cmdline = ''
    try:
        stat_txt = (pdir / 'stat').read_text(encoding='utf-8', errors='ignore')
        rparen = stat_txt.rfind(')')
        if rparen != -1:
            comm = stat_txt[stat_txt.find('(') + 1:rparen]
            rest = stat_txt[rparen + 2:].split()
            if len(rest) >= 2:
                ppid = int(rest[1])
    except (OSError, ValueError):
        pass
    try:
        cmdline = (pdir / 'cmdline').read_bytes().replace(b'\x00', b' ').decode('utf-8', errors='ignore').strip()
    except OSError:
        pass
    return ppid, comm, cmdline


def _read_proc_env_var(proc_root: Path, pid: int, var_name: str) -> str:
    try:
        raw = (proc_root / str(pid) / 'environ').read_bytes()
    except OSError:
        return ''
    prefix = (var_name + '=').encode('utf-8')
    for entry in raw.split(b'\x00'):
        if entry.startswith(prefix):
            return entry[len(prefix):].decode('utf-8', errors='ignore').strip()
    return ''


def _match_agent_text(text: str, entries: list[tuple[str, str, list[str]]]) -> tuple[str, str] | None:
    low = text.lower()
    if not low:
        return None
    for aid, nome, pads in entries:
        for p in [aid, *pads]:
            if p and p in low:
                return aid, nome
    if 'openjarvis' in low or 'minerva' in low or 'auren' in low:
        return 'minerva', 'Minerva'
    return None


def detect_computer_use(
    *,
    proc_root: Path = Path('/proc'),
    kcminputrc: Path | None = None,
    agents_cfg: Path | None = None,
    runtime_dir: Path | None = None,
    prev_cursor_path: Path | None = None,
) -> dict[str, object]:
    """Detecta uso ativo de Computer Use (cursor cambrith-agente-*, captura e MCPs por agente)."""
    id_to_name, entries = _load_cu_agents_cfg(agents_cfg)
    cursor_theme = _read_active_cursor_theme(kcminputrc)
    active_agent_id = ''
    active_agent_name = ''
    if cursor_theme.startswith('cambrith-agente-'):
        cand = cursor_theme.removeprefix('cambrith-agente-').strip().lower()
        if cand and cand != 'padrao':
            active_agent_id = cand
            active_agent_name = id_to_name.get(cand, cand.capitalize())
        elif cand == 'padrao':
            active_agent_id = 'padrao'
            active_agent_name = 'Agente'

    prev_cursor = prev_cursor_path or COMPUTER_USE_PREV_CURSOR
    prev_saved = prev_cursor.is_file()
    capturing_screen = _is_capture_locked(runtime_dir)

    indicator_running = False
    mcp_counts: dict[str, int] = {}
    mcp_names: dict[str, str] = {}
    bin_ppids: set[int] = set()
    raw_mcps: list[tuple[int, int, str, str]] = []  # (pid, ppid, comm, cmdline)

    if proc_root.is_dir():
        for child in proc_root.iterdir():
            if not child.name.isdigit():
                continue
            pid = int(child.name)
            ppid, comm, cmdline = _read_proc_info(proc_root, pid)
            low_cmd = cmdline.lower()
            if 'computer-use-linux-indicator' in low_cmd or comm == 'computer-use-linux-indicator':
                indicator_running = True
                continue
            if ('computer-use-linux' in low_cmd or 'computer-use-linux' in comm.lower()) and ' mcp' in f' {low_cmd}':
                if 'computer-use-linux.bin' in low_cmd:
                    bin_ppids.add(ppid)
                raw_mcps.append((pid, ppid, comm, cmdline))

    for pid, ppid, comm, cmdline in raw_mcps:
        # Evita contar wrapper pai (`node`/`computer-use-linux` -> `computer-use-linux.bin`) duas vezes
        if pid in bin_ppids and 'computer-use-linux.bin' not in cmdline.lower():
            continue
        matched: tuple[str, str] | None = None
        env_agent = _read_proc_env_var(proc_root, pid, 'COMPUTER_USE_LINUX_AGENT_NAME')
        if env_agent:
            matched = _match_agent_text(env_agent, entries) or (env_agent.lower(), env_agent)
        if matched is None:
            matched = _match_agent_text(cmdline, entries)
        if matched is None:
            cur_ppid = ppid
            for _ in range(6):
                if cur_ppid <= 1:
                    break
                p_ppid, p_comm, p_cmd = _read_proc_info(proc_root, cur_ppid)
                matched = _match_agent_text(f'{p_comm} {p_cmd}', entries)
                if matched is not None:
                    break
                cur_ppid = p_ppid
        aid, nome = matched or ('desconhecido', 'Desconhecido')
        mcp_counts[aid] = mcp_counts.get(aid, 0) + 1
        mcp_names[aid] = nome

    return {
        'active_now': bool(active_agent_id or capturing_screen or prev_saved),
        'active_agent_id': active_agent_id,
        'active_agent_name': active_agent_name,
        'cursor_theme': cursor_theme,
        'capturing_screen': capturing_screen,
        'indicator_running': indicator_running,
        'mcp_counts': mcp_counts,
        'mcp_names': mcp_names,
    }


def ai_agents_status(
    agent: str | None = None,
    include_recent: bool = False,
    *,
    cu_info: dict[str, object] | None = None,
) -> str:
    """Consulta o painel de agentes de IA (agentes.py) e se há uso do computador (Computer Use) agora."""
    script = _agentes_script()
    if not script.is_file():
        raise DesktopWidgetError('Painel de agentes (agentes.py) não encontrado no wallpaper.')
    try:
        res = subprocess.run(
            ['python3', '-I', str(script)],
            capture_output=True, text=True, timeout=6, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise DesktopWidgetError('Consulta do painel de agentes demorou demais.') from exc
    if res.returncode != 0 or not res.stdout.strip():
        raise DesktopWidgetError('Não consegui ler os dados do painel de agentes.')
    try:
        data = json.loads(res.stdout)
    except ValueError as exc:
        raise DesktopWidgetError('Resposta inválida do painel de agentes.') from exc

    cu = cu_info if cu_info is not None else detect_computer_use()
    agents = data.get('agents') or []
    summary = data.get('summary') or {}
    mcp_counts: dict[str, int] = cu.get('mcp_counts') or {}  # type: ignore[assignment]
    mcp_names: dict[str, str] = cu.get('mcp_names') or {}  # type: ignore[assignment]
    active_cu_id = str(cu.get('active_agent_id') or '')
    active_cu_name = str(cu.get('active_agent_name') or '')

    if agent and str(agent).strip():
        na = _norm(agent)
        agents = [
            a for a in agents
            if na in _norm(a.get('id', '')) or na in _norm(a.get('name', ''))
        ]
        if not agents:
            cu_note = (
                f' Além disso, {active_cu_name} está controlando o computador agora.'
                if active_cu_name and na in _norm(active_cu_name)
                else ''
            )
            return f'Nenhuma sessão ativa de "{agent}" no painel de agentes agora.{cu_note}'

    lines: list[str] = []
    if not agent:
        lines.append(
            f'Painel de agentes: {summary.get("working", 0)} trabalhando, '
            f'{summary.get("waiting", 0)} esperando resposta, '
            f'{summary.get("idle", 0)} parado(s) ({summary.get("sessions", 0)} sessões abertas, '
            f'{summary.get("sessions_today", 0)} hoje).'
        )

    # Status explícito de Computer Use
    mcp_list = ', '.join(
        f'{mcp_names.get(aid, aid)} ({cnt})' for aid, cnt in mcp_counts.items()
    )
    if active_cu_name:
        cap_txt = ' e capturando a tela agora' if cu.get('capturing_screen') else ''
        lines.append(f'Uso do computador: {active_cu_name} está controlando o computador agora{cap_txt}.')
    elif cu.get('capturing_screen'):
        lines.append('Uso do computador: um agente está capturando a tela agora.')
    else:
        conn_txt = f' MCP conectado em: {mcp_list}.' if mcp_list else ''
        lines.append(f'Uso do computador: nenhum agente controlando a tela agora.{conn_txt}')

    state_pt = {'run': 'trabalhando', 'wait': 'esperando sua resposta', 'idle': 'parado'}
    for a in agents:
        aid = str(a.get('id') or '').lower()
        name = str(a.get('name') or aid)
        st = state_pt.get(str(a.get('state') or ''), str(a.get('state_label') or 'ativo'))
        active_cnt = int(a.get('active_count') or 0)
        total_cnt = int(a.get('count') or 0)
        sess_txt = f'{active_cnt}/{total_cnt} sessões ativas' if total_cnt > 1 else ('1 sessão' if total_cnt == 1 else '')
        details: list[str] = [st]
        if sess_txt:
            details.append(sess_txt)
        task = str(a.get('focus') or a.get('task') or a.get('state_label') or '').strip()
        if task:
            details.append(f'fazendo: {task}')
        title = str(a.get('title') or '').strip()
        if title:
            details.append(f'título: {title}')
        project = str(a.get('project') or '').strip()
        if project:
            details.append(f'projeto: {project}')
        meta = str(a.get('meta') or '').strip()
        if meta:
            details.append(meta)
        cu_tags: list[str] = []
        if active_cu_id == aid:
            cu_tags.append('usando o computador agora')
        elif mcp_counts.get(aid):
            cu_tags.append(f'Computer Use conectado ({mcp_counts[aid]})')
        tag_str = f' [{"; ".join(cu_tags)}]' if cu_tags else ''
        lines.append(f'- {name}{tag_str}: ' + ' | '.join(details))

    recent = data.get('recent') or []
    if (include_recent or not agents) and recent:
        rec_items = []
        for r in recent[:4]:
            rname = r.get('name') or r.get('id') or 'Agente'
            rtitle = r.get('title') or r.get('project') or r.get('state_label') or ''
            rec_items.append(f'{rname}: {rtitle}' if rtitle else str(rname))
        lines.append('Recentes: ' + '; '.join(rec_items) + '.')

    return '\n'.join(lines)


def _normalize_weather_provider(provider: str | None) -> str:
    norm = _norm(provider or '')
    if not norm:
        return 'consenso'
    if norm in WEATHER_PROVIDER_ALIASES:
        return WEATHER_PROVIDER_ALIASES[norm]
    if norm in WEATHER_PROVIDERS:
        return norm
    raise DesktopWidgetError(
        f'Provedor de clima inválido: {provider!r}. Opções: {", ".join(WEATHER_PROVIDERS.keys())}.'
    )


def _read_weather_snapshot(city: str | None = None, provider: str | None = None, ttl_sec: int = 900) -> dict | None:
    now = time.time()
    candidates: list[dict] = []
    try:
        snap = json.loads(WEATHER_CURRENT_FILE.read_text(encoding='utf-8'))
        if isinstance(snap, dict) and snap.get('v') == 5:
            candidates.append(snap)
    except (OSError, ValueError):
        pass
    try:
        cache = json.loads(WEATHER_CACHE_FILE.read_text(encoding='utf-8'))
        if isinstance(cache, dict) and city and provider:
            k = f'{city.strip().casefold()}|{provider}'
            entry = cache.get(k)
            if isinstance(entry, dict) and entry.get('v') == 5:
                candidates.append(entry)
    except (OSError, ValueError):
        pass

    city_cf = (city or '').strip().casefold()
    for item in candidates:
        if provider and item.get('provider_id') != provider:
            continue
        if city_cf and city_cf not in str(item.get('cidade') or '').casefold() and str(item.get('cidade') or '').casefold() not in city_cf:
            continue
        if (now - float(item.get('ts') or 0)) <= max(60, ttl_sec):
            return item
    return None


def _run_sistema_clima(city: str, provider: str, force: bool = False, include_alerts: bool = True, ttl_sec: int = 900) -> dict:
    script = WALLPAPER_DIR / 'code' / 'sistema.py'
    if not script.exists():
        raise DesktopWidgetError('Script sistema.py do widget não encontrado.')
    args = ['python3', '-I', str(script), 'clima', city, '--provedor', provider, '--ttl', str(ttl_sec)]
    if not include_alerts:
        args.append('--sem-alertas')
    if force:
        args.append('--forcar')
    res = subprocess.run(args, capture_output=True, text=True, timeout=20, check=False)
    if res.returncode != 0:
        raise DesktopWidgetError('Falha ao consultar o motor de clima do widget.')
    try:
        data = json.loads((res.stdout or '').strip().splitlines()[-1])
    except (IndexError, ValueError) as exc:
        raise DesktopWidgetError('Resposta inválida do motor de clima do widget.') from exc
    if not isinstance(data, dict) or not data.get('ok'):
        raise DesktopWidgetError(str((data or {}).get('erro') or 'Não foi possível obter o clima.'))
    return data


def _format_weather_report(data: dict, active_provider: str, prefix: str = '') -> str:
    cidade = data.get('cidade') or 'Cidade configurada'
    fonte = data.get('fonte') or WEATHER_PROVIDERS.get(active_provider, active_provider)
    upd = data.get('updated_at') or ''
    stale = ' (cache offline)' if data.get('stale') else ''
    lines: list[str] = []
    if prefix:
        lines.append(prefix)
    lines.append(f'Clima em {cidade} · provedor ativo: {fonte} [{data.get("provider_id", active_provider)}] (atualizado às {upd}{stale})')
    lines.append(
        f'Agora: {data.get("temp")}°C ({data.get("desc")}), sensação {data.get("feels_like")}°C, '
        f'mín. {data.get("today_min")}°C / máx. {data.get("today_max")}°C.'
    )

    rain_head = data.get('rain_headline') or data.get('rain_short') or ''
    rain_det = data.get('rain_detail') or ''
    rain_conf = data.get('rain_confidence') or ''
    rv = data.get('rain_votes') or {}
    votes_txt = f' ({rv.get("label")})' if isinstance(rv, dict) and rv.get('label') else ''
    conf_txt = f' | confiança {rain_conf}' if rain_conf else ''
    lines.append(f'Chuva: {rain_head}{votes_txt}{conf_txt} — {rain_det}. Acumulado hoje: {data.get("precip_today", "0 mm")}.')

    sources = data.get('sources_used') or []
    if len(sources) >= 2:
        src_bits = [
            f'{s.get("name")}: {s.get("temp")}°C, {s.get("desc")} ({s.get("precip_mmh")} mm/h)'
            for s in sources
        ]
        lines.append('Fontes consultadas: ' + ' | '.join(src_bits) + '.')

    m15 = data.get('minutely_15') or []
    if any(float(s.get('mm') or 0) >= 0.05 for s in m15):
        m15_txt = ', '.join(f'{s.get("hora")}: {s.get("mm")} mm/h' for s in m15[:6])
        lines.append(f'Curto prazo (15 em 15 min): {m15_txt}.')

    w_dir = data.get('wind_dir_cardinal') or ''
    w_gust = data.get('wind_gusts_kmh') or data.get('wind_kmh') or 0
    press = data.get('pressure_hpa') or 0
    aqi = data.get('aqi_eu') or 0
    aqi_lbl = data.get('aqi_label') or ''
    pm25 = data.get('pm2_5') or 0
    aqi_part = f'Qualidade do ar: {aqi} ({aqi_lbl}, PM2.5 {pm25} µg/m³)' if aqi else 'Qualidade do ar: indisponível'
    lines.append(
        f'Atmosfera: umidade {data.get("humidity")}% (orvalho {data.get("dew_point")}°C), '
        f'vento {data.get("wind_kmh")} km/h {w_dir} (rajadas {w_gust} km/h), '
        f'pressão {press} hPa, nuvens {data.get("cloud_cover")}%, UV {data.get("uv_text")}, '
        f'{data.get("sun_label", "Sol")}: {data.get("sun_time", "--")}, {aqi_part}.'
    )

    alerts = data.get('alerts') or []
    if alerts:
        al_txt = '; '.join(
            f'{a.get("title")} ({a.get("severity")}' + (f' até {a.get("until")}' if a.get('until') else '') + ')'
            for a in alerts
        )
        lines.append(f'Alertas oficiais INMET: {al_txt}.')

    hourly = data.get('hourly') or []
    if hourly:
        h_txt = ', '.join(f'{h.get("hora")} {h.get("temp")}° ({h.get("prob")}%)' for h in hourly[:6])
        lines.append(f'Próximas horas: {h_txt}.')

    daily = data.get('daily') or []
    if daily:
        d_txt = '; '.join(
            f'{d.get("dia")}: {d.get("min")}–{d.get("max")}° {d.get("desc")} ({d.get("prob")}%)'
            for d in daily[:5]
        )
        lines.append(f'Próximos dias: {d_txt}.')

    return '\n'.join(lines)


def desktop_weather(
    action: str = 'status',
    city: str | None = None,
    provider: str | None = None,
    force: bool = False,
) -> str:
    """Lê todos os dados vivos do widget de clima do desktop, provedor ativo, alertas e permite trocar cidade/provedor."""
    act = _norm(action) or 'status'

    if act == 'providers':
        cfg = read_wallpaper_config(['WeatherProvider'])
        cur = str(cfg.get('WeatherProvider') or 'consenso')
        lines = ['Provedores gratuitos disponíveis no widget de clima:']
        for pid, label in WEATHER_PROVIDERS.items():
            mark = ' (ativo agora)' if pid == cur else ''
            lines.append(f'- {pid}: {label}{mark}')
        return '\n'.join(lines)

    cfg = read_wallpaper_config(['WeatherCity', 'WeatherProvider', 'WeatherRefreshMin', 'WeatherShowAlerts', 'ClockShowWeather'])
    cur_city = str(cfg.get('WeatherCity') or '').strip()
    cur_prov = str(cfg.get('WeatherProvider') or 'consenso').strip() or 'consenso'
    ttl_sec = max(300, int(cfg.get('WeatherRefreshMin') or 15) * 60)
    show_alerts = bool(cfg.get('WeatherShowAlerts', True))

    if act == 'set_provider':
        if not provider or not str(provider).strip():
            raise DesktopWidgetError('Informe qual provedor de clima usar (consenso, ecmwf, metno, openmeteo, icon, gfs).')
        new_prov = _normalize_weather_provider(provider)
        write_wallpaper_config({'WeatherProvider': new_prov})
        target_city = (city or cur_city).strip()
        if not target_city:
            return f'Provedor de clima alterado para {WEATHER_PROVIDERS[new_prov]} [{new_prov}]. Configure uma cidade no widget para consultar.'
        data = _run_sistema_clima(target_city, new_prov, force=True, include_alerts=show_alerts, ttl_sec=ttl_sec)
        return _format_weather_report(data, new_prov, prefix=f'Provedor alterado para {WEATHER_PROVIDERS[new_prov]}.')

    if act == 'set_city':
        if not city or not str(city).strip():
            raise DesktopWidgetError('Informe o nome da cidade para configurar no widget de clima.')
        new_city = str(city).strip()
        target_prov = _normalize_weather_provider(provider) if provider else cur_prov
        updates: dict[str, object] = {'WeatherCity': new_city, 'ClockShowWeather': True, 'ShowClock': True}
        if provider:
            updates['WeatherProvider'] = target_prov
        write_wallpaper_config(updates)
        data = _run_sistema_clima(new_city, target_prov, force=True, include_alerts=show_alerts, ttl_sec=ttl_sec)
        return _format_weather_report(data, target_prov, prefix=f'Cidade do widget atualizada para {data.get("cidade") or new_city}.')

    if act in ('status', 'refresh'):
        target_city = (city or cur_city).strip()
        if not target_city:
            raise DesktopWidgetError('Nenhuma cidade configurada no widget de clima. Use set_city ou informe city.')
        target_prov = _normalize_weather_provider(provider) if provider else cur_prov
        do_force = force or (act == 'refresh')
        data = None if do_force else _read_weather_snapshot(target_city, target_prov, ttl_sec=ttl_sec)
        if data is None:
            data = _run_sistema_clima(target_city, target_prov, force=do_force, include_alerts=show_alerts, ttl_sec=ttl_sec)
        return _format_weather_report(data, target_prov)

    raise DesktopWidgetError(f'Ação desconhecida em desktop_weather: {action}')


__all__ = [
    'WIDGET_SCHEMA',
    'EQ_PRESETS',
    'WEATHER_PROVIDERS',
    'DesktopWidgetError',
    'Track',
    'path_to_wallpaper_url',
    'read_wallpaper_config',
    'write_wallpaper_config',
    'list_plasma_widgets',
    'desktop_widgets',
    'desktop_weather',
    'get_music_folder',
    'scan_music_library',
    'wallpaper_music',
    'detect_computer_use',
    'ai_agents_status',
]
