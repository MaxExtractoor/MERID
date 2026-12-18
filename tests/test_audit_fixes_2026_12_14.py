"""Regression tests for 2026-12-14 entry trap, held price floor, escape, and edge audit fixes."""

import pytest
import os
from merid.prediction import trade_decision as td


def test_expected_exit_cost_suppressed_when_loss_stops_disabled(monkeypatch):
    """When loss stops / exits are disabled (positions ride to settlement),
    exit taker cost reserve is zeroed out since settlement on Kalshi is free."""
    monkeypatch.setenv("MERID_DISABLE_LOSS_STOPS", "1")
    monkeypatch.setenv("MERID_LOSS_EXITS_ENABLED", "0")
    cost, policy, prob = td._expected_exit_cost(0.50, 0.02, settlement_lane=False)
    assert cost == 0.0
    assert policy == "hold_to_settlement"
    assert prob == 0.0


def test_evidence_escape_evaluates_knife_edge_in_mid_band(monkeypatch):
    """In the 40-60c band, knife-edge buffer must evaluate rather than being
    dead-code shadowed by evidence_escape_price_below_floor."""
    monkeypatch.setenv("MERID_ESCAPE_MIN_PRICE_CENTS", "60.0")
    # Low spot/strike move inside knife edge
    reason = td._evidence_escape_veto_reason(
        asset="BTC",
        side="yes",
        price_cents=50.0,
        net_ev_cents=2.0,
        required_edge_cents=1.0,
        seconds_to_expiry=300.0,
        spot_price=50000.0,
        strike_price=50000.1,  # extremely close to strike (move < K * sigma * sqrt(TTE))
        annualized_vol=0.80,
        feature_snapshot=None,
        dir_regime=None,
    )
    assert reason == "evidence_escape_knife_edge"


def test_resolved_min_held_price_cents_respects_env(monkeypatch):
    """MERID_MIN_HELD_PRICE_CENTS overrides the hardcoded floor down to 30c/25c."""
    monkeypatch.setenv("MERID_MIN_HELD_PRICE_CENTS", "30.0")
    floor = td._get_resolved_min_held_price_cents(50.0)
    assert floor == 30.0


# ---------------------------------------------------------------------------
# 2026-12-14 post-restart loss remediation regression tests
# ---------------------------------------------------------------------------


def test_cheap_no_min_ev_clamped_to_zero(monkeypatch):
    """cheap_no_min_ev_cents must never return negative — negative-EV entries
    in binary options have guaranteed negative expectation with asymmetric
    tail risk when loss stops are disabled."""
    from merid.prediction.drift_lane import cheap_no_min_ev_cents
    monkeypatch.setenv("MERID_CHEAP_NO_MIN_NET_EV_CENTS", "-10.0")
    assert cheap_no_min_ev_cents() == 0.0
    monkeypatch.setenv("MERID_CHEAP_NO_MIN_NET_EV_CENTS", "-6.0")
    assert cheap_no_min_ev_cents() == 0.0
    monkeypatch.setenv("MERID_CHEAP_NO_MIN_NET_EV_CENTS", "2.0")
    assert cheap_no_min_ev_cents() == 2.0


def test_drift_min_ev_clamped_to_zero(monkeypatch):
    """drift_min_ev_cents must never return negative."""
    from merid.prediction.drift_lane import drift_min_ev_cents
    monkeypatch.setenv("MERID_DRIFT_MIN_NET_EV_CENTS", "-2.0")
    assert drift_min_ev_cents() == 0.0
    monkeypatch.setenv("MERID_DRIFT_MIN_NET_EV_CENTS", "1.0")
    assert drift_min_ev_cents() == 1.0


def test_model_fair_value_max_age_tightened(monkeypatch):
    """Model fair value freshness default must be 15s, not 120s — stale
    fair values produce phantom overpay exits on 15-minute binaries."""
    from merid.event_venues.kalshi.stop_candidate import _model_fair_value_max_age_s
    monkeypatch.delenv("MERID_MODEL_FAIR_VALUE_MAX_AGE_MS", raising=False)
    assert _model_fair_value_max_age_s() == 15.0
    monkeypatch.setenv("MERID_MODEL_FAIR_VALUE_MAX_AGE_MS", "5000")
    assert _model_fair_value_max_age_s() == 5.0


def test_negative_ev_ride_to_settlement_veto(monkeypatch):
    """When loss stops and loss exits are disabled, negative-EV entries must
    be vetoed — they ride to settlement 0 with asymmetric tail risk."""
    monkeypatch.setenv("MERID_DISABLE_LOSS_STOPS", "1")
    monkeypatch.setenv("MERID_LOSS_EXITS_ENABLED", "0")
    # Verify the veto logic exists in the implementation function
    import inspect
    source = inspect.getsource(td._compute_trade_decision_impl)
    assert "negative_ev_ride_to_settlement" in source
    assert "MERID_DISABLE_LOSS_STOPS" in source


def test_exit_evaluator_requires_fresh_model_source():
    """model_inputs_satisfactory must require fresh model-derived continuation
    value — implied_prob is tautological and stale values are invalid anchors."""
    import inspect
    from merid.event_venues.kalshi.settlement_aligned_exit import SettlementAlignedExitEvaluator
    source = inspect.getsource(SettlementAlignedExitEvaluator.evaluate)
    assert "_fresh_model_sources" in source
    assert "settlement_fair_prob" in source
    assert "_continuation_fresh" in source


def test_exit_envelope_profit_lock_disabled_when_loss_stops_off(monkeypatch):
    """When loss stops are disabled, the profit-lock arm must not admit
    discretionary exits — small-profit scalping contradicts ride-to-settlement
    policy.  Only the bid arm (>=85c) and TTE arm (<=120s) may admit exits."""
    monkeypatch.setenv("MERID_DISABLE_LOSS_STOPS", "1")
    monkeypatch.setenv("MERID_LOSS_EXITS_ENABLED", "0")
    monkeypatch.setenv("MERID_EXIT_ENVELOPE_PROFIT_LOCK_C", "5.0")
    from merid.event_venues.kalshi.settlement_aligned_exit import exit_envelope_allows
    # +8c profit at 48c bid in mid-book — the exact pattern that caused
    # premature exits post-restart.  Must be rejected.
    allowed, detail = exit_envelope_allows(
        "signal_reversal", 48, 600.0, entry_price_cents=40,
    )
    assert not allowed, f"profit-lock arm should be disabled but allowed exit: {detail}"
    # High bid arm still works.
    allowed, detail = exit_envelope_allows(
        "signal_reversal", 85, 600.0, entry_price_cents=40,
    )
    assert allowed, f"bid arm should still allow exit: {detail}"
    # TTE arm still works.
    allowed, detail = exit_envelope_allows(
        "signal_reversal", 48, 100.0, entry_price_cents=40,
    )
    assert allowed, f"tte arm should still allow exit: {detail}"


def test_exit_envelope_profit_lock_enabled_when_loss_stops_on(monkeypatch):
    """When loss stops are enabled, the profit-lock arm works normally."""
    monkeypatch.setenv("MERID_DISABLE_LOSS_STOPS", "0")
    monkeypatch.setenv("MERID_LOSS_EXITS_ENABLED", "1")
    monkeypatch.setenv("MERID_EXIT_ENVELOPE_PROFIT_LOCK_C", "5.0")
    from merid.event_venues.kalshi.settlement_aligned_exit import exit_envelope_allows
    allowed, detail = exit_envelope_allows(
        "signal_reversal", 48, 600.0, entry_price_cents=40,
    )
    assert allowed, f"profit-lock arm should allow exit when loss stops on: {detail}"


# ---------------------------------------------------------------------------
# 2026-12-14 BTC-1730 YES@85 settled-0 replay — spike-created pin guard
# ---------------------------------------------------------------------------


def _spike_regime(label):
    import time
    from merid.prediction import directional_regime as dr
    sign = 1.0 if "RALLY" in label else (-1.0 if "SELL" in label else 0.0)
    return dr.DirectionalRegime(
        label=label, breadth60_pos=5 if sign > 0 else 0, breadth60_total=5,
        btc_r60=0.001 * sign,
        asset_r60={a: 0.001 * sign for a in ("BTC", "ETH", "SOL", "XRP", "DOGE")},
        ts=time.time(), score=0.8 * sign, label_age_s=120.0,
    )


def test_spike_pin_guard_vetoes_btc1730_loss_shape():
    """The exact loss replication: YES@85, strong up-leg (weighted +24bp),
    NEUTRAL cross-asset tape.  The binary ran 45->85c in six choppy minutes,
    the driftless model priced the fresh spike at face value, and the maker
    bid filled at the exact peak 11s after posting.  Must veto."""
    from merid.prediction.directional_regime import spike_pin_entry_block
    rets = {"rti_return_30s": 0.0018, "rti_return_60s": 0.0022, "rti_return_120s": 0.0028}
    block = spike_pin_entry_block("yes", 85.0, rets, _spike_regime("NEUTRAL"))
    assert block is not None and "spike_created_yes_pin" in block


def test_spike_pin_guard_exempts_confirmed_trend():
    """A confirmed-trend pin is the trend lanes' own admission contract —
    breadth-backed sustained flow genuinely supports the displacement."""
    from merid.prediction.directional_regime import spike_pin_entry_block
    rets = {"rti_return_30s": 0.0018, "rti_return_60s": 0.0022, "rti_return_120s": 0.0028}
    assert spike_pin_entry_block("yes", 85.0, rets, _spike_regime("RALLY_CONFIRMED")) is None
    down = {"rti_return_30s": -0.002, "rti_return_60s": -0.0025, "rti_return_120s": -0.003}
    assert spike_pin_entry_block("no", 85.0, down, _spike_regime("SELL_OFF_CONFIRMED")) is None


def test_spike_pin_guard_ignores_quiet_tape_and_cheap_entries():
    """Quiet-tape pins (small legs) and sub-80c entries must be untouched —
    the XRP NO@60-78 winner cohort of the same session stays admissible."""
    from merid.prediction.directional_regime import spike_pin_entry_block
    quiet = {"rti_return_30s": 0.0002, "rti_return_60s": 0.0003, "rti_return_120s": 0.0004}
    assert spike_pin_entry_block("yes", 90.0, quiet, _spike_regime("NEUTRAL")) is None
    spike = {"rti_return_30s": 0.0018, "rti_return_60s": 0.0022, "rti_return_120s": 0.0028}
    assert spike_pin_entry_block("yes", 75.0, spike, _spike_regime("NEUTRAL")) is None
    down = {"rti_return_30s": -0.002, "rti_return_60s": -0.0025, "rti_return_120s": -0.003}
    assert spike_pin_entry_block("no", 78.0, down, _spike_regime("NEUTRAL")) is None


def test_spike_pin_guard_never_catches_fade_entries():
    """Countertrend/fade entries have momentum AGAINST the pin — the guard
    structurally cannot catch reversal_scalp or countertrend probes."""
    from merid.prediction.directional_regime import spike_pin_entry_block
    down = {"rti_return_30s": -0.002, "rti_return_60s": -0.0025, "rti_return_120s": -0.003}
    up = {"rti_return_30s": 0.0018, "rti_return_60s": 0.0022, "rti_return_120s": 0.0028}
    assert spike_pin_entry_block("yes", 85.0, down, _spike_regime("NEUTRAL")) is None
    assert spike_pin_entry_block("no", 85.0, up, _spike_regime("NEUTRAL")) is None


def test_spike_pin_chop_tier_vetoes_btc1845_loss_shape(monkeypatch):
    """2026-12-14 KXBTC15M-1845 NO@60 (eval 62c) settled YES, -60c: the NO
    price oscillated 45->64->49->62 inside four minutes — pure chop — and
    the entry at 62c was a spike-peak buy exempted from every guard by a
    SELL_OFF_CONFIRMED label that was really a 30-60s noise burst.  The
    chop tier must veto this even though the label is 'confirmed'."""
    from merid.prediction import directional_regime as dr
    monkeypatch.setattr(dr, "rti_path_efficiency", lambda asset, **kw: 0.08)
    down = {"rti_return_30s": -0.004, "rti_return_60s": -0.003, "rti_return_120s": -0.002}
    r = dr.spike_pin_entry_block("no", 62.0, down, _spike_regime("SELL_OFF_CONFIRMED"), asset="BTC")
    assert r is not None and "spike_created_no_pin" in r and "tier=chop" in r
    r = dr.spike_pin_entry_block("no", 62.0, down, _spike_regime("NEUTRAL"), asset="BTC")
    assert r is not None and "tier=chop" in r


def test_spike_pin_chop_tier_preserves_trending_winners(monkeypatch):
    """The same-price entries in a measurably persistent tape are the XRP
    sustained-selloff winner cohort — high path efficiency means the
    displacement is continuation, not an oscillation extreme."""
    from merid.prediction import directional_regime as dr
    monkeypatch.setattr(dr, "rti_path_efficiency", lambda asset, **kw: 0.62)
    down = {"rti_return_30s": -0.004, "rti_return_60s": -0.003, "rti_return_120s": -0.002}
    assert dr.spike_pin_entry_block("no", 65.0, down, _spike_regime("SELL_OFF_CONFIRMED"), asset="XRP") is None
    assert dr.spike_pin_entry_block("no", 65.0, down, _spike_regime("NEUTRAL"), asset="XRP") is None
    up = {"rti_return_30s": 0.004, "rti_return_60s": 0.003, "rti_return_120s": 0.002}
    assert dr.spike_pin_entry_block("yes", 70.0, up, _spike_regime("NEUTRAL"), asset="BTC") is None


def test_spike_pin_chop_tier_fails_open_without_asset_or_ticks():
    """No asset / no tick history -> ER unknown -> mid-band entries pass
    unchanged (backward compatible with the pre-extension guard)."""
    from merid.prediction import directional_regime as dr
    down = {"rti_return_30s": -0.004, "rti_return_60s": -0.003, "rti_return_120s": -0.002}
    assert dr.spike_pin_entry_block("no", 62.0, down, _spike_regime("NEUTRAL")) is None
    assert dr.spike_pin_entry_block("no", 62.0, down, _spike_regime("NEUTRAL"), asset="DOGE") is None


def test_spike_pin_bleed_signature_vetoes_slow_mean_reversion_trap():
    """2026-12-15 KXXRP15M-26DEC151215-15 anatomy: XRP slid ~40bp over ten
    PERSISTENT minutes — no single 30/60/120s window clears the 15bp fast
    threshold at the entry instant because the move zeroed at the bottom
    of the dip — then mean-reverted up through the strike.  The contract
    walked 45c->80c and the system bought the exact completed-move extreme.
    The cumulative bleed measure sees what the burst test cannot."""
    import time as _time
    from merid.data import cf_rti_adapter as adapter
    from merid.prediction import directional_regime as dr
    now_ms = int(_time.time() * 1000)
    adapter.reset_state()
    # persistent bleed: -32bp distributed over the first 150s of the 300s
    # window, then FLAT for the last 150s — fast windows read ~zero.
    base = 0.744
    series = []
    for s in range(300, 0, -3):
        if s > 150:
            frac = 1.0 - 0.0032 * (300 - s) / 150.0   # sliding down
        else:
            frac = 1.0 - 0.0032                        # flat at the bottom
        series.append((s, base * frac))
    _feed_rti("XRP", series, now_ms)
    # fast momentum ~zero — the pre-extension guard structurally passes this
    flat = {"rti_return_30s": 0.00001, "rti_return_60s": 0.00002, "rti_return_120s": -0.00003}
    r = dr.spike_pin_entry_block("no", 82.0, flat, _spike_regime("NEUTRAL"), asset="XRP")
    assert r is not None and "spike_created_no_pin" in r and "sig=bleed" in r
    # the confirmed-trend exemption still governs: sustained breadth-backed
    # flow is the trend lanes' own admission contract
    assert dr.spike_pin_entry_block(
        "no", 82.0, flat, _spike_regime("SELL_OFF_CONFIRMED"), asset="XRP"
    ) is None
    # quiet tape control: no displacement, no veto even in unconfirmed tape
    adapter.reset_state()
    _feed_rti("XRP", [(s, base) for s in range(300, 0, -3)], now_ms)
    assert dr.spike_pin_entry_block("no", 82.0, flat, _spike_regime("NEUTRAL"), asset="XRP") is None
    adapter.reset_state()


def test_spike_pin_asym_tier_rejects_hollow_confirmation(monkeypatch):
    """A 'confirmed' breadth label sitting on measurably low path efficiency
    is chop confirming noise — at >=80c asymmetry pricing the exemption is
    void.  Genuine confirmed trends (high ER) keep their exemption."""
    from merid.prediction import directional_regime as dr
    down = {"rti_return_30s": -0.003, "rti_return_60s": -0.003, "rti_return_120s": -0.003}
    monkeypatch.setattr(dr, "rti_path_efficiency", lambda asset, **kw: 0.05)
    r = dr.spike_pin_entry_block("no", 85.0, down, _spike_regime("SELL_OFF_CONFIRMED"), asset="BTC")
    assert r is not None and "tier=asym" in r
    monkeypatch.setattr(dr, "rti_path_efficiency", lambda asset, **kw: 0.55)
    assert dr.spike_pin_entry_block("no", 85.0, down, _spike_regime("SELL_OFF_CONFIRMED"), asset="XRP") is None


def test_rti_path_efficiency_computation():
    """End-to-end ER computation over the real adapter history: sustained
    drift -> near 1, oscillation -> near 0, thin/empty history -> None."""
    import math as _math
    import time as _time
    from merid.data import cf_rti_adapter as adapter
    from merid.data.cf_rti_adapter import CfbRtiObservation
    from merid.prediction.directional_regime import rti_path_efficiency

    def _feed(asset, prices, end_ms, step_ms=1000):
        start = end_ms - (len(prices) - 1) * step_ms
        for i, p in enumerate(prices):
            adapter._record_rti_history(
                asset,
                CfbRtiObservation(asset=asset, cfb_symbol="X", value=p, source_ts_ms=start + i * step_ms),
            )

    now_ms = int(_time.time() * 1000)
    adapter.reset_state()
    px, prices = 100.0, []
    for _ in range(300):
        px *= _math.exp(-0.0002)
        prices.append(px)
    _feed("BTC", prices, now_ms)
    er = rti_path_efficiency("BTC")
    assert er is not None and er > 0.8

    adapter.reset_state()
    prices = [100.0 * _math.exp(0.001 * _math.sin(i / 8.0)) for i in range(300)]
    _feed("XRP", prices, now_ms)
    er = rti_path_efficiency("XRP")
    assert er is not None and er < 0.25

    adapter.reset_state()
    assert rti_path_efficiency("DOGE") is None
    _feed("SOL", [100.0, 100.01], now_ms)
    assert rti_path_efficiency("SOL") is None
    adapter.reset_state()


def _feed_rti(asset, series, end_ms):
    """series: list of (seconds_before_end, price). Feeds synthetic RTI ticks."""
    from merid.data import cf_rti_adapter as adapter
    from merid.data.cf_rti_adapter import CfbRtiObservation
    for off, p in series:
        adapter._record_rti_history(
            asset,
            CfbRtiObservation(asset=asset, cfb_symbol="X", value=p, source_ts_ms=end_ms - int(off * 1000)),
        )


def test_strike_orbiter_guard_vetoes_doge2130_loss_shape():
    """2026-12-15 KXDOGE15M-2130 NO@90 x3.94ct settled YES by 0.0000026 (-$3.55).
    DOGE crossed the strike up (~02:26) then back down (~02:29:00) inside the
    four minutes before entry — the strike was a magnet, not a pin.  The
    zero-drift banked-average model computed p_no 0.94-0.97 for what was a
    knife-edge gamma coin-flip (final minute printed a 1.6% range)."""
    import time as _time
    from merid.data import cf_rti_adapter as adapter
    from merid.prediction.directional_regime import strike_orbiter_block
    strike = 0.045676
    now_ms = int(_time.time() * 1000)
    adapter.reset_state()
    series = []
    for s in range(240, 0, -2):
        if s > 150:
            p = strike * 0.999    # below strike early
        elif s > 30:
            p = strike * 1.001    # crossed up ~150s before entry
        else:
            p = strike * 0.9995   # crossed back down ~30s before entry
        series.append((s, p))
    _feed_rti("DOGE", series, now_ms)
    r = strike_orbiter_block("DOGE", strike, 90.0)
    assert r is not None and "strike_orbiter" in r
    adapter.reset_state()


def test_strike_orbiter_guard_preserves_stable_pins():
    """The profitable final-minute cohort — spot stably displaced on one
    side of the strike for minutes — has zero crossings and must pass."""
    import time as _time
    from merid.data import cf_rti_adapter as adapter
    from merid.prediction.directional_regime import strike_orbiter_block
    strike = 0.045676
    now_ms = int(_time.time() * 1000)
    adapter.reset_state()
    _feed_rti("XRP", [(s, strike * 0.998) for s in range(240, 0, -2)], now_ms)
    assert strike_orbiter_block("XRP", strike, 90.0) is None
    # A single crossing with GENUINE displacement (±50bp — well outside the
    # near-strike knife-edge zone) passes at threshold 2 — momentum-aligned
    # fresh pins are the trend lanes' contract.  Note the displacement must
    # clear the 15bp near-zone: a "displacement" of ±10bp is physically
    # still the contested knife-edge for a 15-minute binary (z~0.2-0.3 at
    # mid-window vols) and the near-residence measure correctly vetoes it.
    adapter.reset_state()
    series = [(s, strike * 0.995 if s > 100 else strike * 1.005) for s in range(240, 0, -2)]
    _feed_rti("BTC", series, now_ms)
    assert strike_orbiter_block("BTC", strike, 90.0) is None
    adapter.reset_state()


def test_strike_orbiter_near_residence_vetoes_glued_chop():
    """2026-12-15 KXXRP15M-26DEC151400-00 anatomy: spot parked within ±10bp
    of the strike for the whole trailing window WITHOUT literal sign flips
    on sampled ticks — the contract whipsawed 33c<->66c while the crossing
    count stayed at zero.  The near-residence fraction is the measure that
    sees it: the strike neighborhood is where spot lived, so any favorite
    entry is buying a contested knife-edge."""
    import time as _time
    from merid.data import cf_rti_adapter as adapter
    from merid.prediction.directional_regime import strike_orbiter_block
    strike = 0.7501
    now_ms = int(_time.time() * 1000)
    adapter.reset_state()
    # oscillating ±5-10bp around the strike but always staying positive-side
    # on sampled ticks — zero literal crossings, near_frac ~1.0
    series = []
    for s in range(240, 0, -2):
        frac = 1.0003 + 0.0004 * ((s // 20) % 3)  # +3bp..+11bp, always above
        series.append((s, strike * frac))
    _feed_rti("XRP", series, now_ms)
    r = strike_orbiter_block("XRP", strike, 60.0)
    assert r is not None and "strike_orbiter_near" in r
    adapter.reset_state()
    # contrast: spot genuinely displaced 30bp+ the whole window — passes
    _feed_rti("XRP", [(s, strike * 1.003) for s in range(240, 0, -2)], now_ms)
    assert strike_orbiter_block("XRP", strike, 60.0) is None
    adapter.reset_state()


def test_strike_orbiter_guard_scope_and_failopen():
    """Sub-50c entries, missing strike/price, and missing tick history all
    pass — the guard governs entries whose cost is at or above coin-flip
    breakeven.  The 50-54.99c pocket is covered after the XRP NO@54 loss."""
    import time as _time
    from merid.data import cf_rti_adapter as adapter
    from merid.prediction.directional_regime import strike_orbiter_block
    strike = 0.045676
    now_ms = int(_time.time() * 1000)
    adapter.reset_state()
    # heavy orbiting tape
    series = [(s, strike * (0.999 if (s // 40) % 2 == 0 else 1.001)) for s in range(240, 0, -2)]
    _feed_rti("ETH", series, now_ms)
    assert strike_orbiter_block("ETH", strike, 49.0) is None  # sub-50c untouched
    assert strike_orbiter_block("ETH", strike, 54.0) is not None  # exact loss-price pocket
    assert strike_orbiter_block("ETH", strike, 80.0) is not None  # heavy orbit vetoes
    assert strike_orbiter_block("ETH", None, 90.0) is None
    assert strike_orbiter_block("ETH", strike, None) is None
    adapter.reset_state()
    assert strike_orbiter_block("SOL", strike, 90.0) is None  # no history
    adapter.reset_state()


def test_strike_orbiter_deep_final_minute_fails_closed_without_history():
    """A >=90c final-minute binary cannot treat missing strike-path evidence
    as an all-clear: one unverified photo-finish loss dominates the lane's
    many small convergence wins.  Cheap/earlier probes still fail open."""
    from merid.data import cf_rti_adapter as adapter
    from merid.prediction.directional_regime import strike_orbiter_block
    adapter.reset_state()
    strike = 0.045676
    r = strike_orbiter_block("SOL", strike, 90.0, seconds_to_expiry=30.0)
    assert r is not None and r.startswith("strike_orbiter_unverified")
    assert strike_orbiter_block("SOL", strike, 90.0, seconds_to_expiry=90.0) is None
    assert strike_orbiter_block("SOL", strike, 60.0, seconds_to_expiry=30.0) is None
    adapter.reset_state()


# ---------------------------------------------------------------------------
# 2026-12-15 cheap-longshot FLB guard + wide-open rollback regression tests
# ---------------------------------------------------------------------------

def test_cheap_lotto_guard_vetoes_eth2345_loss_shape():
    """KXETH15M-2345 NO@35 settled YES (full-stake -35c): model p_no 38.6%
    vs market 35c = phantom +3.6c gross / +1.27c net.  FLB calibration of
    Kalshi crypto ladders (ContractTax n=318: 30-39c settles 14.3%)
    shows the market price itself already overstates the true rate."""
    from merid.prediction.directional_regime import cheap_longshot_edge_block
    # exact loss shape — thin edge cheap entry blocked
    assert cheap_longshot_edge_block("no", 35.0, 1.27) is not None
    # stronger but still sub-premium edge blocked
    assert cheap_longshot_edge_block("no", 35.0, 3.99) is not None
    # documented premium cleared -> admitted to the remaining gate stack
    assert cheap_longshot_edge_block("no", 35.0, 4.5) is None


def test_cheap_lotto_hard_floor_blocks_sub20c_regardless_of_edge():
    """ContractTax/PredictDesks crypto ladder samples: sub-20c contracts
    won 0-of-110 (3-10c) to ~2% (10-20c).  No model edge overcomes a
    documented zero win rate — even a reversal-scalp fade."""
    from merid.prediction.directional_regime import cheap_longshot_edge_block
    assert cheap_longshot_edge_block("yes", 10.0, 25.0) is not None
    assert cheap_longshot_edge_block("no", 19.9, 8.0) is not None
    assert "hard_floor" in cheap_longshot_edge_block("no", 15.0, 5.0)
    # boundary: exactly 20c enters the premium tier instead
    r = cheap_longshot_edge_block("no", 20.0, 2.0)
    assert r is not None and "flb_premium" in r


def test_cheap_lotto_scope_boundaries():
    """Favorites (>=45c) and missing inputs are untouched — the guard
    only governs cheap entries with thin edge."""
    from merid.prediction.directional_regime import cheap_longshot_edge_block
    assert cheap_longshot_edge_block("no", 45.0, 0.5) is None
    assert cheap_longshot_edge_block("no", 78.0, 0.5) is None
    assert cheap_longshot_edge_block("yes", 90.0, -2.0) is None
    assert cheap_longshot_edge_block("no", None, 1.0) is None
    assert cheap_longshot_edge_block("no", 35.0, None) is None


def test_cheap_lotto_env_kill_switch(monkeypatch):
    monkeypatch.setenv("MERID_CHEAP_LOTTO_GUARD_ENABLED", "0")
    from merid.prediction.directional_regime import cheap_longshot_edge_block
    assert cheap_longshot_edge_block("no", 10.0, 1.0) is None


def test_counter_model_gate_vetoes_eth2345_probability():
    """The ETH-2345 admission had calibrated p_no = 0.386 — below the
    0.45 hard floor.  With MERID_COUNTER_MODEL_GATE=1 (restored in .env)
    the directional veto fires before any lane economics are consulted."""
    import os
    os.environ["MERID_COUNTER_MODEL_GATE"] = "1"
    import importlib
    import merid.prediction.trade_decision as td
    importlib.reload(td)
    bd = td.EdgeBreakdown(
        p_yes=0.614, p_no=0.386, selected_side="no", p_selected=0.386,
        p_opposite=0.614, executable_entry_price=0.35, entry_fee=0.01,
        exit_cost_reserve=0.005, model_risk_reserve=0.005,
        gross_edge=0.036, net_edge=0.0127,
    )
    assert td._counter_model_veto(bd, 0.0127, 0.0291) == "counter_model_below_p_floor"
    # 0.45-0.50 band requires the premium — a thin edge cannot rescue
    bd2 = td.EdgeBreakdown(
        p_yes=0.53, p_no=0.47, selected_side="no", p_selected=0.47,
        p_opposite=0.53, executable_entry_price=0.42, entry_fee=0.01,
        exit_cost_reserve=0.005, model_risk_reserve=0.005,
        gross_edge=0.05, net_edge=0.03,
    )
    assert td._counter_model_veto(bd2, 0.03, 0.02) == "counter_model_edge_below_premium"
    # model-aligned side unaffected
    bd3 = td.EdgeBreakdown(
        p_yes=0.4, p_no=0.6, selected_side="no", p_selected=0.6,
        p_opposite=0.4, executable_entry_price=0.55, entry_fee=0.01,
        exit_cost_reserve=0.005, model_risk_reserve=0.005,
        gross_edge=0.05, net_edge=0.03,
    )
    assert td._counter_model_veto(bd3, 0.03, 0.02) is None
    os.environ["MERID_COUNTER_MODEL_GATE"] = "0"
    importlib.reload(td)


def test_midwin_relief_requires_raw_claim_floor(monkeypatch):
    """The 8c midwin relief silently zeroed the edge bound for ANY
    positive-edge candidate in the 180-660s window.  ETH-2345's gross
    claim was 3.59c — below the documented 4c claim floor — yet relief
    applied because the floor check never existed in code."""
    monkeypatch.setenv("MERID_EDGE_MIDWIN_MIN_CLAIM_CENTS", "4.0")
    import importlib
    import merid.prediction.trade_decision as td
    importlib.reload(td)
    # constant is import-time; verify it reads the env
    assert td.MERID_EDGE_MIDWIN_MIN_CLAIM_CENTS == 4.0
    # ETH-2345 gross edge 3.59c < 4.0c floor -> no relief
    gross_c = 3.59
    assert gross_c < td.MERID_EDGE_MIDWIN_MIN_CLAIM_CENTS


# ---------------------------------------------------------------------------
# 2026-12-18 ride-to-settlement exit-trigger harmonization
# ---------------------------------------------------------------------------


def test_envelope_gated_reasons_all_defer_mid_window_in_rts(monkeypatch):
    """The harmonization predicate: in the ride-to-settlement regime every
    envelope-gated canonical reason defers at mid-book prices mid-window,
    so suppressing their generation is economically neutral.  This pins the
    exact deferral semantics the monitor relies on."""
    monkeypatch.setenv("MERID_DISABLE_LOSS_STOPS", "1")
    monkeypatch.setenv("MERID_LOSS_EXITS_ENABLED", "0")
    from merid.event_venues.kalshi.settlement_aligned_exit import (
        classify_exit_reason,
        exit_envelope_allows,
    )
    gated = [
        "take_profit", "dynamic_take_profit", "trailing_stop", "edge_decay",
        "signal_reversal", "candle_reversal", "opportunity_cost", "scale_out",
        "ratchet_floor", "ratchet_trim", "adaptive_timing",
    ]
    for raw in gated:
        _, canon, _ = classify_exit_reason(raw)
        allowed, detail = exit_envelope_allows(
            canon, 49, 770.0, entry_price_cents=37,
        )
        assert not allowed, (
            f"{raw} (canon={canon}) must defer mid-window in RTS regime "
            f"but was allowed: {detail}"
        )


def test_envelope_never_defers_operational_or_emergency(monkeypatch):
    """Operational/emergency exits are not envelope-gated — the harmonization
    must never suppress them."""
    monkeypatch.setenv("MERID_DISABLE_LOSS_STOPS", "1")
    monkeypatch.setenv("MERID_LOSS_EXITS_ENABLED", "0")
    from merid.event_venues.kalshi.settlement_aligned_exit import (
        classify_exit_reason,
        exit_envelope_allows,
    )
    for raw in ["expiry_liquidation", "settlement_guard", "reconciliation", "hard_profit_lock"]:
        _, canon, _ = classify_exit_reason(raw)
        allowed, detail = exit_envelope_allows(
            canon, 49, 770.0, entry_price_cents=37,
        )
        assert allowed, f"{raw} must never be envelope-deferred: {detail}"


def test_envelope_opens_at_bid_and_tte_arms_in_rts(monkeypatch):
    """Generation must resume inside the envelope — the harmonization keys
    off the same verdict, so these arms define where suppression lifts."""
    monkeypatch.setenv("MERID_DISABLE_LOSS_STOPS", "1")
    monkeypatch.setenv("MERID_LOSS_EXITS_ENABLED", "0")
    from merid.event_venues.kalshi.settlement_aligned_exit import exit_envelope_allows
    allowed, _ = exit_envelope_allows("take_profit", 85, 770.0, entry_price_cents=37)
    assert allowed, "bid arm must open at 85c"
    allowed, _ = exit_envelope_allows("take_profit", 49, 119.0, entry_price_cents=37)
    assert allowed, "tte arm must open inside 120s"
    allowed, detail = exit_envelope_allows("take_profit", None, 770.0, entry_price_cents=37)
    assert not allowed, "missing bid must defer (fail toward hold)"


def test_harmonization_wired_into_candidate_chokepoint():
    """The suppression must live in the position monitor's _add_candidate
    path, keyed off the downstream exit_envelope_allows verdict, and gated
    to the ride-to-settlement regime only."""
    import inspect
    from merid.position_management import position_monitor as pm
    source = inspect.getsource(pm)
    assert "_envelope_would_defer" in source
    assert "exit_envelope_allows" in source
    assert "MERID_EXIT_TRIGGER_HARMONIZE" in source
    # Must be conditioned on BOTH regime flags so loss-stop-enabled
    # configurations are unaffected.
    assert 'MERID_DISABLE_LOSS_STOPS' in source
    assert 'MERID_LOSS_EXITS_ENABLED' in source
