"""Router da Minerva Dev UI: integra Claude Code CLI + Free Claude Code na interface web."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from open_webui.utils.auth import get_verified_user

# Garante acesso ao pacote compartilhado minerva_dev na raiz do repositório
_REPO_ROOT = str(Path(__file__).resolve().parents[3])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from minerva_dev.claude_harness import (  # noqa: E402
    build_claude_command,
    build_vision_subagent_config,
    filter_claude_stderr,
    list_recent_sessions,
    parse_stream_event,
    quick_side_question,
)
from minerva_dev.fcc_bridge import (  # noqa: E402
    DEFAULT_FCC_TOKEN,
    DEFAULT_FCC_URL,
    DEFAULT_MINERVA_MODE,
    MINERVA_DEV_MODES,
    apply_fcc_config,
    apply_minerva_mode,
    build_claude_env,
    detect_minerva_mode,
    detect_model_modalities,
    ensure_fcc_running,
    fetch_fcc_models,
    fetch_fcc_status,
    format_fcc_cli_model,
    format_model_name,
    format_provider_name,
    is_dev_chat_model,
    is_free_model,
    resolve_turn_model_override,
    supports_tool_result_vision,
)
from minerva_dev.theme import format_tool_summary, translate_tool_name  # noqa: E402

logger = logging.getLogger(__name__)
router = APIRouter()

_ACTIVE_RUNS: dict[str, asyncio.subprocess.Process] = {}


class DevModePayload(BaseModel):
    mode: str | None = None
    model: str | None = None


class DevPickDirPayload(BaseModel):
    start_dir: str | None = None
    initial_dir: str | None = None
    title: str | None = None


class DevMediaAttachment(BaseModel):
    id: str
    name: str
    kind: str  # image | video | audio
    mime_type: str = ""
    url: str = ""


class DevChatPayload(BaseModel):
    prompt: str = Field(default="", max_length=200_000)
    cwd: str | None = None
    session_id: str | None = None
    permission_mode: str = "bypassPermissions"
    model: str | None = None
    effort: str | None = None
    extra_dirs: list[str] = Field(default_factory=list)
    run_id: str | None = None
    media: list[DevMediaAttachment] = Field(default_factory=list)


class DevSideQuestionPayload(BaseModel):
    question: str = Field(min_length=1, max_length=20_000)
    model: str | None = None


class DevStopPayload(BaseModel):
    run_id: str


class DevHistorySavePayload(BaseModel):
    id: str | None = None
    title: str = Field(min_length=1, max_length=200)
    cwd: str = ""
    session_id: str | None = None
    model: str | None = None
    messages: list[dict[str, Any]] = Field(default_factory=list)


def _dev_history_dir(user_id: str) -> Path:
    safe_uid = re.sub(r"[^a-zA-Z0-9_-]", "_", str(user_id or "default"))
    d = Path.home() / ".local" / "share" / "auren" / "dev_sessions" / safe_uid
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_conv_path(user_id: str, conv_id: str) -> Path:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", conv_id)
    if not safe_id:
        raise HTTPException(status_code=400, detail="ID de conversa inválido.")
    return _dev_history_dir(user_id) / f"{safe_id}.json"


def _default_cwd() -> str:
    home = Path.home()
    proj = home / "Projetos"
    if proj.is_dir():
        return str(proj)
    return str(home)


@router.get("/status")
async def dev_status(
    ensure_default: bool = Query(default=False),
    user=Depends(get_verified_user),
) -> dict[str, Any]:
    """Retorna o estado do Free Claude Code, modos Minerva Dev e modelos disponíveis."""
    ensure_fcc_running(DEFAULT_FCC_URL)
    st = fetch_fcc_status(DEFAULT_FCC_URL)
    active_model = st.active_model
    active_mode = detect_minerva_mode(active_model)
    if ensure_default and st.online and not active_model:
        ok, primary, _msg = apply_minerva_mode(DEFAULT_MINERVA_MODE, base_url=DEFAULT_FCC_URL)
        if ok and primary:
            active_model = primary
            active_mode = DEFAULT_MINERVA_MODE
    raw_models = fetch_fcc_models(DEFAULT_FCC_URL)

    formatted_models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_models:
        mid = str(item.get("id") or "")
        if not mid or mid in seen:
            continue
        prov_id = str(item.get("provider") or (mid.split("/")[0] if "/" in mid else ""))
        if not is_free_model(mid, prov_id) or not is_dev_chat_model(mid):
            continue
        seen.add(mid)
        formatted_models.append(
            {
                "id": mid,
                "name": format_model_name(mid),
                "provider_id": prov_id,
                "provider_name": format_provider_name(prov_id),
                "modalities": detect_model_modalities(mid),
            }
        )

    modes = [
        {
            "id": mid,
            "label": cfg["label"],
            "description": cfg["description"],
            "model": cfg["model"],
            "model_name": format_model_name(cfg["model"]),
            "fallbacks": cfg["fallbacks"],
            "modalities": detect_model_modalities(cfg["model"]),
        }
        for mid, cfg in MINERVA_DEV_MODES.items()
    ]

    return {
        "fcc_online": st.online,
        "fcc_url": st.url,
        "claude_installed": st.claude_installed,
        "active_model": active_model,
        "active_model_name": format_model_name(active_model),
        "active_model_modalities": detect_model_modalities(active_model),
        "active_mode": active_mode,
        "providers": [
            {"id": p, "name": format_provider_name(p)}
            for p in st.configured_providers
        ],
        "modes": modes,
        "models": formatted_models,
        "default_cwd": _default_cwd(),
    }


@router.post("/mode")
async def dev_set_mode(
    payload: DevModePayload, user=Depends(get_verified_user)
) -> dict[str, Any]:
    """Alterna o modo (harmonia/sabia/impeto) ou define um modelo manual no FCC."""
    if payload.mode:
        ok, primary, msg = apply_minerva_mode(payload.mode, base_url=DEFAULT_FCC_URL)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {
            "ok": True,
            "mode": payload.mode,
            "model": primary,
            "model_name": format_model_name(primary),
            "modalities": detect_model_modalities(primary),
            "message": msg,
        }

    if payload.model:
        ok, msg = apply_fcc_config(
            {"MODEL": payload.model, "MODEL_FALLBACKS": ""},
            base_url=DEFAULT_FCC_URL,
        )
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {
            "ok": True,
            "mode": detect_minerva_mode(payload.model),
            "model": payload.model,
            "model_name": format_model_name(payload.model),
            "modalities": detect_model_modalities(payload.model),
            "message": f"Modelo alterado para {format_model_name(payload.model)}.",
        }

    raise HTTPException(status_code=400, detail="Informe 'mode' ou 'model'.")


@router.get("/dirs")
async def dev_list_dirs(
    path: str | None = Query(default=None), user=Depends(get_verified_user)
) -> dict[str, Any]:
    """Lista subpastas para o seletor de diretório do projeto."""
    target = Path(path).expanduser() if path else Path(_default_cwd())
    if not target.exists() or not target.is_dir():
        target = Path.home()

    dirs: list[dict[str, str]] = []
    try:
        for entry in sorted(target.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_dir() and not entry.name.startswith("."):
                dirs.append({"name": entry.name, "path": str(entry)})
    except PermissionError:
        pass

    parent = str(target.parent) if target.parent != target else ""
    return {
        "current": str(target),
        "parent": parent,
        "directories": dirs[:80],
    }


@router.post("/pick-dir")
async def dev_pick_dir(
    payload: DevPickDirPayload, user=Depends(get_verified_user)
) -> dict[str, Any]:
    """Abre o seletor nativo de pastas do KDE Plasma via xdg-desktop-portal."""
    initial_dir = _default_cwd()
    raw_dir = (payload.start_dir or payload.initial_dir or "").strip()
    if raw_dir:
        cand = Path(raw_dir).expanduser()
        if cand.is_dir():
            initial_dir = str(cand)

    title = (payload.title or "Selecionar pasta").strip() or "Selecionar pasta"
    chosen = ""
    portal_script = (
        "import os, sys, uuid\n"
        "from urllib.parse import unquote, urlparse\n"
        "from gi.repository import GLib, Gio\n"
        "title = sys.argv[1]\n"
        "initial_dir = sys.argv[2] if len(sys.argv) > 2 else ''\n"
        "bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)\n"
        "sender = bus.get_unique_name()[1:].replace('.', '_')\n"
        "token = f'minerva_{os.getpid()}_{uuid.uuid4().hex[:8]}'\n"
        "req_path = f'/org/freedesktop/portal/desktop/request/{sender}/{token}'\n"
        "loop = GLib.MainLoop()\n"
        "chosen = []\n"
        "done = [False]\n"
        "def _finish():\n"
        "    if not done[0]:\n"
        "        done[0] = True\n"
        "        if loop.is_running():\n"
        "            loop.quit()\n"
        "    return False\n"
        "def on_response(conn, sender_name, obj_path, iface, sig, params, user_data):\n"
        "    code, results = params.unpack()\n"
        "    if code == 0:\n"
        "        for u in results.get('uris') or []:\n"
        "            if isinstance(u, str) and u.startswith('file://'):\n"
        "                chosen.append(unquote(urlparse(u).path))\n"
        "    _finish()\n"
        "sub_id = bus.signal_subscribe(\n"
        "    'org.freedesktop.portal.Desktop',\n"
        "    'org.freedesktop.portal.Request',\n"
        "    'Response',\n"
        "    req_path,\n"
        "    None,\n"
        "    Gio.DBusSignalFlags.NONE,\n"
        "    on_response,\n"
        "    None,\n"
        ")\n"
        "opts = {\n"
        "    'handle_token': GLib.Variant('s', token),\n"
        "    'directory': GLib.Variant('b', True),\n"
        "    'modal': GLib.Variant('b', True),\n"
        "}\n"
        "if initial_dir and os.path.isdir(initial_dir):\n"
        "    opts['current_folder'] = GLib.Variant('ay', os.fsencode(initial_dir) + b'\\x00')\n"
        "timeout_id = GLib.timeout_add_seconds(180, _finish)\n"
        "try:\n"
        "    bus.call_sync(\n"
        "        'org.freedesktop.portal.Desktop',\n"
        "        '/org/freedesktop/portal/desktop',\n"
        "        'org.freedesktop.portal.FileChooser',\n"
        "        'OpenFile',\n"
        "        GLib.Variant('(ssa{sv})', ('', title, opts)),\n"
        "        GLib.VariantType('(o)'),\n"
        "        Gio.DBusCallFlags.NONE,\n"
        "        15000,\n"
        "        None,\n"
        "    )\n"
        "    if not done[0]:\n"
        "        loop.run()\n"
        "finally:\n"
        "    GLib.source_remove(timeout_id)\n"
        "    bus.signal_unsubscribe(sub_id)\n"
        "if chosen:\n"
        "    print(chosen[0])\n"
    )
    sys_python = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else (shutil.which("python3") or sys.executable)

    try:
        proc = await asyncio.create_subprocess_exec(
            sys_python,
            "-c",
            portal_script,
            title,
            initial_dir,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=185.0)
        if proc.returncode == 0:
            chosen = stdout.decode("utf-8", errors="replace").strip()
        else:
            err_txt = stderr.decode("utf-8", errors="replace").strip()
            logger.warning("Portal FileChooser DBus falhou (rc=%s): %s", proc.returncode, err_txt)
            raise RuntimeError(f"Portal FileChooser rc={proc.returncode}")
    except asyncio.TimeoutError:
        return {"path": "", "cancelled": True}
    except Exception as exc:
        logger.warning("Fallback para zenity ao abrir seletor KDE: %s", exc)
        zenity_bin = shutil.which("zenity")
        if zenity_bin:
            try:
                proc = await asyncio.create_subprocess_exec(
                    zenity_bin,
                    "--file-selection",
                    "--directory",
                    f"--title={title}",
                    f"--filename={initial_dir.rstrip('/')}/",
                    env={**os.environ, "GTK_USE_PORTAL": "1"},
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=180.0)
                if proc.returncode == 0:
                    chosen = stdout.decode("utf-8", errors="replace").strip()
            except Exception:
                chosen = ""

    return {"path": chosen, "cancelled": not bool(chosen)}


@router.get("/sessions")
async def dev_sessions(
    cwd: str | None = Query(default=None), user=Depends(get_verified_user)
) -> dict[str, Any]:
    """Lista sessões recentes do Claude Code para a pasta informada (ou $HOME no modo sem pasta)."""
    folder = cwd.strip() if cwd and cwd.strip() else str(Path.home())
    return {"cwd": folder, "sessions": list_recent_sessions(folder, limit=12)}


@router.get("/history")
async def dev_list_history(user=Depends(get_verified_user)) -> dict[str, Any]:
    """Lista exclusivamente as conversas criadas na Minerva Dev."""
    hdir = _dev_history_dir(getattr(user, "id", "default"))
    items: list[dict[str, Any]] = []
    for p in hdir.glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            items.append(
                {
                    "id": data.get("id") or p.stem,
                    "title": data.get("title") or "Sessão Minerva Dev",
                    "cwd": data.get("cwd") or "",
                    "session_id": data.get("session_id"),
                    "model": data.get("model"),
                    "updated_at": float(data.get("updated_at") or p.stat().st_mtime),
                }
            )
        except Exception:
            continue
    items.sort(key=lambda x: x["updated_at"], reverse=True)
    return {"items": items[:100]}


@router.get("/history/{conv_id}")
async def dev_get_history(conv_id: str, user=Depends(get_verified_user)) -> dict[str, Any]:
    """Carrega uma conversa exclusiva da Minerva Dev."""
    path = _safe_conv_path(getattr(user, "id", "default"), conv_id)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Conversa Dev não encontrada.")
    return json.loads(path.read_text(encoding="utf-8"))


@router.post("/history")
async def dev_save_history(
    payload: DevHistorySavePayload, user=Depends(get_verified_user)
) -> dict[str, Any]:
    """Salva ou atualiza uma conversa exclusiva da Minerva Dev."""
    uid = getattr(user, "id", "default")
    conv_id = re.sub(r"[^a-zA-Z0-9_-]", "", payload.id or "") or uuid.uuid4().hex[:12]
    path = _safe_conv_path(uid, conv_id)
    record = {
        "id": conv_id,
        "title": payload.title.strip()[:200],
        "cwd": payload.cwd,
        "session_id": payload.session_id,
        "model": payload.model,
        "updated_at": time.time(),
        "messages": payload.messages,
    }
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return {
        "id": conv_id,
        "title": record["title"],
        "cwd": record["cwd"],
        "session_id": record["session_id"],
        "model": record["model"],
        "updated_at": record["updated_at"],
    }


@router.delete("/history/{conv_id}")
async def dev_delete_history(conv_id: str, user=Depends(get_verified_user)) -> dict[str, Any]:
    """Remove uma conversa exclusiva da Minerva Dev."""
    path = _safe_conv_path(getattr(user, "id", "default"), conv_id)
    if path.is_file():
        path.unlink()
    return {"ok": True}


_IGNORE_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".svelte-kit",
        "dist",
        "build",
        ".next",
        ".nuxt",
        "target",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "coverage",
        ".cache",
    }
)


def _sanitize_tool_input(tool_name: str, tool_input: dict[str, Any] | None) -> dict[str, Any]:
    """Extrai os campos úteis de entrada da ferramenta para renderização rica na UI."""
    if not isinstance(tool_input, dict):
        return {}
    out: dict[str, Any] = {}
    if tool_name == "TodoWrite":
        todos = tool_input.get("todos")
        if isinstance(todos, list):
            clean_todos = []
            for item in todos[:40]:
                if isinstance(item, dict):
                    clean_todos.append(
                        {
                            "content": str(item.get("content") or item.get("activeForm") or "")[:200],
                            "status": str(item.get("status") or "pending"),
                            "priority": str(item.get("priority") or ""),
                        }
                    )
            out["todos"] = clean_todos
        return out

    if tool_name in {"Edit", "MultiEdit"}:
        if tool_input.get("file_path"):
            out["file_path"] = str(tool_input["file_path"])
        if isinstance(tool_input.get("old_string"), str):
            out["old_string"] = tool_input["old_string"][:2400]
        if isinstance(tool_input.get("new_string"), str):
            out["new_string"] = tool_input["new_string"][:2400]
        if isinstance(tool_input.get("edits"), list):
            out["edits_count"] = len(tool_input["edits"])
            first = tool_input["edits"][0] if tool_input["edits"] else None
            if isinstance(first, dict):
                out["old_string"] = str(first.get("old_string") or "")[:1600]
                out["new_string"] = str(first.get("new_string") or "")[:1600]
        return out

    if tool_name == "Write":
        if tool_input.get("file_path"):
            out["file_path"] = str(tool_input["file_path"])
        content = tool_input.get("content")
        if isinstance(content, str):
            out["lines"] = content.count("\n") + 1
            out["preview"] = content[:1600]
        return out

    if tool_name == "Bash":
        if tool_input.get("command"):
            out["command"] = str(tool_input["command"])[:1600]
        if tool_input.get("description"):
            out["description"] = str(tool_input["description"])[:240]
        return out

    if tool_name == "Read":
        for k in ("file_path", "offset", "limit"):
            if k in tool_input and tool_input[k] is not None:
                out[k] = tool_input[k]
        return out

    if tool_name in {"Glob", "Grep"}:
        for k in ("pattern", "path", "glob"):
            if tool_input.get(k):
                out[k] = str(tool_input[k])[:300]
        return out

    for k, v in list(tool_input.items())[:6]:
        if isinstance(v, (str, int, float, bool)):
            out[k] = v if not isinstance(v, str) else v[:400]
    return out


@router.get("/git")
async def dev_git_status(
    cwd: str | None = Query(default=None), user=Depends(get_verified_user)
) -> dict[str, Any]:
    """Retorna branch atual e arquivos modificados (git status + numstat) para o painel lateral."""
    if not cwd or not cwd.strip():
        return {"is_git": False, "branch": "", "files": []}
    folder = cwd.strip()
    if not os.path.isdir(folder):
        return {"is_git": False, "branch": "", "files": []}
    try:
        br = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=folder,
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if br.returncode != 0:
            return {"is_git": False, "branch": "", "files": []}
        branch = br.stdout.strip()

        st = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=folder,
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        stats: dict[str, tuple[int, int]] = {}
        for diff_args in (["git", "diff", "--numstat"], ["git", "diff", "--cached", "--numstat"]):
            ns = subprocess.run(
                diff_args,
                cwd=folder,
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            for line in ns.stdout.splitlines():
                parts = line.split("\t", 2)
                if len(parts) == 3:
                    a = int(parts[0]) if parts[0].isdigit() else 0
                    d = int(parts[1]) if parts[1].isdigit() else 0
                    prev_a, prev_d = stats.get(parts[2], (0, 0))
                    stats[parts[2]] = (prev_a + a, prev_d + d)

        files: list[dict[str, Any]] = []
        for line in st.stdout.splitlines():
            if len(line) < 4:
                continue
            code = line[:2].strip() or "M"
            fpath = line[3:].strip().strip('"')
            if " -> " in fpath:
                fpath = fpath.split(" -> ", 1)[1].strip('"')
            added, removed = stats.get(fpath, (0, 0))
            if code == "??" and added == 0:
                full = Path(folder) / fpath
                if full.is_file() and full.stat().st_size <= 256_000:
                    try:
                        added = full.read_text(encoding="utf-8", errors="ignore").count("\n") + 1
                    except OSError:
                        pass
            files.append(
                {
                    "path": fpath,
                    "status": code,
                    "added": added,
                    "removed": removed,
                }
            )
        return {"is_git": True, "branch": branch, "files": files[:100]}
    except Exception:
        return {"is_git": False, "branch": "", "files": []}


@router.get("/git/diff")
async def dev_git_diff(
    cwd: str | None = Query(default=None),
    file: str = Query(...),
    user=Depends(get_verified_user),
) -> dict[str, Any]:
    """Retorna o diff unificado (unstaged, staged ou arquivo novo) de um arquivo no repositório."""
    folder = cwd or _default_cwd()
    if not os.path.isdir(folder):
        raise HTTPException(status_code=400, detail="Pasta inválida.")
    try:
        res = subprocess.run(
            ["git", "diff", "--", file],
            cwd=folder,
            capture_output=True,
            text=True,
            timeout=4.0,
        )
        diff_txt = res.stdout
        if not diff_txt.strip():
            cached = subprocess.run(
                ["git", "diff", "--cached", "--", file],
                cwd=folder,
                capture_output=True,
                text=True,
                timeout=4.0,
            )
            diff_txt = cached.stdout
        if not diff_txt.strip():
            # Arquivo novo (untracked): gera diff sintético com todas as linhas como adição
            root = Path(folder).resolve()
            target = (root / file).resolve()
            if str(target).startswith(str(root)) and target.is_file() and target.stat().st_size <= 128_000:
                raw_bytes = target.read_bytes()
                if b"\x00" not in raw_bytes[:1024]:
                    lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
                    header = f"--- /dev/null\n+++ b/{file}\n@@ -0,0 +1,{len(lines)} @@\n"
                    diff_txt = header + "\n".join(f"+{ln}" for ln in lines[:600])
                    if len(lines) > 600:
                        diff_txt += f"\n... (+{len(lines) - 600} linhas omitidas)"
        if len(diff_txt) > 40000:
            diff_txt = diff_txt[:40000] + "\n... (diff truncado)"
        return {"file": file, "diff": diff_txt or "(sem diff unificado — arquivo binário ou sem mudanças)"}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None


@router.get("/files")
async def dev_list_files(
    cwd: str | None = Query(default=None),
    q: str = Query(default=""),
    limit: int = Query(default=120, ge=1, le=500),
    user=Depends(get_verified_user),
) -> dict[str, Any]:
    """Lista arquivos do projeto ou do PC (modo sem pasta ou caminhos absolutos / e ~) para @arquivo."""
    raw_query = q.strip()
    folderless = not bool(cwd and cwd.strip())

    # Suporte direto a caminhos absolutos (ex.: @/etc/portage ou @~/Documentos/)
    if raw_query.startswith("/") or raw_query.startswith("~"):
        expanded = os.path.expanduser(raw_query)
        target_p = Path(expanded)
        if raw_query.endswith("/") and target_p.is_dir():
            search_dir = target_p
            name_prefix = ""
        else:
            search_dir = target_p.parent
            name_prefix = target_p.name.lower()
        results: list[dict[str, Any]] = []
        if search_dir.is_dir():
            try:
                entries = sorted(
                    search_dir.iterdir(),
                    key=lambda p: (0 if p.is_dir() else 1, p.name.lower()),
                )
                for entry in entries:
                    if name_prefix and name_prefix not in entry.name.lower():
                        continue
                    full_str = str(entry) + ("/" if entry.is_dir() else "")
                    ext = "dir" if entry.is_dir() else entry.suffix.lstrip(".").lower()
                    results.append({"path": full_str, "name": entry.name, "ext": ext})
                    if len(results) >= limit:
                        break
            except PermissionError:
                pass
        return {"cwd": str(search_dir), "files": results, "total": len(results)}

    root = Path.home() if folderless else Path(cwd.strip()).expanduser()
    if not root.is_dir():
        return {"cwd": str(root), "files": [], "total": 0}

    query = raw_query.lower()
    results = []
    scanned = 0
    max_scan = 2500 if folderless else 4000
    max_depth = 2 if folderless else 12

    # Busca em largura (BFS) no modo PC inteiro para priorizar pastas principais do usuário
    from collections import deque

    queue: deque[tuple[Path, int]] = deque([(root, 0)])
    while queue and scanned <= max_scan:
        cur_dir, depth = queue.popleft()
        try:
            entries = sorted(cur_dir.iterdir(), key=lambda p: (0 if p.is_file() else 1, p.name.lower()))
        except (PermissionError, OSError):
            continue

        rel_dir = os.path.relpath(str(cur_dir), str(root))
        for entry in entries:
            name = entry.name
            if entry.is_dir():
                if name in _IGNORE_DIRS or name.startswith("."):
                    continue
                if depth < max_depth:
                    queue.append((entry, depth + 1))
                continue
            if name.startswith(".") and name not in {".env.example", ".gitignore", ".eslintrc.cjs", ".bashrc", ".zshrc"}:
                continue
            rel_path = name if rel_dir == "." else os.path.join(rel_dir, name)
            display_path = str(entry) if folderless else rel_path
            scanned += 1
            if scanned > max_scan:
                break
            if query and query not in display_path.lower():
                continue
            ext = entry.suffix.lstrip(".").lower()
            results.append({"path": display_path, "name": name, "ext": ext})
            if len(results) >= limit and not query:
                break
        if len(results) >= limit and not query:
            break

    if query:
        results.sort(
            key=lambda it: (
                0 if it["name"].lower().startswith(query) else 1 if query in it["name"].lower() else 2,
                len(it["path"]),
            )
        )
        results = results[:limit]

    return {"cwd": str(root), "files": results, "total": len(results)}


@router.get("/file")
async def dev_read_file(
    cwd: str | None = Query(default=None),
    path: str = Query(...),
    user=Depends(get_verified_user),
) -> dict[str, Any]:
    """Lê um arquivo acessível pelo usuário (relativo ao workspace ou caminho absoluto)."""
    folder = cwd.strip() if cwd and cwd.strip() else str(Path.home())
    raw_path = Path(path).expanduser()
    if raw_path.is_absolute():
        target = raw_path.resolve()
    else:
        target = (Path(folder).expanduser().resolve() / raw_path).resolve()
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Arquivo não encontrado.")
    size = target.stat().st_size
    if size > 1_048_576:
        raise HTTPException(status_code=413, detail="Arquivo muito grande para pré-visualização (>1 MB).")
    raw = target.read_bytes()
    if b"\x00" in raw[:2048]:
        return {"path": str(path), "binary": True, "size": size, "content": "", "lines": 0}
    text = raw.decode("utf-8", errors="replace")
    truncated = len(text) > 96_000
    if truncated:
        text = text[:96_000]
    return {
        "path": str(path),
        "binary": False,
        "size": size,
        "lines": text.count("\n") + 1,
        "truncated": truncated,
        "content": text,
    }


@router.get("/project-info")
async def dev_project_info(
    cwd: str | None = Query(default=None), user=Depends(get_verified_user)
) -> dict[str, Any]:
    """Detecta stack, arquivos de memória/contexto e commits recentes do projeto ativo (ou perfil do PC)."""
    folderless = not bool(cwd and cwd.strip())
    if folderless:
        memory_files: list[dict[str, Any]] = []
        sys_profile = Path.home() / ".local" / "share" / "auren" / "minerva_system_profile.md"
        if sys_profile.is_file():
            try:
                content = sys_profile.read_text(encoding="utf-8", errors="replace")
                memory_files.append(
                    {
                        "name": "minerva_system_profile.md",
                        "size": sys_profile.stat().st_size,
                        "lines": content.count("\n") + 1,
                        "preview": content[:800],
                    }
                )
            except OSError:
                pass
        return {
            "stack": ["PC inteiro", "Gentoo Linux"],
            "memory_files": memory_files,
            "recent_commits": [],
        }

    folder = cwd.strip()
    root = Path(folder).expanduser()
    if not root.is_dir():
        return {"stack": [], "memory_files": [], "recent_commits": []}

    stack: list[str] = []
    markers = [
        ("package.json", "Node.js"),
        ("svelte.config.js", "SvelteKit"),
        ("next.config.js", "Next.js"),
        ("next.config.mjs", "Next.js"),
        ("next.config.ts", "Next.js"),
        ("tsconfig.json", "TypeScript"),
        ("tailwind.config.js", "Tailwind"),
        ("tailwind.config.ts", "Tailwind"),
        ("pyproject.toml", "Python"),
        ("requirements.txt", "Python"),
        ("Cargo.toml", "Rust"),
        ("go.mod", "Go"),
        ("Dockerfile", "Docker"),
        ("docker-compose.yaml", "Compose"),
        ("docker-compose.yml", "Compose"),
    ]
    seen_stack: set[str] = set()
    for fname, label in markers:
        if (root / fname).exists() and label not in seen_stack:
            seen_stack.add(label)
            stack.append(label)

    memory_files: list[dict[str, Any]] = []
    for mname in ("MINERVA.md", "CLAUDE.md", "AGENTS.md", "AUREN.md", "README.md"):
        mp = root / mname
        if mp.is_file():
            try:
                content = mp.read_text(encoding="utf-8", errors="replace")
                memory_files.append(
                    {
                        "name": mname,
                        "size": mp.stat().st_size,
                        "lines": content.count("\n") + 1,
                        "preview": content[:800],
                    }
                )
            except OSError:
                pass

    recent_commits: list[dict[str, str]] = []
    try:
        log = subprocess.run(
            ["git", "log", "-n", "5", "--pretty=format:%h|%s|%cr"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=2.5,
        )
        if log.returncode == 0:
            for ln in log.stdout.splitlines():
                parts = ln.split("|", 2)
                if len(parts) == 3:
                    recent_commits.append({"hash": parts[0], "subject": parts[1], "when": parts[2]})
    except Exception:
        pass

    return {
        "stack": stack[:8],
        "memory_files": memory_files,
        "recent_commits": recent_commits,
    }


@router.post("/side-question")
async def dev_side_question(
    payload: DevSideQuestionPayload, user=Depends(get_verified_user)
) -> dict[str, Any]:
    """Responde uma pergunta paralela (/paralela) sem alterar o contexto da sessão principal."""
    ensure_fcc_running(DEFAULT_FCC_URL)
    st = fetch_fcc_status(DEFAULT_FCC_URL)
    model = payload.model or st.active_model
    if not model:
        raise HTTPException(status_code=400, detail="Nenhum modelo ativo configurado no FCC.")
    ok, answer = await asyncio.to_thread(
        quick_side_question,
        payload.question,
        model=model,
        fcc_url=DEFAULT_FCC_URL,
        fcc_token=DEFAULT_FCC_TOKEN,
    )
    if not ok:
        raise HTTPException(status_code=502, detail=answer)
    return {
        "ok": True,
        "model": model,
        "model_name": format_model_name(model),
        "answer": answer,
    }


_MAX_MEDIA_UPLOAD_BYTES = 50 * 1024 * 1024
_MAX_LOCAL_IMAGE_BYTES = 15 * 1024 * 1024
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"})
_VIDEO_EXTS = frozenset({".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v"})
_AUDIO_EXTS = frozenset({".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac", ".opus"})

_EXT_DEFAULT_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".m4v": "video/x-m4v",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".opus": "audio/opus",
}


def _dev_media_dir(user_id: str) -> Path:
    safe_uid = re.sub(r"[^a-zA-Z0-9_-]", "_", str(user_id or "default"))
    d = Path.home() / ".local" / "share" / "auren" / "dev_media" / safe_uid
    d.mkdir(parents=True, exist_ok=True)
    return d


def _classify_media(filename: str, content_type: str | None) -> tuple[str, str] | None:
    ext = Path(filename or "").suffix.lower()
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ext in _IMAGE_EXTS:
        return "image", (ct if ct.startswith("image/") else _EXT_DEFAULT_MIME.get(ext, "image/png"))
    if ext in _VIDEO_EXTS:
        return "video", (ct if ct.startswith("video/") else _EXT_DEFAULT_MIME.get(ext, "video/mp4"))
    if ext in _AUDIO_EXTS:
        return "audio", (ct if ct.startswith("audio/") else _EXT_DEFAULT_MIME.get(ext, "audio/mpeg"))
    if ct.startswith("image/"):
        return "image", ct
    if ct.startswith("video/"):
        return "video", ct
    if ct.startswith("audio/"):
        return "audio", ct
    return None


def _read_fcc_env_key(env_key: str) -> str:
    """Lê uma chave de API configurada no ambiente ou em ~/.fcc/.env."""
    val = (os.getenv(env_key) or "").strip()
    if not val:
        env_path = Path.home() / ".fcc" / ".env"
        if env_path.is_file():
            try:
                for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#") or "=" not in stripped:
                        continue
                    k, raw_v = stripped.split("=", 1)
                    if k.strip() == env_key:
                        val = raw_v.strip().strip("'\"")
                        break
            except OSError:
                val = ""
    if not val:
        return ""
    if val.startswith("["):
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list) and parsed:
                val = str(parsed[0]).strip()
        except ValueError:
            pass
    if "," in val:
        val = val.split(",", 1)[0].strip()
    return val


def _probe_media_info(path: Path) -> dict[str, Any]:
    """Extrai duração, resolução, codecs e tags via ffprobe."""
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin or not path.is_file():
        return {}
    try:
        res = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=6.0,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return {}
        raw = json.loads(res.stdout)
    except Exception:
        return {}

    fmt = raw.get("format") or {}
    streams = raw.get("streams") or []
    info: dict[str, Any] = {}
    try:
        dur = float(fmt.get("duration") or 0)
        if dur > 0:
            info["duration_sec"] = round(dur, 2)
    except (TypeError, ValueError):
        pass
    if fmt.get("bit_rate"):
        info["bit_rate"] = fmt["bit_rate"]
    tags = fmt.get("tags") or {}
    clean_tags = {
        k: str(v)[:160]
        for k, v in tags.items()
        if str(k).lower() in {"title", "artist", "album", "genre", "date", "track"} and v
    }
    if clean_tags:
        info["tags"] = clean_tags
    for st in streams:
        if not isinstance(st, dict):
            continue
        ctype = st.get("codec_type")
        if ctype == "video" and "video_codec" not in info:
            info["video_codec"] = st.get("codec_name")
            if st.get("width") and st.get("height"):
                info["width"] = int(st["width"])
                info["height"] = int(st["height"])
        elif ctype == "audio" and "audio_codec" not in info:
            info["audio_codec"] = st.get("codec_name")
            if st.get("sample_rate"):
                info["sample_rate"] = st.get("sample_rate")
    return info


def _encode_image_for_llm(
    img_path: Path, max_dim: int = 1600, max_bytes: int = 2_000_000
) -> tuple[str, str]:
    """Redimensiona/comprime imagem para payload base64 Anthropic se necessário."""
    raw = img_path.read_bytes()
    ext = img_path.suffix.lower()
    mime = _EXT_DEFAULT_MIME.get(ext, "image/png")
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".gif"} and len(raw) <= max_bytes:
        try:
            from PIL import Image

            with Image.open(io.BytesIO(raw)) as im:
                if max(im.size) <= max_dim:
                    return mime, base64.b64encode(raw).decode("ascii")
        except Exception:
            return mime, base64.b64encode(raw).decode("ascii")

    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as im:
            im.thumbnail((max_dim, max_dim))
            out = io.BytesIO()
            if im.mode in ("RGBA", "LA", "P"):
                im.convert("RGB").save(out, format="JPEG", quality=86, optimize=True)
            else:
                im.save(out, format="JPEG", quality=86, optimize=True)
            return "image/jpeg", base64.b64encode(out.getvalue()).decode("ascii")
    except Exception:
        return mime, base64.b64encode(raw).decode("ascii")


def _extract_video_keyframes(path: Path, max_frames: int = 6) -> list[tuple[str, str]]:
    """Extrai keyframes JPEG espaçados ao longo do vídeo usando ffmpeg."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not path.is_file():
        return []
    probe = _probe_media_info(path)
    duration = float(probe.get("duration_sec") or 0.0)
    if duration > 1.0:
        timestamps = [
            max(0.1, min(duration - 0.1, duration * (i + 0.5) / max_frames))
            for i in range(max_frames)
        ]
    else:
        timestamps = [0.0]

    frames: list[tuple[str, str]] = []
    for ts in timestamps:
        try:
            proc = subprocess.run(
                [
                    ffmpeg_bin,
                    "-ss",
                    f"{ts:.2f}",
                    "-i",
                    str(path),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale='min(960,iw)':-2",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "mjpeg",
                    "-q:v",
                    "4",
                    "pipe:1",
                ],
                capture_output=True,
                timeout=8.0,
            )
            if proc.returncode == 0 and proc.stdout:
                frames.append(("image/jpeg", base64.b64encode(proc.stdout).decode("ascii")))
        except Exception:
            continue
    return frames


def _extract_audio_mp3(path: Path, max_seconds: int = 180) -> bytes | None:
    """Converte áudio ou faixa sonora de vídeo para MP3 96kbps limitado para envio em API."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not path.is_file():
        return None
    try:
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-i",
                str(path),
                "-vn",
                "-t",
                str(max_seconds),
                "-acodec",
                "libmp3lame",
                "-b:a",
                "96k",
                "-ac",
                "1",
                "-f",
                "mp3",
                "pipe:1",
            ],
            capture_output=True,
            timeout=15.0,
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    except Exception:
        return None
    return None


async def _analyze_native_media_upstream(
    model_id: str,
    media_path: Path,
    kind: str,
    mime_type: str,
    user_prompt: str,
) -> str | None:
    """Obtém percepção nativa de áudio/música/vídeo chamando diretamente a API upstream do modelo."""
    low = (model_id or "").strip().lower()
    if not media_path.is_file():
        return None

    instruction = (
        "Descreva e analise fielmente em Português do Brasil este arquivo de áudio/música "
        "(fala ou letra transcrita quando houver, gênero, instrumentos, ritmo, melodia, clima e detalhes sonoros relevantes) "
        if kind == "audio"
        else "Descreva e analise fielmente em Português do Brasil este vídeo "
        "(ações, movimentos ao longo do tempo, diálogos/áudio/música e contexto visual) "
    ) + f"considerando a solicitação do usuário: {user_prompt[:600] or '(análise geral)'}"

    # 1. Modelos Gemini nativos (Google Generative Language API)
    if low.startswith("gemini/") or "gemini-" in low:
        api_key = _read_fcc_env_key("GEMINI_API_KEY")
        if not api_key:
            return "(Nota: GEMINI_API_KEY ausente para análise nativa de áudio/vídeo.)"
        model_name = model_id.split("/", 1)[-1]
        if model_name.startswith("models/"):
            model_name = model_name[len("models/") :]

        effective_mime = mime_type
        raw_bytes: bytes | None = None
        if media_path.stat().st_size <= 18_000_000:
            raw_bytes = media_path.read_bytes()
        elif kind == "audio":
            raw_bytes = await asyncio.to_thread(_extract_audio_mp3, media_path, 240)
            effective_mime = "audio/mp3"
        elif kind == "video":
            # Tenta ao menos analisar o áudio do vídeo nativamente + keyframes já extraídos
            raw_bytes = await asyncio.to_thread(_extract_audio_mp3, media_path, 240)
            effective_mime = "audio/mp3"

        if not raw_bytes or len(raw_bytes) > 18_000_000:
            return "(Nota: arquivo excede 18 MB para envio inline à API Gemini; usando metadados e frames locais.)"

        b64 = base64.b64encode(raw_bytes).decode("ascii")
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        try:
            async with httpx.AsyncClient(timeout=35.0) as client:
                resp = await client.post(
                    url,
                    headers={"x-goog-api-key": api_key},
                    json={
                        "contents": [
                            {
                                "role": "user",
                                "parts": [
                                    {"inline_data": {"mime_type": effective_mime, "data": b64}},
                                    {"text": instruction},
                                ],
                            }
                        ]
                    },
                )
            if resp.status_code != 200:
                return f"(Nota: análise nativa Gemini retornou HTTP {resp.status_code}: {resp.text[:180]})"
            data = resp.json()
            cands = data.get("candidates") or []
            if cands:
                parts = (cands[0].get("content") or {}).get("parts") or []
                texts = [str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("text")]
                if texts:
                    return "\n".join(texts).strip()
        except Exception as exc:
            return f"(Nota: falha ao consultar API nativa Gemini para mídia: {exc})"
        return None

    # 2. Modelos NVIDIA NIM ou OpenRouter com suporte a áudio (input_audio)
    provider = low.split("/", 1)[0] if "/" in low else ""
    if provider in {"nvidia_nim", "open_router"}:
        api_key = _read_fcc_env_key(
            "NVIDIA_NIM_API_KEY" if provider == "nvidia_nim" else "OPENROUTER_API_KEY"
        )
        if not api_key:
            return None
        endpoint = (
            "https://integrate.api.nvidia.com/v1/chat/completions"
            if provider == "nvidia_nim"
            else "https://openrouter.ai/api/v1/chat/completions"
        )
        upstream_model = model_id.split("/", 1)[1]
        if kind == "audio" and media_path.suffix.lower() == ".mp3" and media_path.stat().st_size <= 12_000_000:
            audio_bytes = media_path.read_bytes()
        else:
            audio_bytes = await asyncio.to_thread(_extract_audio_mp3, media_path, 180)
        if not audio_bytes or len(audio_bytes) > 12_000_000:
            return None
        b64 = base64.b64encode(audio_bytes).decode("ascii")
        try:
            async with httpx.AsyncClient(timeout=35.0) as client:
                resp = await client.post(
                    endpoint,
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": upstream_model,
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": instruction},
                                    {"type": "input_audio", "input_audio": {"data": b64, "format": "mp3"}},
                                ],
                            }
                        ],
                        "max_tokens": 1024,
                    },
                )
            if resp.status_code != 200:
                return f"(Nota: análise nativa de áudio retornou HTTP {resp.status_code}: {resp.text[:160]})"
            choices = resp.json().get("choices") or []
            if choices:
                msg_content = (choices[0].get("message") or {}).get("content")
                if isinstance(msg_content, str) and msg_content.strip():
                    return msg_content.strip()
        except Exception as exc:
            return f"(Nota: falha na análise sonora upstream: {exc})"
    return None


def _save_tool_image(
    user_id: str, media_type: str, b64_data: str, label: str
) -> dict[str, str] | None:
    """Persiste uma imagem retornada em tool_result para exibição inline e no Lightbox."""
    try:
        raw = base64.b64decode(b64_data)
    except Exception:
        return None
    if not raw or len(raw) > _MAX_LOCAL_IMAGE_BYTES:
        return None
    ext = mimetypes.guess_extension(media_type or "image/png") or ".png"
    if ext == ".jpe":
        ext = ".jpg"
    media_id = f"tool_{uuid.uuid4().hex[:14]}"
    mdir = _dev_media_dir(user_id)
    dest_path = mdir / f"{media_id}{ext}"
    dest_path.write_bytes(raw)
    meta_path = mdir / f"{media_id}.meta.json"
    meta_path.write_text(
        json.dumps(
            {
                "id": media_id,
                "name": f"{label}{ext}",
                "kind": "image",
                "mime_type": media_type or "image/png",
                "size": len(raw),
                "file_path": str(dest_path),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return {"url": f"/api/v1/dev/media/{media_id}", "label": label}


_LOCAL_IMG_PATH_RE = re.compile(
    r"(?:^|[\s\"'`(=>])((?:~|/)?[^\s\"'`<>|*?\n]+?\.(?:png|jpe?g|webp|gif|bmp|svg))(?=[\s\"'`),:;\]\n]|$)",
    re.IGNORECASE,
)
_DATA_URI_IMG_RE = re.compile(
    r"data:(image/(?:png|jpeg|jpg|webp|gif|svg\+xml));base64,([A-Za-z0-9+/=]{16,})",
    re.IGNORECASE,
)


def _extract_local_image_refs(
    user_id: str,
    raw_text: str,
    tool_input: dict[str, Any],
    exec_cwd: str,
    tool_name: str = "captura",
    max_images: int = 4,
) -> list[dict[str, str]]:
    """Extrai imagens criadas/lidas/citadas em ferramentas (caminhos ou data URIs)."""
    found: list[dict[str, str]] = []
    seen_paths: set[str] = set()

    def _try_add_path(cand: str) -> None:
        if len(found) >= max_images:
            return
        cleaned = (cand or "").strip().strip("\"'`")
        if not cleaned or cleaned.startswith(("http://", "https://", "data:")):
            return
        try:
            fp = Path(cleaned).expanduser()
            resolved = fp.resolve() if fp.is_absolute() else (Path(exec_cwd) / fp).resolve()
        except Exception:
            return
        key = str(resolved)
        if key in seen_paths:
            return
        if (
            resolved.suffix.lower() in _IMAGE_EXTS
            and resolved.is_file()
            and resolved.stat().st_size <= _MAX_LOCAL_IMAGE_BYTES
        ):
            seen_paths.add(key)
            found.append(
                {
                    "url": f"/api/v1/dev/local-image?path={quote(key)}",
                    "label": resolved.name,
                }
            )

    if isinstance(tool_input, dict):
        for k in ("file_path", "path", "output", "screenshot_file_path", "target", "filename"):
            val = tool_input.get(k)
            if isinstance(val, str) and val.strip():
                _try_add_path(val)
        cmd = tool_input.get("command")
        if isinstance(cmd, str) and cmd.strip():
            for match in _LOCAL_IMG_PATH_RE.findall(cmd):
                _try_add_path(match)

    if raw_text:
        for match in _LOCAL_IMG_PATH_RE.findall(raw_text[:8000]):
            _try_add_path(match)
            if len(found) >= max_images:
                break

        for idx_uri, (mime, b64) in enumerate(_DATA_URI_IMG_RE.findall(raw_text[:120_000])):
            if len(found) >= max_images:
                break
            saved = _save_tool_image(user_id, mime, b64, f"{tool_name}_{idx_uri + 1}")
            if saved:
                found.append(saved)

    return found


@router.post("/media/upload")
async def dev_upload_media(
    file: UploadFile = File(...),
    user=Depends(get_verified_user),
) -> dict[str, Any]:
    """Faz upload de imagem, vídeo ou áudio/música para uso multimodal na Minerva Dev."""
    orig_name = Path(file.filename or "arquivo").name
    classified = _classify_media(orig_name, file.content_type)
    if not classified:
        raise HTTPException(
            status_code=400,
            detail="Formato não suportado. Envie imagem (PNG/JPG/WEBP/GIF), vídeo (MP4/WEBM/MOV/MKV) ou áudio/música (MP3/WAV/OGG/FLAC/M4A).",
        )
    kind, mime_type = classified

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > _MAX_MEDIA_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail="Arquivo excede o limite de 50 MB para envio na Minerva Dev.",
            )
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise HTTPException(status_code=400, detail="Arquivo vazio.")

    uid = getattr(user, "id", "default")
    mdir = _dev_media_dir(uid)
    media_id = uuid.uuid4().hex[:16]
    safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", orig_name) or f"media_{media_id}"
    dest_path = mdir / f"{media_id}_{safe_name}"
    dest_path.write_bytes(data)

    meta = {
        "id": media_id,
        "name": orig_name,
        "kind": kind,
        "mime_type": mime_type,
        "size": total,
        "file_path": str(dest_path),
    }
    (mdir / f"{media_id}.meta.json").write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8"
    )
    return {
        "id": media_id,
        "name": orig_name,
        "kind": kind,
        "mime_type": mime_type,
        "size": total,
        "path": str(dest_path),
        "url": f"/api/v1/dev/media/{media_id}",
    }


@router.get("/media/{media_id}")
async def dev_get_media(media_id: str, user=Depends(get_verified_user)):
    """Serve uma mídia enviada pelo usuário ou capturada por uma ferramenta da Minerva Dev."""
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", media_id)
    if not safe_id:
        raise HTTPException(status_code=400, detail="ID de mídia inválido.")
    uid = getattr(user, "id", "default")
    meta_path = _dev_media_dir(uid) / f"{safe_id}.meta.json"
    if not meta_path.is_file():
        raise HTTPException(status_code=404, detail="Mídia não encontrada.")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    target = Path(meta["file_path"])
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Arquivo de mídia ausente no disco.")
    return FileResponse(target, media_type=meta.get("mime_type") or None)


@router.get("/local-image")
async def dev_get_local_image(
    path: str = Query(...),
    cwd: str | None = Query(default=None),
    user=Depends(get_verified_user),
):
    """Serve uma imagem local lida por ferramentas (ex.: Read) para miniatura inline e Lightbox."""
    raw_p = Path(path).expanduser()
    if raw_p.is_absolute():
        target = raw_p.resolve()
    else:
        base = Path(cwd.strip()).expanduser().resolve() if cwd and cwd.strip() else Path.home()
        target = (base / raw_p).resolve()

    if not target.is_file():
        raise HTTPException(status_code=404, detail="Imagem não encontrada.")
    ext = target.suffix.lower()
    if ext not in _IMAGE_EXTS:
        raise HTTPException(status_code=400, detail="Arquivo não é uma imagem suportada.")
    if target.stat().st_size > _MAX_LOCAL_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="Imagem excede o limite de 15 MB.")
    return FileResponse(target, media_type=_EXT_DEFAULT_MIME.get(ext, "image/png"))


@router.post("/stop")
async def dev_stop(payload: DevStopPayload, user=Depends(get_verified_user)) -> dict[str, Any]:
    """Interrompe uma execução ativa da Minerva Dev."""
    proc = _ACTIVE_RUNS.get(payload.run_id)
    if proc is None:
        return {"ok": False, "message": "Execução não encontrada ou já finalizada."}
    try:
        proc.terminate()
    except ProcessLookupError:
        pass
    return {"ok": True}


@router.post("/chat")
async def dev_chat_stream(payload: DevChatPayload, user=Depends(get_verified_user)):
    """Executa o harness Claude Code via FCC e transmite eventos SSE em tempo real."""
    ensure_fcc_running(DEFAULT_FCC_URL)
    folderless = not bool(payload.cwd and payload.cwd.strip())
    exec_cwd = str(Path.home()) if folderless else payload.cwd.strip()
    if not os.path.isdir(exec_cwd):
        raise HTTPException(status_code=400, detail=f"Diretório inválido: {exec_cwd}")

    if not payload.prompt.strip() and not payload.media:
        raise HTTPException(status_code=400, detail="Informe uma mensagem ou anexe uma mídia.")

    uid = getattr(user, "id", "default")
    st = fetch_fcc_status(DEFAULT_FCC_URL)
    effective_model = (payload.model or st.active_model or "").strip()
    cli_model = format_fcc_cli_model(payload.model) if payload.model else None
    req_kinds = (
        [item.kind for item in payload.media if item.kind in {"image", "audio", "video"}]
        if payload.media
        else []
    )
    override, override_reason = resolve_turn_model_override(
        effective_model,
        prompt=payload.prompt,
        media_kinds=req_kinds,
        configured_providers=st.configured_providers,
    )
    if override:
        effective_model = override
        cli_model = format_fcc_cli_model(override)
    auto_switched_media = override_reason == "media"
    auto_switched_computer_use = override_reason == "computer_use"
    vision_agents = (
        build_vision_subagent_config(st.configured_providers)
        if not supports_tool_result_vision(effective_model)
        else None
    )
    modalities = detect_model_modalities(effective_model)

    stream_json_envelope: str | None = None
    prompt_text_override = payload.prompt
    if payload.media:
        content_blocks: list[dict[str, Any]] = []
        media_notes: list[str] = []
        mdir = _dev_media_dir(uid)

        for item in payload.media:
            safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", item.id)
            meta_path = mdir / f"{safe_id}.meta.json"
            if not meta_path.is_file():
                raise HTTPException(status_code=404, detail=f"Mídia anexada não encontrada: {item.name}")
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            file_path = Path(meta["file_path"])
            if not file_path.is_file():
                raise HTTPException(status_code=404, detail=f"Arquivo ausente no disco: {item.name}")

            if item.kind == "image":
                if modalities.get("image"):
                    mime, b64 = await asyncio.to_thread(_encode_image_for_llm, file_path)
                    content_blocks.append(
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": mime, "data": b64},
                        }
                    )
                    media_notes.append(f"- Imagem anexada `{item.name}` (caminho local: `{file_path}`)")
                else:
                    dim_info = ""
                    try:
                        from PIL import Image

                        with Image.open(file_path) as im:
                            dim_info = f", {im.width}x{im.height}px"
                    except Exception:
                        pass
                    media_notes.append(
                        f"- Imagem anexada pelo usuário `{item.name}` (caminho local: `{file_path}`{dim_info}). "
                        "O arquivo está salvo nesse caminho para inspeção ou leitura por ferramentas."
                    )

            elif item.kind == "video":
                probe = await asyncio.to_thread(_probe_media_info, file_path)
                if modalities.get("video"):
                    frames = await asyncio.to_thread(_extract_video_keyframes, file_path, 6)
                    for fmime, fb64 in frames:
                        content_blocks.append(
                            {
                                "type": "image",
                                "source": {"type": "base64", "media_type": fmime, "data": fb64},
                            }
                        )
                    native_analysis = await _analyze_native_media_upstream(
                        effective_model,
                        file_path,
                        "video",
                        meta.get("mime_type") or "video/mp4",
                        payload.prompt,
                    )
                    note_lines = [
                        f"- Vídeo anexado `{item.name}` (caminho local: `{file_path}`)",
                        f"  Metadados ffprobe: {json.dumps(probe, ensure_ascii=False)}" if probe else "",
                        f"  Quadros extraídos via ffmpeg entregues acima: {len(frames)} frames.",
                    ]
                    if native_analysis:
                        note_lines.append(f"  Percepção nativa de áudio/movimento do vídeo:\n  {native_analysis}")
                    media_notes.append("\n".join(ln for ln in note_lines if ln))
                elif modalities.get("image"):
                    frames = await asyncio.to_thread(_extract_video_keyframes, file_path, 4)
                    for fmime, fb64 in frames:
                        content_blocks.append(
                            {
                                "type": "image",
                                "source": {"type": "base64", "media_type": fmime, "data": fb64},
                            }
                        )
                    note_lines = [
                        f"- Vídeo anexado `{item.name}` (caminho local: `{file_path}`)",
                        f"  Metadados ffprobe: {json.dumps(probe, ensure_ascii=False)}" if probe else "",
                        f"  Quadros extraídos via ffmpeg entregues acima: {len(frames)} frames.",
                    ]
                    media_notes.append("\n".join(ln for ln in note_lines if ln))
                else:
                    note_lines = [
                        f"- Vídeo anexado pelo usuário `{item.name}` (caminho local: `{file_path}`)",
                        f"  Metadados ffprobe: {json.dumps(probe, ensure_ascii=False)}" if probe else "",
                        "  O arquivo está salvo nesse caminho para análise ou extração com ferramentas.",
                    ]
                    media_notes.append("\n".join(ln for ln in note_lines if ln))

            elif item.kind == "audio":
                probe = await asyncio.to_thread(_probe_media_info, file_path)
                if modalities.get("audio"):
                    native_analysis = await _analyze_native_media_upstream(
                        effective_model,
                        file_path,
                        "audio",
                        meta.get("mime_type") or "audio/mpeg",
                        payload.prompt,
                    )
                    note_lines = [
                        f"- Áudio/música anexado `{item.name}` (caminho local: `{file_path}`)",
                        f"  Metadados ffprobe: {json.dumps(probe, ensure_ascii=False)}" if probe else "",
                        (
                            f"  Percepção sonora/musical nativa:\n  {native_analysis}"
                            if native_analysis
                            else "  (Use metadados ou o caminho local caso precise inspecionar detalhes técnicos.)"
                        ),
                    ]
                    media_notes.append("\n".join(ln for ln in note_lines if ln))
                else:
                    note_lines = [
                        f"- Áudio/música anexado pelo usuário `{item.name}` (caminho local: `{file_path}`)",
                        f"  Metadados ffprobe: {json.dumps(probe, ensure_ascii=False)}" if probe else "",
                        "  O arquivo está salvo nesse caminho para análise ou processamento com ferramentas.",
                    ]
                    media_notes.append("\n".join(ln for ln in note_lines if ln))

        user_text = payload.prompt.strip() or "Analise as mídias anexadas acima."
        if media_notes:
            combined_text = "[Mídias anexadas pelo usuário]\n" + "\n".join(media_notes) + f"\n\n{user_text}"
        else:
            combined_text = user_text

        if content_blocks:
            content_blocks.append({"type": "text", "text": combined_text})
            stream_json_envelope = json.dumps(
                {
                    "type": "user",
                    "message": {"role": "user", "content": content_blocks},
                },
                ensure_ascii=False,
            )
        else:
            prompt_text_override = combined_text

    effective_perm = payload.permission_mode or "bypassPermissions"
    valid_extra_dirs = [d for d in (payload.extra_dirs or []) if d and os.path.isdir(d)]
    if effective_perm == "bypassPermissions":
        for sys_dir in (str(Path.home()), "/"):
            if os.path.isdir(sys_dir) and sys_dir not in valid_extra_dirs:
                valid_extra_dirs.append(sys_dir)

    run_id = payload.run_id or uuid.uuid4().hex[:12]
    use_stream_input = stream_json_envelope is not None
    cmd = build_claude_command(
        "" if use_stream_input else prompt_text_override,
        session_id=payload.session_id,
        permission_mode=effective_perm,
        model=cli_model,
        extra_dirs=valid_extra_dirs or None,
        effort=payload.effort,
        folderless=folderless,
        use_stream_json_input=use_stream_input,
        agents=vision_agents,
    )
    env = build_claude_env(proxy_url=DEFAULT_FCC_URL, auth_token=DEFAULT_FCC_TOKEN)

    def _sse(event_type: str, data: dict[str, Any]) -> str:
        return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    async def event_generator():
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=exec_cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE if use_stream_input else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=2 * 1024 * 1024,
        )
        _ACTIVE_RUNS[run_id] = proc
        if use_stream_input and proc.stdin is not None and stream_json_envelope is not None:
            proc.stdin.write(stream_json_envelope.encode("utf-8") + b"\n")
            await proc.stdin.drain()
            proc.stdin.write_eof()

        stderr_lines: list[str] = []

        async def _drain_stderr():
            assert proc.stderr is not None
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                stderr_lines.append(line.decode("utf-8", errors="replace"))

        stderr_task = asyncio.create_task(_drain_stderr())
        yield _sse(
            "run",
            {
                "run_id": run_id,
                "cwd": "" if folderless else exec_cwd,
                "folderless": folderless,
                "model": effective_model,
                "model_name": format_model_name(effective_model),
                "auto_switched_media": auto_switched_media,
                "auto_switched_computer_use": auto_switched_computer_use,
                "override_reason": override_reason,
            },
        )

        last_tool_name = ""
        last_tool_input: dict[str, Any] = {}

        try:
            assert proc.stdout is not None
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace")
                for ev in parse_stream_event(line):
                    if ev.kind == "init":
                        yield _sse("init", {"session_id": ev.session_id})
                    elif ev.kind == "thinking_delta":
                        yield _sse("thinking", {"text": ev.text})
                    elif ev.kind == "text_delta":
                        yield _sse("text", {"text": ev.text})
                    elif ev.kind == "tool_use":
                        last_tool_name = ev.tool_name
                        last_tool_input = ev.tool_input if isinstance(ev.tool_input, dict) else {}
                        label, icon = translate_tool_name(ev.tool_name)
                        summary = format_tool_summary(ev.tool_name, ev.tool_input)
                        yield _sse(
                            "tool_use",
                            {
                                "name": ev.tool_name,
                                "label": label,
                                "icon": icon,
                                "summary": summary,
                                "input": _sanitize_tool_input(ev.tool_name, ev.tool_input),
                            },
                        )
                    elif ev.kind == "tool_result":
                        raw_res_text = ev.text or ""
                        snippet = raw_res_text.strip()
                        if len(snippet) > 1200:
                            snippet = snippet[:1200] + "…"
                        result_images: list[dict[str, str]] = []
                        seen_urls: set[str] = set()
                        for idx_img, img in enumerate(ev.images or []):
                            saved_img = await asyncio.to_thread(
                                _save_tool_image,
                                uid,
                                img.get("media_type") or "image/png",
                                img.get("data") or "",
                                f"{last_tool_name or 'captura'}_{idx_img + 1}",
                            )
                            if saved_img and saved_img["url"] not in seen_urls:
                                seen_urls.add(saved_img["url"])
                                result_images.append(saved_img)

                        if not ev.is_error and len(result_images) < 4:
                            extracted = await asyncio.to_thread(
                                _extract_local_image_refs,
                                uid,
                                raw_res_text,
                                last_tool_input,
                                exec_cwd,
                                last_tool_name or "captura",
                                4 - len(result_images),
                            )
                            for ex_img in extracted:
                                if ex_img["url"] not in seen_urls:
                                    seen_urls.add(ex_img["url"])
                                    result_images.append(ex_img)

                        yield _sse(
                            "tool_result",
                            {"text": snippet, "is_error": ev.is_error, "images": result_images},
                        )
                    elif ev.kind == "result":
                        yield _sse(
                            "result",
                            {
                                "session_id": ev.session_id,
                                "text": ev.text,
                                "is_error": ev.is_error,
                                "duration_ms": ev.duration_ms,
                            },
                        )

            await stderr_task
            rc = await proc.wait()
            if rc != 0:
                err = filter_claude_stderr("".join(stderr_lines))
                if err:
                    yield _sse("error", {"message": err})
            yield _sse("done", {"run_id": run_id, "returncode": rc})
        finally:
            _ACTIVE_RUNS.pop(run_id, None)
            if proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
