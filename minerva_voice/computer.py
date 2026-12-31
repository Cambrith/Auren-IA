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
import time
import os
import signal
from pathlib import Path

_LOCAL = Path.home() / '.local/share/computer-use-linux-cambrith'
BIN = os.environ.get('COMPUTER_USE_LINUX_BIN') or str(_LOCAL / 'computer-use-linux')
INDICATOR = os.environ.get('COMPUTER_USE_LINUX_INDICATOR_BIN') or str(_LOCAL / 'computer-use-linux-indicator')
# o binário real (sem o lançador, que abre um escopo do systemd): só para esconder o indicador rápido
REAL_BIN = str(_LOCAL / 'computer-use-linux.bin') if os.access(_LOCAL / 'computer-use-linux.bin', os.X_OK) else BIN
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


def _real(w: dict) -> bool:
    """Janela de verdade do Mestre (não vazia e não o cartão/orbe da Minerva)."""
    if not w or not w.get('window_id'):
        return False
    name = f'{w.get("title", "")} {w.get("app_id", "")} {w.get("wm_class", "")}'.lower()
    return not (w.get('title') == 'Minerva' or 'minerva_hud' in name)


def _fold(text: str) -> str:
    """minúsculas e sem acento, para comparar como o OCR compara"""
    import unicodedata
    return ''.join(c for c in unicodedata.normalize('NFD', text.lower()) if unicodedata.category(c) != 'Mn')


def _outcome(res: str, ok: str) -> str:
    """Resposta curta: o que ela fez, ou o erro do servidor."""
    if res.startswith('Erro'):
        return res[:400]
    data = _json((res, []))
    if data.get('ok') is False or data.get('error'):
        return f'Não funcionou: {data.get("error") or data.get("message") or res[:300]}'
    return ok


def _head(text: str) -> str:
    """As primeiras palavras do texto (o que dá para achar na tela por OCR)."""
    words = text.split()
    return ' '.join(words[:4])[:40]


OWNER_NOTES = Path.home() / '.config/computer-use-linux/notes.md'
_MUTATING_TOOLS = frozenset({
    'click', 'mouse_move', 'drag', 'scroll', 'type_text', 'press_key',
    'key_down', 'key_up', 'gesture', 'perform_action', 'set_value',
    'activate_window', 'move_window', 'resize_window', 'run_batch',
})


def owner_notes() -> str:
    """Lê as regras do dono em ~/.config/computer-use-linux/notes.md (se existir)."""
    try:
        if OWNER_NOTES.is_file():
            return OWNER_NOTES.read_text(encoding='utf-8').strip()[:2500]
    except OSError:
        pass
    return ''


def available() -> bool:
    return os.access(BIN, os.X_OK)


class ComputerUse:
    def __init__(self) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()  # só para abrir o servidor uma vez
        self._wlock = asyncio.Lock()  # uma mensagem por vez no stdin
        self._act_lock = asyncio.Lock()  # uma ação mutável por vez (desktop é stateful)
        self._pending: dict[int, asyncio.Future] = {}  # pedidos em andamento (o servidor atende em paralelo)
        self._reader: asyncio.Task | None = None
        self._id = 0
        self._snapshot: str | None = None  # árvore da última olhada (os números dos elementos vêm dela)
        self._names: dict[int, str] = {}  # número → nome do elemento, para dizer onde clicou
        self._roles: dict[int, tuple[str, str]] = {}  # número → (papel, nome), para reachá-lo noutra leitura
        self._last_click: tuple = (None, 0.0)
        self._point: tuple[int, int] | None = None  # onde foi o último clique (para conferir ali perto)  # (o quê, quando): evita o mesmo clique repetido sem querer
        self._target: dict = {}
        self._shown = False  # o contorno e o cursor da Minerva podem estar na tela
        self._last_window: dict = {}  # última janela real em uso pelo Mestre (não o cartão da Minerva)  # janela em foco na última olhada (o OCR e os cliques por texto leem só ela)

    async def _start(self) -> None:
        env = {
            **os.environ,
            'COMPUTER_USE_LINUX_AGENT_NAME': 'Minerva',
            'COMPUTER_USE_LINUX_PERSIST_REMOTE_DESKTOP': '1',
            # o OCR abre vários tesseract de uma vez; com várias threads cada, a máquina inteira
            # engasgava (carga 35 em 8 núcleos) e a voz da Minerva picotava junto
            'OMP_THREAD_LIMIT': '1',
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
            start_new_session=True,  # grupo próprio: fechar o servidor fecha os OCRs dele junto
        )
        with contextlib.suppress(OSError):
            # prioridade baixa (vale para os tesseract que ele abrir): a voz vem antes da olhada
            os.setpriority(os.PRIO_PROCESS, self.proc.pid, 10)
        self._reader = asyncio.create_task(self._read_loop(self.proc))
        await self._rpc('initialize', {
            'protocolVersion': '2025-06-18',
            'capabilities': {},
            'clientInfo': {'name': 'minerva-voz', 'version': '1'},
        })
        await self._send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})

    async def _send(self, msg: dict) -> None:
        assert self.proc and self.proc.stdin
        async with self._wlock:
            self.proc.stdin.write((json.dumps(msg) + '\n').encode())
            await self.proc.stdin.drain()

    async def _read_loop(self, proc: asyncio.subprocess.Process) -> None:
        """Entrega cada resposta a quem a pediu (as respostas podem chegar fora de ordem)."""
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                with contextlib.suppress(ValueError):
                    msg = json.loads(line)
                    fut = self._pending.pop(msg.get('id'), None) if isinstance(msg, dict) else None
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionError('o servidor do computer use fechou'))
            self._pending.clear()

    async def _rpc(self, method: str, params: dict, timeout: float = 60) -> dict:
        self._id += 1
        rid = self._id
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            await self._send({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params})
            msg = await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)
        if 'error' in msg:
            raise RuntimeError(msg['error'].get('message') or str(msg['error']))
        return msg.get('result') or {}

    async def call(
        self, tool: str, args: dict, limit: int | None = MAX_TEXT, *, allow_background: bool = False
    ) -> tuple[str, list[bytes]]:
        """(texto do resultado, imagens JPEG). Erros viram texto, para o Gemini tentar de outro jeito."""
        args = dict(args or {})
        # Regra do dono ("Um cursor só"): não usar delivery="background" sem pedido explícito.
        if not allow_background and args.get('delivery') == 'background':
            args.pop('delivery', None)
        # Schema real do servidor run_batch usa "steps", não "actions".
        if tool == 'run_batch' and 'actions' in args and 'steps' not in args:
            args['steps'] = args.pop('actions')
        if tool == 'screenshot' or args.get('screenshot_after'):  # JPEG leve e legível para o Gemini
            args = {'format': 'jpeg', 'quality': 75, 'max_width': 1280, **args}
        self._shown = True
        try:
            async with self._lock:
                if self.proc is None or self.proc.returncode is not None:
                    await self._start()
            if tool in _MUTATING_TOOLS:
                async with self._act_lock:
                    result = await self._rpc('tools/call', {'name': tool, 'arguments': args}, timeout=120)
            else:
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
    async def look(
        self, window: str = '', *, full_screen: bool = False, all_windows: bool = False, icons: bool = False
    ) -> tuple[str, list[bytes]]:
        """Foca a janela pedida (se houver), captura a janela sem piscar (ou tela inteira/todas)
        e lista elementos + OCR + ícones sem texto com posições reais."""
        if all_windows:
            raw_txt, images = await self.call(
                'screenshot_windows', {'format': 'jpeg', 'quality': 75, 'max_width': 1400}, limit=None
            )
            return f'Visão de todas as janelas abertas:\n{raw_txt}', images[-1:]
        if window:
            msg = await self.focus(window)
            if msg.startswith('Não'):
                return msg, []
            await self.call('watch_screen', {'mode': 'settle', 'timeout_ms': 1200, 'settle_ms': 200}, limit=None)
        w = _json(await self.call('focused_window', {}, limit=None)).get('focused_window') or {}
        open_windows = _json(await self.call('list_windows', {}, limit=None)).get('windows') or []
        note = ''
        if _real(w):
            self._last_window = w
        else:
            # o foco está no próprio cartão da Minerva (o compositor responde "nenhuma janela"):
            # vale a última janela que o Mestre usava, se ela ainda estiver aberta
            ids = {x.get('window_id') for x in open_windows}
            if self._last_window.get('window_id') in ids and not window:
                w = self._last_window
                note = ' (o cartão da Minerva estava com o foco; esta é a janela que o Mestre usava por último)'
            else:
                w = {}
        target = {'window_id': w['window_id']} if w.get('window_id') else (
            {'wm_class': w['wm_class']} if w.get('wm_class') else {})
        self._target = target
        # Captura por janela (window-targeted) no KDE Wayland evita esconder/piscar o indicador.
        if target.get('window_id') and not full_screen:
            cap_txt, images = await self.call(
                'screenshot',
                {'window_id': target['window_id'], 'raise_window': False, 'max_width': 1600, 'grid': True},
                limit=None,
            )
            if not images or cap_txt.startswith('Erro'):
                _, images = await self.call('screenshot', {'max_width': 1600, 'grid': True}, limit=None)
        else:
            _, images = await self.call('screenshot', {'max_width': 1600, 'grid': True}, limit=None)
        if not target:
            rows = '\n'.join(f'- "{x.get("title", "")}" ({x.get("app_id", "")})' for x in open_windows) or '(nenhuma)'
            return ('Não sei qual janela o Mestre está usando agora (o foco está no cartão da Minerva). '
                    'Não suponha: descreva só o que a imagem mostra, ou olhe uma janela específica com '
                    f'ver_tela(janela=…). Janelas abertas:\n{rows}'), images[-1:]
        # elementos e texto (OCR) ao mesmo tempo: a olhada leva o tempo da mais lenta, não a soma.
        # Sem limite de nós além do padrão: com 400, campos do fim da página (como o prompt do
        # AI Studio) ficavam de fora e ela não os achava
        ocr_args = {**target, 'max_results': 150}
        if icons:
            ocr_args['icons'] = True
        tree_raw, ocr_raw = await asyncio.gather(
            self.call('get_app_state', {
                **target, 'interactive_only': True, 'tree_detail': 'minimal',
                'max_tree_bytes': 32000, 'include_screenshot': False,
            }, limit=None),
            self.call('find_text', ocr_args, limit=None),
        )
        tree = _json(tree_raw)
        self._snapshot = tree.get('snapshot_id')
        self._names = {}
        self._roles = {}
        lines = []
        for node in tree.get('accessibility_tree') or []:
            line = self._describe(node)
            if line:
                lines.append(line)
        head = (f'Olhada feita agora ({time.strftime("%H:%M:%S")}); vale só para este momento. '
                f'Janela em foco: "{w.get("title", "?")}" ({w.get("app_id", "?")}){note}.')
        body = '\n'.join(lines) or '(esta janela não expõe elementos: clique pelo texto ou por x,y da grade)'
        if len(body) > 8000:
            body = body[:8000] + '\n… (lista cortada; role a tela ou foque outra parte)'
        # texto visível lido por OCR, linha a linha, com a posição real: serve para ler a tela com
        # fidelidade e para escolher o texto exato a passar em clicar(texto=…)
        ocr = _json(ocr_raw)
        seen = [f'({ln["center_x"]},{ln["center_y"]}) {ln["text"].strip()[:300]}'
                for ln in ocr.get('lines') or [] if len(ln.get('text', '').strip()) > 1]
        text = '\n'.join(seen)[:5000]
        icons_list = ocr.get('icons') or []
        icons_txt = ''
        if icons and icons_list:
            icons_txt = '\nÍcones sem rótulo (centro x,y):\n' + '\n'.join(
                f'- ({ic.get("center_x")},{ic.get("center_y")}) {ic.get("width")}x{ic.get("height")}'
                for ic in icons_list[:30]
            )
        return (head + '\nElementos (use o número em clicar e digitar):\n' + body
                + '\nTexto na janela (OCR, centro x,y em pixels da tela):\n' + (text or '(nenhum)')
                + icons_txt), images[-1:]

    async def note_focus(self) -> None:
        """Anota a janela que o Mestre está usando (na hora em que a chama, antes do cartão abrir)."""
        w = _json(await self.call('focused_window', {}, limit=None)).get('focused_window') or {}
        if _real(w):
            self._last_window = w

    async def zoom(self, x: int, y: int, width: int = 400, height: int = 250) -> tuple[str, list[bytes]]:
        """Imagem ampliada de um trecho da tela, com grade fina em pixels reais, para mirar com exatidão."""
        region = {'x': max(0, int(x)), 'y': max(0, int(y)), 'width': max(40, int(width)), 'height': max(30, int(height))}
        _, images = await self.call('screenshot', {'region': region, 'grid': True}, limit=None)
        return (f'Trecho {region["width"]}x{region["height"]} a partir de ({region["x"]},{region["y"]}), ampliado. '
                'Os rótulos da grade são pixels reais da tela: use-os em clicar x,y.'), images[-1:]

    async def _locate(self, text: str, occurrence: int | None) -> tuple[tuple[int, int] | None, str]:
        """Centro exato do texto na janela em foco. Busca a palavra/frase exata (a busca solta devolve
        o trecho inteiro em volta, e o centro dele cai na palavra vizinha); sem achar, calcula a posição
        do texto dentro do trecho encontrado."""
        target = self._target
        found = _json(await self.call('find_text', {**target, 'query': text, 'exact': True}, limit=None))
        hits = [(m['center_x'], m['center_y'], m.get('text', text)) for m in found.get('matches') or []]
        if not hits:
            loose = _json(await self.call('find_text', {**target, 'query': text, 'ocr_quality': 'best'}, limit=None))
            for m in loose.get('matches') or []:
                span, i = _fold(m.get('text', '')), _fold(text)
                k = span.find(i)
                if k < 0 or not span:
                    hits.append((m['center_x'], m['center_y'], m.get('text', '')))
                    continue
                cx = m['x'] + m['width'] * (k + len(i) / 2) / len(span)  # proporcional aos caracteres
                hits.append((round(cx), m['center_y'], m.get('text', '')))
        if not hits:
            return None, f'Não achei o texto "{text}" na janela. Confira a grafia no texto do ver_tela ou use x,y.'
        if len(hits) > 1 and occurrence is None:
            # lê da esquerda para a direita, de cima para baixo
            hits.sort(key=lambda h: (h[1] // 12, h[0]))
            opts = '; '.join(f'{n}) ({x},{y}) "{t[:40]}"' for n, (x, y, t) in enumerate(hits[:8], 1))
            return None, f'"{text}" aparece {len(hits)} vezes: {opts}. Repita com ocorrencia=N.'
        if occurrence is not None:
            hits.sort(key=lambda h: (h[1] // 12, h[0]))
            if not 1 <= occurrence <= len(hits):
                return None, f'Só há {len(hits)} ocorrências de "{text}".'
            x, y, _ = hits[occurrence - 1]
        else:
            x, y, _ = hits[0]
        return (x, y), ''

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
        self._roles[idx] = (role, name)
        kind = _ROLES.get(role, role)
        states = [_STATES[x] for x in node.get('states') or [] if x in _STATES]
        value = node.get('value')
        extra = f' = {value}' if value not in (None, '') else (f' "{text[:40]}"' if text and text != name else '')
        return f'[{idx}] {kind} "{label[:90]}"{extra}' + (f' ({", ".join(states)})' if states else '')

    async def click(self, element: int | None = None, text: str = '', x: float | None = None,
                    y: float | None = None, button: str = 'left', double: bool = False,
                    occurrence: int | None = None, modifiers: str = '', hover: bool = False) -> str:
        key = (element, text, x, y, button, double, occurrence, modifiers, hover)
        now = time.monotonic()
        if not hover and self._last_click[0] == key and now - self._last_click[1] < 3:
            return 'Esse clique acabou de ser feito; não repeti. Para clique duplo, use duplo.'
        self._last_click = (key, now)
        tool_name = 'mouse_move' if hover else 'click'
        args: dict = {}
        if not hover and button and button != 'left':
            args['button'] = button
        if not hover and double:
            args['click_count'] = 2
        if modifiers:
            args['modifiers'] = modifiers
        verb = 'Passei o cursor sobre' if hover else 'Cliquei em'
        if element is not None:
            if not self._snapshot:
                return 'Olhe a tela (ver_tela) antes de clicar por número.'
            ref = {'element_index': int(element), 'snapshot_id': self._snapshot}
            res, _ = await self.call(tool_name, {**args, **ref})
            where = self._names.get(int(element), f'elemento {element}')
            if res.startswith('Erro'):
                # o plugin não sabe em que janela o elemento está (ex.: dois apps do mesmo processo,
                # como PWAs do Firefox): clica de verdade no centro do elemento, pela posição dele
                point = await self._element_point(int(element))
                if point:
                    self._point = point
                    res, _ = await self.call(tool_name, {**args, 'x': point[0], 'y': point[1]})
                    return _outcome(res, f'{verb} "{where}" (no ponto {point[0]},{point[1]}).')
                if args or hover:
                    return _outcome(res, '')
                # último recurso: acionar pela acessibilidade, o que não põe o cursor no lugar
                res, _ = await self.call('perform_action', ref)
                return _outcome(res, f'Acionei "{where}" pela acessibilidade (sem clique de verdade; '
                                     'confira com ver_tela se funcionou).')
        elif text:
            point, why = await self._locate(text, occurrence)
            if not point:
                return why
            self._point = point
            res, _ = await self.call(tool_name, {**args, 'x': point[0], 'y': point[1]})
            return _outcome(res, f'{verb} "{text}" (no ponto {point[0]},{point[1]}).')
        elif x is not None and y is not None:
            self._point = (round(x), round(y))
            res, _ = await self.call(tool_name, {**args, 'x': round(x), 'y': round(y)})
            where = f'{round(x)},{round(y)}'
        else:
            return 'Diga onde clicar: elemento (número), texto ou x,y.'
        return _outcome(res, f'{verb} "{where}".')

    async def type(self, text: str, element: int | None = None, submit: str = '', replace: bool = False) -> str:
        """Digita e CONFERE se o texto apareceu na tela; só então envia. Se a digitação não chegou ao
        campo, tenta colar (para textos longos/multilinha) ou preenche pela acessibilidade."""
        steps = []
        clicked = False
        self._point = None
        if element is not None:
            msg = await self.click(element)
            clicked = msg.startswith('Cliquei')
            if clicked:
                steps.append(msg)
        shown = False
        if element is None or clicked:
            if replace:
                await self.call('press_key', {'key': 'ctrl+a'})
            if len(text) > 100 or '\n' in text:
                await self.call('clipboard', {'action': 'set', 'text': text})
                res, _ = await self.call('press_key', {'key': 'ctrl+v'})
                out = _outcome(res, '')
                if not out:
                    shown = await self._shows(text)
            if not shown:
                res, _ = await self.call('type_text', {'text': text})
                out = _outcome(res, '')
                if out:
                    return out
                shown = await self._shows(text)
        if not shown and element is not None:
            filled = await self._fill(int(element), text)
            if not filled:
                return (' '.join(steps) + ' Não consegui pôr o texto no campo: ele não apareceu na tela. '
                        'Olhe de novo (ver_tela) e tente outro caminho; não diga que digitou.').strip()
            steps.append(f'Preenchi o campo com "{text[:60]}" (conferido).')
            if submit:  # o cursor ainda não está no campo: clica no texto que acabou de entrar
                point, _ = await self._locate(_head(text), None)
                if not point:
                    return ' '.join(steps) + ' Não consegui pôr o cursor no campo para enviar: clique no botão de enviar.'
                await self.call('click', {'x': point[0], 'y': point[1]})
                await self.call('press_key', {'key': 'End'})
        elif not shown:
            return ('Digitei, mas o texto não apareceu na tela (o cursor não devia estar num campo). '
                    'Clique no campo certo e tente de novo; não diga que digitou.')
        else:
            steps.append(f'Digitei "{text[:60]}" (conferido na tela).')
        if submit:
            steps.append(await self.key(submit))
            steps.append('Confira com ver_tela se foi enviado antes de dizer que foi.')
        return ' '.join(steps)

    async def _shows(self, text: str) -> bool:
        """O começo do texto aparece agora? Espera vendo (timeout_ms) em vez de pausa fixa."""
        where = ({'region': {'x': 0, 'y': max(0, self._point[1] - 200), 'width': 4000, 'height': 400}}
                 if self._point else self._target)
        found = _json(await self.call('find_text', {**where, 'query': _head(text), 'timeout_ms': 1400}, limit=None))
        return bool(found.get('matches'))  # não achou: quem chamou preenche pela acessibilidade

    async def _fill(self, element: int, text: str) -> bool:
        """Escreve no campo direto pela acessibilidade (só aceita se verified=True)."""
        ref = {'element_index': element, 'snapshot_id': self._snapshot}
        res, _ = await self.call('set_value', {**ref, 'value': text})
        if _outcome(res, ''):
            return False
        data = _json((res, []))
        return data.get('verified') is True

    async def _element_point(self, element: int) -> tuple[int, int] | None:
        """Centro do elemento em pixels da tela, lido da própria olhada (get_tree_page não lê a tela
        de novo, então os números continuam valendo). A acessibilidade dá a posição dentro da janela."""
        if not self._snapshot:
            return None

        async def page(**kw) -> list[dict]:
            data = _json(await self.call('get_tree_page', {
                'snapshot_id': self._snapshot, 'tree_detail': 'compact', 'interactive_only': False, **kw,
            }, limit=None))
            return data.get('nodes') or []

        node = next((n for n in await page(within=element) if n.get('index') == element), None)
        b = (node or {}).get('bounds') or {}
        if not b.get('width') or not b.get('height'):
            return None
        frame = next((n for n in await page(role='frame') if n.get('bounds')), {})
        fb = frame.get('bounds') or {}
        wins = _json(await self.call('list_windows', {}, limit=None)).get('windows') or []
        wid = self._target.get('window_id')
        wb = next((w.get('bounds') or {} for w in wins if wid and w.get('window_id') == wid), {})
        ox, oy = wb.get('x', 0) - fb.get('x', 0), wb.get('y', 0) - fb.get('y', 0)
        return round(ox + b['x'] + b['width'] / 2), round(oy + b['y'] + b['height'] / 2)

    async def key(self, key: str) -> str:
        res, _ = await self.call('press_key', {'key': key})
        return _outcome(res, f'Apertei {key}.')

    async def scroll(self, direction: str, pages: float = 1, modifiers: str = '') -> str:
        args: dict = {'direction': direction, 'pages': pages}
        if modifiers:
            args['modifiers'] = modifiers
        res, _ = await self.call('scroll', args)
        return _outcome(res, f'Rolei para {direction}.')

    async def drag(
        self, from_x: float, from_y: float, to_x: float, to_y: float,
        *, button: str = 'left', modifiers: str = '',
    ) -> str:
        args: dict = {
            'from_x': round(from_x), 'from_y': round(from_y),
            'to_x': round(to_x), 'to_y': round(to_y),
        }
        if button and button != 'left':
            args['button'] = button
        if modifiers:
            args['modifiers'] = modifiers
        res, _ = await self.call('drag', args)
        return _outcome(res, f'Arrastei de ({round(from_x)},{round(from_y)}) para ({round(to_x)},{round(to_y)}).')

    async def watch(self, mode: str = 'settle', timeout_ms: int = 4000, window: str = '') -> str:
        args: dict = {'mode': mode, 'timeout_ms': int(timeout_ms)}
        if window:
            args['title'] = window
        elif self._target.get('window_id'):
            args['window_id'] = self._target['window_id']
        res, _ = await self.call('watch_screen', args)
        return _outcome(res, f'Observação ({mode}) concluída: {res[:240]}')

    async def batch(self, steps: list[dict], delay_ms: int = 80) -> str:
        res, _ = await self.call('run_batch', {
            'steps': steps, 'auto_snapshot_id': True, 'delay_ms': int(delay_ms), 'stop_on_error': True,
        })
        return _outcome(res, f'Lote concluído ({len(steps)} passos).')

    async def clipboard(self, action: str = 'get', text: str = '') -> str:
        args: dict = {'action': action}
        if action == 'set':
            args['text'] = text
        res, _ = await self.call('clipboard', args)
        return res if action == 'get' else _outcome(res, 'Área de transferência atualizada.')

    async def listen_audio(self, duration_ms: int = 5000, language: str = 'pt', source: str = 'system') -> str:
        res, _ = await self.call('listen', {
            'duration_ms': int(duration_ms), 'language': language, 'source': source, 'transcribe': True,
        })
        return res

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

    async def release(self) -> None:
        """Terminou de mexer no computador: tira o contorno e o cursor da Minerva da tela na hora,
        sem esperar os 30 s de folga do indicador. Se ela agir de novo, eles voltam sozinhos."""
        if not self._shown:
            return
        self._shown = False
        with contextlib.suppress(Exception):
            proc = await asyncio.create_subprocess_exec(
                REAL_BIN, 'indicator-sync', 'hide', 'Minerva',
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), 3)

    async def close(self) -> None:
        proc, self.proc = self.proc, None
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.cancel()
        if proc and proc.returncode is None:
            with contextlib.suppress(Exception):
                os.killpg(proc.pid, signal.SIGKILL)  # o servidor e os tesseract que ele deixou rodando
            with contextlib.suppress(Exception):
                proc.kill()
                await proc.wait()

