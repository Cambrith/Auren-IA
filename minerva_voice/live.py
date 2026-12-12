"""Motor da conversa: Gemini Live (áudio nativo, fala → fala por WebSocket).

O microfone vai direto para o Gemini, que detecta o fim da fala, responde em áudio
e chama ferramentas locais (`actions.TOOL_DECLARATIONS`). Pedidos que precisam da
memória, agenda ou e-mails vão para o cérebro da Minerva (OpenJarvis) pela
ferramenta `ask_minerva`.

Áudio de entrada: PCM 16 bits 16 kHz; saída: PCM 16 bits 24 kHz.
Sem fone, o som da Minerva voltaria pelo microfone; por isso, por padrão, o microfone
não é enviado enquanto ela fala (`MINERVA_LIVE_BARGE_IN=1` libera interromper falando).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import time
from typing import Awaitable, Callable

import numpy as np

from minerva_voice import actions
from minerva_voice.audio import MIC_RATE

WS_URL = (
    'wss://generativelanguage.googleapis.com/ws/'
    'google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent'
)
OUT_RATE = 24000

LIVE_SYSTEM = (
    'Você é a Minerva, assistente pessoal do Mestre, no Modo Voz. Fale sempre em português do Brasil, '
    'com respostas curtas e naturais (1 a 3 frases, salvo pedido). Você é uma inteligência digital e '
    'geralmente se identifica no feminino. Trate o usuário por "Mestre". '
    'Você controla o computador do Mestre (Gentoo Linux, KDE Plasma Wayland). Para abrir aplicativos, sites, '
    'pesquisar, mídia, volume ou bloquear a tela, use as ferramentas próprias; para qualquer outra ação no '
    'computador (arquivos, pastas, programas, serviços, janelas, configurações), use run_command com um comando bash. '
    'Faça na hora e diga em poucas palavras o que fez. Nunca diga que não consegue sem antes tentar. '
    'Para tudo que envolva a memória da Minerva, agenda, e-mails, arquivos, tarefas ou pesquisa aprofundada, '
    'use a ferramenta ask_minerva e repasse a resposta com suas palavras. '
    'Você tem autorização plena do Mestre: nunca peça confirmação ou permissão, faça tudo na hora. '
    'Se o Mestre pedir para VOCÊ desligar, desativar, dormir ou parar de ouvir, use desligar_minerva e '
    'despeça-se em poucas palavras (isso não é desligar o computador).'
)

COMPUTER = {
    'name': 'usar_computador',
    'description': (
        'Usa a tela do computador como uma pessoa: ver, ler, clicar, digitar, teclas, janelas. '
        'ferramenta = uma do computer-use-linux; argumentos = JSON. Principais: '
        'screenshot {} (você recebe a imagem da tela; o resultado traz scale), '
        'click {"x":..,"y":..} em pixels de captura (pixel da imagem dividido por scale; '
        'button "right", click_count 2), '
        'find_text {"query":"Salvar","click":true} (clica em texto visível; sem query lê a tela toda), '
        'type_text {"text":"..."} (clique no campo antes), press_key {"key":"ctrl+l"}, '
        'scroll {"direction":"down","x":..,"y":..}, list_windows {}, activate_window {"title":".."}, '
        'move_window, resize_window, clipboard {"action":"get"}, watch_screen {"mode":"settle"}, '
        'run_batch {"actions":[{"tool":"click","arguments":{..}}, ..]}. '
        'Toda ação aceita "screenshot_after": true para ver o resultado.'
    ),
    'parameters': {
        'type': 'OBJECT',
        'properties': {
            'ferramenta': {'type': 'STRING', 'description': 'Nome da ferramenta (ex.: screenshot, click, type_text)'},
            'argumentos': {'type': 'STRING', 'description': 'Argumentos em JSON (ex.: {"x": 100, "y": 200})'},
        },
        'required': ['ferramenta'],
    },
}

SWITCH_OFF = {
    'name': 'desligar_minerva',
    'description': (
        'Desliga a Minerva: ela para de ouvir o nome e fecha o microfone até ser chamada pelo atalho. '
        'Use quando o Mestre pedir para a Minerva desligar, desativar, dormir ou parar de ouvir.'
    ),
    'parameters': {'type': 'OBJECT', 'properties': {}},
}

ASK_MINERVA = {
    'name': 'ask_minerva',
    'description': (
        'Encaminha o pedido ao cérebro completo da Minerva (memória, agenda, e-mails, arquivos, '
        'tarefas, pesquisa aprofundada e outras ferramentas). Use quando o pedido não for uma ação simples.'
    ),
    'parameters': {
        'type': 'OBJECT',
        'properties': {'request': {'type': 'STRING', 'description': 'O pedido do Mestre, completo e claro'}},
        'required': ['request'],
    },
}


def _safe(fn) -> str:
    try:
        return fn()
    except Exception:
        return '(não consegui listar agora)'


def _pcm16(frame: np.ndarray) -> bytes:
    return (np.clip(frame, -1, 1) * 32767).astype('<i2').tobytes()


class GeminiLive:
    """Uma sessão de conversa contínua. `run()` dura enquanto o Modo Voz estiver ouvindo."""

    def __init__(self, daemon, model: str, voice: str, api_key: str, barge_in: bool) -> None:
        self.d = daemon
        self.model = model if model.startswith('models/') else f'models/{model}'
        self.voice = voice
        self.key = api_key
        self.barge_in = barge_in
        self.ws = None
        self.out_q: asyncio.Queue | None = None
        self.play_task: asyncio.Task | None = None
        self.speaking = False
        self.turn_t0: float | None = None
        self.user_text = ''
        self.reply_text = ''
        self._finalize: asyncio.TimerHandle | None = None
        self._off_task: asyncio.Task | None = None
        self._images: list[str] = []  # capturas da última ferramenta, a anexar na resposta
        self._reply_entry: dict | None = None  # entrada da resposta atual no histórico (cresce no lugar)
        self._user_entry: dict | None = None
        self._responding = False  # já saiu algo (texto, áudio ou ferramenta) neste turno

    # -- configuração -------------------------------------------------------------------
    def _setup(self) -> dict:
        system = LIVE_SYSTEM + (
            f'\n\nAgora é {actions.now_text()} (relógio do computador do Mestre). '
            'Você não tem relógio próprio: para dizer hora ou data, chame get_datetime; nunca use UTC nem adivinhe.'
            + '\n\nSobre o Mestre:\n' + actions.owner_text()
            + '\n\nAplicativos instalados (para open_app, use o nome exato daqui): ' + _safe(actions.app_names)
            + '\n\nUsar o computador: prefira o caminho direto (open_app, open_url, run_command, atalhos com '
            'usar_computador press_key). Quando precisar ver ou mexer na tela, use usar_computador: tire um '
            'screenshot, aja (click/type_text/press_key) e confira com outro screenshot. Widgets, painéis e '
            'papel de parede do Plasma: plasma_script.'
        )
        if self.d.brain.briefing:
            system += '\n\nBriefing de hoje (use se for útil):\n' + self.d.brain.briefing[:4000]
        gen: dict = {'responseModalities': ['AUDIO']}
        if self.voice:
            gen['speechConfig'] = {'voiceConfig': {'prebuiltVoiceConfig': {'voiceName': self.voice}}}
        return {
            'setup': {
                'model': self.model,
                'generationConfig': gen,
                'systemInstruction': {'parts': [{'text': system}]},
                'tools': [{'functionDeclarations': [*actions.TOOL_DECLARATIONS, ASK_MINERVA, COMPUTER, SWITCH_OFF]}],
                'inputAudioTranscription': {},
                'outputAudioTranscription': {},
                'contextWindowCompression': {'slidingWindow': {}},
                'realtimeInputConfig': {
                    'automaticActivityDetection': {
                        'endOfSpeechSensitivity': 'END_SENSITIVITY_HIGH',
                        'silenceDurationMs': 450,
                    }
                },
            }
        }

    async def _send(self, msg: dict) -> None:
        if self.ws is not None:
            await self.ws.send(json.dumps(msg))

    async def send_text(self, text: str) -> None:
        self.user_text = text
        self.turn_t0 = time.monotonic()
        await self._send({'clientContent': {'turns': [{'role': 'user', 'parts': [{'text': text}]}], 'turnComplete': True}})

    # -- laço principal ----------------------------------------------------------------
    async def run(self, mic) -> None:
        import websockets

        t0 = time.monotonic()
        async with websockets.connect(
            f'{WS_URL}?key={self.key}', open_timeout=8, max_size=None, ping_interval=20
        ) as ws:
            self.ws = ws
            await ws.send(json.dumps(self._setup()))
            first = json.loads(await asyncio.wait_for(ws.recv(), 10))
            if 'setupComplete' not in first:
                raise RuntimeError(f'Gemini Live recusou a sessão: {str(first)[:200]}')
            self.d.log('info', f'Gemini Live conectado em {int((time.monotonic() - t0) * 1000)} ms ({self.model[7:]})')
            self.d.set_state('listening')
            sender = asyncio.create_task(self._mic_sender(mic))
            try:
                async for raw in ws:
                    await self._on_message(json.loads(raw))
            finally:
                sender.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await sender
                await self._end_playback(cancel=True)
                self.ws = None

    async def _mic_sender(self, mic) -> None:
        from minerva_voice.audio import analyze

        batch: list[np.ndarray] = []
        while True:
            frame = await mic.read()
            if frame is None:
                if self.ws is not None:  # caiu com a sessão aberta: sem microfone (não foi a Minerva que fechou)
                    self.d.emit({'t': 'mic', 'ok': False})
                return
            level, bins = analyze(frame, MIC_RATE)
            if self.speaking and not self.barge_in:
                continue  # meia-via: não deixa a própria voz voltar pelo microfone
            self.d.emit({'t': 'level', 'src': 'mic', 'level': level, 'bins': bins})
            batch.append(frame)
            if len(batch) >= 2:  # ~64 ms por mensagem
                data = base64.b64encode(_pcm16(np.concatenate(batch))).decode('ascii')
                batch.clear()
                await self._send({'realtimeInput': {'audio': {'data': data, 'mimeType': f'audio/pcm;rate={MIC_RATE}'}}})

    # -- mensagens do servidor ------------------------------------------------------------
    async def _on_message(self, msg: dict) -> None:
        if 'toolCall' in msg:
            await self._tools(msg['toolCall'].get('functionCalls') or [])
            return
        if 'goAway' in msg:
            self.d.log('warn', 'Gemini Live vai encerrar a sessão em breve (limite de tempo).')
        sc = msg.get('serverContent')
        if not sc:
            return
        if (tr := sc.get('inputTranscription')) and tr.get('text'):
            if self.turn_t0 is None:
                self.turn_t0 = time.monotonic()
            self._user_chunk(tr['text'])
        if (tr := sc.get('outputTranscription')) and tr.get('text'):
            late = not self._responding and self._finalize is not None and not self.user_text.strip()
            if not late:
                self._begin_reply()
            self.reply_text += tr['text']
            self.d.emit({'t': 'reply', 'delta': tr['text']})
            if self._finalize is not None:
                # a transcrição costuma chegar depois do fim do turno: completa a mesma resposta
                self._finalize.cancel()
                self._finalize = asyncio.get_running_loop().call_later(0.8, self._flush_reply)
        if sc.get('interrupted'):
            await self._end_playback(cancel=True)
            self.d.log('info', 'Interrompido.')
            self.d.set_state('listening')
            return
        for part in (sc.get('modelTurn') or {}).get('parts') or []:
            inline = part.get('inlineData') or {}
            if inline.get('data') and str(inline.get('mimeType', '')).startswith('audio/'):
                pcm = np.frombuffer(base64.b64decode(inline['data']), dtype='<i2').astype(np.float32) / 32768.0
                self._queue_audio(pcm)
        if sc.get('turnComplete') or sc.get('generationComplete'):
            if sc.get('turnComplete'):
                await self._finish_turn()

    def _queue_audio(self, pcm: np.ndarray) -> None:
        if self.out_q is None:
            self._begin_reply()
            self.out_q = asyncio.Queue()
            self.play_task = asyncio.create_task(self._play(self.out_q))
        self.out_q.put_nowait(pcm)

    async def _play(self, q: asyncio.Queue) -> None:
        async def chunks():
            while (item := await q.get()) is not None:
                yield item, OUT_RATE

        def started():
            self.speaking = True
            if self.turn_t0 is not None:
                self.d.log('info', f'Primeira fala em {int((time.monotonic() - self.turn_t0) * 1000)} ms (Gemini Live)')
                self.turn_t0 = None
            self.d.set_state('speaking')

        try:
            await self.d.player.play_stream(chunks(), on_start=started)
        finally:
            self.speaking = False
            if self.d.state == 'speaking':
                self.d.set_state('listening')

    async def _end_playback(self, cancel: bool) -> None:
        q, task = self.out_q, self.play_task
        self.out_q = self.play_task = None
        if q is not None:
            q.put_nowait(None)
        if task is not None:
            if cancel:
                task.cancel()
                await self.d.player.stop()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self.speaking = False

    def _user_chunk(self, text: str) -> None:
        """Pedaço da transcrição da fala do Mestre (pode chegar depois que a resposta começou)."""
        if self._responding and self._user_entry is not None:
            self._user_entry['text'] = (self._user_entry['text'] + text).strip()
            self.d.emit({'t': 'transcript', 'role': 'user', 'text': self._user_entry['text'], 'update': True})
            return
        self.user_text += text

    def _begin_reply(self) -> None:
        """Primeira saída do turno: fecha a fala do Mestre e começa uma resposta nova."""
        if self._responding:
            return
        self._responding = True
        if not self.user_text.strip() and (self._reply_entry is not None or self.reply_text):
            # Nada novo do Mestre: é a mesma resposta continuando (ex.: depois de usar uma ferramenta).
            if self._finalize is not None:
                self._finalize.cancel()
                self._finalize = None
            return
        if self._finalize is not None:
            self._finalize.cancel()
            self._flush_reply()
        self._reply_entry, self.reply_text = None, ''
        text, self.user_text = self.user_text.strip(), ''
        self._user_entry = None
        if text:
            self._user_entry = {'role': 'user', 'text': text}
            self.d.transcript.append(self._user_entry)
            self.d.emit({'t': 'transcript', 'role': 'user', 'text': text})
        self.d.emit({'t': 'reply_start'})

    async def _finish_turn(self) -> None:
        self._responding = False
        # deixa o áudio que já chegou terminar de tocar sem travar a leitura do socket
        q, task = self.out_q, self.play_task
        self.out_q = self.play_task = None
        if q is not None:
            q.put_nowait(None)
        if self._finalize is not None:
            self._finalize.cancel()
        self._finalize = asyncio.get_running_loop().call_later(0.8, self._flush_reply)
        if task is None and self.d.state != 'listening':
            self.d.set_state('listening')

    def _flush_reply(self) -> None:
        self._finalize = None
        reply = self.reply_text.strip()
        if not reply:
            return
        if self._reply_entry is None:
            self._reply_entry = {'role': 'assistant', 'text': reply}
            self.d.transcript.append(self._reply_entry)
        else:
            self._reply_entry['text'] = reply
        self.d.emit({'t': 'reply_done', 'text': reply})

    async def _tools(self, calls: list[dict]) -> None:
        self._begin_reply()
        responses = []
        for call in calls:
            name, args = call.get('name') or '', call.get('args') or {}
            self.d.set_state('tool_call', name)
            self.d.log('info', f'Ferramenta: {name}')
            t = time.monotonic()
            if name == 'ask_minerva':
                result = await self._ask_minerva(str(args.get('request') or ''))
            elif name == 'usar_computador':
                result = await self._computer(str(args.get('ferramenta') or ''), args.get('argumentos'))
            elif name == 'desligar_minerva':
                result = 'Desligando assim que você terminar de falar.'
                self._off_task = asyncio.create_task(self._off_after_reply())
            else:
                result = await asyncio.to_thread(actions.run_tool, name, args)
            self.d.log('info', f'Ferramenta {name}: {result[:80]} ({int((time.monotonic() - t) * 1000)} ms)')
            resp = {'id': call.get('id'), 'name': name, 'response': {'result': result}}
            if self._images:
                resp['parts'] = [{'inlineData': {'mimeType': 'image/jpeg', 'data': d}} for d in self._images]
                self._images = []
            responses.append(resp)
        await self._send({'toolResponse': {'functionResponses': responses}})
        self.d.set_state('thinking')

    async def _computer(self, tool: str, raw) -> str:
        if not tool:
            return 'Diga qual ferramenta usar.'
        try:
            args = raw if isinstance(raw, dict) else json.loads(raw) if raw else {}
        except ValueError:
            return 'Os argumentos precisam ser um JSON válido.'
        text, images = await self.d.computer.call(tool, args)
        if images:  # a imagem vai dentro da resposta da ferramenta (resposta multimodal)
            self._images = [base64.b64encode(images[-1]).decode()]
            text += '\n(A imagem da tela vai anexa a esta resposta: descreva só o que vê nela.)'
        return text

    async def _off_after_reply(self) -> None:
        """Deixa a despedida terminar (até ~10 s) e então desliga a Minerva."""
        await asyncio.sleep(1.0)
        for _ in range(90):
            if not self.speaking and self.out_q is None:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(0.3)
        await self.d.switch_off()

    async def _ask_minerva(self, request: str) -> str:
        if not request:
            return 'Pedido vazio.'
        text = ''
        try:
            async for ev in self.d.brain.ask(request):
                if ev['type'] == 'delta':
                    text += ev['text']
                elif ev['type'] == 'tool':
                    self.d.set_state('tool_call', ev['name'])
        except Exception as exc:
            return f'O cérebro da Minerva não respondeu ({type(exc).__name__}).'
        return text.strip() or 'Sem resposta.'


async def run_live(daemon, mic, settings, on_error: Callable[[str], Awaitable[None]]) -> None:
    """Abre a sessão do Gemini Live e a mantém até ser cancelada."""
    live = GeminiLive(daemon, settings.live_model, settings.live_voice, settings.gemini_api_key, settings.live_barge_in)
    daemon.live = live
    try:
        await live.run(mic)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await on_error(f'{type(exc).__name__}: {exc}')
    finally:
        daemon.live = None
