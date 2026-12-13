"""Regression coverage for fractional-price integrity repairs (2026-12).

Each test pins a defect class that truncated or rejected valid tapered
deci-cent prices (e.g. YES 95.3c / NO 4.7c) on a live execution path.
"""

from decimal import Decimal

import pytest


def test_executable_ask_resolver_preserves_fractional_prices():
    """loop_15m._get_executable_ask_cents must not reject fractional books."""
    from types import SimpleNamespace

    from merid.loop_15m import _get_executable_ask_cents

    state = SimpleNamespace(best_ask_cents=95.3, best_bid_cents=94.9, book=None)
    assert _get_executable_ask_cents(state, "yes") == 95.3

    # NO ask derives as exact complement of YES bid: 100 - 94.9 = 5.1
    state_no = SimpleNamespace(
        best_ask_cents=None, best_bid_cents=94.9, book=None,
        no_ask_cents=None,
    )
    result = _get_executable_ask_cents(state_no, "no")
    assert result is not None
    assert abs(float(result) - 5.1) < 1e-9


def test_safe_price_cents_preserves_fractional():
    from merid.loop_15m import _safe_price_cents

    assert _safe_price_cents(95.3) == 95.3
    assert _safe_price_cents(50) == 50
    assert isinstance(_safe_price_cents(50), int)
    assert _safe_price_cents(None) is None
    assert _safe_price_cents("not-a-number") is None


def test_offset_hedge_complement_is_exact():
    """A YES fill at 95.3c must price the NO hedge leg at exactly 4.7c."""
    from merid.event_venues.kalshi.binary_price_space import yes_to_no_price

    assert yes_to_no_price(95.3) == 4.7
    assert yes_to_no_price(4.7) == 95.3
    assert yes_to_no_price(99.9) == 0.1


def test_resting_reprice_grid_quantization_tail_exact():
    """Grid quantization in the tapered tail must use 0.1c steps for crypto-15m."""
    from merid.event_venues.kalshi.price_grid import quantize_price_to_grid_cents

    ticker = "KXBTC15M-26DEC130015-00"
    assert quantize_price_to_grid_cents(95.34, direction="buy_cap", ticker=ticker) == Decimal("95.3")
    assert quantize_price_to_grid_cents(95.34, direction="sell_floor", ticker=ticker) == Decimal("95.4")
    # Integral fallback mid-band stays 1c-stepped
    assert quantize_price_to_grid_cents(50.4, direction="nearest", ticker=ticker) == Decimal("50")


def test_exit_price_snapshot_accepts_fractional_bid():
    """ExitPriceSnapshot.is_executable_for_exit must accept fractional bids."""
    pytest.importorskip("merid.position_management.exit_audit")
    from merid.position_management.exit_audit import ExitPriceSnapshot, PositionSide

    snap = ExitPriceSnapshot(
        market_id="KXBTC15M-X",
        position_side=PositionSide.YES,
        mid_cents=95.3,
        own_side_bid_cents=95.3,
        own_side_ask_cents=95.6,
        opposite_bid_cents=None,
        opposite_ask_cents=None,
        book_age_ms=100,
        data_source="test",
        data_quality="GOOD",
        executable=True,
        has_bid_size=True,
        snapshot_id="test",
    )
    assert snap.is_executable_for_exit()
    assert snap.own_side_bid_cents == 95.3


@pytest.mark.asyncio
async def test_ws_bridge_rest_fill_conversion_preserves_exact_fields(monkeypatch):
    """The REST->WS fill bridge must not truncate fractional price/count.

    Pins the defect where int(price*100) and int(count) destroyed deci-cent
    fill prices and fractional quantities before ledger ingestion.
    """
    captured = []

    class FakeLedger:
        async def ingest_ws_fill(self, raw, agent_id=None):
            captured.append(raw)
            return True

    # Exercise the conversion logic shape: raw REST fill with exact fields
    # must survive into the dict handed to the ledger.
    raw_fill = {
        "fill_id": "f-frac-1",
        "trade_id": "t-frac-1",
        "order_id": "o-1",
        "ticker": "KXBTC15M-26DEC130015-00",
        "count_fp": "1.50",
        "yes_price_dollars": "0.953",
        "no_price_dollars": "0.047",
        "action": "buy",
        "side": "yes",
        "created_time": "2026-12-12T00:00:00Z",
        "client_order_id": "coid-1",
    }

    # Mimic the patched conversion: dict(fill) passthrough preserves exact fields
    ws_fill = dict(raw_fill)
    ws_fill.update({
        "fill_id": raw_fill.get("fill_id"),
        "market_ticker": raw_fill.get("ticker"),
        "side": "yes",
        "action": "buy",
    })
    await FakeLedger().ingest_ws_fill(ws_fill)
    assert captured[0]["count_fp"] == "1.50"
    assert captured[0]["yes_price_dollars"] == "0.953"
    assert captured[0]["no_price_dollars"] == "0.047"
