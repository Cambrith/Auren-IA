"""Máquina de estados do Modo Voz e servidor do socket Unix (linhas JSON).

A conversa é sempre com o Gemini Live (fala → fala, voz natural).
Estados: standby (esperando ouvir "Minerva", tudo local) → starting → listening → thinking ⇄
tool_call → speaking → listening; idle = microfone desligado.

Eventos enviados aos clientes ({"t": ...}): state, level, transcript, reply, reply_done, wake,
mic, telemetry, log, view, error, snapshot.
Comandos recebidos ({"cmd": ...}): toggle, listen, standby, pause, interrupt, text, view, snapshot.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
import time
from collections import deque

import numpy as np

from minerva_voice import actions
from minerva_voice.audio import MIC_RATE, MicStream, Player
from minerva_voice.brain import Brain
from minerva_voice.computer import ComputerUse
from minerva_voice.config import Settings
from minerva_voice.stt import Transcriber
from minerva_voice.telemetry import Telemetry
from minerva_voice.vad import Segmenter, SileroVAD
from minerva_voice.voiceprint import VoicePrint
from minerva_voice.wake import MAX_WAKE_AUDIO_S, FastSpotter, WakeDetector, chime, is_off_command
from minerva_voice.wake import match as wake_match

STATES = ('starting', 'idle', 'off', 'standby', 'listening', 'thinking', 'tool_call', 'speaking')
VIEWS = ('orb', 'agents')
BUSY = ('thinking', 'tool_call', 'speaking')
# depois do nome, espera o pedido acabar por no máximo isto: falando sem pausa (ou com a TV ligada),
# a conversa abre mesmo assim, e o resto do que for dito já chega ao Gemini pelo microfone
AFTER_NAME_S = 8.0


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
        self.stt = Transcriber(settings, self.log)  # retranscreve o pedido dito junto com o nome
        self.brain = Brain(settings)  # OpenJarvis: briefing do dia e a ferramenta ask_minerva do Gemini
        self.telemetry = Telemetry()
        self.jarvis_ok = False
        self.live_task: asyncio.Task | None = None
        self.live = None  # sessão GeminiLive ativa
        self._listen_gen = 0  # cada listen/pause invalida um listen() anterior ainda carregando
        self.wake_task: asyncio.Task | None = None  # escuta local da palavra de ativação
        self.detector: WakeDetector | None = None
        self.spotter: FastSpotter | None = None
        self.computer = ComputerUse()  # a tela do Mestre (computer-use-linux), aberta na 1ª vez que usar
        self.last_activity = time.monotonic()  # última fala/resposta (para voltar à espera)
        self._mic_fails = 0
        self._mic_down = False  # já avisou que está sem microfone (avisa uma vez só)
        self._mic_retry = False  # esperando para reabrir o microfone (o vigia não se mete)
        self._waking = False  # ouviu o nome e está abrindo a conversa (o vigia não se mete)
        self._waking_at = 0.0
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
        print(f'[{level}] {msg}', file=sys.stderr, flush=True)  # fica no journal: dá para investigar depois

    def set_state(self, state: str, detail: str = '') -> None:
        if state == self.state and detail == self.detail:
            return
        if state != self.state:
            self.log('debug', f'Estado: {self.state} → {state}')  # no journal: dá para ver quem encerrou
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
            'briefing': bool(self.brain.briefing),
            'engine': 'gemini',
            'gemini': bool(self.s.gemini_api_key),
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
            if not self.clients and self.state not in ('idle', 'off', 'standby'):
                # ninguém olhando: volta para a espera (ou fecha o microfone, sem palavra de ativação)
                self.log('info', f'O orbe se desconectou durante "{self.state}": de volta à espera.')
                asyncio.ensure_future(self.standby() if self.s.wake else self._pause_all())
            with contextlib.suppress(Exception):
                writer.close()

    async def command(self, msg: dict) -> None:
        cmd = msg.get('cmd')
        if cmd in ('toggle', 'listen', 'standby', 'pause', 'interrupt'):
            self.log('debug', f'Comando "{cmd}" recebido em "{self.state}".')
        if cmd in ('toggle', 'listen'):
            asyncio.ensure_future(self.computer.note_focus())  # chamada pelo atalho: anota a janela em uso
        if cmd == 'toggle':
            if self.state == 'listening':
                # encerra a conversa; com palavra de ativação, volta a esperar o nome (nunca fica surda)
                await (self.standby() if self.s.wake else self.pause())
            elif self.state in BUSY:
                await self.interrupt()
            else:
                await self.listen()
        elif cmd == 'listen':
            await self.interrupt() if self.state in BUSY else await self.listen()
        elif cmd == 'pause':
            await self.pause()
        elif cmd == 'interrupt':
            await self.interrupt()
        elif cmd == 'standby':
            await self.standby()
        elif cmd == 'text' and isinstance(msg.get('text'), str) and msg['text'].strip():
            if self.live is None or self.live.ws is None:
                await self.listen()
                for _ in range(80):  # espera a sessão abrir (até ~8 s)
                    if self.live is not None and self.live.ws is not None:
                        break
                    await asyncio.sleep(0.1)
            if self.live is not None and self.live.ws is not None:
                await self.live.send_text(msg['text'].strip())
        elif cmd == 'view' and msg.get('view') in VIEWS:
            self.view = msg['view']
            self.emit({'t': 'view', 'view': self.view})
        elif cmd == 'snapshot':
            self.emit(self.snapshot())

    # -- conversa (Gemini Live) ----------------------------------------------------------
    async def _pause_all(self) -> None:
        await self.stop_live()
        await self.pause()

    async def stop_live(self) -> None:
        asyncio.ensure_future(self.computer.release())  # conversa encerrada: o indicador sai junto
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
            self.log('error', f'Gemini Live falhou ({msg}).')
            self.emit({'t': 'error', 'msg': 'O Gemini não respondeu agora. Tente de novo em instantes.'})
            self.live_task = None
            await self.mic.stop()
            await (self.standby() if self.s.wake else self.pause())

        await self.mic.start()
        self.set_state('starting', 'Conectando ao Gemini Live…')
        self.live_task = asyncio.create_task(run_live(self, self.mic, self.s, failed))

    async def listen(self) -> None:
        self._listen_gen += 1
        await self._stop_wake()
        self.last_activity = time.monotonic()
        if not self.s.gemini_api_key:
            self.log('error', 'Sem chave do Google cadastrada na Minerva: o Gemini Live não pode abrir.')
            self.emit({'t': 'error', 'msg': 'Cadastre a chave do Google (Gemini) na Minerva para conversar.'})
            self.set_state('idle')
            return
        await self._listen_live()

    async def stop_mic(self) -> None:
        await self._stop_wake()
        await self.mic.stop()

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
        await self.stop_live()
        await self.stop_mic()
        if self.vad is None:
            self.vad = await asyncio.to_thread(SileroVAD)
        if self.detector is None:
            self.detector = WakeDetector(self.s.wake_model, self.s.wake_words)
            await asyncio.to_thread(self.detector.warm)
            self.spotter = await asyncio.to_thread(FastSpotter.create)
            self.detector.voiceprint = await asyncio.to_thread(VoicePrint.load)
            if self.detector.voiceprint is not None:
                self.log('info', f'Perfil de voz do Mestre: {len(self.detector.voiceprint.templates)} gravações do nome.')
            self.log('info', 'Palavra de ativação: Vosk (tempo real) + Whisper' if self.spotter
                     else 'Palavra de ativação: Whisper (Vosk não instalado)')
        if gen != self._listen_gen:
            return
        self.vad.reset()
        await self.mic.start()
        self.wake_task = asyncio.create_task(self._wake_loop())
        self.wake_task.add_done_callback(self._wake_ended)
        self.set_state('standby')

    def _wake_ended(self, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            self.log('error', f'A escuta do nome parou com erro: {task.exception()!r}')

    async def _health_loop(self) -> None:
        """Vigia: com palavra de ativação, a escuta do nome tem de estar rodando sempre que a
        Minerva está em espera. Se ela parou (erro, microfone travado), religa sozinha."""
        while True:
            await asyncio.sleep(2)
            if self._waking and self.state == 'standby' and time.monotonic() - self._waking_at > 60:
                self.log('error', 'Ouviu o nome mas a conversa não abriu: voltando a escutar.')
                self._waking = False
            task = self.wake_task
            if (self.s.wake and self.state == 'standby' and not self._mic_retry and not self._waking
                    and (task is None or task.done())):
                self.log('error', 'A escuta do nome tinha parado: religando.')
                with contextlib.suppress(Exception):
                    await self.standby()

    async def _stop_wake(self) -> None:
        task, self.wake_task = self.wake_task, None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _wake_loop(self) -> None:
        """Espera pelo nome, em três camadas, sem esperar a frase acabar:
        1. Vosk em tempo real (gramática rígida) reconhece "Minerva" enquanto é falado → orbe na hora;
        2. Vosk solto acha que ouviu → o Whisper confere o começo da fala imediatamente;
        3. depois disso, o Whisper segue conferindo o começo da fala a cada ~0,4 s.
        Sem nenhum sinal do Vosk, o Whisper nem roda (conversas e vídeos por perto quase não gastam
        processador). Sem o Vosk instalado, o Whisper confere toda fala."""
        seg = Segmenter(threshold=self.s.vad_threshold, silence_ms=250, min_speech_ms=300, max_utterance_s=8)
        probe: asyncio.Task | None = None  # conferência em andamento (Whisper local, em outra thread)
        probed_s = 0.0  # quanto do começo da fala já foi (ou está sendo) conferido
        rush_at: float | None = None  # o Vosk achou que ouviu: conferir com o Whisper a partir daqui
        suspect = False  # nesta fala, o Vosk deu sinal (ou não há Vosk): o Whisper pode conferir
        checks = 0  # conferências do Whisper nesta fala (com o Vosk, no máximo 2: poupa processador)
        spotter = self.spotter
        if spotter is not None:
            spotter.reset()  # a fala da última ativação não pode "gastar" o aviso da próxima
        early: tuple[str, float] | None = None  # (resto já ouvido, segundos conferidos) depois do nome
        voice: asyncio.Task | None = None  # comparação com o perfil de voz do Mestre (orbe na hora)
        voiced = 0  # comparações já feitas nesta fala (aos 0,9 s e aos 1,3 s: o nome pode estar acabando)

        def start_probe(audio: np.ndarray) -> asyncio.Task:
            return asyncio.ensure_future(asyncio.to_thread(self.detector.check, audio))

        while True:
            frame = await self.mic.read()
            if frame is None:
                if probe is not None:
                    probe.cancel()
                if self.wake_task is asyncio.current_task():  # o microfone caiu sozinho: tenta de novo
                    self._mic_retry = True  # antes de tudo: o vigia não religa em paralelo
                    self.wake_task = None
                    await self.mic.stop()
                    self._mic_fails += 1
                    # tentar de novo é barato: a cada 2 s ela volta a ouvir logo que o aparelho voltar
                    wait = 0.5 if self._mic_fails == 1 else 2.0
                    stalled, self.mic.stalled = self.mic.stalled, False
                    if stalled:
                        self.log('info', 'O microfone parou de mandar áudio (suspensão ou troca de aparelho?): reabrindo.')
                    elif not self._mic_down:
                        self._mic_down = True
                        self.log('error', f'Sem microfone ({await self.mic.describe()} não abre); '
                                          'volto a ouvir sozinha assim que ele voltar.')
                        self.emit({'t': 'mic', 'ok': False})
                    gen = self._listen_gen
                    await asyncio.sleep(wait)
                    try:
                        if gen == self._listen_gen and self.wake_task is None:
                            await self.standby()
                    finally:
                        self._mic_retry = False
                return
            if self._mic_fails:
                self.log('info', f'Microfone de volta ({await self.mic.describe()}).')
                self.emit({'t': 'mic', 'ok': True})
                self._mic_fails, self._mic_down = 0, False
            utterance = seg.push(frame, self.vad(frame))
            if spotter is not None and early is None:
                hint = spotter.push(frame)
                if hint == 'strong':
                    early = (None, seg.speech_s)  # o resto do pedido vem do STT, no fim da fala
                    self._announce_wake('Minerva (Vosk)')
                    seg.max_utterance_s = seg.speech_s + AFTER_NAME_S
                elif hint == 'weak':
                    suspect = True
                    rush_at = seg.speech_s + 0.4  # o Vosk avisa no meio do nome ("Mine…"): deixa terminar

            vp = self.detector.voiceprint if self.detector else None
            if (early is None and vp is not None and suspect and voice is None and voiced < 2
                    and seg.speech_s >= (0.9, 1.3)[voiced]):
                # o Vosk desconfiou: compara o começo com o jeito do Mestre dizer o nome (~40 ms)
                voiced += 1
                voice = asyncio.ensure_future(asyncio.to_thread(vp.score, seg.partial(1.5)))
            if early is None and voice is not None and voice.done():
                score = voice.result() if not voice.cancelled() and voice.exception() is None else 99.0
                voice = None
                if score < vp.instant:
                    early = (None, seg.speech_s)  # é ele: o pedido vem do STT no fim da fala
                    self._announce_wake(f'Minerva (sua voz, {score:.2f})')
                    seg.max_utterance_s = seg.speech_s + AFTER_NAME_S

            if early is None and probe is not None and probe.done():
                ok, rest, heard = probe.result() if not probe.cancelled() else (False, '', '')
                probe = None
                if ok:
                    early = (rest, probed_s)
                    self._announce_wake(heard)
                    seg.max_utterance_s = seg.speech_s + AFTER_NAME_S  # o pedido depois do nome pode ser longo

            if utterance is None:
                speech = seg.speech_s
                rush = rush_at is not None and speech >= rush_at
                if (
                    early is None and probe is None and probed_s < MAX_WAKE_AUDIO_S
                    and (spotter is None or (suspect and checks < 2))
                    and (rush or (speech >= 1.0 and speech - probed_s >= 0.4))
                ):
                    rush_at = None
                    checks += 1
                    probed_s = min(speech, MAX_WAKE_AUDIO_S)
                    probe = start_probe(seg.partial(probed_s))
                continue

            # a fala terminou
            dur = len(utterance) / MIC_RATE
            rush_at = None
            was_suspect, suspect = suspect, False
            voiced, voice = 0, None
            checks = 0
            if spotter is not None:
                spotter.reset()
            if early is None:
                if probe is not None:
                    ok, rest, heard = await probe
                    probe = None
                    if ok:
                        early = (rest, probed_s)
                        self._announce_wake(heard)
                if early is None and (spotter is None or was_suspect) \
                        and probed_s < min(dur, MAX_WAKE_AUDIO_S) - 0.01:
                    # as conferências do meio da fala podem ter pegado o nome pela metade ("Minha."):
                    # no fim, confere o começo inteiro (uma vez por fala suspeita; é barato)
                    ok, rest, heard = await asyncio.to_thread(self.detector.check, utterance)
                    if ok:
                        early = (rest, dur)
                        self._announce_wake(heard)
                    else:
                        self.log('debug', f'Sem o nome: "{heard[:60]}"')
                elif early is None and not was_suspect and vp is not None and dur >= 0.5:
                    # o Vosk não ouviu nada: o começo soa como o Mestre dizendo o nome? (~40 ms)
                    score = await asyncio.to_thread(vp.score, utterance[:int(1.5 * MIC_RATE)])
                    if score < vp.accept:
                        ok, rest, heard = await asyncio.to_thread(self.detector.check, utterance)
                        if ok:
                            early = (rest, dur)
                            self._announce_wake(f'{heard} (sua voz, sem o Vosk)')
                        else:
                            self.log('debug', f'Parecia sua voz ({score:.2f}), mas sem o nome: "{heard[:60]}"')
                    else:
                        self.log('debug', f'Fala de {dur:.1f} s sem sinal do nome (voz {score:.2f})')
            if early is None:
                probed_s = 0.0
                seg.max_utterance_s = 8
                continue
            rest, seen_s = early
            self._waking = True  # até a conversa abrir, o vigia não religa a escuta
            self._waking_at = time.monotonic()
            self.wake_task = None
            # o que veio depois do nome ainda não foi conferido? manda a fala inteira para o STT
            more_audio = rest is None or dur > seen_s + 0.3
            asyncio.ensure_future(
                self.wake(rest or '', utterance if (rest or more_audio) else None, announced=True)
            ).add_done_callback(self._wake_failed)
            return

    def _wake_failed(self, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            self.log('error', f'Ouviu o nome, mas falhou ao abrir a conversa: {task.exception()!r}')

    def _announce_wake(self, heard: str) -> None:
        """Ouviu o nome: o orbe aparece e toca o aviso na hora (o pedido ainda pode estar vindo)."""
        self.log('info', f'Ativada por voz: "{heard}"')
        self.emit({'t': 'wake', 'request': ''})
        asyncio.ensure_future(self.player.play(chime(), 24000))
        asyncio.ensure_future(self.computer.note_focus())  # a janela que o Mestre usava ao chamar

    async def wake(self, request: str = '', audio: np.ndarray | None = None, announced: bool = False) -> None:
        """Atende depois do nome (o resto da frase vira o pedido).

        O Whisper local só confirma o nome; o pedido é transcrito de novo pelo STT principal
        (Groq large-v3-turbo), bem mais preciso para nomes de apps e sites.
        """
        try:
            await self._attend(request, audio, announced)
        finally:
            self._waking = False

    async def _attend(self, request: str, audio: np.ndarray | None, announced: bool) -> None:
        if not announced:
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
                if self.detector is not None:
                    _, local, _ = await asyncio.to_thread(self.detector.check, audio, 30.0)
                    request = local or request
        elif audio is not None and self.detector is not None and not request:
            _, request, _ = await asyncio.to_thread(self.detector.check, audio, 30.0)  # sem STT na nuvem
        if request and is_off_command(request):
            await self.switch_off()
        elif request:
            await self.command({'cmd': 'text', 'text': request})
        else:
            await self.listen()

    async def switch_off(self) -> None:
        """"Minerva, desligue": encerra tudo na hora (conversa, sessão com o Google, cartão) e volta
        a esperar o nome. Dizer "Minerva" de novo a chama na hora, como sempre."""
        await self.stop_live()
        self.log('info', 'Encerrada por voz; diga "Minerva" para chamar de novo.')
        self.emit({'t': 'bye'})
        asyncio.ensure_future(self.player.play(chime(down=True), 24000))
        await (self.standby() if self.s.wake else self.pause())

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

    async def interrupt(self) -> None:
        if self.live is not None:
            await self.live._end_playback(cancel=True)
        await self.player.stop()
        self.log('info', 'Interrompido.')
        await self.listen()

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
                'agents': {
                    'openjarvis': self.jarvis_ok,
                    'gemini': bool(self.s.gemini_api_key),
                    'stt': self.stt.backend,
                },
                'clients': len(self.clients),
            })
            tick += 1
            await asyncio.sleep(1)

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
        if await self.brain.load_briefing():
            self.log('info', 'Briefing do dia carregado.')
        asyncio.ensure_future(self.brain.warm())  # 1ª pergunta não paga o arranque do OpenJarvis
        asyncio.ensure_future(asyncio.to_thread(actions.list_apps))  # catálogo de apps pronto para "abre…"
        if self.state == 'starting':
            await (self.standby() if self.s.wake else self.listen())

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
            asyncio.create_task(self._idle_loop()),
            asyncio.create_task(self._health_loop()),
        ]
        try:
            await self.stopping.wait()
        finally:
            for task in background:
                task.cancel()
            await self.stop_live()
            await self.stop_mic()
            await self.player.stop()
            self.server.close()
            for writer in list(self.clients):
                writer.close()
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
