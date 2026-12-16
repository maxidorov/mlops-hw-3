import httpx
import pytest
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import tracing
from app.metrics import summarize
from tests.conftest import auth, call, stream

exporter = InMemorySpanExporter()
tracing.provider.add_span_processor(SimpleSpanProcessor(exporter))


@pytest.fixture(autouse=True)
def empty_exporter():
    exporter.clear()


def request_spans(result: dict) -> list:
    """Спаны одного запроса: идентификатор трассы равен request_id."""
    return [span for span in exporter.get_finished_spans() if f"{span.context.trace_id:032x}" == result["request_id"]]


def test_all_stages_share_one_trace(chat):
    result = chat("alice", "Какой тариф?", [call("get_account")], "Team.")
    spans = {span.name: span for span in request_spans(result)}
    assert set(spans) == {"request", "history", "embedding", "memory", "search", "tool.get_account", "save_result", "delivery"}
    root = spans.pop("request")
    assert root.parent is None
    assert {span.parent.span_id for span in spans.values()} == {root.context.span_id}


def test_each_llm_attempt_is_measured(provider):
    result, _ = provider(httpx.Response(503), stream("Ответ."))
    failed, answered = [span for span in request_spans(result) if span.name == "llm"]
    assert (failed.status.description, failed.attributes["llm.cost.status"]) == ("HTTP 503", "unknown")
    assert (answered.attributes["llm.attempt"], answered.attributes["llm.token_count.prompt"]) == (2, 100)
    assert answered.attributes["llm.cost.total"] == 0.001
    assert answered.attributes["llm.prompt_template.version"].startswith("system_v1-")
    assert [attempt["ttft_ms"] is None for attempt in result["timings"]["llm"]] == [True, False]
    assert 0 < result["timings"]["ttft_ms"] <= result["timings"]["total_ms"]


def test_traces_hide_tokens_names_and_memory(provider, agent):
    agent.put("/memories/note", json={"value": 'код "X-593"'}, headers=auth("alice"))
    result, _ = provider(stream('alice, ваша заметка: код "X-593", почта a.b@example.com, +7 (916) 123-45-67; вызов call_81234567890'))
    recorded = str([dict(span.attributes) for span in request_spans(result)])
    for private in ("alice", "X-593", "a.b@example.com", "123-45-67", "test-token"):
        assert private not in recorded
    assert "<memory:note v1>" in recorded and "call_81234567890" in recorded  # номер вызова — не телефон


def test_summary_separates_failures_from_latency(provider):
    good, _ = provider(stream("Ответ."))
    bad, _ = provider(httpx.Response(400))
    summary = summarize([good, bad])
    assert (summary["share_completed"], summary["share_error"]) == (0.5, 0.5)
    assert summary["ttft_ms"] == {"n": 1, "p50": good["timings"]["ttft_ms"], "p95": good["timings"]["ttft_ms"]}
    assert (summary["cost_usd_per_request"], summary["cost_usd_per_completed"]) == (0.0005, 0.001)
