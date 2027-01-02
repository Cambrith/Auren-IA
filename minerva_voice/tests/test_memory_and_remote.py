"""Testes de memória persistente, sync Voz ↔ webui.db, áudio remoto PWA e integração MCP/persona."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools/minerva-os-mcp'))

import minerva_os_mcp  # noqa: E402
from minerva_dev import persona  # noqa: E402
from minerva_voice import actions, audio, memory  # noqa: E402


def _setup_isolated_memory(monkeypatch, tmp_path: Path):
    mem_db = tmp_path / 'memory.db'
    mem_md = tmp_path / 'MEMORY.md'
    vault = tmp_path / 'vault'
    (vault / '02_Negocio_e_Trabalho').mkdir(parents=True)
    (vault / '04_Pessoal').mkdir(parents=True)
    (vault / '03_Projetos').mkdir(parents=True)
    (vault / '02_Negocio_e_Trabalho' / 'estagio.md').write_text(
        '# Estágio Liceu\nSistema de horários escolares em produção.\n', encoding='utf-8'
    )
    (vault / '04_Pessoal' / 'enem.md').write_text(
        '# ENEM 2026\nPlano de revisão de redação e matemática.\n', encoding='utf-8'
    )
    (vault / '03_Projetos' / 'minerva.md').write_text(
        '# Minerva\nAssistente local em Gentoo Linux com voz instantânea.\n', encoding='utf-8'
    )

    auren_db = tmp_path / 'webui.db'
    con = sqlite3.connect(auren_db)
    con.execute('CREATE TABLE user (id VARCHAR PRIMARY KEY, name TEXT, role TEXT, created_at BIGINT)')
    con.execute("INSERT INTO user VALUES ('u1', 'Cambrith', 'admin', 1)")
    con.execute(
        'CREATE TABLE chat (id VARCHAR PRIMARY KEY, user_id VARCHAR, title TEXT, created_at BIGINT, '
        'updated_at BIGINT, archived BOOLEAN, chat JSON, pinned BOOLEAN, meta JSON, current_message_id TEXT)'
    )
    con.execute(
        'CREATE TABLE chat_message (id TEXT PRIMARY KEY, chat_id TEXT, user_id TEXT, role TEXT, parent_id TEXT, '
        'content JSON, model_id TEXT, done BOOLEAN, created_at BIGINT, updated_at BIGINT, meta JSON, data JSON)'
    )
    con.commit()
    con.close()

    monkeypatch.setattr(memory, 'MEMORY_DB', mem_db)
    monkeypatch.setattr(memory, 'OPENJARVIS_MEMORY_MD', mem_md)
    monkeypatch.setattr(memory, 'VAULT_DIR', vault)
    monkeypatch.setattr(memory, 'AUREN_DB', auren_db)
    monkeypatch.setenv('MINERVA_MEMORY_OFFLINE', '1')
    memory._SHARED_BLOCK_CACHE['sig'] = None
    memory._SHARED_BLOCK_CACHE['text'] = ''
    return mem_db, mem_md, vault, auren_db


def test_memory_facts_isolation_vault_and_md_mirror(monkeypatch, tmp_path):
    _mem_db, mem_md, _vault, _auren_db = _setup_isolated_memory(monkeypatch, tmp_path)

    r1 = memory.remember('Prefiro respostas objetivas no terminal', scope='trabalho', category='preferencia')
    r2 = memory.remember('Revisar redação às quintas-feiras', scope='pessoal', category='estudo')
    assert r1['created'] and r2['created']

    # Busca com isolamento entre trabalho e pessoal
    work_hits = memory.recall('revisar preferencia', scope='trabalho', use_embeddings=False)['facts']
    assert all(f['scope'] != 'pessoal' for f in work_hits)
    personal_hits = memory.recall('revisar preferencia', scope='pessoal', use_embeddings=False)['facts']
    assert all(f['scope'] != 'trabalho' for f in personal_hits)

    # Indexação incremental do Obsidian Vault e isolamento de área
    st = memory.reindex_vault()
    assert st['files_total'] == 3 and st['updated'] == 3
    st2 = memory.reindex_vault()
    assert st2['updated'] == 0

    vh_work = memory.vault_search('redacao', area='trabalho')
    assert vh_work == []
    vh_pers = memory.vault_search('redacao', area='pessoal')
    assert len(vh_pers) == 1 and 'enem.md' in vh_pers[0]['rel_path']

    # Espelho MEMORY.md e bloco compartilhado na persona
    assert mem_md.is_file() and 'Prefiro respostas objetivas' in mem_md.read_text(encoding='utf-8')
    assert 'Memória Persistente Unificada' in persona.build_minerva_chat_system_prompt()
    assert 'Memória Persistente Unificada' in persona.build_minerva_dev_system_prompt()

    # Remover fato
    assert memory.forget(fact_id=r2['id']) == 1
    assert 'status' in memory.minerva_memory('status').lower() or 'memória' in memory.minerva_memory('status').lower()


def test_sync_voice_turns_to_webui_db(monkeypatch, tmp_path):
    _mem_db, _mem_md, _vault, auren_db = _setup_isolated_memory(monkeypatch, tmp_path)

    res1 = memory.sync_turn_to_webui_chat('chat-1', 'Bom dia, Minerva', 'Bom dia, Mestre!')
    res2 = memory.sync_turn_to_webui_chat('chat-1', 'Qual o status?', 'Tudo pronto.')
    assert res1['synced'] and res2['synced'] and res2['turns_count'] == 4

    con = sqlite3.connect(auren_db)
    msgs = con.execute('SELECT id, role, parent_id, content, data FROM chat_message ORDER BY rowid').fetchall()
    con.close()
    assert len(msgs) == 4
    # ID composto `{chat_id}-{uuid}` e `parent_id` sem prefixo
    assert all(m[0].startswith('chat-1-') for m in msgs)
    assert msgs[0][2] is None
    assert msgs[1][2] == msgs[0][0].removeprefix('chat-1-')
    assert json.loads(msgs[0][3]) == 'Bom dia, Minerva'
    # childrenIds encadeados
    assert json.loads(msgs[0][4])['childrenIds'] == [msgs[1][0].removeprefix('chat-1-')]

    chats = memory.list_voice_chats(only_voice=True)
    assert len(chats) == 1 and chats[0]['id'] == 'chat-1' and chats[0]['msg_count'] == 4
    turns = memory.load_chat_turns('chat-1')
    assert [t['role'] for t in turns] == ['user', 'assistant', 'user', 'assistant']
    blk = memory.build_voice_memory_block('chat-1')
    assert 'Continuação da conversa ativa' in blk and 'Tudo pronto.' in blk


def test_remote_audio_bridge_streams():
    async def go():
        rmic = audio.RemoteMicStream()
        await rmic.start()
        pcm_in = (np.ones(audio.FRAME * 2, dtype=np.float32) * 0.25 * 32767).astype('<i2').tobytes()
        rmic.push_pcm16(pcm_in)
        f1 = await rmic.read()
        f2 = await rmic.read()
        assert f1 is not None and f1.shape == (audio.FRAME,)
        assert f2 is not None and f2.shape == (audio.FRAME,)
        assert 0.2 < float(np.mean(f1)) < 0.3
        await rmic.stop()

        received = []
        rplay = audio.RemotePlayer(lambda b, r: received.append((b, r)))

        async def chunks():
            yield np.zeros(480, dtype=np.float32), 24000
            yield np.ones(480, dtype=np.float32) * 0.5, 24000

        await rplay.play_stream(chunks())
        assert len(received) == 2 and received[0][1] == 24000 and len(received[0][0]) == 960

    asyncio.run(go())


def test_memory_tool_exposed_in_actions_and_mcp():
    names = {d['name'] for d in actions.TOOL_DECLARATIONS}
    assert 'minerva_memory' in names
    mcp_res = minerva_os_mcp.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
    mcp_names = {t['name'] for t in mcp_res['result']['tools']}
    assert 'minerva_memory' in mcp_names
