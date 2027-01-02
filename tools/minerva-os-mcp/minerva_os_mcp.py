#!/usr/bin/env python3
"""minerva-os-mcp — ferramentas locais da Minerva para o OpenJarvis (MCP por stdio).

Só biblioteca padrão (JSON-RPC 2.0 em linhas, como o cliente MCP do OpenJarvis fala).
Ferramentas:
  media_control     Spotify/mídia via playerctl (tocar, pausar, próxima, volume, abrir URI)
  ui_switch_view    troca a visualização do HUD do Modo Voz (orb, agents)
  system_telemetry  CPU, memória e carga lidas de /proc
  open_url, open_web_search, volume, lock_screen  ações do computador (minerva_voice/actions.py)
Registro no OpenJarvis: ver tools/minerva-os-mcp/README.md.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

SERVER_INFO = {'name': 'minerva-os-mcp', 'version': '0.1.0'}
VIEWS = ('orb', 'agents')
_SPOTIFY_URI = re.compile(r'^(spotify:[a-z]+:[A-Za-z0-9]+|https://open\.spotify\.com/[a-z]+/[A-Za-z0-9]+(\?\S*)?)$')

TOOLS = [
    {
        'name': 'media_control',
        'description': (
            'Controla o player de mídia do computador (Spotify por padrão) via playerctl: '
            'play, pause, toggle, next, previous, stop, status, volume (0-100) ou open_uri '
            '(URI spotify:track:..., spotify:playlist:... ou link open.spotify.com).'
        ),
        'inputSchema': {
            'type': 'object',
            'properties': {
                'action': {
                    'type': 'string',
                    'enum': ['play', 'pause', 'toggle', 'next', 'previous', 'stop', 'status', 'volume', 'open_uri'],
                },
                'player': {'type': 'string', 'description': 'Nome do player no playerctl (padrão: spotify).'},
                'uri': {'type': 'string'},
                'volume': {'type': 'integer', 'minimum': 0, 'maximum': 100},
            },
            'required': ['action'],
        },
    },
    {
        'name': 'ui_switch_view',
        'description': 'Troca a visualização do HUD do Modo Voz: orb (orbe) ou agents (registro).',
        'inputSchema': {
            'type': 'object',
            'properties': {'view': {'type': 'string', 'enum': list(VIEWS)}},
            'required': ['view'],
        },
    },
    {
        'name': 'system_telemetry',
        'description': 'Uso de CPU, memória e carga do computador (lido de /proc).',
        'inputSchema': {'type': 'object', 'properties': {}},
    },
]


class ToolError(Exception):
    pass


# -- media_control ---------------------------------------------------------------------
def _playerctl(*args: str) -> str:
    if not shutil.which('playerctl'):
        raise ToolError('playerctl não está instalado.')
    res = subprocess.run(['playerctl', *args], capture_output=True, text=True, timeout=5, check=False)
    if res.returncode != 0:
        raise ToolError((res.stderr or res.stdout).strip() or 'Nenhum player respondeu.')
    return res.stdout.strip()


def media_control(args: dict) -> str:
    action = args.get('action')
    player = str(args.get('player') or 'spotify')
    if not re.fullmatch(r'[\w.\-]+', player):
        raise ToolError('Nome de player inválido.')
    p = ['-p', player]
    simple = {'play': 'play', 'pause': 'pause', 'toggle': 'play-pause', 'next': 'next', 'previous': 'previous', 'stop': 'stop'}
    if action in simple:
        _playerctl(*p, simple[action])
        return f'{action} enviado ao {player}.'
    if action == 'status':
        status = _playerctl(*p, 'status')
        meta = _playerctl(*p, 'metadata', '--format', '{{artist}} — {{title}}')
        return f'{status}: {meta}'
    if action == 'volume':
        vol = args.get('volume')
        if not isinstance(vol, int) or not 0 <= vol <= 100:
            raise ToolError('volume precisa ser um inteiro de 0 a 100.')
        _playerctl(*p, 'volume', f'{vol / 100:.2f}')
        return f'Volume em {vol}%.'
    if action == 'open_uri':
        uri = str(args.get('uri') or '').strip()
        if not _SPOTIFY_URI.match(uri):
            raise ToolError('URI inválida: use spotify:<tipo>:<id> ou um link open.spotify.com.')
        _playerctl(*p, 'open', uri)
        return f'Abrindo {uri}.'
    raise ToolError(f'Ação desconhecida: {action}')


# -- ui_switch_view -----------------------------------------------------------------------
def _voice_socket() -> Path:
    override = os.environ.get('MINERVA_VOICE_SOCKET')
    if override:
        return Path(override)
    base = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    return Path(base) / 'minerva' / 'voice.sock'


def send_to_voice(payload: dict) -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(1.0)
            sock.connect(str(_voice_socket()))
            sock.sendall((json.dumps(payload) + '\n').encode('utf-8'))
            # O daemon manda um snapshot ao conectar; fechar sem lê-lo reseta a conexão
            # e o comando se perde. Fecha só a escrita e drena até o daemon encerrar.
            sock.shutdown(socket.SHUT_WR)
            while sock.recv(65536):
                pass
        return True
    except OSError:
        return False


def ui_switch_view(args: dict) -> str:
    view = args.get('view')
    if view not in VIEWS:
        raise ToolError(f'view precisa ser uma de: {", ".join(VIEWS)}')
    if not send_to_voice({'cmd': 'view', 'view': view}):
        raise ToolError('O Modo Voz não está aberto.')
    return f'HUD em {view}.'


# -- system_telemetry -----------------------------------------------------------------------
def system_telemetry(_args: dict) -> str:
    import time

    from minerva_voice.telemetry import Telemetry

    t = Telemetry()
    time.sleep(0.25)
    return json.dumps(t.sample(), ensure_ascii=False)


# -- ações do computador (mesma lógica do Modo Voz: minerva_voice/actions.py) ------------------
from minerva_voice import actions as _actions  # noqa: E402

_ACTION_TOOLS = (
    'open_app', 'close_app', 'list_open_apps', 'open_url', 'open_web_search',
    'volume', 'lock_screen', 'desktop_widgets', 'desktop_weather', 'wallpaper_music',
    'ai_agents_status', 'abrir_local', 'rotina', 'kwin_windows', 'kde_settings',
    'kde_menu', 'whatsapp_zapzap', 'minerva_memory',
)
TOOLS += [
    {'name': d['name'], 'description': d['description'], 'inputSchema': _actions.json_schema(d)}
    for d in _actions.TOOL_DECLARATIONS
    if d['name'] in _ACTION_TOOLS
]


def _action_handler(name: str):
    def run(args: dict) -> str:
        result = _actions.run_tool(name, args)
        if result.startswith('Erro:'):
            raise ToolError(result[6:])
        return result

    return run


HANDLERS = {
    'media_control': media_control,
    'ui_switch_view': ui_switch_view,
    'system_telemetry': system_telemetry,
    **{name: _action_handler(name) for name in _ACTION_TOOLS},
}


# -- JSON-RPC ----------------------------------------------------------------------------------
def handle(msg: dict) -> dict | None:
    method, mid = msg.get('method'), msg.get('id')
    if mid is None:  # notificação
        return None
    if method == 'initialize':
        version = (msg.get('params') or {}).get('protocolVersion', '2025-03-26')
        result = {'protocolVersion': version, 'capabilities': {'tools': {}}, 'serverInfo': SERVER_INFO}
    elif method == 'tools/list':
        result = {'tools': TOOLS}
    elif method == 'tools/call':
        params = msg.get('params') or {}
        handler = HANDLERS.get(params.get('name'))
        if handler is None:
            return {'jsonrpc': '2.0', 'id': mid, 'error': {'code': -32602, 'message': 'Ferramenta desconhecida'}}
        try:
            text, is_error = handler(params.get('arguments') or {}), False
        except ToolError as exc:
            text, is_error = str(exc), True
        except Exception as exc:  # nunca derruba o servidor
            text, is_error = f'Erro inesperado: {type(exc).__name__}', True
        result = {'content': [{'type': 'text', 'text': text}], 'isError': is_error}
    elif method == 'ping':
        result = {}
    else:
        return {'jsonrpc': '2.0', 'id': mid, 'error': {'code': -32601, 'message': f'Método não suportado: {method}'}}
    return {'jsonrpc': '2.0', 'id': mid, 'result': result}


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        reply = handle(msg) if isinstance(msg, dict) else None
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + '\n')
            sys.stdout.flush()


if __name__ == '__main__':
    main()
