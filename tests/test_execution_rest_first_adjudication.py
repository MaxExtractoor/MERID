"""Regression tests for the 2026-12-18 REST-first execution adjudication.

Before the fix, a corrupt/crossed/untrusted WS book hard-blocked every entry
even when the router had just pulled a fresh, internally-consistent REST
orderbook — direct exchange truth.  On naturally thin/one-sided KX*15M books
the WS parity machine spends most of its lifecycle in resync states, so the
veto blocked ~84% of quote-mode evals and all YES flow for days.

The consolidation: when REST is verified fresh and internally consistent, it
is the sole adjudicator; the WS-inconsistency veto only binds when REST
cannot adjudicate.  Rollback: MERID_EXEC_REST_FIRST_ADJUDICATION=0.
"""

import os
import time
from types import SimpleNamespace

import pytest

from merid.event_venues.kalshi.order_router import (
    OrderIntent,
    _ws_rest_divergence_guard,
)
from merid.prediction.venue_gate import TradingMode


def _make_intent(**overrides) -> OrderIntent:
    params = dict(
        ticker="KXBTC15M-26DEC181200-00",
        side="yes",
        action="buy",
        price_cents=95,
        count=1,
        mode=TradingMode.PAPER,
        agent_id="BTC_15M",
        edge_pct=0.05,
        confidence=0.9,
        model_prob=0.97,
        group_id="test_group",
        snapshot_ts=time.time(),
        session_id="test_session",
    )
    params.update(overrides)
    return OrderIntent(**params)


class _Level:
    def __init__(self, price_cents):
        self.price_cents = price_cents


class _ObResult:
    def __init__(self, yes_prices, no_prices, fresh=True):
        self.success = True
        self.yes_levels = [_Level(p) for p in yes_prices]
        self.no_levels = [_Level(p) for p in no_prices]
        self.timestamp = time.time() if fresh else time.time() - 30.0


class _Port:
    """Minimal port double: async get_orderbook returning a fixed result."""

    def __init__(self, ob_result):
        self._ob = ob_result

    async def get_orderbook(self, ticker):
        return self._ob


def _seed_ws_state(ticker, *, yes_bid, yes_ask, crossed=False, owner="NONE_UNTRUSTED"):
    """Insert a synthetic WS state into the real store singleton."""
    from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store

    store = get_kalshi_market_state_store()
    state = SimpleNamespace(
        best_bid_cents=yes_bid,
        best_ask_cents=yes_ask,
        best_no_bid_cents=None,
        best_no_ask_cents=None,
        yes_crossed=crossed,
        no_crossed=False,
        quote_owner=owner,
        data_source="UNKNOWN",
        snapshot_complete=False,
        live_sequence_confirmed=False,
        book_initialized=False,
        book_health="UNTRADEABLE",
        last_ws_update_ts=time.monotonic() - 60.0,
        last_book_update_ts=time.monotonic() - 60.0,
        last_book_update_wall_ts=time.time() - 60.0,
        expiration_time=None,
        expected_expiration_time=None,
    )
    store._states[ticker] = state
    return store


def _clear_ws_state(ticker):
    from merid.event_venues.kalshi.market_state import get_kalshi_market_state_store

    get_kalshi_market_state_store()._states.pop(ticker, None)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MERID_EXEC_REST_FIRST_ADJUDICATION", "1")
    monkeypatch.setenv("MERID_REST_DEGRADED_ENTRY_ENABLED", "1")
    yield


@pytest.mark.asyncio
async def test_crossed_ws_fresh_consistent_rest_adjudicates_and_allows():
    """The core unlock: corrupt WS must not veto a REST-verified marketable entry."""
    ticker = "KXBTC15M-26DEC181200-00"
    _seed_ws_state(ticker, yes_bid=96, yes_ask=94, crossed=True)  # crossed/corrupt
    try:
        intent = _make_intent(ticker=ticker, price_cents=95)
        # YES bid ladder 94 -> no_ask 6; NO bid ladder 5 -> yes_ask 95; buy YES@95 marketable
        port = _Port(_ObResult(yes_prices=[94], no_prices=[5]))
        result = await _ws_rest_divergence_guard(intent, port, TradingMode.PAPER, time.monotonic())
        assert result is None, f"REST-verified entry must adjudicate open, got {getattr(result, 'reason', result)}"
    finally:
        _clear_ws_state(ticker)


@pytest.mark.asyncio
async def test_crossed_ws_no_rest_still_blocks():
    """Fail-closed preserved: without fresh REST the corrupt WS veto stands."""
    ticker = "KXBTC15M-26DEC181200-00"
    _seed_ws_state(ticker, yes_bid=96, yes_ask=94, crossed=True)
    try:
        intent = _make_intent(ticker=ticker, price_cents=95)
        port = _Port(_ObResult(yes_prices=[], no_prices=[]))
        port._ob.success = False  # REST unavailable
        result = await _ws_rest_divergence_guard(intent, port, TradingMode.PAPER, time.monotonic())
        assert result is not None and result.status == "rejected"
        assert "ws" in result.reason.lower()
    finally:
        _clear_ws_state(ticker)


@pytest.mark.asyncio
async def test_stale_rest_does_not_adjudicate():
    """A REST pull older than the freshness bound cannot override the WS veto."""
    ticker = "KXBTC15M-26DEC181200-00"
    _seed_ws_state(ticker, yes_bid=96, yes_ask=94, crossed=True)
    try:
        intent = _make_intent(ticker=ticker, price_cents=95)
        port = _Port(_ObResult(yes_prices=[94], no_prices=[5], fresh=False))
        result = await _ws_rest_divergence_guard(intent, port, TradingMode.PAPER, time.monotonic())
        assert result is not None and result.status == "rejected"
    finally:
        _clear_ws_state(ticker)


@pytest.mark.asyncio
async def test_rollback_flag_restores_ws_veto():
    """MERID_EXEC_REST_FIRST_ADJUDICATION=0 restores the pre-fix fail-closed veto."""
    ticker = "KXBTC15M-26DEC181200-00"
    os.environ["MERID_EXEC_REST_FIRST_ADJUDICATION"] = "0"
    _seed_ws_state(ticker, yes_bid=96, yes_ask=94, crossed=True)
    try:
        intent = _make_intent(ticker=ticker, price_cents=95)
        port = _Port(_ObResult(yes_prices=[94], no_prices=[5]))
        result = await _ws_rest_divergence_guard(intent, port, TradingMode.PAPER, time.monotonic())
        assert result is not None and result.status == "rejected"
        assert "ws_book_inconsistent" in result.reason
    finally:
        os.environ["MERID_EXEC_REST_FIRST_ADJUDICATION"] = "1"
        _clear_ws_state(ticker)


@pytest.mark.asyncio
async def test_non_marketable_rest_entry_still_rejected():
    """REST-first is not a blank cheque: a limit below the fresh ask cannot fill
    (beyond the chase budget) and must still die."""
    ticker = "KXBTC15M-26DEC181200-00"
    _seed_ws_state(ticker, yes_bid=96, yes_ask=94, crossed=True)
    try:
        # fresh ask is 95; decision price 80 is far beyond any chase budget
        intent = _make_intent(ticker=ticker, price_cents=80)
        intent.selected_outcome_price_cents = 80
        # taker-IOC posture, matching the lane entries this path serves
        intent.post_only = False
        intent.aggressiveness = 1.0
        intent.time_in_force = "ioc"
        intent.execution_mode = "taker"
        port = _Port(_ObResult(yes_prices=[94], no_prices=[5]))
        result = await _ws_rest_divergence_guard(intent, port, TradingMode.PAPER, time.monotonic())
        assert result is not None and result.status == "rejected"
        assert "ws_book_inconsistent" not in result.reason  # rejected on economics, not parity
    finally:
        _clear_ws_state(ticker)
