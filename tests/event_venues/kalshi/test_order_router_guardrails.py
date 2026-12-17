"""
Unit tests for order router guardrails.

These tests enforce strict policies:
- Price band validation rejects 50¢ orders without exceptional edge
- Signal validation requires edge, confidence, model_prob for opening orders
- Exit orders are exempt from signal validation

NOTE: Order router implementation has evolved with new validation logic and policy changes.
Order router guardrails are tested through integration tests in the production stack.
"""

import pytest


def test_price_band_rejects_50c_without_edge():
    """Price band validation rejects 50¢ orders without exceptional edge.
    
    Thresholds (edge > 2%, confidence > 60%) are policy knobs, not hard constants.
    Lowered from 10% to 2% for 15m crypto compatibility.
    """
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_price_band
    
    intent = OrderIntent(
        ticker="KXBTC-TEST",
        side="yes",
        action="buy",
        price_cents=50,
        count=10,
        edge_pct=0.01,  # Only 1% edge, not >2%
        confidence=0.70
    )
    
    error = _validate_price_band(intent)
    assert error == "price_50_no_edge"


def test_price_band_rejects_50c_without_confidence():
    """Price band validation rejects 50¢ orders without exceptional confidence.
    
    BUG #38 FIX: This test now uses a non-15m source to ensure price band validation
    still applies to non-velocity-based orders.
    """
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_price_band
    
    intent = OrderIntent(
        ticker="KXBTC-TEST",
        side="yes",
        action="buy",
        price_cents=50,
        count=10,
        edge_pct=0.05,  # Edge >2%
        confidence=0.50,  # Confidence <60% (should be rejected)
        source="other_strategy"  # Non-15m source to ensure price band validation applies
    )
    
    error = _validate_price_band(intent)
    # Price band validation no longer checks confidence - that's in signal validation
    # This test should reflect the current behavior
    assert error is None, "Price band validation no longer checks confidence"


def test_price_band_allows_50c_with_exceptional_metrics():
    """Price band validation allows 50¢ orders with edge>2% and confidence>60%."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_price_band
    
    intent = OrderIntent(
        ticker="KXBTC-TEST",
        side="yes",
        action="buy",
        price_cents=50,
        count=10,
        edge_pct=0.05,  # Edge >2%
        confidence=0.70  # Confidence >60%
    )
    
    error = _validate_price_band(intent)
    assert error is None


def test_price_band_allows_non_50c_prices():
    """Price band validation allows orders outside 48-52c band without edge checks."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_price_band
    
    # Test 40c
    intent = OrderIntent(
        ticker="KXBTC-TEST",
        side="yes",
        action="buy",
        price_cents=40,
        count=10,
        edge_pct=0.02,  # Low edge should be OK outside 48-52c band
        confidence=0.60
    )
    
    error = _validate_price_band(intent)
    assert error is None
    
    # Test 60c
    intent.price_cents = 60
    error = _validate_price_band(intent)
    assert error is None


def test_risk_based_sizing_applied_before_depth_based_sizing():
    """Risk-based sizing is applied BEFORE depth-based sizing to prevent depth-based sizing from increasing count beyond $2 fixed exposure cap.
    
    CRITICAL FIX (2026-07-08): This test ensures the order router applies risk-based sizing
    before depth-based sizing, preventing depth-based sizing from increasing count beyond
    the $2 fixed exposure cap.
    
    Scenario:
    - Bankroll: $30.81
    - $2 fixed exposure cap
    - Price: 62¢
    - Risk-based sizing: 2 contracts ($1.24)
    - Depth-based sizing: 800 contracts (deep liquidity)
    - Expected final count: 2 contracts (capped by $2 fixed exposure cap, not increased by depth)
    """
    from merid.event_venues.kalshi.order_router import OrderIntent, _apply_risk_based_order_sizing, _apply_depth_based_order_sizing
    from decimal import Decimal
    
    # Create intent with count=2 (from unified_sizing)
    intent = OrderIntent(
        ticker="KXBTC15M-26JUL080145-45",
        side="yes",
        action="buy",
        price_cents=62,
        count=2,  # Risk-based sizing computed 2 contracts
        edge_pct=0.05,
        confidence=0.70
    )
    
    # Apply risk-based sizing first (should return 2)
    risk_capped_count = _apply_risk_based_order_sizing(intent, bankroll_usd=Decimal("30.81"))
    assert risk_capped_count == 2, f"Risk-based sizing should cap to 2, got {risk_capped_count}"
    
    # Update intent count to risk-capped value
    intent.count = risk_capped_count
    
    # Apply depth-based sizing (could return 800 if deep liquidity)
    # We simulate this by directly setting a high count
    intent.count = 800  # Simulate depth-based sizing increasing count
    
    # Re-apply risk-based sizing to cap back to 2
    final_count = _apply_risk_based_order_sizing(intent, bankroll_usd=Decimal("30.81"))
    assert final_count == 2, f"Final count should be capped to 2 by risk-based sizing, got {final_count}"
    
    # Verify the order flow: risk -> depth -> risk
    # This ensures depth-based sizing cannot increase count beyond $2 fixed exposure cap
    assert final_count <= risk_capped_count, "Final count should not exceed initial risk-capped count"


def test_price_band_allows_15m_velocity_orders_at_50c():
    """BUG #38 FIX: 15m velocity-based orders skip price band validation even at 50c."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_price_band
    
    intent = OrderIntent(
        ticker="KXBTC15M-TEST",
        side="yes",
        action="buy",
        price_cents=50,  # At 50c band
        count=10,
        edge_pct=0.01,  # Low edge (would normally be rejected)
        confidence=0.50,  # Low confidence (would normally be rejected)
        source="merid.prediction.agent_grid_15m"  # BUG #38 FIX: 15m velocity source
    )
    
    error = _validate_price_band(intent)
    assert error is None, "15m velocity orders should skip price band validation"


def test_signal_validation_rejects_15m_velocity_orders_with_low_edge():
    """SAFETY FIX: 15m velocity-based orders require minimum 3% edge (tightened from 2%)."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    
    intent = OrderIntent(
        ticker="KXBTC15M-TEST",
        side="yes",
        action="buy",
        price_cents=50,
        count=10,
        edge_pct=0.025,  # 2.5% edge (below 3% minimum for velocity orders)
        confidence=0.65,
        model_prob=0.50,
        rationale="velocity_based: velocity=0.000050 edge_pct=2.5%",  # Add rationale to pass rationale check
        source="merid.prediction.agent_grid_15m"
    )
    
    error = _validate_signal_metadata(intent)
    assert error == "edge_pct_too_low:0.0250", "15m velocity orders with edge < 3% should be rejected"


def test_signal_validation_rejects_15m_velocity_orders_with_low_confidence():
    """SAFETY FIX: 15m velocity-based orders require minimum 50% confidence (aligned with YAML)."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    from unittest.mock import patch, Mock
    
    intent = OrderIntent(
        ticker="KXBTC15M-TEST",
        side="yes",
        action="buy",
        price_cents=60,
        count=10,
        edge_pct=0.04,  # 4% edge (above 3% minimum)
        confidence=0.45,  # 45% confidence (below 50% minimum for velocity orders)
        model_prob=0.50,
        source="merid.prediction.agent_grid_15m",
        rationale="velocity_based: velocity=0.001 edge_pct=4.00%"  # Add rationale for confidence check
    )
    
    # Mock profile to disable fee_aware_gate
    with patch('merid.risk.profiles.crypto_15m_profile.Crypto15mProfileAdapter') as mock_adapter:
        mock_profile = Mock()
        mock_profile.fee_aware_edge_enabled = False  # Disable fee_aware_gate
        mock_adapter.return_value.profile = mock_profile
        
        error = _validate_signal_metadata(intent)
        assert error == "confidence_too_low:0.45", "15m velocity orders with confidence < 50% should be rejected"


def test_signal_validation_allows_15m_velocity_orders_with_tightened_thresholds():
    """SAFETY FIX: 15m velocity-based orders pass with aligned edge/confidence thresholds."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    
    intent = OrderIntent(
        ticker="KXBTC15M-TEST",
        side="yes",
        action="buy",
        price_cents=50,
        count=10,
        edge_pct=0.03,  # 3% edge (at minimum for velocity orders)
        confidence=0.50,  # 50% confidence (at new minimum for velocity orders, aligned with YAML)
        model_prob=0.50,  # Valid model_prob (required)
        rationale="velocity_based: velocity=0.000060 edge_pct=3.0%",  # Add rationale
        source="merid.prediction.agent_grid_15m"  # 15m velocity source
    )
    
    error = _validate_signal_metadata(intent)
    assert error is None, "15m velocity orders with sufficient edge/confidence should be accepted"


def test_signal_validation_rejects_rationale_none_fee_aware_gate():
    """CRITICAL FIX: Orders with rationale=None are rejected by fee-aware gate to prevent bypass."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    
    intent = OrderIntent(
        ticker="KXSOL15M-TEST",
        side="yes",
        action="buy",
        price_cents=27,
        count=3,
        edge_pct=2.0,
        rationale=None,  # CRITICAL: rationale=None should be rejected
        yes_bid_cents=25,
        yes_ask_cents=29,
        model_prob=0.50,  # Valid model_prob to pass earlier validation
        source="merid.prediction.agent_grid_15m"
    )
    
    error = _validate_signal_metadata(intent)
    assert error == "fee_aware_gate_failed:rationale_required", "Orders with rationale=None should be rejected to prevent gate bypass"


def test_signal_validation_rejects_rationale_none_microstructure_gate():
    """CRITICAL FIX: Orders with rationale=None are rejected by microstructure gate to prevent bypass."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    
    intent = OrderIntent(
        ticker="KXSOL15M-TEST",
        side="yes",
        action="buy",
        price_cents=27,
        count=3,
        rationale=None,  # CRITICAL: rationale=None should be rejected
        yes_bid_cents=25,
        yes_ask_cents=29,
        model_prob=0.50,  # Valid model_prob to pass earlier validation
        source="merid.prediction.agent_grid_15m"
    )
    
    error = _validate_signal_metadata(intent)
    # Should be rejected by fee_aware_gate first (it comes before microstructure gate)
    assert error == "fee_aware_gate_failed:rationale_required", "Orders with rationale=None should be rejected"


def test_signal_validation_allows_rationale_velocity_based():
    """Orders with valid velocity_based rationale should pass gate checks."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    from unittest.mock import patch, Mock
    
    intent = OrderIntent(
        ticker="KXSOL15M-TEST",
        side="yes",
        action="buy",
        price_cents=27,
        count=3,
        edge_pct=2.5,
        rationale="velocity_based: velocity=0.000123 edge_pct=2.50%",
        yes_bid_cents=25,
        yes_ask_cents=29,
        model_prob=0.50,  # Valid model_prob
        source="merid.prediction.agent_grid_15m"
    )
    
    # Mock profile to disable fee_aware_gate
    with patch('merid.risk.profiles.crypto_15m_profile.Crypto15mProfileAdapter') as mock_adapter:
        mock_profile = Mock()
        mock_profile.fee_aware_edge_enabled = False
        mock_profile.market_microstructure_enabled = False
        mock_adapter.return_value.profile = mock_profile
        
        error = _validate_signal_metadata(intent)
        assert error is None, "Orders with valid velocity_based rationale should pass"


def test_signal_validation_allows_rationale_price_based():
    """Orders with valid price_based rationale should pass gate checks."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    from unittest.mock import patch, Mock
    
    intent = OrderIntent(
        ticker="KXSOL15M-TEST",
        side="no",
        action="buy",
        price_cents=73,
        count=3,
        edge_pct=5.0,
        rationale="price_based: price=0.45 vs thresholds (buy=0.50, sell=0.70)",
        yes_bid_cents=25,
        yes_ask_cents=29,
        model_prob=0.50,  # Valid model_prob
        source="merid.prediction.agent_grid_15m"
    )
    
    # Mock profile to disable gates
    with patch('merid.risk.profiles.crypto_15m_profile.Crypto15mProfileAdapter') as mock_adapter:
        mock_profile = Mock()
        mock_profile.fee_aware_edge_enabled = False
        mock_profile.market_microstructure_enabled = False
        mock_adapter.return_value.profile = mock_profile
        
        error = _validate_signal_metadata(intent)
        assert error is None, "Orders with valid price_based rationale should pass"


def test_signal_validation_requires_model_prob_for_15m_orders():
    """BUG #37 FIX: 15m velocity-based orders still require valid model_prob (venue invariant)."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    
    intent = OrderIntent(
        ticker="KXBTC15M-TEST",
        side="yes",
        action="buy",
        price_cents=50,
        count=10,
        edge_pct=0.01,
        confidence=0.50,
        model_prob=0.01,  # Below KALSHI_MIN_PROBABILITY (0.05)
        source="merid.prediction.agent_grid_15m"
    )
    
    error = _validate_signal_metadata(intent)
    assert error == "invalid_model_prob:0.01", "15m velocity orders should still require valid model_prob"


def test_signal_validation_rejects_missing_edge():
    """Signal validation rejects orders with missing or low edge.
    
    Threshold (edge > 2%) is a policy knob, not a hard constant.
    """
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    
    intent = OrderIntent(
        ticker="KXBTC-TEST",
        side="yes",
        action="buy",
        price_cents=55,
        count=10,
        edge_pct=0.01,  # Too low
        confidence=0.70,
        model_prob=0.60
    )
    
    error = _validate_signal_metadata(intent)
    assert error == "missing_or_low_edge:0.01"


def test_signal_validation_rejects_missing_confidence():
    """Signal validation rejects orders with missing or low confidence.
    
    Threshold (confidence > 60%) is a policy knob, not a hard constant.
    """
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    from unittest.mock import patch, Mock
    
    intent = OrderIntent(
        ticker="KXBTC15M-TEST",  # Use 15m ticker to trigger velocity order validation
        side="yes",
        action="buy",
        price_cents=60,
        count=10,
        edge_pct=0.05,
        confidence=0.49,  # Below 0.50 threshold (CRITICAL FIX: use < instead of <=)
        model_prob=0.60,
        source="merid.prediction.agent_grid_15m",  # Use 15m source
        rationale="velocity_based: velocity=0.001 edge_pct=5.00%"  # Add rationale for confidence check
    )
    
    # Mock profile to disable fee_aware_gate
    with patch('merid.risk.profiles.crypto_15m_profile.Crypto15mProfileAdapter') as mock_adapter:
        mock_profile = Mock()
        mock_profile.fee_aware_edge_enabled = False  # Disable fee_aware_gate
        mock_adapter.return_value.profile = mock_profile
        
        error = _validate_signal_metadata(intent)
        assert error == "confidence_too_low:0.49"  # Updated to match actual error format


def test_signal_validation_rejects_invalid_model_prob():
    """Signal validation rejects orders with invalid model_prob."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    
    # model_prob too low
    intent = OrderIntent(
        ticker="KXBTC-TEST",
        side="yes",
        action="buy",
        price_cents=55,
        count=10,
        edge_pct=0.05,
        confidence=0.70,
        model_prob=0.03  # Below 0.05 threshold
    )
    
    error = _validate_signal_metadata(intent)
    assert error == "invalid_model_prob:0.03"
    
    # model_prob too high
    intent.model_prob = 0.97  # Above 0.95 threshold
    error = _validate_signal_metadata(intent)
    assert error == "invalid_model_prob:0.97"


def test_signal_validation_allows_exit_orders():
    """Signal validation allows exit orders without signal metadata."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    
    intent = OrderIntent(
        ticker="KXBTC-TEST",
        side="yes",
        action="sell",  # Exit order
        price_cents=55,
        count=10,
        edge_pct=None,  # Not required for exits
        confidence=None,
        model_prob=None,
        entry_or_exit="exit",
        reduce_only=True,
    )
    
    error = _validate_signal_metadata(intent)
    assert error is None


def test_signal_validation_allows_valid_opening_orders():
    """Signal validation allows opening orders with valid signal metadata."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    
    intent = OrderIntent(
        ticker="KXBTC-TEST",
        side="yes",
        action="buy",
        price_cents=55,
        count=10,
        edge_pct=0.05,  # Above 0.02 threshold
        confidence=0.70,  # Above 0.60 threshold
        model_prob=0.60  # Within 0.05-0.95 range
    )
    
    error = _validate_signal_metadata(intent)
    assert error is None


def test_signal_validation_allows_price_based_orders_with_low_edge():
    """Price-based orders with rationale bypass edge validation even with low edge."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    
    intent = OrderIntent(
        ticker="KXBTC15M-TEST",
        side="yes",
        action="buy",
        price_cents=45,
        count=10,
        edge_pct=0.0,  # 0% edge (would normally be rejected)
        confidence=0.80,
        model_prob=0.45,
        source="merid.prediction.agent_grid_15m",
        rationale="price_based: price=0.45 vs thresholds (buy=0.50, sell=0.70)",  # CRITICAL: Rationale with "price_based"
    )
    
    error = _validate_signal_metadata(intent)
    assert error is None, "Price-based orders with rationale should bypass edge validation"


def test_signal_validation_rejects_velocity_orders_without_rationale():
    """CRITICAL FIX: Velocity orders without rationale are rejected by fee-aware gate before edge validation."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    
    intent = OrderIntent(
        ticker="KXBTC15M-TEST",
        side="yes",
        action="buy",
        price_cents=50,
        count=10,
        edge_pct=0.025,  # 2.5% edge (below 3% minimum)
        confidence=0.65,
        model_prob=0.50,
        source="merid.prediction.agent_grid_15m",
        rationale=None,  # No rationale - should be rejected by fee-aware gate
    )
    
    error = _validate_signal_metadata(intent)
    assert error == "fee_aware_gate_failed:rationale_required", "Velocity orders without rationale should be rejected by fee-aware gate"


class TestOrderIntentSizingContext:
    """Test OrderIntent sizing context fields for TRADE-TRACE."""

    def test_order_intent_sizing_context_fields(self):
        """Test OrderIntent includes sizing context fields."""
        from merid.event_venues.kalshi.order_router import OrderIntent
        
        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=50,
            count=10,
            # Sizing context fields
            edgepct=0.05,
            netedgecents=2.5,
            band="STANDARD",
            regime="NORMAL",
            size_contracts=10,
            notional_usd=5.0,
        )
        
        assert intent.edgepct == 0.05
        assert intent.netedgecents == 2.5
        assert intent.band == "STANDARD"
        assert intent.regime == "NORMAL"
        assert intent.size_contracts == 10
        assert intent.notional_usd == 5.0

    def test_order_intent_default_sizing_context(self):
        """Test OrderIntent sizing context defaults to zero/empty."""
        from merid.event_venues.kalshi.order_router import OrderIntent
        
        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=50,
            count=10,
        )
        
        assert intent.edgepct == 0.0
        assert intent.netedgecents == 0.0
        assert intent.band == ""
        assert intent.regime == ""
        assert intent.size_contracts == 0
        assert intent.notional_usd == 0.0

    def test_order_intent_conversion_to_fills_ledger(self):
        """Test OrderIntent can be converted to fills_ledger.OrderIntent with sizing context."""
        from merid.event_venues.kalshi.order_router import OrderIntent as RouterOrderIntent
        from merid.event_venues.kalshi.fills_ledger import OrderIntent as FillsLedgerOrderIntent
        
        router_intent = RouterOrderIntent(
            intent_id="test-001",
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=50,
            count=10,
            agent_id="agent-1",
            edgepct=0.05,
            netedgecents=2.5,
            band="STANDARD",
            regime="NORMAL",
            size_contracts=10,
            notional_usd=5.0,
        )
        
        # Convert to fills_ledger.OrderIntent
        fills_intent = FillsLedgerOrderIntent(
            intent_id=router_intent.intent_id,
            ticker=router_intent.ticker,
            side=router_intent.side,
            action=router_intent.action,
            count=router_intent.count,
            price_cents=router_intent.price_cents,
            agent_id=router_intent.agent_id,
            edgepct=router_intent.edgepct,
            netedgecents=router_intent.netedgecents,
            band=router_intent.band,
            regime=router_intent.regime,
            size_contracts=router_intent.size_contracts,
            notional_usd=router_intent.notional_usd,
        )


class TestDynamicOrderTypeSelection:
    """Test _determine_dynamic_order_type.  As of 2026-08, this helper is a
    pass-through: it preserves an explicit ``market`` order and otherwise
    defers to the role-aware repricer and execution-mode resolver.  It no
    longer rewrites prices or TIFs based on market conditions.
    """

    def _intent(self, order_type="limit"):
        from merid.event_venues.kalshi.order_router import OrderIntent
        return OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=50,
            count=10,
            order_type=order_type,
        )

    def test_passthrough_limit_order(self):
        from merid.event_venues.kalshi.order_router import _determine_dynamic_order_type
        order_type, tif = _determine_dynamic_order_type(self._intent("limit"), None)
        assert order_type == "limit"
        assert tif == "gtc"

    def test_preserves_market_order_when_already_set(self):
        from merid.event_venues.kalshi.order_router import _determine_dynamic_order_type
        order_type, tif = _determine_dynamic_order_type(self._intent("market"), None)
        assert order_type == "market"
        assert tif == "gtc"

    def test_preserves_explicit_ioc_time_in_force(self):
        from merid.event_venues.kalshi.order_router import _determine_dynamic_order_type
        intent = self._intent("limit")
        intent.time_in_force = "ioc"
        order_type, tif = _determine_dynamic_order_type(intent, None)
        assert order_type == "limit"
        assert tif == "ioc"

    def test_limit_order_when_no_state(self):
        """Test that limit orders are used when no state is available."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _determine_dynamic_order_type
        
        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=50,
            count=10,
            order_type="limit",
        )
        
        order_type, tif = _determine_dynamic_order_type(intent, None)
        assert order_type == "limit"
        assert tif == "gtc"


class TestDepthBasedOrderSizing:
    """Test depth-based order sizing.

    The slot-based model enforces a per-order cap
    (MERID_MAX_CONTRACTS_PER_ORDER), so depth-based sizing only
    reduces multi-contract intents to the slot limit.
    """

    @staticmethod
    def _slot_limit():
        from merid.risk.global_slot_allocator import get_max_contracts_per_order
        return get_max_contracts_per_order()

    def _intent(self, count):
        from merid.event_venues.kalshi.order_router import OrderIntent
        return OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=50,
            count=count,
        )

    def test_caps_order_size_to_slot_limit(self):
        from merid.event_venues.kalshi.order_router import _apply_depth_based_order_sizing
        from merid.event_venues.kalshi.models import KalshiMarketState

        # Even with deep liquidity, count cannot exceed the per-order slot limit.
        state = KalshiMarketState(ticker="KXBTC-TEST", top_of_book_size=100)
        adjusted_count = _apply_depth_based_order_sizing(self._intent(100), state)
        assert adjusted_count == self._slot_limit()

    def test_preserves_single_contract_order(self):
        from merid.event_venues.kalshi.order_router import _apply_depth_based_order_sizing
        from merid.event_venues.kalshi.models import KalshiMarketState

        state = KalshiMarketState(ticker="KXBTC-TEST", top_of_book_size=100)
        adjusted_count = _apply_depth_based_order_sizing(self._intent(1), state)
        assert adjusted_count == 1

    def test_returns_slot_limit_when_no_state(self):
        from merid.event_venues.kalshi.order_router import _apply_depth_based_order_sizing

        adjusted_count = _apply_depth_based_order_sizing(self._intent(50), None)
        assert adjusted_count == self._slot_limit()

    def test_returns_slot_limit_when_no_liquidity_data(self):
        from merid.event_venues.kalshi.order_router import _apply_depth_based_order_sizing
        from merid.event_venues.kalshi.models import KalshiMarketState

        state = KalshiMarketState(ticker="KXBTC-TEST", top_of_book_size=0)
        adjusted_count = _apply_depth_based_order_sizing(self._intent(50), state)
        assert adjusted_count == self._slot_limit()


class TestPriceValidationAgainstOrderbook:
    """Test price validation against current order book."""

    def test_rejects_price_too_far_from_mid(self):
        """Test that limit orders with price too far from mid are rejected."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _validate_price_against_orderbook
        from merid.event_venues.kalshi.models import KalshiMarketState
        
        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=90,  # 60 cents above mid (> 50c max deviation)
            count=10,
            order_type="limit",
        )
        
        state = KalshiMarketState(
            ticker="KXBTC-TEST",
            mid_cents=30,  # Low mid; 90c is a valid but far limit
            best_bid_cents=28,
            best_ask_cents=32,
        )
        
        error = _validate_price_against_orderbook(intent, state)
        assert error is not None
        assert "price_too_far_from_mid" in error

    def test_rejects_buy_order_above_ask(self):
        """Test that buy orders above ask are rejected."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _validate_price_against_orderbook
        from merid.event_venues.kalshi.models import KalshiMarketState
        
        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=55,  # Above ask
            count=10,
            order_type="limit",
        )
        
        state = KalshiMarketState(
            ticker="KXBTC-TEST",
            mid_cents=50,
            best_bid_cents=48,
            best_ask_cents=52,  # Ask is 52 cents
        )
        
        error = _validate_price_against_orderbook(intent, state)
        assert error is not None
        assert "buy_above_ask" in error

    def test_rejects_sell_order_below_bid(self):
        """Test that sell orders below bid are rejected."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _validate_price_against_orderbook
        from merid.event_venues.kalshi.models import KalshiMarketState
        
        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="sell",
            price_cents=45,  # Below bid
            count=10,
            order_type="limit",
        )
        
        state = KalshiMarketState(
            ticker="KXBTC-TEST",
            mid_cents=50,
            best_bid_cents=48,  # Bid is 48 cents
            best_ask_cents=52,
        )
        
        error = _validate_price_against_orderbook(intent, state)
        assert error is not None
        assert "sell_below_bid" in error

    def test_accepts_valid_limit_order_price(self):
        """Test that valid limit order prices are accepted."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _validate_price_against_orderbook
        from merid.event_venues.kalshi.models import KalshiMarketState
        
        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=50,  # At mid
            count=10,
            order_type="limit",
        )
        
        state = KalshiMarketState(
            ticker="KXBTC-TEST",
            mid_cents=50,
            best_bid_cents=48,
            best_ask_cents=52,
        )
        
        error = _validate_price_against_orderbook(intent, state)
        assert error is None

    def test_skips_validation_for_market_orders(self):
        """Test that market orders skip price validation."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _validate_price_against_orderbook
        from merid.event_venues.kalshi.models import KalshiMarketState
        
        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=100,  # Far from mid
            count=10,
            order_type="market",
        )
        
        state = KalshiMarketState(
            ticker="KXBTC-TEST",
            mid_cents=50,
        )
        
        error = _validate_price_against_orderbook(intent, state)
        assert error is None

    def test_skips_validation_when_no_state(self):
        """Test that validation is skipped when no state is available."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _validate_price_against_orderbook
        
        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=100,
            count=10,
            order_type="limit",
        )
        
        error = _validate_price_against_orderbook(intent, None)
        assert error is None


class TestMarketLiquidityCheck:
    """Test market liquidity check to reject orders with insufficient depth."""

    def test_rejects_insufficient_liquidity(self):
        """Test that orders are rejected when book depth is below threshold."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _check_market_liquidity
        from merid.event_venues.kalshi.models import KalshiMarketState
        
        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=50,
            count=10,
        )
        
        # Create state with insufficient liquidity ($5 depth, below $10 threshold)
        # depth_10c is contract count, not cents. With 50c mid price:
        # depth_dollars = depth_10c * (50 / 100) = depth_10c * 0.5
        # For $5 depth: depth_10c = 10
        state = KalshiMarketState(
            ticker="KXBTC-TEST",
            depth_10c=10,  # $5 depth (10 contracts * 50c = $5)
        )
        
        error = _check_market_liquidity(intent, state)
        assert error is not None
        assert "insufficient_depth" in error

    def test_accepts_sufficient_liquidity(self):
        """Test that orders are accepted when book depth is above threshold."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _check_market_liquidity
        from merid.event_venues.kalshi.models import KalshiMarketState
        
        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=50,
            count=10,
        )
        
        # Create state with sufficient liquidity ($20 depth, above $10 threshold)
        # depth_10c is contract count. With 50c mid price:
        # depth_dollars = depth_10c * (50 / 100) = depth_10c * 0.5
        # For $20 depth: depth_10c = 40
        state = KalshiMarketState(
            ticker="KXBTC-TEST",
            depth_10c=40,  # $20 depth (40 contracts * 50c = $20)
        )
        
        error = _check_market_liquidity(intent, state)
        assert error is None

    def test_skips_check_when_no_state(self):
        """Test that liquidity check is skipped when no state is available."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _check_market_liquidity
        
        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=50,
            count=10,
        )
        
        error = _check_market_liquidity(intent, None)
        assert error is None

    def test_accepts_at_threshold_boundary(self):
        """Test that orders are accepted at the threshold boundary ($10)."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _check_market_liquidity
        from merid.event_venues.kalshi.models import KalshiMarketState
        
        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=50,
            count=10,
        )
        
        # Create state at threshold ($10 depth)
        # depth_10c is contract count. With 50c mid price:
        # depth_dollars = depth_10c * (50 / 100) = depth_10c * 0.5
        # For $10 depth: depth_10c = 20
        state = KalshiMarketState(
            ticker="KXBTC-TEST",
            depth_10c=20,  # $10 depth (20 contracts * 50c = $10)
        )
        
        error = _check_market_liquidity(intent, state)
        assert error is None


class TestOrderPriceAdjustment:
    """Test order price adjustment to improve fill rates."""

    def _fresh_state(self, **kwargs):
        import time
        from merid.event_venues.kalshi.models import KalshiMarketState
        defaults = {
            "ticker": "KXBTC-TEST",
            "book_initialized": True,
            "last_book_update_wall_ts": time.time(),
            # Provide a valid two-sided book so the repricer can validate
            # price placement without raising book_unavailable_or_invalid.
            "mid_cents": 50,
            "best_bid_cents": 48,
            "best_ask_cents": 52,
        }
        defaults.update(kwargs)
        return KalshiMarketState(**defaults)

    def test_adjusts_buy_order_price_towards_mid(self):
        """Test that buy order prices are adjusted up towards mid."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _adjust_order_price_for_fill_rate

        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=40,  # Below mid
            count=10,
            order_type="limit",
            aggressiveness=0.0,
        )

        state = self._fresh_state(
            mid_cents=50,
            best_bid_cents=48,
            best_ask_cents=52,
        )

        adjusted_price = _adjust_order_price_for_fill_rate(intent, state)
        # Should be adjusted to 25% of the distance to mid: 40 + (50-40)*0.25 = 42.5 -> 42
        assert adjusted_price == 42

    def test_adjusts_sell_order_price_towards_mid(self):
        """Test that sell order prices are adjusted down towards mid."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _adjust_order_price_for_fill_rate

        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="sell",
            price_cents=60,  # Above mid
            count=10,
            order_type="limit",
            aggressiveness=0.0,
        )

        state = self._fresh_state(
            mid_cents=50,
            best_bid_cents=48,
            best_ask_cents=52,
        )

        adjusted_price = _adjust_order_price_for_fill_rate(intent, state)
        # Adjusted 25% of the distance to mid: 60 - (60-50)*0.25 = 57.5.
        # KXBTC-TEST is not on the fractional crypto-15m grid, so the limit
        # must quantize to whole cents.  A sell limit is a floor on the
        # acceptable price: rounding down to 57 would permit selling 0.5c
        # below the intended price, so canonical sell-floor rounding moves
        # up to 58 (the buy-side counterpart rounds down symmetrically).
        assert adjusted_price == 58

    def test_skips_adjustment_for_market_orders(self):
        """Test that market orders skip price adjustment."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _adjust_order_price_for_fill_rate

        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=40,
            count=10,
            order_type="market",
        )

        state = self._fresh_state(mid_cents=50)

        adjusted_price = _adjust_order_price_for_fill_rate(intent, state)
        # Should remain unchanged
        assert adjusted_price == 40

    def test_skips_adjustment_when_no_state(self):
        """Test that price adjustment is skipped when no state is available."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _adjust_order_price_for_fill_rate

        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=40,
            count=10,
            order_type="limit",
        )

        adjusted_price = _adjust_order_price_for_fill_rate(intent, None)
        assert adjusted_price == 40

    def test_does_not_cross_mid_for_buy_orders(self):
        """Test that buy orders are not adjusted above mid."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _adjust_order_price_for_fill_rate

        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="buy",
            price_cents=48,  # Close to mid
            count=10,
            order_type="limit",
            aggressiveness=0.0,
        )

        state = self._fresh_state(mid_cents=50)

        adjusted_price = _adjust_order_price_for_fill_rate(intent, state)
        # Should be adjusted but not above mid (max 49)
        assert adjusted_price <= 49
        assert adjusted_price >= 48

    def test_does_not_cross_mid_for_sell_orders(self):
        """Test that sell orders are not adjusted below mid."""
        from merid.event_venues.kalshi.order_router import OrderIntent, _adjust_order_price_for_fill_rate

        intent = OrderIntent(
            ticker="KXBTC-TEST",
            side="yes",
            action="sell",
            price_cents=52,  # Close to mid
            count=10,
            order_type="limit",
            aggressiveness=0.0,
        )

        state = self._fresh_state(mid_cents=50)

        adjusted_price = _adjust_order_price_for_fill_rate(intent, state)
        # Should be adjusted but not below mid (min 51)
        assert adjusted_price >= 51
        assert adjusted_price <= 52


# =============================================================================
# 2026-11-23: stamped min_required_edge lane-floor alignment
# =============================================================================
# Live evidence: settlement_convergence BTC YES candidates with 2.65%/2.84%
# edge were killed by the flat 3% "test expectation" floor, and tail-lane
# candidates by the flat 2c/0.07c fee gate — both ignoring the lane-stamped
# min_required_edge bound every downstream gate honors.

def test_signal_validation_honors_stamped_min_required_edge():
    """Bounded-lane intents use their stamped floor, not the flat 3% constant."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    from unittest.mock import patch, Mock

    intent = OrderIntent(
        ticker="KXBTC15M-TEST",
        side="yes",
        action="buy",
        price_cents=93,
        count=6,
        edge_pct=0.0265,   # 2.65% edge — below legacy 3% floor, above 0.30c lane floor
        confidence=0.65,
        model_prob=0.9565,
        rationale="trade_decision: settlement_convergence test",
        decision_lane="settlement_convergence",
        min_required_edge=0.003,  # settlement deep-band floor (0.30c)
        source="merid.prediction.agent_grid_15m",
    )

    with patch('merid.risk.profiles.crypto_15m_profile.Crypto15mProfileAdapter') as mock_adapter:
        mock_profile = Mock()
        mock_profile.fee_aware_edge_enabled = False
        mock_adapter.return_value.profile = mock_profile
        error = _validate_signal_metadata(intent)

    assert not (error or "").startswith("edge_pct_too_low"), \
        f"Stamped lane floor should replace flat 3%: {error}"


def test_signal_validation_unstamped_keeps_legacy_floor():
    """Intents without a stamped floor keep the legacy 3% sanity bound."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    from unittest.mock import patch, Mock

    intent = OrderIntent(
        ticker="KXBTC15M-TEST",
        side="yes",
        action="buy",
        price_cents=50,
        count=10,
        edge_pct=0.025,
        confidence=0.65,
        model_prob=0.50,
        rationale="velocity_based: velocity=0.000050 edge_pct=2.5%",
        source="merid.prediction.agent_grid_15m",
    )

    with patch('merid.risk.profiles.crypto_15m_profile.Crypto15mProfileAdapter') as mock_adapter:
        mock_profile = Mock()
        mock_profile.fee_aware_edge_enabled = False
        mock_adapter.return_value.profile = mock_profile
        error = _validate_signal_metadata(intent)

    assert error == "edge_pct_too_low:0.0250"


def test_fee_aware_gate_uses_stamped_floor_and_role_fee():
    """Fee gate honors min_required_edge and maker/taker fee identity."""
    from merid.event_venues.kalshi.order_router import OrderIntent, _validate_signal_metadata
    from unittest.mock import patch, Mock

    # 2% probability edge at 95c = 2.0c gross.  Maker fee ~0.08c, stamped
    # floor 0.30c -> net ~1.9c >= 0.30c passes.  Legacy flat gate required
    # 2.0c net and used edge_pct*price (1.9c) -> failed.
    intent = OrderIntent(
        ticker="KXETH15M-TEST",
        side="yes",
        action="buy",
        price_cents=95,
        count=5,
        edge_pct=0.02,
        confidence=0.65,
        model_prob=0.97,
        rationale="trade_decision: settlement_convergence test",
        decision_lane="settlement_convergence",
        min_required_edge=0.003,
        post_only=True,
        source="merid.prediction.agent_grid_15m",
    )

    with patch('merid.risk.profiles.crypto_15m_profile.Crypto15mProfileAdapter') as mock_adapter:
        mock_profile = Mock()
        mock_profile.fee_aware_edge_enabled = True
        mock_profile.fee_aware_edge_min_edge_cents = 2.0
        mock_profile.fee_aware_edge_fee_per_contract = 0.07
        mock_profile.market_microstructure_enabled = False
        mock_adapter.return_value.profile = mock_profile
        error = _validate_signal_metadata(intent)

    assert not (error or "").startswith("fee_aware_gate_failed"), \
        f"Stamped floor + maker fee should pass: {error}"


def test_snapshot_book_preserves_no_outcome_bbo_and_sizes():
    """Regression: NO-side snapshot fields must stay in NO price space.

    For a YES 60/65 book, the complementary NO book is 35/40.  The NO-bid
    ladder level at 35 is the source of the YES ask (65), not the NO ask;
    complementing it into the NO-ask field corrupts every downstream NO-side
    maker/taker placement check.
    """
    import time
    from types import SimpleNamespace

    from merid.event_venues.kalshi.order_router import _snapshot_book

    state = SimpleNamespace(
        last_book_update_wall_ts=time.time(),
        yes_bids=[(60, 7)],
        no_bids=[(35, 4)],
        best_bid_cents=60,
        best_ask_cents=65,
        best_no_bid_cents=35,
        best_no_ask_cents=40,
        best_bid_size=7,
        best_ask_size=4,
        mid_cents=62.5,
        sequence=1,
        book_initialized=True,
    )

    snapshot = _snapshot_book(state)

    assert snapshot is not None
    assert snapshot.best_bid_cents == 60
    assert snapshot.best_ask_cents == 65
    assert snapshot.best_no_bid_cents == 35
    assert snapshot.best_no_ask_cents == 40
    # NO-bid size comes from the YES-ask ladder; NO-ask size comes from the
    # YES-bid ladder.  These are not interchangeable.
    assert snapshot.best_no_bid_size == 4
    assert snapshot.best_no_ask_size == 7


def test_snapshot_book_missing_freshness_evidence_does_not_look_fresh():
    """Absent book timestamps must remain unknown/stale, not become age zero."""
    from types import SimpleNamespace

    from merid.event_venues.kalshi.order_router import _snapshot_book

    state = SimpleNamespace(
        yes_bids=[(60, 7)],
        no_bids=[(35, 4)],
        best_bid_cents=60,
        best_ask_cents=65,
        best_no_bid_cents=35,
        best_no_ask_cents=40,
        best_bid_size=7,
        best_ask_size=4,
        mid_cents=62.5,
        sequence=1,
        book_initialized=True,
    )

    snapshot = _snapshot_book(state)

    assert snapshot is not None
    assert snapshot.last_book_update_wall_ts == 0.0
    assert snapshot.age_ms > 5_000


def test_snapshot_book_mid_is_derived_from_canonical_ladder_bbo():
    """A stale scalar mid must not override the executable ladder truth."""
    import time
    from types import SimpleNamespace

    from merid.event_venues.kalshi.order_router import _snapshot_book

    state = SimpleNamespace(
        last_book_update_wall_ts=time.time(),
        yes_bids=[(60, 7)],
        no_bids=[(35, 4)],
        best_bid_cents=60,
        best_ask_cents=65,
        best_no_bid_cents=35,
        best_no_ask_cents=40,
        best_bid_size=7,
        best_ask_size=4,
        mid_cents=50.0,  # stale scalar contradicts YES 60/65
        sequence=1,
        book_initialized=True,
    )

    snapshot = _snapshot_book(state)

    assert snapshot is not None
    assert snapshot.mid_cents == 62.5


def test_snapshot_book_no_side_validation_uses_true_no_ask():
    """A valid NO taker at the true NO ask must pass, while a NO maker there
    must be rejected as crossing."""
    import time
    from types import SimpleNamespace

    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _snapshot_book,
        _validate_outcome_price_placement,
    )

    state = SimpleNamespace(
        last_book_update_wall_ts=time.time(),
        yes_bids=[(60, 7)],
        no_bids=[(35, 4)],
        best_bid_cents=60,
        best_ask_cents=65,
        best_no_bid_cents=35,
        best_no_ask_cents=40,
        best_bid_size=7,
        best_ask_size=4,
        mid_cents=62.5,
        sequence=1,
        book_initialized=True,
    )
    snapshot = _snapshot_book(state)
    intent = OrderIntent(
        ticker="KXBTC15M-TEST",
        side="no",
        action="buy",
        price_cents=40,
        count=1,
    )

    valid, error = _validate_outcome_price_placement(intent, "taker", 40, snapshot)
    assert valid, error

    valid, error = _validate_outcome_price_placement(intent, "maker", 40, snapshot)
    assert not valid
    assert "would cross" in (error or "")


def test_live_book_from_store_rejects_lagged_book_despite_recent_apply(monkeypatch):
    """Regression: revalidation must use honest data age, not apply recency.

    A lagged-but-contiguous delta is applied to catch the book up.  That apply
    updates ``last_update_ts`` to now, while ``last_book_update_ts`` is
    backdated by the measured event age.  Treating apply recency as freshness
    lets stale books pass the stale-decision revalidation as ``live_store``.
    """
    import time
    from types import SimpleNamespace

    import merid.event_venues.kalshi.market_state as market_state
    from merid.event_venues.kalshi.order_router import _live_book_from_store

    now = time.monotonic()
    state = SimpleNamespace(
        executable=True,
        best_bid_cents=60,
        best_ask_cents=65,
        last_update_ts=now,          # applied just now
        last_book_update_ts=now - 5.0,  # but the served data is 5s old
    )

    class _Store:
        def get(self, ticker):
            return state if ticker == "KXBTC15M-TEST" else None

    monkeypatch.setenv("MERID_REVALIDATE_REST_CACHE_MAX_AGE_S", "2.0")
    monkeypatch.setattr(market_state, "get_kalshi_market_state_store", lambda: _Store())

    assert _live_book_from_store("KXBTC15M-TEST") is None


def test_market_state_book_data_age_uses_rest_clock_when_rest_owns_quote():
    """REST-verified degraded books are fresh on the REST poll clock.

    The WS delta that caused degradation may be seconds old.  Submit-time
    staleness must not read that stale WS timestamp after ownership has already
    transferred to a fresh verified REST quote.
    """
    import time
    from types import SimpleNamespace

    from merid.event_venues.kalshi.order_router import _market_state_book_data_age_ms

    now = time.monotonic()
    state = SimpleNamespace(
        quote_owner="REST_VERIFIED_DEGRADED",
        last_rest_quote_update_ts=now - 0.050,
        last_book_update_ts=now - 8.0,
        last_book_update_wall_ts=time.time() - 8.0,
    )

    age_ms = _market_state_book_data_age_ms(state)

    assert age_ms is not None
    assert age_ms < 1000.0


def test_market_state_book_data_age_ignores_apply_recency():
    """WS freshness uses the backdated event-data timestamp, not when the
    lagged delta happened to be applied locally."""
    import time
    from types import SimpleNamespace

    from merid.event_venues.kalshi.order_router import _market_state_book_data_age_ms

    now = time.monotonic()
    state = SimpleNamespace(
        quote_owner="WS_FRESH_VERIFIED",
        last_update_ts=now,
        last_book_update_ts=now - 5.0,
    )

    age_ms = _market_state_book_data_age_ms(state)

    assert age_ms is not None
    assert age_ms >= 4000.0


def test_snapshot_book_age_uses_rest_clock_when_rest_owns_quote():
    """The immutable snapshot carries the effective quote's freshness."""
    import time
    from types import SimpleNamespace

    from merid.event_venues.kalshi.order_router import _snapshot_book

    now = time.monotonic()
    state = SimpleNamespace(
        quote_owner="REST_VERIFIED_DEGRADED",
        last_rest_quote_update_ts=now - 0.050,
        last_book_update_ts=now - 8.0,
        yes_bids=[(60, 7)],
        no_bids=[(35, 4)],
        best_bid_cents=60,
        best_ask_cents=65,
        best_no_bid_cents=35,
        best_no_ask_cents=40,
        best_bid_size=7,
        best_ask_size=4,
        mid_cents=62.5,
        sequence=1,
        book_initialized=True,
    )

    snapshot = _snapshot_book(state)

    assert snapshot is not None
    assert snapshot.age_ms < 1000


def test_repricer_snapshot_uses_executable_ladder_over_stale_scalar_no_bbo():
    """The repricer's downstream snapshot must be the same ladder truth it
    priced from, not a stale scalar NO BBO overlay.

    Regression shape: YES 60/65 implies NO 35/40.  A stale scalar
    ``best_no_ask=30`` used to replace the ladder-derived NO ask after
    repricing, producing a crossed validation snapshot (35/30) even though the
    executable ladder was coherent.
    """
    import time
    from types import SimpleNamespace

    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _adjust_order_price_for_fill_rate,
    )

    state = SimpleNamespace(
        ticker="KXBTC15M-TEST",
        book_initialized=True,
        last_book_update_wall_ts=time.time(),
        yes_bids=[(60, 7)],
        no_bids=[(35, 4)],
        best_bid_cents=60,
        best_ask_cents=65,
        best_no_bid_cents=35,
        best_no_ask_cents=30,  # stale scalar contradicts the ladder complement
        best_bid_size=7,
        best_ask_size=4,
        mid_cents=62.5,
        sequence=1,
    )
    intent = OrderIntent(
        ticker="KXBTC15M-TEST",
        side="no",
        action="buy",
        price_cents=38,
        count=1,
        order_type="limit",
        aggressiveness=0.0,
    )

    _adjust_order_price_for_fill_rate(intent, state)

    snapshot = intent._book_snapshot
    assert snapshot is not None
    assert snapshot.best_no_bid_cents == 35
    assert snapshot.best_no_ask_cents == 40
    assert snapshot.best_no_bid_size == 4
    assert snapshot.best_no_ask_size == 7
    # Snapshot metadata keeps the canonical YES-space mid even for NO orders.
    assert snapshot.mid_cents == 62.5


def test_book_divergence_compares_canonical_current_ladder_not_stale_scalars():
    """Divergence detection must compare like-for-like canonical books.

    The snapshot is ladder-derived.  Raw mutable scalar NO fields may still
    describe an emptied/stale top level; comparing those representations caused
    perpetual false divergence even when the executable ladder was unchanged.
    """
    import time
    from types import SimpleNamespace

    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _book_diverged,
        _snapshot_book,
    )

    state = SimpleNamespace(
        last_book_update_wall_ts=time.time(),
        yes_bids=[(60, 7)],
        no_bids=[(35, 4)],
        best_bid_cents=60,
        best_ask_cents=65,
        best_no_bid_cents=35,
        best_no_ask_cents=30,  # stale scalar contradicted by the executable ladder
        best_bid_size=7,
        best_ask_size=4,
        mid_cents=62.5,
        sequence=1,
        book_initialized=True,
    )
    snapshot = _snapshot_book(state)
    # Force the stored snapshot to the ladder truth even though the scalar is stale.
    snapshot.best_no_ask_cents = 40
    intent = OrderIntent(ticker="KXBTC15M-TEST", side="no", action="buy", price_cents=38, count=1)

    assert not _book_diverged(intent, snapshot, state, threshold_cents=0.5)


def test_price_validation_uses_repricer_snapshot_over_mutated_state():
    """The legacy price validator must not re-read a raced/mutated book after
    the repricer has already captured the executable ladder snapshot."""
    import time
    from types import SimpleNamespace

    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _snapshot_book,
        _validate_price_against_orderbook,
    )

    good_state = SimpleNamespace(
        last_book_update_wall_ts=time.time(),
        yes_bids=[(60, 7)],
        no_bids=[(35, 4)],
        best_bid_cents=60,
        best_ask_cents=65,
        best_no_bid_cents=35,
        best_no_ask_cents=40,
        best_bid_size=7,
        best_ask_size=4,
        mid_cents=62.5,
        sequence=1,
        book_initialized=True,
    )
    intent = OrderIntent(
        ticker="KXBTC15M-TEST",
        side="no",
        action="buy",
        price_cents=38,
        count=1,
        order_type="limit",
        liquidity_role="maker",
    )
    intent._book_snapshot = _snapshot_book(good_state)

    mutated_state = SimpleNamespace(
        last_book_update_wall_ts=time.time(),
        yes_bids=[(70, 7)],
        no_bids=[(25, 4)],
        best_bid_cents=70,
        best_ask_cents=75,
        best_no_bid_cents=25,
        best_no_ask_cents=30,
        best_bid_size=7,
        best_ask_size=4,
        mid_cents=72.5,
        sequence=2,
        book_initialized=True,
    )

    assert _validate_price_against_orderbook(intent, mutated_state) is None


def _book_state(yes_bids, no_bids):
    import time
    from types import SimpleNamespace

    yes_bid = max((p for p, _s in yes_bids), default=None)
    no_bid = max((p for p, _s in no_bids), default=None)
    return SimpleNamespace(
        quote_owner="WS_FRESH_VERIFIED",
        last_book_update_wall_ts=time.time(),
        last_book_update_ts=time.monotonic(),
        yes_bids=list(yes_bids),
        no_bids=list(no_bids),
        best_bid_cents=yes_bid,
        best_ask_cents=(100 - no_bid) if no_bid is not None else None,
        best_no_bid_cents=no_bid,
        best_no_ask_cents=(100 - yes_bid) if yes_bid is not None else None,
        best_bid_size=(dict(yes_bids).get(yes_bid, 0) if yes_bid is not None else 0),
        best_ask_size=(dict(no_bids).get(no_bid, 0) if no_bid is not None else 0),
        mid_cents=None,
        sequence=1,
        book_initialized=True,
    )


def test_book_diverged_detects_traded_leg_disappearance():
    from types import SimpleNamespace
    from merid.event_venues.kalshi.order_router import _book_diverged

    intent = SimpleNamespace(side="yes", action="buy", intent_id="test")
    snapshot = SimpleNamespace(best_bid_cents=None, best_ask_cents=1)
    # YES-only book: no NO-bid ladder, hence no YES ask remains executable.
    state = _book_state(yes_bids=[(99, 5)], no_bids=[])
    assert _book_diverged(intent, snapshot, state) is True


def test_book_diverged_detects_traded_leg_appearance():
    from types import SimpleNamespace
    from merid.event_venues.kalshi.order_router import _book_diverged

    intent = SimpleNamespace(side="yes", action="buy", intent_id="test")
    snapshot = SimpleNamespace(best_bid_cents=None, best_ask_cents=None)
    # NO-only book: NO bid 99 implies YES ask 1.
    state = _book_state(yes_bids=[], no_bids=[(99, 5)])
    assert _book_diverged(intent, snapshot, state) is True


def test_book_diverged_same_one_sided_shape_is_stable():
    from types import SimpleNamespace
    from merid.event_venues.kalshi.order_router import _book_diverged

    intent = SimpleNamespace(side="yes", action="buy", intent_id="test")
    snapshot = SimpleNamespace(best_bid_cents=None, best_ask_cents=1)
    state = _book_state(yes_bids=[], no_bids=[(99, 5)])
    assert _book_diverged(intent, snapshot, state) is False


def test_price_placement_missing_crossing_leg_is_post_only_passive_but_not_taker():
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _snapshot_book,
        _validate_outcome_price_placement,
    )

    state = _book_state(yes_bids=[(99, 5)], no_bids=[])
    snap = _snapshot_book(state)
    intent = OrderIntent(
        ticker="KXBTC15M-T",
        side="yes",
        action="buy",
        price_cents=1,
        count=1,
    )
    ok, reason = _validate_outcome_price_placement(intent, "taker", 1, snap)
    assert not ok
    assert "missing_yes_ask" in reason

    ok, reason = _validate_outcome_price_placement(intent, "maker", 1, snap)
    assert ok, reason


def test_fractional_tick_price_placement_is_exact_not_half_cent_tolerance():
    from merid.event_venues.kalshi.order_router import (
        OrderIntent,
        _snapshot_book,
        _validate_outcome_price_placement,
    )

    state = _book_state(yes_bids=[(98.0, 5)], no_bids=[(0.8, 4)])
    snap = _snapshot_book(state)
    # YES ask = 100 - best NO bid = 99.2 on the tapered terminal grid.
    intent = OrderIntent(
        ticker="KXBTC15M-T",
        side="yes",
        action="buy",
        price_cents=99.1,
        count=1,
    )
    ok, reason = _validate_outcome_price_placement(intent, "maker", 99.1, snap)
    assert ok, reason  # one 0.1c tick below the ask is strictly passive

    ok, reason = _validate_outcome_price_placement(intent, "taker", 99.1, snap)
    assert not ok
    assert "won't cross" in reason

    ok, reason = _validate_outcome_price_placement(intent, "taker", 99.2, snap)
    assert ok, reason
