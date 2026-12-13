"""Regression tests for the in-flight entry race guard added to ``PreTradeGate``.

Observed bug (2026-08-30): two approved ENTRY intents on the same contract+side
submitted ~5s apart (e.g. NO@43 then NO@41).  ``position_cache`` only reflects
fills and ``resting_order_monitor`` only tracks GTC orders, so an aggressive IOC
entry is invisible to both during its in-flight window and the trailing intent
passed every gate.  The guard added in ``PreTradeGate.check`` / ``async_check``
blocks a second entry on the same contract+side while a prior entry is still
unresolved (PENDING/SUBMITTED/LIVE/PARTIAL).  FILLED is terminal, so once the
first entry fills, re-entry is governed by the normal position/scaling gates.
"""

from __future__ import annotations

import pytest

from merid.event_venues.kalshi.order_gate import (
    IdempotentOrderStore,
    OrderRecord,
    OrderStatus,
    PreTradeGate,
)


def _entry_record(coid: str, contract: str, side: str, status: OrderStatus, price_cents: int) -> OrderRecord:
    return OrderRecord(
        client_order_id=coid,
        agent_id="agent",
        strategy_group="grp",
        contract_id=contract,
        side=side,
        action="buy",
        target_count=1,
        price_cents=price_cents,
        status=status,
    )


class TestHasInFlightOrderForSide:
    def test_pending_matches(self):
        store = IdempotentOrderStore()
        store._orders["c1"] = _entry_record("c1", "C", "no", OrderStatus.PENDING, 43)
        assert store.has_in_flight_order_for_side("C", "no") is True

    def test_filled_does_not_match(self):
        store = IdempotentOrderStore()
        store._orders["c1"] = _entry_record("c1", "C", "no", OrderStatus.FILLED, 43)
        assert store.has_in_flight_order_for_side("C", "no") is False

    def test_other_side_does_not_match(self):
        store = IdempotentOrderStore()
        store._orders["c1"] = _entry_record("c1", "C", "yes", OrderStatus.PENDING, 43)
        assert store.has_in_flight_order_for_side("C", "no") is False

    def test_other_contract_does_not_match(self):
        store = IdempotentOrderStore()
        store._orders["c1"] = _entry_record("c1", "OTHER", "no", OrderStatus.PENDING, 43)
        assert store.has_in_flight_order_for_side("C", "no") is False


class TestInFlightEntryGate:
    def _gate(self) -> PreTradeGate:
        return PreTradeGate(IdempotentOrderStore())

    def test_second_entry_blocked_while_first_in_flight(self):
        gate = self._gate()
        gate._store._orders["c1"] = _entry_record("c1", "KXBTC15M-X", "no", OrderStatus.PENDING, 43)

        verdict = gate.check(
            agent_id="agent",
            strategy_group="grp",
            contract_id="KXBTC15M-X",
            side="no",
            action="buy",
            target_count=1,
            price_cents=41,  # different (cheaper) price - the race that slipped through
            decision_ts=1000.0,
            intent_id="intent-2",
            entry_or_exit="entry",
        )

        assert verdict.allowed is False
        assert verdict.reason == "in_flight_entry_exists"
        assert verdict.is_duplicate is True

    def test_exit_not_blocked_by_in_flight_gate(self):
        gate = self._gate()
        # An in-flight entry on the same contract+side must not block an EXIT.
        gate._store._orders["c1"] = _entry_record("c1", "KXBTC15M-X", "no", OrderStatus.LIVE, 43)

        verdict = gate.check(
            agent_id="agent",
            strategy_group="grp",
            contract_id="KXBTC15M-X",
            side="no",
            action="sell",
            target_count=1,
            price_cents=50,
            decision_ts=1000.0,
            intent_id="exit-1",
            entry_or_exit="exit",
            reduce_only=True,
        )

        assert verdict.reason != "in_flight_entry_exists"

    def test_entry_allowed_after_first_filled(self):
        gate = self._gate()
        gate._store._orders["c1"] = _entry_record("c1", "KXBTC15M-X", "no", OrderStatus.FILLED, 43)

        verdict = gate.check(
            agent_id="agent",
            strategy_group="grp",
            contract_id="KXBTC15M-X",
            side="no",
            action="buy",
            target_count=1,
            price_cents=30,  # strictly cheaper so price_repeat allows scaling in
            decision_ts=1000.0,
            intent_id="intent-3",
            entry_or_exit="entry",
        )

        # The in-flight guard must not fire once the prior entry is terminal.
        assert verdict.reason != "in_flight_entry_exists"

class TestRouterDistinctDuplicateSuppression:
    def test_in_flight_entry_is_not_submitted_or_synthetic_success(self, monkeypatch):
        import time
        from merid.event_venues.kalshi import contract_lease, order_gate
        from merid.event_venues.kalshi.order_gate import GateVerdict
        from merid.event_venues.kalshi.order_router import OrderIntent, _run_pre_trade_gate
        from merid.prediction.trading_mode import TradingMode

        class _FakeLease:
            pass

        class _FakeLeaseRegistry:
            def acquire(self, lease_key, owner_agent_id):
                return _FakeLease()

        class _FakeGate:
            def __init__(self):
                self.store = type("_Store", (), {"lookup": lambda self, coid: None})()

            def check(self, **kwargs):
                return GateVerdict(
                    allowed=False,
                    client_order_id="new-coid",
                    reason="in_flight_entry_exists",
                    is_duplicate=True,
                )

        monkeypatch.setattr(contract_lease, "get_contract_lease_registry", lambda: _FakeLeaseRegistry())
        monkeypatch.setattr(order_gate, "get_pre_trade_gate", lambda: _FakeGate())

        intent = OrderIntent(
            ticker="KXBTC15M-X",
            side="no",
            action="buy",
            price_cents=41,
            count=1,
            agent_id="agent",
            group_id="grp",
            snapshot_ts=time.time(),
            entry_or_exit="entry",
        )
        result = _run_pre_trade_gate(intent, TradingMode.PAPER, time.monotonic())

        assert result is not None
        assert result.status == "not_submitted"
        assert result.submission_certainty == "not_submitted"
        assert result.exchange_request_sent is False
        assert result.exchange_ack_received is False
        assert not result.success


class TestTerminalGateCoidReplacement:
    def test_canceled_zero_fill_record_does_not_block_exact_retry(self):
        store = IdempotentOrderStore()
        old = _entry_record("coid-terminal", "KXBTC15M-X", "no", OrderStatus.CANCELED, 43)
        new = _entry_record("coid-terminal", "KXBTC15M-X", "no", OrderStatus.PENDING, 43)

        inserted, conflict = store.insert_if_absent(old)
        assert inserted and conflict is None
        store.mark_canceled("coid-terminal")

        inserted, conflict = store.insert_if_absent(new)
        assert inserted is True
        assert conflict is None
        assert store.lookup("coid-terminal").status == OrderStatus.PENDING

    def test_filled_record_still_suppresses_exact_replay(self):
        store = IdempotentOrderStore()
        old = _entry_record("coid-filled", "KXBTC15M-X", "no", OrderStatus.FILLED, 43)
        new = _entry_record("coid-filled", "KXBTC15M-X", "no", OrderStatus.PENDING, 43)

        inserted, conflict = store.insert_if_absent(old)
        assert inserted and conflict is None

        inserted, conflict = store.insert_if_absent(new)
        assert inserted is False
        assert conflict is not None
        assert conflict.status == OrderStatus.FILLED


class TestRouterExactDuplicateSuppression:
    def test_exact_duplicate_is_not_fabricated_as_fill_or_acceptance(self, monkeypatch):
        import time
        from merid.event_venues.kalshi import contract_lease, order_gate
        from merid.event_venues.kalshi.order_gate import GateVerdict
        from merid.event_venues.kalshi.order_router import OrderIntent, _run_pre_trade_gate
        from merid.prediction.trading_mode import TradingMode

        class _FakeLease:
            pass

        class _FakeLeaseRegistry:
            def acquire(self, lease_key, owner_agent_id):
                return _FakeLease()

        class _FakeGate:
            def __init__(self):
                self.store = type("_Store", (), {"lookup": lambda self, coid: None})()

            def check(self, **kwargs):
                return GateVerdict(
                    allowed=False,
                    client_order_id="same-coid",
                    reason="idempotent_duplicate:filled",
                    is_duplicate=True,
                    existing_status="filled",
                )

        monkeypatch.setattr(contract_lease, "get_contract_lease_registry", lambda: _FakeLeaseRegistry())
        monkeypatch.setattr(order_gate, "get_pre_trade_gate", lambda: _FakeGate())

        intent = OrderIntent(
            ticker="KXBTC15M-X",
            side="no",
            action="buy",
            price_cents=41,
            count=1,
            agent_id="agent",
            group_id="grp",
            snapshot_ts=time.time(),
            entry_or_exit="entry",
        )
        result = _run_pre_trade_gate(intent, TradingMode.PAPER, time.monotonic())

        assert result is not None
        assert result.status == "not_submitted"
        assert result.submission_certainty == "not_submitted"
        assert result.exchange_request_sent is False
        assert result.exchange_ack_received is False
        assert not result.success
        assert not result.has_execution
        assert result.fill is None


def test_partially_filled_terminal_record_is_not_replaced():
    store = IdempotentOrderStore()
    old = _entry_record("coid-partial-terminal", "KXBTC15M-X", "no", OrderStatus.CANCELED, 43)
    old.filled_qty_cc = 25
    new = _entry_record("coid-partial-terminal", "KXBTC15M-X", "no", OrderStatus.PENDING, 43)

    inserted, conflict = store.insert_if_absent(old)
    assert inserted and conflict is None

    inserted, conflict = store.insert_if_absent(new)
    assert inserted is False
    assert conflict is not None
    assert conflict.filled_qty_cc == 25


def test_terminal_canceled_partial_fill_still_counts_toward_fill_awareness():
    store = IdempotentOrderStore()
    rec = _entry_record("coid-terminal-partial", "KXBTC15M-X", "no", OrderStatus.CANCELED, 43)
    rec.filled_qty_cc = 40
    store.insert_if_absent(rec)

    assert store.filled_count_for_contract("KXBTC15M-X", "no", "grp") == 40


def test_price_repeat_entry_scaling_rule_does_not_block_exit_closeout():
    """The price-repeat/scale-in guard is an entry pyramiding rule.

    A profitable NO exit often sells at a HIGHER price than the entry.  Applying
    the buy-side 'must be lower than last execution' rule to that closeout
    traps the position, violating the router's exit-must-not-be-trapped
    contract.
    """
    import time
    from merid.event_venues.kalshi.order_gate import PreTradeGate

    gate = PreTradeGate()
    gate.store.record_price_execution("KXBTC15M-TEST", "no", 95)

    exit_verdict = gate.check(
        agent_id="BTC_15M",
        strategy_group=" BTC_15M".strip(),
        contract_id="KXBTC15M-TEST",
        side="no",
        action="sell",
        target_count=1,
        price_cents=99,
        decision_ts=time.time(),
        entry_or_exit="exit",
        reduce_only=True,
        target_qty_cc=100,
        exit_policy_id="exit-test",
        window_resolution_id="window-test",
        risk_tier="A",
        max_hold_seconds=600,
    )
    assert exit_verdict.allowed, exit_verdict.reason

    gate2 = PreTradeGate()
    gate2.store.record_price_execution("KXBTC15M-TEST", "no", 95)
    entry_verdict = gate2.check(
        agent_id="BTC_15M",
        strategy_group="BTC_15M",
        contract_id="KXBTC15M-TEST",
        side="no",
        action="buy",
        target_count=1,
        price_cents=99,
        decision_ts=time.time(),
        entry_or_exit="entry",
        target_qty_cc=100,
        exit_policy_id="exit-test",
        window_resolution_id="window-test",
        risk_tier="A",
        max_hold_seconds=600,
    )
    assert not entry_verdict.allowed
    assert entry_verdict.reason.startswith("price_repeat:")


def test_exit_fill_price_is_not_recorded_as_entry_scaling_history(monkeypatch):
    """Exit executions must not seed the entry pyramiding/price-repeat ladder."""
    import time
    import merid.event_venues.kalshi.order_gate as order_gate_module
    from merid.event_venues.kalshi.order_router import OrderIntent, _record_price_execution

    calls = []

    class _Store:
        def record_price_execution(self, contract_id, side, price_cents):
            calls.append((contract_id, side, price_cents))

    class _Gate:
        store = _Store()

    monkeypatch.setattr(order_gate_module, "get_pre_trade_gate", lambda: _Gate())

    exit_intent = OrderIntent(
        ticker="KXBTC15M-TEST",
        side="no",
        action="sell",
        price_cents=99,
        count=1,
        snapshot_ts=time.time(),
        entry_or_exit="exit",
        reduce_only=True,
    )
    _record_price_execution(exit_intent)
    assert calls == []

    entry_intent = OrderIntent(
        ticker="KXBTC15M-TEST",
        side="no",
        action="buy",
        price_cents=95,
        count=1,
        snapshot_ts=time.time(),
        entry_or_exit="entry",
    )
    _record_price_execution(entry_intent)
    assert calls == [("KXBTC15M-TEST", "no", 95)]
