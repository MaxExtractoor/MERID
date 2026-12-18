"""Regression tests for the 2026-12-18 scope-probe architecture."""

import json

import pytest

from merid.prediction import scope_probe as sp
from merid.prediction import drift_lane as dl


@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    monkeypatch.setattr(sp, "_STATE_PATH", str(tmp_path / "probe_state.json"))
    monkeypatch.setattr(sp, "_LOG_PATH", str(tmp_path / "probe_log.jsonl"))
    monkeypatch.setattr(sp, "_state", None)
    monkeypatch.setattr(sp, "_state_date", None)
    yield


def test_probe_disabled_by_default(monkeypatch):
    monkeypatch.delenv("MERID_SCOPE_PROBE_ENABLED", raising=False)
    assert not sp.scope_probe_enabled()
    assert not sp.try_probe_admit("pinned", "BTC", "no", 5.0)


def test_probe_requires_ev_floor(monkeypatch):
    monkeypatch.setenv("MERID_SCOPE_PROBE_ENABLED", "1")
    monkeypatch.setenv("MERID_SCOPE_PROBE_MIN_EV_C", "2.0")
    assert not sp.try_probe_admit("pinned", "BTC", "no", 1.5)
    assert not sp.try_probe_admit("pinned", "BTC", "no", None)
    assert sp.try_probe_admit("pinned", "BTC", "no", 2.5)


def test_probe_cell_daily_cap(monkeypatch):
    monkeypatch.setenv("MERID_SCOPE_PROBE_ENABLED", "1")
    monkeypatch.setenv("MERID_SCOPE_PROBE_CELL_DAILY_CAP", "2")
    monkeypatch.setenv("MERID_SCOPE_PROBE_GLOBAL_DAILY_CAP", "100")
    assert sp.try_probe_admit("late_taker", "BTC", "yes", 3.0)
    assert sp.try_probe_admit("late_taker", "BTC", "yes", 3.0)
    assert not sp.try_probe_admit("late_taker", "BTC", "yes", 3.0)
    # different cell unaffected
    assert sp.try_probe_admit("late_taker", "ETH", "yes", 3.0)


def test_probe_global_daily_cap(monkeypatch):
    monkeypatch.setenv("MERID_SCOPE_PROBE_ENABLED", "1")
    monkeypatch.setenv("MERID_SCOPE_PROBE_CELL_DAILY_CAP", "100")
    monkeypatch.setenv("MERID_SCOPE_PROBE_GLOBAL_DAILY_CAP", "2")
    assert sp.try_probe_admit("pinned", "BTC", "no", 3.0)
    assert sp.try_probe_admit("pinned", "ETH", "no", 3.0)
    assert not sp.try_probe_admit("pinned", "SOL", "no", 3.0)


def test_probe_exclude_cells_glob(monkeypatch):
    monkeypatch.setenv("MERID_SCOPE_PROBE_ENABLED", "1")
    monkeypatch.setenv("MERID_SCOPE_PROBE_EXCLUDE_CELLS", "drift|*|yes,pinned|doge|no")
    assert not sp.try_probe_admit("drift", "BTC", "yes", 5.0)
    assert not sp.try_probe_admit("pinned", "DOGE", "no", 5.0)
    assert sp.try_probe_admit("drift", "BTC", "no", 5.0)
    assert sp.try_probe_admit("pinned", "BTC", "no", 5.0)


def test_probe_state_persists(tmp_path, monkeypatch):
    monkeypatch.setenv("MERID_SCOPE_PROBE_ENABLED", "1")
    assert sp.try_probe_admit("pinned", "BTC", "no", 3.0)
    # reset in-memory caches — counts must survive via the state file
    monkeypatch.setattr(sp, "_state", None)
    monkeypatch.setattr(sp, "_state_date", None)
    counts = sp.probe_counts_today()
    assert counts["global"] == 1
    assert counts["cells"].get("pinned|BTC|no") == 1


def test_probe_admission_logged(tmp_path, monkeypatch):
    monkeypatch.setenv("MERID_SCOPE_PROBE_ENABLED", "1")
    sp.try_probe_admit("pinned", "BTC", "no", 3.0, ticker="KXBTC15M-X", price_cents=93.0)
    log_path = str(tmp_path / "probe_log.jsonl")
    with open(log_path) as fh:
        rec = json.loads(fh.readline())
    assert rec["lane"] == "pinned"
    assert rec["ticker"] == "KXBTC15M-X"
    assert rec["price_cents"] == 93.0


# ---------------------------------------------------------------------------
# lane integration: scope-probe admission paths
# ---------------------------------------------------------------------------


def test_late_taker_yes_probe_admits_when_qualified(monkeypatch):
    monkeypatch.setenv("MERID_SCOPE_PROBE_ENABLED", "1")
    monkeypatch.setenv("MERID_LATE_TAKER_SIDES", "no")
    monkeypatch.setenv("MERID_LATE_TAKER_LANE_ENABLED", "1")
    monkeypatch.setenv("MERID_LATE_TAKER_ASSETS", "BTC,ETH,SOL,XRP,DOGE")
    # YES candidate passing every non-scope condition: in band, in TTE,
    # EV >= probe floor, taker (ask) basis.
    res = dl.late_taker_block(
        side="yes",
        side_price_cents=55.0,
        net_ev_cents=3.0,
        tte_seconds=180.0,
        asset="BTC",
        entry_price_basis="ask",
        ticker=None,
    )
    assert res is None, "probe-qualified YES candidate should admit"
    res2 = dl.late_taker_block(
        side="yes",
        side_price_cents=55.0,
        net_ev_cents=1.0,
        tte_seconds=180.0,
        asset="SOL",
        entry_price_basis="ask",
        ticker=None,
    )
    assert res2 == "late_taker_side", f"sub-probe-floor EV must stay scope-blocked, got {res2}"


def test_late_taker_probe_does_not_relax_other_conditions(monkeypatch):
    monkeypatch.setenv("MERID_SCOPE_PROBE_ENABLED", "1")
    monkeypatch.setenv("MERID_LATE_TAKER_SIDES", "no")
    monkeypatch.setenv("MERID_LATE_TAKER_LANE_ENABLED", "1")
    monkeypatch.setenv("MERID_LATE_TAKER_ASSETS", "BTC")
    # out of band — legacy first-failure ordering surfaces the scope reason
    # first; the probe must never admit it either way
    res = dl.late_taker_block(
        side="yes", side_price_cents=70.0, net_ev_cents=5.0,
        tte_seconds=180.0, asset="BTC", entry_price_basis="ask", ticker=None,
    )
    assert res in ("late_taker_side", "late_taker_band")
    assert res != None
    # bid basis — taker-only lane (in-band so the basis check is what fails)
    res = dl.late_taker_block(
        side="yes", side_price_cents=55.0, net_ev_cents=5.0,
        tte_seconds=180.0, asset="BTC", entry_price_basis="bid", ticker=None,
    )
    assert res in ("late_taker_side", "late_taker_basis_not_ask")
    assert res is not None
    # crucially: probe budget must be untouched by non-qualified candidates
    counts = sp.probe_counts_today()
    assert counts["global"] == 0, f"probe budget leaked to non-qualified candidates: {counts}"


def test_probe_off_preserves_scope_blocks(monkeypatch):
    monkeypatch.setenv("MERID_SCOPE_PROBE_ENABLED", "0")
    monkeypatch.setenv("MERID_LATE_TAKER_SIDES", "no")
    monkeypatch.setenv("MERID_LATE_TAKER_LANE_ENABLED", "1")
    res = dl.late_taker_block(
        side="yes", side_price_cents=55.0, net_ev_cents=5.0,
        tte_seconds=180.0, asset="BTC", entry_price_basis="ask", ticker=None,
    )
    assert res == "late_taker_side"


def test_cheap_no_eth_probe_admits_when_qualified(monkeypatch):
    monkeypatch.setenv("MERID_SCOPE_PROBE_ENABLED", "1")
    monkeypatch.setenv("MERID_CHEAP_NO_LANE_ENABLED", "1")
    monkeypatch.setenv("MERID_CHEAP_NO_ASSETS", "BTC,XRP,DOGE,SOL")
    monkeypatch.setenv("MERID_CHEAP_NO_ENTRY_BASIS", "ask")
    res = dl.cheap_no_block(
        side="no",
        side_price_cents=38.0,
        complement_price_cents=62.0,
        net_ev_cents=3.0,
        tte_seconds=700.0,
        p_selected=0.40,
        entry_price_basis="ask",
        ticker=None,
        p_model_raw=0.40,
        asset="ETH",
    )
    assert res is None, "probe-qualified ETH cheap_no candidate should admit"


def test_cheap_no_eth_probe_off_stays_blocked(monkeypatch):
    monkeypatch.setenv("MERID_SCOPE_PROBE_ENABLED", "0")
    monkeypatch.setenv("MERID_CHEAP_NO_LANE_ENABLED", "1")
    monkeypatch.setenv("MERID_CHEAP_NO_ASSETS", "BTC,XRP,DOGE,SOL")
    monkeypatch.setenv("MERID_CHEAP_NO_ENTRY_BASIS", "ask")
    res = dl.cheap_no_block(
        side="no",
        side_price_cents=38.0,
        complement_price_cents=62.0,
        net_ev_cents=3.0,
        tte_seconds=700.0,
        p_selected=0.40,
        entry_price_basis="ask",
        ticker=None,
        p_model_raw=0.40,
        asset="ETH",
    )
    assert res == "cheap_no_asset_scope"


def test_pinned_no_side_probe_admits_when_qualified(monkeypatch):
    monkeypatch.setenv("MERID_SCOPE_PROBE_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_SIDES", "yes")
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_MODE", "0")
    monkeypatch.setenv("MERID_PINNED_FAV_HONOR_MONEYNESS_CAPS", "0")
    from merid.prediction import directional_regime as dr
    res = dr.pinned_fav_block(
        side_price_cents=93.0,
        net_ev_cents=3.0,
        tte_seconds=600.0,
        p_selected=0.95,
        held_side="no",
        asset="BTC",
    )
    assert res is None, "probe-qualified NO-side pin should admit"


def test_pinned_no_side_probe_off_stays_blocked(monkeypatch):
    monkeypatch.setenv("MERID_SCOPE_PROBE_ENABLED", "0")
    monkeypatch.setenv("MERID_PINNED_FAV_ENABLED", "1")
    monkeypatch.setenv("MERID_PINNED_FAV_SIDES", "yes")
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_MODE", "0")
    monkeypatch.setenv("MERID_PINNED_FAV_HONOR_MONEYNESS_CAPS", "0")
    from merid.prediction import directional_regime as dr
    res = dr.pinned_fav_block(
        side_price_cents=93.0,
        net_ev_cents=3.0,
        tte_seconds=600.0,
        p_selected=0.95,
        held_side="no",
        asset="BTC",
    )
    assert res == "pinned_fav_side"
