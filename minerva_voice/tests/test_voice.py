"""Testes do pipeline sem hardware: microfone, VAD, LLM e TTS falsos.

  python -m pytest minerva_voice/tests -q      (com o venv do Minerva-Assistente)
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))

from minerva_voice.audio import FRAME, analyze  # noqa: E402
from minerva_voice.brain import SentenceSplitter, speakable  # noqa: E402
from minerva_voice.config import Settings  # noqa: E402
from minerva_voice.daemon import VoiceDaemon  # noqa: E402
from minerva_voice.vad import Segmenter  # noqa: E402


# -- peças puras -------------------------------------------------------------------
def test_segmenter_returns_one_utterance_after_silence():
    seg = Segmenter(threshold=0.5, silence_ms=320, min_speech_ms=200)
    frame = np.zeros(FRAME, dtype=np.float32)
    probs = [0.0] * 5 + [0.9] * 20 + [0.0] * 12
    out = [seg.push(frame, p) for p in probs]
    utterances = [u for u in out if u is not None]
    assert len(utterances) == 1
    # pré-rolagem (5 quadros de silêncio antes) + 20 de fala + ~10 de silêncio final
    assert 30 * FRAME <= utterances[0].size <= 37 * FRAME


def test_segmenter_drops_clicks_shorter_than_min_speech():
    seg = Segmenter(threshold=0.5, silence_ms=320, min_speech_ms=300)
    frame = np.zeros(FRAME, dtype=np.float32)
    out = [seg.push(frame, p) for p in [0.9, 0.9] + [0.0] * 15]
    assert all(u is None for u in out)
    assert not seg.in_speech


def test_sentence_splitter_streams_sentences_and_merges_short_ones():
    sp = SentenceSplitter(min_chars=20)
    got = []
    for chunk in ['Claro, Mestre. ', 'Abri o Spotify e coloquei ', 'a sua playlist. Mais algo?']:
        got += sp.feed(chunk)
    got += sp.flush()
    assert got == ['Claro, Mestre. Abri o Spotify e coloquei a sua playlist.', 'Mais algo?']


def test_speakable_strips_markdown_and_links():
    assert speakable('**Pronto!** Veja [o site](https://x.y) em `código`.') == 'Pronto! Veja o site em código.'


def test_analyze_silence_and_tone():
    level, bins = analyze(np.zeros(512, dtype=np.float32), 16000)
    assert level == 0 and len(bins) == 16
    tone = (0.5 * np.sin(2 * np.pi * 440 * np.arange(512) / 16000)).astype(np.float32)
    level, bins = analyze(tone, 16000)
    assert level > 0.5 and max(bins) > 0.5


def test_ipc_mode_arg_and_paths():
    from minerva_ipc import mode_path, parse_mode_arg

    assert parse_mode_arg(['--mode=voice', '-x']) == ('voice', ['-x'])
    assert parse_mode_arg(['--mode', 'dev']) == ('dev', [])
    assert parse_mode_arg(['--mode=hack']) == (None, [])
    assert (mode_path('voice'), mode_path('dev'), mode_path(None)) == ('/voice', '/dev', '/')


# -- máquina de estados com dublês ---------------------------------------------------
class FakeMic:
    def __init__(self):
        self.open = False
        self.starts = 0
        self.queue: asyncio.Queue = asyncio.Queue()

    async def start(self):
        while not self.queue.empty():  # um stream novo não herda quadros do anterior
            self.queue.get_nowait()
        self.open = True
        self.starts += 1

    async def read(self):
        if not self.open:
            return None
        return await self.queue.get()

    async def stop(self):
        self.open = False
        self.queue.put_nowait(None)


class FakePlayer:
    def __init__(self, delay=0.0):
        self.played = []
        self.delay = delay

    async def play(self, audio, rate):
        self.played.append(audio.size)
        await asyncio.sleep(self.delay)

    async def play_stream(self, chunks, on_start=None):
        started = False
        async for audio, rate in chunks:
            if not started and on_start:
                on_start()
                started = True
            await self.play(audio, rate)

    async def stop(self):
        pass


class FakeVAD:
    def reset(self):
        pass

    def __call__(self, frame):
        return float(frame[0])  # o teste codifica a probabilidade no 1º valor


class FakeBrain:
    briefing = ''

    def __init__(self, reply='Olá, Mestre. Tudo certo por aqui, pode falar.', tool=None):
        self.reply, self.tool = reply, tool
        self.asked = []

    async def ask(self, text):
        self.asked.append(text)
        if self.tool:
            yield {'type': 'tool', 'name': self.tool}
        for word in self.reply.split(' '):
            yield {'type': 'delta', 'text': word + ' '}

    def remember(self, text, reply):
        pass

    async def warm(self):
        pass

    async def load_briefing(self):
        return False

    async def alive(self):
        return True


class FakeTTS:
    backend = 'fake'

    def warm(self):
        pass

    async def synthesize(self, text):
        return np.ones(240, dtype=np.float32) * 0.1, 24000

    async def stream(self, text, stop=None):
        yield await self.synthesize(text)


class FakeSTT:
    backend = 'fake'

    async def transcribe(self, audio):
        return 'que horas são'


def make_daemon(**brain_kw):
    d = VoiceDaemon(Settings(silence_ms=96, min_speech_ms=64, quick_actions=False), vad=FakeVAD())
    d.mic, d.player, d.brain, d.tts, d.stt = FakeMic(), FakePlayer(), FakeBrain(**brain_kw), FakeTTS(), FakeSTT()
    states = []
    original = d.set_state

    def spy(state, detail=''):
        if state != d.state:
            states.append(state)
        original(state, detail)

    d.set_state = spy
    return d, states


async def wait_for(pred, timeout=2.0):
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError('timeout')
        await asyncio.sleep(0.005)


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 5))


def test_toggle_pauses_and_resumes_releasing_the_mic():
    async def go():
        d, states = make_daemon()
        await d.listen()
        assert d.state == 'listening' and d.mic.open
        await d.command({'cmd': 'toggle'})
        assert d.state == 'idle' and not d.mic.open
        await d.command({'cmd': 'toggle'})
        assert d.state == 'listening' and d.mic.open
        await d.stop_mic()

    run(go())


def test_spoken_turn_goes_listening_thinking_speaking_listening():
    async def go():
        d, states = make_daemon()
        await d.listen()
        speech = np.full(FRAME, 0.9, dtype=np.float32)
        silence = np.zeros(FRAME, dtype=np.float32)
        for frame in [speech] * 4 + [silence] * 6:
            d.mic.queue.put_nowait(frame)
        await wait_for(lambda: len(d.transcript) == 2 and d.state == 'listening')
        assert d.brain.asked == ['que horas são']
        assert states[:4] == ['listening', 'thinking', 'speaking', 'listening']
        assert d.player.played, 'deveria ter falado'
        assert d.mic.open and d.mic.starts == 2  # microfone fechado no turno e reaberto depois
        await d.stop_mic()

    run(go())


def test_tool_call_state_is_reported():
    async def go():
        d, states = make_daemon(tool='media_control')
        await d.command({'cmd': 'text', 'text': 'toca música'})
        await wait_for(lambda: d.state == 'listening' and len(d.transcript) == 2)
        assert 'tool_call' in states
        await d.stop_mic()

    run(go())


def test_toggle_while_speaking_interrupts_and_listens_again():
    async def go():
        d, states = make_daemon()
        d.player = FakePlayer(delay=5)  # fala "longa"
        await d.command({'cmd': 'text', 'text': 'conte uma história'})
        await wait_for(lambda: d.state == 'speaking')
        await d.command({'cmd': 'toggle'})
        assert d.state == 'listening' and d.mic.open
        assert d.turn_task is None
        await d.stop_mic()

    run(go())


def test_watchdog_stops_when_no_client_remains():
    async def go():
        d, _ = make_daemon()
        d.s.startup_grace_s = 0
        d.s.watchdog_s = 0.05
        d.last_client_at -= 1
        await asyncio.wait_for(d._watchdog(), 3)
        assert d.stopping.is_set()

    run(go())


@pytest.mark.parametrize('payload', [{'cmd': 'nada'}, {'cmd': 'text', 'text': '   '}, {'cmd': 'view', 'view': 'x'}])
def test_invalid_commands_are_ignored(payload):
    async def go():
        d, _ = make_daemon()
        await d.command(payload)
        assert d.state == 'starting' and d.view == 'orb'

    run(go())


def test_deliberate_mic_stop_is_not_reported_as_failure():
    async def go():
        d, _ = make_daemon()
        await d.listen()
        await d.command({'cmd': 'text', 'text': 'oi'})
        await wait_for(lambda: d.state == 'listening' and len(d.transcript) == 2)
        assert not [l for l in d.logs if l['level'] == 'error']
        await d.stop_mic()

    run(go())


def test_agent_tool_events_drive_tool_call_state_only_during_a_turn():
    async def go():
        d, states = make_daemon()
        d._on_agent_event({'type': 'tool_call_start', 'data': {'tool': 'media_control'}})
        assert d.state == 'starting'  # fora de turno: ignorado
        d.turn_task = asyncio.get_running_loop().create_future()
        d.state = 'thinking'
        d._on_agent_event({'type': 'tool_call_start', 'data': {'tool': 'media_control'}})
        assert (d.state, d.detail) == ('tool_call', 'media_control')
        d._on_agent_event({'type': 'tool_call_end', 'data': {'tool': 'media_control', 'success': True, 'latency': 0.12}})
        assert d.state == 'thinking'
        assert any('media_control: ok em 120 ms' in l['msg'] for l in d.logs)
        d.turn_task.cancel()

    run(go())


def test_quick_action_runs_without_asking_the_brain(monkeypatch):
    from minerva_voice import actions

    monkeypatch.setattr(actions, 'quick_intent', lambda text: 'Abrindo Firefox.' if 'firefox' in text else None)

    async def go():
        d, states = make_daemon()
        d.s.quick_actions = True
        await d.command({'cmd': 'text', 'text': 'abre o firefox'})
        await wait_for(lambda: d.state == 'listening' and len(d.transcript) == 2)
        assert d.brain.asked == []
        assert d.transcript[-1]['text'] == 'Abrindo Firefox.'
        assert d.player.played
        await d.stop_mic()

    run(go())


def test_open_intents_are_recognised(monkeypatch):
    from minerva_voice import actions

    launched = []
    monkeypatch.setattr(actions, '_spawn', launched.append)
    fake = [actions.App(id='org.kde.konsole.desktop', path='/x/konsole.desktop', name='Konsole', names=['konsole']),
            actions.App(id='firefox.desktop', path='/x/firefox.desktop', name='Firefox', names=['firefox'],
                        keywords=['navegador', 'internet'])]
    monkeypatch.setattr(actions, 'list_apps', lambda: fake)
    monkeypatch.setattr(actions, '_default_browser', lambda: 'firefox.desktop')
    assert actions.quick_intent('Minerva, abre o Firefox') == 'Abrindo Firefox.'
    assert actions.quick_intent('abre o terminal') == 'Abrindo Konsole.'
    assert actions.quick_intent('abre o navegador') == 'Abrindo Firefox.'
    assert actions.quick_intent('abre o youtube') == 'Abrindo Youtube.'
    assert actions.quick_intent('qual a previsão do tempo') is None
    assert actions.quick_intent('abre o firefox e pesquisa gatos') is None
    assert [a[0] for a in launched] == ['gtk-launch', 'gtk-launch', 'gtk-launch', 'xdg-open']


def test_wake_word_needs_the_name_at_the_start():
    from minerva_voice.wake import match

    assert match('Minerva, abre a calculadora.') == (True, 'abre a calculadora.')
    assert match('Minerva') == (True, '')
    assert match('Ei Minerva, que horas são?') == (True, 'que horas são?')
    assert match('Aminerva, toca música') == (True, 'toca música')
    assert match('Minerba, pausa') == (True, 'pausa')
    assert match('Menina, vem aqui!')[0] is False
    assert match('Minha mãe chegou cedo hoje.')[0] is False
    assert match('Eu estava falando da Minerva ontem')[0] is False
    assert match('')[0] is False
