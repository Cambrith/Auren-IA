"""Ações rápidas no computador: abrir apps e sites, mídia, volume e bloquear a tela.

Usado em três lugares, com a mesma lógica:
  * atalho de intenção do Modo Voz (`quick_intent`): "abre o Firefox" roda na hora, sem LLM;
  * ferramentas do Gemini Live (`TOOL_DECLARATIONS` / `run_tool`);
  * servidor MCP `minerva-os` (o cérebro do OpenJarvis também pode chamar).

Só biblioteca padrão. Nada aqui apaga, envia ou compra coisa alguma.
"""

from __future__ import annotations

import configparser
import difflib
import os
import re
import shutil
import subprocess
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

# -- utilidades de texto ------------------------------------------------------------------


def norm(text: str) -> str:
    """minúsculas, sem acentos nem pontuação."""
    text = unicodedata.normalize('NFKD', text.lower())
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9+.# ]+', ' ', text).strip()


def _spawn(args: list[str]) -> None:
    subprocess.Popen(
        args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


# -- catálogo de aplicativos ----------------------------------------------------------------


@dataclass
class App:
    id: str  # nome do arquivo .desktop
    path: str
    name: str
    names: list[str] = field(default_factory=list)  # nomes normalizados (pesam mais)
    keywords: list[str] = field(default_factory=list)  # GenericName e Keywords normalizados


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


_CACHE: dict = {'at': 0.0, 'apps': []}
_CACHE_S = 120.0


def list_apps() -> list[App]:
    if time.monotonic() - _CACHE['at'] < _CACHE_S and _CACHE['apps']:
        return _CACHE['apps']
    apps: dict[str, App] = {}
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
                apps[f.name] = None  # type: ignore[assignment]  # oculta também cópias do sistema
                continue
            name = e.get('Name[pt_BR]') or e.get('Name') or f.stem
            names = {norm(x) for x in (e.get('Name', ''), e.get('Name[pt_BR]', ''), f.stem.split('.')[-1]) if x}
            keywords = set()
            for key in ('GenericName[pt_BR]', 'GenericName', 'Keywords[pt_BR]', 'Keywords'):
                for kw in (e.get(key) or '').split(';'):
                    if kw.strip():
                        keywords.add(norm(kw))
            apps[f.name] = App(
                id=f.name, path=str(f), name=name,
                names=sorted(n for n in names if n), keywords=sorted(k for k in keywords - names if k),
            )
    result = [a for a in apps.values() if a]
    _CACHE.update(at=time.monotonic(), apps=result)
    return result


# Apelidos falados → termo de busca (ou id do .desktop).
ALIASES = {
    'terminal': 'konsole',
    'console': 'konsole',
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


def find_app(query: str) -> tuple[App | None, float]:
    """Melhor app para o que foi dito, com uma nota de 0 a 1 (≥ 0,8 = confiável)."""
    q = norm(query)
    q = re.sub(r'^(o|a|os|as|meu|minha|app|aplicativo|programa)\s+', '', q).strip()
    if not q:
        return None, 0.0
    target = ALIASES.get(q, q)
    apps = list_apps()
    if isinstance(target, tuple):  # vários candidatos: o primeiro instalado vence
        for cand in target:
            app, sc = find_app(cand)
            if app is not None and sc >= 1.0:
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
                s = 0.84
            else:
                s = difflib.SequenceMatcher(None, target, t).ratio() * 0.9
            if s > score:
                best, score = app, s
        for k in app.keywords:  # palavra-chave exata ajuda, mas nunca vence um nome
            s = 0.8 if k == target else 0.0
            if s > score:
                best, score = app, s
    return best, min(score, 1.0)


def open_app(name: str) -> str:
    app, score = find_app(name)
    if app is None or score < 0.72:
        raise ActionError(f'Não achei um aplicativo chamado "{name}".')
    desktop_id = app.id
    if shutil.which('gtk-launch'):
        _spawn(['gtk-launch', desktop_id])
    elif shutil.which('kioclient'):
        _spawn(['kioclient', 'exec', app.path])
    else:
        _spawn(['gio', 'launch', app.path])
    return f'Abrindo {app.name}.'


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
    if not shutil.which('playerctl'):
        raise ActionError('playerctl não está instalado.')
    res = subprocess.run(['playerctl', *cmds[action]], capture_output=True, text=True, timeout=4)
    if res.returncode != 0:
        raise ActionError('Nenhum player de mídia respondeu.')
    return {
        'play': 'Tocando.', 'pause': 'Pausado.', 'toggle': 'Pronto.',
        'next': 'Próxima.', 'previous': 'Anterior.', 'stop': 'Parado.',
    }[action]


def volume(action: str, value: int | None = None) -> str:
    sink = '@DEFAULT_AUDIO_SINK@'
    if not shutil.which('wpctl'):
        raise ActionError('wpctl não está disponível.')
    if action == 'up':
        args, msg = ['set-volume', '-l', '1.0', sink, f'{value or 10}%+'], 'Volume aumentado.'
    elif action == 'down':
        args, msg = ['set-volume', sink, f'{value or 10}%-'], 'Volume diminuído.'
    elif action == 'set' and value is not None and 0 <= value <= 100:
        args, msg = ['set-volume', sink, f'{value}%'], f'Volume em {value} por cento.'
    elif action == 'mute':
        args, msg = ['set-mute', sink, '1'], 'Som desligado.'
    elif action == 'unmute':
        args, msg = ['set-mute', sink, '0'], 'Som ligado.'
    else:
        raise ActionError('Ação de volume inválida.')
    subprocess.run(['wpctl', *args], capture_output=True, timeout=3, check=False)
    return msg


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


# -- intenção rápida (sem LLM) ---------------------------------------------------------------------

_WAKE = r'^(?:ok\s+|ei\s+|oi\s+)?(?:minerva\s*)?'
_OPEN = re.compile(
    _WAKE + r'(?:por favor\s+)?(?:abr[ae]|abrir|abra|inici[ae]|iniciar|execut[ae]|executar|lanc[ae]|liga|ligue)'
    r'\s+(?:pra mim\s+|para mim\s+)?(.+?)(?:\s+(?:pra mim|para mim|por favor))?$'
)
_SEARCH = re.compile(_WAKE + r'(?:pesquis[ae]|procur[ae]|busc[ae]|googl[ae])\s+(?:por\s+|sobre\s+|no google\s+)?(.+)$')
_MEDIA = [
    (re.compile(_WAKE + r'(?:pausa|pause|pausar|para|pare)\s+(?:a\s+)?(?:musica|som|video|spotify)$'), 'pause'),
    (re.compile(_WAKE + r'(?:toca|toque|tocar|continua|continue|volta a tocar|play)(?:\s+(?:a\s+)?(?:musica|som|spotify))?$'), 'play'),
    (re.compile(_WAKE + r'(?:proxima|pula|pule|passa|avanca)(?:\s+(?:a\s+)?(?:musica|faixa))?$'), 'next'),
    (re.compile(_WAKE + r'(?:volta|anterior|musica anterior|faixa anterior)(?:\s+(?:a\s+)?(?:musica|faixa))?$'), 'previous'),
]
_VOL_UP = re.compile(_WAKE + r'(?:aumenta|aumente|sobe|suba)\s+(?:o\s+)?(?:volume|som)(?:\s+(?:em\s+)?(\d{1,3}))?')
_VOL_DOWN = re.compile(_WAKE + r'(?:abaixa|abaixe|diminui|diminua|baixa|baixe)\s+(?:o\s+)?(?:volume|som)(?:\s+(?:em\s+)?(\d{1,3}))?')
_VOL_SET = re.compile(_WAKE + r'(?:coloca|coloque|poe|ponha|deixa|deixe)\s+(?:o\s+)?volume\s+(?:em|no|a)\s+(\d{1,3})')
_MUTE = re.compile(_WAKE + r'(?:muta|mute|silencia|silencie|tira o som|desliga o som)$')
_UNMUTE = re.compile(_WAKE + r'(?:desmuta|desmute|liga o som|volta o som)$')
_LOCK = re.compile(_WAKE + r'(?:bloqueia|bloqueie|trava|trave)\s+(?:a\s+)?(?:tela|computador|pc)$')


def quick_intent(text: str) -> str | None:
    """Executa comandos simples na hora e devolve a frase a falar; None = não é comando simples.

    Só age quando tem certeza (app achado com nota alta, site conhecido…). Qualquer dúvida
    vai para o cérebro normal, que tem as mesmas ferramentas.
    """
    q = norm(text).strip(' .!?')
    if not q or len(q) > 90:
        return None
    try:
        for rx, action in _MEDIA:
            if rx.match(q):
                return media(action)
        if m := _VOL_SET.match(q):
            return volume('set', int(m.group(1)))
        if m := _VOL_UP.match(q):
            return volume('up', int(m.group(1)) if m.group(1) else None)
        if m := _VOL_DOWN.match(q):
            return volume('down', int(m.group(1)) if m.group(1) else None)
        if _MUTE.match(q):
            return volume('mute')
        if _UNMUTE.match(q):
            return volume('unmute')
        if _LOCK.match(q):
            return lock_screen()
        if m := _SEARCH.match(q):
            return web_search(m.group(1))
        if m := _OPEN.match(q):
            target = m.group(1).strip()
            if ' e ' in f' {target} ' or len(target.split()) > 5:
                return None  # pedido composto: deixa o cérebro planejar
            site = resolve_site(target)
            app, score = find_app(target)
            if app is not None and score >= 0.85:
                return open_app(target)
            if site:
                return open_url(site)
            if app is not None and score >= 0.78:
                return open_app(target)
    except ActionError as exc:
        return str(exc)
    except (OSError, subprocess.SubprocessError):
        return None
    return None


# -- ferramentas (Gemini Live e MCP) -----------------------------------------------------------------

TOOL_DECLARATIONS = [
    {
        'name': 'open_app',
        'description': 'Abre um aplicativo instalado no computador do Mestre pelo nome (ex.: Firefox, Spotify, Dolphin, terminal, configurações).',
        'parameters': {'type': 'OBJECT', 'properties': {'name': {'type': 'STRING', 'description': 'Nome do aplicativo'}}, 'required': ['name']},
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
                'action': {'type': 'STRING', 'enum': ['up', 'down', 'set', 'mute', 'unmute']},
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
        'name': 'lock_screen',
        'description': 'Bloqueia a tela do computador.',
        'parameters': {'type': 'OBJECT', 'properties': {}},
    },
]


def run_tool(name: str, args: dict) -> str:
    """Executa uma ferramenta e devolve o texto do resultado (erros viram texto, nunca exceção)."""
    try:
        if name == 'open_app':
            return open_app(str(args.get('name') or ''))
        if name == 'open_url':
            return open_url(str(args.get('url') or ''))
        if name in ('open_web_search', 'web_search'):
            return web_search(str(args.get('query') or ''))
        if name == 'media':
            return media(str(args.get('action') or ''))
        if name == 'volume':
            raw = args.get('value')
            return volume(str(args.get('action') or ''), int(raw) if isinstance(raw, (int, float)) else None)
        if name == 'lock_screen':
            return lock_screen()
        if name == 'get_datetime':
            return now_text()
        if name == 'run_command':
            return run_command(str(args.get('command') or ''))
        return f'Ferramenta desconhecida: {name}'
    except ActionError as exc:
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


__all__ = ['quick_intent', 'run_tool', 'TOOL_DECLARATIONS', 'find_app', 'list_apps', 'json_schema']
