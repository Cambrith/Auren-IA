"""Modo Voz da Minerva: supervisiona o pipeline, expõe Memória/Sessões/Config e o bridge Minerva Remote (PWA).

Rotas HTTP/WS (prefixo `/api/v1/voice`):
  WS  /events                eventos JSON do pipeline local (JWT ou device_token)
  WS  /remote                áudio bidirecional binário PCM16 (celular ↔ PC, zero créditos extras)
  GET /status                estado do pipeline e modo de áudio
  GET /sessions              lista conversas sincronizadas do webui.db (Voz e Chat)
  GET /sessions/{chat_id}    turnos de uma conversa
  POST /sessions/new         inicia nova conversa limpa no pipeline
  GET /memory                fatos, episódios e contagem Obsidian
  POST /memory               salva novo fato
  DELETE /memory/{fact_id}   remove fato
  POST /memory/reindex       reindexa incrementalmente o Obsidian Vault
  GET /config                preferências atuais da Minerva Voz
  POST /config               atualiza preferências ao vivo (voz, barge-in, wake)
  GET /remote/devices        lista dispositivos móveis pareados
  POST /remote/pair          gera token de pareamento seguro (0600) + URL PWA
  DELETE /remote/devices/{device_id} revoga dispositivo móvel
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect

from open_webui.utils.auth import get_verified_user, get_verified_user_by_token

log = logging.getLogger(__name__)
router = APIRouter()

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from minerva_voice import memory as minerva_mem  # noqa: E402

GRACE_S = float(os.environ.get('MINERVA_VOICE_KEEP_S', '600'))
CONNECT_TIMEOUT_S = 25.0
UNIT = os.environ.get('MINERVA_VOICE_UNIT', 'minerva-voz-pipeline.service')
REMOTE_DEVICES_PATH = Path.home() / '.config/minerva/remote_devices.json'
ENV_PATH = REPO_ROOT / 'minerva_voice' / '.env'


def _socket_path() -> Path:
    override = os.environ.get('MINERVA_VOICE_SOCKET')
    if override:
        return Path(override)
    base = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
    return Path(base) / 'minerva' / 'voice.sock'


def _voice_python() -> str:
    return os.environ.get(
        'MINERVA_VOICE_PYTHON',
        str(Path.home() / 'Projetos/Minerva-Assistente/.venv/bin/python'),
    )


async def _run(*args: str, timeout: float = 5.0) -> tuple[int, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode or 0, out.decode('utf-8', 'replace').strip()
    except (OSError, asyncio.TimeoutError) as exc:
        return 1, str(exc)


# -- Dispositivos pareados (Minerva Remote) -----------------------------------------------


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _load_devices() -> list[dict[str, Any]]:
    if not REMOTE_DEVICES_PATH.is_file():
        return []
    try:
        data = json.loads(REMOTE_DEVICES_PATH.read_text(encoding='utf-8'))
        return [d for d in data if isinstance(d, dict) and d.get('id') and d.get('token_hash')] if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_devices(devices: list[dict[str, Any]]) -> None:
    REMOTE_DEVICES_PATH.parent.mkdir(parents=True, exist_ok=True)
    REMOTE_DEVICES_PATH.write_text(json.dumps(devices, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    with contextlib.suppress(OSError):
        os.chmod(REMOTE_DEVICES_PATH, 0o600)


def _verify_device_token(raw_token: str) -> dict[str, Any] | None:
    tok = str(raw_token or '').strip()
    if len(tok) < 16:
        return None
    digest = _hash_token(tok)
    for dev in _load_devices():
        if hmac.compare_digest(str(dev.get('token_hash', '')), digest):
            return dev
    return None


async def _auth_user_or_device(request: Request) -> dict[str, Any]:
    """Aceita JWT padrão do Open WebUI OU header `X-Minerva-Device-Token` / Bearer pareado."""
    dev_tok = request.headers.get('x-minerva-device-token', '').strip()
    if dev_tok and _verify_device_token(dev_tok) is not None:
        return {'kind': 'device'}
    auth = request.headers.get('authorization', '')
    if auth.lower().startswith('bearer '):
        candidate = auth[7:].strip()
        if candidate.startswith('mr_') and _verify_device_token(candidate) is not None:
            return {'kind': 'device'}
        try:
            user = await get_verified_user_by_token(candidate)
            if user is not None:
                return {'kind': 'user', 'user': user}
        except Exception:
            pass
    try:
        user = await get_verified_user(request)
        if user is not None:
            return {'kind': 'user', 'user': user}
    except Exception:
        pass
    raise HTTPException(status_code=401, detail='Autenticação necessária (JWT ou device_token válido).')


def _read_voice_env() -> dict[str, str]:
    out: dict[str, str] = {}
    if not ENV_PATH.is_file():
        return out
    for raw in ENV_PATH.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


# -- Supervisor do pipeline ---------------------------------------------------------------


class Supervisor:
    def __init__(self) -> None:
        self.clients = 0
        self.lock = asyncio.Lock()
        self.stop_task: asyncio.Task | None = None
        self.proc: subprocess.Popen | None = None
        self.mode: str | None = None

    async def _launch_mode(self) -> str:
        forced = os.environ.get('MINERVA_VOICE_LAUNCH')
        if forced in ('systemd', 'subprocess'):
            return forced
        code, _ = await _run('systemctl', '--user', 'cat', UNIT)
        return 'systemd' if code == 0 else 'subprocess'

    async def running(self) -> bool:
        path = _socket_path()
        if not path.exists():
            return False
        try:
            _r, w = await asyncio.wait_for(asyncio.open_unix_connection(str(path)), 1.0)
        except (OSError, asyncio.TimeoutError):
            return False
        w.close()
        return True

    async def acquire(self) -> None:
        async with self.lock:
            self.clients += 1
            if self.stop_task and not self.stop_task.done():
                self.stop_task.cancel()
            self.stop_task = None
            if await self.running():
                return
            self.mode = await self._launch_mode()
            if self.mode == 'systemd':
                code, out = await _run('systemctl', '--user', 'start', '--no-block', UNIT)
                if code != 0:
                    log.warning('Modo Voz: systemctl start falhou (%s); usando processo filho', out)
                    self.mode = 'subprocess'
            if self.mode == 'subprocess' and (self.proc is None or self.proc.poll() is not None):
                self.proc = subprocess.Popen(
                    [_voice_python(), '-m', 'minerva_voice'],
                    cwd=str(REPO_ROOT),
                    env={**os.environ, 'PYTHONPATH': str(REPO_ROOT)},
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )

    async def release(self) -> None:
        async with self.lock:
            self.clients = max(0, self.clients - 1)
            if self.clients == 0 and (self.stop_task is None or self.stop_task.done()):
                self.stop_task = asyncio.create_task(self._stop_later())

    async def _stop_later(self) -> None:
        await asyncio.sleep(GRACE_S)
        async with self.lock:
            if self.clients == 0 and not await self._always_on():
                await self.stop()

    async def _always_on(self) -> bool:
        code, out = await _run('systemctl', '--user', 'is-enabled', UNIT)
        return code == 0 and out.strip() == 'enabled'

    async def stop(self) -> None:
        if self.mode == 'systemd' or (self.mode is None and await self._launch_mode() == 'systemd'):
            await _run('systemctl', '--user', 'stop', '--no-block', UNIT)
        proc, self.proc = self.proc, None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                await asyncio.to_thread(proc.wait, 3)
            except subprocess.TimeoutExpired:
                proc.kill()

    async def connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        deadline = time.monotonic() + CONNECT_TIMEOUT_S
        last_exc: Exception | None = None
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise RuntimeError('o pipeline de voz encerrou ao iniciar')
            try:
                return await asyncio.open_unix_connection(str(_socket_path()), limit=2 << 20)
            except OSError as exc:
                last_exc = exc
                await asyncio.sleep(0.15)
        raise RuntimeError(f'pipeline de voz não respondeu ({last_exc})')

    async def send_cmd(self, payload: dict[str, Any]) -> bool:
        if not await self.running():
            return False
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(_socket_path()), limit=1 << 20), 2.0)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(reader.readline(), 1.0)
            writer.write((json.dumps(payload, ensure_ascii=False) + '\n').encode('utf-8'))
            await writer.drain()
            writer.close()
            return True
        except (OSError, asyncio.TimeoutError):
            return False


supervisor = Supervisor()


async def _ws_auth(ws: WebSocket) -> tuple[bool, dict[str, Any]]:
    """Primeira mensagem: {"type": "auth", "token"?: jwt, "device_token"?: mr_..., "audio_mode"?: "local"|"remote"}."""
    try:
        first = json.loads(await asyncio.wait_for(ws.receive_text(), 10))
    except (asyncio.TimeoutError, ValueError, WebSocketDisconnect):
        return False, {}
    if not isinstance(first, dict) or first.get('type') != 'auth':
        return False, {}
    dev_tok = str(first.get('device_token') or '').strip()
    if dev_tok and _verify_device_token(dev_tok) is not None:
        return True, first
    jwt_tok = str(first.get('token') or '').strip()
    if jwt_tok.startswith('mr_') and _verify_device_token(jwt_tok) is not None:
        return True, first
    if jwt_tok:
        try:
            user = await get_verified_user_by_token(jwt_tok)
            if user is not None:
                return True, first
        except Exception:
            pass
    return False, {}


async def _bridge_ws(ws: WebSocket, *, force_remote: bool = False) -> None:
    await ws.accept()
    ok, first = await _ws_auth(ws)
    if not ok:
        with contextlib.suppress(Exception):
            await ws.close(code=4003)
        return

    await supervisor.acquire()
    writer: asyncio.StreamWriter | None = None
    try:
        await ws.send_json({'t': 'state', 'state': 'starting', 'detail': '', 'mic': False})
        try:
            reader, writer = await supervisor.connect()
        except RuntimeError as exc:
            await ws.send_json({'t': 'error', 'msg': f'Não consegui iniciar o Modo Voz: {exc}'})
            return

        remote_active = bool(force_remote or first.get('audio_mode') == 'remote')
        if remote_active:
            writer.write((json.dumps({'cmd': 'remote_start'}) + '\n').encode('utf-8'))
            await writer.drain()

        async def daemon_to_ws() -> None:
            while line := await reader.readline():
                txt = line.decode('utf-8', 'replace')
                if '"t": "remote_audio"' in txt or '"t":"remote_audio"' in txt:
                    try:
                        ev = json.loads(txt)
                        if ev.get('t') == 'remote_audio' and ev.get('pcm16'):
                            await ws.send_bytes(base64.b64decode(ev['pcm16']))
                            continue
                    except (ValueError, Exception):
                        pass
                await ws.send_text(txt)

        async def ws_to_daemon() -> None:
            nonlocal remote_active
            while True:
                msg = await ws.receive()
                mtype = msg.get('type')
                if mtype == 'websocket.disconnect':
                    break
                if msg.get('bytes') is not None:
                    raw = msg['bytes']
                    if raw:
                        payload = json.dumps({'cmd': 'remote_audio', 'pcm16': base64.b64encode(raw).decode('ascii')}) + '\n'
                        writer.write(payload.encode('utf-8'))
                        await writer.drain()
                elif msg.get('text') is not None:
                    txt = msg['text']
                    with contextlib.suppress(ValueError):
                        parsed = json.loads(txt)
                        if isinstance(parsed, dict):
                            if parsed.get('cmd') == 'remote_start':
                                remote_active = True
                            elif parsed.get('cmd') == 'remote_stop':
                                remote_active = False
                    writer.write(txt.encode('utf-8').rstrip(b'\n') + b'\n')
                    await writer.drain()

        tasks = [asyncio.create_task(daemon_to_ws()), asyncio.create_task(ws_to_daemon())]
        _done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        with contextlib.suppress(Exception):
            await asyncio.gather(*tasks, return_exceptions=True)
    except WebSocketDisconnect:
        pass
    finally:
        if writer is not None:
            if remote_active and not writer.is_closing():
                with contextlib.suppress(Exception):
                    writer.write((json.dumps({'cmd': 'remote_stop'}) + '\n').encode('utf-8'))
                    await writer.drain()
            writer.close()
        await supervisor.release()
        with contextlib.suppress(Exception):
            await ws.close()


@router.websocket('/events')
async def voice_events(ws: WebSocket):
    await _bridge_ws(ws, force_remote=False)


@router.websocket('/remote')
async def voice_remote(ws: WebSocket):
    await _bridge_ws(ws, force_remote=True)


@router.get('/status')
async def voice_status(_auth=Depends(_auth_user_or_device)):
    return {
        'running': await supervisor.running(),
        'clients': supervisor.clients,
        'mode': supervisor.mode,
        'memory': minerva_mem.get_status(),
    }


@router.get('/sessions')
async def voice_sessions(
    limit: int = Query(50, ge=1, le=100),
    only_voice: bool = Query(False),
    kind: str = Query('all'),
    _auth=Depends(_auth_user_or_device),
):
    sessions = await asyncio.to_thread(
        minerva_mem.list_voice_chats,
        limit=limit,
        only_voice=only_voice,
        kind=kind,
    )
    return {'sessions': sessions}


@router.get('/sessions/{chat_id}')
async def voice_session_detail(chat_id: str, _auth=Depends(_auth_user_or_device)):
    turns = await asyncio.to_thread(minerva_mem.load_chat_turns, chat_id, limit=80)
    return {'chat_id': chat_id, 'turns': turns}


@router.post('/sessions/new')
async def voice_session_new(_auth=Depends(_auth_user_or_device)):
    ok = await supervisor.send_cmd({'cmd': 'new_chat'})
    return {'ok': ok}


@router.get('/memory')
async def voice_memory_get(
    q: str = Query(''),
    scope: str = Query(''),
    _auth=Depends(_auth_user_or_device),
):
    if q.strip():
        data = await asyncio.to_thread(minerva_mem.recall, q.strip(), scope=scope, limit=20, use_embeddings=False)
        facts = data['facts']
        episodes = data['episodes']
    else:
        facts = await asyncio.to_thread(minerva_mem.list_facts, scope=scope, limit=40)
        episodes = await asyncio.to_thread(minerva_mem.list_episodes, limit=12)
    stats = await asyncio.to_thread(minerva_mem.get_status)
    return {'stats': stats, 'facts': facts, 'episodes': episodes}


@router.post('/memory')
async def voice_memory_add(payload: dict = Body(...), _auth=Depends(_auth_user_or_device)):
    content = str(payload.get('content') or '').strip()
    if not content:
        raise HTTPException(status_code=400, detail='content é obrigatório')
    res = await asyncio.to_thread(
        minerva_mem.remember,
        content,
        scope=str(payload.get('scope') or 'geral'),
        category=str(payload.get('category') or 'fato'),
        source='ui',
    )
    return {'ok': True, 'fact': res}


@router.delete('/memory/{fact_id}')
async def voice_memory_delete(fact_id: int, _auth=Depends(_auth_user_or_device)):
    removed = await asyncio.to_thread(minerva_mem.forget, fact_id=fact_id)
    return {'ok': removed > 0, 'removed': removed}


@router.post('/memory/reindex')
async def voice_memory_reindex(_auth=Depends(_auth_user_or_device)):
    stats = await asyncio.to_thread(minerva_mem.reindex_vault)
    return {'ok': True, **stats}


@router.get('/config')
async def voice_config_get(_auth=Depends(_auth_user_or_device)):
    env = _read_voice_env()
    return {
        'voice': env.get('MINERVA_LIVE_VOICE', 'Kore'),
        'barge_in': env.get('MINERVA_LIVE_BARGE_IN', '1') in ('1', 'true', 'yes', 'on'),
        'wake_isolated_only': env.get('MINERVA_WAKE_ISOLATED_ONLY', '1') in ('1', 'true', 'yes', 'on'),
        'wake_speaker_gate': env.get('MINERVA_WAKE_SPEAKER_GATE', '0') in ('1', 'true', 'yes', 'on'),
        'available_voices': ['Kore', 'Aoede', 'Puck', 'Charon', 'Fenrir'],
    }


@router.post('/config')
async def voice_config_set(payload: dict = Body(...), _auth=Depends(_auth_user_or_device)):
    cmd: dict[str, Any] = {'cmd': 'set_config'}
    for k in ('voice', 'barge_in', 'wake_isolated_only', 'wake_speaker_gate'):
        if k in payload:
            cmd[k] = payload[k]
    ok = await supervisor.send_cmd(cmd)
    return {'ok': ok}


@router.get('/remote/devices')
async def remote_devices_list(user=Depends(get_verified_user)):
    devices = [{'id': d['id'], 'name': d.get('name', 'Dispositivo'), 'created_at': d.get('created_at', 0)} for d in _load_devices()]
    return {'devices': devices}


@router.post('/remote/pair')
async def remote_devices_pair(request: Request, payload: dict = Body(default={}), user=Depends(get_verified_user)):
    name = str(payload.get('name') or 'Motorola Edge 60 Pro').strip()[:60]
    dev_id = secrets.token_hex(6)
    raw_token = f'mr_{secrets.token_urlsafe(32)}'
    devices = _load_devices()
    devices.append({
        'id': dev_id,
        'name': name,
        'token_hash': _hash_token(raw_token),
        'created_at': int(time.time()),
    })
    _save_devices(devices)
    base = str(request.base_url).rstrip('/')
    pair_path = f'/voice?mobile=1&remote_token={raw_token}'
    remote_app_path = f'/minerva-remote/?remote_token={raw_token}'
    return {
        'ok': True,
        'device': {'id': dev_id, 'name': name},
        'token': raw_token,
        'pair_path': pair_path,
        'pair_url': f'{base}{pair_path}',
        'remote_app_path': remote_app_path,
        'remote_app_url': f'{base}{remote_app_path}',
    }


@router.delete('/remote/devices/{device_id}')
async def remote_devices_delete(device_id: str, user=Depends(get_verified_user)):
    devices = _load_devices()
    kept = [d for d in devices if d.get('id') != device_id]
    if len(kept) == len(devices):
        raise HTTPException(status_code=404, detail='Dispositivo não encontrado')
    _save_devices(kept)
    return {'ok': True}
