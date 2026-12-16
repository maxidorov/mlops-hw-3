from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.config import settings


def make_pool() -> AsyncConnectionPool:
    return AsyncConnectionPool(
        settings.database_url,
        min_size=1,
        max_size=10,
        timeout=5,
        check=AsyncConnectionPool.check_connection,  # после перезапуска базы не выдавать разорванные соединения
        open=False,
        kwargs={"row_factory": dict_row},
    )


def apply_schema() -> None:
    sql = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(7301)")
        conn.execute(sql)


if __name__ == "__main__":
    apply_schema()
    print("schema applied")
