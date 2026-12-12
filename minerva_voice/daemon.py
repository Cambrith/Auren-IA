"""Máquina de estados do Modo Voz e servidor do socket Unix (linhas JSON).

Estados: starting → listening → thinking ⇄ tool_call → speaking → listening;
         idle = pausado (microfone fechado). O processo só existe com o Modo Voz aberto.

Eventos enviados aos clientes ({"t": ...}): state, level, transcript, reply, reply_done,
telemetry, log, view, error, snapshot.
Comandos recebidos ({"cmd": ...}): toggle, listen, pause, interrupt, text, view, snapshot.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import threading
import time
from collections import deque

import numpy as np

from minerva_voice import actions
from minerva_voice.audio import MIC_RATE, MicStream, Player, analyze
from minerva_voice.brain import Brain, SentenceSplitter, speakable
from minerva_voice.config import Settings
from minerva_voice.stt import Transcriber
from minerva_voice.telemetry import Telemetry
from minerva_voice.tts import Speaker
from minerva_voice.vad import Segmenter, SileroVAD
from minerva_voice.wake import WakeDetector, chime
from minerva_voice.wake import match as wake_match

STATES = ('starting', 'idle', 'listening', 'thinking', 'tool_call', 'speaking')
ENGINES = ('local', 'gemini')
VIEWS = ('orb', 'agents')
BUSY = ('thinking', 'tool_call', 'speaking')


class VoiceDaemon:
    def __init__(self, settings: Settings, *, vad: SileroVAD | None = None) -> None:
        self.s = settings
        self.state = 'starting'
        self.detail = ''
        self.view = 'orb'
        self.clients: set[asyncio.StreamWriter] = set()
        self.started_at = time.monotonic()
        self.last_client_at = time.monotonic()
        self.transcript: deque[dict] = deque(maxlen=40)
        self.logs: deque[dict] = deque(maxlen=120)
        self.mic = MicStream(settings.mic_source)
        self.player = Player(self._voice_level)
        self.vad = vad
        self.segmenter = Segmenter(
            threshold=settings.vad_threshold,
            silence_ms=settings.silence_ms,
            min_speech_ms=settings.min_speech_ms,
            max_utterance_s=settings.max_utterance_s,
        )
        self.stt = Transcriber(settings, self.log)
        self.tts = Speaker(settings, self.log)
        self.brain = Brain(settings)
        self.telemetry = Telemetry()
        self.jarvis_ok = False
        self.mic_task: asyncio.Task | None = None
        self.turn_task: asyncio.Task | None = None
        self.live_task: asyncio.Task | None = None
        self.live = None  # sessão GeminiLive ativa
        self._listen_gen = 0  # cada listen/pause invalida um listen() anterior ainda carregando
        self.wake_task: asyncio.Task | None = None  # escuta local da palavra de ativação
        self.detector: WakeDetector | None = None
        self.last_activity = time.monotonic()  # última fala/resposta (para voltar à espera)
        self._mic_fails = 0
        self.server: asyncio.base_events.Server | None = None
        self.stopping = asyncio.Event()

    # -- eventos ----------------------------------------------------------------
    def emit(self, event: dict) -> None:
        t = event.get('t')
        if t in ('transcript', 'reply', 'reply_start', 'reply_done', 'wake') or (
            t == 'level' and event.get('src') == 'mic' and event.get('level', 0) > 0.12
        ):
            self.last_activity = time.monotonic()
        line = (json.dumps(event, ensure_ascii=False) + '\n').encode('utf-8')
        for writer in list(self.clients):
            transport = writer.transport
            if transport.is_closing() or transport.get_write_buffer_size() > 1 << 20:
                self.clients.discard(writer)  # cliente travado: descarta em vez de acumular
                continue
            writer.write(line)

    def log(self, level: str, msg: str) -> None:
        entry = {'ts': time.time(), 'level': level, 'msg': msg}
        self.logs.append(entry)
        self.emit({'t': 'log', **entry})

    def set_state(self, state: str, detail: str = '') -> None:
        if state == self.state and detail == self.detail:
            return
        self.state, self.detail = state, detail
        self.emit({'t': 'state', 'state': state, 'detail': detail, 'mic': self.mic.open})
        if state not in ('listening', 'speaking'):
            self.emit({'t': 'level', 'src': 'none', 'level': 0, 'bins': []})

    def snapshot(self) -> dict:
        return {
            't': 'snapshot',
            'state': self.state,
            'detail': self.detail,
            'mic': self.mic.open,
            'view': self.view,
            'transcript': list(self.transcript),
            'logs': list(self.logs)[-40:],
            'stt': self.stt.backend,
            'tts': self.tts.backend,
            'voice': self.tts.active_voice,
            'voices': self.tts.list_voices(),
            'briefing': bool(self.brain.briefing),
            'engine': self.engine,
            'engines': self.engines(),
            'jarvis': self.jarvis_ok,
            'wake': self.s.wake,
        }

    def _voice_level(self, level: float, bins: list[float]) -> None:
        self.emit({'t': 'level', 'src': 'voice', 'level': level, 'bins': bins})

    # -- clientes do socket --------------------------------------------------------
    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.clients.add(writer)
        writer.write((json.dumps(self.snapshot(), ensure_ascii=False) + '\n').encode('utf-8'))
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    await self.command(msg)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self.clients.discard(writer)
            self.last_client_at = time.monotonic()
            if not self.clients and self.state not in ('idle', 'standby'):
                # ninguém olhando: volta para a espera (ou fecha o microfone, sem palavra de ativação)
                asyncio.ensure_future(self.standby() if self.s.wake else self._pause_all())
            with contextlib.suppress(Exception):
                writer.close()

    async def command(self, msg: dict) -> None:
        cmd = msg.get('cmd')
        if cmd == 'toggle':
            if self.state == 'listening':
                await self.pause()
            elif self.state in BUSY:
                await self.interrupt()
            else:
                await self.listen()
        elif cmd == 'listen':
            await self.interrupt() if self.state in BUSY else await self.listen()
        elif cmd == 'pause':
            await self.cancel_turn()
            await self.pause()
        elif cmd == 'interrupt':
            await self.interrupt()
        elif cmd == 'standby':
            await self.standby()
        elif cmd == 'text' and isinstance(msg.get('text'), str) and msg['text'].strip():
            if self.engine == 'gemini':
                if self.live is None or self.live.ws is None:
                    await self.listen()
                    for _ in range(80):  # espera a sessão abrir (até ~8 s)
                        if self.live is not None and self.live.ws is not None:
                            break
                        await asyncio.sleep(0.1)
                if self.live is not None and self.live.ws is not None:
                    await self.live.send_text(msg['text'].strip())
                    return
            await self.cancel_turn()
            await self.stop_mic()
            self.start_turn(text=msg['text'].strip())
        elif cmd == 'engine' and msg.get('engine') in ENGINES:
            await self.set_engine(msg['engine'])
        elif cmd == 'view' and msg.get('view') in VIEWS:
            self.view = msg['view']
            self.emit({'t': 'view', 'view': self.view})
        elif cmd == 'voice' and isinstance(msg.get('voice'), str):
            vid = await asyncio.to_thread(self.tts.set_voice, msg['voice'])
            if vid:
                self.emit({'t': 'voice', 'voice': vid, 'tts': self.tts.backend})
        elif cmd == 'snapshot':
            self.emit(self.snapshot())

    # -- microfone ------------------------------------------------------------------
    @property
    def engine(self) -> str:
        if self.s.engine == 'gemini' and self.s.gemini_api_key:
            return 'gemini'
        return 'local'

    def engines(self) -> list[dict]:
        return [
            {'id': 'local', 'label': 'Minerva local', 'available': True},
            {'id': 'gemini', 'label': 'Gemini Live', 'available': bool(self.s.gemini_api_key)},
        ]

    async def set_engine(self, engine: str) -> None:
        if engine == 'gemini' and not self.s.gemini_api_key:
            self.log('warn', 'Gemini Live indisponível: nenhuma chave do Google cadastrada na Minerva.')
            return
        was_active = self.state not in ('idle', 'starting')
        await self._pause_all()
        self.s.engine = engine
        from minerva_voice.tts import _persist_env

        await asyncio.to_thread(_persist_env, {'MINERVA_ENGINE': engine})
        self.emit({'t': 'engine', 'engine': self.engine})
        self.log('info', f'Motor: {"Gemini Live" if self.engine == "gemini" else "Minerva local"}')
        if was_active:
            await self.listen()

    async def _pause_all(self) -> None:
        await self.cancel_turn()
        await self.stop_live()
        await self.pause()

    async def stop_live(self) -> None:
        task, self.live_task = self.live_task, None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _listen_live(self) -> None:
        from minerva_voice.live import run_live

        if self.live is not None and self.live.ws is not None:
            await self.live._end_playback(cancel=True)  # toque no atalho = interromper e ouvir
            await self.mic.start()
            self.set_state('listening')
            return

        async def failed(msg: str) -> None:
            self.log('error', f'Gemini Live falhou ({msg}); voltando para a Minerva local.')
            self.emit({'t': 'error', 'msg': 'Gemini Live não respondeu; usando a Minerva local.'})
            self.s.engine = 'local'
            self.emit({'t': 'engine', 'engine': 'local'})
            self.live_task = None
            await self.mic.stop()
            await self.listen()

        await self.mic.start()
        self.set_state('starting', 'Conectando ao Gemini Live…')
        self.live_task = asyncio.create_task(run_live(self, self.mic, self.s, failed))

    async def listen(self) -> None:
        self._listen_gen += 1
        gen = self._listen_gen
        await self._stop_wake()
        self.last_activity = time.monotonic()
        await self.cancel_turn()
        if self.engine == 'gemini':
            await self._listen_live()
            return
        await self.stop_live()
        await self.player.stop()  # libera também o nó de saída
        if self.vad is None:
            self.vad = await asyncio.to_thread(SileroVAD)
        if gen != self._listen_gen or self.engine != 'local':
            return  # outro pedido (pausa, troca de motor) chegou enquanto o VAD carregava
        self.vad.reset()
        self.segmenter.reset()
        if not self.mic.open and hasattr(self.mic, 'describe'):
            name = await self.mic.describe()
            if name != getattr(self, '_mic_name', None):
                self._mic_name = name
                self.log('info', f'Microfone: {name}')
        await self.mic.start()
        if self.mic_task is None or self.mic_task.done():
            self.mic_task = asyncio.create_task(self._mic_loop())
        self.set_state('listening')

    async def stop_mic(self) -> None:
        await self._stop_wake()
        task, self.mic_task = self.mic_task, None
        await self.mic.stop()
        if task and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def pause(self) -> None:
        self._listen_gen += 1
        await self.stop_live()
        await self.stop_mic()
        await self.player.stop()
        self.set_state('idle')

    # -- espera: palavra de ativação ------------------------------------------------------
    async def standby(self) -> None:
        """Microfone aberto só no computador, esperando ouvir "Minerva". Nada vai para a nuvem."""
        if not self.s.wake:
            await self.pause()
            return
        self._listen_gen += 1
        gen = self._listen_gen
        await self.cancel_turn()
        await self.stop_live()
        await self.stop_mic()
        if self.vad is None:
            self.vad = await asyncio.to_thread(SileroVAD)
        if self.detector is None:
            self.detector = WakeDetector(self.s.wake_model, self.s.wake_words)
            await asyncio.to_thread(self.detector.warm)
        if gen != self._listen_gen:
            return
        self.vad.reset()
        await self.mic.start()
        self.wake_task = asyncio.create_task(self._wake_loop())
        self.set_state('standby')

    async def _stop_wake(self) -> None:
        task, self.wake_task = self.wake_task, None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _wake_loop(self) -> None:
        seg = Segmenter(threshold=self.s.vad_threshold, silence_ms=350, min_speech_ms=300, max_utterance_s=8)
        while True:
            frame = await self.mic.read()
            if frame is None:
                if self.wake_task is asyncio.current_task():  # o microfone caiu sozinho: tenta de novo
                    self.wake_task = None
                    await self.mic.stop()
                    self._mic_fails += 1
                    wait = min(30, 3 * self._mic_fails)
                    if self._mic_fails == 1:
                        self.log('error', 'Microfone indisponível; a Minerva tenta de novo sozinha.')
                        self.emit({'t': 'mic', 'ok': False})
                    gen = self._listen_gen
                    await asyncio.sleep(wait)
                    if gen == self._listen_gen and self.wake_task is None:
                        asyncio.ensure_future(self.standby())
                return
            if self._mic_fails:
                self.log('info', 'Microfone de volta.')
                self.emit({'t': 'mic', 'ok': True})
                self._mic_fails = 0
            utterance = seg.push(frame, self.vad(frame))
            if utterance is None:
                continue
            ok, request, heard = await asyncio.to_thread(self.detector.check, utterance)
            if ok:
                self.log('info', f'Ativada por voz: "{heard}"')
                self.wake_task = None
                asyncio.ensure_future(self.wake(request, utterance if request else None))
                return

    async def wake(self, request: str = '', audio: np.ndarray | None = None) -> None:
        """Ouviu o nome: avisa com um toque e já atende (o resto da frase vira o pedido).

        O Whisper local só confirma o nome; o pedido é transcrito de novo pelo STT principal
        (Groq large-v3-turbo), bem mais preciso para nomes de apps e sites.
        """
        self.emit({'t': 'wake', 'request': request})
        asyncio.ensure_future(self.player.play(chime(), 24000))
        if audio is not None and self.stt.backend != 'local':
            try:
                text = await self.stt.transcribe(audio)
                ok, better = wake_match(text, self.s.wake_words)
                if ok and better:
                    request = better
                elif text and not ok:
                    request = text  # o nome sumiu na transcrição boa: usa a frase inteira
            except Exception as exc:
                self.log('warn', f'Transcrição do pedido falhou ({type(exc).__name__}); usando a local.')
        if request:
            await self.command({'cmd': 'text', 'text': request})
        else:
            await self.listen()

    async def _idle_loop(self) -> None:
        """Sem conversa por um tempo, volta para a espera (e fecha a sessão com o Google)."""
        while True:
            await asyncio.sleep(1)
            if (
                self.s.wake
                and self.state == 'listening'
                and time.monotonic() - self.last_activity > self.s.conversation_idle_s
            ):
                self.log('info', 'Sem conversa: de volta à espera.')
                await self.standby()

    async def _mic_loop(self) -> None:
        while True:
            frame = await self.mic.read()
            if frame is None:
                # stop_mic() solta mic_task antes de fechar o stream: aí é parada proposital.
                deliberate = self.mic_task is not asyncio.current_task()
                if self.state == 'listening' and not deliberate:
                    self.log('error', 'O microfone parou de responder; escuta pausada.')
                    self.emit({'t': 'mic', 'ok': False})
                    self.mic_task = None
                    await self.pause()
                return
            prob = self.vad(frame)
            level, bins = analyze(frame, MIC_RATE)
            self.emit({'t': 'level', 'src': 'mic', 'level': level, 'bins': bins, 'vad': round(prob, 2)})
            utterance = self.segmenter.push(frame, prob)
            if utterance is not None:
                self.mic_task = None  # este laço termina aqui; stop_mic não deve cancelá-lo
                await self.mic.stop()
                self.start_turn(audio=utterance)
                return

    # -- turno de conversa -------------------------------------------------------------
    def start_turn(self, *, audio: np.ndarray | None = None, text: str | None = None) -> None:
        self.turn_task = asyncio.create_task(self._turn(audio, text))

    async def cancel_turn(self) -> None:
        task, self.turn_task = self.turn_task, None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def interrupt(self) -> None:
        await self.cancel_turn()
        if self.live is not None:
            await self.live._end_playback(cancel=True)
        await self.player.stop()
        self.log('info', 'Interrompido.')
        await self.listen()

    async def _turn(self, audio: np.ndarray | None, text: str | None) -> None:
        self.set_state('thinking', 'Transcrevendo…' if audio is not None else '')
        t0 = time.monotonic()
        try:
            if audio is not None:
                text = await self.stt.transcribe(audio)
                self.log('info', f'STT ({self.stt.backend}) em {int((time.monotonic() - t0) * 1000)} ms')
            if not text:
                await self.listen()
                return
            self.transcript.append({'role': 'user', 'text': text})
            self.emit({'t': 'transcript', 'role': 'user', 'text': text})
            self.set_state('thinking')
            quick = await asyncio.to_thread(actions.quick_intent, text) if self.s.quick_actions else None
            if quick:
                self.log('info', f'Ação rápida em {int((time.monotonic() - t0) * 1000)} ms: {quick}')
                reply = await self._say(quick, t0)
                self.brain.remember(text, quick)
            else:
                reply = await self._answer(text, t0)
            self.transcript.append({'role': 'assistant', 'text': reply})
            self.emit({'t': 'reply_done', 'text': reply})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.log('error', f'Falha no turno: {type(exc).__name__}: {exc}')
            self.emit({'t': 'error', 'msg': 'Não consegui responder agora.'})
        if self.turn_task is asyncio.current_task():
            self.turn_task = None
        await self.listen()

    async def _speak_queue(self, sentences: asyncio.Queue, t0: float) -> None:
        """Fala as frases da fila, tocando cada pedaço de áudio assim que o motor o solta."""
        first = {'audio': None}
        stop = threading.Event()

        async def chunks():
            while (sentence := await sentences.get()) is not None:
                clean = speakable(sentence)
                if not clean:
                    continue
                async for item in self.tts.stream(clean, stop):
                    yield item

        def started():
            if first['audio'] is None:
                first['audio'] = time.monotonic()
                self.log('info', f'Primeira fala em {int((first["audio"] - t0) * 1000)} ms')
            self.set_state('speaking')

        try:
            await self.player.play_stream(chunks(), on_start=started)
        finally:
            stop.set()

    async def _say(self, text: str, t0: float) -> str:
        q: asyncio.Queue = asyncio.Queue()
        q.put_nowait(text)
        q.put_nowait(None)
        self.emit({'t': 'reply', 'delta': text})
        await self._speak_queue(q, t0)
        return text

    async def _answer(self, text: str, t0: float) -> str:
        sentences: asyncio.Queue = asyncio.Queue()
        speak_task = asyncio.create_task(self._speak_queue(sentences, t0))
        splitter = SentenceSplitter()
        reply = ''
        first_token = None
        try:
            async for ev in self.brain.ask(text):
                if ev['type'] == 'tool':
                    self.set_state('tool_call', ev['name'])
                    self.log('info', f'Ferramenta: {ev["name"]}')
                    continue
                if first_token is None:
                    first_token = time.monotonic()
                    self.log('info', f'Primeiro token em {int((first_token - t0) * 1000)} ms')
                    if self.state == 'tool_call':
                        self.set_state('thinking')
                reply += ev['text']
                self.emit({'t': 'reply', 'delta': ev['text']})
                for sentence in splitter.feed(ev['text']):
                    await sentences.put(sentence)
            for sentence in splitter.flush():
                await sentences.put(sentence)
            await sentences.put(None)
            await speak_task
        finally:
            if not speak_task.done():
                speak_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await speak_task
        return reply

    # -- rotinas de fundo ----------------------------------------------------------------
    async def _telemetry_loop(self) -> None:
        tick = 0
        while True:
            if tick % 5 == 0:
                self.jarvis_ok = await self.brain.alive()
            sample = self.telemetry.sample()
            self.emit({
                't': 'telemetry',
                **sample,
                'agents': {'openjarvis': self.jarvis_ok, 'stt': self.stt.backend, 'tts': self.tts.backend},
                'clients': len(self.clients),
            })
            tick += 1
            await asyncio.sleep(1)

    async def _agent_events_loop(self) -> None:
        """Ferramentas que o agente do OpenJarvis executa por dentro (o stream só traz o texto)."""
        import websockets

        url = self.s.jarvis_url.replace('http', 'ws', 1) + '/v1/agents/events'
        headers = {'Authorization': f'Bearer {self.s.jarvis_api_key}'} if self.s.jarvis_api_key else None
        while True:
            try:
                async with websockets.connect(url, additional_headers=headers, open_timeout=3) as ws:
                    async for raw in ws:
                        self._on_agent_event(json.loads(raw))
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(3)

    def _on_agent_event(self, ev: dict) -> None:
        if self.turn_task is None or self.turn_task.done():
            return  # só interessa o que acontece durante um turno do Modo Voz
        data = ev.get('data') or {}
        tool = str(data.get('tool') or '')
        if ev.get('type') == 'tool_call_start' and tool:
            self.log('info', f'Ferramenta: {tool}')
            if self.state in ('thinking', 'tool_call'):
                self.set_state('tool_call', tool)
        elif ev.get('type') == 'tool_call_end' and tool:
            ok = 'ok' if data.get('success') else 'falhou'
            latency = data.get('latency')
            took = f' em {int(latency * 1000)} ms' if isinstance(latency, (int, float)) else ''
            self.log('info' if data.get('success') else 'warn', f'Ferramenta {tool}: {ok}{took}')
            if self.state == 'tool_call':
                self.set_state('thinking')

    async def _watchdog(self) -> None:
        """Sem nenhum cliente por `watchdog_s` (backend caiu, janela fechou): encerra sozinho."""
        while True:
            await asyncio.sleep(1)
            now = time.monotonic()
            if self.s.wake or self.clients or now - self.started_at < self.s.startup_grace_s:
                continue  # com palavra de ativação o pipeline fica sempre no ar
            if now - self.last_client_at >= self.s.watchdog_s:
                self.stopping.set()
                return

    async def _prepare(self) -> None:
        # Kokoro carrega em segundo plano enquanto o Mestre fala a 1ª frase.
        threading.Thread(target=self._warm_tts, daemon=True).start()
        if await self.brain.load_briefing():
            self.log('info', 'Briefing do dia carregado.')
        asyncio.ensure_future(self.brain.warm())  # 1ª pergunta não paga o arranque do OpenJarvis
        asyncio.ensure_future(asyncio.to_thread(actions.list_apps))  # catálogo de apps pronto para "abre…"
        if self.state == 'starting':
            await (self.standby() if self.s.wake else self.listen())

    def _warm_tts(self) -> None:
        try:
            self.tts.warm()
        except Exception as exc:
            self.log('error', f'TTS indisponível: {type(exc).__name__}: {exc}')

    # -- ciclo de vida ----------------------------------------------------------------------
    async def run(self) -> None:
        path = self.s.socket_path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        self.server = await asyncio.start_unix_server(self._on_client, path=str(path))
        os.chmod(path, 0o600)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stopping.set)
        background = [
            asyncio.create_task(self._telemetry_loop()),
            asyncio.create_task(self._watchdog()),
            asyncio.create_task(self._prepare()),
            asyncio.create_task(self._agent_events_loop()),
            asyncio.create_task(self._idle_loop()),
        ]
        try:
            await self.stopping.wait()
        finally:
            for task in background:
                task.cancel()
            await self.cancel_turn()
            await self.stop_live()
            await self.stop_mic()
            await self.player.stop()
            self.server.close()
            for writer in list(self.clients):
                writer.close()
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
