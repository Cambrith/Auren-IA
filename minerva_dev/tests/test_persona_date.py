"""A Minerva precisa saber a data de hoje e não confundir o carimbo do perfil com ela."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from minerva_dev import persona


def _at(year, month, day, hour=9, minute=5):
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("America/Sao_Paulo"))


def test_date_block_uses_given_moment_and_portuguese_weekday():
    block = persona.current_datetime_block(_at(2026, 11, 26, 10, 59))
    assert "quinta-feira, 26/11/2026, 10:59" in block
    assert "horário de Brasília" in block
    assert "ÚNICA fonte" in block


def test_date_block_covers_every_weekday():
    names = {persona.current_datetime_block(_at(2026, 11, d)).split("**")[1].split(",")[0] for d in range(23, 30)}
    assert names == set(persona._WEEKDAYS)


def test_date_block_changes_between_calls():
    a = persona.current_datetime_block(_at(2026, 11, 19))
    b = persona.current_datetime_block(_at(2026, 11, 26))
    assert a != b


def test_profile_stamp_is_relabeled_only_once():
    text = "# Perfil (atualizado em 2026-11-19 22:08)\n- outro (atualizado em 1999)\n"
    out = persona._label_profile_stamp(text)
    assert "snapshot técnico gerado em 2026-11-19 22:08; não é a data de hoje" in out
    assert "(atualizado em 1999)" in out  # só o primeiro carimbo (o do cabeçalho) é trocado


def test_chat_and_dev_prompts_end_with_current_date(monkeypatch):
    monkeypatch.setattr(persona, "load_master_system_profile", lambda: "# Perfil (snapshot antigo)")
    for prompt in (persona.build_minerva_chat_system_prompt(), persona.build_minerva_dev_system_prompt()):
        tail = prompt.rsplit("## Data e hora atuais", 1)[1]
        assert "nunca a data atual." in tail
        assert "# Perfil (snapshot antigo)" in prompt.split("## Data e hora atuais")[0]


def test_prompts_still_work_without_a_profile_file(monkeypatch):
    monkeypatch.setattr(persona, "load_master_system_profile", lambda: "")
    assert "## Data e hora atuais" in persona.build_minerva_chat_system_prompt()
    assert "## Data e hora atuais" in persona.build_minerva_dev_system_prompt(folderless=True)


def test_chat_prompt_tells_minerva_to_search_on_her_own_but_dev_does_not(monkeypatch):
    monkeypatch.setattr(persona, "load_master_system_profile", lambda: "")
    chat = persona.build_minerva_chat_system_prompt()
    assert "## Pesquisa na web" in chat and "`search_web`" in chat and "sem pedir permissão" in chat
    assert chat.index("## Pesquisa na web") < chat.index("## Data e hora atuais")  # a data continua no fim
    assert "## Pesquisa na web" not in persona.build_minerva_dev_system_prompt()
