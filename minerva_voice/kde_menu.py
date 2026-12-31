"""Acesso direto ao Menu do KDE Plasma (tecla Meta / Kickoff / KRunner / subações).

Lê a árvore real do menu do usuário (`~/.config/menus/applications-kmenuedit.menu`),
os arquivos `.directory` em PT-BR (incluindo as 10 categorias personalizadas), os
favoritos do Kickoff e as seções `[Desktop Action ...]` dos `.desktop`.
"""

from __future__ import annotations

import configparser
import os
import re
import shlex
import shutil
import subprocess
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

USER_MENU_XML = Path.home() / '.config/menus/applications-kmenuedit.menu'
PLASMA_APPLETS_RC = Path.home() / '.config/plasma-org.kde.plasma.desktop-appletsrc'
DIRECTORY_DIRS = (
    Path.home() / '.local/share/desktop-directories',
    Path('/usr/local/share/desktop-directories'),
    Path('/usr/share/desktop-directories'),
)
DESKTOP_DIRS = (
    Path.home() / '.local/share/applications',
    Path('/var/lib/flatpak/exports/share/applications'),
    Path('/usr/local/share/applications'),
    Path('/usr/share/applications'),
)

# Mapa padrão XDG para categorias do KDE quando o menu XML não declara Explicit Include
_DEFAULT_CATEGORY_MAP: dict[str, tuple[str, ...]] = {
    'AudioVideo': ('audiovideo', 'audio', 'video', 'multimedia'),
    'Development': ('development', 'ide', 'programming', 'webdevelopment'),
    'Education': ('education', 'science', 'math'),
    'Office': ('office', 'wordprocessor', 'spreadsheet', 'presentation'),
    'Graphics': ('graphics', '2dgraphics', '3dgraphics', 'photography', 'rastergraphics', 'vectorgraphics'),
    'ArtificialIntelligence': ('ai', 'artificialintelligence', 'machinelearning'),
    'Network': ('network', 'webbrowser', 'email', 'instantmessaging', 'chat', 'internet'),
    'Game': ('game', 'games', 'emulator'),
    'System': ('system', 'settings', 'systemsettings', 'desktopsettings', 'hardwaresettings'),
    'Utility': ('utility', 'accessories', 'texteditor', 'archiving'),
}

_DEFAULT_CATEGORY_LABELS: dict[str, str] = {
    'AudioVideo': 'Áudio & Vídeo',
    'Development': 'Desenvolvimento',
    'Education': 'Educação',
    'Office': 'Escritório',
    'Graphics': 'Gráficos',
    'ArtificialIntelligence': 'Inteligência Artificial',
    'Network': 'Internet & Rede',
    'Game': 'Jogos',
    'System': 'Sistema & Ajustes',
    'Utility': 'Utilitários',
}

_DEFAULT_DIR_FILES: dict[str, str] = {
    'AudioVideo': 'kf5-multimedia.directory',
    'Development': 'kf5-development.directory',
    'Education': 'kf5-education.directory',
    'Office': 'kf5-office.directory',
    'Graphics': 'kf5-graphics.directory',
    'ArtificialIntelligence': 'ai.directory',
    'Network': 'kf5-internet.directory',
    'Game': 'kf5-games.directory',
    'System': 'kf5-system.directory',
    'Utility': 'kf5-utilities.directory',
}

_EXEC_CODES = re.compile(r'\s*%[fFuUdDnNickvm]\b')


class KDEMenuError(Exception):
    pass


@dataclass
class DesktopActionEntry:
    action_id: str
    name: str
    exec_cmd: str


@dataclass
class MenuAppEntry:
    desktop_id: str
    path: Path
    name: str
    comment: str = ''
    exec_cmd: str = ''
    categories: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    no_display: bool = False
    actions: list[DesktopActionEntry] = field(default_factory=list)


@dataclass
class MenuCategory:
    key: str
    label: str
    apps: list[MenuAppEntry] = field(default_factory=list)


def _norm(text: str) -> str:
    text = unicodedata.normalize('NFKD', text.lower())
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return ' '.join(re.findall(r'[a-z0-9]+', text))


def _localized(section: configparser.SectionProxy | dict[str, str], key: str) -> str:
    for candidate in (f'{key}[pt_BR]', f'{key}[pt]', key):
        val = section.get(candidate, '')
        if val:
            return str(val).strip()
    return ''


def _load_directory_labels() -> dict[str, str]:
    labels = dict(_DEFAULT_CATEGORY_LABELS)
    by_filename: dict[str, str] = {}
    for d in reversed(DIRECTORY_DIRS):
        if not d.is_dir():
            continue
        for p in sorted(d.glob('*.directory')):
            try:
                cp = configparser.ConfigParser(interpolation=None, strict=False)
                cp.optionxform = str
                cp.read(p, encoding='utf-8')
                if 'Desktop Entry' not in cp:
                    continue
                name = _localized(cp['Desktop Entry'], 'Name')
                if name:
                    by_filename[p.name] = name
            except (OSError, configparser.Error):
                continue
    for key, fname in _DEFAULT_DIR_FILES.items():
        if fname in by_filename:
            labels[key] = by_filename[fname]
    return labels


def _parse_desktop_file(path: Path) -> MenuAppEntry | None:
    try:
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        cp.optionxform = str
        cp.read(path, encoding='utf-8')
    except (OSError, configparser.Error):
        return None
    if 'Desktop Entry' not in cp:
        return None
    sec = cp['Desktop Entry']
    if sec.get('Type', 'Application').strip() != 'Application':
        return None
    if sec.get('Hidden', '').strip().lower() == 'true':
        return None
    name = _localized(sec, 'Name')
    if not name:
        return None
    no_display = sec.get('NoDisplay', '').strip().lower() == 'true'
    comment = _localized(sec, 'Comment')
    exec_cmd = sec.get('Exec', '').strip()
    cats = [c.strip() for c in sec.get('Categories', '').split(';') if c.strip()]
    kws = [k.strip() for k in _localized(sec, 'Keywords').split(';') if k.strip()]

    sub_actions: list[DesktopActionEntry] = []
    for raw_act in sec.get('Actions', '').split(';'):
        aid = raw_act.strip()
        if not aid:
            continue
        sname = f'Desktop Action {aid}'
        if sname not in cp:
            continue
        asec = cp[sname]
        aname = _localized(asec, 'Name') or aid
        aexec = asec.get('Exec', '').strip()
        if aexec:
            sub_actions.append(DesktopActionEntry(action_id=aid, name=aname, exec_cmd=aexec))
    if not sub_actions:
        for sname in cp.sections():
            if sname.startswith('Desktop Action '):
                aid = sname.removeprefix('Desktop Action ').strip()
                asec = cp[sname]
                aname = _localized(asec, 'Name') or aid
                aexec = asec.get('Exec', '').strip()
                if aid and aexec:
                    sub_actions.append(DesktopActionEntry(action_id=aid, name=aname, exec_cmd=aexec))

    return MenuAppEntry(
        desktop_id=path.name,
        path=path,
        name=name,
        comment=comment,
        exec_cmd=exec_cmd,
        categories=cats,
        keywords=kws,
        no_display=no_display,
        actions=sub_actions,
    )


def _scan_desktop_entries() -> dict[str, MenuAppEntry]:
    entries: dict[str, MenuAppEntry] = {}
    # Diretórios de menor prioridade primeiro; ~/.local/share/applications sobrescreve
    for d in reversed(DESKTOP_DIRS):
        if not d.is_dir():
            continue
        for p in sorted(d.glob('*.desktop')):
            entry = _parse_desktop_file(p)
            if entry is not None:
                entries[p.name] = entry
    return entries


_XML_MENU_ALIASES: dict[str, str] = {
    'Escritorio': 'Office',
    'AudioVideo': 'AudioVideo',
    'Educacao': 'Education',
    'Graficos': 'Graphics',
    'Internet': 'Network',
    'Jogos': 'Game',
    'Sistema': 'System',
    'Utilitarios': 'Utility',
    'Desenvolvimento': 'Development',
    'InteligenciaArtificial': 'ArtificialIntelligence',
}


def _parse_menu_xml() -> dict[str, dict[str, list[str]]]:
    """Extrai Include, Exclude e Layout por nome de <Menu> em applications-kmenuedit.menu."""
    rules: dict[str, dict[str, list[str]]] = {}
    if not USER_MENU_XML.is_file():
        return rules
    try:
        tree = ET.parse(USER_MENU_XML)
    except (OSError, ET.ParseError):
        return rules
    root = tree.getroot()
    for menu_el in root.findall('Menu'):
        name_el = menu_el.find('Name')
        if name_el is None or not (name_el.text or '').strip():
            continue
        raw_name = name_el.text.strip()
        mname = _XML_MENU_ALIASES.get(raw_name, raw_name)
        inc = [el.text.strip() for el in menu_el.findall('./Include/Filename') if el.text and el.text.strip()]
        exc = [el.text.strip() for el in menu_el.findall('./Exclude/Filename') if el.text and el.text.strip()]
        lay = [el.text.strip() for el in menu_el.findall('./Layout/Filename') if el.text and el.text.strip()]
        if mname in rules:
            rules[mname]['include'].extend(inc)
            rules[mname]['exclude'].extend(exc)
            rules[mname]['layout'].extend(lay)
        else:
            rules[mname] = {'include': inc, 'exclude': exc, 'layout': lay}
    return rules


def _load_menu_tree() -> tuple[list[MenuCategory], dict[str, MenuAppEntry]]:
    labels = _load_directory_labels()
    entries = _scan_desktop_entries()
    xml_rules = _parse_menu_xml()

    cat_keys = list(_DEFAULT_CATEGORY_LABELS.keys())
    for k in xml_rules:
        if k not in cat_keys and not k.startswith('.'):
            cat_keys.append(k)

    # Mapeia explicit includes/excludes do kmenuedit
    explicit_inc: dict[str, str] = {}
    excluded_by_cat: dict[str, set[str]] = {}
    for k, r in xml_rules.items():
        excluded_by_cat[k] = set(r['exclude'])
        for fn in r['include']:
            explicit_inc[fn] = k
        for fn in r['layout']:
            if fn not in explicit_inc and fn not in excluded_by_cat[k]:
                explicit_inc[fn] = k

    buckets: dict[str, list[MenuAppEntry]] = {k: [] for k in cat_keys}
    placed: set[str] = set()

    # 1) Primeiro aplica regras explícitas do menu XML
    for fn, cat_key in explicit_inc.items():
        entry = entries.get(fn)
        if entry is None or entry.no_display:
            continue
        if fn in excluded_by_cat.get(cat_key, set()):
            continue
        if cat_key in buckets and entry.desktop_id not in {e.desktop_id for e in buckets[cat_key]}:
            buckets[cat_key].append(entry)
            placed.add(fn)

    # 2) Demais aplicativos visíveis entram pela categoria XDG padrão
    for fn, entry in entries.items():
        if fn in placed or entry.no_display:
            continue
        cat_norms = {_norm(c).replace(' ', '') for c in entry.categories}
        target_key = ''
        for k, xdg_names in _DEFAULT_CATEGORY_MAP.items():
            if any(xn in cat_norms for xn in xdg_names):
                if fn not in excluded_by_cat.get(k, set()):
                    target_key = k
                    break
        if not target_key:
            target_key = 'Utility'
        if target_key in buckets and fn not in excluded_by_cat.get(target_key, set()):
            buckets[target_key].append(entry)
            placed.add(fn)

    cats: list[MenuCategory] = []
    for k in cat_keys:
        apps = sorted(buckets.get(k, []), key=lambda a: _norm(a.name))
        if apps:
            cats.append(MenuCategory(key=k, label=labels.get(k, k), apps=apps))
    cats.sort(key=lambda c: _norm(c.label))
    return cats, entries


def _read_favorites() -> list[str]:
    if not PLASMA_APPLETS_RC.is_file():
        return []
    try:
        raw = PLASMA_APPLETS_RC.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return []
    favs: list[str] = []
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith('favorites='):
            val = s.split('=', 1)[1].strip()
            for item in val.split(','):
                clean = item.strip().removeprefix('applications:')
                if clean and clean not in favs:
                    favs.append(clean)
    return favs


def _find_entry(query: str, entries: dict[str, MenuAppEntry]) -> MenuAppEntry | None:
    q = query.strip()
    if not q:
        return None
    if q in entries:
        return entries[q]
    if f'{q}.desktop' in entries:
        return entries[f'{q}.desktop']
    qn = _norm(q)
    # 1) Match exato de nome ou ID
    for e in entries.values():
        if _norm(e.name) == qn or _norm(e.desktop_id.removesuffix('.desktop')) == qn:
            return e
    # 2) Substring em nome/id
    cands = [
        e for e in entries.values()
        if qn in _norm(e.name) or qn in _norm(e.desktop_id)
    ]
    if cands:
        cands.sort(key=lambda e: (e.no_display, len(e.name)))
        return cands[0]
    # 3) Palavras-chave / comentário
    for e in entries.values():
        hay = ' '.join([e.comment, *e.keywords])
        if qn in _norm(hay):
            return e
    return None


def _run_qdbus(*args: str, timeout: float = 3.5) -> None:
    if not shutil.which('qdbus6'):
        raise KDEMenuError('qdbus6 não está instalado.')
    res = subprocess.run(['qdbus6', *args], capture_output=True, text=True, timeout=timeout, check=False)
    if res.returncode != 0:
        raise KDEMenuError((res.stderr or res.stdout).strip() or f'Falha D-Bus em {" ".join(args)}.')


def _clean_exec(cmd_str: str) -> list[str]:
    stripped = _EXEC_CODES.sub('', cmd_str).strip()
    if not stripped:
        raise KDEMenuError('Comando de execução vazio.')
    try:
        return shlex.split(stripped)
    except ValueError as exc:
        raise KDEMenuError(f'Comando inválido: {cmd_str!r}') from exc


def kde_menu(
    action: str = 'categories',
    *,
    category: str = '',
    app: str = '',
    query: str = '',
    desktop_action: str = '',
) -> str:
    """Acessa o Menu do KDE Plasma (Meta/Kickoff), categorias, favoritos, subações e KRunner."""
    act = _norm(action or 'categories').replace(' ', '_')

    if act in ('open_menu', 'toggle_menu', 'abrir_menu', 'menu'):
        _run_qdbus('org.kde.plasmashell', '/PlasmaShell', 'org.kde.PlasmaShell.activateLauncherMenu')
        return 'Menu de aplicativos do KDE Plasma alternado.'

    if act in ('widget_explorer', 'widgets', 'explorar_widgets'):
        _run_qdbus('org.kde.plasmashell', '/PlasmaShell', 'org.kde.PlasmaShell.toggleWidgetExplorer')
        return 'Explorador de widgets do Plasma alternado.'

    if act in ('activity_manager', 'atividades'):
        _run_qdbus('org.kde.plasmashell', '/PlasmaShell', 'org.kde.PlasmaShell.toggleActivityManager')
        return 'Gerenciador de atividades do Plasma alternado.'

    if act in ('krunner', 'pesquisar_krunner'):
        term = (query or app or '').strip()
        if term:
            _run_qdbus('org.kde.krunner', '/App', 'org.kde.krunner.App.query', term)
            return f'KRunner aberto pesquisando "{term}".'
        _run_qdbus('org.kde.krunner', '/App', 'org.kde.krunner.App.display')
        return 'KRunner aberto.'

    cats, entries = _load_menu_tree()

    if act in ('categories', 'status', 'listar_categorias', 'categorias'):
        total = sum(len(c.apps) for c in cats)
        lines = [f'Menu do KDE Plasma ({len(cats)} categorias, {total} entradas):']
        for c in cats:
            lines.append(f'- {c.label} [{c.key}]: {len(c.apps)} apps')
        return '\n'.join(lines)

    if act in ('list_category', 'categoria', 'listar_categoria'):
        want = _norm(category or query or app)
        if not want:
            raise KDEMenuError('Informe o nome da categoria do menu (ex.: "Inteligência Artificial", "Desenvolvimento").')
        hit = next(
            (c for c in cats if _norm(c.label) == want or _norm(c.key) == want or want in _norm(c.label) or want in _norm(c.key)),
            None,
        )
        if hit is None:
            avail = ', '.join(c.label for c in cats)
            raise KDEMenuError(f'Categoria "{category or query or app}" não encontrada. Disponíveis: {avail}.')
        rows = []
        for e in hit.apps:
            extra = f' ({len(e.actions)} subações)' if e.actions else ''
            desc = f' — {e.comment[:48]}' if e.comment else ''
            rows.append(f'- {e.name}{extra}{desc}')
        return f'Categoria {hit.label} ({len(hit.apps)} apps):\n' + '\n'.join(rows)

    if act in ('favorites', 'favoritos'):
        fav_ids = _read_favorites()
        if not fav_ids:
            return 'Nenhum favorito fixado no menu Meta.'
        lines = []
        for fid in fav_ids:
            e = entries.get(fid)
            lines.append(f'- {e.name} ({fid})' if e else f'- {fid}')
        return f'Favoritos do menu Meta ({len(lines)}):\n' + '\n'.join(lines)

    if act in ('search', 'buscar', 'procurar'):
        q = _norm(query or app or category)
        if not q:
            raise KDEMenuError('Informe o termo para buscar no menu do KDE Plasma.')
        matches: list[tuple[str, MenuAppEntry]] = []
        for c in cats:
            for e in c.apps:
                hay = ' '.join([e.name, e.comment, e.desktop_id, *e.keywords, *(a.name for a in e.actions)])
                if q in _norm(hay):
                    matches.append((c.label, e))
        if not matches:
            return f'Nenhum aplicativo encontrado no menu para "{query or app or category}".'
        lines = []
        for clabel, e in matches[:30]:
            acts_txt = f' [ações: {", ".join(a.name for a in e.actions[:4])}]' if e.actions else ''
            lines.append(f'- {e.name} ({clabel}){acts_txt}')
        return f'Resultados no menu ({len(matches)}):\n' + '\n'.join(lines)

    if act in ('actions', 'subacoes', 'acoes'):
        target = app or query
        entry = _find_entry(target, entries)
        if entry is None:
            raise KDEMenuError(f'Aplicativo "{target}" não encontrado no menu.')
        if not entry.actions:
            return f'{entry.name} não possui subações [Desktop Action] no menu.'
        rows = [f'- {a.name} (id={a.action_id})' for a in entry.actions]
        return f'Subações de {entry.name}:\n' + '\n'.join(rows)

    if act in ('launch', 'abrir', 'executar'):
        target = app or query
        if not target:
            raise KDEMenuError('Informe qual aplicativo do menu abrir.')
        entry = _find_entry(target, entries)
        if desktop_action:
            if entry is None:
                raise KDEMenuError(f'Aplicativo "{target}" não encontrado no menu.')
            da_norm = _norm(desktop_action)
            sub = next(
                (a for a in entry.actions if _norm(a.action_id) == da_norm or _norm(a.name) == da_norm or da_norm in _norm(a.name) or da_norm in _norm(a.action_id)),
                None,
            )
            if sub is None:
                avail = ', '.join(a.name for a in entry.actions) or 'nenhuma'
                raise KDEMenuError(f'Subação "{desktop_action}" não encontrada em {entry.name}. Disponíveis: {avail}.')
            argv = _clean_exec(sub.exec_cmd)
            from minerva_voice import actions

            actions._spawn(argv)
            return f'Executando "{sub.name}" de {entry.name}.'
        if entry is not None and shutil.which('gtk-launch'):
            from minerva_voice import actions

            actions._spawn(['gtk-launch', entry.desktop_id])
            return f'Abrindo {entry.name} pelo menu.'
        if entry is not None and entry.exec_cmd:
            from minerva_voice import actions

            actions._spawn(_clean_exec(entry.exec_cmd))
            return f'Abrindo {entry.name} pelo menu.'
        from minerva_voice import actions

        return actions.open_app(target)

    raise KDEMenuError(
        f'Ação desconhecida em kde_menu: "{action}". Use categories, list_category, search, '
        'favorites, actions, launch, open_menu, toggle_menu, krunner, widget_explorer ou activity_manager.'
    )


__all__ = ['KDEMenuError', 'kde_menu']
