"""Testes unitários do app standalone zero-conflito Minerva Remote."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / 'backend'
for p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

# No venv de testes de minerva_voice, dependências pesadas do backend (ex: bcrypt)
# podem não estar instaladas; nesse caso fazemos stub mínimo de open_webui.utils.auth.
try:
    import open_webui.utils.auth  # noqa: F401
except ModuleNotFoundError:
    auth_stub = types.ModuleType('open_webui.utils.auth')

    async def _no_user(*_args, **_kwargs):
        return None

    auth_stub.get_verified_user = _no_user
    auth_stub.get_verified_user_by_token = _no_user
    sys.modules['open_webui.utils.auth'] = auth_stub

from open_webui.routers import minerva_remote, voice  # noqa: E402


@pytest.fixture()
def isolated_devices(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    dev_file = tmp_path / 'remote_devices.json'
    monkeypatch.setattr(voice, 'REMOTE_DEVICES_PATH', dev_file)
    raw_token = 'mr_test_token_1234567890abcdef'
    voice._save_devices([
        {
            'id': 'dev01',
            'name': 'Edge 60 Pro Test',
            'token_hash': voice._hash_token(raw_token),
            'created_at': 1700000000,
        }
    ])
    return raw_token


@pytest.fixture()
def client(isolated_devices: str):
    app = FastAPI()
    app.include_router(voice.router, prefix='/api/v1/voice')
    app.include_router(minerva_remote.router, prefix='/minerva-remote')
    return TestClient(app)


def test_manifest_is_isolated_from_open_webui(client: TestClient):
    res = client.get('/minerva-remote/manifest.webmanifest')
    assert res.status_code == 200
    assert 'application/manifest+json' in res.headers.get('content-type', '')
    data = res.json()
    assert data['id'] == '/minerva-remote/'
    assert data['scope'] == '/minerva-remote/'
    assert data['start_url'] == '/minerva-remote/'
    assert data['display'] == 'standalone'
    assert data['name'] == 'Minerva'
    assert data['theme_color'] == '#080d17'
    assert data['background_color'] == '#080d17'
    assert len(data['icons']) == 4
    expected_icons = {
        ('/minerva-remote/icons/minerva-white-192.png', '192x192', 'any'),
        ('/minerva-remote/icons/minerva-white-512.png', '512x512', 'any'),
        ('/minerva-remote/icons/minerva-maskable-192.png', '192x192', 'maskable'),
        ('/minerva-remote/icons/minerva-maskable-512.png', '512x512', 'maskable'),
    }
    got_icons = {(i['src'], i['sizes'], i['purpose']) for i in data['icons']}
    assert got_icons == expected_icons
    for icon in data['icons']:
        assert icon['type'] == 'image/png'
    assert len(data['shortcuts']) == 3
    for sc in data['shortcuts']:
        assert len(sc['icons']) == 1
        sc_icon = sc['icons'][0]
        assert sc_icon['src'] == '/minerva-remote/icons/minerva-white-192.png'
        assert sc_icon['sizes'] == '192x192'
        assert sc_icon['type'] == 'image/png'
        assert sc_icon['purpose'] == 'any'

    head = client.head('/minerva-remote/manifest.webmanifest')
    assert head.status_code == 200
    assert 'application/manifest+json' in head.headers.get('content-type', '')


def test_index_redirect_and_sw_headers(client: TestClient):
    redir = client.get('/minerva-remote?remote_token=abc', follow_redirects=False)
    assert redir.status_code == 307
    assert redir.headers['location'] == '/minerva-remote/?remote_token=abc'

    html = client.get('/minerva-remote/')
    assert html.status_code == 200
    assert '/minerva-remote/manifest.webmanifest' in html.text
    assert 'href="/manifest.json"' not in html.text

    sw = client.get('/minerva-remote/sw.js')
    assert sw.status_code == 200
    assert sw.headers.get('service-worker-allowed') == '/minerva-remote/'


def test_icons_valid_png_and_traversal_blocked(client: TestClient):
    for name in (
        'minerva-white-192.png',
        'minerva-white-512.png',
        'minerva-maskable-192.png',
        'minerva-maskable-512.png',
        'minerva-transparent-192.png',
        'icon-192.png',
        'icon-512.png',
        'icon-maskable-512.png',
    ):
        res = client.get(f'/minerva-remote/icons/{name}')
        assert res.status_code == 200
        assert res.content.startswith(b'\x89PNG\r\n\x1a\n')
        assert 'no-cache' in res.headers.get('cache-control', '')
        head = client.head(f'/minerva-remote/icons/{name}')
        assert head.status_code == 200
        assert head.headers.get('content-type', '').startswith('image/png')
    bad = client.get('/minerva-remote/icons/..%2Fapp.js')
    assert bad.status_code in (400, 404)


def test_orb_js_and_inter_font_served(client: TestClient):
    orb = client.get('/minerva-remote/orb.js')
    assert orb.status_code == 200
    assert 'MinervaOrb' in orb.text
    assert 'gl_FragColor' in orb.text
    assert 'mat3(uModelView)' not in orb.text
    assert 'fbm(' in orb.text
    snd = client.get('/minerva-remote/sound.js')
    assert snd.status_code == 200
    assert 'MinervaSound' in snd.text
    font = client.get('/minerva-remote/fonts/Inter-Variable.ttf')
    assert font.status_code == 200
    assert len(font.content) > 100000


def test_sessions_kind_filter(client: TestClient, isolated_devices: str):
    headers = {'X-Minerva-Device-Token': isolated_devices}
    with patch('minerva_voice.memory.list_voice_chats', return_value=[{'id': 'v1', 'is_voice': True}]) as mock_list:
        r_v = client.get('/api/v1/voice/sessions?kind=voice&limit=20', headers=headers)
        assert r_v.status_code == 200
        mock_list.assert_called_with(limit=20, only_voice=False, kind='voice')
        r_c = client.get('/api/v1/voice/sessions?kind=chat&limit=15', headers=headers)
        assert r_c.status_code == 200
        mock_list.assert_called_with(limit=15, only_voice=False, kind='chat')


def test_minerva_service_actions_and_confirmations(client: TestClient, isolated_devices: str):
    headers = {'X-Minerva-Device-Token': isolated_devices}

    # Subação inválida -> 400
    bad = client.post(
        '/minerva-remote/api/action',
        headers=headers,
        json={'action': 'minerva_service', 'params': {'action': 'destroy_everything'}},
    )
    assert bad.status_code == 400

    # Parar pipeline / reiniciar backend exigem confirm: true
    for sub in ('stop_pipeline', 'restart_backend'):
        no_conf = client.post(
            '/minerva-remote/api/action',
            headers=headers,
            json={'action': 'minerva_service', 'params': {'action': sub}},
        )
        assert no_conf.status_code == 400

    # Status retorna dict
    with patch.object(minerva_remote, '_services_status', return_value={'backend': 'active', 'linger': True}):
        ok = client.post(
            '/minerva-remote/api/action',
            headers=headers,
            json={'action': 'minerva_service', 'params': {'action': 'status'}},
        )
        assert ok.status_code == 200
        assert ok.json()['result']['linger'] is True

    # standby / pause encaminham para supervisor.send_cmd
    with patch.object(voice.supervisor, 'send_cmd', new=AsyncMock(return_value=True)) as mock_cmd:
        for sub, expected_cmd in (('standby', 'standby'), ('pause', 'pause'), ('wake', 'listen')):
            res = client.post(
                '/minerva-remote/api/action',
                headers=headers,
                json={'action': 'minerva_service', 'params': {'action': sub}},
            )
            assert res.status_code == 200
            mock_cmd.assert_awaited_with({'cmd': expected_cmd})


def test_api_requires_auth(client: TestClient, isolated_devices: str):
    for method, path, kwargs in (
        ('GET', '/minerva-remote/api/whoami', {}),
        ('GET', '/minerva-remote/api/telemetry', {}),
        ('GET', '/minerva-remote/api/screen', {}),
        ('POST', '/minerva-remote/api/action', {'json': {'action': 'weather'}}),
    ):
        r = client.request(method, path, **kwargs)
        assert r.status_code == 401, f'{method} {path} should require auth'

    headers = {'X-Minerva-Device-Token': isolated_devices}
    whoami = client.get('/minerva-remote/api/whoami', headers=headers)
    assert whoami.status_code == 200
    assert whoami.json()['device_name'] == 'Edge 60 Pro Test'


def test_action_whitelist_and_lock_confirm(client: TestClient, isolated_devices: str):
    headers = {'X-Minerva-Device-Token': isolated_devices}

    # Ação desconhecida -> 400
    bad = client.post('/minerva-remote/api/action', headers=headers, json={'action': 'rm_rf'})
    assert bad.status_code == 400

    # Bloquear PC sem confirm: true -> 400
    lock_no = client.post('/minerva-remote/api/action', headers=headers, json={'action': 'lock_screen', 'params': {}})
    assert lock_no.status_code == 400

    # Bloquear PC com confirm: true -> executa helper
    with patch('minerva_voice.actions.lock_screen', return_value='Tela bloqueada.') as mock_lock:
        lock_ok = client.post(
            '/minerva-remote/api/action',
            headers=headers,
            json={'action': 'lock_screen', 'params': {'confirm': True}},
        )
        assert lock_ok.status_code == 200
        assert lock_ok.json()['result'] == 'Tela bloqueada.'
        mock_lock.assert_called_once()

    # Espiar WhatsApp -> chama whatsapp_zapzap com peek_messages
    with patch('minerva_voice.actions.run_tool', return_value='2 novas') as mock_tool:
        res = client.post(
            '/minerva-remote/api/action',
            headers=headers,
            json={'action': 'whatsapp_peek', 'params': {'account': 'all', 'limit': 15}},
        )
        assert res.status_code == 200
        mock_tool.assert_called_once_with(
            'whatsapp_zapzap', {'action': 'peek_messages', 'account': 'all', 'limit': 15}
        )


def test_screen_endpoint_returns_bytes(client: TestClient, isolated_devices: str):
    headers = {'X-Minerva-Device-Token': isolated_devices}
    with patch.object(minerva_remote, '_capture_screen_sync', return_value=(b'\xff\xd8\xffdemo', 'image/jpeg')):
        res = client.get('/minerva-remote/api/screen', headers=headers)
        assert res.status_code == 200
        assert res.headers['content-type'].startswith('image/jpeg')
        assert res.content == b'\xff\xd8\xffdemo'


def test_bridge_ws_sends_remote_stop_on_disconnect(isolated_devices: str):
    sent: list[dict] = []

    class FakeWriter:
        def __init__(self):
            self.closed = False

        def is_closing(self):
            return self.closed

        def write(self, data: bytes):
            for line in data.decode('utf-8').splitlines():
                if line.strip():
                    sent.append(json.loads(line))

        async def drain(self):
            return None

        def close(self):
            self.closed = True

    class FakeReader:
        async def readline(self):
            await asyncio.sleep(0.05)
            return b''

    fake_writer = FakeWriter()
    fake_reader = FakeReader()

    app = FastAPI()
    app.include_router(voice.router, prefix='/api/v1/voice')

    with (
        patch.object(voice.supervisor, 'acquire', new=AsyncMock()),
        patch.object(voice.supervisor, 'release', new=AsyncMock()),
        patch.object(voice.supervisor, 'connect', new=AsyncMock(return_value=(fake_reader, fake_writer))),
    ):
        with TestClient(app) as tc:
            with tc.websocket_connect('/api/v1/voice/remote') as ws:
                ws.send_json({'type': 'auth', 'device_token': isolated_devices, 'audio_mode': 'remote'})
                first = ws.receive_json()
                assert first['t'] == 'state'
                ws.close()

    cmds = [m.get('cmd') for m in sent]
    assert 'remote_start' in cmds
    assert 'remote_stop' in cmds
