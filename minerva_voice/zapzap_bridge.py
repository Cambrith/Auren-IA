"""Integração completa e respeitosa com o ZapZap / WhatsApp instalado no sistema.

Diretrizes de conformidade (WhatsApp / Meta):
- Não faz engenharia reversa do protocolo (sem baileys/whatsmeow) nem extrai cookies/sessões.
- Não faz envio em massa nem automação não solicitada (1 destinatário por pedido explícito,
  cooldown anti-spam e verificação estrita do cabeçalho antes de enviar).
- ZERO visualização involuntária: `peek_messages` / `read_messages(mark_read=False)` lê apenas
  o buffer em RAM de notificações + prévias do `#pane-side`, sem abrir nenhuma conversa nem
  marcar como lida.
- Diretório de contatos unificado (4 fontes):
  1. `~/.local/share/kpeoplevcard/kdeconnect-*/*.vcf` (agenda viva do celular via KDE Connect)
  2. `~/GoogleDrive/Contatos.vcf` (backup vCard)
  3. `~/.config/minerva/whatsapp_wa_cache.json` (`0600`, contatos e grupos reais das 2 contas do WhatsApp Web)
  4. `~/.config/minerva/whatsapp_contacts.json` (`0600`, apelidos, sobrescritas e grupos favoritos)
- Ponte local D-Bus `br.cambrith.WhatsAppControl` (`/Control`) no próprio wrapper
  `~/.local/bin/whatsapp`, com fallback seguro para o esquema oficial Click-to-Chat
  (`whatsapp://send?phone=...&text=...`).
- Suporte opcional à Meta WhatsApp Cloud API oficial quando `allow_cloud_api=True`
  e `MINERVA_WHATSAPP_CLOUD_TOKEN` + `MINERVA_WHATSAPP_PHONE_ID` estiverem no ambiente.
"""

from __future__ import annotations

import difflib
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
WA_CACHE_PATH = Path.home() / '.config/minerva/whatsapp_wa_cache.json'
KDECONNECT_VCARD_ROOT = Path.home() / '.local/share/kpeoplevcard'
GDRIVE_VCARD_PATH = Path.home() / 'GoogleDrive/Contatos.vcf'

DBUS_SERVICE = 'br.cambrith.WhatsAppBadge'
DBUS_BADGE_PATH = '/Badge'
DBUS_BADGE_IFACE = 'br.cambrith.WhatsAppBadge'
DBUS_CTRL_PATH = '/Control'
DBUS_CTRL_IFACE = 'br.cambrith.WhatsAppControl'

SEND_COOLDOWN_S = 2.5
MAX_MESSAGE_LEN = 2000
DESTRUCTIVE_CHAT_ACTIONS = frozenset({'delete_chat', 'clear_chat', 'exit_group', 'block_contact'})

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


def _write_secure_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# -- Parser vCard (2.1 / 3.0 / 4.0) ---------------------------------------------------------


def _unfold_vcard_lines(raw: str) -> list[str]:
    """Desdobra linhas RFC (continuação com espaço/tab) e quebras suaves QUOTED-PRINTABLE (`=`)."""
    raw = raw.replace('\r\n', '\n').replace('\r', '\n')
    raw_lines = raw.split('\n')
    out: list[str] = []
    i = 0
    while i < len(raw_lines):
        line = raw_lines[i]
        while i + 1 < len(raw_lines) and raw_lines[i + 1].startswith((' ', '\t')):
            i += 1
            line += raw_lines[i][1:]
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
    if KDECONNECT_VCARD_ROOT.is_dir():
        for d in sorted(KDECONNECT_VCARD_ROOT.glob('kdeconnect-*')):
            if not d.is_dir():
                continue
            for vcf in sorted(d.glob('*.vcf')):
                try:
                    raw_entries.extend(parse_vcard_text(vcf.read_text(encoding='utf-8', errors='replace'), source='kdeconnect'))
                except OSError:
                    continue

    if GDRIVE_VCARD_PATH.is_file():
        try:
            raw_entries.extend(parse_vcard_text(GDRIVE_VCARD_PATH.read_text(encoding='utf-8', errors='replace'), source='gdrive'))
        except OSError:
            pass

    by_name: dict[str, dict[str, Any]] = {}
    seen_phone_to_name: dict[str, str] = {}
    for entry in raw_entries:
        nn = _norm(entry['name'])
        if not nn:
            continue
        primary_p = entry['phone']
        existing = by_name.get(nn)
        if existing is None and primary_p in seen_phone_to_name:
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


def _load_wa_cache() -> list[dict[str, Any]]:
    if not WA_CACHE_PATH.is_file():
        return []
    try:
        data = json.loads(WA_CACHE_PATH.read_text(encoding='utf-8'))
        items = data.get('entries') if isinstance(data, dict) else data
        if isinstance(items, list):
            return [x for x in items if isinstance(x, dict) and x.get('name')]
    except (OSError, ValueError):
        pass
    return []


def _save_wa_cache(entries: list[dict[str, Any]]) -> None:
    _write_secure_json(WA_CACHE_PATH, {'updated_at': time.strftime('%Y-%m-%d %H:%M:%S'), 'entries': entries})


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
    _write_secure_json(CONTACTS_PATH, contacts)


def load_all_contacts(force_refresh: bool = False) -> list[dict[str, Any]]:
    """Unifica vCards + cache do WhatsApp Web (Conta 1 e Conta 2) + atalhos locais."""
    synced = load_synced_contacts(force_refresh=force_refresh)
    wa_cache = _load_wa_cache()
    overrides = _load_local_overrides()
    by_key: dict[tuple[str, str], dict[str, Any]] = {}

    for c in synced:
        by_key[('contact', _norm(c['name']))] = dict(c)

    # Mescla contatos e grupos reais das 2 contas do WhatsApp Web
    for w in wa_cache:
        kind = 'group' if str(w.get('kind') or '').lower() == 'group' else 'contact'
        nm = str(w.get('name') or '').strip()
        nn = _norm(nm)
        if not nn:
            continue
        acc = str(w.get('account') or '').strip()
        key = (kind, nn)
        base = by_key.get(key)
        if base is not None:
            accs = [x for x in str(base.get('account') or '').split(',') if x]
            if acc and acc not in accs:
                accs.append(acc)
            base['account'] = ','.join(accs)
            if w.get('about') and not base.get('about'):
                base['about'] = str(w['about'])
            if 'wa_web' not in str(base.get('source', '')):
                base['source'] = f'{base.get("source", "")}+wa_web'.strip('+')
        else:
            by_key[key] = {
                'name': nm,
                'phone': '',
                'phones': [],
                'aliases': _parse_aliases(w.get('aliases')),
                'about': str(w.get('about') or ''),
                'account': acc,
                'kind': kind,
                'source': 'wa_web',
            }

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


def sync_wa_web_contacts(max_per_account: int = 300) -> tuple[bool, str]:
    """Atualiza o cache local de contatos/grupos reais das contas ativas do WhatsApp Web."""
    if not _control_available():
        return False, 'ponte /Control indisponível'
    accounts = _list_accounts_live()
    enabled = [a for a in accounts if a.get('enabled', True)]
    if not enabled:
        return False, 'nenhuma conta habilitada'
    current_id = next((int(a['id']) for a in enabled if a.get('current')), int(enabled[0]['id']))
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    n_c = 0
    n_g = 0
    try:
        for a in enabled:
            aid = int(a['id'])
            res = _dbus_call('SyncContacts', str(aid), str(int(max_per_account)), timeout=30.0)
            if not res.get('ok'):
                continue
            for c in res.get('contacts') or []:
                nm = str(c.get('name') or '').strip()
                nn = _norm(nm)
                if not nn:
                    continue
                k = ('contact', nn)
                if k in merged:
                    accs = merged[k]['accounts']
                    if str(aid) not in accs:
                        accs.append(str(aid))
                else:
                    merged[k] = {
                        'name': nm,
                        'kind': 'contact',
                        'about': str(c.get('about') or ''),
                        'accounts': [str(aid)],
                    }
                    n_c += 1
            for g in res.get('groups') or []:
                nm = str(g.get('name') or '').strip()
                nn = _norm(nm)
                if not nn:
                    continue
                k = ('group', nn)
                if k in merged:
                    accs = merged[k]['accounts']
                    if str(aid) not in accs:
                        accs.append(str(aid))
                else:
                    merged[k] = {
                        'name': nm,
                        'kind': 'group',
                        'about': str(g.get('community') or ''),
                        'accounts': [str(aid)],
                    }
                    n_g += 1
    finally:
        # Restaura a conta que estava ativa antes do sync
        _dbus_call('SwitchAccount', str(current_id), 'false', timeout=5.0)

    if merged:
        out = []
        for item in merged.values():
            out.append({
                'name': item['name'],
                'kind': item['kind'],
                'about': item['about'],
                'account': ','.join(item['accounts']),
            })
        _save_wa_cache(out)
        return True, f'{n_c} contatos e {n_g} grupos indexados nas {len(enabled)} conta(s)'
    return False, 'nenhum contato retornado pelo WhatsApp Web'


# -- Busca inteligente com fuzzy STT e trava de ambiguidade ---------------------------------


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
    # Fuzzy STT (só usado se match exato/token/substring não pontuou)
    if best == 0 and len(query_norm) >= 4:
        best_ratio = 0.0
        for raw_n in names:
            nn = _norm(raw_n)
            if not nn:
                continue
            r_full = difflib.SequenceMatcher(None, query_norm, nn).ratio()
            best_ratio = max(best_ratio, r_full)
            if len(qtok) == 1:
                for p in nn.split():
                    if len(p) >= 4:
                        best_ratio = max(best_ratio, difflib.SequenceMatcher(None, query_norm, p).ratio())
        if best_ratio >= 0.78:
            best = int(30 + (best_ratio - 0.78) * 60)  # 30..43 (sempre abaixo de match literal)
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
            elif c.get('phone'):
                opts.append(f'{c["name"]} ({_mask_phone_tail(c["phone"])})')
            else:
                opts.append(f'{c["name"]} (conta {c.get("account") or "?"})')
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


def _dbus_call(method: str, *args: str, timeout: float = 20.0) -> dict[str, Any]:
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
    # Se vier "1,2" (salvo em contato presente nas duas contas), deixa 0 para tentar automaticamente
    if ',' in raw:
        first = raw.split(',', 1)[0].strip()
        if first.isdigit():
            return int(first)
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


def _find_last_sender(account_id: int = 0) -> dict[str, Any] | None:
    """Encontra o remetente mais recente (notificação em RAM ou 1º chat não lido) sem visualizar."""
    if not _control_available():
        return None
    notifs_res = _dbus_call('GetNotifications', str(max(0, account_id)), '', '5', timeout=6.0)
    notifs = notifs_res.get('notifications') or []
    if notifs:
        top = notifs[0]
        sender = str(top.get('sender') or '').strip()
        if sender:
            digits = re.sub(r'\D+', '', sender)
            return {
                'name': sender,
                'phone': _try_normalize_phone(digits) if len(digits) >= 10 else '',
                'is_group': False,
                'account': str(top.get('account_id') or account_id or 0),
                'source': 'last_notification',
            }
    # Fallback: primeiro chat não lido em #pane-side
    accounts = _list_accounts_live()
    tids = [account_id] if account_id > 0 else [int(a['id']) for a in accounts if a.get('enabled', True)]
    for tid in tids:
        pk = _dbus_call('PeekInbox', str(tid), 'true', '', '5', timeout=10.0)
        for ch in pk.get('chats') or []:
            nm = str(ch.get('name') or '').strip()
            if nm:
                digits = re.sub(r'\D+', '', nm)
                return {
                    'name': nm,
                    'phone': _try_normalize_phone(digits) if len(digits) >= 10 else '',
                    'is_group': bool(ch.get('is_group')),
                    'account': str(tid),
                    'source': 'last_unread',
                }
    return None


def _resolve_target(
    *,
    contact: str,
    phone: str,
    group: str,
    is_group: bool,
    account: str,
) -> dict[str, Any]:
    """Resolve destinatário (última notificação, contato/grupo sincronizado, número avulso ou busca ao vivo)."""
    # 0) Atalho "último" / "última notificação"
    cn = _norm(contact)
    if cn in ('ultimo', 'ultima', 'ultimo contato', 'ultima notificacao', 'ultima mensagem', 'last', 'last sender'):
        aid = _resolve_account_id(account) if account else 0
        last = _find_last_sender(aid if aid > 0 else 0)
        if last is None:
            raise ZapZapError('Não há notificação recente nem conversa não lida para responder.')
        return last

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
            norm_p = _normalize_phone(hit['phone']) if hit.get('phone') else ''
            return {
                'name': hit['name'],
                'phone': norm_p,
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
        return {
            'name': contact.strip(),
            'phone': '',
            'is_group': False,
            'account': account,
            'source': 'live_search',
        }

    # 3) Apenas telefone (mesmo nunca cadastrado!)
    if phone:
        norm_p = _normalize_phone(phone)
        for c in contacts:
            if c.get('kind') == 'contact' and any(ph.get('number') == norm_p for ph in c.get('phones') or ([{'number': c['phone']}] if c.get('phone') else [])):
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
    phones = c.get('phones') or ([{'number': c['phone'], 'label': 'Telefone'}] if c.get('phone') else [])
    if phones:
        p_txt = ', '.join(f'+{p["number"]} ({p.get("label", "Tel")})' if len(phones) > 1 else f'+{p["number"]}' for p in phones)
    else:
        p_txt = 'sem número local (WhatsApp Web)'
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
    if err == 'invalid_whatsapp_number':
        return f'O número "{target_label}" não parece estar cadastrado no WhatsApp.'
    if err == 'header_mismatch':
        return (
            f'Abortado por segurança: a conversa aberta ("{res.get("actual")}") não confirmou '
            f'corresponder a "{res.get("expected")}". Nenhuma mensagem foi enviada.'
        )
    if err == 'rate_limited':
        return f'Aguarde {res.get("wait_s", 2)}s antes de enviar outra mensagem (proteção anti-spam).'
    if err == 'confirm_required':
        return f'Ação destrutiva "{res.get("action")}" exige confirm=true explícito do usuário.'
    if err == 'whatsapp_not_ready':
        return 'O WhatsApp Web desta conta ainda está carregando. Tente de novo em alguns segundos.'
    if err == 'busy':
        return 'O ZapZap está processando outro comando agora. Tente novamente em instantes.'
    return f'Falha no ZapZap/Control: {err}'


def _format_peek_section(data: dict[str, Any], q: str) -> str:
    acc_name = data.get('account_name') or f'Conta {data.get("account_id", "?")}'
    chats = data.get('chats') or []
    notifs = data.get('notifications') or []
    lines = [f'{acc_name} (SEM visualizar):']
    if notifs:
        lines.append(f'  Notificações recentes em RAM ({len(notifs)}):')
        for n in notifs[:10]:
            lines.append(f'  • [{n.get("time_str", "")}] {n.get("sender", "")}: {n.get("message", "")}')
    if chats:
        label = 'Prévias filtradas' if q else ('Conversas não lidas' if data.get('unread_only') else 'Conversas recentes')
        lines.append(f'  {label} ({len(chats)}):')
        for c in chats:
            tags = []
            if c.get('is_group'):
                tags.append('Grupo')
            if c.get('pinned'):
                tags.append('Fixada')
            if c.get('muted'):
                tags.append('Silenciada')
            if c.get('unread'):
                tags.append(f'{c.get("unread_count", 1)} não lida')
            tag_txt = f' [{" · ".join(tags)}]' if tags else ''
            tm = f' ({c["time"]})' if c.get('time') else ''
            prev = str(c.get('preview') or '').strip()
            pfx = 'Você: ' if (c.get('from_me') and prev and not prev.lower().startswith(('você:', 'voce:'))) else ''
            lines.append(f'  - {c.get("name", "")}{tag_txt}{tm}: {pfx}{prev or "(sem prévia)"}')
    if not notifs and not chats:
        lines.append('  Nenhuma mensagem/notificação encontrada' + (f' para "{q}".' if q else '.'))
    return '\n'.join(lines)


def _send_or_compose_target(
    *,
    target: dict[str, Any],
    clean_msg: str,
    send_now: bool,
    allow_cloud_api: bool,
) -> str:
    global _LAST_SEND_TS
    if not clean_msg:
        raise ZapZapError('Informe o texto da mensagem.')
    if len(clean_msg) > MAX_MESSAGE_LEN:
        raise ZapZapError(f'Mensagem muito longa (máximo {MAX_MESSAGE_LEN} caracteres).')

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
        if send_now and res.get('error') in (
            'ambiguous', 'header_mismatch', 'rate_limited', 'not_found', 'busy', 'invalid_whatsapp_number',
        ):
            raise ZapZapError(_friendly_ctrl_error(res, target['name']))
        if not target['phone']:
            raise ZapZapError(_friendly_ctrl_error(res, target['name']))

    if target['phone']:
        uri = build_whatsapp_uri(target['phone'], clean_msg)
        _dispatch_uri(uri)
        return (
            f'Conversa de {target["name"]} (+{target["phone"]}) aberta no ZapZap com a mensagem preenchida: '
            f'"{clean_msg[:120]}" — pronta para revisar e confirmar o envio.'
        )
    raise ZapZapError('Ponte /Control do ZapZap indisponível para grupos/busca por nome.')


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
    subaction: str = '',
    section: str = '',
    field: str = '',
    option: str = '',
    value: str = '',
    duration: str = '',
    mark_read: bool = False,
    confirm: bool = False,
    settings: dict[str, Any] | None = None,
    allow_cloud_api: bool = False,
) -> str:
    """Integração completa com ZapZap (espia sem visualizar, contatos 4 fontes, grupos, perfil e configs)."""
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
        n_wa = len(_load_wa_cache())
        unread_txt = str(unread) if unread is not None else 'indisponível'
        cloud_ok = bool(os.environ.get('MINERVA_WHATSAPP_CLOUD_TOKEN') and os.environ.get('MINERVA_WHATSAPP_PHONE_ID'))
        return (
            f'ZapZap/WhatsApp: {"em execução" if running else "fechado"} | '
            f'Ponte /Control (espia/grupos/perfil/configs): {"ativa" if ctrl_ok else "indisponível (fallback Click-to-Chat)"} | '
            f'Não lidas (badge D-Bus): {unread_txt} | '
            f'Contas ({len(accts)}): {_format_accounts(accts)} | '
            f'Agenda: {n_contacts} contatos ({n_kc} KDE Connect, {n_wa} cache WA Web) + {n_groups} grupos | '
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
        ok_kc, info_kc = sync_kdeconnect_contacts()
        ok_wa, info_wa = sync_wa_web_contacts()
        all_c = load_all_contacts(force_refresh=True)
        n_c = sum(1 for c in all_c if c.get('kind') == 'contact')
        n_g = sum(1 for c in all_c if c.get('kind') == 'group')
        status_lbl = 'Sincronização concluída' if (ok_kc or ok_wa) else 'Cache local recarregado'
        return f'{status_lbl} (KDE Connect: {info_kc}; WhatsApp Web: {info_wa}). Total unificado: {n_c} contatos e {n_g} grupos.'

    if act in ('contacts_search', 'search_contacts', 'buscar_contato', 'buscar_contatos'):
        q = (query or contact or group or name).strip()
        if not q:
            raise ZapZapError('Informe o nome ou parte do nome para buscar na agenda.')
        kind_filter = 'group' if is_group or (group and not contact) else None
        matches = search_contacts(q, kind=kind_filter)
        if not matches:
            return f'Nenhum contato/grupo encontrado para "{q}" na agenda unificada.'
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

    if act in ('peek_messages', 'peek', 'unread', 'nao_lidas', 'notifications', 'notificacoes', 'espiar'):
        if not _control_available():
            raise ZapZapError('Ponte /Control do ZapZap indisponível para espiar mensagens.')
        q = (query or contact or group or phone).strip()
        accounts = _list_accounts_live()
        aid = _resolve_account_id(account, accounts) if account else -1
        only_unread = act in ('unread', 'nao_lidas') or (not q and subaction.lower() == 'unread')
        if aid == -1:
            tids = [int(a['id']) for a in accounts if a.get('enabled', True)]
        else:
            tids = [aid]
        if not tids:
            raise ZapZapError('Nenhuma conta habilitada no ZapZap.')
        sections: list[str] = []
        for tid in tids:
            res = _dbus_call('PeekInbox', str(tid), 'true' if only_unread else 'false', q, str(lim))
            if not res.get('ok'):
                sections.append(f'Conta #{tid}: {_friendly_ctrl_error(res, q or "mensagens")}')
                continue
            sections.append(_format_peek_section(res, q))
        return '\n\n'.join(sections)

    if act in ('read_messages', 'ler_mensagens'):
        if not mark_read:
            return whatsapp_zapzap(
                'peek_messages',
                contact=contact, phone=phone, group=group, query=query,
                account=account, limit=lim,
            )
        if not _control_available():
            raise ZapZapError('Ponte /Control do ZapZap indisponível para ler histórico da conversa.')
        target = _resolve_target(contact=contact, phone=phone, group=group, is_group=bool(is_group), account=account)
        aid = _resolve_account_id(target['account'])
        if aid < 0:
            aid = 0
        res = _call_with_account_fallback(
            'ReadChatMessages',
            aid,
            lambda a: (str(a), target['name'], target['phone'], 'true' if target['is_group'] else 'false', str(lim)),
        )
        if not res.get('ok'):
            raise ZapZapError(_friendly_ctrl_error(res, target['name']))
        msgs = res.get('messages') or []
        header = f'Histórico aberto de "{res.get("header") or target["name"]}" na {res.get("account_name", "conta atual")} ({len(msgs)} msgs — marcada como lida):'
        if not msgs:
            return header + '\n(nenhuma mensagem visível)'
        lines = [f'- {"[Você] " if m.get("from_me") else ""}{m.get("meta", "")} {m.get("text", "")}'.strip() for m in msgs]
        return header + '\n' + '\n'.join(lines)

    if act in ('reply_last', 'responder_ultimo', 'compose_reply_last'):
        aid = _resolve_account_id(account) if account else 0
        last = _find_last_sender(aid if aid > 0 else 0)
        if last is None:
            raise ZapZapError('Não há notificação recente nem conversa não lida para responder.')
        send_now = (act != 'compose_reply_last')
        return _send_or_compose_target(
            target=last,
            clean_msg=str(message or '').strip(),
            send_now=send_now,
            allow_cloud_api=allow_cloud_api,
        )

    if act in ('list_chats', 'listar_conversas', 'chats', 'list_groups', 'listar_grupos', 'groups', 'grupos'):
        only_groups = act in ('list_groups', 'listar_grupos', 'groups', 'grupos') or bool(is_group)
        q = (query or group or contact).strip()
        accounts = _list_accounts_live()
        aid = _resolve_account_id(account, accounts)
        target_ids = [int(a['id']) for a in accounts if a.get('enabled', True)] if aid == -1 else [aid]
        if not target_ids:
            raise ZapZapError('Nenhuma conta habilitada no ZapZap.')
        sections = []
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

    if act in ('chat_action', 'acao_conversa'):
        if not _control_available():
            raise ZapZapError('Ponte /Control do ZapZap indisponível para ações de conversa.')
        sub = _norm(subaction or option or 'pin').replace(' ', '_')
        if sub in DESTRUCTIVE_CHAT_ACTIONS and not confirm:
            raise ZapZapError(f'Ação destrutiva "{sub}" exige confirmação explícita do usuário (confirm=true).')
        if sub in ('close_chat', 'fechar_conversa'):
            aid = _resolve_account_id(account) if account else 0
            res = _dbus_call('ChatAction', str(max(0, aid)), '', '', 'close_chat', '', 'false')
            if not res.get('ok'):
                raise ZapZapError(_friendly_ctrl_error(res, 'conversa'))
            return 'Conversa fechada no ZapZap.'
        target = _resolve_target(contact=contact, phone=phone, group=group, is_group=bool(is_group), account=account)
        aid = _resolve_account_id(target['account'])
        if aid < 0:
            aid = 0
        res = _call_with_account_fallback(
            'ChatAction',
            aid,
            lambda a: (str(a), target['name'], target['phone'], sub, str(duration or ''), 'true' if confirm else 'false'),
        )
        if not res.get('ok'):
            raise ZapZapError(_friendly_ctrl_error(res, target['name']))
        return f'Ação "{sub}" aplicada em "{res.get("title") or target["name"]}" na {res.get("account_name", "conta atual")}.'

    if act in ('profile_get', 'ver_perfil', 'perfil'):
        if not _control_available():
            raise ZapZapError('Ponte /Control do ZapZap indisponível para ler o perfil.')
        aid = _resolve_account_id(account) if account else 0
        res = _dbus_call('GetProfile', str(max(0, aid)), timeout=20.0)
        if not res.get('ok'):
            raise ZapZapError(_friendly_ctrl_error(res, 'perfil'))
        prof = res.get('profile') or {}
        kind = 'WhatsApp Business' if prof.get('is_business') else 'WhatsApp Pessoal'
        parts = [f'Perfil ({kind}) na {res.get("account_name", f"Conta {res.get("account_id")}")}:']
        if prof.get('thought'):
            parts.append(f'- Bolha/nota: {prof["thought"]}')
        for k, v in (prof.get('fields') or {}).items():
            parts.append(f'- {k}: {v}')
        return '\n'.join(parts)

    if act in ('profile_set', 'editar_perfil', 'recado', 'set_about'):
        if not _control_available():
            raise ZapZapError('Ponte /Control do ZapZap indisponível para atualizar o perfil.')
        fld = (field or ('about' if act in ('recado', 'set_about') else '')).strip()
        val = (value or message).strip()
        if not fld or not val:
            raise ZapZapError('Informe field (name, about, thought, description, address) e value.')
        aid = _resolve_account_id(account) if account else 0
        res = _dbus_call('UpdateProfile', str(max(0, aid)), fld, val, timeout=22.0)
        if not res.get('ok'):
            raise ZapZapError(_friendly_ctrl_error(res, f'perfil/{fld}'))
        return f'Campo "{res.get("field", fld)}" atualizado na {res.get("account_name", f"Conta {res.get("account_id")}")}.'

    if act in ('wa_settings', 'config_whatsapp', 'configuracoes_whatsapp'):
        if not _control_available():
            raise ZapZapError('Ponte /Control do ZapZap indisponível para configurações do WhatsApp Web.')
        sub = _norm(subaction or 'get').replace(' ', '_')
        sec = str(section or 'geral').strip()
        aid = _resolve_account_id(account) if account else 0
        res = _dbus_call(
            'WhatsAppWebSettings',
            str(max(0, aid)), sec, sub, str(option or ''), str(value or ''),
            timeout=22.0,
        )
        if not res.get('ok'):
            raise ZapZapError(_friendly_ctrl_error(res, f'{sec}/{option or sub}'))
        if sub == 'open':
            return f'Tela de configurações "{sec}" aberta na {res.get("account_name", f"Conta {res.get("account_id")}")}.'
        if sub == 'get':
            items = res.get('items') or []
            lines = [f'Configurações "{sec}" ({res.get("account_name", f"Conta {res.get("account_id")}")}):']
            for it in items[:25]:
                if it.get('type') == 'toggle':
                    lines.append(f'- {it.get("label")}: {"ativado" if it.get("value") else "desativado"}')
                else:
                    lines.append(f'- {it.get("label")}')
            return '\n'.join(lines)
        return f'Configuração "{option}" em "{sec}" ajustada para "{res.get("value")}" na Conta {res.get("account_id")}.'

    if act in ('app_settings', 'config_zapzap', 'configuracoes_app'):
        if not _control_available():
            raise ZapZapError('Ponte /Control do ZapZap indisponível para configurações do app.')
        sub = _norm(subaction or 'get').replace(' ', '_')
        payload: dict[str, Any] = {}
        if isinstance(settings, dict):
            payload.update(settings)
        if option:
            payload[option] = value
        if sub == 'get' or (not payload and sub != 'set'):
            res = _dbus_call('AppSettings', 'get', '{}', timeout=10.0)
            if not res.get('ok'):
                raise ZapZapError(_friendly_ctrl_error(res, 'app_settings'))
            st = res.get('settings') or {}
            lines = [
                'Configurações do app ZapZap:',
                f'- Tema: {st.get("theme")} | Zoom: {st.get("scale")}% | Mudo geral: {"sim" if st.get("audio_muted") else "não"}',
                f'- Notificações: {"ativadas" if st.get("notifications_enabled") else "desativadas"} | Som: {"sim" if st.get("notification_sound") else "não"} | Respeitar DND: {"sim" if st.get("respect_dnd") else "não"} | Prévia: {"sim" if st.get("show_message_preview") else "não"}',
                f'- Barra lateral: {"visível" if st.get("sidebar_visible") else "oculta"} | Corretor: {"sim" if st.get("spellcheck_enabled") else "não"} | WebRTC Shield: {"sim" if st.get("webrtc_shield") else "não"}',
            ]
            for aid_k, ainfo in (st.get('accounts') or {}).items():
                lines.append(f'- Conta #{aid_k} ({ainfo.get("name")}): notificações {"ativadas" if ainfo.get("notifications") else "desativadas"}')
            return '\n'.join(lines)
        res = _dbus_call('AppSettings', 'set', json.dumps(payload, ensure_ascii=False), timeout=10.0)
        if not res.get('ok'):
            raise ZapZapError(_friendly_ctrl_error(res, 'app_settings'))
        ch = ', '.join(res.get('changed') or []) or 'nenhuma chave reconhecida'
        return f'Configurações do ZapZap atualizadas: {ch}.'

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
            contact=contact, phone=phone, group=group,
            is_group=bool(is_group or act == 'abrir_grupo'), account=account,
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
            if not target['phone'] or res.get('error') in ('ambiguous', 'not_found', 'busy', 'invalid_whatsapp_number'):
                raise ZapZapError(_friendly_ctrl_error(res, target['name']))
        if target['phone']:
            _dispatch_uri(build_whatsapp_uri(target['phone']))
            return f'Abrindo conversa de {target["name"]} (+{target["phone"]}) no ZapZap.'
        raise ZapZapError('Ponte /Control do ZapZap indisponível para abrir grupo por nome.')

    if act in ('compose_message', 'escrever_mensagem', 'rascunho', 'send_message', 'enviar_mensagem'):
        send_now = act in ('send_message', 'enviar_mensagem')
        target = _resolve_target(
            contact=contact, phone=phone, group=group,
            is_group=bool(is_group), account=account,
        )
        return _send_or_compose_target(
            target=target,
            clean_msg=str(message or '').strip(),
            send_now=send_now,
            allow_cloud_api=allow_cloud_api,
        )

    raise ZapZapError(
        f'Ação desconhecida em whatsapp_zapzap: "{action}". Use status, accounts, switch_account, '
        'sync_contacts, contacts_search, contacts_list, contact_save, contact_delete, '
        'peek_messages, read_messages, reply_last, list_chats, list_groups, chat_action, '
        'profile_get, profile_set, wa_settings, app_settings, open_app, open_chat, '
        'compose_message ou send_message.'
    )


__all__ = [
    'ZapZapError',
    'build_whatsapp_uri',
    'load_all_contacts',
    'load_synced_contacts',
    'parse_vcard_text',
    'search_contacts',
    'sync_kdeconnect_contacts',
    'sync_wa_web_contacts',
    'whatsapp_zapzap',
]
