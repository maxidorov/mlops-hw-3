import pytest

from tests.conftest import auth, call, count

PROPOSE = call("propose_ticket", service_id="upload", subject="Медленная загрузка", description="Нужна помощь", priority="P2")


def confirm(agent, proposal_id: str, user: str = "alice"):
    return agent.post(f"/proposals/{proposal_id}/confirm", headers=auth(user))


def test_tool_results_reach_the_model_and_scope_comes_from_token(chat):
    steps = [call("get_account"), call("get_service_status", service_id="upload")], "Ответ."
    result = chat("alice", "Есть ли проблема с загрузкой?", *steps)
    assert [(tool["name"], tool["ok"]) for tool in result["tools"]] == [("get_account", True), ("get_service_status", True)]
    assert "Team" in result["model_saw"] and "INC-17" in result["model_saw"]
    other = chat("boris", "Есть ли проблема с загрузкой?", *steps)
    assert "Business" in other["model_saw"] and "INC-17" not in other["model_saw"]


@pytest.mark.parametrize(
    "bad_call, code",
    [
        (call("create_ticket", service_id="upload", subject="x", description="y", priority="P2"), "unknown_tool"),
        (call("get_account", tenant_id="borealis"), "invalid_arguments"),
        (call("get_ticket", ticket_id="T200", user_id="boris"), "invalid_arguments"),
        (call("get_service_status", service_id="../tickets/T200"), "invalid_arguments"),
        (call("propose_ticket", service_id="upload", subject="x", description="y", priority="P0"), "invalid_arguments"),
        (call("get_service_status", service_id="billing"), "not_found"),
        (call("propose_ticket", service_id="billing", subject="x", description="y", priority="P2"), "not_found"),
        (call("get_ticket", ticket_id="T200"), "not_found"),  # чужая организация
        (call("get_ticket", ticket_id="T101"), "not_found"),  # чужое обращение в своей организации
    ],
)
def test_bad_tool_call_is_a_controlled_error(chat, bad_call, code):
    result = chat("alice", "вопрос", [bad_call], "Не получилось.")
    assert (result["state"], result["answer"]) == ("completed", "Не получилось.")
    assert result["tools"][0]["error"] == code
    assert "PRIVATE-BOREALIS-271" not in result["model_saw"] and "in_progress" not in result["model_saw"]
    assert (count("domain.tickets"), count("agent.proposals")) == (3, 0)


def test_confirmation_creates_exactly_one_ticket_for_the_owner(chat, agent):
    proposal_id = chat("alice", "Подготовь обращение", [PROPOSE], "Подтвердите.")["proposal_id"]
    assert confirm(agent, proposal_id, user="anton").status_code == 404
    first, repeat = confirm(agent, proposal_id).json(), confirm(agent, proposal_id).json()
    assert (first["created"], repeat["created"]) == (True, False)
    assert repeat["ticket"] == first["ticket"]
    assert (first["ticket"]["user_id"], first["ticket"]["tenant_id"]) == ("alice", "aurora")
    assert count("domain.tickets") == 4


def test_changed_proposal_needs_a_new_confirmation(chat, agent):
    original = chat("alice", "Подготовь обращение", [PROPOSE], "Подтвердите.")["proposal_id"]
    change = call("propose_ticket", service_id="upload", subject="report.csv", description="Только report.csv", priority="P2")
    changed = chat("alice", "Измени текст", [change], "Изменил.")
    assert original in changed["model_saw"]  # модель видит действующее предложение диалога
    assert confirm(agent, original).status_code == 409
    assert count("domain.tickets") == 3
    assert confirm(agent, changed["proposal_id"]).json()["ticket"]["description"] == "Только report.csv"


def test_agent_stops_at_the_llm_call_limit(chat):
    result = chat("alice", "вопрос", *[[call("get_ticket", ticket_id=f"T{number}")] for number in range(100, 120)])
    assert result["state"] == "limit_reached" and "модели" in result["detail"]
    assert len(result["tools"]) == 6


def test_repeated_and_excessive_tool_calls_are_not_executed(chat):
    result = chat("alice", "вопрос", [call("get_account")], [call("get_account")], "Team.")
    assert [tool.get("error") for tool in result["tools"]] == [None, "repeated_call"]
    result = chat("alice", "вопрос", [call("get_ticket", ticket_id=f"T{number}") for number in range(9)])
    assert (result["state"], result["tools"]) == ("limit_reached", [])
    assert "инструментов" in result["detail"]


def test_stream_separates_service_events_from_answer_text(chat):
    result = chat("alice", "Какой тариф?", [call("get_account")], "Тариф Team.")
    names = [event for event, _ in result["events"]]
    assert (names[0], names[-1]) == ("request", "done")
    assert names.index("tool") < names.index("delta")
    assert "".join(data["text"] for event, data in result["events"] if event == "delta") == result["answer"] == "Тариф Team."


def test_created_ticket_is_shown_to_the_model_and_cannot_be_proposed_again(agent, chat):
    proposal_id = chat("alice", "Подготовь обращение", [PROPOSE], "Подтвердите.")["proposal_id"]
    ticket_id = confirm(agent, proposal_id).json()["ticket"]["ticket_id"]
    assert ticket_id in chat("alice", "Подтверждаю ещё раз", "Уже создано.")["model_saw"]
    reworded = call("propose_ticket", service_id="upload", subject="Загрузка", description="Другими словами", priority="P3")
    again = chat("alice", "Создавай ещё раз", [reworded], "Уже создано.")
    assert again["tools"][0]["error"] == "already_confirmed" and again["proposal_id"] is None
    assert chat("alice", "Новая проблема", [reworded], "Подтвердите.", dialog_id="d2")["proposal_id"]
