"""Canary full-range widening regression tests (2026-12-21, operator directive).

The canary measurement probe now spans the full 1-99c executable range with
daily cap 480 (96 windows x 5 assets).  Pins:
  1. the lane-band map covers canary lanes at (1, 99) — the entry every
     downstream enforcement layer (allocator, order_gate, router, client,
     agent_grid canonical collar) resolves through,
  2. the canary evaluation window test carries no price-floor pre-filter,
  3. the held-price floor veto exempts canary lanes with a kill switch,
  4. other lanes and the non-canary floor are unchanged.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from merid.risk.global_slot_allocator import _lane_entry_band_cents

_SRC = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "merid", "prediction", "trade_decision.py",
)


def test_canary_lanes_band_is_full_range():
    for lane in ("canary_taker", "canary_maker"):
        assert _lane_entry_band_cents(lane) == (1, 99)


def test_other_lanes_band_unchanged():
    assert _lane_entry_band_cents("marginal_band") is not None
    assert _lane_entry_band_cents(None) is None
    assert _lane_entry_band_cents("nonexistent_lane") is None


def test_evaluation_window_has_no_price_floor():
    src = open(_SRC, encoding="utf-8").read()
    start = src.index("_centry_px_c = _dollar_price_to_decimal_cents")
    end = src.index("_core_gates_ok", start)
    window = src[start:end]
    assert "_centry_px_c >= MERID_MIN_HELD_PRICE_CENTS" not in window
    assert "MERID_CANARY_MIN_EDGE <= _ce < _cb" in window


def test_held_floor_veto_exempts_canary_lanes():
    src = open(_SRC, encoding="utf-8").read()
    exempt_idx = src.index("_canary_held_floor_exempt")
    veto_idx = src.index("held_entry_price_below_floor")
    assert exempt_idx < veto_idx
    region = src[exempt_idx:veto_idx]
    assert "canary_taker" in region and "canary_maker" in region
    assert "MERID_CANARY_HELD_FLOOR_EXEMPT" in region
    cond_start = src.index("if (\n            held_price < min_held_price_dollars", exempt_idx)
    cond = src[cond_start:src.index("):", cond_start)]
    assert "not _canary_held_floor_exempt" in cond
    # EPC exemption untouched — non-canary floor composition unchanged
    assert "not _epc_held_floor_exempt" in cond


def test_canary_lane_floor_propagation_stamp():
    """The canary admission must stamp _effective_required_source with the
    lane_floor: prefix — the generic propagation at decision build keys on
    it; without it the intent carries the full dynamic threshold and the
    router rejects marginal canary orders as edge_pct_too_low (observed
    live: ETH YES@90c at edge_pct=0.0072, minutes after the widening)."""
    src = open(_SRC, encoding="utf-8").read()
    sel_start = src.index("elif _canary_side is not None:")
    sel_end = src.index("else:\n        # No side qualifies", sel_start)
    sel = src[sel_start:sel_end]
    assert "effective_required_edge_cents" in sel
    assert "effective_required_source" in sel
    assert "lane_floor:" in sel


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in fns:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"FAIL {fn.__name__}: {exc}")
    sys.exit(1 if failed else 0)
