"""Regression tests for IOC/TIF, tick-aware taker pricing, and exposure reconciliation.

This file covers the fixes for:
  - _resolve_tif returning IOC for aggressive/taker orders and short-horizon GTC for makers.
  - _apply_execution_mode inferring execution mode from aggressiveness/post_only.
  - _adjust_order_price_for_fill_rate crossing the spread by one tick when needed,
    bounded by fair value ± max slippage, and rejecting stale snapshots.
  - OrderResult status "unfilled_ioc" releasing pending exposure and not blocking retries.
  - reconcile_unified_risk_with_venue cancelling stale orders and syncing exposure.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


@dataclass
class FakeState:
    """Minimal KalshiMarketState stand-in for price-adjustment tests."""
    book_initialized: bool = True
    best_bid_cents: int = 45
    best_ask_cents: int = 55
    best_no_bid_cents: int = 45
    best_no_ask_cents: int = 55
    best_bid_size: int = 10
    best_ask_size: int = 0  # force a one-tick cross
    mid_cents: int = 50
    last_book_update_wall_ts: float = 0.0


class TestResolveTif:
    """Tests for _resolve_tif and ResolvedTIF."""

    # KXETH15M-26AUG090200-00 encodes window end 2026-08-09 02:00 ET.  The
    # settlement clamp pins GTC expiration to window_end - 120s, so tests that
    # exercise the normal (non-expired) path must inject a clock inside the
    # window rather than rely on wall time — the ticker is a fixed fixture.
    _TICKER = "KXETH15M-26AUG090200-00"

    def _now_inside_window(self, margin_s: int = 600) -> int:
        from merid.event_venues.kalshi.expiry_fallback import (
            parse_kalshi_15m_window_end_utc,
        )
        end = parse_kalshi_15m_window_end_utc(self._TICKER)
        assert end is not None, "fixture ticker must parse as a 15m window"
        return int(end.timestamp()) - margin_s

    def _freeze_clock(self, monkeypatch, margin_s: int = 600) -> int:
        import merid.event_venues.kalshi.order_router as router
        fixed_now = self._now_inside_window(margin_s)
        monkeypatch.setattr(router, "_now_unix_s", lambda: fixed_now)
        return fixed_now

    def _intent(self, **overrides):
        from merid.event_venues.kalshi.order_router import OrderIntent
        defaults = {
            "ticker": self._TICKER,
            "side": "BUY_YES",
            "action": "buy",
            "price_cents": 50,
            "count": 1,
        }
        defaults.update(overrides)
        return OrderIntent(**defaults)

    def test_aggressive_entry_is_ioc(self):
        from merid.event_venues.kalshi.order_router import _resolve_tif
        intent = self._intent(aggressiveness=0.5)
        tif, exp = _resolve_tif(intent)
        assert tif == "IOC"
        assert exp is None

    def test_taker_is_ioc(self):
        from merid.event_venues.kalshi.order_router import _resolve_tif
        intent = self._intent(execution_mode="taker")
        tif, exp = _resolve_tif(intent)
        assert tif == "IOC"
        assert exp is None

    def test_maker_is_gtc_with_future_expiration(self, monkeypatch):
        from merid.event_venues.kalshi.order_router import _resolve_tif
        fixed_now = self._freeze_clock(monkeypatch)
        intent = self._intent(aggressiveness=0.0, post_only=True)
        tif, exp = _resolve_tif(intent)
        assert tif == "GTC"
        assert exp is not None
        assert exp > fixed_now
        # Rest horizon default is 180s; the settlement clamp
        # (window_end - 120s) is further out at this injected time, so the
        # rest horizon binds.
        assert exp == fixed_now + 180

    def test_reduce_only_exit_is_ioc(self):
        from merid.event_venues.kalshi.order_router import _resolve_tif
        intent = self._intent(action="sell", entry_or_exit="exit", reduce_only=True)
        tif, exp = _resolve_tif(intent)
        assert tif == "IOC"
        assert exp is None

    def test_gtc_honors_explicit_order_expiration_ts(self, monkeypatch):
        from merid.event_venues.kalshi.order_router import _resolve_tif
        fixed_now = self._freeze_clock(monkeypatch)
        future = fixed_now + 120
        intent = self._intent(time_in_force="gtc", order_expiration_ts=future)
        tif, exp = _resolve_tif(intent)
        assert tif == "GTC"
        # Explicit ts is honored: it precedes both now+rest and the
        # settlement clamp (window_end - 120s) at this injected time.
        assert exp == future

    def _mock_near_expiry_store(self, monkeypatch, seconds_to_expiry: float = 60.0):
        """Force _resolve_tif's near-expiry branch by stubbing the market
        state store's seconds_to_expiry (the live path reads it per call)."""
        import merid.event_venues.kalshi.market_state as ms

        class _St:
            pass

        st = _St()
        st.seconds_to_expiry = seconds_to_expiry

        class _Store:
            def get(self, ticker):
                return st

        monkeypatch.setattr(ms, "get_kalshi_market_state_store", lambda: _Store())

    def test_near_expiry_ioc_override_skips_post_only(self, monkeypatch):
        """post_only resting orders must keep a resting TIF near expiry —
        the venue rejects post_only+IOC/FOK outright.  Regression for
        KXSOL15M-26NOV240130-30 pinned_fav maker at TTE<120s (2026-11-24):
        _resolve_tif forced IOC 'regardless of role', recreating the invalid
        combo the client wire layer rejected."""
        from merid.event_venues.kalshi.order_router import _resolve_tif
        self._mock_near_expiry_store(monkeypatch, seconds_to_expiry=60.0)
        intent = self._intent(post_only=True, aggressiveness=0.0, execution_mode="maker")
        tif, exp = _resolve_tif(intent)
        assert tif == "GTC"

    def test_near_expiry_ioc_override_skips_maker_mode_without_post_only_flag(self, monkeypatch):
        """Same exemption via execution_mode posture: a maker-mode intent
        resolves to post_only downstream, so the terminal-TIF override must
        not fire even when the post_only attribute is not yet stamped."""
        from merid.event_venues.kalshi.order_router import _resolve_tif
        self._mock_near_expiry_store(monkeypatch, seconds_to_expiry=60.0)
        intent = self._intent(post_only=False, aggressiveness=0.0, execution_mode="maker")
        tif, exp = _resolve_tif(intent)
        assert tif == "GTC"

    def test_near_expiry_ioc_still_fires_for_taker(self, monkeypatch):
        """The override still binds aggressive intents — only resting
        posture is exempt."""
        from merid.event_venues.kalshi.order_router import _resolve_tif
        self._mock_near_expiry_store(monkeypatch, seconds_to_expiry=60.0)
        intent = self._intent(execution_mode="taker", aggressiveness=1.0, post_only=False)
        tif, exp = _resolve_tif(intent)
        assert tif == "IOC"


class TestApplyExecutionMode:
    """Tests for _apply_execution_mode inference."""

    def test_infers_staged_ioc_from_aggressiveness(self):
        from merid.event_venues.kalshi.order_router import _apply_execution_mode, OrderIntent
        intent = OrderIntent(
            ticker="KXETH15M-T",
            side="BUY_YES",
            action="buy",
            price_cents=50,
            count=1,
            aggressiveness=0.5,
        )
        post_only, aggressiveness, order_type, tif = _apply_execution_mode(intent)
        assert post_only is False
        assert aggressiveness == 0.5
        assert order_type == "limit"
        assert tif == "IOC"

    def test_infers_maker_from_post_only(self, monkeypatch):
        # Maker entry lane is opt-in since 2026-09-23; enable it to exercise
        # the passive-quote path this test covers.
        monkeypatch.setenv("MERID_ENTRY_MAKER_ENABLED", "1")
        from merid.event_venues.kalshi.order_router import _apply_execution_mode, OrderIntent
        intent = OrderIntent(
            ticker="KXETH15M-T",
            side="BUY_YES",
            action="buy",
            price_cents=50,
            count=1,
            post_only=True,
            aggressiveness=0.0,
        )
        post_only, aggressiveness, order_type, tif = _apply_execution_mode(intent)
        assert post_only is True
        assert aggressiveness == 0.0
        assert tif == "GTC"


class TestAdjustPriceForFillRate:
    """Tests for tick-aware taker price crossing and snapshot validation."""

    def _intent(self, **overrides):
        from merid.event_venues.kalshi.order_router import OrderIntent
        defaults = {
            "ticker": "KXETH15M-T",
            "side": "BUY_YES",
            "action": "buy",
            "price_cents": 50,
            "count": 1,
            "aggressiveness": 1.0,
        }
        defaults.update(overrides)
        return OrderIntent(**defaults)

    def test_taker_buy_crosses_one_tick_when_ask_size_zero(self):
        from merid.event_venues.kalshi.order_router import _adjust_order_price_for_fill_rate
        state = FakeState(best_ask_size=0, best_bid_size=10)
        intent = self._intent()
        price = _adjust_order_price_for_fill_rate(intent, state)
        # Ask is 55, no displayed size, so target is 56 (one tick through ask).
        # Fair cap = mid 50 + 5 = 55; so 56 > fair_cap would raise.  Wait.
        # With max_slippage 5 and mid=50, fair_cap=55.  side_ask=55 is at cap.
        # displayed_ask_size=0 -> target=56 -> min(56,55)=55 -> adjusted=55.
        assert price == 55
        assert intent.time_in_force == "IOC"

    def test_taker_buy_crosses_one_tick_with_size(self):
        from merid.event_venues.kalshi.order_router import _adjust_order_price_for_fill_rate
        state = FakeState(best_ask_size=5, best_bid_size=10)
        intent = self._intent()
        price = _adjust_order_price_for_fill_rate(intent, state)
        # Ask has size, so target = side_ask = 55.
        assert price == 55

    def test_taker_sell_crosses_one_tick_when_bid_size_zero(self):
        from merid.event_venues.kalshi.order_router import _adjust_order_price_for_fill_rate
        state = FakeState(best_bid_size=0, best_ask_size=10)
        intent = self._intent(action="sell")
        price = _adjust_order_price_for_fill_rate(intent, state)
        # Bid is 45, no displayed size, so target = 44, floor = 50 - 5 = 45.
        # taker_target = max(44, 45) = 45.
        assert price == 45

    def test_rejects_stale_snapshot(self):
        from merid.event_venues.kalshi.order_router import (
            _adjust_order_price_for_fill_rate,
            RepriceWouldCross,
        )
        state = FakeState(best_bid_size=10, best_ask_size=10)
        state.last_book_update_wall_ts = time.time() - 30  # very stale
        intent = self._intent(snapshot_age_ms=30000)
        with pytest.raises(RepriceWouldCross):
            _adjust_order_price_for_fill_rate(intent, state)

    def test_rejects_uninitialized_book(self):
        from merid.event_venues.kalshi.order_router import (
            _adjust_order_price_for_fill_rate,
            RepriceWouldCross,
        )
        state = FakeState(book_initialized=False)
        intent = self._intent()
        with pytest.raises(RepriceWouldCross):
            _adjust_order_price_for_fill_rate(intent, state)


class TestUnfilledIOCOutcome:
    """Tests that an IOC order returning fill_count=0 becomes unfilled_ioc."""

    def test_order_result_unfilled_ioc_not_success(self):
        from merid.event_venues.kalshi.order_router import OrderResult
        from merid.prediction.trading_mode import TradingMode
        result = OrderResult(status="unfilled_ioc", mode=TradingMode.LIVE, order_id="abc")
        assert not result.success

    def test_accepted_ioc_zero_fill_zero_remaining_is_terminal(self):
        from decimal import Decimal
        from merid.event_venues.kalshi.order_router import _classify_venue_order_status

        status = _classify_venue_order_status(
            "accepted", Decimal("0"), Decimal("0"), Decimal("1.0"), "IOC"
        )
        assert status == "unfilled_ioc"

    def test_accepted_ioc_zero_fill_with_uncancelled_size_is_still_terminal(self):
        from decimal import Decimal
        from merid.event_venues.kalshi.order_router import _classify_venue_order_status

        status = _classify_venue_order_status(
            "accepted", Decimal("0"), Decimal("1.0"), Decimal("1.0"), "IOC",
            ioc_create_ack=True,
        )
        assert status == "unfilled_ioc"

    def test_accepted_ioc_partial_fill_is_terminal_partial(self):
        from decimal import Decimal
        from merid.event_venues.kalshi.order_router import _classify_venue_order_status

        status = _classify_venue_order_status(
            "accepted", Decimal("0.40"), Decimal("0"), Decimal("1.0"), "IOC"
        )
        assert status == "partial_live"

    def test_accepted_gtc_zero_fill_zero_remaining_is_canceled(self):
        from decimal import Decimal
        from merid.event_venues.kalshi.order_router import _classify_venue_order_status

        status = _classify_venue_order_status(
            "accepted", Decimal("0"), Decimal("0"), Decimal("1.0"), "GTC"
        )
        assert status == "canceled"

    def test_accepted_gtc_zero_fill_working_remainder_is_live(self):
        from decimal import Decimal
        from merid.event_venues.kalshi.order_router import _classify_venue_order_status

        status = _classify_venue_order_status(
            "accepted", Decimal("0"), Decimal("1.0"), Decimal("1.0"), "GTC"
        )
        assert status == "submitted_live"

class TestExposureReconciliation:
    """Tests for reconcile_unified_risk_with_venue."""

    @pytest.mark.asyncio
    async def test_cancels_stale_gtc_and_syncs_exposure(self):
        from merid.event_venues.kalshi.kalshi_risk import reconcile_unified_risk_with_venue
        from merid.event_venues.kalshi.port import (
            Order, CancelResult, PositionsResponse,
            reset_kalshi_execution_port_for_testing, set_kalshi_execution_port,
        )
        from merid.risk.unified_risk_manager import get_unified_risk_manager, UnifiedRiskManager

        # Fresh risk manager so other tests don't leak category exposure.
        UnifiedRiskManager.reset_for_tests()

        now = time.time()
        old_order = Order(
            order_id="stale-1",
            client_order_id="cid-stale-1",
            ticker="KXBTC15M-TEST",
            side="BUY_YES",
            outcome="yes",
            size=Decimal(1),
            filled_size=Decimal(0),
            remaining_size=Decimal(1),
            price_cents=55,
            status="resting",
            time_in_force="gtc",
            created_at=datetime.fromtimestamp(now - 500, tz=timezone.utc),
        )

        fresh_order = Order(
            order_id="fresh-2",
            client_order_id="cid-fresh-2",
            ticker="KXBTC15M-TEST",
            side="BUY_YES",
            outcome="yes",
            size=Decimal(1),
            filled_size=Decimal(0),
            remaining_size=Decimal(1),
            price_cents=50,
            status="resting",
            time_in_force="gtc",
            created_at=datetime.fromtimestamp(now - 10, tz=timezone.utc),
        )

        class _FakePort:
            _calls = []

            async def get_open_orders(self, ticker=None):
                if len(self._calls) == 0:
                    self._calls.append("first")
                    return [old_order, fresh_order]
                return [fresh_order]

            async def get_positions(self):
                return PositionsResponse(positions=[])

            async def cancel_order(self, order_id: str):
                if order_id == "stale-1":
                    return CancelResult(success=True, order_id=order_id, new_status="canceled")
                return CancelResult(success=False, order_id=order_id, error="not found")

        reset_kalshi_execution_port_for_testing()
        set_kalshi_execution_port(_FakePort())

        result = await reconcile_unified_risk_with_venue(max_order_age_seconds=180.0)

        assert "stale-1" in result["canceled_order_ids"]
        assert result["confirmed_open_notional_usd"] == pytest.approx(0.5)

        risk = get_unified_risk_manager()
        exposure = risk.get_current_exposure()
        assert exposure["category_exposure"].get("crypto", 0.0) == pytest.approx(0.5)


class TestModeAwareRepriceAndValidation:
    """Mode-aware price repricing and validation for maker/taker/staged_ioc."""

    def _intent(self, **overrides):
        from merid.event_venues.kalshi.order_router import OrderIntent
        defaults = {
            "ticker": "KXETH15M-T",
            "side": "BUY_YES",
            "action": "buy",
            "price_cents": 50,
            "count": 1,
            "snapshot_ts": time.time(),
            "snapshot_age_ms": 0.0,
        }
        defaults.update(overrides)
        return OrderIntent(**defaults)

    def _state(self, **overrides):
        defaults = {
            "book_initialized": True,
            "best_bid_cents": 45,
            "best_ask_cents": 55,
            "best_bid_size": 10,
            "best_ask_size": 10,
            "mid_cents": 50,
            "last_book_update_wall_ts": time.time(),
        }
        defaults.update(overrides)
        return FakeState(**defaults)

    def test_taker_buy_repriced_to_ask_no_buy_above_ask(self):
        from merid.event_venues.kalshi.order_router import (
            _adjust_order_price_for_fill_rate,
            _validate_price_against_orderbook,
        )
        intent = self._intent(aggressiveness=1.0)
        state = self._state()
        price = _adjust_order_price_for_fill_rate(intent, state)
        intent.price_cents = price
        assert price == 55
        assert intent.liquidity_role == "taker"
        assert intent.time_in_force == "IOC"
        assert _validate_price_against_orderbook(intent, state) is None

    def test_taker_sell_repriced_to_bid_no_sell_below_bid(self):
        from merid.event_venues.kalshi.order_router import (
            _adjust_order_price_for_fill_rate,
            _validate_price_against_orderbook,
        )
        intent = self._intent(action="sell", aggressiveness=1.0)
        state = self._state()
        price = _adjust_order_price_for_fill_rate(intent, state)
        intent.price_cents = price
        assert price == 45
        assert intent.liquidity_role == "taker"
        assert intent.time_in_force == "IOC"
        assert _validate_price_against_orderbook(intent, state) is None

    def test_maker_buy_capped_below_ask(self, monkeypatch):
        # Maker entry lane is opt-in since 2026-09-23; enable it so the
        # passive intent keeps maker/GTC instead of being coerced to taker/IOC.
        monkeypatch.setenv("MERID_ENTRY_MAKER_ENABLED", "1")
        from merid.event_venues.kalshi.order_router import (
            _adjust_order_price_for_fill_rate,
            _validate_price_against_orderbook,
        )
        intent = self._intent(post_only=True, aggressiveness=0.0)
        state = self._state()
        price = _adjust_order_price_for_fill_rate(intent, state)
        intent.price_cents = price
        assert price < state.best_ask_cents
        assert intent.liquidity_role == "maker"
        assert intent.time_in_force == "GTC"
        assert _validate_price_against_orderbook(intent, state) is None

    def test_maker_buy_rejected_when_price_crosses_ask(self):
        from merid.event_venues.kalshi.order_router import (
            _validate_price_against_orderbook,
        )
        intent = self._intent(post_only=True, aggressiveness=0.0, price_cents=55)
        state = self._state()
        intent.liquidity_role = "maker"
        intent.time_in_force = "GTC"
        error = _validate_price_against_orderbook(intent, state)
        assert error is not None
        assert "buy_above_ask" in error

    def test_staged_ioc_resolves_to_taker_ioc_not_capped_at_ask_minus_one(self):
        from merid.event_venues.kalshi.order_router import (
            _adjust_order_price_for_fill_rate,
            _validate_price_against_orderbook,
        )
        intent = self._intent(execution_mode="staged_ioc", aggressiveness=0.5)
        state = self._state(best_ask_size=10)
        price = _adjust_order_price_for_fill_rate(intent, state)
        intent.price_cents = price
        assert price == 55  # at the ask, not ask - 1
        assert intent.liquidity_role == "taker"
        assert intent.time_in_force == "IOC"
        assert intent.execution_mode == "staged_ioc"
        assert _validate_price_against_orderbook(intent, state) is None

    def test_staged_ioc_with_zero_ask_size_crosses_one_tick(self):
        from merid.event_venues.kalshi.order_router import (
            _adjust_order_price_for_fill_rate,
            _validate_price_against_orderbook,
        )
        intent = self._intent(execution_mode="staged_ioc", aggressiveness=0.5)
        state = self._state(best_ask_size=0)
        price = _adjust_order_price_for_fill_rate(intent, state)
        intent.price_cents = price
        # target=56, fair_cap=55, so clamped to 55.
        assert price == 55
        assert _validate_price_against_orderbook(intent, state) is None

    def test_taker_buy_rejected_when_ask_exceeds_fair_cap(self):
        from merid.event_venues.kalshi.order_router import (
            _adjust_order_price_for_fill_rate,
            RepriceWouldCross,
        )
        intent = self._intent(aggressiveness=1.0)
        state = self._state(best_ask_cents=65)
        with pytest.raises(RepriceWouldCross):
            _adjust_order_price_for_fill_rate(intent, state)

    def test_yes_no_normalization_buy_no_taker(self):
        from merid.event_venues.kalshi.order_router import (
            _adjust_order_price_for_fill_rate,
            _validate_price_against_orderbook,
        )
        intent = self._intent(side="BUY_NO", action="buy", aggressiveness=1.0)
        # YES book: bid=45, ask=55, mid=50  => NO book: bid=45, ask=55, mid=50
        state = self._state(best_bid_cents=45, best_ask_cents=55, mid_cents=50)
        price = _adjust_order_price_for_fill_rate(intent, state)
        intent.price_cents = price
        # BUY_NO taker target is NO ask = 100 - YES bid = 55.
        assert price == 55
        assert _validate_price_against_orderbook(intent, state) is None


class TestOrderResultSemantics:
    """OrderResult request/execution semantic split."""

    def test_unfilled_ioc_has_no_execution(self):
        from merid.event_venues.kalshi.order_router import OrderResult
        from merid.prediction.trading_mode import TradingMode
        result = OrderResult(
            status="unfilled_ioc", mode=TradingMode.LIVE, order_id="abc"
        )
        assert not result.success
        assert not result.has_execution
        assert result.executed_count == 0


class TestFractionalQuantityAndRolePrecedence:
    """Fractional sizing, fee reserve, taker/IOC role precedence, and positive qty."""

    def _intent(self, **overrides):
        from merid.event_venues.kalshi.order_router import OrderIntent
        defaults = {
            "ticker": "KXETH15M-26AUG090200-00",
            "side": "BUY_YES",
            "action": "buy",
            "price_cents": 50,
            "count": 1,
        }
        defaults.update(overrides)
        return OrderIntent(**defaults)

    def test_post_init_preserves_fractional_count(self):
        intent = self._intent(count=0.15)
        assert intent.count_fp == Decimal("0.15")
        assert intent.count == 0.15
        assert int(intent.count_fp * Decimal("100")) == 15

    def test_centi_contract_quantity_from_fractional_intent(self):
        from merid.event_venues.kalshi.order_router import OrderIntent
        from decimal import Decimal
        intent = OrderIntent(
            ticker="KXETH15M-T",
            side="yes",
            action="buy",
            price_cents=50,
            count=0.15,
        )
        qty_cc = int(intent.count_fp * Decimal("100")) if intent.count_fp is not None else int(Decimal(str(intent.count or 0)) * Decimal("100"))
        assert qty_cc == 15
        assert qty_cc > 0

    def test_zero_count_intent_has_zero_qty_cc(self):
        from merid.event_venues.kalshi.order_router import OrderIntent
        from decimal import Decimal
        intent = OrderIntent(
            ticker="KXETH15M-T",
            side="yes",
            action="buy",
            price_cents=50,
            count=0,
        )
        qty_cc = int(intent.count_fp * Decimal("100")) if intent.count_fp is not None else int(Decimal(str(intent.count or 0)) * Decimal("100"))
        assert qty_cc == 0

    def test_resolve_execution_mode_taker_precedence(self):
        from merid.event_venues.kalshi.order_router import _resolve_execution_mode
        intent = self._intent(
            execution_mode="maker",
            expected_role="maker",
            fee_type="maker",
            aggressiveness=1.0,
            post_only=False,
            time_in_force="ioc",
        )
        assert _resolve_execution_mode(intent) == "taker"

    def test_policy_taker_resolves_to_ioc_non_post_only(self):
        from merid.event_venues.kalshi.order_router import _apply_execution_mode
        intent = self._intent(
            expected_role="taker",
            fee_type="taker",
            aggressiveness=0.0,
            post_only=True,
        )
        post_only, aggressiveness, order_type, tif = _apply_execution_mode(intent)
        assert post_only is False
        assert tif == "IOC"
        assert order_type == "limit"

    def test_build_create_order_request_preserves_fractional_size(self):
        from merid.event_venues.kalshi.order_router import (
            _build_create_order_request,
            OrderIntent,
        )
        from merid.event_venues.kalshi.port import CreateOrderRequest

        intent = OrderIntent(
            ticker="KXETH15M-26AUG090200-00",
            side="yes",
            action="buy",
            price_cents=50,
            count=0.15,
            client_order_id="test-coid-001",
            idempotency_key="test-idem-001",
            time_in_force="ioc",
            aggressiveness=1.0,
            post_only=False,
        )
        req = _build_create_order_request(
            intent,
            ticker=intent.ticker,
            exchange_index=2,
            final_price_cents=50,
            effective_order_type="limit",
            effective_tif="IOC",
            expiration_ts=None,
            post_only=False,
        )
        assert isinstance(req, CreateOrderRequest)
        assert req.size == Decimal("0.15")
        assert req.time_in_force == "IOC"
        assert req.post_only is False
        assert req.exchange_index == 2
        assert req.metadata["count_fp"] == "0.15"

        # CreateOrderRequest construction refreshes exact total-order wire fee
        # telemetry.  0.15ct at 50c taker costs 0.27c on Kalshi's centi-cent
        # grid; this must not be whole-cent ceiling telemetry or a stale
        # admission-time estimate.
        from merid.event_venues.kalshi.parabolic_fees import kalshi_fee_cents_exact

        expected_fee = float(kalshi_fee_cents_exact(Decimal("0.50"), Decimal("0.15"), "taker"))
        assert expected_fee == pytest.approx(0.27)
        assert intent.estimated_fee_cents == pytest.approx(expected_fee)
        assert intent.expected_fee_role == "taker"
        assert req.metadata["estimated_fee_cents"] == pytest.approx(expected_fee)
        assert req.metadata["expected_fee_role"] == "taker"

    def test_client_format_count_fp_rounds_to_centi_contract(self):
        from merid.event_venues.kalshi.client import _format_count_fp

        assert _format_count_fp(Decimal("0.15")) == "0.15"
        assert _format_count_fp(Decimal("1.00")) == "1"
        assert _format_count_fp(1) == "1"
        assert _format_count_fp(0.15) == "0.15"

    def test_unified_sizing_reserves_min_fee_headroom(self, monkeypatch):
        from merid.prediction.unified_sizing import compute_order_size

        from merid.event_venues.kalshi.parabolic_fees import kalshi_fee_cents_exact

        # Isolate the fee-headroom invariant from production sizing policy
        # loaded from .env: the correlated-strip dollar cap is only $0.0025
        # at this fixture bankroll, and fractional-Kelly policy rejects any
        # order below 0.25 contracts.  Both are unrelated to exact fee fit.
        monkeypatch.setenv("MERID_STRIP_CONC_MAX_SAME_SIDE_USD", "0")
        monkeypatch.setenv("MERID_KELLY_SIZING_ENABLED", "0")

        # Bankroll of $0.005 at 50c: the minimum 0.01-contract order costs
        # $0.005 + exact taker fee $0.0002 = $0.0052 > cash -> unaffordable.
        count, notional, meta = compute_order_size(
            bankroll_usd=Decimal("0.005"),
            price_cents=50,
            asset="BTC",
        )
        assert count == 0.0

        # Bankroll of $0.01 at 50c: 0.01 contracts ($0.005 + $0.0002) fits.
        # Kalshi rounds fees up to $0.0001, not to a whole cent, so a flat 1c
        # reserve would have wrongly rejected this.
        count, notional, meta = compute_order_size(
            bankroll_usd=Decimal("0.01"),
            price_cents=50,
            asset="BTC",
        )
        assert Decimal(str(count)) == Decimal("0.01")

        # Bankroll of $0.515 at 50c: notional + exact fee must fit in cash.
        count, notional, meta = compute_order_size(
            bankroll_usd=Decimal("0.515"),
            price_cents=50,
            asset="BTC",
        )
        q = Decimal(str(count))
        assert q > 0
        assert notional + kalshi_fee_cents_exact(0.50, q, "taker") / 100 <= Decimal("0.515")


class TestOrderAttemptWireTelemetry:
    """Durable attempt rows must preserve final wire economics and terminal truth."""

    def test_unfilled_ioc_terminalizes_canceled_and_persists_wire_fields(self, monkeypatch, tmp_path):
        import json
        import time
        from decimal import Decimal

        from merid.event_venues.kalshi.order_attempt_store import (
            DEFAULT_DB_PATH,
            OrderAttemptRecord,
            OrderAttemptStore,
        )
        from merid.event_venues.kalshi.order_router import (
            OrderIntent,
            OrderResult,
            _finalize_attempt_store_for_result,
        )
        from merid.prediction.trading_mode import TradingMode

        store = OrderAttemptStore(str(tmp_path / "order_attempts.db"))
        order_attempt_id = "oa_wire_telemetry_test"
        now = time.time()
        store.persist_attempt(
            OrderAttemptRecord(
                order_attempt_id=order_attempt_id,
                client_order_id="wire-coid-test",
                decision_id="decision-test",
                replaces_order_attempt_id=None,
                intent_id="intent-test",
                client_tag="gate-coid-test",
                run_id="run-test",
                process_id="pid-test",
                fingerprint="fingerprint-test",
                status="SUBMITTING",
                created_at=now,
                updated_at=now,
                payload_json='{"order":{"price_cents":94,"count_fp":"1.000000"}}',
            )
        )

        sentinel = object()
        old_instance = OrderAttemptStore._instances.get(DEFAULT_DB_PATH, sentinel)
        OrderAttemptStore._instances[DEFAULT_DB_PATH] = store
        try:
            intent = OrderIntent(
                ticker="KXBTC15M-TEST",
                side="no",
                action="buy",
                price_cents=96,
                count=1.0,
                count_fp=Decimal("1.0"),
                order_type="limit",
                time_in_force="IOC",
                execution_mode="taker",
                liquidity_role="taker",
                post_only=False,
            )
            intent.order_attempt_id = order_attempt_id
            intent.estimated_fee_cents = 0.455
            intent.ev_net_cents = 3.5
            intent._execution_contract = {"economic_cap": 95, "chase_cap": 98}
            result = OrderResult(
                status="unfilled_ioc",
                mode=TradingMode.LIVE,
                order_id="venue-order-1",
                wire_client_order_id="wire-coid-test",
                fill={
                    "price_cents": 96,
                    "count": 0,
                    "count_fp": "0",
                    "quantity_cc": 0,
                    "requested_count": 1,
                    "remaining_count": 0,
                    "remaining_count_fp": "0",
                    "remaining_quantity_cc": 0,
                    "fee_cents": 0,
                    "status": "accepted",
                },
                submission_attempted=True,
                exchange_request_sent=True,
                exchange_ack_received=True,
                submission_certainty="ack_received",
            )

            _finalize_attempt_store_for_result(intent, result)

            row = store.get_by_order_attempt_id(order_attempt_id)
            assert row is not None
            assert row.status == "CANCELED"
            payload = json.loads(row.payload_json)
            assert payload["route_result_status"] == "unfilled_ioc"
            assert payload["submission_attempted"] is True
            assert payload["exchange_request_sent"] is True
            assert payload["exchange_ack_received"] is True
            assert payload["submission_certainty"] == "ack_received"
            assert payload["wire_order"]["limit_price_cents"] == 96
            assert payload["wire_order"]["requested_count_fp"] == "1.0"
            assert payload["wire_order"]["tif"] == "IOC"
            assert payload["wire_order"]["wire_client_order_id"] == "wire-coid-test"
            assert payload["wire_order"]["estimated_fee_cents"] == 0.455
            assert payload["wire_order"]["ev_net_cents"] == 3.5
            assert payload["wire_order"]["economic_cap_cents"] == 95
            assert payload["wire_order"]["chase_cap_cents"] == 98
            assert payload["execution_result"]["order_id"] == "venue-order-1"
            assert payload["execution_result"]["venue_status"] == "accepted"
            assert payload["execution_result"]["filled_count_fp"] == "0"
            assert payload["execution_result"]["remaining_count_fp"] == "0"
        finally:
            if old_instance is sentinel:
                OrderAttemptStore._instances.pop(DEFAULT_DB_PATH, None)
            else:
                OrderAttemptStore._instances[DEFAULT_DB_PATH] = old_instance


def test_order_id_binding_does_not_promote_lifecycle_before_classification():
    """Source regression guard for the 2026-12-11 duplicate-entry cascade.

    Binding a venue order id for fills-ledger/position-cache observability must
    not mark the pre-trade gate or canonical entry record submitted before the
    terminal quantity classifier runs.
    """
    import inspect
    import merid.event_venues.kalshi.order_router as router

    src = inspect.getsource(router)
    binding_pos = src.find("# CRITICAL 2026-08-11: Bind the exchange order_id")
    classify_pos = src.find("status = _classify_venue_order_status(", binding_pos)
    assert binding_pos > 0 and classify_pos > binding_pos
    binding_segment = src[binding_pos:classify_pos]
    assert "_ptg.mark_submitted" not in binding_segment
    assert "_mark_canonical_entry_submitted" not in binding_segment


def test_acknowledged_attempt_still_persists_wire_telemetry(monkeypatch, tmp_path):
    """The in-route ACK marker must not suppress final wire-economics persistence."""
    import json
    import time
    from decimal import Decimal

    from merid.event_venues.kalshi.order_attempt_store import (
        DEFAULT_DB_PATH,
        OrderAttemptRecord,
        OrderAttemptStore,
    )
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        OrderResult,
        _finalize_attempt_store_for_result,
    )
    from merid.prediction.trading_mode import TradingMode

    store = OrderAttemptStore(str(tmp_path / "order_attempts.db"))
    order_attempt_id = "oa_wire_ack_test"
    now = time.time()
    store.persist_attempt(
        OrderAttemptRecord(
            order_attempt_id=order_attempt_id,
            client_order_id="wire-coid-ack-test",
            decision_id="decision-test",
            replaces_order_attempt_id=None,
            intent_id="intent-test",
            client_tag="gate-coid-test",
            run_id="run-test",
            process_id="pid-test",
            fingerprint="fingerprint-test",
            status="ACKNOWLEDGED",
            created_at=now,
            updated_at=now,
            payload_json='{"order":{"price_cents":94,"count_fp":"1.870000"}}',
        )
    )

    sentinel = object()
    old_instance = OrderAttemptStore._instances.get(DEFAULT_DB_PATH, sentinel)
    OrderAttemptStore._instances[DEFAULT_DB_PATH] = store
    try:
        intent = OrderIntent(
            ticker="KXBTC15M-TEST",
            side="no",
            action="buy",
            price_cents=95,
            count=1.87,
            count_fp=Decimal("1.87"),
            order_type="limit",
            time_in_force="GTC",
            execution_mode="maker",
            liquidity_role="maker",
            post_only=True,
        )
        intent.order_attempt_id = order_attempt_id
        result = OrderResult(
            status="resting",
            mode=TradingMode.LIVE,
            order_id="venue-order-ack",
            wire_client_order_id="wire-coid-ack-test",
            fill={
                "price_cents": 95,
                "count": 0,
                "count_fp": "0",
                "quantity_cc": 0,
                "requested_count": 1,
                "remaining_count": 1,
                "remaining_count_fp": "1.87",
                "remaining_quantity_cc": 187,
                "fee_cents": 0,
                "status": "resting",
            },
            submission_attempted=True,
            exchange_request_sent=True,
            exchange_ack_received=True,
            submission_certainty="ack_received",
        )

        _finalize_attempt_store_for_result(intent, result)

        row = store.get_by_order_attempt_id(order_attempt_id)
        assert row is not None
        assert row.status == "ACKNOWLEDGED"
        payload = json.loads(row.payload_json)
        assert payload["wire_order"]["limit_price_cents"] == 95
        assert payload["wire_order"]["requested_count_fp"] == "1.87"
        assert payload["wire_order"]["post_only"] is True
        assert payload["execution_result"]["order_id"] == "venue-order-ack"
        assert payload["execution_result"]["remaining_count_fp"] == "1.87"
    finally:
        if old_instance is sentinel:
            OrderAttemptStore._instances.pop(DEFAULT_DB_PATH, None)
        else:
            OrderAttemptStore._instances[DEFAULT_DB_PATH] = old_instance


def test_accepted_partial_fill_with_zero_remainder_is_terminal_partial():
    from decimal import Decimal

    from merid.event_venues.kalshi.order_router import _classify_venue_order_status

    assert _classify_venue_order_status(
        "accepted", Decimal("0.40"), Decimal("0"), Decimal("1.00"), "GTC"
    ) == "partial_live"


def test_ioc_partial_create_response_terminalizes_gate_residual_source_guard():
    import inspect
    import merid.event_venues.kalshi.order_router as router

    src = inspect.getsource(router)
    mark_filled_pos = src.find('_ptg.mark_filled(intent.client_tag or "", float(filled_count_fp)')
    canonical_pos = src.find('_mark_canonical_entry_executed(intent, fill_id=f"{_venue_oid}-0")', mark_filled_pos)
    assert mark_filled_pos > 0 and canonical_pos > mark_filled_pos
    segment = src[mark_filled_pos:canonical_pos]
    assert 'if status == "partial_live":' in segment
    assert '_ptg.mark_canceled(intent.client_tag or "")' in segment


def test_working_partial_fill_is_not_terminalized():
    from decimal import Decimal

    from merid.event_venues.kalshi.order_router import _classify_venue_order_status

    assert _classify_venue_order_status(
        "accepted", Decimal("0.40"), Decimal("0.60"), Decimal("1.00"), "GTC"
    ) == "submitted_live"
    assert _classify_venue_order_status(
        "resting", Decimal("0.40"), Decimal("0.60"), Decimal("1.00"), "GTC"
    ) == "resting"


def test_canceled_partial_fill_is_terminal_even_with_remainder_field_present():
    from decimal import Decimal

    from merid.event_venues.kalshi.order_router import _classify_venue_order_status

    assert _classify_venue_order_status(
        "canceled", Decimal("0.40"), Decimal("0.60"), Decimal("1.00"), "GTC"
    ) == "partial_live"


def test_exact_gate_duplicate_does_not_mutate_reused_owner_attempt(tmp_path, monkeypatch):
    """A locally suppressed exact retry is not a new outcome for its owner row.

    Durable order identity intentionally reuses the unresolved attempt for the
    same economic fingerprint.  If post-route cleanup then interpreted the
    no-wire duplicate suppression as that attempt's route outcome, an active
    SUBMITTING/ACKNOWLEDGED order could be degraded or terminalized without
    any venue evidence.
    """
    import json
    import time

    from merid.event_venues.kalshi.order_attempt_store import (
        DEFAULT_DB_PATH,
        OrderAttemptRecord,
        OrderAttemptStore,
    )
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        OrderResult,
        TradingMode,
        _post_route_canonical_idempotency_cleanup,
    )

    store = OrderAttemptStore(str(tmp_path / "attempts.db"))
    monkeypatch.setitem(OrderAttemptStore._instances, DEFAULT_DB_PATH, store)
    now = time.time()
    store.persist_attempt(OrderAttemptRecord(
        order_attempt_id="oa-owner",
        client_order_id="merid_owner",
        decision_id="decision-owner",
        replaces_order_attempt_id=None,
        intent_id="intent-owner",
        client_tag="merid_owner",
        run_id=None,
        process_id=None,
        fingerprint="fp-owner",
        status="SUBMITTING",
        created_at=now,
        updated_at=now,
        payload_json="{}",
    ))

    intent = OrderIntent(
        ticker="KXBTC15M-TEST", side="BUY_YES", action="buy",
        price_cents=50, count=1, client_order_id="merid_owner",
    )
    intent.order_attempt_id = "oa-owner"
    intent._order_attempt_reused = True
    result = OrderResult(
        status="not_submitted",
        mode=TradingMode.LIVE,
        reason="gate:idempotent_duplicate:submitted",
        submission_attempted=False,
        exchange_request_sent=False,
        exchange_ack_received=False,
        submission_certainty="not_submitted",
    )

    _post_route_canonical_idempotency_cleanup(intent, result)

    row = store.get_by_order_attempt_id("oa-owner")
    assert row is not None
    assert row.status == "SUBMITTING"
    assert "route_result_status" not in json.loads(row.payload_json)


def test_fresh_exact_duplicate_attempt_is_terminalized_without_touching_owner(tmp_path, monkeypatch):
    """If exact gate suppression did not reuse the owner row, its own no-wire
    PERSISTED row is terminalized rather than left as a false in-flight attempt.
    """
    import time

    from merid.event_venues.kalshi.order_attempt_store import (
        DEFAULT_DB_PATH,
        OrderAttemptRecord,
        OrderAttemptStore,
    )
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        OrderResult,
        TradingMode,
        _post_route_canonical_idempotency_cleanup,
    )

    store = OrderAttemptStore(str(tmp_path / "attempts.db"))
    monkeypatch.setitem(OrderAttemptStore._instances, DEFAULT_DB_PATH, store)
    now = time.time()
    store.persist_attempt(OrderAttemptRecord(
        order_attempt_id="oa-fresh-duplicate",
        client_order_id="merid_fresh_duplicate",
        decision_id="decision-duplicate",
        replaces_order_attempt_id=None,
        intent_id="intent-duplicate",
        client_tag="merid_fresh_duplicate",
        run_id=None,
        process_id=None,
        fingerprint="fp-duplicate",
        status="PERSISTED",
        created_at=now,
        updated_at=now,
        payload_json="{}",
    ))

    intent = OrderIntent(
        ticker="KXBTC15M-TEST", side="BUY_YES", action="buy",
        price_cents=50, count=1, client_order_id="merid_fresh_duplicate",
    )
    intent.order_attempt_id = "oa-fresh-duplicate"
    intent._order_attempt_reused = False
    result = OrderResult(
        status="not_submitted",
        mode=TradingMode.LIVE,
        reason="gate:duplicate:pending",
        submission_attempted=False,
        exchange_request_sent=False,
        exchange_ack_received=False,
        submission_certainty="not_submitted",
    )

    _post_route_canonical_idempotency_cleanup(intent, result)

    row = store.get_by_order_attempt_id("oa-fresh-duplicate")
    assert row is not None
    assert row.status == "REJECTED"


def test_finalize_order_identity_marks_reused_unresolved_attempt(tmp_path):
    from merid.event_venues.kalshi.order_attempt_store import OrderAttemptStore
    from merid.event_venues.kalshi.order_identity import finalize_order_identity
    from merid.event_venues.kalshi.order_router import OrderIntent

    store = OrderAttemptStore(str(tmp_path / "identity.db"))

    first = OrderIntent(
        ticker="KXBTC15M-TEST", side="BUY_YES", action="buy",
        price_cents=50, count=1, time_in_force="ioc",
    )
    finalize_order_identity(first, store=store)
    assert first._order_attempt_reused is False

    retry = OrderIntent(
        ticker="KXBTC15M-TEST", side="BUY_YES", action="buy",
        price_cents=50, count=1, time_in_force="ioc",
    )
    finalize_order_identity(retry, store=store)

    assert retry.client_order_id == first.client_order_id
    assert retry.order_attempt_id == first.order_attempt_id
    assert retry._order_attempt_reused is True


def test_order_group_terminal_partial_fill_moves_fill_and_releases_dead_residual():
    """Order-group local accounting matrix for fractional terminal partials.

    The filled quantity is matched exposure; the terminal IOC/FOK residual is
    a dead reservation and must decrement used_contracts without inflating
    matched_contracts.  This is the primitive the router uses after classifying
    ``partial_live``.
    """
    from merid.event_venues.kalshi.order_group_manager import OrderGroupState

    state = OrderGroupState(order_group_id="og-test", contracts_limit=10)
    state.record_new_order(1.50)

    state.record_fill(0.40)
    state.release_reservation(1.10)

    assert state.used_contracts == 0
    assert state.matched_contracts == 0.40


def test_router_releases_terminal_partial_order_group_residual_source_guard():
    """Regression guard: terminal partials must not leave dead og reservations."""
    import inspect

    import merid.event_venues.kalshi.order_router as router

    src = inspect.getsource(router)
    assert '_og_manager.record_fill(intent.order_group_id, float(filled_count_fp))' in src
    assert 'if status == "partial_live":' in src
    assert 'requested_count_fp - filled_count_fp' in src
    assert '_og_manager.release_reservation(\n                            intent.order_group_id, float(_dead_residual_fp)' in src


def test_resting_registration_uses_total_quantity_and_initial_fill_source_guard():
    """A partial-at-create resting order must not mix residual and cumulative bases."""
    import inspect

    import merid.event_venues.kalshi.order_router as router

    src = inspect.getsource(router)
    assert "original_size=float(requested_count_fp)" in src
    assert "remaining_size=float(remaining_count_fp)" in src
    assert "filled_size=float(filled_count_fp)" in src


class TestApplyReconciledTerminalOrder:
    def _patch_reconcile_dependencies(self, monkeypatch):
        import merid.event_venues.kalshi.order_router as router
        import merid.event_venues.kalshi.order_gate as order_gate
        import merid.event_venues.kalshi.fills_ledger as fills_ledger_module
        import merid.event_venues.kalshi.position_cache as position_cache_module

        attempts = []
        gate_calls = {"filled": [], "canceled": [], "rejected": [], "live": []}

        class _FakeStore:
            def mark_live(self, coid, order_id):
                gate_calls["live"].append((coid, order_id))

        class _FakeGate:
            store = _FakeStore()

            def mark_filled(self, coid, filled_count, fill_id=None, filled_qty_cc=None):
                gate_calls["filled"].append((coid, filled_count, fill_id, filled_qty_cc))

            def mark_canceled(self, coid):
                gate_calls["canceled"].append(coid)

            def mark_rejected(self, coid, reason=""):
                gate_calls["rejected"].append((coid, reason))

        class _FakeLedger:
            def record_pending_order(self, **kwargs):
                pass

        class _FakeCache:
            def register_order_id_mapping(self, *args):
                pass

        monkeypatch.setattr(router, "_mark_attempt_status", lambda intent, status: attempts.append(status))
        monkeypatch.setattr(order_gate, "get_pre_trade_gate", lambda: _FakeGate())
        monkeypatch.setattr(fills_ledger_module, "get_fills_ledger", lambda: _FakeLedger())
        monkeypatch.setattr(position_cache_module, "get_position_cache", lambda: _FakeCache())
        return attempts, gate_calls

    def test_terminal_partial_duplicate_reconciliation_preserves_fill_and_cancels_residual(self, monkeypatch):
        from types import SimpleNamespace
        from merid.event_venues.kalshi.order_router import OrderIntent, _apply_reconciled_order
        from merid.prediction.trading_mode import TradingMode

        attempts, gate_calls = self._patch_reconcile_dependencies(monkeypatch)
        intent = OrderIntent(
            ticker="KXBTC15M-TEST", side="BUY_NO", action="buy",
            price_cents=67, count=1.5, count_fp=Decimal("1.5"),
            client_order_id="wire-coid", client_tag="gate-coid",
        )
        order = SimpleNamespace(
            order_id="venue-order-partial",
            client_order_id="wire-coid",
            status="canceled",
            size=Decimal("1.5"),
            filled_size=Decimal("0.4"),
            remaining_size=Decimal("1.1"),
            price_cents=67,
        )

        result = _apply_reconciled_order(order, intent, TradingMode.LIVE, 12.0)

        assert result is not None
        assert result.status == "partial_live"
        assert result.is_terminal
        assert result.has_execution
        assert attempts == ["FILLED"]
        assert gate_calls["filled"] == [("gate-coid", 0.4, None, 40)]
        assert gate_calls["canceled"] == ["gate-coid"]
        assert gate_calls["rejected"] == []

    def test_terminal_zero_duplicate_reconciliation_is_canceled_not_rejected(self, monkeypatch):
        from types import SimpleNamespace
        from merid.event_venues.kalshi.order_router import OrderIntent, _apply_reconciled_order
        from merid.prediction.trading_mode import TradingMode

        attempts, gate_calls = self._patch_reconcile_dependencies(monkeypatch)
        intent = OrderIntent(
            ticker="KXBTC15M-TEST", side="BUY_NO", action="buy",
            price_cents=96, count=1.0, count_fp=Decimal("1"),
            client_order_id="wire-coid", client_tag="gate-coid",
        )
        order = SimpleNamespace(
            order_id="venue-order-zero",
            client_order_id="wire-coid",
            status="canceled",
            size=Decimal("1"),
            filled_size=Decimal("0"),
            remaining_size=Decimal("0"),
            price_cents=96,
        )

        result = _apply_reconciled_order(order, intent, TradingMode.LIVE, 12.0)

        assert result is not None
        assert result.status == "canceled"
        assert result.is_terminal
        assert not result.has_execution
        assert attempts == ["CANCELED"]
        assert gate_calls["filled"] == []
        assert gate_calls["canceled"] == ["gate-coid"]
        assert gate_calls["rejected"] == []


def test_global_allocator_late_terminal_event_cannot_clear_newer_pending_order():
    """Pending state is asset-keyed; terminal events must prove order ownership."""
    from merid.risk.profiles.global_allocator import GlobalAllocator

    allocator = GlobalAllocator(venue_cap_usd=10.0)
    allocator.record_order_submitted("BTC", "venue-old", 0.50, client_order_id="wire-old")
    allocator.record_order_submitted("BTC", "venue-new", 0.60, client_order_id="wire-new")

    allocator.record_order_rejected("BTC", "venue-old")
    assert allocator._pending_orders["BTC"] == "venue-new"

    # Position-cache ingestion may know only the wire client order id.  It is
    # an alias of the same pending venue order and is allowed to clear it.
    allocator.record_order_filled("BTC", "wire-new", 0.60)
    assert "BTC" not in allocator._pending_orders


def test_global_allocator_unknown_terminal_identity_fails_closed():
    from merid.risk.profiles.global_allocator import GlobalAllocator

    allocator = GlobalAllocator(venue_cap_usd=10.0)
    allocator.record_order_submitted("BTC", "venue-new", 0.60, client_order_id="wire-new")

    allocator.record_order_rejected("BTC", "unknown")
    assert allocator._pending_orders["BTC"] == "venue-new"


def test_working_partial_retains_full_slot_reservation_source_guard():
    import inspect
    import merid.event_venues.kalshi.order_router as router_module

    src = inspect.getsource(router_module._route_live_impl)
    assert "_execution_quantity_final" in src
    assert 'status in ("filled_live", "partial_live")' in src
    assert "working partial retains full reservation" in src
    update_pos = src.find("slot_allocator.update_slot_fill_price(")
    final_pos = src.find("_execution_quantity_final")
    assert final_pos > 0
    assert update_pos > final_pos


def test_router_risk_sizing_recomputes_fee_at_final_held_outcome_price(monkeypatch):
    """Cross-leg entries size and fee at the acquired outcome's complement cost."""
    import merid.prediction.unified_sizing as unified_sizing
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _apply_risk_based_order_sizing,
    )

    captured = {}

    def fake_fee(price_cents, role):
        captured["fee_price_cents"] = price_cents
        captured["fee_role"] = role
        return 0.175

    def fake_compute_order_size(**kwargs):
        captured["price_cents"] = kwargs.get("price_cents")
        captured["side"] = kwargs.get("side")
        captured["estimated_fee_cents"] = kwargs.get("estimated_fee_cents")
        captured["liquidity_role"] = kwargs.get("liquidity_role")
        return 1.0, Decimal("0.10"), {"reason": "ok"}

    monkeypatch.setattr(unified_sizing, "compute_fee_cents", fake_fee)
    monkeypatch.setattr(unified_sizing, "compute_order_size", fake_compute_order_size)

    intent = OrderIntent(
        ticker="KXBTC15M-HELDPRICE", side="SELL_YES", action="sell",
        entry_or_exit="entry", price_cents=90, count=1.0,
        count_fp=Decimal("1.0"), post_only=False, aggressiveness=1.0,
        time_in_force="ioc",
    )

    sized = _apply_risk_based_order_sizing(intent, bankroll_usd=Decimal("10"))

    assert sized == Decimal("1.0")
    # SELL_YES at a 90c YES price acquires long NO at 10c.  Both the local
    # fee recomputation and unified sizing must use that held-outcome cost.
    assert captured["fee_price_cents"] == pytest.approx(10.0)
    assert captured["price_cents"] == pytest.approx(10.0)
    assert captured["side"] == "no"
    assert captured["estimated_fee_cents"] == pytest.approx(0.175)
    assert captured["fee_role"] == captured["liquidity_role"] == "taker"


def test_router_sizing_distinguishes_traded_and_held_outcome_sides():
    """Traded-leg depth logic and inventory-risk logic must not share side space."""
    from merid.event_venues.kalshi.order_router import (
        _held_outcome_side_for_sizing,
        _outcome_side_for_sizing,
    )

    assert _outcome_side_for_sizing("BUY_NO") == "no"
    assert _outcome_side_for_sizing("SELL_NO") == "no"
    assert _outcome_side_for_sizing("BUY_YES") == "yes"
    assert _outcome_side_for_sizing("SELL_YES") == "yes"
    assert _outcome_side_for_sizing("no") == "no"

    assert _held_outcome_side_for_sizing("BUY_NO", "buy") == "no"
    assert _held_outcome_side_for_sizing("SELL_NO", "sell") == "yes"
    assert _held_outcome_side_for_sizing("BUY_YES", "buy") == "yes"
    assert _held_outcome_side_for_sizing("SELL_YES", "sell") == "no"
    assert _held_outcome_side_for_sizing("no", "buy") == "no"


def test_exit_fills_do_not_mutate_entry_slot_to_exit_quantity_source_guard():
    """Partial exits must not make fixed-exposure exposure equal the exit size.

    A 1ct exit from a 3ct position leaves 2ct exposed.  If the router writes
    the exit fill quantity into the entry slot, capacity is overstated and a
    new entry can over-allocate.  Slot resizing is owned by position_cache
    after the residual position is known.
    """
    import inspect
    import merid.event_venues.kalshi.order_router as router_module

    src = inspect.getsource(router_module._route_live_impl)
    assert 'if _filled_quantity_cc > 0 and not _is_exit:' in src
    assert 'exit fill leaves entry slot unchanged in router' in src
    assert 'position_cache after the position ledger is' in src


def test_order_group_debit_happens_after_final_presubmit_quantity_mutation_source_guard():
    """The optimistic order-group debit must reserve the final wire quantity.

    pinned_fav taker enforcement can lower ``intent.count_fp`` immediately before
    submission.  If the group debit happens at its legacy pre-repricing location,
    the unused difference remains in ``used_contracts`` forever (and every
    pre-submit rejection before the wire leaks the whole reservation).
    """
    import inspect

    import merid.event_venues.kalshi.order_router as router

    src = inspect.getsource(router)
    pf_mutation = src.index("_pf_taker_enforce_record()")
    og_check = src.index("# ── Order Group Risk Check")
    claim = src.index('if not _mark_attempt_status(intent, "SUBMITTING")')
    send = src.index("placed_res = await port.create_order(create_request)")

    assert pf_mutation < og_check < claim < send
    claim_fail_end = src.index("placed_res = None", claim)
    claim_fail_block = src[claim:claim_fail_end]
    assert "release_reservation" in claim_fail_block


def test_order_group_debit_has_no_presubmit_return_leak_source_guard():
    """No synchronous pre-submit rejection may sit between debit and wire send."""
    import inspect

    import merid.event_venues.kalshi.order_router as router

    src = inspect.getsource(router)
    og_debit = src.index("_og_manager.record_new_order(intent.order_group_id, intent.count)")
    send = src.index("placed_res = await port.create_order(create_request)")
    between = src[og_debit:send]

    assert "_pf_taker_enforce_plan" not in between
    assert "return OrderResult" not in between.replace(
        'return OrderResult(\n                status="submission_unknown"', ""
    )


def test_pf_taker_wire_enforcement_is_role_and_fee_truthful():
    """Pinned-fav taker enforcement must mutate every wire-economics field.

    The enforcement path replaces a resting maker order with an IOC taker at a
    new price/count immediately before send.  Leaving liquidity_role/post_only/
    estimated_fee_cents at the maker plan makes downstream fee accounting and
    durable wire telemetry describe an order that was never sent.
    """
    import merid.event_venues.kalshi.order_router as router
    from merid.event_venues.kalshi.order_router import OrderIntent
    from merid.event_venues.kalshi.parabolic_fees import kalshi_fee_cents_exact

    intent = OrderIntent(
        ticker="KXBTC15M-TEST", side="yes", action="buy",
        price_cents=94, count=3.0, count_fp=Decimal("3.0"),
        liquidity_role="maker", execution_mode="maker", fee_type="maker",
        post_only=True, aggressiveness=0.0, order_type="limit", time_in_force="gtc",
    )
    plan = {"taker_price_cents": 96, "enforce_count": 1.25}

    router._apply_pf_taker_wire_enforcement(intent, plan)

    assert intent.price_cents == 96
    assert intent.count_fp == Decimal("1.25")
    assert intent.count == 1.25
    assert intent.liquidity_role == "taker"
    assert intent.execution_mode == "taker"
    assert intent.fee_type == "taker"
    assert intent.post_only is False
    assert intent.aggressiveness == 1.0
    assert intent.time_in_force == "ioc"
    assert intent.self_trade_prevention_type == "taker_at_cross"
    expected_fee = kalshi_fee_cents_exact(Decimal("0.96"), Decimal("1.25"), "taker")
    assert Decimal(str(intent.estimated_fee_cents)) == expected_fee
    assert router._resolve_execution_mode(intent) == "taker"


def test_final_wire_fee_refresh_called_after_late_count_mutations_source_guard():
    """Both late count mutation paths must refresh total-order fee telemetry."""
    import inspect
    import merid.event_venues.kalshi.order_router as router

    src = inspect.getsource(router._route_live_impl)
    stake_clip = src.index("intent.count_fp = _clipped_fp")
    pf_apply = src.index("_apply_pf_taker_wire_enforcement(intent, _pf_taker_plan)")
    og_debit = src.index("_og_manager.record_new_order(intent.order_group_id, intent.count)")

    assert src.index("_refresh_wire_fee_estimate(intent)", stake_clip) < pf_apply
    assert pf_apply < og_debit


def test_fractional_fill_markout_quantity_is_exact_and_nonzero():
    """Sub-1ct fills must still participate in markout execution-quality data."""
    from merid.event_venues.kalshi.order_router import _executed_markout_qty_contracts

    assert _executed_markout_qty_contracts(0, 75) == pytest.approx(0.75)
    assert _executed_markout_qty_contracts(1, 150) == pytest.approx(1.5)


@pytest.mark.asyncio
async def test_markout_pnl_preserves_fractional_quantity(monkeypatch):
    """A 0.75ct fill moving 2c should record 1.5c, not rounded whole cents."""
    import asyncio
    from merid.event_venues.kalshi.order_router import _schedule_markouts

    class _State:
        best_bid_cents = 51
        best_ask_cents = 53

    class _Store:
        def get(self, ticker):
            return _State()

    captured = []

    class _Ledger:
        def record_markout(self, decision_id, markout):
            captured.append(markout)

    import merid.event_venues.kalshi.market_state as market_state

    monkeypatch.setattr(
        market_state,
        "get_kalshi_market_state_store",
        lambda: _Store(),
    )
    monkeypatch.setattr(
        "merid.execution.order_decision_ledger.get_order_decision_ledger",
        lambda: _Ledger(),
    )
    monkeypatch.setenv("MERID_ENABLE_MARKOUTS", "1")

    _schedule_markouts(
        decision_id="decision-frac",
        ticker="KXBTC15M-TEST",
        side="yes",
        action="buy",
        fill_price_cents=50,
        qty_contracts=0.75,
        horizons=(0,),
    )
    await asyncio.sleep(0.02)

    assert captured, "fractional fill did not schedule a markout"
    assert captured[0].pnl_cents == pytest.approx(1.5)


def test_late_wire_slot_revalidation_updates_and_rejects_atomically(monkeypatch):
    """Router helper must validate final wire economics against the fixed cap."""
    from merid.risk import global_slot_allocator as gsa
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _revalidate_allocated_slot_reservation,
    )

    monkeypatch.setattr(gsa, "_get_resolved_or_default", lambda: None)
    # This test exercises reservation arithmetic, not the conservative
    # pre-resolution $2.50 ceiling; pin the allocator lookup directly.
    monkeypatch.setattr(gsa, "get_fixed_exposure_cap_usd", lambda: 3.0)
    monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "3.0")
    monkeypatch.setenv("MERID_MAX_EXPOSURE_USD", "3.0")
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MIN_ENTRY_CENTS", 25)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_ENTRY_CENTS", 99)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_CONTRACTS_PER_ORDER", 11)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_POSITIONS_PER_ASSET", 1)
    gsa.reset_global_slot_allocator()
    allocator = gsa.get_global_slot_allocator()
    allocated, reason, slot_id = allocator.request_allocation(gsa.AllocationRequest(
        agent_id="BTC_15M", asset="BTC", ticker="KXBTC15M-LATEWIRE",
        entry_price_cents=80, edge_pct=5.0, spread_cents=1, count=3.0,
    ))
    assert allocated, reason

    intent = OrderIntent(
        ticker="KXBTC15M-LATEWIRE", side="yes", action="buy",
        price_cents=80, count=3.0, count_fp=Decimal("3.0"),
    )
    intent._allocated_slot_id = slot_id

    assert _revalidate_allocated_slot_reservation(
        intent, price_cents=90, count_fp=Decimal("3.0")
    ) is None
    assert allocator.get_total_exposure() == pytest.approx(2.7)

    reject = _revalidate_allocated_slot_reservation(
        intent, price_cents=99, count_fp=Decimal("3.5")
    )
    assert reject is not None and "slot_reservation_revalidation_failed" in reject
    assert allocator.get_total_exposure() == pytest.approx(2.7)
    gsa.reset_global_slot_allocator()


def test_late_wire_revalidation_enforces_loss_budget_and_complement_cost(monkeypatch):
    """Final wire economics, not admission economics, bind the 50c loss budget."""
    from merid.risk import global_slot_allocator as gsa
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _entry_held_outcome_price_cents,
        _revalidate_allocated_slot_reservation,
    )

    monkeypatch.setattr(gsa, "_get_resolved_or_default", lambda: None)
    monkeypatch.setattr(gsa, "get_fixed_exposure_cap_usd", lambda: 3.0)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MIN_ENTRY_CENTS", 25)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_ENTRY_CENTS", 99)
    monkeypatch.setenv("MERID_RISK_SCALED_SIZING_ENABLED", "1")
    monkeypatch.setenv("MERID_PER_TRADE_LOSS_BUDGET_CENTS", "50")
    gsa.reset_global_slot_allocator()
    allocator = gsa.get_global_slot_allocator()
    allocated, reason, slot_id = allocator.request_allocation(gsa.AllocationRequest(
        agent_id="BTC_15M", asset="BTC", ticker="KXBTC15M-LATEWIRE-RISK",
        entry_price_cents=80, edge_pct=5.0, spread_cents=1, count=0.55,
        decision_lane="canary_taker",
    ))
    assert allocated, reason

    intent = OrderIntent(
        ticker="KXBTC15M-LATEWIRE-RISK", side="yes", action="buy",
        price_cents=80, count=0.55, count_fp=Decimal("0.55"),
    )
    intent._allocated_slot_id = slot_id

    # 90c+taker fee still fits at 0.55ct; 94c+taker fee does not.  The failed
    # mutation must leave the prior valid reservation untouched.
    assert _revalidate_allocated_slot_reservation(
        intent, price_cents=90, liquidity_role="taker"
    ) is None
    assert allocator.get_total_exposure() == pytest.approx(0.495)
    reject = _revalidate_allocated_slot_reservation(
        intent, price_cents=94, liquidity_role="taker"
    )
    assert reject is not None and "per_trade_loss_budget_after_wire_mutation" in reject
    assert allocator.get_total_exposure() == pytest.approx(0.495)

    # A cross-leg SELL_YES entry acquires long NO at the complement price.  The
    # slot must reserve the 10c NO cost, not the 90c traded YES price.
    monkeypatch.setenv("MERID_RISK_SCALED_SIZING_ENABLED", "0")
    cross_intent = OrderIntent(
        ticker="KXBTC15M-LATEWIRE-RISK", side="SELL_YES", action="sell",
        price_cents=90, count=1.0, count_fp=Decimal("1.0"),
    )
    cross_intent._allocated_slot_id = slot_id
    assert _entry_held_outcome_price_cents(cross_intent, 90) == pytest.approx(10.0)
    assert _revalidate_allocated_slot_reservation(
        cross_intent, price_cents=90, liquidity_role="taker"
    ) is None
    assert allocator.get_total_exposure() == pytest.approx(0.10)
    gsa.reset_global_slot_allocator()


def test_late_wire_slot_revalidation_ordering_source_guard():
    """Conversion/enforcement must revalidate before building or sending wire."""
    import inspect
    import merid.event_venues.kalshi.order_router as router

    src = inspect.getsource(router)
    conversion_validate = src.index('"[MAKER->TAKER-SLOT-VETO]')
    conversion_req = src.index("_conv_req = _build_create_order_request(")
    conversion_send = src.index("placed_res = await _dispatch_retry_request(port, _conv_req)")
    assert conversion_validate < conversion_req < conversion_send

    pf_validate = src.index("_slot_reject = _revalidate_allocated_slot_reservation(\n                        intent,\n                        price_cents=_tk_px")
    pf_mutate = src.index("_apply_pf_taker_wire_enforcement(intent, _pf_taker_plan)", pf_validate)
    pf_req = src.index("create_request = _build_create_order_request(", pf_mutate)
    assert pf_validate < pf_mutate < pf_req

    # Revalidation must use the actual final wire price, not merely the
    # mutated intent price; market-band conversion can separate those fields.
    assert "price_cents=_conv_final_px" in src
    assert src.count("price_cents=float(final_price_cents),") >= 2


def test_router_risk_sizing_uses_effective_marketable_role_not_stale_labels(monkeypatch):
    """A marketable IOC with stale maker labels must size/charge as taker."""
    import merid.prediction.unified_sizing as unified_sizing
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _apply_risk_based_order_sizing,
    )

    captured = {}

    def fake_fee(price_cents, role):
        captured["fee_role"] = role
        return 0.63

    def fake_compute_order_size(**kwargs):
        captured["liquidity_role"] = kwargs.get("liquidity_role")
        captured["estimated_fee_cents"] = kwargs.get("estimated_fee_cents")
        return 1.0, Decimal("0.90"), {"reason": "ok"}

    monkeypatch.setattr(unified_sizing, "compute_fee_cents", fake_fee)
    monkeypatch.setattr(unified_sizing, "compute_order_size", fake_compute_order_size)

    intent = OrderIntent(
        ticker="KXBTC15M-ROLE", side="yes", action="buy",
        price_cents=90, count=1.0, count_fp=Decimal("1.0"),
        execution_mode="maker", liquidity_role="maker",
        expected_role="maker", fee_type="maker",
        post_only=False, aggressiveness=1.0, time_in_force="ioc",
        model_prob=0.98,
    )

    sized = _apply_risk_based_order_sizing(intent, bankroll_usd=Decimal("10"))

    assert sized == Decimal("1.0")
    assert captured["fee_role"] == "taker"
    assert captured["liquidity_role"] == "taker"
    assert captured["estimated_fee_cents"] == 0.63


def test_create_order_request_floors_wire_quantity_to_centi_contract_grid():
    """The exact centi-grid quantity must be the quantity serialized to venue."""
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _build_create_order_request,
    )

    intent = OrderIntent(
        ticker="KXBTC15M-CENTI", side="yes", action="buy",
        price_cents=50, count=1.234, count_fp=Decimal("1.234"),
        client_order_id="coid-centi-grid", source="agent_grid",
        time_in_force="ioc", aggressiveness=1.0, post_only=False,
    )

    req = _build_create_order_request(
        intent,
        ticker=intent.ticker,
        exchange_index=2,
        final_price_cents=50,
        effective_order_type="limit",
        effective_tif="IOC",
        expiration_ts=None,
        post_only=False,
    )

    assert req.size == Decimal("1.23")
    assert intent.count_fp == Decimal("1.23")
    assert intent.count == 1.23
    assert req.metadata["count_fp"] == "1.23"


def test_order_intent_count_fp_is_centi_grid_at_construction():
    """Canonical executable quantity must enter the router already grid-aligned."""
    from merid.event_venues.kalshi.order_router import OrderIntent

    intent = OrderIntent(
        ticker="KXBTC15M-GRID", price_cents=50,
        count=1.234, count_fp=Decimal("1.234"),
    )
    assert intent.count_fp == Decimal("1.23")
    assert intent.count == 1.23


def test_retry_wire_attempt_mutates_logical_intent_to_replacement_semantics(tmp_path):
    """Maker→taker replacement telemetry must not retain the stale maker/GTC intent."""
    import time
    from types import SimpleNamespace

    from merid.event_venues.kalshi.order_attempt_store import (
        DEFAULT_DB_PATH,
        OrderAttemptRecord,
        OrderAttemptStore,
    )
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _prepare_retry_wire_attempt,
    )

    store = OrderAttemptStore(str(tmp_path / "order_attempts.db"))
    now = time.time()
    store.persist_attempt(OrderAttemptRecord(
        order_attempt_id="oa-parent-retry",
        client_order_id="coid-parent-retry",
        decision_id="decision-test", replaces_order_attempt_id=None,
        intent_id="intent-test", client_tag="gate-coid-test",
        run_id="run-test", process_id="pid-test", fingerprint="fingerprint-test",
        status="SUBMITTING", created_at=now, updated_at=now, payload_json="{}",
    ))
    sentinel = object()
    old_instance = OrderAttemptStore._instances.get(DEFAULT_DB_PATH, sentinel)
    OrderAttemptStore._instances[DEFAULT_DB_PATH] = store
    try:
        intent = OrderIntent(
            ticker="KXBTC15M-RETRY", side="yes", action="buy",
            price_cents=94, count=1.0, count_fp=Decimal("1.0"),
            client_order_id="coid-parent-retry", order_attempt_id="oa-parent-retry",
            time_in_force="gtc", post_only=True, aggressiveness=0.0,
            execution_mode="maker", liquidity_role="maker", expected_role="maker", fee_type="maker",
        )
        request = SimpleNamespace(
            time_in_force="IOC", post_only=False, metadata={},
            client_order_id="coid-parent-retry", idempotency_key="coid-parent-retry",
        )
        response = SimpleNamespace(
            success=False, submission_certainty="rejected", error="post only cross",
        )

        replacement_coid = _prepare_retry_wire_attempt(intent, request, response, "maker_to_taker")

        assert replacement_coid != "coid-parent-retry"
        assert intent.time_in_force == "IOC"
        assert intent.post_only is False
        assert intent.execution_mode == "taker"
        assert intent.liquidity_role == "taker"
        assert intent.expected_role == "taker"
        assert intent.fee_type == "taker"
    finally:
        if old_instance is sentinel:
            OrderAttemptStore._instances.pop(DEFAULT_DB_PATH, None)
        else:
            OrderAttemptStore._instances[DEFAULT_DB_PATH] = old_instance


def test_client_format_count_fp_floors_subcenti_dust_never_rounds_up():
    from merid.event_venues.kalshi.client import _format_count_fp

    assert _format_count_fp(Decimal("1.239")) == "1.23"
    assert _format_count_fp(Decimal("1.231")) == "1.23"
    assert _format_count_fp(Decimal("0.019")) == "0.01"


class TestPreSendDuplicateMarkerRollback:
    """Optimistic duplicate tracking must not survive a pre-send rejection."""

    def _intent(self):
        from merid.event_venues.kalshi.order_router import OrderIntent

        return OrderIntent(
            ticker="KXBTC15M-DUP-ROLLBACK",
            side="yes",
            action="buy",
            price_cents=50,
            count=1.0,
        )

    def test_unrecord_only_removes_owned_marker(self, monkeypatch):
        import merid.event_venues.kalshi.order_router as router

        first = self._intent()
        second = self._intent()
        times = iter((1000.0, 1001.0))
        monkeypatch.setattr(router, "replay_time", lambda: next(times))
        router._duplicate_order_tracker.clear()
        try:
            first_key_ts = router._record_order_placed(first)
            second_key_ts = router._record_order_placed(second)
            first._duplicate_order_placed_key_ts = first_key_ts
            second._duplicate_order_placed_key_ts = second_key_ts

            # The older intent must not delete the newer identical marker.
            router._unrecord_order_placed(first)
            assert router._duplicate_order_tracker.get(second_key_ts[0]) == second_key_ts[1]

            # The owning intent removes exactly its own marker.
            router._unrecord_order_placed(second)
            assert second_key_ts[0] not in router._duplicate_order_tracker
        finally:
            router._duplicate_order_tracker.clear()

    def test_release_gate_record_rolls_back_pre_send_marker(self, monkeypatch):
        import merid.event_venues.kalshi.order_router as router

        intent = self._intent()
        monkeypatch.setattr(router, "replay_time", lambda: 1000.0)
        router._duplicate_order_tracker.clear()
        key_ts = router._record_order_placed(intent)
        intent._duplicate_order_placed_key_ts = key_ts

        class _Gate:
            def mark_rejected(self, client_order_id, reason=""):
                return None

            def mark_canceled(self, client_order_id):
                return None

        monkeypatch.setattr(router, "_release_allocated_slot", lambda _intent: None)
        monkeypatch.setattr(router, "_release_canonical_entry_idempotency", lambda _intent: None)
        import merid.event_venues.kalshi.order_gate as order_gate
        monkeypatch.setattr(order_gate, "get_pre_trade_gate", lambda: _Gate())
        try:
            router._release_gate_record(intent, "test_pre_send_reject")
            assert key_ts[0] not in router._duplicate_order_tracker
        finally:
            router._duplicate_order_tracker.clear()


def test_post_allocation_pre_send_rejections_release_gate_and_slot():
    """Every post-allocation no-wire rejection must terminalize local state.

    The fixed-exposure slot is intentionally reserved before submission to close
    the concurrent-entry race.  That makes cleanup mandatory on every later
    pre-send veto; otherwise one rejected candidate leaks cap and gate state for
    the remainder of the process/market.
    """
    import inspect

    import merid.event_venues.kalshi.order_router as router

    source = inspect.getsource(router._route_live_impl)
    reasons = [
        "router_invariant_fail:invalid_p_hat_",
        "router_invariant_fail:p_hat_below_",
        "router_invariant_fail:invalid_confidence",
        "router_invariant_fail:untrusted_confidence_source",
        "router_invariant_fail:invalid_settlement_reference",
        "router_invariant_fail:reserved_default_confidence_0_95",
        "router_invariant_fail:edge_below_threshold_",
    ]
    for reason in reasons:
        pos = source.index(reason)
        nearby = source[max(0, pos - 500):pos]
        assert "_release_gate_record" in nearby, reason

    divergence_pos = source.index("return divergence_rejection")
    assert "_release_gate_record" in source[max(0, divergence_pos - 500):divergence_pos]

    denial_pos = source.rindex('return OrderResult(status="rejected", mode=mode, reason=denial')
    assert "_release_gate_record" in source[max(0, denial_pos - 300):denial_pos]


@pytest.mark.asyncio
async def test_route_live_wrapper_enforces_rejection_cleanup_invariant(monkeypatch):
    """The wrapper is the final cleanup owner for every no-execution rejection."""
    import merid.event_venues.kalshi.order_router as router
    from merid.event_venues.kalshi.order_router import OrderIntent, OrderResult
    from merid.prediction.trading_mode import TradingMode

    intent = OrderIntent(ticker="KXBTC15M-WRAP", side="yes", action="buy", price_cents=50, count=1.0)
    calls = []

    async def _fake_impl(*args, **kwargs):
        return OrderResult(status="rejected", mode=TradingMode.LIVE, reason="test_reject")

    def _fake_release(rel_intent, reason="", terminal_state="rejected"):
        calls.append((rel_intent is intent, reason, terminal_state))

    monkeypatch.setattr(router, "_route_live_impl", _fake_impl)
    monkeypatch.setattr(router, "_release_gate_record", _fake_release)
    result = await router._route_live(intent, TradingMode.LIVE, 0.0)
    assert result.status == "rejected"
    assert calls == [(True, "test_reject", "rejected")]


@pytest.mark.asyncio
async def test_route_live_wrapper_preserves_non_rejection_lifecycle(monkeypatch):
    """Resting/unknown outcomes own their exposure and must not be auto-released."""
    import merid.event_venues.kalshi.order_router as router
    from merid.event_venues.kalshi.order_router import OrderIntent, OrderResult
    from merid.prediction.trading_mode import TradingMode

    intent = OrderIntent(ticker="KXBTC15M-WRAP", side="yes", action="buy", price_cents=50, count=1.0)
    calls = []

    async def _fake_impl(*args, **kwargs):
        return OrderResult(status="submission_unknown", mode=TradingMode.LIVE, reason="ack_lost")

    monkeypatch.setattr(router, "_route_live_impl", _fake_impl)
    monkeypatch.setattr(router, "_release_gate_record", lambda *args, **kwargs: calls.append(args))
    result = await router._route_live(intent, TradingMode.LIVE, 0.0)
    assert result.status == "submission_unknown"
    assert calls == []


def test_post_gate_shared_guard_rejections_release_local_lifecycle_source_guard():
    """Shared-guard vetoes happen after gate insertion and before _route_live."""
    import inspect

    import merid.event_venues.kalshi.order_router as router

    src = inspect.getsource(router._run_shared_risk_guard_and_dedup)
    for reason in (
        "unified_risk_manager:",
        "net_edge_non_positive:",
        "net_edge_insufficient:",
    ):
        pos = src.index(reason)
        assert "_release_gate_record" in src[max(0, pos - 500):pos + 500]

    scaled_src = inspect.getsource(router._execute_scaled_order)
    pos = scaled_src.index("scaled_live_execution_not_validated")
    assert "_release_gate_record" in scaled_src[max(0, pos - 300):pos + 300]


def test_terminal_fill_slot_update_preserves_exact_weighted_cost_source_guard():
    """Router must pass exact decimal execution cost into slot accounting."""
    import inspect

    import merid.event_venues.kalshi.order_router as router

    src = inspect.getsource(router._route_live_impl)
    assert "_exact_entry_execution_price_cost_usd(" in src
    assert "exact_cost_usd=exact_cost_usd" in src


def test_exact_entry_execution_cost_uses_held_outcome_for_cross_entries():
    """YES-space average fill prices must be complemented for long-NO entries."""
    from decimal import Decimal

    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _exact_entry_execution_price_cost_usd,
    )

    cases = [
        ("BUY_YES", "0.4123", "0.4123"),
        ("BUY_NO", "0.145", "0.855"),
        ("SELL_YES", "0.59", "0.41"),
        ("SELL_NO", "0.35", "0.35"),
    ]
    for side, yes_space, expected_held in cases:
        intent = OrderIntent(
            ticker="KXBTC15M-EXACT", side=side, action="buy",
            price_cents=50, count=1.0,
        )
        price, cost = _exact_entry_execution_price_cost_usd(
            intent,
            {"average_fill_price": yes_space},
            Decimal("1.50"),
        )
        assert price == Decimal(expected_held)
        assert cost == Decimal("1.50") * Decimal(expected_held)


def test_terminal_no_fill_allocator_clear_includes_wire_alias_source_guard():
    """A missing venue id must not strand the just-registered pending marker."""
    import inspect

    import merid.event_venues.kalshi.order_router as router

    src = inspect.getsource(router._route_live_impl)
    pos = src.index("[GLOBAL-ALLOCATOR-NOTIFY] terminal no-fill")
    block = src[max(0, pos - 1200):pos + 300]
    assert "_terminal_wire_coid" in block
    assert "for _terminal_identity in dict.fromkeys" in block
    assert "allocator.record_order_rejected(asset, _terminal_identity)" in block


def test_aggregate_positions_by_side_counts_positive_canonical_no_inventory():
    """Canonical NO positions use positive contracts; the NO cap must see them."""
    from types import SimpleNamespace
    from merid.event_venues.kalshi.order_router import _aggregate_positions_by_side

    yes_total, no_total = _aggregate_positions_by_side([
        SimpleNamespace(side="no", contracts=Decimal("1.50")),
        SimpleNamespace(side="no", contracts=Decimal("-0.25")),
        SimpleNamespace(side="yes", contracts=Decimal("0.75")),
        SimpleNamespace(side="no", contracts=Decimal("0")),
    ])

    assert no_total == Decimal("1.75")
    assert yes_total == Decimal("0.75")


def test_filter_positions_live_for_risk_excludes_expired_rows(monkeypatch):
    """Expired cache rows must not consume next-window per-side capacity."""
    from types import SimpleNamespace
    import merid.event_venues.kalshi.market_filter as market_filter
    import merid.event_venues.kalshi.order_router as router

    expiry_by_ticker = {
        "EXPIRED": 900.0,
        "LIVE": 1100.0,
        "UNPARSEABLE": 0.0,
    }
    monkeypatch.setattr(
        market_filter,
        "parse_expiry_from_ticker",
        lambda ticker: expiry_by_ticker[ticker],
    )
    monkeypatch.setattr(router._time, "time", lambda: 1000.0)
    monkeypatch.setenv("MERID_SLOT_EXPIRY_BUFFER_SECONDS", "15")

    rows = [
        SimpleNamespace(market_id="EXPIRED", contracts=Decimal("1")),
        SimpleNamespace(market_id="LIVE", contracts=Decimal("1")),
        SimpleNamespace(market_id="UNPARSEABLE", contracts=Decimal("1")),
    ]

    assert [p.market_id for p in router._filter_positions_live_for_risk(rows)] == [
        "LIVE",
        "UNPARSEABLE",
    ]


def test_order_attempt_payload_preserves_final_wire_economics_not_candidate_values(tmp_path, monkeypatch):
    """Durable attempts must describe the dispatched request after reprice/TIF mutation."""
    import json
    import time

    from merid.event_venues.kalshi.order_attempt_store import (
        DEFAULT_DB_PATH,
        OrderAttemptRecord,
        OrderAttemptStore,
    )
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        OrderResult,
        TradingMode,
        _build_create_order_request,
        _post_route_canonical_idempotency_cleanup,
    )

    store = OrderAttemptStore(str(tmp_path / "attempts.db"))
    monkeypatch.setitem(OrderAttemptStore._instances, DEFAULT_DB_PATH, store)
    now = time.time()
    store.persist_attempt(OrderAttemptRecord(
        order_attempt_id="oa-wire-final",
        client_order_id="merid_wire_final",
        decision_id="decision-wire-final",
        replaces_order_attempt_id=None,
        intent_id="intent-wire-final",
        client_tag="merid_wire_final",
        run_id=None,
        process_id=None,
        fingerprint="fp-wire-final",
        status="PERSISTED",
        created_at=now,
        updated_at=now,
        payload_json="{}",
    ))

    intent = OrderIntent(
        ticker="KXBTC15M-TEST", side="BUY_YES", action="buy",
        price_cents=50, count=1.5, client_order_id="merid_wire_final",
        time_in_force="gtc", post_only=True,
    )
    intent.order_attempt_id = "oa-wire-final"
    request = _build_create_order_request(
        intent,
        ticker=intent.ticker,
        exchange_index=None,
        final_price_cents=51,
        effective_order_type="limit",
        effective_tif="IOC",
        expiration_ts=None,
        post_only=False,
    )
    assert request.price_cents == 51
    assert request.time_in_force == "IOC"
    assert request.post_only is False

    result = OrderResult(
        status="rejected",
        mode=TradingMode.LIVE,
        reason="test_terminal",
        submission_attempted=False,
        exchange_request_sent=False,
        exchange_ack_received=False,
    )
    _post_route_canonical_idempotency_cleanup(intent, result)

    row = store.get_by_order_attempt_id("oa-wire-final")
    payload = json.loads(row.payload_json)
    wire = payload["wire_order"]
    assert wire["limit_price_cents"] == 51
    assert wire["requested_count_fp"] == "1.50"
    assert wire["tif"] == "IOC"
    assert wire["post_only"] is False
    assert wire["wire_client_order_id"] == "merid_wire_final"


def test_order_intent_preserves_deci_cent_tail_price_on_crypto_15m():
    """Kalshi tapered-deci-cent crypto tails must not be requantized to whole cents."""
    from merid.event_venues.kalshi.order_router import OrderIntent

    intent = OrderIntent(
        ticker="KXBTC15M-26DEC121645-45",
        side="yes",
        action="buy",
        price_cents=95.3,
        count=1.0,
    )

    assert intent.price_cents == pytest.approx(95.3)


def test_create_order_request_preserves_deci_cent_tail_price():
    """The executable request and durable wire metadata must retain 95.3c."""
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _build_create_order_request,
    )

    intent = OrderIntent(
        ticker="KXBTC15M-26DEC121645-45",
        side="yes",
        action="buy",
        price_cents=95.3,
        count=1.0,
        client_order_id="coid-deci-cent",
        time_in_force="ioc",
        aggressiveness=1.0,
        post_only=False,
    )
    intent.decision_lane = "pinned_fav"
    req = _build_create_order_request(
        intent,
        ticker=intent.ticker,
        exchange_index=2,
        final_price_cents=95.3,
        effective_order_type="limit",
        effective_tif="IOC",
        expiration_ts=None,
        post_only=False,
    )

    assert req.price_cents == pytest.approx(95.3)
    assert req.metadata["price_cents"] == pytest.approx(95.3)
    assert req.metadata["price_cents_exact"] == "95.3000"


def test_mid_range_fractional_buy_cap_quantizes_down_not_nearest_up():
    """A fractional mid-range buy cap must never round upward beyond authorization."""
    from merid.event_venues.kalshi.order_router import OrderIntent

    intent = OrderIntent(
        ticker="KXBTC15M-26DEC121645-45",
        side="yes",
        action="buy",
        price_cents=50.6,
        count=1.0,
    )

    assert intent.price_cents == pytest.approx(50.0)


def test_edge_preserving_buy_cap_uses_deci_cent_tail_grid():
    """Deep-tail edge caps must not donate up to 0.9c by integer flooring."""
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _max_edge_preserving_buy_price,
    )

    intent = OrderIntent(
        ticker="KXBTC15M-26DEC121645-45",
        side="yes",
        action="buy",
        price_cents=95.0,
        count=1.0,
        count_fp=Decimal("1.0"),
        execution_mode="taker",
    )
    intent.selected_outcome_price_cents = 95.0
    intent.ev_net_cents = 2.0
    intent.min_required_edge = 0.005  # 0.5c

    assert _max_edge_preserving_buy_price(intent, execution_role="taker") == pytest.approx(96.6)


def test_edge_preserving_buy_cap_remains_whole_cent_in_mid_range():
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _max_edge_preserving_buy_price,
    )

    intent = OrderIntent(
        ticker="KXBTC15M-26DEC121645-45",
        side="yes",
        action="buy",
        price_cents=50.0,
        count=1.0,
        count_fp=Decimal("1.0"),
        execution_mode="taker",
    )
    intent.selected_outcome_price_cents = 50.0
    intent.ev_net_cents = 2.0
    intent.min_required_edge = 0.005

    cap = _max_edge_preserving_buy_price(intent, execution_role="taker")
    assert cap == pytest.approx(51.0)
    assert float(cap).is_integer()


def test_reprice_preserves_deci_cent_taker_touch_in_tail(monkeypatch):
    """The fill-rate repricer must not integer-truncate a 95.3c executable ask."""
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _adjust_order_price_for_fill_rate,
    )

    monkeypatch.setenv("MERID_TAKER_BUY_ASK_BUFFER_CENTS", "0")
    state = FakeState(
        best_bid_cents=94.9,
        best_ask_cents=95.3,
        best_bid_size=10,
        best_ask_size=5,
        mid_cents=95.1,
        last_book_update_wall_ts=time.time(),
    )
    intent = OrderIntent(
        ticker="KXBTC15M-26DEC121645-45",
        side="BUY_YES",
        action="buy",
        price_cents=95.0,
        count=1,
        aggressiveness=1.0,
    )
    intent.decision_lane = "pinned_fav"

    assert _adjust_order_price_for_fill_rate(intent, state) == pytest.approx(95.3)


def test_reprice_preserves_exact_no_side_deci_cent_complement(monkeypatch):
    """YES bid 4.7c implies NO ask 95.3c without binary/integer complement error."""
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _adjust_order_price_for_fill_rate,
    )

    monkeypatch.setenv("MERID_TAKER_BUY_ASK_BUFFER_CENTS", "0")
    state = FakeState(
        best_bid_cents=4.7,
        best_ask_cents=5.1,
        best_no_bid_cents=94.9,
        best_no_ask_cents=95.3,
        best_bid_size=10,
        best_ask_size=5,
        mid_cents=4.9,
        last_book_update_wall_ts=time.time(),
    )
    intent = OrderIntent(
        ticker="KXBTC15M-26DEC121645-45",
        side="BUY_NO",
        action="buy",
        price_cents=95.0,
        count=1,
        aggressiveness=1.0,
    )
    intent.decision_lane = "pinned_fav"

    assert _adjust_order_price_for_fill_rate(intent, state) == pytest.approx(95.3)
