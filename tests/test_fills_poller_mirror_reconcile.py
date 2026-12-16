"""Order-scoped archive healing for unconfirmed live-router mirror rows."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from merid.event_venues.kalshi.fills_ledger import KalshiFill, KalshiFillsLedger
from merid.event_venues.kalshi.fills_poller import FillsPoller
from merid.event_venues.kalshi.port import Fill, FillsResponse, HistoricalFillsResponse


class _MirrorArchiveClient:
    def __init__(self, authoritative: Fill):
        self.authoritative = authoritative

    async def get_historical_fills(self, **kwargs):
        assert kwargs["order_id"] == self.authoritative.order_id
        return HistoricalFillsResponse(fills=[self.authoritative])

    async def get_fills(self, **kwargs):
        return FillsResponse(fills=[])


@pytest.mark.asyncio
async def test_unconfirmed_router_mirror_is_healed_from_historical_fills(monkeypatch, tmp_path):
    monkeypatch.setenv("MERID_FILLS_DB_PATH", str(tmp_path / "fills.db"))
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    KalshiFillsLedger._initialized = False
    KalshiFillsLedger._instance = None
    ledger = KalshiFillsLedger()
    ledger._fills = {}
    ledger._fills_by_order = {}
    ledger._fills_by_market = {}
    try:
        created = datetime.now(timezone.utc) - timedelta(days=2)
        order_id = "01a0da6e-97a0-7c36-aae3-69e5e1c04bd9"
        ticker = "KXXRP15M-26SEP251730-30"
        mirror = KalshiFill(
            fill_id=f"live_router_{order_id}_0",
            order_id=order_id,
            market_ticker=ticker,
            side="no",
            action="buy",
            count_fp=Decimal("1.00"),
            quantity_cc=100,
            proceeds_dollars=Decimal("-0.66"),
            canonical_position_side="no",
            canonical_position_action="buy",
            canonical_yes_delta_cc=-100,
            canonicalization_state="TRUSTED_LIVE_V1",
            ingestion_source="order_router",
            is_live=True,
            created_time=created,
        )
        stale_settlement = KalshiFill(
            fill_id=f"settlement:{ticker}:no",
            order_id=None,
            market_ticker=ticker,
            side="no",
            action="sell",
            count_fp=Decimal("1.00"),
            quantity_cc=100,
            proceeds_dollars=None,
            canonical_yes_delta_cc=100,
            canonicalization_state="TRUSTED_LIVE_V1",
            ingestion_source="settlement_rest",
            created_time=created + timedelta(seconds=90),
            raw_payload={
                "kind": "settlement",
                "outcome": "yes",
                "settlement_time": (created + timedelta(seconds=89)).isoformat(),
            },
        )
        ledger._fills[mirror.fill_id] = mirror
        ledger._index_fill(mirror)
        ledger._fills[stale_settlement.fill_id] = stale_settlement
        ledger._index_fill(stale_settlement)
        # The production lookaside is intentionally live; this regression is
        # about archive ingestion/promotion, so keep the test hermetic.
        from unittest.mock import AsyncMock
        monkeypatch.setattr(
            ledger,
            "_resolve_intent_for_unmatched_fill_via_exchange",
            AsyncMock(return_value=None),
        )

        authoritative = Fill(
            fill_id="0723b3d4-d151-8604-0cb3-2820ad0573e2",
            trade_id="0723b3d4-d151-8604-0cb3-2820ad0573e2",
            order_id=order_id,
            ticker=ticker,
            side="sell",
            outcome="yes",
            size=Decimal("1.00"),
            price_cents=36.0,
            fee_usd=Decimal("0.0162"),
            timestamp=created - timedelta(seconds=2),
            raw_data={
                "yes_price_dollars": "0.3600",
                "no_price_dollars": "0.6400",
                "fee_cost": "0.016200",
            },
        )

        healed = await FillsPoller()._reconcile_unverified_router_mirrors(
            _MirrorArchiveClient(authoritative), ledger
        )

        assert healed == 1
        assert authoritative.fill_id in ledger._fills
        view = ledger.get_canonical_fills(market_ticker=ticker)
        assert [f.fill_id for f in view.authoritative] == [authoritative.fill_id]
        assert ledger._fills[authoritative.fill_id].canonical_yes_delta_cc == -100
        # The pre-existing settlement pseudo-row was synthesized before the
        # authoritative execution existed and carried a null losing payout.
        # Healing the mirror re-runs the bounded settlement repair and makes
        # that zero explicit instead of leaving forensic ambiguity.
        assert ledger._fills[stale_settlement.fill_id].proceeds_dollars == Decimal("0")

        # Promotion rewrites the row in-place and therefore does not increment
        # ingest_new_count.  It must still wake the durability writer: a crash
        # before the next unrelated fill must not resurrect the unproven mirror.
        await ledger.shutdown()
        import sqlite3
        persisted = sqlite3.connect(tmp_path / "fills.db").execute(
            "SELECT proceeds_dollars, canonical_yes_delta_cc FROM kalshi_fills WHERE fill_id=?",
            (authoritative.fill_id,),
        ).fetchone()
        assert persisted is not None
        assert round(float(persisted[0]), 6) == -0.6562
        assert int(persisted[1]) == -100
    finally:
        await ledger.shutdown()
        KalshiFillsLedger._initialized = False
        KalshiFillsLedger._instance = None
