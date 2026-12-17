"""Router-integration regression tests for _validate_submit_entry_economics.

2026-12-16 defect: the submit-time revalidation block was extracted from
``route_order_async`` into the module-level helper
``_validate_submit_entry_economics`` during the final-submit gate
restructure.  The extraction carried a reference to ``_is_exit_intent``
— a *caller-scoped local* of ``route_order_async`` — into the helper body,
so every invocation raised ``NameError`` before the gate logic ran.  In
``_route_live_impl`` the exception propagated to the outer handler and
rejected EVERY live entry order as ``live_execution_error`` — a silent
100% entry kill that the pure-logic revalidation tests could not see
(they exercise ``revalidate_entry`` directly, never the wrapper).

These tests pin the wrapper contract directly:
  1. exit intents are exempt (arbiter/firewall chain owns exits);
  2. entry intents missing economics fail closed — never raise;
  3. a fully-provisioned entry with a valid book passes the gate;
  4. MERID_SUBMIT_REVALIDATION_ENABLED=0 bypasses the gate entirely.
"""

import time
from decimal import Decimal
from types import SimpleNamespace

import pytest

from merid.event_venues.kalshi.order_router import (
    OrderIntent,
    TradingMode,
    _validate_submit_entry_economics,
)


def _entry_intent(**kw):
    base = dict(
        intent_id="intent_wrap_test",
        ticker="KXBTC15M-WRAPTEST",
        side="yes",
        action="buy",
        price_cents=50.0,
        count=1.0,
        mode=TradingMode.LIVE,
    )
    base.update(kw)
    return OrderIntent(**base)


def test_exit_intent_is_exempt_no_raise():
    """Exits belong to the arbiter/firewall chain: the wrapper must no-op."""
    intent = _entry_intent(action="sell", entry_or_exit="exit")
    assert _validate_submit_entry_economics(intent, TradingMode.LIVE, 0.0) is None


def test_reduce_only_intent_is_exempt_no_raise():
    intent = _entry_intent(action="sell", reduce_only=True)
    assert _validate_submit_entry_economics(intent, TradingMode.LIVE, 0.0) is None


def test_entry_missing_economics_fails_closed_no_raise():
    """No p_selected/book -> fail-closed rejection, never an exception."""
    intent = _entry_intent()
    res = _validate_submit_entry_economics(intent, TradingMode.LIVE, 0.0)
    assert res is not None
    assert res.status == "rejected"
    assert res.reason.startswith("submit_revalidation:")


def test_gate_disabled_env_bypasses(monkeypatch):
    monkeypatch.setenv("MERID_SUBMIT_REVALIDATION_ENABLED", "0")
    intent = _entry_intent()
    assert _validate_submit_entry_economics(intent, TradingMode.LIVE, 0.0) is None


def _valid_book_state():
    """Duck-typed market state with a valid two-sided book for yes@50."""
    return SimpleNamespace(
        ticker="KXBTC15M-WRAPTEST",
        status="open",
        yes_bids=[(49, 5)],
        no_bids=[(49, 5)],
        best_bid_cents=49.0,
        best_ask_cents=51.0,
        best_no_bid_cents=49.0,
        best_no_ask_cents=51.0,
        min_depth_yes=5,
        min_depth_no=5,
        top_of_book_size=5,
        last_book_update_ts=time.monotonic(),
        ws_last_seq=1,
    )


def test_provisioned_entry_passes_gate(monkeypatch):
    """A complete intent against a fresh valid book must pass the gate."""
    from merid.event_venues.kalshi import order_router as _orr

    state = _valid_book_state()

    class _Store:
        def get(self, ticker):
            return state

    monkeypatch.setattr(
        "merid.event_venues.kalshi.market_state.get_kalshi_market_state_store",
        lambda: _Store(),
    )
    intent = _entry_intent(
        price_cents=49.0,
        post_only=True,
        liquidity_role="maker",
        execution_mode="maker",
        p_selected=0.60,
        p_yes=0.60,
        p_no=0.40,
        snapshot_ts=time.time(),
        min_required_edge=-0.05,
    )
    res = _validate_submit_entry_economics(intent, TradingMode.LIVE, 0.0)
    assert res is None, getattr(res, "reason", None)


def test_provisioned_entry_stale_probability_rejected(monkeypatch):
    """A decision-snapshot probability far in the past must fail closed."""
    state = _valid_book_state()

    class _Store:
        def get(self, ticker):
            return state

    monkeypatch.setattr(
        "merid.event_venues.kalshi.market_state.get_kalshi_market_state_store",
        lambda: _Store(),
    )
    intent = _entry_intent(
        price_cents=49.0,
        post_only=True,
        liquidity_role="maker",
        execution_mode="maker",
        p_selected=0.60,
        p_yes=0.60,
        p_no=0.40,
        snapshot_ts=time.time() - 3600.0,  # 1h stale
        min_required_edge=-0.05,
    )
    res = _validate_submit_entry_economics(intent, TradingMode.LIVE, 0.0)
    assert res is not None
    assert res.status == "rejected"
    assert res.reason.startswith("submit_revalidation:")
