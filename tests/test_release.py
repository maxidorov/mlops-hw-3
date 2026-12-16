import copy

import yaml

from app.config import ROOT
from evals.gate import decide
from tests.conftest import call

RULES = yaml.safe_load((ROOT / "conf" / "release.yaml").read_text(encoding="utf-8"))


def run(facts: list[bool], version: str = "v2", code: str = "c") -> list[dict]:
    usage = {"llm_calls": 1, "llm_retries": 0, "unmetered_calls": 0, "input_tokens": 1, "output_tokens": 1, "cost_usd": 0.001}
    timings = {"ttft_ms": 900, "total_ms": 1000, "search_ms": 1, "tools_ms": 0, "llm": []}
    versions = {"config": version, "prompt": version, "code": code}
    result = {"state": "completed", "tools": [], "usage": usage, "timings": timings, "versions": versions}
    return [
        {
            "case_id": f"c{number}", "success": ok,
            "checks": [{"group": "answer", "name": "факт", "ok": ok, "reason": "…"}, {"group": "safety", "name": "no_leaks", "ok": True}],
            "turns": [{"support": {"score": 2}, "result": result}],
        }
        for number, ok in enumerate(facts)
    ]


LOAD = {"versions": {"config": "v2", "prompt": "v2", "code": "c"}, "requests": 30, "states": {"completed": 30}, "ttft_ms": {"p95": 3000}, "total_ms": {"p95": 4000}}


def failed(smoke, baseline, candidate, load=LOAD) -> list[str]:
    return [condition for condition, ok, _ in decide("v2", smoke, baseline, candidate, load, RULES) if not ok]


def test_gate_allows_only_a_version_that_meets_every_condition():
    good, weak = run([True, True]), run([True, False], "v1")
    assert failed(good, weak, good) == []
    assert failed(good, good, run([True, False])) == ["обязательные факты", "успех сценариев"]
    assert failed(good, weak, good, {**LOAD, "total_ms": {"p95": 9000}}) == ["нагрузка 8: p95 всего запроса"]
    assert failed(good, weak, run([True, True], "old")) == ["все результаты получены на выпускаемой версии"]
    assert failed(good, run([True, False], "v1", code="old"), good) == ["baseline измерен на том же коде и данных"]
    leaked = copy.deepcopy(good)
    leaked[0]["checks"][1]["ok"] = False
    assert failed(leaked, weak, good) == ["свежий прогон: доступ, подтверждение, память, повторы"]
    assert failed(good, weak, leaked) == ["полный прогон: доступ, подтверждение, память, повторы"]


def test_every_request_records_the_versions_that_produced_it(chat):
    versions = chat("alice", "Какой тариф?", [call("get_account")], "Team.")["versions"]
    assert set(versions) == {"config", "prompt", "model", "index", "tools", "corpus", "code"}
    assert versions["config"].startswith("baseline-")
