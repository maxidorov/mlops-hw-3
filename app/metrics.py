import math
import sys

import psycopg
from psycopg.rows import dict_row

from app.config import settings


def percentile(values: list[float], share: float) -> float | None:
    """Ближайший ранг: всегда одно из измеренных значений."""
    return sorted(values)[math.ceil(share * len(values)) - 1] if values else None


def spread(values: list) -> dict:
    values = [value for value in values if value is not None]
    return {"n": len(values), "p50": percentile(values, 0.5), "p95": percentile(values, 0.95)}


def summarize(results: list[dict]) -> dict:
    """Сводка по итоговым событиям done. Задержки — по завершённым запросам, расход — по всем."""
    total = len(results)
    if not total:
        return {"requests": 0}
    completed = [result for result in results if result["state"] == "completed"]
    calls = [call for result in completed for call in result["timings"]["llm"]]
    costs = [result["usage"]["cost_usd"] for result in results]
    cost = None if None in costs else sum(costs)

    def share(condition) -> float:
        return round(sum(1 for result in results if condition(result)) / total, 3)

    return {
        "requests": total,
        "share_completed": share(lambda r: r["state"] == "completed"),
        "share_error": share(lambda r: r["state"] == "error"),
        "share_cancelled": share(lambda r: r["state"] == "cancelled"),
        "share_limit_reached": share(lambda r: r["state"] == "limit_reached"),
        "share_with_llm_retries": share(lambda r: r["usage"]["llm_retries"] > 0),
        "ttft_ms": spread([r["timings"]["ttft_ms"] for r in completed]),
        "total_ms": spread([r["timings"]["total_ms"] for r in completed]),
        "search_ms": spread([r["timings"]["search_ms"] for r in completed]),
        "tools_ms": spread([r["timings"]["tools_ms"] for r in completed if r["tools"]]),
        "llm_call_ttft_ms": spread([call["ttft_ms"] for call in calls]),
        "llm_call_ms": spread([call["duration_ms"] for call in calls if not call["error"]]),
        # Всё, кроме ожидания модели, поиска и инструментов: собственные расходы агента.
        "own_ms": spread([
            round(r["timings"]["total_ms"] - (r["timings"]["search_ms"] or 0) - r["timings"]["tools_ms"]
                  - sum(call["duration_ms"] for call in r["timings"]["llm"]), 1)
            for r in completed if not r["usage"]["llm_retries"]
        ]),
        "llm_calls_per_request": round(sum(r["usage"]["llm_calls"] for r in results) / total, 2),
        "input_tokens_per_request": round(sum(r["usage"]["input_tokens"] for r in results) / total),
        "output_tokens_per_request": round(sum(r["usage"]["output_tokens"] for r in results) / total),
        "unmetered_llm_calls": sum(r["usage"]["unmetered_calls"] for r in results),
        "cost_usd_per_request": None if cost is None else round(cost / total, 6),
        "cost_usd_per_completed": None if cost is None or not completed else round(cost / len(completed), 6),
    }


if __name__ == "__main__":
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else 24
    with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
        rows = conn.execute(
            "SELECT result FROM agent.requests "
            "WHERE result -> 'timings' IS NOT NULL AND created_at > now() - make_interval(secs => %s)",
            [hours * 3600],
        ).fetchall()
    for name, value in summarize([row["result"] for row in rows]).items():
        print(f"{name}: {value}")
