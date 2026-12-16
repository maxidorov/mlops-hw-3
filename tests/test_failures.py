import asyncio
import copy

import httpx
import psycopg
import pytest

from app import agent as agent_loop
from app import dialogs, llm
from app.auth import Identity
from app.config import load_config
from app.db import make_pool
from app.tools import Context
from tests.conftest import auth, call, count, send, sql, stream

PROPOSE = call("propose_ticket", service_id="upload", subject="Медленно", description="Нужна помощь", priority="P2")


def configure(agent, **changes) -> None:
    config = copy.deepcopy(load_config("baseline"))
    for name, value in changes.items():
        section = next(section for section in ("budgets", "timeouts") if name in config[section])
        config[section][name] = value
    agent.app.state.config = config


def test_transient_model_failures_are_retried(provider):
    result, calls = provider(httpx.Response(429), httpx.ReadTimeout("slow"), stream("Ответ."))
    assert (result["state"], result["answer"], calls) == ("completed", "Ответ.", 3)
    usage = {"llm_calls": 1, "llm_retries": 2, "unmetered_calls": 2, "input_tokens": 100, "output_tokens": 10, "cost_usd": 0.001}
    assert result["usage"] == usage


@pytest.mark.parametrize("failure, calls, detail", [(503, 3, "HTTP 503"), (400, 1, "HTTP 400")])
def test_retries_are_limited_and_only_for_transient_errors(provider, failure, calls, detail):
    result, made = provider(*[httpx.Response(failure) for _ in range(5)])
    assert (result["state"], made) == ("error", calls)
    assert detail in result["detail"]


def test_partial_answer_is_never_glued_to_a_new_generation(provider):
    result, calls = provider(stream("Начало", finish=None), stream("Другой ответ."))
    assert (result["state"], result["answer"], calls) == ("error", "Начало", 1)
    assert sql("SELECT state FROM agent.requests") == [("error",)]


def test_empty_answer_is_a_failure_and_is_retried(provider):
    result, calls = provider(stream(""), stream("Ответ."))
    assert (result["state"], result["answer"], calls) == ("completed", "Ответ.", 2)
    assert result["usage"]["cost_usd"] == 0.002  # пустой ответ тоже оплачен
    result, calls = provider(*[stream(" ") for _ in range(3)], dialog_id="d2")
    assert (result["state"], calls) == ("error", 3) and "EmptyAnswer" in result["detail"]


def test_answer_cut_by_the_output_limit_is_not_completed(provider):
    result, _ = provider(stream("Длинный отв", finish="length"))
    assert result["state"] == "limit_reached" and "длина ответа" in result["detail"]


async def endless_answer(http, config, messages, tools):
    yield "delta", "Нач"
    await asyncio.sleep(60)


def test_request_has_a_deadline(agent, monkeypatch):
    configure(agent, request_seconds=0.3)
    monkeypatch.setattr(llm, "stream_chat", endless_answer)
    result = send(agent, "alice", "вопрос")
    assert result["state"] == "limit_reached" and "срок" in result["detail"]


def test_cancelled_request_stops_the_agent_and_is_recorded(monkeypatch):
    monkeypatch.setattr(llm, "stream_chat", endless_answer)
    config, user = load_config("baseline"), Identity("alice", "aurora", "user")

    async def scenario():
        async with make_pool() as pool, httpx.AsyncClient() as http:
            request_id = await dialogs.start(pool, config, user, "d1", "вопрос", None)
            ctx = Context(user, {}, "d1", request_id, pool, http, config)
            task = asyncio.create_task(agent_loop.run(ctx, "вопрос", lambda event, data: None))
            await asyncio.sleep(0.3)
            task.cancel()
            await asyncio.wait([task], timeout=2)
            assert task.done()

    asyncio.run(scenario())
    assert sql("SELECT state, answer FROM agent.requests") == [("cancelled", "Нач")]


def test_vector_store_failure_leaves_tools_available(chat):
    sql("ALTER TABLE agent.chunks RENAME TO chunks_lost")
    try:
        result = chat("alice", "Какой тариф?", [call("get_account")], "Team.")
    finally:
        sql("ALTER TABLE agent.chunks_lost RENAME TO chunks")
    assert (result["state"], result["tools"][0]["ok"]) == ("completed", True)
    assert "error" in result["retrieval"] and "недоступен" in result["model_saw"]


def test_storage_failure_is_a_controlled_error(agent, monkeypatch):
    async def broken(*args):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(dialogs, "start", broken)
    response = agent.post("/chat", json={"message": "вопрос", "dialog_id": "d1"}, headers=auth("alice"))
    assert response.status_code == 503
    assert agent.app.state.running == {}


@pytest.mark.parametrize("failures, outcome", [(1, None), (2, "unavailable")])
def test_tool_http_failure_is_retried_then_reported(chat, agent, to_domain, failures, outcome):
    left = [httpx.ConnectError("down")] * failures

    def flaky(request: httpx.Request) -> httpx.Response:
        if left:
            raise left.pop()
        return to_domain(request)

    agent.app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(flaky))
    result = chat("alice", "Какой тариф?", [call("get_account")], "Ответ.")
    assert (result["state"], result["tools"][0].get("error")) == ("completed", outcome)


def test_lost_write_response_does_not_create_a_second_ticket(chat, agent, to_domain):
    proposal_id = chat("alice", "Подготовь обращение", [PROPOSE], "Подтвердите.")["proposal_id"]
    lost = ["первый ответ", "ответ на повтор"]

    def lose_response(request: httpx.Request) -> httpx.Response:
        response = to_domain(request)  # обращение уже создано
        if lost:
            raise httpx.RemoteProtocolError(lost.pop())
        return response

    agent.app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(lose_response))
    confirm = [agent.post(f"/proposals/{proposal_id}/confirm", headers=auth("alice"))]
    # Ответ потерян, клиент видел ошибку: заменить подтверждённое предложение новым уже нельзя.
    assert chat("alice", "Создай заново", [PROPOSE], "Повторите подтверждение.")["tools"][0]["error"] == "already_confirmed"
    confirm += [agent.post(f"/proposals/{proposal_id}/confirm", headers=auth("alice")) for _ in range(2)]
    assert [response.status_code for response in confirm] == [502, 200, 200]
    assert confirm[1].json()["ticket"] == confirm[2].json()["ticket"]
    assert count("domain.tickets") == 4


def test_idempotency_key_replays_the_finished_answer(chat, agent):
    first = chat("alice", "Вопрос", "Ответ.", key="k1")
    repeat = chat("alice", "Вопрос", "Новая генерация.", key="k1")
    assert repeat["replayed"] and repeat["model_saw"] == ""
    assert (repeat["request_id"], repeat["answer"]) == (first["request_id"], "Ответ.")
    other = {"message": "Другой вопрос", "dialog_id": "d1"}
    assert agent.post("/chat", json=other, headers={**auth("alice"), "Idempotency-Key": "k1"}).status_code == 409
    assert "replayed" not in chat("boris", "Вопрос", key="k1")  # ключ действует в пределах пользователя


def test_failed_request_can_be_repeated_with_the_same_key(provider):
    failed, _ = provider(stream("Начало", finish=None), key="k1")
    repeated, _ = provider(stream("Полный ответ."), key="k1")
    assert (failed["state"], repeated["state"], repeated["answer"]) == ("error", "completed", "Полный ответ.")
    assert repeated["request_id"] != failed["request_id"]


def test_parallel_and_input_limits(chat, agent):
    configure(agent, max_input_chars=1000)
    result = chat("alice", "вопрос")
    assert result["state"] == "limit_reached" and result["model_saw"] == ""
    configure(agent, max_parallel_requests=0)
    response = agent.post("/chat", json={"message": "вопрос", "dialog_id": "d2"}, headers=auth("alice"))
    assert (response.status_code, response.headers["retry-after"]) == (429, "2")
