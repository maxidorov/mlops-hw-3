import pytest

from tests.conftest import TICKET, auth, count


def create(domain, user="alice", body=TICKET):
    return domain.post("/tickets", json=body, headers={**auth(user), "Idempotency-Key": "k1"})


def test_requests_without_valid_token_are_rejected(domain):
    wrong = {"Authorization": "Bearer wrong"}
    assert domain.get("/account").status_code == 401
    assert domain.get("/tickets/T100", headers=wrong).status_code == 401
    assert domain.post("/tickets", json=TICKET, headers={**wrong, "Idempotency-Key": "k1"}).status_code == 401
    assert count("domain.tickets") == 3


def test_account_and_region_come_from_token(domain):
    account = domain.get("/account", params={"tenant_id": "borealis"}, headers=auth("alice")).json()
    assert (account["tenant_id"], account["plan"]) == ("aurora", "Team")
    eu = domain.get("/services/upload/status", headers=auth("alice")).json()
    us = domain.get("/services/upload/status", headers=auth("boris")).json()
    assert (eu["status"], eu["incident_id"]) == ("degraded", "INC-17")
    assert us["status"] == "operational"


@pytest.mark.parametrize(
    "user, ticket_id, visible",
    [
        ("alice", "T100", True),
        ("alice", "T101", False),
        ("alice", "T200", False),
        ("olga", "T101", True),
        ("olga", "T200", False),
        ("boris", "T200", True),
        ("boris", "T100", False),
    ],
)
def test_ticket_visibility(domain, user, ticket_id, visible):
    response = domain.get(f"/tickets/{ticket_id}", headers=auth(user))
    assert response.status_code == (200 if visible else 404)
    if not visible:
        assert response.json() == {"detail": "ticket not found"}


def test_same_key_with_other_content_is_a_conflict(domain):
    create(domain)
    assert create(domain, body={**TICKET, "subject": "Другое"}).status_code == 409
    assert count("domain.tickets") == 4
