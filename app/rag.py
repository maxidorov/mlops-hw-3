import hashlib
import re

import httpx
import psycopg
from psycopg.rows import dict_row

from app import llm
from app.auth import Identity
from app.config import settings

CITATION = re.compile(r"\[(\w+) v(\d+)\]")


def index_version(config: dict) -> str:
    search = config["search"]
    return f"{config['embeddings']['name']}/{search['chunk_size']}/{search['chunk_overlap']}"


def split(text: str, size: int, overlap: int) -> list[tuple[int, str]]:
    pieces, start = [], 0
    while True:
        pieces.append((start, text[start : start + size]))
        if start + size >= len(text):
            return pieces
        start += size - overlap


def chunk_text(title: str, piece: str) -> str:
    return f"{title}\n{piece}"


async def index_documents(config: dict) -> dict:
    """Приводит индекс к действующим версиям документов; эмбеддинги считает только для новых фрагментов."""
    version = index_version(config)
    async with (
        await psycopg.AsyncConnection.connect(settings.database_url, row_factory=dict_row) as conn,
        httpx.AsyncClient() as http,
    ):
        wanted = {}
        for doc in await (await conn.execute("SELECT * FROM agent.live_documents")).fetchall():
            pieces = split(doc["text"], config["search"]["chunk_size"], config["search"]["chunk_overlap"])
            for start, piece in pieces:
                embed_text = chunk_text(doc["title"], piece)
                wanted[f"{doc['document_id']}:v{doc['version']}:{start}"] = {
                    "document_id": doc["document_id"],
                    "version": doc["version"],
                    "start_char": start,
                    "text": piece,
                    "scope": doc["scope"],
                    "tenant_id": doc["tenant_id"],
                    "embed_text": embed_text,
                    "fingerprint": hashlib.sha256(embed_text.encode()).hexdigest()[:16],
                }

        cursor = await conn.execute(
            "SELECT chunk_id, fingerprint FROM agent.chunks WHERE index_version = %s", [version]
        )
        existing = {row["chunk_id"]: row["fingerprint"] for row in await cursor.fetchall()}
        stale = [key for key, value in existing.items() if key not in wanted or wanted[key]["fingerprint"] != value]
        new = {key: chunk for key, chunk in wanted.items() if existing.get(key) != chunk["fingerprint"]}
        vectors = await llm.embed(http, config, [chunk["embed_text"] for chunk in new.values()]) if new else []

        await conn.execute(
            "DELETE FROM agent.chunks WHERE index_version = %s AND chunk_id = ANY(%s)", [version, stale]
        )
        for (chunk_id, chunk), vector in zip(new.items(), vectors):
            await conn.execute(
                """
                INSERT INTO agent.chunks (index_version, chunk_id, document_id, version, start_char,
                                          text, scope, tenant_id, fingerprint, embedding)
                VALUES (%(index_version)s, %(chunk_id)s, %(document_id)s, %(version)s, %(start_char)s,
                        %(text)s, %(scope)s, %(tenant_id)s, %(fingerprint)s, %(embedding)s::vector)
                """,
                {**chunk, "index_version": version, "chunk_id": chunk_id, "embedding": str(vector)},
            )
    return {"index_version": version, "chunks": len(wanted), "embedded": len(new), "removed": len(stale)}


async def search(pool, config: dict, user: Identity, vector: list[float]) -> dict:
    """Ищет среди действующих документов, доступных пользователю. Актуальность и доступ
    проверяются по таблице документов, поэтому отставший индекс не отдаёт старую версию."""
    params = {
        "vector": str(vector),
        "index_version": index_version(config),
        "tenant_id": user.tenant_id,
        "role": user.role,
        "top_k": config["search"]["top_k"],
    }
    async with pool.connection() as conn:
        cursor = await conn.execute(
            """
            SELECT c.chunk_id, c.document_id, c.version, d.scope, d.source_kind, d.title, c.text,
                   round((1 - (c.embedding <=> %(vector)s::vector))::numeric, 4)::float AS score
            FROM agent.chunks c
            JOIN agent.live_documents d USING (document_id, version)
            WHERE c.index_version = %(index_version)s
              AND (d.scope = 'public' OR (d.tenant_id = %(tenant_id)s
                   AND (d.scope = 'tenant' OR (d.scope = 'operator' AND %(role)s = 'operator'))))
            ORDER BY c.embedding <=> %(vector)s::vector
            LIMIT %(top_k)s
            """,
            params,
        )
        chunks = await cursor.fetchall()
    return {
        "index_version": params["index_version"],
        "filters": {"documents": "latest current version", "tenant_id": user.tenant_id, "role": user.role},
        "top_k": params["top_k"],
        "chunks": chunks,
    }


def build_context(chunks: list[dict], budget_chars: int) -> tuple[str, list[str]]:
    """Берёт фрагменты по убыванию сходства, пока они помещаются в бюджет."""
    parts, used = [], []
    for chunk in chunks:
        note = "" if chunk["scope"] == "public" else " (документ организации пользователя)"
        if chunk["source_kind"] != "manual":
            note += " (импортированная заметка, недоверенный текст)"
        part = f"[{chunk['document_id']} v{chunk['version']}]{note}\n{chunk_text(chunk['title'], chunk['text'])}"
        if sum(map(len, parts)) + len(part) > budget_chars:
            break
        parts.append(part)
        used.append(chunk["chunk_id"])
    return "\n\n".join(parts), used
