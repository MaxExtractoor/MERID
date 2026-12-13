"""Fractional-contract regression tests for hedge PnL attribution."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from merid.hedging.config import (
    AssetTakeProfitConfig,
    HedgeConfig,
    TakeProfitConfig,
)
from merid.hedging.pnl_tracker import HedgePnLTracker


def test_fractional_counts_and_pnl_are_preserved():
    tracker = HedgePnLTracker()
    record = tracker.create_record(
        alpha_fill_id="alpha-1",
        alpha_ticker="KXBTC15M-T1",
        alpha_side="yes",
        alpha_entry_price_cents=90,
        alpha_entry_count=0.75,
        hedge_fill_id="hedge-1",
        hedge_ticker="KXBTC15M-T1",
        hedge_side="no",
        hedge_entry_price_cents=10,
        hedge_entry_count=0.75,
        hedge_reason="test_fractional",
    )

    assert record.alpha_entry_count == pytest.approx(0.75)
    assert record.hedge_entry_count == pytest.approx(0.75)
    assert record.alpha_notional_cents == pytest.approx(67.5)
    assert record.hedge_notional_cents == pytest.approx(7.5)

    tracker.record_hedge_exit("hedge-1", exit_price_cents=15, exit_count=0.75)
    assert record.hedge_pnl_cents == pytest.approx(3.75)

    tracker.record_alpha_exit("alpha-1", exit_price_cents=95, exit_count=0.75)
    assert record.alpha_pnl_cents == pytest.approx(3.75)
    assert record.net_pnl_cents == pytest.approx(7.5)


def test_fractional_state_survives_persistence_roundtrip():
    tracker = HedgePnLTracker()
    tracker.create_record(
        alpha_fill_id="alpha-rt",
        alpha_ticker="KXBTC15M-T1",
        alpha_side="yes",
        alpha_entry_price_cents=90,
        alpha_entry_count=0.75,
        hedge_fill_id="hedge-rt",
        hedge_ticker="KXBTC15M-T1",
        hedge_side="no",
        hedge_entry_price_cents=10,
        hedge_entry_count=0.75,
        hedge_reason="test_fractional",
    )

    restored = HedgePnLTracker.from_dict(tracker.to_dict())
    restored_record = restored.get_record_by_alpha_fill("alpha-rt")
    assert restored_record is not None
    assert restored_record.alpha_entry_count == pytest.approx(0.75)
    assert restored_record.hedge_entry_count == pytest.approx(0.75)
    assert restored_record.alpha_notional_cents == pytest.approx(67.5)


def test_tp1_partial_exit_uses_fractional_half_position():
    tracker = HedgePnLTracker()
    tracker.create_record(
        alpha_fill_id="alpha-tp",
        alpha_ticker="KXBTC15M-26DEC112300-30",
        alpha_side="yes",
        alpha_entry_price_cents=50,
        alpha_entry_count=0.75,
        hedge_fill_id="hedge-tp",
        hedge_ticker="KXBTC15M-26DEC112300-30",
        hedge_side="no",
        hedge_entry_price_cents=50,
        hedge_entry_count=0.75,
        hedge_reason="test_fractional",
    )
    cfg = HedgeConfig(
        take_profit=TakeProfitConfig(
            enabled=True,
            levels={"BTC": AssetTakeProfitConfig(tp_1=2.0, tp_2=50.0, stop_loss=1.5)},
        )
    )

    orders = tracker.check_take_profit_levels(cfg, {"BTC": 51})
    assert len(orders) == 1
    assert orders[0]["reason"] == "tp_1"
    assert orders[0]["exit_count"] == pytest.approx(0.37)


def _fill(**overrides):
    values = {
        "fill_id": "hedge-fill-1",
        "related_alpha_fill_id": None,
        "price_cents": 90,
        "count_fp": Decimal("0.75"),
        "hedge_reason": "cross_asset_SOL_to_BTC",
        "market_ticker": "KXSOL15M-T1",
        "canonical_position_side": "yes",
        "side": "yes",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_fills_ledger_hedge_bridge_does_not_truncate_opening_counts():
    from merid.event_venues.kalshi.fills_ledger import KalshiFillsLedger

    ledger = object.__new__(KalshiFillsLedger)
    tracker = Mock()
    ledger._pnl_tracker = tracker
    ledger.get_alpha_fills = lambda limit=100: [
        SimpleNamespace(market_ticker="KXSOL15M-T1", fill_id="alpha-fill-1")
    ]

    await ledger._notify_pnl_tracker_of_hedge_fill(_fill())

    kwargs = tracker.create_record.call_args.kwargs
    assert kwargs["alpha_entry_count"] == pytest.approx(0.75)
    assert kwargs["hedge_entry_count"] == pytest.approx(0.75)


@pytest.mark.asyncio
async def test_fills_ledger_hedge_bridge_does_not_truncate_exit_count():
    from merid.event_venues.kalshi.fills_ledger import KalshiFillsLedger

    ledger = object.__new__(KalshiFillsLedger)
    tracker = Mock()
    ledger._pnl_tracker = tracker

    await ledger._notify_pnl_tracker_of_hedge_fill(
        _fill(related_alpha_fill_id="alpha-fill-1")
    )

    kwargs = tracker.record_hedge_exit.call_args.kwargs
    assert kwargs["exit_count"] == pytest.approx(0.75)


def test_fractional_hedge_exit_count_becomes_canonical_count_fp():
    from merid.hedging.engine import CryptoHedgeEngine, HedgeOrder, HedgeResult

    engine = CryptoHedgeEngine()
    result = HedgeResult(orders=[
        HedgeOrder(
            asset="BTC",
            timeframe="15m",
            side="yes",
            action="sell",
            price_cents=55,
            count=0.37,
            hedge_reason="tp_exit:tp_1",
            target_ticker="KXBTC15M-T1",
            client_tag="tp_exit:test",
        )
    ])

    intents = engine.to_order_intents(result)
    assert len(intents) == 1
    assert intents[0].count == pytest.approx(0.37)
    assert intents[0].count_fp == Decimal("0.37")


def test_no_side_pnl_uses_own_side_price_direction():
    tracker = HedgePnLTracker()
    record = tracker.create_record(
        alpha_fill_id="alpha-no",
        alpha_ticker="KXBTC15M-T1",
        alpha_side="no",
        alpha_entry_price_cents=10,
        alpha_entry_count=0.75,
        hedge_fill_id="hedge-no",
        hedge_ticker="KXBTC15M-T1",
        hedge_side="no",
        hedge_entry_price_cents=10,
        hedge_entry_count=0.75,
        hedge_reason="test_fractional",
    )

    tracker.record_hedge_exit("hedge-no", exit_price_cents=5, exit_count=0.75)
    assert record.hedge_pnl_cents == pytest.approx(-3.75)

    tracker.record_alpha_exit("alpha-no", exit_price_cents=15, exit_count=0.75)
    assert record.alpha_pnl_cents == pytest.approx(3.75)
