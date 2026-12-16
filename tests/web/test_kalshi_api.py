"""Tests for web/api/kalshi_api.py"""

import pytest
from starlette.testclient import TestClient

from web.main_15m_lean import app


@pytest.fixture
def client():
    # The production app mounts TrustedHostMiddleware (DNS-rebinding
    # defense); the default 'testserver' host is rejected with 400 before
    # routing, so tests must present an allowed loopback host.
    return TestClient(app, base_url="http://127.0.0.1")


def test_kalshi_endpoints_require_auth(client, monkeypatch):
    """Test that Kalshi endpoints require authentication."""
    monkeypatch.setenv("MERID_ENV", "production")
    monkeypatch.delenv("MERID_SKIP_AUTH_FOR_TESTS", raising=False)
    monkeypatch.delenv("MERID_SINGLE_USER_OPERATOR", raising=False)
    monkeypatch.delenv("MERID_DEV_AUTH_BYPASS", raising=False)
    resp = client.get("/api/v1/kalshi/markets")
    assert resp.status_code == 401


def test_kalshi_endpoints_with_auth(client):
    """Test that Kalshi endpoints work with authentication."""
    from web.api.auth import get_current_session

    fake_session = {"user_id": "test", "role": "user"}
    client.app.dependency_overrides[get_current_session] = lambda: fake_session

    try:
        resp = client.get("/api/v1/kalshi/markets")
        assert resp.status_code == 200
    finally:
        del client.app.dependency_overrides[get_current_session]


def test_kalshi_endpoints_invalid_auth(client):
    """Test that invalid auth returns 401."""
    from web.api.auth import get_current_session
    from fastapi import HTTPException

    def invalid_session():
        raise HTTPException(status_code=401, detail="Invalid session")

    client.app.dependency_overrides[get_current_session] = invalid_session

    try:
        resp = client.get("/api/v1/kalshi/markets")
        assert resp.status_code == 401
    finally:
        del client.app.dependency_overrides[get_current_session]
