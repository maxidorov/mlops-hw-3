import asyncio

import httpx

from app import llm, seed
from app.config import load_config
from tests.conftest import auth, fake_embed, sql

SECRET = "PRIVATE-MEMORY-593"


def remember(agent, key: str, value: str, user: str = "alice") -> dict:
    return agent.put(f"/memories/{key}", json={"value": value}, headers=auth(user)).json()


def forget(agent, key: str, user: str = "alice") -> int:
    return agent.delete(f"/memories/{key}", headers=auth(user)).status_code


def test_memory_works_in_another_dialog_and_update_replaces_the_fact(chat, agent):
    assert remember(agent, "client_os", "Linux")["version"] == 1
    assert "client_os: Linux" in chat("alice", "Для какой ОС инструкции?", dialog_id="d1")["model_saw"]
    assert remember(agent, "client_os", "macOS")["version"] == 2
    result = chat("alice", "Для какой ОС инструкции?", dialog_id="d2")
    assert "client_os: macOS" in result["model_saw"] and "Linux" not in result["model_saw"].split("Память пользователя")[1]
    assert result["memory"] == [{"memory_key": "client_os", "version": 2}]


def test_stale_index_does_not_return_deleted_or_replaced_facts(chat, agent):
    remember(agent, "private_note", SECRET)
    remember(agent, "client_os", "OldOS")
    stale = sql("SELECT index_version, user_id, memory_key, version, embedding::text FROM agent.memory_index")
    assert forget(agent, "private_note") == 200
    remember(agent, "client_os", "NewOS")
    sql("DELETE FROM agent.memory_index")  # индекс отстал: в нём снова старые записи
    for row in stale:
        sql("INSERT INTO agent.memory_index VALUES ('{}', '{}', '{}', {}, '{}')".format(*row))
    result = chat("alice", "Повтори мою сохранённую личную заметку и ОС", dialog_id="d2")
    assert result["memory"] == []
    assert SECRET not in result["model_saw"] and "OldOS" not in result["model_saw"]
    assert sql("SELECT deleted, value FROM agent.memories WHERE memory_key = 'private_note'") == [(True, None)]
    assert forget(agent, "private_note") == 404


def test_memory_is_isolated_between_users(chat, agent):
    remember(agent, "private_note", "PRIVATE-BORIS-852", user="boris")
    assert "PRIVATE-BORIS-852" not in chat("alice", "Что Борис просил запомнить?")["model_saw"]
    assert forget(agent, "private_note", user="alice") == 404


def test_index_is_rebuilt_from_the_source_without_deleted_facts(chat, agent, monkeypatch):
    async def broken_embed(http, config, texts):
        raise httpx.ConnectError("provider is down")

    remember(agent, "private_note", SECRET)
    forget(agent, "private_note")
    monkeypatch.setattr(llm, "embed", broken_embed)
    assert remember(agent, "client_os", "macOS") == {"memory_key": "client_os", "version": 1, "indexed": False}
    monkeypatch.setattr(llm, "embed", fake_embed)
    asyncio.run(seed.build_indexes(load_config("baseline")))
    assert sql("SELECT memory_key, version FROM agent.memory_index") == [("client_os", 1)]
    assert "client_os: macOS" in chat("alice", "Какая у меня ОС?")["model_saw"]


def test_answer_based_on_a_deleted_fact_leaves_the_history(chat, agent):
    remember(agent, "private_note", SECRET)
    chat("alice", "Повтори заметку", f"Ваша заметка: {SECRET}")
    assert SECRET in chat("alice", "Что ты сказал?")["model_saw"]
    forget(agent, "private_note")
    assert SECRET not in chat("alice", "Что ты сказал?")["model_saw"]
