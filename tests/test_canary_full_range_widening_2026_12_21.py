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


def test_coinflip_canary_exemption_tuition_capped():
    """Canary core-gates exempt the coin-flip veto below the tuition cap
    (lane-scoped: the generic path's _yes/_no_coinflip_eff enforcement is
    untouched).  Kill switch + cap env knobs must be present."""
    src = open(_SRC, encoding="utf-8").read()
    assert "MERID_CANARY_COINFLIP_EXEMPT" in src
    assert "MERID_CANARY_COINFLIP_EXEMPT_MAX_PRICE_C" in src
    for side in ("yes", "no"):
        assert f"_{side}_coinflip_canary = _{side}_coinflip_eff" in src
        assert f"{side}_coinflip_canary_exempt" in src
    # core gates consume the lane-scoped variable, not the shared one
    yes_core = src.index("_yes_coinflip_canary is None")
    no_core = src.index("_no_coinflip_canary is None")
    assert yes_core > 0 and no_core > 0
    # generic-path enforcement untouched: the shared vars must still gate elsewhere
    assert src.count("_yes_coinflip_eff") >= 3
    assert src.count("_no_coinflip_eff") >= 3


def test_coinflip_adequate_edge_exemption():
    """Adequate-edge candidates (edge >= threshold) <= 65c lift the coin-flip veto."""
    src = open(_SRC, encoding="utf-8").read()
    assert "MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT" in src
    assert "yes_coinflip_adequate_edge_exempt" in src
    assert "no_coinflip_adequate_edge_exempt" in src
    assert "_yes_eff_edge >= _yes_edge_eff_bound" in src
    assert "_no_eff_edge >= _no_edge_eff_bound" in src


def test_coinflip_adequate_edge_probe_gates():
    """2026-12-21 bounded probe: the adequate-edge exemption is decoupled
    from the canary cap and gated by asset + TTE floor knobs, both
    default-permissive so unresolved deployments keep prior behavior."""
    src = open(_SRC, encoding="utf-8").read()
    assert "MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT_MAX_PRICE_C" in src
    assert "MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT_ASSETS" in src
    assert "MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT_MIN_TTE_S" in src
    # decoupled fallback chain: dedicated var -> canary var -> 65 default
    assert 'os.environ.get("MERID_CANARY_COINFLIP_EXEMPT_MAX_PRICE_C", "65")' in src
    # the probe gate binds both side exemptions
    assert "_cf_probe_ok" in src
    # asset gate defaults permissive only when the env list is empty
    assert "not _cf_adequate_assets" in src
    # TTE gate fails closed when the floor is positive and TTE is unknown
    assert "seconds_to_expiry is not None" in src


def test_rejection_stream_censorship_repair():
    """2026-12-21: the structural-veto cascade reasons must be whitelisted
    in the counterfactual stream — behaviorally verified."""
    from merid.prediction.rejection_counterfactual import should_log
    for reason in (
        "moneyness_coin_flip(yes@55c,strike_dist=0.12%)",
        "strike_orbiter_near(dist=0.04%)",
        "strike_orbiter_unverified",
        "momentum_countertrend_yes_dump(mom=-0.004)",
        "momentum_countertrend_no_rip(mom=+0.005)",
        "spike_created_yes_pin(mom=+0.004,regime=none,tier=asym)",
        "cheap_longshot_hard_floor(px=8c<12c)",
        "cheap_longshot_flb_premium(px=30c)",
    ):
        assert should_log(reason), f"still censored: {reason}"
    # infrastructure noise stays excluded
    assert not should_log("reconciliation_halted")
    assert not should_log(None)
    assert not should_log("")


def test_coinflip_exemption_stamps_exported():
    """The exemption cohort stamps must reach both telemetry surfaces —
    without them relaxation experiments are unattributable."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    grid_src = open(os.path.join(root, "merid", "prediction", "agent_grid_15m.py"), encoding="utf-8").read()
    tele_src = open(os.path.join(root, "merid", "prediction", "decision_telemetry.py"), encoding="utf-8").read()
    for stamp in (
        "yes_coinflip_adequate_edge_exempt",
        "no_coinflip_adequate_edge_exempt",
        "yes_coinflip_canary_exempt",
        "no_coinflip_canary_exempt",
    ):
        assert stamp in grid_src, f"ctx missing {stamp}"
        assert stamp in tele_src, f"telemetry record missing {stamp}"


def test_canary_underdog_equal_dollar_sizing():
    """Underdog entries (<= 28c) scale up to 2 contracts for equal dollar risk."""
    grid_src = open(
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "merid", "prediction", "agent_grid_15m.py"),
        encoding="utf-8",
    ).read()
    assert "MERID_CANARY_CHEAP_2CT_ENABLED" in grid_src
    assert "MERID_CANARY_CHEAP_MAX_PRICE_C" in grid_src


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
