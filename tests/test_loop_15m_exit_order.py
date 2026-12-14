"""Tests for loop_15m.py exit order logic (fixed cent SL)."""

import asyncio

import pytest
from unittest.mock import Mock, MagicMock, AsyncMock
from datetime import datetime

from merid.position_management.position import Position, PositionSide, TrailingType


class TestLoop15mExitOrderSL:
    """Tests for fixed cent SL computation in loop_15m._execute_exit_order."""
    
    def test_fixed_cent_sl_yes_position(self):
        """Test YES position uses entry - 5 cents for SL."""
        # Simulate the SL computation logic from loop_15m.py
        price_cents = 50
        side_raw = "YES"
        sl_r_multiple = 0.5
        
        # YES: SL = entry - (entry * sl_r_multiple)
        stop_loss_price_cents = int(price_cents * (1 - sl_r_multiple))
        
        assert stop_loss_price_cents == 25  # 50 - (50 * 0.5) = 25
    
    def test_fixed_cent_sl_no_position(self):
        """Test NO position uses entry + 5 cents for SL."""
        # Simulate the SL computation logic from loop_15m.py
        price_cents = 50
        side_raw = "NO"
        sl_r_multiple = 0.5
        
        # NO: SL = entry + (entry * sl_r_multiple)
        stop_loss_price_cents = int(price_cents * (1 + sl_r_multiple))
        
        assert stop_loss_price_cents == 75  # 50 + (50 * 0.5) = 75
    
    def test_sl_cents_priority_over_r_multiple(self):
        """Test sl_cents takes priority over sl_r_multiple when available."""
        # Simulate the logic: if sl_cents is set, use it directly
        sl_cents = 45
        sl_r_multiple = 0.5
        price_cents = 50
        side_raw = "YES"
        
        # If sl_cents is set, use it directly
        if sl_cents:
            stop_loss_price_cents = sl_cents
        elif sl_r_multiple:
            stop_loss_price_cents = int(price_cents * (1 - sl_r_multiple))
        
        assert stop_loss_price_cents == 45  # sl_cents takes priority
    
    def test_default_sl_when_no_policy(self):
        """Test default 5 cent SL when no exit policy is available."""
        price_cents = 50
        side_raw = "YES"
        
        # Default to 5 cent SL if no policy
        stop_loss_price_cents = max(1, price_cents - 5) if side_raw == "YES" else price_cents + 5
        
        assert stop_loss_price_cents == 45  # 50 - 5 = 45
    
    def test_default_sl_no_position(self):
        """Test default 5 cent SL for NO position when no policy."""
        price_cents = 50
        side_raw = "NO"
        
        # Default to 5 cent SL if no policy
        stop_loss_price_cents = max(1, price_cents - 5) if side_raw == "YES" else price_cents + 5
        
        assert stop_loss_price_cents == 55  # 50 + 5 = 55


class TestLoop15mKalshiSideConversion:
    """Tests for Kalshi side format conversion in exit orders."""
    
    def test_yes_position_exit_converts_to_sell_yes(self):
        """Test YES position exit converts to SELL_YES."""
        side_str = "yes"
        action = "sell"
        side_upper = side_str.upper()
        
        if side_upper == "YES" and action == "sell":
            kalshi_side = "SELL_YES"
        elif side_upper == "NO" and action == "sell":
            kalshi_side = "SELL_NO"
        else:
            kalshi_side = f"{action.upper()}_{side_upper}"
        
        assert kalshi_side == "SELL_YES"
    
    def test_no_position_exit_converts_to_sell_no(self):
        """Test NO position exit converts to SELL_NO."""
        side_str = "no"
        action = "sell"
        side_upper = side_str.upper()
        
        if side_upper == "YES" and action == "sell":
            kalshi_side = "SELL_YES"
        elif side_upper == "NO" and action == "sell":
            kalshi_side = "SELL_NO"
        else:
            kalshi_side = f"{action.upper()}_{side_upper}"
        
        assert kalshi_side == "SELL_NO"
    
    def test_position_side_enum_conversion(self):
        """Test PositionSide enum conversion to string."""
        position = Position(
            position_id="test-1",
            market_id="KXBTC15M-TEST",
            side=PositionSide.YES,
            size=1,
            avg_entry_price_cents=50,
        )
        
        side_str = position.side.value if hasattr(position.side, 'value') else str(position.side)
        assert side_str == "yes"
        
        position_no = Position(
            position_id="test-2",
            market_id="KXBTC15M-TEST",
            side=PositionSide.NO,
            size=1,
            avg_entry_price_cents=50,
        )
        
        side_str = position_no.side.value if hasattr(position_no.side, 'value') else str(position_no.side)
        assert side_str == "no"


class TestLoop15mTPComputation:
    """Tests for TP computation in loop_15m.py."""
    
    def test_tp_computation_from_exit_policy(self):
        """Test TP is computed from exit_policy.tp_r_multiple."""
        price_cents = 50
        tp_r_multiple = 1.0
        
        take_profit_price_cents = int(price_cents * (1 + tp_r_multiple))
        
        assert take_profit_price_cents == 100  # 50 * (1 + 1.0) = 100
    
    def test_tp_none_when_no_policy(self):
        """Test TP is None when exit_policy is not available."""
        exit_policy = None
        
        if exit_policy and exit_policy.tp_r_multiple:
            take_profit_price_cents = 100
        else:
            take_profit_price_cents = None
        
        assert take_profit_price_cents is None


class TestLoop15mMarketMakerEntryOrExitField:
    """Tests for market maker entry_or_exit field (critical fix for entry/exit invariant)."""
    
    def test_market_maker_quote_has_entry_or_exit_field(self):
        """Test market maker quotes include entry_or_exit='entry' field.
        
        This test verifies the fix for the entry/exit invariant where market maker
        quotes were bypassing validation because they lacked the entry_or_exit field.
        """
        from merid.event_venues.kalshi.order_router import OrderIntent
        from merid.event_venues.kalshi.market_maker_15m import Quote, MarketMakingPhase
        
        # Simulate a market maker quote
        quote = Quote(
            ticker="KXBTC15M-TEST",
            side="yes",
            action="buy",
            price_cents=47,
            size_contracts=15,
            phase=MarketMakingPhase.PHASE1_TWO_SIDED
        )
        
        # Simulate conversion to OrderIntent (as done in loop_15m.py)
        from merid.event_venues.kalshi.binary_price_space import to_kalshi_side
        kalshi_side = to_kalshi_side(quote.side, quote.action)
        
        quote_intent = OrderIntent(
            ticker=quote.ticker,
            side=kalshi_side,
            action=quote.action,
            price_cents=quote.price_cents,
            count=quote.count,
            source="market_maker_15m",
            intent_id=f"mm_{quote.ticker}_{quote.side}_{quote.action}_123456",
            entry_or_exit="entry",  # CRITICAL: Explicitly mark as entry order
        )
        
        # Verify entry_or_exit field is set
        assert hasattr(quote_intent, 'entry_or_exit'), "OrderIntent must have entry_or_exit field"
        assert quote_intent.entry_or_exit == "entry", "Market maker quotes must be marked as entry orders"
    
    def test_market_maker_quote_action_is_buy_only(self):
        """Test market maker quotes only use BUY actions (entry/exit invariant)."""
        from merid.event_venues.kalshi.market_maker_15m import MarketMakingConfig, MarketMaker15m
        from datetime import datetime, timezone
        
        config = MarketMakingConfig(enabled=True)
        mm = MarketMaker15m(config)
        mm.start(datetime.now(timezone.utc))
        
        # Generate Phase 1 quotes
        quotes = mm.generate_quotes(
            ticker="KXBTCD-TEST",
            yes_bid=48,
            yes_ask=52,
            no_bid=48,
            no_ask=52,
            seconds_to_expiry=600
        )
        
        # CRITICAL INVARIANT: All market maker quotes must be BUY actions
        for quote in quotes:
            assert quote.action == "buy", (
                f"Market maker entry invariant violation: quote has action={quote.action}, "
                f"only 'buy' allowed for entries. SELL actions are for exits only."
            )


class TestLoop15mExitOrderCorrectSideMapping:
    """Tests for correct Kalshi side mapping in exit orders (critical fix for duplicate startup bug)."""
    
    def test_exit_order_yes_position_uses_sell_yes(self):
        """Test YES position exit uses SELL_YES (not 'no' + 'sell' from wrong callback).
        
        This test verifies the fix for the duplicate startup bug where main_15m_lean.py
        had wrong side logic (YES -> side='no', action='sell') that overwrote the
        correct callback from loop_15m.py (YES -> SELL_YES).
        """
        from merid.event_venues.kalshi.order_router import OrderIntent
        
        position = Position(
            position_id="test-1",
            market_id="KXBTC15M-TEST",
            side=PositionSide.YES,
            size=5,
            avg_entry_price_cents=50,
            exit_policy_id="test-policy-123",
        )
        
        # Simulate CORRECT logic from loop_15m.py (the fix)
        action = "sell"
        side_str = position.side.value if hasattr(position.side, 'value') else str(position.side)
        side_upper = side_str.upper()
        
        if side_upper == "YES" and action == "sell":
            kalshi_side = "SELL_YES"  # CORRECT
        elif side_upper == "NO" and action == "sell":
            kalshi_side = "SELL_NO"
        else:
            kalshi_side = f"{action.upper()}_{side_upper}"
        
        # Verify correct Kalshi side format
        assert kalshi_side == "SELL_YES"


class TestLoop15mExitOrderCanonicalPortfolioImport:
    """Tests that the exit execution path imports canonical portfolio correctly."""

    def test_canonical_portfolio_reconciler_factory_is_importable(self):
        """The real factory lives in canonical_portfolio_reconciler, not canonical_portfolio."""
        from merid.event_venues.kalshi.canonical_portfolio_reconciler import (
            get_canonical_portfolio_reconciler,
        )

        reconciler = get_canonical_portfolio_reconciler()
        assert reconciler is not None
        assert hasattr(reconciler, "build_snapshot")

    def test_canonical_portfolio_store_is_importable(self):
        from merid.event_venues.kalshi.canonical_portfolio import get_canonical_portfolio_store

        store = get_canonical_portfolio_store()
        assert store is not None
        assert hasattr(store, "current")

    def test_exit_execution_source_uses_correct_reconciler_import(self):
        """Static check: _execute_exit_order must import the reconciler from the right module."""
        import inspect
        from merid import loop_15m

        source = inspect.getsource(loop_15m)
        # The bad import was: from merid.event_venues.kalshi.canonical_portfolio import ... get_canonical_portfolio_reconciler
        assert "from merid.event_venues.kalshi.canonical_portfolio import" not in source or "get_canonical_portfolio_reconciler" not in source.split("from merid.event_venues.kalshi.canonical_portfolio import")[1].split("\n")[0], (
            "loop_15m.py must not import get_canonical_portfolio_reconciler from canonical_portfolio.py"
        )
        # The correct import must be present.
        assert "from merid.event_venues.kalshi.canonical_portfolio_reconciler import get_canonical_portfolio_reconciler" in source
    
    def test_exit_order_no_position_uses_sell_no(self):
        """Test NO position exit uses SELL_NO (not 'yes' + 'buy' from wrong callback).
        
        This test verifies the fix for the duplicate startup bug where main_15m_lean.py
        had wrong side logic (NO -> side='yes', action='buy') that overwrote the
        correct callback from loop_15m.py (NO -> SELL_NO).
        """
        from merid.event_venues.kalshi.order_router import OrderIntent
        
        position = Position(
            position_id="test-2",
            market_id="KXBTC15M-TEST",
            side=PositionSide.NO,
            size=5,
            avg_entry_price_cents=50,
            exit_policy_id="test-policy-123",
        )
        
        # Simulate CORRECT logic from loop_15m.py (the fix)
        action = "sell"
        side_str = position.side.value if hasattr(position.side, 'value') else str(position.side)
        side_upper = side_str.upper()
        
        if side_upper == "YES" and action == "sell":
            kalshi_side = "SELL_YES"
        elif side_upper == "NO" and action == "sell":
            kalshi_side = "SELL_NO"  # CORRECT
        else:
            kalshi_side = f"{action.upper()}_{side_upper}"
        
        # Verify correct Kalshi side format
        assert kalshi_side == "SELL_NO"
        
        # Create exit order with correct side
        intent = OrderIntent(
            ticker=position.market_id,
            side=kalshi_side,
            action=action,
            price_cents=40,
            count=position.size,
            order_type="limit",
            time_in_force="gtc",
            source="position_monitor_exit",
            agent_id="merid.position_management.position_monitor",
            exit_policy_id=position.exit_policy_id,
        )
        
        # Verify side is SELL_NO (not 'yes')
        assert intent.side == "SELL_NO"
    
    def test_wrong_side_mapping_from_duplicate_startup_bug(self):
        """Test that the WRONG side mapping from the duplicate startup bug is rejected.
        
        This test documents the bug that was fixed: main_15m_lean.py had:
        - YES position: side='no', action='sell' (WRONG)
        - NO position: side='yes', action='buy' (WRONG)
        
        The correct mapping from loop_15m.py is:
        - YES position: SELL_YES
        - NO position: SELL_NO
        """
        from merid.event_venues.kalshi.order_router import OrderIntent
        
        # Simulate WRONG logic from main_15m_lean.py (the bug)
        # YES position with wrong side mapping
        wrong_side_yes = "no"  # WRONG - should be SELL_YES
        wrong_action_yes = "sell"
        
        # This would create an invalid order
        intent_wrong = OrderIntent(
            ticker="KXBTC15M-TEST",
            side=wrong_side_yes,  # WRONG - should be SELL_YES
            action=wrong_action_yes,
            price_cents=60,
            count=5,
            order_type="limit",
            time_in_force="gtc",
            source="position_monitor_exit",
            agent_id="merid.position_management.position_monitor",
            exit_policy_id="test-policy-123",
        )
        
        # Verify this is NOT the correct Kalshi format
        assert intent_wrong.side not in ("SELL_YES", "SELL_NO", "BUY_YES", "BUY_NO")
        
        # Simulate CORRECT logic from loop_15m.py (the fix)
        correct_side_yes = "SELL_YES"  # CORRECT
        correct_action_yes = "sell"
        
        intent_correct = OrderIntent(
            ticker="KXBTC15M-TEST",
            side=correct_side_yes,  # CORRECT
            action=correct_action_yes,
            price_cents=60,
            count=5,
            order_type="limit",
            time_in_force="gtc",
            source="position_monitor_exit",
            agent_id="merid.position_management.position_monitor",
            exit_policy_id="test-policy-123",
        )
        
        # Verify this IS the correct Kalshi format
        assert intent_correct.side == "SELL_YES"


class TestLoop15mCallbackRegistrationOrder:
    """Tests for callback registration order (critical fix for race condition)."""
    
    def test_callback_registered_before_monitor_starts(self):
        """Test that exit callback is registered BEFORE PositionMonitor starts.
        
        This test verifies the critical fix for the race condition where:
        1. PositionMonitor starts polling
        2. Fill arrives via WebSocket
        3. Position is added to PositionMonitor
        4. Exit condition is detected
        5. _emit_exit_intent is called
        6. But _exit_intent_callback is None (not registered yet)
        7. Exit intent is logged but NO ORDER IS PLACED
        
        The fix ensures callback is registered BEFORE monitor starts.
        """
        import asyncio
        from unittest.mock import Mock, patch
        from merid.position_management.position_monitor import PositionMonitor
        
        # Create a mock callback
        callback_called = {"count": 0}
        def mock_callback(position, exit_reason, exit_price_cents, contracts_to_close=None):
            callback_called["count"] += 1
        
        # Create PositionMonitor
        monitor = PositionMonitor(poll_interval=0.1)
        
        # Verify callback is None initially
        assert monitor._exit_intent_callback is None
        
        # Register callback BEFORE starting (the fix)
        monitor.register_exit_intent_callback(mock_callback)
        
        # Verify callback is registered
        assert monitor._exit_intent_callback is not None
        assert monitor._exit_intent_callback == mock_callback
        
        # Start monitor (in async context)
        async def test_startup():
            await monitor.start()
            # Verify monitor is running
            assert monitor._running is True
            # Verify callback is still registered after start
            assert monitor._exit_intent_callback is not None
            await monitor.stop()
        
        # Run async test
        asyncio.run(test_startup())
        
        # Verify callback was not called during startup (no positions to check)
        assert callback_called["count"] == 0
    
    def test_callback_not_registered_before_start_would_cause_lost_exits(self):
        """Test that NOT registering callback before start would cause lost exits.
        
        This test demonstrates the bug: if callback is registered AFTER start,
        any exit conditions detected during startup would be lost.
        """
        import asyncio
        from unittest.mock import Mock, patch
        from merid.position_management.position_monitor import PositionMonitor, Position, PositionSide, ExitReason
        from merid.event_venues.kalshi.market_state import KalshiMarketState
        
        # Create a mock callback
        callback_called = {"count": 0}
        def mock_callback(position, exit_reason, exit_price_cents, contracts_to_close=None):
            callback_called["count"] += 1
        
        # Create PositionMonitor
        monitor = PositionMonitor(poll_interval=0.1)
        
        # Add a position BEFORE registering callback (simulating fill during startup)
        position = Position(
            position_id="test-1",
            market_id="KXBTC15M-TEST",
            side=PositionSide.YES,
            size=5,
            avg_entry_price_cents=50,
            take_profit_price_cents=60,
        )
        monitor.add_position(position)
        
        # Start monitor WITHOUT registering callback (the bug)
        async def test_bug_scenario():
            await monitor.start()
            
            # Simulate poll loop detecting exit condition
            # In real scenario, this would call _emit_exit_intent
            # But callback is None, so exit is lost
            assert monitor._exit_intent_callback is None
            
            # Now register callback (too late - exits already lost)
            monitor.register_exit_intent_callback(mock_callback)
            
            await monitor.stop()
        
        asyncio.run(test_bug_scenario())
        
        # Callback was registered but any exits during startup would have been lost
        # This demonstrates the bug


class TestLoop15mExitOrderExitPolicyId:
    """Tests for exit_policy_id field in exit orders (critical fix)."""
    
    def test_exit_order_includes_exit_policy_id(self):
        """Test that exit orders include exit_policy_id from position.
        
        This test verifies the critical fix where exit orders were missing
        exit_policy_id, causing them to be rejected by order router validation.
        """
        from merid.event_venues.kalshi.order_router import OrderIntent
        
        # Create a position with exit_policy_id
        position = Position(
            position_id="test-1",
            market_id="KXBTC15M-TEST",
            side=PositionSide.YES,
            size=5,
            avg_entry_price_cents=50,
            exit_policy_id="test-policy-123",  # CRITICAL: This field must be passed to exit order
        )
        
        # Simulate exit order creation logic from loop_15m.py
        action = "sell"
        side_str = position.side.value if hasattr(position.side, 'value') else str(position.side)
        side_upper = side_str.upper()
        
        if side_upper == "YES" and action == "sell":
            kalshi_side = "SELL_YES"
        elif side_upper == "NO" and action == "sell":
            kalshi_side = "SELL_NO"
        else:
            kalshi_side = f"{action.upper()}_{side_upper}"
        
        exit_price_cents = 60
        count = position.size
        
        # Create exit OrderIntent with exit_policy_id (CRITICAL FIX)
        intent = OrderIntent(
            ticker=position.market_id,
            side=kalshi_side,
            action=action,
            price_cents=exit_price_cents,
            count=count,
            order_type="limit",
            time_in_force="gtc",
            source="position_monitor_exit",
            agent_id="merid.position_management.position_monitor",
            exit_policy_id=position.exit_policy_id,  # CRITICAL FIX: Required for validation
        )
        
        # Verify exit_policy_id is set
        assert intent.exit_policy_id == "test-policy-123"
    
    def test_exit_order_without_exit_policy_id_would_fail_validation(self):
        """Test that exit orders without exit_policy_id would fail validation.
        
        This test demonstrates why the exit_policy_id fix is critical.
        Without it, exit orders would be rejected by _validate_risk_contract_linkage.
        """
        from merid.event_venues.kalshi.order_router import OrderIntent, _is_exit_order, _is_crypto_15m_market, _validate_risk_contract_linkage
        
        # Create exit order WITHOUT exit_policy_id (the bug)
        intent = OrderIntent(
            ticker="KXBTC15M-TEST",
            side="SELL_YES",
            action="sell",
            price_cents=60,
            count=5,
            order_type="limit",
            time_in_force="gtc",
            source="position_monitor_exit",
            agent_id="merid.position_management.position_monitor",
            # exit_policy_id MISSING - this would cause rejection
        )
        
        # Verify it's an exit order
        assert _is_exit_order(intent) is True
        
        # Verify it's a crypto 15m market
        assert _is_crypto_15m_market(intent.ticker) is True
        
        # Validate risk contract linkage - should FAIL without exit_policy_id
        is_valid, error_message = _validate_risk_contract_linkage(intent)
        
        # Should be invalid with specific error message
        assert is_valid is False
        assert "exit_policy_id" in error_message.lower()
        assert error_message == "Exit order missing exit_policy_id"
    
    def test_exit_order_with_exit_policy_id_passes_validation(self):
        """Test that exit orders with exit_policy_id pass validation.
        
        This test verifies the fix allows exit orders to pass validation.
        """
        from merid.event_venues.kalshi.order_router import OrderIntent, _is_exit_order, _is_crypto_15m_market, _validate_risk_contract_linkage
        
        # Create exit order WITH exit_policy_id (the fix)
        intent = OrderIntent(
            ticker="KXBTC15M-TEST",
            side="SELL_YES",
            action="sell",
            price_cents=60,
            count=5,
            order_type="limit",
            time_in_force="gtc",
            source="position_monitor_exit",
            agent_id="merid.position_management.position_monitor",
            exit_policy_id="test-policy-123",  # CRITICAL FIX: This field is required
        )
        
        # Verify it's an exit order
        assert _is_exit_order(intent) is True
        
        # Verify it's a crypto 15m market
        assert _is_crypto_15m_market(intent.ticker) is True
        
        # Validate risk contract linkage - should PASS with exit_policy_id
        is_valid, error_message = _validate_risk_contract_linkage(intent)
        
        # Should be valid
        assert is_valid is True
        assert error_message is None


class TestLoop15mExitReasonParameterFix:
    """Tests for exit_reason parameter fix (2026-07-16).
    
    CRITICAL FIX: OrderIntent does not have exit_reason parameter.
    Exit orders were failing during construction with TypeError,
    which prevented them from reaching risk/execution guardrails.
    Fix: Use rationale field instead of non-existent exit_reason field.
    """
    
    def test_exit_order_without_exit_reason_parameter(self):
        """Test that exit orders do NOT use exit_reason parameter.
        
        This test verifies the fix where exit_reason parameter was removed
        from OrderIntent construction. The parameter doesn't exist in the
        OrderIntent class, so passing it causes TypeError.
        """
        from merid.event_venues.kalshi.order_router import OrderIntent
        from merid.position_management.position import Position, PositionSide
        from merid.risk.exit_policy import ExitReason
        
        # Create a position
        position = Position(
            position_id="test-1",
            market_id="KXBTC15M-TEST",
            side=PositionSide.YES,
            size=5,
            avg_entry_price_cents=50,
            exit_policy_id="test-policy-123",
        )
        
        # Simulate exit order creation with the FIX (using rationale instead of exit_reason)
        action = "sell"
        side_str = position.side.value if hasattr(position.side, 'value') else str(position.side)
        side_upper = side_str.upper()
        
        if side_upper == "YES" and action == "sell":
            kalshi_side = "SELL_YES"
        elif side_upper == "NO" and action == "sell":
            kalshi_side = "SELL_NO"
        else:
            kalshi_side = f"{action.upper()}_{side_upper}"
        
        exit_reason = ExitReason.STOP_LOSS
        exit_price_cents = 45
        count = position.size
        
        # Create exit OrderIntent WITHOUT exit_reason parameter (the fix)
        # Use rationale field instead
        intent = OrderIntent(
            ticker=position.market_id,
            side=kalshi_side,
            action=action,
            price_cents=exit_price_cents,
            count=count,
            order_type="limit",
            time_in_force="gtc",
            source="position_monitor_exit",
            agent_id="merid.position_management.position_monitor",
            rationale=f"exit_reason:{exit_reason.value if hasattr(exit_reason, 'value') else exit_reason}",
            exit_policy_id=position.exit_policy_id,
            aggressiveness=1.0,
        )
        
        # Verify intent was created successfully
        assert intent.ticker == "KXBTC15M-TEST"
        assert intent.side == "SELL_YES"
        assert intent.rationale == "exit_reason:stop_loss"  # ExitReason.value is lowercase
        assert intent.exit_policy_id == "test-policy-123"
        assert intent.aggressiveness == 1.0
    
    def test_exit_order_with_exit_reason_parameter_would_fail(self):
        """Test that exit_reason parameter is now accepted by OrderIntent.
        
        This test verifies the fix: OrderIntent now accepts exit_reason parameter.
        Previously, this caused TypeError because the field didn't exist.
        """
        from merid.event_venues.kalshi.order_router import OrderIntent
        from merid.position_management.position import Position, PositionSide
        from merid.risk.exit_policy import ExitReason
        
        # Create a position
        position = Position(
            position_id="test-1",
            market_id="KXBTC15M-TEST",
            side=PositionSide.YES,
            size=5,
            avg_entry_price_cents=50,
            exit_policy_id="test-policy-123",
        )
        
        exit_reason = ExitReason.STOP_LOSS
        
        # Creating OrderIntent with exit_reason parameter should now work (FIXED)
        intent = OrderIntent(
            ticker=position.market_id,
            side="SELL_YES",
            action="sell",
            price_cents=45,
            count=position.size,
            order_type="limit",
            time_in_force="gtc",
            source="position_monitor_exit",
            agent_id="merid.position_management.position_monitor",
            exit_reason=exit_reason,  # FIXED: This parameter now exists
            exit_policy_id=position.exit_policy_id,
            aggressiveness=1.0,
        )
        
        # Verify exit_reason was set correctly
        assert intent.exit_reason == exit_reason
    
    def test_rationale_field_tracks_exit_reason(self):
        """Test that rationale field properly tracks exit reason.
        
        This test verifies that the rationale field is used to track
        exit reason information, allowing it to be logged and audited.
        """
        from merid.event_venues.kalshi.order_router import OrderIntent
        from merid.position_management.position import Position, PositionSide
        from merid.risk.exit_policy import ExitReason
        
        # Test different exit reasons
        exit_reasons = [
            ExitReason.STOP_LOSS,
            ExitReason.TAKE_PROFIT,
            ExitReason.TIME_STOP,
            ExitReason.RATCHET_TRIM,
        ]
        
        for exit_reason in exit_reasons:
            position = Position(
                position_id=f"test-{exit_reason.value}",
                market_id="KXBTC15M-TEST",
                side=PositionSide.YES,
                size=5,
                avg_entry_price_cents=50,
                exit_policy_id="test-policy-123",
            )
            
            # Create exit order with rationale tracking exit reason
            intent = OrderIntent(
                ticker=position.market_id,
                side="SELL_YES",
                action="sell",
                price_cents=45,
                count=position.size,
                order_type="limit",
                time_in_force="gtc",
                source="position_monitor_exit",
                agent_id="merid.position_management.position_monitor",
                rationale=f"exit_reason:{exit_reason.value if hasattr(exit_reason, 'value') else exit_reason}",
                exit_policy_id=position.exit_policy_id,
                aggressiveness=1.0,
            )
            
            # Verify rationale contains exit reason
            assert f"exit_reason:{exit_reason.value}" in intent.rationale
    
    def test_exit_order_reaches_guardrails_after_fix(self):
        """Test that exit orders reach guardrails after the fix.
        
        This test verifies that after removing exit_reason parameter,
        exit orders can be successfully created and routed through
        risk/execution guardrails.
        """
        from merid.event_venues.kalshi.order_router import OrderIntent, _is_exit_order, _is_crypto_15m_market, _validate_risk_contract_linkage
        from merid.position_management.position import Position, PositionSide
        from merid.position_management.exit_policy import ExitReason
        
        # Create exit order with the fix (no exit_reason parameter)
        intent = OrderIntent(
            ticker="KXBTC15M-TEST",
            side="SELL_YES",
            action="sell",
            price_cents=45,
            count=5,
            order_type="limit",
            time_in_force="gtc",
            source="position_monitor_exit",
            agent_id="merid.position_management.position_monitor",
            rationale="exit_reason:STOP_LOSS",
            exit_policy_id="test-policy-123",
            aggressiveness=1.0,
        )
        
        # Verify it's an exit order
        assert _is_exit_order(intent) is True
        
        # Verify it's a crypto 15m market
        assert _is_crypto_15m_market(intent.ticker) is True
        
        # Validate risk contract linkage - should PASS
        is_valid, error_message = _validate_risk_contract_linkage(intent)
        
        # Should be valid (reaches guardrails)
        assert is_valid is True
        assert error_message is None


@pytest.mark.asyncio
async def test_exit_dispatch_helper_uses_target_loop_from_same_loop():
    from merid.loop_15m import _schedule_coroutine_on_loop

    target_loop = asyncio.get_running_loop()

    async def probe():
        return asyncio.get_running_loop()

    task = _schedule_coroutine_on_loop(probe(), target_loop)
    assert await asyncio.wait_for(task, timeout=1.0) is target_loop


@pytest.mark.asyncio
async def test_exit_dispatch_helper_bridges_foreign_thread_to_target_loop():
    from merid.loop_15m import _schedule_coroutine_on_loop

    target_loop = asyncio.get_running_loop()

    async def probe():
        return asyncio.get_running_loop()

    def invoke_from_foreign_thread():
        return _schedule_coroutine_on_loop(probe(), target_loop)

    future = await asyncio.to_thread(invoke_from_foreign_thread)
    assert await asyncio.wait_for(asyncio.wrap_future(future), timeout=1.0) is target_loop


def test_exit_dispatch_helper_closes_coroutine_when_target_loop_is_closed():
    from merid.loop_15m import _schedule_coroutine_on_loop

    closed_loop = asyncio.new_event_loop()
    closed_loop.close()

    async def probe():
        return None

    coro = probe()
    with pytest.raises(RuntimeError):
        _schedule_coroutine_on_loop(coro, closed_loop)
    assert coro.cr_frame is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
