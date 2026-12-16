from app.seed import seed
from tests.conftest import TICKET, auth


def test_repeated_seed_creates_no_duplicates_and_keeps_new_tickets(domain):
    first = seed()
    assert first == {"domain.accounts": 2, "domain.service_statuses": 6, "domain.tickets": 3, "agent.documents": 27}
    domain.post("/tickets", json=TICKET, headers={**auth("alice"), "Idempotency-Key": "k1"})
    assert seed() == {**first, "domain.tickets": 4}
