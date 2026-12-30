"""Controle pleno de janelas, Tiling customizado (Super+T / Shift+Arrastar) e áreas de trabalho no KWin Wayland.

Usa os helpers seguros de `minerva_voice.actions` (`_kwin_run`, `find_app`, `_app_match_spec`,
`open_app`), `kscreen-doctor -o`, `kreadconfig6`/`kwriteconfig6` e D-Bus do `org.kde.KWin`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from typing import Any

from minerva_voice.workspaces import KWinWindowError, reversible

_ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')


# -- Descoberta de monitores via kscreen-doctor -------------------------------------------------


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub('', text or '')


def _list_kscreen_outputs() -> list[dict[str, Any]]:
    """Lista todas as saídas de vídeo via `kscreen-doctor -o` (nome, UUID, geometria, prioridade)."""
    if not shutil.which('kscreen-doctor'):
        return []
    try:
        res = subprocess.run(
            ['kscreen-doctor', '-o'], capture_output=True, text=True, timeout=4, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []

    outputs: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for raw_line in _strip_ansi(res.stdout).splitlines():
        line = raw_line.strip()
        m = re.match(r'^Output:\s+(\d+)\s+(\S+)\s+(\S+)', line)
        if m:
            if cur is not None:
                outputs.append(cur)
            cur = {
                'index': int(m.group(1)),
                'name': m.group(2),
                'uuid': m.group(3),
                'enabled': False,
                'connected': False,
                'primary': False,
                'priority': 99,
                'x': 0,
                'y': 0,
                'width': 0,
                'height': 0,
                'scale': 1.0,
                'panel_kind': '',
            }
            continue
        if cur is None:
            continue
        if line == 'enabled':
            cur['enabled'] = True
        elif line == 'connected':
            cur['connected'] = True
        elif line.startswith('priority '):
            with_num = line.split(None, 1)[1]
            if with_num.isdigit():
                cur['priority'] = int(with_num)
                cur['primary'] = cur['priority'] == 1
        elif line in ('Panel', 'HDMI', 'DisplayPort', 'VGA', 'DVI', 'DP', 'eDP'):
            cur['panel_kind'] = line
        elif line.startswith('Geometry:'):
            mg = re.search(r'Geometry:\s+(-?\d+),(-?\d+)\s+(\d+)x(\d+)', line)
            if mg:
                cur['x'] = int(mg.group(1))
                cur['y'] = int(mg.group(2))
                cur['width'] = int(mg.group(3))
                cur['height'] = int(mg.group(4))
        elif line.startswith('Scale:'):
            try:
                cur['scale'] = float(line.split(':', 1)[1].strip())
            except ValueError:
                pass
    if cur is not None:
        outputs.append(cur)
    return outputs


def _active_output_name() -> str:
    if not shutil.which('qdbus6'):
        return ''
    try:
        res = subprocess.run(
            ['qdbus6', 'org.kde.KWin', '/KWin', 'org.kde.KWin.activeOutputName'],
            capture_output=True, text=True, timeout=2, check=False,
        )
        return res.stdout.strip() if res.returncode == 0 else ''
    except (OSError, subprocess.SubprocessError):
        return ''


def resolve_screen_target(screen: str | int | None = None) -> dict[str, Any]:
    """Resolve referência amigável de monitor ('principal', 'externo', 'notebook', 'eDP-1', 'HDMI-A-1', índice)."""
    from minerva_voice import actions

    outputs = [o for o in _list_kscreen_outputs() if o.get('enabled')]
    if not outputs:
        name = _active_output_name() or (str(screen).strip() if screen is not None else '')
        return {'name': name, 'uuid': ''}

    active_name = _active_output_name()
    q = actions.norm(str(screen)) if screen is not None else ''
    if not q or q in ('atual', 'ativa', 'ativo', 'active', 'foco', 'current', 'aqui'):
        hit = next((o for o in outputs if o['name'] == active_name), None)
        return hit or min(outputs, key=lambda o: o['priority'])

    for o in outputs:
        if actions.norm(o['name']) == q or actions.norm(o['uuid']) == q:
            return o

    if q in ('principal', 'primaria', 'primario', 'primary', 'main', '1'):
        return min(outputs, key=lambda o: o['priority'])
    if q in ('0',):
        return outputs[0]
    if q in ('secundaria', 'secundario', 'secondary', 'outra', 'outro', '2'):
        sorted_out = sorted(outputs, key=lambda o: o['priority'])
        if len(sorted_out) < 2:
            raise KWinWindowError('Não há segundo monitor ativo.')
        return sorted_out[1]
    if q in ('externo', 'externa', 'monitor', 'hdmi', 'dp', 'tv'):
        ext = next((o for o in outputs if not o['name'].lower().startswith('edp')), None)
        if not ext:
            raise KWinWindowError('Não há monitor externo ativo.')
        return ext
    if q in ('notebook', 'laptop', 'interno', 'interna', 'edp'):
        internal = next((o for o in outputs if o['name'].lower().startswith('edp')), None)
        if not internal:
            raise KWinWindowError('Tela interna inativa.')
        return internal
    if q in ('esquerda', 'left'):
        return min(outputs, key=lambda o: o['x'])
    if q in ('direita', 'right'):
        return max(outputs, key=lambda o: o['x'])
    if q.isdigit():
        idx = int(q)
        if 1 <= idx <= len(outputs):
            return outputs[idx - 1]
    for o in outputs:
        if q in actions.norm(o['name']):
            return o
    raise KWinWindowError(
        f'Monitor "{screen}" não encontrado. Ativos: {", ".join(o["name"] for o in outputs)}.'
    )


# -- Construtor de árvores de tiling nativas do KWin 6 (Super+T) --------------------------------


def _normalize_weights(raw: list[float] | None, n: int) -> list[float]:
    if raw:
        vals = []
        for x in raw[:n]:
            v = float(x)
            if v <= 0:
                raise KWinWindowError('As proporções das colunas/linhas precisam ser maiores que zero.')
            vals.append(v)
        if len(vals) < n:
            avg = sum(vals) / len(vals)
            vals.extend([avg] * (n - len(vals)))
    else:
        vals = [1.0] * max(1, n)
    total = sum(vals)
    return [round(v / total, 6) for v in vals]


def _validate_and_normalize_tree(node: dict[str, Any], axis: str | None = None) -> dict[str, Any]:
    """Valida e normaliza recursivamente uma árvore de tiles customizada no formato nativo do KWin."""
    if not isinstance(node, dict):
        raise KWinWindowError('Cada nó da árvore de tiling deve ser um objeto JSON.')
    out: dict[str, Any] = {}
    direction = node.get('layoutDirection')
    if direction is not None:
        d = str(direction).strip().lower()
        if d not in ('horizontal', 'vertical', 'floating'):
            raise KWinWindowError(f'layoutDirection inválido: {direction!r} (use horizontal, vertical ou floating).')
        out['layoutDirection'] = d
    children = node.get('tiles')
    if isinstance(children, list) and children:
        if 'layoutDirection' not in out:
            out['layoutDirection'] = 'horizontal'
        child_axis = 'width' if out['layoutDirection'] == 'horizontal' else 'height'
        raw_sizes: list[float] = []
        norm_children: list[dict[str, Any]] = []
        for ch in children:
            nc = _validate_and_normalize_tree(ch, axis=child_axis)
            sz = ch.get(child_axis)
            if sz is None:
                sz = ch.get('width') if ch.get('width') is not None else ch.get('height')
            raw_sizes.append(float(sz) if sz is not None else 1.0)
            norm_children.append(nc)
        weights = _normalize_weights(raw_sizes, len(norm_children))
        for nc, w in zip(norm_children, weights):
            nc[child_axis] = w
        out['tiles'] = norm_children
    if axis and axis not in out and node.get(axis) is not None:
        out[axis] = float(node[axis])
    return out


_PRESET_ALIASES = {
    'halves': 'halves',
    'metades': 'halves',
    'meio': 'halves',
    'lado_a_lado': 'halves',
    'side_by_side': 'halves',
    'split': 'halves',
    'dividido': 'halves',
    'thirds': 'thirds',
    'tercos': 'thirds',
    '3_colunas': 'thirds',
    'ultrawide': 'ultrawide',
    'centro': 'ultrawide',
    'center': 'ultrawide',
    'center_focus': 'ultrawide',
    'columns': 'columns',
    'colunas': 'columns',
    'rows': 'rows',
    'linhas': 'rows',
    'empilhado': 'rows',
    'stacked': 'rows',
    'vertical': 'rows',
    'master_stack': 'master_stack',
    'principal_lateral': 'master_stack',
    'principal_esquerda': 'master_stack',
    'esquerda_dupla_direita': 'master_stack',
    'stack_master': 'stack_master',
    'lateral_principal': 'stack_master',
    'principal_direita': 'stack_master',
    'top_stack': 'top_stack',
    'topo_base': 'top_stack',
    'cima_baixo_duplo': 'top_stack',
    'grid': 'grid_2x2',
    'grade': 'grid_2x2',
    'grid_2x2': 'grid_2x2',
    '2x2': 'grid_2x2',
    'quadrantes': 'grid_2x2',
    'custom': 'custom',
    'personalizado': 'custom',
}


def build_tile_tree(
    preset: str = 'halves',
    *,
    ratios: list[float] | None = None,
    layout_tree: dict[str, Any] | str | None = None,
    count: int | None = None,
) -> dict[str, Any]:
    """Constrói o JSON de layout nativo de `[Tiling]` do KWin 6 a partir de preset, proporções ou árvore."""
    if layout_tree is not None:
        raw_tree = json.loads(layout_tree) if isinstance(layout_tree, str) else layout_tree
        tree = _validate_and_normalize_tree(raw_tree)
        if not tree.get('tiles'):
            raise KWinWindowError('layout_tree precisa conter pelo menos um item em "tiles".')
        return tree

    key = _PRESET_ALIASES.get(_slot_key(preset or 'halves'), '')
    if not key:
        raise KWinWindowError(
            f'Preset de tiling desconhecido: "{preset}". Opções: halves, thirds, ultrawide, '
            'columns, rows, master_stack, stack_master, top_stack, grid_2x2 ou custom.'
        )

    if key == 'halves':
        w = _normalize_weights(ratios, 2)
        return {'layoutDirection': 'horizontal', 'tiles': [{'width': w[0]}, {'width': w[1]}]}
    if key == 'thirds':
        w = _normalize_weights(ratios, 3)
        return {'layoutDirection': 'horizontal', 'tiles': [{'width': w[0]}, {'width': w[1]}, {'width': w[2]}]}
    if key == 'ultrawide':
        w = _normalize_weights(ratios or [0.25, 0.5, 0.25], 3)
        return {'layoutDirection': 'horizontal', 'tiles': [{'width': w[0]}, {'width': w[1]}, {'width': w[2]}]}
    if key == 'columns':
        n = max(1, min(6, int(count or (len(ratios) if ratios else 2))))
        w = _normalize_weights(ratios, n)
        return {'layoutDirection': 'horizontal', 'tiles': [{'width': x} for x in w]}
    if key == 'rows':
        n = max(2, min(6, int(count or (len(ratios) if ratios else 2))))
        h = _normalize_weights(ratios, n)
        return {'layoutDirection': 'vertical', 'tiles': [{'height': x} for x in h]}
    if key == 'master_stack':
        w = _normalize_weights(ratios[:2] if ratios and len(ratios) >= 2 else [ratios[0], 100 - ratios[0]] if ratios and len(ratios) == 1 and 0 < ratios[0] < 100 else [0.5, 0.5], 2)
        stack_n = max(2, min(4, int(count or 3) - 1))
        sh = _normalize_weights(None, stack_n)
        return {
            'layoutDirection': 'horizontal',
            'tiles': [
                {'width': w[0]},
                {'layoutDirection': 'vertical', 'width': w[1], 'tiles': [{'height': x} for x in sh]},
            ],
        }
    if key == 'stack_master':
        w = _normalize_weights(ratios[:2] if ratios and len(ratios) >= 2 else [0.5, 0.5], 2)
        stack_n = max(2, min(4, int(count or 3) - 1))
        sh = _normalize_weights(None, stack_n)
        return {
            'layoutDirection': 'horizontal',
            'tiles': [
                {'layoutDirection': 'vertical', 'width': w[0], 'tiles': [{'height': x} for x in sh]},
                {'width': w[1]},
            ],
        }
    if key == 'top_stack':
        h = _normalize_weights(ratios[:2] if ratios and len(ratios) >= 2 else [0.55, 0.45], 2)
        stack_n = max(2, min(4, int(count or 3) - 1))
        sw = _normalize_weights(None, stack_n)
        return {
            'layoutDirection': 'vertical',
            'tiles': [
                {'height': h[0]},
                {'layoutDirection': 'horizontal', 'height': h[1], 'tiles': [{'width': x} for x in sw]},
            ],
        }
    if key == 'grid_2x2':
        cols = _normalize_weights(ratios[:2] if ratios and len(ratios) >= 2 else [0.5, 0.5], 2)
        return {
            'layoutDirection': 'horizontal',
            'tiles': [
                {'layoutDirection': 'vertical', 'width': cols[0], 'tiles': [{'height': 0.5}, {'height': 0.5}]},
                {'layoutDirection': 'vertical', 'width': cols[1], 'tiles': [{'height': 0.5}, {'height': 0.5}]},
            ],
        }
    raise KWinWindowError('Informe layout_tree ao usar preset="custom".')


# -- Auxiliares KConfig / KWin JS ----------------------------------------------------------------


def _kwrite(file: str, groups: list[str], key: str, value: str, *, val_type: str | None = None) -> None:
    if not shutil.which('kwriteconfig6'):
        raise KWinWindowError('kwriteconfig6 não está instalado.')
    cmd = ['kwriteconfig6', '--file', file]
    for g in groups:
        cmd.extend(['--group', g])
    cmd.extend(['--key', key])
    if val_type:
        cmd.extend(['--type', val_type])
    cmd.append(value)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=4, check=False)
    if res.returncode != 0:
        raise KWinWindowError((res.stderr or res.stdout).strip() or f'Falha ao gravar {file}/{key}.')


def _kwin_reconfigure() -> None:
    if shutil.which('qdbus6'):
        subprocess.run(
            ['qdbus6', 'org.kde.KWin', '/KWin', 'org.kde.KWin.reconfigure'],
            capture_output=True, text=True, timeout=3, check=False,
        )


def _current_desktop_info() -> dict[str, str]:
    from minerva_voice import actions

    tag = f'MCD_{uuid.uuid4().hex[:8]}'
    js = f'''
var d = workspace.currentDesktop;
var s = workspace.activeScreen;
print("{tag}:" + JSON.stringify({{
    desktopId: d ? String(d.id || "") : "",
    desktopName: d ? String(d.name || "") : "",
    activeScreen: s ? String(s.name || "") : ""
}}));
'''
    raw = actions._kwin_run(js, expect_tag=tag, timeout=2.5)
    if not raw:
        raise KWinWindowError('Não consegui consultar o KWin Wayland.')
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise KWinWindowError('Resposta inválida do KWin.') from exc


def _resolve_app_spec(query: str) -> dict[str, Any]:
    from minerva_voice import actions

    if query.startswith('kwin-id:'):
        return {'id':query[8:], 'label':'janela'}
    q = actions.norm(query)
    if q in ('current', 'ativa', 'ativo', 'atual', 'essa', 'esta', 'foco', 'focused', 'active',
             'ela', 'ele', 'essa janela', 'esta janela', 'janela ativa', 'janela atual',
             'janela em foco', 'a janela', 'active window', 'current window'):
        return {'current': True, 'label': 'janela atual'}
    if q == 'google gemini':
        query = 'Gemini'
    app, score = actions.find_app(query)
    if app is not None and score >= 0.72:
        sp = actions._app_match_spec(app)
        sp['label'] = app.name
        return sp
    return {
        'classes': [],
        'names': [],
        'pwa': False,
        'exclude_ffpwa': False,
        'title_query': q,
        'label': query,
    }


def _open_missing_for_assignments(items: list[dict[str, Any]]) -> list[str]:
    """Verifica quais apps pedidos não têm janela aberta e os lança se necessário."""
    from minerva_voice import actions

    wins = actions._kwin_list_windows()
    if wins is None:
        return []
    launched: list[str] = []
    apps_catalog = actions.list_apps()
    by_class: dict[str, str] = {}
    for a in apps_catalog:
        for c in a.match_classes:
            by_class.setdefault(c, a.id)

    def has_window(spec: dict[str, Any]) -> bool:
        if spec.get('current'):
            return bool(wins)
        classes = set(spec.get('classes') or [])
        names = [n for n in (spec.get('names') or []) if len(n) >= 3]
        tq = spec.get('title_query') or ''
        for w in wins:
            cls = (w.get('cls') or '').lower()
            desk = (w.get('desktop') or '').lower().removesuffix('.desktop')
            rname = (w.get('name') or '').lower()
            title = actions.norm(w.get('title') or '')
            is_ffpwa = cls.startswith('ffpwa-') or desk.startswith('ffpwa-')
            if spec.get('exclude_ffpwa') and is_ffpwa:
                continue
            if spec.get('pwa'):
                if cls in classes or desk in classes:
                    return True
                continue
            if is_ffpwa:
                continue
            if cls in classes or desk in classes or rname in classes:
                return True
            if tq and (cls == tq or desk == tq or (len(tq) >= 4 and tq in title)):
                return True
            if any(title == n or title.startswith(n + ' ') for n in names):
                return True
        return False

    for item in items:
        app_query = str(item.get('app') or '').strip()
        if not app_query or app_query.startswith('kwin-id:') or actions.norm(app_query) in ('current', 'ativa', 'ativo', 'atual', 'essa', 'esta', 'foco'):
            continue
        spec = _resolve_app_spec(app_query)
        if not has_window(spec):
            app_obj, score = actions.find_app(app_query)
            if app_obj is not None and score >= 0.72:
                actions._launch_direct(app_obj)
                launched.append(app_obj.name)

    if launched:
        deadline = time.monotonic() + 3.5
        while time.monotonic() < deadline:
            time.sleep(0.25)
            wins = actions._kwin_list_windows() or []
            all_ready = True
            for item in items:
                app_query = str(item.get('app') or '').strip()
                if not app_query or app_query.startswith('kwin-id:'):
                    continue
                if not has_window(_resolve_app_spec(app_query)):
                    all_ready = False
                    break
            if all_ready:
                break
    return launched


_KWIN_TILE_ENGINE_JS = '''
function rect(x,y,width,height) {return {x:x,y:y,width:width,height:height};}
function coords(g) {return [g.x,g.y,g.width,g.height];}
function resolveScreenObj(targetName) {
    var screens = workspace.screens || [];
    if (!screens.length) return null;
    if (targetName) {
        var tn = String(targetName).toLowerCase();
        for (var i = 0; i < screens.length; i++) {
            if (String(screens[i].name || "").toLowerCase() === tn) return screens[i];
        }
    }
    return workspace.activeScreen || screens[0];
}

function collectLeafTiles(tile, out) {
    if (!tile) return;
    var kids = tile.tiles || [];
    if (!kids.length) {
        out.push(tile);
        return;
    }
    for (var i = 0; i < kids.length; i++) {
        collectLeafTiles(kids[i], out);
    }
}

function sortLeavesSpatial(leaves) {
    return leaves.slice().sort(function(a, b) {
        var ga = a.relativeGeometry;
        var gb = b.relativeGeometry;
        var dx = ga.x - gb.x;
        if (Math.abs(dx) > 0.03) return dx;
        return ga.y - gb.y;
    });
}

function sameShape(tile, spec) {
    if (!tile || !spec) return false;
    var specKids = spec.tiles || [];
    var curKids = tile.tiles || [];
    if (specKids.length !== curKids.length) return false;
    if (!specKids.length) return true;
    var wantDir = (spec.layoutDirection === "vertical") ? 2 : 1;
    if (Number(tile.layoutDirection) !== wantDir) return false;
    for (var i = 0; i < specKids.length; i++) {
        var g = curKids[i].relativeGeometry;
        var wantSize = (wantDir === 2) ? Number(specKids[i].height || 0) : Number(specKids[i].width || 0);
        var curSize = (wantDir === 2) ? Number(g.height) : Number(g.width);
        if (wantSize > 0 && Math.abs(curSize - wantSize) > 0.015) return false;
        if (!sameShape(curKids[i], specKids[i])) return false;
    }
    return true;
}

function syncTileTree(tile, spec, isRoot) {
    var specKids = spec.tiles || [];
    if (!specKids.length) return;
    var dir = (spec.layoutDirection === "vertical") ? 2 : 1;
    var cur = tile.tiles || [];
    while (cur.length > 0) {
        var before = cur.length;
        cur[cur.length - 1].remove();
        cur = tile.tiles || [];
        if (cur.length >= before) throw Error("KWin recusou a divisão");
    }
    // Em KWin 6, split(dir) divide o tile em 2 filhos quando vazio, e adicionar filhos extras chama split(dir) no último filho
    tile.split(dir);
    for (var k = 2; k < specKids.length; k++) {
        var kidsNow = tile.tiles || [];
        if (kidsNow.length > 0) {
            kidsNow[kidsNow.length - 1].split(dir);
        }
    }
    var finalKids = tile.tiles || [];
    if (finalKids.length === specKids.length && finalKids.length >= 2) {
        // Ajusta larguras/alturas acumuladas via resizeByPixels nos divisores
        var parentAbs = tile.absoluteGeometry;
        var totalPx = (dir === 2) ? parentAbs.height : parentAbs.width;
        var acc = 0;
        for (var i = 0; i < finalKids.length - 1; i++) {
            var child = finalKids[i];
            var wantFrac = Number((dir === 2) ? specKids[i].height : specKids[i].width) || (1 / finalKids.length);
            var wantPx = Math.round(totalPx * wantFrac);
            var curAbs = child.absoluteGeometry;
            var curPx = (dir === 2) ? curAbs.height : curAbs.width;
            var delta = wantPx - curPx;
            if (Math.abs(delta) >= 2 && typeof child.resizeByPixels === "function") {
                try {
                    // Qt.RightEdge=4 / Qt.BottomEdge=8 no KWin
                    child.resizeByPixels(delta, dir === 2 ? 8 : 4);
                } catch (e) {}
            }
        }
    }
    var refreshed = tile.tiles || [];
    for (var j = 0; j < Math.min(refreshed.length, specKids.length); j++) {
        if (specKids[j].tiles && specKids[j].tiles.length) {
            syncTileTree(refreshed[j], specKids[j], false);
        }
    }
}

function findWindowBySpec(spec, usedIds) {
    if (spec.current) {
        var aw = workspace.activeWindow;
        if (aw && aw.normalWindow && !isProtected(aw)) return aw;
    }
    var wins = workspace.windowList();
    for (var i = wins.length - 1; i >= 0; i--) {
        var w = wins[i];
        if (!w.normalWindow || isProtected(w)) continue;
        var wid = String(w.internalId || i);
        if (spec.id ? spec.id === wid : matchesSpec(w, spec)) {
            if (!usedIds[wid]) return w;
        }
    }
    return null;
}

function pickTileForSlot(leaves, slotRaw, usedLeafIdx) {
    var slot = String(slotRaw || "").toLowerCase().trim();
    if (/^\\d+$/.test(slot)) {
        var num = parseInt(slot, 10);
        if (num >= 1 && num <= leaves.length) return num - 1;
    }
    var targets = {
        "left": [0.22, 0.50], "esquerda": [0.22, 0.50], "esq": [0.22, 0.50],
        "right": [0.78, 0.50], "direita": [0.78, 0.50], "dir": [0.78, 0.50],
        "center": [0.50, 0.50], "centro": [0.50, 0.50], "meio": [0.50, 0.50],
        "top": [0.50, 0.22], "topo": [0.50, 0.22], "cima": [0.50, 0.22],
        "bottom": [0.50, 0.78], "baixo": [0.50, 0.78], "inferior": [0.50, 0.78],
        "top_left": [0.22, 0.22], "superior_esquerda": [0.22, 0.22], "cima_esquerda": [0.22, 0.22],
        "top_right": [0.78, 0.22], "superior_direita": [0.78, 0.22], "cima_direita": [0.78, 0.22],
        "bottom_left": [0.22, 0.78], "inferior_esquerda": [0.22, 0.78], "baixo_esquerda": [0.22, 0.78],
        "bottom_right": [0.78, 0.78], "inferior_direita": [0.78, 0.78], "baixo_direita": [0.78, 0.78],
        "master": [0.22, 0.50], "principal": [0.22, 0.50]
    };
    var pt = targets[slot];
    if (pt) {
        var best = -1;
        var bestDist = 1e9;
        for (var i = 0; i < leaves.length; i++) {
            if (usedLeafIdx[i]) continue;
            var g = leaves[i].relativeGeometry;
            var cx = g.x + g.width * 0.5;
            var cy = g.y + g.height * 0.5;
            var d = Math.pow(cx - pt[0], 2) + Math.pow(cy - pt[1], 2);
            if (d < bestDist) {
                bestDist = d;
                best = i;
            }
        }
        if (best >= 0) return best;
    }
    for (var j = 0; j < leaves.length; j++) {
        if (!usedLeafIdx[j]) return j;
    }
    return 0;
}

function tileWindowToLeaf(w, scr, leaf) {
    if (!w || !leaf) return;
    if (w.minimized) w.minimized = false;
    if (w.fullScreen) w.fullScreen = false;
    if (w.maximizeMode !== 0 && typeof w.setMaximize === "function") w.setMaximize(false, false);
    if (scr && w.output !== scr && typeof workspace.sendClientToScreen === "function") {
        workspace.sendClientToScreen(w, scr);
    }
    w.tile = leaf;
    if (!w.tile) {
        var ag = leaf.absoluteGeometry;
        w.frameGeometry = rect(ag.x, ag.y, ag.width, ag.height);
    }
}
'''


def _slot_key(raw: str) -> str:
    from minerva_voice import actions

    return actions.norm(raw).replace(' ', '_')


def _apply_tiling_layout(
    *,
    screen: str | int | None = None,
    preset: str = 'halves',
    ratios: list[float] | None = None,
    layout_tree: dict[str, Any] | str | None = None,
    padding: int | None = None,
    assignments: list[dict[str, Any]] | None = None,
    apps: list[str] | None = None,
    open_missing: bool = True,
    count: int | None = None,
) -> str:
    from minerva_voice import actions

    screen_info = resolve_screen_target(screen)
    desk = _current_desktop_info()
    desktop_id = desk.get('desktopId') or ''
    output_uuid = screen_info.get('uuid') or ''

    assign_list: list[dict[str, Any]] = []
    if assignments:
        for item in assignments:
            if isinstance(item, dict) and item.get('app'):
                assign_list.append({
                    'app': str(item['app']).strip(),
                    'slot': _slot_key(str(item.get('slot') or '')),
                })
    elif apps:
        for idx, app_name in enumerate(apps):
            if str(app_name).strip():
                assign_list.append({'app': str(app_name).strip(), 'slot': str(idx + 1)})

    inferred_count = count or (len(assign_list) if assign_list else None)
    tree = build_tile_tree(preset, ratios=ratios, layout_tree=layout_tree, count=inferred_count)
    tree_json = json.dumps(tree, separators=(',', ':'), ensure_ascii=False)

    pad_val: int | None = None
    if padding is not None:
        pad_val = max(0, min(48, int(padding)))

    if desktop_id and output_uuid:
        _kwrite('kwinrc', ['Tiling', desktop_id, output_uuid], 'tiles', tree_json)
        if pad_val is not None:
            _kwrite('kwinrc', ['Tiling', desktop_id, output_uuid], 'padding', str(pad_val))
        _kwin_reconfigure()
        time.sleep(0.15)

    launched: list[str] = []
    if assign_list and open_missing:
        launched = _open_missing_for_assignments(assign_list)

    resolved_items = [
        {'spec': _resolve_app_spec(item['app']), 'slot': item['slot'], 'query': item['app']}
        for item in assign_list
    ]

    tag = f'MWT_{uuid.uuid4().hex[:8]}'
    js = actions._KWIN_HELPERS_JS + _KWIN_TILE_ENGINE_JS + f'''
var targetScreen = {json.dumps(screen_info.get('name') or '')};
var specTree = {json.dumps(tree)};
var desiredPadding = {json.dumps(pad_val)};
var items = {json.dumps(resolved_items)};

var scr = resolveScreenObj(targetScreen);
var tm = scr ? workspace.tilingForScreen(scr) : null;
var root = tm ? tm.rootTile : null;
if (!root) {{
    print("{tag}:" + JSON.stringify({{ok: false, error: "Tiling do KWin indisponível nesta tela."}}));
}} else {{
    if (desiredPadding !== null) {{
        try {{ root.padding = desiredPadding; }} catch (e) {{}}
    }}
    if (!sameShape(root, specTree)) {{
        syncTileTree(root, specTree, true);
    }}
    var leaves = [];
    collectLeafTiles(root, leaves);
    leaves = sortLeavesSpatial(leaves);

    var placed = [];
    var missing = [];
    var usedWinIds = {{}};
    var usedLeafIdx = {{}};
    var lastWin = null;
    for (var i = 0; i < items.length; i++) {{
        var it = items[i];
        var w = findWindowBySpec(it.spec, usedWinIds);
        if (!w) {{
            missing.push(it.query);
            continue;
        }}
        var wid = String(w.internalId || i);
        usedWinIds[wid] = true;
        var lIdx = pickTileForSlot(leaves, it.slot, usedLeafIdx);
        if (usedLeafIdx[lIdx]) {{ missing.push(it.query); continue; }}
        usedLeafIdx[lIdx] = true;
        var leaf = leaves[lIdx];
        tileWindowToLeaf(w, scr, leaf);
        lastWin = w;
        var fg = w.frameGeometry;
        placed.push({{
            id:wid, tile:coords(leaf.absoluteGeometry),
            app: it.spec.label || it.query,
            title: String(w.caption || ""),
            slot: lIdx + 1,
            relW: Math.round(leaf.relativeGeometry.width * 100),
            relH: Math.round(leaf.relativeGeometry.height * 100),
            geom: {{x: Math.round(fg.x), y: Math.round(fg.y), w: Math.round(fg.width), h: Math.round(fg.height)}}
        }});
    }}
    if (lastWin) workspace.activeWindow = lastWin;
    var slotsSummary = [];
    for (var s = 0; s < leaves.length; s++) {{
        var lg = leaves[s].relativeGeometry;
        slotsSummary.push({{slot: s + 1, wPct: Math.round(lg.width * 100), hPct: Math.round(lg.height * 100)}});
    }}
    print("{tag}:" + JSON.stringify({{
        ok: true,
        screen: scr ? String(scr.name || "") : "",
        padding: Number(root.padding || 0),
        shape:sameShape(root, specTree), slots: slotsSummary,
        placed: placed,
        missing: missing
    }}));
}}
'''
    raw = actions._kwin_run(js, expect_tag=tag, timeout=3.5)
    if not raw:
        raise KWinWindowError('O KWin não respondeu ao aplicar o layout de tiling.')
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise KWinWindowError('Resposta inválida do KWin ao configurar tiling.') from exc
    if not data.get('ok'):
        raise KWinWindowError(str(data.get('error') or 'Falha ao aplicar tiling no KWin.'))

    if not data.get('shape') or data.get('missing') or len(data['placed']) != len(assign_list):
        raise KWinWindowError('Divisão incompleta. Confira o layout e as janelas: ' + ', '.join(data.get('missing', [])))
    actions._verify_windows({item['id']:{'min':False, 'tile':item['tile']} for item in data['placed']})
    slots_txt = ', '.join(f'{s["wPct"]}%×{s["hPct"]}%' for s in data.get('slots') or [])
    parts = [f'Layout aplicado em {data.get("screen") or "tela"} ({slots_txt}; espaçamento {data.get("padding", 4)}px).']
    if data.get('placed'):
        pos_txt = ', '.join(f'{p["app"]} no espaço {p["slot"]} ({p["relW"]}%×{p["relH"]}%)' for p in data['placed'])
        parts.append(f'Janelas organizadas: {pos_txt}.')
    if launched:
        parts.append(f'Abertos agora: {actions._format_pt_list(launched)}.')
    if data.get('missing'):
        parts.append(f'Não encontrei janela aberta para: {actions._format_pt_list(data["missing"])}.')
    return ' '.join(parts)


# -- Ações de alto nível -------------------------------------------------------------------------


def _get_tiling(screen: str | int | None = None) -> str:
    from minerva_voice import actions

    target = resolve_screen_target(screen) if screen is not None else None
    tag = f'MGT_{uuid.uuid4().hex[:8]}'
    js = actions._KWIN_HELPERS_JS + '''
function dumpTile(t) {
    var wins = [];
    var ws = t.windows || [];
    for (var i = 0; i < ws.length; i++) {
        wins.push(String(ws[i].caption || ws[i].resourceClass || ""));
    }
    var rg = t.relativeGeometry;
    var kids = [];
    var cs = t.tiles || [];
    for (var j = 0; j < cs.length; j++) kids.push(dumpTile(cs[j]));
    return {
        dir: Number(t.layoutDirection) === 2 ? "vertical" : "horizontal",
        wPct: Math.round(rg.width * 100),
        hPct: Math.round(rg.height * 100),
        windows: wins,
        tiles: kids
    };
}
var out = [];
var want = ''' + json.dumps(target.get('name') if target else '') + ''';
var screens = workspace.screens || [];
for (var i = 0; i < screens.length; i++) {
    var s = screens[i];
    if (want && String(s.name || "").toLowerCase() !== want.toLowerCase()) continue;
    var tm = workspace.tilingForScreen(s);
    var rt = tm ? tm.rootTile : null;
    out.push({
        screen: String(s.name || ""),
        padding: rt ? Number(rt.padding || 0) : 0,
        tree: rt ? dumpTile(rt) : null
    });
}
print("''' + tag + ''':" + JSON.stringify(out));
'''
    raw = actions._kwin_run(js, expect_tag=tag, timeout=2.5)
    if not raw:
        raise KWinWindowError('Não consegui ler o layout de tiling do KWin.')
    screens = json.loads(raw)
    if not screens:
        return 'Nenhuma tela encontrada para consultar o tiling.'
    lines = []
    for scr in screens:
        lines.append(f'Tela {scr["screen"]} (padding {scr["padding"]}px): {json.dumps(scr["tree"], ensure_ascii=False)}')
    return '\n'.join(lines)


def _list_windows_detailed() -> str:
    from minerva_voice import actions

    tag = f'MWD_{uuid.uuid4().hex[:8]}'
    js = actions._KWIN_HELPERS_JS + f'''
var out = [];
var active = workspace.activeWindow;
var wins = workspace.windowList();
for (var i = 0; i < wins.length; i++) {{
    var w = wins[i];
    if (!w.normalWindow || isProtected(w)) continue;
    var fg = w.frameGeometry;
    var desks = (w.desktops || []).map(function(d){{ return String(d.name || ""); }});
    out.push({{
        id: String(w.internalId), cls: String(w.resourceClass || ""),
        title: String(w.caption || ""),
        screen: w.output ? String(w.output.name || "") : "",
        desktops: desks,
        onAllDesktops: Boolean(w.onAllDesktops),
        active: (w === active),
        minimized: Boolean(w.minimized),
        maximized: Number(w.maximizeMode || 0),
        fullScreen: Boolean(w.fullScreen),
        keepAbove: Boolean(w.keepAbove),
        tiled: Boolean(w.tile),
        geom: [Math.round(fg.x), Math.round(fg.y), Math.round(fg.width), Math.round(fg.height)]
    }});
}}
print("{tag}:" + JSON.stringify(out));
'''
    raw = actions._kwin_run(js, expect_tag=tag, timeout=2.5)
    if not raw:
        raise KWinWindowError('Não consegui listar as janelas pelo KWin.')
    wins = json.loads(raw)
    if not wins:
        return 'Nenhuma janela aberta no momento.'
    lines = []
    for idx, w in enumerate(wins, 1):
        flags = []
        if w['active']:
            flags.append('ativa')
        if w['tiled']:
            flags.append('em tile')
        if w['maximized'] == 3:
            flags.append('maximizada')
        if w['minimized']:
            flags.append('minimizada')
        if w['fullScreen']:
            flags.append('tela cheia')
        if w['keepAbove']:
            flags.append('sempre no topo')
        fl = f' [{", ".join(flags)}]' if flags else ''
        g = w['geom']
        lines.append(f'{idx}. "{w["title"] or w["cls"]}" ({w["cls"]}) em {w["screen"]} {g[2]}x{g[3]}@{g[0]},{g[1]}{fl} kwin-id:{w["id"]}')
    return '\n'.join(lines)


def _arrange_geometry(*, screen, apps, preset, ratios, padding, open_missing, count):
    """Organização temporária na área útil, preservando a árvore Meta+T."""
    from minerva_voice import actions

    tree = build_tile_tree(preset, ratios=ratios, count=count)
    boxes = []

    def visit(node, x, y, width, height):
        if not node.get('tiles'):
            boxes.append([x,y,width,height])
            return
        vertical = node.get('layoutDirection') == 'vertical'
        for child in node['tiles']:
            if vertical:
                h = height * child['height']
                visit(child, x,y,width,h)
                y += h
            else:
                w = width * child['width']
                visit(child,x,y,w,height)
                x += w

    visit(tree,0,0,1,1)
    if len(apps)>len(boxes) or not apps:
        raise KWinWindowError('Quantidade de janelas incompatível com a divisão.')
    target = resolve_screen_target(screen)['name']
    if open_missing:
        if _open_missing_for_assignments([{'app': q} for q in apps]):
            from minerva_voice.workspaces import include_new_windows
            include_new_windows()
    specs = [_resolve_app_spec(q) for q in apps]
    tag = 'MARR_' + uuid.uuid4().hex
    js = actions._KWIN_HELPERS_JS + _KWIN_TILE_ENGINE_JS + f"""
(function(){{
    var specs={json.dumps(specs)}, boxes={json.dumps(boxes)}, gap={max(0,min(48,int(padding or 0)))};
    var screen=resolveScreenObj({json.dumps(target)}), checks={{}}, windows=[];
    var ca=workspace.clientArea(KWin.MaximizeArea,screen,workspace.currentDesktop);
    for(var i=0;i<specs.length;i++){{
        var w=findWindowBySpec(specs[i],checks), b=boxes[i];
        if(!w || checks[String(w.internalId)]) return;
        var g=[Math.round(ca.x+b[0]*ca.width)+gap, Math.round(ca.y+b[1]*ca.height)+gap,
               Math.round(b[2]*ca.width)-2*gap, Math.round(b[3]*ca.height)-2*gap];
        if(g[2]<100 || g[3]<80) return;
        checks[String(w.internalId)]={{geom:g,min:false,screen:String(screen.name)}};
        windows.push(w);
    }}
    for(var j=0;j<windows.length;j++){{
        var w=windows[j], g=checks[String(w.internalId)].geom;
        w.minimized=false; w.fullScreen=false; w.tile=null; w.setMaximize(false,false);
        if(w.output!==screen) workspace.sendClientToScreen(w,screen);
        w.frameGeometry=rect(g[0],g[1],g[2],g[3]);
    }}
    for(var k=windows.length-1;k>=0;k--) workspace.activeWindow=windows[k];
    print("{tag}:"+JSON.stringify(checks));
}})();
"""
    raw = actions._kwin_run(js,expect_tag=tag)
    if not raw:
        raise KWinWindowError('Não consegui localizar janelas distintas ou dimensionar os espaços.')
    checks = json.loads(raw)
    actions._verify_windows(checks)
    return f'Organizei {len(checks)} janelas em {target} ({preset}). Posições verificadas.'


def _arrange_windows(
    *,
    count: int | None = None,
    screen: str | int | None = None,
    apps: list[str] | None = None,
    preset: str | None = None,
    ratios: list[float] | None = None,
    padding: int | None = None,
    open_missing: bool = True,
) -> str:
    from minerva_voice import actions

    if apps:
        clean_apps = [str(a).strip() for a in apps if str(a).strip()]
        if len(clean_apps) == 1 and not preset:
            return _window_action(app=clean_apps[0], subaction='maximize', screen=screen)
        chosen = preset or (
            'halves' if len(clean_apps) == 2 else
            'master_stack' if len(clean_apps) == 3 else
            'grid_2x2' if len(clean_apps) == 4 else
            'columns'
        )
        return _arrange_geometry(
            screen=screen, preset=chosen, ratios=ratios, padding=padding,
            apps=clean_apps, open_missing=open_missing, count=len(clean_apps),
        )

    screen_info = resolve_screen_target(screen)
    wins = actions._kwin_list_windows()
    if wins is None:
        raise KWinWindowError('Não consegui listar as janelas abertas.')
    # Coleta as janelas visíveis (não minimizadas)
    visible = [w for w in wins if not w.get('min') and w.get('here', True)
               and w.get('screen') == screen_info.get('name')]
    if not visible:
        raise KWinWindowError('Não há janelas visíveis abertas para organizar.')
    visible.sort(key=lambda w: not w.get('active'))
    explicit = _PRESET_ALIASES.get(_slot_key(preset or ''))
    limit = {'halves': 2, 'thirds': 3, 'ultrawide': 3, 'grid_2x2': 4}.get(explicit, count or 6)
    if len(visible) == 1 and (explicit == 'halves' or count == 2):
        result = _snap_window(app='kwin-id:'+visible[0]['id'], position='left', screen=screen_info['name'])
        return result + ' Só havia uma janela visível. A metade direita ficou livre.'
    if len(visible) == 1 and not preset:
        label = 'kwin-id:' + visible[0]['id']
        return _window_action(app=label, subaction='maximize', screen=screen_info.get('name'))

    # Usa as até 6 primeiras janelas visíveis em assignments por classe/título
    picked = visible[:max(1, min(6, limit))]
    chosen = preset or (
        'halves' if len(picked) == 2 else
        'master_stack' if len(picked) == 3 else
        'grid_2x2' if len(picked) == 4 else
        'columns'
    )
    queries = ['kwin-id:' + w['id'] for w in picked]
    return _arrange_geometry(
        screen=screen_info.get('name'), preset=chosen, ratios=ratios, padding=padding,
        apps=queries, open_missing=False, count=len(picked),
    )


def _snap_window(
    *,
    app: str | None = None,
    position: str = 'left',
    screen: str | int | None = None,
    tile_index: int | None = None,
) -> str:
    from minerva_voice import actions

    pos = _slot_key(position or 'left')
    pos = {'a_direita':'right','a_esquerda':'left','lado_direito':'right','lado_esquerdo':'left'}.get(pos,pos)
    spec = _resolve_app_spec(app or 'current')
    if spec.get('current'):
        wins = actions._kwin_list_windows() or []
        eligible = [w for w in wins if w.get('here') and not w.get('min')]
        current = next((w for w in eligible if w.get('active')), None)
        if not current and eligible:
            current = eligible[0]
        if current:
            spec = {'id':current['id']}
            if not screen and tile_index is None and pos in ('left','right','esquerda','direita'):
                from minerva_voice.workspaces import split_partner
                side = 'right' if pos in ('right','direita') else 'left'
                other = split_partner(current['id'], side)
                if other and any(w['id']==other for w in eligible):
                    return _swap_windows(app='kwin-id:'+current['id'], target_app='kwin-id:'+other)
    scr = resolve_screen_target(screen) if screen is not None else None

    if tile_index is not None or pos.isdigit():
        idx = int(tile_index if tile_index is not None else pos)
        tag = f'MWSI_{uuid.uuid4().hex[:8]}'
        js = actions._KWIN_HELPERS_JS + _KWIN_TILE_ENGINE_JS + f'''
var scr = resolveScreenObj({json.dumps(scr.get('name') if scr else '')});
var w = findWindowBySpec({json.dumps(spec)}, {{}});
if (!w) {{
    print("{tag}:" + JSON.stringify({{ok: false, error: "Janela não encontrada."}}));
}} else {{
    var tm = workspace.tilingForScreen(scr || w.output);
    var leaves = sortLeavesSpatial((function(){{ var a=[]; collectLeafTiles(tm.rootTile, a); return a; }})());
    var idx = {idx} - 1;
    if (!leaves[idx]) throw Error("Espaço inexistente");
    tileWindowToLeaf(w, scr || w.output, leaves[idx]);
    workspace.activeWindow = w;
    print("{tag}:" + JSON.stringify({{ok: true, title: String(w.caption || ""), id:String(w.internalId), tile:coords(leaves[idx].absoluteGeometry), slot: idx + 1, total: leaves.length}}));
}}
'''
        raw = actions._kwin_run(js, expect_tag=tag, timeout=2.5)
        data = json.loads(raw) if raw else {}
        if not data.get('ok'):
            raise KWinWindowError(data.get('error') or 'Falha ao encaixar janela no tile.')
        actions._verify_windows({data['id']:{'min':False,'tile':data['tile']}})
        return f'Janela "{data["title"]}" encaixada no espaço {data["slot"]} de {data["total"]}.'

    fracs = {
        'left': (0.0, 0.0, 0.5, 1.0), 'esquerda': (0.0, 0.0, 0.5, 1.0),
        'right': (0.5, 0.0, 0.5, 1.0), 'direita': (0.5, 0.0, 0.5, 1.0),
        'top': (0.0, 0.0, 1.0, 0.5), 'topo': (0.0, 0.0, 1.0, 0.5), 'cima': (0.0, 0.0, 1.0, 0.5),
        'bottom': (0.0, 0.5, 1.0, 0.5), 'baixo': (0.0, 0.5, 1.0, 0.5),
        'top_left': (0.0, 0.0, 0.5, 0.5), 'superior_esquerda': (0.0, 0.0, 0.5, 0.5),
        'top_right': (0.5, 0.0, 0.5, 0.5), 'superior_direita': (0.5, 0.0, 0.5, 0.5),
        'bottom_left': (0.0, 0.5, 0.5, 0.5), 'inferior_esquerda': (0.0, 0.5, 0.5, 0.5),
        'bottom_right': (0.5, 0.5, 0.5, 0.5), 'inferior_direita': (0.5, 0.5, 0.5, 0.5),
        'center': (0.15, 0.10, 0.70, 0.80), 'centro': (0.15, 0.10, 0.70, 0.80),
        'untile': None, 'float': None, 'flutuante': None, 'soltar': None,
    }
    if pos not in fracs:
        raise KWinWindowError(
            f'Posição inválida: "{position}". Use left, right, top, bottom, top_left, top_right, '
            'bottom_left, bottom_right, center, float ou tile_index.'
        )
    rect_f = fracs[pos]
    tag = f'MWSN_{uuid.uuid4().hex[:8]}'
    js = actions._KWIN_HELPERS_JS + _KWIN_TILE_ENGINE_JS + f'''
var w = findWindowBySpec({json.dumps(spec)}, {{}});
if (!w) {{
    print("{tag}:" + JSON.stringify({{ok: false, error: "Janela não encontrada."}}));
}} else {{
    var scr = {json.dumps(scr.get('name') if scr else '')} ? resolveScreenObj({json.dumps(scr.get('name') if scr else '')}) : w.output;
    if (w.minimized) w.minimized = false;
    if (w.fullScreen) w.fullScreen = false;
    if (w.maximizeMode !== 0 && typeof w.setMaximize === "function") w.setMaximize(false, false);
    if (scr && w.output !== scr) workspace.sendClientToScreen(w, scr);
    var wanted, rf = {json.dumps(rect_f)};
    if (rf === null) {{
        w.tile = null;
    }} else {{
        w.tile = null;
        var ca = workspace.clientArea(KWin.MaximizeArea, scr || w.output, workspace.currentDesktop);
        wanted = rect(
            Math.round(ca.x + ca.width * rf[0]),
            Math.round(ca.y + ca.height * rf[1]),
            Math.round(ca.width * rf[2]),
            Math.round(ca.height * rf[3])
        );
        w.frameGeometry = wanted;
    }}
    workspace.activeWindow = w;
    print("{tag}:" + JSON.stringify({{ok: true, id:String(w.internalId), geom:rf ? coords(wanted) : null, title: String(w.caption || "")}}));
}}
'''
    raw = actions._kwin_run(js, expect_tag=tag, timeout=2.5)
    data = json.loads(raw) if raw else {}
    if not data.get('ok'):
        raise KWinWindowError(data.get('error') or 'Falha ao posicionar janela.')
    actions._verify_windows({data['id']: {'geom':data['geom'], 'min':False} if data['geom'] else {'tiled':False}})
    return f'Janela "{data["title"]}" posicionada ({position}).'


def _swap_windows(*, app: str | None = None, target_app: str = '') -> str:
    from minerva_voice import actions

    if not target_app or not str(target_app).strip():
        raise KWinWindowError('Informe a segunda janela (target_app) para trocar de lugar.')
    sp1 = _resolve_app_spec(app or 'current')
    sp2 = _resolve_app_spec(target_app)
    tag = f'MWSW_{uuid.uuid4().hex[:8]}'
    js = actions._KWIN_HELPERS_JS + _KWIN_TILE_ENGINE_JS + f'''
var used = {{}};
var w1 = findWindowBySpec({json.dumps(sp1)}, used);
if (w1) used[String(w1.internalId || "w1")] = true;
var w2 = findWindowBySpec({json.dumps(sp2)}, used);
if (!w1 || !w2 || w1 === w2) {{
    print("{tag}:" + JSON.stringify({{ok: false, error: "Preciso de duas janelas distintas abertas para trocar."}}));
}} else {{
    var t1 = w1.tile, t2 = w2.tile;
    var g1 = rect(w1.frameGeometry.x, w1.frameGeometry.y, w1.frameGeometry.width, w1.frameGeometry.height);
    var g2 = rect(w2.frameGeometry.x, w2.frameGeometry.y, w2.frameGeometry.width, w2.frameGeometry.height);
    var s1 = w1.output, s2 = w2.output;
    if (t1 && t2) {{
        w1.tile = null; w2.tile = null;
        tileWindowToLeaf(w1, s2, t2);
        tileWindowToLeaf(w2, s1, t1);
    }} else {{
        w1.tile = null; w2.tile = null;
        if (s1 !== s2) {{
            workspace.sendClientToScreen(w1, s2);
            workspace.sendClientToScreen(w2, s1);
        }}
        w1.frameGeometry = g2;
        w2.frameGeometry = g1;
        if (t2) w1.tile = t2;
        if (t1) w2.tile = t1;
    }}
    print("{tag}:" + JSON.stringify({{ok: true, ids:[String(w1.internalId),String(w2.internalId)], goals:[coords(g2),coords(g1)], a: String(w1.caption || ""), b: String(w2.caption || "")}}));
}}
'''
    raw = actions._kwin_run(js, expect_tag=tag, timeout=2.5)
    data = json.loads(raw) if raw else {}
    if not data.get('ok'):
        raise KWinWindowError(data.get('error') or 'Falha ao trocar as janelas.')
    actions._verify_windows({k:{'geom':v} for k,v in zip(data['ids'],data['goals'])})
    return f'Troquei as posições de "{data["a"]}" e "{data["b"]}".'


def _window_action(
    *,
    app: str | None = None,
    subaction: str = 'focus',
    screen: str | int | None = None,
    desktop: str | int | None = None,
    opacity: float | None = None,
    x: str | int | float | None = None,
    y: str | int | float | None = None,
    width: str | int | float | None = None,
    height: str | int | float | None = None,
) -> str:
    from minerva_voice import actions

    act = _slot_key(subaction or 'focus')
    spec = _resolve_app_spec(app or 'current')
    scr = resolve_screen_target(screen) if screen is not None else None
    tag = f'MWWA_{uuid.uuid4().hex[:8]}'

    def parse_dim(v: Any) -> dict[str, Any] | None:
        if v is None or v == '':
            return None
        s = str(v).strip()
        if s.endswith('%'):
            return {'pct': float(s[:-1]) / 100.0}
        return {'px': int(round(float(s)))}

    geom_req = {
        'x': parse_dim(x), 'y': parse_dim(y),
        'w': parse_dim(width), 'h': parse_dim(height),
    }

    js = actions._KWIN_HELPERS_JS + _KWIN_TILE_ENGINE_JS + f'''
(function() {{
var act = {json.dumps(act)};
var wid, goal, wanted;

var w = findWindowBySpec({json.dumps(spec)}, {{}});
if (!w) {{
    print("{tag}:" + JSON.stringify({{ok: false, error: "Janela não encontrada."}}));
}} else {{
    if (act === "minimize_others") {{
        var keep = w;
        var wins = workspace.windowList();
        var cnt = 0; var changed = {{}};
        for (var i = 0; i < wins.length; i++) {{
            var ow = wins[i];
            if (!ow.normalWindow || isProtected(ow) || ow === keep) continue;
            if (!ow.minimized) {{ changed[String(ow.internalId)] = {{min:true}}; ow.minimized = true; cnt++; }}
        }}
        print("{tag}:" + JSON.stringify({{ok: true, checks: changed, msg: "Minimizei " + cnt + " outra(s) janela(s)."}}));
    }} else {{
        var title = String(w.caption || w.resourceClass || "");
        wid = String(w.internalId);
        if (act === "maximize" || act === "maximizar") {{
            if (w.minimized) w.minimized = false;
            w.tile = null;
            w.setMaximize(true, true);
            workspace.activeWindow = w;
        }} else if (act === "unmaximize" || act === "restore" || act === "desmaximizar" || act === "restaurar") {{
            if (w.minimized) w.minimized = false;
            w.setMaximize(false, false);
        }} else if (act === "maximize_vertical") {{
            w.setMaximize(true, Boolean(w.maximizeMode & 1));
        }} else if (act === "maximize_horizontal") {{
            w.setMaximize(Boolean(w.maximizeMode & 2), true);
        }} else if (act === "minimize" || act === "minimizar") {{
            w.minimized = true;
        }} else if (act === "unminimize" || act === "desminimizar") {{
            w.minimized = false;
            workspace.activeWindow = w;
        }} else if (act === "fullscreen" || act === "tela_cheia") {{
            w.fullScreen = true;
            workspace.activeWindow = w;
        }} else if (act === "unfullscreen" || act === "sair_tela_cheia") {{
            w.fullScreen = false;
        }} else if (act === "keep_above" || act === "sempre_topo" || act === "pin_top") {{
            w.keepAbove = true;
        }} else if (act === "unkeep_above" || act === "soltar_topo") {{
            w.keepAbove = false;
        }} else if (act === "keep_below") {{
            w.keepBelow = true;
        }} else if (act === "unkeep_below") {{
            w.keepBelow = false;
        }} else if (act === "pin_all_desktops" || act === "todas_areas") {{
            w.onAllDesktops = true;
        }} else if (act === "unpin_all_desktops") {{
            w.onAllDesktops = false;
        }} else if (act === "no_border" || act === "sem_borda") {{
            w.noBorder = true;
        }} else if (act === "show_border" || act === "com_borda") {{
            w.noBorder = false;
        }} else if (act === "opacity" || act === "opacidade") {{
            var op = {json.dumps(opacity if opacity is not None else 1.0)};
            if (op > 1.0) op = op / 100.0;
            w.opacity = Math.max(0.15, Math.min(1.0, op));
        }} else if (act === "center" || act === "centralizar") {{
            w.tile = null;
            w.setMaximize(false, false);
            var ca = workspace.clientArea(KWin.MaximizeArea, w.output, workspace.currentDesktop);
            var fg = w.frameGeometry;
            wanted = rect(
                Math.round(ca.x + (ca.width - fg.width) / 2),
                Math.round(ca.y + (ca.height - fg.height) / 2),
                Math.round(fg.width), Math.round(fg.height)
            );
            w.frameGeometry = wanted;
        }} else if (act === "move_resize") {{
            w.tile = null;
            w.setMaximize(false, false);
            var s = {json.dumps(scr.get('name') if scr else '')} ? resolveScreenObj({json.dumps(scr.get('name') if scr else '')}) : w.output;
            var ca = workspace.clientArea(KWin.MaximizeArea, s, workspace.currentDesktop);
            var g = w.frameGeometry;
            var req = {json.dumps(geom_req)};
            function calc(specDim, base, total, cur) {{
                if (!specDim) return cur;
                if (specDim.pct !== undefined) return Math.round(base + total * specDim.pct);
                return Math.round(base + specDim.px);
            }}
            function calcSize(specDim, total, cur) {{
                if (!specDim) return cur;
                if (specDim.pct !== undefined) return Math.round(total * specDim.pct);
                return Math.round(specDim.px);
            }}
            var nx = calc(req.x, ca.x, ca.width, g.x);
            var ny = calc(req.y, ca.y, ca.height, g.y);
            var nw = calcSize(req.w, ca.width, g.width);
            var nh = calcSize(req.h, ca.height, g.height);
            wanted = rect(nx, ny, Math.max(200, nw), Math.max(150, nh));
            w.frameGeometry = wanted;
        }} else if (act === "move_to_screen" || act === "mover_tela") {{
            var targetS = resolveScreenObj({json.dumps(scr.get('name') if scr else '')});
            if (targetS) workspace.sendClientToScreen(w, targetS);
            workspace.activeWindow = w;
        }} else if (act === "move_to_desktop" || act === "mover_area") {{
            var dTarget = {json.dumps(str(desktop) if desktop is not None else '')};
            var ds = workspace.desktops || [];
            var foundD = null;
            for (var j = 0; j < ds.length; j++) {{
                if (/^\\d+$/.test(dTarget) && (j + 1) === parseInt(dTarget, 10)) {{ foundD = ds[j]; break; }}
                if (String(ds[j].name || "").toLowerCase() === dTarget.toLowerCase()) {{ foundD = ds[j]; break; }}
            }}
            if (foundD) w.desktops = [foundD];
        }} else if (act === "focus" || act === "focar") {{
            if (w.minimized) w.minimized = false;
            workspace.activeWindow = w;
        }} else if (act === "close" || act === "fechar") {{
            w.closeWindow();
        }} else {{
            print("{tag}:" + JSON.stringify({{ok: false, error: "Subação desconhecida: " + act}}));
            return;
        }}
        var goals = {{
            minimize:{{min:true}}, minimizar:{{min:true}}, unminimize:{{min:false}}, desminimizar:{{min:false}},
            maximize:{{max:3,min:false}}, maximizar:{{max:3,min:false}}, unmaximize:{{max:0}}, restore:{{max:0,min:false}},
            desmaximizar:{{max:0}}, restaurar:{{max:0}}, focus:{{active:true}}, focar:{{active:true}},
            fullscreen:{{full:true}}, tela_cheia:{{full:true}}, unfullscreen:{{full:false}}, sair_tela_cheia:{{full:false}},
            keep_above:{{above:true}}, sempre_topo:{{above:true}}, pin_top:{{above:true}}, unkeep_above:{{above:false}},
            soltar_topo:{{above:false}}, keep_below:{{below:true}}, unkeep_below:{{below:false}},
            pin_all_desktops:{{all:true}}, todas_areas:{{all:true}}, unpin_all_desktops:{{all:false}},
            no_border:{{borderless:true}}, sem_borda:{{borderless:true}}, show_border:{{borderless:false}}, com_borda:{{borderless:false}},
            close:null, fechar:null
        }};
        goal = goals[act];
        if (wanted) goal = {{geom:coords(wanted)}};
        if (typeof op === "number") goal = {{opacity:Math.max(0.15,Math.min(1,op))}};
        if (targetS) goal = {{screen:String(targetS.name)}};
        if (foundD) goal = {{desk:[String(foundD.id)]}};
        if (act==="maximize_vertical") goal={{max:2|(w.maximizeMode&1)}};
        if (act==="maximize_horizontal") goal={{max:1|(w.maximizeMode&2)}};
        if (goal===undefined) {{print("{tag}:"+JSON.stringify({{ok:false,error:"Destino inválido ou não verificável."}}));return;}}
        var checks={{}}; checks[wid]=goal;
        print("{tag}:"+JSON.stringify({{ok:true,checks:checks,msg:'Ação "' + act + '" confirmada em "' + title + '".'}}));
    }}
}}
}})();
'''
    raw = actions._kwin_run(js, expect_tag=tag, timeout=2.5)
    if not raw:
        raise KWinWindowError('O KWin não respondeu à ação da janela.')
    data = json.loads(raw)
    if not data.get('ok'):
        raise KWinWindowError(str(data.get('error') or 'Falha na ação da janela.'))
    actions._verify_windows(data['checks'])
    return str(data['msg'])


def _qdbus(*args: str, timeout: float = 3.0) -> str:
    if not shutil.which('qdbus6'):
        raise KWinWindowError('qdbus6 não está instalado.')
    res = subprocess.run(['qdbus6', *args], capture_output=True, text=True, timeout=timeout, check=False)
    if res.returncode != 0:
        raise KWinWindowError((res.stderr or res.stdout).strip() or f'Falha no D-Bus: {" ".join(args)}')
    return res.stdout.strip()


def _manage_desktops(
    *,
    subaction: str = 'list',
    desktop: str | int | None = None,
    name: str | None = None,
    rows: int | None = None,
) -> str:
    from minerva_voice import actions

    act = _slot_key(subaction or 'list')
    vdm = ('org.kde.KWin', '/VirtualDesktopManager')

    def list_parsed() -> tuple[list[tuple[int, str, str]], str]:
        raw = _qdbus(*vdm, 'org.freedesktop.DBus.Properties.Get', 'org.kde.KWin.VirtualDesktopManager', 'desktops')
        cur = _qdbus(*vdm, 'org.freedesktop.DBus.Properties.Get', 'org.kde.KWin.VirtualDesktopManager', 'current')
        # qdbus6 formata a(iss) ou linhas com posição, id e nome
        # Garantir lista exata via KWin JS que é uniforme e limpa:
        tag = f'MVD_{uuid.uuid4().hex[:6]}'
        js = f'''
var cur = workspace.currentDesktop ? String(workspace.currentDesktop.id || "") : "";
var ds = (workspace.desktops || []).map(function(d, idx) {{
    return [idx + 1, String(d.id || ""), String(d.name || "")];
}});
print("{tag}:" + JSON.stringify({{cur: cur, list: ds}}));
'''
        jraw = actions._kwin_run(js, expect_tag=tag, timeout=2.5)
        if jraw:
            parsed = json.loads(jraw)
            return [tuple(x) for x in parsed['list']], str(parsed['cur'])
        return [], cur

    items, cur_id = list_parsed()
    if act in ('list', 'status', 'listar'):
        if not items:
            return 'Nenhuma área de trabalho virtual encontrada.'
        lines = [
            f'{pos}. {dname}{" (atual)" if did == cur_id else ""}'
            for pos, did, dname in items
        ]
        return f'{len(items)} área(s) de trabalho virtual(is):\n' + '\n'.join(lines)

    if act in ('switch', 'trocar', 'ir'):
        if desktop is None:
            raise KWinWindowError('Informe qual área de trabalho ativar (número, nome, next ou previous).')
        dstr = str(desktop).strip().lower()
        if dstr in ('next', 'proxima', 'próxima'):
            _qdbus('org.kde.KWin', '/KWin', 'org.kde.KWin.nextDesktop')
            return 'Avancei para a próxima área de trabalho virtual.'
        if dstr in ('prev', 'previous', 'anterior'):
            _qdbus('org.kde.KWin', '/KWin', 'org.kde.KWin.previousDesktop')
            return 'Voltei para a área de trabalho virtual anterior.'
        if dstr.isdigit():
            pos = int(dstr)
            if 1 <= pos <= len(items):
                _qdbus('org.kde.KWin', '/KWin', 'org.kde.KWin.setCurrentDesktop', str(pos))
                return f'Área de trabalho {pos} ({items[pos - 1][2]}) ativada.'
        for pos, did, dname in items:
            if actions.norm(dname) == actions.norm(str(desktop)):
                _qdbus(*vdm, 'org.freedesktop.DBus.Properties.Set', 'org.kde.KWin.VirtualDesktopManager', 'current', did)
                return f'Área de trabalho "{dname}" ativada.'
        raise KWinWindowError(f'Área de trabalho "{desktop}" não encontrada.')

    if act in ('create', 'criar', 'add'):
        pos = len(items)
        new_name = (name or f'Área de trabalho {pos + 1}').strip()
        _qdbus(*vdm, 'org.kde.KWin.VirtualDesktopManager.createDesktop', str(pos), new_name)
        return f'Criei a área de trabalho virtual "{new_name}" (posição {pos + 1}).'

    if act in ('remove', 'remover', 'delete'):
        if len(items) <= 1:
            raise KWinWindowError('Não é possível remover a última área de trabalho virtual.')
        target = items[-1]
        if desktop is not None:
            dstr = str(desktop).strip()
            if dstr.isdigit() and 1 <= int(dstr) <= len(items):
                target = items[int(dstr) - 1]
            else:
                hit = next((x for x in items if actions.norm(x[2]) == actions.norm(dstr)), None)
                if hit:
                    target = hit
        _qdbus(*vdm, 'org.kde.KWin.VirtualDesktopManager.removeDesktop', target[1])
        return f'Removi a área de trabalho "{target[2]}".'

    if act in ('rename', 'renomear'):
        if not name:
            raise KWinWindowError('Informe o novo nome da área de trabalho.')
        target_id = cur_id
        if desktop is not None:
            dstr = str(desktop).strip()
            if dstr.isdigit() and 1 <= int(dstr) <= len(items):
                target_id = items[int(dstr) - 1][1]
            else:
                hit = next((x for x in items if actions.norm(x[2]) == actions.norm(dstr)), None)
                if hit:
                    target_id = hit[1]
        _qdbus(*vdm, 'org.kde.KWin.VirtualDesktopManager.setDesktopName', target_id, name.strip())
        return f'Área de trabalho renomeada para "{name.strip()}".'

    if act in ('set_rows', 'linhas'):
        if rows is None or not 1 <= int(rows) <= 6:
            raise KWinWindowError('rows deve ser entre 1 e 6.')
        _qdbus(*vdm, 'org.freedesktop.DBus.Properties.Set', 'org.kde.KWin.VirtualDesktopManager', 'rows', str(int(rows)))
        return f'Layout de áreas de trabalho ajustado para {int(rows)} linha(s).'

    raise KWinWindowError(f'Subação de desktops desconhecida: {subaction}')


def _workspace_action(subaction: str) -> str:
    act = _slot_key(subaction)
    if act in ('show_desktop', 'mostrar_area', 'minimizar_tudo'):
        _qdbus('org.kde.KWin', '/KWin', 'org.kde.KWin.showDesktop', 'true')
        return 'Área de trabalho exibida.'
    if act in ('restore_desktop', 'restaurar_area'):
        _qdbus('org.kde.KWin', '/KWin', 'org.kde.KWin.showDesktop', 'false')
        return 'Janelas restauradas.'
    shortcuts = {
        'overview': 'Overview',
        'visao_geral': 'Overview',
        'present_windows': 'ExposeAll',
        'expor_janelas': 'ExposeAll',
        'expose': 'Expose',
        'grid': 'Grid View',
        'grade_areas': 'Grid View',
        'tile_editor': 'Edit Tiles',
        'editar_tiling': 'Edit Tiles',
        'super_t': 'Edit Tiles',
    }
    sc_name = shortcuts.get(act)
    if not sc_name:
        raise KWinWindowError(
            f'Ação de workspace desconhecida: "{subaction}". Opções: show_desktop, restore_desktop, '
            'overview, present_windows, grid, tile_editor.'
        )
    _qdbus('org.kde.kglobalaccel', '/component/kwin', 'org.kde.kglobalaccel.Component.invokeShortcut', sc_name)
    return f'Ação "{sc_name}" executada no KWin.'


@reversible
def kwin_windows(
    action: str,
    *,
    screen: str | int | None = None,
    preset: str = '',
    ratios: list[float] | str | None = None,
    layout_tree: dict[str, Any] | str | None = None,
    padding: int | None = None,
    assignments: list[dict[str, Any]] | str | None = None,
    apps: list[str] | str | None = None,
    app: str | None = None,
    target_app: str | None = None,
    position: str = 'left',
    tile_index: int | None = None,
    subaction: str | None = None,
    desktop: str | int | None = None,
    name: str | None = None,
    rows: int | None = None,
    opacity: float | None = None,
    x: str | int | float | None = None,
    y: str | int | float | None = None,
    width: str | int | float | None = None,
    height: str | int | float | None = None,
    open_missing: bool = True,
    count: int | None = None,
) -> str:
    """Porta de entrada única para controle de janelas, Tiling Super+T e áreas de trabalho virtuais no KWin."""
    from minerva_voice import actions

    act = _slot_key(action or 'list_windows')

    parsed_ratios: list[float] | None = None
    if isinstance(ratios, list):
        parsed_ratios = [float(v) for v in ratios]
    elif isinstance(ratios, str) and ratios.strip():
        try:
            loaded = json.loads(ratios)
            if isinstance(loaded, list):
                parsed_ratios = [float(v) for v in loaded]
        except ValueError:
            parsed_ratios = [float(p.strip()) for p in re.split(r'[,/x:\s]+', ratios.strip()) if p.strip()]

    parsed_assign: list[dict[str, Any]] | None = None
    if isinstance(assignments, list):
        parsed_assign = assignments
    elif isinstance(assignments, str) and assignments.strip():
        try:
            loaded = json.loads(assignments)
            if isinstance(loaded, list):
                parsed_assign = loaded
        except ValueError as exc:
            raise KWinWindowError('assignments precisa ser uma lista JSON.') from exc

    parsed_apps: list[str] | None = None
    if isinstance(apps, list):
        parsed_apps = [str(a) for a in apps if str(a).strip()]
    elif isinstance(apps, str) and apps.strip():
        try:
            loaded = json.loads(apps)
            if isinstance(loaded, list):
                parsed_apps = [str(a) for a in loaded if str(a).strip()]
            else:
                parsed_apps = actions._normalize_name_list(apps)
        except ValueError:
            parsed_apps = actions._normalize_name_list(apps)

    if act in ('tile_layout', 'tiling', 'layout', 'super_t'):
        return _apply_tiling_layout(
            screen=screen, preset=preset, ratios=parsed_ratios, layout_tree=layout_tree,
            padding=padding, assignments=parsed_assign, apps=parsed_apps,
            open_missing=open_missing, count=count,
        )
    if act in ('get_tiling', 'ver_tiling', 'tiling_status'):
        return _get_tiling(screen=screen)
    if act in ('arrange', 'organizar', 'auto_tile'):
        return _arrange_windows(
            screen=screen, apps=parsed_apps, preset=preset or None, count=count,
            ratios=parsed_ratios, padding=padding, open_missing=open_missing,
        )
    if act in ('list_windows', 'list', 'listar'):
        return _list_windows_detailed()
    if act in ('snap', 'encaixar'):
        return _snap_window(app=app, position=position, screen=screen, tile_index=tile_index)
    if act in ('swap', 'trocar'):
        return _swap_windows(app=app, target_app=target_app or '')
    if act in ('window_action', 'window', 'janela'):
        return _window_action(
            app=app, subaction=subaction or 'focus', screen=screen, desktop=desktop,
            opacity=opacity, x=x, y=y, width=width, height=height,
        )
    if act in ('desktops', 'virtual_desktops', 'areas'):
        return _manage_desktops(subaction=subaction or 'list', desktop=desktop, name=name, rows=rows)
    if act in ('workspace_action', 'workspace'):
        return _workspace_action(subaction or 'overview')
    raise KWinWindowError(
        f'Ação desconhecida em kwin_windows: "{action}". Use tile_layout, get_tiling, arrange, '
        'list_windows, snap, swap, window_action, desktops ou workspace_action.'
    )


__all__ = ['KWinWindowError', 'kwin_windows', 'build_tile_tree', 'resolve_screen_target']
