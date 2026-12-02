"""Canal local entre o atalho global (`minerva-trigger`) e a janela da Minerva.

Usa um socket Unix numa pasta 0700 de $XDG_RUNTIME_DIR: só o próprio usuário
alcança, nenhuma página web consegue acioná-lo (ao contrário de uma porta HTTP
em 127.0.0.1) e ele também serve de trava de instância única.

Protocolo: uma linha JSON de pedido, uma linha JSON de resposta.
  {"cmd": "voice"}                 -> abre/foca no Modo Voz; se já estiver nele, alterna a escuta
  {"cmd": "mode", "mode": "chat"}  -> foca e troca de modo (chat | dev | voice)
  {"cmd": "show"}                  -> só traz a janela para frente
Só biblioteca padrão: o gatilho precisa iniciar rápido.
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

MODES = ('chat', 'dev', 'voice')


def runtime_dir() -> Path:
    base = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    return Path(base) / 'minerva'


def app_socket_path() -> Path:
    override = os.environ.get('MINERVA_APP_SOCKET')
    return Path(override) if override else runtime_dir() / 'app.sock'


def ensure_runtime_dir(path: Path) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)


def send_command(payload: dict, timeout: float = 1.5) -> dict | None:
    """Envia um comando à instância aberta. None se não houver instância."""
    path = app_socket_path()
    if not path.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(str(path))
            sock.sendall((json.dumps(payload) + '\n').encode('utf-8'))
            data = b''
            while not data.endswith(b'\n'):
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
    except OSError:
        return None
    try:
        return json.loads(data.decode('utf-8') or '{}')
    except ValueError:
        return {}


def parse_mode_arg(argv: list[str]) -> tuple[str | None, list[str]]:
    """Extrai `--mode=voice` / `--mode voice` de argv e devolve (modo, argv_restante)."""
    mode = None
    rest: list[str] = []
    skip = False
    for i, arg in enumerate(argv):
        if skip:
            skip = False
            continue
        if arg.startswith('--mode='):
            mode = arg.split('=', 1)[1]
        elif arg == '--mode' and i + 1 < len(argv):
            mode = argv[i + 1]
            skip = True
        else:
            rest.append(arg)
    if mode is not None and mode not in MODES:
        mode = None
    return mode, rest


def mode_path(mode: str | None) -> str:
    return {'voice': '/voice', 'dev': '/dev'}.get(mode or '', '/')
