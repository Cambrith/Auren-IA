"""Integração profissional e respeitosa com o ZapZap / WhatsApp instalado no sistema.

Diretrizes de conformidade (WhatsApp / Meta):
- Não faz engenharia reversa do protocolo (sem baileys/whatsmeow) nem extrai cookies/sessões.
- Não faz envio em massa nem automação não solicitada (1 destinatário por pedido explícito,
  cooldown anti-spam e verificação estrita do cabeçalho antes de enviar).
- Contatos automáticos com números vêm das fontes locais reais do usuário:
  1. `~/.local/share/kpeoplevcard/kdeconnect-*/*.vcf` (sincronizado do celular via KDE Connect)
  2. `~/GoogleDrive/Contatos.vcf` (backup vCard)
  3. `~/.config/minerva/whatsapp_contacts.json` (apelidos, sobrescritas e grupos favoritos)
- Controles de conta, listagem de conversas/grupos e envio para contatos ou grupos passam
  pela ponte D-Bus local `br.cambrith.WhatsAppControl` (`/Control`) do próprio wrapper
  `~/.local/bin/whatsapp`, com fallback seguro para o esquema oficial Click-to-Chat
  (`whatsapp://send?phone=...&text=...`).
- Suporte opcional à Meta WhatsApp Cloud API oficial quando `allow_cloud_api=True`
  e `MINERVA_WHATSAPP_CLOUD_TOKEN` + `MINERVA_WHATSAPP_PHONE_ID` estiverem no ambiente.
"""

from __future__ import annotations

import json
import os
import quopri
import re
import shutil
import sqlite3
import subprocess
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ZAPZAP_BIN = Path.home() / '.local/bin/whatsapp'
ZAPZAP_DB = Path.home() / '.local/share/WhatsApp/db/zapzap.db'
CONTACTS_PATH = Path.home() / '.config/minerva/whatsapp_contacts.json'
KDECONNECT_VCARD_ROOT = Path.home() / '.local/share/kpeoplevcard'
GDRIVE_VCARD_PATH = Path.home() / 'GoogleDrive/Contatos.vcf'

DBUS_SERVICE = 'br.cambrith.WhatsAppBadge'
DBUS_BADGE_PATH = '/Badge'
DBUS_BADGE_IFACE = 'br.cambrith.WhatsAppBadge'
DBUS_CTRL_PATH = '/Control'
DBUS_CTRL_IFACE = 'br.cambrith.WhatsAppControl'

SEND_COOLDOWN_S = 2.5
MAX_MESSAGE_LEN = 2000

_LAST_SEND_TS: float = 0.0
_VCARD_CACHE: dict[str, Any] = {'sig': None, 'entries': []}


class ZapZapError(Exception):
    pass


def _norm(text: str) -> str:
    text = unicodedata.normalize('NFKD', str(text or '').lower())
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return ' '.join(re.findall(r'[a-z0-9]+', text))


def _normalize_phone(raw: str, default_cc: str = '55') -> str:
    digits = re.sub(r'\D+', '', str(raw or ''))
    if not digits:
        raise ZapZapError('Número de telefone inválido ou vazio.')
    if digits.startswith('00'):
        digits = digits[2:]
    if len(digits) in (10, 11) and default_cc and not digits.startswith(default_cc):
        digits = default_cc + digits
    if not 10 <= len(digits) <= 15:
        raise ZapZapError(f'Número de telefone fora do padrão E.164 (10–15 dígitos): {raw!r}.')
    return digits


def _try_normalize_phone(raw: str) -> str | None:
    try:
        return _normalize_phone(raw)
    except ZapZapError:
        return None


def _mask_phone_tail(phone_e164: str) -> str:
    digits = re.sub(r'\D+', '', str(phone_e164 or ''))
    if len(digits) <= 4:
        return digits
    return f'…{digits[-4:]}'


def build_whatsapp_uri(phone: str, message: str = '') -> str:
    """Constrói o deep link oficial Click-to-Chat `whatsapp://send?phone=...&text=...`."""
    digits = _normalize_phone(phone)
    params = {'phone': digits}
    clean_msg = str(message or '').strip()
    if clean_msg:
        params['text'] = clean_msg
    return 'whatsapp://send?' + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


# -- Parser vCard (2.1 / 3.0 / 4.0) ---------------------------------------------------------


def _unfold_vcard_lines(raw: str) -> list[str]:
    """Desdobra linhas RFC (continuação com espaço/tab) e quebras suaves QUOTED-PRINTABLE (`=`)."""
    raw = raw.replace('\r\n', '\n').replace('\r', '\n')
    raw_lines = raw.split('\n')
    out: list[str] = []
    i = 0
    while i < len(raw_lines):
        line = raw_lines[i]
        # Continuação padrão vCard 3.0/4.0 (espaço ou tab inicial)
        while i + 1 < len(raw_lines) and raw_lines[i + 1].startswith((' ', '\t')):
            i += 1
            line += raw_lines[i][1:]
        # Quebra suave QUOTED-PRINTABLE vCard 2.1 (linha termina em `=` e o campo declara QP)
        head_upper = line.split(':', 1)[0].upper() if ':' in line else ''
        if 'QUOTED-PRINTABLE' in head_upper:
            while line.endswith('=') and i + 1 < len(raw_lines):
                i += 1
                next_line = raw_lines[i]
                line = line[:-1] + next_line
        out.append(line)
        i += 1
    return out


def _decode_vcard_value(params: str, value: str) -> str:
    """Decodifica valor vCard suportando QUOTED-PRINTABLE, CHARSET e escapes básicos."""
    p_upper = params.upper()
    if 'ENCODING=QUOTED-PRINTABLE' in p_upper or ';QUOTED-PRINTABLE' in p_upper:
        m_cs = re.search(r'CHARSET=([^;:\s]+)', p_upper)
        charset = (m_cs.group(1).strip().lower() if m_cs else 'utf-8')
        try:
            decoded_bytes = quopri.decodestring(value.encode('latin-1', errors='replace'))
            return decoded_bytes.decode(charset, errors='replace').strip()
        except (LookupError, ValueError):
            return value.strip()
    # Escapes comuns vCard 3.0/4.0
    value = value.replace('\\n', ' ').replace('\\N', ' ').replace('\\,', ',').replace('\\;', ';')
    return value.strip()


def _tel_label(params: str) -> str:
    p = params.upper()
    if 'CELL' in p or 'CELULAR' in p or 'MOBILE' in p:
        return 'Celular'
    if 'WORK' in p or 'TRABALHO' in p:
        return 'Trabalho'
    if 'HOME' in p or 'CASA' in p:
        return 'Casa'
    m_x = re.search(r';X-([^;:]+)', params, re.IGNORECASE)
    if m_x:
        return m_x.group(1).strip().title()
    return 'Telefone'


def _tel_priority(params: str, label: str) -> int:
    p = params.upper()
    score = 0
    if 'PREF' in p:
        score += 10
    if label == 'Celular':
        score += 5
    elif label == 'Trabalho':
        score += 2
    return score


def parse_vcard_text(text: str, source: str = 'vcard') -> list[dict[str, Any]]:
    """Extrai contatos com nomes e telefones normalizados de um texto vCard 2.1/3.0/4.0."""
    entries: list[dict[str, Any]] = []
    lines = _unfold_vcard_lines(text)
    in_card = False
    fn = ''
    n_fallback = ''
    org = ''
    phones: list[tuple[int, dict[str, str]]] = []

    def _flush() -> None:
        nonlocal fn, n_fallback, org, phones
        name = (fn or n_fallback or org).strip()
        if name and phones:
            # Ordena por prioridade (PREF/Celular primeiro) e deduplica números mantendo ordem
            phones_sorted = sorted(phones, key=lambda item: -item[0])
            seen_nums: set[str] = set()
            unique_phones: list[dict[str, str]] = []
            for _prio, info in phones_sorted:
                num = info['number']
                if num in seen_nums:
                    continue
                seen_nums.add(num)
                unique_phones.append(info)
            if unique_phones:
                entries.append({
                    'name': name,
                    'phone': unique_phones[0]['number'],
                    'phones': unique_phones,
                    'aliases': [org] if (org and _norm(org) != _norm(name)) else [],
                    'org': org,
                    'kind': 'contact',
                    'source': source,
                })
        fn = ''
        n_fallback = ''
        org = ''
        phones = []

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper == 'BEGIN:VCARD':
            in_card = True
            fn = ''
            n_fallback = ''
            org = ''
            phones = []
            continue
        if upper == 'END:VCARD':
            if in_card:
                _flush()
            in_card = False
            continue
        if not in_card or ':' not in stripped:
            continue

        left, raw_val = stripped.split(':', 1)
        # Remove agrupamento opcional (ex.: item1.TEL;...)
        if '.' in left.split(';', 1)[0]:
            left = left.split('.', 1)[1]
        parts = left.split(';', 1)
        field = parts[0].strip().upper()
        params = parts[1] if len(parts) > 1 else ''

        if field == 'FN':
            val = _decode_vcard_value(params, raw_val)
            if val:
                fn = val
        elif field == 'N' and not n_fallback:
            decoded_n = _decode_vcard_value(params, raw_val)
            comps = [c.strip() for c in decoded_n.split(';')]
            # Ordem vCard: Family;Given;Middle;Prefix;Suffix
            given = comps[1] if len(comps) > 1 else ''
            family = comps[0] if len(comps) > 0 else ''
            middle = comps[2] if len(comps) > 2 else ''
            candidate = ' '.join(x for x in (given, middle, family) if x).strip()
            if candidate:
                n_fallback = candidate
        elif field == 'ORG' and not org:
            decoded_org = _decode_vcard_value(params, raw_val)
            org = decoded_org.replace(';', ' ').strip()
        elif field == 'TEL':
            raw_tel = _decode_vcard_value(params, raw_val)
            norm_p = _try_normalize_phone(raw_tel)
            if norm_p:
                label = _tel_label(params)
                prio = _tel_priority(params, label)
                phones.append((prio, {'number': norm_p, 'label': label}))

    return entries


def _vcard_sources_sig() -> tuple[Any, ...]:
    sig_parts: list[Any] = []
    if KDECONNECT_VCARD_ROOT.is_dir():
        for d in sorted(KDECONNECT_VCARD_ROOT.glob('kdeconnect-*')):
            if not d.is_dir():
                continue
            try:
                st = d.stat()
                files = sorted(d.glob('*.vcf'))
                newest = max((f.stat().st_mtime_ns for f in files), default=0)
                sig_parts.append((str(d), st.st_mtime_ns, len(files), newest))
            except OSError:
                continue
    if GDRIVE_VCARD_PATH.is_file():
        try:
            st = GDRIVE_VCARD_PATH.stat()
            sig_parts.append((str(GDRIVE_VCARD_PATH), st.st_mtime_ns, st.st_size))
        except OSError:
            pass
    return tuple(sig_parts)


def load_synced_contacts(force_refresh: bool = False) -> list[dict[str, Any]]:
    """Carrega contatos reais dos vCards locais (KDE Connect + Google Drive) com cache por mtime."""
    sig = _vcard_sources_sig()
    if not force_refresh and _VCARD_CACHE.get('sig') == sig:
        return [dict(c) for c in _VCARD_CACHE['entries']]

    raw_entries: list[dict[str, Any]] = []
    # 1) Fonte primária viva: KDE Connect
    if KDECONNECT_VCARD_ROOT.is_dir():
        for d in sorted(KDECONNECT_VCARD_ROOT.glob('kdeconnect-*')):
            if not d.is_dir():
                continue
            for vcf in sorted(d.glob('*.vcf')):
                try:
                    raw_entries.extend(parse_vcard_text(vcf.read_text(encoding='utf-8', errors='replace'), source='kdeconnect'))
                except OSError:
                    continue

    # 2) Fonte secundária: backup Google Drive
    if GDRIVE_VCARD_PATH.is_file():
        try:
            raw_entries.extend(parse_vcard_text(GDRIVE_VCARD_PATH.read_text(encoding='utf-8', errors='replace'), source='gdrive'))
        except OSError:
            pass

    # Deduplicação por (nome normalizado + telefone) e mesclagem de números repetidos do mesmo nome
    by_name: dict[str, dict[str, Any]] = {}
    seen_phone_to_name: dict[str, str] = {}
    for entry in raw_entries:
        nn = _norm(entry['name'])
        if not nn:
            continue
        primary_p = entry['phone']
        existing = by_name.get(nn)
        if existing is None and primary_p in seen_phone_to_name:
            # Mesmo telefone já carregado (ex.: KDE Connect + backup Google Drive com variação leve)
            continue
        if existing is None:
            copied = {
                'name': entry['name'],
                'phone': primary_p,
                'phones': list(entry['phones']),
                'aliases': list(entry.get('aliases') or []),
                'org': entry.get('org', ''),
                'kind': 'contact',
                'source': entry['source'],
            }
            by_name[nn] = copied
            for ph in copied['phones']:
                seen_phone_to_name.setdefault(ph['number'], nn)
        else:
            known_nums = {ph['number'] for ph in existing['phones']}
            for ph in entry['phones']:
                if ph['number'] not in known_nums:
                    existing['phones'].append(ph)
                    known_nums.add(ph['number'])
                    seen_phone_to_name.setdefault(ph['number'], nn)
            for al in entry.get('aliases') or []:
                if al and _norm(al) not in {_norm(a) for a in existing['aliases']}:
                    existing['aliases'].append(al)

    merged = sorted(by_name.values(), key=lambda x: _norm(x['name']))
    _VCARD_CACHE['sig'] = sig
    _VCARD_CACHE['entries'] = merged
    return [dict(c) for c in merged]


def _load_local_overrides() -> list[dict[str, Any]]:
    if not CONTACTS_PATH.is_file():
        return []
    try:
        data = json.loads(CONTACTS_PATH.read_text(encoding='utf-8'))
        if isinstance(data, list):
            out = []
            for c in data:
                if not isinstance(c, dict) or not c.get('name'):
                    continue
                kind = str(c.get('kind') or 'contact').lower()
                if kind == 'group' or c.get('phone'):
                    out.append(c)
            return out
    except (OSError, ValueError):
        pass
    return []


def _save_local_overrides(contacts: list[dict[str, Any]]) -> None:
    CONTACTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONTACTS_PATH.write_text(json.dumps(contacts, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    try:
        os.chmod(CONTACTS_PATH, 0o600)
    except OSError:
        pass


def load_all_contacts(force_refresh: bool = False) -> list[dict[str, Any]]:
    """Unifica vCards sincronizados + sobrescritas/apelidos/grupos salvos no JSON local."""
    synced = load_synced_contacts(force_refresh=force_refresh)
    overrides = _load_local_overrides()
    by_key: dict[tuple[str, str], dict[str, Any]] = {}

    for c in synced:
        by_key[('contact', _norm(c['name']))] = dict(c)

    for ov in overrides:
        kind = 'group' if str(ov.get('kind') or '').lower() == 'group' else 'contact'
        key = (kind, _norm(ov['name']))
        if kind == 'group':
            by_key[key] = {
                'name': str(ov['name']).strip(),
                'phone': '',
                'phones': [],
                'aliases': _parse_aliases(ov.get('aliases')),
                'account': str(ov.get('account') or '').strip(),
                'kind': 'group',
                'source': 'local',
            }
            continue
        norm_p = _try_normalize_phone(str(ov.get('phone') or ''))
        if not norm_p:
            continue
        base = by_key.get(key)
        ov_aliases = _parse_aliases(ov.get('aliases'))
        if base is not None:
            merged_aliases = list(base.get('aliases') or [])
            for a in ov_aliases:
                if _norm(a) not in {_norm(x) for x in merged_aliases}:
                    merged_aliases.append(a)
            phones = list(base.get('phones') or [])
            if norm_p not in {ph['number'] for ph in phones}:
                phones.insert(0, {'number': norm_p, 'label': 'Salvo'})
            base['phone'] = norm_p
            base['phones'] = phones
            base['aliases'] = merged_aliases
            base['source'] = 'local+sync'
            if ov.get('account'):
                base['account'] = str(ov['account']).strip()
        else:
            by_key[key] = {
                'name': str(ov['name']).strip(),
                'phone': norm_p,
                'phones': [{'number': norm_p, 'label': 'Salvo'}],
                'aliases': ov_aliases,
                'account': str(ov.get('account') or '').strip(),
                'kind': 'contact',
                'source': 'local',
            }

    return sorted(by_key.values(), key=lambda x: (0 if x.get('kind') == 'group' else 1, _norm(x['name'])))


def sync_kdeconnect_contacts() -> tuple[bool, str]:
    """Solicita sincronização imediata de contatos via KDE Connect (se celular online)."""
    if not shutil.which('qdbus6'):
        return False, 'qdbus6 não encontrado'
    try:
        res_devs = subprocess.run(
            ['qdbus6', 'org.kde.kdeconnect', '/modules/kdeconnect', 'org.kde.kdeconnect.daemon.devices', 'true', 'true'],
            capture_output=True, text=True, timeout=3.0, check=False,
        )
        if res_devs.returncode != 0 or not res_devs.stdout.strip():
            return False, 'nenhum celular KDE Connect online no momento'
        devs = [d.strip() for d in res_devs.stdout.splitlines() if d.strip()]
        triggered = 0
        for dev in devs:
            r = subprocess.run(
                [
                    'qdbus6', 'org.kde.kdeconnect',
                    f'/modules/kdeconnect/devices/{dev}/contacts',
                    'org.kde.kdeconnect.device.contacts.synchronizeRemoteWithLocal',
                ],
                capture_output=True, text=True, timeout=4.0, check=False,
            )
            if r.returncode == 0:
                triggered += 1
        if triggered:
            time.sleep(0.8)
            return True, f'sincronização solicitada a {triggered} dispositivo(s) KDE Connect'
        return False, 'plugin de contatos indisponível no dispositivo conectado'
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f'falha ao contatar KDE Connect ({type(exc).__name__})'


# -- Busca inteligente e resolução com segurança contra ambiguidade -------------------------


def _match_score(query_norm: str, entry: dict[str, Any]) -> int:
    qtok = query_norm.split()
    names = [entry.get('name', ''), *(entry.get('aliases') or [])]
    best = 0
    for raw_n in names:
        nn = _norm(raw_n)
        if not nn:
            continue
        if nn == query_norm:
            return 100
        parts = nn.split()
        if parts and len(qtok) == 1 and parts[0] == query_norm:
            best = max(best, 85)
        elif nn.startswith(query_norm):
            best = max(best, 75)
        elif qtok and all(t in parts for t in qtok):
            best = max(best, 65)
        elif qtok and all(t in nn for t in qtok):
            best = max(best, 55)
        elif query_norm in nn:
            best = max(best, 45)
    return best


def search_contacts(
    query: str,
    contacts: list[dict[str, Any]] | None = None,
    *,
    kind: str | None = None,
) -> list[tuple[int, dict[str, Any]]]:
    pool = contacts if contacts is not None else load_all_contacts()
    if kind:
        pool = [c for c in pool if c.get('kind', 'contact') == kind]
    qn = _norm(query)
    if not qn:
        return [(0, c) for c in pool]
    scored: list[tuple[int, dict[str, Any]]] = []
    for c in pool:
        sc = _match_score(qn, c)
        if sc > 0:
            scored.append((sc, c))
    scored.sort(key=lambda item: (-item[0], _norm(item[1]['name'])))
    return scored


def _resolve_contact_strict(query: str, contacts: list[dict[str, Any]], *, kind: str | None = None) -> dict[str, Any] | None:
    """Resolve exatamente um contato/grupo. Levanta ZapZapError se houver ambiguidade."""
    matches = search_contacts(query, contacts, kind=kind)
    if not matches:
        return None
    top_score = matches[0][0]
    best = [c for sc, c in matches if sc == top_score]
    if top_score == 100 and len(best) == 1:
        return best[0]
    if len(best) > 1:
        opts = []
        for c in best[:6]:
            if c.get('kind') == 'group':
                opts.append(f'{c["name"]} (grupo)')
            else:
                opts.append(f'{c["name"]} ({_mask_phone_tail(c.get("phone", ""))})')
        raise ZapZapError(
            f'Encontrei {len(best)} correspondências para "{query}": ' + ', '.join(opts) + '. '
            'Confirme qual deles você quer usar.'
        )
    return best[0]


# -- Camada D-Bus local (/Badge e /Control) ------------------------------------------------


def _read_accounts_db() -> list[dict[str, Any]]:
    if not ZAPZAP_DB.is_file():
        return []
    try:
        con = sqlite3.connect(f'file:{ZAPZAP_DB}?mode=ro', uri=True, timeout=2)
    except sqlite3.Error:
        return []
    try:
        rows = con.execute('SELECT id, name, enable FROM users ORDER BY id').fetchall()
        return [
            {'id': int(r[0]), 'name': str(r[1] or '').strip() or f'Conta {r[0]}', 'enabled': bool(r[2])}
            for r in rows
        ]
    except sqlite3.Error:
        return []
    finally:
        con.close()


def _read_unread_count() -> int | None:
    if not shutil.which('qdbus6'):
        return None
    try:
        res = subprocess.run(
            ['qdbus6', DBUS_SERVICE, DBUS_BADGE_PATH, f'{DBUS_BADGE_IFACE}.Count'],
            capture_output=True, text=True, timeout=2.0, check=False,
        )
        if res.returncode == 0 and res.stdout.strip().isdigit():
            return int(res.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _is_running() -> bool:
    if not shutil.which('pgrep'):
        return False
    try:
        res = subprocess.run(
            ['pgrep', '-f', '/.local/bin/whatsapp'],
            capture_output=True, timeout=2.0, check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _control_available() -> bool:
    if not shutil.which('qdbus6'):
        return False
    try:
        res = subprocess.run(
            ['qdbus6', DBUS_SERVICE, DBUS_CTRL_PATH, f'{DBUS_CTRL_IFACE}.Ping'],
            capture_output=True, text=True, timeout=2.0, check=False,
        )
        return res.returncode == 0 and res.stdout.strip() == 'ok'
    except (OSError, subprocess.SubprocessError):
        return False


def _dbus_call(method: str, *args: str, timeout: float = 18.0) -> dict[str, Any]:
    if not shutil.which('qdbus6'):
        return {'ok': False, 'error': 'qdbus6_missing'}
    cmd = ['qdbus6', DBUS_SERVICE, DBUS_CTRL_PATH, f'{DBUS_CTRL_IFACE}.{method}', *[str(a) for a in args]]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return {'ok': False, 'error': 'dbus_timeout'}
    except (OSError, subprocess.SubprocessError) as exc:
        return {'ok': False, 'error': f'dbus_error:{type(exc).__name__}'}
    if res.returncode != 0:
        return {'ok': False, 'error': (res.stderr or 'dbus_failed').strip()}
    raw = res.stdout.strip()
    if raw.startswith('{'):
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except ValueError:
            pass
    return {'ok': False, 'error': 'invalid_dbus_json', 'raw': raw[:200]}


def _list_accounts_live() -> list[dict[str, Any]]:
    data = _dbus_call('ListAccounts', timeout=5.0)
    if data.get('ok') and isinstance(data.get('accounts'), list):
        return data['accounts']
    return _read_accounts_db()


def _resolve_account_id(account: str, accounts: list[dict[str, Any]] | None = None) -> int:
    raw = str(account or '').strip()
    if not raw:
        return 0
    nr = _norm(raw)
    if nr in ('all', 'todas', 'todos', 'ambas'):
        return -1
    if raw.isdigit():
        return int(raw)
    m = re.search(r'\b(\d+)\b', nr)
    if m and nr.startswith(('conta', 'account', 'perfil')):
        return int(m.group(1))
    pool = accounts if accounts is not None else _list_accounts_live()
    for a in pool:
        if _norm(a.get('name', '')) == nr:
            return int(a['id'])
    for a in pool:
        if nr in _norm(a.get('name', '')):
            return int(a['id'])
    raise ZapZapError(f'Conta "{account}" não encontrada no ZapZap.')


def _format_accounts(accounts: list[dict[str, Any]]) -> str:
    if not accounts:
        return 'nenhuma conta encontrada'
    parts = []
    for a in accounts:
        flags = []
        if not a.get('enabled', True):
            flags.append('inativa')
        else:
            if a.get('current'):
                flags.append('atual')
            if 'ready' in a:
                flags.append('pronta' if a.get('ready') else 'carregando')
            elif a.get('enabled'):
                flags.append('ativa')
        unread = int(a.get('unread') or 0)
        if unread > 0:
            flags.append(f'{unread} não lida(s)')
        parts.append(f'#{a["id"]} {a["name"]} ({", ".join(flags)})')
    return ', '.join(parts)


# -- Click-to-Chat e Cloud API oficial ------------------------------------------------------


def _dispatch_uri(uri: str) -> None:
    if ZAPZAP_BIN.is_file() and os.access(ZAPZAP_BIN, os.X_OK):
        subprocess.Popen(
            [str(ZAPZAP_BIN), uri],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return
    if shutil.which('xdg-open'):
        subprocess.Popen(
            ['xdg-open', uri],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return
    raise ZapZapError('Executável do ZapZap/WhatsApp não encontrado (~/.local/bin/whatsapp).')


def _send_via_cloud_api(phone_e164: str, message: str) -> str:
    token = os.environ.get('MINERVA_WHATSAPP_CLOUD_TOKEN', '').strip()
    phone_id = os.environ.get('MINERVA_WHATSAPP_PHONE_ID', '').strip()
    if not token or not phone_id:
        raise ZapZapError('Credenciais da Meta Cloud API não configuradas.')
    url = f'https://graph.facebook.com/v21.0/{phone_id}/messages'
    payload = {
        'messaging_product': 'whatsapp',
        'to': phone_e164,
        'type': 'text',
        'text': {'body': message},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode('utf-8'),
        headers={
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if 200 <= resp.status < 300:
                return f'Mensagem enviada via WhatsApp Cloud API oficial para +{phone_e164}.'
            raise ZapZapError(f'Cloud API retornou HTTP {resp.status}.')
    except urllib.error.HTTPError as exc:
        raise ZapZapError(f'Falha na Cloud API oficial (HTTP {exc.code}).') from exc
    except (OSError, TimeoutError) as exc:
        raise ZapZapError(f'Erro de rede ao acessar a Cloud API oficial: {type(exc).__name__}.') from exc


def _parse_aliases(aliases: list[str] | str | None) -> list[str]:
    if not aliases:
        return []
    if isinstance(aliases, list):
        return [str(a).strip() for a in aliases if str(a).strip()]
    return [a.strip() for a in str(aliases).split(',') if a.strip()]


def _resolve_target(
    *,
    contact: str,
    phone: str,
    group: str,
    is_group: bool,
    account: str,
) -> dict[str, Any]:
    """Resolve destinatário (contato sincronizado/local, número direto ou grupo)."""
    contacts = load_all_contacts()
    # 1) Grupo explícito
    if group or is_group:
        raw_g = (group or contact).strip()
        if not raw_g:
            raise ZapZapError('Informe o nome do grupo.')
        hit = _resolve_contact_strict(raw_g, contacts, kind='group')
        if hit is not None:
            return {
                'name': hit['name'],
                'phone': '',
                'is_group': True,
                'account': account or hit.get('account', ''),
                'source': hit.get('source', 'local'),
            }
        return {
            'name': raw_g,
            'phone': '',
            'is_group': True,
            'account': account,
            'source': 'live_search',
        }

    # 2) Contato por nome (ou número informado no campo contact)
    if contact:
        # Primeiro checa match exato em grupos salvos quando não há telefone
        if not phone:
            grp_hit = _resolve_contact_strict(contact, [c for c in contacts if c.get('kind') == 'group'], kind='group')
            if grp_hit is not None and _match_score(_norm(contact), grp_hit) >= 75:
                return {
                    'name': grp_hit['name'],
                    'phone': '',
                    'is_group': True,
                    'account': account or grp_hit.get('account', ''),
                    'source': 'local_group',
                }
        hit = _resolve_contact_strict(contact, contacts, kind='contact')
        if hit is not None:
            return {
                'name': hit['name'],
                'phone': _normalize_phone(hit['phone']),
                'is_group': False,
                'account': account or hit.get('account', ''),
                'source': hit.get('source', 'sync'),
            }
        if phone:
            return {
                'name': contact.strip(),
                'phone': _normalize_phone(phone),
                'is_group': False,
                'account': account,
                'source': 'explicit_phone',
            }
        digits = re.sub(r'\D+', '', contact)
        if len(digits) >= 10:
            norm_p = _normalize_phone(digits)
            return {
                'name': f'+{norm_p}',
                'phone': norm_p,
                'is_group': False,
                'account': account,
                'source': 'digits',
            }
        # Não está na agenda local: permite busca ao vivo no WhatsApp Web (ex.: grupo não salvo ou contato recente)
        return {
            'name': contact.strip(),
            'phone': '',
            'is_group': False,
            'account': account,
            'source': 'live_search',
        }

    # 3) Apenas telefone
    if phone:
        norm_p = _normalize_phone(phone)
        for c in contacts:
            if c.get('kind') == 'contact' and any(ph.get('number') == norm_p for ph in c.get('phones') or [{'number': c.get('phone')}]):
                return {
                    'name': c['name'],
                    'phone': norm_p,
                    'is_group': False,
                    'account': account or c.get('account', ''),
                    'source': c.get('source', 'sync'),
                }
        return {
            'name': f'+{norm_p}',
            'phone': norm_p,
            'is_group': False,
            'account': account,
            'source': 'explicit_phone',
        }

    raise ZapZapError('Informe o nome do contato, do grupo ou o número com DDD.')


def _format_contact_line(c: dict[str, Any]) -> str:
    if c.get('kind') == 'group':
        al = f' (apelidos: {", ".join(c["aliases"])})' if c.get('aliases') else ''
        acc = f' [conta {c["account"]}]' if c.get('account') else ''
        return f'- [Grupo] {c["name"]}{al}{acc}'
    phones = c.get('phones') or [{'number': c['phone'], 'label': 'Telefone'}]
    p_txt = ', '.join(f'+{p["number"]} ({p.get("label", "Tel")})' if len(phones) > 1 else f'+{p["number"]}' for p in phones)
    al = f' (apelidos: {", ".join(c["aliases"])})' if c.get('aliases') else ''
    acc = f' [conta {c["account"]}]' if c.get('account') else ''
    return f'- {c["name"]}: {p_txt}{al}{acc}'


def _call_with_account_fallback(
    method: str,
    account_id: int,
    build_args,
) -> dict[str, Any]:
    """Chama /Control na conta pedida; se account_id==0 e não achar, tenta outras contas habilitadas."""
    res = _dbus_call(method, *build_args(account_id))
    if res.get('ok') or account_id != 0 or res.get('error') != 'not_found':
        return res
    tried = int(res.get('account_id') or 0)
    accounts = _list_accounts_live()
    for a in accounts:
        aid = int(a['id'])
        if not a.get('enabled', True) or aid == tried:
            continue
        res2 = _dbus_call(method, *build_args(aid))
        if res2.get('ok') or res2.get('error') == 'ambiguous':
            return res2
    return res


def _friendly_ctrl_error(res: dict[str, Any], target_label: str) -> str:
    err = str(res.get('error') or 'erro_desconhecido')
    if err == 'ambiguous':
        cands = ', '.join(str(x) for x in (res.get('candidates') or [])[:6])
        return f'Encontrei mais de uma conversa/grupo parecido com "{target_label}": {cands}. Qual deles você quer?'
    if err == 'not_found':
        return f'Não encontrei "{target_label}" nas conversas/grupos do ZapZap.'
    if err == 'header_mismatch':
        return (
            f'Abortado por segurança: a conversa aberta ("{res.get("actual")}") não confirmou '
            f'corresponder a "{res.get("expected")}". Nenhuma mensagem foi enviada.'
        )
    if err == 'rate_limited':
        return f'Aguarde {res.get("wait_s", 2)}s antes de enviar outra mensagem (proteção anti-spam).'
    if err == 'whatsapp_not_ready':
        return 'O WhatsApp Web desta conta ainda está carregando. Tente de novo em alguns segundos.'
    if err == 'busy':
        return 'O ZapZap está processando outro comando agora. Tente novamente em instantes.'
    return f'Falha no ZapZap/Control: {err}'


def whatsapp_zapzap(
    action: str = 'status',
    *,
    contact: str = '',
    phone: str = '',
    group: str = '',
    message: str = '',
    name: str = '',
    aliases: list[str] | str | None = None,
    account: str = '',
    query: str = '',
    is_group: bool = False,
    limit: int | None = None,
    allow_cloud_api: bool = False,
) -> str:
    """Integração completa e respeitosa com ZapZap (contatos vCard, grupos, multi-conta e D-Bus /Control)."""
    global _LAST_SEND_TS
    act = _norm(action or 'status').replace(' ', '_')
    lim = max(1, min(100, int(limit) if isinstance(limit, (int, float)) and limit else 25))

    if act in ('status',):
        running = _is_running()
        ctrl_ok = _control_available() if running else False
        unread = _read_unread_count()
        accts = _list_accounts_live() if ctrl_ok else _read_accounts_db()
        all_contacts = load_all_contacts()
        n_contacts = sum(1 for c in all_contacts if c.get('kind') == 'contact')
        n_groups = sum(1 for c in all_contacts if c.get('kind') == 'group')
        n_kc = sum(1 for c in load_synced_contacts() if c.get('source') == 'kdeconnect')
        unread_txt = str(unread) if unread is not None else 'indisponível'
        cloud_ok = bool(os.environ.get('MINERVA_WHATSAPP_CLOUD_TOKEN') and os.environ.get('MINERVA_WHATSAPP_PHONE_ID'))
        return (
            f'ZapZap/WhatsApp: {"em execução" if running else "fechado"} | '
            f'Ponte /Control (grupos e multi-conta): {"ativa" if ctrl_ok else "indisponível (fallback Click-to-Chat)"} | '
            f'Não lidas (badge D-Bus): {unread_txt} | '
            f'Contas ({len(accts)}): {_format_accounts(accts)} | '
            f'Agenda sincronizada: {n_contacts} contatos ({n_kc} KDE Connect) + {n_groups} grupos salvos | '
            f'Cloud API oficial: {"configurada" if cloud_ok else "não configurada"}.'
        )

    if act in ('accounts', 'contas', 'list_accounts'):
        accts = _list_accounts_live()
        if not accts:
            return 'Nenhuma conta do ZapZap foi encontrada.'
        return f'Contas do ZapZap ({len(accts)}): {_format_accounts(accts)}.'

    if act in ('switch_account', 'trocar_conta', 'set_account'):
        if not account:
            raise ZapZapError('Informe qual conta ativar (ex.: "1", "2" ou o nome da conta).')
        aid = _resolve_account_id(account)
        if aid <= 0:
            raise ZapZapError('Informe uma conta específica (ex.: "1" ou "2").')
        res = _dbus_call('SwitchAccount', str(aid), 'true')
        if not res.get('ok'):
            raise ZapZapError(_friendly_ctrl_error(res, account))
        return f'Conta do ZapZap alternada para #{res.get("account_id")} {res.get("name")}.'

    if act in ('sync_contacts', 'sincronizar_contatos', 'sync'):
        ok, info = sync_kdeconnect_contacts()
        all_c = load_all_contacts(force_refresh=True)
        n_c = sum(1 for c in all_c if c.get('kind') == 'contact')
        n_g = sum(1 for c in all_c if c.get('kind') == 'group')
        prefix = 'Sincronização concluída' if ok else 'Cache local recarregado'
        return f'{prefix} ({info}). Agenda atual: {n_c} contatos e {n_g} grupos salvos.'

    if act in ('contacts_search', 'search_contacts', 'buscar_contato', 'buscar_contatos'):
        q = (query or contact or group or name).strip()
        if not q:
            raise ZapZapError('Informe o nome ou parte do nome para buscar na agenda.')
        kind_filter = 'group' if is_group or (group and not contact) else None
        matches = search_contacts(q, kind=kind_filter)
        if not matches:
            return f'Nenhum contato/grupo encontrado para "{q}" na agenda sincronizada.'
        shown = [c for _sc, c in matches[:lim]]
        lines = [_format_contact_line(c) for c in shown]
        extra = f' (mostrando {len(shown)} de {len(matches)})' if len(matches) > len(shown) else ''
        return f'Resultados para "{q}"{extra}:\n' + '\n'.join(lines)

    if act in ('contacts_list', 'list_contacts', 'contatos', 'agenda'):
        q = (query or contact).strip()
        kind_filter = 'group' if is_group else None
        if q:
            items = [c for _sc, c in search_contacts(q, kind=kind_filter)]
        else:
            items = [c for c in load_all_contacts() if (not kind_filter or c.get('kind') == kind_filter)]
        if not items:
            return 'Nenhum contato encontrado na agenda. Use sync_contacts ou contact_save.'
        shown = items[:lim]
        lines = [_format_contact_line(c) for c in shown]
        extra = f' (mostrando {len(shown)} de {len(items)}; use query= para filtrar)' if len(items) > len(shown) else ''
        return f'Contatos/grupos disponíveis ({len(items)}){extra}:\n' + '\n'.join(lines)

    if act in ('contact_save', 'add_contact', 'salvar_contato', 'group_save', 'salvar_grupo'):
        cname = (name or group or contact).strip()
        if not cname:
            raise ZapZapError('Informe name para salvar o contato ou grupo.')
        grp = bool(is_group or act in ('group_save', 'salvar_grupo') or (group and not phone))
        al_list = _parse_aliases(aliases)
        overrides = _load_local_overrides()
        if grp:
            entry: dict[str, Any] = {'name': cname, 'kind': 'group', 'aliases': al_list}
            if account:
                entry['account'] = str(account).strip()
            existing = next((c for c in overrides if c.get('kind') == 'group' and _norm(c['name']) == _norm(cname)), None)
            if existing is not None:
                existing.update(entry)
                msg = f'Grupo favorito "{cname}" atualizado.'
            else:
                overrides.append(entry)
                msg = f'Grupo favorito "{cname}" salvo.'
        else:
            norm_p = _normalize_phone(phone)
            entry = {'name': cname, 'phone': norm_p, 'kind': 'contact', 'aliases': al_list}
            if account:
                entry['account'] = str(account).strip()
            existing = next((c for c in overrides if c.get('kind', 'contact') == 'contact' and _norm(c['name']) == _norm(cname)), None)
            if existing is not None:
                existing.update(entry)
                msg = f'Contato "{cname}" atualizado (+{norm_p}).'
            else:
                overrides.append(entry)
                msg = f'Contato "{cname}" salvo (+{norm_p}).'
        _save_local_overrides(overrides)
        return msg

    if act in ('contact_delete', 'remove_contact', 'remover_contato'):
        cname = (name or group or contact).strip()
        if not cname:
            raise ZapZapError('Informe o nome do contato ou grupo a remover.')
        overrides = _load_local_overrides()
        kept = [c for c in overrides if _norm(c['name']) != _norm(cname)]
        if len(kept) == len(overrides):
            in_sync = any(_norm(c['name']) == _norm(cname) for c in load_synced_contacts())
            if in_sync:
                return f'"{cname}" vem da agenda sincronizada (KDE Connect/Google Drive) e não está nos atalhos locais.'
            raise ZapZapError(f'Contato/grupo "{cname}" não encontrado nos atalhos locais.')
        _save_local_overrides(kept)
        return f'"{cname}" removido dos atalhos locais do WhatsApp.'

    if act in ('list_chats', 'listar_conversas', 'chats', 'list_groups', 'listar_grupos', 'groups', 'grupos'):
        only_groups = act in ('list_groups', 'listar_grupos', 'groups', 'grupos') or bool(is_group)
        q = (query or group or contact).strip()
        accounts = _list_accounts_live()
        aid = _resolve_account_id(account, accounts)
        target_ids = [int(a['id']) for a in accounts if a.get('enabled', True)] if aid == -1 else [aid]
        if not target_ids:
            raise ZapZapError('Nenhuma conta habilitada no ZapZap.')
        sections: list[str] = []
        for tid in target_ids:
            res = _dbus_call('ListChats', str(tid), q, 'true' if only_groups else 'false', str(lim))
            if not res.get('ok'):
                sections.append(f'Conta #{tid}: {_friendly_ctrl_error(res, q or "lista")}')
                continue
            chats = res.get('chats') or []
            label = 'Grupos' if only_groups else 'Conversas'
            header = f'{label} na {res.get("account_name", f"Conta {tid}")} ({res.get("count", len(chats))}):'
            if not chats:
                sections.append(f'{header} nenhum item visível' + (f' para "{q}".' if q else '.'))
                continue
            lines = []
            for ch in chats[:lim]:
                tag = '[Grupo] ' if ch.get('is_group') else ''
                unr = f' ({ch.get("unread_count", 1)} não lida)' if ch.get('unread') else ''
                lines.append(f'- {tag}{ch.get("name", "")}{unr}')
            sections.append(header + '\n' + '\n'.join(lines))
        return '\n\n'.join(sections)

    if act in ('open_app', 'focus', 'abrir'):
        if ZAPZAP_BIN.is_file() and os.access(ZAPZAP_BIN, os.X_OK):
            subprocess.Popen(
                [str(ZAPZAP_BIN)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return 'Abrindo/trazendo o ZapZap (WhatsApp) para a frente.'
        from minerva_voice import actions

        return actions.open_app('WhatsApp')

    if act in ('open_chat', 'abrir_conversa', 'abrir_grupo'):
        target = _resolve_target(
            contact=contact,
            phone=phone,
            group=group,
            is_group=bool(is_group or act == 'abrir_grupo'),
            account=account,
        )
        aid = _resolve_account_id(target['account'])
        if aid < 0:
            aid = 0
        if _control_available():
            res = _call_with_account_fallback(
                'OpenChat',
                aid,
                lambda a: (str(a), target['name'], target['phone'], 'true' if target['is_group'] else 'false', 'true'),
            )
            if res.get('ok'):
                kind_lbl = 'grupo' if target['is_group'] else 'conversa'
                return f'Abrindo {kind_lbl} "{res.get("header") or target["name"]}" na {res.get("account_name", "conta atual")}.'
            if not target['phone'] or res.get('error') in ('ambiguous', 'not_found', 'busy'):
                raise ZapZapError(_friendly_ctrl_error(res, target['name']))
        if target['phone']:
            _dispatch_uri(build_whatsapp_uri(target['phone']))
            return f'Abrindo conversa de {target["name"]} (+{target["phone"]}) no ZapZap.'
        raise ZapZapError('Ponte /Control do ZapZap indisponível para abrir grupo por nome.')

    if act in ('compose_message', 'escrever_mensagem', 'rascunho', 'send_message', 'enviar_mensagem'):
        clean_msg = str(message or '').strip()
        if not clean_msg:
            raise ZapZapError('Informe o texto da mensagem.')
        if len(clean_msg) > MAX_MESSAGE_LEN:
            raise ZapZapError(f'Mensagem muito longa (máximo {MAX_MESSAGE_LEN} caracteres).')
        send_now = act in ('send_message', 'enviar_mensagem')

        target = _resolve_target(
            contact=contact,
            phone=phone,
            group=group,
            is_group=bool(is_group),
            account=account,
        )
        # Cloud API oficial opcional (apenas contatos com número)
        if (
            send_now
            and allow_cloud_api
            and target['phone']
            and os.environ.get('MINERVA_WHATSAPP_CLOUD_TOKEN')
            and os.environ.get('MINERVA_WHATSAPP_PHONE_ID')
        ):
            return _send_via_cloud_api(target['phone'], clean_msg)

        if send_now:
            since = time.monotonic() - _LAST_SEND_TS
            if _LAST_SEND_TS > 0.0 and since < SEND_COOLDOWN_S:
                raise ZapZapError(
                    f'Aguarde {SEND_COOLDOWN_S - since:.1f}s antes de enviar outra mensagem (proteção anti-spam).'
                )

        aid = _resolve_account_id(target['account'])
        if aid < 0:
            aid = 0

        if _control_available():
            res = _call_with_account_fallback(
                'ComposeOrSend',
                aid,
                lambda a: (
                    str(a),
                    target['name'],
                    target['phone'],
                    clean_msg,
                    'true' if send_now else 'false',
                    'true' if target['is_group'] else 'false',
                    'false' if send_now else 'true',
                ),
            )
            if res.get('ok'):
                dest_lbl = res.get('header') or target['name']
                acc_lbl = res.get('account_name') or f'Conta {res.get("account_id", aid or 1)}'
                if send_now:
                    _LAST_SEND_TS = time.monotonic()
                    ver = 'confirmado (compositor limpo)' if res.get('verified') else 'acionado — confira na janela'
                    return f'Mensagem enviada para "{dest_lbl}" via {acc_lbl} ({ver}).'
                return (
                    f'Rascunho preenchido para "{dest_lbl}" via {acc_lbl}: '
                    f'"{clean_msg[:120]}" — pronto para revisar e enviar.'
                )
            if send_now and res.get('error') in ('ambiguous', 'header_mismatch', 'rate_limited', 'not_found', 'busy'):
                raise ZapZapError(_friendly_ctrl_error(res, target['name']))
            if not target['phone']:
                raise ZapZapError(_friendly_ctrl_error(res, target['name']))

        # Fallback seguro Click-to-Chat oficial (apenas contato com telefone; NUNCA envia sozinho)
        if target['phone']:
            uri = build_whatsapp_uri(target['phone'], clean_msg)
            _dispatch_uri(uri)
            return (
                f'Conversa de {target["name"]} (+{target["phone"]}) aberta no ZapZap com a mensagem preenchida: '
                f'"{clean_msg[:120]}" — pronta para revisar e confirmar o envio.'
            )
        raise ZapZapError('Ponte /Control do ZapZap indisponível para grupos/busca por nome.')

    raise ZapZapError(
        f'Ação desconhecida em whatsapp_zapzap: "{action}". Use status, accounts, switch_account, '
        'sync_contacts, contacts_search, contacts_list, contact_save, contact_delete, '
        'list_chats, list_groups, open_app, open_chat, compose_message ou send_message.'
    )


__all__ = [
    'ZapZapError',
    'build_whatsapp_uri',
    'load_all_contacts',
    'load_synced_contacts',
    'parse_vcard_text',
    'search_contacts',
    'sync_kdeconnect_contacts',
    'whatsapp_zapzap',
]
