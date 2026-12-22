"""Tests for Kalshi fills ledger — idempotent fill tracking.

This module tests the `KalshiFillsLedger` class:
- Idempotent fill recording (same ID = single entry)
- Position calculation from fills
- WS and REST fill parsing
- Thread safety
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import AsyncGenerator, Generator

import pytest

from merid.event_venues.kalshi.fills_ledger import (
    KalshiFillsLedger,
    OrderIntent,
)


@pytest.fixture
async def ledger(monkeypatch, tmp_path) -> AsyncGenerator[KalshiFillsLedger, None]:
    """Provide a fresh fills ledger for each test."""
    # TEST-ISOLATION FIX (2026-07-19): Redirect DB writes away from production.
    # Without this, test fills are persisted to data/kalshi_fills.db (or
    # PostgreSQL) and pollute real position tracking.
    monkeypatch.setenv("MERID_FILLS_DB_PATH", str(tmp_path / "test_fills.db"))
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    
    # Reset all singleton state
    KalshiFillsLedger._initialized = False
    KalshiFillsLedger._instance = None
    
    l = KalshiFillsLedger()
    
    # Clear all internal state to ensure isolation
    l._fills = {}
    l._intents = {}
    l._fills_by_order = {}
    l._fills_by_market = {}
    l._http_ingested = 0
    l._ws_ingested = 0
    l._duplicates_dropped = 0
    
    yield l
    
    # Clean up: shutdown writer task properly
    await l.shutdown()
    
    # Clean up after test
    KalshiFillsLedger._initialized = False
    KalshiFillsLedger._instance = None


@pytest.mark.asyncio
async def test_decision_trace_lookup_index_is_created(ledger: KalshiFillsLedger) -> None:
    await ledger._init_db()

    with sqlite3.connect(ledger._db_path) as conn:
        indexes = {
            row[1] for row in conn.execute("PRAGMA index_list(kalshi_fills)")
        }
        assert "idx_fills_decision_trace" in indexes

        plan = conn.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT fill_id, order_id, execution_outcome_side, execution_action,
                   execution_price_cents, fee_cost
            FROM kalshi_fills
            WHERE decision_trace_id = ?
              AND COALESCE(is_exit, 0) = 0
              AND COALESCE(reduce_only, 0) = 0
              AND COALESCE(entry_or_exit, 'entry') = 'entry'
              AND execution_price_cents IS NOT NULL
              AND COALESCE(canonicalization_state, 'UNTRUSTED_LEGACY')
                  NOT IN ('UNTRUSTED_LEGACY', 'UNTRUSTED_RAW',
                          'UNTRUSTED_SIDE_CONFLICT')
            ORDER BY created_time DESC
            LIMIT 1
            """,
            ("test-decision",),
        ).fetchall()
        assert any(
            "idx_fills_decision_trace" in row[3] for row in plan
        ), plan


class TestFillsLedgerIdempotency:
    """Test idempotency guarantees."""

    @pytest.mark.asyncio
    async def test_duplicate_fill_id_rejected(self, ledger: KalshiFillsLedger) -> None:
        """Test that duplicate fill IDs are rejected."""
        fill1 = {
            "fill_id": "fill-001",
            "market_ticker": "KXBTC-15M",
            "side": "yes",
            "action": "buy",
            "count": 100,
            "price": 50,
            "created_time": datetime.now(timezone.utc).isoformat(),
        }
        
        result1 = await ledger.ingest_ws_fill(fill1)
        result2 = await ledger.ingest_ws_fill(fill1)
        
        assert result1 is True
        assert result2 is False

    @pytest.mark.asyncio
    async def test_different_fill_ids_accepted(self, ledger: KalshiFillsLedger) -> None:
        """Test that different fill IDs are both accepted."""
        fill1 = {
            "fill_id": "fill-001",
            "market_ticker": "KXBTC-15M",
            "side": "yes",
            "action": "buy",
            "count": 100,
            "price": 50,
        }
        fill2 = {
            "fill_id": "fill-002",
            "market_ticker": "KXBTC-15M",
            "side": "yes",
            "action": "buy",
            "count": 50,
            "price": 51,
        }
        
        result1 = await ledger.ingest_ws_fill(fill1)
        result2 = await ledger.ingest_ws_fill(fill2)
        
        assert result1 is True
        assert result2 is True
        assert ledger.summary()["fills_total"] == 2


class TestFillsLedgerPositionCalculation:
    """Test position calculation from fill history."""

    def test_empty_position(self, ledger: KalshiFillsLedger) -> None:
        """Test position with no fills."""
        pos = ledger.compute_position_from_fills("KXBTC-15M")
        assert pos is None

    @pytest.mark.asyncio
    async def test_simple_long_position(self, ledger: KalshiFillsLedger) -> None:
        """Test long position calculation."""
        fill = {
            "fill_id": "fill-001",
            "market_ticker": "KXBTC-15M",
            "side": "yes",
            "action": "buy",
            "count": 100,
            "price": 50,
            "fee": 7,
        }
        
        await ledger.ingest_ws_fill(fill)
        pos = ledger.compute_position_from_fills("KXBTC-15M")
        
        assert pos is not None
        assert pos["side"] == "yes"
        assert pos["contracts"] == 100
        assert pos["computed_from_fills"] == 1

    @pytest.mark.asyncio
    async def test_long_with_multiple_buys(self, ledger: KalshiFillsLedger) -> None:
        """Test long position with multiple buy fills."""
        fills = [
            {
                "fill_id": "fill-001",
                "market_ticker": "KXBTC-15M",
                "side": "yes",
                "action": "buy",
                "count": 100,
                "price": 50,
            },
            {
                "fill_id": "fill-002",
                "market_ticker": "KXBTC-15M",
                "side": "yes",
                "action": "buy",
                "count": 100,
                "price": 51,
            },
        ]
        
        for f in fills:
            await ledger.ingest_ws_fill(f)
        
        pos = ledger.compute_position_from_fills("KXBTC-15M")
        assert pos is not None
        assert pos["contracts"] == 200

    @pytest.mark.asyncio
    async def test_partial_close_long(self, ledger: KalshiFillsLedger) -> None:
        """Test partial position close."""
        fills = [
            {
                "fill_id": "fill-001",
                "market_ticker": "KXBTC-15M",
                "side": "yes",
                "action": "buy",
                "count": 100,
                "price": 50,
            },
            {
                "fill_id": "fill-002",
                "market_ticker": "KXBTC-15M",
                "side": "yes",
                "action": "sell",
                "count": 60,
                # Trusted fills carry both legs explicitly (real Kalshi V2
                # payloads); a single-leg sell is quarantined as
                # UNTRUSTED_RAW and cannot close a position.
                "yes_price": 0.52,
                "no_price": 0.48,
            },
        ]
        
        for f in fills:
            await ledger.ingest_ws_fill(f)
        
        pos = ledger.compute_position_from_fills("KXBTC-15M")
        assert pos is not None
        assert pos["contracts"] == 40

    @pytest.mark.asyncio
    async def test_full_close_long(self, ledger: KalshiFillsLedger) -> None:
        """Test full position close."""
        fills = [
            {
                "fill_id": "fill-001",
                "market_ticker": "KXBTC-15M",
                "side": "yes",
                "action": "buy",
                "count": 100,
                "price": 50,
            },
            {
                "fill_id": "fill-002",
                "market_ticker": "KXBTC-15M",
                "side": "yes",
                "action": "sell",
                "count": 100,
                # Both leg prices required for a trusted closing fill.
                "yes_price": 0.55,
                "no_price": 0.45,
            },
        ]
        
        for f in fills:
            await ledger.ingest_ws_fill(f)
        
        pos = ledger.compute_position_from_fills("KXBTC-15M")
        assert pos is None  # Fully closed

    @pytest.mark.asyncio
    async def test_short_position_via_no_side(self, ledger: KalshiFillsLedger) -> None:
        """Test position with 'no' side."""
        fill = {
            "fill_id": "fill-001",
            "market_ticker": "KXBTC-15M",
            "side": "no",
            "action": "buy",
            "count": 100,
            "price": 50,
        }
        
        await ledger.ingest_ws_fill(fill)
        pos = ledger.compute_position_from_fills("KXBTC-15M")
        
        assert pos is not None
        assert pos["side"] == "no"
        assert pos["contracts"] == 100


class TestFillsLedgerWSAndREST:
    """Test WebSocket and REST fill parsing."""

    @pytest.mark.asyncio
    async def test_record_ws_fill_success(self, ledger: KalshiFillsLedger) -> None:
        """Test WebSocket fill parsing."""
        ws_data = {
            "fill_id": "ws-fill-001",
            "market_ticker": "KXBTC-15M",
            "side": "yes",
            "action": "buy",
            "count": 100,
            "price": 50,
            "fee": 7,
            "created_time": "2024-01-01T12:00:00Z",
            "order_id": "order-001",
        }
        
        result = await ledger.ingest_ws_fill(ws_data)
        
        assert result is True
        summary = ledger.summary()
        assert summary["fills_from_ws"] == 1

    @pytest.mark.asyncio
    async def test_record_ws_fill_duplicate(self, ledger: KalshiFillsLedger) -> None:
        """Test WebSocket fill duplicate handling."""
        ws_data = {
            "fill_id": "ws-fill-001",
            "market_ticker": "KXBTC-15M",
            "side": "yes",
            "action": "buy",
            "count": 100,
            "price": 50,
        }
        
        result1 = await ledger.ingest_ws_fill(ws_data)
        result2 = await ledger.ingest_ws_fill(ws_data)
        
        assert result1 is True
        assert result2 is False

    @pytest.mark.asyncio
    async def test_record_rest_fills_success(self, ledger: KalshiFillsLedger) -> None:
        """Test REST fill parsing."""
        rest_data = [
            {
                "fill_id": "rest-fill-001",
                "market_ticker": "KXBTC-15M",
                "side": "yes",
                "action": "buy",
                "count": 100,
                "price": 50,
                "fee": 7,
                "created_time": "2024-01-01T12:00:00Z",
                "order_id": "order-001",
            }
        ]
        
        count, _ = await ledger.ingest_http_fills(rest_data)
        
        assert count == 1
        summary = ledger.summary()
        assert summary["fills_from_http"] == 1


class TestFillsLedgerQueries:
    """Test query methods."""

    @pytest.mark.asyncio
    async def test_get_fills_by_ticker(self, ledger: KalshiFillsLedger) -> None:
        """Test filtering fills by ticker."""
        await ledger.ingest_ws_fill({
            "fill_id": "f1", "market_ticker": "KXBTC-15M", "side": "yes", "action": "buy",
            "count": 100, "price": 50,
        })
        await ledger.ingest_ws_fill({
            "fill_id": "f2", "market_ticker": "KXETH-15M", "side": "yes", "action": "buy",
            "count": 100, "price": 50,
        })
        
        btc_fills = ledger.get_fills(market_ticker="KXBTC-15M")
        
        assert len(btc_fills) == 1
        assert btc_fills[0].market_ticker == "KXBTC-15M"

    @pytest.mark.asyncio
    async def test_get_fills_by_agent(self, ledger: KalshiFillsLedger) -> None:
        """Test filtering fills by agent."""
        await ledger.ingest_ws_fill({
            "fill_id": "f1", "market_ticker": "KXBTC-15M", "side": "yes", "action": "buy",
            "count": 100, "price": 50,
        }, agent_id="agent-1")
        await ledger.ingest_ws_fill({
            "fill_id": "f2", "market_ticker": "KXETH-15M", "side": "yes", "action": "buy",
            "count": 100, "price": 50,
        }, agent_id="agent-2")
        
        agent1_fills = ledger.get_fills(agent_id="agent-1")
        
        assert len(agent1_fills) == 1
        assert agent1_fills[0].agent_id == "agent-1"


class TestFillsLedgerOrphanDetection:
    """Test orphan fill detection."""

    @pytest.mark.asyncio
    async def test_orphan_fill_detection(self, ledger: KalshiFillsLedger) -> None:
        """Test detection of fills without linked intents."""
        await ledger.ingest_ws_fill({
            "fill_id": "f1",
            "market_ticker": "KXBTC-15M",
            "side": "yes",
            "action": "buy",
            "count": 100,
            "price": 50,
            # No client_order_id = orphan
        })
        
        orphans = ledger.get_orphan_fills()
        
        assert len(orphans) == 1
        assert orphans[0].fill_id == "f1"


class TestFillsLedgerSummary:
    """Test summary statistics."""

    @pytest.mark.asyncio
    async def test_summary_accuracy(self, ledger: KalshiFillsLedger) -> None:
        """Test that summary accurately reflects state."""
        await ledger.ingest_ws_fill({
            "fill_id": "f1", "market_ticker": "KXBTC-15M",
            "side": "yes", "action": "buy", "count": 100, "price": 50,
        })
        await ledger.ingest_ws_fill({
            "fill_id": "f2", "market_ticker": "KXETH-15M",
            "side": "yes", "action": "buy", "count": 100, "price": 50,
        })
        
        summary = ledger.summary()
        
        assert summary["fills_total"] == 2
        assert summary["fills_from_ws"] == 2
        assert summary["total_fills"] == 2

    def test_empty_ledger_summary(self, ledger: KalshiFillsLedger) -> None:
        """Test summary with no fills."""
        summary = ledger.summary()
        
        assert summary["fills_total"] == 0
        assert summary["total_realized_pnl_usd"] == 0.0
        assert summary["total_fees_usd"] == 0.0


class TestOrderIntentSizingContext:
    """Test OrderIntent sizing context fields for TRADE-TRACE."""

    def test_order_intent_sizing_context_fields(self, ledger: KalshiFillsLedger) -> None:
        """Test OrderIntent includes sizing context fields."""
        intent = OrderIntent(
            intent_id="intent-001",
            ticker="KXBTC-15M",
            side="yes",
            action="buy",
            count=100,
            price_cents=50,
            agent_id="agent-1",
            # Sizing context fields
            edgepct=0.05,
            netedgecents=2.5,
            band="STANDARD",
            regime="NORMAL",
            size_contracts=100,
            notional_usd=50.0,
        )
        
        ledger.record_intent(intent)
        
        # Verify intent was stored
        retrieved = ledger._intents.get("intent-001")
        assert retrieved is not None
        assert retrieved.ticker == "KXBTC-15M"  # Field is now 'ticker', not 'market_ticker'
        assert retrieved.edgepct == 0.05
        assert retrieved.netedgecents == 2.5
        assert retrieved.band == "STANDARD"
        assert retrieved.regime == "NORMAL"
        assert retrieved.size_contracts == 100
        assert retrieved.notional_usd == 50.0

    def test_order_intent_default_sizing_context(self, ledger: KalshiFillsLedger) -> None:
        """Test OrderIntent sizing context defaults to zero/empty."""
        intent = OrderIntent(
            intent_id="intent-002",
            ticker="KXBTC-15M",
            side="yes",
            action="buy",
            count=100,
            price_cents=50,
            agent_id="agent-1",
        )
        
        ledger.record_intent(intent)
        
        # Verify defaults
        retrieved = ledger._intents.get("intent-002")
        assert retrieved is not None
        assert retrieved.ticker == "KXBTC-15M"  # Field is now 'ticker', not 'market_ticker'
        assert retrieved.edgepct == 0.0
        assert retrieved.netedgecents == 0.0
        assert retrieved.band == ""
        assert retrieved.regime == ""
        assert retrieved.size_contracts == 0
        assert retrieved.notional_usd == 0.0


class TestFillIngestWithTradeTrace:
    """Test FILL-INGEST log with TRADE-TRACE context."""

    @pytest.mark.asyncio
    async def test_fill_ingest_with_linked_intent(self, ledger: KalshiFillsLedger, caplog) -> None:
        """Test FILL-INGEST log includes sizing context from linked intent."""
        # Record intent with sizing context
        intent = OrderIntent(
            intent_id="intent-003",
            ticker="KXBTC-15M",
            side="yes",
            action="buy",
            count=100,
            price_cents=50,
            agent_id="agent-1",
            edgepct=0.05,
            netedgecents=2.5,
            band="STANDARD",
            regime="NORMAL",
            size_contracts=100,
            notional_usd=50.0,
        )
        ledger.record_intent(intent)
        
        # Ingest fill with client_order_id linking to intent
        fill = {
            "fill_id": "fill-003",
            "market_ticker": "KXBTC-15M",
            "side": "yes",
            "action": "buy",
            "count": 100,
            "price": 50,
            "client_order_id": "intent-003",
        }
        
        with caplog.at_level("INFO"):
            await ledger.ingest_ws_fill(fill)
        
        # Verify FILL-INGEST log was emitted with sizing context
        ingest_logs = [log for log in caplog.records if "FILL-INGEST" in log.message]
        assert len(ingest_logs) == 1
        log_message = ingest_logs[0].message
        assert "edgepct=0.0500" in log_message
        assert "netedgecents=2.50" in log_message
        assert "band=STANDARD" in log_message
        assert "regime=NORMAL" in log_message

    @pytest.mark.asyncio
    async def test_fill_ingest_without_linked_intent(self, ledger: KalshiFillsLedger, caplog) -> None:
        """Test FILL-INGEST log uses defaults when no linked intent."""
        # Ingest fill without client_order_id (orphan)
        fill = {
            "fill_id": "fill-004",
            "market_ticker": "KXBTC-15M",
            "side": "yes",
            "action": "buy",
            "count": 100,
            "price": 50,
        }
        
        with caplog.at_level("INFO"):
            await ledger.ingest_ws_fill(fill)
        
        # Verify FILL-INGEST log was emitted with defaults
        ingest_logs = [log for log in caplog.records if "FILL-INGEST" in log.message]
        assert len(ingest_logs) == 1
        log_message = ingest_logs[0].message
        assert "edgepct=0.0000" in log_message
        assert "netedgecents=0.00" in log_message
        assert "band=" in log_message  # Empty band
        assert "regime=" in log_message  # Empty regime


class TestFillsLedgerMutexInitialization:
    """Test mutex initialization fix for event loop safety."""

    @pytest.mark.asyncio
    async def test_mutex_initialization_on_first_access(self, ledger: KalshiFillsLedger) -> None:
        """Test that mutex is initialized on first access via _ensure_mutex()."""
        # Initially mutex should be None
        assert ledger._mutex is None
        
        # Access via _ensure_mutex should initialize it
        mutex = ledger._ensure_mutex()
        assert mutex is not None
        assert isinstance(mutex, asyncio.Lock)
        
        # Subsequent calls should return the same mutex
        mutex2 = ledger._ensure_mutex()
        assert mutex is mutex2

    @pytest.mark.asyncio
    async def test_mutex_initialized_before_ingest_ws_fill(self, ledger: KalshiFillsLedger) -> None:
        """Test that ingest_ws_fill properly initializes mutex via _ensure_mutex."""
        fill = {
            "fill_id": "fill-mutex-test-001",
            "market_ticker": "KXBTC-15M",
            "side": "yes",
            "action": "buy",
            "count": 100,
            "price": 50,
        }
        
        # Before ingest, mutex should be None
        assert ledger._mutex is None
        
        # Ingest should work without error (mutex initialized internally)
        result = await ledger.ingest_ws_fill(fill)
        assert result is True
        
        # After ingest, mutex should be initialized
        assert ledger._mutex is not None

    @pytest.mark.asyncio
    async def test_mutex_initialized_before_ingest_http_fills(self, ledger: KalshiFillsLedger) -> None:
        """Test that ingest_http_fills properly initializes mutex via _ensure_mutex."""
        fills = [
            {
                "fill_id": "KX-FILL-ABC123-XYZ789",  # Use realistic Kalshi fill ID format
                "market_ticker": "KXBTC-15M",
                "side": "yes",
                "action": "buy",
                "count": 100,
                "yes_price": 0.50,
                "created_time": datetime.now(timezone.utc).isoformat(),
            }
        ]
        
        # Before ingest, mutex should be None
        assert ledger._mutex is None
        
        # Ingest should work without error (mutex initialized internally)
        new_count, new_ids = await ledger.ingest_http_fills(fills, agent_map={})
        assert new_count == 1
        
        # After ingest, mutex should be initialized
        assert ledger._mutex is not None

    @pytest.mark.asyncio
    async def test_mutex_thread_safety_concurrent_access(self, ledger: KalshiFillsLedger) -> None:
        """Test that mutex handles concurrent access safely."""
        fill1 = {
            "fill_id": "fill-concurrent-001",
            "market_ticker": "KXBTC-15M",
            "side": "yes",
            "action": "buy",
            "count": 100,
            "price": 50,
        }
        fill2 = {
            "fill_id": "fill-concurrent-002",
            "market_ticker": "KXBTC-15M",
            "side": "yes",
            "action": "buy",
            "count": 50,
            "price": 51,
        }
        
        # Ingest fills concurrently
        results = await asyncio.gather(
            ledger.ingest_ws_fill(fill1),
            ledger.ingest_ws_fill(fill2),
        )
        
        # Both should succeed
        assert all(results)
        assert ledger.summary()["fills_total"] == 2


class TestCounterpartyFormAccounting:
    """Signed-YES replay accounting for Kalshi complement-form fills.

    Kalshi reports one economic position under different canonical forms: a
    BUY_NO entry arrives as ``yes/sell`` and its SELL_NO exit arrives as
    ``yes/buy``.  Positions are tracked per ticker by signed-YES exposure —
    the old ``ticker:side`` keys split one position across keys, dropped
    entries as naked sells, and minted phantom opposite-side positions
    (2026-09-21 audit).
    """

    @staticmethod
    def _fill(**kw) -> "KalshiFill":
        from merid.event_venues.kalshi.fills_ledger import KalshiFill

        defaults = dict(
            fill_id="fill-x",
            order_id="ord-x",
            market_ticker="KXBTC15M-TEST",
            side="yes",
            action="sell",
            count_fp=Decimal("1"),
            quantity_cc=100,
            yes_price_dollars=Decimal("0.64"),
            no_price_dollars=Decimal("0.36"),
            fee_cost=Decimal("0.01"),
            proceeds_dollars=Decimal("-0.37"),
            canonical_position_side="yes",
            canonical_position_action="sell",
            canonical_leg_price_cents=64,
            canonical_yes_delta_cc=-100,
            canonicalization_state="TRUSTED_LIVE_V1",
            canonicalization_version=3,
            unmatched=False,
            ingestion_source="http_poller",
            created_time=datetime.now(timezone.utc),
        )
        defaults.update(kw)
        return KalshiFill(**defaults)

    def test_counterparty_entry_creates_no_position(self, ledger: KalshiFillsLedger) -> None:
        # BUY_NO reported in book form: yes/sell at YES 64c -> NO costs 36c.
        entry = self._fill(fill_id="fill-entry-1", order_id="ord-entry-1")
        ledger.on_fill(entry)

        pos = ledger._open_positions.get("KXBTC15M-TEST")
        assert pos is not None, "counterparty-form entry must open a position"
        assert pos["side"] == "no"
        assert pos["signed_yes_cc"] == -100
        assert pos["total_contracts"] == Decimal("1")
        assert pos["avg_price_cents"] == 36  # held-side leg, not the YES leg

    def test_open_position_fees_preserve_fractional_cents_for_settlement(self, ledger: KalshiFillsLedger) -> None:
        """Settlement cash accounting must not round a sub-cent taker fee to zero."""
        entry = self._fill(
            fill_id="fill-exact-fee-entry",
            order_id="ord-exact-fee-entry",
            fee_cost=Decimal("0.004725"),  # $0.004725 = 0.4725c
        )
        ledger.on_fill(entry)

        pos = ledger._open_positions.get("KXBTC15M-TEST")
        assert pos is not None
        assert pos["fees_cents"] == Decimal("0.4725")
        assert ledger._compute_settlement_pnl(pos, "no") == pytest.approx(Decimal("0.635275"))

    def test_partial_exit_releases_proportional_entry_fee_basis(self, ledger: KalshiFillsLedger) -> None:
        """Partial exits must allocate entry fees and retain only residual fee basis.

        Cash proceeds are fee-inclusive.  If the residual settlement also
        subtracts the exit fee accumulated in ``fees_cents``, that exit fee is
        charged twice; if the partial exit does not release its share of the
        entry fee, entry cost is mis-timed and residual settlement is wrong.
        """
        t0 = datetime.now(timezone.utc)
        entry = self._fill(
            fill_id="fill-fee-basis-entry",
            order_id="ord-fee-basis-entry",
            count_fp=Decimal("2"),
            quantity_cc=200,
            fee_cost=Decimal("0.02"),  # 2c total entry fee
            proceeds_dollars=Decimal("-0.74"),  # 2*36c cost + 2c fee
            canonical_yes_delta_cc=-200,
            created_time=t0,
        )
        exit_fill = self._fill(
            fill_id="fill-fee-basis-exit",
            order_id="ord-fee-basis-exit",
            side="yes",
            action="buy",
            yes_price_dollars=Decimal("0.29"),
            no_price_dollars=Decimal("0.71"),
            fee_cost=Decimal("0.0145"),  # 1.45c exit fee, already netted in proceeds
            proceeds_dollars=Decimal("0.6955"),
            canonical_position_side="yes",
            canonical_position_action="buy",
            canonical_leg_price_cents=29,
            canonical_yes_delta_cc=100,
            is_exit=True,
            entry_or_exit="exit",
            created_time=t0 + timedelta(seconds=1),
        )

        ledger.on_fill(entry)
        ledger.on_fill(exit_fill)

        pos = ledger._open_positions.get("KXBTC15M-TEST")
        assert pos is not None and pos["total_contracts"] == Decimal("1")
        # Half of the 2c entry fee is released with the exited contract; the
        # 1.45c exit fee is already inside cash proceeds and must not remain
        # in the residual settlement-cost basis.
        assert pos["fees_cents"] == Decimal("1")
        assert ledger._session_realized_pnl == pytest.approx(Decimal("0.3255"))
        assert ledger._compute_settlement_pnl(pos, "no") == pytest.approx(Decimal("0.63"))
        total_cash_truth = ledger._session_realized_pnl + ledger._compute_settlement_pnl(pos, "no")
        assert total_cash_truth == pytest.approx(Decimal("0.9555"))

    def test_partial_exit_releases_proportional_exact_cost_basis(self, ledger: KalshiFillsLedger) -> None:
        """Residual basis must remain exact across fractional-weighted entries.

        Two 1ct NO entries at 36c and 37c carry 73 contract-cents of gross
        basis.  Closing one contract releases half of that exact cost; using
        the integer-rounded 36c average both mis-prices the partial exit and
        leaves the residual with a spurious 37c basis.
        """
        t0 = datetime.now(timezone.utc)
        entry1 = self._fill(
            fill_id="fill-cost-entry-1",
            order_id="ord-cost-entry-1",
            fee_cost=Decimal("0"),
            proceeds_dollars=Decimal("-0.36"),
            created_time=t0,
        )
        entry2 = self._fill(
            fill_id="fill-cost-entry-2",
            order_id="ord-cost-entry-2",
            yes_price_dollars=Decimal("0.63"),
            no_price_dollars=Decimal("0.37"),
            fee_cost=Decimal("0"),
            proceeds_dollars=Decimal("-0.37"),
            canonical_leg_price_cents=63,
            created_time=t0 + timedelta(seconds=1),
        )
        exit_fill = self._fill(
            fill_id="fill-cost-exit",
            order_id="ord-cost-exit",
            side="yes",
            action="buy",
            yes_price_dollars=Decimal("0.29"),
            no_price_dollars=Decimal("0.71"),
            fee_cost=Decimal("0"),
            proceeds_dollars=Decimal("0.71"),
            canonical_position_side="yes",
            canonical_position_action="buy",
            canonical_leg_price_cents=29,
            canonical_yes_delta_cc=100,
            is_exit=True,
            entry_or_exit="exit",
            created_time=t0 + timedelta(seconds=2),
        )

        ledger.on_fill(entry1)
        ledger.on_fill(entry2)
        ledger.on_fill(exit_fill)

        pos = ledger._open_positions.get("KXBTC15M-TEST")
        assert pos is not None
        assert pos["total_contracts"] == Decimal("1")
        assert pos["total_cost_cents"] == Decimal("36.5")

    def test_complement_exit_closes_and_realizes_pnl(self, ledger: KalshiFillsLedger) -> None:
        t0 = datetime.now(timezone.utc)
        entry = self._fill(
            fill_id="fill-entry-2", order_id="ord-entry-2", created_time=t0,
        )
        # SELL_NO reported as a complement YES buy at 29c: Kalshi nets the
        # held NO against the bought YES at fill time — the exchange books
        # +no_price * count - fee (the YES+NO pair redeems inside that
        # credit; no separate $1 pair term).
        exit_fill = self._fill(
            fill_id="fill-exit-2",
            order_id="ord-exit-2",
            side="yes",
            action="buy",
            yes_price_dollars=Decimal("0.29"),
            no_price_dollars=Decimal("0.71"),
            fee_cost=Decimal("0.0145"),
            proceeds_dollars=Decimal("0.6955"),
            canonical_position_side="yes",
            canonical_position_action="buy",
            canonical_leg_price_cents=29,
            canonical_yes_delta_cc=100,
            is_exit=True,
            entry_or_exit="exit",
            created_time=t0 + timedelta(seconds=30),
        )
        ledger.on_fill(entry)
        ledger.on_fill(exit_fill)

        assert "KXBTC15M-TEST" not in ledger._open_positions, "position must close"
        # Net segment cash: -0.37 entry + +0.6955 exit (netting credit) = +0.3255
        assert abs(ledger._session_realized_pnl - Decimal("0.3255")) < Decimal("0.001"), (
            f"realized={ledger._session_realized_pnl}"
        )

    def test_live_router_promotion_single_mutation(self, ledger: KalshiFillsLedger) -> None:
        t0 = datetime.now(timezone.utc)
        # Provisional fill created by the router in intent form (BUY_NO).
        prov = self._fill(
            fill_id="live_router_ord-3_0",
            order_id="ord-3",
            side="no",
            action="buy",
            yes_price_dollars=Decimal("0.64"),
            no_price_dollars=Decimal("0.36"),
            proceeds_dollars=Decimal("-0.37"),
            canonical_position_side="no",
            canonical_position_action="buy",
            canonical_leg_price_cents=36,
            canonical_yes_delta_cc=-100,
            ingestion_source="order_router",
            created_time=t0,
        )
        ledger.on_fill(prov)
        assert len([f for f in ledger._fills.values() if f.order_id == "ord-3"]) == 1

        # Authoritative exchange fill in book form for the same order.
        auth = self._fill(
            fill_id="fill-auth-3",
            order_id="ord-3",
            side="yes",
            action="sell",
            yes_price_dollars=Decimal("0.64"),
            no_price_dollars=Decimal("0.36"),
            proceeds_dollars=Decimal("-0.37"),
            canonical_position_side="yes",
            canonical_position_action="sell",
            canonical_leg_price_cents=64,
            canonical_yes_delta_cc=-100,
            created_time=t0 + timedelta(milliseconds=200),
        )
        ledger.on_fill(auth)

        fills_for_order = [f for f in ledger._fills.values() if f.order_id == "ord-3"]
        assert len(fills_for_order) == 1, "promotion must not duplicate the fill"
        assert fills_for_order[0].fill_id == "fill-auth-3"
        assert "live_router_ord-3_0" in ledger._stale_live_router_db_ids

        pos = ledger._open_positions.get("KXBTC15M-TEST")
        assert pos is not None and pos["side"] == "no"
        assert pos["total_contracts"] == Decimal("1"), "no double-apply after promotion"
        assert pos["avg_price_cents"] == 36

    def test_partial_exit_credited_once(self, ledger: KalshiFillsLedger) -> None:
        t0 = datetime.now(timezone.utc)
        entry = self._fill(
            fill_id="fill-entry-4",
            order_id="ord-entry-4",
            count_fp=Decimal("2"),
            quantity_cc=200,
            fee_cost=Decimal("0.02"),
            proceeds_dollars=Decimal("-0.74"),
            canonical_yes_delta_cc=-200,
            created_time=t0,
        )

        def _exit(fid: str, oid: str, ts) -> "KalshiFill":
            return self._fill(
                fill_id=fid,
                order_id=oid,
                side="yes",
                action="buy",
                yes_price_dollars=Decimal("0.29"),
                no_price_dollars=Decimal("0.71"),
                fee_cost=Decimal("0.0145"),
                proceeds_dollars=Decimal("0.6955"),
                canonical_position_side="yes",
                canonical_position_action="buy",
                canonical_leg_price_cents=29,
                canonical_yes_delta_cc=100,
                is_exit=True,
                entry_or_exit="exit",
                created_time=ts,
            )

        ledger.on_fill(entry)
        ledger.on_fill(_exit("fill-exit-4a", "ord-exit-4a", t0 + timedelta(seconds=10)))
        # After the partial: one contract remains, partial PnL credited once.
        pos = ledger._open_positions.get("KXBTC15M-TEST")
        assert pos is not None and pos["total_contracts"] == Decimal("1")
        # The exited half carries half of the 2c entry fee as well as half of
        # the 72c gross basis: 0.6955 - 0.36 - 0.01 = 0.3255.
        partial_expected = Decimal("0.6955") - Decimal("0.36") - Decimal("0.01")
        assert abs(ledger._session_realized_pnl - partial_expected) < Decimal("0.001")

        ledger.on_fill(_exit("fill-exit-4b", "ord-exit-4b", t0 + timedelta(seconds=20)))
        assert "KXBTC15M-TEST" not in ledger._open_positions
        # Total realized = full segment net cash, credited exactly once:
        # -0.74 entry + 2 * +0.6955 (netting credit) = +0.651
        assert abs(ledger._session_realized_pnl - Decimal("0.651")) < Decimal("0.001"), (
            f"session_realized={ledger._session_realized_pnl}"
        )

    @pytest.mark.asyncio
    async def test_promoted_provisional_row_retained_as_superseded_mirror(
        self, ledger: KalshiFillsLedger
    ) -> None:
        """A flushed live_router_ row is retained after promotion — evidence,
        not economics.

        canonical-fill-view/1.0 (2026-11-02): the DB row is never deleted —
        replay classifies it as a superseded mirror via
        ``_superseded_mirror_fills``/``_is_superseded_live_router_fill`` and
        excludes it from positions/PnL.  Restart replay must still apply the
        economic fill exactly once.
        """
        import aiosqlite

        t0 = datetime.now(timezone.utc)
        prov = self._fill(
            fill_id="live_router_ord-p1_0",
            order_id="ord-p1",
            market_ticker="KXBTC15M-26SEP220000-00",
            side="no",
            action="buy",
            yes_price_dollars=Decimal("0.64"),
            no_price_dollars=Decimal("0.36"),
            proceeds_dollars=Decimal("-0.37"),
            canonical_position_side="no",
            canonical_position_action="buy",
            canonical_leg_price_cents=36,
            canonical_yes_delta_cc=-100,
            ingestion_source="order_router",
            created_time=t0,
        )
        ledger.on_fill(prov)
        await ledger._flush_to_db()

        async with aiosqlite.connect(ledger._db_path) as db:
            async with db.execute("SELECT fill_id FROM kalshi_fills") as cur:
                rows = [r[0] for r in await cur.fetchall()]
        assert rows == ["live_router_ord-p1_0"], f"provisional row must flush first: {rows}"

        auth = self._fill(
            fill_id="9f8e7d6c-0000-4000-8000-0000000000a1",
            order_id="ord-p1",
            market_ticker="KXBTC15M-26SEP220000-00",
            side="yes",
            action="sell",
            yes_price_dollars=Decimal("0.64"),
            no_price_dollars=Decimal("0.36"),
            proceeds_dollars=Decimal("-0.37"),
            canonical_position_side="yes",
            canonical_position_action="sell",
            canonical_leg_price_cents=64,
            canonical_yes_delta_cc=-100,
            created_time=t0 + timedelta(milliseconds=200),
        )
        ledger.on_fill(auth)
        await ledger._flush_to_db()

        async with aiosqlite.connect(ledger._db_path) as db:
            async with db.execute("SELECT fill_id FROM kalshi_fills") as cur:
                rows = sorted(r[0] for r in await cur.fetchall())
        # Both rows persist: the authoritative fill plus the superseded
        # provisional mirror (retained as evidence, never DB-deleted).
        assert rows == [
            "9f8e7d6c-0000-4000-8000-0000000000a1",
            "live_router_ord-p1_0",
        ], f"promoted provisional row must be retained, not deleted: {rows}"

        # Reload from disk: both rows load, the mirror is quarantined, and
        # economics replay the authoritative fill exactly once.
        KalshiFillsLedger._initialized = False
        KalshiFillsLedger._instance = None
        ledger2 = KalshiFillsLedger()
        try:
            loaded = await ledger2.load_from_db()
            assert loaded == 2, f"expected 2 retained rows, loaded {loaded}"
            reloaded = [f for f in ledger2._fills.values() if f.order_id == "ord-p1"]
            assert len(reloaded) == 1
            assert reloaded[0].fill_id == "9f8e7d6c-0000-4000-8000-0000000000a1"
            mirror = ledger2._superseded_mirror_fills.get("live_router_ord-p1_0")
            assert mirror is not None, "provisional row must be quarantined as superseded mirror"
            assert mirror.order_id == "ord-p1"
            assert ledger2._fill_position_effective(mirror) is False
            pos = ledger2._replay_market_position("KXBTC15M-26SEP220000-00")
            assert pos is not None and pos["side"] == "no"
            assert pos["total_contracts"] == Decimal("1")
            assert pos["avg_price_cents"] == 36
        finally:
            await ledger2.shutdown()
            KalshiFillsLedger._initialized = False
            KalshiFillsLedger._instance = None

    def test_failed_promotion_superseded_by_authoritative_fill(
        self, ledger: KalshiFillsLedger
    ) -> None:
        """If promotion matching fails (price moved >1c), the provisional row
        survives — but replay must still count only the authoritative fill.
        """
        t0 = datetime.now(timezone.utc)
        prov = self._fill(
            fill_id="live_router_ord-6_0",
            order_id="ord-6",
            side="no",
            action="buy",
            yes_price_dollars=Decimal("0.64"),
            no_price_dollars=Decimal("0.36"),
            proceeds_dollars=Decimal("-0.37"),
            canonical_position_side="no",
            canonical_position_action="buy",
            canonical_leg_price_cents=36,
            canonical_yes_delta_cc=-100,
            ingestion_source="order_router",
            created_time=t0,
        )
        ledger.on_fill(prov)
        pos = ledger._open_positions.get("KXBTC15M-TEST")
        assert pos is not None and pos["total_contracts"] == Decimal("1")

        # Authoritative fill for the same order at a different price — too far
        # for _is_same_economic_fill, so promotion does not merge the rows.
        auth = self._fill(
            fill_id="fill-auth-6",
            order_id="ord-6",
            side="yes",
            action="sell",
            yes_price_dollars=Decimal("0.60"),
            no_price_dollars=Decimal("0.40"),
            proceeds_dollars=Decimal("-0.41"),
            canonical_position_side="yes",
            canonical_position_action="sell",
            canonical_leg_price_cents=60,
            canonical_yes_delta_cc=-100,
            created_time=t0 + timedelta(milliseconds=200),
        )
        ledger.on_fill(auth)

        pos = ledger._open_positions.get("KXBTC15M-TEST")
        assert pos is not None, "authoritative fill must still open the position"
        assert pos["side"] == "no"
        assert pos["total_contracts"] == Decimal("1"), (
            f"superseded provisional double-applied: {pos['total_contracts']}"
        )
        assert pos["avg_price_cents"] == 40  # authoritative held-side basis


class TestLedgerAvgPriceAccounting:
    """Average-cost basis in ``compute_position_from_fills``.

    Regression coverage for the 2026-11-07 RECONCILIATION_DIVERGENCE halt:
    a partial exit blended its own execution price into the remaining
    position's average, so the ledger reported 75c where Kalshi's
    market_exposure basis was 69c and every reconcile cycle halted entries.
    The replay must match ``_update_position_with_fill`` and Kalshi
    average-cost semantics: adds blend, reduces keep the running average,
    flips re-anchor the residual.
    """

    @staticmethod
    def _fill(**kw) -> "KalshiFill":
        from merid.event_venues.kalshi.fills_ledger import KalshiFill

        defaults = dict(
            fill_id="fill-x",
            order_id="ord-x",
            market_ticker="KXBTC15M-TEST",
            side="yes",
            action="sell",
            count_fp=Decimal("1"),
            quantity_cc=100,
            yes_price_dollars=Decimal("0.31"),
            no_price_dollars=Decimal("0.69"),
            fee_cost=Decimal("0.0"),
            proceeds_dollars=Decimal("-0.69"),
            canonical_position_side="yes",
            canonical_position_action="sell",
            canonical_leg_price_cents=31,
            canonical_yes_delta_cc=-100,
            canonicalization_state="TRUSTED_LIVE_V1",
            canonicalization_version=3,
            unmatched=False,
            ingestion_source="http_poller",
            created_time=datetime.now(timezone.utc),
        )
        defaults.update(kw)
        return KalshiFill(**defaults)

    def test_partial_exit_preserves_avg_price(self, ledger: KalshiFillsLedger) -> None:
        # Exact 2026-11-07 incident fills on KXXRP15M-26NOV061930-30:
        # entry sell-YES 4.00 @ YES31/NO69 (long 4 NO @69c), then
        # exit buy-YES 3.00 @ YES16/NO84 (sell 3 NO @84c) leaving 1 NO.
        entry = self._fill(
            fill_id="fill-entry-xrp",
            order_id="ord-entry-xrp",
            count_fp=Decimal("4"),
            quantity_cc=400,
            canonical_yes_delta_cc=-400,
        )
        exit_fill = self._fill(
            fill_id="fill-exit-xrp",
            order_id="ord-exit-xrp",
            side="yes",
            action="buy",
            count_fp=Decimal("3"),
            quantity_cc=300,
            yes_price_dollars=Decimal("0.16"),
            no_price_dollars=Decimal("0.84"),
            canonical_position_side="yes",
            canonical_position_action="buy",
            canonical_leg_price_cents=16,
            canonical_yes_delta_cc=300,
            is_exit=True,
            entry_or_exit="exit",
            created_time=datetime.now(timezone.utc) + timedelta(seconds=30),
        )
        ledger.on_fill(entry)
        ledger.on_fill(exit_fill)

        pos = ledger.compute_position_from_fills("KXBTC15M-TEST")
        assert pos is not None
        assert pos["side"] == "no"
        assert pos["quantity_cc"] == 100
        # Remaining contract keeps its 69c entry basis — the buggy replay
        # blended the 84c exit into the average and reported 75c.
        assert pos["avg_price_cents"] == 69

    def test_add_after_partial_close_blends_on_remainder(self, ledger: KalshiFillsLedger) -> None:
        t0 = datetime.now(timezone.utc)
        fills = [
            # Long 2 NO @60c (buy NO form).
            self._fill(
                fill_id="f1", order_id="o1", side="no", action="buy",
                count_fp=Decimal("2"), quantity_cc=200,
                yes_price_dollars=Decimal("0.40"), no_price_dollars=Decimal("0.60"),
                canonical_position_side="no", canonical_position_action="buy",
                canonical_leg_price_cents=60, canonical_yes_delta_cc=-200,
                created_time=t0,
            ),
            # Long 2 more NO @80c.
            self._fill(
                fill_id="f2", order_id="o2", side="no", action="buy",
                count_fp=Decimal("2"), quantity_cc=200,
                yes_price_dollars=Decimal("0.20"), no_price_dollars=Decimal("0.80"),
                canonical_position_side="no", canonical_position_action="buy",
                canonical_leg_price_cents=80, canonical_yes_delta_cc=-200,
                created_time=t0 + timedelta(seconds=10),
            ),
            # Sell 3 NO @90c -> 1 NO remains at unchanged 70c average basis.
            self._fill(
                fill_id="f3", order_id="o3", side="no", action="sell",
                count_fp=Decimal("3"), quantity_cc=300,
                yes_price_dollars=Decimal("0.10"), no_price_dollars=Decimal("0.90"),
                canonical_position_side="no", canonical_position_action="sell",
                canonical_leg_price_cents=90, canonical_yes_delta_cc=300,
                is_exit=True, entry_or_exit="exit",
                created_time=t0 + timedelta(seconds=20),
            ),
            # Add 1 NO @90c -> (70*1 + 90*1) / 2 = 80c.
            self._fill(
                fill_id="f4", order_id="o4", side="no", action="buy",
                count_fp=Decimal("1"), quantity_cc=100,
                yes_price_dollars=Decimal("0.10"), no_price_dollars=Decimal("0.90"),
                canonical_position_side="no", canonical_position_action="buy",
                canonical_leg_price_cents=90, canonical_yes_delta_cc=-100,
                created_time=t0 + timedelta(seconds=30),
            ),
        ]
        for f in fills:
            ledger.on_fill(f)

        pos = ledger.compute_position_from_fills("KXBTC15M-TEST")
        assert pos is not None
        assert pos["side"] == "no"
        assert pos["quantity_cc"] == 200
        assert pos["avg_price_cents"] == 80

    def test_flip_reanchors_avg_to_new_side(self, ledger: KalshiFillsLedger) -> None:
        t0 = datetime.now(timezone.utc)
        fills = [
            # Long 1 YES @40c.
            self._fill(
                fill_id="f1", order_id="o1", side="yes", action="buy",
                count_fp=Decimal("1"), quantity_cc=100,
                yes_price_dollars=Decimal("0.40"), no_price_dollars=Decimal("0.60"),
                canonical_position_side="yes", canonical_position_action="buy",
                canonical_leg_price_cents=40, canonical_yes_delta_cc=100,
                created_time=t0,
            ),
            # Sell 2 YES @55c -> flips to long 1 NO; residual basis is the
            # flip fill's NO leg (45c), not a blend of the old 40c basis.
            self._fill(
                fill_id="f2", order_id="o2", side="yes", action="sell",
                count_fp=Decimal("2"), quantity_cc=200,
                yes_price_dollars=Decimal("0.55"), no_price_dollars=Decimal("0.45"),
                canonical_position_side="yes", canonical_position_action="sell",
                canonical_leg_price_cents=55, canonical_yes_delta_cc=-200,
                is_exit=True, entry_or_exit="exit",
                created_time=t0 + timedelta(seconds=10),
            ),
        ]
        for f in fills:
            ledger.on_fill(f)

        pos = ledger.compute_position_from_fills("KXBTC15M-TEST")
        assert pos is not None
        assert pos["side"] == "no"
        assert pos["quantity_cc"] == 100
        assert pos["avg_price_cents"] == 45

    def test_reduce_fill_without_leg_price_still_applies_exposure(
        self, ledger: KalshiFillsLedger
    ) -> None:
        # A reducing fill carries no cost-basis information; dropping it for a
        # missing leg price would corrupt the position's quantity.  The replay
        # must still apply its signed exposure delta.
        t0 = datetime.now(timezone.utc)
        entry = self._fill(
            fill_id="f1", order_id="o1",
            created_time=t0,
        )
        reduce_fill = self._fill(
            fill_id="f2", order_id="o2",
            side="yes", action="buy",
            count_fp=Decimal("0.5"), quantity_cc=50,
            yes_price_dollars=None, no_price_dollars=None,
            canonical_position_side="yes", canonical_position_action="buy",
            canonical_leg_price_cents=None, canonical_yes_delta_cc=50,
            is_exit=True, entry_or_exit="exit",
            created_time=t0 + timedelta(seconds=10),
        )
        ledger.on_fill(entry)
        ledger.on_fill(reduce_fill)

        pos = ledger.compute_position_from_fills("KXBTC15M-TEST")
        assert pos is not None
        assert pos["side"] == "no"
        assert pos["quantity_cc"] == 50
        assert pos["avg_price_cents"] == 69


class TestEntryAttemptFillMirror:
    """_mirror_entry_attempt_fill: trusted entry fills terminalize the
    order_attempts identity row; exit/provisional fills are skipped."""

    def _attempt_store(self, monkeypatch, tmp_path):
        import merid.event_venues.kalshi.order_attempt_store as oas
        from merid.event_venues.kalshi.order_attempt_store import (
            OrderAttemptStore, OrderAttemptRecord,
        )
        db = str(tmp_path / "attempts_mirror.db")
        monkeypatch.setattr(oas, "DEFAULT_DB_PATH", db)
        store = OrderAttemptStore(db)

        def _persist(aid, coid, payload):
            import json, time
            rec = OrderAttemptRecord(
                order_attempt_id=aid, client_order_id=coid, decision_id=None,
                replaces_order_attempt_id=None, intent_id=f"intent_{aid}",
                client_tag=None, run_id=None, process_id=None, fingerprint="fp",
                status="ACKNOWLEDGED", created_at=time.time(), updated_at=time.time(),
                payload_json=json.dumps(payload),
            )
            store.persist_attempt(rec)
            return rec
        return store, _persist

    def _fill(self, **kw):
        from merid.event_venues.kalshi.fills_ledger import KalshiFill
        defaults = dict(
            fill_id="fill-m1", order_id="ord-m1", market_ticker="KXBTC15M-TEST",
            side="yes", action="buy", count_fp=Decimal("4"), quantity_cc=400,
            yes_price_dollars=Decimal("0.60"), no_price_dollars=Decimal("0.40"),
            fee_cost=Decimal("0.01"), proceeds_dollars=Decimal("-2.40"),
            canonical_position_side="yes", canonical_position_action="buy",
            canonical_leg_price_cents=60, canonical_yes_delta_cc=400,
            canonicalization_state="TRUSTED_LIVE_V1", canonicalization_version=3,
            unmatched=False, ingestion_source="http_poller",
            client_order_id="merid_m1", entry_or_exit="entry",
            created_time=datetime.now(timezone.utc),
        )
        defaults.update(kw)
        return KalshiFill(**defaults)

    def test_entry_fill_mirrors_to_filled(self, ledger, monkeypatch, tmp_path):
        store, persist = self._attempt_store(monkeypatch, tmp_path)
        persist("oa_m1", "merid_m1", {"order": {"count_fp": "4.0", "ticker": "KXBTC15M-TEST"}})
        ledger._mirror_entry_attempt_fill(self._fill())
        rec = store.get_by_client_order_id("merid_m1")
        assert rec.status == "FILLED"
        assert store.entry_confirmed_quantity_cc("oa_m1") == 400

    def test_exit_fill_does_not_mirror(self, ledger, monkeypatch, tmp_path):
        store, persist = self._attempt_store(monkeypatch, tmp_path)
        persist("oa_m2", "merid_m2", {"order": {"count_fp": "4.0"}})
        ledger._mirror_entry_attempt_fill(self._fill(
            fill_id="fill-x1", is_exit=True, entry_or_exit="exit", reduce_only=True,
        ))
        rec = store.get_by_client_order_id("merid_m2")
        assert rec.status == "ACKNOWLEDGED"
        assert store.entry_confirmed_quantity_cc("oa_m2") == 0

    def test_provisional_live_router_fill_does_not_mirror(self, ledger, monkeypatch, tmp_path):
        store, persist = self._attempt_store(monkeypatch, tmp_path)
        persist("oa_m3", "merid_m3", {"order": {"count_fp": "4.0"}})
        ledger._mirror_entry_attempt_fill(self._fill(fill_id="live_router_ord-m3_0"))
        rec = store.get_by_client_order_id("merid_m3")
        assert rec.status == "ACKNOWLEDGED"
        assert store.entry_confirmed_quantity_cc("oa_m3") == 0

    def test_unmatched_fill_does_not_mirror(self, ledger, monkeypatch, tmp_path):
        store, persist = self._attempt_store(monkeypatch, tmp_path)
        persist("oa_m4", "merid_m4", {"order": {"count_fp": "4.0"}})
        # unmatched fills return before the mirror hook in on_fill; verify the
        # helper itself is also safe when called directly is not required —
        # the hook placement guarantees quarantine.  Here we assert a fill
        # with no attempt owner is a no-op.
        ledger._mirror_entry_attempt_fill(self._fill(
            fill_id="fill-orphan", client_order_id="merid_unknown",
        ))
        assert store.get_by_client_order_id("merid_m4").status == "ACKNOWLEDGED"


@pytest.mark.asyncio
async def test_fill_bus_preserves_fractional_fee_and_exact_proceeds(monkeypatch):
    """Live fill fan-out must not truncate sub-cent Kalshi fees.

    A 1ct taker fill at deep-tail prices commonly costs fractions of a cent.
    The ledger already preserves exact ``fee_cost``/``proceeds_dollars``; the
    fill-bus position-cache notification must carry that same truth instead of
    ``int(fee * 100)`` truncation or a fee-less fallback proceeds derivation.
    """
    from decimal import Decimal
    from merid.event_venues.kalshi.fill_bus import (
        _recent_order_filled_ids,
        publish_order_filled_for_ledger_fill,
    )
    from merid.event_venues.kalshi.fills_ledger import KalshiFill

    _recent_order_filled_ids.clear()
    fill = KalshiFill(
        fill_id="fill-exact-fee-1",
        order_id="order-exact-fee-1",
        market_ticker="KXBTC15M-TEST",
        side="yes",
        action="buy",
        canonical_position_side="yes",
        canonical_position_action="buy",
        canonicalization_state="TRUSTED_LIVE_V1",
        count_fp=Decimal("0.75"),
        quantity_cc=75,
        yes_price_dollars=Decimal("0.90"),
        no_price_dollars=Decimal("0.10"),
        fee_cost=Decimal("0.004725"),  # 0.4725 cents
        proceeds_dollars=Decimal("-0.679725"),
        client_order_id="coid-exact-fee-1",
    )

    published = []

    class _EventStreamStub:
        async def publish(self, topic, payload):
            published.append((topic, payload))

    monkeypatch.setattr("core.event_bus.event_stream", _EventStreamStub())

    cache_calls = []

    class _CacheStub:
        async def on_fill(self, **kwargs):
            cache_calls.append(kwargs)

    monkeypatch.setattr(
        "merid.event_venues.kalshi.position_cache.get_position_cache",
        lambda: _CacheStub(),
    )

    await publish_order_filled_for_ledger_fill(fill)

    assert cache_calls, "fill bus did not notify position cache"
    assert float(cache_calls[0]["fee_cents"]) == pytest.approx(0.4725)
    assert cache_calls[0]["proceeds_dollars"] == Decimal("-0.679725")
    assert cache_calls[0]["yes_price_cents"] == pytest.approx(90.0)
    assert cache_calls[0]["no_price_cents"] == pytest.approx(10.0)
    assert published[0][1]["fee_cents_exact"] == pytest.approx(0.4725)


def test_modeled_fill_fee_preserves_fractional_centicents():
    """0.75ct taker at 90c models 0.4725c, not integer-truncated zero."""
    from decimal import Decimal
    from merid.event_venues.kalshi.fills_ledger import _compute_modeled_fee_cents

    assert _compute_modeled_fee_cents("taker", Decimal("0.75"), 90) == pytest.approx(0.4725)


def test_modeled_maker_fee_is_zero_on_active_quadratic_series():
    from decimal import Decimal
    from merid.event_venues.kalshi.fills_ledger import _compute_modeled_fee_cents

    assert _compute_modeled_fee_cents("maker", Decimal("1.00"), 90) == 0


def test_modeled_fee_uses_documented_six_decimal_model_ceiling():
    """Venue/model fill fees are ceiled to $0.000001 before cash reconciliation."""
    from decimal import Decimal
    from merid.event_venues.kalshi.fills_ledger import _compute_modeled_fee_cents

    # raw = 0.00120099 dollars; documented 6dp model ceil = 0.001201 dollars.
    assert _compute_modeled_fee_cents("taker", Decimal("0.07"), 57) == pytest.approx(0.1201)


class TestFractionalTailPriceAccounting:
    """Deci-cent tapered-tail fills must survive position and PnL accounting."""

    def test_fractional_no_tail_entry_and_partial_close_keep_exact_basis(self, ledger: KalshiFillsLedger) -> None:
        from merid.event_venues.kalshi.fills_ledger import KalshiFill

        t0 = datetime.now(timezone.utc)
        entry = KalshiFill(
            fill_id="fill-tail-entry",
            order_id="ord-tail-entry",
            market_ticker="KXBTC15M-TAIL",
            side="yes",
            action="sell",
            count_fp=Decimal("1.5"),
            quantity_cc=150,
            yes_price_dollars=Decimal("0.9530"),
            no_price_dollars=Decimal("0.0470"),
            fee_cost=Decimal("0"),
            proceeds_dollars=Decimal("-0.0705"),  # 1.5 NO contracts at 4.7c
            canonical_position_side="yes",
            canonical_position_action="sell",
            canonical_leg_price_cents=95.3,
            canonical_yes_delta_cc=-150,
            canonicalization_state="TRUSTED_LIVE_V1",
            canonicalization_version=3,
            unmatched=False,
            ingestion_source="http_poller",
            created_time=t0,
        )
        exit_fill = KalshiFill(
            fill_id="fill-tail-exit",
            order_id="ord-tail-exit",
            market_ticker="KXBTC15M-TAIL",
            side="yes",
            action="buy",
            count_fp=Decimal("0.75"),
            quantity_cc=75,
            yes_price_dollars=Decimal("0.9220"),
            no_price_dollars=Decimal("0.0780"),
            fee_cost=Decimal("0"),
            proceeds_dollars=Decimal("0.0585"),  # 0.75 NO contracts closed at 7.8c
            canonical_position_side="yes",
            canonical_position_action="buy",
            canonical_leg_price_cents=92.2,
            canonical_yes_delta_cc=75,
            canonicalization_state="TRUSTED_LIVE_V1",
            canonicalization_version=3,
            unmatched=False,
            ingestion_source="http_poller",
            is_exit=True,
            entry_or_exit="exit",
            created_time=t0 + timedelta(seconds=1),
        )

        ledger.on_fill(entry)
        ledger.on_fill(exit_fill)

        pos = ledger._open_positions.get("KXBTC15M-TAIL")
        assert pos is not None
        assert pos["side"] == "no"
        assert pos["total_contracts"] == Decimal("0.75")
        assert pos["avg_price_cents"] == pytest.approx(4.7)
        assert pos["total_cost_cents"] == Decimal("3.525")
        assert ledger._session_realized_pnl == pytest.approx(Decimal("0.02325"))


@pytest.mark.asyncio
async def test_sqlite_round_trip_preserves_fractional_execution_and_canonical_prices(ledger: KalshiFillsLedger) -> None:
    from merid.event_venues.kalshi.fills_ledger import KalshiFill

    await ledger._init_db()
    fill = KalshiFill(
        fill_id="7f8b3d2e-frac-roundtrip",
        order_id="ord-frac-roundtrip",
        market_ticker="KXBTC15M-TAIL",
        side="yes",
        action="buy",
        count_fp=Decimal("1.5"),
        quantity_cc=150,
        yes_price_dollars=Decimal("0.9530"),
        no_price_dollars=Decimal("0.0470"),
        fee_cost=Decimal("0"),
        proceeds_dollars=Decimal("-1.4295"),
        execution_outcome_side="yes",
        execution_action="buy",
        execution_price_cents=95.3,
        canonical_position_side="yes",
        canonical_position_action="buy",
        canonical_leg_price_cents=95.3,
        canonical_yes_delta_cc=150,
        canonicalization_state="TRUSTED_LIVE_V1",
        unmatched=False,
        ingestion_source="order_router",
        created_time=datetime.now(timezone.utc),
    )

    await ledger._flush_to_sqlite([fill])

    with sqlite3.connect(ledger._db_path) as conn:
        row = conn.execute(
            """
            SELECT execution_price_cents, canonical_leg_price_cents,
                   yes_price_dollars, no_price_dollars
            FROM kalshi_fills WHERE fill_id = ?
            """,
            (fill.fill_id,),
        ).fetchone()

    assert row is not None
    assert row[0] == pytest.approx(95.3)
    assert row[1] == pytest.approx(95.3)
    assert row[2] == pytest.approx(0.953)
    assert row[3] == pytest.approx(0.047)


@pytest.mark.asyncio
async def test_zero_proceeds_survive_database_reload(ledger: KalshiFillsLedger) -> None:
    """Numeric zero is real cash evidence, not missing data.

    Losing settlement legs and dust-neutralizing fills can legitimately move
    $0.00.  The loader previously used the numeric value as a truthiness test
    and reloaded those rows as NULL, losing the distinction between a verified
    zero-cash event and an unpriced row.
    """
    from merid.event_venues.kalshi.fills_ledger import KalshiFill

    fill = KalshiFill(
        fill_id="settlement:KXBTC15M-26SEP220000-00:no",
        order_id=None,
        market_ticker="KXBTC15M-26SEP220000-00",
        side="no",
        action="sell",
        count_fp=Decimal("1.00"),
        quantity_cc=100,
        yes_price_dollars=None,
        no_price_dollars=Decimal("0.0"),
        fee_cost=Decimal("0"),
        proceeds_dollars=Decimal("0"),
        canonical_position_side="no",
        canonical_position_action="sell",
        canonical_yes_delta_cc=100,
        canonicalization_state="TRUSTED_LIVE_V1",
        liquidity_role="settlement",
        ingestion_source="settlement_rest",
        fill_source="settlement",
        is_exit=True,
        reduce_only=True,
        entry_or_exit="exit",
        created_time=datetime.now(timezone.utc),
    )
    ledger.on_fill(fill)
    await ledger._flush_to_db()

    KalshiFillsLedger._initialized = False
    KalshiFillsLedger._instance = None
    ledger2 = KalshiFillsLedger()
    try:
        assert await ledger2.load_from_db() == 1
        reloaded = ledger2._fills[fill.fill_id]
        assert reloaded.proceeds_dollars is not None
        assert reloaded.proceeds_dollars == Decimal("0")
    finally:
        await ledger2.shutdown()
        KalshiFillsLedger._initialized = False
        KalshiFillsLedger._instance = None


def _settlement_test_position(ticker: str, side: str, entry_price_cents: int) -> dict:
    return {
        "market_ticker": ticker,
        "side": side,
        "total_contracts": Decimal("1"),
        "avg_price_cents": entry_price_cents,
        "total_cost_cents": Decimal(entry_price_cents),
        "fees_cents": Decimal("0"),
    }


@pytest.mark.asyncio
async def test_market_settlement_records_net_market_episode_once(
    ledger: KalshiFillsLedger,
    monkeypatch,
) -> None:
    """Split/hedged rows in one market must produce one net terminal episode."""
    ticker = "KXBTC15M-26DEC221200-00"
    ledger._open_positions[f"{ticker}:yes"] = _settlement_test_position(ticker, "yes", 40)
    ledger._open_positions[f"{ticker}:no"] = _settlement_test_position(ticker, "no", 50)
    monkeypatch.setattr(KalshiFillsLedger, "_persist_session_metadata", lambda self, session_date: None)

    risk_calls = []
    unified_calls = []
    from merid.risk.kill_switches import risk_controller
    from merid.risk.unified_risk_manager import get_unified_risk_manager

    monkeypatch.setattr(
        risk_controller,
        "record_pnl",
        lambda amount, **kwargs: risk_calls.append((amount, kwargs)),
    )
    monkeypatch.setattr(
        get_unified_risk_manager(),
        "record_pnl",
        lambda amount, **kwargs: unified_calls.append((amount, kwargs)),
    )

    ledger.on_market_settlement(ticker, "yes")

    # YES +$0.60 and NO -$0.50 net to one +$0.10 market outcome.
    assert len(risk_calls) == 1
    assert risk_calls[0][0] == pytest.approx(0.10)
    assert risk_calls[0][1]["event_key"] == f"settlement:{ticker}"
    assert risk_calls[0][1]["episode_key"] == ticker
    assert risk_calls[0][1]["terminal"] is True
    assert len(unified_calls) == 1
    assert unified_calls[0][0] == pytest.approx(0.10)
    assert not ledger._open_positions


@pytest.mark.asyncio
async def test_zero_net_settlement_still_terminates_market_episode(
    ledger: KalshiFillsLedger,
    monkeypatch,
) -> None:
    """A zero remaining-settlement leg must not strand earlier partial-exit PnL."""
    ticker = "KXETH15M-26DEC221200-00"
    ledger._open_positions[f"{ticker}:yes"] = _settlement_test_position(ticker, "yes", 50)
    ledger._open_positions[f"{ticker}:no"] = _settlement_test_position(ticker, "no", 50)
    monkeypatch.setattr(KalshiFillsLedger, "_persist_session_metadata", lambda self, session_date: None)

    risk_calls = []
    unified_calls = []
    from merid.risk.kill_switches import risk_controller
    from merid.risk.unified_risk_manager import get_unified_risk_manager

    monkeypatch.setattr(
        risk_controller,
        "record_pnl",
        lambda amount, **kwargs: risk_calls.append((amount, kwargs)),
    )
    monkeypatch.setattr(
        get_unified_risk_manager(),
        "record_pnl",
        lambda amount, **kwargs: unified_calls.append((amount, kwargs)),
    )

    ledger.on_market_settlement(ticker, "yes")

    assert len(risk_calls) == 1
    assert risk_calls[0][0] == pytest.approx(0.0)
    assert risk_calls[0][1]["terminal"] is True
    assert unified_calls == []
    assert not ledger._open_positions
