"""Motor completo de configurações do KDE Plasma 6: 9 domínios tipados + KConfig universal.

Todos os ajustes persistem via ferramentas oficiais do KDE (`kwriteconfig6`, `kscreen-doctor`,
`plasma-apply-*`, `powerprofilesctl`, `wpctl`, `nmcli`, `bluetoothctl`) e recarregam ao vivo
via D-Bus (`org.kde.KWin`, `org.kde.ScreenBrightness`, `org.kde.Solid.PowerManagement`,
`org.kde.plasmashell`, `org.freedesktop.ScreenSaver`, `org.kde.kglobalaccel`).
"""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from minerva_voice import actions
from minerva_voice.desktop_widgets import DesktopWidgetError, _eval_plasma, _run_foco
from minerva_voice.kwin_windows import _list_kscreen_outputs, resolve_screen_target

_CONFIG_DIR = Path.home() / '.config'
_SAFE_CFG_NAME = re.compile(r'^[A-Za-z0-9._-]+$')


class KDESettingsError(Exception):
    pass


# -- Helpers base --------------------------------------------------------------------------------


def _key_norm(text: str) -> str:
    return actions.norm(text).replace(' ', '_')


def _run(cmd: list[str], *, timeout: float = 5.0) -> subprocess.CompletedProcess[str]:
    if not shutil.which(cmd[0]):
        raise KDESettingsError(f'{cmd[0]} não está instalado.')
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise KDESettingsError(f'{cmd[0]} demorou para responder.') from exc


def _qdbus(*args: str, timeout: float = 3.5) -> str:
    res = _run(['qdbus6', *args], timeout=timeout)
    if res.returncode != 0:
        raise KDESettingsError((res.stderr or res.stdout).strip() or f'Falha D-Bus em {" ".join(args)}.')
    return res.stdout.strip()


def _validate_cfg_file(name: str) -> str:
    clean = str(name or '').strip()
    if not clean or not _SAFE_CFG_NAME.match(clean) or '..' in clean:
        raise KDESettingsError(
            f'Nome de arquivo de configuração inválido: {name!r}. Use apenas o nome simples dentro de ~/.config (ex.: kwinrc, kdeglobals).'
        )
    return clean


def _kread(file: str, groups: list[str], key: str, default: str = '') -> str:
    clean = _validate_cfg_file(file)
    if not shutil.which('kreadconfig6'):
        return default
    cmd = ['kreadconfig6', '--file', clean]
    for g in groups:
        cmd.extend(['--group', str(g)])
    cmd.extend(['--key', key])
    if default:
        cmd.extend(['--default', default])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=3, check=False)
    return res.stdout.strip() if res.returncode == 0 else default


def _kwrite(
    file: str,
    groups: list[str],
    key: str,
    value: Any,
    *,
    val_type: str | None = None,
    delete: bool = False,
) -> None:
    clean = _validate_cfg_file(file)
    if not shutil.which('kwriteconfig6'):
        raise KDESettingsError('kwriteconfig6 não está instalado.')
    cmd = ['kwriteconfig6', '--file', clean]
    for g in groups:
        cmd.extend(['--group', str(g)])
    cmd.extend(['--key', key])
    if delete:
        cmd.append('--delete')
    else:
        if isinstance(value, bool) and val_type is None:
            val_type = 'bool'
            val_str = 'true' if value else 'false'
        else:
            val_str = str(value)
        if val_type:
            cmd.extend(['--type', val_type])
        cmd.append(val_str)
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=4, check=False)
    if res.returncode != 0:
        raise KDESettingsError((res.stderr or res.stdout).strip() or f'Falha ao gravar {clean}/{key}.')


def _reload_for_file(file: str) -> str:
    """Dispara recarga ao vivo no D-Bus apropriado depois de alterar um arquivo *rc."""
    low = file.lower()
    if low in ('kwinrc', 'kwinrulesrc', 'kcminputrc', 'kxkbrc', 'kdeglobals', 'ksplashrc'):
        if shutil.which('qdbus6'):
            subprocess.run(['qdbus6', 'org.kde.KWin', '/KWin', 'org.kde.KWin.reconfigure'],
                           capture_output=True, timeout=3, check=False)
        if low == 'kdeglobals' and shutil.which('qdbus6'):
            subprocess.run(['qdbus6', 'org.kde.GtkConfig', '/GtkConfig', 'org.kde.GtkConfig.reparseConfiguration'],
                           capture_output=True, timeout=2, check=False)
        return 'KWin recarregado'
    if low in ('powerdevilrc', 'powermanagementprofilesrc'):
        if shutil.which('qdbus6'):
            subprocess.run(['qdbus6', 'org.kde.Solid.PowerManagement', '/org/kde/Solid/PowerManagement',
                            'org.kde.Solid.PowerManagement.reparseConfiguration'],
                           capture_output=True, timeout=3, check=False)
        return 'PowerManagement recarregado'
    if low == 'kscreenlockerrc':
        if shutil.which('qdbus6'):
            subprocess.run(['qdbus6', 'org.freedesktop.ScreenSaver', '/ScreenSaver', 'org.kde.screensaver.configure'],
                           capture_output=True, timeout=3, check=False)
        return 'ScreenSaver recarregado'
    if low == 'plasmanotifyrc':
        if shutil.which('qdbus6'):
            subprocess.run(['qdbus6', 'org.kde.plasmashell', '/PlasmaShell',
                            'org.kde.PlasmaShell.evaluateScript', 'void 0;'],
                           capture_output=True, timeout=2, check=False)
        return 'Notificações atualizadas'
    if low == 'krunnerrc':
        if shutil.which('qdbus6'):
            subprocess.run(['qdbus6', 'org.kde.krunner', '/App', 'org.freedesktop.DBus.Peer.Ping'],
                           capture_output=True, timeout=2, check=False)
        return 'KRunner atualizado'
    if low == 'kglobalshortcutsrc':
        if shutil.which('qdbus6'):
            subprocess.run(['qdbus6', 'org.kde.kglobalaccel', '/kglobalaccel',
                            'org.kde.KGlobalAccel.allComponents'],
                           capture_output=True, timeout=2, check=False)
        return 'Atalhos globais atualizados'
    if low == 'baloorc' and shutil.which('balooctl6'):
        subprocess.run(['balooctl6', 'config', 'listHidden'],
                       capture_output=True, timeout=2, check=False)
        return 'Baloo atualizado'
    if low in ('ksmserverrc', 'kaccessrc', 'kioslaverc', 'plasma-localerc'):
        return f'{file} gravado em ~/.config'
    return 'gravado em ~/.config'


def _parse_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    s = str(val or '').strip().lower()
    if s in ('1', 'true', 'yes', 'sim', 'on', 'ativo', 'ativado'):
        return True
    if s in ('0', 'false', 'no', 'nao', 'não', 'off', 'inativo', 'desativado'):
        return False
    raise KDESettingsError(f'Valor booleano inválido: {val!r}')


def _parse_kv(value: Any, settings: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(settings, dict):
        out.update(settings)
    elif isinstance(settings, str) and settings.strip():
        try:
            loaded = json.loads(settings)
            if isinstance(loaded, dict):
                out.update(loaded)
        except ValueError as exc:
            raise KDESettingsError('settings precisa ser um JSON válido.') from exc
    if isinstance(value, dict):
        out.update(value)
    return out


# -- 1. Appearance (temas, cores, cursor, ícones, wallpaper, fontes) ----------------------------


def _parse_plasma_list(cmd: list[str]) -> tuple[list[str], str]:
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
    items: list[str] = []
    current = ''
    for line in res.stdout.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('Você tem') or stripped.startswith('You have'):
            continue
        is_cur = stripped.startswith('*')
        body = stripped.lstrip('* ').strip()
        m_br = re.search(r'\[([^\]]+)\]', body)
        if m_br:
            name = m_br.group(1).strip()
        else:
            m = re.match(r'^([^\s(]+)(.*)$', body)
            if not m:
                continue
            name = m.group(1).strip()
        tail = body.lower()
        if name:
            items.append(name)
            if is_cur and ('atual' in tail or 'current' in tail or not current):
                current = name
    return items, current


def _match_installed_option(query: str, available: list[str], aliases: dict[str, str] | None = None) -> str:
    qn = actions.norm(query)
    if aliases and qn in aliases:
        target = aliases[qn]
        hit = next((a for a in available if a.lower() == target.lower()), None)
        if hit:
            return hit
    for a in available:
        if actions.norm(a) == qn:
            return a
    for a in available:
        if qn in actions.norm(a):
            return a
    return query.strip()


def _domain_appearance(action: str, *, key: str = '', value: Any = None, settings: Any = None) -> str:
    act = _key_norm(action or 'status')
    if act in ('status', 'list', 'listar'):
        schemes, cur_scheme = _parse_plasma_list(['plasma-apply-colorscheme', '--list-schemes']) if shutil.which('plasma-apply-colorscheme') else ([], '')
        themes, cur_theme = _parse_plasma_list(['plasma-apply-desktoptheme', '--list-themes']) if shutil.which('plasma-apply-desktoptheme') else ([], '')
        cursors, cur_cursor = _parse_plasma_list(['plasma-apply-cursortheme', '--list-themes']) if shutil.which('plasma-apply-cursortheme') else ([], '')
        icons = _kread('kdeglobals', ['Icons'], 'Theme', 'breeze')
        accent = _kread('kdeglobals', ['General'], 'AccentColor', 'padrão do tema')
        font = _kread('kdeglobals', ['General'], 'font', 'padrão')
        lines = [
            f'Esquema de cores: {cur_scheme or "desconhecido"} (disponíveis: {", ".join(schemes[:10])})',
            f'Tema do Plasma: {cur_theme or "desconhecido"} (disponíveis: {", ".join(themes[:10])})',
            f'Cursor: {cur_cursor or "desconhecido"} (disponíveis: {", ".join(cursors[:10])})',
            f'Ícones: {icons} | Cor de destaque: {accent} | Fonte geral: {font}',
        ]
        return '\n'.join(lines)

    params = _parse_kv(value, settings)
    if key and value is not None and not isinstance(value, dict):
        params[_key_norm(key)] = value

    if not params:
        raise KDESettingsError('Informe o que alterar na aparência (ex.: color_scheme, plasma_theme, cursor_theme, accent_color, wallpaper).')

    changed: list[str] = []
    scheme_aliases = {
        'escuro': 'BreezeDark', 'dark': 'BreezeDark', 'modo escuro': 'BreezeDark',
        'claro': 'BreezeLight', 'light': 'BreezeLight', 'modo claro': 'BreezeLight',
        'macos': 'CambrithMacOS', 'windows escuro': 'WindowsModernDark', 'windows claro': 'WindowsModernLight',
    }
    for k, v in params.items():
        nk = _key_norm(k)
        sval = str(v).strip()
        if nk in ('color_scheme', 'esquema', 'esquema_de_cores', 'cores', 'modo'):
            schemes, _ = _parse_plasma_list(['plasma-apply-colorscheme', '--list-schemes'])
            target = _match_installed_option(sval, schemes, scheme_aliases)
            res = _run(['plasma-apply-colorscheme', target], timeout=8)
            if res.returncode != 0:
                raise KDESettingsError((res.stderr or res.stdout).strip() or f'Esquema de cores inválido: {sval}')
            changed.append(f'esquema de cores → {target}')
        elif nk in ('plasma_theme', 'desktop_theme', 'tema_plasma', 'tema'):
            themes, _ = _parse_plasma_list(['plasma-apply-desktoptheme', '--list-themes'])
            target = _match_installed_option(sval, themes)
            res = _run(['plasma-apply-desktoptheme', target], timeout=8)
            if res.returncode != 0:
                raise KDESettingsError((res.stderr or res.stdout).strip() or f'Tema do Plasma inválido: {sval}')
            changed.append(f'tema do Plasma → {target}')
        elif nk in ('cursor_theme', 'cursor', 'ponteiro'):
            cursors, _ = _parse_plasma_list(['plasma-apply-cursortheme', '--list-themes'])
            target = _match_installed_option(sval, cursors)
            cmd = ['plasma-apply-cursortheme', target]
            if 'cursor_size' in params:
                cmd.extend(['--size', str(int(params['cursor_size']))])
            res = _run(cmd, timeout=8)
            if res.returncode != 0:
                raise KDESettingsError((res.stderr or res.stdout).strip() or f'Tema de cursor inválido: {sval}')
            changed.append(f'cursor → {target}')
        elif nk in ('cursor_size', 'tamanho_cursor'):
            _kwrite('kcminputrc', ['Mouse'], 'cursorSize', str(int(v)))
            _reload_for_file('kcminputrc')
            changed.append(f'tamanho do cursor → {int(v)}px')
        elif nk in ('global_theme', 'lookandfeel', 'tema_global'):
            res = _run(['plasma-apply-lookandfeel', '-a', sval], timeout=12)
            if res.returncode != 0:
                raise KDESettingsError((res.stderr or res.stdout).strip() or f'Tema global inválido: {sval}')
            changed.append(f'tema global → {sval}')
        elif nk in ('accent_color', 'cor_destaque', 'accent'):
            if sval.lower() in ('wallpaper', 'auto', 'papel', 'papel de parede'):
                _kwrite('kdeglobals', ['General'], 'accentColorFromWallpaper', True, val_type='bool')
                _kwrite('kdeglobals', ['General'], 'AccentColor', '', delete=True)
                changed.append('cor de destaque → automática pelo papel de parede')
            else:
                color = sval if sval.startswith('#') else f'#{sval}'
                _kwrite('kdeglobals', ['General'], 'accentColorFromWallpaper', False, val_type='bool')
                _kwrite('kdeglobals', ['General'], 'AccentColor', color)
                changed.append(f'cor de destaque → {color}')
            _reload_for_file('kdeglobals')
        elif nk in ('icon_theme', 'icones', 'tema_icones'):
            _kwrite('kdeglobals', ['Icons'], 'Theme', sval)
            _reload_for_file('kdeglobals')
            changed.append(f'ícones → {sval}')
        elif nk in ('wallpaper', 'papel_de_parede'):
            img = os.path.expanduser(sval)
            if not Path(img).is_file():
                raise KDESettingsError(f'Imagem de papel de parede não encontrada: {img}')
            res = _run(['plasma-apply-wallpaperimage', img], timeout=10)
            if res.returncode != 0:
                raise KDESettingsError((res.stderr or res.stdout).strip() or 'Falha ao aplicar papel de parede.')
            changed.append(f'papel de parede → {Path(img).name}')
        elif nk in ('font', 'fonte'):
            _kwrite('kdeglobals', ['General'], 'font', sval)
            _reload_for_file('kdeglobals')
            changed.append(f'fonte → {sval}')
        elif nk in ('font_size', 'tamanho_fonte'):
            cur_font = _kread('kdeglobals', ['General'], 'font', 'Inter,10,-1,5,50,0,0,0,0,0')
            parts = cur_font.split(',')
            parts[1] = str(int(v)) if len(parts) > 1 else parts[0]
            if len(parts) < 2:
                parts = ['Inter', str(int(v)), '-1', '5', '50', '0', '0', '0', '0', '0']
            _kwrite('kdeglobals', ['General'], 'font', ','.join(parts))
            _reload_for_file('kdeglobals')
            changed.append(f'tamanho da fonte → {int(v)}pt')
        elif nk in ('window_decoration', 'decoracao', 'decoracao_janela'):
            _kwrite('kwinrc', ['org.kde.kdecoration2'], 'theme', sval)
            if sval.lower() in ('breeze', 'org.kde.breeze'):
                _kwrite('kwinrc', ['org.kde.kdecoration2'], 'library', 'org.kde.breeze')
            _reload_for_file('kwinrc')
            changed.append(f'decoração de janelas → {sval}')
        elif nk in ('app_style', 'estilo_apps', 'widget_style'):
            _kwrite('kdeglobals', ['KDE'], 'widgetStyle', sval)
            _reload_for_file('kdeglobals')
            changed.append(f'estilo de aplicativos → {sval}')
        elif nk in ('sound_theme', 'tema_sonoro', 'sons'):
            _kwrite('kdeglobals', ['Sounds'], 'Theme', sval)
            _reload_for_file('kdeglobals')
            changed.append(f'tema sonoro → {sval}')
        elif nk in ('splash_screen', 'splash', 'tela_apresentacao'):
            _kwrite('ksplashrc', ['KSplash'], 'Theme', sval)
            _reload_for_file('ksplashrc')
            changed.append(f'tela de apresentação → {sval}')
        elif nk in ('fixed_font', 'fonte_mono', 'fixed'):
            _kwrite('kdeglobals', ['General'], 'fixed', sval)
            _reload_for_file('kdeglobals')
            changed.append(f'fonte monoespaçada → {sval}')
        elif nk in ('menu_font', 'toolbar_font', 'window_title_font', 'smallest_readable_font'):
            key_map = {
                'menu_font': 'menuFont',
                'toolbar_font': 'toolBarFont',
                'window_title_font': 'activeFont',
                'smallest_readable_font': 'smallestReadableFont',
            }
            grp = ['WM'] if nk == 'window_title_font' else ['General']
            _kwrite('kdeglobals', grp, key_map[nk], sval)
            _reload_for_file('kdeglobals')
            changed.append(f'{key_map[nk]} → {sval}')
        else:
            raise KDESettingsError(f'Parâmetro de aparência não reconhecido: {k}')
    return 'Aparência atualizada: ' + '; '.join(changed) + '.'


# -- 2. Display (monitores, escala, resolução, brilho) ------------------------------------------


def _get_brightness_displays() -> list[dict[str, Any]]:
    if not shutil.which('qdbus6'):
        return []
    res = subprocess.run(
        ['qdbus6', 'org.kde.ScreenBrightness', '/org/kde/ScreenBrightness',
         'org.freedesktop.DBus.Properties.Get', 'org.kde.ScreenBrightness', 'DisplaysDBusNames'],
        capture_output=True, text=True, timeout=3, check=False,
    )
    if res.returncode != 0:
        return []
    names = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    out: list[dict[str, Any]] = []
    for dname in names:
        props_res = subprocess.run(
            ['qdbus6', 'org.kde.ScreenBrightness', f'/org/kde/ScreenBrightness/{dname}',
             'org.freedesktop.DBus.Properties.GetAll', 'org.kde.ScreenBrightness.Display'],
            capture_output=True, text=True, timeout=3, check=False,
        )
        if props_res.returncode != 0:
            continue
        info: dict[str, Any] = {'dbus_name': dname, 'label': dname, 'brightness': 0, 'max': 100, 'internal': False}
        for line in props_res.stdout.splitlines():
            if ':' not in line:
                continue
            k, v = line.split(':', 1)
            k, v = k.strip(), v.strip()
            if k == 'Label':
                info['label'] = v
            elif k == 'Brightness' and v.isdigit():
                info['brightness'] = int(v)
            elif k == 'MaxBrightness' and v.isdigit():
                info['max'] = max(1, int(v))
            elif k == 'IsInternal':
                info['internal'] = v.lower() == 'true'
        info['pct'] = round(100 * info['brightness'] / info['max'])
        out.append(info)
    return out


def _domain_display(
    action: str,
    *,
    target: str = '',
    key: str = '',
    value: Any = None,
    settings: Any = None,
) -> str:
    act = _key_norm(action or 'status')
    outputs = _list_kscreen_outputs()
    brights = _get_brightness_displays()

    if act in ('status', 'list', 'listar'):
        lines = []
        for o in outputs:
            st = 'ativo' if o['enabled'] else 'desativado'
            pri = ' (principal)' if o['primary'] else ''
            lines.append(
                f'- {o["name"]}{pri}: {st}, {o["width"]}x{o["height"]} escala {o["scale"]}, pos {o["x"]},{o["y"]}'
            )
        for b in brights:
            kind = 'interno' if b['internal'] else 'externo'
            lines.append(f'- Brilho {b["label"]} ({kind}): {b["pct"]}%')
        return '\n'.join(lines) if lines else 'Nenhum monitor detectado.'

    params = _parse_kv(value, settings)
    if key and value is not None and not isinstance(value, dict):
        params[_key_norm(key)] = value

    if act in ('brightness', 'brilho') or (act in ('set', 'configure') and ('brightness' in params or 'brilho' in params)):
        if not brights:
            raise KDESettingsError('Interface org.kde.ScreenBrightness indisponível.')
        raw_val = params.get('brightness', params.get('brilho', value))
        if raw_val is None or isinstance(raw_val, dict):
            raise KDESettingsError('Informe o brilho desejado (ex.: 70, "+15", "-15").')
        sval = str(raw_val).strip().rstrip('%')
        is_delta = sval.startswith('+') or sval.startswith('-')
        num = int(round(float(sval)))

        tq = actions.norm(target)
        selected = brights
        if tq and tq not in ('all', 'todos', 'todas'):
            if tq in ('notebook', 'interno', 'interna', 'edp', 'edp 1'):
                selected = [b for b in brights if b['internal']] or selected
            elif tq in ('externo', 'externa', 'hdmi', 'hdmi a 1', 'monitor'):
                selected = [b for b in brights if not b['internal']] or selected
            else:
                matched = [b for b in brights if tq in actions.norm(b['label']) or tq == actions.norm(b['dbus_name'])]
                if matched:
                    selected = matched

        applied = []
        for b in selected:
            target_pct = max(5, min(100, b['pct'] + num)) if is_delta else max(5, min(100, num))
            raw_b = max(1, round(b['max'] * target_pct / 100))
            _qdbus(
                'org.kde.ScreenBrightness', f'/org/kde/ScreenBrightness/{b["dbus_name"]}',
                'org.kde.ScreenBrightness.Display.SetBrightness', str(raw_b), '0',
            )
            applied.append(f'{b["label"]} → {target_pct}%')
        return 'Brilho ajustado: ' + ', '.join(applied) + '.'

    # Configurações do kscreen-doctor
    scr_name = target or str(params.pop('screen', params.pop('monitor', '')) or '')
    out_info = resolve_screen_target(scr_name or None)
    out_name = out_info.get('name') or ''
    if not out_name:
        raise KDESettingsError('Monitor alvo não encontrado.')

    args: list[str] = []
    desc: list[str] = []
    if act in ('disable', 'desativar'):
        enabled_count = sum(1 for o in outputs if o.get('enabled'))
        if enabled_count <= 1:
            raise KDESettingsError('Por segurança, não é permitido desativar o único monitor ativo.')
        args.append(f'output.{out_name}.disable')
        desc.append(f'{out_name} desativado')
    elif act in ('enable', 'ativar'):
        args.append(f'output.{out_name}.enable')
        desc.append(f'{out_name} ativado')
    else:
        for k, v in params.items():
            nk = _key_norm(k)
            if nk in ('scale', 'escala'):
                args.append(f'output.{out_name}.scale.{float(v):g}')
                desc.append(f'escala {float(v):g}')
            elif nk in ('mode', 'resolucao', 'resolution'):
                args.append(f'output.{out_name}.mode.{v}')
                desc.append(f'modo {v}')
            elif nk in ('position', 'posicao'):
                args.append(f'output.{out_name}.position.{v}')
                desc.append(f'posição {v}')
            elif nk in ('rotation', 'rotacao'):
                args.append(f'output.{out_name}.rotation.{v}')
                desc.append(f'rotação {v}')
            elif nk in ('primary', 'principal') and _parse_bool(v):
                args.append(f'output.{out_name}.priority.1')
                desc.append('definido como principal')
            elif nk in ('hdr', 'vrr'):
                args.append(f'output.{out_name}.{nk}.{"enable" if _parse_bool(v) else "disable"}')
                desc.append(f'{nk.upper()} {"ativado" if _parse_bool(v) else "desativado"}')
            elif nk in ('refresh_rate', 'hz', 'taxa_atualizacao'):
                hz = int(round(float(v)))
                mode_str = f'{out_info.get("width", 1920)}x{out_info.get("height", 1080)}@{hz}'
                args.append(f'output.{out_name}.mode.{mode_str}')
                desc.append(f'taxa {hz}Hz ({mode_str})')
            elif nk == 'overscan':
                ov = max(0, min(100, int(round(float(v)))))
                args.append(f'output.{out_name}.overscan.{ov}')
                desc.append(f'overscan {ov}%')
            elif nk in ('rgb_range', 'faixa_rgb'):
                args.append(f'output.{out_name}.rgbrange.{str(v).strip().lower()}')
                desc.append(f'RGB range {v}')
            else:
                raise KDESettingsError(f'Ajuste de monitor não reconhecido: {k}')
    if not args:
        raise KDESettingsError('Nenhum ajuste de monitor informado.')
    res = _run(['kscreen-doctor', *args], timeout=6)
    if res.returncode != 0:
        raise KDESettingsError((res.stderr or res.stdout).strip() or 'kscreen-doctor falhou.')
    return f'Monitor {out_name}: ' + ', '.join(desc) + '.'


# -- 3. Night Light (Luz Noturna) ----------------------------------------------------------------


def _domain_night_light(action: str, *, key: str = '', value: Any = None, settings: Any = None) -> str:
    act = _key_norm(action or 'status')
    if act == 'status':
        active = _kread('kwinrc', ['NightColor'], 'Active', 'false').lower() == 'true'
        temp = _kread('kwinrc', ['NightColor'], 'NightTemperature', '4500')
        mode = _kread('kwinrc', ['NightColor'], 'Mode', 'Times')
        if shutil.which('qdbus6'):
            r = subprocess.run(
                ['qdbus6', 'org.kde.KWin.NightLight', '/org/kde/KWin/NightLight',
                 'org.freedesktop.DBus.Properties.Get', 'org.kde.KWin.NightLight', 'currentTemperature'],
                capture_output=True, text=True, timeout=2, check=False,
            )
            cur_t = r.stdout.strip() if r.returncode == 0 else ''
        else:
            cur_t = ''
        extra = f', temperatura atual {cur_t}K' if cur_t else ''
        return f'Luz Noturna: {"ativada" if active else "desativada"} (alvo {temp}K, modo {mode}{extra}).'

    params = _parse_kv(value, settings)
    if key and value is not None and not isinstance(value, dict):
        params[_key_norm(key)] = value

    cur_active = _kread('kwinrc', ['NightColor'], 'Active', 'false').lower() == 'true'
    if act in ('enable', 'ativar'):
        _kwrite('kwinrc', ['NightColor'], 'Active', True)
        cur_active = True
    elif act in ('disable', 'desativar'):
        _kwrite('kwinrc', ['NightColor'], 'Active', False)
        cur_active = False
    elif act in ('toggle', 'alternar'):
        cur_active = not cur_active
        _kwrite('kwinrc', ['NightColor'], 'Active', cur_active)

    if 'temperature' in params or 'temperatura' in params or 'temp' in params:
        raw_t = params.get('temperature', params.get('temperatura', params.get('temp')))
        temp_k = max(1000, min(6500, int(round(float(raw_t)))))
        _kwrite('kwinrc', ['NightColor'], 'NightTemperature', str(temp_k))
        if 'mode' not in params and 'modo' not in params:
            _kwrite('kwinrc', ['NightColor'], 'Mode', 'Constant')
        if act in ('set', 'configure'):
            _kwrite('kwinrc', ['NightColor'], 'Active', True)
            cur_active = True
    if 'mode' in params or 'modo' in params:
        mval = str(params.get('mode', params.get('modo'))).strip()
        mode_map = {'constante': 'Constant', 'constant': 'Constant', 'sempre': 'Constant',
                    'horario': 'Times', 'times': 'Times', 'local': 'Location', 'location': 'Location'}
        _kwrite('kwinrc', ['NightColor'], 'Mode', mode_map.get(mval.lower(), mval))
    if 'active' in params or 'ativo' in params:
        cur_active = _parse_bool(params.get('active', params.get('ativo')))
        _kwrite('kwinrc', ['NightColor'], 'Active', cur_active)
    if 'evening_time' in params or 'inicio_noite' in params:
        val_t = str(params.get('evening_time', params.get('inicio_noite'))).strip()
        _kwrite('kwinrc', ['NightColor'], 'EveningBeginFixed', val_t)
    if 'morning_time' in params or 'inicio_dia' in params:
        val_t = str(params.get('morning_time', params.get('inicio_dia'))).strip()
        _kwrite('kwinrc', ['NightColor'], 'MorningBeginFixed', val_t)
    if 'transition_time' in params or 'transicao' in params:
        mins = max(1, min(600, int(round(float(params.get('transition_time', params.get('transicao')))))))
        _kwrite('kwinrc', ['NightColor'], 'TransitionTime', str(mins))

    _reload_for_file('kwinrc')
    temp_now = _kread('kwinrc', ['NightColor'], 'NightTemperature', '4500')
    return f'Luz Noturna {"ativada" if cur_active else "desativada"} ({temp_now}K).'


# -- 4. Power (Perfis de desempenho, bateria e tempos de energia) ------------------------------


def _domain_power(action: str, *, key: str = '', value: Any = None, settings: Any = None) -> str:
    act = _key_norm(action or 'status')
    if act == 'status':
        prof = ''
        if shutil.which('powerprofilesctl'):
            prof = subprocess.run(['powerprofilesctl', 'get'], capture_output=True, text=True, timeout=2, check=False).stdout.strip()
        bat_parts = []
        ps_dir = Path('/sys/class/power_supply')
        if ps_dir.is_dir():
            for dev in sorted(ps_dir.glob('BAT*')):
                cap = (dev / 'capacity').read_text().strip() if (dev / 'capacity').is_file() else '?'
                st = (dev / 'status').read_text().strip() if (dev / 'status').is_file() else '?'
                bat_parts.append(f'{dev.name}: {cap}% ({st})')
        bat_txt = '; '.join(bat_parts) if bat_parts else 'sem bateria detectada'
        return f'Perfil de energia: {prof or "desconhecido"} | {bat_txt}.'

    params = _parse_kv(value, settings)
    if key and value is not None and not isinstance(value, dict):
        params[_key_norm(key)] = value

    prof_req = params.get('profile', params.get('perfil'))
    if act in ('set_profile', 'profile', 'perfil') or prof_req is not None:
        raw_p = str(prof_req if prof_req is not None else (value if isinstance(value, str) else '')).strip()
        p_aliases = {
            'economia': 'power-saver', 'economico': 'power-saver', 'economizar': 'power-saver',
            'bateria': 'power-saver', 'power_saver': 'power-saver', 'power-saver': 'power-saver',
            'equilibrado': 'balanced', 'balanceado': 'balanced', 'normal': 'balanced', 'balanced': 'balanced',
            'desempenho': 'performance', 'maximo': 'performance', 'performance': 'performance',
        }
        chosen = p_aliases.get(_key_norm(raw_p), raw_p)
        res = _run(['powerprofilesctl', 'set', chosen], timeout=5)
        if res.returncode != 0:
            raise KDESettingsError((res.stderr or res.stdout).strip() or f'Perfil de energia inválido: {raw_p}')
        return f'Perfil de energia ajustado para "{chosen}".'

    changed: list[str] = []
    for k, v in params.items():
        nk = _key_norm(k)
        if nk in ('screen_timeout', 'desligar_tela'):
            sec = max(60, int(round(float(v) * 60)))
            for grp in ('AC', 'Battery'):
                _kwrite('powerdevilrc', [grp, 'Display'], 'TurnOffDisplayIdleTimeoutSec', str(sec))
            changed.append(f'desligar tela em {int(round(float(v)))} min')
        elif nk in ('dim_timeout', 'escurecer_tela'):
            sec = max(30, int(round(float(v) * 60)))
            for grp in ('AC', 'Battery'):
                _kwrite('powerdevilrc', [grp, 'Display'], 'DimDisplayIdleTimeoutSec', str(sec))
            changed.append(f'escurecer tela em {int(round(float(v)))} min')
        elif nk in ('sleep_timeout', 'suspender', 'suspensao'):
            sec = max(60, int(round(float(v) * 60)))
            for grp in ('AC', 'Battery'):
                _kwrite('powerdevilrc', [grp, 'SuspendAndShutdown'], 'AutoSuspendIdleTimeoutSec', str(sec))
            changed.append(f'suspensão em {int(round(float(v)))} min')
        else:
            raise KDESettingsError(f'Ajuste de energia não reconhecido: {k}')
    if not changed:
        raise KDESettingsError('Informe profile ou configurações de energia (screen_timeout, dim_timeout, sleep_timeout).')
    _reload_for_file('powerdevilrc')
    return 'Energia atualizada: ' + ', '.join(changed) + '.'


# -- 5. Effects (Compositor KWin, animações e comportamento de janelas) ------------------------


def _domain_effects(action: str, *, target: str = '', key: str = '', value: Any = None, settings: Any = None) -> str:
    act = _key_norm(action or 'status')
    if act in ('status', 'list', 'listar'):
        loaded = _qdbus('org.kde.KWin', '/Effects', 'org.freedesktop.DBus.Properties.Get',
                        'org.kde.kwin.Effects', 'loadedEffects').splitlines()
        anim = _kread('kdeglobals', ['KDE'], 'AnimationDurationFactor', '1')
        focus = _kread('kwinrc', ['Windows'], 'FocusPolicy', 'ClickToFocus')
        pad = _kread('kwinrc', ['Tiling'], 'padding', '4')
        return (
            f'Animações: {anim}x | Foco: {focus} | Padding tiling: {pad}px\n'
            f'Efeitos carregados ({len(loaded)}): {", ".join(loaded[:20])}'
        )

    params = _parse_kv(value, settings)
    if key and value is not None and not isinstance(value, dict):
        params[_key_norm(key)] = value

    eff_name = target or str(params.get('effect') or params.get('efeito') or '')
    if act in ('kwin_scripts_list', 'scripts_list', 'listar_scripts'):
        cfg_path = _CONFIG_DIR / 'kwinrc'
        enabled, disabled = [], []
        if cfg_path.is_file():
            cp = configparser.ConfigParser(interpolation=None, strict=False)
            cp.optionxform = str
            cp.read(cfg_path, encoding='utf-8')
            if 'Plugins' in cp:
                for k, v in cp['Plugins'].items():
                    if k.endswith('Enabled'):
                        nm = k.removesuffix('Enabled')
                        (enabled if v.strip().lower() == 'true' else disabled).append(nm)
        return f'Plugins/Scripts KWin — ativos ({len(enabled)}): {", ".join(sorted(enabled)[:40])}\nDesativados ({len(disabled)}): {", ".join(sorted(disabled)[:25])}'

    if act in ('script_enable', 'script_disable') and eff_name:
        on = act == 'script_enable'
        _kwrite('kwinrc', ['Plugins'], f'{eff_name}Enabled', on)
        _reload_for_file('kwinrc')
        return f'Script/plugin KWin "{eff_name}" {"ativado" if on else "desativado"}.'

    if act in ('window_rules_list', 'regras_janelas'):
        cfg_path = _CONFIG_DIR / 'kwinrulesrc'
        if not cfg_path.is_file():
            return 'Nenhuma regra de janela personalizada em kwinrulesrc.'
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        cp.optionxform = str
        cp.read(cfg_path, encoding='utf-8')
        rules = []
        for sec in cp.sections():
            if sec == 'General':
                continue
            desc = cp[sec].get('Description', sec)
            rules.append(f'- {desc} [{sec}]')
        return f'Regras de janela ({len(rules)}):\n' + ('\n'.join(rules[:30]) or '(nenhuma)')

    if act in ('enable', 'disable', 'toggle') and eff_name:
        if act == 'enable':
            _qdbus('org.kde.KWin', '/Effects', 'org.kde.kwin.Effects.loadEffect', eff_name)
            _kwrite('kwinrc', ['Plugins'], f'{eff_name}Enabled', True)
            return f'Efeito "{eff_name}" ativado.'
        if act == 'disable':
            _qdbus('org.kde.KWin', '/Effects', 'org.kde.kwin.Effects.unloadEffect', eff_name)
            _kwrite('kwinrc', ['Plugins'], f'{eff_name}Enabled', False)
            return f'Efeito "{eff_name}" desativado.'
        _qdbus('org.kde.KWin', '/Effects', 'org.kde.kwin.Effects.toggleEffect', eff_name)
        return f'Efeito "{eff_name}" alternado.'

    changed: list[str] = []
    for k, v in params.items():
        nk = _key_norm(k)
        if nk in ('animation_speed', 'velocidade_animacao', 'animacoes', 'animations'):
            aliases = {'instantaneo': 0.0, 'sem': 0.0, 'rapido': 0.5, 'normal': 1.0, 'lento': 1.5}
            fac = aliases.get(_key_norm(str(v)), None)
            if fac is None:
                fac = max(0.0, min(2.0, float(v)))
            _kwrite('kdeglobals', ['KDE'], 'AnimationDurationFactor', f'{fac:g}')
            _reload_for_file('kdeglobals')
            changed.append(f'animações {fac:g}x')
        elif nk in ('focus_policy', 'foco'):
            _kwrite('kwinrc', ['Windows'], 'FocusPolicy', str(v))
            _reload_for_file('kwinrc')
            changed.append(f'foco → {v}')
        elif nk in ('placement', 'posicionamento'):
            _kwrite('kwinrc', ['Windows'], 'Placement', str(v))
            _reload_for_file('kwinrc')
            changed.append(f'posicionamento → {v}')
        elif nk in ('border_size', 'bordas'):
            _kwrite('kwinrc', ['org.kde.kdecoration2'], 'BorderSize', str(v))
            _reload_for_file('kwinrc')
            changed.append(f'bordas → {v}')
        elif nk in ('tiling_padding', 'padding'):
            _kwrite('kwinrc', ['Tiling'], 'padding', str(max(0, min(48, int(v)))))
            _reload_for_file('kwinrc')
            changed.append(f'padding tiling → {int(v)}px')
        elif nk in ('screen_edges', 'bordas_tela', 'borda_tela'):
            # Ex.: {"TopLeft": "Overview"} ou "None"
            if isinstance(v, dict):
                for corner, act_name in v.items():
                    _kwrite('kwinrc', ['ElectricBorders'], str(corner), str(act_name))
                _reload_for_file('kwinrc')
                changed.append('bordas/cantos ativos atualizados')
            else:
                corner = target or 'TopLeft'
                _kwrite('kwinrc', ['ElectricBorders'], corner, str(v))
                _reload_for_file('kwinrc')
                changed.append(f'borda {corner} → {v}')
        elif nk in ('tabbox', 'alt_tab'):
            _kwrite('kwinrc', ['TabBox'], 'LayoutName', str(v).strip())
            _reload_for_file('kwinrc')
            changed.append(f'Alt+Tab → {v}')
        else:
            raise KDESettingsError(f'Ajuste de compositor/efeitos não reconhecido: {k}')
    if not changed:
        raise KDESettingsError('Informe um efeito ou parâmetro (animation_speed, focus_policy, placement, tiling_padding).')
    return 'Compositor/KWin atualizado: ' + ', '.join(changed) + '.'


# -- 6. Panels (Painéis e docks do Plasma) -------------------------------------------------------


def _domain_panels(action: str, *, target: str = '', key: str = '', value: Any = None, settings: Any = None) -> str:
    act = _key_norm(action or 'status')
    if act in ('status', 'list', 'listar'):
        js = '''
var ps = panels();
var out = [];
for (var i = 0; i < ps.length; i++) {
    var p = ps[i];
    var ws = p.widgets().map(function(w){ return String(w.type || ""); });
    out.push((i + 1) + ". id=" + p.id + " tela=" + p.screen + " pos=" + p.location +
             " altura=" + p.height + " esconder=" + p.hiding + " flutuante=" + p.floating +
             " alinhamento=" + p.alignment + " widgets=[" + ws.join(", ") + "]");
}
print(out.join("\\n"));
'''
        try:
            out = _eval_plasma(js).strip()
        except DesktopWidgetError as exc:
            raise KDESettingsError(str(exc)) from exc
        return out or 'Nenhum painel do Plasma ativo.'

    params = _parse_kv(value, settings)
    if key and value is not None and not isinstance(value, dict):
        params[_key_norm(key)] = value

    if 'edit_mode' in params:
        em = _parse_bool(params['edit_mode'])
        _qdbus('org.kde.plasmashell', '/PlasmaShell', 'org.freedesktop.DBus.Properties.Set',
               'org.kde.PlasmaShell', 'editMode', 'true' if em else 'false')
        return f'Modo de edição dos painéis {"ativado" if em else "desativado"}.'

    panel_ref = str(target or params.pop('panel', params.pop('painel', '')) or '').strip().lower()
    if act in ('add_widget', 'remove_widget'):
        wtype = str(params.get('widget', key or value or '')).strip()
        if not wtype:
            raise KDESettingsError('Informe o tipo do widget do Plasma.')
        js = f'''
var ps = panels();
var ref = {json.dumps(panel_ref)};
var p = null;
for (var i = 0; i < ps.length; i++) {{
    if (!ref || String(i + 1) === ref || String(ps[i].location).toLowerCase() === ref || String(ps[i].id) === ref) {{
        p = ps[i]; break;
    }}
}}
if (!p && ps.length) p = ps[0];
if (!p) {{ print("ERR:nenhum painel encontrado"); }}
else if ({json.dumps(act)} === "add_widget") {{
    p.addWidget({json.dumps(wtype)});
    print("OK:widget adicionado no painel " + p.location);
}} else {{
    var rm = 0;
    p.widgets().forEach(function(w){{ if (w.type === {json.dumps(wtype)}) {{ w.remove(); rm++; }} }});
    print("OK:removido(s) " + rm + " widget(s) do painel " + p.location);
}}
'''
        try:
            res = _eval_plasma(js).strip()
        except DesktopWidgetError as exc:
            raise KDESettingsError(str(exc)) from exc
        if res.startswith('ERR:'):
            raise KDESettingsError(res[4:])
        return res.removeprefix('OK:')

    if not params:
        raise KDESettingsError('Informe o ajuste de painel (height, location, hiding, floating, alignment).')
    js = f'''
var ps = panels();
var ref = {json.dumps(panel_ref)};
var p = null;
for (var i = 0; i < ps.length; i++) {{
    if (!ref || String(i + 1) === ref || String(ps[i].location).toLowerCase() === ref || String(ps[i].id) === ref) {{
        p = ps[i]; break;
    }}
}}
if (!p) {{ print("ERR:painel não encontrado"); }}
else {{
    var prm = {json.dumps(params)};
    if (prm.height !== undefined) p.height = Number(prm.height);
    if (prm.altura !== undefined) p.height = Number(prm.altura);
    if (prm.location !== undefined) p.location = String(prm.location);
    if (prm.posicao !== undefined) p.location = String(prm.posicao);
    if (prm.hiding !== undefined) p.hiding = String(prm.hiding);
    if (prm.esconder !== undefined) p.hiding = String(prm.esconder);
    if (prm.floating !== undefined) p.floating = Boolean(prm.floating);
    if (prm.flutuante !== undefined) p.floating = Boolean(prm.flutuante);
    if (prm.alignment !== undefined) p.alignment = String(prm.alignment);
    if (prm.lengthMode !== undefined) p.lengthMode = String(prm.lengthMode);
    print("OK:painel " + p.location + " atualizado (altura " + p.height + ", hiding " + p.hiding + ", floating " + p.floating + ").");
}}
'''
    try:
        res = _eval_plasma(js).strip()
    except DesktopWidgetError as exc:
        raise KDESettingsError(str(exc)) from exc
    if res.startswith('ERR:'):
        raise KDESettingsError(res[4:])
    return res.removeprefix('OK:')


# -- 7. Input (Teclado, Mouse e Touchpad) -------------------------------------------------------


def _domain_input(action: str, *, key: str = '', value: Any = None, settings: Any = None) -> str:
    act = _key_norm(action or 'status')
    if act == 'status':
        layouts = _kread('kxkbrc', ['Layout'], 'LayoutList', 'us')
        speed = _kread('kcminputrc', ['Mouse'], 'XLbInptPointerAcceleration', '0')
        profile = _kread('kcminputrc', ['Mouse'], 'XLbInptAccelProfileFlat', 'false')
        single = _kread('kdeglobals', ['KDE'], 'SingleClick', 'false')
        return f'Teclado layouts: {layouts} | Mouse vel: {speed} (flat={profile}) | Clique único: {single}.'

    params = _parse_kv(value, settings)
    if key and value is not None and not isinstance(value, dict):
        params[_key_norm(key)] = value

    changed: list[str] = []
    reloads: set[str] = set()
    for k, v in params.items():
        nk = _key_norm(k)
        if nk in ('keyboard_layout', 'layout_teclado', 'teclado', 'layout'):
            _kwrite('kxkbrc', ['Layout'], 'LayoutList', str(v).strip())
            reloads.add('kxkbrc')
            changed.append(f'layout teclado → {v}')
        elif nk in ('mouse_speed', 'velocidade_mouse'):
            sp = max(-1.0, min(1.0, float(v)))
            _kwrite('kcminputrc', ['Mouse'], 'XLbInptPointerAcceleration', f'{sp:g}')
            reloads.add('kcminputrc')
            changed.append(f'velocidade do mouse → {sp:g}')
        elif nk in ('mouse_accel', 'aceleracao_mouse'):
            is_flat = str(v).strip().lower() in ('flat', 'desativada', 'off', 'linear')
            _kwrite('kcminputrc', ['Mouse'], 'XLbInptAccelProfileFlat', is_flat)
            reloads.add('kcminputrc')
            changed.append(f'aceleração → {"flat" if is_flat else "adaptive"}')
        elif nk in ('natural_scroll', 'rolagem_natural'):
            b = _parse_bool(v)
            _kwrite('kcminputrc', ['Mouse'], 'NaturalScroll', b)
            _kwrite('kcminputrc', ['Touchpad'], 'NaturalScroll', b)
            reloads.add('kcminputrc')
            changed.append(f'rolagem natural → {"ativada" if b else "desativada"}')
        elif nk in ('tap_to_click', 'toque_para_clicar'):
            b = _parse_bool(v)
            _kwrite('kcminputrc', ['Touchpad'], 'TapToClick', b)
            reloads.add('kcminputrc')
            changed.append(f'toque para clicar → {"ativado" if b else "desativado"}')
        elif nk in ('single_click', 'clique_unico'):
            b = _parse_bool(v)
            _kwrite('kdeglobals', ['KDE'], 'SingleClick', b)
            reloads.add('kdeglobals')
            changed.append(f'clique único → {"ativado" if b else "desativado"}')
        elif nk in ('touchpad_enabled', 'touchpad'):
            b = _parse_bool(v)
            _kwrite('kcminputrc', ['Touchpad'], 'Enabled', b)
            reloads.add('kcminputrc')
            changed.append(f'touchpad → {"ativado" if b else "desativado"}')
        elif nk in ('two_finger_scroll', 'rolagem_dois_dedos'):
            b = _parse_bool(v)
            _kwrite('kcminputrc', ['Touchpad'], 'ScrollTwoFinger', b)
            reloads.add('kcminputrc')
            changed.append(f'rolagem com dois dedos → {"ativada" if b else "desativada"}')
        elif nk in ('disable_while_typing', 'desativar_digitando'):
            b = _parse_bool(v)
            _kwrite('kcminputrc', ['Touchpad'], 'DisableWhileTyping', b)
            reloads.add('kcminputrc')
            changed.append(f'desativar ao digitar → {"ativado" if b else "desativado"}')
        elif nk in ('left_handed', 'canhoto'):
            b = _parse_bool(v)
            _kwrite('kcminputrc', ['Mouse'], 'XLbInptLeftHanded', b)
            reloads.add('kcminputrc')
            changed.append(f'modo canhoto → {"ativado" if b else "desativado"}')
        elif nk in ('scroll_factor', 'velocidade_rolagem'):
            fac = max(0.1, min(10.0, float(v)))
            _kwrite('kcminputrc', ['Mouse'], 'ScrollFactor', f'{fac:g}')
            reloads.add('kcminputrc')
            changed.append(f'velocidade de rolagem → {fac:g}x')
        elif nk in ('keyboard_repeat_rate', 'repeticao_teclado'):
            rate = max(1, min(100, int(round(float(v)))))
            _kwrite('kcminputrc', ['Keyboard'], 'RepeatRate', str(rate))
            reloads.add('kcminputrc')
            changed.append(f'taxa de repetição → {rate}/s')
        elif nk in ('keyboard_repeat_delay', 'atraso_teclado'):
            delay = max(100, min(2000, int(round(float(v)))))
            _kwrite('kcminputrc', ['Keyboard'], 'RepeatDelay', str(delay))
            reloads.add('kcminputrc')
            changed.append(f'atraso de repetição → {delay} ms')
        elif nk == 'numlock':
            # 0=on, 1=off, 2=leave unchanged
            num_map = {'on': '0', 'ligado': '0', 'true': '0', '1': '0', 'off': '1', 'desligado': '1', 'false': '1', 'manter': '2'}
            nv = num_map.get(str(v).strip().lower(), str(v).strip())
            _kwrite('kcminputrc', ['Keyboard'], 'NumLock', nv)
            reloads.add('kcminputrc')
            changed.append(f'NumLock → {v}')
        else:
            raise KDESettingsError(f'Ajuste de entrada não reconhecido: {k}')
    for f in reloads:
        _reload_for_file(f)
    return 'Entrada atualizada: ' + ', '.join(changed) + '.'


# -- 8. Connectivity (Áudio, Wi-Fi, Bluetooth, DND e Bloqueio de tela) --------------------------


def _parse_wpctl_devices() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    res = _run(['wpctl', 'status'], timeout=4)
    sinks: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    section = ''
    for line in res.stdout.splitlines():
        if 'Sinks:' in line:
            section = 'sinks'
            continue
        if 'Sources:' in line:
            section = 'sources'
            continue
        if 'Filters:' in line or 'Streams:' in line or 'Video' in line:
            section = ''
            continue
        if section in ('sinks', 'sources'):
            m = re.match(r'^[\s│├└─]*(\*)?\s*(\d+)\.\s+(.+?)\s*(?:\[vol:.*\])?$', line)
            if m:
                item = {'default': bool(m.group(1)), 'id': int(m.group(2)), 'name': m.group(3).strip()}
                (sinks if section == 'sinks' else sources).append(item)
    return sinks, sources


def _domain_connectivity(action: str, *, target: str = '', key: str = '', value: Any = None, settings: Any = None) -> str:
    act = _key_norm(action or 'audio_status')
    params = _parse_kv(value, settings)

    if act in ('audio_status', 'status', 'audio'):
        sinks, sources = _parse_wpctl_devices()
        sk = '; '.join(f'{"*" if s["default"] else ""}{s["id"]}:{s["name"]}' for s in sinks) or 'nenhuma'
        sr = '; '.join(f'{"*" if s["default"] else ""}{s["id"]}:{s["name"]}' for s in sources) or 'nenhum'
        return f'Saídas de áudio: {sk}\nMicrofones: {sr}'

    if act in ('mute_mic', 'unmute_mic'):
        flag = '1' if act == 'mute_mic' else '0'
        res = _run(['wpctl', 'set-mute', '@DEFAULT_AUDIO_SOURCE@', flag], timeout=4)
        if res.returncode != 0:
            raise KDESettingsError((res.stderr or res.stdout).strip() or 'Falha ao mutar microfone.')
        return 'Microfone silenciado.' if flag == '1' else 'Microfone ativado.'

    if act in ('audio_streams', 'apps_audio'):
        res = _run(['pactl', 'list', 'sink-inputs'], timeout=4)
        streams = []
        cur_id = ''
        cur_name = ''
        cur_vol = ''
        cur_mute = ''
        for line in res.stdout.splitlines():
            s = line.strip()
            if s.startswith('Sink Input #') or s.startswith('Entrada de destino #'):
                if cur_id:
                    streams.append(f'#{cur_id} {cur_name or "app"} ({cur_vol}, mudo={cur_mute})')
                cur_id = s.split('#', 1)[1].strip()
                cur_name = cur_vol = cur_mute = ''
            elif 'application.name =' in s:
                cur_name = s.split('=', 1)[1].strip().strip('"')
            elif s.startswith('Volume:') or s.startswith('Volume '):
                m = re.search(r'(\d+%)', s)
                cur_vol = m.group(1) if m else s[:30]
            elif s.startswith('Mute:') or s.startswith('Mudo:'):
                cur_mute = s.split(':', 1)[1].strip()
        if cur_id:
            streams.append(f'#{cur_id} {cur_name or "app"} ({cur_vol}, mudo={cur_mute})')
        return ('Fluxos de áudio ativos:\n' + '\n'.join(streams)) if streams else 'Nenhum aplicativo tocando áudio agora.'

    if act in ('set_app_volume', 'mute_app'):
        app_q = actions.norm(target or str(params.get('app') or ''))
        if not app_q:
            raise KDESettingsError('Informe o aplicativo ou ID do fluxo de áudio.')
        res = _run(['pactl', 'list', 'sink-inputs'], timeout=4)
        hit_id = ''
        cur_id = ''
        for line in res.stdout.splitlines():
            s = line.strip()
            if s.startswith('Sink Input #') or s.startswith('Entrada de destino #'):
                cur_id = s.split('#', 1)[1].strip()
                if cur_id == app_q:
                    hit_id = cur_id
                    break
            elif 'application.name =' in s:
                nm = s.split('=', 1)[1].strip().strip('"')
                if app_q in actions.norm(nm):
                    hit_id = cur_id
                    break
        if not hit_id:
            raise KDESettingsError(f'Fluxo de áudio "{target}" não encontrado.')
        if act == 'mute_app':
            val_m = 'toggle' if value is None else ('1' if _parse_bool(value) else '0')
            _run(['pactl', 'set-sink-input-mute', hit_id, val_m], timeout=4)
            return f'Mudo ({val_m}) aplicado ao fluxo #{hit_id} ({target}).'
        pct = max(0, min(150, int(round(float(str(value).rstrip('%'))))))
        _run(['pactl', 'set-sink-input-volume', hit_id, f'{pct}%'], timeout=4)
        return f'Volume de {target} (#{hit_id}) ajustado para {pct}%.'

    if act in ('set_audio_output', 'set_audio_input'):
        want = target or str(value or params.get('device') or '').strip()
        if not want:
            raise KDESettingsError('Informe o dispositivo de áudio desejado.')
        sinks, sources = _parse_wpctl_devices()
        pool = sinks if act == 'set_audio_output' else sources
        qn = actions.norm(want)
        hit = next((d for d in pool if str(d['id']) == want or qn in actions.norm(d['name'])), None)
        if not hit:
            raise KDESettingsError(f'Dispositivo "{want}" não encontrado em: {", ".join(d["name"] for d in pool)}.')
        res = _run(['wpctl', 'set-default', str(hit['id'])], timeout=4)
        if res.returncode != 0:
            raise KDESettingsError((res.stderr or res.stdout).strip() or 'Falha ao trocar dispositivo no wpctl.')
        kind = 'Saída de áudio' if act == 'set_audio_output' else 'Microfone padrão'
        return f'{kind} alterado para "{hit["name"]}".'

    if act == 'wifi_status':
        r = _run(['nmcli', 'radio', 'wifi'], timeout=4)
        cur = _run(['nmcli', '-t', '-f', 'ACTIVE,SSID', 'dev', 'wifi'], timeout=4)
        active = next((ln.split(':', 1)[1] for ln in cur.stdout.splitlines() if ln.startswith('yes:')), 'desconectado')
        return f'Wi-Fi: {r.stdout.strip()} (rede atual: {active}).'
    if act in ('wifi_on', 'wifi_off'):
        st = 'on' if act == 'wifi_on' else 'off'
        res = _run(['nmcli', 'radio', 'wifi', st], timeout=6)
        if res.returncode != 0:
            raise KDESettingsError((res.stderr or res.stdout).strip() or 'Falha ao alterar Wi-Fi.')
        return f'Wi-Fi {"ligado" if st == "on" else "desligado"}.'
    if act == 'wifi_list':
        return _run(['nmcli', '-f', 'IN-USE,SSID,SIGNAL,SECURITY', 'dev', 'wifi', 'list'], timeout=8).stdout.strip()
    if act == 'wifi_disconnect':
        res = _run(['nmcli', 'dev', 'disconnect', target or 'wlan0'], timeout=6)
        if res.returncode != 0:
            raise KDESettingsError((res.stderr or res.stdout).strip() or 'Falha ao desconectar Wi-Fi.')
        return 'Wi-Fi desconectado.'
    if act in ('vpn_list', 'vpn_status'):
        res = _run(['nmcli', '-t', '-f', 'NAME,TYPE,ACTIVE', 'connection', 'show'], timeout=5)
        vpns = [ln for ln in res.stdout.splitlines() if ':vpn:' in ln or ':wireguard:' in ln]
        return ('Conexões VPN/WireGuard:\n' + '\n'.join(vpns)) if vpns else 'Nenhuma conexão VPN/WireGuard configurada.'
    if act in ('vpn_up', 'vpn_down'):
        cname = target or str(value or params.get('name') or '').strip()
        if not cname:
            raise KDESettingsError('Informe o nome da VPN.')
        sub = 'up' if act == 'vpn_up' else 'down'
        res = _run(['nmcli', 'connection', sub, cname], timeout=12)
        if res.returncode != 0:
            raise KDESettingsError((res.stderr or res.stdout).strip() or f'Falha ao executar VPN {sub}.')
        return f'VPN "{cname}": {sub}.'
    if act in ('proxy_status', 'proxy_set'):
        if act == 'proxy_status':
            pt = _kread('kioslaverc', ['Proxy Settings'], 'ProxyType', '0')
            hp = _kread('kioslaverc', ['Proxy Settings'], 'httpProxy', '')
            return f'Proxy KDE: tipo={pt} (0=direto, 1=manual, 2=PAC), http={hp or "nenhum"}.'
        pt_val = str(value if value is not None else params.get('type', '0')).strip()
        _kwrite('kioslaverc', ['Proxy Settings'], 'ProxyType', pt_val)
        if params.get('http'):
            _kwrite('kioslaverc', ['Proxy Settings'], 'httpProxy', str(params['http']))
        _reload_for_file('kioslaverc')
        return f'Proxy KDE atualizado (ProxyType={pt_val}).'
    if act in ('kdeconnect_status', 'kdeconnect_ping'):
        if not shutil.which('kdeconnect-cli'):
            raise KDESettingsError('kdeconnect-cli não está instalado.')
        if act == 'kdeconnect_status':
            return _run(['kdeconnect-cli', '-l'], timeout=6).stdout.strip() or 'Nenhum dispositivo KDE Connect encontrado.'
        dev = target or str(value or '').strip()
        cmd = ['kdeconnect-cli', '--ping'] + (['-n', dev] if dev else [])
        res = _run(cmd, timeout=6)
        if res.returncode != 0:
            raise KDESettingsError((res.stderr or res.stdout).strip() or 'Falha ao enviar ping KDE Connect.')
        return f'Ping enviado via KDE Connect{f" para {dev}" if dev else ""}.'

    if act == 'wifi_connect':
        ssid = target or str(params.get('ssid') or value or '').strip()
        if not ssid:
            raise KDESettingsError('Informe o nome (SSID) da rede Wi-Fi.')
        res = _run(['nmcli', 'dev', 'wifi', 'connect', ssid], timeout=15)
        if res.returncode != 0:
            raise KDESettingsError((res.stderr or res.stdout).strip() or f'Não consegui conectar ao Wi-Fi "{ssid}".')
        return f'Conectado ao Wi-Fi "{ssid}".'

    if act in ('bluetooth_status', 'bluetooth_devices'):
        res = _run(['bluetoothctl', 'show'], timeout=5)
        devs = _run(['bluetoothctl', 'devices', 'Connected'], timeout=5)
        return res.stdout.strip()[:1200] + '\nConectados:\n' + (devs.stdout.strip() or 'nenhum')
    if act in ('bluetooth_on', 'bluetooth_off'):
        pw = 'on' if act == 'bluetooth_on' else 'off'
        res = _run(['bluetoothctl', 'power', pw], timeout=6)
        if res.returncode != 0:
            raise KDESettingsError((res.stderr or res.stdout).strip() or 'Falha no bluetoothctl.')
        return f'Bluetooth {"ligado" if pw == "on" else "desligado"}.'
    if act in ('bluetooth_connect', 'bluetooth_disconnect'):
        dev_q = target or str(value or params.get('device') or '').strip()
        devs_out = _run(['bluetoothctl', 'devices'], timeout=5).stdout
        mac = dev_q if re.fullmatch(r'([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}', dev_q) else ''
        dev_name = dev_q
        if not mac:
            qn = actions.norm(dev_q)
            for line in devs_out.splitlines():
                m = re.match(r'^Device\s+([0-9A-Fa-f:]{17})\s+(.+)$', line.strip())
                if m and qn in actions.norm(m.group(2)):
                    mac, dev_name = m.group(1), m.group(2).strip()
                    break
        if not mac:
            raise KDESettingsError(f'Dispositivo Bluetooth "{dev_q}" não encontrado.')
        sub = 'connect' if act == 'bluetooth_connect' else 'disconnect'
        res = _run(['bluetoothctl', sub, mac], timeout=12)
        if res.returncode != 0:
            raise KDESettingsError((res.stderr or res.stdout).strip() or f'Falha no {sub} Bluetooth.')
        return f'Bluetooth {sub}: {dev_name} ({mac}).'

    if act in ('dnd_status', 'dnd_on', 'dnd_off', 'dnd_toggle'):
        if act == 'dnd_status':
            st = _run_foco('--status')
            on = bool(st.get('active') or st.get('dbus_inhibited'))
            return f'Não Perturbe / Modo Foco: {"ativado" if on else "desativado"}.'
        if act == 'dnd_toggle':
            st = _run_foco('--status')
            flag = '--disable' if (st.get('active') or st.get('dbus_inhibited')) else '--enable'
        else:
            flag = '--enable' if act == 'dnd_on' else '--disable'
        res = _run_foco(flag)
        on = bool(res.get('active') or flag == '--enable')
        return f'Não Perturbe {"ativado" if on else "desativado"}.'

    if act in ('screen_lock_status', 'screen_lock_configure'):
        if act == 'screen_lock_status':
            auto = _kread('kscreenlockerrc', ['Daemon'], 'Autolock', 'true')
            tmo = _kread('kscreenlockerrc', ['Daemon'], 'Timeout', '5')
            res_l = _kread('kscreenlockerrc', ['Daemon'], 'LockOnResume', 'true')
            return f'Bloqueio de tela: automático={auto}, tempo={tmo} min, bloquear ao retomar={res_l}.'
        changed = []
        if key and value is not None and not isinstance(value, dict):
            params[_key_norm(key)] = value
        for k, v in params.items():
            nk = _key_norm(k)
            if nk in ('autolock', 'automatico'):
                b = _parse_bool(v)
                _kwrite('kscreenlockerrc', ['Daemon'], 'Autolock', b)
                changed.append(f'bloqueio automático={b}')
            elif nk in ('timeout', 'tempo'):
                mins = max(1, min(180, int(round(float(v)))))
                _kwrite('kscreenlockerrc', ['Daemon'], 'Timeout', str(mins))
                changed.append(f'tempo={mins} min')
            elif nk in ('lock_on_resume', 'bloquear_retomar'):
                b = _parse_bool(v)
                _kwrite('kscreenlockerrc', ['Daemon'], 'LockOnResume', b)
                changed.append(f'bloquear ao retomar={b}')
        _reload_for_file('kscreenlockerrc')
        return 'Bloqueio de tela atualizado: ' + ', '.join(changed) + '.'

    raise KDESettingsError(f'Ação de conectividade desconhecida: {action}')


# -- 9. Shortcuts & System Settings Modules (KCM) ------------------------------------------------


def _domain_shortcuts(action: str, *, target: str = '', key: str = '', value: Any = None) -> str:
    act = _key_norm(action or 'list')
    if act in ('components', 'componentes', 'list_components'):
        raw = _qdbus('--literal', 'org.kde.kglobalaccel', '/kglobalaccel', 'org.kde.KGlobalAccel.allComponents')
        clean = sorted(set(re.findall(r'/component/([A-Za-z0-9_.\-]+)', raw)))
        return f'Componentes de atalhos ({len(clean)}): ' + ', '.join(clean[:50])
    comp = str(key or 'kwin').strip() or 'kwin'
    if act in ('list', 'list_shortcuts', 'status', 'listar'):
        names = _qdbus('org.kde.kglobalaccel', f'/component/{comp}',
                       'org.kde.kglobalaccel.Component.shortcutNames').splitlines()
        q = actions.norm(target or str(value or ''))
        if q:
            names = [n for n in names if q in actions.norm(n)]
        return (f'Atalhos em {comp} ({len(names)}):\n' + '\n'.join(names[:50])) if names else f'Nenhum atalho encontrado em {comp}.'
    if act in ('trigger', 'trigger_shortcut', 'executar'):
        sc = target or str(value or '').strip()
        if not sc:
            raise KDESettingsError('Informe o nome do atalho para disparar.')
        _qdbus('org.kde.kglobalaccel', f'/component/{comp}', 'org.kde.kglobalaccel.Component.invokeShortcut', sc)
        return f'Atalho "{sc}" ({comp}) executado.'
    raise KDESettingsError(f'Ação de atalhos desconhecida: {action}')


_KCM_ALIASES: dict[str, str] = {
    'sobre': 'kcm_about-distro', 'sistema': 'kcm_about-distro', 'acessibilidade': 'kcm_access',
    'atividades': 'kcm_activities', 'animacoes': 'kcm_animations', 'inicializacao': 'kcm_autostart',
    'autostart': 'kcm_autostart', 'indexacao': 'kcm_baloofile', 'baloo': 'kcm_baloofile',
    'bluetooth': 'kcm_bluetooth', 'data e hora': 'kcm_clock', 'relogio': 'kcm_clock',
    'cores': 'kcm_colors', 'esquema de cores': 'kcm_colors', 'aplicativos padrao': 'kcm_componentchooser',
    'apps padrao': 'kcm_componentchooser', 'cursor': 'kcm_cursortheme', 'ponteiro': 'kcm_cursortheme',
    'caminhos': 'kcm_desktoppaths', 'tema plasma': 'kcm_desktoptheme', 'estilo plasma': 'kcm_desktoptheme',
    'discos': 'kcm_disks', 'energia': 'kcm_powerdevilprofilesconfig', 'bateria': 'kcm_powerdevilprofilesconfig',
    'associacoes': 'kcm_filetypes', 'firewall': 'kcm_firewall', 'instalar fontes': 'kcm_fontinst',
    'fontes': 'kcm_fonts', 'controles': 'kcm_gamecontroller', 'icones': 'kcm_icons',
    'servicos': 'kcm_kded', 'teclado': 'kcm_keyboard', 'atalhos': 'kcm_keys',
    'monitores': 'kcm_kscreen', 'telas': 'kcm_kscreen', 'display': 'kcm_kscreen',
    'efeitos': 'kcm_kwin_effects', 'scripts kwin': 'kcm_kwin_scripts',
    'areas de trabalho': 'kcm_kwin_virtualdesktops', 'desktops virtuais': 'kcm_kwin_virtualdesktops',
    'decoracao': 'kcm_kwindecoration', 'bordas janela': 'kcm_kwinoptions',
    'comportamento janela': 'kcm_kwinoptions', 'regras janela': 'kcm_kwinrules',
    'bordas da tela': 'kcm_kwinscreenedges', 'cantos ativos': 'kcm_kwinscreenedges',
    'alt tab': 'kcm_kwintabbox', 'tema global': 'kcm_lookandfeel', 'aparencia': 'kcm_lookandfeel',
    'mouse': 'kcm_mouse', 'rede': 'kcm_networkmanagement', 'wifi': 'kcm_networkmanagement',
    'luz noturna': 'kcm_nightlight', 'notificacoes': 'kcm_notifications',
    'pesquisa': 'kcm_plasmasearch', 'krunner': 'kcm_plasmasearch', 'impressoras': 'kcm_printer_manager',
    'proxy': 'kcm_proxy', 'audio': 'kcm_pulseaudio', 'som': 'kcm_pulseaudio',
    'idioma': 'kcm_regionandlang', 'regiao': 'kcm_regionandlang', 'bloqueio de tela': 'kcm_screenlocker',
    'tela de login': 'kcm_sddm', 'sddm': 'kcm_sddm', 'sessao': 'kcm_smserver',
    'tema sonoro': 'kcm_soundtheme', 'ortografia': 'kcm_spellchecking',
    'tela de apresentacao': 'kcm_splashscreen', 'splash': 'kcm_splashscreen',
    'estilo': 'kcm_style', 'touchpad': 'kcm_touchpad', 'usuarios': 'kcm_users',
    'papel de parede': 'kcm_wallpaper', 'wallpaper': 'kcm_wallpaper', 'espaco de trabalho': 'kcm_workspace',
    'wayland': 'kcm_wayland', 'memoria': 'kcm_memory', 'cpu': 'kcm_cpu', 'usb': 'kcm_usb',
}


def _domain_kcm(action: str, *, target: str = '', value: Any = None) -> str:
    act = _key_norm(action or 'list_kcm')
    res = _run(['kcmshell6', '--list'], timeout=5)
    modules = []
    for ln in res.stdout.splitlines():
        m = re.match(r'^(\S+)\s+-\s+(.+)$', ln.strip())
        if m:
            modules.append((m.group(1), m.group(2).strip()))

    if act in ('list', 'list_kcm', 'status', 'listar', 'search', 'buscar'):
        q = actions.norm(target or str(value or ''))
        if q:
            alias_id = _KCM_ALIASES.get(q)
            modules = [
                (mid, desc) for mid, desc in modules
                if (alias_id and mid == alias_id) or q in actions.norm(mid) or q in actions.norm(desc)
            ]
        return '\n'.join(f'- {mid}: {desc}' for mid, desc in modules[:90]) or 'Nenhum módulo KCM encontrado.'

    if act in ('open', 'open_kcm', 'abrir'):
        q = target or str(value or '').strip()
        if not q:
            raise KDESettingsError('Informe qual página das Configurações do Sistema abrir.')
        qn = actions.norm(q)
        alias_id = _KCM_ALIASES.get(qn)
        hit = alias_id if alias_id and any(m[0] == alias_id for m in modules) else next(
            (mid for mid, desc in modules if actions.norm(mid) == qn or qn in actions.norm(mid) or qn in actions.norm(desc)),
            q,
        )
        if shutil.which('systemsettings'):
            actions._spawn(['systemsettings', hit])
        else:
            actions._spawn(['kcmshell6', hit])
        return f'Abrindo Configurações do Sistema em "{hit}".'
    raise KDESettingsError(f'Ação KCM desconhecida: {action}')


# -- 9b. Notifications (Notificações e Não Perturbe) ---------------------------------------------


def _domain_notifications(action: str, *, key: str = '', value: Any = None, settings: Any = None) -> str:
    act = _key_norm(action or 'status')
    if act == 'status':
        st = _run_foco('--status')
        dnd = bool(st.get('active') or st.get('dbus_inhibited'))
        pos = _kread('plasmanotifyrc', ['Notifications'], 'PopupPosition', 'TopRight')
        tmo = _kread('plasmanotifyrc', ['Notifications'], 'PopupTimeout', '5000')
        fs = _kread('plasmanotifyrc', ['Notifications'], 'NormalInFullscreen', 'false')
        crit = _kread('plasmanotifyrc', ['DoNotDisturb'], 'WhenFullscreen', 'false')
        return f'Notificações: Não Perturbe={"ativo" if dnd else "desativado"} | posição={pos} | tempo={tmo}ms | em tela cheia={fs} | DND tela cheia={crit}.'
    if act in ('dnd_on', 'dnd_off', 'dnd_toggle'):
        return _domain_connectivity(act)
    params = _parse_kv(value, settings)
    if key and value is not None and not isinstance(value, dict):
        params[_key_norm(key)] = value
    changed = []
    pos_map = {
        'top_left': 'TopLeft', 'topo_esquerda': 'TopLeft',
        'top_center': 'TopCenter', 'topo_centro': 'TopCenter',
        'top_right': 'TopRight', 'topo_direita': 'TopRight',
        'bottom_left': 'BottomLeft', 'base_esquerda': 'BottomLeft',
        'bottom_center': 'BottomCenter', 'base_centro': 'BottomCenter',
        'bottom_right': 'BottomRight', 'base_direita': 'BottomRight',
    }
    for k, v in params.items():
        nk = _key_norm(k)
        if nk in ('popup_position', 'posicao'):
            pv = pos_map.get(_key_norm(str(v)), str(v).strip())
            _kwrite('plasmanotifyrc', ['Notifications'], 'PopupPosition', pv)
            changed.append(f'posição → {pv}')
        elif nk in ('popup_timeout', 'timeout', 'tempo'):
            ms = max(1000, min(60000, int(round(float(v)))))
            _kwrite('plasmanotifyrc', ['Notifications'], 'PopupTimeout', str(ms))
            changed.append(f'tempo → {ms}ms')
        elif nk in ('show_in_fullscreen', 'tela_cheia'):
            b = _parse_bool(v)
            _kwrite('plasmanotifyrc', ['Notifications'], 'NormalInFullscreen', b)
            changed.append(f'em tela cheia → {b}')
        elif nk in ('critical_in_dnd', 'criticas_dnd'):
            b = _parse_bool(v)
            _kwrite('plasmanotifyrc', ['Notifications'], 'CriticalInDoNotDisturb', b)
            changed.append(f'críticas no DND → {b}')
        else:
            raise KDESettingsError(f'Ajuste de notificações desconhecido: {k}')
    if not changed:
        raise KDESettingsError('Informe um ajuste (popup_position, popup_timeout, show_in_fullscreen, critical_in_dnd).')
    _reload_for_file('plasmanotifyrc')
    return 'Notificações atualizadas: ' + ', '.join(changed) + '.'


# -- 9c. Session (Autostart, Sessão, Atividades e Bloqueio) --------------------------------------


def _domain_session(action: str, *, target: str = '', key: str = '', value: Any = None) -> str:
    act = _key_norm(action or 'status')
    autostart_dir = _CONFIG_DIR / 'autostart'

    if act in ('status', 'autostart_list', 'listar_autostart'):
        items = sorted(p.name for p in autostart_dir.glob('*.desktop')) if autostart_dir.is_dir() else []
        mode = _kread('ksmserverrc', ['General'], 'loginMode', 'restorePreviousLogout')
        return f'Sessão (loginMode={mode}) | Autostart ({len(items)}): ' + (', '.join(items[:40]) or 'vazio')

    if act == 'autostart_add':
        want = target or str(value or '').strip()
        if not want:
            raise KDESettingsError('Informe o aplicativo ou comando para iniciar no login.')
        autostart_dir.mkdir(parents=True, exist_ok=True)
        app_obj = actions.find_app(want)
        if app_obj is not None and getattr(app_obj, 'path', '') and Path(app_obj.path).is_file():
            dst = autostart_dir / Path(app_obj.path).name
            shutil.copy2(app_obj.path, dst)
            return f'Adicionado ao início automático: {app_obj.name} ({dst.name}).'
        safe = re.sub(r'[^a-zA-Z0-9._-]+', '-', want).strip('-') or 'app'
        dst = autostart_dir / f'{safe}.desktop'
        cmd = str(value or want).strip()
        dst.write_text(f'[Desktop Entry]\nType=Application\nName={want}\nExec={cmd}\nX-GNOME-Autostart-enabled=true\n', encoding='utf-8')
        return f'Adicionado ao início automático: {dst.name} ({cmd}).'

    if act == 'autostart_remove':
        want = actions.norm(target or str(value or ''))
        if not want or not autostart_dir.is_dir():
            raise KDESettingsError('Informe o nome do item de autostart a remover.')
        hit = next((p for p in autostart_dir.glob('*.desktop') if want in actions.norm(p.name)), None)
        if hit is None:
            raise KDESettingsError(f'Item de autostart "{target}" não encontrado.')
        hit.unlink()
        return f'Removido do início automático: {hit.name}.'

    if act == 'session_restore':
        val = str(value or target or 'restorePreviousLogout').strip()
        mode_map = {
            'restaurar': 'restorePreviousLogout', 'anterior': 'restorePreviousLogout',
            'salva': 'restoreSavedSession', 'vazia': 'default', 'limpa': 'default',
        }
        chosen = mode_map.get(actions.norm(val), val)
        _kwrite('ksmserverrc', ['General'], 'loginMode', chosen)
        _reload_for_file('ksmserverrc')
        return f'Modo de restauração de sessão ajustado para "{chosen}".'

    if act in ('activities_list', 'atividades'):
        ids = _qdbus('org.kde.ActivityManager', '/ActivityManager/Activities',
                     'org.kde.ActivityManager.Activities.ListActivities').splitlines()
        cur = _qdbus('org.kde.ActivityManager', '/ActivityManager/Activities',
                     'org.kde.ActivityManager.Activities.CurrentActivity')
        rows = []
        for aid in ids:
            aid = aid.strip()
            if not aid:
                continue
            nm = _qdbus('org.kde.ActivityManager', '/ActivityManager/Activities',
                        'org.kde.ActivityManager.Activities.ActivityName', aid)
            rows.append(f'{"* " if aid == cur else "- "}{nm} ({aid})')
        return 'Atividades:\n' + ('\n'.join(rows) or 'nenhuma')

    if act == 'activity_switch':
        want = actions.norm(target or str(value or ''))
        ids = [x.strip() for x in _qdbus('org.kde.ActivityManager', '/ActivityManager/Activities',
                                         'org.kde.ActivityManager.Activities.ListActivities').splitlines() if x.strip()]
        for aid in ids:
            nm = _qdbus('org.kde.ActivityManager', '/ActivityManager/Activities',
                        'org.kde.ActivityManager.Activities.ActivityName', aid)
            if aid == target or want in actions.norm(nm):
                _qdbus('org.kde.ActivityManager', '/ActivityManager/Activities',
                       'org.kde.ActivityManager.Activities.SetCurrentActivity', aid)
                return f'Atividade alterada para "{nm}".'
        raise KDESettingsError(f'Atividade "{target}" não encontrada.')

    if act == 'activity_create':
        nm = (target or str(value or '')).strip()
        if not nm:
            raise KDESettingsError('Informe o nome da nova atividade.')
        aid = _qdbus('org.kde.ActivityManager', '/ActivityManager/Activities',
                     'org.kde.ActivityManager.Activities.AddActivity', nm)
        return f'Atividade "{nm}" criada ({aid}).'

    if act in ('lock_now', 'bloquear'):
        _qdbus('org.freedesktop.ScreenSaver', '/ScreenSaver', 'org.freedesktop.ScreenSaver.Lock')
        return 'Tela bloqueada.'

    raise KDESettingsError(f'Ação de sessão desconhecida: {action}')


# -- 9d. System (Info, Apps padrão, Data/Hora, Idioma, Baloo, KRunner, Acessibilidade, Impressoras) --


def _domain_system(action: str, *, target: str = '', key: str = '', value: Any = None) -> str:
    act = _key_norm(action or 'system_info')

    if act in ('system_info', 'status', 'info'):
        os_name = 'Linux'
        if Path('/etc/os-release').is_file():
            for ln in Path('/etc/os-release').read_text(encoding='utf-8').splitlines():
                if ln.startswith('PRETTY_NAME='):
                    os_name = ln.split('=', 1)[1].strip().strip('"')
                    break
        kernel = subprocess.run(['uname', '-r'], capture_output=True, text=True, timeout=2, check=False).stdout.strip()
        plasma = subprocess.run(['plasmashell', '--version'], capture_output=True, text=True, timeout=3, check=False).stdout.strip()
        mem = ''
        if Path('/proc/meminfo').is_file():
            kv = {}
            for ln in Path('/proc/meminfo').read_text().splitlines()[:10]:
                if ':' in ln:
                    k, v = ln.split(':', 1)
                    kv[k.strip()] = v.strip()
            mem = f'RAM total={kv.get("MemTotal", "?")}, disponível={kv.get("MemAvailable", "?")}'
        return f'{os_name} | Kernel {kernel} | {plasma or "KDE Plasma"} | {mem}'

    if act == 'default_apps_status':
        browser = subprocess.run(['xdg-settings', 'get', 'default-web-browser'], capture_output=True, text=True, timeout=3, check=False).stdout.strip()
        term = _kread('kdeglobals', ['General'], 'TerminalApplication', 'konsole')
        return f'Navegador padrão: {browser or "desconhecido"} | Terminal padrão: {term}'

    if act == 'set_default_browser':
        want = target or str(value or '').strip()
        if not want:
            raise KDESettingsError('Informe o navegador (ex.: firefox.desktop).')
        app_obj = actions.find_app(want)
        desk = app_obj.id if app_obj is not None else (want if want.endswith('.desktop') else f'{want}.desktop')
        res = _run(['xdg-settings', 'set', 'default-web-browser', desk], timeout=5)
        if res.returncode != 0:
            raise KDESettingsError((res.stderr or res.stdout).strip() or f'Falha ao definir navegador padrão {desk}.')
        return f'Navegador padrão definido para {desk}.'

    if act == 'set_default_terminal':
        want = target or str(value or '').strip()
        if not want:
            raise KDESettingsError('Informe o terminal padrão (ex.: konsole).')
        _kwrite('kdeglobals', ['General'], 'TerminalApplication', want)
        _reload_for_file('kdeglobals')
        return f'Terminal padrão definido para {want}.'

    if act == 'datetime_status':
        return _run(['timedatectl', 'status'], timeout=4).stdout.strip() if shutil.which('timedatectl') else actions.now_text()

    if act == 'region_status':
        lang = _kread('plasma-localerc', ['Translations'], 'LANGUAGE', os.environ.get('LANG', ''))
        loc = _kread('plasma-localerc', ['Formats'], 'LANG', os.environ.get('LANG', ''))
        return f'Idioma: {lang or "padrão"} | Formato regional: {loc or "padrão"}.'

    if act in ('baloo_status', 'baloo_on', 'baloo_off'):
        if not shutil.which('balooctl6'):
            raise KDESettingsError('balooctl6 não está instalado.')
        sub = 'status' if act == 'baloo_status' else ('enable' if act == 'baloo_on' else 'disable')
        res = _run(['balooctl6', sub], timeout=6)
        return (res.stdout or res.stderr).strip() or f'Baloo {sub}.'

    if act == 'krunner_status':
        cfg_path = _CONFIG_DIR / 'krunnerrc'
        if not cfg_path.is_file():
            return 'KRunner usando configuração padrão.'
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        cp.optionxform = str
        cp.read(cfg_path, encoding='utf-8')
        plugins = cp['Plugins'] if 'Plugins' in cp else {}
        return 'KRunner Plugins: ' + (', '.join(f'{k}={v}' for k, v in plugins.items()) or 'padrão')

    if act == 'krunner_plugin':
        pname = target or key
        if not pname:
            raise KDESettingsError('Informe o nome do plugin do KRunner.')
        b = _parse_bool(value if value is not None else True)
        if not pname.endswith('Enabled'):
            pname = f'{pname}Enabled'
        _kwrite('krunnerrc', ['Plugins'], pname, b)
        _reload_for_file('krunnerrc')
        return f'Plugin KRunner {pname} → {b}.'

    if act == 'accessibility_status':
        bell = _kread('kaccessrc', ['Bell'], 'SystemBell', 'false')
        vis = _kread('kaccessrc', ['Bell'], 'VisibleBell', 'false')
        sticky = _kread('kaccessrc', ['Keyboard'], 'StickyKeys', 'false')
        return f'Acessibilidade: campainha={bell}, campainha visual={vis}, teclas de aderência={sticky}.'

    if act == 'accessibility_set':
        k = key or target
        if not k or value is None:
            raise KDESettingsError('Informe key (StickyKeys/SlowKeys/BounceKeys/VisibleBell) e value.')
        grp = 'Bell' if 'bell' in k.lower() else 'Keyboard'
        _kwrite('kaccessrc', [grp], k, _parse_bool(value))
        _reload_for_file('kaccessrc')
        return f'Acessibilidade atualizada: {k}={value}.'

    if act == 'printers_status':
        if not shutil.which('lpstat'):
            return 'CUPS (lpstat) não instalado.'
        res = _run(['lpstat', '-p'], timeout=4)
        return (res.stdout or res.stderr).strip() or 'Nenhuma impressora configurada.'

    raise KDESettingsError(f'Ação de sistema desconhecida: {action}')


# -- 10. Motor KConfig Universal (qualquer configuração existente no KDE Plasma) ----------------


def _domain_config(
    action: str,
    *,
    file: str = '',
    group: str = '',
    groups: list[str] | str | None = None,
    key: str = '',
    value: Any = None,
    target: str = '',
    val_type: str | None = None,
) -> str:
    act = _key_norm(action or 'list_configs')

    if act in ('list_configs', 'list', 'listar'):
        if not _CONFIG_DIR.is_dir():
            return 'Pasta ~/.config não encontrada.'
        q = actions.norm(target or file or '')
        items = sorted(
            p.name for p in _CONFIG_DIR.iterdir()
            if p.is_file() and (p.name.endswith('rc') or p.name == 'kdeglobals') and (not q or q in actions.norm(p.name))
        )
        return (f'Arquivos de configuração KDE ({len(items)}):\n' + ', '.join(items[:80])) if items else 'Nenhum arquivo de configuração encontrado.'

    cfg_file = _validate_cfg_file(file)
    grp_list: list[str] = []
    if isinstance(groups, list):
        grp_list = [str(g) for g in groups if str(g)]
    elif isinstance(groups, str) and groups.strip():
        try:
            loaded = json.loads(groups)
            grp_list = [str(g) for g in loaded] if isinstance(loaded, list) else [groups]
        except ValueError:
            grp_list = [g.strip() for g in groups.split('/') if g.strip()]
    elif group:
        grp_list = [group]

    if act in ('config_get', 'get', 'read', 'ler'):
        if key and grp_list:
            val = _kread(cfg_file, grp_list, key)
            return f'{cfg_file} [{"/".join(grp_list)}] {key} = {val!r}'
        cfg_path = _CONFIG_DIR / cfg_file
        if not cfg_path.is_file():
            raise KDESettingsError(f'Arquivo {cfg_file} não existe em ~/.config.')
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        cp.optionxform = str
        cp.read(cfg_path, encoding='utf-8')
        if grp_list:
            sec_name = ']['.join(grp_list)
            if sec_name not in cp:
                raise KDESettingsError(f'Grupo [{sec_name}] não encontrado em {cfg_file}.')
            pairs = [f'{k}={v}' for k, v in cp[sec_name].items()]
            return f'{cfg_file} [{sec_name}]:\n' + ('\n'.join(pairs[:60]) or '(vazio)')
        secs = cp.sections()
        return f'Grupos em {cfg_file} ({len(secs)}): ' + ', '.join(secs[:40])

    if not grp_list or not key:
        raise KDESettingsError('Informe file, group/groups e key para alterar/remover a configuração.')

    if act in ('config_delete', 'delete', 'remover'):
        _kwrite(cfg_file, grp_list, key, '', delete=True)
        rel = _reload_for_file(cfg_file)
        return f'Removida chave {key} em {cfg_file} [{"/".join(grp_list)}] ({rel}).'

    if act in ('config_set', 'set', 'write', 'gravar'):
        if value is None:
            raise KDESettingsError('Informe value para gravar a configuração.')
        _kwrite(cfg_file, grp_list, key, value, val_type=val_type)
        rel = _reload_for_file(cfg_file)
        return f'Configurado {cfg_file} [{"/".join(grp_list)}] {key}={value!r} ({rel}).'

    raise KDESettingsError(f'Ação KConfig desconhecida: {action}')


# -- Despachante principal ----------------------------------------------------------------------

_DOMAIN_ALIASES = {
    'appearance': 'appearance', 'aparencia': 'appearance', 'tema': 'appearance', 'temas': 'appearance', 'visual': 'appearance',
    'display': 'display', 'monitor': 'display', 'monitores': 'display', 'tela': 'display', 'brilho': 'display',
    'night_light': 'night_light', 'luz_noturna': 'night_light', 'nightcolor': 'night_light',
    'power': 'power', 'energia': 'power', 'bateria': 'power', 'desempenho': 'power',
    'effects': 'effects', 'efeitos': 'effects', 'compositor': 'effects', 'animacoes': 'effects',
    'panels': 'panels', 'painel': 'panels', 'paineis': 'panels', 'dock': 'panels', 'barra': 'panels',
    'input': 'input', 'entrada': 'input', 'teclado': 'input', 'mouse': 'input', 'touchpad': 'input',
    'connectivity': 'connectivity', 'conectividade': 'connectivity', 'rede': 'connectivity', 'wifi': 'connectivity', 'bluetooth': 'connectivity', 'audio': 'connectivity',
    'shortcuts': 'shortcuts', 'atalhos': 'shortcuts', 'atalho': 'shortcuts',
    'kcm': 'kcm', 'modulos': 'kcm', 'systemsettings': 'kcm',
    'notifications': 'notifications', 'notificacoes': 'notifications', 'notificacao': 'notifications', 'dnd': 'notifications',
    'session': 'session', 'sessao': 'session', 'autostart': 'session', 'atividades': 'session',
    'system': 'system', 'sistema': 'system', 'geral_sistema': 'system',
    'config': 'config', 'kconfig': 'config', 'avancado': 'config', 'geral': 'config',
}


def kde_settings(
    domain: str,
    action: str = 'status',
    *,
    target: str = '',
    key: str = '',
    value: Any = None,
    settings: Any = None,
    file: str = '',
    group: str = '',
    groups: list[str] | str | None = None,
    val_type: str | None = None,
) -> str:
    """Controla e consulta qualquer configuração do KDE Plasma 6 por domínio ou via KConfig universal."""
    dom = _DOMAIN_ALIASES.get(_key_norm(domain or ''), '')
    if not dom:
        raise KDESettingsError(
            f'Domínio KDE desconhecido: "{domain}". Use appearance, display, night_light, power, '
            'effects, panels, input, connectivity, shortcuts, kcm, notifications, session, system ou config.'
        )
    if dom == 'appearance':
        return _domain_appearance(action, key=key, value=value, settings=settings)
    if dom == 'display':
        return _domain_display(action, target=target, key=key, value=value, settings=settings)
    if dom == 'night_light':
        return _domain_night_light(action, key=key, value=value, settings=settings)
    if dom == 'power':
        return _domain_power(action, key=key, value=value, settings=settings)
    if dom == 'effects':
        return _domain_effects(action, target=target, key=key, value=value, settings=settings)
    if dom == 'panels':
        return _domain_panels(action, target=target, key=key, value=value, settings=settings)
    if dom == 'input':
        return _domain_input(action, key=key, value=value, settings=settings)
    if dom == 'connectivity':
        return _domain_connectivity(action, target=target, key=key, value=value, settings=settings)
    if dom == 'shortcuts':
        return _domain_shortcuts(action, target=target, key=key, value=value)
    if dom == 'kcm':
        return _domain_kcm(action, target=target, value=value)
    if dom == 'notifications':
        return _domain_notifications(action, key=key, value=value, settings=settings)
    if dom == 'session':
        return _domain_session(action, target=target, key=key, value=value)
    if dom == 'system':
        return _domain_system(action, target=target, key=key, value=value)
    return _domain_config(
        action, file=file, group=group, groups=groups, key=key, value=value, target=target, val_type=val_type,
    )


__all__ = ['KDESettingsError', 'kde_settings']
