"""Ações rápidas no computador: abrir apps e sites, mídia, volume e bloquear a tela.

Usado em dois lugares, com a mesma lógica:
  * ferramentas do Gemini Live (`TOOL_DECLARATIONS` / `run_tool`);
  * servidor MCP `minerva-os` (o cérebro do OpenJarvis também pode chamar).

Só biblioteca padrão. Nada aqui apaga, envia ou compra coisa alguma.
"""

from __future__ import annotations

import configparser
import contextvars
import difflib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import unicodedata
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from minerva_voice.desktop_widgets import (
    DesktopWidgetError,
    ai_agents_status,
    desktop_weather,
    desktop_widgets,
    wallpaper_music,
)
from minerva_voice.kde_menu import KDEMenuError, kde_menu
from minerva_voice.kde_settings import KDESettingsError, kde_settings
from minerva_voice.kwin_windows import KWinWindowError, kwin_windows
from minerva_voice.memory import MinervaMemoryError, minerva_memory
from minerva_voice.zapzap_bridge import ZapZapError, whatsapp_zapzap

# -- utilidades de texto ------------------------------------------------------------------


def norm(text: str) -> str:
    """minúsculas, sem acentos nem pontuação."""
    text = unicodedata.normalize('NFKD', text.lower())
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9+.# ]+', ' ', text).strip()


def _spawn(args: list[str], cwd: str | None = None) -> subprocess.Popen:
    kw: dict = {
        'stdin': subprocess.DEVNULL,
        'stdout': subprocess.DEVNULL,
        'stderr': subprocess.DEVNULL,
        'start_new_session': True,
    }
    if cwd and os.path.isdir(cwd):
        kw['cwd'] = cwd
    return subprocess.Popen(args, **kw)


_LAUNCH_PROCS: contextvars.ContextVar[dict[str, subprocess.Popen] | None] = contextvars.ContextVar(
    '_minerva_launch_procs', default=None
)


# -- catálogo de aplicativos ----------------------------------------------------------------

_FIELD_CODES = {'%f', '%F', '%u', '%U', '%d', '%D', '%n', '%N', '%v', '%m', '%i', '%c', '%k'}
_GENERIC_BINS = {
    'env', 'flatpak', 'python', 'python3', 'sh', 'bash', 'setsid', 'xdg-open',
    'ffpwa-launch', 'firefoxpwa', 'waydroid', 'qs', 'java', 'electron', 'node', 'gtk-launch',
}
_GENERIC_SUFFIXES = {'app', 'desktop', 'gui', 'bin', 'www', 'client', 'ui', 'qt', 'gtk'}
_EXTRA_WINDOW_CLASSES: dict[str, list[str]] = {
    'whatsapp.desktop': ['com.rtosta.zapzap', 'whatsapp'],
    'firefox-esr.desktop': ['firefox', 'firefox-esr', 'navigator'],
    'auren.desktop': ['auren', 'minerva'],
    'Waydroid.desktop': ['waydroid', 'waydroid-emulador'],
}
_PROTECTED_WINDOWS = {
    'minerva_hud', 'minerva_voice', 'plasmashell', 'kwin', 'kwin_wayland', 'kded6',
    'xwaylandvideobridge', 'org.kde.xwaylandvideobridge', 'computer-use-linux',
    'computer-use-linux-indicator', 'polkit', 'org.kde.polkit-kde-authentication-agent-1',
    'ksmserver', 'sddm',
}


@dataclass
class App:
    id: str  # nome do arquivo .desktop
    path: str
    name: str
    names: list[str] = field(default_factory=list)  # nomes normalizados (pesam mais)
    keywords: list[str] = field(default_factory=list)  # GenericName e Keywords normalizados
    kind: str = ''  # que tipo de app é (PWA Firefox, Flatpak, Waydroid, AppImage…), em português
    wm_class: str = ''  # classe da janela, quando o atalho informa (StartupWMClass)
    category: str = ''
    exec_raw: str = ''
    exec_argv: list[str] = field(default_factory=list)  # comando direto pronto para Popen
    short_cmd: str = ''  # comando curto legível para o inventário da Minerva
    working_dir: str = ''
    terminal: bool = False
    pwa_id: str = ''
    pwa_domain: str = ''
    flatpak_id: str = ''
    waydroid_pkg: str = ''
    match_classes: list[str] = field(default_factory=list)  # classes de janela normalizadas para o KWin


def _desktop_dirs() -> list[Path]:
    data_home = Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share')
    data_dirs = (os.environ.get('XDG_DATA_DIRS') or '/usr/local/share:/usr/share').split(':')
    dirs = [data_home / 'applications', data_home / 'flatpak/exports/share/applications']
    dirs += [Path(d) / 'applications' for d in data_dirs if d]
    dirs += [Path('/var/lib/flatpak/exports/share/applications')]
    seen, out = set(), []
    for d in dirs:
        if d.is_dir() and d not in seen:
            seen.add(d)
            out.append(d)
    return out


_CACHE: dict = {'at': 0.0, 'sig': None, 'apps': [], 'inventory': ''}
_CACHE_S = 120.0
_PWA_CONFIG = Path.home() / '.local/share/firefoxpwa/config.json'


def _catalog_signature() -> tuple:
    """Assinatura rápida (< 1 ms) dos diretórios de .desktop e do config.json do FirefoxPWA."""
    parts: list[tuple[str, int]] = []
    for d in _desktop_dirs():
        try:
            parts.append((str(d), d.stat().st_mtime_ns))
        except OSError:
            pass
    try:
        parts.append((str(_PWA_CONFIG), _PWA_CONFIG.stat().st_mtime_ns))
    except OSError:
        parts.append((str(_PWA_CONFIG), 0))
    return tuple(parts)
_CATEGORIES = [
    ('Game', 'jogo'), ('Development', 'programação'), ('Office', 'escritório'), ('Graphics', 'gráficos'),
    ('AudioVideo', 'áudio e vídeo'), ('Audio', 'áudio'), ('Video', 'vídeo'), ('Education', 'estudos'),
    ('Network', 'internet'), ('Settings', 'configurações'), ('System', 'sistema'), ('Utility', 'utilitário'),
]


def _parse_exec(raw: str) -> list[str]:
    """Converte a linha Exec= de um .desktop em argv direto (sem %U, @@u, --protocol %u, etc.)."""
    if not raw or not raw.strip():
        return []
    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ('@@u', '@@'):
            i += 1
            continue
        if tok == '--protocol' and i + 1 < len(tokens) and tokens[i + 1] in _FIELD_CODES:
            i += 2
            continue
        if tok in _FIELD_CODES:
            i += 1
            continue
        out.append(tok.replace('%%', '%'))
        i += 1
    while out and out[-1] == '--':
        out.pop()
    return out


def _bin_exists(cmd: str) -> bool:
    if not cmd:
        return False
    if os.path.isabs(cmd) or '/' in cmd:
        return os.access(cmd, os.X_OK)
    return shutil.which(cmd) is not None


def _exec_exists(argv: list[str]) -> bool:
    if not argv:
        return False
    if not _bin_exists(argv[0]):
        return False
    if os.path.basename(argv[0]) == 'env':
        for tok in argv[1:]:
            if tok.startswith('-') or '=' in tok:
                continue
            return _bin_exists(tok)
    return True


def _load_pwa_sites() -> dict[str, dict[str, str]]:
    """Lê todos os web apps instalados no FirefoxPWA (ulid -> {domain, name, short_name})."""
    try:
        sites = json.loads(_PWA_CONFIG.read_text(encoding='utf-8'))['sites']
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    out: dict[str, dict[str, str]] = {}
    for ulid, site in sites.items():
        if not isinstance(site, dict):
            continue
        cfg, man = site.get('config') or {}, site.get('manifest') or {}
        url = cfg.get('document_url') or man.get('start_url') or ''
        domain = re.sub(r'^https?://(www\.)?', '', url).split('/')[0]
        name = str(cfg.get('name') or man.get('name') or man.get('short_name') or domain or ulid).strip()
        short_name = str(man.get('short_name') or '').strip()
        out[ulid] = {'domain': domain, 'name': name, 'short_name': short_name}
    return out


def _pwa_sites() -> dict[str, str]:
    """id do app web do Firefox (firefoxpwa) → domínio do site."""
    return {ulid: info['domain'] for ulid, info in _load_pwa_sites().items()}


def _kind(exe: str, pwa_map: dict[str, dict[str, str]] | None = None,
          desktop_id: str = '', wm_class: str = '') -> str:
    low = exe.lower()
    if 'firefoxpwa' in low or 'ffpwa-launch' in low or desktop_id.startswith('FFPWA-') or wm_class.startswith('FFPWA-'):
        m = re.search(r'site\s+launch\s+([A-Za-z0-9]+)', exe)
        if not m:
            m = re.match(r'^FFPWA-([A-Za-z0-9]+)', desktop_id) or re.match(r'^FFPWA-([A-Za-z0-9]+)', wm_class)
        sites = pwa_map if pwa_map is not None else _load_pwa_sites()
        site = (sites.get(m.group(1), {}).get('domain', '') if m else '')
        return 'PWA Firefox' + (f' ({site})' if site else '')
    if re.search(r'--app(-id)?=', low):
        return 'PWA Chrome/Chromium'
    if desktop_id.startswith('waydroid.') or 'waydroid app launch' in low:
        return 'app Android (Waydroid)'
    if 'flatpak run' in low:
        return 'Flatpak'
    if '.appimage' in low:
        return 'AppImage'
    if 'steam://' in low:
        return 'jogo Steam'
    if re.search(r'\bwine\b|\.exe\b|bottles', low):
        return 'Wine/Bottles'
    if re.match(r'(/usr/bin/)?xdg-open https?://', low):
        return 'atalho web'
    return 'nativo'


def _build_short_cmd(
    exec_argv: list[str], *, pwa_id: str = '', flatpak_id: str = '', waydroid_pkg: str = ''
) -> str:
    if pwa_id:
        if exec_argv and os.path.basename(exec_argv[0]) in ('ffpwa-launch', 'firefoxpwa'):
            return f'{os.path.basename(exec_argv[0])} site launch {pwa_id}'
        if exec_argv:
            return os.path.basename(exec_argv[0])
        return f'ffpwa-launch site launch {pwa_id}'
    if flatpak_id:
        return f'flatpak run {flatpak_id}'
    if waydroid_pkg:
        return f'waydroid app launch {waydroid_pkg}'
    if not exec_argv:
        return ''
    base = os.path.basename(exec_argv[0])
    home = str(Path.home())
    tail = [
        os.path.basename(arg) if arg.startswith(home) else arg
        for arg in exec_argv[1:4]
        if arg != '--no-sandbox'
    ]
    cmd = ' '.join([base, *tail]).strip()
    return cmd[:60]


def _build_match_classes(
    desktop_id: str, wm_class: str, exec_argv: list[str], *,
    pwa_id: str = '', flatpak_id: str = '', waydroid_pkg: str = '',
) -> list[str]:
    if pwa_id:
        # Isolamento estrito: cada PWA do Firefox casa SOMENTE com seu próprio ID FFPWA-<ulid>.
        return [f'ffpwa-{pwa_id.lower()}']
    out: list[str] = []
    seen: set[str] = set()

    def add(val: str) -> None:
        v = val.strip().lower().removesuffix('.desktop')
        if v and v not in seen and v not in _PROTECTED_WINDOWS:
            seen.add(v)
            out.append(v)

    for extra in _EXTRA_WINDOW_CLASSES.get(desktop_id, ()):
        add(extra)
    add(wm_class)
    stem = Path(desktop_id).stem
    add(stem)
    if '.' in stem:
        last = stem.rsplit('.', 1)[-1]
        if len(last) >= 3 and last.lower() not in _GENERIC_SUFFIXES:
            add(last)
    add(flatpak_id)
    if waydroid_pkg:
        add(waydroid_pkg)
        add(f'waydroid.{waydroid_pkg}')
    if exec_argv:
        idx = 0
        if os.path.basename(exec_argv[0]) == 'env':
            idx = 1
            while idx < len(exec_argv) and (exec_argv[idx].startswith('-') or '=' in exec_argv[idx]):
                idx += 1
        if idx < len(exec_argv):
            eb = os.path.basename(exec_argv[idx]).lower()
            if eb not in _GENERIC_BINS:
                add(eb)
    return out


def _category(cats: str) -> str:
    parts = set(cats.split(';'))
    return next((pt for key, pt in _CATEGORIES if key in parts), '')


def list_apps(force: bool = False) -> list[App]:
    sig = _catalog_signature()
    if not force and _CACHE.get('sig') == sig and time.monotonic() - _CACHE['at'] < _CACHE_S and _CACHE['apps']:
        return _CACHE['apps']
    apps: dict[str, App | None] = {}
    pwa_map = _load_pwa_sites()
    seen_pwa_ids: set[str] = set()

    for d in _desktop_dirs():
        for f in sorted(d.glob('*.desktop')):
            if f.name in apps:  # o primeiro diretório (do usuário) vence
                continue
            cp = configparser.ConfigParser(interpolation=None, strict=False)
            cp.optionxform = str
            try:
                cp.read(f, encoding='utf-8')
                e = cp['Desktop Entry']
            except (configparser.Error, KeyError, UnicodeDecodeError, OSError):
                continue
            if e.get('Type', 'Application') != 'Application':
                continue
            if e.get('NoDisplay', '').lower() == 'true' or e.get('Hidden', '').lower() == 'true':
                apps[f.name] = None  # oculta também cópias do sistema
                continue
            try_exec = (e.get('TryExec') or '').strip()
            if try_exec and not _bin_exists(try_exec):
                apps[f.name] = None
                continue
            exec_raw = (e.get('Exec') or '').strip()
            exec_argv = _parse_exec(exec_raw)
            if exec_argv and not _exec_exists(exec_argv):
                apps[f.name] = None
                continue

            name = e.get('Name[pt_BR]') or e.get('Name') or f.stem
            wm_class = (e.get('StartupWMClass') or '').strip()
            working_dir = (e.get('Path') or '').strip()
            terminal = e.get('Terminal', '').lower() == 'true'
            low = exec_raw.lower()

            pwa_id = ''
            pwa_domain = ''
            if 'firefoxpwa' in low or 'ffpwa-launch' in low or f.name.startswith('FFPWA-') or wm_class.startswith('FFPWA-'):
                m = re.search(r'site\s+launch\s+([A-Za-z0-9]+)', exec_raw)
                if not m:
                    m = re.match(r'^FFPWA-([A-Za-z0-9]+)', f.name) or re.match(r'^FFPWA-([A-Za-z0-9]+)', wm_class)
                if m:
                    pwa_id = m.group(1)
                    seen_pwa_ids.add(pwa_id)
                    pwa_domain = pwa_map.get(pwa_id, {}).get('domain', '')

            waydroid_pkg = ''
            if f.name.startswith('waydroid.') or 'waydroid app launch' in low:
                m = re.search(r'waydroid\s+app\s+launch\s+(\S+)', exec_raw)
                waydroid_pkg = m.group(1) if m else f.stem.removeprefix('waydroid.')

            flatpak_id = ''
            if 'flatpak run' in low:
                for tok in exec_argv:
                    if tok in ('flatpak', '/usr/bin/flatpak', 'run') or tok.startswith('-') or '/' in tok:
                        continue
                    if tok.count('.') >= 2:
                        flatpak_id = tok
                        break
                if not flatpak_id:
                    flatpak_id = f.stem

            names = {norm(x) for x in (e.get('Name', ''), e.get('Name[pt_BR]', ''), f.stem.split('.')[-1]) if x}
            keywords = set()
            for key in ('GenericName[pt_BR]', 'GenericName', 'Keywords[pt_BR]', 'Keywords'):
                for kw in (e.get(key) or '').split(';'):
                    if kw.strip():
                        keywords.add(norm(kw))
            if pwa_domain:
                dom_clean = re.sub(r'\.(com|org|net|br|ai|so|io|dev|app)(\.[a-z]{2})?$', '', pwa_domain.lower())
                for part in (dom_clean, dom_clean.replace('.', ' ')):
                    np = norm(part)
                    if np and len(np) >= 3:
                        keywords.add(np)

            kind = _kind(exec_raw, pwa_map, desktop_id=f.name, wm_class=wm_class)
            short_cmd = _build_short_cmd(
                exec_argv, pwa_id=pwa_id, flatpak_id=flatpak_id, waydroid_pkg=waydroid_pkg,
            )
            match_classes = _build_match_classes(
                f.name, wm_class, exec_argv, pwa_id=pwa_id, flatpak_id=flatpak_id, waydroid_pkg=waydroid_pkg,
            )
            apps[f.name] = App(
                id=f.name, path=str(f), name=name,
                names=sorted(n for n in names if n), keywords=sorted(k for k in keywords - names if k),
                kind=kind, wm_class=wm_class, category=_category(e.get('Categories', '')),
                exec_raw=exec_raw, exec_argv=exec_argv, short_cmd=short_cmd,
                working_dir=working_dir, terminal=terminal,
                pwa_id=pwa_id, pwa_domain=pwa_domain, flatpak_id=flatpak_id,
                waydroid_pkg=waydroid_pkg, match_classes=match_classes,
            )

    # Sintetiza eventuais PWAs do Firefox presentes no config.json que ainda não tenham .desktop visível
    local_launcher = Path.home() / '.local/bin/ffpwa-launch'
    pwa_launcher = str(local_launcher) if os.access(local_launcher, os.X_OK) else (shutil.which('firefoxpwa') or '')
    if pwa_launcher:
        for ulid, info in pwa_map.items():
            did = f'FFPWA-{ulid}.desktop'
            if ulid in seen_pwa_ids or did in apps:
                continue
            domain = info['domain']
            name = info['name']
            names = {norm(x) for x in (name, info.get('short_name', '')) if x}
            keywords = set()
            if domain:
                dom_clean = re.sub(r'\.(com|org|net|br|ai|so|io|dev|app)(\.[a-z]{2})?$', '', domain.lower())
                np = norm(dom_clean.replace('.', ' '))
                if np and len(np) >= 3:
                    keywords.add(np)
            argv = [pwa_launcher, 'site', 'launch', ulid]
            apps[did] = App(
                id=did, path=str(_PWA_CONFIG), name=name,
                names=sorted(n for n in names if n), keywords=sorted(k for k in keywords - names if k),
                kind='PWA Firefox' + (f' ({domain})' if domain else ''),
                wm_class=f'FFPWA-{ulid}', category='internet',
                exec_raw=shlex.join(argv), exec_argv=argv,
                short_cmd=f'{os.path.basename(pwa_launcher)} site launch {ulid}',
                pwa_id=ulid, pwa_domain=domain,
                match_classes=[f'ffpwa-{ulid.lower()}'],
            )

    # Deduplica entradas equivalentes (ex.: whatsapp.desktop e zapzap.desktop) mantendo a primeira
    deduped: list[App] = []
    seen_pairs: set[tuple[str, str]] = set()
    for a in apps.values():
        if a is None:
            continue
        pair = (norm(a.name), a.short_cmd)
        if a.short_cmd and pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        deduped.append(a)
    _CACHE.update(at=time.monotonic(), sig=sig, apps=deduped, inventory='')
    return deduped


def app_inventory() -> str:
    """Todos os aplicativos instalados, com tipo e comando direto, para a Minerva abrir/fechar sem errar."""
    apps = list_apps()
    if _CACHE.get('inventory') and apps is _CACHE.get('apps'):
        return _CACHE['inventory']
    lines = []
    for a in sorted(apps, key=lambda x: x.name.lower()):
        if a.pwa_id and a.pwa_domain:
            meta = f'PWA Firefox · {a.pwa_domain}'
        elif a.kind:
            meta = a.kind
        else:
            meta = 'nativo'
        cmd = a.short_cmd or a.id
        lines.append(f'- {a.name} [{meta}] → {cmd}')
    text = '\n'.join(lines)
    if apps is _CACHE.get('apps'):
        _CACHE['inventory'] = text
    return text


# Apelidos falados → termo de busca (ou id do .desktop).
ALIASES = {
    'terminal': ('tabby', 'konsole', 'kitty', 'alacritty', 'xterm'),
    'console': ('tabby', 'konsole', 'kitty', 'alacritty'),
    'navegador': '@browser',
    'internet': '@browser',
    'browser': '@browser',
    'arquivos': 'dolphin',
    'gerenciador de arquivos': 'dolphin',
    'pastas': 'dolphin',
    'explorador de arquivos': 'dolphin',
    'configuracoes': 'systemsettings',
    'configuracao': 'systemsettings',
    'ajustes': 'systemsettings',
    'preferencias do sistema': 'systemsettings',
    'calculadora': 'kcalc',
    'editor de texto': 'kate',
    'bloco de notas': 'kate',
    'loja': 'discover',
    'loja de aplicativos': 'discover',
    'monitor do sistema': 'plasma-systemmonitor',
    'gerenciador de tarefas': 'plasma-systemmonitor',
    'zap': 'whatsapp',
    'zapzap': 'whatsapp',
    'yt': 'youtube',
    'yt music': 'youtube music',
    'ai studio': 'google ai studio',
    'notebooklm': 'gemini notebook',
    'classroom': 'google classroom',
    'google photos': 'google fotos',
    'meet': 'google meet',
    'earth': 'google earth',
    'bottles': 'garrafas',
    'copilot': 'github copilot desktop',
    'minecraft': 'minecraft bedrock',
    'modo admin': 'modo administrador',
    'obs': 'obs studio',
    'email': 'gmail',
    'e-mail': 'gmail',
    'ferretto': 'plataforma professor ferretto',
    'professor ferretto': 'plataforma professor ferretto',
    'plataforma ferretto': 'plataforma professor ferretto',
    'sae': 'portal sae',
    'livro digital': 'livro digital',
    'bitwarden': 'bitwarden',
    'cofre': 'bitwarden',
    'cofre de senhas': 'bitwarden',
    'senhas': 'bitwarden',
    'gerenciador de senhas': 'bitwarden',
    'netflix': 'netflix',
    'outlook': 'outlook',
    'linkedin': 'linkedin',
    'elevenlabs': 'elevenlabs',
    'penpot': 'penpot',
    'photopea': 'photopea',
    'curso em video': 'curso em video',
    'kultivi': 'kultivi',
    'coursera': 'coursera',
    'edx': 'edx',
    'pomofocus': 'pomofocus',
    'crazy games': 'crazy games',
    'deepseek': 'deepseek',
    'deepseek harness': 'deepseek harness',
    'perplexity': 'perplexity',
    'gamma': 'gamma',
    'supabase': 'supabase',
    'vercel': 'vercel',
    'firebase': 'firebase',
    'reddit': 'reddit',
    'antigravity': 'antigravity',
    'obsidian': 'obsidian',
    'codium': 'vscodium',
    'discord': 'discord',
    'steam': 'steam',
    'roblox': 'roblox',
    'anki': 'anki',
    'blender': 'blender',
    'audacity': 'audacity',
    'qbittorrent': 'qbittorrent',
    'virt manager': 'virt-manager',
    'xournal': 'xournal++',
    'claude': 'claude',
    'claude desktop': 'claude',
    'claude web': 'claude (web)',
    'chatgpt': 'chatgpt',
    'chatgpt desktop': 'chatgpt',
    'chatgpt web': 'chatgpt (web)',
    'vscode': ('code', 'vscodium', 'codium'),
    'vs code': ('code', 'vscodium', 'codium'),
    'visual studio code': ('code', 'vscodium', 'codium'),
}


def _default_browser() -> str:
    try:
        out = subprocess.run(
            ['xdg-settings', 'get', 'default-web-browser'], capture_output=True, text=True, timeout=2
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        out = ''
    return out or 'firefox'


def _refresh_apps() -> list[App]:
    try:
        return list_apps(force=True)
    except TypeError:
        return list_apps()


def find_app(query: str, *, _refreshed: bool = False) -> tuple[App | None, float]:
    """Melhor app para o que foi dito, com uma nota de 0 a 1 (≥ 0,8 = confiável)."""
    q = norm(query)
    q = re.sub(r'^(o|a|os|as|meu|minha|app|aplicativo|programa)\s+', '', q).strip()
    if not q:
        return None, 0.0
    target = ALIASES.get(q, q)
    apps = _refresh_apps() if _refreshed else list_apps()
    if q.endswith((' web', ' pwa')):
        base = q.rsplit(' ', 1)[0].strip()
        exact = [app for app in apps if app.pwa_id and base in app.names]
        if len(exact) == 1:
            return exact[0], 1.0
    if isinstance(target, tuple):  # vários candidatos: o primeiro instalado vence
        for cand in target:
            app, sc = find_app(cand, _refreshed=_refreshed)
            if app is not None and sc >= 0.9:
                return app, sc
        target = target[0]
    if target == '@browser':
        browser = _default_browser()
        for app in apps:
            if app.id == browser:
                return app, 1.0
        target = 'firefox'
    best, score = None, 0.0
    for app in apps:
        for t in [*app.names, norm(Path(app.id).stem)]:
            if t == target:
                s = 1.0
            elif t.startswith(target + ' ') or (len(target) >= 4 and t.startswith(target)):
                s = 0.9
            elif len(target) >= 4 and re.search(rf'\b{re.escape(target)}\b', t):
                s = 0.88
            else:
                s = difflib.SequenceMatcher(None, target, t).ratio() * 0.9
            if s > score:
                best, score = app, s
        if app.pwa_domain:
            dom_norm = re.sub(r'[^a-z0-9]+', '', app.pwa_domain.lower())
            tgt_compact = re.sub(r'[^a-z0-9]+', '', target)
            if len(tgt_compact) >= 4 and tgt_compact in dom_norm:
                s = 0.86
                if s > score:
                    best, score = app, s
        for k in app.keywords:  # palavra-chave exata ajuda, mas nunca vence um nome
            s = 0.8 if k == target else 0.0
            if s > score:
                best, score = app, s
    if (best is None or score < 0.72) and not _refreshed:
        return find_app(query, _refreshed=True)
    return best, min(score, 1.0)


def plasma_script(script: str) -> str:
    if not script.strip():
        raise ActionError('Script vazio.')
    out = subprocess.run(
        ['qdbus6', 'org.kde.plasmashell', '/PlasmaShell', 'org.kde.PlasmaShell.evaluateScript', script],
        capture_output=True, text=True, timeout=20,
    )
    text = (out.stdout + out.stderr).strip()
    return text[:4000] or 'Feito.'


# -- controle rápido e seguro de janelas no KWin Wayland ---------------------------------------


def _kwin_available() -> bool:
    if not shutil.which('qdbus6'):
        return False
    desktop = (os.environ.get('XDG_CURRENT_DESKTOP') or '').upper()
    return bool(os.environ.get('KDE_FULL_SESSION') or 'KDE' in desktop or os.environ.get('WAYLAND_DISPLAY'))


def _kwin_run(js_body: str, expect_tag: str | None = None, timeout: float = 2.5) -> str | None:
    """Executa um script JS no KWin (Plasma 6 Wayland) e opcionalmente lê a saída JSON pelo journal."""
    if not _kwin_available():
        return None
    path = ''
    plugin = f'minerva_ctl_{os.getpid()}_{uuid.uuid4().hex[:8]}'
    try:
        with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False, encoding='utf-8') as f:
            f.write(js_body)
            path = f.name
        r1 = subprocess.run(
            ['qdbus6', 'org.kde.KWin', '/Scripting', 'org.kde.kwin.Scripting.loadScript', path, plugin],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        sid = r1.stdout.strip()
        if r1.returncode != 0 or not sid.isdigit():
            return None
        subprocess.run(
            ['qdbus6', 'org.kde.KWin', f'/Scripting/Script{sid}', 'org.kde.kwin.Script.run'],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        subprocess.run(
            ['qdbus6', 'org.kde.KWin', '/Scripting', 'org.kde.kwin.Scripting.unloadScript', plugin],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        if not expect_tag:
            return ''
        prefix = expect_tag + ':'
        for _ in range(5):
            j = subprocess.run(
                ['journalctl', '--user', '-u', 'plasma-kwin_wayland.service', '-n', '40', '--no-pager', '-o', 'cat'],
                capture_output=True, text=True, timeout=timeout, check=False,
            )
            for line in reversed(j.stdout.splitlines()):
                idx = line.find(prefix)
                if idx != -1:
                    return line[idx + len(prefix):]
            time.sleep(0.03)
        return None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


_KWIN_HELPERS_JS = '''
var PROTECTED = %s;
function normTxt(s) {
    return String(s || "").toLowerCase()
        .replace(/[àáâãä]/g, "a").replace(/[èéêë]/g, "e").replace(/[ìíîï]/g, "i")
        .replace(/[òóôõö]/g, "o").replace(/[ùúûü]/g, "u").replace(/ç/g, "c")
        .replace(/[^a-z0-9+.# ]+/g, " ").trim();
}
function isProtected(w) {
    var cls = String(w.resourceClass || "").toLowerCase();
    var rname = String(w.resourceName || "").toLowerCase();
    var desk = String(w.desktopFileName || "").toLowerCase().replace(/\\.desktop$/, "");
    var title = String(w.caption || "").toLowerCase().trim();
    if (!cls && !rname && !desk) return true;
    if (cls.indexOf("computer-use-linux") === 0) return true;
    if (PROTECTED[cls] || PROTECTED[rname] || PROTECTED[desk]) return true;
    if (title === "minerva" && cls !== "auren" && desk !== "auren") return true;
    return false;
}
function matchesSpec(w, spec) {
    var cls = String(w.resourceClass || "").toLowerCase();
    var rname = String(w.resourceName || "").toLowerCase();
    var desk = String(w.desktopFileName || "").toLowerCase().replace(/\\.desktop$/, "");
    var isFfpwa = (cls.indexOf("ffpwa-") === 0 || desk.indexOf("ffpwa-") === 0);
    if (spec.exclude_ffpwa && isFfpwa) return false;
    var classes = spec.classes || [];
    if (spec.pwa) {
        for (var i = 0; i < classes.length; i++) {
            if (cls === classes[i] || desk === classes[i]) return true;
        }
        return false;
    }
    if (isFfpwa) return false;
    for (var i = 0; i < classes.length; i++) {
        var c = classes[i];
        if (cls === c || desk === c || rname === c) return true;
    }
    var nTitle = normTxt(w.caption || "");
    if (!nTitle) return false;
    if (spec.title_query) {
        var q = spec.title_query;
        if (cls === q || desk === q || rname === q) return true;
        if (nTitle === q || (q.length >= 4 && nTitle.indexOf(q) !== -1)) return true;
    }
    var isBrowser = (cls.indexOf("firefox") !== -1 || cls.indexOf("vivaldi") !== -1 || cls.indexOf("chrom") !== -1 || cls.indexOf("brave") !== -1);
    if (!isBrowser && spec.names) {
        for (var j = 0; j < spec.names.length; j++) {
            var n = spec.names[j];
            if (n.length >= 3 && (nTitle === n || nTitle.indexOf(n + " ") === 0 || (nTitle.length > n.length && nTitle.lastIndexOf(" " + n) === nTitle.length - n.length - 1))) {
                return true;
            }
        }
    }
    return false;
}
''' % json.dumps({p: True for p in sorted(_PROTECTED_WINDOWS)})


def _kwin_list_windows() -> list[dict] | None:
    tag = f'MWL_{uuid.uuid4().hex[:8]}'
    js = _KWIN_HELPERS_JS + f'''
var out = [];
var wins = Array.prototype.slice.call(workspace.stackingOrder || workspace.windowList()).reverse();
for (var i = 0; i < wins.length; i++) {{
    var w = wins[i];
    if (!w.normalWindow || isProtected(w)) continue;
    out.push({{
        cls: String(w.resourceClass || ""),
        name: String(w.resourceName || ""),
        desktop: String(w.desktopFileName || ""),
        pid: Number(w.pid || 0),
        title: String(w.caption || ""),
        id: String(w.internalId), screen:String(w.output.name),
        active: w===workspace.activeWindow,
        here: (w.onAllDesktops || w.desktops.indexOf(workspace.currentDesktop)>=0)
              && (!w.activities || !w.activities.length || w.activities.indexOf(workspace.currentActivity)>=0),
        min: Boolean(w.minimized)
    }});
}}
print("{tag}:" + JSON.stringify(out));
'''
    raw = _kwin_run(js, expect_tag=tag)
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else None
    except ValueError:
        return None


def _app_match_spec(app: App) -> dict:
    classes = list(app.match_classes)
    if not classes and app.wm_class:
        classes = [app.wm_class.strip().lower()]
    return {
        'classes': classes,
        'names': [] if app.pwa_id else list(app.names),
        'pwa': bool(app.pwa_id),
        'exclude_ffpwa': not bool(app.pwa_id),
    }


def _kwin_focus_apps(apps: list[App]) -> dict[int, bool]:
    """Traz janelas já abertas para a frente em uma única chamada ao KWin (~20 ms)."""
    if not apps or not _kwin_available():
        return {}
    specs = [_app_match_spec(a) for a in apps]
    tag = f'MWF_{uuid.uuid4().hex[:8]}'
    js = _KWIN_HELPERS_JS + f'''
var specs = {json.dumps(specs)};
var res = {{}};
var wins = workspace.windowList();
for (var s = 0; s < specs.length; s++) {{
    var sp = specs[s];
    if ((!sp.classes || !sp.classes.length) && (!sp.names || !sp.names.length)) continue;
    var hit = null;
    for (var i = 0; i < wins.length; i++) {{
        var w = wins[i];
        if (!w.normalWindow || isProtected(w)) continue;
        if (matchesSpec(w, sp)) {{
            if (w.minimized) w.minimized = false;
            hit = w;
        }}
    }}
    if (hit !== null) {{
        workspace.activeWindow = hit;
        res[String(s)] = String(hit.internalId);
    }}
}}
print("{tag}:" + JSON.stringify(res));
'''
    raw = _kwin_run(js, expect_tag=tag)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if parsed:
            try:
                _verify_windows({wid: {'min': False} for wid in parsed.values()}, timeout=0.6)
            except ActionError:
                pass
        return {int(k): bool(v) for k, v in parsed.items()}
    except (ValueError, TypeError):
        return {}


def _retry_layout(changes):
    """Reaplica só as coordenadas por ID após a restauração assíncrona do Plasma."""
    from minerva_voice.kwin_windows import _KWIN_TILE_ENGINE_JS
    js = _KWIN_HELPERS_JS + _KWIN_TILE_ENGINE_JS + """
var pending=%s;
workspace.windowList().forEach(function(w){
    var s=pending[String(w.internalId)];
    if (!s || !w.normalWindow || isProtected(w) || w.fullScreen || w.maximizeMode ||
        w.move || w.resize || (s.screen && String(w.output.name)!==s.screen)) return;
    if (s.tile) {
        var leaves=[];
        collectLeafTiles(workspace.tilingForScreen(w.output).rootTile,leaves);
        var t=leaves.find(function(x){return JSON.stringify(coords(x.absoluteGeometry))===JSON.stringify(s.tile);});
        if (t) {w.tile=null; w.tile=t;}
    } else if (s.geom && !w.tile) {
        var g=s.geom;
        w.frameGeometry=rect(g[0],g[1],g[2],g[3]);
    }
});
""" % json.dumps(changes)
    _kwin_run(js)


def _verify_windows(expected: dict, timeout: float = 1.35) -> None:
    # Uma leitura independente, depois de o cliente Wayland processar a solicitação.
    if not expected:
        return
    from minerva_voice.workspaces import record_ids
    record_ids(expected)
    tag = 'MCHECK_' + uuid.uuid4().hex
    js = '''
var ids = %s, out = {};
var wins = workspace.windowList();
for (var i=0; i<wins.length; i++) {
    var w=wins[i], id=String(w.internalId);
    if (ids.indexOf(id)<0) continue;
    var g=w.frameGeometry;
    out[id]={min:w.minimized, active:workspace.activeWindow===w, max:w.maximizeMode,
        full:w.fullScreen, above:w.keepAbove, below:w.keepBelow, borderless:w.noBorder,
        all:w.onAllDesktops, opacity:w.opacity, screen:String(w.output.name),
        desk:w.desktops.map(function(d){return String(d.id);}),
        geom:[g.x,g.y,g.width,g.height], tiled:!!w.tile,
        tile:w.tile ? [w.tile.absoluteGeometry.x,w.tile.absoluteGeometry.y,
                       w.tile.absoluteGeometry.width,w.tile.absoluteGeometry.height] : null};
}
print("%s:"+JSON.stringify(out));
''' % (json.dumps(list(expected)), tag)
    start = time.monotonic()
    layout = any(v and ('geom' in v or v.get('tile')) for v in expected.values())
    # restaurar-posicao-fixa aplica uma geometria 200 ms depois de desmaximizar.
    # Aguarde o temporizador mesmo que o primeiro quadro pareça correto.
    if layout:
        time.sleep(min(.32, timeout))
    retried = False
    stable = False
    actual = {}
    while True:
        raw = _kwin_run(js, expect_tag=tag)
        if raw:
            actual = json.loads(raw)
            pending = {wid: want for wid, want in expected.items()
                       if not _matches_state(actual.get(wid), want)}
            if not pending and (not layout or stable):
                return
            stable = not pending
            if layout and pending and not retried:
                changes = {wid: want for wid, want in pending.items()
                           if want and (want.get('geom') or want.get('tile'))
                           and not want.get('max') and not want.get('full')
                           and wid in actual and not actual[wid].get('max')}
                if changes:
                    _retry_layout(changes)
                    retried = True
        if time.monotonic() - start >= timeout:
            for wid, want in expected.items():
                state = actual.get(wid)
                if want and want.get('geom') and state and not _matches_state(state, want):
                    raise ActionError(f"KWin não confirmou a posição. Pedido {want['geom']}, observado {state.get('geom')}.")
            raise ActionError('KWin não confirmou a mudança. Confira se há diálogo aberto ou restrição do aplicativo.')
        time.sleep(0.09)


def _matches_state(state, want):
    if state is None or want is None:
        return state is want
    for key, value in want.items():
        if key == 'geom':
            if len(state.get(key, [])) != 4 or any(abs(a-b)>4 for a,b in zip(state[key], value)):
                return False
        elif key == 'opacity':
            if abs(state.get(key, -1)-value)>0.01:
                return False
        elif state.get(key) != value:
            return False
    return bool(want)


def _kwin_close_specs(specs: list[dict]) -> dict[int, int] | None:
    """Fecha janelas com segurança via KWin native closeWindow() em uma única chamada (~20 ms)."""
    if not specs or not _kwin_available():
        return None
    tag = f'MWC_{uuid.uuid4().hex[:8]}'
    js = _KWIN_HELPERS_JS + f'''
var specs = {json.dumps(specs)};
var counts = {{}};
var closedIds = {{}};
var wins = workspace.windowList();
for (var s = 0; s < specs.length; s++) {{
    var c = 0;
    var sp = specs[s];
    for (var i = 0; i < wins.length; i++) {{
        var w = wins[i];
        if (!w.normalWindow || isProtected(w)) continue;
        var wid = String(w.internalId || i);
        if (closedIds[wid]) continue;
        if (matchesSpec(w, sp)) {{
            w.closeWindow();
            closedIds[wid] = true;
            c++;
        }}
    }}
    counts[String(s)] = c;
}}
print("{tag}:" + JSON.stringify([counts,Object.keys(closedIds)]));
'''
    raw = _kwin_run(js, expect_tag=tag)
    if not raw:
        return None
    try:
        parsed, ids = json.loads(raw)
        if ids:
            try:
                _verify_windows({wid: None for wid in ids}, timeout=2.5)
            except ActionError:
                pass
        return {int(k): int(v) for k, v in parsed.items()}
    except (ValueError, TypeError):
        return None


def _launch_direct(app: App) -> subprocess.Popen | None:
    """Abre o aplicativo pelo comando direto do .desktop (sem passar pelo wrapper lento), com fallback."""
    proc: subprocess.Popen | None = None
    if app.exec_argv and not app.terminal and _exec_exists(app.exec_argv):
        if app.working_dir:
            proc = _spawn(app.exec_argv, cwd=app.working_dir)
        else:
            proc = _spawn(app.exec_argv)
    else:
        desktop_id = app.id
        if shutil.which('gtk-launch'):
            proc = _spawn(['gtk-launch', desktop_id])
        elif shutil.which('kioclient'):
            proc = _spawn(['kioclient', 'exec', app.path])
        else:
            proc = _spawn(['gio', 'launch', app.path])
    tracker = _LAUNCH_PROCS.get()
    if tracker is not None and proc is not None:
        tracker[app.name] = proc
    return proc


def _normalize_name_list(raw: list[str] | str) -> list[str]:
    if isinstance(raw, str):
        items = [raw]
    else:
        items = [str(x) for x in raw]
    cleaned: list[str] = []
    for item in items:
        item = item.strip()
        if not item:
            continue
        # Só divide "A, B e C" se a string inteira não corresponder a um aplicativo real
        if ',' in item or ';' in item or re.search(r'\s+e\s+', item, re.I):
            app, sc = find_app(item)
            if app is None or sc < 0.72:
                parts = re.split(r'\s*(?:,|;|\be\b)\s*', item, flags=re.I)
                cleaned.extend(p.strip() for p in parts if p.strip())
                continue
        cleaned.append(item)
    return cleaned


def _format_pt_list(items: list[str]) -> str:
    if not items:
        return ''
    if len(items) == 1:
        return items[0]
    return ', '.join(items[:-1]) + ' e ' + items[-1]


def _local_target(app_name, raw):
    """Abre um caminho local existente sem shell e sem transmitir seu conteúdo."""
    home = Path.home()
    vault = home / 'Documentos/Obsidian Vault'
    if not raw.strip() or app_name not in ('Obsidian','VSCodium','Dolphin'):
        raise ActionError('Indique o aplicativo e o caminho ou nome da nota.')
    path = Path(raw).expanduser()
    if app_name == 'Obsidian':
        if path.suffix.lower() != '.md':
            path = Path(str(path)+'.md')
        if not path.is_absolute():
            if len(path.parts)==1:
                hits = [f for f in vault.rglob('*.md') if f.name.casefold()==path.name.casefold()]
                if len(hits)!=1:
                    raise ActionError('Não há uma nota única com esse nome. Informe o caminho dentro do cofre.')
                path = hits[0]
            else:
                path = vault / path
    elif not path.is_absolute():
        path = home / path
    path = path.resolve()
    if not path.is_relative_to(home) or not (path.is_file() or path.is_dir()):
        raise ActionError('Use um caminho existente na pasta pessoal.')
    label = path.name
    if app_name=='Obsidian':
        if not path.is_relative_to(vault.resolve()) or not path.is_file() or path.suffix.lower()!='.md':
            raise ActionError('Nota fora do cofre.')
        argv = ['xdg-open','obsidian://open?' + urllib.parse.urlencode({'path':str(path)},quote_via=urllib.parse.quote)]
        label = path.stem
    elif app_name=='Dolphin':
        if not path.is_dir():
            raise ActionError('Informe uma pasta para o Dolphin.')
        argv = ['dolphin',str(path)]
    else:
        argv = ['codium','--reuse-window','--',str(path)]
    app, score = find_app(app_name)
    if not app or score<.9:
        raise ActionError('Aplicativo não encontrado.')
    proc = _spawn(argv)
    deadline = time.monotonic() + 5
    classes = {x.lower() for x in app.match_classes}
    while time.monotonic() < deadline:
        for win in _kwin_list_windows() or []:
            if win['cls'].lower() not in classes or win['min']:
                continue
            if re.search(r'(?<!\w)' + re.escape(label) + r'(?!\w)', win['title'], re.I):
                return f'O título da janela de {app_name} mostra {label}.'
        time.sleep(.25)
    rc = proc.poll() if proc is not None and hasattr(proc, 'poll') else None
    if rc not in (None, 0):
        raise ActionError(f'Falha ao abrir {app_name} com {label} (código {rc}).')
    return f'Iniciei {app_name} com {label} (carregando).'


def _window_matches(specs):
    tag = 'MOPEN_' + uuid.uuid4().hex
    js = _KWIN_HELPERS_JS + """
var specs=%s, wins=workspace.windowList(), ids=[];
specs.forEach(function(sp){
    ids.push(wins.filter(function(w){return w.normalWindow && !isProtected(w) && matchesSpec(w,sp);})
                 .map(function(w){return String(w.internalId);}));
});
print("%s:"+JSON.stringify(ids));
""" % (json.dumps(specs),tag)
    raw = _kwin_run(js, expect_tag=tag)
    if raw is None:
        raise ActionError('KWin indisponível para verificar abertura.')
    return [set(group) for group in json.loads(raw)]


def _is_slow_launch_app(app: App) -> bool:
    if getattr(app, 'pwa_id', '') or getattr(app, 'flatpak_id', '') or getattr(app, 'waydroid_pkg', ''):
        return True
    low = (str(getattr(app, 'id', '')) + ' ' + str(getattr(app, 'short_cmd', ''))).lower()
    return any(tok in low for tok in ('firefox', 'chrom', 'brave', 'electron', 'discord', 'steam', 'obsidian', 'claude', 'chatgpt'))


def _open_checked(names, new_window):
    queries = _normalize_name_list(names)
    specs = []
    labels = []
    apps = []
    for q in queries:
        app, score = find_app(q)
        if not app or score < .72:
            raise ActionError(f'Aplicativo não identificado: {q}.')
        specs.append(_app_match_spec(app))
        labels.append(app.name)
        apps.append(app)
    if not queries:
        raise ActionError('Informe o nome de um aplicativo.')
    try:
        old = _window_matches(specs) if new_window else [set() for _ in specs]
        kwin_ok = True
    except ActionError:
        old = [set() for _ in specs]
        kwin_ok = False
    procs: dict[str, subprocess.Popen] = {}
    token = _LAUNCH_PROCS.set(procs)
    try:
        open_apps(queries, new_window=new_window)
    finally:
        _LAUNCH_PROCS.reset(token)
    if not kwin_ok:
        return f'Iniciei {_format_pt_list(labels)}.'
    timeout = 6.0 if any(_is_slow_launch_app(a) for a in apps) else 3.5
    deadline = time.monotonic() + timeout
    while True:
        try:
            current = _window_matches(specs)
        except ActionError:
            return f'Iniciei {_format_pt_list(labels)} (carregando a janela).'
        ready = [label for label, now, before in zip(labels, current, old) if now - before]
        absent = [label for label, now, before in zip(labels, current, old) if not now - before]
        if len(current) == len(specs) and not absent:
            return f'Janelas confirmadas pelo KWin: {_format_pt_list(labels)}.'
        for label in absent:
            proc = procs.get(label)
            if proc is not None and hasattr(proc, 'poll'):
                rc = proc.poll()
                if rc not in (None, 0):
                    raise ActionError(f'Falha ao abrir {label} (código {rc}).')
        if time.monotonic() >= deadline:
            if ready:
                return f'Janelas confirmadas: {_format_pt_list(ready)}. Iniciei {_format_pt_list(absent)} (carregando a janela).'
            return f'Iniciei {_format_pt_list(absent or labels)} (carregando a janela).'
        time.sleep(.18)


def open_app(name: str, *, new_window: bool = False) -> str:
    app, score = find_app(name)
    if app is None or score < 0.72:
        raise ActionError(f'Não achei um aplicativo chamado "{name}".')
    if not new_window and (app.match_classes or app.wm_class):
        focused = _kwin_focus_apps([app])
        if focused.get(0):
            return f'{app.name} já estava aberto: trouxe a janela para a frente.'
    _launch_direct(app)
    return f'Abrindo {app.name}.'


def open_apps(names: list[str] | str, *, new_window: bool = False) -> str:
    """Abre ou traz para a frente vários aplicativos de uma vez, em paralelo."""
    queries = _normalize_name_list(names)
    if not queries:
        raise ActionError('Diga qual aplicativo abrir.')
    if len(queries) == 1:
        return open_app(queries[0], new_window=new_window)

    resolved: list[App] = []
    seen_ids: set[str] = set()
    missing: list[str] = []
    for q in queries:
        app, score = find_app(q)
        if app is None or score < 0.72:
            missing.append(q)
            continue
        if app.id not in seen_ids:
            seen_ids.add(app.id)
            resolved.append(app)

    if not resolved:
        raise ActionError(f'Não achei: {_format_pt_list(missing)}.')

    focused_map: dict[int, bool] = {}
    if not new_window:
        focusable_idx = [i for i, a in enumerate(resolved) if a.match_classes or a.wm_class]
        if focusable_idx:
            res = _kwin_focus_apps([resolved[i] for i in focusable_idx])
            for pos, idx in enumerate(focusable_idx):
                if res.get(pos):
                    focused_map[idx] = True

    opened: list[str] = []
    brought: list[str] = []
    for i, app in enumerate(resolved):
        if focused_map.get(i):
            brought.append(app.name)
        else:
            _launch_direct(app)
            opened.append(app.name)

    parts = []
    if opened:
        parts.append(f'Abrindo {_format_pt_list(opened)}.')
    if brought:
        parts.append(f'Janelas desminimizadas: {_format_pt_list(brought)}.')
    if missing:
        parts.append(f'Não achei: {_format_pt_list(missing)}.')
    return ' '.join(parts)


def _safe_force_stop(app: App) -> bool:
    """Força encerramento seguro (SIGTERM / flatpak kill) apenas quando force=True e sem risco a outros apps."""
    if app.pwa_id:
        # PWAs compartilham o processo firefox-bin: nunca matar o runtime compartilhado!
        return False
    if app.flatpak_id and shutil.which('flatpak'):
        ps = subprocess.run(
            ['flatpak', 'ps', '--columns=application'], capture_output=True, text=True, timeout=3, check=False
        )
        if any(line.strip() == app.flatpak_id for line in ps.stdout.splitlines()):
            res = subprocess.run(['flatpak', 'kill', app.flatpak_id], capture_output=True, timeout=5, check=False)
            return res.returncode == 0
        return False
    if not app.exec_argv:
        return False
    target = os.path.basename(app.exec_argv[0])
    if os.path.basename(app.exec_argv[0]) == 'env':
        target = ''
        for tok in app.exec_argv[1:]:
            if not tok.startswith('-') and '=' not in tok:
                target = os.path.basename(tok)
                break
    t_low = target.lower()
    if not t_low or t_low in _GENERIC_BINS or t_low in _PROTECTED_WINDOWS:
        return False
    uid = os.getuid()
    self_pid, ppid = os.getpid(), os.getppid()
    killed = False
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid <= 1 or pid in (self_pid, ppid):
            continue
        try:
            st = os.stat(f'/proc/{pid}')
            if st.st_uid != uid:
                continue
            raw_cmd = Path(f'/proc/{pid}/cmdline').read_bytes()
        except OSError:
            continue
        if not raw_cmd:
            continue
        argv0 = raw_cmd.split(b'\x00', 1)[0].decode('utf-8', 'ignore')
        base = os.path.basename(argv0).lower()
        if base != t_low:
            continue
        if base in _PROTECTED_WINDOWS:
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            killed = True
        except OSError:
            pass
    return killed


def close_app(name: str, *, force: bool = False) -> str:
    return close_apps([name], force=force)


def close_apps(names: list[str] | str, *, force: bool = False) -> str:
    """Fecha um ou vários aplicativos com segurança pela janela nativa do KWin (~20 ms)."""
    queries = _normalize_name_list(names)
    if not queries:
        raise ActionError('Diga qual aplicativo fechar.')

    specs: list[dict] = []
    entries: list[tuple[str, App | None]] = []
    seen_keys: set[str] = set()

    for q in queries:
        app, score = find_app(q)
        if app is not None and score >= 0.72:
            if app.id in seen_keys:
                continue
            seen_keys.add(app.id)
            entries.append((app.name, app))
            specs.append(_app_match_spec(app))
        else:
            nq = norm(q)
            if not nq or nq in seen_keys:
                continue
            seen_keys.add(nq)
            entries.append((q, None))
            specs.append({'classes': [], 'names': [], 'pwa': False, 'exclude_ffpwa': True, 'title_query': nq})

    if not entries:
        raise ActionError('Nenhum aplicativo válido informado.')

    counts = _kwin_close_specs(specs)
    if counts is None:
        if not force:
            raise ActionError('Não consegui falar com o gerenciador de janelas (KWin) agora.')
        counts = {i: 0 for i in range(len(entries))}

    closed: list[str] = []
    forced: list[str] = []
    not_open: list[str] = []
    for i, (label, app) in enumerate(entries):
        if counts.get(i, 0) > 0:
            closed.append(label)
        elif force and app is not None and _safe_force_stop(app):
            forced.append(label)
        else:
            not_open.append(label)

    parts = []
    if closed:
        parts.append(f'Fechei {_format_pt_list(closed)}.')
    if forced:
        parts.append(f'Solicitei encerramento de {_format_pt_list(forced)}. Saída do processo não confirmada.')
    if not_open:
        if len(not_open) == 1 and not closed and not forced:
            parts.append(f'Não encontrei janela de {not_open[0]}.')
        else:
            parts.append(f'Não encontrei janelas de {_format_pt_list(not_open)}.')
    return ' '.join(parts)


def list_open_apps(query: str = '', refresh: bool = False) -> str:
    """Lista os aplicativos abertos agora no KWin, ou busca apps instalados (com refresh opcional)."""
    apps = list_apps(force=refresh)
    q = norm(query)
    if q:
        hits = []
        for a in sorted(apps, key=lambda x: x.name.lower()):
            hay = ' '.join([*a.names, *a.keywords, norm(a.kind), norm(a.category), norm(a.pwa_domain), norm(a.short_cmd)])
            if q in hay:
                meta = f'PWA Firefox · {a.pwa_domain}' if (a.pwa_id and a.pwa_domain) else (a.kind or 'nativo')
                hits.append(f'- {a.name} [{meta}] → {a.short_cmd or a.id}')
        return (f'Aplicativos encontrados para "{query}":\n' + '\n'.join(hits[:40])) if hits else f'Nenhum aplicativo instalado encontrado para "{query}".'

    wins = _kwin_list_windows()
    if wins is None:
        return 'Não consegui consultar as janelas abertas pelo KWin agora.'
    if not wins:
        return 'Nenhum aplicativo aberto no momento.'

    by_class: dict[str, App] = {}
    for a in apps:
        for c in a.match_classes:
            by_class.setdefault(c, a)

    lines = []
    for w in wins:
        cls = (w.get('cls') or '').lower()
        desk = (w.get('desktop') or '').lower().removesuffix('.desktop')
        rname = (w.get('name') or '').lower()
        app = by_class.get(cls) or by_class.get(desk) or (None if cls.startswith('ffpwa-') else by_class.get(rname))
        title = (w.get('title') or '').strip()
        if app:
            tag = f'PWA Firefox · {app.pwa_domain}' if (app.pwa_id and app.pwa_domain) else (app.kind or 'nativo')
            lines.append(f'- {app.name} [{tag}] — janela "{title}"' if title and title.lower() != app.name.lower() else f'- {app.name} [{tag}]')
        else:
            lines.append(f'- "{title or cls or desk}" ({w.get("cls") or w.get("desktop")})')
    header = 'Catálogo atualizado. Aplicativos abertos agora:\n' if refresh else 'Aplicativos abertos agora:\n'
    return header + '\n'.join(lines)


# -- sites e pesquisa ------------------------------------------------------------------------

SITES = {
    'youtube': 'https://www.youtube.com',
    'spotify': 'https://open.spotify.com',
    'gmail': 'https://mail.google.com',
    'email': 'https://mail.google.com',
    'agenda': 'https://calendar.google.com',
    'google agenda': 'https://calendar.google.com',
    'drive': 'https://drive.google.com',
    'google drive': 'https://drive.google.com',
    'github': 'https://github.com',
    'whatsapp web': 'https://web.whatsapp.com',
    'netflix': 'https://www.netflix.com',
    'chatgpt': 'https://chatgpt.com',
    'claude': 'https://claude.ai',
    'notion': 'https://www.notion.so',
    'instagram': 'https://www.instagram.com',
    'twitter': 'https://x.com',
    'x': 'https://x.com',
    'linkedin': 'https://www.linkedin.com',
    'mapas': 'https://maps.google.com',
    'google maps': 'https://maps.google.com',
    'tradutor': 'https://translate.google.com',
}
_DOMAIN = re.compile(r'^[a-z0-9-]+(\.[a-z0-9-]+)+(/\S*)?$')


def resolve_site(text: str) -> str | None:
    q = norm(text)
    q = re.sub(r'^(o|a)\s+', '', q)
    q = re.sub(r'^(site|pagina)\s+(do|da|de)?\s*', '', q).strip()
    if q in SITES:
        return SITES[q]
    spoken = q.replace(' ponto ', '.').replace(' ', '')
    if _DOMAIN.match(spoken):
        return 'https://' + spoken
    return None


def open_url(url: str) -> str:
    url = url.strip()
    if not re.match(r'^https?://', url):
        site = resolve_site(url)
        if not site:
            raise ActionError('Endereço inválido.')
        url = site
    _spawn(['xdg-open', url])
    host = urllib.parse.urlparse(url).netloc.removeprefix('www.')
    label = next((k for k, v in SITES.items() if v == url), '') or host
    return f'Abrindo {label.capitalize() if label != host else host}.'


def web_search(query: str) -> str:
    query = query.strip()
    if not query:
        raise ActionError('Pesquisa vazia.')
    _spawn(['xdg-open', 'https://www.google.com/search?q=' + urllib.parse.quote_plus(query)])
    return f'Pesquisando {query}.'


# -- mídia, volume e sessão ----------------------------------------------------------------------


def media(action: str) -> str:
    cmds = {
        'play': ['play'], 'pause': ['pause'], 'toggle': ['play-pause'],
        'next': ['next'], 'previous': ['previous'], 'stop': ['stop'],
    }
    if action not in cmds:
        raise ActionError(f'Ação de mídia desconhecida: {action}')
    players: list[str] = []
    if shutil.which('playerctl'):
        res_l = subprocess.run(['playerctl', '-l'], capture_output=True, text=True, timeout=2, check=False)
        players = [p.strip() for p in res_l.stdout.splitlines() if p.strip()]
    ext_playing = False
    wp_playing = False
    for p in players:
        st = subprocess.run(['playerctl', '-p', p, 'status'], capture_output=True, text=True, timeout=2, check=False).stdout.strip().lower()
        if p == 'cambrith_wallpaper':
            wp_playing = (st == 'playing')
        elif st == 'playing':
            if not ext_playing:
                target = p
            ext_playing = True
    if wp_playing or not ext_playing:
        return wallpaper_music(action)
    # Mantenha o mesmo player durante toda a operação.
    def query(*args):
        res = subprocess.run(['playerctl', '-p', target, *args], capture_output=True,
                             text=True, timeout=2, check=False)
        if res.returncode:
            raise ActionError('O reprodutor não confirmou a operação.')
        return res.stdout.strip()

    track = ('metadata', '--format', '{{mpris:trackid}} {{xesam:title}}')
    changing = action in ('next', 'previous')
    old = query(*track) if changing else ''
    old_status = query('status') if action == 'toggle' else ''
    query(*cmds[action])
    if action == 'toggle':
        goal = 'Paused' if old_status == 'Playing' else 'Playing'
    else:
        goal = {'play': 'Playing', 'pause': 'Paused', 'stop': 'Stopped'}.get(action)
    for _ in range(10):
        try:
            observed = query(*track) if changing else query('status')
        except ActionError:
            observed = ''
        if changing:
            if old and observed and observed != old:
                return 'Faixa alterada.'
            if action == 'previous':
                try:
                    pos = float(query('position') or 99)
                    if pos < 4.0:
                        return 'Faixa reiniciada.'
                except (ActionError, ValueError):
                    pass
        elif observed == goal:
            return {'Paused': 'Pausado.', 'Playing': 'Tocando.', 'Stopped': 'Parado.'}[goal]
        time.sleep(0.1)
    return 'Comando enviado ao reprodutor.'


def volume(action: str, value: int | None = None) -> str:
    sink = '@DEFAULT_AUDIO_SINK@'
    if not shutil.which('wpctl'):
        raise ActionError('wpctl não está disponível.')

    def command(*args):
        res = subprocess.run(['wpctl', *args], capture_output=True, text=True, timeout=3, check=False,
                             env={**os.environ,'LC_ALL':'C'})
        if res.returncode:
            raise ActionError('O PipeWire não respondeu ao controle de áudio.')
        return res.stdout

    def read():
        output = command('get-volume', sink)
        match = re.search(r'Volume:\s*([0-9.]+)',output)
        if not match:
            raise ActionError('Volume não disponível.')
        return round(float(match[1])*100), '[MUTED]' in output

    level, muted = read()
    if action in ('mute','unmute'):
        muted = action=='mute'
        command('set-mute',sink,'1' if muted else '0')
    elif action in ('up','down','set'):
        if value is None and action!='set':
            value=10
        if value is None or not 0<=value<=100:
            raise ActionError('Escolha um valor de 0 a 100.')
        if action == 'up' and level>100:
            raise ActionError('A saída já está amplificada.')
        level = value if action=='set' else (min(100,level+value) if action=='up' else max(0,level-value))
        command('set-volume',sink,f'{level}%')
    elif action!='status':
        raise ActionError('Ação de volume inválida.')
    for _ in range(6):
        actual, silent = read()
        if abs(actual - level) <= 1 and silent == muted:
            return f'Volume em {actual} por cento.' + (' Som silenciado.' if silent else ' Som ligado.')
        time.sleep(.06)
    raise ActionError(f'Ajuste não confirmado. Volume observado de {actual}%.')


def lock_screen() -> str:
    _spawn(['loginctl', 'lock-session'])
    return 'Tela bloqueada.'


class ActionError(Exception):
    pass


# -- data e hora (relógio do computador, no fuso do Mestre) --------------------------------------

_DIAS = ['segunda-feira', 'terça-feira', 'quarta-feira', 'quinta-feira', 'sexta-feira', 'sábado', 'domingo']
_MESES = ['janeiro', 'fevereiro', 'março', 'abril', 'maio', 'junho', 'julho', 'agosto', 'setembro',
          'outubro', 'novembro', 'dezembro']


def now_text() -> str:
    """Ex.: 'sexta-feira, 11 de dezembro de 2026, 21:30 (horário de Brasília, UTC-03:00)'."""
    from datetime import datetime

    now = datetime.now().astimezone()
    off = now.utcoffset()
    minutes = int(off.total_seconds() // 60) if off else 0
    sign = '+' if minutes >= 0 else '-'
    hh, mm = divmod(abs(minutes), 60)
    zone = getattr(now.tzinfo, 'key', '') or os.environ.get('TZ', '')
    if not zone:
        try:
            zone = os.path.realpath('/etc/localtime').split('zoneinfo/')[-1]
        except OSError:
            zone = ''
    label = 'horário de Brasília' if zone == 'America/Sao_Paulo' else (zone or 'horário local')
    return (
        f'{_DIAS[now.weekday()]}, {now.day} de {_MESES[now.month - 1]} de {now.year}, '
        f'{now:%H:%M} ({label}, UTC{sign}{hh:02d}:{mm:02d})'
    )


def owner_text() -> str:
    """O que a Minerva sabe do Mestre (memória da persona no OpenJarvis)."""
    try:
        return (Path.home() / '.openjarvis/personas/minerva/USER.md').read_text(encoding='utf-8').strip()[:1500]
    except OSError:
        return 'Pseudônimo do dono: Cambrith. Trate-o por "Mestre".'


def run_command(command: str, timeout: float = 60) -> str:
    """Roda um comando no bash do Mestre e devolve a saída (cortada)."""
    command = command.strip()
    if not command:
        raise ActionError('Comando vazio.')
    try:
        res = subprocess.run(
            ['bash', '-lc', command], capture_output=True, text=True, timeout=timeout,
            cwd=str(Path.home()), stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return f'O comando passou de {int(timeout)} s e foi interrompido.'
    out = (res.stdout or '') + (('\n' + res.stderr) if res.stderr else '')
    out = out.strip()
    if len(out) > 3000:
        out = out[:1500] + '\n…\n' + out[-1400:]
    return f'código {res.returncode}\n{out}' if out else f'código {res.returncode} (sem saída)'


# -- ferramentas (Gemini Live e MCP) -----------------------------------------------------------------

TOOL_DECLARATIONS = [
    {
        'name':'abrir_local',
        'description':'Abre pasta no Dolphin, arquivo ou projeto no VSCodium ou nota existente no Obsidian. Confere o nome no título da janela.',
        'parameters':{'type':'OBJECT','required':['app','path'],'properties':{
            'app':{'type':'STRING','enum':['Dolphin','VSCodium','Obsidian']},
            'path':{'type':'STRING','description':'Caminho local na pasta pessoal ou nome exato da nota do cofre'},
        }},
    },
    {
        'name':'rotina',
        'description':'Lista (list), salva (save), executa (run) rotinas de janelas ou desfaz (undo) a última organização temporária. Não fecha apps nem desfaz mudanças permanentes no Meta+T.',
        'parameters':{'type':'OBJECT','required':['action'],'properties':{
            'action':{'type':'STRING','enum':['list','run','save','undo']},
            'name':{'type':'STRING','description':'Nome da rotina, como estudo, pesquisa, desenvolvimento ou arquivos'},
            'apps':{'type':'ARRAY','items':{'type':'STRING'},'description':'Dois a seis apps instalados, ao salvar'},
            'preset':{'type':'STRING','enum':['halves','columns','rows','master_stack','stack_master','top_stack','grid_2x2','thirds']},
            'ratios':{'type':'ARRAY','items':{'type':'NUMBER'}},
            'screen':{'type':'STRING'},
        }},
    },
    {
        'name': 'open_app',
        'description': (
            'Abre ou traz para a frente um ou vários aplicativos instalados (nativos, PWAs do Firefox, Flatpak, '
            'Waydroid) pelo comando direto, todos ao mesmo tempo sem atraso. Use name para 1 app ou names '
            'para abrir vários de uma vez.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'name': {'type': 'STRING', 'description': 'Nome de 1 aplicativo (use o nome exato do inventário)'},
                'names': {
                    'type': 'ARRAY',
                    'items': {'type': 'STRING'},
                    'description': 'Lista com vários aplicativos para abrir juntos em paralelo',
                },
                'new_window': {
                    'type': 'BOOLEAN',
                    'description': 'Se true, abre uma janela nova em vez de focar a janela já aberta',
                },
            },
        },
    },
    {
        'name': 'close_app',
        'description': (
            'Fecha com segurança um ou vários aplicativos abertos pelo KWin Wayland (inclusive múltiplos de uma vez), '
            'sem risco de perda de dados e sem afetar outros PWAs do Firefox. Use sempre em vez de pkill/killall. '
            'Só use force=true se o Mestre pedir explicitamente para forçar o encerramento ou fechar app na bandeja.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'name': {'type': 'STRING', 'description': 'Nome de 1 aplicativo para fechar'},
                'names': {
                    'type': 'ARRAY',
                    'items': {'type': 'STRING'},
                    'description': 'Lista com vários aplicativos para fechar todos de uma vez',
                },
                'force': {
                    'type': 'BOOLEAN',
                    'description': 'Padrão false. Só true se o Mestre pedir para forçar encerramento/matar app travado.',
                },
            },
        },
    },
    {
        'name': 'list_open_apps',
        'description': (
            'Lista quais aplicativos estão abertos agora na área de trabalho (pelo KWin) ou busca aplicativos '
            'instalados no catálogo (com refresh=true para recarregar apps recém-instalados).'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'query': {'type': 'STRING', 'description': 'Filtro opcional para buscar apps instalados por nome/tipo'},
                'refresh': {'type': 'BOOLEAN', 'description': 'Se true, relê todos os .desktop e PWAs do disco'},
            },
        },
    },
    {
        'name': 'open_url',
        'description': 'Abre um site ou endereço no navegador padrão (ex.: youtube, gmail, github.com).',
        'parameters': {'type': 'OBJECT', 'properties': {'url': {'type': 'STRING', 'description': 'URL completa ou nome do site'}}, 'required': ['url']},
    },
    {
        'name': 'open_web_search',
        'description': 'Abre uma pesquisa do Google no navegador para o Mestre ver.',
        'parameters': {'type': 'OBJECT', 'properties': {'query': {'type': 'STRING'}}, 'required': ['query']},
    },
    {
        'name': 'media',
        'description': 'Controla o player de mídia (Spotify, navegador…).',
        'parameters': {
            'type': 'OBJECT',
            'properties': {'action': {'type': 'STRING', 'enum': ['play', 'pause', 'toggle', 'next', 'previous', 'stop']}},
            'required': ['action'],
        },
    },
    {
        'name': 'volume',
        'description': 'Ajusta o volume do sistema.',
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'action': {'type': 'STRING', 'enum': ['up', 'down', 'set', 'mute', 'unmute', 'status']},
                'value': {'type': 'INTEGER', 'description': 'Porcentagem (0 a 100) para set, ou passo para up/down'},
            },
            'required': ['action'],
        },
    },
    {
        'name': 'get_datetime',
        'description': 'Data, dia da semana e hora atuais no relógio do computador do Mestre (fuso dele). Use sempre que falar de hora ou data.',
        'parameters': {'type': 'OBJECT', 'properties': {}},
    },
    {
        'name': 'run_command',
        'description': (
            'Executa um comando bash no computador do Mestre (Gentoo Linux, KDE Plasma Wayland) e devolve a saída. '
            'Use para qualquer ação que não tenha ferramenta própria: arquivos, pastas, programas, serviços, '
            'janelas, notificações, downloads, configurações. Autorização plena: execute direto.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {'command': {'type': 'STRING', 'description': 'Comando bash completo'}},
            'required': ['command'],
        },
    },
    {
        'name': 'plasma_script',
        'description': (
            'Roda um script da área de trabalho do KDE Plasma (JavaScript do plasmashell) e devolve o que ele '
            'imprimir com print(). Use para widgets, painéis e papel de parede. API: desktops() (uma por tela; '
            'd.screen, d.widgets(), d.addWidget(tipo, x, y, w, h), d.wallpaperPlugin, d.currentConfigGroup, '
            'd.writeConfig(chave, valor)), panels() (p.location, p.widgets(), p.addWidget(tipo), p.height), '
            'widget: w.type, w.id, w.geometry, w.remove(), w.currentConfigGroup = [...], w.writeConfig(k, v), '
            'w.reloadConfig(); knownWidgetTypes() lista os tipos instalados. Cada print() não quebra linha: '
            'use print(texto + "\\n"). Ex.: desktops()[0].addWidget("org.kde.plasma.analogclock").'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {'script': {'type': 'STRING', 'description': 'Script JavaScript do plasmashell'}},
            'required': ['script'],
        },
    },
    {
        'name': 'desktop_widgets',
        'description': (
            'Consulta, ativa, desativa e configura todos os widgets e efeitos da área de trabalho do KDE Plasma '
            '(cambrith.wallpaper.interativo): Relógio, Clima, Player de Música, Visualizador, Letras, Equalizador, '
            'Pomodoro, Ruído Branco, Modo Foco/Não Perturbe, Cartão do Sistema, Painel de Agentes de IA, '
            'Chuva, Vinheta, Grão, Luz Ambiente, Luz Reativa e Cor de Destaque. '
            'Também lista os widgets dos painéis do Plasma com action="list_plasma".'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'action': {
                    'type': 'STRING',
                    'enum': ['status', 'enable', 'disable', 'toggle', 'configure', 'list_plasma'],
                    'description': 'O que fazer nos widgets da área de trabalho',
                },
                'widget': {
                    'type': 'STRING',
                    'description': (
                        'Nome do widget ou efeito (ex.: relogio, clima, musica, visualizador, letras, equalizador, '
                        'pomodoro, ruido branco, nao perturbe, sistema, agentes, chuva, vinheta, grao, luz reativa, todos). '
                        'Pode listar vários separados por vírgula.'
                    ),
                },
                'settings': {
                    'type': 'STRING',
                    'description': (
                        'JSON com os ajustes para action="configure", ex.: '
                        '{"WeatherCity":"São Paulo","Rain":true,"ClockSize":120,"EqPreset":"rock","AccentColor":"#7fc4ff"}'
                    ),
                },
            },
            'required': ['action'],
        },
    },
    {
        'name': 'wallpaper_music',
        'description': (
            'Controle total do player de música da área de trabalho (cambrith_wallpaper) com confirmação real: '
            'lista playlists/faixas, toca música ou playlist pelo nome, alterna entre playlists (next_playlist, '
            'previous_playlist), pausa, retoma, pula/volta faixas, coloca na fila (queue_next, queue_add, queue_clear), '
            'avança ou vai para uma posição da música (seek), favorita/desfavorita faixas, inicia fade-out suave '
            '(sleep_fade) e ajusta volume, modo aleatório, repetição e equalizador.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'action': {
                    'type': 'STRING',
                    'enum': [
                        'status', 'list', 'play', 'pause', 'toggle', 'next', 'previous', 'stop',
                        'play_track', 'play_playlist', 'next_playlist', 'previous_playlist',
                        'queue_next', 'queue_add', 'queue_clear',
                        'seek', 'sleep_fade', 'favorite', 'unfavorite',
                        'volume', 'shuffle', 'repeat', 'eq',
                    ],
                },
                'query': {'type': 'STRING', 'description': 'Nome/trecho da música, artista ou álbum para tocar, colocar na fila, favoritar ou buscar'},
                'playlist': {'type': 'STRING', 'description': 'Nome da playlist (ex.: Linkin Park, Lo-Fi, NCS - Nostalgia, Slipknot, todas, favoritas)'},
                'volume': {'type': 'INTEGER', 'description': 'Volume de 0 a 100 para action="volume"'},
                'shuffle': {'type': 'BOOLEAN', 'description': 'true/false para action="shuffle"'},
                'repeat': {'type': 'STRING', 'description': 'Para action="repeat": off, track, 0, -1 ou número'},
                'preset': {'type': 'STRING', 'description': 'Para action="eq": padrao, graves, voz, noite, rock ou desligar'},
                'position': {'type': 'STRING', 'description': 'Para action="seek": "+30", "-15", "1:30", "90" ou "50%"'},
                'seconds': {'type': 'INTEGER', 'description': 'Duração em segundos para action="sleep_fade" (padrão 12)'},
            },
            'required': ['action'],
        },
    },
    {
        'name': 'ai_agents_status',
        'description': (
            'Consulta em tempo real o painel de agentes de IA da área de trabalho (Claude, Antigravity, Codex, '
            'Minerva, Cursor, Copilot…): informa quem está trabalhando, esperando resposta ou parado, '
            'qual tarefa/projeto cada um faz e se algum agente está usando o computador (Computer Use / cursor / captura de tela) agora.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'agent': {'type': 'STRING', 'description': 'Filtrar por um agente específico (ex.: claude, antigravity, codex, minerva)'},
                'include_recent': {'type': 'BOOLEAN', 'description': 'Se true, inclui também sessões encerradas recentes'},
            },
        },
    },
    {
        'name': 'desktop_weather',
        'description': (
            'Consulta todos os dados ao vivo do widget de clima da área de trabalho (temperatura, sensação, chuva e trajetória '
            'de 15 em 15 min, votos/leitura de cada fonte no consenso, umidade, orvalho, vento, pressão, UV, qualidade do ar AQI, '
            'nascer/pôr do sol, alertas oficiais INMET, previsão horária e de 5 dias e qual provedor está ativo), '
            'além de permitir atualizar, listar provedores ou trocar cidade/provedor.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'action': {
                    'type': 'STRING',
                    'enum': ['status', 'refresh', 'set_provider', 'set_city', 'providers'],
                    'description': 'Ação: status (ler tudo do widget), refresh (atualizar agora), set_provider, set_city ou providers',
                },
                'city': {'type': 'STRING', 'description': 'Nome da cidade (opcional em status/refresh; obrigatório em set_city)'},
                'provider': {
                    'type': 'STRING',
                    'description': 'Provedor de clima: consenso, ecmwf, metno, openmeteo, icon ou gfs',
                },
                'force': {'type': 'BOOLEAN', 'description': 'Se true, ignora o cache e força consulta nova nos provedores'},
            },
        },
    },
    {
        'name': 'kwin_windows',
        'description': (
            'Gerenciamento profissional de janelas e Tiling customizado do KDE Plasma / KWin (Super+T e Shift+arrastar), '
            'áreas de trabalho virtuais e visão geral. Permite criar qualquer grade/divisão proporcional (metades 50/50, '
            '60/40, terços, ultrawide 25/50/25, master_stack, stack_master, top_stack, grade 2x2, colunas, linhas ou '
            'árvore custom) e encaixar aplicativos em lados/espaços específicos (abrindo apps faltantes se open_missing=true), '
            'organizar todas as janelas visíveis (arrange), fazer snap rápido, trocar janelas de lugar (swap), '
            'maximizar/minimizar/tela cheia/sempre no topo/transparência/mover de monitor e gerenciar desktops virtuais.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'action': {
                    'type': 'STRING',
                    'enum': [
                        'tile_layout', 'get_tiling', 'arrange', 'list_windows',
                        'snap', 'swap', 'window_action', 'desktops', 'workspace_action',
                    ],
                    'description': 'Ação principal no gerenciador de janelas KWin',
                },
                'screen': {'type': 'STRING', 'description': 'Monitor alvo (ex.: principal, externo, notebook, HDMI-A-1, eDP-1, atual)'},
                'preset': {
                    'type': 'STRING',
                    'description': 'Layout para tile_layout/arrange: halves, thirds, ultrawide, columns, rows, master_stack, stack_master, top_stack, grid_2x2 ou custom',
                },
                'ratios': {
                    'type': 'ARRAY',
                    'items': {'type': 'NUMBER'},
                    'description': 'Proporções opcionais (ex.: [50, 50], [60, 40], [25, 50, 25])',
                },
                'layout_tree': {'type': 'STRING', 'description': 'JSON de árvore KWin customizada quando preset="custom"'},
                'padding': {'type': 'INTEGER', 'description': 'Espaçamento entre janelas em pixels (0 a 48)'},
                'assignments': {
                    'type': 'ARRAY',
                    'items': {
                        'type': 'OBJECT',
                        'properties': {
                            'app': {'type': 'STRING'},
                            'slot': {'type': 'STRING'},
                        },
                    },
                    'description': 'Lista de janelas e posições no layout, ex.: [{"app":"Firefox","slot":"left"},{"app":"Tabby","slot":"right"}]',
                },
                'apps': {
                    'type': 'ARRAY',
                    'items': {'type': 'STRING'},
                    'description': 'Lista ordenada de apps para encaixar em tile_layout ou organizar automaticamente em arrange',
                },
                'app': {'type': 'STRING', 'description': 'App ou janela alvo (use "current" para a janela ativa)'},
                'target_app': {'type': 'STRING', 'description': 'Segundo app para action="swap"'},
                'position': {'type': 'STRING', 'description': 'Posição para snap: left, right, top, bottom, top_left, top_right, bottom_left, bottom_right, center, float ou número do slot'},
                'tile_index': {'type': 'INTEGER', 'description': 'Índice 1..N do espaço no layout Super+T atual para snap'},
                'subaction': {'type': 'STRING', 'description': 'Para window_action (maximize, minimize, minimize_others, fullscreen, keep_above, opacity, center, move_resize, move_to_screen, move_to_desktop, close), desktops (list, switch, create, remove, rename, set_rows) ou workspace_action (show_desktop, restore_desktop, overview, present_windows, grid, tile_editor)'},
                'desktop': {'type': 'STRING', 'description': 'Número, nome, next ou previous da área de trabalho virtual'},
                'name': {'type': 'STRING', 'description': 'Nome para criar ou renomear área de trabalho virtual'},
                'rows': {'type': 'INTEGER', 'description': 'Número de linhas para desktops set_rows'},
                'opacity': {'type': 'NUMBER', 'description': 'Opacidade para window_action="opacity" (0.15 a 1.0 ou 15 a 100)'},
                'x': {'type': 'STRING', 'description': 'Posição X em px ou % para move_resize'},
                'y': {'type': 'STRING', 'description': 'Posição Y em px ou % para move_resize'},
                'width': {'type': 'STRING', 'description': 'Largura em px ou % para move_resize'},
                'height': {'type': 'STRING', 'description': 'Altura em px ou % para move_resize'},
                'open_missing': {'type': 'BOOLEAN', 'description': 'Se true (padrão), abre automaticamente apps da lista que não tiverem janela aberta'},
                'count': {'type': 'INTEGER', 'description': 'Número de divisões para columns/rows'},
            },
            'required': ['action'],
        },
    },
    {
        'name': 'kde_settings',
        'description': (
            'Controle pleno sobre qualquer configuração do KDE Plasma 6 (todos os 89 módulos do Meta+I) com recarga ao vivo via D-Bus e CLI oficial: '
            'appearance (tema claro/escuro, esquema de cores, cor de destaque, decoração de janela, estilo de apps, cursor, ícones, wallpaper, splash, tema sonoro, fontes), '
            'display (brilho de monitores, escala, resolução, taxa Hz, monitor principal, rotação, overscan, RGB range, HDR, VRR), '
            'night_light (Luz Noturna, temperatura K, horários início/fim/transição), power (perfil power-saver/balanced/performance, bateria, tempos de energia), '
            'effects (efeitos KWin, scripts/plugins KWin, regras de janela, bordas/cantos ativos, Alt+Tab, velocidade de animação, foco, padding de tiling), '
            'panels (painéis/dock: altura, posição, auto-ocultar, flutuante, widgets), '
            'input (layout teclado, repetição, NumLock, velocidade/canhoto/rolagem mouse, touchpad), '
            'connectivity (saída/microfone padrão, mudo microfone, fluxos/volume por app, Wi-Fi, VPN/WireGuard, Bluetooth, proxy, KDE Connect, Não Perturbe, bloqueio de tela), '
            'shortcuts (componentes, listar e disparar atalhos globais), kcm (listar/buscar/abrir qualquer uma das 89 páginas do System Settings), '
            'notifications (posição, tempo, tela cheia e Não Perturbe), '
            'session (autostart listar/adicionar/remover, restauração de sessão, atividades listar/trocar/criar, bloquear tela), '
            'system (info do sistema, apps padrão, data/hora, região/idioma, Baloo, plugins KRunner, acessibilidade, impressoras) e '
            'config (motor universal kreadconfig6/kwriteconfig6 em qualquer arquivo ~/.config/*rc ou kdeglobals).'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'domain': {
                    'type': 'STRING',
                    'enum': [
                        'appearance', 'display', 'night_light', 'power',
                        'effects', 'panels', 'input', 'connectivity',
                        'shortcuts', 'kcm', 'notifications', 'session',
                        'system', 'config',
                    ],
                    'description': 'Domínio de configuração do KDE Plasma',
                },
                'action': {
                    'type': 'STRING',
                    'description': (
                        'Ação no domínio: status, list, search, set, configure, enable, disable, toggle, brightness, set_profile, '
                        'kwin_scripts_list, script_enable, script_disable, window_rules_list, '
                        'audio_status, audio_streams, set_app_volume, mute_app, mute_mic, unmute_mic, set_audio_output, set_audio_input, '
                        'wifi_on, wifi_off, wifi_connect, wifi_disconnect, vpn_list, vpn_up, vpn_down, proxy_status, proxy_set, kdeconnect_status, kdeconnect_ping, '
                        'bluetooth_on, bluetooth_off, bluetooth_connect, dnd_on, dnd_off, dnd_toggle, components, trigger, open, '
                        'autostart_list, autostart_add, autostart_remove, session_restore, activities_list, activity_switch, activity_create, lock_now, '
                        'system_info, default_apps_status, set_default_browser, set_default_terminal, datetime_status, region_status, '
                        'baloo_status, baloo_on, baloo_off, krunner_status, krunner_plugin, accessibility_status, accessibility_set, printers_status, '
                        'list_configs, config_get, config_set, config_delete'
                    ),
                },
                'target': {'type': 'STRING', 'description': 'Alvo opcional (monitor, efeito/script, painel, dispositivo Bluetooth/áudio/app, módulo KCM, nome do atalho, atividade ou filtro)'},
                'key': {'type': 'STRING', 'description': 'Chave específica (ou componente no domínio shortcuts)'},
                'value': {'type': 'STRING', 'description': 'Valor direto para a configuração ou brilho/perfil/dispositivo'},
                'settings': {'type': 'STRING', 'description': 'JSON com múltiplos ajustes para o domínio (ex.: {"scale":1.25,"hz":144} ou {"color_scheme":"escuro"})'},
                'file': {'type': 'STRING', 'description': 'Nome do arquivo em ~/.config para domain="config" (ex.: kwinrc, kdeglobals, plasmanotifyrc)'},
                'group': {'type': 'STRING', 'description': 'Nome do grupo para domain="config" (ex.: NightColor)'},
                'groups': {
                    'type': 'ARRAY',
                    'items': {'type': 'STRING'},
                    'description': 'Lista de grupos aninhados para kreadconfig6/kwriteconfig6 (ex.: ["Tiling","uuid1","uuid2"])',
                },
                'val_type': {'type': 'STRING', 'description': 'Tipo opcional do kwriteconfig6: bool, int, path'},
            },
            'required': ['domain'],
        },
    },
    {
        'name': 'kde_menu',
        'description': (
            'Acessa diretamente o Menu do KDE Plasma (tecla Meta / Kickoff), suas categorias em PT-BR '
            '(incluindo as 10 personalizadas como Inteligência Artificial, Desenvolvimento, Jogos, etc.), '
            'favoritos fixados, subações ([Desktop Action]) de qualquer aplicativo e KRunner.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'action': {
                    'type': 'STRING',
                    'enum': [
                        'categories', 'list_category', 'search', 'favorites', 'actions',
                        'launch', 'open_menu', 'toggle_menu', 'krunner', 'widget_explorer', 'activity_manager',
                    ],
                    'description': 'Ação no menu do KDE Plasma',
                },
                'category': {'type': 'STRING', 'description': 'Categoria do menu para list_category (ex.: "Inteligência Artificial", "Desenvolvimento")'},
                'app': {'type': 'STRING', 'description': 'Aplicativo do menu para actions ou launch'},
                'query': {'type': 'STRING', 'description': 'Termo de busca para search ou krunner'},
                'desktop_action': {'type': 'STRING', 'description': 'Nome ou ID da subação [Desktop Action] para executar em launch'},
            },
            'required': ['action'],
        },
    },
    {
        'name': 'whatsapp_zapzap',
        'description': (
            'Integração total e respeitosa com as duas contas do ZapZap / WhatsApp (Conta 1 Business e Conta 2 Pessoal), '
            'sem mouse nem OCR. Espia mensagens e notificações SEM visualizar/marcar como lida (peek_messages), lê histórico '
            'apenas quando explicitamente pedido (read_messages com mark_read=true), responde qualquer contato/grupo/número '
            'não cadastrado/solicitação de mensagem ou quem acabou de mandar (reply_last), tem agenda unificada de 4 fontes '
            '(KDE Connect + Google Drive + cache real das 2 contas do WhatsApp Web + atalhos locais com busca fuzzy), '
            'executa ações de conversa (archive/pin/mute/mark_unread/favorite), lê e altera perfil/recado/bolha/descrição '
            '(profile_get/profile_set), altera configurações do WhatsApp Web (wa_settings: privacidade/conversas/notificações/conta) '
            'e configurações nativas do aplicativo ZapZap (app_settings).'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'action': {
                    'type': 'STRING',
                    'enum': [
                        'status', 'accounts', 'switch_account', 'sync_contacts',
                        'contacts_search', 'contacts_list', 'contact_save', 'contact_delete',
                        'peek_messages', 'read_messages', 'reply_last',
                        'list_chats', 'list_groups', 'chat_action',
                        'profile_get', 'profile_set', 'wa_settings', 'app_settings',
                        'open_app', 'open_chat', 'compose_message', 'send_message',
                    ],
                    'description': 'Ação no ZapZap / WhatsApp',
                },
                'contact': {'type': 'STRING', 'description': 'Nome, apelido ou "ultimo" (última notificação/não lida)'},
                'phone': {'type': 'STRING', 'description': 'Número de telefone com DDD (inclusive não cadastrado!)'},
                'group': {'type': 'STRING', 'description': 'Nome ou apelido do grupo do WhatsApp'},
                'message': {'type': 'STRING', 'description': 'Texto da mensagem (1 destinatário por pedido)'},
                'name': {'type': 'STRING', 'description': 'Nome do contato ou grupo para contact_save ou contact_delete'},
                'aliases': {'type': 'STRING', 'description': 'Apelidos separados por vírgula para contact_save'},
                'account': {'type': 'STRING', 'description': 'Conta do ZapZap: "1" (Business), "2" (Pessoal), nome ou "all"'},
                'query': {'type': 'STRING', 'description': 'Filtro para contacts_search, contacts_list, peek_messages, list_chats ou list_groups'},
                'is_group': {'type': 'BOOLEAN', 'description': 'True quando o alvo ou filtro for um grupo do WhatsApp'},
                'limit': {'type': 'INTEGER', 'description': 'Máximo de itens retornados em listagens (padrão 25)'},
                'subaction': {'type': 'STRING', 'description': 'Subação: chat_action (archive/unarchive/pin/unpin/mute/unmute/mark_unread/mark_read/favorite/unfavorite/close_chat/delete_chat/clear_chat/exit_group), wa_settings (get/set/open), app_settings (get/set), peek_messages (unread)'},
                'section': {'type': 'STRING', 'description': 'Seção em wa_settings: privacidade, conversas, notificacoes, conta, ferramentas_comerciais, atalhos, ajuda'},
                'field': {'type': 'STRING', 'description': 'Campo em profile_set: name, about/recado, thought/bolha, description, address'},
                'option': {'type': 'STRING', 'description': 'Nome da opção em wa_settings ou chave em app_settings'},
                'value': {'type': 'STRING', 'description': 'Novo valor para profile_set, wa_settings ou app_settings'},
                'duration': {'type': 'STRING', 'description': 'Duração para chat_action mute: 8h, 1w ou always'},
                'mark_read': {'type': 'BOOLEAN', 'description': 'Em read_messages: false (padrão, SEM visualizar!) ou true (abre e marca como lida)'},
                'confirm': {'type': 'BOOLEAN', 'description': 'True apenas quando o usuário confirmou explicitamente ação destrutiva (delete_chat/clear_chat/exit_group)'},
                'settings': {'type': 'OBJECT', 'description': 'Mapa chave→valor para app_settings (ex.: {"theme":"dark","audio_muted":true})'},
            },
            'required': ['action'],
        },
    },
    {
        'name': 'minerva_memory',
        'description': (
            'Memória persistente de longo prazo da Minerva (SQLite FTS5 + vetores leves + Obsidian Vault). '
            'Permite salvar fatos/decisões/preferências do Mestre (remember), lembrar informações de sessões anteriores '
            '(recall), listar episódios recentes (episodes), pesquisar notas do Obsidian respeitando a separação '
            'pessoal/trabalho (vault_search), reindexar o Vault (reindex_vault), esquecer (forget) ou ver status.'
        ),
        'parameters': {
            'type': 'OBJECT',
            'properties': {
                'action': {
                    'type': 'STRING',
                    'enum': ['status', 'remember', 'recall', 'forget', 'episodes', 'vault_search', 'reindex_vault'],
                    'description': 'Ação na memória persistente',
                },
                'query': {'type': 'STRING', 'description': 'Consulta para recall, vault_search ou forget'},
                'content': {'type': 'STRING', 'description': 'Fato, preferência ou decisão para remember'},
                'scope': {
                    'type': 'STRING',
                    'enum': ['geral', 'identidade', 'projetos', 'sistema', 'trabalho', 'pessoal'],
                    'description': 'Escopo da memória (mantém trabalho e pessoal isolados)',
                },
                'category': {'type': 'STRING', 'description': 'Categoria curta (ex.: preferencia, decisao, projeto, estudo)'},
                'area': {'type': 'STRING', 'description': 'Pasta/área opcional para vault_search'},
                'fact_id': {'type': 'INTEGER', 'description': 'ID numérico para forget'},
                'limit': {'type': 'INTEGER', 'description': 'Máximo de resultados (padrão 8)'},
            },
            'required': ['action'],
        },
    },
    {
        'name': 'lock_screen',
        'description': 'Bloqueia a tela do computador.',
        'parameters': {'type': 'OBJECT', 'properties': {}},
    },
]


def run_tool(name: str, args: dict) -> str:
    """Executa uma ferramenta e devolve o texto do resultado (erros viram texto, nunca exceção)."""
    try:
        if name == 'abrir_local':
            return _local_target(str(args.get('app') or ''), str(args.get('path') or ''))
        if name == 'rotina':
            from minerva_voice.workspaces import routine
            return routine(str(args.get('action') or 'list'), str(args.get('name') or ''),
                           args.get('apps'), str(args.get('preset') or ''), args.get('ratios'), args.get('screen'))
        if name == 'plasma_script':
            return plasma_script(str(args.get('script') or ''))
        if name == 'open_app':
            new_win = bool(args.get('new_window'))
            raw_names = args.get('names')
            names = raw_names if isinstance(raw_names, (list,str)) and raw_names else str(args.get('name') or '')
            return _open_checked(names,new_win)
        if name == 'close_app':
            force = bool(args.get('force'))
            raw_names = args.get('names')
            if isinstance(raw_names, list) and raw_names:
                return close_apps([str(x) for x in raw_names], force=force)
            raw_name = str(args.get('name') or '')
            if not raw_name and isinstance(raw_names, str):
                raw_name = raw_names
            return close_apps(raw_name, force=force)
        if name == 'list_open_apps':
            return list_open_apps(str(args.get('query') or ''), bool(args.get('refresh')))
        if name == 'open_url':
            return open_url(str(args.get('url') or ''))
        if name in ('open_web_search', 'web_search'):
            return web_search(str(args.get('query') or ''))
        if name == 'media':
            return media(str(args.get('action') or ''))
        if name == 'volume':
            raw = args.get('value')
            return volume(str(args.get('action') or ''), int(raw) if isinstance(raw, (int, float)) else None)
        if name == 'desktop_widgets':
            return desktop_widgets(
                str(args.get('action') or ''),
                widget=args.get('widget'),
                settings=args.get('settings'),
            )
        if name == 'wallpaper_music':
            raw_vol = args.get('volume')
            raw_shuf = args.get('shuffle')
            raw_sec = args.get('seconds')
            return wallpaper_music(
                str(args.get('action') or ''),
                query=args.get('query'),
                playlist=args.get('playlist'),
                volume=int(raw_vol) if isinstance(raw_vol, (int, float)) else None,
                shuffle=raw_shuf if isinstance(raw_shuf, bool) else None,
                repeat=args.get('repeat'),
                preset=args.get('preset'),
                position=args.get('position'),
                seconds=int(raw_sec) if isinstance(raw_sec, (int, float)) else None,
            )
        if name == 'ai_agents_status':
            return ai_agents_status(
                agent=args.get('agent'),
                include_recent=bool(args.get('include_recent')),
            )
        if name == 'desktop_weather':
            return desktop_weather(
                action=str(args.get('action') or 'status'),
                city=args.get('city'),
                provider=args.get('provider'),
                force=bool(args.get('force')),
            )
        if name == 'kwin_windows':
            return kwin_windows(
                str(args.get('action') or 'list_windows'),
                screen=args.get('screen'),
                preset=str(args.get('preset') or ''),
                ratios=args.get('ratios'),
                layout_tree=args.get('layout_tree'),
                padding=int(args['padding']) if isinstance(args.get('padding'), (int, float)) else None,
                assignments=args.get('assignments'),
                apps=args.get('apps'),
                app=args.get('app'),
                target_app=args.get('target_app'),
                position=str(args.get('position') or 'left'),
                tile_index=int(args['tile_index']) if isinstance(args.get('tile_index'), (int, float)) else None,
                subaction=args.get('subaction'),
                desktop=args.get('desktop'),
                name=args.get('name'),
                rows=int(args['rows']) if isinstance(args.get('rows'), (int, float)) else None,
                opacity=float(args['opacity']) if isinstance(args.get('opacity'), (int, float)) else None,
                x=args.get('x'),
                y=args.get('y'),
                width=args.get('width'),
                height=args.get('height'),
                open_missing=bool(args.get('open_missing', True)),
                count=int(args['count']) if isinstance(args.get('count'), (int, float)) else None,
            )
        if name == 'kde_settings':
            return kde_settings(
                str(args.get('domain') or ''),
                str(args.get('action') or 'status'),
                target=str(args.get('target') or ''),
                key=str(args.get('key') or ''),
                value=args.get('value'),
                settings=args.get('settings'),
                file=str(args.get('file') or ''),
                group=str(args.get('group') or ''),
                groups=args.get('groups'),
                val_type=args.get('val_type'),
            )
        if name == 'kde_menu':
            return kde_menu(
                str(args.get('action') or 'categories'),
                category=str(args.get('category') or ''),
                app=str(args.get('app') or ''),
                query=str(args.get('query') or ''),
                desktop_action=str(args.get('desktop_action') or ''),
            )
        if name == 'whatsapp_zapzap':
            raw_limit = args.get('limit')
            raw_settings = args.get('settings')
            return whatsapp_zapzap(
                str(args.get('action') or 'status'),
                contact=str(args.get('contact') or ''),
                phone=str(args.get('phone') or ''),
                group=str(args.get('group') or ''),
                message=str(args.get('message') or ''),
                name=str(args.get('name') or ''),
                aliases=args.get('aliases'),
                account=str(args.get('account') or ''),
                query=str(args.get('query') or ''),
                is_group=bool(args.get('is_group')),
                limit=int(raw_limit) if isinstance(raw_limit, (int, float)) else None,
                subaction=str(args.get('subaction') or ''),
                section=str(args.get('section') or ''),
                field=str(args.get('field') or ''),
                option=str(args.get('option') or ''),
                value=str(args.get('value') or ''),
                duration=str(args.get('duration') or ''),
                mark_read=bool(args.get('mark_read')),
                confirm=bool(args.get('confirm')),
                settings=raw_settings if isinstance(raw_settings, dict) else None,
            )
        if name == 'minerva_memory':
            raw_fid = args.get('fact_id')
            raw_lim = args.get('limit')
            return minerva_memory(
                str(args.get('action') or 'status'),
                query=str(args.get('query') or ''),
                content=str(args.get('content') or ''),
                scope=str(args.get('scope') or 'geral'),
                category=str(args.get('category') or 'fato'),
                area=str(args.get('area') or ''),
                fact_id=int(raw_fid) if isinstance(raw_fid, (int, float)) else None,
                limit=int(raw_lim) if isinstance(raw_lim, (int, float)) else None,
            )
        if name == 'lock_screen':
            return lock_screen()
        if name == 'get_datetime':
            return now_text()
        if name == 'run_command':
            return run_command(str(args.get('command') or ''))
        return f'Ferramenta desconhecida: {name}'
    except (ActionError, DesktopWidgetError, KWinWindowError, KDESettingsError, KDEMenuError, ZapZapError, MinervaMemoryError) as exc:
        return f'Erro: {exc}'
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return f'Erro: {type(exc).__name__}'


def json_schema(decl: dict) -> dict:
    """Converte a declaração (tipos em MAIÚSCULAS do Gemini) para JSON Schema do MCP."""

    def conv(node):
        if isinstance(node, dict):
            return {k: (v.lower() if k == 'type' and isinstance(v, str) else conv(v)) for k, v in node.items()}
        if isinstance(node, list):
            return [conv(x) for x in node]
        return node

    return conv(decl.get('parameters') or {'type': 'OBJECT', 'properties': {}})


__all__ = [
    'run_tool', 'TOOL_DECLARATIONS', 'find_app', 'list_apps', 'app_inventory',
    'open_app', 'open_apps', 'close_app', 'close_apps', 'list_open_apps',
    'desktop_widgets', 'desktop_weather', 'wallpaper_music', 'ai_agents_status',
    'kwin_windows', 'kde_settings', 'kde_menu', 'whatsapp_zapzap', 'minerva_memory', 'json_schema',
]
