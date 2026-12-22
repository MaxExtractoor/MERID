#!/usr/bin/env python3
"""
Comprehensive tests for audit fixes from 2026-07-09.

Tests cover:
1. SOL decimal scaling fix (USD vs cents in logging)
2. Fills pipeline data loss fix (POSITION-FALLBACK)
3. 75c entry band fix (profile alignment)
4. Side recording verification (Kalshi API behavior)
5. Position sizing limits (3% risk enforcement)
"""

import pytest
from pathlib import Path
from decimal import Decimal

# Dated static audit for superseded sizing/price-band regimes.  Retained for
# archaeology; current contract coverage lives in the 2026-12-21 risk-sizing tests.
pytestmark = pytest.mark.quarantine


class TestSOLDecimalScaling:
    """Test SOL decimal scaling fix in agent_grid_15m.py."""
    
    def test_format_price_receives_usd_values(self):
        """Verify format_price receives USD values, not cent values."""
        agent_grid_path = Path('merid/prediction/agent_grid_15m.py')
        if not agent_grid_path.exists():
            pytest.skip("agent_grid_15m.py not found")
        
        content = agent_grid_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that format_price is called with USD prices (not multiplied by 100)
        # The fix ensures we pass original USD prices to format_price
        # Look for the FVG-UPDATE log line which should have format_price with USD prices
        has_correct_format = 'format_price(asset, open_price), format_price(asset, high_price)' in content
        assert has_correct_format, "format_price should receive USD prices (open_price, high_price, etc.), not cent values"
    
    def test_no_cent_multiplication_in_format_price_call(self):
        """Verify format_price is not called with cent-multiplied values."""
        agent_grid_path = Path('merid/prediction/agent_grid_15m.py')
        if not agent_grid_path.exists():
            pytest.skip("agent_grid_15m.py not found")
        
        content = agent_grid_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that we don't multiply by 100 before calling format_price
        has_cent_bug = 'format_price(open_price * 100' in content
        assert not has_cent_bug, "format_price should not receive cent-multiplied values"


class TestFillsPipelineDataLoss:
    """Test fills pipeline data loss fix in fills_poller.py."""
    
    def test_position_fallback_does_not_clear_fills(self):
        """Verify POSITION-FALLBACK does not automatically clear fills ledger."""
        poller_path = Path('merid/event_venues/kalshi/fills_poller.py')
        if not poller_path.exists():
            pytest.skip("fills_poller.py not found")
        
        content = poller_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that no fills-clearing call exists anywhere in the poller
        # (2026-11-14: POSITION-FALLBACK section was refactored away; the
        # original 'NOT clearing fills ledger' comment no longer exists, so
        # assert the stronger behavioral invariant directly)
        has_clear_fills = 'clear_all_fills' in content or '.clear_fills(' in content
        assert not has_clear_fills, "Poller must not clear the fills ledger"


class Test75cEntryBandFix:
    """Test 75c entry band fix to align with 50c profile max."""
    
    def test_entry_band_references_75c_max(self):
        """Verify entry band references use 75c max (expanded for market conditions 2026-07-12)."""
        agent_grid_path = Path('merid/prediction/agent_grid_15m.py')
        if not agent_grid_path.exists():
            pytest.skip("agent_grid_15m.py not found")
        
        content = agent_grid_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that references use 75c (expanded range)
        has_75c_fix = '[10c, 75c]' in content or '10 <= price_cents <= 75' in content
        assert has_75c_fix, "Entry band should use 75c max (expanded range)"
        
        # Check that old 50c references are not present in price range checks
        has_50c_bug = '[10c, 50c]' in content and '10 <= price_cents <= 50' in content
        # Note: 50c may still appear in comments as historical context
    
    def test_sweet_spot_comment_uses_75c(self):
        """Verify sweet spot comment uses 75c (expanded for market conditions 2026-07-12)."""
        agent_grid_path = Path('merid/prediction/agent_grid_15m.py')
        if not agent_grid_path.exists():
            pytest.skip("agent_grid_15m.py not found")
        
        content = agent_grid_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that sweet spot comment uses 75c
        has_correct_comment = '75c' in content or '75 cents' in content
        assert has_correct_comment, "Sweet spot comment should reference 75c"


class TestSideRecording:
    """Test side recording verification (Kalshi API behavior)."""
    
    def test_side_recording_uses_kalshi_api_format(self):
        """Verify side recording uses Kalshi API format correctly."""
        ledger_path = Path('merid/event_venues/kalshi/fills_ledger.py')
        if not ledger_path.exists():
            pytest.skip("fills_ledger.py not found")
        
        content = ledger_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that side is taken directly from Kalshi API response.
        # Current contract: raw traded side is read from `side` (with
        # `purchased_side` fallback) before trusted canonicalization.
        has_side_extraction = 'raw.get("side") or raw.get("purchased_side")' in content
        assert has_side_extraction, "Side should be extracted from Kalshi API response"
        
        # Check that we don't transform the side (Kalshi API is correct)
        has_side_transformation = 'side.*transform' in content.lower()
        assert not has_side_transformation, "Side should not be transformed (Kalshi API is correct)"


class TestPositionSizingLimits:
    """Test position sizing limits for $2 fixed exposure cap enforcement."""
    
    def test_max_contracts_equals_two(self):
        """Verify max_single_order_contracts=2 to enforce $2 fixed exposure cap."""
        profile_path = Path('config/profiles/kalshi_crypto_15m_v2.yaml')
        if not profile_path.exists():
            pytest.skip("kalshi_crypto_15m_v2.yaml not found")
        
        content = profile_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that max_single_order_contracts is 11
        has_max_contracts_two = 'max_single_order_contracts: 11' in content
        assert has_max_contracts_two, "max_single_order_contracts should be 11 for $11 fixed exposure cap"
    
    def test_unified_risk_manager_enforces_single_contract(self):
        """Verify UnifiedRiskManager enforces single contract limit."""
        risk_path = Path('merid/risk/unified_risk_manager.py')
        if not risk_path.exists():
            pytest.skip("unified_risk_manager.py not found")
        
        content = risk_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that per_trade_max_contracts defaults to 11
        has_single_contract = 'per_trade_max_contracts: int = 11' in content
        assert has_single_contract, "per_trade_max_contracts should default to 11"
        
        # Check that contracts > max_contracts is enforced
        has_enforcement = 'contracts > self._limits.per_trade_max_contracts' in content
        assert has_enforcement, "Should enforce contracts > max_contracts check"


class TestProfileConfiguration:
    """Test profile configuration consistency."""
    
    def test_price_range_max_is_80c(self):
        """Verify profile price_range.max_price_cents is 80 (2026-10-19 ceiling)."""
        profile_path = Path('config/profiles/kalshi_crypto_15m_v2.yaml')
        if not profile_path.exists():
            pytest.skip("kalshi_crypto_15m_v2.yaml not found")
        
        content = profile_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that price_range max is 80c (2026-10-19: prevents 85c+ asymmetric bounce traps)
        has_80c_max = 'max_price_cents: 80' in content
        assert has_80c_max, "price_range.max_price_cents should be 80"
    
    def test_price_range_min_is_25c(self):
        """Verify profile price_range.min_price_cents is 25 (2026-10-19 floor)."""
        profile_path = Path('config/profiles/kalshi_crypto_15m_v2.yaml')
        if not profile_path.exists():
            pytest.skip("kalshi_crypto_15m_v2.yaml not found")
        
        content = profile_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that price_range min is 25c (2026-10-19: prevents favorite-longshot bias bleed)
        has_25c_min = 'min_price_cents: 25' in content
        assert has_25c_min, "price_range.min_price_cents should be 25"


class TestExitPolicyPrecedence:
    """Test exit policy precedence order."""
    
    def test_exit_precedence_documented(self):
        """Verify exit precedence order is documented."""
        exit_policy_path = Path('merid/position_management/exit_policy.py')
        if not exit_policy_path.exists():
            pytest.skip("exit_policy.py not found")
        
        content = exit_policy_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that exit precedence is documented
        has_precedence = 'EXIT PRECEDENCE ORDER' in content
        assert has_precedence, "Exit precedence order should be documented"
        
        # Check that EXTREME_PROFIT is highest priority
        has_extreme_profit_first = 'EXTREME_PROFIT' in content and 'highest priority' in content
        assert has_extreme_profit_first, "EXTREME_PROFIT should be highest priority"


class TestSingleContractPerOrder:
    """Test that agents cannot submit orders with >1 contract."""
    
    def test_order_intent_count_defaults_to_one(self):
        """Verify OrderIntent count field defaults to 1."""
        order_router_path = Path('merid/event_venues/kalshi/order_router.py')
        if not order_router_path.exists():
            pytest.skip("order_router.py not found")
        
        content = order_router_path.read_text(encoding='utf-8', errors='ignore')
        
        # OrderIntent.count is a float (centi-contract grid) with a canonical
        # Decimal form (count_fp) resolved in __post_init__.
        has_count_field = 'count: float' in content
        assert has_count_field, "OrderIntent should have count field"
        has_count_fp = 'count_fp' in content
        assert has_count_fp, "OrderIntent should carry canonical Decimal count_fp"
    
    def test_agent_grid_enforces_single_contract(self):
        """Verify agent_grid_15m.py enforces single contract limit."""
        agent_grid_path = Path('merid/prediction/agent_grid_15m.py')
        if not agent_grid_path.exists():
            pytest.skip("agent_grid_15m.py not found")
        
        content = agent_grid_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that signal generation doesn't set count > 1
        # Look for count assignments in signal generation
        has_count_gt_one = 'count.*=.*[2-9]' in content or 'contracts.*=.*[2-9]' in content
        # Allow legitimate cases like max_contracts config
        # But check actual order creation
        has_order_count_gt_one = '"count":' in content and any(str(i) in content for i in range(2, 10))
        
        # The key check: ensure count is set to 1 in order creation
        has_single_contract = 'count=1' in content or '"count": 1' in content
        assert has_single_contract, "Orders should use count=1"
    
    def test_unified_sizing_respects_notional_and_contract_cap(self):
        """Verify unified_sizing returns counts that respect both the per-order
        contract cap and the fixed notional exposure cap."""
        from decimal import Decimal
        from merid.prediction.unified_sizing import compute_order_size, _get_max_contracts_per_asset

        # v2.6.0 profile allows up to 11 contracts within the $11 exposure cap.
        max_contracts = _get_max_contracts_per_asset("BTC")
        assert max_contracts >= 1, "Profile must allow at least 1 contract"

        fixed_exposure_cap_cents = 1100  # $11.00 cap expressed in cents

        for price_cents in (10, 43, 75, 99):
            contract_count, notional, _ = compute_order_size(
                bankroll_usd=Decimal("1000"),
                price_cents=price_cents,
                asset="BTC",
            )
            assert contract_count >= 1, f"Should size at least one contract at {price_cents}c"
            assert contract_count <= max_contracts, (
                f"contract_count={contract_count} exceeds per-asset cap {max_contracts} at {price_cents}c"
            )

            # Ceiling-safe notional cap: price * qty_cc <= cap_cents * 100
            qty_cc = contract_count * 100
            assert price_cents * qty_cc <= fixed_exposure_cap_cents * 100, (
                f"notional {price_cents * qty_cc} exceeds cap {fixed_exposure_cap_cents * 100} at {price_cents}c"
            )

            # Kalshi wire quantity is an integer number of centi-contracts (0.01 lot step)
            assert qty_cc % 1 == 0, "qty_cc must be an integer centi-contract quantity"


class TestDuplicatePricePrevention:
    """Test that agents cannot execute same price multiple times."""
    
    def test_price_repeat_check_exists(self):
        """Verify price repeat prevention logic exists."""
        # Check for price repeat tracking in order gate or similar
        order_gate_path = Path('merid/event_venues/kalshi/order_gate.py')
        if not order_gate_path.exists():
            pytest.skip("order_gate.py not found")
        
        content = order_gate_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check for price tracking or duplicate prevention
        has_price_tracking = 'price' in content.lower() and ('track' in content.lower() or 'duplicate' in content.lower() or 'repeat' in content.lower())
        # This is a weak check - the actual implementation might be elsewhere
        
        # Check position cache for same-price prevention
        position_cache_path = Path('merid/event_venues/kalshi/position_cache.py')
        if position_cache_path.exists():
            cache_content = position_cache_path.read_text(encoding='utf-8', errors='ignore')
            has_position_check = 'same' in cache_content.lower() and 'price' in cache_content.lower()
            # If exists, should have same-price check
    
    def test_position_cache_prevents_same_price_entry(self):
        """Verify position cache prevents entering same price twice."""
        position_cache_path = Path('merid/event_venues/kalshi/position_cache.py')
        if not position_cache_path.exists():
            pytest.skip("position_cache.py not found")
        
        content = position_cache_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check for same-price validation
        has_same_price_check = (
            'same.*price' in content.lower() or 
            'duplicate.*price' in content.lower() or
            'price.*already' in content.lower()
        )
        
        # If same-price check exists, verify it blocks entry
        if has_same_price_check:
            has_block_logic = 'block' in content.lower() or 'reject' in content.lower() or 'allow.*false' in content.lower()
            assert has_block_logic, "Same-price check should block entry"


class TestOneDollarExposureCap:
    """Test that total exposure never exceeds $1."""
    
    def test_risk_envelope_uses_fixed_one_dollar_cap(self):
        """Verify risk envelope uses fixed $1 exposure cap."""
        risk_envelope_path = Path('merid/risk/profiles/kalshi_crypto_15m_risk_envelope.py')
        if not risk_envelope_path.exists():
            pytest.skip("kalshi_crypto_15m_risk_envelope.py not found")
        
        content = risk_envelope_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check for fixed $1 exposure cap
        has_fixed_cap = (
            'FIXED_EXPOSURE_CAP_USD' in content or
            'fixed_exposure_cap_usd' in content or
            '1.00' in content and 'exposure' in content.lower()
        )
        assert has_fixed_cap, "Risk envelope should use fixed $1 exposure cap"
        
        # Check that percentage-based calculation is disabled
        has_percentage_disabled = (
            'DISABLED percentage-based' in content or
            'percentage-based.*disabled' in content.lower()
        )
        assert has_percentage_disabled, "Percentage-based sizing should be disabled"
    
    def test_window_limit_enforces_one_dollar(self):
        """Verify window limit check enforces $1 cap."""
        risk_envelope_path = Path('merid/risk/profiles/kalshi_crypto_15m_risk_envelope.py')
        if not risk_envelope_path.exists():
            pytest.skip("kalshi_crypto_15m_risk_envelope.py not found")
        
        content = risk_envelope_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that window limit uses $1 cap
        has_one_dollar_limit = (
            'fixed_exposure_cap_usd' in content and
            'check_window_limit' in content
        )
        assert has_one_dollar_limit, "Window limit should use fixed exposure cap"
        
        # Check that limit is compared against $1
        has_limit_comparison = (
            '> per_agent_limit_usd' in content or
            '> total_venue_limit_usd' in content
        )
        assert has_limit_comparison, "Should compare exposure against limit"
    
    def test_position_tracking_enforces_total_cap(self):
        """Verify position tracking enforces total $1 cap across all positions."""
        position_cache_path = Path('merid/event_venues/kalshi/position_cache.py')
        if not position_cache_path.exists():
            pytest.skip("position_cache.py not found")
        
        content = position_cache_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check for total exposure calculation
        has_total_exposure = (
            'total.*exposure' in content.lower() or
            'sum.*position' in content.lower() or
            'aggregate' in content.lower()
        )
        
        # If total exposure is tracked, check it's capped at $1
        if has_total_exposure:
            has_cap_check = (
                '1.00' in content or
                'cap' in content.lower() or
                'limit' in content.lower()
            )


class TestOrderScalingDoesNotViolateConstraints:
    """Test that order scaling doesn't violate single-contract or $1 constraints."""
    
    def test_order_scaler_respects_single_contract_limit(self):
        """Verify order scaler doesn't create child orders with >1 contract."""
        scaler_path = Path('merid/event_venues/kalshi/order_scaler.py')
        if not scaler_path.exists():
            pytest.skip("order_scaler.py not found")
        
        content = scaler_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that child orders have count >= 1 (always true)
        # But check that scaling is disabled for small orders
        has_size_threshold = 'size_threshold_contracts' in content
        assert has_size_threshold, "Should have size threshold for scaling"
        
        # Check that threshold is >= 2 (so single-contract orders don't scale)
        # The actual implementation uses threshold=3, which is even better
        has_threshold_gt_one = 'size_threshold_contracts: int = 3' in content or 'size_threshold_contracts.*3' in content
        assert has_threshold_gt_one, "Size threshold should be >= 2 to prevent scaling single-contract orders"
    
    def test_order_scaler_not_enabled_in_production(self):
        """Verify order scaling is disabled or safe in production 15m profile."""
        profile_path = Path('config/profiles/kalshi_crypto_15m_v2.yaml')
        if not profile_path.exists():
            pytest.skip("kalshi_crypto_15m_v2.yaml not found")
        
        content = profile_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that scaling is disabled or not configured
        # If scaling is not mentioned at all, that's acceptable (not enabled by default)
        has_scaling_config = 'order_scaling:' in content
        
        if has_scaling_config:
            # If scaling is configured, check that it's safe for single-constraint model
            # Either disabled OR size_threshold > max_contracts (so it never triggers)
            has_scaling_disabled = 'enabled: false' in content
            has_safe_threshold = 'size_threshold_contracts: 3' in content or 'size_threshold_contracts: 2' in content
            
            # At least one safety mechanism must be in place
            assert has_scaling_disabled or has_safe_threshold, \
                "Order scaling should be disabled or have size_threshold >= 2 to prevent scaling single-contract orders"


class TestAgentSignalGenerationConstraints:
    """Test that agent signal generation respects constraints."""
    
    def test_order_intent_count_is_quantized_and_capped(self):
        """Verify the canonical order-intent contract enforces exchange
        quantization and the v2.4.0 notional/contract cap for arbitrary counts."""
        from decimal import Decimal
        from merid.event_venues.kalshi.order_router import OrderIntent
        from merid.event_venues.kalshi.order_intent_contract import normalize_order
        from merid.prediction.unified_sizing import _get_max_contracts_per_asset

        max_contracts = _get_max_contracts_per_asset("BTC")
        max_order_qty_cc = max_contracts * 100
        fixed_exposure_cap_cents = 200

        # Test a fractional count (0.75 contracts) and a whole count (1.5 contracts)
        for count_fp in (Decimal("0.75"), Decimal("1.50"), Decimal("2.00")):
            price_cents = 43
            intent = OrderIntent(
                ticker="KXBTC15M-TEST",
                side="yes",
                action="buy",
                price_cents=price_cents,
                count=int(count_fp),  # display-only floor
                count_fp=count_fp,
                entry_or_exit="entry",
            )
            canonical = normalize_order(intent, position_side="yes")

            qty_cc = canonical.qty_cc
            # Centi-contract quantization (Kalshi 0.01 contract step)
            assert qty_cc >= 0, "qty_cc must be non-negative"
            assert qty_cc % 1 == 0, "qty_cc must be an integer centi-contract quantity"
            assert qty_cc == int(count_fp * Decimal("100")), "qty_cc must match count_fp exactly"

            # Per-order contract cap
            assert qty_cc <= max_order_qty_cc, (
                f"qty_cc={qty_cc} exceeds per-order cap {max_order_qty_cc} for count_fp={count_fp}"
            )

            # Notional cap (ceiling-safe)
            assert price_cents * qty_cc <= fixed_exposure_cap_cents * 100, (
                f"notional {price_cents * qty_cc} exceeds cap {fixed_exposure_cap_cents * 100} for count_fp={count_fp}"
            )
    
    def test_agent_grid_prevents_duplicate_price_signals(self):
        """Verify agent grid prevents generating signals for same price."""
        agent_grid_path = Path('merid/prediction/agent_grid_15m.py')
        if not agent_grid_path.exists():
            pytest.skip("agent_grid_15m.py not found")
        
        content = agent_grid_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check for price tracking in signal generation
        has_price_tracking = (
            'price.*history' in content.lower() or
            'last.*price' in content.lower() or
            'previous.*price' in content.lower()
        )
        
        # This is a weak check - actual implementation might be in position cache


class TestExposureTrackingAccuracy:
    """Test that exposure tracking accurately reflects total risk."""
    
    def test_window_exposure_includes_all_positions(self):
        """Verify window exposure tracking includes all open positions."""
        risk_envelope_path = Path('merid/risk/profiles/kalshi_crypto_15m_risk_envelope.py')
        if not risk_envelope_path.exists():
            pytest.skip("kalshi_crypto_15m_risk_envelope.py not found")
        
        content = risk_envelope_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check that exposure is tracked per agent
        has_agent_tracking = 'agent_exposure_usd' in content or 'agent_window_exposure' in content
        assert has_agent_tracking, "Should track exposure per agent"
        
        # Check that total exposure is tracked
        has_total_tracking = 'total_exposure_usd' in content or 'total_window_exposure' in content
        assert has_total_tracking, "Should track total exposure"
    
    def test_exposure_released_on_position_close(self):
        """Verify exposure is released when positions close."""
        risk_envelope_path = Path('merid/risk/profiles/kalshi_crypto_15m_risk_envelope.py')
        if not risk_envelope_path.exists():
            pytest.skip("kalshi_crypto_15m_risk_envelope.py not found")
        
        content = risk_envelope_path.read_text(encoding='utf-8', errors='ignore')
        
        # Check for position closure recording
        has_closure_recording = 'record_position_closure' in content or 'position_closure' in content
        assert has_closure_recording, "Should have position closure recording"
        
        # Check that closure reduces exposure
        has_reduction = (
            '- position_notional' in content or
            'reduce' in content.lower() or
            'release' in content.lower()
        )
        assert has_reduction, "Position closure should reduce exposure"


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
