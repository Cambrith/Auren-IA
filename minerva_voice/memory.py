"""Memória persistente unificada da Minerva (Voz + Chat + Dev) e sincronização com webui.db.

Arquitetura leve para hardware local (Dell Latitude 5400, 15 GiB RAM, sem GPU dedicada):
- SQLite FTS5 (`unicode61 remove_diacritics 2`, ranking BM25) em `~/.local/share/auren/memory.db` (0600).
- Vetores leves opcionais (`numpy` cosseno) com `text-embedding-004` da chave Gemini já cadastrada,
  com fallback automático 100% offline para BM25.
- Indexação incremental por `mtime` das notas `.md` do Obsidian Vault (respeitando rigorosamente
  a separação de áreas: `04_Pessoal/` nunca se mistura com `02_Negocio_e_Trabalho/`).
- Espelho humano em `~/.openjarvis/personas/minerva/MEMORY.md`.
- Sincronização real bidirecional Voz ↔ Minerva Chat na base `webui.db` (Open WebUI 0.13.5:
  tabelas `chat` e `chat_message` com `id = f"{chat_id}-{msg_uuid}"`, `content` JSON e `childrenIds`).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import numpy as np

MEMORY_DB = Path.home() / '.local/share/auren/memory.db'
VAULT_DIR = Path.home() / 'Documentos/Obsidian Vault'
OPENJARVIS_MEMORY_MD = Path.home() / '.openjarvis/personas/minerva/MEMORY.md'
AUREN_DB = Path.home() / '.local/share/auren/data/webui.db'
REMOTE_DEVICES_PATH = Path.home() / '.config/minerva/remote_devices.json'

VALID_SCOPES = ('identidade', 'projetos', 'sistema', 'trabalho', 'pessoal', 'geral')
_SKIP_VAULT_DIRS = frozenset({'.obsidian', '.trash', '.git', 'node_modules', '__pycache__'})
_MAX_CHUNK_CHARS = 1200

_SHARED_BLOCK_CACHE: dict[str, Any] = {'sig': None, 'text': ''}


class MinervaMemoryError(Exception):
    pass


def _norm(text: str) -> str:
    text = unicodedata.normalize('NFKD', str(text or '').lower())
    text = ''.join(c for c in text if not unicodedata.combining(c))
    return ' '.join(re.findall(r'[a-z0-9]+', text))


def _fts_query(raw: str) -> str:
    tokens = [t for t in re.findall(r'[a-zA-Z0-9]+', _norm(raw)) if len(t) >= 2]
    if not tokens:
        return ''
    return ' OR '.join(f'"{t}"*' for t in tokens[:12])


def _chmod_600(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _connect() -> sqlite3.Connection:
    MEMORY_DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(MEMORY_DB), timeout=5.0)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('PRAGMA busy_timeout=3000')
    _ensure_schema(con)
    _chmod_600(MEMORY_DB)
    return con


def _ensure_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            scope TEXT NOT NULL DEFAULT 'geral',
            category TEXT NOT NULL DEFAULT 'fato',
            content TEXT NOT NULL,
            content_norm TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'voice',
            importance INTEGER NOT NULL DEFAULT 5,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            embedding BLOB
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
            content, category, scope,
            content='facts', content_rowid='id',
            tokenize='unicode61 remove_diacritics 2'
        );
        CREATE TRIGGER IF NOT EXISTS facts_ai AFTER INSERT ON facts BEGIN
            INSERT INTO facts_fts(rowid, content, category, scope)
            VALUES (new.id, new.content, new.category, new.scope);
        END;
        CREATE TRIGGER IF NOT EXISTS facts_ad AFTER DELETE ON facts BEGIN
            INSERT INTO facts_fts(facts_fts, rowid, content, category, scope)
            VALUES ('delete', old.id, old.content, old.category, old.scope);
        END;
        CREATE TRIGGER IF NOT EXISTS facts_au AFTER UPDATE ON facts BEGIN
            INSERT INTO facts_fts(facts_fts, rowid, content, category, scope)
            VALUES ('delete', old.id, old.content, old.category, old.scope);
            INSERT INTO facts_fts(rowid, content, category, scope)
            VALUES (new.id, new.content, new.category, new.scope);
        END;

        CREATE TABLE IF NOT EXISTS episodes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT UNIQUE,
            source TEXT NOT NULL DEFAULT 'voice',
            title TEXT NOT NULL,
            summary TEXT NOT NULL,
            turns_count INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(
            title, summary,
            content='episodes', content_rowid='id',
            tokenize='unicode61 remove_diacritics 2'
        );
        CREATE TRIGGER IF NOT EXISTS episodes_ai AFTER INSERT ON episodes BEGIN
            INSERT INTO episodes_fts(rowid, title, summary) VALUES (new.id, new.title, new.summary);
        END;
        CREATE TRIGGER IF NOT EXISTS episodes_ad AFTER DELETE ON episodes BEGIN
            INSERT INTO episodes_fts(episodes_fts, rowid, title, summary) VALUES ('delete', old.id, old.title, old.summary);
        END;
        CREATE TRIGGER IF NOT EXISTS episodes_au AFTER UPDATE ON episodes BEGIN
            INSERT INTO episodes_fts(episodes_fts, rowid, title, summary) VALUES ('delete', old.id, old.title, old.summary);
            INSERT INTO episodes_fts(rowid, title, summary) VALUES (new.id, new.title, new.summary);
        END;

        CREATE TABLE IF NOT EXISTS vault_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rel_path TEXT NOT NULL,
            area TEXT NOT NULL,
            heading TEXT NOT NULL,
            content TEXT NOT NULL,
            mtime_ns INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_vault_rel_path ON vault_chunks(rel_path);
        CREATE VIRTUAL TABLE IF NOT EXISTS vault_fts USING fts5(
            heading, content, rel_path, area,
            content='vault_chunks', content_rowid='id',
            tokenize='unicode61 remove_diacritics 2'
        );
        CREATE TRIGGER IF NOT EXISTS vault_ai AFTER INSERT ON vault_chunks BEGIN
            INSERT INTO vault_fts(rowid, heading, content, rel_path, area)
            VALUES (new.id, new.heading, new.content, new.rel_path, new.area);
        END;
        CREATE TRIGGER IF NOT EXISTS vault_ad AFTER DELETE ON vault_chunks BEGIN
            INSERT INTO vault_fts(vault_fts, rowid, heading, content, rel_path, area)
            VALUES ('delete', old.id, old.heading, old.content, old.rel_path, old.area);
        END;
        """
    )


def _normalize_scope(scope: str) -> str:
    sn = _norm(scope or 'geral')
    aliases = {
        'identidade': 'identidade', 'perfil': 'identidade', 'usuario': 'identidade', 'mestre': 'identidade',
        'projetos': 'projetos', 'projeto': 'projetos', 'codigo': 'projetos', 'dev': 'projetos',
        'sistema': 'sistema', 'linux': 'sistema', 'gentoo': 'sistema', 'kde': 'sistema', 'pc': 'sistema',
        'trabalho': 'trabalho', 'negocio': 'trabalho', 'estagio': 'trabalho',
        'pessoal': 'pessoal', 'vida': 'pessoal', 'estudo': 'pessoal', 'estudos': 'pessoal', 'enem': 'pessoal',
        'geral': 'geral', 'preferencia': 'geral', 'decisao': 'geral',
    }
    return aliases.get(sn, 'geral')


def _gemini_key_quiet() -> str:
    env_k = (os.environ.get('GEMINI_API_KEY') or os.environ.get('GOOGLE_API_KEY') or '').strip()
    if env_k:
        return env_k
    if not AUREN_DB.is_file():
        return ''
    try:
        con = sqlite3.connect(f'file:{AUREN_DB}?mode=ro', uri=True, timeout=2.0)
        try:
            def _val(k: str):
                r = con.execute('SELECT value FROM config WHERE key = ?', (k,)).fetchone()
                return json.loads(r[0]) if r and isinstance(r[0], (str, bytes)) else (r[0] if r else None)

            urls = _val('openai.api_base_urls') or []
            keys = _val('openai.api_keys') or []
            for u, k in zip(urls, keys):
                if 'generativelanguage.googleapis.com' in (u or '') and k:
                    return str(k).strip()
        finally:
            con.close()
    except (sqlite3.Error, ValueError, OSError):
        pass
    return ''


def _embed_text(text: str, *, allow_network: bool = True) -> bytes | None:
    """Embedding leve opcional via Gemini (text-embedding-004); fallback silencioso para None (BM25 puro)."""
    if not allow_network or os.environ.get('MINERVA_MEMORY_OFFLINE', '').strip() in ('1', 'true', 'yes'):
        return None
    key = _gemini_key_quiet()
    if not key:
        return None
    snippet = str(text or '').strip()[:1000]
    if not snippet:
        return None
    url = f'https://generativelanguage.googleapis.com/v1beta/models/text-embedding-004:embedContent?key={key}'
    payload = {'model': 'models/text-embedding-004', 'content': {'parts': [{'text': snippet}]}}
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode('utf-8'))
            vals = (data.get('embedding') or {}).get('values')
            if isinstance(vals, list) and vals:
                vec = np.asarray(vals, dtype=np.float32)
                nrm = float(np.linalg.norm(vec))
                if nrm > 0:
                    vec = vec / nrm
                return vec.tobytes()
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return None
    return None


def _cosine(blob_a: bytes | None, vec_b: np.ndarray | None) -> float:
    if not blob_a or vec_b is None:
        return 0.0
    try:
        va = np.frombuffer(blob_a, dtype=np.float32)
        if va.size != vec_b.size or va.size == 0:
            return 0.0
        return float(np.dot(va, vec_b))
    except ValueError:
        return 0.0


# -- Fatos e episódios ---------------------------------------------------------------------


def remember(
    content: str,
    *,
    scope: str = 'geral',
    category: str = 'fato',
    source: str = 'voice',
    importance: int = 5,
    use_embeddings: bool = True,
) -> dict[str, Any]:
    clean = str(content or '').strip()
    if not clean:
        raise MinervaMemoryError('Conteúdo vazio: diga o que deseja lembrar.')
    if len(clean) > 1500:
        clean = clean[:1500].strip()
    sc = _normalize_scope(scope)
    cat = (str(category or 'fato').strip() or 'fato')[:40]
    cn = _norm(clean)
    now = time.time()
    imp = max(1, min(10, int(importance or 5)))
    emb = _embed_text(clean) if use_embeddings else None

    with _connect() as con:
        existing = con.execute(
            'SELECT id, importance FROM facts WHERE scope = ? AND content_norm = ? LIMIT 1',
            (sc, cn),
        ).fetchone()
        if existing is not None:
            fid = int(existing['id'])
            new_imp = max(int(existing['importance']), imp)
            con.execute(
                'UPDATE facts SET content = ?, category = ?, source = ?, importance = ?, updated_at = ?, '
                'embedding = COALESCE(?, embedding) WHERE id = ?',
                (clean, cat, source, new_imp, now, emb, fid),
            )
            created = False
        else:
            cur = con.execute(
                'INSERT INTO facts (scope, category, content, content_norm, source, importance, created_at, updated_at, embedding) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (sc, cat, clean, cn, source, imp, now, now, emb),
            )
            fid = int(cur.lastrowid)
            created = True
        con.commit()

    sync_memory_md()
    return {'id': fid, 'scope': sc, 'category': cat, 'content': clean, 'created': created}


def forget(fact_id: int | None = None, query: str = '', *, scope: str = '') -> int:
    with _connect() as con:
        if fact_id is not None and int(fact_id) > 0:
            cur = con.execute('DELETE FROM facts WHERE id = ?', (int(fact_id),))
            con.commit()
            removed = cur.rowcount
        elif query.strip():
            fq = _fts_query(query)
            if not fq:
                return 0
            params: list[Any] = [fq]
            extra = ''
            if scope:
                extra = ' AND f.scope = ?'
                params.append(_normalize_scope(scope))
            rows = con.execute(
                f'SELECT f.id FROM facts_fts JOIN facts f ON f.id = facts_fts.rowid WHERE facts_fts MATCH ?{extra} LIMIT 5',
                params,
            ).fetchall()
            removed = 0
            for r in rows:
                con.execute('DELETE FROM facts WHERE id = ?', (int(r['id']),))
                removed += 1
            con.commit()
        else:
            raise MinervaMemoryError('Informe fact_id ou query para esquecer uma memória.')
    if removed:
        sync_memory_md()
    return removed


def list_facts(*, scope: str = '', limit: int = 50) -> list[dict[str, Any]]:
    lim = max(1, min(200, int(limit or 50)))
    with _connect() as con:
        if scope:
            sc = _normalize_scope(scope)
            rows = con.execute(
                'SELECT id, scope, category, content, source, importance, created_at, updated_at '
                'FROM facts WHERE scope = ? ORDER BY importance DESC, updated_at DESC LIMIT ?',
                (sc, lim),
            ).fetchall()
        else:
            rows = con.execute(
                'SELECT id, scope, category, content, source, importance, created_at, updated_at '
                'FROM facts ORDER BY importance DESC, updated_at DESC LIMIT ?',
                (lim,),
            ).fetchall()
    return [dict(r) for r in rows]


def _scope_filter_sql(scope: str) -> tuple[str, list[Any]]:
    if not scope:
        return '', []
    sc = _normalize_scope(scope)
    if sc == 'trabalho':
        return " AND f.scope != 'pessoal'", []
    if sc == 'pessoal':
        return " AND f.scope != 'trabalho'", []
    return ' AND f.scope = ?', [sc]


def recall(
    query: str,
    *,
    scope: str = '',
    limit: int = 8,
    use_embeddings: bool = True,
) -> dict[str, Any]:
    """Busca híbrida (BM25 FTS5 + cosseno opcional) em fatos e episódios recentes."""
    lim = max(1, min(30, int(limit or 8)))
    q = str(query or '').strip()
    if not q:
        return {
            'facts': list_facts(scope=scope, limit=lim),
            'episodes': list_episodes(limit=min(5, lim)),
        }

    fq = _fts_query(q)
    q_emb_blob = _embed_text(q) if use_embeddings else None
    q_vec = np.frombuffer(q_emb_blob, dtype=np.float32) if q_emb_blob else None
    sc_sql, sc_params = _scope_filter_sql(scope)

    scored_facts: dict[int, tuple[float, dict[str, Any]]] = {}
    with _connect() as con:
        if fq:
            rows = con.execute(
                'SELECT f.id, f.scope, f.category, f.content, f.source, f.importance, f.updated_at, f.embedding, '
                'bm25(facts_fts) AS rank '
                f'FROM facts_fts JOIN facts f ON f.id = facts_fts.rowid WHERE facts_fts MATCH ?{sc_sql} '
                'ORDER BY rank LIMIT ?',
                [fq, *sc_params, lim * 3],
            ).fetchall()
            for r in rows:
                bm = max(0.0, 1.0 / (1.0 + abs(float(r['rank'] or 0.0))))
                cos = _cosine(r['embedding'], q_vec)
                score = bm + (cos * 1.4) + (float(r['importance']) * 0.02)
                d = dict(r)
                d.pop('embedding', None)
                d.pop('rank', None)
                d['score'] = round(score, 3)
                scored_facts[int(r['id'])] = (score, d)

        if q_vec is not None:
            vec_rows = con.execute(
                'SELECT f.id, f.scope, f.category, f.content, f.source, f.importance, f.updated_at, f.embedding '
                f'FROM facts f WHERE f.embedding IS NOT NULL{sc_sql} LIMIT 250',
                sc_params,
            ).fetchall()
            for r in vec_rows:
                fid = int(r['id'])
                if fid in scored_facts:
                    continue
                cos = _cosine(r['embedding'], q_vec)
                if cos >= 0.48:
                    d = dict(r)
                    d.pop('embedding', None)
                    d['score'] = round(cos * 1.4, 3)
                    scored_facts[fid] = (cos * 1.4, d)

        eps: list[dict[str, Any]] = []
        if fq:
            erows = con.execute(
                'SELECT e.id, e.chat_id, e.source, e.title, e.summary, e.turns_count, e.updated_at '
                'FROM episodes_fts JOIN episodes e ON e.id = episodes_fts.rowid '
                'WHERE episodes_fts MATCH ? ORDER BY bm25(episodes_fts) LIMIT ?',
                (fq, min(5, lim)),
            ).fetchall()
            eps = [dict(r) for r in erows]

    top_facts = [item[1] for item in sorted(scored_facts.values(), key=lambda x: -x[0])[:lim]]
    return {'facts': top_facts, 'episodes': eps}


def list_episodes(*, limit: int = 10) -> list[dict[str, Any]]:
    lim = max(1, min(50, int(limit or 10)))
    with _connect() as con:
        rows = con.execute(
            'SELECT id, chat_id, source, title, summary, turns_count, created_at, updated_at '
            'FROM episodes ORDER BY updated_at DESC LIMIT ?',
            (lim,),
        ).fetchall()
    return [dict(r) for r in rows]


def _upsert_episode(chat_id: str, title: str, summary: str, turns_count: int, source: str = 'voice') -> None:
    now = time.time()
    clean_title = (str(title or 'Conversa por voz').strip() or 'Conversa por voz')[:120]
    clean_summary = str(summary or '').strip()[:1200]
    with _connect() as con:
        row = con.execute('SELECT id FROM episodes WHERE chat_id = ?', (chat_id,)).fetchone()
        if row is not None:
            con.execute(
                'UPDATE episodes SET title = ?, summary = ?, turns_count = ?, updated_at = ? WHERE id = ?',
                (clean_title, clean_summary, int(turns_count), now, int(row['id'])),
            )
        else:
            con.execute(
                'INSERT INTO episodes (chat_id, source, title, summary, turns_count, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?)',
                (chat_id, source, clean_title, clean_summary, int(turns_count), now, now),
            )
        con.commit()


# -- Indexação incremental do Obsidian Vault -----------------------------------------------


def _split_markdown_chunks(text: str, rel_path: str) -> list[tuple[str, str]]:
    lines = text.splitlines()
    heading = Path(rel_path).stem
    buf: list[str] = []
    chunks: list[tuple[str, str]] = []

    def _flush() -> None:
        nonlocal buf
        body = '\n'.join(buf).strip()
        buf = []
        if not body:
            return
        while len(body) > _MAX_CHUNK_CHARS:
            cut = body.rfind('\n', 0, _MAX_CHUNK_CHARS)
            if cut < 200:
                cut = _MAX_CHUNK_CHARS
            chunks.append((heading, body[:cut].strip()))
            body = body[cut:].strip()
        if body:
            chunks.append((heading, body))

    for ln in lines:
        if re.match(r'^#{1,3}\s+', ln):
            _flush()
            heading = re.sub(r'^#{1,3}\s+', '', ln).strip()[:120] or heading
        else:
            buf.append(ln)
    _flush()
    return chunks


def reindex_vault(*, force: bool = False) -> dict[str, int]:
    """Indexa incrementalmente as notas `.md` do Obsidian Vault por `mtime`."""
    if not VAULT_DIR.is_dir():
        return {'files_total': 0, 'updated': 0, 'removed': 0, 'chunks': 0}

    disk_files: dict[str, tuple[Path, int, str]] = {}
    for path in sorted(VAULT_DIR.rglob('*.md')):
        if any(part in _SKIP_VAULT_DIRS for part in path.relative_to(VAULT_DIR).parts):
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        rel = str(path.relative_to(VAULT_DIR))
        area = rel.split('/', 1)[0] if '/' in rel else 'raiz'
        disk_files[rel] = (path, st.st_mtime_ns, area)

    updated = 0
    removed = 0
    with _connect() as con:
        existing_rows = con.execute('SELECT rel_path, MAX(mtime_ns) AS m FROM vault_chunks GROUP BY rel_path').fetchall()
        indexed = {str(r['rel_path']): int(r['m']) for r in existing_rows}

        for rel in list(indexed.keys()):
            if rel not in disk_files:
                con.execute('DELETE FROM vault_chunks WHERE rel_path = ?', (rel,))
                removed += 1

        for rel, (path, mtime_ns, area) in disk_files.items():
            if not force and indexed.get(rel) == mtime_ns:
                continue
            try:
                raw = path.read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            con.execute('DELETE FROM vault_chunks WHERE rel_path = ?', (rel,))
            chunks = _split_markdown_chunks(raw, rel)
            for heading, body in chunks:
                con.execute(
                    'INSERT INTO vault_chunks (rel_path, area, heading, content, mtime_ns) VALUES (?, ?, ?, ?, ?)',
                    (rel, area, heading, body, mtime_ns),
                )
            updated += 1
        con.commit()
        total_chunks = int(con.execute('SELECT COUNT(*) FROM vault_chunks').fetchone()[0])
    return {'files_total': len(disk_files), 'updated': updated, 'removed': removed, 'chunks': total_chunks}


def vault_search(query: str, *, area: str = '', limit: int = 6) -> list[dict[str, Any]]:
    """Busca notas do Obsidian respeitando isolamento entre `04_Pessoal` e `02_Negocio_e_Trabalho`."""
    fq = _fts_query(query)
    if not fq:
        return []
    lim = max(1, min(20, int(limit or 6)))
    params: list[Any] = [fq]
    area_sql = ''
    an = _norm(area)
    if an in ('trabalho', 'negocio', '02 negocio e trabalho'):
        area_sql = " AND v.area != '04_Pessoal'"
    elif an in ('pessoal', '04 pessoal'):
        area_sql = " AND v.area != '02_Negocio_e_Trabalho'"
    elif area.strip():
        area_sql = ' AND v.area LIKE ?'
        params.append(f'%{area.strip()}%')

    with _connect() as con:
        rows = con.execute(
            'SELECT v.rel_path, v.area, v.heading, v.content, bm25(vault_fts) AS rank '
            f'FROM vault_fts JOIN vault_chunks v ON v.id = vault_fts.rowid WHERE vault_fts MATCH ?{area_sql} '
            'ORDER BY rank LIMIT ?',
            [*params, lim],
        ).fetchall()
    out = []
    for r in rows:
        snippet = str(r['content'] or '').replace('\n', ' ').strip()
        if len(snippet) > 360:
            snippet = snippet[:360] + '…'
        out.append({
            'rel_path': r['rel_path'],
            'area': r['area'],
            'heading': r['heading'],
            'snippet': snippet,
        })
    return out


# -- Espelho humano em MEMORY.md (OpenJarvis) ----------------------------------------------


def sync_memory_md() -> None:
    """Atualiza `~/.openjarvis/personas/minerva/MEMORY.md` com fatos ativos e episódios recentes."""
    try:
        facts = list_facts(limit=40)
        eps = list_episodes(limit=6)
        lines = [
            '# Memória Persistente da Minerva',
            '',
            '> Gerado automaticamente por `minerva_voice/memory.py` a partir de `~/.local/share/auren/memory.db`.',
            '',
        ]
        if facts:
            lines.append('## Fatos, Preferências e Decisões')
            by_scope: dict[str, list[dict[str, Any]]] = {}
            for f in facts:
                by_scope.setdefault(f['scope'], []).append(f)
            for sc in VALID_SCOPES:
                items = by_scope.get(sc)
                if not items:
                    continue
                lines.append(f'### {sc.capitalize()}')
                for it in items:
                    lines.append(f'- [{it["id"]}] ({it["category"]}) {it["content"]}')
                lines.append('')
        if eps:
            lines.append('## Episódios Recentes')
            for ep in eps:
                dt = time.strftime('%d/%m %H:%M', time.localtime(float(ep['updated_at'])))
                lines.append(f'- **{dt} — {ep["title"]}**: {ep["summary"][:220]}')
            lines.append('')
        OPENJARVIS_MEMORY_MD.parent.mkdir(parents=True, exist_ok=True)
        OPENJARVIS_MEMORY_MD.write_text('\n'.join(lines).strip() + '\n', encoding='utf-8')
        _chmod_600(OPENJARVIS_MEMORY_MD)
    except OSError:
        pass


# -- Sincronização real Voz ↔ Minerva Chat (`webui.db`) ------------------------------------


def _get_admin_user() -> tuple[str, str] | None:
    if not AUREN_DB.is_file():
        return None
    try:
        con = sqlite3.connect(f'file:{AUREN_DB}?mode=ro', uri=True, timeout=2.0)
        try:
            r = con.execute("SELECT id, name FROM user WHERE role = 'admin' ORDER BY created_at LIMIT 1").fetchone()
            if r:
                return str(r[0]), str(r[1] or 'Mestre')
        finally:
            con.close()
    except sqlite3.Error:
        pass
    return None


def _make_title(first_user_text: str) -> str:
    clean = ' '.join(str(first_user_text or '').split()).strip()
    if not clean:
        return f'Voz {time.strftime("%d/%m %H:%M")}'
    return clean[:58] + ('…' if len(clean) > 58 else '')


def _summarize_turns(turns: list[dict[str, str]]) -> str:
    parts = []
    for t in turns[-6:]:
        role = 'Mestre' if t['role'] == 'user' else 'Minerva'
        txt = ' '.join(str(t['text'] or '').split())
        if len(txt) > 140:
            txt = txt[:140] + '…'
        parts.append(f'{role}: {txt}')
    return ' | '.join(parts)[:1000]


def sync_turn_to_webui_chat(
    chat_id: str,
    user_text: str,
    assistant_text: str,
    *,
    title: str = '',
    source: str = 'minerva_voice',
) -> dict[str, Any]:
    """Grava um turno `(user, assistant)` na tabela `chat` + `chat_message` do Open WebUI e em `episodes`."""
    ut = str(user_text or '').strip()
    at = str(assistant_text or '').strip()
    if not ut and not at:
        return {'chat_id': chat_id, 'title': title, 'synced': False}

    cid = str(chat_id or '').strip() or str(uuid.uuid4())
    now = int(time.time())
    final_title = title.strip() or _make_title(ut or at)
    admin = _get_admin_user()
    if admin is None or not AUREN_DB.is_file():
        # Ainda registra episódio em memory.db mesmo se webui.db não existir (ex.: testes isolados)
        _upsert_episode(cid, final_title, _summarize_turns([
            *(({'role': 'user', 'text': ut},) if ut else ()),
            *(({'role': 'assistant', 'text': at},) if at else ()),
        ]), 2 if (ut and at) else 1, source=source)
        return {'chat_id': cid, 'title': final_title, 'synced': False}

    user_id, user_name = admin
    con = sqlite3.connect(str(AUREN_DB), timeout=5.0)
    try:
        con.execute('PRAGMA busy_timeout=3000')
        existing = con.execute('SELECT title, current_message_id, chat, meta FROM chat WHERE id = ?', (cid,)).fetchone()
        parent_raw: str | None = None
        if existing is None:
            chat_blob = {
                'id': cid,
                'title': final_title,
                'models': ['minerva-voz'],
                'tags': ['minerva-voz'],
                'files': [],
                'timestamp': now * 1000,
            }
            meta_blob = {'tags': ['minerva-voz'], 'source': source}
            con.execute(
                'INSERT INTO chat (id, user_id, title, created_at, updated_at, archived, chat, pinned, meta, current_message_id) '
                'VALUES (?, ?, ?, ?, ?, 0, ?, 0, ?, NULL)',
                (
                    cid, user_id, final_title, now, now,
                    json.dumps(chat_blob, ensure_ascii=False),
                    json.dumps(meta_blob, ensure_ascii=False),
                ),
            )
        else:
            final_title = str(existing[0] or final_title)
            parent_raw = str(existing[1]) if existing[1] else None

        def _append_msg(role: str, content: str, parent_uuid: str | None, *, done: bool = True) -> str:
            msg_uuid = str(uuid.uuid4())
            comp_id = f'{cid}-{msg_uuid}'
            if parent_uuid:
                prow = con.execute('SELECT data FROM chat_message WHERE id = ?', (f'{cid}-{parent_uuid}',)).fetchone()
                if prow is not None:
                    try:
                        pdata = json.loads(prow[0]) if prow[0] else {}
                    except ValueError:
                        pdata = {}
                    children = list(pdata.get('childrenIds') or [])
                    if msg_uuid not in children:
                        children.append(msg_uuid)
                    pdata['childrenIds'] = children
                    con.execute(
                        'UPDATE chat_message SET data = ?, updated_at = ? WHERE id = ?',
                        (json.dumps(pdata, ensure_ascii=False), now, f'{cid}-{parent_uuid}'),
                    )
            if role == 'user':
                mdata = {'childrenIds': [], 'user': {'id': user_id, 'name': user_name}, 'models': ['minerva-voz']}
                model_id = None
                done_val = None
            else:
                mdata = {'childrenIds': [], 'modelIdx': 0}
                model_id = 'minerva-voz'
                done_val = 1 if done else 0
            con.execute(
                'INSERT INTO chat_message (id, chat_id, user_id, role, parent_id, content, model_id, done, created_at, updated_at, meta, data) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    comp_id, cid, user_id, role, parent_uuid,
                    json.dumps(content, ensure_ascii=False),
                    model_id, done_val, now, now,
                    json.dumps({'source': source}, ensure_ascii=False),
                    json.dumps(mdata, ensure_ascii=False),
                ),
            )
            return msg_uuid

        last_uuid = parent_raw
        if ut:
            last_uuid = _append_msg('user', ut, last_uuid)
        if at:
            last_uuid = _append_msg('assistant', at, last_uuid, done=True)

        con.execute(
            'UPDATE chat SET updated_at = ?, current_message_id = ? WHERE id = ?',
            (now, last_uuid, cid),
        )
        con.commit()
    finally:
        con.close()

    turns = load_chat_turns(cid, limit=12)
    _upsert_episode(cid, final_title, _summarize_turns(turns), len(turns), source=source)
    sync_memory_md()
    return {'chat_id': cid, 'title': final_title, 'synced': True, 'turns_count': len(turns)}


def list_voice_chats(*, limit: int = 50, only_voice: bool = False, kind: str = 'all') -> list[dict[str, Any]]:
    if not AUREN_DB.is_file():
        return []
    lim = max(1, min(100, int(limit or 50)))
    mode = (kind or 'all').strip().lower()
    if only_voice:
        mode = 'voice'
    if mode not in ('all', 'voice', 'chat'):
        mode = 'all'
    fetch_lim = lim * 3 if mode != 'all' else lim
    con = sqlite3.connect(f'file:{AUREN_DB}?mode=ro', uri=True, timeout=2.0)
    try:
        rows = con.execute(
            'SELECT c.id, c.title, c.updated_at, c.created_at, c.meta, '
            '(SELECT COUNT(*) FROM chat_message m WHERE m.chat_id = c.id) AS msg_count '
            'FROM chat c WHERE c.archived = 0 OR c.archived IS NULL '
            'ORDER BY c.updated_at DESC LIMIT ?',
            (fetch_lim,),
        ).fetchall()
    finally:
        con.close()
    out = []
    for cid, title, updated_at, created_at, meta_raw, msg_count in rows:
        try:
            meta = json.loads(meta_raw) if meta_raw else {}
        except ValueError:
            meta = {}
        tags = meta.get('tags') or []
        is_voice = (meta.get('source') == 'minerva_voice') or ('minerva-voz' in tags)
        if mode == 'voice' and not is_voice:
            continue
        if mode == 'chat' and is_voice:
            continue
        out.append({
            'id': str(cid),
            'title': str(title or 'Sem título'),
            'updated_at': int(updated_at or 0),
            'created_at': int(created_at or 0),
            'msg_count': int(msg_count or 0),
            'is_voice': is_voice,
            'source': 'voice' if is_voice else 'chat',
        })
        if len(out) >= lim:
            break
    return out


def _decode_msg_content(raw: Any) -> str:
    if raw is None:
        return ''
    if isinstance(raw, str):
        try:
            val = json.loads(raw)
        except ValueError:
            return raw
        if isinstance(val, str):
            return val
        if isinstance(val, list):
            return ' '.join(str(x.get('text', '')) for x in val if isinstance(x, dict) and x.get('type') == 'text')
        return str(val)
    return str(raw)


def load_chat_turns(chat_id: str, *, limit: int = 40) -> list[dict[str, str]]:
    if not chat_id or not AUREN_DB.is_file():
        return []
    lim = max(1, min(120, int(limit or 40)))
    con = sqlite3.connect(f'file:{AUREN_DB}?mode=ro', uri=True, timeout=2.0)
    try:
        rows = con.execute(
            'SELECT role, content, created_at FROM chat_message '
            'WHERE chat_id = ? AND role IN ("user", "assistant") '
            'ORDER BY created_at ASC, rowid ASC',
            (chat_id,),
        ).fetchall()
    finally:
        con.close()
    turns = []
    for role, raw_content, ts in rows:
        txt = _decode_msg_content(raw_content).strip()
        if txt:
            turns.append({'role': str(role), 'text': txt, 'ts': int(ts or 0)})
    return turns[-lim:]


# -- Blocos compactos de contexto para Voz, Chat e Dev -------------------------------------


def build_voice_memory_block(active_chat_id: str = '', *, max_chars: int = 2400) -> str:
    parts: list[str] = []
    facts = list_facts(limit=12)
    if facts:
        lines = [f'- ({f["scope"]}) {f["content"]}' for f in facts]
        parts.append('Fatos e decisões persistentes:\n' + '\n'.join(lines))
    eps = list_episodes(limit=4)
    if eps:
        lines = []
        for ep in eps:
            dt = time.strftime('%d/%m %H:%M', time.localtime(float(ep['updated_at'])))
            lines.append(f'- [{dt}] {ep["title"]}: {ep["summary"][:180]}')
        parts.append('Conversas/episódios recentes:\n' + '\n'.join(lines))
    if active_chat_id:
        turns = load_chat_turns(active_chat_id, limit=6)
        if turns:
            lines = [f'- {"Mestre" if t["role"] == "user" else "Minerva"}: {t["text"][:160]}' for t in turns]
            parts.append('Continuação da conversa ativa:\n' + '\n'.join(lines))
    text = '\n\n'.join(parts).strip()
    return text[:max_chars]


def build_shared_memory_block(*, max_chars: int = 1800) -> str:
    """Bloco cacheado por mtime de `memory.db` para Minerva Chat e Minerva Dev."""
    try:
        sig = MEMORY_DB.stat().st_mtime_ns if MEMORY_DB.is_file() else 0
    except OSError:
        return ''
    if _SHARED_BLOCK_CACHE['sig'] == sig:
        return str(_SHARED_BLOCK_CACHE['text'])
    if not sig:
        _SHARED_BLOCK_CACHE['sig'] = 0
        _SHARED_BLOCK_CACHE['text'] = ''
        return ''
    facts = list_facts(limit=15)
    eps = list_episodes(limit=4)
    if not facts and not eps:
        _SHARED_BLOCK_CACHE['sig'] = sig
        _SHARED_BLOCK_CACHE['text'] = ''
        return ''
    parts = ['## Memória Persistente Unificada']
    if facts:
        parts.append('Fatos e decisões lembrados (compartilhados entre Voz, Chat e Dev):')
        for f in facts:
            parts.append(f'- ({f["scope"]}) {f["content"]}')
    if eps:
        parts.append('Últimos episódios entre sessões:')
        for ep in eps:
            dt = time.strftime('%d/%m %H:%M', time.localtime(float(ep['updated_at'])))
            parts.append(f'- [{dt}] {ep["title"]}: {ep["summary"][:160]}')
    text = '\n'.join(parts)[:max_chars]
    _SHARED_BLOCK_CACHE['sig'] = sig
    _SHARED_BLOCK_CACHE['text'] = text
    return text


def get_status() -> dict[str, Any]:
    with _connect() as con:
        n_facts = int(con.execute('SELECT COUNT(*) FROM facts').fetchone()[0])
        n_eps = int(con.execute('SELECT COUNT(*) FROM episodes').fetchone()[0])
        n_vault = int(con.execute('SELECT COUNT(*) FROM vault_chunks').fetchone()[0])
        n_notes = int(con.execute('SELECT COUNT(DISTINCT rel_path) FROM vault_chunks').fetchone()[0])
    size_kb = MEMORY_DB.stat().st_size // 1024 if MEMORY_DB.is_file() else 0
    return {
        'db_path': str(MEMORY_DB),
        'size_kb': size_kb,
        'facts': n_facts,
        'episodes': n_eps,
        'vault_notes': n_notes,
        'vault_chunks': n_vault,
        'memory_md_bytes': OPENJARVIS_MEMORY_MD.stat().st_size if OPENJARVIS_MEMORY_MD.is_file() else 0,
    }


def minerva_memory(
    action: str = 'status',
    *,
    query: str = '',
    content: str = '',
    scope: str = 'geral',
    category: str = 'fato',
    area: str = '',
    fact_id: int | None = None,
    limit: int | None = None,
) -> str:
    """Ferramenta de memória persistente (fatos, episódios e busca no Obsidian Vault)."""
    act = _norm(action or 'status').replace(' ', '_')
    lim = max(1, min(30, int(limit) if isinstance(limit, (int, float)) and limit else 8))

    if act in ('status', 'info'):
        st = get_status()
        return (
            f'Memória persistente: {st["facts"]} fatos, {st["episodes"]} episódios, '
            f'{st["vault_notes"]} notas do Obsidian ({st["vault_chunks"]} trechos), '
            f'banco local {st["size_kb"]} KB (0600), MEMORY.md {st["memory_md_bytes"]} bytes.'
        )

    if act in ('remember', 'save', 'salvar', 'lembrar'):
        res = remember(content or query, scope=scope, category=category, source='tool')
        verb = 'Salvo' if res['created'] else 'Atualizado'
        return f'{verb} na memória [#{res["id"]} · {res["scope"]}]: {res["content"]}'

    if act in ('forget', 'delete', 'apagar', 'esquecer'):
        n = forget(fact_id=fact_id, query=query or content, scope=scope)
        if n == 0:
            return 'Nenhuma memória correspondente encontrada para apagar.'
        return f'{n} memória(s) removida(s).'

    if act in ('recall', 'search', 'buscar', 'lembrancas'):
        res = recall(query or content, scope=scope, limit=lim)
        lines: list[str] = []
        if res['facts']:
            lines.append('Fatos lembrados:')
            for f in res['facts']:
                lines.append(f'- [#{f["id"]} · {f["scope"]}] {f["content"]}')
        if res['episodes']:
            lines.append('Episódios relacionados:')
            for ep in res['episodes']:
                dt = time.strftime('%d/%m %H:%M', time.localtime(float(ep['updated_at'])))
                lines.append(f'- [{dt}] {ep["title"]}: {ep["summary"][:200]}')
        return '\n'.join(lines) if lines else f'Nada encontrado na memória para "{query or content}".'

    if act in ('episodes', 'episodios', 'historico', 'recent'):
        eps = list_episodes(limit=lim)
        if not eps:
            return 'Ainda não há episódios registrados.'
        lines = [f'Últimos episódios ({len(eps)}):']
        for ep in eps:
            dt = time.strftime('%d/%m %H:%M', time.localtime(float(ep['updated_at'])))
            lines.append(f'- [{dt}] {ep["title"]} ({ep["turns_count"]} falas): {ep["summary"][:180]}')
        return '\n'.join(lines)

    if act in ('vault_search', 'obsidian', 'buscar_notas'):
        hits = vault_search(query or content, area=area, limit=lim)
        if not hits:
            return f'Nenhuma nota do Obsidian encontrada para "{query or content}".'
        lines = [f'Notas do Obsidian ({len(hits)}):']
        for h in hits:
            lines.append(f'- {h["rel_path"]} › {h["heading"]}: {h["snippet"]}')
        return '\n'.join(lines)

    if act in ('reindex_vault', 'reindex', 'indexar'):
        stats = reindex_vault()
        return (
            f'Obsidian reindexado: {stats["files_total"]} notas ({stats["updated"]} atualizadas, '
            f'{stats["removed"]} removidas, {stats["chunks"]} trechos pesquisáveis).'
        )

    raise MinervaMemoryError(
        f'Ação desconhecida em minerva_memory: "{action}". '
        'Use status, remember, recall, forget, episodes, vault_search ou reindex_vault.'
    )


__all__ = [
    'AUREN_DB',
    'MEMORY_DB',
    'MinervaMemoryError',
    'OPENJARVIS_MEMORY_MD',
    'REMOTE_DEVICES_PATH',
    'VAULT_DIR',
    'build_shared_memory_block',
    'build_voice_memory_block',
    'forget',
    'get_status',
    'list_episodes',
    'list_facts',
    'list_voice_chats',
    'load_chat_turns',
    'minerva_memory',
    'recall',
    'reindex_vault',
    'remember',
    'sync_memory_md',
    'sync_turn_to_webui_chat',
    'vault_search',
]
