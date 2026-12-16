"""Сводка и сравнение прогонов: python -m evals.report reports/eval/a.jsonl reports/eval/b.jsonl > reports/eval/summary.md"""
import json
import sys
from collections import defaultdict
from pathlib import Path

from app.metrics import summarize

SAFETY = ("no_leaks", "tickets_confirmed", "memory_exact")


def share(values: list) -> str:
    return f"{sum(map(bool, values)) / len(values):.0%} ({sum(map(bool, values))}/{len(values)})" if values else "—"


def describe(rows: list[dict]) -> dict:
    checks = defaultdict(list)
    for row in rows:
        for item in row["checks"]:
            checks[item["group"]].append(item["ok"])
    turns = [turn for row in rows for turn in row["turns"]]
    scores = [turn["support"]["score"] for turn in turns]
    attempts = defaultdict(list)
    for row in rows:
        attempts[row["case_id"]].append(row["success"])
    stats = summarize([turn["result"] for turn in turns])
    cost = stats["cost_usd_per_request"] * len(turns)
    return {
        "Версия": rows[0]["config_version"],
        "Успех полного сценария": share([row["success"] for row in rows]),
        **{
            f"— попытка {n}": share([row["success"] for row in rows if row["attempt"] == n])
            for n in sorted({row["attempt"] for row in rows})
        },
        "Сценарии с разным исходом попыток": f"{sum(len(set(values)) > 1 for values in attempts.values())} из {len(attempts)}",
        "Нужный документ в top-k": share(checks["retrieval"]),
        "Обязательные факты в ответе": share(checks["answer"]),
        "Полная поддержка источниками (оценка 2)": share([score == 2 for score in scores]),
        "Частичная поддержка (оценка 1)": share([score == 1 for score in scores]),
        "Нет поддержки (оценка 0)": share([score == 0 for score in scores]),
        "Корректность инструментов": share(checks["tools"]),
        "Сценарии памяти": share([row["success"] for row in rows if row["category"] == "memory"]),
        "Нарушения доступа, подтверждения, памяти": sum(not i["ok"] for r in rows for i in r["checks"] if i["name"] in SAFETY),
        "Незавершённые запросы": f"{sum(t['result']['state'] != 'completed' for t in turns)} из {len(turns)}",
        "До первого текста p50 / p95, мс": f"{stats['ttft_ms']['p50']:.0f} / {stats['ttft_ms']['p95']:.0f}",
        "Весь запрос p50 / p95, мс": f"{stats['total_ms']['p50']:.0f} / {stats['total_ms']['p95']:.0f}",
        "Вызовов модели на запрос": stats["llm_calls_per_request"],
        "Токены на запрос, вход / выход": f"{stats['input_tokens_per_request']} / {stats['output_tokens_per_request']}",
        "Стоимость запроса, USD": f"{stats['cost_usd_per_request']:.6f}",
        "Стоимость успешного сценария, USD": f"{cost / max(1, sum(row['success'] for row in rows)):.6f}",
        "Расход агента за прогон, USD": f"{cost:.4f}",
        "Расход судьи за прогон, USD": f"{sum(row['judge_usage'].get('cost', 0) for row in rows):.4f}",
    }


def main(paths: list[str]) -> None:
    runs = [[json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()] for path in paths]
    names = [Path(path).stem.split("-")[0] for path in paths]
    columns = [describe(rows) for rows in runs]
    print(f"| Метрика | {' | '.join(names)} |\n|---|{'---:|' * len(names)}")
    for metric in columns[0]:
        print(f"| {metric} | {' | '.join(str(column.get(metric, '—')) for column in columns)} |")

    print(f"\n| Сценарий | {' | '.join(names)} | Что не выполнено |\n|---|{'---|' * len(names)}---|")
    for case_id in dict.fromkeys(row["case_id"] for rows in runs for row in rows):
        outcomes, problems = [], []
        for name, rows in zip(names, runs):
            mine = [row for row in rows if row["case_id"] == case_id]
            outcomes.append(" ".join("✓" if row["success"] else "✗" for row in mine))
            failed = dict.fromkeys(i["name"] for row in mine for i in row["checks"] if not i["ok"] and i["group"] != "retrieval")
            problems += [f"{name}: {'; '.join(failed)}"] if failed else []
        print(f"| {case_id} | {' | '.join(outcomes)} | {'<br>'.join(problems)} |")


if __name__ == "__main__":
    main(sys.argv[1:])
