"""Minerva como app: abre a janela nativa AurenWindow imediatamente e inicia o servidor em segundo plano."""

import base64
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from PySide6.QtCore import QEventLoop, QLibraryInfo, QStandardPaths, QTimer, QTranslator, QUrl
from PySide6.QtGui import QIcon
from PySide6.QtWebEngineCore import (
    QWebEnginePage,
    QWebEnginePermission,
    QWebEngineProfile,
    QWebEngineSettings,
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication, QFileDialog

sys.path.insert(0, str(Path(__file__).resolve().parent))
from auren_window import AUREN_BACKGROUND, AurenWindow
from minerva_app_ipc import MinervaAppIpc, forward_to_running_instance
from minerva_ipc import mode_path, parse_mode_arg

ROOT = Path(__file__).resolve().parents[1]
PORT = int(os.environ.get('AUREN_PORT', '8080'))
URL = f'http://127.0.0.1:{PORT}'
STATE = Path(os.environ.get('AUREN_STATE_DIR') or Path.home() / '.local/share/auren')
SYSTEMD_UNIT = 'auren-backend.service'
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe_backend(timeout: float = 0.35) -> str:
    try:
        with _NO_PROXY_OPENER.open(f'{URL}/api/config', timeout=timeout) as resp:
            if resp.status != 200:
                return 'down'
            data = json.loads(resp.read().decode('utf-8'))
            return 'ready' if data.get('features', {}).get('auth') is False else 'wrong_auth'
    except (OSError, ValueError):
        return 'down'


def healthy(timeout: float = 0.35) -> bool:
    return probe_backend(timeout=timeout) == 'ready'


def secret_key() -> str:
    key_file = STATE / 'secret_key'
    if not key_file.exists():
        STATE.mkdir(parents=True, exist_ok=True)
        key_file.write_text(secrets.token_hex(32))
        key_file.chmod(0o600)
    return key_file.read_text().strip()


def build_server_env() -> dict[str, str]:
    env = {
        **os.environ,
        'WEBUI_NAME': 'Minerva',
        'DEFAULT_LOCALE': 'pt-BR',
        'WEBUI_AUTH': 'False',
        'WEBUI_SECRET_KEY': secret_key(),
        'DATA_DIR': str(STATE / 'data'),
        'ENABLE_VERSION_UPDATE_CHECK': 'False',
        'AUREN_LAZY_EMBEDDINGS': '1',
        'SCARF_NO_ANALYTICS': os.environ.get('SCARF_NO_ANALYTICS', 'true'),
        'DO_NOT_TRACK': os.environ.get('DO_NOT_TRACK', 'true'),
        'ANONYMIZED_TELEMETRY': os.environ.get('ANONYMIZED_TELEMETRY', 'False'),
    }
    hf_cached = Path.home() / '.cache/huggingface/hub/models--sentence-transformers--all-MiniLM-L6-v2'
    if hf_cached.exists():
        env.setdefault('HF_HUB_OFFLINE', '1')
        env.setdefault('TRANSFORMERS_OFFLINE', '1')
    return env


def systemd_unit_state(unit: str = SYSTEMD_UNIT) -> str | None:
    try:
        res = subprocess.run(
            ['systemctl', '--user', 'show', '-p', 'LoadState', '-p', 'ActiveState', unit],
            capture_output=True,
            text=True,
            check=False,
            timeout=1.5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    props: dict[str, str] = {}
    for line in res.stdout.splitlines():
        if '=' in line:
            key, value = line.split('=', 1)
            props[key.strip()] = value.strip()
    if props.get('LoadState') != 'loaded':
        return None
    return props.get('ActiveState') or None


def uvicorn_running(port: int = PORT) -> bool:
    try:
        res = subprocess.run(
            ['pgrep', '-f', f'[u]vicorn open_webui.main:app.*--port {port}'],
            capture_output=True,
            check=False,
            timeout=1.5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return res.returncode == 0


def spawn_server(kill_existing: bool = False) -> subprocess.Popen:
    if kill_existing:
        subprocess.run(
            ['pkill', '-f', f'[u]vicorn open_webui.main:app.*--port {PORT}'],
            check=False,
        )
        time.sleep(0.2)
    (STATE / 'data').mkdir(parents=True, exist_ok=True)
    with (STATE / 'server.log').open('a') as log_file:
        return subprocess.Popen(
            [
                str(ROOT / '.venv/bin/uvicorn'),
                'open_webui.main:app',
                '--host',
                '127.0.0.1',
                '--port',
                str(PORT),
            ],
            cwd=ROOT / 'backend',
            env=build_server_env(),
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def ensure_backend_running(
    stop_event: threading.Event | None = None,
    state: dict | None = None,
    wait_timeout: float = 35.0,
) -> bool:
    stop = stop_event or threading.Event()
    status_dict = state if state is not None else {}

    status = probe_backend(timeout=0.35)
    if status == 'ready':
        status_dict['ready'] = True
        return True

    if status == 'down':
        unit_state = systemd_unit_state() if PORT == 8080 else None
        already_booting = unit_state in ('activating', 'active') or uvicorn_running(PORT)
        if already_booting:
            deadline = time.monotonic() + wait_timeout
            while not stop.is_set() and time.monotonic() < deadline:
                status = probe_backend(timeout=0.35)
                if status == 'ready':
                    status_dict['ready'] = True
                    return True
                if status == 'wrong_auth':
                    break
                cur_unit = systemd_unit_state() if PORT == 8080 else None
                if cur_unit not in ('activating', 'active') and not uvicorn_running(PORT):
                    break
                stop.wait(0.15)
            if status == 'down' and PORT == 8080:
                unit_state = systemd_unit_state()

        if stop.is_set():
            return False

        if status == 'down' and PORT == 8080 and unit_state == 'inactive':
            try:
                subprocess.run(
                    ['systemctl', '--user', 'start', '--no-block', SYSTEMD_UNIT],
                    check=False,
                    timeout=3.0,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            else:
                deadline = time.monotonic() + wait_timeout
                while not stop.is_set() and time.monotonic() < deadline:
                    status = probe_backend(timeout=0.35)
                    if status == 'ready':
                        status_dict['ready'] = True
                        return True
                    if status == 'wrong_auth':
                        break
                    cur_unit = systemd_unit_state()
                    if cur_unit not in ('activating', 'active') and not uvicorn_running(PORT):
                        break
                    stop.wait(0.15)

    if stop.is_set():
        return False

    kill_existing = (status == 'wrong_auth') or uvicorn_running(PORT)
    proc = spawn_server(kill_existing=kill_existing)
    status_dict['proc'] = proc
    while not stop.is_set():
        if proc.poll() is not None:
            status_dict['failed'] = True
            return False
        if probe_backend(timeout=0.3) == 'ready':
            status_dict['ready'] = True
            return True
        stop.wait(0.12)
    return False


def splash_html(started_ms: int | None = None) -> str:
    webp_path = ROOT / 'static/minerva-splash-mono.webp'
    png_path = ROOT / 'static/lunvri-logo.png'
    extra_img_css = ''
    logo_tag = ''
    if webp_path.exists():
        b64 = base64.b64encode(webp_path.read_bytes()).decode('ascii')
        logo_tag = (
            f'<img src="data:image/webp;base64,{b64}" '
            f'width="104" height="104" alt="Minerva" decoding="sync" />'
        )
    elif png_path.exists():
        b64 = base64.b64encode(png_path.read_bytes()).decode('ascii')
        extra_img_css = 'filter: grayscale(1) brightness(0.74);'
        logo_tag = (
            f'<img src="data:image/png;base64,{b64}" '
            f'width="104" height="104" alt="Minerva" decoding="sync" />'
        )
    started_js = int(started_ms) if started_ms is not None else 0
    return f"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8" />
<meta name="color-scheme" content="dark" />
<style>
  html, body {{
    margin: 0;
    width: 100%;
    height: 100%;
    background: {AUREN_BACKGROUND};
    overflow: hidden;
  }}
  #splash-screen {{
    position: fixed;
    inset: 0;
    display: grid;
    place-items: center;
    background: {AUREN_BACKGROUND};
  }}
  #splash-screen img {{
    width: 104px;
    height: 104px;
    object-fit: contain;
    display: block;
    {extra_img_css}
    animation: auren-loading 2.6s ease-in-out infinite;
    animation-delay: var(--auren-pulse-delay, 0ms);
    transform-origin: center;
    will-change: transform, opacity;
  }}
  @keyframes auren-loading {{
    0%, 100% {{ opacity: 0.58; transform: scale(0.985); }}
    50% {{ opacity: 0.92; transform: scale(1.015); }}
  }}
  @media (prefers-reduced-motion: reduce) {{
    #splash-screen img {{
      animation: none !important;
      opacity: 0.82;
      transform: none;
    }}
  }}
</style>
</head>
<body>
<script>
(() => {{
  const started = window.__aurenLoadStarted || {started_js};
  const elapsed = started ? Math.max(0, Date.now() - started) : 0;
  document.documentElement.style.setProperty('--auren-pulse-delay', `${{-(elapsed % 2600)}}ms`);
}})();
</script>
<div id="splash-screen" role="status" aria-label="Carregando Minerva">{logo_tag}</div>
</body>
</html>"""


def _open_kde_portal_chooser(
    title: str,
    directory: bool = False,
    multiple: bool = False,
    accepted_mimes: list[str] | None = None,
    initial_dir: str = '',
) -> list[str] | None:
    """Abre o diálogo nativo do KDE Plasma via org.freedesktop.portal.FileChooser.

    Retorna lista de caminhos (vazia se cancelado) ou None se o portal falhar.
    """
    sys_python = '/usr/bin/python3'
    if not os.path.exists(sys_python):
        return None

    portal_script = (
        "import json, os, sys, uuid\n"
        "from urllib.parse import unquote, urlparse\n"
        "from gi.repository import GLib, Gio\n"
        "cfg = json.loads(sys.argv[1])\n"
        "bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)\n"
        "sender = bus.get_unique_name()[1:].replace('.', '_')\n"
        "token = f'minerva_{os.getpid()}_{uuid.uuid4().hex[:8]}'\n"
        "req_path = f'/org/freedesktop/portal/desktop/request/{sender}/{token}'\n"
        "loop = GLib.MainLoop()\n"
        "chosen = []\n"
        "done = [False]\n"
        "def _finish():\n"
        "    if not done[0]:\n"
        "        done[0] = True\n"
        "        if loop.is_running():\n"
        "            loop.quit()\n"
        "    return False\n"
        "def on_response(conn, sender_name, obj_path, iface, sig, params, user_data):\n"
        "    code, results = params.unpack()\n"
        "    if code == 0:\n"
        "        for u in results.get('uris') or []:\n"
        "            if isinstance(u, str) and u.startswith('file://'):\n"
        "                chosen.append(unquote(urlparse(u).path))\n"
        "    _finish()\n"
        "sub_id = bus.signal_subscribe(\n"
        "    'org.freedesktop.portal.Desktop',\n"
        "    'org.freedesktop.portal.Request',\n"
        "    'Response',\n"
        "    req_path,\n"
        "    None,\n"
        "    Gio.DBusSignalFlags.NONE,\n"
        "    on_response,\n"
        "    None,\n"
        ")\n"
        "opts = {\n"
        "    'handle_token': GLib.Variant('s', token),\n"
        "    'directory': GLib.Variant('b', bool(cfg.get('directory'))),\n"
        "    'multiple': GLib.Variant('b', bool(cfg.get('multiple'))),\n"
        "    'modal': GLib.Variant('b', True),\n"
        "}\n"
        "init_dir = (cfg.get('initial_dir') or '').strip()\n"
        "if init_dir and os.path.isdir(init_dir):\n"
        "    opts['current_folder'] = GLib.Variant('ay', os.fsencode(init_dir) + b'\\x00')\n"
        "mimes = [m for m in (cfg.get('mimes') or []) if isinstance(m, str) and m.strip()]\n"
        "if mimes and not cfg.get('directory'):\n"
        "    rules = [(1, m.strip()) if '/' in m else (0, f'*{m.strip()}' if m.strip().startswith('.') else m.strip()) for m in mimes]\n"
        "    opts['filters'] = GLib.Variant('a(sa(us))', [('Arquivos compatíveis', rules), ('Todos os arquivos', [(0, '*')])])\n"
        "timeout_id = GLib.timeout_add_seconds(180, _finish)\n"
        "try:\n"
        "    bus.call_sync(\n"
        "        'org.freedesktop.portal.Desktop',\n"
        "        '/org/freedesktop/portal/desktop',\n"
        "        'org.freedesktop.portal.FileChooser',\n"
        "        'OpenFile',\n"
        "        GLib.Variant('(ssa{sv})', ('', cfg.get('title') or 'Selecionar arquivo', opts)),\n"
        "        GLib.VariantType('(o)'),\n"
        "        Gio.DBusCallFlags.NONE,\n"
        "        15000,\n"
        "        None,\n"
        "    )\n"
        "    if not done[0]:\n"
        "        loop.run()\n"
        "finally:\n"
        "    GLib.source_remove(timeout_id)\n"
        "    bus.signal_unsubscribe(sub_id)\n"
        "print(json.dumps(chosen))\n"
    )
    cfg = json.dumps({
        'title': title,
        'directory': directory,
        'multiple': multiple,
        'mimes': accepted_mimes or [],
        'initial_dir': initial_dir,
    })
    try:
        proc = subprocess.run(
            [sys_python, '-c', portal_script, cfg],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=185,
            check=False,
        )
        if proc.returncode != 0:
            return None
        parsed = json.loads(proc.stdout.decode('utf-8', errors='replace').strip() or '[]')
        return [str(p) for p in parsed if isinstance(p, str)]
    except Exception:
        return None


_LOCAL_HOSTS = frozenset({'127.0.0.1', 'localhost'})
_GRANTED_PERMISSIONS = frozenset(
    {
        QWebEnginePermission.PermissionType.MediaAudioCapture,
        QWebEnginePermission.PermissionType.ClipboardReadWrite,
    }
)


class _NewWindowPage(QWebEnginePage):
    """Recebe o pedido de "nova janela" do Qt e abre só o visualizador de código-fonte."""

    def __init__(self, owner):
        super().__init__(owner.profile(), owner)
        self._owner = owner

    def acceptNavigationRequest(self, url, nav_type, is_main_frame):
        # O Qt pede a aba do código-fonte apontando para a própria página atual
        # (não para "view-source:"); links com target=_blank apontam para outro lugar.
        owner_url = self._owner.url().toString().split('#')[0]
        if url.scheme() == 'view-source':
            self._owner.show_source(url)
        elif url.toString().split('#')[0] == owner_url:
            self._owner.show_source(QUrl(f'view-source:{owner_url}'))
        QTimer.singleShot(0, self.deleteLater)
        return False


class PortalWebEnginePage(QWebEnginePage):
    """QWebEnginePage que usa o diálogo nativo do KDE Plasma ao anexar arquivos/pastas.

    Também libera, só para a própria interface local, o microfone (ditado) e a
    área de transferência (botões de copiar): o Qt WebEngine nega os dois por padrão.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        settings = self.settings()
        settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanAccessClipboard, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanPaste, True)
        self.permissionRequested.connect(self._on_permission_requested)

    def createWindow(self, window_type):
        """"Ver código da página" pede uma aba nova; sem isto o Qt a descartava."""
        return _NewWindowPage(self)

    def show_source(self, url):
        view = QWebEngineView()
        view.setPage(QWebEnginePage(self.profile(), view))
        view.setWindowTitle('Código da página — Minerva')
        view.resize(1100, 760)
        view.setUrl(url)
        view.show()
        # Guarda a referência: sem ela o Python destrói a janela logo após abrir.
        self._source_views = [*getattr(self, '_source_views', []), view]

    @staticmethod
    def _on_permission_requested(permission):
        if (
            permission.origin().host() in _LOCAL_HOSTS
            and permission.permissionType() in _GRANTED_PERMISSIONS
        ):
            permission.grant()

    def chooseFiles(self, mode, oldFiles, acceptedMimeTypes):
        directory = mode == QWebEnginePage.FileSelectionMode.FileSelectUploadFolder
        multiple = mode == QWebEnginePage.FileSelectionMode.FileSelectOpenMultiple
        title = 'Selecionar pasta' if directory else 'Selecionar arquivo'
        initial_dir = str(Path(oldFiles[0]).parent) if oldFiles else str(Path.home())

        holder: dict[str, object] = {'done': False, 'paths': None}
        loop = QEventLoop(self)

        def _worker():
            try:
                holder['paths'] = _open_kde_portal_chooser(
                    title=title,
                    directory=directory,
                    multiple=multiple,
                    accepted_mimes=list(acceptedMimeTypes or []),
                    initial_dir=initial_dir,
                )
            finally:
                holder['done'] = True

        threading.Thread(target=_worker, daemon=True).start()
        poll = QTimer(loop)
        poll.timeout.connect(lambda: loop.quit() if holder['done'] else None)
        poll.start(40)
        loop.exec()
        poll.stop()

        paths = holder['paths']
        if isinstance(paths, list):
            return paths
        return super().chooseFiles(mode, oldFiles, acceptedMimeTypes)


def _install_qt_translations(app):
    """Carrega as traduções pt-BR do Qt (menu do botão direito, diálogos nativos)."""
    folder = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
    for name in ('qtbase', 'qtwebengine'):
        translator = QTranslator(app)
        if translator.load(f'{name}_pt_BR', folder):
            app.installTranslator(translator)


def main():
    os.environ.setdefault('QT_QPA_PLATFORMTHEME', 'xdgdesktopportal')
    flags = os.environ.get('QTWEBENGINE_CHROMIUM_FLAGS', '')
    if '--lang' not in flags:
        os.environ['QTWEBENGINE_CHROMIUM_FLAGS'] = f'{flags} --lang=pt-BR'.strip()
    # Instância única: se a Minerva já estiver aberta, só entrega o pedido a ela.
    start_mode, qt_args = parse_mode_arg(sys.argv[1:])
    if forward_to_running_instance(start_mode):
        return

    already_up = healthy(timeout=0.25)

    app = QApplication([sys.argv[0], *qt_args])
    _install_qt_translations(app)
    app.setApplicationName('Minerva')
    app.setDesktopFileName('auren')
    app.setWindowIcon(QIcon(str(ROOT / 'static/favicon.png')))

    profile = QWebEngineProfile('auren', app)
    profile.setPersistentStoragePath(str(STATE / 'webengine'))
    profile.setCachePath(str(STATE / 'webengine/cache'))
    profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.DiskHttpCache)
    profile.setPersistentCookiesPolicy(
        QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies
    )

    win = AurenWindow()
    win.set_header_unlocked(False)
    win.setPage(PortalWebEnginePage(profile, win.web))

    stop_event = threading.Event()
    app.aboutToQuit.connect(stop_event.set)

    state = {'proc': None, 'ready': False, 'failed': False, 'booting': False}
    expecting_app_load = [False]
    header_deadline = [0.0]
    js_pending = [False]

    boot_timer = QTimer(win)
    header_poll_timer = QTimer(win)

    def load_path(path: str):
        expecting_app_load[0] = True
        win.setUrl(QUrl(URL + path))

    ipc = MinervaAppIpc(
        win,
        URL,
        navigate=load_path,
        app_loaded=lambda: win.web.url().toString().startswith(URL) and not expecting_app_load[0],
    )
    ipc.pending_path = mode_path(start_mode) if start_mode else None
    ipc.listen()
    app.aboutToQuit.connect(ipc.close)

    def navigate_to_app():
        load_path(ipc.take_initial_path())

    def check_ready():
        if state['ready']:
            boot_timer.stop()
            navigate_to_app()
        elif state['failed']:
            boot_timer.stop()
            sys.exit(f'Servidor não iniciou; veja {STATE / "server.log"}')

    boot_timer.timeout.connect(check_ready)

    def start_backend_wait():
        if state['booting']:
            return
        state['booting'] = True
        state['ready'] = False
        state['failed'] = False

        def worker():
            try:
                ensure_backend_running(stop_event, state)
            finally:
                state['booting'] = False

        threading.Thread(target=worker, daemon=True).start()
        boot_timer.start(100)

    def on_js_ready(value):
        js_pending[0] = False
        if value:
            header_poll_timer.stop()
            win.set_header_unlocked(True)

    def poll_interface_ready():
        if time.monotonic() >= header_deadline[0]:
            header_poll_timer.stop()
            win.set_header_unlocked(True)
            return
        if js_pending[0]:
            return
        js_pending[0] = True
        win.page().runJavaScript('Boolean(window.__aurenInterfaceReady)', on_js_ready)

    header_poll_timer.timeout.connect(poll_interface_ready)

    def on_load_finished(ok: bool):
        url_str = win.web.url().toString()
        if url_str.startswith('data:') or url_str == 'about:blank':
            return
        if ok and url_str.startswith(URL):
            expecting_app_load[0] = False
            header_deadline[0] = time.monotonic() + 5.0
            js_pending[0] = False
            header_poll_timer.start(60)
            return
        if not ok and (
            expecting_app_load[0]
            or url_str.startswith(URL)
            or url_str.startswith('chrome-error://')
        ):
            header_poll_timer.stop()
            win.set_header_unlocked(False)
            expecting_app_load[0] = False
            win.setHtml(splash_html(win.loading_started))
            QTimer.singleShot(300, start_backend_wait)

    win.web.loadFinished.connect(on_load_finished)

    def handle_download(download):
        downloads_dir = (
            QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
            or str(Path.home() / 'Downloads')
        )
        suggested = download.downloadFileName() or 'download'
        target, _ = QFileDialog.getSaveFileName(
            win, 'Salvar arquivo', str(Path(downloads_dir) / suggested)
        )
        if target:
            download.setDownloadDirectory(str(Path(target).parent))
            download.setDownloadFileName(Path(target).name)
            download.accept()
        else:
            download.cancel()

    profile.downloadRequested.connect(handle_download)

    if already_up:
        navigate_to_app()
        win.maximize_window()
        QTimer.singleShot(50, win.showMaximized)
        sys.exit(app.exec())

    win.setHtml(splash_html(win.loading_started))
    win.maximize_window()
    QTimer.singleShot(50, win.showMaximized)
    start_backend_wait()

    sys.exit(app.exec())


if __name__ == '__main__':
    main()
