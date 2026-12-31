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
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True, wake_isolated_only=False))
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
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True, wake_isolated_only=False))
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
    spot._strict = FakeRec(['', 'minerva', 'minerva'], final='minerva')
    spot._loose = FakeRec(['minerva', 'minerva', 'minerva'], final='minerva')
    spot._strict_fired = False
    spot._loose_fired = False
    spot._strict_streak = 0
    spot.saw_confusable = False
    spot.saw_lead = False

    frame = np.zeros(FRAME, dtype=np.float32)
    assert spot.push(frame) == 'weak'
    assert spot.push(frame) == ''  # 1/2 parcial consecutivo ainda não é 'strong'
    assert spot.push(frame) == 'strong'  # 2/2 estável dispara 'strong'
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
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True, wake_isolated_only=False))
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
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True, wake_isolated_only=False))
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
        d2 = VoiceDaemon(Settings(gemini_api_key='x', wake=True, wake_isolated_only=False))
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
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True, wake_isolated_only=False))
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
        d = VoiceDaemon(Settings(gemini_api_key='k', wake=True, wake_speaker_gate=True, wake_isolated_only=False), vad=FakeVAD())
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
    for tname in ('desktop_widgets', 'desktop_weather', 'wallpaper_music', 'ai_agents_status'):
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
    assert 'tempo' in live.friendly('desktop_weather', {'action': 'status'}).lower()

    mcp_dir = str(Path(__file__).resolve().parents[2] / 'tools' / 'minerva-os-mcp')
    if mcp_dir not in sys.path:
        sys.path.insert(0, mcp_dir)
    import minerva_os_mcp

    mcp_names = {t['name'] for t in minerva_os_mcp.TOOLS}
    for tname in ('desktop_widgets', 'desktop_weather', 'wallpaper_music', 'ai_agents_status'):
        assert tname in mcp_names
        assert tname in minerva_os_mcp.HANDLERS


def test_desktop_weather_reads_snapshot_provider_and_switches_provider(monkeypatch, tmp_path):
    """desktop_weather lê snapshot ao vivo (provedor, votos, alertas INMET) e troca provedor no Plasma."""
    import json
    import time
    from minerva_voice import actions, desktop_widgets as dw

    snap = tmp_path / 'clima_atual.json'
    cache = tmp_path / 'clima.json'
    snap.write_text(json.dumps({
        'ok': True, 'v': 5, 'cidade': 'Petrópolis, Rio de Janeiro', 'provider_id': 'consenso',
        'fonte': 'Consenso (ECMWF IFS · Open-Meteo · MET Norway)',
        'temp': 19, 'feels_like': 21, 'humidity': 98, 'dew_point': 19,
        'wind_kmh': 7, 'wind_gusts_kmh': 16, 'wind_dir_cardinal': 'SE',
        'pressure_hpa': 1014, 'cloud_cover': 100, 'uv_text': '2 · Baixo',
        'aqi_eu': 35, 'aqi_label': 'Razoável', 'pm2_5': 4.4,
        'sun_label': 'Pôr do sol', 'sun_time': '18:34',
        'rain_headline': 'Chuva fraca · 0,4 mm/h', 'rain_detail': 'Deve seguir pelas próximas 2h · acumulado hoje 25 mm',
        'rain_confidence': 'Alta', 'rain_votes': {'agree': 3, 'total': 3, 'label': '3/3 fontes'},
        'precip_today': '25 mm', 'today_min': 17, 'today_max': 22,
        'sources_used': [
            {'id': 'ecmwf', 'name': 'ECMWF IFS', 'temp': 19.3, 'precip_mmh': 0.44, 'raining': True, 'desc': 'Chuva'},
            {'id': 'metno', 'name': 'MET Norway', 'temp': 19.7, 'precip_mmh': 1.2, 'raining': True, 'desc': 'Chuva forte'},
        ],
        'minutely_15': [{'hora': '14:45', 'mm': 0.4}, {'hora': '15:00', 'mm': 0.3}],
        'alerts': [{'title': 'Tempestade', 'severity': 'Perigo', 'level': 2, 'until': '23:59'}],
        'hourly': [{'hora': '15h', 'temp': 19, 'prob': 95}],
        'daily': [{'dia': 'Sex', 'min': 18, 'max': 27, 'prob': 98, 'desc': 'Chuva'}],
        'updated_at': '14:50', 'ts': round(time.time()),
    }, ensure_ascii=False), encoding='utf-8')

    monkeypatch.setattr(dw, 'WEATHER_CURRENT_FILE', snap)
    monkeypatch.setattr(dw, 'WEATHER_CACHE_FILE', cache)
    cfg = {'WeatherCity': 'Petrópolis, Rio de Janeiro', 'WeatherProvider': 'consenso', 'WeatherRefreshMin': 15, 'WeatherShowAlerts': True, 'ClockShowWeather': True}
    monkeypatch.setattr(dw, 'read_wallpaper_config', lambda keys=None: {k: cfg.get(k) for k in (keys or cfg)})
    writes = []
    monkeypatch.setattr(dw, 'write_wallpaper_config', lambda upd: (cfg.update(upd), writes.append(upd), upd)[-1])
    monkeypatch.setattr(dw, '_run_sistema_clima', lambda city, prov, force=False, include_alerts=True, ttl_sec=900: {
        'ok': True, 'v': 5, 'cidade': city, 'provider_id': prov, 'fonte': dw.WEATHER_PROVIDERS[prov],
        'temp': 20, 'feels_like': 22, 'humidity': 95, 'dew_point': 19, 'wind_kmh': 8, 'wind_gusts_kmh': 14,
        'wind_dir_cardinal': 'S', 'pressure_hpa': 1014, 'cloud_cover': 90, 'uv_text': '2 · Baixo',
        'aqi_eu': 0, 'aqi_label': '', 'pm2_5': 0, 'sun_label': 'Pôr do sol', 'sun_time': '18:34',
        'rain_headline': 'Chuva fraca', 'rain_detail': 'Chuva nas próximas horas', 'rain_confidence': 'Alta',
        'rain_votes': {}, 'precip_today': '12 mm', 'today_min': 17, 'today_max': 22,
        'sources_used': [], 'minutely_15': [], 'alerts': [], 'hourly': [], 'daily': [], 'updated_at': '14:52',
    })

    report = actions.run_tool('desktop_weather', {'action': 'status'})
    assert 'Petrópolis, Rio de Janeiro' in report
    assert 'Consenso (ECMWF IFS · Open-Meteo · MET Norway)' in report
    assert '3/3 fontes' in report
    assert 'Alertas oficiais INMET: Tempestade (Perigo até 23:59)' in report
    assert 'Qualidade do ar: 35 (Razoável' in report

    provs = actions.run_tool('desktop_weather', {'action': 'providers'})
    assert 'consenso:' in provs and '(ativo agora)' in provs

    switched = actions.run_tool('desktop_weather', {'action': 'set_provider', 'provider': 'yr.no'})
    assert writes[-1] == {'WeatherProvider': 'metno'}
    assert 'MET Norway (Yr.no)' in switched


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


def test_wake_match_blocks_false_positives_and_loose_leads():
    """Palavras parecidas e falas soltas antes do nome são rejeitadas; chamamentos reais continuam aceitos."""
    from minerva_voice.wake import match

    for false_phrase in (
        'minera',
        'mineral',
        'me enerva muito isso',
        'que não dá Minerva',
        'mas eu vi Minerva',
        'conversa',
        'reserva agora',
        'eu estava falando da Minerva ontem',
    ):
        assert match(false_phrase)[0] is False, false_phrase

    assert match('Minerva') == (True, '')
    assert match('Ei Minerva, abre o navegador') == (True, 'abre o navegador')
    assert match('O que é Minerva, que horas são?') == (True, 'que horas são?')
    assert match('Mi nerva, pausa') == (True, 'pausa')
    assert match('Aminerva, toca música') == (True, 'toca música')


def test_fast_spotter_requires_stability_confidence_and_no_unk_lead():
    """Exige estabilidade em parciais, recusa [unk] antes do nome e valida conf/duração no Result."""
    import json
    from minerva_voice.wake import FastSpotter

    class Rec:
        def __init__(self, steps, final=None):
            self.steps = list(steps)
            self.final = final or {'text': ''}

        def AcceptWaveform(self, _pcm):
            return bool(self.steps and self.steps[0][0] == 'res')

        def PartialResult(self):
            kind, val = self.steps.pop(0) if self.steps else ('par', '')
            return json.dumps({'partial': val})

        def Result(self):
            kind, val = self.steps.pop(0)
            return json.dumps(val)

        def FinalResult(self):
            return json.dumps(self.final)

        def Reset(self):
            pass

    def make_spot(strict_steps, final=None):
        spot = FastSpotter.__new__(FastSpotter)
        spot._strict = Rec(strict_steps, final=final)
        spot._loose = Rec([])
        spot._strict_fired = False
        spot._loose_fired = False
        spot._strict_streak = 0
        spot.saw_confusable = False
        spot.saw_lead = False
        return spot

    frame = np.zeros(FRAME, dtype=np.float32)

    # 1) 1 parcial isolado + mudança para 'minha': não dispara 'strong'
    s1 = make_spot([('par', 'minerva'), ('par', 'minha')])
    assert [s1.push(frame) for _ in range(2)] == ['', '']

    # 2) '[unk] minerva' em STRICT é recusado
    s2 = make_spot([('par', '[unk] minerva'), ('par', '[unk] minerva')])
    assert [s2.push(frame) for _ in range(2)] == ['', '']

    # 3) Result com conf < 0.58 (>= 0.40) rebaixa para 'weak'
    s3 = make_spot([('res', {'text': 'minerva', 'result': [{'word': 'minerva', 'conf': 0.48, 'start': 0.1, 'end': 0.65}]})])
    assert s3.push(frame) == 'weak'

    # 4) Result com duração muito curta (0.12 s) é ignorado
    s4 = make_spot([('res', {'text': 'minerva', 'result': [{'word': 'minerva', 'conf': 0.99, 'start': 0.1, 'end': 0.22}]})])
    assert s4.push(frame) == ''

    # 5) Result com conf >= 0.58 e duração 0.55 s dispara 'strong'
    s5 = make_spot([('res', {'text': 'minerva', 'result': [{'word': 'minerva', 'conf': 0.92, 'start': 0.1, 'end': 0.65}]})])
    assert s5.push(frame) == 'strong'

    # 6) Parcial transitório de confusável ('minha') seguido de 2 parciais estáveis 'minerva'
    # dispara 'strong' e limpa saw_confusable; já uma fala que fica em 'minha' preserva saw_confusable.
    s6 = make_spot([('par', 'minha'), ('par', 'minerva'), ('par', 'minerva')])
    assert [s6.push(frame) for _ in range(3)] == ['', '', 'strong']
    assert s6.saw_confusable is False

    s7 = make_spot([('par', 'minha'), ('res', {'text': 'minha', 'result': []})])
    assert [s7.push(frame) for _ in range(2)] == ['', '']
    assert s7.saw_confusable is True


def test_daemon_gates_vosk_strong_with_voiceprint():
    """Vosk 'strong' passa pelo VoicePrint: rejeita voz fora do perfil, aprova voz do Mestre,
    e usa Whisper estrito na faixa limítrofe."""
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    class SpotStrong:
        def __init__(self):
            self.n = 0
            self.saw_confusable = False
            self.saw_lead = False

        def reset(self):
            self.n = 0

        def push(self, _f):
            self.n += 1
            return 'strong' if self.n == 10 else ''

        def finish(self):
            return ''

    async def run_case(vp_score, whisper_ok):
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True, wake_speaker_gate=True, wake_isolated_only=False), vad=FakeVAD())
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.spotter = SpotStrong()
        whisper_calls = []

        class VP:
            accept = 2.94
            instant = 2.77
            strong_accept = 3.20

            def score(self, _a):
                return vp_score

        class Det:
            voiceprint = VP()

            def check(self, _a, max_s=2.4, *, strict_verify=None):
                whisper_calls.append(strict_verify)
                return (True, '', 'Minerva') if whisper_ok else (False, '', 'outra coisa')

        d.detector = Det()
        woke = []

        async def fake_wake(request='', audio=None, announced=False):
            woke.append(announced)

        d.wake = fake_wake
        d._announce_wake = lambda heard: None
        await d.mic.start()
        for p in [0.9] * 14 + [0.0] * 26:
            d.mic.queue.put_nowait(np.full(FRAME, p, np.float32))
        loop_t = asyncio.create_task(d._wake_loop())
        d.wake_task = loop_t
        await asyncio.sleep(0.12)
        if not loop_t.done():
            loop_t.cancel()
            try:
                await loop_t
            except asyncio.CancelledError:
                pass
        return woke, whisper_calls

    # Perfil distante e sinal forte exigem confirmação independente do nome.
    for confirmed in (True, False):
        woke1, w1 = asyncio.run(run_case(3.80, confirmed))
        assert woke1 == ([True] if confirmed else []) and w1 == [True]

    # Caso 2: voz dentro do perfil (2.20 e 3.05 < strong_accept=3.20) -> acorda na hora sem Whisper
    for own_score in (2.20, 3.05):
        woke2, w2 = asyncio.run(run_case(own_score, False))
        assert woke2 == [True] and w2 == []

    # Caso 3: faixa limítrofe (3.28 entre strong_accept=3.20 e 3.38) -> chama Whisper e só acorda se confirmar
    woke3_no, w3_no = asyncio.run(run_case(3.28, False))
    assert woke3_no == [] and w3_no == [None]
    woke3_yes, w3_yes = asyncio.run(run_case(3.28, True))
    assert woke3_yes == [True] and w3_yes == [None]


def test_daemon_never_wakes_on_weak_without_strict_whisper():
    """Sinal 'weak' nunca acorda apenas via VoicePrint (sem vp.instant); exige Whisper (strict se saw_confusable)."""
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    class SpotWeak:
        def __init__(self, confusable=False):
            self.n = 0
            self.saw_confusable = confusable
            self.saw_lead = False

        def reset(self):
            self.n = 0

        def push(self, _f):
            self.n += 1
            return 'weak' if self.n == 10 else ''

        def finish(self):
            return ''

    async def go(whisper_ok, confusable=False):
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True, wake_speaker_gate=True, wake_isolated_only=False), vad=FakeVAD())
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.spotter = SpotWeak(confusable=confusable)
        whisper_calls = []

        class VP:
            accept = 2.94
            instant = 2.77
            strong_accept = 3.20

            def score(self, _a):
                return 1.20  # bem abaixo do antigo vp.instant

        class Det:
            voiceprint = VP()

            def check(self, _a, max_s=2.4, *, strict_verify=None):
                whisper_calls.append(strict_verify)
                return (True, '', 'Minerva') if whisper_ok else (False, '', 'Menina')

        d.detector = Det()
        woke = []

        async def fake_wake(request='', audio=None, announced=False):
            woke.append(announced)

        d.wake = fake_wake
        d._announce_wake = lambda heard: None
        await d.mic.start()
        for p in [0.9] * 14 + [0.0] * 26:
            d.mic.queue.put_nowait(np.full(FRAME, p, np.float32))
        loop_t = asyncio.create_task(d._wake_loop())
        d.wake_task = loop_t
        await asyncio.sleep(0.12)
        if not loop_t.done():
            loop_t.cancel()
            try:
                await loop_t
            except asyncio.CancelledError:
                pass
        return woke, whisper_calls

    woke_no, calls_no = asyncio.run(go(False, confusable=False))
    assert woke_no == [] and calls_no == [None]
    woke_yes, calls_yes = asyncio.run(go(True, confusable=False))
    assert woke_yes == [True] and calls_yes == [None]
    woke_conf, calls_conf = asyncio.run(go(False, confusable=True))
    assert woke_conf == [] and calls_conf == [True]


def test_wake_detector_filters_high_no_speech_prob_hallucinations():
    """Segmentos do Whisper com no_speech_prob alto ou avg_logprob muito baixo são descartados."""
    from types import SimpleNamespace
    from minerva_voice.wake import WakeDetector

    det = WakeDetector()
    fake_segs = [
        SimpleNamespace(text='Minerva', no_speech_prob=0.82, avg_logprob=-0.4),
        SimpleNamespace(text='Minerva', no_speech_prob=0.12, avg_logprob=-1.60),
    ]
    det._model = SimpleNamespace(transcribe=lambda *a, **kw: (fake_segs, None))
    assert det.transcribe(np.ones(16000, np.float32)) == ''

    valid_segs = [SimpleNamespace(text=' Minerva.', no_speech_prob=0.15, avg_logprob=-0.45)]
    det._model = SimpleNamespace(transcribe=lambda *a, **kw: (valid_segs, None))
    assert det.transcribe(np.ones(16000, np.float32)) == 'Minerva.'


def test_kwin_build_tile_tree_presets_ratios_and_custom():
    """Construtor nativo de árvore Super+T normaliza pesos, suporta todos os presets e valida árvore custom."""
    from minerva_voice.kwin_windows import KWinWindowError, build_tile_tree

    t50 = build_tile_tree('halves', ratios=[50, 50])
    assert t50 == {'layoutDirection': 'horizontal', 'tiles': [{'width': 0.5}, {'width': 0.5}]}

    t60 = build_tile_tree('metades', ratios=[60, 40])
    assert t60['tiles'] == [{'width': 0.6}, {'width': 0.4}]

    tuw = build_tile_tree('ultrawide')
    assert tuw['tiles'] == [{'width': 0.25}, {'width': 0.5}, {'width': 0.25}]

    t3 = build_tile_tree('thirds')
    assert len(t3['tiles']) == 3 and abs(sum(x['width'] for x in t3['tiles']) - 1.0) < 1e-4

    tms = build_tile_tree('master_stack', ratios=[70, 30], count=3)
    assert tms['layoutDirection'] == 'horizontal'
    assert tms['tiles'][0]['width'] == 0.7 and tms['tiles'][1]['layoutDirection'] == 'vertical'
    assert len(tms['tiles'][1]['tiles']) == 2

    tgrid = build_tile_tree('grid_2x2')
    assert len(tgrid['tiles']) == 2 and all(len(col['tiles']) == 2 for col in tgrid['tiles'])

    trows = build_tile_tree('rows', ratios=[30, 70])
    assert trows['layoutDirection'] == 'vertical' and trows['tiles'] == [{'height': 0.3}, {'height': 0.7}]

    custom = build_tile_tree(
        'custom',
        layout_tree={
            'layoutDirection': 'horizontal',
            'tiles': [
                {'width': 2},
                {'layoutDirection': 'vertical', 'width': 1, 'tiles': [{'height': 1}, {'height': 3}]},
            ],
        },
    )
    assert abs(custom['tiles'][0]['width'] - 0.666667) < 1e-4
    assert custom['tiles'][1]['tiles'] == [{'height': 0.25}, {'height': 0.75}]

    with pytest.raises(KWinWindowError):
        build_tile_tree('inexistente')
    with pytest.raises(KWinWindowError):
        build_tile_tree('halves', ratios=[0, 50])


def test_kwin_windows_tile_layout_arrange_snap_swap_and_actions(monkeypatch):
    """Gerenciador de janelas resolve monitores via kscreen-doctor, grava KWin Tiling e aplica ações."""
    import json
    from minerva_voice import actions, kwin_windows

    kscreen_out = (
        '\x1b[32mOutput: 1 HDMI-A-1 uuid-hdmi\x1b[0m\n\tenabled\n\tconnected\n\tpriority 1\n'
        '\tGeometry: 0,0 1920x1080\n\tScale: 1\n'
        'Output: 2 eDP-1 uuid-edp\n\tenabled\n\tconnected\n\tpriority 2\n'
        '\tGeometry: 1920,0 1536x864\n\tScale: 1.25\n'
    )
    cmds = []
    js_calls = []

    def fake_run(cmd, **_kw):
        cmds.append(cmd)
        if cmd[:2] == ['kscreen-doctor', '-o']:
            return type('R', (), {'returncode': 0, 'stdout': kscreen_out, 'stderr': ''})()
        if len(cmd) >= 4 and cmd[0] == 'qdbus6' and cmd[3] == 'org.kde.KWin.activeOutputName':
            return type('R', (), {'returncode': 0, 'stdout': 'HDMI-A-1\n', 'stderr': ''})()
        return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

    def fake_kwin_run(js, expect_tag=None, timeout=2.5):
        js_calls.append(js)
        if expect_tag and expect_tag.startswith('MCD_'):
            return json.dumps({'desktopId': 'desk-1', 'desktopName': 'Área 1', 'activeScreen': 'HDMI-A-1'})
        if expect_tag and expect_tag.startswith('MWT_'):
            return json.dumps({
                'ok': True, 'shape': True, 'screen': 'HDMI-A-1', 'padding': 6,
                'slots': [{'slot': 1, 'wPct': 50, 'hPct': 100}, {'slot': 2, 'wPct': 50, 'hPct': 100}],
                'placed': [
                    {'id':'a','tile':[0,0,960,1042],'app': 'Firefox', 'title': 'Mozilla Firefox', 'slot': 1, 'relW': 50, 'relH': 100, 'geom': {'x': 0, 'y': 38, 'w': 960, 'h': 1042}},
                    {'id':'b','tile':[960,0,960,1042],'app': 'Konsole', 'title': 'Konsole', 'slot': 2, 'relW': 50, 'relH': 100, 'geom': {'x': 960, 'y': 38, 'w': 960, 'h': 1042}},
                ],
                'missing': [],
            })
        if expect_tag and expect_tag.startswith('MCHECK_'):
            return json.dumps({'a':{'min':False,'tile':[0,0,960,1042],'geom':[0,0,960,1042]},
                               'b':{'min':False,'tile':[960,0,960,1042],'geom':[960,0,960,1042]}})
        if expect_tag and expect_tag.startswith('MWSI_'):
            return json.dumps({'ok': True, 'id':'b', 'tile':[960,0,960,1042], 'geom':[960,0,960,1042], 'title': 'Konsole', 'slot': 2, 'total': 3})
        if expect_tag and expect_tag.startswith('MWSN_'):
            return json.dumps({'ok': True, 'id':'b', 'tile':[960,0,960,1042], 'geom':[960,0,960,1042], 'title': 'Konsole'})
        if expect_tag and expect_tag.startswith('MWSW_'):
            return json.dumps({'ok': True, 'ids':['a','b'],'goals':[[0,0,960,1042],[960,0,960,1042]], 'a': 'Firefox', 'b': 'Konsole'})
        if expect_tag and expect_tag.startswith('MWWA_'):
            return json.dumps({'ok': True, 'checks':{'a':{'min':False}}, 'msg': 'Ação aplicada.'})
        if expect_tag and expect_tag.startswith('MVD_'):
            return json.dumps({'cur': 'desk-1', 'list': [[1, 'desk-1', 'Área 1'], [2, 'desk-2', 'Trabalho']]})
        if expect_tag and expect_tag.startswith('MGT_'):
            return json.dumps([{'screen': 'HDMI-A-1', 'padding': 4, 'tree': {'dir': 'horizontal', 'wPct': 100, 'hPct': 100, 'windows': [], 'tiles': []}}])
        return '{}'

    fake_apps = [
        actions.App(id='firefox.desktop', path='/x/ff.desktop', name='Firefox', names=['firefox'], match_classes=['firefox']),
        actions.App(id='org.kde.konsole.desktop', path='/x/k.desktop', name='Konsole', names=['konsole'], match_classes=['org.kde.konsole']),
    ]
    monkeypatch.setattr(kwin_windows.subprocess, 'run', fake_run)
    monkeypatch.setattr(kwin_windows.shutil, 'which', lambda x: f'/usr/bin/{x}')
    monkeypatch.setattr(actions, '_kwin_run', fake_kwin_run)
    monkeypatch.setattr(actions, '_kwin_list_windows', lambda: [{'cls': 'firefox', 'desktop': 'firefox', 'name': 'firefox', 'title': 'Mozilla Firefox', 'min': False}, {'cls': 'org.kde.konsole', 'desktop': 'org.kde.konsole', 'name': 'konsole', 'title': 'Konsole', 'min': False}])
    monkeypatch.setattr(actions, 'list_apps', lambda force=False: fake_apps)

    out = actions.run_tool('kwin_windows', {
        'action': 'tile_layout', 'screen': 'externo', 'preset': 'halves', 'ratios': [50, 50], 'padding': 6,
        'assignments': [{'app': 'Firefox', 'slot': 'esquerda'}, {'app': 'Konsole', 'slot': 'direita'}],
    })
    assert 'HDMI-A-1' in out and 'Firefox no espaço 1 (50%×100%)' in out and 'Konsole no espaço 2 (50%×100%)' in out
    assert any(c[:6] == ['kwriteconfig6', '--file', 'kwinrc', '--group', 'Tiling', '--group'] and 'uuid-hdmi' in c for c in cmds)
    assert any(c[-1] == 'org.kde.KWin.reconfigure' for c in cmds)

    assert 'espaço 2 de 3' in actions.run_tool('kwin_windows', {'action': 'snap', 'app': 'Konsole', 'tile_index': 2})
    assert 'posicionada' in actions.run_tool('kwin_windows', {'action': 'snap', 'app': 'Konsole', 'position': 'right'})
    assert 'Troquei' in actions.run_tool('kwin_windows', {'action': 'swap', 'app': 'Firefox', 'target_app': 'Konsole'})
    assert 'Ação aplicada' in actions.run_tool('kwin_windows', {'action': 'window_action', 'app': 'current', 'subaction': 'move_resize', 'x': '10%', 'width': '80%'})
    assert 'Área 1 (atual)' in actions.run_tool('kwin_windows', {'action': 'desktops', 'subaction': 'list'})
    assert 'Edit Tiles' in actions.run_tool('kwin_windows', {'action': 'workspace_action', 'subaction': 'tile_editor'})
    assert 'HDMI-A-1' in actions.run_tool('kwin_windows', {'action': 'get_tiling'})


def test_kde_settings_domains_and_kconfig_security(monkeypatch):
    """Testa domínios principais do KDE Plasma 6, recarga D-Bus, guarda de monitor e bloqueio de path traversal."""
    from minerva_voice import actions, kde_settings

    executed = []

    def fake_run(cmd, **_kw):
        executed.append(cmd)
        if cmd[:2] == ['kscreen-doctor', '-o']:
            return type('R', (), {'returncode': 0, 'stdout': 'Output: 1 HDMI-A-1 uuid-1\n\tenabled\n\tpriority 1\n\tGeometry: 0,0 1920x1080\n\tScale: 1\n', 'stderr': ''})()
        if cmd[:2] == ['plasma-apply-colorscheme', '--list-schemes']:
            return type('R', (), {'returncode': 0, 'stdout': ' * BreezeDark\n* BreezeLight (atual)\n', 'stderr': ''})()
        if cmd[:2] == ['wpctl', 'status']:
            return type('R', (), {'returncode': 0, 'stdout': 'Audio\n ├─ Sinks:\n │  *   45. Headphones [vol: 0.70]\n │      50. HDMI [vol: 1.00]\n ├─ Sources:\n │  *   55. Mic USB\n', 'stderr': ''})()
        if cmd[:2] == ['kcmshell6', '--list']:
            return type('R', (), {'returncode': 0, 'stdout': 'kcm_nightlight - Luz Noturna\nkcm_colors - Cores\n', 'stderr': ''})()
        if cmd[0] == 'qdbus6' and 'DisplaysDBusNames' in cmd:
            return type('R', (), {'returncode': 0, 'stdout': 'display0\n', 'stderr': ''})()
        if cmd[0] == 'qdbus6' and any('GetAll' in c for c in cmd) and 'org.kde.ScreenBrightness.Display' in cmd:
            return type('R', (), {'returncode': 0, 'stdout': 'Brightness: 50\nIsInternal: true\nLabel: Tela Interna\nMaxBrightness: 100\n', 'stderr': ''})()
        if cmd[0] == 'qdbus6' and 'loadedEffects' in cmd:
            return type('R', (), {'returncode': 0, 'stdout': 'blur\nkscreen\n', 'stderr': ''})()
        if cmd[0] == 'kreadconfig6':
            return type('R', (), {'returncode': 0, 'stdout': '2200\n', 'stderr': ''})()
        return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

    monkeypatch.setattr(kde_settings.subprocess, 'run', fake_run)
    monkeypatch.setattr(kde_settings.shutil, 'which', lambda x: f'/usr/bin/{x}')
    monkeypatch.setattr(kde_settings, '_eval_plasma', lambda js: 'OK:painel bottom atualizado.')
    monkeypatch.setattr(kde_settings, '_run_foco', lambda flag: {'active': flag == '--enable'})

    # Aparência com alias escuro -> BreezeDark
    res_app = actions.run_tool('kde_settings', {'domain': 'appearance', 'action': 'set', 'settings': '{"color_scheme":"escuro"}'})
    assert 'BreezeDark' in res_app
    assert ['plasma-apply-colorscheme', 'BreezeDark'] in executed

    # Display: brilho + guarda contra desligar único monitor
    res_br = actions.run_tool('kde_settings', {'domain': 'display', 'action': 'brightness', 'target': 'interno', 'value': '+20'})
    assert '70%' in res_br
    assert any(any('SetBrightness' in tok for tok in c) and '70' in c for c in executed)
    err_dis = actions.run_tool('kde_settings', {'domain': 'display', 'action': 'disable', 'target': 'HDMI-A-1'})
    assert 'único monitor' in err_dis

    # Night Light + KWin reconfigure
    res_nl = actions.run_tool('kde_settings', {'domain': 'night_light', 'action': 'set', 'settings': '{"temperature":3400}'})
    assert 'ativada' in res_nl
    assert any(c[:5] == ['kwriteconfig6', '--file', 'kwinrc', '--group', 'NightColor'] and '3400' in c for c in executed)

    # Power + Connectivity + Panels + Input
    assert 'power-saver' in actions.run_tool('kde_settings', {'domain': 'power', 'action': 'set_profile', 'value': 'economia'})
    assert 'HDMI' in actions.run_tool('kde_settings', {'domain': 'connectivity', 'action': 'set_audio_output', 'target': 'hdmi'})
    assert 'Não Perturbe ativado' in actions.run_tool('kde_settings', {'domain': 'connectivity', 'action': 'dnd_on'})
    assert 'atualizado' in actions.run_tool('kde_settings', {'domain': 'panels', 'action': 'configure', 'target': 'bottom', 'settings': '{"height":44}'})
    assert 'rolagem natural' in actions.run_tool('kde_settings', {'domain': 'input', 'action': 'configure', 'settings': '{"natural_scroll":true}'})

    # KConfig universal + bloqueio de path traversal
    res_cfg = actions.run_tool('kde_settings', {'domain': 'config', 'action': 'config_set', 'file': 'kwinrc', 'group': 'Windows', 'key': 'FocusPolicy', 'value': 'FocusFollowsMouse'})
    assert 'KWin recarregado' in res_cfg
    bad_cfg = actions.run_tool('kde_settings', {'domain': 'config', 'action': 'config_get', 'file': '../passwd', 'group': 'x', 'key': 'y'})
    assert 'inválido' in bad_cfg


def test_kwin_windows_and_kde_settings_exposed_in_mcp_and_live():
    """Ambas ferramentas devem estar declaradas em actions, MCP minerva-os e GeminiLive."""
    import minerva_os_mcp
    from minerva_voice import actions, live
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    decl_names = {d['name'] for d in actions.TOOL_DECLARATIONS}
    assert {'kwin_windows', 'kde_settings'} <= decl_names

    mcp_names = {t['name'] for t in minerva_os_mcp.TOOLS}
    assert {'kwin_windows', 'kde_settings'} <= mcp_names
    assert {'kwin_windows', 'kde_settings'} <= set(minerva_os_mcp.HANDLERS)

    assert {'kwin_windows', 'kde_settings'} <= live._PARALLEL_TOOLS
    assert 'Organizando janelas' in live.friendly('kwin_windows', {'action': 'tile_layout'})
    assert 'brilho' in live.friendly('kde_settings', {'domain': 'display', 'action': 'brightness'})

    d = VoiceDaemon(Settings(gemini_api_key='x'), vad=FakeVAD())
    setup = live.GeminiLive(d, 'models/x', 'Kore', 'k', False)._setup()
    sys_txt = setup['setup']['systemInstruction']['parts'][0]['text']
    assert 'kwin_windows' in sys_txt and 'kde_settings' in sys_txt






def test_window_confirmation_rejected_and_delayed(monkeypatch):
    from minerva_voice import actions
    monkeypatch.setattr(actions, '_kwin_run', lambda *a, **kw: '{"x":{"min":false}}')
    for target in (None, {'min':True}):
        with pytest.raises(actions.ActionError):
            actions._verify_windows({'x': target}, timeout=0)
    samples = iter([None, '{"x":{"min":true}}'])
    monkeypatch.setattr(actions, '_kwin_run', lambda *a, **kw: next(samples))
    actions._verify_windows({'x': {'min':True}})


def test_partial_transcript_precedes_reply_and_late_input_keeps_caption():
    from minerva_voice.live import GeminiLive
    d = VoiceDaemon(Settings(gemini_api_key='x'), vad=FakeVAD())
    events = []
    d.emit = events.append
    live = GeminiLive(d, 'models/x', 'Kore', 'k', False)
    live._user_chunk('Abra')
    live._user_chunk(' a janela')
    assert [e['text'] for e in events] == ['Abra','Abra a janela']
    assert not d.transcript
    live._begin_reply()
    assert len(d.transcript) == 1
    live = GeminiLive(d, 'models/x', 'Kore', 'k', False)
    live._begin_reply()
    live._user_chunk('Teste')
    assert events[-1]['update'] and d.transcript[-1]['text'] == 'Teste'


def test_web_alias_keeps_pwa_identity(monkeypatch):
    from minerva_voice import actions
    app = actions.App(id='FFPWA-X.desktop', path='/x', name='Gmail', names=['gmail'], pwa_id='X')
    monkeypatch.setattr(actions, 'list_apps', lambda: [app])
    assert actions.find_app('Gmail (Web)') == (app, 1.0)


def test_open_checked_cold_start_loading_is_not_error(monkeypatch):
    """App lento (PWA) com processo vivo retorna 'carregando' sem falso Erro; falha real (rc=1) levanta ActionError."""
    from types import SimpleNamespace
    from minerva_voice import actions

    pwa = actions.App(
        id='FFPWA-NETFLIX.desktop', path='/x', name='Netflix', names=['netflix'],
        kind='PWA Firefox (netflix.com)', wm_class='FFPWA-NETFLIX',
        pwa_id='NETFLIX', pwa_domain='netflix.com', match_classes=['ffpwa-netflix'],
    )
    monkeypatch.setattr(actions, 'find_app', lambda q, **_kw: (pwa, 1.0))
    monkeypatch.setattr(actions, '_window_matches', lambda _specs: [set()])

    clock = {'t': 0.0}
    monkeypatch.setattr(actions.time, 'monotonic', lambda: clock['t'])

    def fake_sleep(dt):
        clock['t'] += dt

    monkeypatch.setattr(actions.time, 'sleep', fake_sleep)

    # Caso 1: cold launch vivo (poll() is None) -> sem falso erro!
    def fake_open_alive(_queries, new_window=False):
        tracker = actions._LAUNCH_PROCS.get()
        if tracker is not None:
            tracker['Netflix'] = SimpleNamespace(poll=lambda: None)
        return 'Abrindo Netflix.'

    monkeypatch.setattr(actions, 'open_apps', fake_open_alive)
    out = actions.run_tool('open_app', {'name': 'Netflix'})
    assert not out.startswith('Erro:')
    assert 'Netflix' in out and 'carregando' in out

    # Caso 2: processo morreu com código 1 sem janela -> ActionError real!
    clock['t'] = 0.0

    def fake_open_dead(_queries, new_window=False):
        tracker = actions._LAUNCH_PROCS.get()
        if tracker is not None:
            tracker['Netflix'] = SimpleNamespace(poll=lambda: 1)
        return 'Abrindo Netflix.'

    monkeypatch.setattr(actions, 'open_apps', fake_open_dead)
    out_err = actions.run_tool('open_app', {'name': 'Netflix'})
    assert out_err.startswith('Erro:') and 'código 1' in out_err


def test_list_apps_auto_refreshes_on_mtime_change_and_new_aliases(monkeypatch, tmp_path):
    """Catálogo recarrega imediatamente quando um novo .desktop é criado e resolve aliases dos apps novos."""
    import os
    from minerva_voice import actions

    apps_dir = tmp_path / 'applications'
    apps_dir.mkdir()
    monkeypatch.setattr(actions, '_desktop_dirs', lambda: [apps_dir])
    monkeypatch.setattr(actions, '_PWA_CONFIG', tmp_path / 'missing_pwa.json')
    monkeypatch.setattr(actions, '_CACHE', {'at': 0.0, 'sig': None, 'apps': [], 'inventory': ''})

    d1 = apps_dir / 'app1.desktop'
    d1.write_text('[Desktop Entry]\nType=Application\nName=Bitwarden\nExec=/bin/sh\n', encoding='utf-8')
    names_1 = {a.name for a in actions.list_apps()}
    assert 'Bitwarden' in names_1

    d2 = apps_dir / 'ferretto.desktop'
    d2.write_text('[Desktop Entry]\nType=Application\nName=Plataforma Professor Ferretto\nExec=/bin/sh\n', encoding='utf-8')
    # Força avanço de mtime no diretório para sistemas de arquivo com granularidade grossa
    st = apps_dir.stat()
    os.utime(apps_dir, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    app_f, sc_f = actions.find_app('ferretto')
    assert app_f is not None and app_f.name == 'Plataforma Professor Ferretto' and sc_f >= 0.85

    app_bw, sc_bw = actions.find_app('cofre de senhas')
    assert app_bw is not None and app_bw.name == 'Bitwarden' and sc_bw >= 0.9


def test_media_toggle_from_paused_and_volume_rounding_no_false_error(monkeypatch):
    """media('toggle') calcula goal pelo estado anterior (Playing→Paused / Paused→Playing); volume tolera ±1%."""
    from types import SimpleNamespace
    from minerva_voice import actions

    monkeypatch.setattr(actions.shutil, 'which', lambda cmd: f'/usr/bin/{cmd}')
    monkeypatch.setattr(actions.time, 'sleep', lambda _s: None)

    wp_calls = []
    monkeypatch.setattr(actions, 'wallpaper_music', lambda act: (wp_calls.append(act), 'Tocando.')[1])

    state = {'st': 'Playing'}

    def fake_playerctl(cmd, **_kw):
        if '-l' in cmd:
            return SimpleNamespace(returncode=0, stdout='spotify\n', stderr='')
        if 'status' in cmd:
            return SimpleNamespace(returncode=0, stdout=state['st'] + '\n', stderr='')
        if 'play-pause' in cmd:
            state['st'] = 'Paused' if state['st'] == 'Playing' else 'Playing'
            return SimpleNamespace(returncode=0, stdout='', stderr='')
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(actions.subprocess, 'run', fake_playerctl)
    # Player externo tocando -> pausa com confirmação
    assert actions.media('toggle') == 'Pausado.'
    # Player externo pausado -> delega para wallpaper_music (nunca toca o desktop real no teste)
    assert actions.media('toggle') == 'Tocando.'
    assert wp_calls == ['toggle']

    # Volume com arredondamento ±1% passa; volume travado em 40% para pedido 30% continua dando ActionError
    reads = iter(['Volume: 0.40', 'Volume: 0.49'])

    def fake_wpctl(cmd, **_kw):
        if 'get-volume' in cmd:
            return SimpleNamespace(returncode=0, stdout=next(reads) + '\n', stderr='')
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(actions.subprocess, 'run', fake_wpctl)
    assert '49 por cento' in actions.volume('set', 50)

    monkeypatch.setattr(
        actions.subprocess, 'run',
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout='Volume: 0.40\n', stderr=''),
    )
    with pytest.raises(actions.ActionError):
        actions.volume('set', 30)


def test_live_echo_aware_barge_in_cuts_playback_and_ignores_echo():
    """Eco moderado não interrompe nem vaza para o WebSocket; fala sustentada corta playback e envia pre_roll."""
    from minerva_voice.live import BargeInGate, GeminiLive

    gate = BargeInGate()
    quiet_echo = np.full(512, 0.04, dtype=np.float32)
    loud_user = np.full(512, 0.25, dtype=np.float32)

    # Eco moderado durante voice_level=0.35 nunca dispara
    for _ in range(15):
        assert gate.feed(quiet_echo, mic_rms=0.04, vad_prob=0.80, voice_level=0.35, elapsed_speaking_s=1.0) is None

    # Fala sustentada do Mestre acima do eco dispara após 6 quadros e devolve pre_roll
    triggered = None
    for _ in range(8):
        out = gate.feed(loud_user, mic_rms=0.25, vad_prob=0.95, voice_level=0.35, elapsed_speaking_s=1.0)
        if out is not None:
            triggered = out
            break
    assert triggered is not None and len(triggered) >= 6

    async def go():
        d, states = make_daemon()
        d.vad = lambda _f: 0.95
        d.current_voice_level = lambda: 0.35
        live = GeminiLive(d, 'models/x', 'Kore', 'k', True)
        sent = []

        async def fake_send(msg):
            sent.append(msg)

        live._send = fake_send
        live.ws = object()
        live.speaking = True
        live.play_task = asyncio.create_task(asyncio.sleep(10))
        live._barge_gate.speak_started_at = 0.0  # elapsed >> 0.35 s
        stopped = []

        async def fake_stop():
            stopped.append(True)

        d.player.stop = fake_stop
        d.set_state('speaking')

        await d.mic.start()
        # 1) Eco moderado: não corta nem envia
        for _ in range(8):
            d.mic.queue.put_nowait(quiet_echo)
        # 2) Fala forte do Mestre: corta playback e envia pre_roll
        for _ in range(7):
            d.mic.queue.put_nowait(loud_user)

        sender = asyncio.create_task(live._mic_sender(d.mic))
        await wait_for(lambda: bool(stopped) and len(sent) >= 3, timeout=2.0)
        live.ws = None
        sender.cancel()
        import contextlib
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await sender
        assert stopped, 'Barge-in devia interromper player.stop()'
        assert not live.speaking
        assert d.state == 'listening'
        assert len(sent) >= 3

    asyncio.run(go())


def test_adaptive_pregain_boosts_quiet_speech_and_caps_noise():
    """AdaptivePreGain sobe o ganho em mic limpo, contém em ambiente ruidoso e não clipa picos."""
    from minerva_voice.wake import AdaptivePreGain

    pg = AdaptivePreGain()
    quiet_noise = np.full(FRAME, 0.0002, dtype=np.float32)
    for _ in range(40):
        pg.observe_noise(quiet_noise)
    assert pg.gain > 15.0
    loud_peak = np.full(FRAME, 0.30, dtype=np.float32)
    out_peak = pg.apply(loud_peak)
    assert float(np.max(np.abs(out_peak))) <= 0.98
    assert float(np.max(np.abs(out_peak))) <= 0.86

    pg_noisy = AdaptivePreGain()
    noisy_room = np.full(FRAME, 0.004, dtype=np.float32)
    for _ in range(150):
        pg_noisy.observe_noise(noisy_room)
    assert pg_noisy.gain < 2.0
    pg_noisy.reset()
    assert abs(pg_noisy.noise_floor - 0.0004) < 1e-6


def test_frame_agc_respects_noise_floor_and_amplifies_very_quiet_voice():
    """FrameAGC amplifica voz muito baixa (~0,0008 RMS) e limita o ganho se o ruído de fundo subir."""
    from minerva_voice.wake import FrameAGC

    agc = FrameAGC()
    very_quiet = (0.0011 * np.sin(2 * np.pi * 220 * np.arange(FRAME) / 16000)).astype(np.float32)
    for _ in range(16):
        out = agc.apply(very_quiet, noise_floor=0.0002)
    rms_out = float(np.sqrt(np.mean(out * out)))
    assert rms_out > 0.02
    assert agc.gain > 15.0

    # Com ruído de sala elevado (0,004), o ganho máximo é contido (0,020 / 0,004 = 5,0x)
    agc.apply(very_quiet, noise_floor=0.004)
    assert agc.gain <= 5.01


def test_voiceprint_ignores_leading_click_and_keeps_lookalike_rejection():
    """Um estalo curto de 15 ms antes do nome não quebra o alinhamento MFCC+DTW nem reduz a rejeição."""
    from minerva_voice.voiceprint import VoicePrint

    rate = 16000
    rng = np.random.default_rng(1)

    def word(freqs, speed=1.0):
        parts = [np.sin(2 * np.pi * f * np.arange(int(rate * 0.18 * speed)) / rate) for f in freqs]
        return (np.concatenate(parts) * 0.4 + rng.normal(0, 0.005, sum(map(len, parts)))).astype(np.float32)

    name = [300, 520, 410, 650]
    names = [word(name, s) for s in (0.9, 0.95, 1.0, 1.05, 1.1, 1.15)]
    others = [word([300, 520, 900, 200]), word([700, 250, 410, 650])]
    vp = VoicePrint(names, others)
    click = np.concatenate([np.full(240, 0.5, np.float32), np.zeros(1600, np.float32), word(name, 1.0)])
    assert vp.score(click) < vp.accept
    assert vp.score(word([300, 520, 900, 200], 1.0)) >= vp.accept


def test_wake_strong_on_finish_and_weak_classifier_rescue_are_instant():
    """strong no finish() e weak com classificador ridge forte (>=0,45 sem confusável) acordam sem Whisper."""
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    class SpotFinishStrong:
        def __init__(self):
            self.saw_confusable = False
            self.saw_lead = False

        def reset(self):
            pass

        def push(self, _f):
            return ''

        def finish(self):
            return 'strong'

    class SpotWeak:
        def __init__(self, confusable=False):
            self.n = 0
            self.saw_confusable = confusable
            self.saw_lead = False

        def reset(self):
            self.n = 0

        def push(self, _f):
            self.n += 1
            return 'weak' if self.n == 10 else ''

        def finish(self):
            return ''

    async def run_case(spot, vp_score, km, whisper_ok=False):
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True, wake_speaker_gate=True, wake_isolated_only=False), vad=FakeVAD())
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.spotter = spot
        whisper_calls = []

        class VP:
            accept = 2.94
            instant = 2.77
            strong_accept = 3.20
            keyword_weights = np.ones(156, dtype=np.float32)

            def score(self, _a):
                return vp_score

            def keyword_margin(self, _a):
                return km

        class Det:
            voiceprint = VP()

            def check(self, _a, max_s=2.4, *, strict_verify=None):
                whisper_calls.append(strict_verify)
                return (True, '', 'Minerva') if whisper_ok else (False, '', 'outra coisa')

        d.detector = Det()
        woke = []

        async def fake_wake(request='', audio=None, announced=False):
            woke.append(announced)

        d.wake = fake_wake
        d._announce_wake = lambda heard: None
        await d.mic.start()
        for p in [0.9] * 14 + [0.0] * 26:
            d.mic.queue.put_nowait(np.full(FRAME, p, np.float32))
        loop_t = asyncio.create_task(d._wake_loop())
        d.wake_task = loop_t
        await asyncio.sleep(0.12)
        if not loop_t.done():
            loop_t.cancel()
            try:
                await loop_t
            except asyncio.CancelledError:
                pass
        return woke, whisper_calls

    # 1) strong no finish() acorda imediatamente sem Whisper (e também com score<=accept*1.15 + km>=0.15)
    assert asyncio.run(run_case(SpotFinishStrong(), 2.80, 0.20)) == ([True], [])
    assert asyncio.run(run_case(SpotFinishStrong(), 3.28, 0.25)) == ([True], [])

    # 2) weak com classificador forte (>=0,45) e sem confusável acorda sem Whisper
    assert asyncio.run(run_case(SpotWeak(confusable=False), 2.90, 0.50)) == ([True], [])

    # 3) weak com km < 0,45 ou confusável=True continua exigindo Whisper
    w_low, c_low = asyncio.run(run_case(SpotWeak(confusable=False), 2.90, 0.30, whisper_ok=False))
    assert w_low == [] and c_low == [None]
    w_conf, c_conf = asyncio.run(run_case(SpotWeak(confusable=True), 2.90, 0.80, whisper_ok=False))
    assert w_conf == [] and c_conf == [True]


def test_wake_liberal_isolated_ignores_distant_voiceprint():
    """No modo padrão (liberal + isolada), voz distante (score 3.95) com Vosk 'strong' isolado acorda na hora sem Whisper."""
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    class SpotStrong:
        def __init__(self):
            self.n = 0
            self.saw_confusable = False
            self.saw_lead = False
            self.isolated = True
            self.has_trailing = False

        def reset(self):
            self.n = 0

        def push(self, _f):
            self.n += 1
            return 'strong' if self.n == 12 else ''

        def finish(self):
            return ''

    async def go():
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True), vad=FakeVAD())
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.spotter = SpotStrong()
        whisper_calls = []

        class VP:
            accept = 2.94
            strong_accept = 3.20

            def score(self, _a):
                return 3.95  # voz totalmente diferente das amostras

        class Det:
            voiceprint = VP()

            def check(self, _a, max_s=2.4, *, strict_verify=None):
                whisper_calls.append(strict_verify)
                return False, '', 'nada'

        d.detector = Det()
        woke = []

        async def fake_wake(request='', audio=None, announced=False):
            woke.append((request, audio, announced))

        d.wake = fake_wake
        d._announce_wake = lambda heard: None
        await d.mic.start()
        # 14 quadros de fala (~0,45 s) + 5 quadros de silêncio (~160 ms >= 96 ms) -> dispara antes mesmo de fechar o segmento
        for p in [0.9] * 14 + [0.0] * 12:
            d.mic.queue.put_nowait(np.full(FRAME, p, np.float32))
        loop_t = asyncio.create_task(d._wake_loop())
        d.wake_task = loop_t
        await asyncio.wait_for(loop_t, 2.0)
        await asyncio.sleep(0)
        assert woke == [('', None, True)]
        assert whisper_calls == []

    asyncio.run(go())


def test_wake_isolated_only_blocks_long_phrases_and_trailing_speech():
    """No modo isolado, frases longas (>2,2 s), trailing no Vosk ou resto no Whisper não ativam."""
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    class SpotCase:
        def __init__(self, hint, trailing=False):
            self.hint = hint
            self.n = 0
            self.saw_confusable = False
            self.saw_lead = False
            self.isolated = not trailing
            self.has_trailing = trailing

        def reset(self):
            self.n = 0

        def push(self, _f):
            self.n += 1
            return self.hint if self.n == 12 else ''

        def finish(self):
            return ''

    async def run_case(spot, speech_frames, whisper_reply=(False, '', 'nada')):
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True), vad=FakeVAD())
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.spotter = spot
        whisper_calls = []

        class Det:
            voiceprint = None

            def check(self, _a, max_s=2.4, *, strict_verify=None):
                whisper_calls.append(strict_verify)
                return whisper_reply

        d.detector = Det()
        woke = []

        async def fake_wake(request='', audio=None, announced=False):
            woke.append(True)

        d.wake = fake_wake
        d._announce_wake = lambda heard: None
        await d.mic.start()
        for p in [0.9] * speech_frames + [0.0] * 14:
            d.mic.queue.put_nowait(np.full(FRAME, p, np.float32))
        loop_t = asyncio.create_task(d._wake_loop())
        d.wake_task = loop_t
        await asyncio.sleep(0.15)
        if not loop_t.done():
            loop_t.cancel()
            try:
                await loop_t
            except asyncio.CancelledError:
                pass
        return woke, whisper_calls

    # 1) Vosk strong com has_trailing=True (nome + frase) -> bloqueado sem Whisper
    assert asyncio.run(run_case(SpotCase('strong', trailing=True), 18)) == ([], [])
    # 2) Fala longa (> 2,2 s = 70 frames) -> bloqueada sem Whisper
    assert asyncio.run(run_case(SpotCase('weak', trailing=False), 82)) == ([], [])
    # 3) Whisper encontrou o nome dentro de uma frase (rest != '') -> bloqueado
    w3, c3 = asyncio.run(
        run_case(SpotCase('weak', trailing=False), 18, whisper_reply=(True, 'ontem eu fui no mercado', 'Minerva ontem eu fui no mercado'))
    )
    assert w3 == [] and c3 == [False]


def test_wake_liberal_weak_never_discarded_by_voiceprint():
    """No modo liberal, Vosk 'weak' em fala curta com voz distante (3.95) não é descartado: vai ao Whisper e ativa se isolado."""
    from minerva_voice.config import Settings
    from minerva_voice.daemon import VoiceDaemon

    class SpotWeak:
        def __init__(self):
            self.n = 0
            self.saw_confusable = False
            self.saw_lead = False
            self.isolated = True
            self.has_trailing = False

        def reset(self):
            self.n = 0

        def push(self, _f):
            self.n += 1
            return 'weak' if self.n == 10 else ''

        def finish(self):
            return ''

    async def go(whisper_reply):
        d = VoiceDaemon(Settings(gemini_api_key='x', wake=True), vad=FakeVAD())
        d.mic, d.player, d.brain = FakeMic(), FakePlayer(), FakeBrain()
        d.spotter = SpotWeak()
        whisper_calls = []

        class VP:
            accept = 2.94
            strong_accept = 3.20

            def score(self, _a):
                return 3.95  # seria descartado se speaker_gate fosse True

        class Det:
            voiceprint = VP()

            def check(self, _a, max_s=2.4, *, strict_verify=None):
                whisper_calls.append(strict_verify)
                return whisper_reply

        d.detector = Det()
        woke = []

        async def fake_wake(request='', audio=None, announced=False):
            woke.append((request, audio, announced))

        d.wake = fake_wake
        d._announce_wake = lambda heard: None
        await d.mic.start()
        for p in [0.9] * 14 + [0.0] * 14:
            d.mic.queue.put_nowait(np.full(FRAME, p, np.float32))
        loop_t = asyncio.create_task(d._wake_loop())
        d.wake_task = loop_t
        await asyncio.sleep(0.15)
        if not loop_t.done():
            loop_t.cancel()
            try:
                await loop_t
            except asyncio.CancelledError:
                pass
        return woke, whisper_calls

    w_ok, c_ok = asyncio.run(go((True, '', 'Minerva')))
    assert w_ok == [('', None, True)] and c_ok == [False]
    w_no, c_no = asyncio.run(go((True, 'abre o site', 'Minerva abre o site')))
    assert w_no == [] and c_no == [False]


def test_fast_spotter_expanded_strict_tracks_isolated_and_trailing():
    """Gramática STRICT expandida diferencia nome isolado de frase com resto e aceita conf=0.50 no finish()."""
    import json
    from minerva_voice.wake import FastSpotter

    assert 'eu' in FastSpotter.STRICT and 'você' in FastSpotter.STRICT
    assert 'eu' not in FastSpotter.CONFUSABLES
    assert FastSpotter._analyze_tokens('minerva') == (True, False)
    assert FastSpotter._analyze_tokens('ei minerva') == (True, False)
    assert FastSpotter._analyze_tokens('minerva abre o firefox') == (False, True)
    assert FastSpotter._analyze_tokens('eu queria minerva') == (False, False)

    class Rec:
        def __init__(self, final):
            self.final = final

        def AcceptWaveform(self, _pcm):
            return False

        def PartialResult(self):
            return json.dumps({'partial': ''})

        def Result(self):
            return json.dumps({'text': ''})

        def FinalResult(self):
            return json.dumps(self.final)

        def Reset(self):
            pass

    spot = FastSpotter.__new__(FastSpotter)
    spot._strict = Rec({'text': 'minerva', 'result': [{'word': 'minerva', 'conf': 0.50, 'start': 0.1, 'end': 0.62}]})
    spot._loose = Rec({'text': ''})
    spot._strict_fired = False
    spot._loose_fired = False
    spot._strict_streak = 0
    spot.saw_confusable = False
    spot.saw_lead = False
    spot.isolated = False
    spot.has_trailing = False
    assert spot.finish() == 'strong'
    assert spot.isolated is True and spot.has_trailing is False


def test_fast_spotter_tracks_trailing_speech_after_strict_fired():
    """Mesmo depois de 'strong', continuar falando marca has_trailing=True no modo isolado."""
    import json
    from minerva_voice.wake import FastSpotter

    class RecSeq:
        def __init__(self, partials, final=''):
            self.partials = list(partials)
            self.final = final

        def AcceptWaveform(self, _pcm):
            return False

        def PartialResult(self):
            val = self.partials.pop(0) if self.partials else ''
            return json.dumps({'partial': val})

        def Result(self):
            return json.dumps({'text': ''})

        def FinalResult(self):
            return json.dumps({'text': self.final})

        def Reset(self):
            pass

    spot = FastSpotter.__new__(FastSpotter)
    spot._strict = RecSeq(['minerva', 'minerva', 'minerva quero fazer'], final='minerva quero fazer')
    spot._loose = RecSeq([])
    spot._strict_fired = False
    spot._loose_fired = False
    spot._strict_streak = 0
    spot.saw_confusable = False
    spot.saw_lead = False
    spot.isolated = False
    spot.has_trailing = False

    frame = np.zeros(FRAME, dtype=np.float32)
    assert spot.push(frame) == ''
    assert spot.push(frame) == 'strong'
    assert spot.isolated is True and spot.has_trailing is False
    # Frame seguinte: fala continuou -> retorna '' mas marca has_trailing=True
    assert spot.push(frame) == ''
    assert spot.has_trailing is True and spot.isolated is False




