"""
Test suite for Global Slot Allocator

Tests the $3 hard limit enforcement across all 5 assets with slot-based position management.
"""

import pytest
import sys
import os
from unittest.mock import MagicMock, patch

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _pin_allocator_test_policy(testcase):
    """Pin the allocator policy values these arithmetic tests were written against.

    The production posture is a $2.50 / 1-99c / 6-contract /
    one-position-per-asset configuration.  These tests are not assertions about
    that deployment value; they exercise cap arithmetic and lane-vs-generic
    scoping.  Pin a controlled $3 / 25-80c / 11-contract / 1-position policy
    and bypass live-config resolution so the tests remain deterministic without
    weakening or rewriting the operator configuration.
    """
    from merid.risk.global_slot_allocator import GlobalSlotAllocator

    testcase._allocator_policy_patch = patch.multiple(
        GlobalSlotAllocator,
        MAX_EXPOSURE_USD=3.0,
        MIN_ENTRY_CENTS=25,
        MAX_ENTRY_CENTS=80,
        MAX_CONTRACTS_PER_ORDER=11,
        MAX_POSITIONS_PER_ASSET=1,
    )
    testcase._allocator_policy_patch.start()
    testcase._allocator_resolved_patch = patch(
        "merid.risk.global_slot_allocator._get_resolved_or_default",
        return_value=None,
    )
    testcase._allocator_resolved_patch.start()
    # Central runtime cap resolution reads env before class defaults.  Pin the
    # same controlled $3 policy here; otherwise the production .env cap
    # leaks through even though the arithmetic fixture patched MAX_EXPOSURE_USD.
    testcase._allocator_env_patch = patch.dict(os.environ, {
        "MERID_FIXED_EXPOSURE_CAP_USD": "3.0",
        "MERID_MAX_EXPOSURE_USD": "3.0",
    })
    testcase._allocator_env_patch.start()
    # These are arithmetic tests for a controlled $3 policy, not assertions
    # about the conservative pre-resolution fallback.  Patch the helper
    # functions the allocator actually consults; the fail-closed fallback
    # itself is covered separately below.
    testcase._allocator_exposure_fn_patch = patch(
        "merid.risk.global_slot_allocator.get_fixed_exposure_cap_usd",
        return_value=3.0,
    )
    testcase._allocator_exposure_fn_patch.start()
    testcase._allocator_contracts_fn_patch = patch(
        "merid.risk.global_slot_allocator.get_max_contracts_per_order",
        return_value=11,
    )
    testcase._allocator_contracts_fn_patch.start()
    testcase._allocator_positions_fn_patch = patch(
        "merid.risk.global_slot_allocator.get_max_positions_per_asset",
        return_value=1,
    )
    testcase._allocator_positions_fn_patch.start()


def _unpin_allocator_test_policy(testcase):
    testcase._allocator_positions_fn_patch.stop()
    testcase._allocator_contracts_fn_patch.stop()
    testcase._allocator_exposure_fn_patch.stop()
    testcase._allocator_env_patch.stop()
    testcase._allocator_resolved_patch.stop()
    testcase._allocator_policy_patch.stop()


class TestGlobalSlotAllocator:
    """Test suite for GlobalSlotAllocator."""
    
    def setup_method(self):
        """Reset allocator before each test."""
        from merid.risk.global_slot_allocator import reset_global_slot_allocator
        _pin_allocator_test_policy(self)
        reset_global_slot_allocator()

    def teardown_method(self):
        from merid.risk.global_slot_allocator import reset_global_slot_allocator
        reset_global_slot_allocator()
        _unpin_allocator_test_policy(self)
    
    def test_basic_import(self):
        """Test that the module can be imported."""
        from merid.risk.global_slot_allocator import GlobalSlotAllocator
        assert GlobalSlotAllocator is not None
        print("✓ Basic import test passed")
    
    def test_singleton_initialization(self):
        """Test that singleton pattern works correctly."""
        from merid.risk.global_slot_allocator import get_global_slot_allocator
        allocator1 = get_global_slot_allocator()
        allocator2 = get_global_slot_allocator()
        assert allocator1 is allocator2, "Singleton should return same instance"
        print("✓ Singleton initialization test passed")
    
    def test_max_exposure_limit(self):
        """Test that $1 exposure limit is enforced."""
        from merid.risk.global_slot_allocator import (
            get_global_slot_allocator,
            AllocationRequest
        )
        allocator = get_global_slot_allocator()
        
        # Should allow 50c entry
        request = AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker="KXBTC15M-TEST",
            entry_price_cents=50,
            edge_pct=2.0,
            spread_cents=5
        )
        allocated, reason, slot_id = allocator.request_allocation(request)
        assert allocated, f"50c entry should be allowed: {reason}"
        assert slot_id is not None
        
        # Check exposure
        total_exposure = allocator.get_total_exposure()
        assert total_exposure == 0.50, f"Expected 0.50 exposure, got {total_exposure}"
        
        print("✓ Max exposure limit test passed")
    
    def test_entry_price_range_validation(self):
        """Test that entry price must stay inside the resolved profile band."""
        from merid.risk.global_slot_allocator import (
            get_global_slot_allocator,
            AllocationRequest
        )
        allocator = get_global_slot_allocator()
        min_cents = allocator.min_entry_cents
        max_cents = allocator.max_entry_cents

        # Test that AllocationRequest validates entry price for entry orders
        # Should reject below the band floor
        with pytest.raises(ValueError, match="Entry price.*outside allowed range"):
            AllocationRequest(
                agent_id="BTC_15M",
                asset="BTC",
                ticker="KXBTC15M-TEST",
                entry_price_cents=min_cents - 1,
                edge_pct=2.0,
                spread_cents=5,
                is_exit_order=False
            )

        # Should reject above the band ceiling
        with pytest.raises(ValueError, match="Entry price.*outside allowed range"):
            AllocationRequest(
                agent_id="BTC_15M",
                asset="BTC",
                ticker="KXBTC15M-TEST",
                entry_price_cents=max_cents + 1,
                edge_pct=2.0,
                spread_cents=5,
                is_exit_order=False
            )

        # Should accept the band floor
        request_min = AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker="KXBTC15M-TEST",
            entry_price_cents=min_cents,
            edge_pct=2.0,
            spread_cents=5,
            is_exit_order=False
        )
        assert request_min.entry_price_cents == min_cents

        # Should accept the band ceiling
        request_max = AllocationRequest(
            agent_id="ETH_15M",
            asset="ETH",
            ticker="KXETH15M-TEST",
            entry_price_cents=max_cents,
            edge_pct=2.0,
            spread_cents=5,
            is_exit_order=False
        )
        assert request_max.entry_price_cents == max_cents
        
        print("✓ Entry price range validation test passed")
    
    def test_exit_order_bypasses_price_validation(self):
        """Test that exit orders bypass entry price validation."""
        from merid.risk.global_slot_allocator import AllocationRequest
        
        # Exit orders should accept any price (no validation)
        request_exit_low = AllocationRequest(
            agent_id="position_monitor",
            asset="BTC",
            ticker="KXBTC15M-TEST",
            entry_price_cents=5,  # Below minimum
            edge_pct=0.0,
            spread_cents=0,
            is_exit_order=True
        )
        assert request_exit_low.entry_price_cents == 5
        
        request_exit_high = AllocationRequest(
            agent_id="position_monitor",
            asset="BTC",
            ticker="KXBTC15M-TEST",
            entry_price_cents=99,  # Above maximum
            edge_pct=0.0,
            spread_cents=0,
            is_exit_order=True
        )
        assert request_exit_high.entry_price_cents == 99
        
        print("✓ Exit order bypasses price validation test passed")
    
    def test_exit_order_bypasses_slot_allocation(self):
        """Test that exit orders bypass slot allocation even at full capacity."""
        from merid.risk.global_slot_allocator import (
            get_global_slot_allocator,
            AllocationRequest
        )
        allocator = get_global_slot_allocator()
        
        # Fill $2.00 of the $3.00 capacity (BTC 75c + ETH 75c + SOL 50c = 200c)
        request1 = AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker="KXBTC15M-TEST",
            entry_price_cents=75,  # $0.75 (max valid entry price)
            edge_pct=2.0,
            spread_cents=5,
            is_exit_order=False
        )
        allocated1, _, _ = allocator.request_allocation(request1)
        assert allocated1
        assert allocator.get_total_exposure() == 0.75
        assert allocator.get_available_exposure() == 2.25

        request2 = AllocationRequest(
            agent_id="ETH_15M",
            asset="ETH",
            ticker="KXETH15M-TEST",
            entry_price_cents=75,
            edge_pct=2.0,
            spread_cents=5,
            is_exit_order=False
        )
        allocated2, _, _ = allocator.request_allocation(request2)
        assert allocated2
        assert allocator.get_total_exposure() == 1.50
        assert allocator.get_available_exposure() == 1.50

        request3 = AllocationRequest(
            agent_id="SOL_15M",
            asset="SOL",
            ticker="KXSOL15M-TEST",
            entry_price_cents=50,
            edge_pct=2.0,
            spread_cents=5,
            is_exit_order=False
        )
        allocated3, _, _ = allocator.request_allocation(request3)
        assert allocated3
        assert allocator.get_total_exposure() == 2.00
        assert allocator.get_available_exposure() == 1.00

        # Entry order should be rejected when it exceeds the remaining $1.00.
        # 3 contracts at 50c = $1.50 > $1.00 available.
        request_reject = AllocationRequest(
            agent_id="DOGE_15M",
            asset="DOGE",
            ticker="KXDOGE15M-TEST",
            entry_price_cents=50,
            edge_pct=2.0,
            spread_cents=5,
            is_exit_order=False,
            count=3,
        )
        allocated_reject, reason_reject, _ = allocator.request_allocation(request_reject)
        assert not allocated_reject
        # Should be rejected due to insufficient exposure
        
        # Exit order should bypass allocation even at full capacity
        request_exit = AllocationRequest(
            agent_id="position_monitor",
            asset="BTC",
            ticker="KXBTC15M-TEST",
            entry_price_cents=50,
            edge_pct=0.0,
            spread_cents=0,
            is_exit_order=True
        )
        allocated_exit, reason_exit, slot_id_exit = allocator.request_allocation(request_exit)
        assert allocated_exit
        assert reason_exit == "EXIT_ORDER_BYPASS"
        assert slot_id_exit is None  # Exit orders don't get slot IDs
        
        # Exposure should still be $2.00 (exit orders don't consume slots)
        assert allocator.get_total_exposure() == 2.00
        
        print("✓ Exit order bypasses slot allocation test passed")
    
    def test_slot_release_on_closure(self):
        """Test that slots are released when positions close."""
        from merid.risk.global_slot_allocator import (
            get_global_slot_allocator,
            AllocationRequest
        )
        allocator = get_global_slot_allocator()
        
        # Allocate a slot
        request = AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker="KXBTC15M-TEST",
            entry_price_cents=35,
            edge_pct=2.0,
            spread_cents=5
        )
        allocated, _, slot_id = allocator.request_allocation(request)
        assert allocated
        assert allocator.get_total_exposure() == 0.35
        
        # Release the slot
        released = allocator.release_slot(slot_id, exit_price_cents=99)
        assert released
        assert allocator.get_total_exposure() == 0.0
        assert allocator.get_available_exposure() == 3.0
        
        print("✓ Slot release on closure test passed")
    
    def test_sequential_trading_with_exits(self):
        """Test the sequential trading scenario with early exits."""
        from merid.risk.global_slot_allocator import (
            get_global_slot_allocator,
            AllocationRequest
        )
        allocator = get_global_slot_allocator()

        # Scenario: BTC 75c + ETH 75c + SOL 50c x3 = 300c used, 0c available
        request_btc = AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker="KXBTC15M-TEST",
            entry_price_cents=75,
            edge_pct=2.0,
            spread_cents=5,
            is_exit_order=False
        )
        request_eth = AllocationRequest(
            agent_id="ETH_15M",
            asset="ETH",
            ticker="KXETH15M-TEST",
            entry_price_cents=75,
            edge_pct=2.0,
            spread_cents=5,
            is_exit_order=False
        )
        request_sol = AllocationRequest(
            agent_id="SOL_15M",
            asset="SOL",
            ticker="KXSOL15M-TEST",
            entry_price_cents=50,
            edge_pct=2.0,
            spread_cents=5,
            is_exit_order=False,
            count=3,
        )

        allocated_btc, _, slot_btc = allocator.request_allocation(request_btc)
        allocated_eth, _, slot_eth = allocator.request_allocation(request_eth)
        allocated_sol, _, slot_sol = allocator.request_allocation(request_sol)

        assert allocated_btc and allocated_eth and allocated_sol
        assert abs(allocator.get_total_exposure() - 3.00) < 0.01  # Floating point tolerance
        assert abs(allocator.get_available_exposure() - 0.00) < 0.01

        # Should reject a DOGE entry (capacity is exhausted)
        doge_price = allocator.min_entry_cents
        request_doge = AllocationRequest(
            agent_id="DOGE_15M",
            asset="DOGE",
            ticker="KXDOGE15M-TEST",
            entry_price_cents=doge_price,
            edge_pct=2.0,
            spread_cents=5,
            is_exit_order=False
        )
        allocated_doge, reason_doge, _ = allocator.request_allocation(request_doge)
        assert not allocated_doge
        assert "Insufficient exposure" in reason_doge

        # Exit order for BTC should be allowed even at full capacity
        request_exit_btc = AllocationRequest(
            agent_id="position_monitor",
            asset="BTC",
            ticker="KXBTC15M-TEST",
            entry_price_cents=50,
            edge_pct=0.0,
            spread_cents=0,
            is_exit_order=True
        )
        allocated_exit_btc, reason_exit_btc, _ = allocator.request_allocation(request_exit_btc)
        assert allocated_exit_btc
        assert reason_exit_btc == "EXIT_ORDER_BYPASS"

        # BTC closes - release slot
        allocator.release_slot(slot_btc, exit_price_cents=50)
        assert allocator.get_total_exposure() == 2.25
        assert allocator.get_available_exposure() == 0.75

        # Now the DOGE entry should be allowed
        allocated_doge2, _, slot_doge = allocator.request_allocation(request_doge)
        assert allocated_doge2
        assert allocator.get_total_exposure() == pytest.approx(2.25 + doge_price / 100.0)

        print("✓ Sequential trading with exits test passed")
    
    def test_release_by_asset(self):
        """Test releasing all slots for a specific asset."""
        from merid.risk.global_slot_allocator import (
            get_global_slot_allocator,
            AllocationRequest
        )
        allocator = get_global_slot_allocator()
        
        # 2026-07-13: With MAX_POSITIONS_PER_ASSET=1, we can only have 1 slot per asset
        # Test releasing a single slot for an asset
        request1 = AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker="KXBTC15M-TEST1",
            entry_price_cents=allocator.min_entry_cents,
            edge_pct=2.0,
            spread_cents=5,
            is_exit_order=False
        )
        
        allocated1, _, slot1 = allocator.request_allocation(request1)
        assert allocated1
        
        # Second BTC order should be rejected due to per-asset limit
        request2 = AllocationRequest(
            agent_id="BTC_15M",  # Same asset
            asset="BTC",
            ticker="KXBTC15M-TEST2",
            entry_price_cents=30,
            edge_pct=2.0,
            spread_cents=5,
            is_exit_order=False
        )
        
        allocated2, reason2, _ = allocator.request_allocation(request2)
        assert not allocated2
        assert "already has" in reason2.lower() or "position" in reason2.lower()
        
        # Release the BTC slot
        released_count = allocator.release_by_asset("BTC")
        assert released_count == 1
        assert allocator.get_total_exposure() == 0.0
        
        print("✓ Release by asset test passed")
    
    def test_clear_stale_slots(self):
        """Test clearing stale slots that have been occupied too long."""
        from merid.risk.global_slot_allocator import (
            get_global_slot_allocator,
            AllocationRequest
        )
        import time
        allocator = get_global_slot_allocator()
        
        # Allocate a slot
        request = AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker="KXBTC15M-TEST",
            entry_price_cents=35,
            edge_pct=2.0,
            spread_cents=5
        )
        allocated, _, slot_id = allocator.request_allocation(request)
        assert allocated
        
        # Manually set entry time to be old (2 hours ago)
        with allocator._lock:
            slot = allocator._slots[slot_id]
            slot.entry_time = time.time() - 7200  # 2 hours ago
        
        # Clear stale slots with 1 hour max age
        cleared = allocator.clear_stale_slots(max_age_seconds=3600)
        assert cleared == 1
        assert allocator.get_total_exposure() == 0.0
        assert allocator.get_slot_count() == 0
        
        print("✓ Clear stale slots test passed")
    
    def test_sync_with_position_cache(self):
        """Test synchronizing slot allocator with position cache.
        
        CRITICAL FIX (2026-07-31): Tests state drift fix where slots remain allocated
        even though positions no longer exist in the position cache.
        """
        from merid.risk.global_slot_allocator import (
            get_global_slot_allocator,
            AllocationRequest
        )
        allocator = get_global_slot_allocator()
        
        # Allocate a slot
        request = AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker="KXBTC15M-TEST-ORPHAN",
            entry_price_cents=35,
            edge_pct=2.0,
            spread_cents=5
        )
        allocated, _, slot_id = allocator.request_allocation(request)
        assert allocated
        assert allocator.get_total_exposure() == 0.35
        
        # Mock position cache to return empty (position no longer exists)
        with patch('merid.event_venues.kalshi.position_cache.get_position_cache') as mock_get_cache:
            mock_cache = MagicMock()
            mock_cache.get_all_positions.return_value = []  # No positions
            mock_get_cache.return_value = mock_cache
            
            # Sync must retain the pre-fill/working reservation; missing
            # position evidence is not terminal zero-fill evidence.
            removed = allocator.sync_with_position_cache()
            assert removed == 0
            assert allocator.get_total_exposure() == 0.35
            assert allocator.get_slot_count() == 1
        
        print("✓ Sync with position cache test passed")
    
    def test_sync_preserves_working_partial_residual_reservation(self):
        """A partial position is not proof that the order's remainder died."""
        from merid.risk.global_slot_allocator import (
            get_global_slot_allocator,
            AllocationRequest,
        )
        allocator = get_global_slot_allocator()

        allocated, _, slot_id = allocator.request_allocation(AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker="KXBTC15M-TEST-WORKING-PARTIAL",
            entry_price_cents=50,
            edge_pct=2.0,
            spread_cents=5,
            count=1.50,
        ))
        assert allocated
        assert allocator.get_total_exposure() == pytest.approx(0.75)

        with patch('merid.event_venues.kalshi.position_cache.get_position_cache') as mock_get_cache:
            mock_cache = MagicMock()
            mock_position = MagicMock()
            mock_position.market_id = "KXBTC15M-TEST-WORKING-PARTIAL"
            mock_position.contracts = 0.40
            mock_position.avg_price_cents = 45
            mock_position.notional_usd = 0.18
            mock_cache.get_all_positions.return_value = [mock_position]
            mock_get_cache.return_value = mock_cache

            allocator.sync_with_position_cache()
            slot = allocator._slots[slot_id]
            assert slot.count == pytest.approx(1.50)
            assert slot.entry_price_cents == 50
            assert allocator.get_total_exposure() == pytest.approx(0.75)

    def test_sync_full_position_can_move_slot_to_actual_fill_economics(self):
        """Once position size covers the reservation, actual fill cost is safe."""
        from merid.risk.global_slot_allocator import (
            get_global_slot_allocator,
            AllocationRequest,
        )
        allocator = get_global_slot_allocator()

        allocated, _, slot_id = allocator.request_allocation(AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker="KXBTC15M-TEST-FULL-FILL",
            entry_price_cents=50,
            edge_pct=2.0,
            spread_cents=5,
            count=1.50,
        ))
        assert allocated

        with patch('merid.event_venues.kalshi.position_cache.get_position_cache') as mock_get_cache:
            mock_cache = MagicMock()
            mock_position = MagicMock()
            mock_position.market_id = "KXBTC15M-TEST-FULL-FILL"
            mock_position.contracts = 1.50
            mock_position.avg_price_cents = 45
            mock_position.notional_usd = 0.675
            mock_cache.get_all_positions.return_value = [mock_position]
            mock_get_cache.return_value = mock_cache

            allocator.sync_with_position_cache()
            slot = allocator._slots[slot_id]
            assert slot.count == pytest.approx(1.50)
            assert slot.entry_price_cents == 45
            assert allocator.get_total_exposure() == pytest.approx(0.675)

    def test_sync_with_position_cache_no_orphans(self):
        """Test sync when all slots have corresponding positions."""
        from merid.risk.global_slot_allocator import (
            get_global_slot_allocator,
            AllocationRequest
        )
        allocator = get_global_slot_allocator()
        
        # Allocate a slot
        request = AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker="KXBTC15M-TEST-VALID",
            entry_price_cents=35,
            edge_pct=2.0,
            spread_cents=5
        )
        allocated, _, slot_id = allocator.request_allocation(request)
        assert allocated
        
        # Mock position cache to return the position
        with patch('merid.event_venues.kalshi.position_cache.get_position_cache') as mock_get_cache:
            mock_cache = MagicMock()
            mock_position = MagicMock()
            mock_position.market_id = "KXBTC15M-TEST-VALID"
            mock_cache.get_all_positions.return_value = [mock_position]
            mock_get_cache.return_value = mock_cache
            
            # Sync should not remove any slots
            removed = allocator.sync_with_position_cache()
            assert removed == 0
            assert allocator.get_total_exposure() == 0.35
            assert allocator.get_slot_count() == 1
        
        print("✓ Sync with position cache (no orphans) test passed")

    def test_sync_with_position_cache_removes_expired_market(self):
        """Test sync removes slots for markets whose parsed expiry is long past.

        CRITICAL FIX (2026-08-22): Settled/phantom positions can hold a slot open
        and block new $1-cap entries.  sync_with_position_cache must drop slots
        whose market has expired well beyond the close time.
        """
        from merid.risk.global_slot_allocator import (
            get_global_slot_allocator,
            AllocationRequest
        )
        from merid.event_venues.kalshi.market_filter import parse_expiry_from_ticker
        import time

        allocator = get_global_slot_allocator()

        # Use a 15m ticker whose expiry is well in the past.
        # Ticker: KXBTC15M-26AUG100000-00 -> 2026-08-10 00:00 UTC (expired)
        expired_ticker = "KXBTC15M-26AUG100000-00"
        expiry_ts = parse_expiry_from_ticker(expired_ticker)
        assert expiry_ts > 0.0 and time.time() > expiry_ts + 600

        request = AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker=expired_ticker,
            entry_price_cents=35,
            edge_pct=2.0,
            spread_cents=5
        )
        allocated, _, slot_id = allocator.request_allocation(request)
        assert allocated
        assert allocator.get_slot_count() == 1

        # Mock an empty position cache (the slot should still be cleared due to expiry)
        with patch('merid.event_venues.kalshi.position_cache.get_position_cache') as mock_get_cache:
            mock_cache = MagicMock()
            mock_cache.get_all_positions.return_value = []
            mock_get_cache.return_value = mock_cache

            removed = allocator.sync_with_position_cache()
            assert removed == 1
            assert allocator.get_slot_count() == 0
            assert allocator.get_total_exposure() == 0.0

        print("✓ Sync with position cache (expired market) test passed")

    def test_sync_with_open_orders_restores_fractional_working_buy(self):
        """A restart must not forget a working entry that has no fill yet."""
        from merid.risk.global_slot_allocator import get_global_slot_allocator

        allocator = get_global_slot_allocator()
        changed = allocator.sync_with_open_orders([
            {
                "market_id": "KXBTC15M-TEST-OPEN",
                "action": "buy",
                "contracts": "1.37",
                "initial_contracts": "1.37",
                "remaining_contracts": "1.37",
                "quantity_cc": 137,
                "remaining_quantity_cc": 137,
                "price_cents": 64,
                "order_id": "restore-order-1",
            }
        ])

        assert changed == 1
        assert allocator.get_slot_count() == 1
        assert allocator.get_total_exposure() == pytest.approx(0.8768)
        slot = next(iter(allocator._slots.values()))
        assert slot.count == pytest.approx(1.37)
        assert slot.entry_price_cents == 64

    def test_sync_with_open_orders_skips_exits_and_never_shrinks_existing(self):
        """Open-order reconstruction is conservative, not terminal evidence."""
        from merid.risk.global_slot_allocator import (
            get_global_slot_allocator,
            AllocationRequest,
        )

        allocator = get_global_slot_allocator()
        allocated, _, slot_id = allocator.request_allocation(AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker="KXBTC15M-TEST-EXISTING",
            entry_price_cents=60,
            edge_pct=2.0,
            spread_cents=5,
            count=1.50,
        ))
        assert allocated

        changed = allocator.sync_with_open_orders([
            {
                "market_id": "KXBTC15M-TEST-EXISTING",
                "action": "buy",
                "contracts": "1.00",
                "quantity_cc": 100,
                "remaining_quantity_cc": 40,
                "price_cents": 50,
                "order_id": "same-order",
            },
            {
                "market_id": "KXETH15M-TEST-EXIT",
                "action": "sell",
                "contracts": "2.00",
                "quantity_cc": 200,
                "remaining_quantity_cc": 200,
                "price_cents": 70,
                "order_id": "exit-order",
            },
        ])

        assert changed == 0
        assert allocator.get_slot_count() == 1
        slot = allocator._slots[slot_id]
        assert slot.count == pytest.approx(1.50)
        assert slot.entry_price_cents == 60
        assert allocator.get_total_exposure() == pytest.approx(0.90)

    def test_sync_with_open_orders_discards_terminal_cost_basis_conservatively(self):
        """A still-working residual must not be exposure-accounted as terminal."""
        from merid.risk.global_slot_allocator import (
            get_global_slot_allocator,
            AllocationRequest,
        )

        allocator = get_global_slot_allocator()
        allocated, reason, slot_id = allocator.request_allocation(AllocationRequest(
            agent_id="BTC_15M",
            asset="BTC",
            ticker="KXBTC15M-TEST-STILLWORKING",
            entry_price_cents=60,
            edge_pct=2.0,
            spread_cents=5,
            count=2.00,
        ))
        assert allocated, reason
        assert allocator.update_slot_fill_price(
            slot_id, 50, 1.0, exact_cost_usd=0.50,
        )
        assert allocator.get_total_exposure() == pytest.approx(0.50)

        changed = allocator.sync_with_open_orders([
            {
                "market_id": "KXBTC15M-TEST-STILLWORKING",
                "action": "buy",
                "contracts": "2.00",
                "quantity_cc": 200,
                "remaining_quantity_cc": 100,
                "price_cents": "60",
                "order_id": "still-working-order",
            }
        ])

        assert changed >= 1
        slot = allocator._slots[slot_id]
        assert slot.cost_basis_usd is None
        assert slot.count == pytest.approx(2.0)
        assert slot.entry_price_cents == 60
        assert allocator.get_total_exposure() == pytest.approx(1.20)


class TestLaneAwareEntryBand:
    """Bounded admission lanes carry their own verified price band.

    2026-10-20: the pinned_fav lane's 92-98c band exceeded the profile
    25-80c range — once submit-time EV revalidation was fixed, every
    canonical-valid pinned intent died here as ``slot_allocation_error``.
    The lane stamp swaps in the band the lane's own gate verified; the
    exposure math (count * price vs the $3 cap) is unchanged.
    """

    def setup_method(self):
        from merid.risk.global_slot_allocator import reset_global_slot_allocator
        _pin_allocator_test_policy(self)
        reset_global_slot_allocator()
        # These lane-scoping tests exercise whether the allocator honors the
        # stamped lane band, not the current operator's pinned-fav deployment
        # band.  Pin the historical taker/maker test bands explicitly.
        self._lane_env_patch = patch.dict(os.environ, {
            "MERID_PINNED_FAV_MAKER_MODE": "0",
            "MERID_PINNED_FAV_PRICE_LO": "92",
            "MERID_PINNED_FAV_PRICE_HI": "98",
            "MERID_PINNED_FAV_MAKER_LO": "82",
            "MERID_PINNED_FAV_MAKER_HI": "91",
        })
        self._lane_env_patch.start()

    def teardown_method(self):
        self._lane_env_patch.stop()
        from merid.risk.global_slot_allocator import reset_global_slot_allocator
        reset_global_slot_allocator()
        _unpin_allocator_test_policy(self)

    def _req(self, price_cents, lane, ticker="KXXRP15M-TEST", asset="XRP"):
        from merid.risk.global_slot_allocator import AllocationRequest
        return AllocationRequest(
            agent_id="pf_test",
            asset=asset,
            ticker=ticker,
            entry_price_cents=price_cents,
            edge_pct=-10.0,
            spread_cents=1,
            decision_lane=lane,
        )

    def test_pinned_fav_band_admits_92_98(self):
        from merid.risk.global_slot_allocator import get_global_slot_allocator
        allocator = get_global_slot_allocator()
        allocated, reason, slot_id = allocator.request_allocation(
            self._req(95, "pinned_fav")
        )
        assert allocated, f"95c pinned_fav must fit the lane band: {reason}"
        assert slot_id is not None
        # Exposure still counts at cash notional against the cap.
        assert allocator.get_total_exposure() == pytest.approx(0.95)

    def test_pinned_fav_band_is_bounded(self):
        # The lane band replaces the profile range — it does not widen
        # to 1-99.  Out-of-band lane requests still fail closed.
        with pytest.raises(ValueError, match="outside allowed range"):
            self._req(99, "pinned_fav")   # above lane hi (98)
        with pytest.raises(ValueError, match="outside allowed range"):
            self._req(85, "pinned_fav")   # below lane lo (92)

    def test_generic_request_keeps_profile_ceiling(self):
        from merid.risk.global_slot_allocator import get_global_slot_allocator
        allocator = get_global_slot_allocator()
        # No lane stamp: a 92c ordinary request still dies at the profile
        # ceiling (80c) — the lane exception is stamp-scoped.
        with pytest.raises(ValueError, match="outside allowed range"):
            self._req(92, None)
        allocated, reason, _ = allocator.request_allocation(self._req(50, None))
        assert allocated, f"50c ordinary request should pass: {reason}"

    def test_can_allocate_lane_band(self):
        from merid.risk.global_slot_allocator import get_global_slot_allocator
        allocator = get_global_slot_allocator()
        ok, reason = allocator.can_allocate(
            95, asset="XRP", decision_lane="pinned_fav"
        )
        assert ok, reason
        ok, reason = allocator.can_allocate(95, asset="BTC")
        assert not ok and "above maximum" in reason

    def test_can_allocate_maker_band(self):
        """2026-10-21 live blocker: maker-mode pf bids (82-91c band) emitted
        by the lane died at the router as
        ``slot_allocation_failed:Entry price 86c above maximum 80c`` — the
        call site dropped ``decision_lane`` so the profile ceiling applied.
        With the stamp passed, an 86c bid fits the maker band."""
        os.environ["MERID_PINNED_FAV_MAKER_MODE"] = "1"
        try:
            from merid.risk.global_slot_allocator import (
                get_global_slot_allocator,
            )
            allocator = get_global_slot_allocator()
            ok, reason = allocator.can_allocate(
                86, asset="XRP", decision_lane="pinned_fav"
            )
            assert ok, reason
            # Still bounded: above maker hi (91) fails closed, and an
            # unstamped 86c request still dies at the profile ceiling.
            ok, reason = allocator.can_allocate(
                95, asset="XRP", decision_lane="pinned_fav"
            )
            assert not ok and "above maximum" in reason
            ok, reason = allocator.can_allocate(86, asset="XRP")
            assert not ok and "above maximum" in reason
        finally:
            os.environ["MERID_PINNED_FAV_MAKER_MODE"] = "0"

    def test_settlement_lane_extends_ceiling(self):
        from merid.risk.global_slot_allocator import get_global_slot_allocator
        allocator = get_global_slot_allocator()
        allocated, reason, _ = allocator.request_allocation(
            self._req(96, "settlement_convergence")
        )
        assert allocated, f"96c settlement intent must pass: {reason}"


if __name__ == "__main__":
    pytest.main([__file__, "-v", "-x", "-s"])


def test_fractional_slot_exposure_preserves_half_cent_notional():
    """0.75ct @ 50c consumes exactly $0.375, not a rounded whole cent."""
    from merid.risk.global_slot_allocator import (
        AllocationRequest,
        get_global_slot_allocator,
    )

    allocator = get_global_slot_allocator()
    request = AllocationRequest(
        agent_id="BTC_15M",
        asset="BTC",
        ticker="KXBTC15M-FRAC",
        entry_price_cents=50,
        edge_pct=5.0,
        spread_cents=1,
        count=0.75,
    )
    allocated, reason, slot_id = allocator.request_allocation(request)

    assert allocated, reason
    assert slot_id is not None
    assert allocator.get_total_exposure() == pytest.approx(0.375, abs=1e-9)


def test_request_allocation_check_and_insert_is_atomic_across_threads(monkeypatch):
    """Concurrent entries must not both pass the cap check before either reserves.

    ``can_allocate`` and the slot insertion individually take the allocator
    lock, but the cap is only safe if the check+insert pair is atomic.  The
    first thread is deliberately paused after passing the cap check; the
    second must re-check against the first reservation instead of inheriting
    the stale pre-allocation available exposure.
    """
    import threading
    import time

    from merid.risk import global_slot_allocator as gsa

    monkeypatch.setattr(gsa, "_get_resolved_or_default", lambda: None)
    monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "3.0")
    monkeypatch.setenv("MERID_MAX_EXPOSURE_USD", "3.0")
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MIN_ENTRY_CENTS", 25)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_ENTRY_CENTS", 80)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_CONTRACTS_PER_ORDER", 11)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_POSITIONS_PER_ASSET", 1)
    gsa.reset_global_slot_allocator()
    allocator = gsa.get_global_slot_allocator()

    original_can_allocate = allocator.can_allocate
    btc_passed_check = threading.Event()

    def slow_can_allocate(entry_price_cents, asset=None, count=1.0, decision_lane=None):
        result = original_can_allocate(
            entry_price_cents, asset, count=count, decision_lane=decision_lane
        )
        if asset == "BTC" and result[0]:
            btc_passed_check.set()
            time.sleep(0.10)
        return result

    monkeypatch.setattr(allocator, "can_allocate", slow_can_allocate)

    def _request(asset):
        return gsa.AllocationRequest(
            agent_id=f"{asset}_15M",
            asset=asset,
            ticker=f"KX{asset}15M-RACE",
            entry_price_cents=80,
            edge_pct=5.0,
            spread_cents=1,
            count=3.0,  # $2.40 of the $3 cap; two concurrent entries would exceed it.
        )

    outcomes = {}

    def _run(asset):
        outcomes[asset] = allocator.request_allocation(_request(asset))

    btc_thread = threading.Thread(target=_run, args=("BTC",))
    btc_thread.start()
    assert btc_passed_check.wait(2.0), "BTC thread did not reach the cap check"
    eth_thread = threading.Thread(target=_run, args=("ETH",))
    eth_thread.start()
    btc_thread.join(2.0)
    eth_thread.join(2.0)

    assert not btc_thread.is_alive() and not eth_thread.is_alive()
    assert sum(1 for result in outcomes.values() if result[0]) == 1, outcomes
    assert allocator.get_total_exposure() <= 3.0
    gsa.reset_global_slot_allocator()


def test_update_slot_reservation_revalidates_admission_band(monkeypatch):
    """Late wire mutations may not cross the ordinary or lane-owned price band."""
    from merid.risk import global_slot_allocator as gsa

    monkeypatch.setattr(gsa, "_get_resolved_or_default", lambda: None)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MIN_ENTRY_CENTS", 25)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_ENTRY_CENTS", 80)
    monkeypatch.setattr(gsa, "get_fixed_exposure_cap_usd", lambda: 3.0)
    monkeypatch.setattr(gsa, "get_max_contracts_per_order", lambda: 6)
    monkeypatch.setattr(gsa, "get_max_positions_per_asset", lambda: 1)
    gsa.reset_global_slot_allocator()
    allocator = gsa.get_global_slot_allocator()

    allocated, reason, ordinary_slot = allocator.request_allocation(gsa.AllocationRequest(
        agent_id="BTC_15M", asset="BTC", ticker="KXBTC15M-BAND",
        entry_price_cents=50, edge_pct=5.0, spread_cents=1, count=1.0,
    ))
    assert allocated, reason
    ok, reject = allocator.update_slot_reservation(ordinary_slot, 81, 1.0)
    assert not ok
    assert "admission price band" in reject

    allocated, reason, canary_slot = allocator.request_allocation(gsa.AllocationRequest(
        agent_id="ETH_15M", asset="ETH", ticker="KXETH15M-BAND",
        entry_price_cents=95, edge_pct=5.0, spread_cents=1, count=1.0,
        decision_lane="canary_taker",
    ))
    assert allocated, reason
    ok, reject = allocator.update_slot_reservation(canary_slot, 99, 1.0)
    assert ok, reject
    gsa.reset_global_slot_allocator()


def test_update_slot_reservation_revalidates_cap_atomically(monkeypatch):
    """Late wire mutations must not grow a reservation beyond the fixed cap."""
    from merid.risk import global_slot_allocator as gsa

    monkeypatch.setattr(gsa, "_get_resolved_or_default", lambda: None)
    monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "3.0")
    monkeypatch.setenv("MERID_MAX_EXPOSURE_USD", "3.0")
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MIN_ENTRY_CENTS", 25)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_ENTRY_CENTS", 99)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_CONTRACTS_PER_ORDER", 11)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_POSITIONS_PER_ASSET", 1)
    monkeypatch.setattr(gsa, "get_fixed_exposure_cap_usd", lambda: 3.0)
    monkeypatch.setattr(gsa, "get_max_contracts_per_order", lambda: 11)
    monkeypatch.setattr(gsa, "get_max_positions_per_asset", lambda: 1)
    gsa.reset_global_slot_allocator()
    allocator = gsa.get_global_slot_allocator()

    allocated, reason, slot_id = allocator.request_allocation(gsa.AllocationRequest(
        agent_id="BTC_15M",
        asset="BTC",
        ticker="KXBTC15M-REVERIFY",
        entry_price_cents=80,
        edge_pct=5.0,
        spread_cents=1,
        count=3.0,
    ))
    assert allocated, reason

    ok, reject_reason = allocator.update_slot_reservation(slot_id, 80, 4.0)
    assert not ok
    assert "exposure cap" in reject_reason
    ok, reject_reason = allocator.update_slot_reservation(slot_id, 80, 1.015)
    assert not ok
    assert "invalid reservation economics" in reject_reason
    slot = allocator._slots[slot_id]
    assert slot.entry_price_cents == 80
    assert slot.count == 3.0
    assert allocator.get_total_exposure() == pytest.approx(2.4)

    ok, reject_reason = allocator.update_slot_reservation(slot_id, 90, 3.0)
    assert ok, reject_reason
    assert allocator.get_total_exposure() == pytest.approx(2.7)

    # A late mutation may not grow above the per-order contract ceiling even
    # when the fixed-dollar exposure cap would still admit it.
    allocator.max_contracts_per_order = 3
    ok, reject_reason = allocator.update_slot_reservation(slot_id, 25, 3.01)
    assert not ok
    assert "per order" in reject_reason
    slot = allocator._slots[slot_id]
    assert slot.entry_price_cents == 90
    assert slot.count == 3.0
    gsa.reset_global_slot_allocator()


def test_update_slot_fill_price_rejects_invalid_terminal_evidence(monkeypatch):
    """Terminal fill sync must fail closed rather than corrupt exposure with
    zero/negative quantity or an off-band price."""
    from merid.risk import global_slot_allocator as gsa

    monkeypatch.setattr(gsa, "_get_resolved_or_default", lambda: None)
    monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "3.0")
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MIN_ENTRY_CENTS", 25)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_ENTRY_CENTS", 99)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_CONTRACTS_PER_ORDER", 11)
    gsa.reset_global_slot_allocator()
    allocator = gsa.get_global_slot_allocator()

    allocated, reason, slot_id = allocator.request_allocation(gsa.AllocationRequest(
        agent_id="BTC_15M",
        asset="BTC",
        ticker="KXBTC15M-FILL-EVIDENCE",
        entry_price_cents=80,
        edge_pct=5.0,
        spread_cents=1,
        count=3.0,
    ))
    assert allocated, reason

    assert not allocator.update_slot_fill_price(slot_id, 0, 2.0)
    assert not allocator.update_slot_fill_price(slot_id, 100, 2.0)
    assert not allocator.update_slot_fill_price(slot_id, 75, 0.0)
    assert not allocator.update_slot_fill_price(slot_id, 75, -0.5)
    assert not allocator.update_slot_fill_price(slot_id, 75, 0.015)
    slot = allocator._slots[slot_id]
    assert slot.entry_price_cents == 80
    assert slot.count == 3.0
    assert allocator.get_total_exposure() == pytest.approx(2.4)
    gsa.reset_global_slot_allocator()


def test_terminal_exact_cost_basis_and_partial_close_prorate(monkeypatch):
    """Mixed-price terminal execution must not be requantized to integer cents."""
    from merid.risk import global_slot_allocator as gsa

    monkeypatch.setattr(gsa, "_get_resolved_or_default", lambda: None)
    monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "3.0")
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MIN_ENTRY_CENTS", 25)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_ENTRY_CENTS", 99)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_CONTRACTS_PER_ORDER", 11)
    gsa.reset_global_slot_allocator()
    allocator = gsa.get_global_slot_allocator()

    allocated, reason, slot_id = allocator.request_allocation(gsa.AllocationRequest(
        agent_id="BTC_15M", asset="BTC", ticker="KXBTC15M-EXACT-COST",
        entry_price_cents=90, edge_pct=5.0, spread_cents=1, count=1.0,
    ))
    assert allocated, reason

    # A 1ct execution may volume-weight to 85.5c across mixed price-improved
    # fills.  Integer-cent slot accounting cannot represent that exactly.
    assert allocator.update_slot_fill_price(
        slot_id, 86, 1.0, exact_cost_usd=0.855,
    )
    slot = allocator._slots[slot_id]
    assert slot.cost_basis_usd == pytest.approx(0.855)
    assert allocator.get_total_exposure() == pytest.approx(0.855)

    # A half-position close releases the exact basis pro-rata instead of
    # multiplying the residual by the rounded integer average (0.5 * 86c).
    assert allocator.update_slot_fill_price(slot_id, 86, 0.5)
    assert allocator.get_total_exposure() == pytest.approx(0.4275)

    # Reusing the same slot object as a pre-fill reservation (defensive path)
    # discards terminal cost evidence and returns to worst-case limit exposure.
    ok, reject = allocator.update_slot_reservation(slot_id, 90, 1.0)
    assert ok, reject
    assert allocator._slots[slot_id].cost_basis_usd is None
    assert allocator.get_total_exposure() == pytest.approx(0.9)
    gsa.reset_global_slot_allocator()


def test_position_cache_partial_close_after_terminal_evidence_shrinks_exact_basis(monkeypatch):
    """Terminal-cost slots distinguish real partial closes from working residuals."""
    from unittest.mock import MagicMock, patch
    from merid.risk import global_slot_allocator as gsa

    monkeypatch.setattr(gsa, "_get_resolved_or_default", lambda: None)
    monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "3.0")
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MIN_ENTRY_CENTS", 25)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_ENTRY_CENTS", 99)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_CONTRACTS_PER_ORDER", 11)
    gsa.reset_global_slot_allocator()
    allocator = gsa.get_global_slot_allocator()

    allocated, reason, slot_id = allocator.request_allocation(gsa.AllocationRequest(
        agent_id="BTC_15M", asset="BTC", ticker="KXBTC15M-TERM-PARTIAL-CLOSE",
        entry_price_cents=50, edge_pct=5.0, spread_cents=1, count=1.5,
    ))
    assert allocated, reason
    assert allocator.update_slot_fill_price(
        slot_id, 43, 1.0, exact_cost_usd=0.43,
    )

    with patch("merid.event_venues.kalshi.position_cache.get_position_cache") as mock_get_cache:
        mock_cache = MagicMock()
        mock_position = MagicMock()
        mock_position.market_id = "KXBTC15M-TERM-PARTIAL-CLOSE"
        mock_position.contracts = 0.6
        mock_position.avg_price_cents = 43
        mock_position.notional_usd = 0.258
        mock_cache.get_all_positions.return_value = [mock_position]
        mock_get_cache.return_value = mock_cache

        allocator.sync_with_position_cache()
        slot = allocator._slots[slot_id]
        assert slot.count == pytest.approx(0.6)
        assert slot.cost_basis_usd == pytest.approx(0.258)
        assert allocator.get_total_exposure() == pytest.approx(0.258)
    gsa.reset_global_slot_allocator()


def test_position_cache_reconstructed_slot_uses_exact_residual_cost_basis(monkeypatch):
    """Restart/cache reconstruction must not requantize exact fractional cost."""
    from unittest.mock import MagicMock, patch
    from merid.risk import global_slot_allocator as gsa

    monkeypatch.setattr(gsa, "_get_resolved_or_default", lambda: None)
    monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "3.0")
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MIN_ENTRY_CENTS", 25)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_ENTRY_CENTS", 99)
    monkeypatch.setattr(gsa.GlobalSlotAllocator, "MAX_CONTRACTS_PER_ORDER", 11)
    gsa.reset_global_slot_allocator()
    allocator = gsa.get_global_slot_allocator()

    with patch("merid.event_venues.kalshi.position_cache.get_position_cache") as mock_get_cache:
        mock_cache = MagicMock()
        mock_position = MagicMock()
        mock_position.market_id = "KXBTC15M-RECONSTRUCT-EXACT"
        mock_position.contracts = 1.5
        mock_position.avg_price_cents = 41
        mock_position.notional_usd = 0.615
        mock_position.entry_price_cost_usd = 0.61845
        mock_position.agent_id = "BTC_15M"
        mock_cache.get_all_positions.return_value = [mock_position]
        mock_get_cache.return_value = mock_cache

        assert allocator.sync_with_position_cache() == 1

    slot = next(iter(allocator._slots.values()))
    assert slot.count == pytest.approx(1.5)
    assert slot.cost_basis_usd == pytest.approx(0.61845)
    assert allocator.get_total_exposure() == pytest.approx(0.61845)
    gsa.reset_global_slot_allocator()


def test_unresolved_allocator_helpers_fail_closed(monkeypatch):
    """Pre-resolution env values must not raise the conservative fallback caps."""
    import merid.risk.global_slot_allocator as gsa
    from merid.config.live_config import reset_resolved_live_config

    monkeypatch.setattr(gsa, "_get_resolved_or_default", lambda: None)
    for key in (
        "MERID_FIXED_EXPOSURE_CAP_USD",
        "MERID_MAX_EXPOSURE_USD",
        "MERID_MAX_CONTRACTS_PER_ORDER",
        "MERID_MAX_POSITIONS_PER_ASSET",
    ):
        monkeypatch.delenv(key, raising=False)
    reset_resolved_live_config()
    try:
        assert gsa.get_fixed_exposure_cap_usd() == 2.50
        assert gsa.get_max_contracts_per_order() == 6
        assert gsa.get_max_positions_per_asset() == 1

        monkeypatch.setenv("MERID_FIXED_EXPOSURE_CAP_USD", "11.00")
        monkeypatch.setenv("MERID_MAX_CONTRACTS_PER_ORDER", "11")
        monkeypatch.setenv("MERID_MAX_POSITIONS_PER_ASSET", "11")
        assert gsa.get_fixed_exposure_cap_usd() == 2.50
        assert gsa.get_max_contracts_per_order() == 6
        assert gsa.get_max_positions_per_asset() == 1
    finally:
        reset_resolved_live_config()
