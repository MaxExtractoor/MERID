"""Tests for merid.prediction.directional_regime — post-drawdown controls."""
import dataclasses
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from merid.prediction import directional_regime as dr


@pytest.fixture(autouse=True)
def _conviction_gate_on(monkeypatch):
    # conftest pins the gate off for legacy decision tests; this module owns it.
    monkeypatch.setenv("MERID_CONVICTION_GATE_ENABLED", "1")


class _Slice:
    def __init__(self, r60=None, eligible=True, yes_imb=None, no_imb=None, r30=None, r120=None):
        self.rti_returns = {}
        if r60 is not None:
            self.rti_returns["rti_return_60s"] = r60
        if r30 is not None:
            self.rti_returns["rti_return_30s"] = r30
        if r120 is not None:
            self.rti_returns["rti_return_120s"] = r120
        self.rti_execution_eligible = eligible
        self.book_imbalance_yes = yes_imb
        self.book_imbalance_no = no_imb


class _Snap:
    def __init__(self, slices):
        self.by_asset = slices


def _snap_all(r60):
    return _Snap({a: _Slice(r60) for a in dr._REGIME_ASSETS})


def _snap_map(**kw):
    return _Snap({a: _Slice(kw.get(a)) for a in dr._REGIME_ASSETS})


@pytest.fixture
def regime_state(tmp_path, monkeypatch):
    """Isolated regime-EMA state file per test + clean module cache."""
    p = tmp_path / "regime_state.json"
    monkeypatch.setenv("MERID_DIRECTIONAL_REGIME_STATE_PATH", str(p))
    # These tests predate the 2026-10-16 churn audit which raised the confirm
    # default to 4; the EMA/hysteresis semantics they cover are tick-count
    # agnostic, so pin the legacy cadence.
    monkeypatch.setenv("MERID_REGIME_CONFIRM_TICKS", "2")
    dr._regime_cache = (0.0, {})
    yield str(p)
    dr._regime_cache = (0.0, {})


def _drive(snap, ticks=3, start=1_000_000.0, gap=5.0):
    """Feed ``snap`` for ``ticks`` consecutive observations (EMA/hysteresis)."""
    reg = None
    for i in range(ticks):
        reg = dr.compute_directional_regime(snap, now=start + i * gap)
    return reg


# ---------------------------------------------------------------- regime ----

def test_rally_confirmed_when_breadth_and_btc_positive(regime_state):
    snap = _snap_map(BTC=0.001, ETH=0.002, SOL=0.001, XRP=0.0005, DOGE=-0.001)
    # First aligned observation is only a vote — hysteresis requires the
    # confirm ticks before the label flips.
    assert dr.compute_directional_regime(snap, now=1_000_000.0).label == "NEUTRAL"
    reg = _drive(snap, ticks=1, start=1_000_005.0)
    assert reg.label == "RALLY_CONFIRMED"
    assert reg.breadth60_pos == 4 and reg.breadth60_total == 5
    assert reg.score > dr._regime_confirm_score()
    assert reg.up_ticks == 2


def test_selloff_confirmed_when_breadth_and_btc_negative(regime_state):
    snap = _snap_map(BTC=-0.001, ETH=-0.002, SOL=-0.001, XRP=-0.0005, DOGE=0.001)
    reg = _drive(snap)
    assert reg.label == "SELL_OFF_CONFIRMED"
    assert reg.score < -dr._regime_confirm_score()


def test_neutral_when_breadth_mixed(regime_state):
    snap = _snap_map(BTC=0.001, ETH=0.002, SOL=-0.001, XRP=0.0005, DOGE=-0.001)
    assert _drive(snap).label == "NEUTRAL"


def test_neutral_when_insufficient_breadth(regime_state):
    snap = _snap_map(BTC=0.01, ETH=None, SOL=None, XRP=None, DOGE=None)
    reg = _drive(snap, ticks=2)
    assert reg.label == "NEUTRAL"
    assert reg.reason.startswith("insufficient_rti_breadth")


def test_rally_requires_btc_positive(regime_state):
    snap = _snap_map(BTC=-0.0001, ETH=0.002, SOL=0.001, XRP=0.0005, DOGE=0.001)
    assert _drive(snap).label == "NEUTRAL"


def test_ineligible_rti_excluded_from_breadth(regime_state):
    snap = _Snap({a: _Slice(0.001, eligible=(a != "DOGE")) for a in dr._REGIME_ASSETS})
    reg = _drive(snap)
    assert reg.breadth60_total == 4
    assert reg.label == "RALLY_CONFIRMED"


def test_regime_weakens_before_neutral(regime_state):
    """Confirmed rally decays through WEAKENING rather than snapping off."""
    rally = _snap_map(BTC=0.001, ETH=0.002, SOL=0.001, XRP=0.0005, DOGE=-0.001)
    t = 1_000_000.0
    assert _drive(rally, ticks=3, start=t).label == "RALLY_CONFIRMED"
    # Mixed tape: vote 0 — EMA decays but the label stays directional
    # while score >= weaken threshold.
    mixed = _snap_map(BTC=0.0001, ETH=0.0, SOL=-0.0, XRP=0.0, DOGE=0.0)
    t += 3 * 5.0
    reg1 = dr.compute_directional_regime(mixed, now=t)
    assert reg1.label in ("RALLY_CONFIRMED", "RALLY_WEAKENING")
    # Enough neutral ticks eventually lands NEUTRAL.
    reg = _drive(mixed, ticks=6, start=t + 5.0)
    assert reg.label == "NEUTRAL"


def test_regime_no_whipsaw_on_single_tick(regime_state):
    """One selloff vote after a confirmed rally must not flip the label."""
    rally = _snap_map(BTC=0.001, ETH=0.002, SOL=0.001, XRP=0.0005, DOGE=-0.001)
    t = 1_000_000.0
    assert _drive(rally, ticks=3, start=t).label == "RALLY_CONFIRMED"
    dump = _snap_map(BTC=-0.001, ETH=-0.002, SOL=-0.001, XRP=-0.0005, DOGE=0.001)
    reg = dr.compute_directional_regime(dump, now=t + 5.0)
    assert reg.label != "SELL_OFF_CONFIRMED"


# ------------------------------------------------------------- entry gate ----

def test_no_blocked_in_rally_unless_deep_itm(regime_state):
    reg = _drive(_snap_map(BTC=0.001, ETH=0.002, SOL=0.001, XRP=0.0005, DOGE=-0.001))
    assert dr.regime_entry_block(reg, "no", zscore=-0.1) == "countertrend_no_rally_regime"
    assert dr.regime_entry_block(reg, "no", zscore=-0.9) is None
    assert dr.regime_entry_block(reg, "yes", zscore=0.1) is None


def test_yes_blocked_in_selloff_unless_deep_itm(regime_state):
    reg = _drive(_snap_map(BTC=-0.001, ETH=-0.002, SOL=-0.001, XRP=-0.0005, DOGE=0.001))
    assert dr.regime_entry_block(reg, "yes", zscore=0.2) == "countertrend_yes_selloff_regime"
    assert dr.regime_entry_block(reg, "yes", zscore=0.9) is None
    assert dr.regime_entry_block(reg, "no", zscore=-0.2) is None


def test_neutral_regime_blocks_nothing(regime_state):
    reg = _drive(_snap_all(0.0))
    for side in ("yes", "no"):
        assert dr.regime_entry_block(reg, side, zscore=0.0) is None


def test_weakening_regime_releases_countertrend_block(regime_state):
    """WEAKENING is not a blocking state — only *_CONFIRMED gates the
    countertrend side."""
    rally = _snap_map(BTC=0.001, ETH=0.002, SOL=0.001, XRP=0.0005, DOGE=-0.001)
    t = 1_000_000.0
    _drive(rally, ticks=3, start=t)
    mixed = _snap_map(BTC=0.0001, ETH=0.0, SOL=0.0, XRP=0.0, DOGE=0.0)
    reg = dr.compute_directional_regime(mixed, now=t + 15.0)
    assert reg.label == "RALLY_WEAKENING"
    assert dr.regime_entry_block(reg, "no", zscore=-0.1) is None


def test_none_regime_blocks_nothing():
    assert dr.regime_entry_block(None, "no", zscore=0.0) is None


# ------------------------------------------------------------ conviction ----

def test_conviction_defaults(monkeypatch):
    # Production .env relaxes the per-asset distances (2026-10-xx throughput
    # tuning); pin the code defaults so the test asserts gate semantics.
    for asset in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
        monkeypatch.delenv(f"MERID_CONVICTION_MIN_DIST_{asset}", raising=False)
    assert dr.conviction_min_distance("BTC") == pytest.approx(0.06)
    assert dr.conviction_min_distance("ETH") == pytest.approx(0.06)
    assert dr.conviction_min_distance("SOL") == pytest.approx(0.07)
    assert dr.conviction_min_distance("XRP") == pytest.approx(0.07)
    assert dr.conviction_min_distance("DOGE") == pytest.approx(0.08)


def test_coin_flip_blocked_both_sides(monkeypatch):
    # Pin the code default distance so the assertions hold regardless of
    # operator .env overrides (p=0.561/0.439 sit just inside the 0.06 band).
    monkeypatch.delenv("MERID_CONVICTION_MIN_DIST_BTC", raising=False)
    # BTC NO at p=0.501 — the canonical loss-episode violation.
    assert dr.conviction_block_reason("BTC", 0.501) == "low_conviction"
    assert dr.conviction_block_reason("BTC", 0.499) == "low_conviction"
    assert dr.conviction_block_reason("BTC", 0.561) is None
    assert dr.conviction_block_reason("BTC", 0.439) is None


def test_conviction_none_passes():
    assert dr.conviction_block_reason("BTC", None) is None


def test_conviction_env_override(monkeypatch):
    monkeypatch.setenv("MERID_CONVICTION_MIN_DIST_BTC", "0.10")
    assert dr.conviction_min_distance("BTC") == pytest.approx(0.10)
    assert dr.conviction_block_reason("BTC", 0.58) == "low_conviction"


def test_conviction_gate_disable(monkeypatch):
    monkeypatch.setenv("MERID_CONVICTION_GATE_ENABLED", "0")
    assert dr.conviction_block_reason("BTC", 0.501) is None


# ------------------------------------------------------------- bookflow ----

def test_bookflow_blocks_no_under_yes_pressure(monkeypatch):
    # Production .env relaxes the imbalance block (2026-10-05 throughput
    # tuning); pin the code default so the test asserts gate semantics.
    monkeypatch.delenv("MERID_BOOKFLOW_IMB_BLOCK", raising=False)
    snap = _Snap({"XRP": _Slice(0.001, yes_imb=0.35)})
    assert dr.bookflow_block_reason(snap, "XRP", "no") == "bookflow_yes_pressure"
    assert dr.bookflow_block_reason(snap, "XRP", "yes") is None


def test_bookflow_blocks_yes_under_no_pressure(monkeypatch):
    monkeypatch.delenv("MERID_BOOKFLOW_IMB_BLOCK", raising=False)
    snap = _Snap({"XRP": _Slice(-0.001, no_imb=0.35)})
    assert dr.bookflow_block_reason(snap, "XRP", "yes") == "bookflow_no_pressure"


def test_bookflow_missing_slice_no_block():
    assert dr.bookflow_block_reason(None, "XRP", "no") is None
    assert dr.bookflow_block_reason(_Snap({}), "XRP", "no") is None


# ------------------------------------------------------------ moneyness ----

@pytest.fixture
def moneyness_pinned(monkeypatch):
    """Pin gate defaults so assertions hold regardless of operator .env."""
    monkeypatch.setenv("MERID_MONEYNESS_GATE_ENABLED", "1")
    monkeypatch.setenv("MERID_MONEYNESS_MIN_DIST_BP", "5.0")
    monkeypatch.setenv("MERID_MONEYNESS_MIN_ABS_Z", "0.5")
    monkeypatch.setenv("MERID_MONEYNESS_PRICE_CAPS_ENABLED", "1")
    monkeypatch.setenv("MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS", "75")


def test_coinflip_blocks_pinned_strike(moneyness_pinned):
    # dist ~0 and z ~0 — the canonical 2026-10-07 loss profile.
    assert dr.coin_flip_block_reason(0.0000, 0.01) == "moneyness_coin_flip"
    assert dr.coin_flip_block_reason(-0.0002, -0.13) == "moneyness_coin_flip"


def test_coinflip_z_primary_raw_distance_is_not_all_clear(moneyness_pinned):
    # 2026-12-17 XRP NO@54 loss shape: 6.35bp raw displacement but only
    # |z|=0.19 in high mid-window volatility.  Raw distance alone is noise;
    # the volatility/time-scaled z-score is the clearance test.
    assert dr.coin_flip_block_reason(-0.0006354249404288125, -0.1922324035690445) == "moneyness_coin_flip"
    assert dr.coin_flip_block_reason(0.0006, 0.0) == "moneyness_coin_flip"
    assert dr.coin_flip_block_reason(0.0000, 0.9) is None   # z alone clears
    assert dr.coin_flip_block_reason(-0.0012, -1.4) is None


def test_coinflip_legacy_either_mode_rollback(moneyness_pinned, monkeypatch):
    monkeypatch.setenv("MERID_MONEYNESS_CLEARANCE_MODE", "either")
    assert dr.coin_flip_block_reason(0.0006, 0.0) is None
    assert dr.coin_flip_block_reason(0.0000, 0.9) is None
    assert dr.coin_flip_block_reason(0.0000, 0.1) == "moneyness_coin_flip"


def test_coinflip_missing_measurements_degrade_open(moneyness_pinned):
    assert dr.coin_flip_block_reason(None, None) is None
    assert dr.coin_flip_block_reason(None, 0.1) == "moneyness_coin_flip"
    assert dr.coin_flip_block_reason(None, 0.8) is None
    assert dr.coin_flip_block_reason(0.0010, None) is None


def test_coinflip_env_thresholds(moneyness_pinned, monkeypatch):
    monkeypatch.setenv("MERID_MONEYNESS_MIN_DIST_BP", "10.0")
    assert dr.coin_flip_block_reason(0.0008, 0.0) == "moneyness_coin_flip"
    assert dr.coin_flip_block_reason(0.0012, 0.0) == "moneyness_coin_flip"
    assert dr.coin_flip_block_reason(0.0012, None) is None  # dist fallback when z missing
    monkeypatch.setenv("MERID_MONEYNESS_MIN_ABS_Z", "1.0")
    assert dr.coin_flip_block_reason(0.0012, 0.6) == "moneyness_coin_flip"
    assert dr.coin_flip_block_reason(0.0012, 1.1) is None


def test_coinflip_gate_disabled(monkeypatch):
    monkeypatch.setenv("MERID_MONEYNESS_GATE_ENABLED", "0")
    assert dr.coin_flip_block_reason(0.0, 0.0) is None
    assert dr.entry_price_cap_block_reason(95.0) is None


def test_entry_price_cap(moneyness_pinned):
    assert dr.entry_price_cap_block_reason(50.0) is None
    assert dr.entry_price_cap_block_reason(75.0) is None
    blk = dr.entry_price_cap_block_reason(80.0)
    assert blk and blk.startswith("entry_price_cap_")
    assert dr.entry_price_cap_block_reason(None) is None


def test_entry_price_cap_disabled(moneyness_pinned, monkeypatch):
    monkeypatch.setenv("MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS", "0")
    assert dr.entry_price_cap_block_reason(99.0) is None


# --------------------------------------------------------- side throttle ----

@pytest.fixture
def throttle_path(tmp_path, monkeypatch):
    p = tmp_path / "throttle.json"
    monkeypatch.setenv("MERID_DIRECTIONAL_THROTTLE_PATH", str(p))
    # Pin lane-config knobs: production .env may relax them (2026-10-03
    # throughput audit); these tests assert the code defaults regardless
    # of operator configuration.
    monkeypatch.delenv("MERID_STRIP_CONC_MAX_OPEN_SAME_SIDE", raising=False)
    monkeypatch.delenv("MERID_SIDE_CATASTROPHE_SCOPE", raising=False)
    monkeypatch.delenv("MERID_SIDE_CATASTROPHE_TTL_S", raising=False)
    monkeypatch.delenv("MERID_SIDE_THROTTLE_SUSPEND_COUNT", raising=False)
    monkeypatch.delenv("MERID_SIDE_THROTTLE_SUSPEND_S", raising=False)
    monkeypatch.delenv("MERID_SIDE_THROTTLE_REVIEW_COUNT", raising=False)
    monkeypatch.delenv("MERID_SIDE_THROTTLE_LOSS_WINDOW_S", raising=False)
    monkeypatch.delenv("MERID_SIDE_THROTTLE_CAUTION_S", raising=False)
    monkeypatch.delenv("MERID_SIDE_THROTTLE_CAUTION_EV_CENTS", raising=False)
    dr._throttle_cache = (0.0, {})
    yield str(p)
    dr._throttle_cache = (0.0, {})


def test_two_losses_60m_suspend_side(throttle_path):
    now = 1_000_000.0
    dr.record_side_settlement("no", -50.0, ts=now - 100, decision_id="d1")
    dr.record_side_settlement("no", -30.0, ts=now, decision_id="d2")
    blk = dr.side_throttle_block("no", now=now + 1)
    assert blk and "side_suspended" in blk
    assert "2_consecutive_losses" in blk


def test_win_breaks_streak(throttle_path):
    now = 1_000_000.0
    dr.record_side_settlement("no", -50.0, ts=now - 200, decision_id="d1")
    dr.record_side_settlement("no", +40.0, ts=now - 100, decision_id="d2")
    dr.record_side_settlement("no", -30.0, ts=now, decision_id="d3")
    assert dr.side_throttle_block("no", now=now + 1) is None


def test_other_side_settlement_ignored_for_streak(throttle_path):
    now = 1_000_000.0
    dr.record_side_settlement("no", -50.0, ts=now - 100, decision_id="d1")
    dr.record_side_settlement("yes", -70.0, ts=now - 50, decision_id="d2")
    dr.record_side_settlement("no", -30.0, ts=now, decision_id="d3")
    blk = dr.side_throttle_block("no", now=now + 1)
    assert blk and "2_consecutive_losses" in blk
    # yes side has 1 loss -> not suspended
    assert dr.side_throttle_block("yes", now=now + 1) is None


def test_three_epoch_losses_manual_review(throttle_path):
    # Third consecutive loss is >60m after the first — windowed rule can't
    # fire, but the epoch-wide review tier still must.
    now = 1_000_000.0
    dr.record_side_settlement("no", -10.0, ts=now - 7200, decision_id="d1")
    dr.record_side_settlement("no", -20.0, ts=now - 3700, decision_id="d2")
    dr.record_side_settlement("no", -30.0, ts=now, decision_id="d3")
    blk = dr.side_throttle_block("no", now=now + 1)
    assert blk and "manual_review" in blk


def test_suspension_expires_after_window(throttle_path):
    now = 1_000_000.0
    dr.record_side_settlement("no", -50.0, ts=now - 100, decision_id="d1")
    dr.record_side_settlement("no", -30.0, ts=now, decision_id="d2")
    # 60m suspension from `now` — active at +30m, cleared at +61m.
    assert dr.side_throttle_block("no", now=now + 1800) is not None
    assert dr.side_throttle_block("no", now=now + 3661) is None


def test_epoch_reset_clears_state(throttle_path, monkeypatch):
    dr.record_side_settlement("no", -50.0, ts=1_000_000.0, decision_id="d1")
    dr.record_side_settlement("no", -50.0, ts=1_000_001.0, decision_id="d2")
    monkeypatch.setattr(dr, "POLICY_EPOCH", "next_epoch_test")
    monkeypatch.setenv("MERID_POLICY_EPOCH", "next_epoch_test")
    dr._throttle_cache = (0.0, {})
    assert dr.side_throttle_block("no", now=1_000_002.0) is None


def test_strip_concentration_blocks_open_same_side(throttle_path):
    now = 1_700_000_000.0
    dr.record_strip_entry("no", 5.0, ts=now, decision_id="a")
    blk = dr.strip_concentration_block("no", 9.0, ts=now + 60)
    assert blk == "strip_same_side_open:no"
    # opposite side unaffected
    assert dr.strip_concentration_block("yes", 1.0, ts=now + 60) is None


def test_strip_second_entry_needs_ev_margin(throttle_path, monkeypatch):
    monkeypatch.setenv("MERID_STRIP_CONC_EV_MARGIN_CENTS", "3.0")
    now = 1_700_000_000.0
    dr.record_strip_entry("no", 5.0, ts=now, decision_id="a")
    dr.record_side_settlement("no", +20.0, ts=now + 30, decision_id="a")  # closes 'a'
    assert dr.strip_concentration_block("no", 7.0, ts=now + 60) == "strip_same_side_ev:no"
    assert dr.strip_concentration_block("no", 9.0, ts=now + 60) is None


def test_strip_open_slots_take_any_positive_edge(throttle_path, monkeypatch):
    """2026-10-05 relax: while same-side slots remain, the EV ladder does not
    apply — a weaker candidate may stack beside a stronger open prior."""
    monkeypatch.setenv("MERID_STRIP_CONC_MAX_OPEN_SAME_SIDE", "3")
    monkeypatch.setenv("MERID_STRIP_CONC_EV_MARGIN_CENTS", "3.0")
    now = 1_700_000_000.0
    dr.record_strip_entry("no", 5.0, ts=now, decision_id="a")
    # Prior is still open: a 1c-EV entry below the 8c ladder proceeds (slot 2 of 3).
    assert dr.strip_concentration_block("no", 1.0, ts=now + 60) is None
    # Third open entry also fine — the cap fires only on the fourth.
    dr.record_strip_entry("no", 1.0, ts=now + 61, decision_id="b")
    dr.record_strip_entry("no", 1.0, ts=now + 62, decision_id="c")
    assert dr.strip_concentration_block("no", 50.0, ts=now + 63) == "strip_same_side_open:no"


def test_strip_window_rolls_over(throttle_path):
    now = 1_700_000_000.0
    dr.record_strip_entry("no", 5.0, ts=now, decision_id="a")
    assert dr.strip_concentration_block("no", 1.0, ts=now + 901) is None


def test_strip_entry_released_on_terminal_nonfill(throttle_path, monkeypatch):
    """A resting entry order that dies without fills must free the same-side
    slot — otherwise a cancelled GTC blocks re-entry for the rest of the
    15-minute strip (2026-10-06 audit: strip_entries.open was only cleared by
    settlement, so a dead order suppressed the whole same-side window)."""
    monkeypatch.setenv("MERID_STRIP_CONC_EV_MARGIN_CENTS", "3.0")
    now = 1_700_000_000.0
    dr.record_strip_entry("no", 5.0, ts=now, decision_id="a")
    assert dr.strip_concentration_block("no", 9.0, ts=now + 30) == "strip_same_side_open:no"
    # Order goes terminal with zero fills -> release marks open=False.
    assert dr.release_strip_entry("a", ts=now + 40) is True
    # Slot freed: re-entry now faces only the EV ladder (closed entries), not
    # the open-slot veto.
    assert dr.strip_concentration_block("no", 9.0, ts=now + 45) is None
    assert dr.strip_concentration_block("no", 7.0, ts=now + 45) == "strip_same_side_ev:no"
    # Idempotent: a second release is a no-op, unknown ids return False.
    assert dr.release_strip_entry("a", ts=now + 50) is False
    assert dr.release_strip_entry("never_recorded", ts=now + 50) is False
    assert dr.release_strip_entry(None, ts=now + 50) is False


def test_release_strip_entries_for_ticker_frees_early_full_exit(throttle_path, monkeypatch):
    """A full pre-settlement exit ends market risk and must release correlation budget."""
    monkeypatch.setenv("MERID_STRIP_CONC_EV_MARGIN_CENTS", "3.0")
    now = 1_700_000_000.0
    ticker = "KXBTC15M-EARLY-EXIT"
    dr.record_strip_entry("no", 5.0, ts=now, decision_id="a", ticker=ticker)

    assert dr.strip_concentration_block("no", 9.0, ts=now + 30) == "strip_same_side_open:no"
    assert dr.release_strip_entries_for_ticker(ticker, ts=now + 40) == 1
    assert dr.strip_concentration_block("no", 9.0, ts=now + 45) is None
    assert dr.release_strip_entries_for_ticker(ticker, ts=now + 50) == 0
    assert dr.release_strip_entries_for_ticker(None, ts=now + 50) == 0


def test_release_strip_entry_spans_prior_strip(throttle_path, monkeypatch):
    """An order can straddle a window boundary (submitted 14:59, terminal
    15:01).  Release must find the entry in the PRIOR strip key, not just the
    current one."""
    monkeypatch.setenv("MERID_STRIP_CONC_EV_MARGIN_CENTS", "3.0")
    now = 1_700_000_000.0
    dr.record_strip_entry("no", 5.0, ts=now, decision_id="a")
    # Release evaluated one strip later still clears the old entry's flag.
    assert dr.release_strip_entry("a", ts=now + 901) is True


def test_throttle_disabled_no_blocks(throttle_path, monkeypatch):
    monkeypatch.setenv("MERID_SIDE_THROTTLE_ENABLED", "0")
    dr.record_side_settlement("no", -50.0, ts=1_000_000.0, decision_id="d1")
    dr.record_side_settlement("no", -50.0, ts=1_000_001.0, decision_id="d2")
    assert dr.side_throttle_block("no", now=1_000_002.0) is None


# ------------------------------------------------------- countertrend lane ----

def test_countertrend_lane_cold_start(regime_state, throttle_path, monkeypatch):
    # Pin the floor explicitly: production .env may set
    # MERID_ASR_COUNTERTREND_MIN_MARKOUTS=0 (cold-start deadlock fix), and this
    # test asserts the positive-floor path regardless of operator config.
    monkeypatch.setenv("MERID_ASR_COUNTERTREND_MIN_MARKOUTS", "20")
    reg = _drive(_snap_map(BTC=0.001, ETH=0.002, SOL=0.001, XRP=0.0005, DOGE=-0.001))
    blk = dr.countertrend_lane_block("XRP", "no", reg)
    assert blk and blk.startswith("countertrend_lane_cold_start")


def test_countertrend_lane_neutral_no_block(regime_state, throttle_path):
    reg = _drive(_snap_all(0.0))
    assert dr.countertrend_lane_block("XRP", "no", reg) is None


def test_countertrend_lane_min_markouts_zero_opens(regime_state, throttle_path, monkeypatch):
    """MIN_MARKOUTS=0 opens the cold-start lane even with n=0 samples.

    Markouts only accrue from orders the lane admits, so a positive floor
    can never be satisfied during the regime it gates.  Zero is the
    deadlock-breaking configuration; every other gate still applies.
    """
    monkeypatch.setenv("MERID_ASR_COUNTERTREND_MIN_MARKOUTS", "0")
    reg = _drive(_snap_map(BTC=0.001, ETH=0.002, SOL=0.001, XRP=0.0005, DOGE=-0.001))
    assert reg is not None and reg.label == "RALLY_CONFIRMED"
    assert dr.countertrend_lane_block("XRP", "no", reg) is None

    # A positive floor still gates the symmetric countertrend lane: fresh
    # selloff state -> countertrend YES with zero samples stays cold-start
    # blocked when the env floor is restored.
    monkeypatch.setenv("MERID_ASR_COUNTERTREND_MIN_MARKOUTS", "20")
    if os.path.exists(regime_state):
        os.remove(regime_state)
    dr._regime_cache = (0.0, {})
    reg_sell = _drive(_snap_map(BTC=-0.001, ETH=-0.002, SOL=-0.001, XRP=-0.0005, DOGE=0.001))
    assert reg_sell is not None and reg_sell.label == "SELL_OFF_CONFIRMED"
    blk = dr.countertrend_lane_block("XRP", "yes", reg_sell)
    assert blk and blk.startswith("countertrend_lane_cold_start")


def test_countertrend_lane_deep_itm_exempt(regime_state, throttle_path, monkeypatch):
    """Cold-start sample gate skips the deep-ITM class the regime veto
    already exempts (``regime_entry_block`` |z|>=deep rule); near-money
    countertrend entries still require markout samples."""
    monkeypatch.setenv("MERID_ASR_COUNTERTREND_MIN_MARKOUTS", "20")
    reg = _drive(_snap_map(BTC=0.001, ETH=0.002, SOL=0.001, XRP=0.0005, DOGE=-0.001))
    assert reg is not None and reg.label == "RALLY_CONFIRMED"
    # Deep-ITM NO during a rally (spot far below strike) -> exempt at n=0.
    assert dr.countertrend_lane_block("DOGE", "no", reg, zscore=-0.9) is None
    # Near-money NO still blocked; missing z also blocks (no new info).
    blk = dr.countertrend_lane_block("DOGE", "no", reg, zscore=-0.1)
    assert blk and blk.startswith("countertrend_lane_cold_start")
    blk = dr.countertrend_lane_block("DOGE", "no", reg, zscore=None)
    assert blk and blk.startswith("countertrend_lane_cold_start")
    # Wrong-sign z (deep OTM) is not an exemption.
    blk = dr.countertrend_lane_block("DOGE", "no", reg, zscore=+0.9)
    assert blk and blk.startswith("countertrend_lane_cold_start")
    # Trend-side and non-confirmed labels unaffected by the exemption.
    assert dr.countertrend_lane_block("DOGE", "yes", reg, zscore=+0.9) is None


def test_countertrend_lane_deep_itm_exempt_selloff(regime_state, throttle_path, monkeypatch):
    monkeypatch.setenv("MERID_ASR_COUNTERTREND_MIN_MARKOUTS", "20")
    reg = _drive(_snap_map(BTC=-0.001, ETH=-0.002, SOL=-0.001, XRP=-0.0005, DOGE=0.001))
    assert reg is not None and reg.label == "SELL_OFF_CONFIRMED"
    # Deep-ITM YES during a selloff (spot far above strike) -> exempt at n=0.
    assert dr.countertrend_lane_block("ETH", "yes", reg, zscore=+0.9) is None
    blk = dr.countertrend_lane_block("ETH", "yes", reg, zscore=+0.1)
    assert blk and blk.startswith("countertrend_lane_cold_start")


# ------------------------------------------------- graded lane machine ----

def test_first_loss_caution_not_suspension(throttle_path):
    """One post-release loss -> CAUTION (edge margin), not a block."""
    dr.record_side_settlement("no", -50.0, ts=1_000_000.0, decision_id="d1")
    assert dr.side_throttle_block("no", now=1_000_001.0) is None
    assert dr.side_caution_margin_cents("no", now=1_000_001.0) == pytest.approx(2.0)
    assert dr.side_lane_state("no", now=1_000_001.0) == "CAUTION"
    assert dr.side_caution_margin_cents("yes", now=1_000_001.0) == 0.0


def test_caution_expires_and_win_clears(throttle_path):
    dr.record_side_settlement("no", -50.0, ts=1_000_000.0, decision_id="d1")
    assert dr.side_caution_margin_cents("no", now=1_000_000.0 + 3700.0) == 0.0
    dr.record_side_settlement("no", +10.0, ts=1_000_100.0, decision_id="d2")
    assert dr.side_caution_margin_cents("no", now=1_000_101.0) == 0.0
    assert dr.side_lane_state("no", now=1_000_101.0) == "OPEN"


def test_caution_scoped_to_asset_lane(throttle_path):
    """A SOL NO loss cautions sol:no only — other assets' NO flow is clear."""
    dr.record_side_settlement("no", -50.0, ts=1_000_000.0,
                              decision_id="d1", asset="sol")
    assert dr.side_caution_margin_cents("no", now=1_000_001.0,
                                        asset="sol") == pytest.approx(2.0)
    assert dr.side_lane_state("no", now=1_000_001.0, asset="sol") == "CAUTION"
    # Other lanes see no margin; unattributed reads see no global caution.
    assert dr.side_caution_margin_cents("no", now=1_000_001.0,
                                        asset="eth") == 0.0
    assert dr.side_caution_margin_cents("no", now=1_000_001.0) == 0.0
    assert dr.side_lane_state("no", now=1_000_001.0, asset="eth") == "OPEN"


def test_caution_ttl_one_window(throttle_path, monkeypatch):
    """Caution lasts one 15-min window by default."""
    monkeypatch.delenv("MERID_SIDE_THROTTLE_CAUTION_S", raising=False)
    dr.record_side_settlement("no", -50.0, ts=1_000_000.0,
                              decision_id="d1", asset="sol")
    assert dr.side_caution_margin_cents("no", now=1_000_899.0,
                                        asset="sol") == pytest.approx(2.0)
    assert dr.side_caution_margin_cents("no", now=1_000_901.0,
                                        asset="sol") == 0.0


def test_windowed_suspension_scoped_to_lane(throttle_path):
    """Two consecutive losses on one lane suspend that lane only."""
    now = 1_000_000.0
    dr.record_side_settlement("no", -50.0, ts=now - 100,
                              decision_id="d1", asset="sol")
    dr.record_side_settlement("no", -30.0, ts=now,
                              decision_id="d2", asset="sol")
    blk = dr.side_throttle_block("no", now=now + 1, asset="sol")
    assert blk and "side_suspended" in blk
    assert dr.side_throttle_block("no", now=now + 1, asset="eth") is None
    # Unattributed read sees no whole-side suspension.
    assert dr.side_throttle_block("no", now=now + 1) is None


def test_mixed_asset_losses_do_not_suspend(throttle_path):
    """Losses on different lanes earn their own cautions, not a suspension."""
    now = 1_000_000.0
    dr.record_side_settlement("no", -50.0, ts=now - 100,
                              decision_id="d1", asset="sol")
    dr.record_side_settlement("no", -30.0, ts=now,
                              decision_id="d2", asset="eth")
    assert dr.side_throttle_block("no", now=now + 1, asset="sol") is None
    assert dr.side_throttle_block("no", now=now + 1, asset="eth") is None
    assert dr.side_caution_margin_cents("no", now=now + 1,
                                        asset="sol") == pytest.approx(2.0)
    assert dr.side_caution_margin_cents("no", now=now + 1,
                                        asset="eth") == pytest.approx(2.0)


def test_epoch_review_tier_stays_global(throttle_path):
    """3 consecutive same-side losses across assets = systemic -> global review."""
    now = 1_000_000.0
    dr.record_side_settlement("no", -10.0, ts=now - 7200,
                              decision_id="d1", asset="sol")
    dr.record_side_settlement("no", -20.0, ts=now - 3700,
                              decision_id="d2", asset="eth")
    dr.record_side_settlement("no", -30.0, ts=now,
                              decision_id="d3", asset="btc")
    blk = dr.side_throttle_block("no", now=now + 1, asset="xrp")
    assert blk and "manual_review" in blk


def test_lane_win_clears_only_own_caution(throttle_path):
    now = 1_000_000.0
    dr.record_side_settlement("no", -50.0, ts=now,
                              decision_id="d1", asset="sol")
    dr.record_side_settlement("no", -40.0, ts=now,
                              decision_id="d2", asset="eth")
    dr.record_side_settlement("no", +10.0, ts=now + 30,
                              decision_id="d3", asset="sol")
    assert dr.side_caution_margin_cents("no", now=now + 31,
                                        asset="sol") == 0.0
    assert dr.side_caution_margin_cents("no", now=now + 31,
                                        asset="eth") == pytest.approx(2.0)


def test_release_watermark_restarts_streak(throttle_path):
    """Operator release: pre-release losses no longer count toward tiers."""
    now = 1_000_000.0
    dr.record_side_settlement("no", -50.0, ts=now - 300, decision_id="d1")
    dr.record_side_settlement("no", -40.0, ts=now - 200, decision_id="d2")
    dr.record_side_settlement("no", -30.0, ts=now - 100, decision_id="d3")
    assert "manual_review" in (dr.side_throttle_block("no", now=now) or "")
    dr.release_side("no", ts=now)
    assert dr.side_throttle_block("no", now=now + 1) is None
    # The very next loss is tier-1 CAUTION, not an instant relock.
    dr.record_side_settlement("no", -25.0, ts=now + 10, decision_id="d4")
    assert dr.side_throttle_block("no", now=now + 11) is None
    assert dr.side_caution_margin_cents("no", now=now + 11) > 0.0


def test_record_side_catastrophe_manual_review(throttle_path):
    dr.record_side_catastrophe("yes", "cbp_eth_yes_50_60:post_only_order_became_taker", ts=1_000_000.0)
    blk = dr.side_throttle_block("yes", now=1_000_001.0)
    assert blk and "manual_review" in blk and "catastrophic" in blk
    assert dr.side_lane_state("yes", now=1_000_001.0) == "MANUAL_REVIEW"


# --------------------------------------------------- trend-yes-hi lane ----

def test_trend_yes_hi_disabled_by_default(regime_state, monkeypatch):
    monkeypatch.delenv("MERID_TREND_YES_HI_ENABLED", raising=False)
    reg = _drive(_snap_map(BTC=0.001, ETH=0.002, SOL=0.001, XRP=0.0005, DOGE=-0.001))
    assert dr.trend_yes_hi_enabled() is False
    assert dr.trend_yes_hi_reachable(92.0, 200.0) is False
    assert dr.trend_yes_hi_band_match(92.0) is True
    assert dr.trend_yes_hi_band_match(90.0) is False  # 90c is skewed_high, not the lane
    assert dr.trend_yes_hi_band_match(95.0) is False
    blk = dr.trend_yes_hi_block(
        "BTC", 92.0, 0.96, 4.0, 200.0, reg,
        _Snap({a: _Slice(r60=0.001, r30=0.001, r120=0.001) for a in dr._REGIME_ASSETS}),
    )
    assert blk is None  # inert when disabled


def test_trend_yes_hi_strict_gate(regime_state, throttle_path, monkeypatch):
    monkeypatch.setenv("MERID_TREND_YES_HI_ENABLED", "1")
    monkeypatch.setenv("MERID_TREND_YES_HI_MAX_TTE_S", "300")
    monkeypatch.setenv("MERID_TREND_YES_HI_MIN_TTE_S", "120")
    rally = _snap_map(BTC=0.001, ETH=0.002, SOL=0.001, XRP=0.0005, DOGE=-0.001)
    reg = _drive(rally, ticks=3)
    assert reg.label == "RALLY_CONFIRMED"
    snap = _Snap({a: _Slice(r60=0.001, r30=0.001, r120=0.001) for a in dr._REGIME_ASSETS})
    # Clean pass.
    assert dr.trend_yes_hi_block("BTC", 92.0, 0.95, 3.5, 200.0, reg, snap) is None
    # Each strict condition must veto.
    assert dr.trend_yes_hi_block("BTC", 92.0, 0.93, 3.5, 200.0, reg, snap) == "trend_yes_hi_low_conviction"
    assert dr.trend_yes_hi_block("BTC", 92.0, 0.95, 2.5, 200.0, reg, snap) == "trend_yes_hi_low_ev"
    assert dr.trend_yes_hi_block("BTC", 92.0, 0.95, 3.5, 400.0, reg, snap) == "trend_yes_hi_tte"
    # Missing BTC r120 fails closed.
    snap_no120 = _Snap({a: _Slice(r60=0.001, r30=0.001) for a in dr._REGIME_ASSETS})
    assert dr.trend_yes_hi_block("BTC", 92.0, 0.95, 3.5, 200.0, reg, snap_no120) == "trend_yes_hi_btc_r120"
    # Countertrend regime never admits the lane.
    neutral = _drive(_snap_all(0.0), start=2_000_000.0)
    assert dr.trend_yes_hi_block("BTC", 92.0, 0.95, 3.5, 200.0, neutral, snap) == "trend_yes_hi_regime_not_confirmed"
    # Out-of-window prices fail closed when armed (95-99c never admitted).
    assert dr.trend_yes_hi_block("BTC", 95.0, 0.97, 5.0, 200.0, reg, snap) == "trend_yes_hi_band"
    assert dr.trend_yes_hi_block("BTC", 89.0, 0.97, 5.0, 200.0, reg, snap) == "trend_yes_hi_band"


# --------------------------------------------------- reversal-scalp lane ----
#
# 2026-11-08: the whipsaw signature that vetoes the exhausted trend side is
# the admission signature for the countertrend momentum flip.  The lane is
# bounded (price band / TTE window / EV floor), env-gated OFF by default,
# and measured under decision_lane="reversal_scalp".


def _confirmed_regime(direction, monkeypatch):
    """Drive the regime EMA to a confirmed label."""
    if direction == "selloff":
        snap = _snap_map(BTC=-0.001, ETH=-0.002, SOL=-0.001, XRP=-0.0005, DOGE=0.001)
    else:
        snap = _snap_map(BTC=0.001, ETH=0.002, SOL=0.001, XRP=0.0005, DOGE=-0.001)
    return _drive(snap, ticks=3)


def _synth_regime(label):
    """Directly constructed confirmed regime — the hysteresis state machine
    is covered by the regime tests above; lane tests need the label only."""
    return dr.DirectionalRegime(
        label=label,
        breadth60_pos=4,
        breadth60_total=5,
        btc_r60=-0.001 if label.startswith("SELL") else 0.001,
        asset_r60={},
        ts=0.0,
    )


def test_reversal_scalp_disabled_by_default(regime_state, monkeypatch):
    monkeypatch.delenv("MERID_REVERSAL_SCALP_ENABLED", raising=False)
    assert dr.reversal_scalp_enabled() is False
    reg = _confirmed_regime("selloff", monkeypatch)
    # Match is flag-independent — the disarmed near-miss cohort is still
    # measurable — but the block gate is inert.
    assert dr.reversal_scalp_match("yes", reg, 0.002) is True
    assert dr.reversal_scalp_block(30.0, 5.0, 300.0) is None


def test_reversal_scalp_match_requires_confirmed_and_bounce(regime_state, monkeypatch):
    reg = _confirmed_regime("selloff", monkeypatch)
    assert reg.label == "SELL_OFF_CONFIRMED"
    # Countertrend YES with a >=15bp up-bounce matches; smaller bounces and
    # the trend side do not.
    assert dr.reversal_scalp_match("yes", reg, 0.0020) is True
    assert dr.reversal_scalp_match("yes", reg, 0.0010) is False  # < default 15bp
    assert dr.reversal_scalp_match("yes", reg, -0.0030) is False  # wrong direction
    assert dr.reversal_scalp_match("no", reg, 0.0030) is False   # trend side
    # Mirror: RALLY_CONFIRMED + down-bounce matches NO.  (A confirmed→
    # confirmed flip cannot occur in one tick under hysteresis — covered by
    # test_regime_no_whipsaw_on_single_tick — so build the label directly.)
    reg_r = _synth_regime("RALLY_CONFIRMED")
    assert dr.reversal_scalp_match("no", reg_r, -0.0020) is True
    assert dr.reversal_scalp_match("no", reg_r, -0.0010) is False
    assert dr.reversal_scalp_match("yes", reg_r, -0.0030) is False
    # Non-confirmed labels never match; missing leg degrades to no-match.
    neutral = _drive(_snap_all(0.0), start=2_000_000.0)
    assert dr.reversal_scalp_match("yes", neutral, 0.005) is False
    assert dr.reversal_scalp_match("yes", reg, None) is False
    assert dr.reversal_scalp_match("yes", None, 0.005) is False


def test_reversal_scalp_bounce_threshold_env(regime_state, monkeypatch):
    reg = _confirmed_regime("selloff", monkeypatch)
    monkeypatch.setenv("MERID_REVERSAL_MIN_BOUNCE_BP", "25")
    assert dr.reversal_scalp_match("yes", reg, 0.0020) is False
    assert dr.reversal_scalp_match("yes", reg, 0.0030) is True


def test_reversal_scalp_strict_gate(regime_state, monkeypatch):
    monkeypatch.setenv("MERID_REVERSAL_SCALP_ENABLED", "1")
    monkeypatch.setenv("MERID_REVERSAL_PRICE_LO_CENTS", "5")
    monkeypatch.setenv("MERID_REVERSAL_PRICE_HI_CENTS", "60")
    monkeypatch.setenv("MERID_REVERSAL_MIN_TTE_S", "120")
    monkeypatch.setenv("MERID_REVERSAL_MAX_TTE_S", "600")
    monkeypatch.setenv("MERID_REVERSAL_MIN_EV_CENTS", "1.0")
    # Clean pass inside the bounded domain.
    assert dr.reversal_scalp_block(30.0, 2.5, 300.0) is None
    # Each strict condition vetoes with a named reason.
    blk = dr.reversal_scalp_block(70.0, 2.5, 300.0)
    assert blk and blk.startswith("reversal_scalp_price")
    blk = dr.reversal_scalp_block(2.0, 2.5, 300.0)
    assert blk and blk.startswith("reversal_scalp_price")
    blk = dr.reversal_scalp_block(30.0, 2.5, 60.0)
    assert blk and blk.startswith("reversal_scalp_tte")
    blk = dr.reversal_scalp_block(30.0, 2.5, 700.0)
    assert blk and blk.startswith("reversal_scalp_tte")
    blk = dr.reversal_scalp_block(30.0, 0.5, 300.0)
    assert blk and blk.startswith("reversal_scalp_low_ev")
    blk = dr.reversal_scalp_block(30.0, -4.0, 300.0)
    assert blk and blk.startswith("reversal_scalp_low_ev")


def test_reversal_scalp_missing_inputs_fail_closed(regime_state, monkeypatch):
    """A momentum scalp with unmeasurable cost basis vetoes, not passes."""
    monkeypatch.setenv("MERID_REVERSAL_SCALP_ENABLED", "1")
    blk = dr.reversal_scalp_block(None, 2.5, 300.0)
    assert blk and blk.startswith("reversal_scalp_price")
    blk = dr.reversal_scalp_block(60.0, None, 300.0)
    assert blk and blk.startswith("reversal_scalp_low_ev")
    blk = dr.reversal_scalp_block(60.0, 2.5, None)
    assert blk and blk.startswith("reversal_scalp_tte")


def test_reversal_scalp_bounce_stronger_than_veto_arm(regime_state, monkeypatch):
    """The 10bp trend-guard veto arm may fire on a bounce too weak to admit
    — the scalp admission floor defaults strictly above it so a marginal
    flicker blocks the trend side without opening the flip."""
    monkeypatch.delenv("MERID_REVERSAL_MIN_BOUNCE_BP", raising=False)
    reg = dataclasses.replace(_synth_regime("SELL_OFF_CONFIRMED"), label_age_s=120.0)
    veto_arm = dr._trend_bounce_frac()
    admit_arm = dr._rev_min_bounce_frac()
    assert admit_arm > veto_arm
    # Between the two thresholds: trend side vetoed AND no scalp match.
    mid = (veto_arm + admit_arm) / 2.0
    blk = dr.trendside_entry_block(reg, "no", -1.0, 40.0, mid)
    assert blk and blk.startswith("trend_bounce_detected")
    assert dr.reversal_scalp_match("yes", reg, mid) is False


def test_neutral_tick_preserves_directional_ticks(regime_state):
    """2026-12-14: A neutral tick (instant_dir=0) does not zero out down_ticks or up_ticks."""
    t0 = 1000.0
    dr._update_regime_state(-1, -0.005, t0)
    st = dr._update_regime_state(-1, -0.005, t0 + 2.0)
    assert st["down_ticks"] == 2
    # Flat tick: down_ticks must not be wiped to 0
    st = dr._update_regime_state(0, -0.005, t0 + 4.0)
    assert st["down_ticks"] == 2


def test_confirmed_weakening_flap_preserves_label_age(regime_state):
    """2026-12-14: Flapping between CONFIRMED and WEAKENING in the same direction
    preserves label_since_ts so the 60s persistence timer does not restart from zero."""
    t0 = 1000.0
    # Drive into SELL_OFF_CONFIRMED
    for i in range(5):
        st = dr._update_regime_state(-1, -0.005, t0 + i * 2.0)
    assert st["label"] == "SELL_OFF_CONFIRMED"
    first_since_ts = st["label_since_ts"]
    assert first_since_ts > 0

    # Mild recovery drops it to WEAKENING, label_since_ts preserved
    st = dr._update_regime_state(1, -0.001, t0 + 20.0)
    if st["label"] == "SELL_OFF_WEAKENING":
        assert st["label_since_ts"] == first_since_ts


def test_trendside_entry_block_exempts_maker(monkeypatch):
    """2026-12-14: Resting maker bids are exempt from trend_regime_fresh cooldown."""
    # Price 80c is outside every armed lane band so the 2026-12-18
    # lane-cohort freshness exemption cannot interfere with the maker test.
    monkeypatch.setenv("MERID_REGIME_TREND_FRESH_LANE_EXEMPT", "1")
    reg = dataclasses.replace(_synth_regime("SELL_OFF_CONFIRMED"), label_age_s=10.0)
    # Taker is blocked by fresh regime
    blk_taker = dr.trendside_entry_block(reg, "no", -1.0, 80.0, 0.0, is_maker=False)
    assert blk_taker is not None and blk_taker.startswith("trend_regime_fresh")

    # Resting maker is allowed through
    blk_maker = dr.trendside_entry_block(reg, "no", -1.0, 80.0, 0.0, is_maker=True)
    assert blk_maker is None


def test_trendside_fresh_exempts_lane_band_prices(monkeypatch):
    """2026-12-18: the freshness arm is an unvalidated texture overlay on lane
    cohorts whose edges were measured inclusive of fresh-regime entries, and
    it preferentially removes momentum-aligned entries — lane-band prices are
    exempt; unowned prices keep the arm."""
    monkeypatch.setenv("MERID_REGIME_TREND_FRESH_LANE_EXEMPT", "1")
    # The exemption applies to *armed* lanes only — enable all three.
    monkeypatch.setenv("MERID_CHEAP_NO_LANE_ENABLED", "1")
    monkeypatch.setenv("MERID_DRIFT_LANE_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    reg = dataclasses.replace(_synth_regime("SELL_OFF_CONFIRMED"), label_age_s=10.0)
    # Lane-band prices: cheap_no 37-39, drift 40-74, pinned 91-96 -> exempt
    for px in (38.0, 55.0, 93.0):
        blk = dr.trendside_entry_block(reg, "no", -1.0, px, 0.0, is_maker=False)
        assert blk is None, f"lane-band price {px} should be exempt, got {blk}"
    # Unowned prices still vetoed
    for px in (20.0, 80.0):
        blk = dr.trendside_entry_block(reg, "no", -1.0, px, 0.0, is_maker=False)
        assert blk is not None and blk.startswith("trend_regime_fresh"), (
            f"unowned price {px} should still be vetoed"
        )


def test_trendside_fresh_lane_exempt_rollback(monkeypatch):
    """Rollback MERID_REGIME_TREND_FRESH_LANE_EXEMPT=0 restores the arm for
    lane-band prices."""
    monkeypatch.setenv("MERID_REGIME_TREND_FRESH_LANE_EXEMPT", "0")
    reg = dataclasses.replace(_synth_regime("SELL_OFF_CONFIRMED"), label_age_s=10.0)
    blk = dr.trendside_entry_block(reg, "no", -1.0, 38.0, 0.0, is_maker=False)
    assert blk is not None and blk.startswith("trend_regime_fresh")


def test_trendside_extension_arm_still_binds_lanes(monkeypatch):
    """Arms 2/3 are NOT exempted: extreme extension still vetoes lane-band
    entries paying up for an exhausted move."""
    monkeypatch.setenv("MERID_REGIME_TREND_FRESH_LANE_EXEMPT", "1")
    reg = dataclasses.replace(_synth_regime("SELL_OFF_CONFIRMED"), label_age_s=300.0)
    blk = dr.trendside_entry_block(reg, "no", -5.0, 65.0, 0.0, is_maker=False)
    assert blk is not None and blk.startswith("trend_extreme_extension")
