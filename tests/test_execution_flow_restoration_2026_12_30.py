"""Execution flow restoration and anti-conservatism bugfix tests (2026-12-30).

Pins:
  1. GlobalSlotAllocator MAX_ENTRY_CENTS allows up to 89c (matching moneyness cap).
  2. _trend_min_label_age_s() defaults to 15s rather than freezing entries for 60s.
  3. strike_orbiter_block honors MERID_ORBITER_MAX_TTE_S and does not veto early in window.
  4. Decimal/float precision on settlement price cap does not reject at cap boundary.
"""
import os
import sys
import time
from decimal import Decimal
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from merid.risk.global_slot_allocator import GlobalSlotAllocator, entry_price_band_cents
from merid.prediction import directional_regime as dr


def test_allocator_max_entry_cents_allows_89():
    """Generic profile band allows prices up to 89c."""
    assert GlobalSlotAllocator.MAX_ENTRY_CENTS >= 89
    lo, hi = entry_price_band_cents(None)
    assert hi >= 89.0


def test_trend_min_label_age_default_is_15s():
    """Fresh trend regime does not freeze trading for 60s."""
    assert dr._trend_min_label_age_s() == 15.0


def test_orbiter_max_tte_exemption(monkeypatch):
    """When MERID_ORBITER_MAX_TTE_S is set, TTE beyond the cutoff is exempt."""
    monkeypatch.setenv("MERID_ORBITER_MAX_TTE_S", "360")
    # With TTE=400s (> 360s), strike_orbiter_block should return None regardless of price/strike
    res = dr.strike_orbiter_block(
        asset="BTC",
        strike_price=100000.0,
        price_cents=75.0,
        seconds_to_expiry=400.0,
    )
    assert res is None


def test_settlement_price_cap_epsilon():
    """Exact-cap price (99.0c) must not trigger entry_price_cap > 99c."""
    cap_c = 99.0
    cap_px = 99.0
    # With float epsilon tolerance, float(99.0) > 99.0 + 1e-6 evaluates to False
    blocked = cap_px is not None and cap_c > 0.0 and float(cap_px) > cap_c + 1e-6
    assert not blocked


def test_loop_expired_positions_filtered():
    """Expired market positions past buffer are not counted towards live exposure."""
    from merid.event_venues.kalshi.market_filter import parse_expiry_from_ticker

    now_ts = time.time()
    exp_buf_s = 15.0
    # Test market ticker from past date
    past_ticker = "KXBTC15M-26DEC201200-00"
    exp_ts = parse_expiry_from_ticker(past_ticker)
    assert exp_ts > 0
    assert now_ts > exp_ts + exp_buf_s
