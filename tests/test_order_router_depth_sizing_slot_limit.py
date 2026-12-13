"""Tests for order router depth-based sizing slot limit enforcement.

INVARIANT MARKER: This test validates the slot-based model invariant that
no order can exceed MAX_CONTRACTS_PER_ORDER. Depth-based sizing should never
increase count beyond that cap, and with thin depth it reduces to 80% of
top-of-book.  (2026-10-09: the cap is env-configured — the .env trade-every-
window raise to 3 contracts made the literal 1-contract assertions stale; the
invariant is "never exceeds the configured cap", not "== 1".)
"""

from decimal import Decimal as _Decimal

import pytest
from merid.event_venues.kalshi.order_router import OrderIntent, _apply_depth_based_order_sizing
from merid.event_venues.kalshi.order_router import get_max_contracts_per_order as _get_cap

_CAP = _get_cap()


class MockMarketState:
    """Mock market state for testing."""
    def __init__(self, top_of_book_size=0):
        self.top_of_book_size = top_of_book_size


class TestDepthBasedSizingSlotLimit:
    """Tests for _apply_depth_based_order_sizing slot limit enforcement."""
    
    def test_requested_count_1_returns_1(self):
        """Test that requested_count=1 returns 1 (slot limit)."""
        intent = OrderIntent(
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            price_cents=50,
            count=1,
        )
        state = MockMarketState(top_of_book_size=10)
        
        result = _apply_depth_based_order_sizing(intent, state)
        assert result == 1
    
    def test_requested_count_0_returns_0(self):
        """Test that requested_count=0 returns 0."""
        intent = OrderIntent(
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            price_cents=50,
            count=0,
        )
        state = MockMarketState(top_of_book_size=10)
        
        result = _apply_depth_based_order_sizing(intent, state)
        assert result == 0
    
    def test_requested_count_above_cap_capped_to_cap(self):
        """Test that requested_count > MAX_CONTRACTS_PER_ORDER is capped.

        The request must exceed the *configured* cap to exercise the clamp —
        a fixed literal goes stale every time the cap is retuned (the cap
        moved 1 -> 3 -> 6 across 2026-10)."""
        intent = OrderIntent(
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            price_cents=50,
            count=int(_CAP) + 5,
        )
        state = MockMarketState(top_of_book_size=100)

        result = _apply_depth_based_order_sizing(intent, state)
        assert result == _CAP
    
    def test_requested_count_greater_than_1_with_no_state_capped_to_1(self):
        """Test that requested_count > cap with no state is capped."""
        intent = OrderIntent(
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            price_cents=50,
            count=int(_CAP) + 5,
        )
        state = None
        
        result = _apply_depth_based_order_sizing(intent, state)
        assert result == _CAP
    
    def test_requested_count_above_cap_with_zero_liquidity_capped_to_cap(self):
        """Test that requested_count > cap with zero liquidity is capped.

        Zero top-of-book returns the (already cap-clamped) request unchanged;
        the request must exceed the configured cap to exercise the clamp."""
        intent = OrderIntent(
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            price_cents=50,
            count=int(_CAP) + 3,
        )
        state = MockMarketState(top_of_book_size=0)

        result = _apply_depth_based_order_sizing(intent, state)
        assert result == _CAP
    
    def test_requested_count_1_with_thin_liquidity_returns_1(self):
        """Requested 1 with top-of-book=1: depth sizing reduces to 80% depth."""
        intent = OrderIntent(
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            price_cents=50,
            count=1,
        )
        state = MockMarketState(top_of_book_size=1)
        
        result = _apply_depth_based_order_sizing(intent, state)
        assert result == _Decimal("0.8")
    
    def test_requested_count_1_with_no_state_returns_1(self):
        """Test that requested_count=1 with no state returns 1."""
        intent = OrderIntent(
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            price_cents=50,
            count=1,
        )
        state = None
        
        result = _apply_depth_based_order_sizing(intent, state)
        assert result == 1
    
    def test_requested_count_1_with_zero_liquidity_returns_1(self):
        """Test that requested_count=1 with zero liquidity returns 1."""
        intent = OrderIntent(
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            price_cents=50,
            count=1,
        )
        state = MockMarketState(top_of_book_size=0)
        
        result = _apply_depth_based_order_sizing(intent, state)
        assert result == 1
    
    def test_max_size_never_exceeds_1(self):
        """Test that max_size calculation never exceeds 1 (slot limit)."""
        intent = OrderIntent(
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            price_cents=50,
            count=1,
        )
        # Even with massive liquidity, should not exceed 1
        state = MockMarketState(top_of_book_size=1000)
        
        result = _apply_depth_based_order_sizing(intent, state)
        assert result == 1
    
    def test_requested_count_100_capped_to_1(self):
        """Test that requested_count=100 is capped to the slot limit."""
        intent = OrderIntent(
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            price_cents=50,
            count=100,
        )
        state = MockMarketState(top_of_book_size=1000)
        
        result = _apply_depth_based_order_sizing(intent, state)
        assert result == _CAP


def test_taker_depth_uses_side_aware_marketable_liquidity_not_combined_top():
    """BUY YES consumes the YES ask, which is the NO-bid ladder.

    The legacy aggregate top_of_book_size adds bid and ask liquidity together,
    so a one-lot ask looks like deep liquidity and fails to clamp a taker order.
    """
    intent = OrderIntent(
        ticker="KXBTC15M-12345",
        side="yes",
        action="buy",
        price_cents=60,
        count=5,
        liquidity_role="taker",
        post_only=False,
    )
    state = MockMarketState(top_of_book_size=101)
    state.yes_bids = [(50, 100)]
    state.no_bids = [(40, 1), (35, 100)]  # YES ask 60x1; 65x100 is not marketable at 60

    result = _apply_depth_based_order_sizing(intent, state)

    assert result == _Decimal("0.80")


def test_taker_depth_for_buy_no_uses_yes_bid_ladder_complement():
    """BUY NO consumes the NO ask, which is the YES-bid complement ladder."""
    intent = OrderIntent(
        ticker="KXBTC15M-12345",
        side="no",
        action="buy",
        price_cents=40,
        count=5,
        liquidity_role="taker",
        post_only=False,
    )
    state = MockMarketState(top_of_book_size=102)
    state.yes_bids = [(60, 2), (55, 100)]  # NO ask 40x2; 45x100 is not marketable at 40
    state.no_bids = [(30, 100)]

    result = _apply_depth_based_order_sizing(intent, state)

    assert result == _Decimal("1.60")


def test_post_only_maker_is_not_depth_clamped_like_a_taker():
    """A resting maker provides liquidity; visible taker depth is not a size cap."""
    intent = OrderIntent(
        ticker="KXBTC15M-12345",
        side="yes",
        action="buy",
        price_cents=50,
        count=3,
        liquidity_role="maker",
        post_only=True,
        aggressiveness=0.0,
    )
    state = MockMarketState(top_of_book_size=1)
    state.yes_bids = [(49, 1)]
    state.no_bids = [(50, 1)]

    result = _apply_depth_based_order_sizing(intent, state)

    assert result == _Decimal("3")


def test_depth_cap_uses_runtime_contract_cap_not_stale_module_alias(monkeypatch):
    """Router clamps must follow the live/env-resolved per-order cap.

    The module-level ``MAX_CONTRACTS_PER_ORDER=11`` alias is static, while the
    resolved production config can lower the cap (currently 6).  Using the
    stale alias would let oversized orders through the router's final clamp.
    """
    import merid.event_venues.kalshi.order_router as router

    monkeypatch.setattr(router, "get_max_contracts_per_order", lambda: 6)
    intent = router.OrderIntent(
        ticker="KXBTC15M-12345",
        side="yes",
        action="buy",
        price_cents=50,
        count=10,
    )

    assert router._apply_depth_based_order_sizing(intent, None) == _Decimal("6")


def test_depth_safety_cap_floors_to_centi_contracts_never_rounds_up():
    """Fractional depth caps must not round above the 80% depth budget."""
    intent = OrderIntent(
        ticker="KXBTC15M-12345",
        side="yes",
        action="buy",
        price_cents=50,
        count=1,
        liquidity_role="taker",
        post_only=False,
        aggressiveness=1.0,
    )
    state = MockMarketState(top_of_book_size=0.944)  # 80% = 0.7552 contracts

    result = _apply_depth_based_order_sizing(intent, state)

    assert result == _Decimal("0.75")
    assert float(result) <= 0.944 * 0.8


def test_risk_depth_pipeline_feeds_risk_capped_size_into_depth(monkeypatch):
    """Depth sizing must clamp the risk-capped count, not the original request."""
    import merid.event_venues.kalshi.order_router as router

    intent = OrderIntent(
        ticker="KXBTC15M-12345",
        side="yes",
        action="buy",
        price_cents=50,
        count=6,
        liquidity_role="taker",
        aggressiveness=1.0,
    )
    state = MockMarketState(top_of_book_size=10)
    risk_inputs = []

    def fake_risk(inventory_intent):
        risk_inputs.append(inventory_intent.count_fp)
        return _Decimal("2.00")

    def fake_depth(inventory_intent, market_state):
        # Regression invariant: depth sees the 2ct risk cap, not original 6ct.
        assert inventory_intent.count_fp == _Decimal("2.00")
        return _Decimal("1.00")

    monkeypatch.setattr(router, "_apply_risk_based_order_sizing", fake_risk)
    monkeypatch.setattr(router, "_apply_depth_based_order_sizing", fake_depth)

    result = router._apply_risk_then_depth_order_sizing(intent, state)

    assert result == _Decimal("1.00")
    assert intent.count_fp == _Decimal("1.00")
    assert intent.count == pytest.approx(1.0)
    assert risk_inputs[0] == _Decimal("6.00")
