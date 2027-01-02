"""App standalone zero-conflito: Minerva Remote (PWA Mobile-First).

Montado em `/minerva-remote` sem tocar em `/manifest.json` nem em `src/app.html`
do Open WebUI, garantindo um WebAPK 100% isolado no Android Chrome.

Rotas públicas (apenas shell estático sem dados sensíveis):
  GET  /minerva-remote                 redireciona 307 para /minerva-remote/ (preservando query)
  GET  /minerva-remote/                HTML shell standalone
  GET  /minerva-remote/manifest.webmanifest  manifest exclusivo (id/scope/start_url = /minerva-remote/)
  GET  /minerva-remote/sw.js           Service Worker com escopo /minerva-remote/
  GET  /minerva-remote/styles.css      folha de estilos OLED mobile-first
  GET  /minerva-remote/app.js          cliente PWA (voz bidirecional + controle do PC)
  GET  /minerva-remote/icons/{name}    ícones PNG dedicados

Rotas autenticadas (`JWT` ou `X-Minerva-Device-Token` / `Bearer mr_...`):
  GET  /minerva-remote/api/whoami      identidade do dispositivo + status HTTPS/Tailscale
  GET  /minerva-remote/api/telemetry   CPU, RAM, bateria, volume, mídia, pipeline e Tailscale
  GET  /minerva-remote/api/screen      captura sob demanda da tela do PC (rate-limit 1 req/s)
  POST /minerva-remote/api/action      ações diretas no PC com whitelist (zero créditos LLM)
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from open_webui.routers.voice import (
    _auth_user_or_device,
    _verify_device_token,
    supervisor,
)

log = logging.getLogger(__name__)
router = APIRouter()

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

STATIC_DIR = REPO_ROOT / 'minerva_remote'
ICONS_DIR = STATIC_DIR / 'icons'

_SAFE_ICON_RE = re.compile(r'^[a-zA-Z0-9._-]+\.png$')
_last_screen_ts = 0.0
_SCREEN_MIN_INTERVAL_S = 1.0
_last_cpu_sample: tuple[int, int] | None = None

MANIFEST: dict[str, Any] = {
    'id': '/minerva-remote/',
    'name': 'Minerva',
    'short_name': 'Minerva',
    'description': 'Acesso remoto e controle completo da sua Minerva no PC.',
    'lang': 'pt-BR',
    'start_url': '/minerva-remote/',
    'scope': '/minerva-remote/',
    'display': 'standalone',
    'display_override': ['standalone', 'minimal-ui'],
    'orientation': 'portrait',
    'background_color': '#080d17',
    'theme_color': '#080d17',
    'categories': ['productivity', 'utilities'],
    'icons': [
        {
            'src': '/minerva-remote/icons/minerva-white-192.png',
            'sizes': '192x192',
            'type': 'image/png',
            'purpose': 'any',
        },
        {
            'src': '/minerva-remote/icons/minerva-white-512.png',
            'sizes': '512x512',
            'type': 'image/png',
            'purpose': 'any',
        },
        {
            'src': '/minerva-remote/icons/minerva-maskable-192.png',
            'sizes': '192x192',
            'type': 'image/png',
            'purpose': 'maskable',
        },
        {
            'src': '/minerva-remote/icons/minerva-maskable-512.png',
            'sizes': '512x512',
            'type': 'image/png',
            'purpose': 'maskable',
        },
    ],
    'shortcuts': [
        {
            'name': 'Orbe',
            'short_name': 'Orbe',
            'url': '/minerva-remote/#orb',
            'icons': [
                {
                    'src': '/minerva-remote/icons/minerva-white-192.png',
                    'sizes': '192x192',
                    'type': 'image/png',
                    'purpose': 'any',
                }
            ],
        },
        {
            'name': 'Controle',
            'short_name': 'Controle',
            'url': '/minerva-remote/#control',
            'icons': [
                {
                    'src': '/minerva-remote/icons/minerva-white-192.png',
                    'sizes': '192x192',
                    'type': 'image/png',
                    'purpose': 'any',
                }
            ],
        },
        {
            'name': 'Conversas',
            'short_name': 'Conversas',
            'url': '/minerva-remote/#sessions',
            'icons': [
                {
                    'src': '/minerva-remote/icons/minerva-white-192.png',
                    'sizes': '192x192',
                    'type': 'image/png',
                    'purpose': 'any',
                }
            ],
        },
    ],
}


# -- Shell público PWA (zero dados sensíveis) ---------------------------------------------


@router.get('')
async def redirect_slash(request: Request):
    target = '/minerva-remote/'
    if request.url.query:
        target = f'{target}?{request.url.query}'
    return RedirectResponse(url=target, status_code=307)


@router.api_route('/', methods=['GET', 'HEAD'])
async def serve_index():
    path = STATIC_DIR / 'index.html'
    if not path.is_file():
        raise HTTPException(status_code=404, detail='index.html não encontrado')
    return FileResponse(path, media_type='text/html; charset=utf-8', headers={'Cache-Control': 'no-cache'})


@router.api_route('/manifest.webmanifest', methods=['GET', 'HEAD'])
async def serve_manifest():
    return JSONResponse(
        content=MANIFEST,
        media_type='application/manifest+json',
        headers={'Cache-Control': 'no-cache'},
    )


@router.api_route('/sw.js', methods=['GET', 'HEAD'])
async def serve_sw():
    path = STATIC_DIR / 'sw.js'
    if not path.is_file():
        raise HTTPException(status_code=404, detail='sw.js não encontrado')
    return FileResponse(
        path,
        media_type='application/javascript; charset=utf-8',
        headers={
            'Service-Worker-Allowed': '/minerva-remote/',
            'Cache-Control': 'no-cache',
        },
    )


@router.api_route('/styles.css', methods=['GET', 'HEAD'])
async def serve_css():
    path = STATIC_DIR / 'styles.css'
    if not path.is_file():
        raise HTTPException(status_code=404, detail='styles.css não encontrado')
    return FileResponse(path, media_type='text/css; charset=utf-8', headers={'Cache-Control': 'no-cache'})


@router.api_route('/app.js', methods=['GET', 'HEAD'])
async def serve_js():
    path = STATIC_DIR / 'app.js'
    if not path.is_file():
        raise HTTPException(status_code=404, detail='app.js não encontrado')
    return FileResponse(path, media_type='application/javascript; charset=utf-8', headers={'Cache-Control': 'no-cache'})


@router.api_route('/orb.js', methods=['GET', 'HEAD'])
async def serve_orb_js():
    path = STATIC_DIR / 'orb.js'
    if not path.is_file():
        raise HTTPException(status_code=404, detail='orb.js não encontrado')
    return FileResponse(path, media_type='application/javascript; charset=utf-8', headers={'Cache-Control': 'no-cache'})


@router.api_route('/sound.js', methods=['GET', 'HEAD'])
async def serve_sound_js():
    path = STATIC_DIR / 'sound.js'
    if not path.is_file():
        raise HTTPException(status_code=404, detail='sound.js não encontrado')
    return FileResponse(path, media_type='application/javascript; charset=utf-8', headers={'Cache-Control': 'no-cache'})


@router.get('/fonts/Inter-Variable.ttf')
async def serve_inter_font():
    path = REPO_ROOT / 'static' / 'assets' / 'fonts' / 'Inter-Variable.ttf'
    if not path.is_file():
        raise HTTPException(status_code=404, detail='Inter-Variable.ttf não encontrada')
    return FileResponse(path, media_type='font/ttf', headers={'Cache-Control': 'public, max-age=604800'})


@router.api_route('/icons/{filename}', methods=['GET', 'HEAD'])
async def serve_icon(filename: str):
    if not _SAFE_ICON_RE.match(filename):
        raise HTTPException(status_code=400, detail='Nome de ícone inválido')
    path = (ICONS_DIR / filename).resolve()
    try:
        path.relative_to(ICONS_DIR.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail='Caminho inválido')
    if not path.is_file():
        raise HTTPException(status_code=404, detail='Ícone não encontrado')
    return FileResponse(path, media_type='image/png', headers={'Cache-Control': 'no-cache, must-revalidate'})


# -- Helpers de sistema -------------------------------------------------------------------


def _gui_env() -> dict[str, str]:
    """Garante D-Bus e Wayland mesmo quando o uvicorn iniciou sem ambiente gráfico."""
    env = dict(os.environ)
    uid = os.getuid()
    runtime_dir = env.get('XDG_RUNTIME_DIR') or f'/run/user/{uid}'
    env.setdefault('XDG_RUNTIME_DIR', runtime_dir)
    if not env.get('DBUS_SESSION_BUS_ADDRESS'):
        bus = Path(runtime_dir) / 'bus'
        if bus.exists():
            env['DBUS_SESSION_BUS_ADDRESS'] = f'unix:path={bus}'
    if not env.get('WAYLAND_DISPLAY'):
        with contextlib.suppress(OSError):
            candidates = sorted(
                p.name for p in Path(runtime_dir).glob('wayland-*') if not p.name.endswith('.lock')
            )
            if candidates:
                env['WAYLAND_DISPLAY'] = candidates[0]
    return env


def _tailscale_info() -> dict[str, Any]:
    try:
        res = subprocess.run(
            ['tailscale', 'status', '--json'],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return {'installed': res.returncode != 127, 'state': 'unavailable', 'url': None}
        data = json.loads(res.stdout)
        state = str(data.get('BackendState') or 'unknown')
        dns = str((data.get('Self') or {}).get('DNSName') or '').rstrip('.')
        ips = (data.get('Self') or {}).get('TailscaleIPs') or []
        url = f'https://{dns}/minerva-remote/' if dns and state == 'Running' else None
        return {
            'installed': True,
            'state': state,
            'dns_name': dns or None,
            'ip': ips[0] if ips else None,
            'url': url,
        }
    except FileNotFoundError:
        return {'installed': False, 'state': 'not_installed', 'url': None}
    except Exception:
        return {'installed': True, 'state': 'error', 'url': None}


def _read_cpu_percent() -> float:
    global _last_cpu_sample
    try:
        line = Path('/proc/stat').read_text(encoding='utf-8').splitlines()[0]
        parts = [int(x) for x in line.split()[1:]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        total = sum(parts)
        prev = _last_cpu_sample
        _last_cpu_sample = (idle, total)
        if prev is not None and total > prev[1]:
            d_total = total - prev[1]
            d_idle = idle - prev[0]
            return round(max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0)), 1)
    except Exception:
        pass
    try:
        load1 = os.getloadavg()[0]
        cpus = os.cpu_count() or 1
        return round(min(100.0, (load1 / cpus) * 100.0), 1)
    except Exception:
        return 0.0


def _read_mem_info() -> dict[str, Any]:
    info: dict[str, int] = {}
    with contextlib.suppress(OSError):
        for line in Path('/proc/meminfo').read_text(encoding='utf-8').splitlines():
            if ':' in line:
                k, v = line.split(':', 1)
                num = v.strip().split()[0]
                if num.isdigit():
                    info[k] = int(num)
    total_kb = info.get('MemTotal', 0)
    avail_kb = info.get('MemAvailable', info.get('MemFree', 0))
    used_kb = max(0, total_kb - avail_kb)
    pct = round((used_kb / total_kb) * 100.0, 1) if total_kb else 0.0
    return {
        'used_gb': round(used_kb / (1024 * 1024), 2),
        'total_gb': round(total_kb / (1024 * 1024), 2),
        'percent': pct,
    }


def _read_battery() -> dict[str, Any] | None:
    base = Path('/sys/class/power_supply')
    if not base.is_dir():
        return None
    for bat in sorted(base.glob('BAT*')):
        try:
            cap = int((bat / 'capacity').read_text(encoding='utf-8').strip())
            status = (bat / 'status').read_text(encoding='utf-8').strip()
            return {'percent': cap, 'status': status, 'charging': status.lower() in ('charging', 'full')}
        except Exception:
            continue
    return None


def _read_uptime_s() -> int:
    with contextlib.suppress(Exception):
        return int(float(Path('/proc/uptime').read_text(encoding='utf-8').split()[0]))
    return 0


def _read_volume() -> dict[str, Any]:
    try:
        res = subprocess.run(
            ['wpctl', 'get-volume', '@DEFAULT_AUDIO_SINK@'],
            capture_output=True,
            text=True,
            timeout=2.0,
            env=_gui_env(),
        )
        txt = (res.stdout or '').strip()
        m = re.search(r'([0-9]+(?:\.[0-9]+)?)', txt)
        pct = int(round(float(m.group(1)) * 100)) if m else 0
        muted = 'MUTED' in txt.upper()
        return {'percent': max(0, min(150, pct)), 'muted': muted}
    except Exception:
        return {'percent': 0, 'muted': False}


def _read_media() -> dict[str, Any]:
    try:
        res = subprocess.run(
            ['playerctl', 'metadata', '--format', '{{status}}||{{title}}||{{artist}}'],
            capture_output=True,
            text=True,
            timeout=2.0,
            env=_gui_env(),
        )
        if res.returncode == 0 and res.stdout.strip():
            parts = (res.stdout.strip().split('||') + ['', '', ''])[:3]
            return {'status': parts[0] or 'Stopped', 'title': parts[1], 'artist': parts[2]}
    except Exception:
        pass
    return {'status': 'Stopped', 'title': '', 'artist': ''}


def _capture_screen_sync() -> tuple[bytes, str]:
    env = _gui_env()
    with tempfile.TemporaryDirectory(prefix='minerva_screen_') as td:
        jpg_path = Path(td) / 'screen.jpg'
        png_path = Path(td) / 'screen.png'
        out_jpg = Path(td) / 'resized.jpg'

        # 1) Tenta spectacle direto em JPG
        try:
            subprocess.run(
                ['spectacle', '-b', '-n', '-f', '-o', str(jpg_path)],
                capture_output=True,
                timeout=5.0,
                env=env,
            )
        except Exception:
            pass

        src_path = jpg_path if jpg_path.is_file() and jpg_path.stat().st_size > 100 else None
        if src_path is None:
            # 2) Fallback spectacle em PNG
            try:
                subprocess.run(
                    ['spectacle', '-b', '-n', '-f', '-o', str(png_path)],
                    capture_output=True,
                    timeout=5.0,
                    env=env,
                )
            except Exception:
                pass
            if png_path.is_file() and png_path.stat().st_size > 100:
                src_path = png_path

        if src_path is None:
            raise RuntimeError('Tela indisponível ou bloqueada')

        # 3) Redimensiona e comprime para JPEG máx. 960px via Python do sistema (Pillow)
        resize_script = (
            'import sys; from PIL import Image; '
            'im=Image.open(sys.argv[1]).convert("RGB"); '
            'w,h=im.size; nw=min(960,w); nh=int(h*(nw/w)) if w else h; '
            'im=(im.resize((nw,nh), Image.Resampling.LANCZOS) if nw<w else im); '
            'im.save(sys.argv[2], "JPEG", quality=68, optimize=True)'
        )
        try:
            r = subprocess.run(
                ['/usr/bin/python3', '-c', resize_script, str(src_path), str(out_jpg)],
                capture_output=True,
                timeout=4.0,
            )
            if r.returncode == 0 and out_jpg.is_file() and out_jpg.stat().st_size > 100:
                return out_jpg.read_bytes(), 'image/jpeg'
        except Exception:
            pass

        media_type = 'image/jpeg' if src_path.suffix.lower() in ('.jpg', '.jpeg') else 'image/png'
        return src_path.read_bytes(), media_type


def _device_name_from_request(request: Request) -> str | None:
    tok = request.headers.get('x-minerva-device-token', '').strip()
    if not tok:
        auth = request.headers.get('authorization', '')
        if auth.lower().startswith('bearer ') and auth[7:].strip().startswith('mr_'):
            tok = auth[7:].strip()
    if not tok:
        return None
    dev = _verify_device_token(tok)
    return str(dev.get('name')) if dev and dev.get('name') else None


def _dnd_action(sub: str) -> str:
    env = _gui_env()
    sub = (sub or 'status').lower().strip()
    try:
        from minerva_voice import actions

        if sub in ('status', 'get'):
            return actions.run_tool('kde_settings', {'domain': 'notifications', 'action': 'status'})
    except Exception:
        pass
    # Fallback direto via D-Bus org.freedesktop.Notifications (KDE Plasma)
    try:
        if sub in ('on', 'enable'):
            res = subprocess.run(
                ['qdbus6', 'org.freedesktop.Notifications', '/org/freedesktop/Notifications',
                 'org.freedesktop.Notifications.Inhibit', 'Minerva Remote', 'Modo Foco', '{}'],
                capture_output=True, text=True, timeout=3.0, env=env,
            )
            return 'Não perturbe ativado.' if res.returncode == 0 else (res.stderr or res.stdout or 'Não foi possível ativar.').strip()
        if sub in ('status', 'get', 'toggle', 'off', 'disable'):
            res = subprocess.run(
                ['qdbus6', 'org.freedesktop.Notifications', '/org/freedesktop/Notifications',
                 'org.freedesktop.Notifications.Inhibited'],
                capture_output=True, text=True, timeout=3.0, env=env,
            )
            inhibited = (res.stdout or '').strip().lower() == 'true'
            if sub in ('status', 'get'):
                return 'Não perturbe está ativo.' if inhibited else 'Não perturbe está desativado.'
            from minerva_voice import actions
            return actions.run_tool('kde_settings', {'domain': 'notifications', 'action': sub})
    except Exception as exc:
        return f'Não consegui consultar o Não Perturbe: {exc}'
    return 'Ação de Não Perturbe inválida.'


def _systemd_state(unit: str, user: bool = True) -> str:
    cmd = ['systemctl', '--user', 'is-active', unit] if user else ['systemctl', 'is-active', unit]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0)
        val = (res.stdout or res.stderr or '').strip().splitlines()
        return val[0].strip() if val else 'unknown'
    except Exception:
        return 'unknown'


def _read_linger() -> bool:
    try:
        import pwd
        username = pwd.getpwuid(os.getuid()).pw_name
        res = subprocess.run(
            ['loginctl', 'show-user', username, '-p', 'Linger', '--value'],
            capture_output=True, text=True, timeout=2.0,
        )
        return (res.stdout or '').strip().lower() == 'yes'
    except Exception:
        return False


def _services_status() -> dict[str, Any]:
    return {
        'backend': _systemd_state('auren-backend.service', user=True),
        'pipeline': _systemd_state('minerva-voz-pipeline.service', user=True),
        'orbe': _systemd_state('minerva-orbe.service', user=True),
        'jarvis': _systemd_state('minerva-voz.service', user=True),
        'tailscaled': _systemd_state('tailscaled.service', user=False),
        'linger': _read_linger(),
    }


def _minerva_service_action_sync(sub: str, confirm: bool) -> Any:
    sub = (sub or 'status').strip().lower()
    if sub == 'status':
        return _services_status()
    if sub == 'start_pipeline':
        subprocess.run(['systemctl', '--user', 'start', 'minerva-voz-pipeline.service'], timeout=8.0, check=False)
        return _services_status()
    if sub == 'restart_pipeline':
        subprocess.run(['systemctl', '--user', 'restart', 'minerva-voz-pipeline.service'], timeout=12.0, check=False)
        return _services_status()
    if sub == 'stop_pipeline':
        if not confirm:
            raise HTTPException(status_code=400, detail='Confirmação obrigatória (confirm: true)')
        subprocess.run(['systemctl', '--user', 'stop', 'minerva-voz-pipeline.service'], timeout=10.0, check=False)
        return _services_status()
    if sub == 'restart_orbe':
        subprocess.run(['systemctl', '--user', 'restart', 'minerva-orbe.service'], timeout=10.0, check=False)
        return _services_status()
    if sub == 'stop_orbe':
        subprocess.run(['systemctl', '--user', 'stop', 'minerva-orbe.service'], timeout=10.0, check=False)
        return _services_status()
    if sub == 'restart_backend':
        if not confirm:
            raise HTTPException(status_code=400, detail='Confirmação obrigatória (confirm: true)')
        subprocess.Popen(
            ['bash', '-c', 'sleep 0.7 && systemctl --user restart auren-backend.service'],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return 'Reiniciando servidor Minerva…'
    raise HTTPException(status_code=400, detail=f'Ação de serviço inválida: {sub}')


def _execute_action_sync(action: str, params: dict[str, Any]) -> Any:
    from minerva_voice import actions

    if action == 'volume':
        sub = str(params.get('action') or 'get').lower()
        val = params.get('value')
        int_val = int(val) if isinstance(val, (int, float)) else None
        return actions.volume(sub, int_val)

    if action == 'media':
        sub = str(params.get('action') or 'status').lower()
        return actions.media(sub)

    if action == 'wallpaper_music':
        args: dict[str, Any] = {'action': str(params.get('action') or 'status')}
        for k in ('query', 'playlist', 'repeat', 'preset', 'position'):
            if params.get(k) is not None:
                args[k] = params[k]
        for k in ('volume', 'seconds'):
            if isinstance(params.get(k), (int, float)):
                args[k] = int(params[k])
        if isinstance(params.get('shuffle'), bool):
            args['shuffle'] = params['shuffle']
        return actions.run_tool('wallpaper_music', args)

    if action == 'whatsapp_peek':
        account = str(params.get('account') or 'all')
        limit = int(params['limit']) if isinstance(params.get('limit'), (int, float)) else 20
        return actions.run_tool('whatsapp_zapzap', {
            'action': 'peek_messages',
            'account': account,
            'limit': max(1, min(60, limit)),
        })

    if action == 'whatsapp_contacts':
        return actions.run_tool('whatsapp_zapzap', {
            'action': 'list_contacts',
            'query': str(params.get('query') or ''),
        })

    if action == 'whatsapp_send':
        msg = str(params.get('message') or '').strip()
        if not msg:
            raise HTTPException(status_code=400, detail='message é obrigatório')
        args = {'action': 'send_message', 'message': msg}
        for k in ('contact', 'group', 'phone', 'account'):
            if params.get(k):
                args[k] = str(params[k])
        if not (args.get('contact') or args.get('group') or args.get('phone')):
            raise HTTPException(status_code=400, detail='Informe contact, group ou phone')
        return actions.run_tool('whatsapp_zapzap', args)

    if action == 'apps_open':
        return actions.run_tool('list_open_apps', {'query': str(params.get('query') or '')})

    if action == 'apps_catalog':
        q = str(params.get('query') or '').strip().lower()
        apps = actions.list_apps()
        items = []
        for a in apps:
            name = str(getattr(a, 'name', '') or '')
            kind = str(getattr(a, 'kind', '') or '')
            cat = str(getattr(a, 'category', '') or '')
            if q and q not in name.lower() and q not in cat.lower() and q not in kind.lower():
                continue
            items.append({'name': name, 'kind': kind, 'category': cat})
            if len(items) >= 60:
                break
        return items

    if action == 'app_open':
        name = str(params.get('name') or '').strip()
        if not name:
            raise HTTPException(status_code=400, detail='name é obrigatório')
        return actions.run_tool('open_app', {'name': name})

    if action == 'app_close':
        name = str(params.get('name') or '').strip()
        if not name:
            raise HTTPException(status_code=400, detail='name é obrigatório')
        return actions.run_tool('close_app', {'name': name, 'force': bool(params.get('force'))})

    if action == 'app_focus':
        app_name = str(params.get('app') or params.get('name') or '').strip()
        if not app_name:
            raise HTTPException(status_code=400, detail='app é obrigatório')
        return actions.run_tool('kwin_windows', {'action': 'focus', 'app': app_name})

    if action == 'agents_status':
        return actions.run_tool('ai_agents_status', {'include_recent': bool(params.get('include_recent', True))})

    if action == 'weather':
        return actions.run_tool('desktop_weather', {'action': 'status'})

    if action == 'routine':
        args = {'action': str(params.get('action') or 'list')}
        if params.get('name'):
            args['name'] = str(params['name'])
        return actions.run_tool('rotina', args)

    if action == 'dnd':
        return _dnd_action(str(params.get('action') or 'status'))

    if action == 'lock_screen':
        if params.get('confirm') is not True:
            raise HTTPException(status_code=400, detail='Confirmação obrigatória (confirm: true)')
        return actions.lock_screen()

    raise HTTPException(status_code=400, detail=f'Ação não suportada: {action}')


# -- Rotas autenticadas -------------------------------------------------------------------


@router.get('/api/whoami')
async def remote_whoami(request: Request, auth=Depends(_auth_user_or_device)):
    ts = await asyncio.to_thread(_tailscale_info)
    device_name = _device_name_from_request(request)
    is_https = request.url.scheme == 'https' or request.headers.get('x-forwarded-proto') == 'https'
    return {
        'ok': True,
        'auth_kind': auth.get('kind', 'device'),
        'device_name': device_name or ('Sessão Web' if auth.get('kind') == 'user' else 'Dispositivo pareado'),
        'hostname': socket.gethostname(),
        'secure_context_hint': is_https or request.url.hostname in ('localhost', '127.0.0.1'),
        'tailscale': ts,
        'tailscale_url': ts.get('url'),
    }


@router.get('/api/telemetry')
async def remote_telemetry(_auth=Depends(_auth_user_or_device)):
    cpu, mem, battery, uptime_s, vol, media, ts, services, running = await asyncio.gather(
        asyncio.to_thread(_read_cpu_percent),
        asyncio.to_thread(_read_mem_info),
        asyncio.to_thread(_read_battery),
        asyncio.to_thread(_read_uptime_s),
        asyncio.to_thread(_read_volume),
        asyncio.to_thread(_read_media),
        asyncio.to_thread(_tailscale_info),
        asyncio.to_thread(_services_status),
        supervisor.running(),
    )
    return {
        'ok': True,
        'cpu_percent': cpu,
        'memory': mem,
        'battery': battery,
        'uptime_s': uptime_s,
        'volume': vol,
        'media': media,
        'pipeline': {'running': running, 'mode': supervisor.mode, 'clients': supervisor.clients},
        'services': services,
        'linger': services.get('linger', False),
        'tailscale': ts,
        'hostname': socket.gethostname(),
    }


@router.get('/api/screen')
async def remote_screen(_auth=Depends(_auth_user_or_device)):
    global _last_screen_ts
    now = time.monotonic()
    if now - _last_screen_ts < _SCREEN_MIN_INTERVAL_S:
        await asyncio.sleep(max(0.0, _SCREEN_MIN_INTERVAL_S - (now - _last_screen_ts)))
    _last_screen_ts = time.monotonic()
    try:
        img_bytes, media_type = await asyncio.to_thread(_capture_screen_sync)
    except RuntimeError as exc:
        return JSONResponse(status_code=503, content={'ok': False, 'detail': str(exc)})
    except Exception as exc:
        log.warning('Falha ao capturar tela para Minerva Remote: %s', exc)
        return JSONResponse(status_code=503, content={'ok': False, 'detail': 'Não foi possível capturar a tela agora'})
    return Response(
        content=img_bytes,
        media_type=media_type,
        headers={'Cache-Control': 'no-store, max-age=0'},
    )


@router.post('/api/action')
async def remote_action(payload: dict = Body(...), _auth=Depends(_auth_user_or_device)):
    action = str(payload.get('action') or '').strip()
    params = payload.get('params') if isinstance(payload.get('params'), dict) else {}
    if not action:
        raise HTTPException(status_code=400, detail='action é obrigatório')

    if action == 'wake_pc_orb':
        ok = await supervisor.send_cmd({'cmd': 'listen'})
        return {'ok': ok, 'action': action, 'result': 'Orbe acordado no PC.' if ok else 'Pipeline de voz indisponível.'}

    if action == 'minerva_service':
        sub = str(params.get('action') or 'status').strip().lower()
        if sub == 'standby':
            ok = await supervisor.send_cmd({'cmd': 'standby'})
            return {'ok': ok, 'action': action, 'result': 'Minerva em espera.' if ok else 'Pipeline indisponível.'}
        if sub == 'pause':
            ok = await supervisor.send_cmd({'cmd': 'pause'})
            return {'ok': ok, 'action': action, 'result': 'Escuta pausada.' if ok else 'Pipeline indisponível.'}
        if sub == 'wake':
            ok = await supervisor.send_cmd({'cmd': 'listen'})
            return {'ok': ok, 'action': action, 'result': 'Ouvindo no PC.' if ok else 'Pipeline indisponível.'}
        result = await asyncio.to_thread(_minerva_service_action_sync, sub, params.get('confirm') is True)
        return {'ok': True, 'action': action, 'result': result}

    if action == 'send_text':
        text = str(params.get('text') or '').strip()
        if not text:
            raise HTTPException(status_code=400, detail='text é obrigatório')
        ok = await supervisor.send_cmd({'cmd': 'text', 'text': text})
        return {'ok': ok, 'action': action, 'result': 'Comando enviado.' if ok else 'Pipeline de voz indisponível.'}

    result = await asyncio.to_thread(_execute_action_sync, action, params)
    return {'ok': True, 'action': action, 'result': result}
