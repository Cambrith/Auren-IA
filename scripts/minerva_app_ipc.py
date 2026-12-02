"""Lado da janela do canal `minerva_ipc`: instância única, foco e troca de modo.

O foco no Wayland é feito pelo compositor (o KWin e o Hyprland não deixam um
app "roubar" o foco sozinho):
  - KDE Plasma 6: script curto do KWin carregado por D-Bus (desminimiza e ativa).
  - Hyprland: `hyprctl dispatch focuswindow class:auren`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QUrl
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from minerva_ipc import MODES, app_socket_path, ensure_runtime_dir, mode_path, send_command

APP_ID = 'auren'
_KWIN_SCRIPT_NAME = 'minerva-focus'
_KWIN_SCRIPT = """
for (const w of workspace.windowList()) {
    if (w.resourceClass == "%s" && w.normalWindow) {
        w.minimized = false;
        workspace.activeWindow = w;
        break;
    }
}
""" % APP_ID


def _run_quiet(args: list[str], timeout: float = 2.0) -> str:
    try:
        res = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ''
    return res.stdout.strip() if res.returncode == 0 else ''


def _focus_kwin(script_path: Path) -> None:
    qdbus = shutil.which('qdbus6') or shutil.which('qdbus')
    if not qdbus:
        return
    script_path.write_text(_KWIN_SCRIPT)
    _run_quiet([qdbus, 'org.kde.KWin', '/Scripting', 'org.kde.kwin.Scripting.unloadScript', _KWIN_SCRIPT_NAME])
    script_id = _run_quiet(
        [qdbus, 'org.kde.KWin', '/Scripting', 'org.kde.kwin.Scripting.loadScript', str(script_path), _KWIN_SCRIPT_NAME]
    )
    if script_id.lstrip('-').isdigit() and int(script_id) >= 0:
        _run_quiet([qdbus, 'org.kde.KWin', f'/Scripting/Script{script_id}', 'org.kde.kwin.Script.run'])


def focus_with_compositor() -> None:
    """Pede ao compositor para trazer a janela da Minerva (em segundo plano)."""
    desktop = os.environ.get('XDG_CURRENT_DESKTOP', '').upper()

    def work():
        if os.environ.get('HYPRLAND_INSTANCE_SIGNATURE') and shutil.which('hyprctl'):
            _run_quiet(['hyprctl', 'dispatch', 'focuswindow', f'class:^({APP_ID})$'])
        elif 'KDE' in desktop:
            _focus_kwin(app_socket_path().parent / 'kwin-focus.js')

    threading.Thread(target=work, daemon=True).start()


def forward_to_running_instance(mode: str | None) -> bool:
    """Se já houver uma Minerva aberta, entrega o pedido a ela e devolve True."""
    payload = {'cmd': 'mode', 'mode': mode} if mode else {'cmd': 'show'}
    return send_command(payload) is not None


class MinervaAppIpc(QObject):
    """Servidor local da janela. `navigate(path)` carrega uma rota do app."""

    def __init__(
        self,
        win,
        base_url: str,
        navigate: Callable[[str], None],
        app_loaded: Callable[[], bool],
    ) -> None:
        super().__init__(win)
        self.win = win
        self.base_url = base_url
        self.navigate = navigate
        self.app_loaded = app_loaded
        self.pending_path: str | None = None
        self.server = QLocalServer(self)
        self.server.newConnection.connect(self._on_connection)

    def listen(self) -> bool:
        path = app_socket_path()
        ensure_runtime_dir(path)
        QLocalServer.removeServer(str(path))  # socket órfão de uma execução que caiu
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        return self.server.listen(str(path))

    def close(self) -> None:
        self.server.close()

    # -- conexões -----------------------------------------------------------------
    def _on_connection(self) -> None:
        while self.server.hasPendingConnections():
            sock: QLocalSocket = self.server.nextPendingConnection()
            sock.readyRead.connect(lambda s=sock: self._on_ready(s))
            sock.disconnected.connect(sock.deleteLater)

    def _on_ready(self, sock: QLocalSocket) -> None:
        if not sock.canReadLine():
            return
        line = bytes(sock.readLine()).decode('utf-8', errors='replace').strip()
        try:
            payload = json.loads(line or '{}')
        except ValueError:
            payload = {}
        ok = self.handle(payload)
        sock.write((json.dumps({'ok': ok}) + '\n').encode('utf-8'))
        sock.flush()
        sock.disconnectFromServer()

    # -- comandos -----------------------------------------------------------------
    def handle(self, payload: dict) -> bool:
        cmd = payload.get('cmd')
        if cmd == 'show':
            self.bring_to_front()
            return True
        if cmd == 'voice':
            self.bring_to_front()
            self.switch_mode('voice', toggle=True)
            return True
        if cmd == 'mode' and payload.get('mode') in MODES:
            self.bring_to_front()
            self.switch_mode(payload['mode'], toggle=False)
            return True
        return False

    def bring_to_front(self) -> None:
        win = self.win
        if win.isMinimized() or not win.isVisible():
            win.showMaximized()
        win.raise_()
        win.activateWindow()
        focus_with_compositor()

    def switch_mode(self, mode: str, toggle: bool) -> None:
        path = mode_path(mode)
        if not self.app_loaded():
            # Ainda no splash: abre direto na rota assim que o servidor responder.
            self.pending_path = path
            return
        js = (
            'window.__minervaMode ? window.__minervaMode('
            + json.dumps(mode)
            + ', '
            + ('true' if toggle else 'false')
            + ') : false'
        )

        def done(handled):
            if not handled:
                self.navigate(path)

        self.win.page().runJavaScript(js, done)

    def take_initial_path(self) -> str:
        path, self.pending_path = self.pending_path, None
        return path or '/'

    def url_for(self, path: str) -> QUrl:
        return QUrl(self.base_url + path)
