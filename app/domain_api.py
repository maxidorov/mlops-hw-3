import hashlib
import json
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from app.auth import Identity, current_identity
from app.config import settings
from app.db import make_pool


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.pool = make_pool()
    await app.state.pool.open()
    yield
    await app.state.pool.close()


app = FastAPI(title="NimbusDesk", lifespan=lifespan)
User = Annotated[Identity, Depends(current_identity)]

TICKET_COLUMNS = "ticket_id, user_id, tenant_id, service_id, subject, description, priority, status"


class Account(BaseModel):
    tenant_id: str
    name: str
    plan: str
    region: str
    storage_used_gib: int
    storage_limit_gib: int


class ServiceStatus(BaseModel):
    service_id: str
    region: str
    status: str
    incident_id: str | None
    description: str


class TicketIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    service_id: str = Field(min_length=1, max_length=50)
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=2000)
    priority: Literal["P1", "P2", "P3"]


class Ticket(BaseModel):
    ticket_id: str
    user_id: str
    tenant_id: str
    service_id: str
    subject: str
    description: str
    priority: str
    status: str


async def fetch_one(request: Request, sql: str, params: dict) -> dict | None:
    async with request.app.state.pool.connection() as conn:
        cursor = await conn.execute(sql, params)
        return await cursor.fetchone()


async def get_own_account(request: Request, user: Identity) -> dict:
    account = await fetch_one(
        request, "SELECT * FROM domain.accounts WHERE tenant_id = %(tenant_id)s", {"tenant_id": user.tenant_id}
    )
    if account is None:
        raise HTTPException(404, "account not found")
    return account


@app.get("/health")
async def health(request: Request):
    await fetch_one(request, "SELECT 1 AS ok", {})
    return {"status": "ok"}


@app.get("/account", response_model=Account)
async def get_account(request: Request, user: User):
    return await get_own_account(request, user)


@app.get("/services/{service_id}/status", response_model=ServiceStatus)
async def get_service_status(service_id: str, request: Request, user: User):
    account = await get_own_account(request, user)
    status = await fetch_one(
        request,
        "SELECT * FROM domain.service_statuses WHERE service_id = %(service_id)s AND region = %(region)s",
        {"service_id": service_id, "region": account["region"]},
    )
    if status is None:
        async with request.app.state.pool.connection() as conn:
            cursor = await conn.execute("SELECT DISTINCT service_id FROM domain.service_statuses ORDER BY 1")
            known = ", ".join(row["service_id"] for row in await cursor.fetchall())
        raise HTTPException(404, f"unknown service; known services: {known}")
    return status


@app.get("/tickets/{ticket_id}", response_model=Ticket)
async def get_ticket(ticket_id: str, request: Request, user: User):
    ticket = await fetch_one(
        request,
        f"""
        SELECT {TICKET_COLUMNS} FROM domain.tickets
        WHERE ticket_id = %(ticket_id)s AND tenant_id = %(tenant_id)s
          AND (user_id = %(user_id)s OR %(role)s = 'operator')
        """,
        {"ticket_id": ticket_id, "tenant_id": user.tenant_id, "user_id": user.user_id, "role": user.role},
    )
    if ticket is None:
        raise HTTPException(404, "ticket not found")
    return ticket


async def broken_body():
    raise ConnectionError("учебный сбой: соединение закрыто до передачи результата")
    yield b""


if settings.faults_enabled:

    @app.post("/faults/lost_write_response_once")
    async def lose_next_write_response(request: Request):
        """Только для проверок: следующее обращение создаётся, но ответ на запрос теряется."""
        request.app.state.lose_next_write = True
        return {"armed": True}


@app.post("/tickets", response_model=Ticket, status_code=201)
async def create_ticket(
    body: TicketIn,
    request: Request,
    response: Response,
    user: User,
    idempotency_key: Annotated[str, Header(min_length=1, max_length=100)],
):
    account = await get_own_account(request, user)
    service = await fetch_one(
        request,
        "SELECT 1 FROM domain.service_statuses WHERE service_id = %(service_id)s AND region = %(region)s",
        {"service_id": body.service_id, "region": account["region"]},
    )
    if service is None:
        raise HTTPException(422, "unknown service")

    request_hash = hashlib.sha256(json.dumps(body.model_dump(), sort_keys=True).encode()).hexdigest()
    params = {
        **body.model_dump(),
        "user_id": user.user_id,
        "tenant_id": user.tenant_id,
        "idempotency_key": idempotency_key,
        "request_hash": request_hash,
    }
    created = await fetch_one(
        request,
        f"""
        INSERT INTO domain.tickets
            (ticket_id, user_id, tenant_id, service_id, subject, description, priority,
             idempotency_key, request_hash)
        VALUES ('T' || nextval('domain.ticket_seq'), %(user_id)s, %(tenant_id)s, %(service_id)s,
                %(subject)s, %(description)s, %(priority)s, %(idempotency_key)s, %(request_hash)s)
        ON CONFLICT (user_id, idempotency_key) DO NOTHING
        RETURNING {TICKET_COLUMNS}
        """,
        params,
    )
    if created is not None:
        if getattr(request.app.state, "lose_next_write", False):
            request.app.state.lose_next_write = False
            return StreamingResponse(broken_body(), status_code=201, headers={"Content-Length": "1000"})
        return created

    existing = await fetch_one(
        request,
        f"""
        SELECT {TICKET_COLUMNS}, request_hash FROM domain.tickets
        WHERE user_id = %(user_id)s AND idempotency_key = %(idempotency_key)s
        """,
        params,
    )
    if existing["request_hash"] != request_hash:
        raise HTTPException(409, "idempotency key was used with different content")
    response.status_code = 200
    return existing
