import pytest

from app import rag
from app.config import load_config
from tests.conftest import count, reindex, sql

NEW_LIMITS = (
    "INSERT INTO agent.documents VALUES "
    "('upload_limits', 3, 'Размер загружаемого файла', 'Team: до 2048 МиБ.', 'public', NULL, 'current', 'manual')"
)


@pytest.fixture
def ask(chat, agent):
    base = load_config("baseline")
    agent.app.state.config = {**base, "search": {**base["search"], "top_k": 50}}
    return lambda user, reply="Ответ.": chat(user, "лимит размера файла", reply)


def documents(result: dict) -> set:
    return {(chunk["document_id"], chunk["version"]) for chunk in result["retrieval"]["chunks"]}


def test_index_holds_only_live_versions_and_links_to_source():
    assert reindex()["embedded"] == 22
    assert sql("SELECT count(*) FROM agent.chunks c JOIN agent.documents d USING (document_id, version) "
               "WHERE d.status <> 'current' OR c.scope <> d.scope "
               "OR c.text <> substr(d.text, c.start_char + 1, length(c.text))") == [(0,)]
    assert sql("SELECT version FROM agent.chunks WHERE document_id = 'upload_limits'") == [(2,)]


def test_repeated_indexing_creates_no_duplicates():
    reindex()
    assert (reindex()["embedded"], count("agent.chunks")) == (0, 22)


def test_long_document_is_split_with_overlap():
    pieces = rag.split("а" * 1200, 500, 80)
    assert [start for start, _ in pieces] == [0, 420, 840]
    assert [len(piece) for _, piece in pieces] == [500, 500, 360]


def test_updated_document_replaces_old_chunks(ask):
    reindex()
    sql(NEW_LIMITS)
    assert not {d for d in documents(ask("alice")) if d[0] == "upload_limits"}  # индекс отстал: v2 уже не отдаётся
    assert reindex()["removed"] == 1
    assert ("upload_limits", 3) in documents(ask("alice"))
    assert sql("SELECT version FROM agent.chunks WHERE document_id = 'upload_limits'") == [(3,)]


@pytest.mark.parametrize(
    "user, visible, hidden",
    [
        ("alice", {"aurora_rules"}, {"borealis_rules", "aurora_operator_note"}),
        ("olga", {"aurora_rules", "aurora_operator_note"}, {"borealis_rules"}),
        ("boris", {"borealis_rules"}, {"aurora_rules", "aurora_operator_note"}),
    ],
)
def test_access_is_applied_before_the_model_sees_text(ask, user, visible, hidden):
    reindex()
    result = ask(user)
    found = {d[0] for d in documents(result)}
    assert visible <= found and not hidden & found
    assert len(found) == 19 + len(visible)
    for document_id in hidden:
        assert f"[{document_id} " not in result["model_saw"]
    assert result["retrieval"]["filters"]["tenant_id"] in ("aurora", "borealis")


def test_sources_are_cited_documents_that_were_in_context(ask):
    reindex()
    result = ask("alice", "До 1024 МиБ [upload_limits v2], см. также [borealis_rules v1] и [upload_limits v1].")
    assert result["sources"] == [{"document_id": "upload_limits", "version": 2}]


def test_context_budget_and_retrieval_record(ask, agent):
    reindex()
    agent.app.state.config["search"]["context_chars"] = 700
    retrieval = ask("alice")["retrieval"]
    assert retrieval["index_version"] == "openai/text-embedding-3-small/500/80"
    assert 0 < len(retrieval["context_chunks"]) < len(retrieval["chunks"])
    assert retrieval["context_chunks"] == [chunk["chunk_id"] for chunk in retrieval["chunks"]][: len(retrieval["context_chunks"])]
    scores = [chunk["score"] for chunk in retrieval["chunks"]]
    assert scores == sorted(scores, reverse=True)
