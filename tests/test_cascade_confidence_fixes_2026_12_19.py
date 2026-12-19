"""Regression coverage for the 2026-12-19 veto-registration + confidence
threshold plumbing audit.

Two defects, one root pattern:

1. The momentum / spike-pin / orbiter / lotto / late-probe guards bound
   ``yes_qualifies``/``no_qualifies`` but were never registered in the
   terminal reason cascade, the per-side audit telemetry, or the gate
   framework.  Production measured 154 ``no_qualifying_side`` catch-all
   deaths in 6h — a label the code documents as "should be unreachable" —
   95% of them with a framework-clean side.  The guards' true suppression
   rates were invisible.

2. ``_compute_confidence``'s freshness thresholds existed only as
   hardcoded parameter defaults (1000/1500/2000ms) that no caller passed,
   so the production .env widening (5000/5000/3000ms — honored by
   validate_trade_snapshot and the EV gate) was silently a no-op at the
   final confidence gate.  Measured: book_age_ms p90=1269ms in healthy
   flow (the REST-poll cadence floor), exposing 17.7% of all evaluations
   to orderbook_stale at the hardcoded 1000ms line.
"""

import pytest

import merid.prediction.trade_decision as _td
from merid.prediction import directional_regime as _dr
from merid.prediction.trade_decision import _compute_confidence, compute_trade_decision


def _decision(asset: str = "ETH", **over):
    args = dict(
        run_id="cascade_fix",
        decision_id=f"cf_{asset}",
        ticker=f"KX{asset}15M-TEST",
        asset=asset,
        spot_price=100.5,
        strike_price=100.0,
        seconds_to_expiry=600.0,
        yes_bid_cents=40.0,
        yes_ask_cents=42.0,
        no_bid_cents=58.0,
        no_ask_cents=60.0,
        yes_depth_cc=200.0,
        no_depth_cc=200.0,
        fee_per_contract_cents=1.0,
        annualized_vol=0.60,
        model_uncertainty=0.05,
        data_quality="live",
        regime="normal",
        min_required_edge=0.03,
        settlement_reference="cfb_rti_live",
    )
    args.update(over)
    return compute_trade_decision(**args)


# ---------------------------------------------------------------------------
# Cascade registration: each guard, when it is the sole binding veto, must
# own the terminal reason — never the no_qualifying_side catch-all.
# ---------------------------------------------------------------------------

def test_momentum_veto_is_named_not_catchall(monkeypatch):
    monkeypatch.setattr(
        _dr, "momentum_countertrend_block",
        lambda side, rets, asset: (
            "momentum_countertrend_yes_dump(mom=+0.00100)" if side == "yes" else None
        ),
    )
    d = _decision()
    assert d.selected_outcome is None
    # Either the momentum veto owns it, or an economics label does — the
    # one thing it must never be is the catch-all.
    assert d.no_trade_reason != "no_qualifying_side"
    if d.no_trade_reason and "momentum" in d.no_trade_reason:
        assert d.no_trade_reason.startswith("momentum_countertrend")


def test_orbiter_veto_is_named_not_catchall(monkeypatch):
    monkeypatch.setattr(
        _dr, "strike_orbiter_block",
        lambda *a, **k: "strike_orbiter(crossings=3,span=200s,window=240s)",
    )
    d = _decision()
    assert d.selected_outcome is None
    assert d.no_trade_reason != "no_qualifying_side"
    if d.no_trade_reason and "orbiter" in d.no_trade_reason:
        assert d.no_trade_reason.startswith("strike_orbiter")


def test_spike_pin_veto_is_named_not_catchall(monkeypatch):
    monkeypatch.setattr(
        _dr, "spike_pin_entry_block",
        lambda *a, **k: "spike_created_yes_pin(mom=+0.00100,regime=none,tier=high,sig=)",
    )
    d = _decision()
    assert d.selected_outcome is None
    assert d.no_trade_reason != "no_qualifying_side"
    if d.no_trade_reason and "spike" in d.no_trade_reason:
        assert d.no_trade_reason.startswith("spike_created_")


def test_lotto_veto_is_named_not_catchall(monkeypatch):
    monkeypatch.setattr(
        _dr, "cheap_longshot_edge_block",
        lambda *a, **k: "cheap_longshot_hard_floor(px=30c<35c)",
    )
    d = _decision()
    assert d.selected_outcome is None
    assert d.no_trade_reason != "no_qualifying_side"
    if d.no_trade_reason and "longshot" in d.no_trade_reason:
        assert d.no_trade_reason.startswith("cheap_longshot")


def test_late_probe_veto_is_named_not_catchall(monkeypatch):
    monkeypatch.setattr(
        _dr, "late_edge_probe_band_match", lambda px: True,
    )
    monkeypatch.setattr(
        _dr, "late_edge_probe_block",
        lambda *a, **k: "late_edge_probe_low_ev",
    )
    d = _decision()
    assert d.selected_outcome is None
    assert d.no_trade_reason != "no_qualifying_side"


def test_unvetoed_baseline_unchanged(monkeypatch):
    """No injected vetoes: the decision path is unchanged by the cascade
    registration — economics labels still dominate as before."""
    for fn in (
        "momentum_countertrend_block",
        "strike_orbiter_block",
        "spike_pin_entry_block",
        "cheap_longshot_edge_block",
    ):
        monkeypatch.setattr(_dr, fn, lambda *a, **k: None)
    d = _decision()
    # The harness default has no directional regime object — the candidate
    # resolution is whatever the economics produce; the cascade must not
    # fabricate structural labels.
    if d.selected_outcome is None and d.no_trade_reason:
        assert not d.no_trade_reason.startswith(
            ("momentum_countertrend", "strike_orbiter", "spike_created_", "cheap_longshot")
        )


# ---------------------------------------------------------------------------
# Terminal-code canonicalization: the newly named reasons must map to
# STRUCTURAL_RISK_VETO, not collapse into the economics fallback.
# ---------------------------------------------------------------------------

def test_terminal_codes_map_new_structural_families():
    from merid.prediction.terminal_codes import canonical_terminal_code, TerminalCode
    for reason in (
        "momentum_countertrend_yes_dump(mom=+0.00100)",
        "spike_created_no_pin(mom=-0.00100,regime=none,tier=high,sig=)",
        "strike_orbiter(crossings=3,span=200s,window=240s)",
        "strike_orbiter_unverified(insufficient_rti_history)",
        "cheap_longshot_hard_floor(px=30c<35c)",
    ):
        assert canonical_terminal_code(reason, best_ev_cents=5.0) == TerminalCode.STRUCTURAL_RISK_VETO.value, reason


# ---------------------------------------------------------------------------
# Confidence threshold plumbing: unresolved config reproduces the legacy
# hardcoded behavior exactly; a resolved config's widened bounds bind.
# ---------------------------------------------------------------------------

def _conf_kwargs(**over):
    args = dict(
        data_quality="live",
        regime="normal",
        settlement_reference="cfb_rti_live",
        seconds_to_expiry=600.0,
        yes_bid_cents=40.0,
        yes_ask_cents=42.0,
        no_bid_cents=58.0,
        no_ask_cents=60.0,
        yes_depth_cc=200.0,
        no_depth_cc=200.0,
        model_uncertainty=0.05,
        rti_age_ms=200,
    )
    args.update(over)
    return args


def test_confidence_unresolved_config_matches_legacy_defaults():
    """No resolved live config (test harness state): the hardcoded 1000ms
    book-age line binds exactly as before — a 3s-old book is stale."""
    res = _compute_confidence(**_conf_kwargs(quote_age_ms=3000))
    assert res.valid is False
    assert any("orderbook_stale" in r for r in res.reasons)


def test_confidence_resolved_config_widened_bounds_bind(monkeypatch):
    """A resolved live config with the production .env widening (5000ms)
    must govern the gate — a 3s-old book inside the configured bound no
    longer blocks."""
    class _Cfg:
        rti_execution_max_age_ms = 3000
        book_execution_max_age_ms = 5000
        rti_book_skew_ms = 5000

    monkeypatch.setattr(
        "merid.config.live_config.get_resolved_live_config",
        lambda allow_unresolved=False: _Cfg(),
    )
    res = _compute_confidence(**_conf_kwargs(quote_age_ms=3000))
    stale = [r for r in res.reasons if "orderbook_stale" in r]
    assert not stale, res.reasons


def test_confidence_explicit_threshold_still_wins(monkeypatch):
    """An explicit caller-passed threshold overrides the config resolution."""
    class _Cfg:
        rti_execution_max_age_ms = 3000
        book_execution_max_age_ms = 5000
        rti_book_skew_ms = 5000

    monkeypatch.setattr(
        "merid.config.live_config.get_resolved_live_config",
        lambda allow_unresolved=False: _Cfg(),
    )
    res = _compute_confidence(
        **_conf_kwargs(quote_age_ms=3000, book_execution_max_age_ms=1000)
    )
    assert res.valid is False
    assert any("orderbook_stale" in r for r in res.reasons)


def test_confidence_skew_uses_widened_bound(monkeypatch):
    """The skew gate likewise honors the configured widening: a 4s skew
    blocks at legacy 1500ms but not at the configured 5000ms."""
    class _Cfg:
        rti_execution_max_age_ms = 3000
        book_execution_max_age_ms = 5000
        rti_book_skew_ms = 5000

    monkeypatch.setattr(
        "merid.config.live_config.get_resolved_live_config",
        lambda allow_unresolved=False: _Cfg(),
    )
    # rti fresh at 200ms, book 4.2s old: skew 4000ms, book within 5000 bound
    res = _compute_confidence(**_conf_kwargs(quote_age_ms=4200, rti_age_ms=200))
    skew = [r for r in res.reasons if "skew" in r]
    assert not skew, res.reasons
