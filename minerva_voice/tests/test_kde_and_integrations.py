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
    monkeypatch.setattr(zapzap_bridge, 'WA_CACHE_PATH', tmp_path / 'empty_wa_cache.json')
    monkeypatch.setattr(zapzap_bridge, 'KDECONNECT_VCARD_ROOT', tmp_path / 'empty_kc')
    monkeypatch.setattr(zapzap_bridge, 'GDRIVE_VCARD_PATH', tmp_path / 'missing.vcf')
    monkeypatch.setattr(zapzap_bridge, '_is_running', lambda: True)
    monkeypatch.setattr(zapzap_bridge, '_control_available', lambda: False)
    monkeypatch.setattr(zapzap_bridge, '_read_unread_count', lambda: 3)
    zapzap_bridge._VCARD_CACHE['sig'] = None
    zapzap_bridge._VCARD_CACHE['entries'] = []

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

    # Número inválido
    with pytest.raises(zapzap_bridge.ZapZapError):
        zapzap_bridge.build_whatsapp_uri('123')
    # Sem /Control, alvo desconhecido sem telefone falha claramente (sem inventar número)
    with pytest.raises(zapzap_bridge.ZapZapError):
        zapzap_bridge.whatsapp_zapzap('compose_message', contact='Desconhecido', message='Oi')

    assert 'removido' in zapzap_bridge.whatsapp_zapzap('contact_delete', name='João Silva')


def test_zapzap_vcard_parsing_merge_ambiguity_and_groups(monkeypatch, tmp_path):
    # vCard 2.1 com QUOTED-PRINTABLE, quebra suave e múltiplos telefones + vCard 3.0 dobrado
    kc_dir = tmp_path / 'kc' / 'kdeconnect-abc'
    kc_dir.mkdir(parents=True)
    (kc_dir / '1.vcf').write_text(
        'BEGIN:VCARD\r\n'
        'VERSION:2.1\r\n'
        'FN;CHARSET=UTF-8;ENCODING=QUOTED-PRINTABLE:Jo=C3=A3o =\r\n'
        'Conce=C3=A7=C3=A3o\r\n'
        'TEL;HOME:(11) 3333-4444\r\n'
        'TEL;CELL;PREF:(11) 99999-1111\r\n'
        'END:VCARD\r\n',
        encoding='utf-8',
    )
    (kc_dir / '2.vcf').write_text(
        'BEGIN:VCARD\r\nVERSION:2.1\r\nFN:Lucas Souza\r\nTEL;CELL:(11) 98888-0001\r\nEND:VCARD\r\n',
        encoding='utf-8',
    )
    gd_vcf = tmp_path / 'Contatos.vcf'
    gd_vcf.write_text(
        'BEGIN:VCARD\r\nVERSION:3.0\r\n'
        'FN:Lucas \r\n'
        ' Mendes\r\n'
        'ORG:Equipe Alfa\r\n'
        'TEL;TYPE=CELL:(11) 98888-0002\r\n'
        'END:VCARD\r\n'
        'BEGIN:VCARD\r\nVERSION:2.1\r\nFN:Lucas Souza\r\nTEL;CELL:(11) 98888-0001\r\nEND:VCARD\r\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(zapzap_bridge, 'KDECONNECT_VCARD_ROOT', tmp_path / 'kc')
    monkeypatch.setattr(zapzap_bridge, 'GDRIVE_VCARD_PATH', gd_vcf)
    monkeypatch.setattr(zapzap_bridge, 'CONTACTS_PATH', tmp_path / 'whatsapp_contacts.json')
    monkeypatch.setattr(zapzap_bridge, 'WA_CACHE_PATH', tmp_path / 'empty_wa_cache.json')
    zapzap_bridge._VCARD_CACHE['sig'] = None
    zapzap_bridge._VCARD_CACHE['entries'] = []

    synced = zapzap_bridge.load_synced_contacts(force_refresh=True)
    assert len(synced) == 3  # deduplicou Lucas Souza
    joao = next(c for c in synced if 'Conceção' in c['name'])
    # PREF + CELL tem prioridade sobre HOME
    assert joao['phone'] == '5511999991111'
    assert len(joao['phones']) == 2

    # Ambiguidade: dois "Lucas" empatados no primeiro nome
    with pytest.raises(zapzap_bridge.ZapZapError) as excinfo:
        zapzap_bridge.whatsapp_zapzap('open_chat', contact='Lucas')
    assert '0001' in str(excinfo.value) and '0002' in str(excinfo.value)

    # Salvar apelido de grupo (sem telefone!)
    assert 'Grupo favorito' in zapzap_bridge.whatsapp_zapzap(
        'contact_save', name='Família Reunida', aliases='familia, turma', is_group=True, account='1'
    )
    found_grp = zapzap_bridge.whatsapp_zapzap('contacts_search', query='familia')
    assert '[Grupo] Família Reunida' in found_grp


def test_zapzap_dbus_control_groups_multi_account_and_safety(monkeypatch, tmp_path):
    monkeypatch.setattr(zapzap_bridge, 'KDECONNECT_VCARD_ROOT', tmp_path / 'none')
    monkeypatch.setattr(zapzap_bridge, 'GDRIVE_VCARD_PATH', tmp_path / 'none.vcf')
    monkeypatch.setattr(zapzap_bridge, 'CONTACTS_PATH', tmp_path / 'wc.json')
    monkeypatch.setattr(zapzap_bridge, 'WA_CACHE_PATH', tmp_path / 'empty_wa_cache.json')
    monkeypatch.setattr(zapzap_bridge, '_is_running', lambda: True)
    monkeypatch.setattr(zapzap_bridge, '_control_available', lambda: True)
    monkeypatch.setattr(zapzap_bridge, '_read_unread_count', lambda: 4)
    zapzap_bridge._VCARD_CACHE['sig'] = None
    zapzap_bridge._VCARD_CACHE['entries'] = []
    zapzap_bridge._LAST_SEND_TS = 0.0

    calls = []
    scenario = {'mismatch': False}

    def fake_dbus(method, *args, timeout=18.0):
        calls.append((method, args))
        if method == 'ListAccounts':
            return {
                'ok': True,
                'accounts': [
                    {'id': 1, 'name': 'Conta 1', 'enabled': True, 'loaded': True, 'ready': True, 'current': True, 'unread': 1},
                    {'id': 2, 'name': 'Conta 2', 'enabled': True, 'loaded': True, 'ready': True, 'current': False, 'unread': 3},
                ],
            }
        if method == 'SwitchAccount':
            return {'ok': True, 'account_id': int(args[0]), 'name': f'Conta {args[0]}'}
        if method == 'ListChats':
            aid, _q, only_g, _lim = args
            if only_g == 'true':
                return {
                    'ok': True, 'account_id': int(aid), 'account_name': f'Conta {aid}', 'count': 1,
                    'chats': [{'name': f'Grupo Projeto {aid}', 'is_group': True, 'unread': aid == '2', 'unread_count': 3}],
                }
            return {
                'ok': True, 'account_id': int(aid), 'account_name': f'Conta {aid}', 'count': 1,
                'chats': [{'name': f'Chat {aid}', 'is_group': False, 'unread': False, 'unread_count': 0}],
            }
        if method == 'OpenChat':
            aid = args[0]
            if aid == '0':
                return {'ok': False, 'error': 'not_found', 'account_id': 1}
            return {'ok': True, 'account_id': int(aid), 'account_name': f'Conta {aid}', 'header': args[1]}
        if method == 'ComposeOrSend':
            if scenario['mismatch']:
                return {'ok': False, 'error': 'header_mismatch', 'expected': args[1], 'actual': 'Outro Contato'}
            return {
                'ok': True, 'sent': args[4] == 'true', 'verified': True,
                'account_id': int(args[0]) or 1, 'account_name': f'Conta {args[0] or 1}', 'header': args[1],
            }
        return {'ok': False, 'error': 'unknown'}

    monkeypatch.setattr(zapzap_bridge, '_dbus_call', fake_dbus)

    st = zapzap_bridge.whatsapp_zapzap('status')
    assert 'Ponte /Control' in st and 'ativa' in st and 'Conta 2' in st
    assert 'alternada para #2 Conta 2' in zapzap_bridge.whatsapp_zapzap('switch_account', account='Conta 2')

    # Listar grupos em todas as contas ("all")
    grps = zapzap_bridge.whatsapp_zapzap('list_groups', account='all')
    assert 'Grupo Projeto 1' in grps and 'Grupo Projeto 2' in grps

    # Multi-conta fallback ao abrir grupo sem informar conta
    opened = zapzap_bridge.whatsapp_zapzap('open_chat', group='Grupo Projeto 2')
    assert 'Conta 2' in opened and 'Grupo Projeto 2' in opened

    # Envio para grupo verificado + bloqueio anti-spam imediato
    sent = zapzap_bridge.whatsapp_zapzap('send_message', group='Grupo Projeto 1', message='Bom dia, time!', account='1')
    assert 'enviada' in sent and 'confirmado' in sent
    with pytest.raises(zapzap_bridge.ZapZapError) as rate_exc:
        zapzap_bridge.whatsapp_zapzap('send_message', group='Grupo Projeto 1', message='De novo!', account='1')
    assert 'anti-spam' in str(rate_exc.value)

    # Aborto seguro por header_mismatch
    zapzap_bridge._LAST_SEND_TS = 0.0
    scenario['mismatch'] = True
    with pytest.raises(zapzap_bridge.ZapZapError) as mm_exc:
        zapzap_bridge.whatsapp_zapzap('send_message', group='Grupo Projeto 1', message='Teste', account='1')
    assert 'segurança' in str(mm_exc.value) and 'Nenhuma mensagem foi enviada' in str(mm_exc.value)


def test_zapzap_v2_peek_no_view_reply_last_fuzzy_profile_and_settings(monkeypatch, tmp_path):
    monkeypatch.setattr(zapzap_bridge, 'KDECONNECT_VCARD_ROOT', tmp_path / 'none')
    monkeypatch.setattr(zapzap_bridge, 'GDRIVE_VCARD_PATH', tmp_path / 'none.vcf')
    monkeypatch.setattr(zapzap_bridge, 'CONTACTS_PATH', tmp_path / 'wc.json')
    monkeypatch.setattr(zapzap_bridge, 'WA_CACHE_PATH', tmp_path / 'wa_cache.json')
    monkeypatch.setattr(zapzap_bridge, '_is_running', lambda: True)
    monkeypatch.setattr(zapzap_bridge, '_control_available', lambda: True)
    zapzap_bridge._VCARD_CACHE['sig'] = None
    zapzap_bridge._VCARD_CACHE['entries'] = []
    zapzap_bridge._LAST_SEND_TS = 0.0

    # Cache do WhatsApp Web com nomes exatos das duas contas
    (tmp_path / 'wa_cache.json').write_text(json.dumps({
        'entries': [
            {'name': 'Giovanna Matrona', 'kind': 'contact', 'about': 'Oi', 'account': '1'},
            {'name': 'Kyanberu', 'kind': 'contact', 'about': '', 'account': '2'},
        ]
    }), encoding='utf-8')

    # Busca fuzzy tolera pequeno erro de transcrição de voz ("Giovana" -> "Giovanna Matrona")
    fz = zapzap_bridge.whatsapp_zapzap('contacts_search', query='Giovana')
    assert 'Giovanna Matrona' in fz

    called_methods = []

    def fake_dbus(method, *args, timeout=20.0):
        called_methods.append((method, args))
        if method == 'ListAccounts':
            return {
                'ok': True,
                'accounts': [
                    {'id': 1, 'name': 'Conta 1', 'enabled': True, 'loaded': True, 'ready': True, 'current': True, 'unread': 1},
                    {'id': 2, 'name': 'Conta 2', 'enabled': True, 'loaded': True, 'ready': True, 'current': False, 'unread': 1},
                ],
            }
        if method == 'GetNotifications':
            return {
                'ok': True,
                'notifications': [
                    {'id': 7, 'time_str': '14:55', 'account_id': 2, 'sender': '+5511977776666', 'message': 'Oi, consegue me responder?'},
                ],
            }
        if method == 'PeekInbox':
            return {
                'ok': True,
                'account_id': int(args[0]),
                'account_name': f'Conta {args[0]}',
                'unread_only': args[1] == 'true',
                'viewed': False,
                'notifications': (
                    [{'time_str': '14:55', 'sender': '+5511977776666', 'message': 'Oi, consegue me responder?'}]
                    if args[0] == '2' else []
                ),
                'chats': [{'name': 'Contato Teste', 'preview': 'Tudo certo?', 'time': '14:50', 'unread': True, 'unread_count': 1, 'is_group': False}],
            }
        if method == 'ReadChatMessages':
            return {
                'ok': True, 'account_id': 1, 'account_name': 'Conta 1', 'header': 'Giovanna Matrona',
                'messages': [{'from_me': False, 'meta': '[14:50] Giovanna:', 'text': 'Oi!'}],
            }
        if method == 'ComposeOrSend':
            return {'ok': True, 'sent': args[4] == 'true', 'verified': True, 'account_id': int(args[0]) or 2, 'account_name': f'Conta {args[0] or 2}', 'header': args[1]}
        if method == 'ChatAction':
            return {'ok': True, 'action': args[3], 'title': args[1], 'account_id': 1, 'account_name': 'Conta 1'}
        if method == 'GetProfile':
            return {'ok': True, 'account_id': int(args[0]) or 1, 'account_name': f'Conta {args[0] or 1}', 'profile': {'is_business': args[0] == '1', 'thought': 'Online', 'fields': {'Descrição': 'Bio'}}}
        if method == 'UpdateProfile':
            return {'ok': True, 'account_id': int(args[0]) or 1, 'account_name': f'Conta {args[0] or 1}', 'field': args[1], 'value': args[2]}
        if method == 'WhatsAppWebSettings':
            if args[2] == 'get':
                return {'ok': True, 'account_id': 1, 'account_name': 'Conta 1', 'section': args[1], 'items': [{'label': 'Confirmações de leitura', 'type': 'toggle', 'value': True}]}
            if args[2] == 'open':
                return {'ok': True, 'account_id': 1, 'account_name': 'Conta 1', 'opened': True, 'section': args[1]}
            return {'ok': True, 'account_id': 1, 'section': args[1], 'option': args[3], 'value': args[4]}
        if method == 'AppSettings':
            if args[0] == 'get':
                return {'ok': True, 'settings': {'theme': 'dark', 'scale': 100, 'audio_muted': False, 'notifications_enabled': True, 'notification_sound': True, 'respect_dnd': True, 'show_message_preview': True, 'sidebar_visible': True, 'spellcheck_enabled': True, 'webrtc_shield': False, 'accounts': {'1': {'name': 'Conta 1', 'notifications': True}}}}
            return {'ok': True, 'changed': ['audio_muted']}
        return {'ok': False, 'error': 'unknown'}

    monkeypatch.setattr(zapzap_bridge, '_dbus_call', fake_dbus)

    # 1) read_messages com mark_read=False (padrão) NÃO abre nem visualiza!
    out_peek = zapzap_bridge.whatsapp_zapzap('read_messages', account='all')
    assert 'SEM visualizar' in out_peek and 'Tudo certo?' in out_peek and '+5511977776666' in out_peek
    assert not any(m == 'ReadChatMessages' or m == 'OpenChat' for m, _ in called_methods)

    # 2) read_messages com mark_read=True abre explícito
    out_read = zapzap_bridge.whatsapp_zapzap('read_messages', contact='Giovana', mark_read=True)
    assert 'marcada como lida' in out_read and 'Oi!' in out_read

    # 3) reply_last responde último remetente mesmo não cadastrado
    out_rl = zapzap_bridge.whatsapp_zapzap('reply_last', message='Já te respondo!')
    assert 'enviada' in out_rl and '+5511977776666' in out_rl

    # 4) chat_action segura + bloqueio de ação destrutiva sem confirm=True
    assert 'pin' in zapzap_bridge.whatsapp_zapzap('chat_action', contact='Giovanna', subaction='pin')
    with pytest.raises(zapzap_bridge.ZapZapError):
        zapzap_bridge.whatsapp_zapzap('chat_action', contact='Giovanna', subaction='delete_chat')

    # 5) profile_get / profile_set / wa_settings / app_settings
    assert 'WhatsApp Business' in zapzap_bridge.whatsapp_zapzap('profile_get', account='1')
    assert 'atualizado' in zapzap_bridge.whatsapp_zapzap('profile_set', account='2', field='thought', value='Focado!')
    assert 'Confirmações de leitura: ativado' in zapzap_bridge.whatsapp_zapzap('wa_settings', account='1', section='privacidade', subaction='get')
    assert 'ajustada' in zapzap_bridge.whatsapp_zapzap('wa_settings', account='1', section='privacidade', subaction='set', option='Confirmações de leitura', value='off')
    assert 'dark' in zapzap_bridge.whatsapp_zapzap('app_settings', subaction='get')
    assert 'audio_muted' in zapzap_bridge.whatsapp_zapzap('app_settings', subaction='set', settings={'audio_muted': True})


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
    wa_mcp = next(t for t in mcp_res['result']['tools'] if t['name'] == 'whatsapp_zapzap')
    for act in ('switch_account', 'sync_contacts', 'contacts_search', 'peek_messages', 'read_messages', 'reply_last', 'list_chats', 'list_groups', 'chat_action', 'profile_get', 'profile_set', 'wa_settings', 'app_settings', 'send_message'):
        assert act in wa_mcp['inputSchema']['properties']['action']['enum']
    for prop in ('group', 'query', 'is_group', 'limit', 'subaction', 'section', 'field', 'option', 'value', 'duration', 'mark_read', 'confirm', 'settings'):
        assert prop in wa_mcp['inputSchema']['properties']

    assert live.friendly('kde_menu', {'action': 'open_menu'}) == 'Abrindo menu do KDE'
    assert 'WhatsApp' in live.friendly('whatsapp_zapzap', {'action': 'compose_message', 'contact': 'João'})
    assert 'run_batch {"steps"' in live.COMPUTER['description']
    ver_tela = next(t for t in live.SCREEN_TOOLS if t['name'] == 'ver_tela')
    assert {'tela_inteira', 'todas_janelas', 'icones'}.issubset(ver_tela['parameters']['properties'])
    clicar = next(t for t in live.SCREEN_TOOLS if t['name'] == 'clicar')
    assert {'modificadores', 'hover'}.issubset(clicar['parameters']['properties'])
