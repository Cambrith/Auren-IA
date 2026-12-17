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
import re
import shutil
import subprocess
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

WALLPAPER_PLUGIN = 'cambrith.wallpaper.interativo'
MPRIS_PLAYER = 'cambrith_wallpaper'
WALLPAPER_DIR = Path.home() / '.local' / 'share' / 'plasma' / 'wallpapers' / WALLPAPER_PLUGIN / 'contents'
POMODORO_STATE_FILE = Path.home() / '.local' / 'share' / 'cambrith-wallpaper' / 'pomodoro' / 'estado.json'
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
    'ShowClock', 'ClockShowWeather', 'WeatherCity', 'ClockSize',
    'ShowPlayer', 'PlayerStyle', 'ShowVisualizer', 'ShowLyrics', 'EqEnabled', 'EqPreset',
    'MusicFolder', 'MusicPlaylist', 'MusicVolume', 'Shuffle', 'RepeatCount',
    'ShowPomodoro', 'PomodoroFocusMin', 'PomodoroShortMin', 'PomodoroLongMin',
    'PomodoroWhiteNoise', 'PomodoroNoiseType', 'PomodoroNoiseVolume', 'FocusDoNotDisturb',
    'ShowStats', 'StatsStyle',
    'ShowAgents', 'AgentsStyle',
    'Rain', 'RainAmount', 'Vignette', 'TimeTint', 'Grain', 'MusicReactive', 'AccentColor',
]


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
        pl = str(cfg.get('MusicPlaylist') or '').strip() or 'todas as músicas'
        pomo_txt = ''
        if pomo:
            phase = {'focus': 'foco', 'short': 'pausa curta', 'long': 'pausa longa'}.get(pomo.get('phase'), 'foco')
            rem_min = max(0, round(float(pomo.get('remainingMs') or 0) / 60000))
            pomo_txt = f' ({phase}, {"rodando" if pomo.get("running") else "pausado"}, {rem_min} min restantes, {pomo.get("completedToday", 0)} hoje)'
        lines = [
            f'Relógio: {_onoff(cfg["ShowClock"])} (tamanho {cfg["ClockSize"]}px) | Clima: {_onoff(cfg["ClockShowWeather"])} (cidade: {city})',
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


def get_music_folder() -> Path:
    try:
        folder = str(read_wallpaper_config(['MusicFolder']).get('MusicFolder') or '')
    except DesktopWidgetError:
        folder = ''
    if folder.startswith('file://'):
        folder = urllib.parse.unquote(urllib.parse.urlparse(folder).path)
    p = Path(folder).expanduser() if folder else DEFAULT_MUSIC_DIR
    return p if p.is_dir() else DEFAULT_MUSIC_DIR


def scan_music_library(music_dir: Path | None = None) -> dict[str, object]:
    base = Path(music_dir) if music_dir is not None else get_music_folder()
    playlists: dict[str, list[Track]] = {}
    root_tracks: list[Track] = []
    all_tracks: list[Track] = []
    if not base.is_dir():
        return {'dir': base, 'playlists': playlists, 'root_tracks': root_tracks, 'all_tracks': all_tracks}

    for entry in sorted(base.iterdir(), key=lambda p: p.name.lower()):
        if entry.name.startswith('.'):
            continue
        if entry.is_dir():
            items: list[Track] = []
            for f in sorted(entry.rglob('*'), key=lambda p: p.name.lower()):
                if f.is_file() and f.suffix.lower() in AUDIO_EXTS and not f.name.startswith('.'):
                    tr = Track(path=f, uri=f.as_uri(), name=f.stem, playlist=entry.name)
                    items.append(tr)
                    all_tracks.append(tr)
            if items:
                playlists[entry.name] = items
        elif entry.is_file() and entry.suffix.lower() in AUDIO_EXTS:
            tr = Track(path=entry, uri=entry.as_uri(), name=entry.stem, playlist='')
            root_tracks.append(tr)
            all_tracks.append(tr)

    return {'dir': base, 'playlists': playlists, 'root_tracks': root_tracks, 'all_tracks': all_tracks}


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
        nn = _norm(tr.name)
        if nn == nq:
            return tr
        score = difflib.SequenceMatcher(None, nq, nn).ratio()
        if nq in nn:
            score = max(score, 0.90)
        elif qtokens:
            hits = sum(1 for tok in qtokens if tok in nn)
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


def _ensure_mpris_ready() -> None:
    cfg = read_wallpaper_config(['MprisEnabled'])
    if not cfg.get('MprisEnabled'):
        write_wallpaper_config({'MprisEnabled': True})
        time.sleep(0.5)


def wallpaper_music(
    action: str,
    query: str | None = None,
    playlist: str | None = None,
    volume: int | None = None,
    shuffle: bool | None = None,
    repeat: str | int | None = None,
    preset: str | None = None,
    music_dir: Path | None = None,
) -> str:
    """Controla e toca músicas no widget de música da área de trabalho (cambrith_wallpaper)."""
    act = _norm(action)

    if act == 'status':
        cfg = read_wallpaper_config([
            'ShowPlayer', 'MusicPlaylist', 'MusicVolume', 'Shuffle', 'RepeatCount', 'EqEnabled', 'EqPreset',
        ])
        st, meta = 'Parado', ''
        try:
            st = _playerctl('status')
            meta = _playerctl('metadata', '--format', '{{artist}} — {{title}}').strip(' —')
        except DesktopWidgetError:
            pass
        pl = str(cfg.get('MusicPlaylist') or '') or 'todas as músicas'
        rep = int(cfg.get('RepeatCount') or 0)
        rep_txt = 'repetir faixa' if rep < 0 else (f'repetir {rep}x' if rep > 0 else 'sem repetição')
        track_part = f' — {meta}' if meta else ''
        return (
            f'Player: {st}{track_part}. Playlist "{pl}", volume {cfg["MusicVolume"]}%, '
            f'aleatório {"ligado" if cfg["Shuffle"] else "desligado"}, {rep_txt}, '
            f'equalizador {"ligado (" + str(cfg["EqPreset"]) + ")" if cfg["EqEnabled"] else "desligado"}, '
            f'widget {"visível" if cfg["ShowPlayer"] else "oculto"}.'
        )

    if act == 'list':
        lib = scan_music_library(music_dir)
        pls: dict[str, list[Track]] = lib['playlists']  # type: ignore[assignment]
        all_tracks: list[Track] = lib['all_tracks']  # type: ignore[assignment]
        if playlist:
            cfg_val, label = _match_playlist(playlist, pls)
            subset = all_tracks if not cfg_val else pls.get(cfg_val, [])
            names = [t.name for t in subset[:30]]
            extra = f' (e mais {len(subset) - 30})' if len(subset) > 30 else ''
            return f'Playlist "{label}" ({len(subset)} faixas): ' + '; '.join(names) + extra + '.'
        if query:
            nq = _norm(query)
            matches = [t for t in all_tracks if nq in _norm(t.name) or nq in _norm(t.playlist)]
            if not matches:
                return f'Nenhuma faixa encontrada para "{query}".'
            return f'{len(matches)} faixa(s) encontrada(s): ' + '; '.join(
                f'{t.name} [{t.playlist or "raiz"}]' for t in matches[:25]
            ) + '.'
        pl_summary = [f'{name} ({len(items)})' for name, items in pls.items()]
        return (
            f'{len(all_tracks)} músicas em {lib["dir"]}. '
            f'Playlists: {", ".join(pl_summary) or "nenhuma"}.'
        )

    if act in ('pause', 'toggle', 'next', 'previous', 'stop'):
        _ensure_mpris_ready()
        cmd = 'play-pause' if act == 'toggle' else act
        _playerctl(cmd)
        return {
            'pause': 'Música pausada.',
            'toggle': 'Reprodução alternada.',
            'next': 'Próxima música.',
            'previous': 'Música anterior.',
            'stop': 'Reprodução parada.',
        }[act]

    if act == 'play':
        if query and str(query).strip():
            return wallpaper_music('play_track', query=query, playlist=playlist, music_dir=music_dir)
        if playlist and str(playlist).strip():
            return wallpaper_music('play_playlist', playlist=playlist, music_dir=music_dir)
        _ensure_mpris_ready()
        _playerctl('play')
        try:
            meta = _playerctl('metadata', '--format', '{{artist}} — {{title}}').strip(' —')
            if meta:
                return f'Tocando {meta}.'
        except DesktopWidgetError:
            pass
        return 'Tocando música na área de trabalho.'

    if act == 'play_playlist':
        target_q = (playlist or query or '').strip()
        if not target_q:
            raise DesktopWidgetError('Informe o nome da playlist.')
        lib = scan_music_library(music_dir)
        pls: dict[str, list[Track]] = lib['playlists']  # type: ignore[assignment]
        cfg_val, label = _match_playlist(target_q, pls)

        cur_cfg = read_wallpaper_config(['MusicPlaylist', 'ShowPlayer', 'MprisEnabled'])
        was_playing = False
        try:
            was_playing = _playerctl('status').lower() == 'playing'
        except DesktopWidgetError:
            pass

        updates: dict[str, object] = {}
        if not cur_cfg.get('MprisEnabled'):
            updates['MprisEnabled'] = True
        if not cur_cfg.get('ShowPlayer'):
            updates['ShowPlayer'] = True
        same_pl = cur_cfg.get('MusicPlaylist') == cfg_val
        if not same_pl:
            updates['MusicPlaylist'] = cfg_val
        if updates:
            write_wallpaper_config(updates)
            time.sleep(0.35 if not same_pl else 0.15)
        if not (was_playing and not same_pl):
            _playerctl('play')
        return f'Tocando a playlist "{label}".'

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
        if not cur_cfg.get('MprisEnabled'):
            updates['MprisEnabled'] = True
        if not cur_cfg.get('ShowPlayer'):
            updates['ShowPlayer'] = True
        if tr.playlist and cur_cfg.get('MusicPlaylist') != tr.playlist:
            updates['MusicPlaylist'] = tr.playlist
        if updates:
            write_wallpaper_config(updates)
            time.sleep(0.3 if 'MusicPlaylist' in updates else 0.15)
        _playerctl('open', tr.uri)
        pl_info = f' (playlist {tr.playlist})' if tr.playlist else ''
        return f'Tocando "{tr.name}"{pl_info}.'

    if act == 'volume':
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


__all__ = [
    'WIDGET_SCHEMA',
    'EQ_PRESETS',
    'DesktopWidgetError',
    'Track',
    'read_wallpaper_config',
    'write_wallpaper_config',
    'list_plasma_widgets',
    'desktop_widgets',
    'get_music_folder',
    'scan_music_library',
    'wallpaper_music',
    'detect_computer_use',
    'ai_agents_status',
]
