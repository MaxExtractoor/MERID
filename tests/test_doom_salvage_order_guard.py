"""Order-guard regression tests for doom_salvage (2026-12-19).

The doom trigger was fully plumbed upstream (envelope, EV gate, breakeven
floor) but every salvage order died at the loop_15m order guard — FOUR
independent rejection layers, each a 100% kill:

1. MERID_EXIT_ALLOWED_REASONS membership (exit_reason_not_allowed) — the
   same dead-code trap documented for hard_profit_lock (2026-10-05) and
   loss_cap (2026-10-07).
2. The discretionary profit floor (profit_exit_not_profitable) — a salvage
   is below entry BY DESIGN; it is not a profit exit.
3. The 3c default loss cap (max_loss_exceeded) — and the risk-invalidation
   cost-basis bound was unscaled by contract count, killing multi-contract
   salvages.
4. The price validator's unknown-reason rejection (the reason was in
   neither MERID_PROFIT_EXIT_REASONS nor MERID_HARD_RISK_EXIT_REASONS).

Plus the winning-side hold veto, whose documented failure mode (p_cal
overvaluing the dying side into settlement — XRP-1800) is exactly the
regime doom salvages fire in.

These tests exercise the REAL guard end-to-end via the established harness.
"""
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest


@pytest.fixture(autouse=True)
def _disable_persistence_and_fees(monkeypatch):
    monkeypatch.setattr(
        "merid.event_venues.kalshi.order_intent_contract.persist_order_decision",
        lambda record: None,
    )
    monkeypatch.setattr(
        "merid.event_venues.kalshi.parabolic_fees.kalshi_taker_fee_cents_parabolic",
        lambda *_a, **_k: 2,
    )


@pytest.fixture(autouse=True)
def _reset_ev_gate_state(monkeypatch):
    monkeypatch.setenv("MERID_EV_EXIT_DISABLE_PERSIST", "1")
    monkeypatch.delenv("MERID_ENABLE_EV_EXIT_GATE", raising=False)
    monkeypatch.delenv("MERID_EV_EXIT_GATE_KILL", raising=False)
    import merid.event_venues.kalshi.settlement_aligned_exit as sae

    monkeypatch.setattr(sae, "_default_rti_provider", lambda _asset: None)
    sae._evaluator = None
    sae._registry = None
    sae._resolver = None
    yield
    sae._evaluator = None
    sae._registry = None
    sae._resolver = None


@pytest.fixture(autouse=True)
def _seed_canonical_position_cache():
    from merid.event_venues.kalshi.position_cache import CachedPosition, get_position_cache

    market_id = "KXXRP15M-26DEC182030-30"
    cache = get_position_cache()
    cache._positions[market_id] = CachedPosition(
        market_id=market_id,
        agent_id="test",
        contracts=1,
        side="no",
        thesis_side="no",
        avg_price_cents=35,
    )
    yield
    cache._positions.pop(market_id, None)


def _make_state(*, no_bid=None, no_ask=None, age_ms=1000, seconds_to_expiry=170.0):
    state = Mock()
    state.book_updated_ts = time.monotonic() - (age_ms / 1000.0)
    state.seconds_to_expiry = seconds_to_expiry
    state.book_source = "ws"
    state.no_bid_cents = no_bid
    state.no_ask_cents = no_ask
    state.best_bid_cents = None
    state.best_ask_cents = None
    state.book = None
    state.implied_prob = None
    state.calibrated_fair_value = None
    state.calibrated_prob = None
    return state


def _make_position(**kwargs):
    defaults = dict(
        position_id="pos-doomtest",
        market_id="KXXRP15M-26DEC182030-30",
        size=1,
        avg_entry_price_cents=35,
        outcome_side="no",
        thesis_side="no",
        stop_loss_price_cents=None,
        hard_stop_price_cents=None,
        entry_fill_id="fill-doom",
    )
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def _patched_get_market_state(state=None):
    def _get_market_state(_ticker):
        return (state, None)
    return _get_market_state


def _run_guard(position, exit_reason, exit_price_cents, count=1, state=None):
    from merid.loop_15m import _run_exit_price_guard
    with patch(
        "merid.event_venues.kalshi.stop_candidate._get_market_state",
        _patched_get_market_state(state),
    ):
        return _run_exit_price_guard(position, exit_reason, exit_price_cents, count)


def test_xrp2030_salvage_is_approved():
    """THE regression pin: the exact XRP-2030 shape — NO@35 entry, doom-salvage
    at a 20c executable bid — must be APPROVED.  Before the repair this died
    at exit_reason_not_allowed, and would then have died at the profit floor,
    the loss cap, and the unknown-classification validator."""
    position = _make_position()
    state = _make_state(no_bid=20, no_ask=22, seconds_to_expiry=170.0)

    approved, _price, record, _did = _run_guard(
        position, "doom_salvage", exit_price_cents=20, state=state
    )

    assert record.get("reject_reason") != "exit_reason_not_allowed"
    assert record.get("reject_reason") != "profit_exit_not_profitable"
    assert record.get("reject_reason") != "max_loss_exceeded"
    assert approved is True, f"doom salvage rejected: {record.get('reject_reason')}"


def test_deep_salvage_near_floor_approved():
    """Salvage at the 6c floor with a 35c entry — a 29c/contract realized loss
    — must pass: the measured alternative is settlement at zero."""
    position = _make_position()
    state = _make_state(no_bid=6, no_ask=8, seconds_to_expiry=150.0)

    approved, _price, record, _did = _run_guard(
        position, "doom_salvage", exit_price_cents=6, state=state
    )

    assert approved is True, f"deep salvage rejected: {record.get('reject_reason')}"


def test_multi_contract_salvage_approved():
    """The count-scaling fix: a 4ct NO@90 pinned position salvaged at 30c
    realizes -240c worst — the unscaled per-contract bound (90c) rejected
    this; the correct cost-basis bound (4x90+fees) admits it because the
    alternative is -360c at settlement."""
    position = _make_position(size=4, avg_entry_price_cents=90)
    state = _make_state(no_bid=30, no_ask=32, seconds_to_expiry=170.0)

    approved, _price, record, _did = _run_guard(
        position, "doom_salvage", exit_price_cents=30, count=4, state=state
    )

    assert approved is True, (
        f"multi-contract salvage rejected: {record.get('reject_reason')} "
        f"max_loss={record.get('max_loss_cents')}"
    )


def test_hold_veto_does_not_block_doom():
    """A model still valuing the dying side above the bid must NOT veto the
    salvage — that veto is the documented XRP-1800 zero-settlement mode."""
    position = _make_position()
    state = _make_state(no_bid=15, no_ask=17, seconds_to_expiry=170.0)
    # A model that (wrongly, per measurement) values NO at 40c — well above
    # the 15c bid.  Without the exemption this is a classic ev_hold_advantage
    # veto.
    state.calibrated_prob = 0.40

    _approved, _price, record, _did = _run_guard(
        position, "doom_salvage", exit_price_cents=15, state=state
    )

    assert record.get("reject_reason") != "ev_hold_advantage"


def test_registration_tripwire():
    """META-BUG tripwire: every canonical exit reason must be registered in
    the order-guard sets.  hard_profit_lock, loss_cap, and doom_salvage were
    each silently dead code because reason registration is scattered across
    disconnected frozensets — this test fails loudly the next time."""
    from merid.event_venues.kalshi.settlement_aligned_exit import EXIT_REASON_CANONICAL_MAP
    from merid.loop_15m import (
        MERID_EXIT_ALLOWED_REASONS,
        MERID_HARD_RISK_EXIT_REASONS,
        MERID_PROFIT_EXIT_REASONS,
    )

    canonical_reasons = set(EXIT_REASON_CANONICAL_MAP.values())
    missing_allowed = canonical_reasons - MERID_EXIT_ALLOWED_REASONS
    assert not missing_allowed, (
        f"canonical reasons not in MERID_EXIT_ALLOWED_REASONS — they will die "
        f"as exit_reason_not_allowed: {sorted(missing_allowed)}"
    )
    validator_registered = MERID_HARD_RISK_EXIT_REASONS | MERID_PROFIT_EXIT_REASONS
    missing_validator = canonical_reasons - validator_registered
    assert not missing_validator, (
        f"canonical reasons in neither HARD_RISK nor PROFIT validator sets — "
        f"they will die as unknown-classification: {sorted(missing_validator)}"
    )


def test_doom_in_loss_governor_sets():
    """doom_salvage must carry loss-exit semantics in both governor sets."""
    from merid.loop_15m import (
        MERID_HARD_RISK_EXIT_REASONS,
        _MERID_EXIT_RISK_INVALIDATION_REASONS,
    )
    assert "doom_salvage" in MERID_HARD_RISK_EXIT_REASONS
    assert "doom_salvage" in _MERID_EXIT_RISK_INVALIDATION_REASONS
