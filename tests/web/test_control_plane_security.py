"""Control-plane authentication regressions for the lean 15m server.

The operator API is bound to loopback, but loopback is not an authentication
boundary against browser-borne CSRF/DNS-rebinding traffic.  State-changing or
process-invasive endpoints must therefore require the same explicit session
header as the trading API rather than relying on network location.
"""

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _disable_auth_bypasses(monkeypatch):
    """The repo test harness globally enables the auth test bypass; these
    tests specifically measure the real fail-closed authentication path."""
    for key in (
        "MERID_SKIP_AUTH_FOR_TESTS",
        "MERID_SINGLE_USER_OPERATOR",
        "MERID_DEV_AUTH_BYPASS",
    ):
        monkeypatch.delenv(key, raising=False)


def _client(router, prefix: str = "") -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix=prefix)
    return TestClient(app)


def test_loop_global_unkill_requires_session():
    from web.api.loop_api import loop_api_router

    client = _client(loop_api_router, prefix="/api/v1")
    response = client.post("/api/v1/loop/guard/unkill")
    assert response.status_code == 401


def test_loop_domain_unkill_requires_session():
    from web.api.loop_api import loop_api_router

    client = _client(loop_api_router, prefix="/api/v1")
    response = client.post(
        "/api/v1/loop/guard/domain-unkill",
        json={"domain": "kalshi_crypto_15m"},
    )
    assert response.status_code == 401


def test_performance_reset_and_profiler_require_session():
    from web.api.performance_api import performance_router

    client = _client(performance_router)
    assert client.post("/api/v1/performance/reset").status_code == 401
    assert client.post("/api/v1/performance/profiler/disable").status_code == 401


def test_diagnostics_require_session_even_for_reads():
    from merid.diagnostics.router import router as diagnostics_router

    client = _client(diagnostics_router)
    assert client.get("/diagnostics/").status_code == 401
    assert client.get("/diagnostics/memory").status_code == 401


def test_open_registration_only_loopback_unless_explicitly_enabled(monkeypatch):
    from web.api.auth import _registration_open_to_network

    monkeypatch.delenv("MERID_AUTH_OPEN_REGISTRATION", raising=False)
    for host in ("127.0.0.1", "localhost", "::1"):
        monkeypatch.setenv("MERID_SERVER_HOST", host)
        assert _registration_open_to_network() is True
    for host in ("0.0.0.0", "192.168.1.20", "trading.example.internal"):
        monkeypatch.setenv("MERID_SERVER_HOST", host)
        assert _registration_open_to_network() is False
    # Unset bind evidence fails closed: a non-canonical launch cannot prove
    # a loopback bind, so open registration must not default on.
    monkeypatch.delenv("MERID_SERVER_HOST", raising=False)
    assert _registration_open_to_network() is False
    monkeypatch.setenv("MERID_AUTH_OPEN_REGISTRATION", "1")
    assert _registration_open_to_network() is True


def test_trusted_host_admits_testserver_only_under_pytest():
    """The lean app admits the TestClient's synthetic 'testserver' host so the
    test corpus need not patch every client, but only because pytest is in
    sys.modules here.  Unknown hosts must still fail closed — the
    DNS-rebinding defense is not weakened for real traffic."""
    from web.main_15m_lean import _configured_allowed_hosts

    assert "testserver" in _configured_allowed_hosts()

    import sys
    assert "pytest" in sys.modules  # the admission is conditional on this

    from web.main_15m_lean import app
    client = TestClient(app)
    ok = client.get("/api/v1/health")
    assert ok.status_code == 200
    bogus = client.get("/api/v1/health", headers={"host": "attacker-controlled.example.com"})
    assert bogus.status_code == 400
