"""A Minerva usando o computador: cliente MCP (stdio) do computer-use-linux.

É o mesmo servidor que os outros agentes usam (Claude, Codex…): ver a tela, ler textos por OCR,
clicar, digitar, apertar teclas, mexer em janelas. Roda com o nome "Minerva", então o indicador
e o cursor mostram a cor dela. O processo do servidor é aberto na primeira chamada e reaproveitado.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
from pathlib import Path

_LOCAL = Path.home() / '.local/share/computer-use-linux-cambrith'
BIN = os.environ.get('COMPUTER_USE_LINUX_BIN') or str(_LOCAL / 'computer-use-linux')
INDICATOR = os.environ.get('COMPUTER_USE_LINUX_INDICATOR_BIN') or str(_LOCAL / 'computer-use-linux-indicator')
MAX_TEXT = 6000  # resposta de ferramenta que volta ao Gemini (o resto é cortado)


def available() -> bool:
    return os.access(BIN, os.X_OK)


class ComputerUse:
    def __init__(self) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._id = 0

    async def _start(self) -> None:
        env = {
            **os.environ,
            'COMPUTER_USE_LINUX_AGENT_NAME': 'Minerva',
            'COMPUTER_USE_LINUX_PERSIST_REMOTE_DESKTOP': '1',
        }
        if os.access(INDICATOR, os.X_OK):
            env['COMPUTER_USE_LINUX_INDICATOR_BIN'] = INDICATOR
        self.proc = await asyncio.create_subprocess_exec(
            BIN, 'mcp',
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            limit=64 << 20,  # capturas de tela vêm inteiras numa linha
        )
        await self._rpc('initialize', {
            'protocolVersion': '2025-06-18',
            'capabilities': {},
            'clientInfo': {'name': 'minerva-voz', 'version': '1'},
        })
        await self._send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})

    async def _send(self, msg: dict) -> None:
        assert self.proc and self.proc.stdin
        self.proc.stdin.write((json.dumps(msg) + '\n').encode())
        await self.proc.stdin.drain()

    async def _rpc(self, method: str, params: dict, timeout: float = 60) -> dict:
        self._id += 1
        rid = self._id
        await self._send({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params})
        assert self.proc and self.proc.stdout
        while True:
            line = await asyncio.wait_for(self.proc.stdout.readline(), timeout)
            if not line:
                raise ConnectionError('o servidor do computer use fechou')
            msg = json.loads(line)
            if msg.get('id') == rid:
                if 'error' in msg:
                    raise RuntimeError(msg['error'].get('message') or str(msg['error']))
                return msg.get('result') or {}

    async def call(self, tool: str, args: dict) -> tuple[str, list[bytes]]:
        """(texto do resultado, imagens JPEG). Erros viram texto, para o Gemini tentar de outro jeito."""
        if tool == 'screenshot' or args.get('screenshot_after'):  # JPEG leve e legível para o Gemini
            args = {'format': 'jpeg', 'quality': 70, 'max_width': 1280, **args}
        async with self._lock:
            try:
                if self.proc is None or self.proc.returncode is not None:
                    await self._start()
                result = await self._rpc('tools/call', {'name': tool, 'arguments': args}, timeout=120)
            except Exception as exc:
                await self.close()
                return f'Erro em {tool}: {exc}', []
        texts, images = [], []
        for item in result.get('content') or []:
            if item.get('type') == 'text':
                texts.append(item.get('text', ''))
            elif item.get('type') == 'image' and item.get('data'):
                images.append(base64.b64decode(item['data']))
        text = '\n'.join(texts).strip() or 'ok'
        if result.get('isError'):
            text = 'Erro: ' + text
        return text[:MAX_TEXT], images

    async def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc and proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.kill()
                await proc.wait()

