import os

for name in ("alice", "anton", "olga", "boris"):
    os.environ[f"TOKEN_{name.upper()}"] = f"test-token-{name}"
os.environ["AGENT_CONFIG"] = "baseline"  # make release CONFIG=candidate не должен менять тесты
os.environ["LLM_API_KEY"] = ""
os.environ["LLM_MODEL"] = ""
os.environ["TRACES_URL"] = ""

import asyncio
import hashlib
import json
import re

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from app import agent_api, domain_api, llm, rag
from app.config import load_config, settings
from app.db import apply_schema
from app.seed import seed

TICKET = {"service_id": "upload", "subject": "Медленно", "description": "Файл грузится час", "priority": "P2"}


def auth(user: str) -> dict:
    return {"Authorization": f"Bearer test-token-{user}"}


def count(table: str) -> int:
    with psycopg.connect(settings.database_url) as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def sql(query: str) -> list:
    with psycopg.connect(settings.database_url) as conn:
        cursor = conn.execute(query)
        return cursor.fetchall() if cursor.description else []


async def fake_embed(http, config, texts):
    """Детерминированная замена эмбеддингов: мешок слов в 64 измерениях."""
    vectors = []
    for text in texts:
        vector = [0.0] * 64
        for word in re.findall(r"\w+", text.lower()):
            vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % 64] += 1.0
        vectors.append(vector)
    return vectors


def reindex(config: dict | None = None) -> dict:
    return asyncio.run(rag.index_documents(config or load_config("baseline")))


@pytest.fixture(autouse=True)
def initial_state(monkeypatch):
    monkeypatch.setattr(llm, "embed", fake_embed)
    apply_schema()
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("TRUNCATE domain.accounts, domain.service_statuses, domain.tickets, agent.documents, agent.chunks, agent.proposals, "
                     "agent.requests, agent.memories, agent.memory_index")
    seed()


@pytest.fixture
def domain():
    with TestClient(domain_api.app) as client:
        yield client


@pytest.fixture
def agent():
    with TestClient(agent_api.app) as client:
        yield client


def call(name: str, **arguments) -> dict:
    return {"id": f"call-{name}", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def send(agent, user: str, message: str, dialog_id: str = "d1", key: str | None = None) -> dict:
    """Отправляет сообщение и возвращает событие done вместе со списком всех событий."""
    headers = {**auth(user), **({"Idempotency-Key": key} if key else {})}
    response = agent.post("/chat", json={"message": message, "dialog_id": dialog_id}, headers=headers)
    assert response.status_code == 200
    events = [
        (block.split("\n")[0].removeprefix("event: "), json.loads(block.split("\n")[1].removeprefix("data: ")))
        for block in response.text.strip().split("\n\n")
    ]
    return {**events[-1][1], "events": events}


@pytest.fixture
def to_domain(domain):
    """Передаёт HTTP-запрос агента в настоящий сервис NimbusDesk."""

    def forward(request: httpx.Request) -> httpx.Response:
        headers = {key: request.headers[key] for key in ("authorization", "idempotency-key") if key in request.headers}
        body = json.loads(request.content) if request.content else None
        response = domain.request(request.method, request.url.path, headers=headers, json=body)
        return httpx.Response(response.status_code, json=response.json())

    return forward


@pytest.fixture
def chat(agent, to_domain, monkeypatch):
    """Отправляет сообщение агенту. Модель заменена сценарием: строка — текст ответа, список — вызовы инструментов."""
    script, seen = [], []

    async def fake_stream_chat(http, config, messages, tools):
        seen.append(json.dumps(messages, ensure_ascii=False))
        step = script.pop(0) if script else "Готово."
        if isinstance(step, str):
            yield "delta", step
            yield "message", {"role": "assistant", "content": step, "finish_reason": "stop"}
        else:
            yield "message", {"role": "assistant", "content": "", "tool_calls": step, "finish_reason": "tool_calls"}

    monkeypatch.setattr(llm, "stream_chat", fake_stream_chat)
    agent.app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(to_domain))

    def chat(user: str, message: str, *steps, **options) -> dict:
        script[:], seen[:] = steps, []
        return {**send(agent, user, message, **options), "model_saw": "\n".join(seen)}

    return chat


def stream(text: str, finish: str | None = "stop") -> httpx.Response:
    """Поток провайдера; finish=None — поток оборвался до конца ответа."""
    chunks = [{"choices": [{"delta": {"content": text}, "finish_reason": None}]}]
    if finish:
        usage = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110, "cost": 0.001}
        chunks.append({"choices": [{"delta": {}, "finish_reason": finish}], "usage": usage})
    return httpx.Response(200, text="".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks))


@pytest.fixture
def provider(agent, to_domain, monkeypatch):
    """Настоящий клиент модели поверх сценария HTTP-ответов провайдера. Возвращает функцию: (итог, число вызовов)."""

    async def no_wait(error, attempt):
        pass

    monkeypatch.setattr(llm, "wait_before_retry", no_wait)

    def ask(*replies, **options) -> tuple[dict, int]:
        left = list(replies)

        def handler(request: httpx.Request) -> httpx.Response:
            if not str(request.url).startswith(settings.llm_base_url):
                return to_domain(request)
            reply = left.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        agent.app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return send(agent, "alice", "вопрос", **options), len(replies) - len(left)

    return ask
