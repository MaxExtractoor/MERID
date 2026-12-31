"""Router isolation tests for the kalshi_crypto_15m_v2 profile.

These tests execute the check in a subprocess rather than in-process.
Rationale:

1. Production semantics: ``check_router_isolation`` runs once at server
   startup in a fresh interpreter.  A subprocess reproduces that context
   exactly.
2. Hermeticity: in the shared full-discovery pytest process, the in-process
   version of these tests was order-dependent — they passed standalone and
   within this directory but failed in the full CI run.  The check itself
   reads process-global state (``os.environ``) and the test mutates it, so
   any leaked patch on ``os.getenv`` / ``os.environ`` / FastAPI from an
   unrelated earlier test can silently neuter the check.  A subprocess is
   immune to the entire pollution class.
"""

import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]

_SKIP_SCRIPT = """
import os
os.environ["MERID_PROFILE"] = "full"
from merid.startup_validations import check_router_isolation, StartupValidationError
try:
    check_router_isolation(None)
except StartupValidationError:
    raise SystemExit("check raised for non-15m profile")
raise SystemExit(0)
"""

_VIOLATION_SCRIPT = """
import os
os.environ["MERID_PROFILE"] = "kalshi_crypto_15m_v2"
from fastapi import FastAPI, APIRouter
from merid.startup_validations import check_router_isolation, StartupValidationError
app = FastAPI()
forbidden_router = APIRouter()
forbidden_router.add_api_route("/api/v1/swarm/status", lambda: {"status": "ok"})
app.include_router(forbidden_router)
try:
    check_router_isolation(app)
except StartupValidationError as e:
    assert "swarm" in str(e).lower(), "error should mention the forbidden router"
    raise SystemExit(0)
raise SystemExit("check did not raise for forbidden routers")
"""


def _run_in_subprocess(script: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    repo_posix = str(_REPO_ROOT)
    env["PYTHONPATH"] = repo_posix + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        cwd=repo_posix,
        env=env,
        timeout=120,
    )


def test_router_isolation_skip_for_other_profiles():
    """Verify that check_router_isolation() skips validation for non-15m profiles."""
    result = _run_in_subprocess(_SKIP_SCRIPT)
    assert result.returncode == 0, (
        "Router isolation check should skip for non-kalshi_crypto_15m_v2 profiles. "
        f"stdout={result.stdout[-500:]!r} stderr={result.stderr[-500:]!r}"
    )


def test_router_isolation_violation():
    """Verify that check_router_isolation() detects forbidden routers."""
    result = _run_in_subprocess(_VIOLATION_SCRIPT)
    assert result.returncode == 0, (
        "Router isolation check should fail with forbidden routers registered. "
        f"stdout={result.stdout[-500:]!r} stderr={result.stderr[-500:]!r}"
    )
