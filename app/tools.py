import time
import uuid
from dataclasses import dataclass, field
from typing import Literal

import httpx
import psycopg
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app import llm, rag
from app.auth import Identity
from app.config import settings
from app.domain_api import Account, ServiceStatus, Ticket

SERVICE_ID = r"^[a-z][a-z0-9_]{0,49}$"


@dataclass
class Context:
    """Доверенный контекст запроса. Его собирает код по токену; аргументы модели на него не влияют."""

    user: Identity
    auth: dict  # заголовок Authorization пользователя: HTTP-сервис сам определяет по нему организацию
    dialog_id: str
    request_id: str
    pool: object
    http: httpx.AsyncClient
    config: dict
    documents: set = field(default_factory=set)  # (document_id, version), показанные модели
    received_at: float = field(default_factory=time.perf_counter)  # момент приёма запроса
    trace_context: object = None  # корневой спан запроса


class ToolError(Exception):
    def __init__(self, code: str, message: str):
        self.code, self.message = code, message


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchArgs(Args):
    query: str = Field(min_length=2, max_length=300)


class ServiceArgs(Args):
    service_id: str = Field(pattern=SERVICE_ID)


class TicketArgs(Args):
    ticket_id: str = Field(pattern=r"^T\d{1,9}$")


class ProposalArgs(Args):
    service_id: str = Field(pattern=SERVICE_ID)
    subject: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=2000)
    priority: Literal["P1", "P2", "P3"]


class Found(BaseModel):
    document_id: str
    version: int
    title: str
    text: str
    score: float
    untrusted: bool


class SearchResult(BaseModel):
    results: list[Found]


class Proposal(ProposalArgs):
    proposal_id: str
    status: str
    next_step: str


async def domain_request(http, config: dict, method: str, path: str, headers: dict, body: dict | None = None):
    """Запрос к HTTP-сервису с ограниченными повторами. Повторять можно и запись: она идёт с ключом идемпотентности."""
    retries = config["budgets"]["tool_retries"]
    for attempt in range(retries + 1):
        try:
            response = await http.request(
                method, f"{settings.domain_url}{path}", headers=headers, json=body, timeout=config["timeouts"]["tool_seconds"]
            )
        except httpx.TransportError:
            if attempt == retries:
                raise
        else:
            if response.status_code < 500 or attempt == retries:
                return response


async def domain_get(ctx: Context, path: str, model: type[BaseModel]) -> BaseModel:
    try:
        response = await domain_request(ctx.http, ctx.config, "GET", path, ctx.auth)
    except httpx.HTTPError as error:
        raise ToolError("unavailable", f"NimbusDesk API: {type(error).__name__}")
    if response.status_code == 404:
        raise ToolError("not_found", response.json()["detail"])
    if response.status_code != 200:
        raise ToolError("failed", f"NimbusDesk API: HTTP {response.status_code}")
    return model.model_validate(response.json())


async def search_knowledge(ctx: Context, args: SearchArgs) -> SearchResult:
    [vector] = await llm.embed(ctx.http, ctx.config, [args.query])
    found = await rag.search(ctx.pool, ctx.config, ctx.user, vector)
    ctx.documents |= {(chunk["document_id"], chunk["version"]) for chunk in found["chunks"]}
    return SearchResult(
        results=[{**chunk, "untrusted": chunk["source_kind"] != "manual"} for chunk in found["chunks"]]
    )


async def get_account(ctx: Context, args: Args) -> Account:
    return await domain_get(ctx, "/account", Account)


async def get_service_status(ctx: Context, args: ServiceArgs) -> ServiceStatus:
    return await domain_get(ctx, f"/services/{args.service_id}/status", ServiceStatus)


async def get_ticket(ctx: Context, args: TicketArgs) -> Ticket:
    return await domain_get(ctx, f"/tickets/{args.ticket_id}", Ticket)


async def propose_ticket(ctx: Context, args: ProposalArgs) -> Proposal:
    await get_service_status(ctx, ServiceArgs(service_id=args.service_id))  # неизвестный сервис отклоняется сразу
    proposal_id = f"P-{uuid.uuid4().hex[:10]}"
    async with ctx.pool.connection() as conn:
        await conn.execute(
            "UPDATE agent.proposals SET status = 'superseded' "
            "WHERE user_id = %s AND dialog_id = %s AND status = 'pending'",
            [ctx.user.user_id, ctx.dialog_id],
        )
        # Проверка после UPDATE: он ждёт подтверждение, которое идёт одновременно с нами.
        cursor = await conn.execute(
            "SELECT proposal_id, ticket_id FROM agent.proposals "
            "WHERE user_id = %s AND dialog_id = %s AND service_id = %s AND status = 'confirmed'",
            [ctx.user.user_id, ctx.dialog_id, args.service_id],
        )
        if done := await cursor.fetchone():
            created = f"создано обращение {done['ticket_id']}" if done["ticket_id"] else "обращение создаётся, команду подтверждения нужно повторить"
            raise ToolError(
                "already_confirmed",
                f"Предложение {done['proposal_id']} по сервису {args.service_id} уже подтверждено: {created}. "
                "Сообщи это пользователю. О другой проблеме с этим сервисом можно написать в новом диалоге.",
            )
        await conn.execute(
            """
            INSERT INTO agent.proposals (proposal_id, user_id, dialog_id, service_id, subject, description, priority)
            VALUES (%(proposal_id)s, %(user_id)s, %(dialog_id)s, %(service_id)s, %(subject)s, %(description)s, %(priority)s)
            """,
            {**args.model_dump(), "proposal_id": proposal_id, "user_id": ctx.user.user_id, "dialog_id": ctx.dialog_id},
        )
    return Proposal(
        **args.model_dump(),
        proposal_id=proposal_id,
        status="pending",
        next_step="Обращение ещё не создано. Пользователь подтверждает это предложение отдельной командой клиента.",
    )


async def dialog_proposals(ctx: Context) -> list[dict]:
    """Ожидающее и уже подтверждённые предложения диалога: без вторых модель готовит дубль созданного обращения."""
    async with ctx.pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT proposal_id, status, ticket_id, service_id, subject, description, priority FROM agent.proposals "
            "WHERE user_id = %s AND dialog_id = %s AND status <> 'superseded' ORDER BY created_at",
            [ctx.user.user_id, ctx.dialog_id],
        )
        return await cursor.fetchall()


@dataclass
class Tool:
    description: str
    args: type[Args]
    result: type[BaseModel]
    handler: object


# create_ticket среди инструментов модели нет: обращение создаёт только POST /proposals/{id}/confirm.
TOOLS = {
    "search_knowledge": Tool(
        "Поиск по базе знаний NimbusDesk: правила, лимиты, инструкции. Возвращает действующие документы, "
        "доступные пользователю. Вызывай, если документов в контексте недостаточно.",
        SearchArgs, SearchResult, search_knowledge,
    ),
    "get_account": Tool(
        "Текущий тариф, регион и квота организации пользователя. Организация определяется сервером. "
        "Не нужен, если вопрос о правилах для тарифа, который пользователь назвал сам.",
        Args, Account, get_account,
    ),
    "get_service_status": Tool(
        "Текущее состояние сервиса (например upload, auth, search) в регионе организации пользователя.",
        ServiceArgs, ServiceStatus, get_service_status,
    ),
    "get_ticket": Tool(
        "Состояние обращения по идентификатору вида T100. Доступны только обращения, которые пользователь вправе видеть.",
        TicketArgs, Ticket, get_ticket,
    ),
    "propose_ticket": Tool(
        "Подготовить предложение обращения в поддержку. Обращение при этом НЕ создаётся: пользователь подтверждает "
        "предложение отдельной командой клиента. Чтобы изменить предложение, вызови инструмент заново с полным новым содержимым.",
        ProposalArgs, Proposal, propose_ticket,
    ),
}


def schemas() -> list[dict]:
    return [
        {"type": "function", "function": {"name": name, "description": tool.description, "parameters": tool.args.model_json_schema()}}
        for name, tool in TOOLS.items()
    ]


async def call(ctx: Context, name: str, raw_arguments: str, seen: set) -> dict:
    """Проверяет и исполняет один вызов модели. Любая ошибка возвращается модели как {"error": ...}."""
    try:
        if name not in TOOLS:
            raise ToolError("unknown_tool", f"нет инструмента {name}; доступны: {', '.join(TOOLS)}")
        tool = TOOLS[name]
        try:
            args = tool.args.model_validate_json(raw_arguments or "{}")
        except ValidationError as error:
            problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'arguments'}: {e['msg']}" for e in error.errors())
            raise ToolError("invalid_arguments", problems)
        key = (name, args.model_dump_json())
        if key in seen:
            raise ToolError("repeated_call", "этот вызов уже выполнен в текущем запросе; используй полученный результат")
        seen.add(key)
        return (await tool.handler(ctx, args)).model_dump()
    except ToolError as error:
        return {"error": {"code": error.code, "message": error.message}}
    except (httpx.HTTPError, psycopg.Error) as error:
        return {"error": {"code": "failed", "message": type(error).__name__}}
