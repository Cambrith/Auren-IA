"""Testes do pipeline sem hardware: microfone, VAD e Gemini Live falsos.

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

    async def warm(self):
        pass

    async def load_briefing(self):
        return False

    async def alive(self):
        return True


def make_daemon(key='teste'):
    d = VoiceDaemon(Settings(gemini_api_key=key), vad=FakeVAD())
    d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()

    async def fake_live():  # sessão do Gemini Live falsa: só abre o microfone e escuta
        await d.mic.start()
        d.set_state('listening')

    d._listen_live = fake_live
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


def test_without_google_key_it_says_so_instead_of_listening():
    async def go():
        d, _ = make_daemon(key='')
        await d.listen()
        assert d.state == 'idle' and not d.mic.open
        assert any('chave do Google' in l['msg'] for l in d.logs)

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


def test_open_app_finds_apps_by_name_and_keyword(monkeypatch):
    from minerva_voice import actions

    launched = []
    monkeypatch.setattr(actions, '_spawn', launched.append)
    fake = [actions.App(id='org.kde.konsole.desktop', path='/x/konsole.desktop', name='Konsole', names=['konsole']),
            actions.App(id='firefox.desktop', path='/x/firefox.desktop', name='Firefox', names=['firefox'],
                        keywords=['navegador', 'internet'])]
    monkeypatch.setattr(actions, 'list_apps', lambda: fake)
    monkeypatch.setattr(actions, '_default_browser', lambda: 'firefox.desktop')
    assert actions.open_app('Firefox') == 'Abrindo Firefox.'
    assert actions.open_app('terminal') == 'Abrindo Konsole.'
    assert actions.open_app('navegador') == 'Abrindo Firefox.'
    with pytest.raises(actions.ActionError):
        actions.open_app('previsão do tempo')
    assert [a[0] for a in launched] == ['gtk-launch', 'gtk-launch', 'gtk-launch']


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


def test_off_command_only_for_minerva_itself():
    from minerva_voice.wake import is_off_command

    for text in ('desligue.', 'Desliga.', 'pode desligar', 'desligue-se', 'Desative, por favor.', 'vai dormir'):
        assert is_off_command(text), text
    for text in ('desliga o computador', 'desligue a luz', 'que horas são?', ''):
        assert not is_off_command(text), text


def test_segmenter_exposes_the_speech_in_progress():
    import numpy as np
    from minerva_voice.vad import FRAME, Segmenter

    seg = Segmenter(threshold=0.5, silence_ms=300)
    for _ in range(40):
        seg.push(np.ones(FRAME, np.float32), 0.9)
    assert seg.in_speech and 1.2 < seg.speech_s < 1.6
    assert len(seg.partial(0.5)) <= int(0.5 * 16000) + FRAME


def test_minerva_desligue_ends_and_waits_for_the_name_again():
    async def go():
        d, states = make_daemon()
        d.s.wake = True
        events = []
        d.emit = events.append

        async def fake_standby():  # a espera de verdade carrega Whisper e Vosk
            await d.mic.start()
            d.set_state('standby')

        d.standby = fake_standby
        await d.mic.start()
        await d.wake('desligue.')
        assert d.state == 'standby' and d.mic.open  # segue ouvindo o nome
        assert {'t': 'bye'} in events  # o cartão some na hora
        await d.command({'cmd': 'listen'})  # chamada de novo: volta na hora
        assert d.state == 'listening' and d.mic.open

    run(go())


def _fake_player(monkeypatch):
    """Player sem paplay: registra o que seria tocado e quando."""
    import time as _t
    from minerva_voice.audio import Player

    player = Player(lambda *a: None)
    out: list = []

    async def ensure(rate):
        player.rate, player.proc = rate, type('P', (), {'returncode': None})()

    async def write(chunk, rate):
        out.append((_t.monotonic(), chunk.copy()))

    monkeypatch.setattr(player, '_ensure', ensure)
    monkeypatch.setattr(player, '_write', write)
    return player, out


def test_player_smooths_network_jitter_without_choppy_gaps(monkeypatch):
    import asyncio
    import numpy as np

    player, out = _fake_player(monkeypatch)
    rate = 24000
    tone = np.sin(np.arange(rate * 3) * 2 * np.pi * 220 / rate).astype(np.float32) * 0.5

    async def gemini():  # pedaços de 280 ms quase em tempo real, com uma parada de 0,35 s
        step = int(rate * 0.28)
        for k, i in enumerate(range(0, tone.size, step)):
            yield tone[i : i + step], rate
            await asyncio.sleep(0.27 if k != 3 else 0.62)

    asyncio.run(player.play_stream(gemini()))
    played = np.concatenate([c for _, c in out])
    assert played.size == tone.size  # nada perdido nem duplicado
    assert player.gaps <= 1  # no máximo uma pausa limpa, em vez de vários cortes
    # nenhum salto brusco entre amostras: sem estalo nas emendas nem nas pausas
    assert np.abs(np.diff(played)).max() < 0.1


def test_player_steady_stream_has_no_pause(monkeypatch):
    import asyncio
    import numpy as np

    player, out = _fake_player(monkeypatch)
    rate = 24000
    tone = np.sin(np.arange(rate * 2) * 2 * np.pi * 330 / rate).astype(np.float32) * 0.5

    async def gemini():  # chega um pouco mais rápido que o tempo real, como na maior parte das falas
        step = int(rate * 0.25)
        for i in range(0, tone.size, step):
            yield tone[i : i + step], rate
            await asyncio.sleep(0.2)

    asyncio.run(player.play_stream(gemini()))
    assert player.gaps == 0
    assert np.concatenate([c for _, c in out]).size == tone.size


def test_player_starts_as_soon_as_the_reserve_fills(monkeypatch):
    """Juntar a reserva não pode travar quem entrega o áudio (antes travava 1,5 s)."""
    import asyncio
    import time as _t
    import numpy as np

    player, out = _fake_player(monkeypatch)
    rate = 24000

    async def gemini():
        for _ in range(8):
            yield np.zeros(int(rate * 0.1), np.float32), rate
            await asyncio.sleep(0.02)

    t0 = _t.monotonic()
    asyncio.run(player.play_stream(gemini()))
    assert out[0][0] - t0 < 0.3  # começou com a reserva (0,3 s de áudio chega em ~0,06 s)


def test_screen_questions_require_a_fresh_look():
    from minerva_voice.live import _SCREEN_ASK

    for asked in ('Olha a tela de novo e me diz o título', 'qual janela está em foco?', 'o que tem na minha tela'):
        assert _SCREEN_ASK.search(asked), asked
    for asked in ('Que horas são?', 'Me conta sobre Saturno', 'abre a calculadora'):
        assert not _SCREEN_ASK.search(asked), asked


def test_minerva_card_is_never_taken_as_the_masters_window():
    from minerva_voice.computer import _real

    assert not _real({})
    assert not _real({'window_id': 1, 'title': 'Minerva', 'app_id': 'python3'})
    assert _real({'window_id': 2, 'title': 'Google AI Studio', 'app_id': 'FFPWA-01'})


def test_voiceprint_tells_the_master_name_apart_from_lookalikes():
    """Moldes sintéticos: o "nome" é uma sequência de tons; as parecidas mudam o fim."""
    import numpy as np
    from minerva_voice.voiceprint import VoicePrint

    rate = 16000
    rng = np.random.default_rng(0)

    def word(freqs, speed=1.0):
        parts = [np.sin(2 * np.pi * f * np.arange(int(rate * 0.18 * speed)) / rate) for f in freqs]
        return (np.concatenate(parts) * 0.4 + rng.normal(0, 0.01, sum(map(len, parts)))).astype(np.float32)

    name = [300, 520, 410, 650]
    names = [word(name, s) for s in (0.9, 0.95, 1.0, 1.05, 1.1, 1.15)]
    others = [word([300, 520, 900, 200]), word([700, 250, 410, 650])]
    vp = VoicePrint(names, others)
    assert vp.score(word(name, 1.02)) < vp.accept
    assert vp.score(word([300, 520, 900, 200], 1.02)) >= vp.accept
    assert vp.instant < vp.accept


def test_wake_check_asks_again_without_the_hint_when_the_voice_does_not_match():
    from minerva_voice.wake import WakeDetector
    import numpy as np

    det = WakeDetector()
    calls = []

    def fake_transcribe(audio, max_s=2.4, hint=True):
        calls.append(hint)
        return 'Minerva' if hint else 'Minha'

    det.transcribe = fake_transcribe
    det.voiceprint = type('VP', (), {'accept': 1.0, 'score': lambda self, a: 5.0})()
    ok, _, heard = det.check(np.zeros(16000, np.float32))
    assert not ok and heard == 'Minha' and calls == [True, False]
    det.voiceprint = type('VP', (), {'accept': 1.0, 'score': lambda self, a: 0.5})()
    calls.clear()
    assert det.check(np.zeros(16000, np.float32))[0] and calls == [True]


def test_wake_loop_starts_with_a_fresh_spotter():
    """Depois de uma ativação, o Vosk volta zerado: a 1ª fala seguinte também é ouvida."""
    import asyncio
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    class Spot:
        resets = 0

        def reset(self):
            Spot.resets += 1

    async def go():
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True))
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.spotter = Spot()
        d.vad = lambda frame: 0.0
        d.mic.queue.put_nowait(None)
        await d._wake_loop()

    asyncio.run(go())
    assert Spot.resets >= 1


def test_no_screen_nudge_while_a_tool_is_still_running():
    """Com a ferramenta rodando à parte, a cobrança "olhe a tela" espera ela terminar."""
    import asyncio
    from minerva_voice.live import GeminiLive

    async def go():
        d, _ = make_daemon()
        live = GeminiLive(d, 'models/x', 'Kore', 'k', False)
        sent = []

        async def fake_send(msg):
            sent.append(msg)

        live._send = fake_send
        live._user_entry = {'role': 'user', 'text': 'olha a minha tela'}
        live.reply_text = 'Vou olhar a tela.'
        live._tool_task = asyncio.ensure_future(asyncio.sleep(5))
        live._flush_reply()
        await asyncio.sleep(0)
        assert sent == []  # nada de cobrança no meio da olhada
        live._tool_task.cancel()

    run(go())


def test_name_the_fast_spotter_missed_still_wakes_by_voice():
    """O Vosk não deu sinal, mas a fala soa como o Mestre dizendo o nome: o Whisper confere e ela atende."""
    import asyncio
    import numpy as np
    from minerva_voice.audio import FRAME
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    class Spot:
        def reset(self):
            pass

        def push(self, frame):
            return None  # o Vosk não ouviu nada

    class Det:
        voiceprint = type('VP', (), {'accept': 1.0, 'instant': 0.5, 'score': lambda self, a: 0.8})()

        def check(self, audio, max_s=3.0):
            return True, '', 'Minerva'

    async def go():
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True))
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.spotter, d.detector, d.vad = Spot(), Det(), FakeVAD()
        woke = []

        async def fake_wake(request='', audio=None, announced=False):
            woke.append(announced)
        d.wake = fake_wake
        await d.mic.start()
        for p in [0.9] * 25 + [0.0] * 15:  # ~0,8 s de fala e silêncio
            d.mic.queue.put_nowait(np.full(FRAME, p, np.float32))
        d.wake_task = asyncio.current_task()
        await asyncio.wait_for(d._wake_loop(), 5)
        await asyncio.sleep(0)
        return woke

    assert asyncio.run(go()) == [True]


def test_missing_mic_is_retried_quickly_and_reported_once():
    """Sem o aparelho (receptor USB desligado), ela avisa uma vez e tenta de novo a cada 2 s."""
    import asyncio
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    async def go():
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True))
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.vad = FakeVAD()
        async def describe():
            return 'Microfone USB'
        d.mic.describe = describe
        d.mic.stalled = False
        waits = []
        real_sleep = asyncio.sleep

        async def fast_sleep(s, *a):
            waits.append(s)
            await real_sleep(0)
        restarts = []

        async def fake_standby():
            restarts.append(1)
        d.standby = fake_standby
        asyncio.sleep = fast_sleep
        try:
            for _ in range(3):
                d.wake_task = asyncio.current_task()
                await d._wake_loop()  # FakeMic fechado: read() devolve None
        finally:
            asyncio.sleep = real_sleep
        return d, waits, restarts

    d, waits, restarts = asyncio.run(go())
    assert waits == [0.5, 2.0, 2.0] and len(restarts) == 3
    assert sum('Sem microfone' in l['msg'] for l in d.logs) == 1


def test_name_cut_short_by_the_early_checks_is_confirmed_at_the_end():
    """O Vosk desconfiou e o Whisper conferiu cedo, com o nome ainda pela metade ("Minha."):
    no fim da fala, o Whisper confere a fala inteira antes de desistir (antes ela ficava quieta)."""
    import asyncio
    import numpy as np
    from minerva_voice.audio import FRAME
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    class Spot:
        def __init__(self):
            self.n = 0

        def reset(self):
            pass

        def push(self, frame):
            self.n += 1
            return 'weak' if self.n == 9 else ''  # "Mine…": talvez seja o nome

    class Det:
        voiceprint = None
        full = 0

        def check(self, audio, max_s=3.0):
            if audio.size >= self.full:
                return True, '', 'Minerva'
            return False, '', 'Minha.'

    async def go():
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True))
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.spotter, d.detector, d.vad = Spot(), Det(), FakeVAD()
        frames = [0.0] * 8 + [0.9] * 40 + [0.0] * 10
        d.detector.full = (len(frames) - 8 - 2) * FRAME  # só a fala inteira tem o nome todo
        woke = []

        async def fake_wake(request='', audio=None, announced=False):
            woke.append(announced)
        d.wake = fake_wake
        await d.mic.start()
        d.wake_task = asyncio.current_task()
        loop = asyncio.ensure_future(d._wake_loop())
        for p in frames:
            d.mic.queue.put_nowait(np.full(FRAME, p, np.float32))
            await asyncio.sleep(0.01)  # as conferências do Whisper terminam no meio da fala
        await asyncio.wait_for(loop, 5)
        await asyncio.sleep(0)
        return woke

    assert asyncio.run(go()) == [True]


def test_name_heard_mid_speech_opens_without_waiting_the_speech_to_end():
    """Ouviu "Minerva" e o Mestre (ou a TV) continua falando sem pausa: ela abre a conversa em
    até ~8 s depois do nome, em vez de esperar a fala acabar (até 30 s, parecia que não ouviu)."""
    import asyncio
    import numpy as np
    from minerva_voice.audio import FRAME, MIC_RATE
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    class Spot:
        n = 0

        def reset(self):
            pass

        def push(self, frame):
            self.n += 1
            return 'strong' if self.n == 20 else ''

    class Det:
        voiceprint = None

        def check(self, audio, max_s=3.0):
            return False, '', ''

    async def go():
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True))
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.spotter, d.detector, d.vad = Spot(), Det(), FakeVAD()
        d._announce_wake = lambda heard: None
        woke = []

        async def fake_wake(request='', audio=None, announced=False):
            woke.append(len(audio) / MIC_RATE)
        d.wake = fake_wake
        await d.mic.start()
        for _ in range(int(25 / (FRAME / MIC_RATE))):  # 25 s de fala sem pausa
            d.mic.queue.put_nowait(np.full(FRAME, 0.9, np.float32))
        d.wake_task = asyncio.current_task()
        await asyncio.wait_for(d._wake_loop(), 5)
        await asyncio.sleep(0)
        return woke

    woke = asyncio.run(go())
    assert len(woke) == 1 and woke[0] < 10


def test_fast_spotter_weak_does_not_block_strong():
    """Um aviso 'weak' da gramática solta não pode bloquear o 'strong' da gramática rígida."""
    import json
    from minerva_voice.wake import FastSpotter

    class FakeRec:
        def __init__(self, seq, final=''):
            self.seq = list(seq)
            self.final = final
            self.resets = 0

        def AcceptWaveform(self, _pcm):
            return False

        def PartialResult(self):
            val = self.seq.pop(0) if self.seq else ''
            return json.dumps({'partial': val})

        def Result(self):
            return json.dumps({'text': ''})

        def FinalResult(self):
            return json.dumps({'text': self.final})

        def Reset(self):
            self.resets += 1

    spot = FastSpotter.__new__(FastSpotter)
    spot._strict = FakeRec(['', 'minerva'], final='minerva')
    spot._loose = FakeRec(['minerva', 'minerva'], final='minerva')
    spot._strict_fired = False
    spot._loose_fired = False

    frame = np.zeros(FRAME, dtype=np.float32)
    assert spot.push(frame) == 'weak'
    assert spot.push(frame) == 'strong'
    assert spot.push(frame) == ''

    # Também testa finish() no fim da fala quando o último quadro não fechou o parcial.
    spot.reset()
    spot._strict = FakeRec([''], final='minerva')
    spot._loose = FakeRec(['minerva'], final='minerva')
    assert spot.push(frame) == 'weak'
    assert spot.finish() == 'strong'


def test_short_noise_resets_spotter_and_silence_skips_spotter():
    """Silêncio não alimenta o Vosk; ruído curto descartado pelo VAD zera o spotter para o próximo 'Minerva'."""
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    class Spot:
        def __init__(self):
            self.pushes = 0
            self.resets = 0
            self.fired_in_utt = False

        def reset(self):
            self.resets += 1
            self.fired_in_utt = False

        def push(self, _frame):
            self.pushes += 1
            if self.fired_in_utt:
                return ''
            self.fired_in_utt = True
            return 'strong' if self.pushes > 6 else 'weak'

        def finish(self):
            return ''

    class Det:
        voiceprint = None

        def check(self, audio, max_s=3.0):
            return False, '', ''

    async def go():
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True))
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.spotter, d.detector, d.vad = Spot(), Det(), FakeVAD()
        woke = []

        async def fake_wake(request='', audio=None, announced=False):
            woke.append(announced)

        d.wake = fake_wake
        await d.mic.start()
        # 20 quadros de silêncio + 3 quadros de ruído curto (< 250 ms) + 12 quadros de silêncio + fala válida + silêncio pós-nome
        frames = [0.0] * 20 + [0.9] * 3 + [0.0] * 12 + [0.9] * 12 + [0.0] * 26
        for p in frames:
            d.mic.queue.put_nowait(np.full(FRAME, p, np.float32))
        d.wake_task = asyncio.current_task()
        await asyncio.wait_for(d._wake_loop(), 5)
        await asyncio.sleep(0)
        return woke, d.spotter.pushes, d.spotter.resets

    woke, pushes, resets = asyncio.run(go())
    assert woke == [True]
    assert pushes < 30  # os 32 quadros de silêncio puro não rodaram no Vosk
    assert resets >= 2


def test_wake_keeps_post_name_pause_and_skips_stt_for_bare_name():
    """Pausa curta (~400 ms) após o nome não corta o pedido; só 'Minerva' sem pedido pula o STT."""
    from minerva_voice.audio import MIC_RATE
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    class Spot:
        def __init__(self, fire_at):
            self.n = 0
            self.fire_at = fire_at

        def reset(self):
            self.n = 0

        def push(self, _frame):
            self.n += 1
            return 'strong' if self.n == self.fire_at else ''

        def finish(self):
            return ''

    class Det:
        voiceprint = None

        def check(self, audio, max_s=3.0):
            return False, '', ''

    async def run_case(frames, fire_at):
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True))
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.spotter, d.detector, d.vad = Spot(fire_at), Det(), FakeVAD()
        d._announce_wake = lambda heard: None
        calls = []

        async def fake_wake(request='', audio=None, announced=False):
            calls.append((request, len(audio) / MIC_RATE if audio is not None else None))

        d.wake = fake_wake
        await d.mic.start()
        for p in frames:
            d.mic.queue.put_nowait(np.full(FRAME, p, np.float32))
        d.wake_task = asyncio.current_task()
        await asyncio.wait_for(d._wake_loop(), 5)
        await asyncio.sleep(0)
        return calls

    # 1) Só "Minerva" (~0,64 s) + silêncio: deve pular o STT (audio=None)
    bare = run_case([0.0] * 4 + [0.9] * 20 + [0.0] * 26, fire_at=18)
    assert asyncio.run(bare) == [('', None)]

    # 2) "Minerva" + pausa natural de 416 ms (13 frames) + pedido (~0,96 s): não deve cortar no meio
    with_pause = run_case([0.0] * 4 + [0.9] * 22 + [0.0] * 13 + [0.9] * 30 + [0.0] * 26, fire_at=20)
    res = asyncio.run(with_pause)
    assert len(res) == 1 and res[0][1] is not None and res[0][1] > 2.0


def test_hotplug_event_interrupts_mic_retry_immediately():
    """Evento de hot-plug acorda a espera de microfone na hora e reopening reabre sem sair do laço."""
    import time as _t
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    async def go():
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True))
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.vad = FakeVAD()

        async def describe():
            return 'USB Mic'

        d.mic.describe = describe
        d.mic.stalled = False
        restarted = []

        async def fake_standby():
            restarted.append(_t.monotonic())

        d.standby = fake_standby
        t0 = _t.monotonic()
        d._mic_fails = 1  # próxima espera seria 2,0 s sem o evento de hot-plug
        loop_task = asyncio.create_task(d._wake_loop())
        d.wake_task = loop_task
        await asyncio.sleep(0.05)
        await d._on_audio_change()
        await asyncio.wait_for(loop_task, 1.0)
        assert len(restarted) == 1 and (restarted[0] - t0) < 0.6

        # Agora testa reopening=True em fluxo ativo dentro do mesmo _wake_loop
        d2 = VoiceDaemon(Settings(gemini_api_key='x', wake=True))
        d2.mic, d2.player, d2.brain = FakeMic(), FakePlayer(), FakeBrain()
        d2.vad = FakeVAD()
        d2.spotter = type('S', (), {'reset': lambda self: None, 'push': lambda self, f: 'strong', 'finish': lambda self: ''})()
        woke = []

        async def fake_wake(request='', audio=None, announced=False):
            woke.append(True)

        d2.wake = fake_wake
        await d2.mic.start()
        d2.mic.reopening = True
        d2.mic.queue.put_nowait(None)  # força troca imediata
        t_loop = asyncio.create_task(d2._wake_loop())
        d2.wake_task = t_loop
        await asyncio.sleep(0.1)
        assert d2.mic.starts == 2
        for p in [0.9] * 12 + [0.0] * 26:
            d2.mic.queue.put_nowait(np.full(FRAME, p, np.float32))
        await asyncio.wait_for(t_loop, 2.0)
        await asyncio.sleep(0)
        assert woke == [True]

    asyncio.run(go())


def test_listen_without_mic_refuses_gemini_and_stays_in_standby():
    """Sem microfone, listen() não abre sessão Gemini e mantém o standby; starting bloqueia duplicatas."""
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    async def go():
        d = VoiceDaemon(Settings(gemini_api_key='teste', wake=True))
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.vad = FakeVAD()
        events = []
        d.emit = events.append
        opened = []

        async def fake_check():
            return False, '', 'nenhum microfone'

        d.mic.check_available = fake_check

        async def fake_standby():
            d.set_state('standby')

        d._standby_unlocked = fake_standby

        async def fake_live():
            opened.append(1)

        d._listen_live = fake_live
        await d.listen()
        assert opened == []
        assert d.state == 'standby'
        assert any(e.get('t') == 'mic' and e.get('ok') is False for e in events)

        # Modo texto (allow_no_mic=True) ainda pode abrir mesmo sem microfone
        await d.listen(allow_no_mic=True)
        assert opened == [1]

        # Se já está em 'starting' com live_task rodando, uma segunda chamada não cria sessão paralela
        d2, _ = make_daemon()
        d2.set_state('starting')
        d2.live_task = asyncio.create_task(asyncio.sleep(1.0))
        real_listen_live = VoiceDaemon._listen_live.__get__(d2, VoiceDaemon)
        await real_listen_live()
        assert not d2.mic.open
        d2.live_task.cancel()

    asyncio.run(go())


def test_live_mic_sender_recovers_on_hotplug():
    """GeminiLive._mic_sender troca de microfone no meio da conversa quando mic.reopening=True."""
    from minerva_voice.live import GeminiLive

    async def go():
        d, _ = make_daemon()
        live = GeminiLive(d, 'models/x', 'Kore', 'k', False)
        sent = []

        async def fake_send(msg):
            sent.append(msg)

        live._send = fake_send
        live.ws = object()
        await d.mic.start()
        d.mic.reopening = True
        d.mic.queue.put_nowait(None)

        sender = asyncio.create_task(live._mic_sender(d.mic))
        await asyncio.sleep(0.1)
        assert d.mic.starts == 2
        d.mic.queue.put_nowait(np.full(FRAME, 0.1, np.float32))
        d.mic.queue.put_nowait(np.full(FRAME, 0.1, np.float32))
        await asyncio.sleep(0.05)
        live.ws = None
        d.mic.queue.put_nowait(None)
        await asyncio.wait_for(sender, 2.0)
        assert len(sent) == 1

    asyncio.run(go())


def test_frame_agc_boosts_quiet_speech_without_clipping():
    """FrameAGC amplifica fala baixa (0,005 RMS) sem amplificar silêncio puro."""
    from minerva_voice.wake import FrameAGC

    agc = FrameAGC()
    silence = np.full(FRAME, 1e-4, dtype=np.float32)
    out_sil = agc.apply(silence)
    assert np.max(np.abs(out_sil)) < 0.01
    assert agc.gain == 3.0  # não subiu no silêncio

    # Fala baixa (~0,005 RMS) sobe suavemente até perto de ~0,10 RMS
    quiet = (0.007 * np.sin(2 * np.pi * 220 * np.arange(FRAME) / 16000)).astype(np.float32)
    for _ in range(12):
        scaled = agc.apply(quiet)
    rms_out = float(np.sqrt(np.mean(scaled * scaled)))
    assert 0.04 < rms_out < 0.15
    assert np.max(np.abs(scaled)) <= 0.98


def test_wake_loop_stays_responsive_while_whisper_verifies_previous_utterance():
    """Uma conferência lenta do Whisper em uma fala anterior não trava o 'Minerva' da próxima."""
    import time as _t
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    class Spot:
        def __init__(self):
            self.utt = 0
            self.n = 0

        def reset(self):
            if self.n > 0:
                self.utt += 1
            self.n = 0

        def push(self, _frame):
            self.n += 1
            if self.utt == 0:
                return 'weak' if self.n == 11 else ''
            return 'strong' if self.n == 11 else ''

        def finish(self):
            return ''

    class SlowDet:
        voiceprint = None

        def check(self, audio, max_s=3.0):
            _t.sleep(0.55)  # simula Whisper lento em thread separada
            return False, '', 'outra coisa'

    async def go():
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True))
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.spotter, d.detector, d.vad = Spot(), SlowDet(), FakeVAD()
        woke = []

        async def fake_wake(request='', audio=None, announced=False):
            woke.append(_t.monotonic())

        d.wake = fake_wake
        await d.mic.start()
        t_loop = asyncio.create_task(d._wake_loop())
        d.wake_task = t_loop

        # Fala 1 (dispara Whisper lento de 0,55 s)
        for p in [0.9] * 12 + [0.0] * 10:
            d.mic.queue.put_nowait(np.full(FRAME, p, np.float32))
        await asyncio.sleep(0.05)

        # Fala 2 logo em seguida (0,05 s depois): tem de acordar na hora, sem esperar 0,55 s
        t0 = _t.monotonic()
        for p in [0.9] * 12 + [0.0] * 24:
            d.mic.queue.put_nowait(np.full(FRAME, p, np.float32))
        await asyncio.wait_for(t_loop, 2.0)
        await asyncio.sleep(0)
        assert len(woke) == 1
        assert (woke[0] - t0) < 0.35

    asyncio.run(go())


def test_live_retries_transient_dns_error_before_giving_up(monkeypatch):
    """Falha breve de DNS (gaierror) ao conectar tenta de novo antes de acusar erro."""
    import json
    import socket
    import websockets
    from minerva_voice.live import GeminiLive

    attempts = 0

    class FakeWS:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def send(self, _msg):
            pass

        async def recv(self):
            return json.dumps({'setupComplete': {}})

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    def fake_connect(*_a, **_kw):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise socket.gaierror(-3, 'Temporary failure in name resolution')
        return FakeWS()

    monkeypatch.setattr(websockets, 'connect', fake_connect)

    async def go():
        d, states = make_daemon()
        live = GeminiLive(d, 'models/x', 'Kore', 'k', False)
        await d.mic.start()
        d.mic.queue.put_nowait(None)
        await live.run(d.mic)
        assert attempts == 2
        assert 'listening' in states

    asyncio.run(go())


def test_live_fresh_subprocess_has_no_websockets_attribute_error():
    """Processo Python limpo não pode falhar com AttributeError em websockets.exceptions."""
    import subprocess

    code = (
        "import asyncio, json\n"
        "import websockets\n"
        "from minerva_voice.live import GeminiLive\n"
        "class D:\n"
        "    class brain: briefing = ''\n"
        "    def log(self, *a): pass\n"
        "    def set_state(self, *a): pass\n"
        "    def emit(self, *a): pass\n"
        "class M:\n"
        "    async def read(self): return None\n"
        "class WS:\n"
        "    async def __aenter__(self): return self\n"
        "    async def __aexit__(self, *a): return False\n"
        "    async def send(self, _): pass\n"
        "    async def recv(self): return json.dumps({'setupComplete': {}})\n"
        "    def __aiter__(self): return self\n"
        "    async def __anext__(self): raise StopAsyncIteration\n"
        "websockets.connect = lambda *a, **kw: WS()\n"
        "asyncio.run(GeminiLive(D(), 'models/x', 'Kore', 'k', False).run(M()))\n"
    )
    res = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr


def test_listen_live_error_message_uses_minerva_not_gemini(monkeypatch):
    """Em falha do Gemini Live, o cartão mostra 'A Minerva está com problemas…' (sem 'O Gemini')."""
    from minerva_voice import live as live_mod
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    monkeypatch.setattr(live_mod, 'run_live', lambda d, m, s, on_err: on_err('RuntimeError: falha'))

    async def go():
        d = VoiceDaemon(Settings(gemini_api_key='teste', wake=False), vad=FakeVAD())
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        events = []
        d.emit = events.append
        await d.listen()
        await asyncio.sleep(0.05)
        errs = [e['msg'] for e in events if e.get('t') == 'error']
        assert errs and 'A Minerva está com problemas' in errs[0]
        assert 'Gemini' not in errs[0]

    asyncio.run(go())


def test_parse_exec_and_app_classification(monkeypatch, tmp_path):
    """Classifica PWAs (inclusive customizados), Flatpaks, Waydroid, env/Path e descarta .desktop quebrados."""
    import json
    from minerva_voice import actions

    app_dir = tmp_path / 'apps'
    app_dir.mkdir()
    ffpwa_cfg = tmp_path / 'ffpwa.json'
    ffpwa_cfg.write_text(json.dumps({
        'sites': {
            '01AAA': {'config': {'name': 'YouTube', 'document_url': 'https://www.youtube.com/'}, 'manifest': {}},
            '01BBB': {'config': {'name': 'DeepSeek Harness', 'document_url': 'http://127.0.0.1:3080/'}, 'manifest': {}},
            '01CCC': {'config': {'name': 'Coursera', 'document_url': 'https://www.coursera.org/'}, 'manifest': {'short_name': 'Coursera'}},
        }
    }), encoding='utf-8')

    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    scripts = {}
    for bname in ('ffpwa-launch', 'deepseek-harness-app', 'flatpak', 'waydroid', 'tabby', 'scrcpy'):
        p = bin_dir / bname
        p.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
        p.chmod(0o755)
        scripts[bname] = str(p)

    # 1. Firefox PWA normal (--protocol %u)
    (app_dir / 'FFPWA-01AAA.desktop').write_text(
        f'[Desktop Entry]\nType=Application\nName=YouTube\nStartupWMClass=FFPWA-01AAA\n'
        f'Exec={scripts["ffpwa-launch"]} site launch 01AAA --protocol %u\n',
        encoding='utf-8',
    )
    # 2. Firefox PWA com lançador próprio (DeepSeek Harness)
    (app_dir / 'FFPWA-01BBB.desktop').write_text(
        f'[Desktop Entry]\nType=Application\nName=DeepSeek Harness\nStartupWMClass=FFPWA-01BBB\n'
        f'Exec={scripts["deepseek-harness-app"]}\n',
        encoding='utf-8',
    )
    # 3. Duplicado oculto (não deve impedir a síntese de 01CCC via config.json)
    (app_dir / 'FFPWA-01CCC (1).desktop').write_text(
        f'[Desktop Entry]\nType=Application\nName=Coursera\nNoDisplay=true\n'
        f'Exec={scripts["ffpwa-launch"]} site launch 01CCC --protocol %u\n',
        encoding='utf-8',
    )
    # 4. Flatpak com @@u %U @@ e trailing --
    (app_dir / 'org.vinegarhq.Sober.desktop').write_text(
        f'[Desktop Entry]\nType=Application\nName=Roblox\n'
        f'Exec={scripts["flatpak"]} run --branch=stable --arch=x86_64 --command=sober --file-forwarding org.vinegarhq.Sober -- @@u %u @@\n',
        encoding='utf-8',
    )
    # 5. Waydroid
    (app_dir / 'waydroid.com.ninjakiwi.bloonstd6.desktop').write_text(
        f'[Desktop Entry]\nType=Application\nName=Bloons TD 6\n'
        f'Exec={scripts["waydroid"]} app launch com.ninjakiwi.bloonstd6\n',
        encoding='utf-8',
    )
    # 6. Terminal=true + sh -c e Tabby com Path=
    (app_dir / 'tabby-tabby-bin.desktop').write_text(
        f'[Desktop Entry]\nType=Application\nName=Tabby\nStartupWMClass=tabby\nPath={tmp_path}\n'
        f'Exec=env GTK_THEME=dark {scripts["tabby"]} %U\n',
        encoding='utf-8',
    )
    # 7. .desktop morto (binário inexistente) e TryExec inexistente
    (app_dir / 'morto.desktop').write_text(
        '[Desktop Entry]\nType=Application\nName=Fantasma\nExec=/nao/existe/binario-xyz %U\n',
        encoding='utf-8',
    )
    (app_dir / 'tryexec-falha.desktop').write_text(
        '[Desktop Entry]\nType=Application\nName=SemTryExec\nTryExec=/nao/existe/try\nExec=sh -c true\n',
        encoding='utf-8',
    )

    monkeypatch.setattr(actions, '_desktop_dirs', lambda: [app_dir])
    monkeypatch.setattr(actions, '_PWA_CONFIG', ffpwa_cfg)
    monkeypatch.setenv('PATH', f'{bin_dir}:/usr/bin:/bin')
    monkeypatch.setattr(actions, '_CACHE', {'at': 0.0, 'apps': []})

    apps = {a.name: a for a in actions.list_apps(force=True)}
    assert 'Fantasma' not in apps
    assert 'SemTryExec' not in apps
    assert apps['YouTube'].pwa_id == '01AAA'
    assert apps['YouTube'].exec_argv == [scripts['ffpwa-launch'], 'site', 'launch', '01AAA']
    assert apps['YouTube'].match_classes == ['ffpwa-01aaa']
    assert apps['DeepSeek Harness'].pwa_id == '01BBB'
    assert 'PWA Firefox' in apps['DeepSeek Harness'].kind
    assert apps['Roblox'].flatpak_id == 'org.vinegarhq.Sober'
    assert apps['Roblox'].exec_argv == [scripts['flatpak'], 'run', '--branch=stable', '--arch=x86_64', '--command=sober', '--file-forwarding', 'org.vinegarhq.Sober']
    assert apps['Bloons TD 6'].waydroid_pkg == 'com.ninjakiwi.bloonstd6'
    assert 'Waydroid' in apps['Bloons TD 6'].kind
    assert apps['Tabby'].working_dir == str(tmp_path)
    assert apps['Tabby'].exec_argv == ['env', 'GTK_THEME=dark', scripts['tabby']]


def test_open_app_direct_exec_and_batch_focus(monkeypatch):
    """open_apps foca os já abertos em 1 chamada ao KWin e lança os demais direto sem wrapper."""
    from minerva_voice import actions

    launched = []
    focus_calls = []

    def fake_spawn(args, cwd=None):
        launched.append((list(args), cwd))

    def fake_focus(apps):
        focus_calls.append([a.name for a in apps])
        # Simula só o Tabby já estar aberto (índice 0)
        return {0: True}

    tabby = actions.App(
        id='tabby-tabby-bin.desktop', path='/x/tabby.desktop', name='Tabby', names=['tabby'],
        exec_argv=['/usr/bin/env', 'tabby'], match_classes=['tabby'],
    )
    yt = actions.App(
        id='FFPWA-01AAA.desktop', path='/x/yt.desktop', name='YouTube', names=['youtube'],
        exec_argv=['/bin/sh', '-c', 'true'], pwa_id='01AAA', match_classes=['ffpwa-01aaa'],
    )
    discord = actions.App(
        id='com.discordapp.Discord.desktop', path='/x/discord.desktop', name='Discord', names=['discord'],
        exec_argv=['/bin/sh', '-c', 'true'], flatpak_id='com.discordapp.Discord',
        match_classes=['discord', 'com.discordapp.discord'],
    )

    monkeypatch.setattr(actions, 'list_apps', lambda force=False: [tabby, yt, discord])
    monkeypatch.setattr(actions, '_exec_exists', lambda argv: True)
    monkeypatch.setattr(actions, '_kwin_focus_apps', fake_focus)
    monkeypatch.setattr(actions, '_spawn', fake_spawn)

    # terminal resolve para Tabby quando Konsole não existe
    app_t, sc = actions.find_app('terminal')
    assert app_t is tabby and sc >= 0.9

    msg = actions.open_apps(['terminal', 'YouTube', 'Discord'])
    assert len(focus_calls) == 1
    assert focus_calls[0] == ['Tabby', 'YouTube', 'Discord']
    # Tabby foi focado; apenas YouTube e Discord foram lançados diretamente
    assert launched == [(['/bin/sh', '-c', 'true'], None), (['/bin/sh', '-c', 'true'], None)]
    assert 'YouTube' in msg and 'Discord' in msg and 'Tabby' in msg

    # new_window=True ignora o foco no KWin e abre janela nova direto
    launched.clear()
    focus_calls.clear()
    assert actions.open_app('Tabby', new_window=True) == 'Abrindo Tabby.'
    assert focus_calls == []
    assert launched == [(['/usr/bin/env', 'tabby'], None)]


def test_close_apps_batch_safe_isolation(monkeypatch):
    """close_apps fecha vários em 1 chamada KWin com isolamento estrito de PWAs e sem SIGTERM por padrão."""
    from minerva_voice import actions

    captured_specs = []
    forced_calls = []

    yt = actions.App(
        id='FFPWA-01AAA.desktop', path='/x/yt.desktop', name='YouTube', names=['youtube'],
        pwa_id='01AAA', match_classes=['ffpwa-01aaa'],
    )
    ff = actions.App(
        id='firefox-esr.desktop', path='/x/ff.desktop', name='Firefox', names=['firefox', 'firefox esr'],
        match_classes=['firefox', 'firefox-esr', 'navigator'],
    )
    disc = actions.App(
        id='com.discordapp.Discord.desktop', path='/x/disc.desktop', name='Discord', names=['discord'],
        flatpak_id='com.discordapp.Discord', match_classes=['discord', 'com.discordapp.discord'],
    )

    monkeypatch.setattr(actions, 'list_apps', lambda force=False: [yt, ff, disc])
    monkeypatch.setattr(actions, '_safe_force_stop', lambda a: forced_calls.append(a.name) or False)

    def fake_close(specs):
        captured_specs.extend(specs)
        # YouTube (1) e Discord (2) fechados; Firefox (0) não estava aberto
        return {0: 1, 1: 0, 2: 1}

    monkeypatch.setattr(actions, '_kwin_close_specs', fake_close)

    msg = actions.close_apps(['YouTube', 'Firefox', 'Discord'])
    assert len(captured_specs) == 3
    # PWA YouTube: estrito apenas ao próprio ffpwa-01aaa
    assert captured_specs[0]['pwa'] is True
    assert captured_specs[0]['classes'] == ['ffpwa-01aaa']
    assert captured_specs[0]['names'] == []
    # Firefox: nunca encosta em FFPWA-*
    assert captured_specs[1]['pwa'] is False
    assert captured_specs[1]['exclude_ffpwa'] is True
    assert forced_calls == []
    assert 'YouTube e Discord' in msg and 'Firefox' in msg
    # PWA nunca pode sofrer force_stop (mataria o runtime firefox-bin compartilhado)
    assert actions._safe_force_stop(yt) is False


def test_live_tools_run_multiple_app_calls_in_parallel(monkeypatch):
    """Múltiplas chamadas open_app/close_app na mesma resposta rodam juntas em paralelo sem abrir MCP."""
    import time
    from minerva_voice import actions
    from minerva_voice.live import GeminiLive

    sent = []

    class FakeComputer:
        async def call(self, *a, **kw):
            raise AssertionError('não deve chamar computer-use-linux para open_app')

    d, _ = make_daemon()
    d.computer = FakeComputer()
    live = GeminiLive(d, 'models/x', 'Kore', 'k', False)

    async def fake_send(msg):
        sent.append(msg)

    monkeypatch.setattr(live, '_send', fake_send)

    def slow_run_tool(name, args):
        time.sleep(0.08)
        return f'{name}:{args.get("name")}'

    monkeypatch.setattr(actions, 'run_tool', slow_run_tool)

    async def go():
        t0 = time.monotonic()
        await live._tools([
            {'id': '1', 'name': 'open_app', 'args': {'name': 'YouTube'}},
            {'id': '2', 'name': 'open_app', 'args': {'name': 'Discord'}},
            {'id': '3', 'name': 'close_app', 'args': {'name': 'Tabby'}},
        ])
        return time.monotonic() - t0

    elapsed = asyncio.run(go())
    assert elapsed < 0.20, f'chamadas parecem sequenciais ({elapsed:.3f}s)'
    resps = sent[0]['toolResponse']['functionResponses']
    assert [r['response']['result'] for r in resps] == ['open_app:YouTube', 'open_app:Discord', 'close_app:Tabby']


def test_minerva_os_mcp_exposes_app_tools():
    """O servidor MCP do OpenJarvis também expõe open_app, close_app e list_open_apps."""
    import importlib.util
    from pathlib import Path

    mcp_path = Path(__file__).resolve().parents[2] / 'tools/minerva-os-mcp/minerva_os_mcp.py'
    spec = importlib.util.spec_from_file_location('minerva_os_mcp', mcp_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    names = {t['name'] for t in mod.TOOLS}
    assert {'open_app', 'close_app', 'list_open_apps'}.issubset(names)
    assert {'open_app', 'close_app', 'list_open_apps'}.issubset(mod.HANDLERS.keys())


def test_silero_vad_model_path_does_not_import_faster_whisper():
    """Localizar silero_vad_v6.onnx não pode puxar ctranslate2/faster_whisper (~520 MB)."""
    import subprocess
    from pathlib import Path

    root = str(Path(__file__).resolve().parents[2])
    code = (
        "import os, sys\n"
        "from minerva_voice import vad\n"
        "p = vad.model_path()\n"
        "assert p.endswith('.onnx') and os.path.exists(p), p\n"
        "assert 'faster_whisper' not in sys.modules, 'importou faster_whisper'\n"
        "assert 'ctranslate2' not in sys.modules, 'importou ctranslate2'\n"
    )
    res = subprocess.run([sys.executable, '-c', code], cwd=root, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr


def test_voiceprint_gate_skips_whisper_on_normal_speech(monkeypatch):
    """Fala de outra pessoa ou fora do perfil (score >= accept*1.15) é rejeitada sem chamar Whisper."""
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon
    from minerva_voice.wake import FastSpotter

    spot = FastSpotter.__new__(FastSpotter)
    spot.saw_confusable = False
    spot.reset = lambda: None
    # Finge que o Vosk solto desconfiou (weak)
    seq = iter(['weak', ''])
    spot.push = lambda _f: next(seq, '')
    spot.finish = lambda: ''

    whisper_calls = []

    class VP:
        accept = 2.94
        instant = 2.77

        def score(self, _audio):
            return 3.85  # claramente fora do perfil (>= 2.94 * 1.15 = 3.38)

    class Det:
        voiceprint = VP()

        def check(self, audio, *a, **kw):
            whisper_calls.append(len(audio))
            return False, '', 'nada'

    async def go():
        d = VoiceDaemon(Settings(gemini_api_key='k', wake=True), vad=FakeVAD())
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.spotter = spot
        d.detector = Det()
        await d.mic.start()
        for _ in range(12):
            d.mic.queue.put_nowait(np.full(512, 0.9, dtype=np.float32))
        for _ in range(15):
            d.mic.queue.put_nowait(np.full(512, 0.05, dtype=np.float32))
        task = asyncio.create_task(d._wake_loop())
        d.wake_task = task
        await asyncio.sleep(0.08)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert whisper_calls == [], f'Whisper não devia rodar: {whisper_calls}'
        assert d.state != 'listening'

    asyncio.run(go())


def test_live_reuses_preconnected_ws_immediately(monkeypatch):
    """Com pre_ws pronto, GeminiLive.run entra direto em listening sem chamar websockets.connect."""
    import websockets
    from minerva_voice.live import GeminiLive

    class PreWS:
        closed = False
        close_code = None

        def __init__(self):
            self.closed_called = False

        async def send(self, _msg):
            pass

        async def close(self):
            self.closed_called = True
            self.closed = True

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    monkeypatch.setattr(
        websockets,
        'connect',
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError('não devia abrir outro WebSocket')),
    )

    async def go():
        d, states = make_daemon()
        live = GeminiLive(d, 'models/x', 'Kore', 'k', False)
        pre = PreWS()
        await d.mic.start()
        d.mic.queue.put_nowait(None)
        await live.run(d.mic, pre_ws=pre)
        assert 'listening' in states
        assert pre.closed_called

    asyncio.run(go())


def test_hud_format_answer_html_and_speech_parts():
    """HUD formata parágrafos, limpa markdown, quebra tokens longos com <wbr> e mede altura sem corte."""
    import os
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    hud_py = root / '.venv/bin/python'
    if not hud_py.exists():
        pytest.skip('HUD venv sem PySide6')

    code = (
        "import os, sys\n"
        "os.environ['QT_QPA_PLATFORM'] = 'offscreen'\n"
        f"sys.path.insert(0, {str(root / 'scripts')!r})\n"
        "from PySide6.QtWidgets import QApplication\n"
        "import minerva_hud\n"
        "app = QApplication([])\n"
        "out = minerva_hud.format_answer_html('**Pronto!** Acesse `https://exemplo.com/caminho/muito/comprido/sem/espacos/parametro=12345`\\n\\nTudo certo.')\n"
        "assert '**' not in out and '`' not in out\n"
        "assert '<wbr>' in out\n"
        "assert out.count('<p ') == 2\n"
        "parts = minerva_hud.speech_parts('Abri o YouTube.Agora vou tocar música.', [15])\n"
        "assert len(parts) == 2 and parts[0].startswith('Abri') and parts[1].startswith('Agora')\n"
        "hud = minerva_hud.Hud()\n"
        "assert not hud.wave._timer.isActive()\n"
        "assert not hud.dot._timer.isActive()\n"
        "hud.reply = 'Linha 1 bem comprida para testar a quebra de linha no cartão.\\n\\n' + ('palavra ' * 30)\n"
        "hud.show()\n"
        "hud._unfold()\n"
        "hud._render()\n"
        "assert hud.answer_box.height() > 60\n"
        "assert hud.answer_box.height() <= minerva_hud.FULL_MAX_H + 4\n"
        "assert hud.wave._timer.isActive()\n"
        "hud._fold()\n"
        "assert not hud.wave._timer.isActive()\n"
        "assert not hud.dot._timer.isActive()\n"
    )
    res = subprocess.run([str(hud_py), '-c', code], cwd=str(root), capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr


def test_desktop_widgets_status_and_defaults(monkeypatch, tmp_path):
    """readConfig vazio cai nos defaults de WIDGET_SCHEMA e status formata resumo em pt-BR."""
    import json
    from minerva_voice import desktop_widgets as dw

    monkeypatch.setattr(dw.shutil, 'which', lambda cmd: '/usr/bin/qdbus6' if cmd == 'qdbus6' else None)

    def fake_run(cmd, **_kw):
        script = cmd[-1]
        assert 'org.kde.PlasmaShell.evaluateScript' in cmd
        assert 'readConfig' in script
        # Simula Plasma retornando strings vazias para chaves ainda no default e um valor alterado
        payload = {k: '' for k in dw._SUMMARY_KEYS}
        payload['MusicPlaylist'] = 'Linkin Park'
        payload['ShowPlayer'] = 'true'
        payload['Rain'] = 'false'
        return type('R', (), {'returncode': 0, 'stdout': json.dumps(payload), 'stderr': ''})()

    monkeypatch.setattr(dw.subprocess, 'run', fake_run)
    pomo_file = tmp_path / 'estado.json'
    pomo_file.write_text(json.dumps({
        'phase': 'focus', 'running': True, 'remainingMs': 600000, 'completedToday': 2,
    }), encoding='utf-8')
    monkeypatch.setattr(dw, 'POMODORO_STATE_FILE', pomo_file)
    monkeypatch.setattr(dw, '_run_foco', lambda flag: {'ok': True, 'active': True, 'dbus_inhibited': True})

    out = dw.desktop_widgets('status')
    assert 'Relógio: ligado' in out
    assert 'playlist "Linkin Park"' in out
    assert 'Não Perturbe: ligado' in out
    assert 'Pomodoro: ligado (foco, rodando, 10 min restantes, 2 hoje)' in out

    sub = dw.desktop_widgets('status', widget='relogio, nao perturbe')
    assert 'Relógio: ligado' in sub
    assert 'Modo Foco / Não Perturbe: ligado' in sub


def test_desktop_widgets_toggle_configure_and_dnd(monkeypatch):
    """Aliasing em pt-BR, validação/clamping de config, preset de EQ e toggle do foco.py funcionam."""
    import json
    from minerva_voice import actions, desktop_widgets as dw

    writes: list[dict] = []
    foco_calls: list[str] = []

    monkeypatch.setattr(dw, 'read_wallpaper_config', lambda keys=None: {
        k: (False if k == 'Rain' else dw.WIDGET_SCHEMA[k][1]) for k in (keys or [])
    })

    def fake_write(updates):
        coerced = {}
        for k, v in updates.items():
            _, clean = dw._coerce_value(k, v)
            coerced[k] = clean
        writes.append(coerced)
        return coerced

    monkeypatch.setattr(dw, 'write_wallpaper_config', fake_write)
    monkeypatch.setattr(dw, '_run_foco', lambda flag: (foco_calls.append(flag), {'ok': True, 'active': flag == '--enable'})[1])

    out_toggle = actions.run_tool('desktop_widgets', {'action': 'toggle', 'widget': 'chuva, agentes, nao perturbe'})
    assert foco_calls == ['--status', '--enable']
    assert writes[-1] == {'Rain': True, 'ShowAgents': False}
    assert 'Chuva ligado' in out_toggle and 'Painel de agentes de IA desligado' in out_toggle

    out_cfg = actions.run_tool('desktop_widgets', {
        'action': 'configure',
        'settings': json.dumps({'equalizador': 'rock', 'tamanho_relogio': 999, 'cidade': 'Campinas'}),
    })
    assert writes[-1]['EqPreset'] == 'rock'
    assert writes[-1]['EqBands'] == dw.EQ_PRESETS['rock']
    assert writes[-1]['EqEnabled'] is True
    assert writes[-1]['ClockSize'] == 180  # clamped ao teto 180
    assert writes[-1]['WeatherCity'] == 'Campinas'
    assert 'Ajustes aplicados' in out_cfg


def test_path_to_wallpaper_url_matches_js_encodeuricomponent(tmp_path):
    """path_to_wallpaper_url preserva (, ), !, ~, *, ' como encodeURIComponent do QML."""
    from minerva_voice.desktop_widgets import path_to_wallpaper_url

    p = tmp_path / "Cartoon, Jéja - On & On (feat. Daniel Levi).mp3"
    p.write_bytes(b'0')
    url = path_to_wallpaper_url(p)
    assert url.startswith('file:///')
    assert '(feat.%20Daniel%20Levi).mp3' in url
    assert 'Cartoon%2C%20J%C3%A9ja%20-%20On%20%26%20On' in url


def test_wallpaper_music_library_track_and_playlist(monkeypatch, tmp_path):
    """Malha fechada: troca de playlist, fallback playUrl, LUFS de tags.json e erro em favoritas vazia."""
    import json
    import pytest
    from minerva_voice import actions, desktop_widgets as dw

    (tmp_path / 'Linkin Park').mkdir()
    (tmp_path / 'Lo-Fi').mkdir()
    track1 = tmp_path / 'Linkin Park' / 'Linkin Park - In The End (Live).opus'
    track2 = tmp_path / 'Lo-Fi' / 'Centz - Neon Noir.mp3'
    track1.write_bytes(b'0')
    track2.write_bytes(b'0')

    tags_file = tmp_path / 'tags.json'
    tags_file.write_text(json.dumps({
        str(track1.resolve()): {
            'tags': {'title': 'In The End (Live)', 'artist': 'Linkin Park', 'album': 'Hybrid Theory'},
            'duration': 216.5,
            'lufs': -8.2,
        }
    }), encoding='utf-8')
    fav_file = tmp_path / 'favorites.json'
    fav_file.write_text('{}', encoding='utf-8')

    monkeypatch.setattr(dw, 'TAGS_CACHE_FILE', tags_file)
    monkeypatch.setattr(dw, 'FAVORITES_FILE', fav_file)
    monkeypatch.setattr(dw, 'get_music_folder', lambda: tmp_path)

    cfg_state = {
        'ShowPlayer': False, 'MusicPlaylist': 'Lo-Fi', 'MprisEnabled': True,
        'MusicVolume': 60, 'Shuffle': False, 'RepeatCount': 0, 'EqEnabled': False, 'EqPreset': 'padrao',
    }
    monkeypatch.setattr(dw, 'read_wallpaper_config', lambda keys=None: {k: cfg_state[k] for k in (keys or [])})
    writes: list[dict] = []

    def fake_write(u):
        cfg_state.update(u)
        writes.append(dict(u))
        return u

    monkeypatch.setattr(dw, 'write_wallpaper_config', fake_write)
    monkeypatch.setattr(dw.time, 'sleep', lambda _s: None)

    player_state = {'playing': False, 'url': '', 'title': '', 'artist': '', 'current_pos': 0.0, 'dur': 0.0, 'status': 'Stopped'}
    sent_cmds: list[tuple[str, object]] = []

    def fake_http(path, payload=None, timeout=1.5):
        if path == '/health':
            return {'ok': True}
        if path == '/state':
            return {'ok': True, 'state': dict(player_state)}
        if path == '/command':
            cmd, arg = payload['cmd'], payload.get('arg')
            sent_cmds.append((cmd, arg))
            if cmd == 'playFromPlaylist':
                # Simula 1a tentativa ainda sem carregar playlist (força fallback playUrl!)
                pass
            elif cmd == 'playUrl' and isinstance(arg, dict):
                player_state.update({
                    'playing': True, 'url': arg['url'], 'title': arg['name'], 'artist': '', 'status': 'Playing',
                })
            elif cmd == 'pause':
                player_state['playing'] = False
                player_state['status'] = 'Paused'
            return {'ok': True, 'cmd': cmd}
        raise AssertionError(path)

    monkeypatch.setattr(dw, '_mpris_http', fake_http)

    listed = dw.wallpaper_music('list', music_dir=tmp_path)
    assert 'Linkin Park (1)' in listed and 'Lo-Fi (1)' in listed

    # Favoritas vazias devolvem erro claro em vez de cair silenciosamente em todas
    with pytest.raises(dw.DesktopWidgetError, match='favorita'):
        dw.wallpaper_music('play_playlist', playlist='favoritas', music_dir=tmp_path)

    played_pl = dw.wallpaper_music('play_playlist', playlist='linkin', music_dir=tmp_path)
    assert 'Linkin Park' in played_pl
    assert player_state['playing'] is True
    assert player_state['url'] == dw.path_to_wallpaper_url(track1)
    assert any(c[0] == 'playUrl' and c[1]['lufs'] == -8.2 for c in sent_cmds)

    played_tr = dw.wallpaper_music('play_track', query='Hybrid Theory', music_dir=tmp_path)
    assert 'In The End' in played_tr
    assert any(c[0] == 'playUrl' and c[1]['url'] == dw.path_to_wallpaper_url(track1) for c in sent_cmds)

    vol_out = actions.run_tool('wallpaper_music', {'action': 'volume', 'volume': 45})
    assert '45%' in vol_out
    eq_out = actions.run_tool('wallpaper_music', {'action': 'eq', 'preset': 'graves'})
    assert 'graves' in eq_out


def test_wallpaper_music_full_controls_and_media_routing(monkeypatch, tmp_path):
    """Testa next_playlist, previous_playlist, fila, seek, sleep_fade, favorite e roteamento de actions.media."""
    import json
    from minerva_voice import actions, desktop_widgets as dw

    (tmp_path / 'Alpha').mkdir()
    (tmp_path / 'Beta').mkdir()
    t_a = tmp_path / 'Alpha' / 'Song A.mp3'
    t_b = tmp_path / 'Beta' / 'Song B.mp3'
    t_a.write_bytes(b'0')
    t_b.write_bytes(b'0')

    monkeypatch.setattr(dw, 'TAGS_CACHE_FILE', tmp_path / 'no_tags.json')
    monkeypatch.setattr(dw, 'FAVORITES_FILE', tmp_path / 'no_fav.json')
    monkeypatch.setattr(dw, 'get_music_folder', lambda: tmp_path)
    monkeypatch.setattr(dw.time, 'sleep', lambda _s: None)

    cfg_state = {'ShowPlayer': True, 'MusicPlaylist': 'Alpha', 'MprisEnabled': True, 'Shuffle': False, 'MusicVolume': 50}
    monkeypatch.setattr(dw, 'read_wallpaper_config', lambda keys=None: {k: cfg_state.get(k, '') for k in (keys or [])})
    monkeypatch.setattr(dw, 'write_wallpaper_config', lambda u: (cfg_state.update(u), u)[1])

    player_state = {
        'playing': True, 'url': dw.path_to_wallpaper_url(t_a),
        'title': 'Song A', 'artist': 'Art A', 'current_pos': 12.0, 'dur': 120.0, 'status': 'Playing',
    }
    sent_cmds: list[tuple[str, object]] = []

    def fake_http(path, payload=None, timeout=1.5):
        if path == '/health':
            return {'ok': True}
        if path == '/state':
            return {'ok': True, 'state': dict(player_state)}
        if path == '/command':
            cmd, arg = payload['cmd'], payload.get('arg')
            sent_cmds.append((cmd, arg))
            if cmd == 'playFromPlaylist':
                t = t_b if cfg_state['MusicPlaylist'] == 'Beta' else t_a
                player_state.update({'playing': True, 'url': dw.path_to_wallpaper_url(t), 'title': t.stem, 'artist': ''})
            elif cmd == 'playUrl' and isinstance(arg, dict):
                player_state.update({'playing': True, 'url': arg['url'], 'title': arg['name'], 'artist': ''})
            elif cmd == 'next':
                player_state.update({'playing': True, 'url': dw.path_to_wallpaper_url(t_b), 'title': 'Song B', 'artist': 'Art B'})
            elif cmd == 'seekOffset':
                player_state['current_pos'] = min(120.0, player_state['current_pos'] + float(arg))
            elif cmd == 'setPos':
                player_state['current_pos'] = float(arg)
            return {'ok': True, 'cmd': cmd}
        raise AssertionError(path)

    monkeypatch.setattr(dw, '_mpris_http', fake_http)

    nxt = actions.run_tool('wallpaper_music', {'action': 'next_playlist'})
    assert 'Beta' in nxt
    assert cfg_state['MusicPlaylist'] == 'Beta'

    prv = actions.run_tool('wallpaper_music', {'action': 'previous_playlist'})
    assert 'Alpha' in prv
    assert cfg_state['MusicPlaylist'] == 'Alpha'

    qn = actions.run_tool('wallpaper_music', {'action': 'queue_next', 'query': 'Song B'})
    assert 'tocar a seguir' in qn
    qa = actions.run_tool('wallpaper_music', {'action': 'queue_add', 'query': 'Song A'})
    assert 'fim da fila' in qa
    qc = actions.run_tool('wallpaper_music', {'action': 'queue_clear'})
    assert 'limpa' in qc

    sk = actions.run_tool('wallpaper_music', {'action': 'seek', 'position': '1:10'})
    assert '1:10 / 2:00' in sk
    assert ('setPos', 70.0) in sent_cmds

    sf = actions.run_tool('wallpaper_music', {'action': 'sleep_fade', 'seconds': 15})
    assert '15 s' in sf and ('sleepFade', 15) in sent_cmds

    # Favoritar via fake subprocess
    fake_script = tmp_path / 'organizar.py'
    fake_script.write_text('#!/usr/bin/env python3\n', encoding='utf-8')
    monkeypatch.setattr(dw, '_organizar_script', lambda: fake_script)
    monkeypatch.setattr(
        dw.subprocess, 'run',
        lambda cmd, **_kw: type('R', (), {
            'returncode': 0,
            'stdout': json.dumps({'ok': True, 'favorite': True}) if 'favoritar' in cmd else 'cambrith_wallpaper\n',
            'stderr': '',
        })(),
    )
    monkeypatch.setattr(dw.shutil, 'which', lambda _c: '/usr/bin/playerctl')
    fav = actions.run_tool('wallpaper_music', {'action': 'favorite', 'query': 'Song B'})
    assert 'favoritas' in fav

    # actions.media('next') roteia para wallpaper_music quando cambrith_wallpaper está ativo
    monkeypatch.setattr(
        actions.subprocess, 'run',
        lambda cmd, **_kw: type('R', (), {
            'returncode': 0,
            'stdout': 'cambrith_wallpaper\n' if '-l' in cmd else 'Playing\n',
            'stderr': '',
        })(),
    )
    med = actions.run_tool('media', {'action': 'next'})
    assert 'Próxima música: Art B — Song B.' == med


def test_ai_agents_status_with_computer_use(monkeypatch, tmp_path):
    """ai_agents_status combina agentes.py com detecção real de Computer Use (cursor e MCP)."""
    import json
    from minerva_voice import actions, desktop_widgets as dw

    # Config falsa do computer-use-linux
    cu_cfg = tmp_path / 'agentes.json'
    cu_cfg.write_text(json.dumps([
        {'id': 'claude', 'nome': 'Claude', 'padroes': ['claude']},
        {'id': 'antigravity', 'nome': 'Antigravity', 'padroes': ['antigravity']},
        {'id': 'minerva', 'nome': 'Minerva', 'padroes': ['minerva', 'auren']},
    ]), encoding='utf-8')
    kcm = tmp_path / 'kcminputrc'
    kcm.write_text('[Mouse]\ncursorTheme=cambrith-agente-claude\n', encoding='utf-8')

    # Árvore falsa /proc com claude pai (100) -> computer-use-linux.bin (200) + indicator (300)
    proc_root = tmp_path / 'proc'
    for pid, ppid, comm, cmdline, env in [
        (100, 1, 'claude', b'/usr/bin/claude\x00', b''),
        (200, 100, 'computer-use-li', b'/opt/computer-use-linux.bin\x00mcp\x00', b'COMPUTER_USE_LINUX_AGENT_NAME=Claude\x00'),
        (300, 1, 'computer-use-li', b'/opt/computer-use-linux-indicator\x00', b''),
    ]:
        pdir = proc_root / str(pid)
        pdir.mkdir(parents=True)
        (pdir / 'stat').write_text(f'{pid} ({comm}) S {ppid} 1 1 0 -1 0 0 0 0 0 0 0 0 20 0 1 0 1 0 0\n')
        (pdir / 'cmdline').write_bytes(cmdline)
        (pdir / 'environ').write_bytes(env)

    cu = dw.detect_computer_use(
        proc_root=proc_root, kcminputrc=kcm, agents_cfg=cu_cfg,
        runtime_dir=tmp_path, prev_cursor_path=tmp_path / 'missing-prev',
    )
    assert cu['active_now'] is True
    assert cu['active_agent_id'] == 'claude'
    assert cu['indicator_running'] is True
    assert cu['mcp_counts'] == {'claude': 1}

    fake_script = tmp_path / 'agentes.py'
    fake_script.write_text('#!/usr/bin/env python3\n', encoding='utf-8')
    monkeypatch.setattr(dw, '_agentes_script', lambda: fake_script)

    fake_payload = {
        'ok': True,
        'summary': {'working': 1, 'waiting': 1, 'idle': 2, 'sessions': 4, 'sessions_today': 7},
        'agents': [
            {
                'id': 'claude', 'name': 'Claude', 'state': 'run', 'state_label': 'Editando arquivo',
                'focus': 'Corrigindo shader', 'title': 'Hyprland', 'project': 'hypr3d',
                'meta': 'Opus 5.5', 'count': 2, 'active_count': 1,
            },
            {
                'id': 'antigravity', 'name': 'Antigravity', 'state': 'wait', 'state_label': 'Aguardando usuário',
                'focus': 'Revisão de plano', 'title': 'Widgets KDE', 'project': 'minerva',
                'meta': 'Gemini 4', 'count': 1, 'active_count': 0,
            },
        ],
        'recent': [{'id': 'codex', 'name': 'Codex', 'title': 'Build test'}],
    }
    monkeypatch.setattr(
        dw.subprocess, 'run',
        lambda *a, **kw: type('R', (), {'returncode': 0, 'stdout': json.dumps(fake_payload), 'stderr': ''})(),
    )
    monkeypatch.setattr(dw, 'detect_computer_use', lambda: cu)

    report = actions.run_tool('ai_agents_status', {'include_recent': True})
    assert '1 trabalhando, 1 esperando resposta' in report
    assert 'Claude está controlando o computador agora' in report
    assert 'Claude [usando o computador agora]' in report
    assert 'Antigravity' in report and 'esperando sua resposta' in report
    assert 'Recentes: Codex: Build test.' in report

    filtered = actions.run_tool('ai_agents_status', {'agent': 'antigravity'})
    assert 'Antigravity' in filtered and 'Editando arquivo' not in filtered


def test_mcp_and_live_expose_desktop_widget_tools():
    """As 3 novas ferramentas estão em actions, Gemini Live (_PARALLEL_TOOLS/friendly) e minerva_os_mcp."""
    import sys
    from pathlib import Path
    from minerva_voice import actions, live

    names = {d['name'] for d in actions.TOOL_DECLARATIONS}
    for tname in ('desktop_widgets', 'wallpaper_music', 'ai_agents_status'):
        assert tname in names
        assert tname in live._PARALLEL_TOOLS
        decl = next(d for d in actions.TOOL_DECLARATIONS if d['name'] == tname)
        # Gemini Live rejeita OBJECT sem properties
        for pname, prop in (decl.get('parameters', {}).get('properties') or {}).items():
            if prop.get('type') == 'OBJECT':
                assert prop.get('properties'), f'{tname}.{pname} OBJECT sem properties'

    assert 'widgets' in live.friendly('desktop_widgets', {'action': 'enable', 'widget': 'chuva'}).lower()
    assert 'música' in live.friendly('wallpaper_music', {'action': 'play_track', 'query': 'Numb'}).lower()
    assert 'claude' in live.friendly('ai_agents_status', {'agent': 'Claude'}).lower()

    mcp_dir = str(Path(__file__).resolve().parents[2] / 'tools' / 'minerva-os-mcp')
    if mcp_dir not in sys.path:
        sys.path.insert(0, mcp_dir)
    import minerva_os_mcp

    mcp_names = {t['name'] for t in minerva_os_mcp.TOOLS}
    for tname in ('desktop_widgets', 'wallpaper_music', 'ai_agents_status'):
        assert tname in mcp_names
        assert tname in minerva_os_mcp.HANDLERS


def test_is_off_command_ptbr_variants_and_safety():
    """Reconhece pedidos naturais para encerrar a Minerva sem confundir com PC/apps/widgets."""
    from minerva_voice.wake import is_off_command

    for phrase in (
        'Encerre-se.',
        'Pode se encerrar',
        'Minerva, encerre-se',
        'Desativa',
        'Para de ouvir',
        'Tchau, Minerva',
        'Dispensada',
        'Pode descansar, obrigado',
        'Desliga a escuta por favor',
    ):
        assert is_off_command(phrase), f'Deveria reconhecer: {phrase!r}'

    for unsafe in (
        'Desliga o computador',
        'Encerra o Firefox',
        'Desativa a chuva',
        'Para a música',
        'Fecha a janela do WhatsApp',
        'Desliga o som do sistema',
    ):
        assert not is_off_command(unsafe), f'Não deveria encerrar a Minerva para: {unsafe!r}'


def test_live_cancelled_during_preconnect_does_not_deadlock_state_lock():
    """Reproduz o bug das 14:34:46: standby chegando durante pre_ws não engole CancelledError nem trava o lock."""
    from minerva_voice.live import GeminiLive

    class HangingPreWS:
        closed = False
        close_code = None

        async def close(self):
            self.closed = True

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(10)
            raise StopAsyncIteration

    async def go():
        d, states = make_daemon()
        d.s.wake = True
        # Mantém detector falso simples para standby completar rápido
        d.vad = FakeVAD()
        d.spotter = type('S', (), {'reset': lambda self: None, 'push': lambda self, _f: '', 'finish': lambda self: ''})()
        d.detector = type('D', (), {'voiceprint': None, 'warm': lambda self: None, 'check': lambda self, *_a, **_kw: (False, '', '')})()

        live = GeminiLive(d, 'models/x', 'Kore', 'k', False)
        d.live = live
        await d.mic.start()
        d.set_state('starting', 'Conectando…')
        d.live_task = asyncio.create_task(live.run(d.mic, pre_ws=HangingPreWS()))
        await asyncio.sleep(0.03)

        await asyncio.wait_for(d.standby(play_bye_chime=True), timeout=2.5)
        assert not d._state_lock.locked()
        assert d.state == 'standby'
        assert states[-1] == 'standby'
        await d.pause()

    asyncio.run(go())


def test_desligar_minerva_tool_closes_and_plays_down_chime():
    """desligar_minerva emite bye, toca chime(down=True) antes de parar player e entra em standby/idle."""
    from minerva_voice.live import GeminiLive
    from minerva_voice.wake import chime

    async def run_case(wake_enabled: bool, expected_state: str):
        d, states = make_daemon()
        d.s.wake = wake_enabled
        if wake_enabled:
            d.vad = FakeVAD()
            d.spotter = type('S', (), {'reset': lambda self: None, 'push': lambda self, _f: '', 'finish': lambda self: ''})()
            d.detector = type('D', (), {'voiceprint': None, 'warm': lambda self: None, 'check': lambda self, *_a, **_kw: (False, '', '')})()

        live = GeminiLive(d, 'models/x', 'Kore', 'k', False)
        live.ws = type('WS', (), {'send': lambda self, _m: asyncio.sleep(0)})()
        d.live = live
        events = []
        d.emit = events.append
        d.set_state('listening')

        # Intercepta stop para garantir que chime(down=True) tocou antes do player.stop() no modo wake=False
        orig_stop = d.player.stop
        played_at_stop = []

        async def checked_stop():
            played_at_stop.append(list(d.player.played))
            await orig_stop()

        d.player.stop = checked_stop

        await live._tools([{'id': '1', 'name': 'desligar_minerva', 'args': {}}])
        assert live._closing is True
        assert live._off_task is not None
        await asyncio.wait_for(live._off_task, timeout=3.0)

        assert any(ev.get('t') == 'bye' for ev in events)
        assert d.state == expected_state
        expected_len = chime(down=True).size
        assert expected_len in d.player.played
        if not wake_enabled:
            assert played_at_stop and expected_len in played_at_stop[-1]
        await d.pause()

    asyncio.run(run_case(True, 'standby'))
    asyncio.run(run_case(False, 'idle'))


def test_live_off_command_fallback_when_model_forgets_tool():
    """Reproduz o turno das 14:35:50: modelo responde 'Tá bem, encerrando.' sem tool; fallback encerra mesmo assim."""
    from minerva_voice.live import GeminiLive
    from minerva_voice.wake import chime

    async def go():
        d, _ = make_daemon()
        d.s.wake = True
        d.vad = FakeVAD()
        d.spotter = type('S', (), {'reset': lambda self: None, 'push': lambda self, _f: '', 'finish': lambda self: ''})()
        d.detector = type('D', (), {'voiceprint': None, 'warm': lambda self: None, 'check': lambda self, *_a, **_kw: (False, '', '')})()

        live = GeminiLive(d, 'models/x', 'Kore', 'k', False)
        live.ws = type('WS', (), {'send': lambda self, _m: asyncio.sleep(0)})()
        d.live = live
        events = []
        d.emit = events.append
        d.set_state('listening')

        await live._on_message({'serverContent': {'inputTranscription': {'text': 'Encerre-se.'}}})
        await live._on_message({'serverContent': {'outputTranscription': {'text': 'Tá bem, encerrando.'}, 'turnComplete': True}})
        assert live._closing is True
        assert live._off_task is not None
        await asyncio.wait_for(live._off_task, timeout=3.0)

        assert any(ev.get('t') == 'bye' for ev in events)
        assert chime(down=True).size in d.player.played
        assert d.state == 'standby'
        await d.pause()

    asyncio.run(go())


def test_closing_chime_waveform_and_standby_plays_chime_from_active():
    """chime(down=True) tem forma de onda audível/suave e standby só toca som ao encerrar conversa ativa."""
    import numpy as np
    from minerva_voice.wake import chime

    wave = chime(down=True)
    assert wave.dtype == np.float32
    assert 0.35 <= wave.size / 24000 <= 0.60
    peak = float(np.max(np.abs(wave)))
    assert 0.18 <= peak <= 0.40
    assert float(np.max(np.abs(wave[-600:]))) == 0.0  # cauda silenciosa para não cortar no paplay

    async def go():
        d, _ = make_daemon()
        d.s.wake = True
        d.vad = FakeVAD()
        d.spotter = type('S', (), {'reset': lambda self: None, 'push': lambda self, _f: '', 'finish': lambda self: ''})()
        d.detector = type('D', (), {'voiceprint': None, 'warm': lambda self: None, 'check': lambda self, *_a, **_kw: (False, '', '')})()

        # Boot (starting -> standby) NÃO toca som de encerramento
        await d.standby()
        assert d.player.played == []

        # Encerramento explícito saindo de listening TOCA som de encerramento
        d.set_state('listening')
        await d.standby(play_bye_chime=True)
        assert chime(down=True).size in d.player.played
        await d.pause()

    asyncio.run(go())


