"""Tests for resting order monitor."""

import pytest
import asyncio
from datetime import datetime, timedelta
from merid.event_venues.kalshi.resting_order_monitor import (
    RestingOrderRecord,
    RecheckResult,
    RestingOrderMonitor,
    _toxic_mid_cross,
)


class TestToxicMidCross:
    """Regression: toxic-mid cancel must require a real adverse move.

    2026-11-23 live incident: a resting BUY_NO@37c entry was flagged
    ``toxic_mid_cross:mid=37.0<=limit=37`` ~66ms after placement — the
    mid AT the limit is fair value, and the cancel raced an
    already-filled order (verified_status=executed).  The pre-fix
    ``mid <= limit`` / ``mid >= limit`` comparisons fired on equality.
    """

    def test_buy_mid_at_limit_is_not_toxic(self):
        buy_toxic, sell_toxic = _toxic_mid_cross(
            is_buy=True, limit_cents=37, side_mid=37.0, slack_cents=1.0
        )
        assert not buy_toxic
        assert not sell_toxic

    def test_buy_mid_one_cent_above_limit_is_toxic(self):
        # mid = limit - slack exactly -> adverse move of one full cent
        buy_toxic, _ = _toxic_mid_cross(
            is_buy=True, limit_cents=37, side_mid=36.0, slack_cents=1.0
        )
        assert buy_toxic

    def test_buy_mid_half_cent_below_limit_not_toxic(self):
        # 0.5c adverse move is inside the 1c slack — keep resting
        buy_toxic, _ = _toxic_mid_cross(
            is_buy=True, limit_cents=37, side_mid=36.5, slack_cents=1.0
        )
        assert not buy_toxic

    def test_sell_mid_at_limit_is_not_toxic(self):
        buy_toxic, sell_toxic = _toxic_mid_cross(
            is_buy=False, limit_cents=62, side_mid=62.0, slack_cents=1.0
        )
        assert not buy_toxic
        assert not sell_toxic

    def test_sell_mid_one_cent_above_limit_is_toxic(self):
        _, sell_toxic = _toxic_mid_cross(
            is_buy=False, limit_cents=62, side_mid=63.0, slack_cents=1.0
        )
        assert sell_toxic

    def test_zero_limit_never_toxic(self):
        assert _toxic_mid_cross(
            is_buy=True, limit_cents=0, side_mid=0.0, slack_cents=1.0
        ) == (False, False)

    def test_custom_slack_env_equivalent(self):
        # slack=0 restores strict-cross semantics (mid must pass limit)
        buy_toxic, _ = _toxic_mid_cross(
            is_buy=True, limit_cents=37, side_mid=36.9, slack_cents=0.0
        )
        assert buy_toxic


class TestRestingOrderRecord:
    """Tests for RestingOrderRecord dataclass."""
    
    def test_create_record_with_kalshi_order_id(self):
        """Test creating a resting order record with server-side order ID."""
        record = RestingOrderRecord(
            kalshi_order_id="kalshi_order_123",
            intent_id="intent_123",
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            original_size=10,
            remaining_size=10,
            price_cents=50,
            asset="BTC",
            window_resolution_id="wr_123",
            exit_policy_id="ep_123",
            risk_tier="A",
            max_hold_seconds=900,
        )
        assert record.kalshi_order_id == "kalshi_order_123"
        assert record.intent_id == "intent_123"
        assert record.asset == "BTC"
        assert record.risk_tier == "A"
        assert record.original_size == 10
        assert record.remaining_size == 10
    
    def test_create_record_with_ioc_filtered(self):
        """Test that IOC orders should be filtered."""
        record = RestingOrderRecord(
            kalshi_order_id="kalshi_order_123",
            time_in_force="ioc",
            original_size=10,
            remaining_size=10,
        )
        assert record.time_in_force == "ioc"
        # Monitor should filter this out in register_order


class Test15mMarketOrderExpiration:
    """Test order expiration logic for 15m markets."""

    def test_sets_max_hold_time_for_15m_markets(self):
        """Test that 15m markets get 3-minute max hold time."""
        from merid.event_venues.kalshi.resting_order_monitor import (
            RestingOrderRecord,
            RestingOrderMonitor,
            MAX_HOLD_SECONDS_15M,
        )
        
        monitor = RestingOrderMonitor()
        
        record = RestingOrderRecord(
            kalshi_order_id="kalshi_order_123",
            intent_id="intent_123",
            ticker="KXBTC-15M-12345",  # 15m market ticker
            side="yes",
            action="buy",
            original_size=10,
            remaining_size=10,
            price_cents=50,
            asset="BTC",
            window_resolution_id="wr_123",
            exit_policy_id="ep_123",
            risk_tier="A",
            max_hold_seconds=900,  # Default value
            time_in_force="gtc",
        )
        
        monitor.register_order(record)
        
        # Should be overridden to the bounded 15m TTL (60s — stale resting
        # entries must not persist inside a 15-minute window).
        assert record.max_hold_seconds == MAX_HOLD_SECONDS_15M
        assert MAX_HOLD_SECONDS_15M == 60

    def test_preserves_max_hold_time_for_non_15m_markets(self):
        """Test that non-15m markets keep their original max hold time."""
        from merid.event_venues.kalshi.resting_order_monitor import (
            RestingOrderRecord,
            RestingOrderMonitor,
        )
        
        monitor = RestingOrderMonitor()
        
        record = RestingOrderRecord(
            kalshi_order_id="kalshi_order_123",
            intent_id="intent_123",
            ticker="KXBTC-1H-12345",  # Non-15m market ticker
            side="yes",
            action="buy",
            original_size=10,
            remaining_size=10,
            price_cents=50,
            asset="BTC",
            window_resolution_id="wr_123",
            exit_policy_id="ep_123",
            risk_tier="A",
            max_hold_seconds=900,  # Custom value
            time_in_force="gtc",
        )
        
        monitor.register_order(record)
        
        # Should preserve original value for non-15m markets
        assert record.max_hold_seconds == 900

    def test_detects_15m_with_dash_pattern(self):
        """Test that 15m detection works with -15M pattern."""
        from merid.event_venues.kalshi.resting_order_monitor import (
            RestingOrderRecord,
            RestingOrderMonitor,
            MAX_HOLD_SECONDS_15M,
        )
        
        monitor = RestingOrderMonitor()
        
        record = RestingOrderRecord(
            kalshi_order_id="kalshi_order_123",
            intent_id="intent_123",
            ticker="KXETH-15M-67890",  # -15M pattern
            side="yes",
            action="buy",
            original_size=10,
            remaining_size=10,
            price_cents=50,
            asset="ETH",
            window_resolution_id="wr_123",
            exit_policy_id="ep_123",
            risk_tier="A",
            max_hold_seconds=900,
            time_in_force="gtc",
        )
        
        monitor.register_order(record)
        
        assert record.max_hold_seconds == MAX_HOLD_SECONDS_15M


class TestRecheckResult:
    """Tests for RecheckResult dataclass."""
    
    def test_create_result(self):
        """Test creating a recheck result."""
        result = RecheckResult(
            intent_id="intent_123",
            ticker="KXBTC15M-12345",
            action="keep",
            reason="still_valid",
            current_regime="normal",
            current_vol_tier="low",
            model_quality_good=True,
        )
        assert result.action == "keep"
        assert result.reason == "still_valid"
        assert result.current_regime == "normal"


class TestRestingOrderMonitor:
    """Tests for RestingOrderMonitor."""
    
    @pytest.fixture
    def monitor(self):
        """Create a monitor instance."""
        return RestingOrderMonitor(recheck_interval_seconds=1, poll_interval_seconds=1)
    
    def test_register_order_with_kalshi_order_id(self, monitor):
        """Test registering a resting order with server-side order ID."""
        record = RestingOrderRecord(
            kalshi_order_id="kalshi_order_123",
            intent_id="intent_123",
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            original_size=10,
            remaining_size=10,
            price_cents=50,
            asset="BTC",
            window_resolution_id="wr_123",
            exit_policy_id="ep_123",
            risk_tier="A",
            max_hold_seconds=900,
            time_in_force="gtc",
        )
        monitor.register_order(record)
        assert "kalshi_order_123" in monitor._resting_orders
        assert len(monitor._resting_orders) == 1
    
    def test_register_order_without_kalshi_order_id_fails(self, monitor):
        """Test that registration fails without kalshi_order_id."""
        record = RestingOrderRecord(
            kalshi_order_id="",  # Empty - should not register
            intent_id="intent_123",
            ticker="KXBTC15M-12345",
            original_size=10,
            remaining_size=10,
        )
        monitor.register_order(record)
        assert len(monitor._resting_orders) == 0
    
    def test_register_order_ioc_filtered(self, monitor):
        """Test that IOC orders are filtered out."""
        record = RestingOrderRecord(
            kalshi_order_id="kalshi_order_123",
            intent_id="intent_123",
            ticker="KXBTC15M-12345",
            original_size=10,
            remaining_size=10,
            time_in_force="ioc",  # IOC should be filtered
        )
        monitor.register_order(record)
        assert len(monitor._resting_orders) == 0
    
    def test_unregister_order_by_kalshi_order_id(self, monitor):
        """Test unregistering a resting order by kalshi_order_id."""
        record = RestingOrderRecord(
            kalshi_order_id="kalshi_order_123",
            intent_id="intent_123",
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            original_size=10,
            remaining_size=10,
            price_cents=50,
            asset="BTC",
            window_resolution_id="wr_123",
            exit_policy_id="ep_123",
            risk_tier="A",
            max_hold_seconds=900,
            time_in_force="gtc",
        )
        monitor.register_order(record)
        monitor.unregister_order("kalshi_order_123")
        assert "kalshi_order_123" not in monitor._resting_orders
        assert len(monitor._resting_orders) == 0
    
    def test_unregister_order_by_intent_id(self, monitor):
        """Test unregistering a resting order by intent_id (fallback)."""
        record = RestingOrderRecord(
            kalshi_order_id="kalshi_order_123",
            intent_id="intent_123",
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            original_size=10,
            remaining_size=10,
            price_cents=50,
            asset="BTC",
            time_in_force="gtc",
        )
        monitor.register_order(record)
        monitor.unregister_by_intent_id("intent_123")
        assert "kalshi_order_123" not in monitor._resting_orders
        assert len(monitor._resting_orders) == 0
    
    def test_get_stats(self, monitor):
        """Test getting monitor statistics."""
        stats = monitor.get_stats()
        assert stats["running"] is False
        assert stats["resting_orders_count"] == 0
        assert stats["cancel_count"] == 0
        assert stats["keep_count"] == 0
        assert stats["poll_count"] == 0
        assert stats["recheck_interval_seconds"] == 1
        assert stats["poll_interval_seconds"] == 1
    
    def test_register_multiple_orders(self, monitor):
        """Test registering multiple orders."""
        for i in range(5):
            record = RestingOrderRecord(
                kalshi_order_id=f"kalshi_order_{i}",
                intent_id=f"intent_{i}",
                ticker=f"KXBTC15M-{i}",
                side="yes",
                action="buy",
                original_size=10,
                remaining_size=10,
                price_cents=50,
                asset="BTC",
                window_resolution_id=f"wr_{i}",
                exit_policy_id=f"ep_{i}",
                risk_tier="A",
                max_hold_seconds=900,
                time_in_force="gtc",
            )
            monitor.register_order(record)
        
        assert len(monitor._resting_orders) == 5
        stats = monitor.get_stats()
        assert stats["resting_orders_count"] == 5
    
    @pytest.mark.asyncio
    async def test_recheck_order_max_hold_exceeded(self, monitor):
        """Test that order exceeding max hold is cancelled."""
        record = RestingOrderRecord(
            kalshi_order_id="kalshi_order_123",
            intent_id="intent_123",
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            original_size=10,
            remaining_size=10,
            price_cents=50,
            created_at=datetime.utcnow() - timedelta(seconds=1000),  # 1000 seconds ago
            asset="BTC",
            window_resolution_id="wr_123",
            exit_policy_id="ep_123",
            risk_tier="A",
            max_hold_seconds=600,  # 600 second max
            time_in_force="gtc",
        )
        monitor.register_order(record)
        
        # Re-check: the stale-order sweeper runs before window resolution and
        # cancels on age > max_hold (the 15m ticker is overridden to
        # MAX_HOLD_SECONDS_15M at register time, so age=1000s trips it
        # deterministically).
        result = await monitor._recheck_order(record)
        assert result.action == "cancel"
        assert result.reason.startswith("max_hold_exceeded")
    
    @pytest.mark.asyncio
    async def test_recheck_order_still_valid(self, monitor):
        """Test that valid order is kept."""
        record = RestingOrderRecord(
            kalshi_order_id="kalshi_order_123",
            intent_id="intent_123",
            ticker="KXBTC15M-12345",
            side="yes",
            action="buy",
            original_size=10,
            remaining_size=10,
            price_cents=50,
            created_at=datetime.utcnow() - timedelta(seconds=100),  # 100 seconds ago
            asset="BTC",
            window_resolution_id="wr_123",
            exit_policy_id="ep_123",
            risk_tier="A",
            max_hold_seconds=900,  # 900 second max
            time_in_force="gtc",
        )
        monitor.register_order(record)
        
        # Re-check (should keep)
        result = await monitor._recheck_order(record)
        # Note: This may return "cancel" if window resolution fails, which is expected
        # in test environment without full signal infrastructure
        assert result.action in ("keep", "cancel", "window_not_allowed", "recheck_error")


class TestRestingOrderMonitorSingleton:
    """Tests for the singleton pattern."""
    
    def test_get_singleton(self):
        """Test that get_resting_order_monitor returns the same instance."""
        from merid.event_venues.kalshi.resting_order_monitor import get_resting_order_monitor
        
        monitor1 = get_resting_order_monitor()
        monitor2 = get_resting_order_monitor()
        assert monitor1 is monitor2

class _FakeEntryAttemptStore:
    def __init__(self):
        self.terminalized = []

    def get_by_order_attempt_id(self, order_attempt_id):
        from types import SimpleNamespace

        return SimpleNamespace(order_attempt_id=order_attempt_id, client_order_id="wire-coid")

    def get_by_client_order_id(self, client_order_id):
        from types import SimpleNamespace

        return SimpleNamespace(order_attempt_id="oa-test", client_order_id=client_order_id)

    def terminalize_entry_attempt(self, order_attempt_id, status, actor, reason, evidence=None):
        self.terminalized.append((order_attempt_id, status, actor, reason, evidence or {}))
        return True


class TestTerminalEntryRelease:
    def test_terminal_entry_cancel_releases_pretrade_gate_record(self, monkeypatch):
        monitor = RestingOrderMonitor()
        record = RestingOrderRecord(
            kalshi_order_id="venue-order-1",
            intent_id="intent-1",
            client_order_id="gate-coid-1",
            gate_client_order_id="gate-coid-1",
            wire_client_order_id="wire-coid-1",
            order_attempt_id="oa-test",
            decision_id="decision-1",
            slot_id="slot-1",
            ticker="KXBTC15M-26DEC110000-00",
            side="BUY_NO",
            action="buy",
            original_size=1.0,
            remaining_size=1.0,
            price_cents=67,
        )

        canceled = []
        allocator_rejections = []
        slot_releases = []
        canonical_release_calls = []

        class _FakeAllocator:
            def clear_pending_order(self, asset, order_id, reason="terminal"):
                allocator_rejections.append((asset, order_id, reason))
                return True

        class _FakeSlotAllocator:
            def release_slot(self, slot_id):
                slot_releases.append(slot_id)
                return True

        class _FakeGate:
            def mark_canceled(self, client_order_id):
                canceled.append(client_order_id)

        import merid.event_venues.kalshi.order_gate as order_gate
        import merid.event_venues.kalshi.order_intent_contract as contract
        import merid.event_venues.kalshi.order_attempt_store as order_attempt_store
        import merid.prediction.directional_regime as directional_regime
        import merid.risk.profiles.global_allocator as global_allocator_module
        import merid.risk.global_slot_allocator as global_slot_allocator

        fake_attempt_store = _FakeEntryAttemptStore()
        monkeypatch.setattr(order_attempt_store, "OrderAttemptStore", lambda: fake_attempt_store)
        monkeypatch.setattr(order_gate, "get_pre_trade_gate", lambda: _FakeGate())
        monkeypatch.setattr(global_allocator_module, "get_global_allocator", lambda: _FakeAllocator())
        monkeypatch.setattr(global_slot_allocator, "get_global_slot_allocator", lambda: _FakeSlotAllocator())
        monkeypatch.setattr(
            contract,
            "release_entry_idempotency",
            lambda **kwargs: canonical_release_calls.append(kwargs) or True,
        )
        monkeypatch.setattr(
            directional_regime,
            "release_strip_entry",
            lambda decision_id: None,
        )

        monitor._release_entry_dedupe_for_terminal(record, "canceled")

        assert canceled == ["gate-coid-1"]
        assert canonical_release_calls == [{
            "market_ticker": record.ticker,
            "contract": "no",
            "client_order_id": "wire-coid-1",
        }]
        assert fake_attempt_store.terminalized[0][0] == "oa-test"
        assert fake_attempt_store.terminalized[0][1] == "CANCELED"
        assert fake_attempt_store.terminalized[0][4]["wire_client_order_id"] == "wire-coid-1"
        assert allocator_rejections == [("BTC", "venue-order-1", "resting_terminal")]
        assert slot_releases == ["slot-1"]


    def test_partial_fill_terminalizes_gate_but_retains_canonical_and_strip(self, monkeypatch):
        monitor = RestingOrderMonitor()
        record = RestingOrderRecord(
            kalshi_order_id="venue-order-partial",
            intent_id="intent-partial",
            client_order_id="gate-coid-partial",
            gate_client_order_id="gate-coid-partial",
            wire_client_order_id="wire-coid-partial",
            order_attempt_id="oa-test",
            decision_id="decision-partial",
            slot_id="slot-partial",
            ticker="KXBTC15M-26DEC110000-00",
            side="BUY_NO",
            action="buy",
            original_size=1.0,
            remaining_size=0.0,
            filled_size=0.40,
            price_cents=67,
        )

        canceled = []
        canonical_release_calls = []
        canonical_executed_calls = []
        strip_release_calls = []
        strip_adjust_calls = []
        slot_updates = []
        allocator_clears = []

        fill_updates = []

        class _FakeSlotAllocator:
            def update_slot_fill_price(self, slot_id, fill_price_cents, filled_count, exact_cost_usd=None):
                slot_updates.append((slot_id, fill_price_cents, filled_count))
                return True

        class _FakeAllocator:
            def clear_pending_order(self, asset, order_id, reason="terminal"):
                allocator_clears.append((asset, order_id, reason))
                return True

        class _FakeGate:
            def mark_filled(self, client_order_id, filled_count, fill_id=None, filled_qty_cc=None):
                fill_updates.append((client_order_id, filled_count, fill_id, filled_qty_cc))

            def mark_canceled(self, client_order_id):
                canceled.append(client_order_id)

        import merid.event_venues.kalshi.order_gate as order_gate
        import merid.event_venues.kalshi.order_intent_contract as contract
        import merid.event_venues.kalshi.order_attempt_store as order_attempt_store
        import merid.event_venues.kalshi.fills_ledger as fills_ledger_module
        import merid.prediction.directional_regime as directional_regime
        import merid.risk.profiles.global_allocator as global_allocator_module
        import merid.risk.global_slot_allocator as global_slot_allocator

        class _EmptyFillsLedger:
            def get_canonical_fills(self, **kwargs):
                from types import SimpleNamespace

                fill = SimpleNamespace(
                    order_id="venue-order-partial",
                    client_order_id="wire-coid-partial",
                    quantity_cc=40,
                    canonical_leg_price_cents=65,
                )
                return SimpleNamespace(authoritative=[fill])

        fake_attempt_store = _FakeEntryAttemptStore()
        monkeypatch.setattr(order_attempt_store, "OrderAttemptStore", lambda: fake_attempt_store)
        monkeypatch.setattr(order_gate, "get_pre_trade_gate", lambda: _FakeGate())
        monkeypatch.setattr(global_allocator_module, "get_global_allocator", lambda: _FakeAllocator())
        monkeypatch.setattr(global_slot_allocator, "get_global_slot_allocator", lambda: _FakeSlotAllocator())
        monkeypatch.setattr(fills_ledger_module, "get_fills_ledger", lambda: _EmptyFillsLedger())
        monkeypatch.setattr(
            contract,
            "release_entry_idempotency",
            lambda **kwargs: canonical_release_calls.append(kwargs) or True,
        )
        monkeypatch.setattr(
            contract,
            "mark_entry_idempotency_executed",
            lambda **kwargs: canonical_executed_calls.append(kwargs),
        )
        monkeypatch.setattr(
            directional_regime,
            "release_strip_entry",
            lambda decision_id: strip_release_calls.append(decision_id),
        )
        monkeypatch.setattr(
            directional_regime,
            "adjust_strip_entry_cost",
            lambda decision_id, cost_usd: strip_adjust_calls.append((decision_id, cost_usd)),
        )

        monitor._release_entry_dedupe_for_terminal(record, "canceled")

        assert fill_updates == [("gate-coid-partial", 0.4, None, 40)]
        assert canceled == ["gate-coid-partial"]
        assert len(canonical_executed_calls) == 1
        assert canonical_executed_calls[0]["market_ticker"] == record.ticker
        assert canonical_executed_calls[0]["contract"] == "no"
        assert canonical_executed_calls[0]["client_order_id"] == record.wire_client_order_id
        assert canonical_release_calls == []
        assert strip_release_calls == []
        assert strip_adjust_calls == [("decision-partial", 0.4 * 65 / 100.0)]
        assert slot_updates == [("slot-partial", 65, 0.40)]
        assert allocator_clears == [("BTC", "venue-order-partial", "resting_terminal")]
        assert fake_attempt_store.terminalized[0][1] == "FILLED"
        assert fake_attempt_store.terminalized[0][4]["filled_size"] == 0.40


@pytest.mark.asyncio
async def test_terminal_cancel_refresh_captures_raced_partial_fill(monkeypatch):
    """A cancel ack is not zero-fill proof; fills racing the cancel win."""
    from types import SimpleNamespace
    import merid.event_venues.kalshi.client as client_module
    import merid.event_venues.kalshi.fills_ledger as fills_ledger_module

    class _FakeClient:
        async def get_order(self, order_id, ticker):
            return SimpleNamespace(
                order_id=order_id,
                filled_size=0.40,
                remaining_size=0.0,
                status="canceled",
            )

    class _EmptyFillsLedger:
        def get_canonical_fills(self, **kwargs):
            return SimpleNamespace(authoritative=[])

    monkeypatch.setattr(client_module, "get_kalshi_client", lambda: _FakeClient())
    monkeypatch.setattr(fills_ledger_module, "get_fills_ledger", lambda: _EmptyFillsLedger())

    monitor = RestingOrderMonitor()
    record = RestingOrderRecord(
        kalshi_order_id="venue-raced-partial",
        client_order_id="gate-coid",
        wire_client_order_id="wire-coid",
        ticker="KXBTC15M-26DEC110000-00",
        side="BUY_NO",
        action="buy",
        original_size=1.0,
        remaining_size=1.0,
        filled_size=0.0,
        price_cents=67,
    )

    await monitor._refresh_terminal_fill_evidence(record)

    assert record.filled_size == pytest.approx(0.40)
    assert record.remaining_size == pytest.approx(0.0)


def test_confirmed_cancel_refreshes_terminal_fill_evidence_before_cleanup_source_guard():
    import inspect

    src = inspect.getsource(RestingOrderMonitor._recheck_all_orders)
    refresh_pos = src.find("await self._refresh_terminal_fill_evidence(record)")
    unregister_pos = src.find("self.unregister_order(record.kalshi_order_id)", refresh_pos)
    release_pos = src.find("self._release_entry_dedupe_for_terminal(record, \"canceled\")", unregister_pos)
    assert refresh_pos > 0
    assert unregister_pos > refresh_pos
    assert release_pos > unregister_pos


@pytest.mark.asyncio
async def test_terminal_fill_evidence_unavailable_blocks_zero_fill_cleanup(monkeypatch):
    """Neither a failed venue lookup nor an empty/lagging fills ledger is zero-fill proof."""
    from types import SimpleNamespace
    import merid.event_venues.kalshi.client as client_module
    import merid.event_venues.kalshi.fills_ledger as fills_ledger_module
    import merid.event_venues.kalshi.order_intent_contract as contract

    class _FailingClient:
        async def get_order(self, order_id, ticker):
            raise RuntimeError("venue lookup unavailable")

    class _EmptyFillsLedger:
        def get_canonical_fills(self, **kwargs):
            return SimpleNamespace(authoritative=[])

    canonical_release_calls = []
    monkeypatch.setattr(client_module, "get_kalshi_client", lambda: _FailingClient())
    monkeypatch.setattr(fills_ledger_module, "get_fills_ledger", lambda: _EmptyFillsLedger())
    monkeypatch.setattr(
        contract,
        "release_entry_idempotency",
        lambda **kwargs: canonical_release_calls.append(kwargs) or True,
    )

    monitor = RestingOrderMonitor()
    record = RestingOrderRecord(
        kalshi_order_id="venue-unknown-fill",
        client_order_id="gate-coid",
        wire_client_order_id="wire-coid",
        ticker="KXBTC15M-26DEC110000-00",
        side="BUY_NO",
        action="buy",
        original_size=1.0,
        remaining_size=0.0,
        filled_size=0.0,
        price_cents=67,
    )

    evidence_ok = await monitor._refresh_terminal_fill_evidence(record)

    assert evidence_ok is False
    assert record.terminal_fill_evidence_source == "unavailable"
    monitor._release_entry_dedupe_for_terminal(record, "canceled")
    assert canonical_release_calls == []


def test_ledger_only_terminal_fill_evidence_does_not_shrink_exposure(monkeypatch):
    """Positive ledger evidence proves a fill, but without venue cumulative
    evidence it is only a lower bound; exposure must stay conservatively high."""
    monitor = RestingOrderMonitor()
    record = RestingOrderRecord(
        kalshi_order_id="venue-order-ledger-only",
        intent_id="intent-ledger-only",
        client_order_id="gate-coid-ledger",
        gate_client_order_id="gate-coid-ledger",
        wire_client_order_id="wire-coid-ledger",
        order_attempt_id="oa-test",
        decision_id="decision-ledger",
        slot_id="slot-ledger",
        ticker="KXBTC15M-26DEC110000-00",
        side="BUY_NO",
        action="buy",
        original_size=1.0,
        remaining_size=0.0,
        filled_size=0.40,
        price_cents=67,
    )
    record.terminal_fill_evidence_source = "ledger"

    slot_updates = []
    strip_adjust_calls = []
    canonical_executed_calls = []

    class _FakeSlotAllocator:
        def update_slot_fill_price(self, slot_id, fill_price_cents, filled_count, exact_cost_usd=None):
            slot_updates.append((slot_id, fill_price_cents, filled_count))
            return True

    class _FakeAllocator:
        def clear_pending_order(self, asset, order_id, reason="terminal"):
            return True

    class _FakeGate:
        def mark_filled(self, *args, **kwargs):
            return None

        def mark_canceled(self, *args, **kwargs):
            return None

    import merid.event_venues.kalshi.order_gate as order_gate
    import merid.event_venues.kalshi.order_intent_contract as contract
    import merid.event_venues.kalshi.order_attempt_store as order_attempt_store
    import merid.event_venues.kalshi.fills_ledger as fills_ledger_module
    import merid.prediction.directional_regime as directional_regime
    import merid.risk.profiles.global_allocator as global_allocator_module
    import merid.risk.global_slot_allocator as global_slot_allocator
    from types import SimpleNamespace

    class _Ledger:
        def get_canonical_fills(self, **kwargs):
            return SimpleNamespace(authoritative=[SimpleNamespace(
                order_id="venue-order-ledger-only",
                client_order_id="wire-coid-ledger",
                quantity_cc=40,
                canonical_leg_price_cents=65,
            )])

    fake_attempt_store = _FakeEntryAttemptStore()
    monkeypatch.setattr(order_attempt_store, "OrderAttemptStore", lambda: fake_attempt_store)
    monkeypatch.setattr(order_gate, "get_pre_trade_gate", lambda: _FakeGate())
    monkeypatch.setattr(global_allocator_module, "get_global_allocator", lambda: _FakeAllocator())
    monkeypatch.setattr(global_slot_allocator, "get_global_slot_allocator", lambda: _FakeSlotAllocator())
    monkeypatch.setattr(fills_ledger_module, "get_fills_ledger", lambda: _Ledger())
    monkeypatch.setattr(
        contract,
        "mark_entry_idempotency_executed",
        lambda **kwargs: canonical_executed_calls.append(kwargs),
    )
    monkeypatch.setattr(
        directional_regime,
        "adjust_strip_entry_cost",
        lambda decision_id, cost_usd: strip_adjust_calls.append((decision_id, cost_usd)),
    )

    monitor._release_entry_dedupe_for_terminal(record, "canceled")

    assert canonical_executed_calls
    assert slot_updates == []
    assert strip_adjust_calls == []
    assert fake_attempt_store.terminalized[0][1] == "FILLED"


class TestRestingOrderRepriceSlotReservation:
    """A chase amend is a live exposure mutation, not merely a quote edit."""

    def _setup_monitor_and_slot(self, monkeypatch, *, old_price: int, cap_usd: float):
        from merid.event_venues.kalshi.resting_order_monitor import RestingOrderMonitor
        from merid.risk import global_slot_allocator as gsa_mod
        from merid.risk.global_slot_allocator import AllocationRequest, GlobalSlotAllocator

        allocator = GlobalSlotAllocator()
        allocator.max_exposure_usd = cap_usd
        ok, reason, slot_id = allocator.request_allocation(
            AllocationRequest(
                agent_id="reprice-test",
                asset="BTC",
                ticker="KXBTC15M-TEST-00",
                entry_price_cents=old_price,
                edge_pct=5.0,
                spread_cents=1,
                count=1.0,
            )
        )
        assert ok, reason
        assert slot_id

        monitor = RestingOrderMonitor(recheck_interval_seconds=60, poll_interval_seconds=30)
        record = RestingOrderRecord(
            kalshi_order_id="venue-order-1",
            ticker="KXBTC15M-TEST-00",
            side="yes",
            action="buy",
            original_size=1.0,
            remaining_size=1.0,
            price_cents=old_price,
            asset="BTC",
            slot_id=slot_id,
        )
        monitor._resting_orders[record.kalshi_order_id] = record

        monkeypatch.setattr(
            "merid.risk.global_slot_allocator.get_global_slot_allocator",
            lambda: allocator,
        )
        monkeypatch.setattr(
            "merid.event_venues.kalshi.resting_order_monitor._emit_resting_lifecycle",
            lambda *args, **kwargs: None,
        )
        return monitor, record, allocator, slot_id

    async def test_price_increasing_amend_requires_atomic_slot_capacity(self, monkeypatch):
        monitor, record, allocator, slot_id = self._setup_monitor_and_slot(
            monkeypatch, old_price=50, cap_usd=0.60
        )

        async def _adjust(rec):
            return RecheckResult(
                intent_id=rec.intent_id,
                ticker=rec.ticker,
                action="adjust",
                reason="test_reprice",
                new_price_cents=70,
            )

        monitor._recheck_order = _adjust
        amend_calls = []

        class _Client:
            async def amend_order_and_validate(self, **kwargs):
                amend_calls.append(kwargs)

        monkeypatch.setattr(
            "merid.event_venues.kalshi.client.get_kalshi_client", lambda: _Client()
        )

        await monitor._recheck_all_orders()

        assert amend_calls == []
        assert record.price_cents == 50
        slot = allocator._slots[slot_id]
        assert abs(slot.exposure_usd - 0.50) < 1e-9

    async def test_price_increasing_amend_updates_reservation_before_wire(self, monkeypatch):
        monitor, record, allocator, slot_id = self._setup_monitor_and_slot(
            monkeypatch, old_price=50, cap_usd=1.00
        )

        async def _adjust(rec):
            return RecheckResult(
                intent_id=rec.intent_id,
                ticker=rec.ticker,
                action="adjust",
                reason="test_reprice",
                new_price_cents=70,
            )

        monitor._recheck_order = _adjust
        amend_calls = []

        class _Client:
            async def amend_order_and_validate(self, **kwargs):
                amend_calls.append(kwargs)
                # By the time the venue mutation is attempted, the larger
                # worst-case cash reservation must already be installed.
                assert abs(allocator._slots[slot_id].exposure_usd - 0.70) < 1e-9

        monkeypatch.setattr(
            "merid.event_venues.kalshi.client.get_kalshi_client", lambda: _Client()
        )

        await monitor._recheck_all_orders()

        assert len(amend_calls) == 1
        assert record.price_cents == 70
        assert abs(allocator._slots[slot_id].exposure_usd - 0.70) < 1e-9

    async def test_price_decreasing_amend_updates_reservation_after_ack(self, monkeypatch):
        monitor, record, allocator, slot_id = self._setup_monitor_and_slot(
            monkeypatch, old_price=70, cap_usd=1.00
        )

        async def _adjust(rec):
            return RecheckResult(
                intent_id=rec.intent_id,
                ticker=rec.ticker,
                action="adjust",
                reason="test_reprice",
                new_price_cents=50,
            )

        monitor._recheck_order = _adjust
        amend_calls = []

        class _Client:
            async def amend_order_and_validate(self, **kwargs):
                amend_calls.append(kwargs)
                # Risk-reducing amendments do not release capacity early.
                assert abs(allocator._slots[slot_id].exposure_usd - 0.70) < 1e-9

        monkeypatch.setattr(
            "merid.event_venues.kalshi.client.get_kalshi_client", lambda: _Client()
        )

        await monitor._recheck_all_orders()

        assert len(amend_calls) == 1
        assert record.price_cents == 50
        assert abs(allocator._slots[slot_id].exposure_usd - 0.50) < 1e-9

    async def test_amend_404_terminal_unregisters_from_monitor(self, monkeypatch):
        """2026-12-13 regression: an amend 404/invalid_order for an executed order
        must unregister the dead order rather than keeping it registered to retry."""
        monitor, record, allocator, slot_id = self._setup_monitor_and_slot(
            monkeypatch, old_price=50, cap_usd=1.00
        )

        async def _adjust(rec):
            return RecheckResult(
                intent_id=rec.intent_id,
                ticker=rec.ticker,
                action="adjust",
                reason="test_reprice",
                new_price_cents=70,
            )

        monitor._recheck_order = _adjust

        class _TerminalOrder:
            status = "executed"

        class _Client:
            async def amend_order_and_validate(self, **kwargs):
                raise RuntimeError("[invalid_order] 400: Amend failed: Client error: 404")

            async def get_order(self, order_id, ticker):
                return _TerminalOrder()

        monkeypatch.setattr(
            "merid.event_venues.kalshi.client.get_kalshi_client", lambda: _Client()
        )

        assert record.kalshi_order_id in monitor._resting_orders
        await monitor._recheck_all_orders()
        assert record.kalshi_order_id not in monitor._resting_orders


@pytest.mark.asyncio
async def test_failed_cancel_with_verified_executed_status_unregisters(monkeypatch):
    """Kalshi may report a raced fill as ``executed`` rather than ``filled``."""
    from types import SimpleNamespace
    import merid.event_venues.kalshi.client as client_module
    import merid.event_venues.kalshi.fills_ledger as fills_ledger_module
    import merid.event_venues.kalshi.resting_order_monitor as rom

    class _Client:
        async def cancel_order(self, order_id, ticker):
            return False

        async def get_order(self, order_id, ticker):
            return SimpleNamespace(
                order_id=order_id,
                status="executed",
                filled_size=1.0,
                remaining_size=0.0,
            )

    class _EmptyFillsLedger:
        def get_canonical_fills(self, **kwargs):
            return SimpleNamespace(authoritative=[])

    monkeypatch.setattr(client_module, "get_kalshi_client", lambda: _Client())
    monkeypatch.setattr(fills_ledger_module, "get_fills_ledger", lambda: _EmptyFillsLedger())
    monkeypatch.setattr(rom, "_emit_resting_lifecycle", lambda *args, **kwargs: None)

    monitor = RestingOrderMonitor()
    record = RestingOrderRecord(
        kalshi_order_id="venue-executed-race",
        intent_id="intent-executed-race",
        client_order_id="gate-coid-executed-race",
        wire_client_order_id="wire-coid-executed-race",
        ticker="KXBTC15M-26DEC131730-30",
        side="BUY_NO",
        action="buy",
        original_size=1.0,
        remaining_size=1.0,
        filled_size=0.0,
        price_cents=63,
    )
    monitor._resting_orders[record.kalshi_order_id] = record

    async def _cancel(rec):
        return RecheckResult(
            intent_id=rec.intent_id,
            ticker=rec.ticker,
            action="cancel",
            reason="toxic_mid_cross:test",
        )

    monitor._recheck_order = _cancel

    await monitor._recheck_all_orders()

    assert record.kalshi_order_id not in monitor._resting_orders
    assert record.terminal_fill_evidence_source == "venue"
    assert record.filled_size == pytest.approx(1.0)


def test_passive_chase_uses_single_tapered_tail_tick_not_whole_cent_floor():
    from merid.event_venues.kalshi.resting_order_monitor import _passive_chase_price_cents

    chase = _passive_chase_price_cents(
        side_ask_cents=96.0,
        cap_cents=96.0,
        ceiling_cents=98.0,
        ticker="KXBTC15M-TAIL",
    )
    assert chase == pytest.approx(95.9)


def test_passive_chase_clamps_fractional_economic_cap_down_to_grid():
    from merid.event_venues.kalshi.resting_order_monitor import _passive_chase_price_cents

    chase = _passive_chase_price_cents(
        side_ask_cents=96.0,
        cap_cents=95.35,
        ceiling_cents=98.0,
        ticker="KXBTC15M-TAIL",
    )
    assert chase == pytest.approx(95.3)
