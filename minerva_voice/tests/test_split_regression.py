from minerva_voice import actions, kwin_windows, workspaces
from minerva_voice.live import _window_request


def test_two_windows_then_pronoun():
    args = _window_request({'action': 'arrange'}, 'Consegue dividir a minha tela entre duas?')
    assert args == {'action': 'arrange', 'preset': 'halves', 'count': 2}
    args = _window_request({'action': 'snap', 'app': 'ChatGPT'}, 'Agora coloque ela à direita.')
    assert args == {'action': 'snap', 'app': 'current', 'position': 'right'}
    named = {'action': 'snap', 'app': 'Firefox', 'position': 'right'}
    assert _window_request(named, 'Coloque o Firefox à direita.') == named
    permanent = {'action': 'tile_layout', 'preset': 'halves'}
    assert _window_request(permanent, 'Divida o layout permanente em duas.') == permanent


def test_choose_two_by_focus_and_z_order(monkeypatch):
    wins = [{'id': word, 'screen': 'HDMI', 'active': word == 'foco'} for word in ('recente', 'foco', 'fundo')]
    monkeypatch.setattr(actions, '_kwin_list_windows', lambda: wins)
    monkeypatch.setattr(kwin_windows, 'resolve_screen_target', lambda s: {'name': 'HDMI'})
    monkeypatch.setattr(kwin_windows, '_arrange_geometry', lambda **k: k)
    for args in ({'preset': 'halves'}, {'count': 2}):
        result = kwin_windows._arrange_windows(**args)
        assert result['apps'] == ['kwin-id:foco', 'kwin-id:recente']
    assert len(kwin_windows._arrange_windows()['apps']) == 3


def test_restore_interference_retries_only_changed_geometry(monkeypatch):
    import json

    a, b = {'geom': [0, 38, 960, 1042]}, {'geom': [960, 38, 960, 1042]}
    expected = {'a': a, 'b': b}
    snapshots = iter([{'a': {'geom': [313, 138, 742, 527]}, 'b': b}, expected, expected])
    retries = []
    monkeypatch.setattr(actions, '_kwin_run', lambda *args, **kw: json.dumps(next(snapshots)))
    monkeypatch.setattr(actions, '_retry_layout', retries.append)
    monkeypatch.setattr(actions.time, 'sleep', lambda _: None)
    actions._verify_windows(expected)
    assert retries == [{'a': a}]


def test_swap_only_adjacent_pair_in_last_layout(tmp_path, monkeypatch):
    monkeypatch.setattr(workspaces, '_folder', lambda: tmp_path)
    workspaces._save(tmp_path / 'layouts.json', [{'a': {}, 'b': {}}])
    states = {
        k: dict(geom=[i * 960, 38, 960, 1042], screen='HDMI', desk=['1'], min=False) for i, k in enumerate(('a', 'b'))
    }
    token = workspaces._targets.set((states, set()))
    try:
        assert workspaces.split_partner('a', 'right') == 'b'
        assert workspaces.split_partner('a', 'left') is None
        states['b']['min'] = True
        assert workspaces.split_partner('a', 'right') is None
    finally:
        workspaces._targets.reset(token)
