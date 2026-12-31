"""Integração oficial e respeitosa com o ZapZap / WhatsApp instalado no sistema.

Diretrizes de conformidade (WhatsApp / Meta):
- Não faz engenharia reversa do protocolo nem lê cookies/sessões do WhatsApp Web.
- Não faz envio em massa nem automação não solicitada.
- Usa apenas o esquema oficial Click-to-Chat (`whatsapp://send?phone=...&text=...`)
  entregue ao ZapZap já instalado (`/home/cambrith/.local/bin/whatsapp`, que roteia
  via SingleApplication para a instância aberta) — abrindo a conversa com o texto
  preenchido para revisão/envio do usuário.
- Suporte opcional à Meta WhatsApp Cloud API oficial quando `allow_cloud_api=True`
  e `MINERVA_WHATSAPP_CLOUD_TOKEN` + `MINERVA_WHATSAPP_PHONE_ID` estiverem no ambiente.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ZAPZAP_BIN = Path.home() / '.local/bin/whatsapp'
ZAPZAP_DB = Path.home() / '.local/share/WhatsApp/db/zapzap.db'
CONTACTS_PATH = Path.home() / '.config/minerva/whatsapp_contacts.json'


class ZapZapError(Exception):
    pass


def _norm(text: str) -> str:
    text = unicodedata.normalize('NFKD', text.lower())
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


def build_whatsapp_uri(phone: str, message: str = '') -> str:
    """Constrói o deep link oficial Click-to-Chat `whatsapp://send?phone=...&text=...`."""
    digits = _normalize_phone(phone)
    params = {'phone': digits}
    clean_msg = str(message or '').strip()
    if clean_msg:
        params['text'] = clean_msg
    return 'whatsapp://send?' + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


def _read_accounts() -> list[dict[str, Any]]:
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
            ['qdbus6', 'br.cambrith.WhatsAppBadge', '/Badge', 'br.cambrith.WhatsAppBadge.Count'],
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


def _load_contacts() -> list[dict[str, Any]]:
    if not CONTACTS_PATH.is_file():
        return []
    try:
        data = json.loads(CONTACTS_PATH.read_text(encoding='utf-8'))
        if isinstance(data, list):
            return [c for c in data if isinstance(c, dict) and c.get('name') and c.get('phone')]
    except (OSError, ValueError):
        pass
    return []


def _save_contacts(contacts: list[dict[str, Any]]) -> None:
    CONTACTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONTACTS_PATH.write_text(json.dumps(contacts, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    try:
        os.chmod(CONTACTS_PATH, 0o600)
    except OSError:
        pass


def _find_contact(query: str, contacts: list[dict[str, Any]]) -> dict[str, Any] | None:
    qn = _norm(query)
    if not qn:
        return None
    # 1) Match exato em nome ou alias
    for c in contacts:
        names = [c.get('name', ''), *(c.get('aliases') or [])]
        if any(_norm(n) == qn for n in names if n):
            return c
    # 2) Substring em nome ou alias
    for c in contacts:
        names = [c.get('name', ''), *(c.get('aliases') or [])]
        if any(qn in _norm(n) for n in names if n):
            return c
    return None


def _resolve_recipient(contact: str, phone: str) -> tuple[str, str]:
    contacts = _load_contacts()
    if contact:
        hit = _find_contact(contact, contacts)
        if hit is not None:
            return str(hit['name']), _normalize_phone(str(hit['phone']))
        if phone:
            return contact.strip(), _normalize_phone(phone)
        # Se o usuário passou o próprio número no campo contact
        digits = re.sub(r'\D+', '', contact)
        if len(digits) >= 10:
            return digits, _normalize_phone(digits)
        raise ZapZapError(
            f'Contato "{contact}" não está na agenda local do WhatsApp. '
            'Informe o número com DDD para enviar e eu salvo com contact_save.'
        )
    if phone:
        norm_p = _normalize_phone(phone)
        for c in contacts:
            if _normalize_phone(str(c['phone'])) == norm_p:
                return str(c['name']), norm_p
        return f'+{norm_p}', norm_p
    raise ZapZapError('Informe o nome do contato ou o número com DDD.')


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


def whatsapp_zapzap(
    action: str = 'status',
    *,
    contact: str = '',
    phone: str = '',
    message: str = '',
    name: str = '',
    aliases: list[str] | str | None = None,
    account: str = '',
    allow_cloud_api: bool = False,
) -> str:
    """Integração oficial com o ZapZap/WhatsApp instalado (status, agenda local e deep link oficial)."""
    act = _norm(action or 'status').replace(' ', '_')

    if act in ('status', 'accounts', 'contas'):
        running = _is_running()
        unread = _read_unread_count()
        accts = _read_accounts()
        contacts = _load_contacts()
        acct_txt = ', '.join(f'#{a["id"]} {a["name"]} ({"ativa" if a["enabled"] else "inativa"})' for a in accts) or 'nenhuma lida'
        unread_txt = str(unread) if unread is not None else 'indisponível'
        cloud_ok = bool(os.environ.get('MINERVA_WHATSAPP_CLOUD_TOKEN') and os.environ.get('MINERVA_WHATSAPP_PHONE_ID'))
        return (
            f'ZapZap/WhatsApp: {"em execução" if running else "fechado"} | '
            f'Não lidas (badge D-Bus): {unread_txt} | '
            f'Contas ({len(accts)}): {acct_txt} | '
            f'Contatos na agenda local: {len(contacts)} | '
            f'Cloud API oficial: {"configurada" if cloud_ok else "não configurada (usando Click-to-Chat oficial)"}.'
        )

    if act in ('contacts_list', 'list_contacts', 'contatos', 'agenda'):
        contacts = _load_contacts()
        if not contacts:
            return 'A agenda local do WhatsApp ainda está vazia. Use contact_save(name=..., phone=...) para adicionar.'
        lines = []
        for c in sorted(contacts, key=lambda x: _norm(x['name'])):
            al = f' (apelidos: {", ".join(c["aliases"])})' if c.get('aliases') else ''
            acc = f' [conta {c["account"]}]' if c.get('account') else ''
            lines.append(f'- {c["name"]}: +{c["phone"]}{al}{acc}')
        return f'Contatos salvos ({len(lines)}):\n' + '\n'.join(lines)

    if act in ('contact_save', 'add_contact', 'salvar_contato'):
        cname = (name or contact).strip()
        if not cname:
            raise ZapZapError('Informe name para salvar o contato.')
        norm_p = _normalize_phone(phone)
        al_list = _parse_aliases(aliases)
        contacts = _load_contacts()
        existing = next((c for c in contacts if _norm(c['name']) == _norm(cname)), None)
        entry: dict[str, Any] = {'name': cname, 'phone': norm_p, 'aliases': al_list}
        if account:
            entry['account'] = str(account).strip()
        if existing is not None:
            existing.update(entry)
            msg = f'Contato "{cname}" atualizado (+{norm_p}).'
        else:
            contacts.append(entry)
            msg = f'Contato "{cname}" salvo (+{norm_p}).'
        _save_contacts(contacts)
        return msg

    if act in ('contact_delete', 'remove_contact', 'remover_contato'):
        cname = (name or contact).strip()
        if not cname:
            raise ZapZapError('Informe o nome do contato a remover.')
        contacts = _load_contacts()
        kept = [c for c in contacts if _norm(c['name']) != _norm(cname)]
        if len(kept) == len(contacts):
            raise ZapZapError(f'Contato "{cname}" não encontrado na agenda local.')
        _save_contacts(kept)
        return f'Contato "{cname}" removido da agenda local.'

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

    if act in ('open_chat', 'abrir_conversa'):
        label, digits = _resolve_recipient(contact, phone)
        uri = build_whatsapp_uri(digits)
        _dispatch_uri(uri)
        return f'Abrindo conversa de {label} (+{digits}) no ZapZap.'

    if act in ('compose_message', 'send_message', 'enviar_mensagem', 'escrever_mensagem'):
        clean_msg = str(message or '').strip()
        if not clean_msg:
            raise ZapZapError('Informe o texto da mensagem.')
        label, digits = _resolve_recipient(contact, phone)
        if allow_cloud_api and os.environ.get('MINERVA_WHATSAPP_CLOUD_TOKEN') and os.environ.get('MINERVA_WHATSAPP_PHONE_ID'):
            return _send_via_cloud_api(digits, clean_msg)
        uri = build_whatsapp_uri(digits, clean_msg)
        _dispatch_uri(uri)
        return (
            f'Conversa de {label} (+{digits}) aberta no ZapZap com a mensagem preenchida: '
            f'"{clean_msg[:120]}" — pronta para revisar e confirmar o envio.'
        )

    raise ZapZapError(
        f'Ação desconhecida em whatsapp_zapzap: "{action}". Use status, accounts, contacts_list, '
        'contact_save, contact_delete, open_app, open_chat, compose_message ou send_message.'
    )


__all__ = ['ZapZapError', 'build_whatsapp_uri', 'whatsapp_zapzap']
