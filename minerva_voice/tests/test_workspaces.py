import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from minerva_voice import actions, workspaces
from minerva_voice.voiceprint import VoicePrint


def test_keyword_classifier_with_and_without_controls():
    rng = np.random.default_rng(9)
    names = [rng.standard_normal(16000).astype('f') for _ in range(6)]
    assert VoicePrint(names, []).keyword_margin(names[0]) == 0
    vp = VoicePrint(names, [np.roll(a, 4000) for a in names])
    assert vp.keyword_margin(names[0]) > 0
    assert vp.keyword_margin(np.zeros(300)) == 0


def test_routine_roundtrip(monkeypatch, tmp_path):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path))
    monkeypatch.setattr(actions, 'find_app', lambda q: (SimpleNamespace(name=q), 1))
    monkeypatch.setattr(actions, 'kwin_windows', lambda action, **kw: kw)
    workspaces.routine('save', 'Leitura', ['A', 'B'], 'halves', [70, 30])
    assert workspaces.routine('run', 'leitura')['ratios'] == [70, 30]
    assert 'leitura' in workspaces.routine('list')
    with pytest.raises(actions.ActionError):
        workspaces.routine('save', 'Errada', ['A', 'B'], 'grid_2x2')
    assert (tmp_path / '.config/minerva/rotinas.json').stat().st_mode & 0o077 == 0


def test_history_records_only_affected_windows(monkeypatch, tmp_path):
    monkeypatch.setattr(workspaces, '_folder', lambda: tmp_path)
    monkeypatch.setattr(workspaces, '_snapshot', lambda: {'a': {'min': False}, 'b': {'min': True}})

    @workspaces.reversible
    def change(action):
        workspaces.record_ids({'a': {'min': True}})

    change('window_action')
    assert json.loads((tmp_path / 'layouts.json').read_text()) == [{'a': {'min': False}}]
    monkeypatch.setattr(workspaces, '_snapshot', lambda: {})
    with pytest.raises(actions.ActionError):
        workspaces.undo()


def test_volume_rejects_unapplied_change(monkeypatch):
    monkeypatch.setattr(actions.shutil, 'which', lambda cmd: cmd)
    monkeypatch.setattr(
        actions.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=0, stdout='Volume: 0.40 [MUTED]')
    )
    assert '40' in actions.volume('status')
    with pytest.raises(actions.ActionError):
        actions.volume('set', 30)


def test_open_checks_new_id(monkeypatch):
    app = SimpleNamespace(name='A', match_classes=['a'], names=['a'], pwa_id='')
    monkeypatch.setattr(actions, 'find_app', lambda q: (app, 1))
    monkeypatch.setattr(actions, 'open_apps', lambda *a, **kw: None)
    seen = iter([[{'old'}], [{'old'}], [{'old', 'new'}]])
    monkeypatch.setattr(actions, '_window_matches', lambda specs: next(seen))
    assert 'confirmadas' in actions._open_checked(['A'], True)


def test_local_note_uses_uri_and_avoids_ambiguity(monkeypatch, tmp_path):
    monkeypatch.setenv('HOME', str(tmp_path))
    vault = Path.home() / 'Documentos/Obsidian Vault'
    vault.mkdir(parents=True)
    (vault / 'Uma nota.md').touch()
    launched = []
    monkeypatch.setattr(actions, '_spawn', launched.append)
    monkeypatch.setattr(actions, 'find_app', lambda q: (SimpleNamespace(match_classes=['obsidian']), 1))
    monkeypatch.setattr(
        actions, '_kwin_list_windows', lambda: [dict(cls='obsidian', title='Uma nota - Obsidian', min=False)]
    )
    assert 'Uma nota' in actions._local_target('Obsidian', 'Uma nota')
    assert launched[0][1].startswith('obsidian://open?path=') and 'Uma%20nota' in launched[0][1]
    (vault / 'outra').mkdir()
    (vault / 'outra/Uma nota.md').touch()
    with pytest.raises(actions.ActionError):
        actions._local_target('Obsidian', 'Uma nota')
    assert len(launched) == 1


def test_history_includes_new_app_without_closing_it(monkeypatch, tmp_path):
    monkeypatch.setattr(workspaces, '_folder', lambda: tmp_path)
    snapshots = iter([{}, {'new': {'min': False}}])
    monkeypatch.setattr(workspaces, '_snapshot', lambda: next(snapshots))

    @workspaces.reversible
    def arrange(action):
        workspaces.include_new_windows()
        workspaces.record_ids({'new': {'min': False}})

    arrange('arrange')
    assert json.loads((tmp_path / 'layouts.json').read_text()) == [{'new': {'min': False}}]
