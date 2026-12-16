import asyncio
import json
import time
from contextlib import asynccontextmanager
from typing import Annotated

import httpx
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Path, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app import agent, dialogs, memory, tracing
from app.auth import Identity, current_identity
from app.config import ROOT, digest, load_config, settings
from app.db import make_pool
from app.llm import check_llm
from app.rag import index_version
from app.tools import Context, domain_request, schemas


def versions(config: dict) -> dict:
    """Набор версий, который произвёл ответ; записывается в каждый запрос."""
    corpus = (settings.data_dir / "knowledge.jsonl").read_bytes()
    return {
        "config": config["version"],
        "prompt": config["prompt_version"],
        "model": settings.llm_model or config["model"]["name"],
        "index": index_version(config),
        "tools": digest(json.dumps(schemas(), sort_keys=True).encode()),
        "corpus": digest(corpus),
        "code": digest(b"".join(path.read_bytes() for path in sorted((ROOT / "app").glob("*.*")))),
    }


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.config = load_config(settings.agent_config)
    app.state.config["versions"] = versions(app.state.config)
    app.state.pool = make_pool()
    app.state.http = httpx.AsyncClient(timeout=5)
    app.state.running = {}
    await app.state.pool.open()
    await dialogs.close_interrupted(app.state.pool)
    yield
    await app.state.http.aclose()
    await app.state.pool.close()


app = FastAPI(title="NimbusDesk agent", lifespan=lifespan)


@app.exception_handler(psycopg.OperationalError)
async def storage_unavailable(request: Request, error: psycopg.OperationalError):
    return JSONResponse({"detail": "storage is unavailable"}, status_code=503)


async def check_postgres(pool) -> dict:
    try:
        async with pool.connection(timeout=3) as conn:
            cursor = await conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
            vector = await cursor.fetchone()
    except Exception as error:
        failed = {"ok": False, "detail": type(error).__name__}
        return {"postgres": failed, "vector_store": failed}
    return {
        "postgres": {"ok": True, "detail": "connected"},
        "vector_store": {
            "ok": vector is not None,
            "detail": f"pgvector {vector['extversion']}" if vector else "extension vector is missing",
        },
    }


async def check_http(http: httpx.AsyncClient, url: str) -> dict:
    try:
        response = await http.get(url)
    except httpx.HTTPError as error:
        return {"ok": False, "detail": type(error).__name__}
    return {"ok": response.status_code == 200, "detail": f"HTTP {response.status_code}"}


@app.get("/health")
async def health(request: Request, response: Response, full: bool = False):
    state = request.app.state
    required = await check_postgres(state.pool)
    required["domain_service"] = await check_http(state.http, f"{settings.domain_url}/health")
    ok = all(check["ok"] for check in required.values())
    if not ok:
        response.status_code = 503
    result = {"status": "ok" if ok else "fail", "config_version": state.config["version"], "required": required}
    if full:
        result["llm"] = await check_llm(state.http, state.config)
        result["trace_viewer"] = await check_http(state.http, f"{settings.traces_url}/healthz")
    return result


User = Annotated[Identity, Depends(current_identity)]
KEY = r"^[\w-]{1,64}$"


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    dialog_id: str = Field(pattern=KEY)


class MemoryIn(BaseModel):
    value: str = Field(min_length=1, max_length=500)


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/chat")
async def chat(
    body: ChatIn, request: Request, user: User, idempotency_key: Annotated[str | None, Header(pattern=KEY)] = None
):
    """Ответ потоком SSE: события request, status, tool, proposal — служебные; delta — текст ответа; done — итог."""
    received_at = time.perf_counter()
    state = request.app.state
    if idempotency_key and (previous := await dialogs.find_by_key(state.pool, user, idempotency_key)):
        if (previous["dialog_id"], previous["message"]) != (body.dialog_id, body.message):
            raise HTTPException(409, "idempotency key was used with different content")
        if previous["state"] in ("completed", "limit_reached"):
            result = {**previous["result"], "replayed": True}
            replay = [sse("delta", {"text": result["answer"]}), sse("done", result)]
            return StreamingResponse(iter(replay), media_type="text/event-stream")

    if len(state.running) >= state.config["budgets"]["max_parallel_requests"]:
        raise HTTPException(429, "too many parallel requests", headers={"Retry-After": "2"})
    slot = object()
    state.running[slot] = None  # место занимается сразу, до первого await
    request_id = None
    try:
        request_id = await dialogs.start(state.pool, state.config, user, body.dialog_id, body.message, idempotency_key)
    finally:
        if request_id is None:
            del state.running[slot]
    if request_id is None:
        raise HTTPException(409, "another request is running in this dialog; wait until it finishes")

    auth = {"Authorization": request.headers["authorization"]}
    ctx = Context(user, auth, body.dialog_id, request_id, state.pool, state.http, state.config, received_at=received_at)
    queue = asyncio.Queue()
    # Агент работает в отдельной задаче: у неё свой срок, а обрыв соединения её отменяет.
    task = asyncio.create_task(agent.run(ctx, body.message, lambda event, data: queue.put_nowait((event, data))))
    state.running[slot] = task
    task.add_done_callback(lambda _: state.running.pop(slot))

    async def events():
        event, delivery = None, None
        try:
            while event != "done":
                event, data = await queue.get()
                if event == "delta" and delivery is None:  # передача ответа: от первого фрагмента до события done
                    delivery = tracing.start("delivery", "CHAIN", context=ctx.trace_context)
                yield sse(event, data)
        finally:
            if delivery:
                if event != "done":
                    tracing.fail(delivery, "connection closed by client")
                delivery.end()
            task.cancel()

    return StreamingResponse(events(), media_type="text/event-stream")


@app.get("/dialogs/{dialog_id}")
async def get_dialog(dialog_id: str, request: Request, user: User):
    async with request.app.state.pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT request_id, state, detail, message, answer, created_at, result ->> 'config_version' AS config_version "
            "FROM agent.requests "
            "WHERE user_id = %s AND dialog_id = %s ORDER BY created_at",
            [user.user_id, dialog_id],
        )
        return await cursor.fetchall()


@app.put("/memories/{memory_key}")
async def save_memory(
    memory_key: Annotated[str, Path(pattern=KEY)], body: MemoryIn, request: Request, user: User
):
    """Память меняется только этой явной командой клиента: инструмента записи в память у модели нет."""
    state = request.app.state
    return await memory.save(state.pool, state.http, state.config, user, memory_key, body.value)


@app.delete("/memories/{memory_key}")
async def delete_memory(memory_key: str, request: Request, user: User):
    if not await memory.delete(request.app.state.pool, user, memory_key):
        raise HTTPException(404, "memory not found")
    return {"memory_key": memory_key, "deleted": True}


@app.post("/proposals/{proposal_id}/confirm")
async def confirm_proposal(proposal_id: str, request: Request, user: User):
    """Единственный путь создания обращения. Ключ идемпотентности — идентификатор предложения,
    поэтому одно предложение даёт не больше одного обращения, сколько бы раз его ни подтверждали."""
    state = request.app.state
    async with state.pool.connection() as conn:
        # Подтверждение записывается до создания обращения: после этого предложение нельзя заменить новым,
        # даже если ответ сервиса потерян.
        await conn.execute(
            "UPDATE agent.proposals SET status = 'confirmed' WHERE proposal_id = %s AND user_id = %s AND status = 'pending'",
            [proposal_id, user.user_id],
        )
        cursor = await conn.execute(
            "SELECT * FROM agent.proposals WHERE proposal_id = %s AND user_id = %s", [proposal_id, user.user_id]
        )
        proposal = await cursor.fetchone()
    if proposal is None:
        raise HTTPException(404, "proposal not found")
    if proposal["status"] == "superseded":
        raise HTTPException(409, "proposal was replaced by a newer one; confirm the new proposal")
    try:
        response = await domain_request(
            state.http, state.config, "POST", "/tickets",
            headers={"Authorization": request.headers["authorization"], "Idempotency-Key": proposal_id},
            body={key: proposal[key] for key in ("service_id", "subject", "description", "priority")},
        )
    except httpx.HTTPError as error:
        raise HTTPException(502, f"NimbusDesk API is unavailable ({type(error).__name__}); repeat the confirmation")
    if response.status_code not in (200, 201):
        raise HTTPException(502, f"NimbusDesk API: HTTP {response.status_code}")
    ticket = response.json()
    async with state.pool.connection() as conn:
        await conn.execute(
            "UPDATE agent.proposals SET ticket_id = %s WHERE proposal_id = %s",
            [ticket["ticket_id"], proposal_id],
        )
    return {"proposal_id": proposal_id, "created": proposal["ticket_id"] is None, "ticket": ticket}
