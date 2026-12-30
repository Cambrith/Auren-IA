"""Rotinas declarativas e histórico local das janelas alteradas pela Minerva."""

import contextvars
import fcntl
import functools
import json
import os
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path


class KWinWindowError(Exception):
    pass


DEFAULTS = {
    'desenvolvimento': dict(apps=['VSCodium', 'Firefox', 'Tabby'], preset='master_stack', ratios=[60, 40]),
    'estudo': dict(apps=['Firefox', 'Obsidian'], preset='halves', ratios=[55, 45]),
    'pesquisa': dict(apps=['Firefox', 'Obsidian', 'Dolphin'], preset='master_stack', ratios=[60, 40]),
    'arquivos': dict(apps=['Dolphin', 'Tabby'], preset='halves', ratios=[60, 40]),
}
_targets = contextvars.ContextVar('minerva_targets', default=None)


def _folder():
    path = Path(os.environ.get('XDG_RUNTIME_DIR', str(Path.home() / '.cache'))) / 'minerva'
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


@contextmanager
def _locked():
    with (_folder() / 'layout.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _save(path, obj):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', dir=path.parent, delete=False) as stream:
        json.dump(obj, stream, ensure_ascii=False, allow_nan=False)
    os.replace(stream.name, path)


def _read(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def record_ids(expected):
    targets = _targets.get()
    if targets is not None:
        targets[1].update(expected)


def split_partner(wid, side):
    """Somente o par da última operação, se ainda ocupar duas metades contíguas."""
    context = _targets.get()
    if context is None:
        return None
    before, _ = context
    history = _read(_folder() / 'layouts.json', [])
    if not history or len(history[-1]) != 2 or wid not in history[-1]:
        return None
    other = next(k for k in history[-1] if k != wid)
    if wid not in before or other not in before:
        return None
    a, b = before[wid], before[other]
    if a['screen'] != b['screen'] or a['desk'] != b['desk'] or a['min'] or b['min']:
        return None
    x, y, w, h = a['geom']
    u, v, r, t = b['geom']
    if abs(y - v) > 2 or abs(h - t) > 2 or abs(w - r) > 2:
        return None
    if (side == 'right' and abs(x + w - u) <= 2) or (side == 'left' and abs(u + r - x) <= 2):
        return other
    return None


def include_new_windows():
    context = _targets.get()
    if context is not None:
        before, _ = context
        for wid, state in _snapshot().items():
            before.setdefault(wid, state)


def _snapshot():
    from minerva_voice import actions

    tag = 'MUNDO_' + uuid.uuid4().hex
    js = (
        actions._KWIN_HELPERS_JS
        + """
var before={};
workspace.windowList().forEach(function(w){
    if(!w.normalWindow || isProtected(w) || !w.output) return;
    var g=w.frameGeometry, r=w.tile ? w.tile.absoluteGeometry : null;
    before[String(w.internalId)]={geom:[g.x,g.y,g.width,g.height],screen:String(w.output.name),
        desk:w.desktops.map(function(d){return String(d.id);}),min:w.minimized,
        max:w.maximizeMode,full:w.fullScreen,above:w.keepAbove,below:w.keepBelow,
        borderless:w.noBorder,opacity:w.opacity,tile:r?[r.x,r.y,r.width,r.height]:null};
});
print("%s:"+JSON.stringify(before));
"""
        % tag
    )
    raw = actions._kwin_run(js, expect_tag=tag)
    if not raw:
        raise actions.ActionError('Não consegui registrar a posição original das janelas.')
    return json.loads(raw)


def reversible(fn):
    @functools.wraps(fn)
    def wrapped(action, **kwargs):
        if action not in ('arrange', 'snap', 'swap', 'window_action') or kwargs.get('subaction') in (
            'close',
            'fechar',
            'focus',
            'focar',
        ):
            return fn(action, **kwargs)
        with _locked():
            before = _snapshot()
            ids = set()
            token = _targets.set((before, ids))
            try:
                return fn(action, **kwargs)
            finally:
                _targets.reset(token)
                changed = {wid: before[wid] for wid in ids if wid in before}
                if changed:
                    path = _folder() / 'layouts.json'
                    _save(path, _read(path, [])[-9:] + [changed])

    return wrapped


def undo():
    from minerva_voice import actions
    from minerva_voice.kwin_windows import _KWIN_TILE_ENGINE_JS

    with _locked():
        path = _folder() / 'layouts.json'
        stack = _read(path, [])
        current = _snapshot()
        if stack and not current.keys() & stack[-1].keys():
            _save(path, stack[:-1])
            raise actions.ActionError('As janelas da última organização já foram fechadas.')
        if not stack:
            _save(path, [])
            raise actions.ActionError('Nenhuma organização anterior com janelas ainda abertas.')
        saved = stack[-1]
        wanted = {k: v for k, v in saved.items() if k in current}
        tag = 'MREST_' + uuid.uuid4().hex
        js = (
            actions._KWIN_HELPERS_JS
            + _KWIN_TILE_ENGINE_JS
            + """
(function(){
    var states=%s, plan=[];
    var wins=workspace.windowList();
    for(var i=0;i<wins.length;i++){
        var w=wins[i], s=states[String(w.internalId)];
        if(!s || !w.normalWindow || isProtected(w)) continue;
        var scr=resolveScreenObj(s.screen);
        if(!scr || String(scr.name)!==s.screen) return;
        var ds=workspace.desktops.filter(function(d){return s.desk.indexOf(String(d.id))>=0;});
        if(ds.length!==s.desk.length) return;
        var tile=null;
        if(s.tile){
            var leaves=[];
            collectLeafTiles(workspace.tilingForScreen(scr).rootTile,leaves);
            tile=leaves.find(function(t){return JSON.stringify(coords(t.absoluteGeometry))===JSON.stringify(s.tile);});
            if(!tile) return;
        }
        plan.push([w,s,scr,ds,tile]);
    }
    if(plan.length!==Object.keys(states).length) return;
    plan.forEach(function(p){
        var w=p[0],s=p[1],g=s.geom;
        w.fullScreen=false; w.minimized=false; w.tile=null; w.setMaximize(false,false);
        if(w.output!==p[2]) workspace.sendClientToScreen(w,p[2]);
        w.desktops=p[3]; w.noBorder=s.borderless; w.opacity=s.opacity;
        w.keepAbove=s.above; w.keepBelow=s.below;
        w.frameGeometry=rect(g[0],g[1],g[2],g[3]);
        if(p[4]) w.tile=p[4];
        if(s.max) w.setMaximize(!!(s.max&2),!!(s.max&1));
        w.fullScreen=s.full; w.minimized=s.min;
    });
    print("%s:ok");
})();
"""
            % (json.dumps(wanted), tag)
        )
        if actions._kwin_run(js, expect_tag=tag) != 'ok':
            raise actions.ActionError(
                'Não consegui restaurar. Verifique monitor, área de trabalho e divisões originais.'
            )
        actions._verify_windows(wanted)
        _save(path, stack[:-1])
        return f'Restaurei {len(wanted)} janela(s). Janelas já fechadas ignoradas: {len(saved) - len(wanted)}.'


def routine(action, name='', apps=None, preset='', ratios=None, screen=None):
    from minerva_voice import actions
    from minerva_voice.kwin_windows import build_tile_tree

    if action == 'undo':
        return undo()
    path = Path.home() / '.config/minerva/rotinas.json'
    key = actions.norm(name)
    with _locked():
        custom = _read(path, {})
        catalog = {**DEFAULTS, **custom}
        if action == 'list':
            return '\n'.join(
                f'{k} — {", ".join(v["apps"])} ({v["preset"]}, {v.get("ratios") or "padrão"})'
                for k, v in catalog.items()
            )
        if action == 'save':
            if not key or len(key) > 60 or not isinstance(apps, list) or not 2 <= len(apps) <= 6:
                raise actions.ActionError('Escolha um nome e dois a seis aplicativos.')
            names = []
            for q in apps:
                app, score = actions.find_app(str(q))
                if not app or score < 0.8 or app.name in names:
                    raise actions.ActionError(f'Aplicativo ausente, ambíguo ou repetido: {q}.')
                names.append(app.name)
            preset = preset or 'columns'
            if ratios and (
                not isinstance(ratios, list) or any(type(x) not in (int, float) or not 0 < x <= 100 for x in ratios)
            ):
                raise actions.ActionError('Proporções inválidas.')
            tree = build_tile_tree(preset, ratios=ratios, count=len(names))

            def leaves(node):
                return sum(map(leaves, node['tiles'])) if node.get('tiles') else 1

            if leaves(tree) != len(names):
                raise actions.ActionError('A divisão precisa ter um espaço por aplicativo.')
            custom[key] = dict(apps=names, preset=preset, ratios=ratios)
            _save(path, custom)
            return f'Rotina {key} salva com {", ".join(names)}.'
        if action != 'run' or key not in catalog:
            raise actions.ActionError('Rotina desconhecida. Consulte a lista de rotinas.')
        config = catalog[key]
    return actions.kwin_windows('arrange', screen=screen, open_missing=True, **config)
