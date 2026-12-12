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


_ROLES = {
    'entry': 'campo de texto', 'text': 'campo de texto', 'password text': 'campo de senha',
    'button': 'botão', 'push button': 'botão', 'toggle button': 'interruptor', 'link': 'link',
    'check box': 'caixa de seleção', 'radio button': 'opção', 'combo box': 'lista de opções',
    'menu': 'menu', 'menu item': 'item de menu', 'list item': 'item da lista', 'heading': 'título',
    'spin button': 'campo numérico', 'page tab': 'aba', 'slider': 'controle deslizante',
    'tool bar': 'barra de ferramentas', 'list': 'lista', 'tree item': 'item', 'table cell': 'célula',
    'dialog': 'janela de diálogo', 'statusbar': 'barra de status', 'notification': 'aviso',
}
_STATES = {
    'focused': 'com foco', 'checked': 'marcado', 'selected': 'selecionado', 'expanded': 'aberto',
    'editable': 'editável', 'disabled': 'desativado', 'pressed': 'pressionado',
}


def _json(result: tuple[str, list]) -> dict:
    try:
        data = json.loads(result[0])
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _outcome(res: str, ok: str) -> str:
    """Resposta curta: o que ela fez, ou o erro do servidor."""
    if res.startswith('Erro'):
        return res[:400]
    data = _json((res, []))
    if data.get('ok') is False or data.get('error'):
        return f'Não funcionou: {data.get("error") or data.get("message") or res[:300]}'
    return ok


def available() -> bool:
    return os.access(BIN, os.X_OK)


class ComputerUse:
    def __init__(self) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._id = 0
        self._snapshot: str | None = None  # árvore da última olhada (os números dos elementos vêm dela)
        self._names: dict[int, str] = {}  # número → nome do elemento, para dizer onde clicou
        self._scale = 1.0  # pixel da imagem enviada → pixel da tela

    async def _start(self) -> None:
        env = {
            **os.environ,
            'COMPUTER_USE_LINUX_AGENT_NAME': 'Minerva',
            'COMPUTER_USE_LINUX_PERSIST_REMOTE_DESKTOP': '1',
        }
        if os.access(INDICATOR, os.X_OK):
            env['COMPUTER_USE_LINUX_INDICATOR_BIN'] = INDICATOR
            env['COMPUTER_USE_LINUX_INDICATOR_HIDE_TEXT'] = '1'  # só o brilho; o que ela faz aparece no orbe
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

    async def call(self, tool: str, args: dict, limit: int | None = MAX_TEXT) -> tuple[str, list[bytes]]:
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
        return (text[:limit] if limit else text), images

    # -- ações de alto nível (as que a Minerva usa) --------------------------------------
    async def look(self, window: str = '') -> tuple[str, list[bytes]]:
        """Foca a janela pedida (se houver), captura a tela e lista os elementos da janela em foco
        (campos, botões, links…) com números para clicar e digitar sem chutar coordenadas."""
        if window:
            msg = await self.focus(window)
            if msg.startswith('Não'):
                return msg, []
            await asyncio.sleep(0.3)
        w = _json(await self.call('focused_window', {}, limit=None)).get('focused_window') or {}
        shot_txt, images = await self.call('screenshot', {'max_width': 1600}, limit=None)
        self._scale = float(_json((shot_txt, [])).get('scale') or 1.0)
        target = {'window_id': w['window_id']} if w.get('window_id') else (
            {'wm_class': w['wm_class']} if w.get('wm_class') else {})
        tree = _json(await self.call('get_app_state', {
            **target, 'interactive_only': True, 'tree_detail': 'minimal',
            'max_tree_bytes': 32000, 'include_screenshot': False,
        }, limit=None))
        self._snapshot = tree.get('snapshot_id')
        self._names = {}
        lines = []
        for node in tree.get('accessibility_tree') or []:
            line = self._describe(node)
            if line:
                lines.append(line)
        head = f'Janela em foco: "{w.get("title", "?")}" ({w.get("app_id", "?")}).'
        if not lines:
            head += ' Esta janela não expõe elementos: use a imagem e clicar com x,y.'
        body = '\n'.join(lines)
        if len(body) > 9000:
            body = body[:9000] + '\n… (lista cortada; role a tela ou foque outra parte)'
        return head + '\nElementos (use o número em clicar e digitar):\n' + body, images[-1:]

    def _describe(self, node: dict) -> str:
        role = node.get('role', '')
        name = (node.get('name') or '').strip()
        text = (node.get('text') or '').strip()
        idx = node.get('index')
        if idx is None or role in ('application', 'frame', 'internal frame', 'canvas'):
            return ''
        if not name and not text:
            return ''
        if role in ('section', 'paragraph', 'static', 'label', 'footer', 'landmark') and not name:
            return f'  texto: {text[:90]}' if len(text) > 2 else ''
        label = name or text
        self._names[idx] = label[:60]
        kind = _ROLES.get(role, role)
        states = [_STATES[x] for x in node.get('states') or [] if x in _STATES]
        value = node.get('value')
        extra = f' = {value}' if value not in (None, '') else (f' "{text[:40]}"' if text and text != name else '')
        return f'[{idx}] {kind} "{label[:90]}"{extra}' + (f' ({", ".join(states)})' if states else '')

    async def click(self, element: int | None = None, text: str = '', x: float | None = None,
                    y: float | None = None, button: str = 'left', double: bool = False) -> str:
        args: dict = {'button': button} if button and button != 'left' else {}
        if double:
            args['click_count'] = 2
        if element is not None:
            if not self._snapshot:
                return 'Olhe a tela (ver_tela) antes de clicar por número.'
            ref = {'element_index': int(element), 'snapshot_id': self._snapshot}
            res, _ = await self.call('click', {**args, **ref})
            if res.startswith('Erro') and not args:
                # alguns apps (Firefox no Wayland) não deixam converter a posição do elemento em
                # coordenada de tela: aciona o próprio elemento pela acessibilidade (pressionar/ativar)
                res, _ = await self.call('perform_action', ref)
            where = self._names.get(int(element), f'elemento {element}')
        elif text:
            res, _ = await self.call('find_text', {'query': text, 'click': True, **args})
            where = text
        elif x is not None and y is not None:
            res, _ = await self.call('click', {**args, 'x': round(x / self._scale), 'y': round(y / self._scale)})
            where = f'{int(x)},{int(y)} da imagem'
        else:
            return 'Diga onde clicar: elemento (número), texto ou x,y.'
        return _outcome(res, f'Cliquei em "{where}".')

    async def type(self, text: str, element: int | None = None, submit: str = '', replace: bool = False) -> str:
        steps = []
        if element is not None:
            msg = await self.click(element)
            if not msg.startswith('Cliquei'):
                return msg
            steps.append(msg)
        if replace:
            await self.call('press_key', {'key': 'ctrl+a'})
        res, _ = await self.call('type_text', {'text': text})
        out = _outcome(res, f'Digitei "{text[:60]}".')
        if not out.startswith('Digitei'):
            return out
        steps.append(out)
        if submit:
            steps.append(await self.key(submit))
        return ' '.join(steps)

    async def key(self, key: str) -> str:
        res, _ = await self.call('press_key', {'key': key})
        return _outcome(res, f'Apertei {key}.')

    async def scroll(self, direction: str, pages: float = 1) -> str:
        res, _ = await self.call('scroll', {'direction': direction, 'pages': pages})
        return _outcome(res, f'Rolei para {direction}.')

    async def focus(self, window: str) -> str:
        for field in ('title', 'app_id', 'wm_class'):
            res, _ = await self.call('activate_window', {field: window})
            if not res.startswith('Erro'):
                return f'Janela "{window}" em foco.'
        return f'Não achei a janela "{window}". Abra o app com open_app ou veja as janelas abertas.'

    async def windows(self) -> str:
        data = _json(await self.call('list_windows', {}, limit=None))
        rows = [f'- "{w.get("title", "")}" ({w.get("app_id", "")})' for w in data.get('windows') or []]
        return 'Janelas abertas:\n' + '\n'.join(rows) if rows else 'Nenhuma janela aberta.'

    async def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc and proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.kill()
                await proc.wait()

