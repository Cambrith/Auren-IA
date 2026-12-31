"""Testes das expansões: kde_settings (89 KCMs), kde_menu, zapzap_bridge e computer.py."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools/minerva-os-mcp'))

from minerva_voice import actions, computer, kde_menu, kde_settings, live, zapzap_bridge  # noqa: E402
import minerva_os_mcp  # noqa: E402


# -- 1. kde_settings expandido -------------------------------------------------------------------
def test_kde_settings_new_domains_and_aliases(monkeypatch):
    writes = []
    reloads = []
    monkeypatch.setattr(kde_settings, '_kwrite', lambda f, g, k, v, **kw: writes.append((f, g, k, v)))
    monkeypatch.setattr(kde_settings, '_kread', lambda f, g, k, d='': d or 'TopRight')
    monkeypatch.setattr(kde_settings, '_reload_for_file', lambda f: (reloads.append(f) or 'recarregado'))
    monkeypatch.setattr(kde_settings, '_run_foco', lambda flag: {'active': False, 'dbus_inhibited': False})

    # notifications
    assert 'Não Perturbe' in kde_settings.kde_settings('notifications', 'status')
    out_n = kde_settings.kde_settings(
        'notificacoes', 'configure', settings={'popup_position': 'base_direita', 'popup_timeout': 8000}
    )
    assert 'BottomRight' in out_n and '8000ms' in out_n
    assert ('plasmanotifyrc', ['Notifications'], 'PopupPosition', 'BottomRight') in writes
    assert ('plasmanotifyrc', ['Notifications'], 'PopupTimeout', '8000') in writes

    # appearance extended
    out_a = kde_settings.kde_settings(
        'appearance', 'set', settings={'window_decoration': 'Breeze', 'sound_theme': 'ocean', 'splash_screen': 'None'}
    )
    assert 'decoração' in out_a and 'tema sonoro' in out_a
    assert ('kwinrc', ['org.kde.kdecoration2'], 'theme', 'Breeze') in writes
    assert ('kdeglobals', ['Sounds'], 'Theme', 'ocean') in writes
    assert ('ksplashrc', ['KSplash'], 'Theme', 'None') in writes

    # input extended
    out_i = kde_settings.kde_settings(
        'input', 'set', settings={'touchpad_enabled': False, 'left_handed': True, 'numlock': 'ligado', 'keyboard_repeat_rate': 40}
    )
    assert 'touchpad' in out_i and 'canhoto' in out_i
    assert ('kcminputrc', ['Touchpad'], 'Enabled', False) in writes
    assert ('kcminputrc', ['Keyboard'], 'NumLock', '0') in writes
    assert ('kcminputrc', ['Keyboard'], 'RepeatRate', '40') in writes

    # night_light times
    kde_settings.kde_settings('night_light', 'set', settings={'evening_time': '20:00', 'morning_time': '06:30', 'transition_time': 45})
    assert ('kwinrc', ['NightColor'], 'EveningBeginFixed', '20:00') in writes
    assert ('kwinrc', ['NightColor'], 'TransitionTime', '45') in writes

    # effects: screen_edges & tabbox
    kde_settings.kde_settings('effects', 'set', settings={'screen_edges': {'TopLeft': 'Overview'}, 'tabbox': 'thumbnail_grid'})
    assert ('kwinrc', ['ElectricBorders'], 'TopLeft', 'Overview') in writes
    assert ('kwinrc', ['TabBox'], 'LayoutName', 'thumbnail_grid') in writes


def test_kde_settings_kcm_aliases_session_and_system(monkeypatch, tmp_path):
    # KCM search com alias PT-BR
    fake_kcm = SimpleNamespace(
        returncode=0,
        stdout='kcm_sddm - Configurar o gerenciador de login\nkcm_printer_manager - Configure suas impressoras\n',
        stderr='',
    )
    monkeypatch.setattr(kde_settings, '_run', lambda cmd, **kw: fake_kcm)
    assert 'kcm_sddm' in kde_settings.kde_settings('kcm', 'search', target='tela de login')
    assert 'kcm_printer_manager' in kde_settings.kde_settings('kcm', 'search', target='impressoras')

    # Session autostart add/list/remove em diretório temporário
    monkeypatch.setattr(kde_settings, '_CONFIG_DIR', tmp_path)
    monkeypatch.setattr(kde_settings, '_kread', lambda f, g, k, d='': d or 'restorePreviousLogout')
    monkeypatch.setattr(kde_settings.actions, 'find_app', lambda name: None)
    assert 'vazio' in kde_settings.kde_settings('session', 'autostart_list')
    out_add = kde_settings.kde_settings('session', 'autostart_add', target='MeuApp', value='/usr/bin/true')
    assert 'MeuApp.desktop' in out_add
    assert 'MeuApp.desktop' in kde_settings.kde_settings('session', 'autostart_list')
    assert 'Removido' in kde_settings.kde_settings('session', 'autostart_remove', target='MeuApp')

    # System domain
    info = kde_settings.kde_settings('system', 'system_info')
    assert 'Kernel' in info and 'RAM' in info
    monkeypatch.setattr(kde_settings, '_kwrite', lambda *a, **kw: None)
    monkeypatch.setattr(kde_settings, '_reload_for_file', lambda f: 'ok')
    assert 'alacritty' in kde_settings.kde_settings('system', 'set_default_terminal', target='alacritty')


def test_kde_settings_connectivity_advanced_and_shortcuts_components(monkeypatch):
    monkeypatch.setattr(kde_settings, '_run', lambda cmd, **kw: SimpleNamespace(
        returncode=0,
        stdout=(
            'Sink Input #42\n  application.name = "Firefox"\n  Volume: front-left: 32768 /  50%\n  Mute: no\n'
            if cmd[:3] == ['pactl', 'list', 'sink-inputs']
            else 'minha-vpn:wireguard:no\n' if 'connection' in cmd else ''
        ),
        stderr='',
    ))
    monkeypatch.setattr(kde_settings, '_qdbus', lambda *a, **kw: '/component/kwin\n/component/plasmashell\n')
    assert 'Firefox' in kde_settings.kde_settings('connectivity', 'audio_streams')
    assert 'Microfone silenciado' in kde_settings.kde_settings('connectivity', 'mute_mic')
    assert 'minha-vpn' in kde_settings.kde_settings('connectivity', 'vpn_list')
    assert 'plasmashell' in kde_settings.kde_settings('shortcuts', 'components')


# -- 2. kde_menu ---------------------------------------------------------------------------------
def test_kde_menu_parses_categories_actions_favorites_and_launch(monkeypatch, tmp_path):
    apps_dir = tmp_path / 'apps'
    dirs_dir = tmp_path / 'dirs'
    apps_dir.mkdir()
    dirs_dir.mkdir()

    (dirs_dir / 'ai.directory').write_text('[Desktop Entry]\nName=Inteligência Artificial\n', encoding='utf-8')
    (apps_dir / 'claude.desktop').write_text(
        '[Desktop Entry]\nType=Application\nName=Claude\nComment=Assistente de IA\n'
        'Exec=claude %U\nCategories=ArtificialIntelligence;\nActions=NewChat;\n\n'
        '[Desktop Action NewChat]\nName[pt_BR]=Nova Conversa\nExec=claude --new\n',
        encoding='utf-8',
    )
    (apps_dir / 'hidden.desktop').write_text(
        '[Desktop Entry]\nType=Application\nName=Oculto\nNoDisplay=true\nExec=true\n',
        encoding='utf-8',
    )
    menu_xml = tmp_path / 'menu.xml'
    menu_xml.write_text(
        '<Menu><Menu><Name>ArtificialIntelligence</Name><Include><Filename>claude.desktop</Filename></Include></Menu></Menu>',
        encoding='utf-8',
    )
    applets_rc = tmp_path / 'appletsrc'
    applets_rc.write_text('[Containments][1]\nfavorites=applications:claude.desktop\n', encoding='utf-8')

    monkeypatch.setattr(kde_menu, 'DESKTOP_DIRS', (apps_dir,))
    monkeypatch.setattr(kde_menu, 'DIRECTORY_DIRS', (dirs_dir,))
    monkeypatch.setattr(kde_menu, 'USER_MENU_XML', menu_xml)
    monkeypatch.setattr(kde_menu, 'PLASMA_APPLETS_RC', applets_rc)

    cats_out = kde_menu.kde_menu('categories')
    assert 'Inteligência Artificial' in cats_out and '1 apps' in cats_out
    list_out = kde_menu.kde_menu('list_category', category='Inteligência Artificial')
    assert 'Claude' in list_out and 'Oculto' not in list_out
    assert 'Claude' in kde_menu.kde_menu('favorites')
    assert 'Nova Conversa' in kde_menu.kde_menu('search', query='Nova Conversa')
    assert 'NewChat' in kde_menu.kde_menu('actions', app='Claude')

    spawned = []
    monkeypatch.setattr(actions, '_spawn', spawned.append)
    out_act = kde_menu.kde_menu('launch', app='Claude', desktop_action='Nova Conversa')
    assert 'Nova Conversa' in out_act and spawned == [['claude', '--new']]

    dbus_calls = []
    monkeypatch.setattr(kde_menu, '_run_qdbus', lambda *a, **kw: dbus_calls.append(a))
    assert 'alternado' in kde_menu.kde_menu('open_menu')
    assert 'KRunner' in kde_menu.kde_menu('krunner', query='firefox')
    assert any('activateLauncherMenu' in ' '.join(c) for c in dbus_calls)
    assert any('org.kde.krunner.App.query' in ' '.join(c) for c in dbus_calls)


# -- 3. zapzap_bridge ----------------------------------------------------------------------------
def test_zapzap_bridge_status_contacts_and_click_to_chat(monkeypatch, tmp_path):
    db_path = tmp_path / 'zapzap.db'
    con = sqlite3.connect(db_path)
    con.execute('CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, enable INTEGER)')
    con.execute("INSERT INTO users VALUES (1, 'Pessoal', 1), (2, 'Trabalho', 1)")
    con.commit()
    con.close()

    fake_bin = tmp_path / 'whatsapp'
    fake_bin.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    fake_bin.chmod(0o755)
    contacts_path = tmp_path / 'whatsapp_contacts.json'

    monkeypatch.setattr(zapzap_bridge, 'ZAPZAP_DB', db_path)
    monkeypatch.setattr(zapzap_bridge, 'ZAPZAP_BIN', fake_bin)
    monkeypatch.setattr(zapzap_bridge, 'CONTACTS_PATH', contacts_path)
    monkeypatch.setattr(zapzap_bridge, '_is_running', lambda: True)
    monkeypatch.setattr(zapzap_bridge, '_read_unread_count', lambda: 3)

    st = zapzap_bridge.whatsapp_zapzap('status')
    assert 'em execução' in st and '3' in st and 'Pessoal' in st and 'Trabalho' in st

    # CRUD agenda local + normalização BR E.164
    assert '5511988887777' in zapzap_bridge.whatsapp_zapzap(
        'contact_save', name='João Silva', phone='(11) 98888-7777', aliases='joao, irmao', account='1'
    )
    assert 'João Silva' in zapzap_bridge.whatsapp_zapzap('contacts_list')

    uri = zapzap_bridge.build_whatsapp_uri('(11) 98888-7777', 'Oi, tudo bem?')
    assert uri.startswith('whatsapp://send?phone=5511988887777&text=Oi%2C%20tudo%20bem%3F')

    launched = []
    monkeypatch.setattr(zapzap_bridge.subprocess, 'Popen', lambda cmd, **kw: launched.append(cmd))
    out_msg = zapzap_bridge.whatsapp_zapzap('compose_message', contact='irmao', message='Cheguei em casa!')
    assert 'João Silva' in out_msg and '5511988887777' in out_msg
    assert launched and launched[0][0] == str(fake_bin) and 'whatsapp://send?phone=5511988887777&text=' in launched[0][1]

    # Número inválido e contato desconhecido
    with pytest.raises(zapzap_bridge.ZapZapError):
        zapzap_bridge.build_whatsapp_uri('123')
    with pytest.raises(zapzap_bridge.ZapZapError):
        zapzap_bridge.whatsapp_zapzap('compose_message', contact='Desconhecido', message='Oi')

    assert 'removido' in zapzap_bridge.whatsapp_zapzap('contact_delete', name='João Silva')


# -- 4. computer.py (auditoria 30/12 + notes.md) -------------------------------------------------
def test_computer_use_respects_audit_rules_window_capture_and_verified_fill(monkeypatch):
    c = computer.ComputerUse()
    seen_calls = []

    async def fake_rpc(method, params, timeout=60):
        name = params.get('name')
        args = params.get('arguments') or {}
        seen_calls.append((name, dict(args)))
        if name == 'focused_window':
            return {'content': [{'type': 'text', 'text': json.dumps({'focused_window': {'window_id': 'w1', 'title': 'Kate', 'app_id': 'org.kde.kate'}})}]}
        if name == 'list_windows':
            return {'content': [{'type': 'text', 'text': json.dumps({'windows': [{'window_id': 'w1', 'title': 'Kate', 'app_id': 'org.kde.kate'}]})}]}
        if name == 'screenshot':
            return {'content': [{'type': 'image', 'data': 'AA=='}, {'type': 'text', 'text': 'ok'}]}
        if name == 'screenshot_windows':
            return {'content': [{'type': 'image', 'data': 'AA=='}, {'type': 'text', 'text': '1 janela'}]}
        if name == 'get_app_state':
            return {'content': [{'type': 'text', 'text': json.dumps({'snapshot_id': 's1', 'accessibility_tree': []})}]}
        if name == 'find_text':
            return {'content': [{'type': 'text', 'text': json.dumps({'lines': [], 'icons': [{'center_x': 50, 'center_y': 60, 'width': 24, 'height': 24}]})}]}
        if name == 'set_value':
            return {'content': [{'type': 'text', 'text': json.dumps({'ok': True, 'verified': False})}]}
        return {'content': [{'type': 'text', 'text': json.dumps({'ok': True})}]}

    c.proc = SimpleNamespace(returncode=None)
    c._rpc = fake_rpc

    async def go():
        # 1) delivery="background" removido e run_batch actions→steps normalizado
        await c.call('click', {'x': 10, 'y': 20, 'delivery': 'background'})
        await c.call('run_batch', {'actions': [{'tool': 'click', 'arguments': {'x': 1, 'y': 2}}]})
        # 2) look usa captura window-targeted sem raise_window e repassa icons=True
        txt, imgs = await c.look(icons=True)
        assert imgs and 'Ícones sem rótulo' in txt
        # 3) all_windows chama screenshot_windows
        txt_all, _ = await c.look(all_windows=True)
        assert 'todas as janelas' in txt_all
        # 4) _fill só aceita verified=True
        c._snapshot = 's1'
        assert await c._fill(1, 'teste') is False
        # 5) hover usa mouse_move
        out_hover = await c.click(x=30, y=40, hover=True)
        assert 'Passei o cursor' in out_hover

    asyncio.run(go())

    click_args = next(a for n, a in seen_calls if n == 'click')
    assert 'delivery' not in click_args
    batch_args = next(a for n, a in seen_calls if n == 'run_batch')
    assert 'steps' in batch_args and 'actions' not in batch_args
    shot_args = next(a for n, a in seen_calls if n == 'screenshot')
    assert shot_args.get('window_id') == 'w1' and shot_args.get('raise_window') is False
    ft_args = next(a for n, a in seen_calls if n == 'find_text')
    assert ft_args.get('icons') is True
    assert any(n == 'screenshot_windows' for n, _ in seen_calls)
    assert any(n == 'mouse_move' for n, _ in seen_calls)


# -- 5. Integração actions.py, minerva_os_mcp.py e live.py ---------------------------------------
def test_new_tools_exposed_in_actions_mcp_and_live():
    names = {d['name'] for d in actions.TOOL_DECLARATIONS}
    assert {'kde_settings', 'kde_menu', 'whatsapp_zapzap'}.issubset(names)

    kde_decl = next(d for d in actions.TOOL_DECLARATIONS if d['name'] == 'kde_settings')
    for dom in ('notifications', 'session', 'system'):
        assert dom in kde_decl['parameters']['properties']['domain']['enum']

    mcp_res = minerva_os_mcp.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
    mcp_names = {t['name'] for t in mcp_res['result']['tools']}
    assert {'kde_settings', 'kde_menu', 'whatsapp_zapzap'}.issubset(mcp_names)

    assert live.friendly('kde_menu', {'action': 'open_menu'}) == 'Abrindo menu do KDE'
    assert 'WhatsApp' in live.friendly('whatsapp_zapzap', {'action': 'compose_message', 'contact': 'João'})
    assert 'run_batch {"steps"' in live.COMPUTER['description']
    ver_tela = next(t for t in live.SCREEN_TOOLS if t['name'] == 'ver_tela')
    assert {'tela_inteira', 'todas_janelas', 'icones'}.issubset(ver_tela['parameters']['properties'])
    clicar = next(t for t in live.SCREEN_TOOLS if t['name'] == 'clicar')
    assert {'modificadores', 'hover'}.issubset(clicar['parameters']['properties'])
