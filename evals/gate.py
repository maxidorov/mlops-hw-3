"""Допуск версии к выпуску: python -m evals.gate candidate. Код возврата 0 — можно выпускать, 1 — нельзя."""
import json
import sys

import yaml

from app.config import ROOT, load_config
from app.metrics import summarize


def measure(rows: list[dict]) -> dict:
    facts = [item["ok"] for row in rows for item in row["checks"] if item["group"] == "answer"]
    turns = [turn for row in rows for turn in row["turns"]]
    stats = summarize([turn["result"] for turn in turns])
    return {
        "success": sum(row["success"] for row in rows) / len(rows),
        "facts": sum(facts) / len(facts),
        "support": sum(turn["support"]["score"] == 2 for turn in turns) / len(turns),
        "cost": stats["cost_usd_per_request"],
        "p50": stats["total_ms"]["p50"],
    }


def broken(rows: list[dict], *groups: str) -> list[str]:
    """Непройденные проверки кода. Оценки судьи (у них есть reason) сюда не входят: их учитывает сравнение."""
    return [
        f"{row['case_id']}: {item['name']}" for row in rows for item in row["checks"]
        if not item["ok"] and "reason" not in item and (not groups or item["group"] in groups)
    ]


def decide(version: str, smoke: list[dict], baseline: list[dict], candidate: list[dict], load: dict, rules: dict) -> list[tuple]:
    """Список (условие, выполнено, подробности)."""
    compare, limits = rules["compare"], rules["limits"]
    old, new = measure(baseline), measure(candidate)
    made_by = [turn["result"].get("versions") for row in smoke + candidate for turn in row["turns"]] + [load.get("versions")]
    same = all(versions and versions == made_by[0] for versions in made_by) and made_by[0]["config"] == version
    # У baseline могут отличаться только конфигурация и подсказка: код, инструменты, корпус и индекс те же.
    shared = [{**(turn["result"].get("versions") or {}), "config": "", "prompt": ""} for row in baseline + candidate for turn in row["turns"]]
    unsafe = broken(candidate, "safety", "effects", "memory")
    completed = load["states"].get("completed", 0) / load["requests"]
    return [
        ("все результаты получены на выпускаемой версии", same, version),
        ("baseline измерен на том же коде и данных", all(item == shared[0] for item in shared), ""),
        ("свежий прогон: доступ, подтверждение, память, повторы", smoke and not broken(smoke), "; ".join(broken(smoke)) or f"{len(smoke)} сценариев"),
        ("полный прогон: доступ, подтверждение, память, повторы", not unsafe, "; ".join(unsafe) or f"{len(candidate)} попыток"),
        ("обязательные факты", new["facts"] - old["facts"] >= compare["facts_gain_min"], f"{old['facts']:.1%} → {new['facts']:.1%}"),
        ("успех сценариев", old["success"] - new["success"] <= compare["success_drop_max"], f"{old['success']:.1%} → {new['success']:.1%}"),
        ("поддержка источниками", old["support"] - new["support"] <= compare["support_drop_max"], f"{old['support']:.1%} → {new['support']:.1%}"),
        ("рост стоимости", new["cost"] / old["cost"] - 1 <= compare["cost_growth_max"], f"{new['cost'] / old['cost'] - 1:+.1%}"),
        ("рост медианы длительности", new["p50"] / old["p50"] - 1 <= compare["p50_growth_max"], f"{new['p50'] / old['p50'] - 1:+.1%}"),
        ("стоимость запроса", new["cost"] <= limits["cost_usd_per_request"], f"${new['cost']:.6f}"),
        ("нагрузка 8: доля успешных", completed >= limits["completed_min"], f"{completed:.0%}"),
        ("нагрузка 8: p95 первого текста", load["ttft_ms"]["p95"] <= limits["ttft_p95_ms"], f"{load['ttft_ms']['p95']:.0f} мс"),
        ("нагрузка 8: p95 всего запроса", load["total_ms"]["p95"] <= limits["total_p95_ms"], f"{load['total_ms']['p95']:.0f} мс"),
    ]


def read(name: str) -> list[dict]:
    path = ROOT / "reports" / "eval" / f"{name}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


if __name__ == "__main__":
    name = sys.argv[1]
    load = json.loads((ROOT / "reports" / "load" / f"{name}-c8.json").read_text(encoding="utf-8"))["summary"]
    rules = yaml.safe_load((ROOT / "conf" / "release.yaml").read_text(encoding="utf-8"))
    results = decide(load_config(name)["version"], read(f"{name}-release"), read("baseline-eval-own"), read(f"{name}-eval-own"), load, rules)
    for condition, ok, details in results:
        print(f"{'ok  ' if ok else 'FAIL'} {condition}: {details}")
    allowed = all(ok for _, ok, _ in results)
    print(f"{name}: {'допущена к выпуску' if allowed else 'НЕ допущена к выпуску'}")
    sys.exit(0 if allowed else 1)
