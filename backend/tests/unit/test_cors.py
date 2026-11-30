from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from app.config import get_settings
from app.main import create_app

HEALTH = "/api/v1/health"
SITE = "http://localhost:3000"
OTHER = "https://evil.example"


def _client(monkeypatch: pytest.MonkeyPatch, origins: str | None) -> TestClient:
    if origins is None:
        monkeypatch.delenv("NBA_CORS_ORIGINS", raising=False)
    else:
        monkeypatch.setenv("NBA_CORS_ORIGINS", origins)
    get_settings.cache_clear()
    return TestClient(create_app(create_engine("postgresql+psycopg://127.0.0.1:1/unused")))


@pytest.fixture(autouse=True)
def _fresh_settings() -> Iterator[None]:
    yield
    get_settings.cache_clear()


def _preflight(client: TestClient, origin: str, method: str = "POST"):
    return client.options(
        HEALTH,
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": method,
            "Access-Control-Request-Headers": "content-type",
        },
    )


def test_by_default_no_other_site_may_read_the_api(monkeypatch):
    client = _client(monkeypatch, None)
    assert get_settings().cors_origins == []
    response = client.get(HEALTH, headers={"Origin": OTHER})
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers
    preflight = _preflight(client, OTHER)
    assert "access-control-allow-origin" not in preflight.headers
    assert "access-control-allow-methods" not in preflight.headers


def test_a_configured_origin_is_the_only_one_allowed(monkeypatch):
    client = _client(monkeypatch, f'["{SITE}"]')
    allowed = client.get(HEALTH, headers={"Origin": SITE})
    assert allowed.headers["access-control-allow-origin"] == SITE
    assert "X-Request-ID" in allowed.headers["access-control-expose-headers"]
    assert "access-control-allow-credentials" not in allowed.headers

    refused = client.get(HEALTH, headers={"Origin": OTHER})
    assert "access-control-allow-origin" not in refused.headers
    assert _preflight(client, OTHER).status_code == 400


def test_a_configured_origin_may_only_get_and_post(monkeypatch):
    client = _client(monkeypatch, f'["{SITE}"]')
    post = _preflight(client, SITE, "POST")
    assert post.status_code == 200
    assert post.headers["access-control-allow-origin"] == SITE
    assert set(post.headers["access-control-allow-methods"].replace(" ", "").split(",")) == {
        "GET",
        "POST",
    }
    assert _preflight(client, SITE, "DELETE").status_code == 400
