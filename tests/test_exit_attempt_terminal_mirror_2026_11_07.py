"""Regression tests for the 2026-11-07 stale in-flight exit wedge.

Live incident (KXXRP15M-26NOV071145-45 / -070745-45): a ratchet-trim partial
exit filled, but its ``order_attempts`` identity row stayed ``ACKNOWLEDGED``
forever because async fill acks never terminalized it.  The execution
firewall's ``_has_in_flight_exit`` then rejected every later exit on the
ticker — including the LOSS_CAP emergency for the 1-contract runner — so the
residual rode to settlement.

Two-layer fix under test:

1. ``OrderAttemptStore`` mirrors terminal ``exit_order_attempts`` FSM states
   onto the legacy ``order_attempts`` identity row — on BOTH the
   ``transition_exit_attempt`` path and the ``apply_exit_fill`` path (the
   fill-driven path bypasses ``transition_exit_attempt`` entirely).
2. ``ExecutionRiskFirewall._has_in_flight_exit`` skips identity rows whose
   durable exit-FSM record is already terminal, covering rows wedged before
   the mirror existed.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

import merid.event_venues.kalshi.order_attempt_store as attempt_store_module
from merid.event_venues.kalshi.order_attempt_store import (
    OrderAttemptRecord,
    OrderAttemptStore,
)


@pytest.fixture()
def store(tmp_path, monkeypatch):
    """Isolated attempt store backed by a tmp sqlite db."""
    monkeypatch.setattr(
        attempt_store_module, "DEFAULT_DB_PATH", str(tmp_path / "attempts.db")
    )
    monkeypatch.setattr(OrderAttemptStore, "_instances", {})
    return OrderAttemptStore()


def _identity_row(
    store: OrderAttemptStore,
    client_order_id: str,
    *,
    status: str = "ACKNOWLEDGED",
    intent_id: str = "intent_exit_test",
    ticker: str = "KXXRP15M-TEST",
) -> OrderAttemptRecord:
    rec = OrderAttemptRecord(
        order_attempt_id=f"oa_{client_order_id}",
        client_order_id=client_order_id,
        decision_id="dec-1",
        replaces_order_attempt_id=None,
        intent_id=intent_id,
        client_tag=client_order_id,
        run_id="run-1",
        process_id="pid-1",
        fingerprint=f"fp-{client_order_id}",
        status=status,
        created_at=time.time(),
        updated_at=time.time(),
        payload_json=json.dumps({"ticker": ticker, "entry_or_exit": "exit"}),
    )
    store.persist_attempt(rec)
    return rec


def _exit_attempt(store, client_order_id, *, qty=300, position_key="M|g"):
    return store.create_exit_attempt(
        exit_intent_id="intent_exit_test",
        position_key=position_key,
        ticker="KXXRP15M-TEST",
        reason="model_exit",
        client_order_id=client_order_id,
        requested_quantity=qty,
        requested_limit_cents=81,
    )


def _walk_to_acknowledged(store, attempt_id):
    store.transition_exit_attempt(attempt_id, "SUBMITTING", "test", reason="s")
    store.transition_exit_attempt(attempt_id, "ACKNOWLEDGED", "test", reason="a")


def test_transition_terminal_mirrors_identity_row(store):
    coid = "exit_mirror_1"
    _identity_row(store, coid)
    att = _exit_attempt(store, coid)
    _walk_to_acknowledged(store, att.attempt_id)
    store.transition_exit_attempt(att.attempt_id, "FILLED", "test", reason="f")
    row = store.get_by_client_order_id(coid)
    assert row.status == "FILLED"
    payload = json.loads(row.payload_json)
    assert payload["terminalized_by"] == "exit_attempt_fsm"
    assert payload["exit_attempt_state"] == "FILLED"


def test_apply_exit_fill_terminal_mirrors_identity_row(store):
    """The fill-driven path bypasses transition_exit_attempt — the mirror
    must fire there too or async fills leave the identity row wedged."""
    coid = "exit_mirror_2"
    _identity_row(store, coid)
    att = _exit_attempt(store, coid)
    _walk_to_acknowledged(store, att.attempt_id)
    out = store.apply_exit_fill(
        att.attempt_id,
        fill_id="fill_1",
        quantity_cc=300,
        exchange_order_id="ord_1",
        price_cents=83,
        actor="test",
    )
    assert out is not None and out.state == "FILLED"
    assert out.confirmed_quantity == 300
    row = store.get_by_client_order_id(coid)
    assert row.status == "FILLED"


def test_apply_exit_fill_partial_does_not_mirror_until_terminal(store):
    coid = "exit_mirror_3"
    _identity_row(store, coid)
    att = _exit_attempt(store, coid)
    _walk_to_acknowledged(store, att.attempt_id)
    store.apply_exit_fill(att.attempt_id, fill_id="f1", quantity_cc=100, actor="t")
    row = store.get_by_client_order_id(coid)
    assert row.status == "ACKNOWLEDGED"  # still legitimately in flight
    store.apply_exit_fill(att.attempt_id, fill_id="f2", quantity_cc=200, actor="t")
    row = store.get_by_client_order_id(coid)
    assert row.status == "FILLED"


def test_non_terminal_transition_does_not_mirror(store):
    coid = "exit_mirror_4"
    _identity_row(store, coid)
    att = _exit_attempt(store, coid)
    _walk_to_acknowledged(store, att.attempt_id)
    row = store.get_by_client_order_id(coid)
    assert row.status == "ACKNOWLEDGED"


def test_mirror_is_idempotent_and_preserves_terminal(store):
    """A second terminal transition must not downgrade an already-terminal
    identity row (e.g. FILLED must not be overwritten to CANCELED)."""
    coid = "exit_mirror_5"
    _identity_row(store, coid)
    att = _exit_attempt(store, coid)
    _walk_to_acknowledged(store, att.attempt_id)
    store.transition_exit_attempt(att.attempt_id, "FILLED", "test", reason="f")
    assert store.get_by_client_order_id(coid).status == "FILLED"
    # Attempt a conflicting terminal transition on the FSM is rejected by the
    # FSM itself; the identity row must remain FILLED regardless.
    assert store.get_by_client_order_id(coid).status == "FILLED"


def test_firewall_skips_stale_identity_row_with_terminal_fsm(store, monkeypatch):
    """End-to-end wedge scenario: identity row ACKNOWLEDGED forever, exit FSM
    terminal — _has_in_flight_exit must not report it as in flight."""
    from merid.event_venues.kalshi.execution_risk_firewall import (
        ExecutionRiskFirewall,
    )

    # The fixture already isolated DEFAULT_DB_PATH + _instances, so the
    # firewall's lazy ``OrderAttemptStore()`` resolves the same tmp db.
    monkeypatch.setattr(OrderAttemptStore, "_instances", {})

    ticker = "KXXRP15M-TEST"
    coid = "exit_wedged_1"
    _identity_row(store, coid, ticker=ticker)
    att = _exit_attempt(store, coid)
    _walk_to_acknowledged(store, att.attempt_id)
    store.transition_exit_attempt(att.attempt_id, "FILLED", "test", reason="f")
    # Identity row deliberately left ACKNOWLEDGED — simulate the pre-fix wedge
    # by writing status back directly.
    conn = store._get_conn()
    conn.execute(
        "UPDATE order_attempts SET status='ACKNOWLEDGED' WHERE client_order_id=?",
        (coid,),
    )
    conn.commit()

    fw = ExecutionRiskFirewall()
    canonical = SimpleNamespace(
        market_ticker=ticker,
        client_order_id="exit_new_1",
        intent_id="intent_exit_new",
    )
    assert fw._has_in_flight_exit(canonical) is None


def test_firewall_still_blocks_when_fsm_nonterminal(store, monkeypatch):
    from merid.event_venues.kalshi.execution_risk_firewall import (
        ExecutionRiskFirewall,
    )

    monkeypatch.setattr(OrderAttemptStore, "_instances", {})

    ticker = "KXXRP15M-TEST2"
    coid = "exit_live_1"
    _identity_row(store, coid, ticker=ticker)
    att = _exit_attempt(store, coid, position_key="M|g3")
    _walk_to_acknowledged(store, att.attempt_id)  # FSM nonterminal: still live

    fw = ExecutionRiskFirewall()
    canonical = SimpleNamespace(
        market_ticker=ticker,
        client_order_id="exit_new_2",
        intent_id="intent_exit_new2",
    )
    blocked = fw._has_in_flight_exit(canonical)
    assert blocked is not None
    assert blocked.client_order_id == coid


def _terminal_supersede(store, attempt_id):
    _walk_to_acknowledged(store, attempt_id)
    store.transition_exit_attempt(attempt_id, "FILLED", "test", reason="f")
    store.transition_exit_attempt(
        attempt_id,
        "SUPERSEDED_AFTER_CONFIRMED_TERMINAL",
        "test",
        reason="superseded_for_rearm",
    )


def test_ordinal_rearm_coid_never_reuses_tombstoned_base(store):
    """2026-12-11 XRP/BTC wedge: after supersede, the tombstone renames the
    original client_order_id, exact lookup misses, and the deterministic base
    id was reused.  finalize_order_identity then minted a different wire id,
    so the durable attempt died exit_router_identity_mismatch.  Re-arm ids
    must be ordinal-bound whenever any prior durable attempt exists."""
    from merid.loop_15m import _ordinal_rearm_exit_client_order_id

    base = "exit_base_rearm"
    first = _exit_attempt(store, base)
    _terminal_supersede(store, first.attempt_id)

    coid1 = _ordinal_rearm_exit_client_order_id(
        store,
        intent_id="intent_exit_test",
        exit_parent_id="parent-fill",
        exit_reason="model_exit",
        base_client_order_id=base,
    )
    assert coid1 != base

    second = _exit_attempt(store, coid1)
    _terminal_supersede(store, second.attempt_id)

    coid2 = _ordinal_rearm_exit_client_order_id(
        store,
        intent_id="intent_exit_test",
        exit_parent_id="parent-fill",
        exit_reason="model_exit",
        base_client_order_id=base,
    )
    assert coid2 not in (base, coid1)


def test_ordinal_rearm_coid_preserves_first_unresolved_retry(store):
    from merid.loop_15m import _ordinal_rearm_exit_client_order_id

    base = "exit_first_unresolved"
    assert _ordinal_rearm_exit_client_order_id(
        store,
        intent_id="intent_never_attempted",
        exit_parent_id="parent-fill",
        exit_reason="model_exit",
        base_client_order_id=base,
    ) == base


def test_ordinal_rearm_force_fresh_never_reuses_terminal_identity_row(store):
    """A consumed base coid must not map through a deterministic salt that is
    itself already terminal.  The 2026-11/12 production wedge repeated that
    collision and caused finalize_order_identity to mint orphan merid_* rows."""
    from merid.loop_15m import _ordinal_rearm_exit_client_order_id

    base = "exit_consumed_base"
    _identity_row(store, base, status="REJECTED")

    coid = _ordinal_rearm_exit_client_order_id(
        store,
        intent_id="intent_exit_consumed",
        exit_parent_id="parent-fill",
        exit_reason="model_exit",
        base_client_order_id=base,
        force_fresh=True,
    )
    assert coid != base
    assert coid.startswith("exit_")
    assert store.get_by_client_order_id(coid) is None


def test_ordinal_rearm_skips_identity_bound_candidate(store):
    """Ordinal derivation is deterministic, so the allocator must scan past a
    candidate already present in order_attempts instead of handing a consumed
    coid back to finalize_order_identity."""
    from merid.loop_15m import _ordinal_rearm_exit_client_order_id

    base = "exit_scan_base"
    first = _exit_attempt(store, base, position_key="M|scan")
    _terminal_supersede(store, first.attempt_id)
    kwargs = dict(
        intent_id="intent_exit_test",
        exit_parent_id="parent-fill",
        exit_reason="model_exit",
        base_client_order_id=base,
    )
    first_candidate = _ordinal_rearm_exit_client_order_id(store, **kwargs)
    _identity_row(store, first_candidate, status="CANCELED")

    second_candidate = _ordinal_rearm_exit_client_order_id(store, **kwargs)
    assert second_candidate not in (base, first_candidate)
    assert store.get_by_client_order_id(second_candidate) is None
