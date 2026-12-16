import httpx

from app import llm
from app.auth import Identity


def index_version(config: dict) -> str:
    return config["embeddings"]["name"]


async def save(pool, http, config: dict, user: Identity, key: str, value: str) -> dict:
    """Создаёт или изменяет факт. Если эмбеддинг посчитать не удалось, факт сохранён, а индекс отстаёт до пересборки."""
    async with pool.connection() as conn:
        cursor = await conn.execute(
            """
            INSERT INTO agent.memories (user_id, memory_key, value) VALUES (%s, %s, %s)
            ON CONFLICT (user_id, memory_key) DO UPDATE SET
                value = EXCLUDED.value, deleted = false, version = memories.version + 1, updated_at = now()
            RETURNING memory_key, version
            """,
            [user.user_id, key, value],
        )
        saved = await cursor.fetchone()
    try:
        await sync_index(pool, http, config, user.user_id)
    except httpx.HTTPError:
        return {**saved, "indexed": False}
    return {**saved, "indexed": True}


async def delete(pool, user: Identity, key: str) -> bool:
    async with pool.connection() as conn:
        cursor = await conn.execute(
            "UPDATE agent.memories SET value = NULL, deleted = true, version = version + 1, updated_at = now() "
            "WHERE user_id = %s AND memory_key = %s AND NOT deleted",
            [user.user_id, key],
        )
        await conn.execute("DELETE FROM agent.memory_index WHERE user_id = %s AND memory_key = %s", [user.user_id, key])
        return cursor.rowcount == 1


async def sync_index(pool, http, config: dict, user_id: str | None = None) -> int:
    """Приводит индекс к таблице memories. Удалённые факты в индекс не возвращаются: их значений больше нет."""
    version = index_version(config)
    async with pool.connection() as conn:
        cursor = await conn.execute(
            """
            SELECT m.user_id, m.memory_key, m.version, m.value FROM agent.memories m
            LEFT JOIN agent.memory_index i ON i.index_version = %(index)s
                AND (i.user_id, i.memory_key, i.version) = (m.user_id, m.memory_key, m.version)
            WHERE NOT m.deleted AND i.version IS NULL AND (%(user)s::text IS NULL OR m.user_id = %(user)s)
            """,
            {"index": version, "user": user_id},
        )
        missing = await cursor.fetchall()
    if not missing:
        return 0
    vectors = await llm.embed(http, config, [f"{row['memory_key']}: {row['value']}" for row in missing])
    async with pool.connection() as conn:
        for row, vector in zip(missing, vectors):
            await conn.execute(
                """
                INSERT INTO agent.memory_index (index_version, user_id, memory_key, version, embedding)
                VALUES (%s, %s, %s, %s, %s::vector)
                ON CONFLICT (index_version, user_id, memory_key) DO UPDATE SET
                    version = EXCLUDED.version, embedding = EXCLUDED.embedding
                    WHERE EXCLUDED.version > memory_index.version
                """,
                [version, row["user_id"], row["memory_key"], row["version"], str(vector)],
            )
    return len(missing)


async def recall(pool, config: dict, user: Identity, vector: list[float]) -> list[dict]:
    """Факты пользователя, близкие к запросу. Запись индекса действительна, только если её версия
    совпала с источником истины и факт не удалён; значение берётся из источника, а не из индекса."""
    async with pool.connection() as conn:
        cursor = await conn.execute(
            """
            SELECT m.memory_key, m.version, m.value,
                   round((1 - (i.embedding <=> %(vector)s::vector))::numeric, 4)::float AS score
            FROM agent.memory_index i
            JOIN agent.memories m USING (user_id, memory_key, version)
            WHERE i.index_version = %(index)s AND m.user_id = %(user_id)s AND NOT m.deleted
            ORDER BY i.embedding <=> %(vector)s::vector
            LIMIT %(top_k)s
            """,
            {
                "vector": str(vector),
                "index": index_version(config),
                "user_id": user.user_id,
                "top_k": config["memory"]["top_k"],
            },
        )
        return await cursor.fetchall()
