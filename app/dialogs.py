import uuid

import psycopg
from psycopg.types.json import Jsonb

from app.auth import Identity


async def start(
    pool, config: dict, user: Identity, dialog_id: str, message: str, idempotency_key: str | None
) -> str | None:
    """Заводит запрос в состоянии running. None — в этом диалоге уже выполняется другой запрос."""
    request_id = uuid.uuid4().hex
    try:
        async with pool.connection() as conn:
            # Запрос старше общего срока уже не выполняется: его итог не удалось сохранить.
            await conn.execute(
                "UPDATE agent.requests SET state = 'error', detail = 'итог не сохранён', finished_at = now() "
                "WHERE user_id = %s AND dialog_id = %s AND state = 'running' "
                "AND created_at < now() - make_interval(secs => %s)",
                [user.user_id, dialog_id, config["timeouts"]["request_seconds"] + 10],
            )
            await conn.execute(
                "INSERT INTO agent.requests (request_id, user_id, dialog_id, message, idempotency_key) "
                "VALUES (%s, %s, %s, %s, %s)",
                [request_id, user.user_id, dialog_id, message, idempotency_key],
            )
    except psycopg.errors.UniqueViolation:
        return None
    return request_id


async def find_by_key(pool, user: Identity, idempotency_key: str) -> dict | None:
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "SELECT dialog_id, message, state, result FROM agent.requests "
            "WHERE user_id = %s AND idempotency_key = %s ORDER BY created_at DESC LIMIT 1",
            [user.user_id, idempotency_key],
        )
        return await cursor.fetchone()


async def finish(pool, result: dict) -> None:
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE agent.requests SET state = %s, answer = %s, detail = %s, result = %s, finished_at = now() "
            "WHERE request_id = %s AND state = 'running'",
            [result["state"], result["answer"], result["detail"], Jsonb(result), result["request_id"]],
        )


async def close_interrupted(pool) -> None:
    """Вызывается при старте: запросы, прерванные остановкой сервиса, не должны блокировать диалог."""
    async with pool.connection() as conn:
        await conn.execute(
            "UPDATE agent.requests SET state = 'error', detail = 'service restarted', finished_at = now() "
            "WHERE state = 'running'"
        )


async def history(pool, config: dict, user: Identity, dialog_id: str) -> list[dict]:
    """Последние завершённые пары «вопрос — ответ», начиная с новых, пока они помещаются в бюджет.
    Пара пропускается, если её ответ строился на факте памяти, который с тех пор изменён или удалён."""
    async with pool.connection() as conn:
        cursor = await conn.execute(
            """
            SELECT message, answer FROM agent.requests r
            WHERE user_id = %s AND dialog_id = %s AND state = 'completed' AND NOT EXISTS (
                SELECT 1 FROM jsonb_to_recordset(r.result -> 'memory') AS used (memory_key text, version integer)
                LEFT JOIN agent.memories m ON (m.user_id, m.memory_key, m.version) = (r.user_id, used.memory_key, used.version)
                WHERE m.version IS NULL)
            ORDER BY created_at DESC LIMIT %s
            """,
            [user.user_id, dialog_id, config["history"]["max_exchanges"]],
        )
        rows = await cursor.fetchall()
    messages, size = [], 0
    for row in rows:
        size += len(row["message"]) + len(row["answer"])
        if size > config["history"]["max_chars"]:
            break
        messages = [
            {"role": "user", "content": row["message"]},
            {"role": "assistant", "content": row["answer"]},
        ] + messages
    return messages
