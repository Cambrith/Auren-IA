"""Modo Voz da Minerva: supervisiona o pipeline sob demanda e repassa seus eventos.

O WebSocket da rota /voice controla o ciclo de vida: o primeiro cliente sobe o
pipeline (`minerva-voz-pipeline.service`, ou um processo filho se a unit não
estiver instalada) e, quando o último sai, o pipeline é parado após GRACE_S.
Assim, fora do Modo Voz não há microfone aberto, VAD, STT nem modelo em memória.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect

from open_webui.utils.auth import get_verified_user, get_verified_user_by_token

log = logging.getLogger(__name__)
router = APIRouter()

REPO_ROOT = Path(__file__).resolve().parents[3]
GRACE_S = 2.0
CONNECT_TIMEOUT_S = 25.0
UNIT = os.environ.get('MINERVA_VOICE_UNIT', 'minerva-voz-pipeline.service')
JARVIS_URL = os.environ.get('MINERVA_JARVIS_URL', 'http://127.0.0.1:8000').rstrip('/')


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


class Supervisor:
    def __init__(self) -> None:
        self.clients = 0
        self.lock = asyncio.Lock()
        self.stop_task: asyncio.Task | None = None
        self.proc: subprocess.Popen | None = None
        self.mode: str | None = None  # 'systemd' | 'subprocess'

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
            if self.clients == 0:
                await self.stop()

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
                return await asyncio.open_unix_connection(str(_socket_path()), limit=1 << 20)
            except OSError as exc:
                last_exc = exc
                await asyncio.sleep(0.15)
        raise RuntimeError(f'pipeline de voz não respondeu ({last_exc})')


supervisor = Supervisor()


async def _send_daemon(payload: dict) -> bool:
    try:
        _r, w = await asyncio.wait_for(asyncio.open_unix_connection(str(_socket_path())), 1.0)
    except (OSError, asyncio.TimeoutError):
        return False
    w.write((json.dumps(payload) + '\n').encode('utf-8'))
    await w.drain()
    w.close()
    return True


@router.websocket('/events')
async def voice_events(ws: WebSocket):
    """Primeira mensagem: {"type": "auth", "token": "<jwt>"}. Depois: comandos JSON."""
    await ws.accept()
    try:
        first = json.loads(await asyncio.wait_for(ws.receive_text(), 10))
        user = await get_verified_user_by_token(first.get('token', '')) if first.get('type') == 'auth' else None
    except (asyncio.TimeoutError, ValueError, WebSocketDisconnect):
        user = None
    if user is None:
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

        async def daemon_to_ws():
            while line := await reader.readline():
                await ws.send_text(line.decode('utf-8', 'replace'))

        async def ws_to_daemon():
            while True:
                text = await ws.receive_text()
                writer.write(text.encode('utf-8').rstrip(b'\n') + b'\n')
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
            writer.close()
        await supervisor.release()
        with contextlib.suppress(Exception):
            await ws.close()


@router.get('/status')
async def voice_status(user=Depends(get_verified_user)):
    return {'running': await supervisor.running(), 'clients': supervisor.clients, 'mode': supervisor.mode}


# -- Fila de aprovações (nativa do OpenJarvis) -------------------------------------
@router.get('/approvals')
async def list_approvals(user=Depends(get_verified_user)):
    try:
        async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
            resp = await client.get(f'{JARVIS_URL}/v1/approvals/pending')
        resp.raise_for_status()
        return resp.json()
    except httpx.HTTPError:
        raise HTTPException(status_code=503, detail='OpenJarvis indisponível.')


@router.post('/approvals/{action_id}/{decision}')
async def decide_approval(action_id: str, decision: str, user=Depends(get_verified_user)):
    """Só um clique humano no HUD chega aqui: o modelo nunca aprova a si mesmo."""
    if decision not in ('approve', 'deny'):
        raise HTTPException(status_code=400, detail='Decisão inválida.')
    try:
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            resp = await client.post(f'{JARVIS_URL}/v1/approvals/{action_id}/{decision}')
        resp.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(status_code=503, detail='OpenJarvis indisponível.')
    await _send_daemon({'cmd': 'snapshot'})
    return resp.json()
