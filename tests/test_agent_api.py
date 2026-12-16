import httpx

from app.config import settings


def fake_http(llm_status: int = 200, domain_status: int = 200) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(settings.llm_base_url):
            return httpx.Response(llm_status, json={})
        if str(request.url).startswith(settings.domain_url):
            return httpx.Response(domain_status, json={})
        return httpx.Response(200)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_health_checks_required_dependencies(agent):
    agent.app.state.http = fake_http()
    body = agent.get("/health").json()
    assert body["status"] == "ok"
    assert set(body["required"]) == {"postgres", "vector_store", "domain_service"}
    assert body["config_version"].startswith("baseline-")

    agent.app.state.http = fake_http(domain_status=500)
    response = agent.get("/health")
    assert response.status_code == 503
    assert response.json()["required"]["domain_service"]["ok"] is False


def test_llm_is_reported_separately_and_does_not_fail_health(agent, monkeypatch):
    monkeypatch.setattr(settings, "traces_url", "http://phoenix:6006")
    agent.app.state.http = fake_http()
    body = agent.get("/health", params={"full": True}).json()
    assert body["status"] == "ok"
    assert body["llm"]["detail"] == "LLM_API_KEY is not set"

    monkeypatch.setattr(settings, "llm_api_key", "secret-key")
    assert agent.get("/health", params={"full": True}).json()["llm"]["ok"] is True

    agent.app.state.http = fake_http(llm_status=401)
    response = agent.get("/health", params={"full": True})
    assert response.status_code == 200
    assert response.json()["llm"]["detail"] == "HTTP 401"
    assert "secret-key" not in response.text
