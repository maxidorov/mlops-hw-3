"""Нагрузка на работающий стенд: python -m evals.load <параллелизм>. Задержки измеряет клиент по событиям потока."""
import asyncio
import json
import os
import sys
import time

import httpx
import psycopg

from app.config import ROOT, settings
from app.metrics import spread

REQUESTS, WARMUP = 30, 3
# Фиксированная смесь: правило, состояние, тариф вместе с правилом, обращение, отсутствие сведений.
MIX = [
    ("alice", "Сколько дней хранится корзина на Team?"),
    ("alice", "Есть ли сейчас проблема с загрузкой у нас?"),
    ("boris", "Разрешён ли файл 12000 МиБ по нашему текущему тарифу?"),
    ("olga", "Покажи статус T101."),
    ("anton", "Какой официальный десктопный клиент поставить на Linux?"),
    ("boris", "Назови точную дату появления мобильного клиента NimbusDesk."),
]


async def send(http: httpx.AsyncClient, number: int, dialog: str) -> dict:
    user, text = MIX[number % len(MIX)]
    row = {"number": number, "user": user, "message": text, "ttft_ms": None, "state": None, "result": None}
    began = time.perf_counter()
    try:
        headers = {"Authorization": f"Bearer {os.environ[f'TOKEN_{user.upper()}']}"}
        body = {"dialog_id": f"{dialog}-{number}", "message": text}
        async with http.stream("POST", f"{settings.agent_url}/chat", headers=headers, json=body) as response:
            row["state"] = f"HTTP {response.status_code}"
            event = None
            async for line in response.aiter_lines():
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: ") and event == "delta" and row["ttft_ms"] is None and json.loads(line[6:])["text"].strip():
                    row["ttft_ms"] = round((time.perf_counter() - began) * 1000, 1)
                elif line.startswith("data: ") and event == "done":
                    row["result"] = json.loads(line[6:])
                    row["state"] = row["result"]["state"]
    except httpx.HTTPError as error:
        row["state"] = type(error).__name__
    row["total_ms"] = round((time.perf_counter() - began) * 1000, 1)
    return row


async def main(concurrency: int) -> None:
    dialog = f"load-{int(time.time())}"
    async with httpx.AsyncClient(timeout=90, limits=httpx.Limits(max_connections=concurrency)) as http:
        for number in range(WARMUP):
            await send(http, number, f"{dialog}-warmup")
        numbers = iter(range(REQUESTS))
        rows = []

        async def worker():
            for number in numbers:
                rows.append(await send(http, number, dialog))

        began = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(concurrency)))
        seconds = time.perf_counter() - began
    with psycopg.connect(settings.database_url) as conn:  # диалоги нагрузки на стенде не остаются
        conn.execute("DELETE FROM agent.requests WHERE dialog_id LIKE %s", [f"{dialog}-%"])

    done = [row for row in rows if row["state"] == "completed"]
    costs = [row["result"]["usage"]["cost_usd"] for row in done]
    states = [row["state"] for row in rows]
    summary = {
        "config_version": done[0]["result"]["config_version"] if done else None,
        "versions": done[0]["result"]["versions"] if done else None,
        "concurrency": concurrency,
        "requests": len(rows),
        "warmup": WARMUP,
        "states": {state: states.count(state) for state in sorted(set(states))},
        "ttft_ms": spread([row["ttft_ms"] for row in done]),
        "total_ms": spread([row["total_ms"] for row in done]),
        "llm_retries": sum(row["result"]["usage"]["llm_retries"] for row in rows if row["result"]),
        "seconds": round(seconds, 2),
        "completed_per_second": round(len(done) / seconds, 2),
        "cost_usd": None if None in costs else round(sum(costs), 6),
    }
    path = ROOT / "reports" / "load" / f"{settings.agent_config}-c{concurrency}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"summary": summary, "requests": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1])))
