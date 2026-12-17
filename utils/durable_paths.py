"""Durable-state path resolution with pytest isolation.

Production durable state lives under ``data/``.  ``tests/conftest.py``
redirects the ``MERID_*`` path overrides to a per-process scratch dir, but
that only applies when pytest loads the ``tests/`` conftest chain —
``--noconftest``, ``--confcutdir``, out-of-tree runners, and ``pytest.main()``
callers all bypass it.  Observed 2026-11-07: a fills-ledger test run without
the conftest chain ingested synthetic unmatched fills that persisted
``data/trading_circuit_breaker_halt.json`` and advanced
``data/trading_circuit_breaker_http_watermark.json``, gating live entries on
every subsequent server boot.

``pytest`` is always in ``sys.modules`` for any pytest-driven process and is
never imported by the production server, so it is a reliable test-context
signal; ``PYTEST_CURRENT_TEST`` covers embedded runners.  Explicit ``MERID_*``
env overrides always win, so conftest-managed runs are unaffected.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import Optional

_PYTEST_STATE_DIR: Optional[Path] = None


def running_under_pytest() -> bool:
    """True when the current process is pytest-driven (conftest or not)."""
    return "pytest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def pytest_state_dir() -> Path:
    """Per-process scratch dir for durable state under pytest (created once)."""
    global _PYTEST_STATE_DIR
    if _PYTEST_STATE_DIR is None:
        _PYTEST_STATE_DIR = Path(tempfile.mkdtemp(prefix="merid_pytest_state_"))
    return _PYTEST_STATE_DIR


def durable_state_path(env_key: str, filename: str, *, prod_dir: str = "data") -> Path:
    """Resolve a durable-state file path.

    Priority: explicit ``env_key`` override > pytest scratch dir > ``prod_dir``.
    """
    override = os.environ.get(env_key)
    if override:
        return Path(override)
    if running_under_pytest():
        return pytest_state_dir() / filename
    return Path(prod_dir) / filename


# ── Small durable JSON document cache ───────────────────────────────────────
# Several lane budget files are read on every 15m decision evaluation but
# written only when a lane emits.  On the production spindle that turns the
# decision hot path into synchronous disk I/O.  Cache successful parses (and
# parse failures) by (mtime_ns, size); a write always changes at least one key
# component on supported filesystems, so the next read revalidates from disk.
# Payloads are deep-copied both ways so callers cannot mutate the cache.

import copy
import json
import threading
from typing import Any, Dict, Tuple

_JSON_DOC_CACHE: Dict[str, Tuple[Tuple[int, int], Any]] = {}
_JSON_DOC_ERRORS: Dict[str, Tuple[Tuple[int, int], Exception]] = {}
_JSON_DOC_CACHE_LOCK = threading.RLock()


def load_json_doc_cached(path: str | Path) -> Any:
    """Load a small JSON document, cached by file ``(mtime_ns, size)``.

    Raises the same broad classes as direct ``open`` + ``json.load`` usage:
    ``OSError`` for filesystem failures and ``json.JSONDecodeError`` for a
    malformed document.  A malformed document is cached until the file changes
    so fail-closed budget callers keep failing closed without paying disk I/O
    on every evaluation.
    """
    p = Path(path)
    st = p.stat()
    key = (int(st.st_mtime_ns), int(st.st_size))
    pkey = str(p)
    with _JSON_DOC_CACHE_LOCK:
        hit = _JSON_DOC_CACHE.get(pkey)
        if hit is not None and hit[0] == key:
            return copy.deepcopy(hit[1])
        err = _JSON_DOC_ERRORS.get(pkey)
        if err is not None and err[0] == key:
            raise err[1]
    try:
        with open(p, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except json.JSONDecodeError as exc:
        with _JSON_DOC_CACHE_LOCK:
            _JSON_DOC_ERRORS[pkey] = (key, exc)
            _JSON_DOC_CACHE.pop(pkey, None)
        raise
    with _JSON_DOC_CACHE_LOCK:
        _JSON_DOC_CACHE[pkey] = (key, copy.deepcopy(doc))
        _JSON_DOC_ERRORS.pop(pkey, None)
    return doc


def update_json_doc_cache(path: str | Path, doc: Any) -> None:
    """Update the cache after a successful complete write of ``doc``."""
    p = Path(path)
    try:
        st = p.stat()
    except OSError:
        return
    key = (int(st.st_mtime_ns), int(st.st_size))
    with _JSON_DOC_CACHE_LOCK:
        _JSON_DOC_CACHE[str(p)] = (key, copy.deepcopy(doc))
        _JSON_DOC_ERRORS.pop(str(p), None)


def invalidate_json_doc_cache(path: str | Path) -> None:
    with _JSON_DOC_CACHE_LOCK:
        _JSON_DOC_CACHE.pop(str(Path(path)), None)
        _JSON_DOC_ERRORS.pop(str(Path(path)), None)
