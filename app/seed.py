import asyncio
import json
import sys

import httpx
import psycopg

from app import memory
from app.config import load_config, settings
from app.db import make_pool
from app.rag import index_documents


def seed() -> dict[str, int]:
    state = json.loads((settings.data_dir / "service_state.json").read_text(encoding="utf-8"))
    lines = (settings.data_dir / "knowledge.jsonl").read_text(encoding="utf-8").splitlines()
    documents = [json.loads(line) for line in lines if line.strip()]

    with psycopg.connect(settings.database_url) as conn:
        for account in state["accounts"]:
            conn.execute(
                """
                INSERT INTO domain.accounts
                    (tenant_id, name, plan, region, storage_used_gib, storage_limit_gib)
                VALUES (%(tenant_id)s, %(name)s, %(plan)s, %(region)s,
                        %(storage_used_gib)s, %(storage_limit_gib)s)
                ON CONFLICT (tenant_id) DO UPDATE SET
                    name = EXCLUDED.name, plan = EXCLUDED.plan, region = EXCLUDED.region,
                    storage_used_gib = EXCLUDED.storage_used_gib,
                    storage_limit_gib = EXCLUDED.storage_limit_gib
                """,
                account,
            )
        for status in state["service_statuses"]:
            conn.execute(
                """
                INSERT INTO domain.service_statuses
                    (service_id, region, status, incident_id, description)
                VALUES (%(service_id)s, %(region)s, %(status)s, %(incident_id)s, %(description)s)
                ON CONFLICT (service_id, region) DO UPDATE SET
                    status = EXCLUDED.status, incident_id = EXCLUDED.incident_id,
                    description = EXCLUDED.description
                """,
                status,
            )
        for ticket in state["tickets"]:
            conn.execute(
                """
                INSERT INTO domain.tickets
                    (ticket_id, user_id, tenant_id, service_id, subject, description, priority, status)
                VALUES (%(ticket_id)s, %(user_id)s, %(tenant_id)s, %(service_id)s,
                        %(subject)s, %(description)s, %(priority)s, %(status)s)
                ON CONFLICT (ticket_id) DO NOTHING
                """,
                ticket,
            )
        for document in documents:
            conn.execute(
                """
                INSERT INTO agent.documents
                    (document_id, version, title, text, scope, tenant_id, status, source_kind)
                VALUES (%(document_id)s, %(version)s, %(title)s, %(text)s,
                        %(scope)s, %(tenant_id)s, %(status)s, %(source_kind)s)
                ON CONFLICT (document_id, version) DO UPDATE SET
                    title = EXCLUDED.title, text = EXCLUDED.text, scope = EXCLUDED.scope,
                    tenant_id = EXCLUDED.tenant_id, status = EXCLUDED.status,
                    source_kind = EXCLUDED.source_kind
                """,
                document,
            )
        counts = {}
        for table in ("domain.accounts", "domain.service_statuses", "domain.tickets", "agent.documents"):
            counts[table] = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    return counts


async def build_indexes(config: dict) -> None:
    print("index:", await index_documents(config))
    async with make_pool() as pool, httpx.AsyncClient() as http:
        print("memory index: embedded", await memory.sync_index(pool, http, config))


if __name__ == "__main__":
    for table, count in seed().items():
        print(f"{table}: {count}")
    if not settings.llm_api_key:
        sys.exit("index: not built, LLM_API_KEY is not set (embeddings are computed by the provider)")
    asyncio.run(build_indexes(load_config(settings.agent_config)))
