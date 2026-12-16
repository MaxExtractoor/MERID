"""Proof-based backfill for settlement rows missing from the account feed."""

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from merid.event_venues.kalshi.fills_ledger import KalshiFill, KalshiFillsLedger
from merid.event_venues.kalshi.settlement_poller import KalshiSettlementPoller


@pytest.fixture
async def ledger(monkeypatch, tmp_path):
    monkeypatch.setenv("MERID_FILLS_DB_PATH", str(tmp_path / "fills.db"))
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    monkeypatch.setenv("MERID_SETTLEMENT_WRITE_TIMEOUT_S", "15")
    KalshiFillsLedger._initialized = False
    KalshiFillsLedger._instance = None
    ledger = KalshiFillsLedger()
    ledger._fills = {}
    ledger._fills_by_order = {}
    ledger._fills_by_market = {}
    ledger._load_complete = True
    import merid.event_venues.kalshi.fills_ledger as fills_module
    monkeypatch.setattr(fills_module, "get_fills_ledger", lambda profile=None: ledger)
    await ledger._init_db()
    yield ledger
    await ledger.shutdown()
    KalshiFillsLedger._initialized = False
    KalshiFillsLedger._instance = None


def _winner_entry() -> KalshiFill:
    return KalshiFill(
        fill_id="0727c5ec-9ef1-8e63-de07-95e9913bdb48",
        order_id="ord-missing-settlement",
        market_ticker="KXSOL15M-26OCT312000-00",
        side="yes",
        action="buy",
        count_fp=Decimal("2.00"),
        quantity_cc=200,
        yes_price_dollars=Decimal("0.95"),
        no_price_dollars=Decimal("0.05"),
        fee_cost=Decimal("0"),
        proceeds_dollars=Decimal("-1.90"),
        execution_outcome_side="yes",
        execution_action="buy",
        canonical_position_side="yes",
        canonical_position_action="buy",
        canonical_yes_delta_cc=200,
        canonicalization_state="TRUSTED_LIVE_V1",
        ingestion_source="http_poller",
        created_time=datetime(2026, 10, 31, 23, 55, 31, tzinfo=timezone.utc),
    )


def _poller(position_pnl: str) -> KalshiSettlementPoller:
    poller = KalshiSettlementPoller(object())
    position = {
        "ticker": "KXSOL15M-26OCT312000-00",
        "last_updated_ts": "2026-11-01T00:00:03.55259Z",
        "realized_pnl_dollars": position_pnl,
        "position_fp": "0.00",
    }

    async def _positions():
        return [position]

    poller._fetch_all_settled_positions = _positions
    poller._api_call_with_retry = AsyncMock(return_value={
        "market": {
            "result": "yes",
            "close_time": "2026-11-01T00:00:00Z",
            "status": "finalized",
        }
    })
    return poller


@pytest.mark.asyncio
async def test_missing_settlement_row_backfilled_only_after_exact_cash_proof(ledger):
    fill = _winner_entry()
    ledger._fills[fill.fill_id] = fill
    ledger._index_fill(fill)
    poller = _poller("0.100000")

    written = await poller._reconcile_missing_settlement_proceeds()

    assert written == 1
    row = ledger._fills["settlement:KXSOL15M-26OCT312000-00:yes"]
    assert row.proceeds_dollars == Decimal("2.0")
    assert row.canonical_yes_delta_cc == -200
    assert row.raw_payload["held_basis"] == "ledger_residual"


@pytest.mark.asyncio
async def test_missing_settlement_row_not_fabricated_when_cash_proof_fails(ledger):
    fill = _winner_entry()
    ledger._fills[fill.fill_id] = fill
    ledger._index_fill(fill)
    poller = _poller("0.500000")

    written = await poller._reconcile_missing_settlement_proceeds()

    assert written == 0
    assert "settlement:KXSOL15M-26OCT312000-00:yes" not in ledger._fills
