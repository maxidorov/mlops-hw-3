from fastapi.testclient import TestClient

from app import agent_api
from tests.conftest import auth, call, reindex, sql

RUNNING = "INSERT INTO agent.requests (request_id, user_id, dialog_id, message) VALUES ('r1', 'alice', 'd1', 'вопрос')"


def test_history_belongs_to_one_dialog_of_one_user(chat, agent):
    chat("alice", "Первый вопрос", "Первый ответ.")
    assert "Первый ответ." in chat("alice", "А дальше?")["model_saw"]
    assert "Первый ответ." not in chat("alice", "А дальше?", dialog_id="d2")["model_saw"]
    assert "Первый ответ." not in chat("boris", "А дальше?")["model_saw"]
    own, other = (agent.get("/dialogs/d1", headers=auth(user)).json() for user in ("alice", "boris"))
    assert [(item["message"], item["state"]) for item in own] == [("Первый вопрос", "completed"), ("А дальше?", "completed")]
    assert len(other) == 1


def test_follow_up_question_is_searched_together_with_the_previous_one(chat):
    reindex()
    chat("alice", "Максимальный размер одного файла на Team")
    found = chat("alice", "А на другом?")["retrieval"]["chunks"]
    assert "upload_limits" in [chunk["document_id"] for chunk in found]


def test_unfinished_answer_does_not_become_history(chat):
    sql("INSERT INTO agent.requests (request_id, user_id, dialog_id, state, message, answer) "
        "VALUES ('r1', 'alice', 'd1', 'cancelled', 'Вопрос', 'ОБОРВАННЫЙ ОТВЕТ')")
    stopped = chat("alice", "Ещё вопрос", *[[call("get_ticket", ticket_id=f"T{number}")] for number in range(100, 110)])
    assert stopped["state"] == "limit_reached"
    saw = chat("alice", "А дальше?")["model_saw"]
    assert "ОБОРВАННЫЙ ОТВЕТ" not in saw and "Ещё вопрос" not in saw


def test_second_request_in_a_busy_dialog_is_rejected(chat, agent):
    sql(RUNNING)
    body = {"message": "второй вопрос", "dialog_id": "d1"}
    assert agent.post("/chat", json=body, headers=auth("alice")).status_code == 409
    assert chat("alice", "вопрос", dialog_id="d2")["state"] == "completed"
    assert sql("SELECT count(*) FROM agent.requests WHERE dialog_id = 'd1'") == [(1,)]


def test_restart_closes_interrupted_requests():
    sql(RUNNING)
    with TestClient(agent_api.app):
        assert sql("SELECT state, detail FROM agent.requests") == [("error", "service restarted")]
