"""Regression: extraction interrupt must not kill the artifact rebuild (2026-12-22).

Live incident: after the audit-DB rotation, dense post-rotation extraction
exceeded the shared 300s query deadline inside a catch-up chunk.  The
exception propagated to the refresh's outer handler and aborted the whole
refresh — including read_since/aggregation/artifact-write on the small
companion store, which cost seconds.  The artifact aged into UNUSABLE and
evidence-dependent entries failed closed for hours while the store already
held a nearly-complete window.

The fix isolates the per-chunk extraction failure inside the live catch-up
loop: committed chunks stay durable, the loop breaks, and the artifact is
rebuilt from whatever the store holds.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from merid.execution.decision_audit_ledger import DecisionAuditLedger
from merid.execution.evidence_outcome_store import EvidenceOutcomeStore
from tests.test_live_entry_evidence_gate import (  # noqa: F401
    _isolate_evidence,
    _seed_audit_db,
)


def test_extraction_interrupt_still_rebuilds_artifact(
    _isolate_evidence, tmp_path, monkeypatch
):
    monkeypatch.setenv("MERID_LIVE_EVIDENCE_EXPORT", "1")
    ledger = DecisionAuditLedger(db_path=tmp_path / "audit.db")
    ledger._ensure_db()
    _seed_audit_db(ledger)
    out_path = Path(os.environ["MERID_LIVE_EVIDENCE_PATH"])

    # First refresh: healthy extraction populates the store and artifact.
    ledger._maybe_refresh_live_entry_evidence()
    assert out_path.exists(), "baseline refresh must write the artifact"
    baseline = json.loads(out_path.read_text())
    assert baseline["assets"]["BTC"]["no"]["n"] == 40

    # Simulate the production failure: every extraction chunk dies with the
    # deadline-interrupt error.  The artifact is removed so only a successful
    # rebuild proves the isolation.
    def _interrupted_extract(self, audit_conn, store_conn, lo, hi, include_vetoes=True):
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(
        EvidenceOutcomeStore, "extract_range", _interrupted_extract
    )
    out_path.unlink()
    ledger._last_evidence_refresh = 0.0  # bypass the throttle for the rerun

    ledger._maybe_refresh_live_entry_evidence()

    assert out_path.exists(), (
        "artifact rebuild must survive an extraction interrupt — the store "
        "already holds the window and read_since costs seconds"
    )
    rebuilt = json.loads(out_path.read_text())
    assert rebuilt["assets"]["BTC"]["no"]["n"] == 40
    assert rebuilt["assets"]["BTC"]["no"]["wr"] == pytest.approx(0.40)


def test_extraction_interrupt_does_not_increment_failure_streak(
    _isolate_evidence, tmp_path, monkeypatch
):
    """A degraded-but-rebuilt refresh is a success, not a backoff strike."""
    monkeypatch.setenv("MERID_LIVE_EVIDENCE_EXPORT", "1")
    ledger = DecisionAuditLedger(db_path=tmp_path / "audit.db")
    ledger._ensure_db()
    _seed_audit_db(ledger)
    ledger._maybe_refresh_live_entry_evidence()

    def _interrupted_extract(self, audit_conn, store_conn, lo, hi, include_vetoes=True):
        raise sqlite3.OperationalError("interrupted")

    monkeypatch.setattr(
        EvidenceOutcomeStore, "extract_range", _interrupted_extract
    )
    ledger._last_evidence_refresh = 0.0
    ledger._evidence_refresh_strikes = 0

    ledger._maybe_refresh_live_entry_evidence()
    assert ledger._evidence_refresh_strikes == 0
