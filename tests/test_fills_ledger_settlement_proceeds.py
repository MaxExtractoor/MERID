"""Settlement pseudo-fill cash must not be rewritten as trade proceeds."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from merid.event_venues.kalshi.fills_ledger import KalshiFill, KalshiFillsLedger


def _fill(
    fill_id: str,
    *,
    side: str,
    action: str,
    count: str,
    qty_cc: int,
    yes_price: str | None,
    no_price: str | None,
    delta_cc: int,
    proceeds: str,
    created_time: datetime,
    ingestion_source: str = "http_poller",
    fill_source: str = "alpha",
) -> KalshiFill:
    return KalshiFill(
        fill_id=fill_id,
        trade_id=fill_id,
        order_id=None if fill_id.startswith("settlement:") else "ord_1",
        market_ticker="KXXRP15M-26NOV020245-45",
        side=side,
        action=action,
        count_fp=Decimal(count),
        quantity_cc=qty_cc,
        yes_price_dollars=Decimal(yes_price) if yes_price is not None else None,
        no_price_dollars=Decimal(no_price) if no_price is not None else None,
        fee_cost=Decimal("0"),
        proceeds_dollars=Decimal(proceeds),
        execution_outcome_side=side,
        execution_action=action,
        canonical_position_side=side,
        canonical_position_action=action,
        canonical_yes_delta_cc=delta_cc,
        canonicalization_state="TRUSTED_LIVE_V1",
        ingestion_source=ingestion_source,
        fill_source=fill_source,
        is_live=True,
        unmatched=False,
        created_time=created_time,
    )


def test_stale_proceeds_repair_does_not_reprice_settlement_cash_rows():
    """Multi-leg settlement rows share a timestamp by construction.

    Replaying them as ordinary signed fills lets the losing leg mutate the
    prior exposure used to price the winning leg.  In production this rewrote
    the exchange-authoritative $1.69 revenue to $2.69.  Settlement rows are
    cash events, not trades, so the generic late-fill proceeds repair must
    leave them untouched.
    """
    ledger = KalshiFillsLedger()
    ticker = "KXXRP15M-26NOV020245-45"
    settle_ts = datetime(2026, 11, 2, 7, 45, 4, tzinfo=timezone.utc)
    entry_ts = settle_ts - timedelta(minutes=10)

    entry = _fill(
        "entry_no_169",
        side="no",
        action="buy",
        count="1.69",
        qty_cc=169,
        yes_price="0.11",
        no_price="0.89",
        delta_cc=-169,
        proceeds="-1.5041",
        created_time=entry_ts,
    )
    settlement_yes = _fill(
        f"settlement:{ticker}:yes",
        side="yes",
        action="sell",
        count="1.00",
        qty_cc=100,
        yes_price=None,
        no_price=None,
        delta_cc=-100,
        proceeds="0",
        created_time=settle_ts,
        ingestion_source="settlement_rest",
        fill_source="settlement",
    )
    settlement_no = _fill(
        f"settlement:{ticker}:no",
        side="no",
        action="sell",
        count="2.69",
        qty_cc=269,
        yes_price=None,
        no_price="1.0",
        delta_cc=269,
        proceeds="1.69",
        created_time=settle_ts,
        ingestion_source="settlement_rest",
        fill_source="settlement",
    )

    # Insert the losing leg before the winning leg.  That ordering made the
    # same-timestamp generic repair count the losing leg as prior exposure.
    ledger._fills = {
        entry.fill_id: entry,
        settlement_yes.fill_id: settlement_yes,
        settlement_no.fill_id: settlement_no,
    }

    repaired = ledger._repair_stale_proceeds_for_market(ticker)

    assert repaired == 0
    assert settlement_no.proceeds_dollars == Decimal("1.69")
    assert settlement_yes.proceeds_dollars == Decimal("0")


def _v5_settlement_row(ticker: str, side: str, *, qty: str, delta_cc: int, proceeds: str, outcome: str, settle_ts: datetime) -> KalshiFill:
    row = _fill(
        f"settlement:{ticker}:{side}",
        side=side,
        action="sell",
        count=qty,
        qty_cc=int(Decimal(qty) * 100),
        yes_price="1.0" if side == "yes" else None,
        no_price="1.0" if side == "no" else None,
        delta_cc=delta_cc,
        proceeds=proceeds,
        created_time=settle_ts + timedelta(seconds=1),
        ingestion_source="settlement_rest",
        fill_source="settlement",
    )
    row.market_ticker = ticker
    row.raw_payload = {
        "kind": "settlement",
        "market_ticker": ticker,
        "outcome": outcome,
        "held_side": side,
        "held_contracts": float(Decimal(qty)),
        "payout_dollars": float(Decimal(proceeds)),
        "exchange_revenue_dollars": None,
        "settlement_time": settle_ts.isoformat(),
    }
    return row


def _v5_execution(ticker: str, fill_id: str, *, action: str, delta_cc: int, proceeds: str, ts: datetime) -> KalshiFill:
    row = _fill(
        fill_id,
        side="yes",
        action=action,
        count=str(abs(Decimal(delta_cc)) / Decimal(100)),
        qty_cc=abs(delta_cc),
        yes_price="0.60",
        no_price="0.40",
        delta_cc=delta_cc,
        proceeds=proceeds,
        created_time=ts,
    )
    row.market_ticker = ticker
    # Entry and exit executions are separate venue orders; sharing one order id
    # would correctly look like impossible same-order direction evidence to the
    # canonical coverage classifier.
    row.order_id = f"ord_{fill_id}"
    return row


import pytest


@pytest.mark.asyncio
async def test_v5_settlement_repair_voids_phantom_row_when_residual_flat():
    """Corrected V2 execution direction can prove the account was flat.

    The legacy inverted ledger thought KXDOGE15M-26SEP231500-00 still held
    2 YES at settlement and booked a phantom $2 payout.  After reparse the
    entry/exit pair nets flat, so the synthetic settlement row must be voided
    rather than left as cash.
    """
    ledger = KalshiFillsLedger()
    ticker = "KXDOGE15M-26SEP231500-00"
    settle_ts = datetime(2026, 9, 23, 19, 0, tzinfo=timezone.utc)
    entry = _v5_execution(ticker, "entry", action="sell", delta_cc=-100, proceeds="-0.36", ts=settle_ts - timedelta(minutes=12))
    exit_fill = _v5_execution(ticker, "exit", action="buy", delta_cc=100, proceeds="0.1315", ts=settle_ts - timedelta(minutes=9))
    phantom = _v5_settlement_row(ticker, "yes", qty="2.0", delta_cc=-200, proceeds="2.0", outcome="yes", settle_ts=settle_ts)
    ledger._fills = {f.fill_id: f for f in (entry, exit_fill, phantom)}

    changed = await ledger._repair_settlement_rows_after_canonicalization({ticker})

    assert changed == 1
    assert phantom.proceeds_dollars == Decimal("0")
    assert phantom.canonical_yes_delta_cc == 0
    assert phantom.quantity_cc == 0
    assert phantom.raw_payload["settlement_repair_reason"] == "v5_residual_reconstruction"
    assert f"settlement:{ticker}:no" not in ledger._fills


@pytest.mark.asyncio
async def test_v5_settlement_repair_skips_incomplete_execution_coverage():
    """A quarantined execution row must not cause settlement cash to be
    rewritten from the surviving subset.  Partial execution evidence cannot
    prove residual flatness."""
    ledger = KalshiFillsLedger()
    ticker = "KXETH15M-26SEP231500-00"
    settle_ts = datetime(2026, 9, 23, 19, 0, tzinfo=timezone.utc)
    entry = _v5_execution(
        ticker,
        "entry-untrusted",
        action="sell",
        delta_cc=-100,
        proceeds="-0.40",
        ts=settle_ts - timedelta(minutes=12),
    )
    entry.canonicalization_state = "UNTRUSTED_POST_POSITION"
    entry.unmatched = True
    entry.unmatched_reason = "post_position_mismatch:ledger=-100:venue=500"
    entry.canonical_yes_delta_cc = None
    settlement_row = _v5_settlement_row(
        ticker,
        "yes",
        qty="1.0",
        delta_cc=-100,
        proceeds="1.0",
        outcome="yes",
        settle_ts=settle_ts,
    )
    ledger._fills = {f.fill_id: f for f in (entry, settlement_row)}

    changed = await ledger._repair_settlement_rows_after_canonicalization({ticker})

    assert changed == 0
    assert settlement_row.proceeds_dollars == Decimal("1.0")
    assert settlement_row.quantity_cc == 100
    assert settlement_row.canonical_yes_delta_cc == -100


@pytest.mark.asyncio
async def test_v5_settlement_repair_creates_correct_losing_side_and_voids_wrong_side():
    """BTC-1500 held NO into a YES settlement, not YES into a YES payout.

    The correct losing settlement leg is an explicit numeric zero-cash row
    that zeroes the residual exposure.  The incorrect YES pseudo-row remains
    as forensic evidence but is economically voided.
    """
    ledger = KalshiFillsLedger()
    ticker = "KXBTC15M-26SEP231500-00"
    settle_ts = datetime(2026, 9, 23, 19, 0, tzinfo=timezone.utc)
    entry = _v5_execution(ticker, "entry", action="sell", delta_cc=-100, proceeds="-0.40", ts=settle_ts - timedelta(minutes=12))
    wrong = _v5_settlement_row(ticker, "yes", qty="1.0", delta_cc=-100, proceeds="1.0", outcome="yes", settle_ts=settle_ts)
    ledger._fills = {f.fill_id: f for f in (entry, wrong)}

    changed = await ledger._repair_settlement_rows_after_canonicalization({ticker})

    correct = ledger._fills.get(f"settlement:{ticker}:no")
    assert correct is not None
    assert changed == 2
    assert wrong.proceeds_dollars == Decimal("0")
    assert wrong.canonical_yes_delta_cc == 0
    assert correct.proceeds_dollars == Decimal("0")
    assert correct.canonical_yes_delta_cc == 100
    assert correct.quantity_cc == 100
    assert correct.raw_payload["held_basis"] == "ledger_residual"
