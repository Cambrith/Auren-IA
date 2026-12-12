#!/usr/bin/env python3
"""Atalho global da Minerva (ex.: Super+Shift+M).

  minerva-trigger voice        # Minerva Voz leve (janela pequena, sem abrir a Minerva inteira)
  minerva-trigger voice-app    # Modo Voz em tela cheia dentro da Minerva
  minerva-trigger chat|dev     # foca a janela no modo pedido
  minerva-trigger show         # só traz a janela para frente

Com a Minerva aberta, fala com ela pelo socket Unix; fechada, abre o app já
no modo pedido (`auren_app.py --mode=...`).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from minerva_ipc import MODES, send_command  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def launch(mode: str | None) -> None:
    python = os.environ.get('MINERVA_APP_PYTHON') or str(ROOT / '.venv/bin/python')
    args = [python, str(ROOT / 'scripts/auren_app.py')]
    if mode:
        args.append(f'--mode={mode}')
    subprocess.Popen(
        args,
        cwd=str(ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def summon_hud() -> None:
    """Entrega o toque ao HUD residente; se não houver, abre um (já começa a ouvir)."""
    import socket

    hud = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}') / 'minerva/hud.sock'
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            sock.connect(str(hud))
            sock.sendall(b'summon\n')
        return
    except OSError:
        pass
    python = os.environ.get('MINERVA_APP_PYTHON') or str(ROOT / '.venv/bin/python')
    subprocess.Popen(
        [python, str(ROOT / 'scripts/minerva_hud.py')],
        cwd=str(ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def main(argv: list[str]) -> int:
    what = argv[1] if len(argv) > 1 else 'voice'
    if what == 'voice':
        summon_hud()
        return 0
    if what == 'voice-app':
        what = 'voice'
    if what not in (*MODES, 'show'):
        print(__doc__.strip(), file=sys.stderr)
        return 2
    payload = {'cmd': 'show'} if what == 'show' else (
        {'cmd': 'voice'} if what == 'voice' else {'cmd': 'mode', 'mode': what}
    )
    reply = send_command(payload)
    if reply is None:
        launch(None if what == 'show' else what)
        return 0
    return 0 if reply.get('ok', True) else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv))
