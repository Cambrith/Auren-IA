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
import base64
import contextlib
import json
import os
import signal
import socket
import sys
import time
import uuid
from collections import deque

import numpy as np

from minerva_voice import actions, memory
from minerva_voice.audio import MIC_RATE, AudioWatcher, MicStream, Player, RemoteMicStream, RemotePlayer, cancel_task, list_real_sources
from minerva_voice.brain import Brain
from minerva_voice.computer import ComputerUse
from minerva_voice.config import Settings
from minerva_voice.stt import Transcriber
from minerva_voice.telemetry import Telemetry
from minerva_voice.vad import Segmenter, SileroVAD
from minerva_voice.voiceprint import VoicePrint
from minerva_voice.wake import (
    MAX_WAKE_AUDIO_S,
    AdaptivePreGain,
    FastSpotter,
    WakeDetector,
    chime,
    is_off_command,
)
from minerva_voice.wake import match as wake_match

STATES = ('starting', 'idle', 'off', 'standby', 'listening', 'thinking', 'tool_call', 'speaking')
VIEWS = ('orb', 'agents')
BUSY = ('thinking', 'tool_call', 'speaking')
# depois do nome, espera o pedido acabar por no máximo isto: falando sem pausa (ou com a TV ligada),
# a conversa abre mesmo assim, e o resto do que for dito já chega ao Gemini pelo microfone
AFTER_NAME_S = 8.0
BASE_SILENCE_MS = 250
POST_WAKE_SILENCE_MS = 520
ISOLATED_MAX_S = 2.3  # modo isolado: acima disto é frase longa, não chamada só do nome


class VoiceDaemon:
    def __init__(self, settings: Settings, *, vad: SileroVAD | None = None) -> None:
        self.s = settings
        self._state_since = time.monotonic()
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
        self._state_lock = asyncio.Lock()
        self._mic_wake_event = asyncio.Event()
        self._preconnect_task: asyncio.Task | None = None
        self._preconnect_ws = None
        self._preconnect_at = 0.0
        self._idle_tick = 0
        self.voice_level = 0.0
        self._voice_level_at = 0.0
        self.active_chat_id = ''
        self.active_chat_title = ''
        self.audio_mode = 'local'  # 'local' | 'remote'
        self.remote_writer: asyncio.StreamWriter | None = None
        self.remote_mic: RemoteMicStream | None = None
        self.remote_player: RemotePlayer | None = None
        self.audio_watcher = AudioWatcher(self._on_audio_change)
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
            self._state_since = time.monotonic()
            self.log('debug', f'Estado: {self.state} → {state}')  # no journal: dá para ver quem encerrou
        self.state, self.detail = state, detail
        self.emit({'t': 'state', 'state': state, 'detail': detail, 'mic': self.mic.open})
        if state not in ('listening', 'speaking'):
            self.emit({'t': 'level', 'src': 'none', 'level': 0, 'bins': []})

    def snapshot(self) -> dict:
        try:
            mem_stats = memory.get_status()
        except Exception:
            mem_stats = {}
        return {
            't': 'snapshot',
            'state': self.state,
            'detail': self.detail,
            'mic': bool(self.remote_mic.open) if (self.audio_mode == 'remote' and self.remote_mic) else self.mic.open,
            'view': self.view,
            'transcript': list(self.transcript),
            'logs': list(self.logs)[-40:],
            'stt': self.stt.backend,
            'briefing': bool(self.brain.briefing),
            'engine': 'gemini',
            'gemini': bool(self.s.gemini_api_key),
            'jarvis': self.jarvis_ok,
            'wake': self.s.wake,
            'chat_id': self.active_chat_id,
            'chat_title': self.active_chat_title,
            'audio_mode': self.audio_mode,
            'voice': self.s.live_voice,
            'barge_in': self.s.live_barge_in,
            'wake_isolated_only': self.s.wake_isolated_only,
            'wake_speaker_gate': self.s.wake_speaker_gate,
            'memory_stats': mem_stats,
        }

    async def record_turn(self, user_text: str, assistant_text: str) -> None:
        """Persiste cada turno da voz no `webui.db` (Minerva Chat) e em `memory.db` sem travar o áudio."""
        ut = str(user_text or '').strip()
        at = str(assistant_text or '').strip()
        if not ut and not at:
            return
        # Nunca polui o webui.db real durante testes unitários
        if 'pytest' in sys.modules and memory.AUREN_DB == __import__('pathlib').Path.home() / '.local/share/auren/data/webui.db':
            return
        if not self.active_chat_id:
            self.active_chat_id = str(uuid.uuid4())
        cid = self.active_chat_id
        title = self.active_chat_title
        try:
            res = await asyncio.to_thread(
                memory.sync_turn_to_webui_chat, cid, ut, at, title=title, source='minerva_voice'
            )
            self.active_chat_title = str(res.get('title') or title)
            self.emit({
                't': 'chat_synced',
                'chat_id': self.active_chat_id,
                'title': self.active_chat_title,
                'synced': bool(res.get('synced')),
            })
        except Exception as exc:
            self.log('debug', f'Sync de conversa ignorado ({type(exc).__name__}).')

    def _persist_env_updates(self, updates: dict[str, str]) -> None:
        env_path = __import__('pathlib').Path(__file__).resolve().parent / '.env'
        lines: list[str] = []
        if env_path.is_file():
            lines = env_path.read_text(encoding='utf-8').splitlines()
        remaining = dict(updates)
        new_lines: list[str] = []
        for raw in lines:
            stripped = raw.strip()
            if stripped and not stripped.startswith('#') and '=' in stripped:
                k = stripped.split('=', 1)[0].strip()
                if k in remaining:
                    new_lines.append(f'{k}={remaining.pop(k)}')
                    continue
            new_lines.append(raw)
        for k, v in remaining.items():
            new_lines.append(f'{k}={v}')
        env_path.write_text('\n'.join(new_lines).rstrip() + '\n', encoding='utf-8')

    def _voice_level(self, level: float, bins: list[float]) -> None:
        now = time.monotonic()
        cur = self.current_voice_level(now)
        self.voice_level = max(float(level), cur)
        self._voice_level_at = now
        self.emit({'t': 'level', 'src': 'voice', 'level': level, 'bins': bins})

    def current_voice_level(self, now: float | None = None) -> float:
        """Nível recente da saída de voz com decaimento suave (~250 ms) para compensar eco acústico."""
        if self.voice_level <= 0.0 or self._voice_level_at <= 0.0:
            return 0.0
        t = time.monotonic() if now is None else now
        dt = t - self._voice_level_at
        if dt >= 0.45:
            return 0.0
        if dt <= 0.0:
            return self.voice_level
        return self.voice_level * (1.0 - dt / 0.45)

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
                    await self.command(msg, writer=writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self.clients.discard(writer)
            self.last_client_at = time.monotonic()
            if writer is self.remote_writer:
                self.log('info', 'Cliente remoto desconectado: restaurando modo local.')
                asyncio.ensure_future(self.stop_remote())
            elif not self.clients and self.audio_mode == 'local' and self.state not in ('idle', 'off', 'standby'):
                # ninguém olhando: volta para a espera (ou fecha o microfone, sem palavra de ativação)
                self.log('info', f'O orbe se desconectou durante "{self.state}": de volta à espera.')
                asyncio.ensure_future(self.standby(play_bye_chime=True) if self.s.wake else self._pause_all())
            with contextlib.suppress(Exception):
                writer.close()

    async def start_remote(self, writer: asyncio.StreamWriter) -> None:
        """Ativa bridge de áudio bidirecional com o cliente mobile (PWA) mantendo PC silencioso."""
        from minerva_voice import live as live_mod

        async with self._state_lock:
            self._listen_gen += 1
            await self._stop_wake()
            await self.stop_live()
            await self.mic.stop()
            await self.player.stop()

            self.audio_mode = 'remote'
            self.remote_writer = writer
            rmic = RemoteMicStream()
            await rmic.start()
            self.remote_mic = rmic

            def _send_audio_to_mobile(pcm: bytes, rate: int) -> None:
                rw = self.remote_writer
                if rw is None or rw.transport.is_closing() or rw.transport.get_write_buffer_size() > 1 << 20:
                    return
                ev = {
                    't': 'remote_audio',
                    'rate': int(rate),
                    'pcm16': base64.b64encode(pcm).decode('ascii'),
                }
                rw.write((json.dumps(ev) + '\n').encode('utf-8'))

            self.remote_player = RemotePlayer(_send_audio_to_mobile, self._voice_level)
            self.last_activity = time.monotonic()

            async def _failed(msg: str) -> None:
                self.log('error', f'Minerva Remote falhou ({msg}).')
                self.emit({'t': 'error', 'msg': 'A Minerva remota perdeu conexão. Tente de novo.'})
                await self.stop_remote()

            self.set_state('starting', 'Conectando (celular)…')
            self.live_task = asyncio.create_task(
                live_mod.run_live(self, rmic, self.s, _failed, player=self.remote_player)
            )
            self.log('info', 'Minerva Remote ativa (áudio bidirecional pelo celular).')

    async def stop_remote(self) -> None:
        async with self._state_lock:
            was_remote = self.audio_mode == 'remote'
            self.audio_mode = 'local'
            self.remote_writer = None
            rmic, self.remote_mic = self.remote_mic, None
            rplay, self.remote_player = self.remote_player, None
            await self.stop_live()
            if rmic is not None:
                await rmic.stop()
            if rplay is not None:
                await rplay.stop()
            if was_remote:
                if self.s.wake:
                    await self._standby_unlocked()
                else:
                    await self._pause_unlocked()

    async def command(self, msg: dict, *, writer: asyncio.StreamWriter | None = None) -> None:
        cmd = msg.get('cmd')
        if cmd in ('toggle', 'listen', 'standby', 'pause', 'interrupt', 'remote_start', 'remote_stop', 'new_chat', 'set_chat'):
            self.log('debug', f'Comando "{cmd}" recebido em "{self.state}".')
        if cmd == 'remote_audio':
            if self.audio_mode == 'remote' and self.remote_mic is not None:
                b64 = msg.get('pcm16')
                if isinstance(b64, str) and b64:
                    with contextlib.suppress(Exception):
                        self.remote_mic.push_pcm16(base64.b64decode(b64))
            return
        if cmd == 'remote_start' and writer is not None:
            await self.start_remote(writer)
            return
        if cmd == 'remote_stop':
            await self.stop_remote()
            return
        if cmd == 'new_chat':
            self.active_chat_id = str(uuid.uuid4())
            self.active_chat_title = ''
            self.transcript.clear()
            self.emit(self.snapshot())
            return
        if cmd == 'set_chat' and isinstance(msg.get('chat_id'), str):
            cid = msg['chat_id'].strip()
            turns = await asyncio.to_thread(memory.load_chat_turns, cid, limit=40)
            self.active_chat_id = cid
            self.active_chat_title = str(msg.get('title') or '')
            self.transcript.clear()
            for t in turns:
                self.transcript.append({'role': t['role'], 'text': t['text']})
            self.emit(self.snapshot())
            return
        if cmd == 'set_config':
            env_updates: dict[str, str] = {}
            if isinstance(msg.get('voice'), str) and msg['voice'].strip():
                self.s.live_voice = msg['voice'].strip()
                env_updates['MINERVA_LIVE_VOICE'] = self.s.live_voice
            if isinstance(msg.get('barge_in'), bool):
                self.s.live_barge_in = msg['barge_in']
                env_updates['MINERVA_LIVE_BARGE_IN'] = '1' if msg['barge_in'] else '0'
            if isinstance(msg.get('wake_isolated_only'), bool):
                self.s.wake_isolated_only = msg['wake_isolated_only']
                env_updates['MINERVA_WAKE_ISOLATED_ONLY'] = '1' if msg['wake_isolated_only'] else '0'
            if isinstance(msg.get('wake_speaker_gate'), bool):
                self.s.wake_speaker_gate = msg['wake_speaker_gate']
                env_updates['MINERVA_WAKE_SPEAKER_GATE'] = '1' if msg['wake_speaker_gate'] else '0'
            if env_updates:
                with contextlib.suppress(OSError):
                    await asyncio.to_thread(self._persist_env_updates, env_updates)
            self.emit(self.snapshot())
            return
        if cmd in ('toggle', 'listen'):
            asyncio.ensure_future(self.computer.note_focus())  # chamada pelo atalho: anota a janela em uso
        if cmd == 'toggle':
            if self.state == 'listening':
                # encerra a conversa; com palavra de ativação, volta a esperar o nome (nunca fica surda)
                await (self.standby(play_bye_chime=True) if self.s.wake else self.pause())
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
            await self.standby(play_bye_chime=True)
        elif cmd == 'text' and isinstance(msg.get('text'), str) and msg['text'].strip():
            if self.live is None or self.live.ws is None:
                await self.listen(allow_no_mic=True)
                for _ in range(400):  # espera a sessão abrir (até ~8 s, checagem a cada 20 ms)
                    if self.live is not None and self.live.ws is not None:
                        break
                    await asyncio.sleep(0.02)
            if self.live is not None and self.live.ws is not None:
                await self.live.send_text(msg['text'].strip())
        elif cmd == 'view' and msg.get('view') in VIEWS:
            self.view = msg['view']
            self.emit({'t': 'view', 'view': self.view})
        elif cmd == 'snapshot':
            self.emit(self.snapshot())

    # -- conversa (Gemini Live) ----------------------------------------------------------
    async def _on_audio_change(self) -> None:
        """Reage a entrada/saída de microfones no PipeWire sem esperar timeout."""
        self._mic_wake_event.set()
        if not hasattr(self.mic, 'check_available'):
            return
        ok, new_src, desc = await self.mic.check_available()
        if not self.mic.open:
            return
        sources = await list_real_sources()
        active = getattr(self.mic, 'active_source', '')
        still_present = (not active) or any(s.get('name') == active for s in sources)
        switched_default = bool(not self.s.mic_source and ok and new_src and active and new_src != active)
        if not still_present or switched_default:
            self.log('info', f'Microfone alterado ({desc or "ausente"}): reconectando na hora.')
            await self.mic.trigger_reopen()

    async def _pause_all(self) -> None:
        async with self._state_lock:
            await self.stop_live()
            await self._pause_unlocked()

    def _start_preconnect(self) -> None:
        """Pré-abre o WebSocket com o Gemini Live enquanto o Mestre ainda termina de falar o pedido."""
        if (
            not self.s.gemini_api_key
            or self.live is not None
            or self._preconnect_ws is not None
            or (self._preconnect_task is not None and not self._preconnect_task.done())
        ):
            return

        async def _open() -> None:
            from minerva_voice.live import open_live_session

            try:
                ws, ms = await open_live_session(self, self.s, timeout=8.0)
                self._preconnect_ws = ws
                self._preconnect_at = time.monotonic()
                self.log('debug', f'Pré-conexão Gemini Live pronta em {ms} ms.')
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.log('debug', f'Pré-conexão ignorada ({type(exc).__name__}); abrirá normal.')

        self._preconnect_task = asyncio.create_task(_open())

    async def _take_preconnect(self):
        task, self._preconnect_task = self._preconnect_task, None
        if task is not None:
            if not task.done():
                with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError, Exception):
                    await asyncio.wait_for(task, timeout=4.0)
            else:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        ws, self._preconnect_ws = self._preconnect_ws, None
        self._preconnect_at = 0.0
        if ws is not None:
            closed = bool(getattr(ws, 'closed', False)) or getattr(ws, 'close_code', None) is not None
            if closed:
                with contextlib.suppress(Exception):
                    await ws.close()
                return None
        return ws

    async def _cancel_preconnect(self) -> None:
        task, self._preconnect_task = self._preconnect_task, None
        await cancel_task(task, timeout=1.0)
        ws, self._preconnect_ws = self._preconnect_ws, None
        self._preconnect_at = 0.0
        if ws is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(), timeout=1.0)

    async def stop_live(self) -> None:
        asyncio.ensure_future(self.computer.release())  # conversa encerrada: o indicador sai junto
        self.voice_level = 0.0
        self._voice_level_at = 0.0
        await self._cancel_preconnect()
        live, self.live = self.live, None
        if live is not None:
            off_task = getattr(live, '_off_task', None)
            if off_task is not None and not off_task.done() and off_task is not asyncio.current_task():
                await cancel_task(off_task, timeout=0.5)
        task, self.live_task = self.live_task, None
        await cancel_task(task, timeout=2.0)

    async def _play_chime(self, *, down: bool = False) -> None:
        with contextlib.suppress(asyncio.TimeoutError, Exception):
            await asyncio.wait_for(self.player.play(chime(down=down), 24000), timeout=1.2)

    async def _listen_live(self) -> None:
        from minerva_voice import live as live_mod

        if self.state == 'starting' and self.live_task is not None and not self.live_task.done():
            return  # já há uma conexão em andamento

        if self.live is not None and self.live.ws is not None:
            await self.live._end_playback(cancel=True)  # toque no atalho = interromper e ouvir
            await self.mic.start()
            self.set_state('listening')
            return

        async def failed(msg: str) -> None:
            self.log('error', f'Gemini Live falhou ({msg}).')
            net_err = 'gaierror' in msg or 'Name resolution' in msg
            user_msg = (
                'A Minerva está sem conexão agora. Tente de novo em instantes.'
                if net_err
                else 'A Minerva está com problemas no momento. Tente de novo em instantes.'
            )
            self.emit({'t': 'error', 'msg': user_msg})
            self.live_task = None
            await self.mic.stop()
            await (self.standby() if self.s.wake else self.pause())

        gen = self._listen_gen
        await self.mic.start()
        self.set_state('starting', 'Conectando…')
        pre_ws = await self._take_preconnect()
        if gen != self._listen_gen:
            if pre_ws is not None:
                with contextlib.suppress(Exception):
                    await pre_ws.close()
            return
        coro = (
            live_mod.run_live(self, self.mic, self.s, failed, pre_ws=pre_ws)
            if pre_ws is not None
            else live_mod.run_live(self, self.mic, self.s, failed)
        )
        self.live_task = asyncio.create_task(coro)

    async def _listen_unlocked(self, *, allow_no_mic: bool = False) -> None:
        self._listen_gen += 1
        await self._stop_wake()
        self.last_activity = time.monotonic()
        if not self.s.gemini_api_key:
            self.log('error', 'Sem chave do Google cadastrada na Minerva: o Gemini Live não pode abrir.')
            self.emit({'t': 'error', 'msg': 'Cadastre a chave do Google (Gemini) na Minerva para conversar.'})
            self.set_state('idle')
            return
        if (
            not allow_no_mic
            and (self.live is None or self.live.ws is None)
            and hasattr(self.mic, 'check_available')
        ):
            ok, _, _ = await self.mic.check_available()
            if not ok:
                self.log('warn', 'Sem microfone conectado: não abrindo conversa por voz.')
                self.emit({'t': 'mic', 'ok': False})
                self.emit({'t': 'error', 'msg': 'Sem microfone conectado. Reconecte o microfone ou escreva, Mestre.'})
                if self.s.wake:
                    await self._standby_unlocked()
                else:
                    self.set_state('idle')
                return
        await self._listen_live()

    async def listen(self, *, allow_no_mic: bool = False) -> None:
        async with self._state_lock:
            await self._listen_unlocked(allow_no_mic=allow_no_mic)

    async def stop_mic(self) -> None:
        await self._stop_wake()
        await self.mic.stop()

    async def _pause_unlocked(self) -> None:
        self._listen_gen += 1
        self.voice_level = 0.0
        self._voice_level_at = 0.0
        await self.stop_live()
        await self.stop_mic()
        await self.player.stop()
        self.set_state('idle')

    async def pause(self) -> None:
        self._listen_gen += 1
        if self._preconnect_task is not None and not self._preconnect_task.done():
            self._preconnect_task.cancel()
        async with self._state_lock:
            await self._pause_unlocked()

    # -- espera: palavra de ativação ------------------------------------------------------
    async def _standby_unlocked(self, *, play_bye_chime: bool = False) -> None:
        """Microfone aberto só no computador, esperando ouvir "Minerva". Nada vai para a nuvem."""
        if not self.s.wake:
            await self._pause_unlocked()
            return
        self._listen_gen += 1
        gen = self._listen_gen
        was_active = self.state in ('listening', 'thinking', 'tool_call', 'speaking') or self.live_task is not None
        await self.stop_live()
        if play_bye_chime and was_active:
            await self._play_chime(down=True)
        await self.stop_mic()
        loaders = []
        need_vad = self.vad is None
        need_det = self.detector is None
        if need_vad:
            loaders.append(asyncio.to_thread(SileroVAD))
        if need_det:
            loaders.append(asyncio.to_thread(FastSpotter.create))
            loaders.append(asyncio.to_thread(VoicePrint.load))
        if loaders:
            loaded = await asyncio.gather(*loaders)
            idx = 0
            if need_vad:
                self.vad = loaded[idx]
                idx += 1
            if need_det:
                self.spotter, vp = loaded[idx], loaded[idx + 1]
                self.detector = WakeDetector(self.s.wake_model, self.s.wake_words)
                self.detector.voiceprint = vp
                if self.spotter is None:
                    # Sem Vosk instalado: o Whisper precisa ficar aquecido em espera
                    await asyncio.to_thread(self.detector.warm)
                if vp is not None:
                    self.log('info', f'Perfil de voz do Mestre: {len(vp.templates)} gravações do nome.')
                if self.spotter:
                    modo = 'palavra isolada' if self.s.wake_isolated_only else 'nome + pedido'
                    gate = ' + filtro de voz' if self.s.wake_speaker_gate else ' (liberal, sem trava de voz)'
                    self.log('info', f'Palavra de ativação: Vosk em tempo real · {modo}{gate}')
                else:
                    self.log('info', 'Palavra de ativação: Whisper (Vosk não instalado)')
        if gen != self._listen_gen:
            return
        self.vad.reset()
        await self.mic.start()
        self.wake_task = asyncio.create_task(self._wake_loop())
        self.wake_task.add_done_callback(self._wake_ended)
        self.set_state('standby')

    async def standby(self, *, play_bye_chime: bool = False) -> None:
        self._listen_gen += 1
        if self._preconnect_task is not None and not self._preconnect_task.done():
            self._preconnect_task.cancel()
        async with self._state_lock:
            await self._standby_unlocked(play_bye_chime=play_bye_chime)

    def _wake_ended(self, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            self.log('error', f'A escuta do nome parou com erro: {task.exception()!r}')

    async def _health_loop(self) -> None:
        """Vigia: mantém a escuta em espera rodando, limpa pré-conexão vencida e libera Whisper ocioso."""
        while True:
            await asyncio.sleep(2)
            self._idle_tick += 1
            # O systemd reinicia o processo se o loop travar ou o arranque não concluir.
            addr = os.getenv('NOTIFY_SOCKET')
            if addr and os.getenv('WATCHDOG_USEC') and self._idle_tick % 4 == 1:
                if self.state != 'starting' or time.monotonic() - self._state_since < 45:
                    with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                        sock.setblocking(False)
                        sock.sendto(b'WATCHDOG=1', ('\0' + addr[1:]) if addr.startswith('@') else addr)
            if self._preconnect_ws is not None and time.monotonic() - self._preconnect_at > 12.0:
                await self._cancel_preconnect()
            if (
                self._idle_tick % 15 == 0
                and self.state == 'standby'
                and self.spotter is not None
                and self.detector is not None
                and hasattr(self.detector, 'unload_if_idle')
            ):
                if await asyncio.to_thread(self.detector.unload_if_idle, 1800.0):
                    self.log('debug', 'Whisper ocioso descarregado da memória.')
            if self._waking and self.state == 'standby' and time.monotonic() - self._waking_at > 60:
                self.log('error', 'Ouviu o nome mas a conversa não abriu: voltando a escutar.')
                self._waking = False
            task = self.wake_task
            if (self.s.wake and self.state == 'standby' and not self._mic_retry and not self._waking
                    and not self._state_lock.locked() and (task is None or task.done())):
                self.log('error', 'A escuta do nome tinha parado: religando.')
                with contextlib.suppress(Exception):
                    await self.standby()

    async def _stop_wake(self) -> None:
        task, self.wake_task = self.wake_task, None
        await cancel_task(task, timeout=1.5)

    async def _wake_loop(self) -> None:
        """Espera pelo nome, em três camadas, sem travar a leitura do microfone:
        1. Vosk em tempo real (gramática rígida + AGC) reconhece "Minerva" → orbe na hora;
        2. Vosk solto acha que ouviu → Whisper confere em segundo plano sem pausar a captura;
        3. silêncio/ruído curto descartado pelo VAD zera o Vosk e não gasta processador."""
        seg = Segmenter(threshold=self.s.vad_threshold, silence_ms=BASE_SILENCE_MS, min_speech_ms=180, max_utterance_s=8)
        pregain = AdaptivePreGain()
        use_pregain = isinstance(self.vad, SileroVAD)
        speaker_gate = bool(getattr(self.s, 'wake_speaker_gate', False))
        isolated_only = bool(getattr(self.s, 'wake_isolated_only', True))
        probe: asyncio.Task | None = None  # conferência em andamento em fala longa sem pausa
        probed_s = 0.0  # quanto do começo da fala já foi (ou está sendo) conferido
        rush_at: float | None = None  # o Vosk achou que ouviu: conferir com o Whisper em fala contínua
        suspect = False  # nesta fala, o Vosk deu sinal (ou não há Vosk): o Whisper pode conferir
        checks = 0  # conferências do Whisper nesta fala (com o Vosk, no máximo 1 no meio)
        spotter = self.spotter
        if spotter is not None:
            spotter.reset()  # a fala da última ativação não pode "gastar" o aviso da próxima
        early: tuple[str | None, float] | None = None  # (resto já ouvido, segundos conferidos) depois do nome
        voice: asyncio.Task | None = None  # comparação com o perfil de voz do Mestre (descarta fala alheia)
        strong_voice: asyncio.Task | None = None  # dupla confirmação de voz para Vosk 'strong'
        strong_seen = 0.0
        was_strong = False
        voiced = 0  # comparações já feitas nesta fala (aos 0,9 s e aos 1,3 s)
        voice_rejected = False  # perfil de voz descartou claramente outra pessoa: dispensa Whisper
        voiced_after_wake = 0
        read_task: asyncio.Task | None = None
        bg_verify: asyncio.Task | None = None
        bg_pending: tuple[np.ndarray, bool, bool, float, bool, bool] | None = None

        def _spot_push(f: np.ndarray) -> str:
            if not use_pregain:
                return spotter.push(f)
            try:
                return spotter.push(f, noise_floor=pregain.noise_floor)
            except TypeError:
                return spotter.push(f)

        def _vp_eval(vp_obj, audio_chunk: np.ndarray) -> tuple[float, float | None]:
            sc = vp_obj.score(audio_chunk[:int(1.5 * MIC_RATE)])
            km = (
                vp_obj.keyword_margin(audio_chunk)
                if getattr(vp_obj, 'keyword_weights', None) is not None and hasattr(vp_obj, 'keyword_margin')
                else None
            )
            return sc, km

        def _strong_ok(vp_obj, sc: float, km: float | None, saw_conf: bool) -> bool:
            if vp_obj is None or saw_conf:
                return False
            strong_limit = getattr(vp_obj, 'strong_accept', vp_obj.accept)
            return sc < strong_limit or (sc < vp_obj.accept * 1.15 and km is not None and km >= 0.15)

        def _weak_rescue_ok(vp_obj, sc: float, km: float | None, saw_conf: bool) -> bool:
            if vp_obj is None or saw_conf or km is None:
                return False
            strong_limit = getattr(vp_obj, 'strong_accept', vp_obj.accept)
            return sc < strong_limit and km >= 0.45

        def _call_check(audio: np.ndarray, strict_verify: bool | None):
            if strict_verify is None:
                return self.detector.check(audio)
            try:
                return self.detector.check(audio, strict_verify=strict_verify)
            except TypeError:
                return self.detector.check(audio)

        def start_probe(audio: np.ndarray, strict_verify: bool | None = None) -> asyncio.Task:
            return asyncio.ensure_future(asyncio.to_thread(_call_check, audio, strict_verify))

        async def _verify_utterance(
            utt: np.ndarray,
            was_suspect: bool,
            saw_confusable: bool,
            dur: float,
            was_strong_utt: bool = False,
            saw_lead_utt: bool = False,
        ) -> tuple[bool, str, str, np.ndarray]:
            if isolated_only and dur > ISOLATED_MAX_S:
                return False, '', '', utt
            vp = self.detector.voiceprint if self.detector else None
            if not speaker_gate:
                # Modo liberal: o perfil de voz nunca bloqueia/descarta — só acelera quando confirma forte.
                if spotter is not None and (was_strong_utt or was_suspect) and vp is not None:
                    score, km = await asyncio.to_thread(_vp_eval, vp, utt)
                    if was_strong_utt and _strong_ok(vp, score, km, saw_confusable):
                        return True, '', f'Minerva (Vosk + voz, {score:.2f})', utt
                    if not was_strong_utt and was_suspect and _weak_rescue_ok(vp, score, km, saw_confusable):
                        return True, '', f'Minerva (Vosk + perfil + classificador, {score:.2f})', utt
                if spotter is None or was_strong_utt or was_suspect:
                    strict_arg = True if (spotter is not None and (was_strong_utt or saw_confusable)) else False
                    if spotter is None:
                        strict_arg = None
                    ok, rest, heard = await asyncio.to_thread(_call_check, utt, strict_arg)
                    if not ok:
                        self.log('debug', f'Sem o nome: "{heard[:60]}"')
                        return False, '', '', utt
                    if isolated_only and rest.strip():
                        self.log('debug', f'Nome dentro de frase ignorado (modo isolado): "{heard[:60]}"')
                        return False, '', '', utt
                    return True, '' if isolated_only else rest, heard, utt
                if vp is not None and dur >= 0.45:
                    score = await asyncio.to_thread(vp.score, utt[:int(1.5 * MIC_RATE)])
                    if score < vp.accept:
                        ok, rest, heard = await asyncio.to_thread(_call_check, utt, True)
                        if ok and (not isolated_only or not rest.strip()):
                            return True, '' if isolated_only else rest, f'{heard} (sua voz, sem o Vosk)', utt
                        if ok and isolated_only:
                            self.log('debug', f'Nome dentro de frase ignorado (modo isolado): "{heard[:60]}"')
                        else:
                            self.log('debug', f'Parecia sua voz ({score:.2f}), mas sem o nome: "{heard[:60]}"')
                    else:
                        self.log('debug', f'Fala de {dur:.1f} s sem sinal do nome (voz {score:.2f})')
                return False, '', '', utt

            if spotter is not None and (was_strong_utt or was_suspect) and vp is not None:
                score, km = await asyncio.to_thread(_vp_eval, vp, utt)
                if was_strong_utt and _strong_ok(vp, score, km, saw_confusable):
                    return True, '', f'Minerva (Vosk + voz, {score:.2f})', utt
                if not was_strong_utt and was_suspect and _weak_rescue_ok(vp, score, km, saw_confusable):
                    return True, '', f'Minerva (Vosk + perfil + classificador, {score:.2f})', utt
                if (not was_strong_utt and was_suspect and 0.5 <= dur <= 1.8
                        and score < vp.accept and km is not None):
                    if km >= 0.65 and hasattr(self.detector, 'transcribe'):
                        # Resgate apenas do nome isolado. Não execute um comando inferido.
                        word = await asyncio.to_thread(self.detector.transcribe, utt)
                        if word.lower().strip(' .,!?…') == 'minerva' and 'minerva' in self.s.wake_words:
                            return True, '', 'Minerva (Vosk + perfil + classificador + Whisper)', utt
                if was_strong_utt and score >= vp.accept * 1.15:
                    saw_confusable = True  # exige confirmação sem dica pelo Whisper
                elif score >= vp.accept * 1.15 and not saw_lead_utt:
                    self.log('debug', f'Descartado pelo perfil de voz ({score:.2f}) sem Whisper')
                    return False, '', '', utt
            if spotter is None or was_strong_utt or was_suspect:
                strict_arg = True if (spotter is not None and (saw_confusable or vp is None)) else None
                ok, rest, heard = await asyncio.to_thread(_call_check, utt, strict_arg)
                if not ok:
                    self.log('debug', f'Sem o nome: "{heard[:60]}"')
                    return False, '', '', utt
                if isolated_only and rest.strip():
                    self.log('debug', f'Nome dentro de frase ignorado (modo isolado): "{heard[:60]}"')
                    return False, '', '', utt
                return True, '' if isolated_only else rest, heard, utt
            if vp is not None and dur >= 0.45:
                score = await asyncio.to_thread(vp.score, utt[:int(1.5 * MIC_RATE)])
                if score < vp.accept:
                    ok, rest, heard = await asyncio.to_thread(_call_check, utt, True)
                    if ok and (not isolated_only or not rest.strip()):
                        return True, '' if isolated_only else rest, f'{heard} (sua voz, sem o Vosk)', utt
                    self.log('debug', f'Parecia sua voz ({score:.2f}), mas sem o nome: "{heard[:60]}"')
                else:
                    self.log('debug', f'Fala de {dur:.1f} s sem sinal do nome (voz {score:.2f})')
            return False, '', '', utt

        def cancel_checks(*, include_bg: bool = False) -> None:
            nonlocal probe, voice, strong_voice, bg_verify, bg_pending
            if probe is not None:
                probe.cancel()
                probe = None
            if voice is not None:
                voice.cancel()
                voice = None
            if strong_voice is not None:
                strong_voice.cancel()
                strong_voice = None
            if include_bg:
                bg_pending = None
                if bg_verify is not None:
                    bg_verify.cancel()
                    bg_verify = None

        def trigger_early(rest_val: str | None, seen_val: float, label: str) -> None:
            nonlocal early, voiced_after_wake
            cancel_checks(include_bg=True)
            early = (rest_val, seen_val)
            self._announce_wake(label)
            seg.silence_ms = POST_WAKE_SILENCE_MS
            seg.max_utterance_s = seen_val + AFTER_NAME_S
            voiced_after_wake = 0

        try:
            while True:
                if read_task is None:
                    read_task = asyncio.create_task(self.mic.read())
                if bg_verify is None:
                    frame = await read_task
                    read_task = None
                else:
                    done, _ = await asyncio.wait({read_task, bg_verify}, return_when=asyncio.FIRST_COMPLETED)
                    if bg_verify in done:
                        v_task, bg_verify = bg_verify, None
                        ok, rest, heard, checked_utt = (False, '', '', None)
                        if not v_task.cancelled() and v_task.exception() is None:
                            ok, rest, heard, checked_utt = v_task.result()
                        elif not v_task.cancelled():
                            self.log('warn', f'Falha na verificação local: {type(v_task.exception()).__name__}')
                        if ok and early is None and checked_utt is not None:
                            self._announce_wake(heard)
                            self._waking = True
                            self._waking_at = time.monotonic()
                            self.wake_task = None
                            if isolated_only:
                                asyncio.ensure_future(
                                    self.wake('', None, announced=True)
                                ).add_done_callback(self._wake_failed)
                            else:
                                has_trailing = bool(rest.strip()) or (len(checked_utt) / MIC_RATE > MAX_WAKE_AUDIO_S)
                                asyncio.ensure_future(
                                    self.wake(rest, checked_utt if has_trailing else None, announced=True)
                                ).add_done_callback(self._wake_failed)
                            return
                        if bg_pending is not None:
                            bg_verify = asyncio.create_task(_verify_utterance(*bg_pending))
                            bg_pending = None
                    if read_task not in done:
                        continue
                    frame = read_task.result()
                    read_task = None

                if frame is None:
                    cancel_checks(include_bg=True)
                    if getattr(self.mic, 'reopening', False):
                        self.mic.reopening = False
                        self._mic_fails = 0
                        if self.wake_task is asyncio.current_task():
                            await self.mic.stop()
                            await asyncio.sleep(0.05)
                            self.vad.reset()
                            pregain.reset()
                            seg.reset()
                            seg.silence_ms = BASE_SILENCE_MS
                            seg.max_utterance_s = 8
                            if spotter is not None:
                                spotter.reset()
                            early = None
                            suspect = False
                            rush_at = None
                            checks = 0
                            probed_s = 0.0
                            strong_seen = 0.0
                            was_strong = False
                            voiced = 0
                            voice_rejected = False
                            voiced_after_wake = 0
                            await self.mic.start()
                            if self._mic_down:
                                self._mic_down = False
                                self.log('info', f'Microfone de volta ({await self.mic.describe()}).')
                                self.emit({'t': 'mic', 'ok': True})
                            continue
                        return
                    if self.wake_task is asyncio.current_task():  # o microfone caiu sozinho: tenta de novo
                        self._mic_retry = True  # antes de tudo: o vigia não religa em paralelo
                        self.wake_task = None
                        await self.mic.stop()
                        self._mic_fails += 1
                        wait = 0.5 if self._mic_fails == 1 else 2.0
                        stalled, self.mic.stalled = self.mic.stalled, False
                        if stalled:
                            self.log('info', 'O microfone parou de mandar áudio (suspensão ou troca de aparelho?): reabrindo.')
                        elif not self._mic_down:
                            self._mic_down = True
                            desc = await self.mic.describe() if hasattr(self.mic, 'describe') else 'microfone'
                            self.log('error', f'Sem microfone ({desc} não abre); '
                                              'volto a ouvir sozinha assim que ele voltar.')
                            self.emit({'t': 'mic', 'ok': False})
                        gen = self._listen_gen
                        self._mic_wake_event.clear()
                        sleep_t = asyncio.create_task(asyncio.sleep(wait))
                        ev_t = asyncio.create_task(self._mic_wake_event.wait())
                        try:
                            await asyncio.wait({sleep_t, ev_t}, return_when=asyncio.FIRST_COMPLETED)
                        finally:
                            await cancel_task(sleep_t, timeout=0.5)
                            await cancel_task(ev_t, timeout=0.5)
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
                was_in_speech = seg.in_speech
                vad_frame = pregain.apply(frame) if use_pregain else frame
                prob = self.vad(vad_frame)
                if use_pregain and not was_in_speech and prob < 0.25:
                    pregain.observe_noise(frame)
                utterance = seg.push(frame, prob)
                if early is not None and utterance is None and prob >= self.s.vad_threshold:
                    voiced_after_wake += 1
                if spotter is not None and early is None:
                    hint = ''
                    if not was_in_speech and seg.in_speech:
                        spotter.reset()
                        for pf in seg._frames:
                            h = _spot_push(pf)
                            if h == 'strong':
                                hint = 'strong'
                                break
                            if h == 'weak':
                                hint = 'weak'
                    elif was_in_speech and seg.in_speech:
                        hint = _spot_push(frame)
                    elif was_in_speech and utterance is not None:
                        hint = _spot_push(frame)
                        if hint != 'strong' and hasattr(spotter, 'finish'):
                            fin = spotter.finish()
                            if fin == 'strong' or (fin == 'weak' and not hint):
                                hint = fin
                    elif was_in_speech and not seg.in_speech:
                        # Ruído curto descartado pelo VAD: zera spotter e suspeitas na hora.
                        spotter.reset()
                        suspect = False
                        rush_at = None
                        checks = 0
                        probed_s = 0.0
                        strong_seen = 0.0
                        was_strong = False
                        voiced = 0
                        voice_rejected = False
                        cancel_checks()

                    if hint == 'strong':
                        seen = seg.speech_s if seg.in_speech else (len(utterance) / MIC_RATE if utterance is not None else 0.0)
                        has_trail = bool(getattr(spotter, 'has_trailing', False))
                        vp = self.detector.voiceprint if self.detector else None
                        if isolated_only:
                            if has_trail or seen > ISOLATED_MAX_S:
                                self.log('debug', f'Vosk forte ignorado (frase longa/com resto, {seen:.1f} s)')
                            elif not speaker_gate or vp is None:
                                # Espera o segmento fechar naturalmente (BASE_SILENCE_MS) para confirmar silêncio final.
                                was_strong = True
                                voice_rejected = False
                                strong_seen = seen
                            else:
                                was_strong = True
                                voice_rejected = False
                                strong_seen = seen
                                suspect = True
                                rush_at = max(2.2, seen + 0.4)
                                if utterance is None:
                                    if voice is not None:
                                        voice.cancel()
                                        voice = None
                                    if strong_voice is None:
                                        strong_voice = asyncio.ensure_future(asyncio.to_thread(_vp_eval, vp, seg.partial(1.5)))
                        elif not speaker_gate or vp is None:
                            trigger_early(None, seen, 'Minerva (Vosk)')
                        else:
                            was_strong = True
                            voice_rejected = False
                            strong_seen = seen
                            suspect = True
                            rush_at = max(2.2, seen + 0.4)
                            if utterance is None:
                                if voice is not None:
                                    voice.cancel()
                                    voice = None
                                if strong_voice is None:
                                    strong_voice = asyncio.ensure_future(asyncio.to_thread(_vp_eval, vp, seg.partial(1.5)))
                    elif hint == 'weak' and not suspect:
                        suspect = True
                        base_s = seg.speech_s if seg.in_speech else (len(utterance) / MIC_RATE if utterance is not None else 0.0)
                        rush_at = max(2.2, base_s + 0.4)  # em fala contínua longa, o Whisper confere sem esperar o fim

                vp = self.detector.voiceprint if self.detector else None
                if early is None and speaker_gate and strong_voice is not None and strong_voice.done():
                    sv_res = strong_voice.result() if not strong_voice.cancelled() and strong_voice.exception() is None else (99.0, None)
                    score, km = sv_res if isinstance(sv_res, tuple) else (sv_res, None)
                    strong_voice = None
                    saw_confusable_now = bool(getattr(spotter, 'saw_confusable', False)) if spotter is not None else False
                    if _strong_ok(vp, score, km, saw_confusable_now):
                        trigger_early(None, strong_seen, f'Minerva (Vosk + voz, {score:.2f})')
                    elif vp is not None and score >= vp.accept * 1.15:
                        self.log('debug', f'Vosk forte, perfil distante ({score:.2f}): confirmar sem dica')
                        voice_rejected = False
                    else:
                        self.log('debug', f'Vosk "strong" na faixa limítrofe ({score:.2f}): conferindo com Whisper')

                if (early is None and speaker_gate and vp is not None and suspect and not was_strong
                        and strong_voice is None and voice is None and voiced < 2
                        and seg.speech_s >= (0.9, 1.3)[voiced]):
                    # o Vosk desconfiou: compara o começo com o jeito do Mestre (descarta voz alheia sem gastar Whisper)
                    voiced += 1
                    voice = asyncio.ensure_future(asyncio.to_thread(vp.score, seg.partial(1.5)))
                if early is None and speaker_gate and voice is not None and voice.done():
                    score = voice.result() if not voice.cancelled() and voice.exception() is None else 99.0
                    voice = None
                    saw_lead_now = bool(getattr(spotter, 'saw_lead', False)) if spotter is not None else False
                    if vp is not None and score >= vp.accept * 1.15 and not saw_lead_now:
                        voice_rejected = True

                if early is None and probe is not None and probe.done():
                    ok, rest, heard = probe.result() if not probe.cancelled() else (False, '', '')
                    probe = None
                    if ok:
                        if isolated_only and rest.strip():
                            self.log('debug', f'Nome dentro de frase ignorado (modo isolado): "{heard[:60]}"')
                        else:
                            trigger_early('' if isolated_only else rest, probed_s, heard)

                if utterance is None:
                    speech = seg.speech_s
                    rush = rush_at is not None and speech >= rush_at
                    if (
                        early is None and not isolated_only and probe is None and probed_s < MAX_WAKE_AUDIO_S
                        and ((spotter is None and speech >= 1.0 and speech - probed_s >= 0.4)
                             or (spotter is not None and suspect and checks == 0 and rush and bg_verify is None and not voice_rejected))
                    ):
                        rush_at = None
                        checks += 1
                        probed_s = min(speech, MAX_WAKE_AUDIO_S)
                        strict_arg = (
                            True
                            if (spotter is not None and (was_strong or getattr(spotter, 'saw_confusable', False) or (speaker_gate and vp is None)))
                            else (False if (spotter is not None and not speaker_gate) else None)
                        )
                        probe = start_probe(seg.partial(probed_s), strict_arg)
                    continue

                # a fala terminou
                dur = len(utterance) / MIC_RATE
                rush_at = None
                was_suspect, suspect = suspect, False
                utterance_was_strong, was_strong = was_strong, False
                strong_seen = 0.0
                saw_confusable = bool(getattr(spotter, 'saw_confusable', False)) if spotter is not None else False
                utterance_saw_lead = bool(getattr(spotter, 'saw_lead', False)) if spotter is not None else False
                utterance_has_trailing = bool(getattr(spotter, 'has_trailing', False)) if spotter is not None else False
                was_rejected = speaker_gate and voice_rejected and not utterance_was_strong
                voiced = 0
                if voice is not None:
                    voice.cancel()
                    voice = None
                if strong_voice is not None:
                    if (
                        speaker_gate
                        and strong_voice.done()
                        and not strong_voice.cancelled()
                        and strong_voice.exception() is None
                        and early is None
                    ):
                        sv_res = strong_voice.result()
                        sv_score, sv_km = sv_res if isinstance(sv_res, tuple) else (sv_res, None)
                        if _strong_ok(vp, sv_score, sv_km, saw_confusable):
                            if not isolated_only or (dur <= ISOLATED_MAX_S and not utterance_has_trailing):
                                early = (None, seg.speech_s)
                                self._announce_wake(f'Minerva (Vosk + voz, {sv_score:.2f})')
                        elif vp is not None and sv_score >= vp.accept * 1.15:
                            saw_confusable = True
                    else:
                        strong_voice.cancel()
                    strong_voice = None
                voice_rejected = False
                checks = 0
                if spotter is not None:
                    spotter.reset()
                if early is None and spotter is not None:
                    if utterance_was_strong:
                        if isolated_only and (dur > ISOLATED_MAX_S or utterance_has_trailing):
                            self.log('debug', f'Vosk forte descartado (frase longa/com resto, {dur:.1f} s)')
                            utterance_was_strong = False
                            was_suspect = False
                        elif not speaker_gate:
                            early = (None, dur)
                            self._announce_wake('Minerva (Vosk)')
                        elif vp is not None and not saw_confusable:
                            sv_score, sv_km = await asyncio.to_thread(_vp_eval, vp, utterance)
                            if _strong_ok(vp, sv_score, sv_km, saw_confusable):
                                early = (None, dur)
                                self._announce_wake(f'Minerva (Vosk + voz, {sv_score:.2f})')
                            elif sv_score >= vp.accept * 1.15:
                                saw_confusable = True
                    elif (
                        was_suspect
                        and not was_rejected
                        and not saw_confusable
                        and (not isolated_only or dur <= ISOLATED_MAX_S)
                        and vp is not None
                        and getattr(vp, 'keyword_weights', None) is not None
                    ):
                        sv_score, sv_km = await asyncio.to_thread(_vp_eval, vp, utterance)
                        if _weak_rescue_ok(vp, sv_score, sv_km, saw_confusable):
                            early = (None, dur)
                            self._announce_wake(f'Minerva (Vosk + perfil + classificador, {sv_score:.2f})')
                if early is None:
                    if probe is not None and probe.done():
                        ok, rest, heard = probe.result() if not probe.cancelled() else (False, '', '')
                        probe = None
                        if ok and not was_rejected and (not isolated_only or not rest.strip()):
                            early = ('' if isolated_only else rest, probed_s)
                            self._announce_wake(heard)
                    elif probe is not None:
                        # A conferência parcial ainda está rodando em cima de trecho incompleto:
                        # cancela e faz a conferência da fala inteira sem travar a leitura do microfone.
                        probe.cancel()
                        probe = None
                    too_long_iso = isolated_only and dur > ISOLATED_MAX_S
                    if early is None and not too_long_iso and not was_rejected and (
                        (spotter is None or utterance_was_strong or was_suspect)
                        or (not was_suspect and vp is not None and dur >= 0.45)
                    ):
                        item = (utterance, was_suspect, saw_confusable, dur, utterance_was_strong, utterance_saw_lead)
                        if bg_verify is None:
                            bg_verify = asyncio.create_task(_verify_utterance(*item))
                        elif bg_pending is None or (int(item[4]), int(item[1])) >= (
                            int(bg_pending[4]), int(bg_pending[1])
                        ):
                            # Não deixe uma fala casual apagar uma chamada forte na fila.
                            bg_pending = item
                if early is None:
                    probed_s = 0.0
                    voiced_after_wake = 0
                    seg.silence_ms = BASE_SILENCE_MS
                    seg.max_utterance_s = 8
                    continue
                rest, seen_s = early
                self._waking = True  # até a conversa abrir, o vigia não religa a escuta
                self._waking_at = time.monotonic()
                self.wake_task = None
                if isolated_only:
                    asyncio.ensure_future(
                        self.wake('', None, announced=True)
                    ).add_done_callback(self._wake_failed)
                else:
                    # só manda ao Groq STT se houver pedido após o nome (chamar só "Minerva" pula o STT e abre já)
                    has_trailing_speech = (
                        (voiced_after_wake * seg.frame_ms >= 300)
                        or (rest is not None and bool(rest.strip()))
                        or (dur > seen_s + (POST_WAKE_SILENCE_MS / 1000.0) + 0.45)
                    )
                    asyncio.ensure_future(
                        self.wake(rest or '', utterance if has_trailing_speech else None, announced=True)
                    ).add_done_callback(self._wake_failed)
                return
        finally:
            cancel_checks(include_bg=True)
            await cancel_task(read_task, timeout=0.5)

    def _wake_failed(self, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            self.log('error', f'Ouviu o nome, mas falhou ao abrir a conversa: {task.exception()!r}')

    def _announce_wake(self, heard: str) -> None:
        """Ouviu o nome: o orbe aparece, toca o aviso e já pré-abre o Gemini Live em paralelo."""
        self.log('info', f'Ativada por voz: "{heard}"')
        self.emit({'t': 'wake', 'request': ''})
        self._start_preconnect()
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
                    if len(text.split()) <= 2:
                        request = ''  # só disse o nome e o STT ouviu parecido ("Minha."): só atende
                    else:
                        request = text  # o nome sumiu na transcrição boa: usa a frase inteira
            except Exception as exc:
                self.log('warn', f'Transcrição do pedido falhou ({type(exc).__name__}); usando a local.')
                if self.detector is not None:
                    _, local, _ = await asyncio.to_thread(self.detector.check, audio, 30.0)
                    request = local or request
        elif audio is not None and self.detector is not None and not request:
            _, request, _ = await asyncio.to_thread(self.detector.check, audio, 30.0)  # sem STT na nuvem
        if request:
            self.emit({'t':'transcript','role':'user','text':request,'partial':True})
        if request and is_off_command(request):
            await self.switch_off()
        elif request:
            await self.command({'cmd': 'text', 'text': request})
        else:
            await self.listen()

    async def switch_off(self) -> None:
        """"Minerva, desligue" / "Encerre-se": encerra tudo na hora (conversa, sessão com o Google, cartão)
        e volta a esperar o nome tocando o som de encerramento. Dizer "Minerva" de novo a chama na hora."""
        self._listen_gen += 1
        if self._preconnect_task is not None and not self._preconnect_task.done():
            self._preconnect_task.cancel()
        async with self._state_lock:
            await self.stop_live()
            self.log('info', 'Encerrada por voz; diga "Minerva" para chamar de novo.')
            self.emit({'t': 'bye'})
            await self._play_chime(down=True)
            if self.s.wake:
                await self._standby_unlocked()
            else:
                await self._pause_unlocked()

    async def _idle_loop(self) -> None:
        """Sem conversa por um tempo, volta para a espera (e fecha a sessão com o Google)."""
        while True:
            await asyncio.sleep(1)
            if (
                self.s.wake
                and self.audio_mode == 'local'
                and self.state == 'listening'
                and time.monotonic() - self.last_activity > self.s.conversation_idle_s
            ):
                self.log('info', 'Sem conversa: de volta à espera.')
                await self.standby(play_bye_chime=True)

    async def interrupt(self) -> None:
        async with self._state_lock:
            if self.live is not None:
                await self.live._end_playback(cancel=True)
            await self.player.stop()
            self.log('info', 'Interrompido.')
            await self._listen_unlocked()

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
        async def _load_briefing() -> None:
            if await self.brain.load_briefing():
                self.log('info', 'Briefing do dia carregado.')

        async def _warm_memory() -> None:
            try:
                stats = await asyncio.to_thread(memory.reindex_vault)
                recent = await asyncio.to_thread(memory.list_voice_chats, limit=1, only_voice=True)
                if recent and (time.time() - recent[0]['updated_at']) < 4 * 3600:
                    self.active_chat_id = recent[0]['id']
                    self.active_chat_title = recent[0]['title']
                    turns = await asyncio.to_thread(memory.load_chat_turns, self.active_chat_id, limit=20)
                    for t in turns:
                        self.transcript.append({'role': t['role'], 'text': t['text']})
                if stats.get('updated'):
                    self.log('info', f'Memória/Obsidian: {stats["files_total"]} notas ({stats["updated"]} atualizadas).')
            except Exception as exc:
                self.log('debug', f'Aquecimento de memória ignorado ({type(exc).__name__}).')

        asyncio.ensure_future(_load_briefing())
        asyncio.ensure_future(_warm_memory())
        asyncio.ensure_future(self.brain.warm())  # 1ª pergunta não paga o arranque do OpenJarvis
        asyncio.ensure_future(asyncio.to_thread(actions.app_inventory))  # catálogo pronto em memória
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
            asyncio.create_task(self.audio_watcher.run()),
        ]
        try:
            await self.stopping.wait()
        finally:
            await self.audio_watcher.stop()
            for task in background:
                task.cancel()
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError, Exception):
                await asyncio.wait_for(asyncio.gather(*background, return_exceptions=True), timeout=0.5)
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(self.stop_live(), timeout=1.5)
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(self.stop_mic(), timeout=1.5)
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(self.player.stop(), timeout=1.0)
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(self.computer.close(), timeout=1.5)
            self.server.close()
            for writer in list(self.clients):
                writer.close()
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
