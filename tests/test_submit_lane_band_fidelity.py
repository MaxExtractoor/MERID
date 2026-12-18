"""Lane-band execution fidelity — regression coverage for the 2026-12-18
continuation-fill inversion.

Live evidence (BTC-1415): the cheap_no trigger was valid in-band
(NO 38-39 at YES 61-62, 14:01:57) but YES ripped for ~15s of eval+route
latency and the taker IOC filled at NO 33 — outside the measured 37-39
cohort — because the execution chain treated downward drift as free
price improvement.  Both BTC@33 continuation fills that day settled
worthless while the in-band fills ran the validated cohort economics.

The submit gate now refuses taker fills whose executable ask has drifted
outside the owning lane's validated band — the symmetric completion of
the maker path's bounded-lane floor (2026-10-29), not a new veto layer.
"""

from decimal import Decimal

import pytest

from merid.execution.submit_revalidation import (
    SUBMIT_EDGE_VALID,
    SUBMIT_LANE_BAND_DRIFT,
    AcquisitionBook,
    SubmitRevalidationInput,
    lane_band_execution_fidelity_enabled,
    lane_entry_band_cents,
    revalidate_entry,
)


def _inp(**kw):
    base = dict(
        candidate_id="cid-test",
        held_side="no",
        qty_cc=100,
        proposed_limit_cents=38.0,
        p_held_cents=Decimal("44"),
        prob_est_ts=None,
        book=AcquisitionBook(levels=[(38.0, 500)], book_age_ms=100),
        fee_per_contract_cents=Decimal("1.6"),
        reserves_per_contract_cents=Decimal("0"),
        required_edge_per_contract_cents=Decimal("2.9"),
        market_trading=True,
        post_only=False,
        decision_lane="cheap_no_settle",
    )
    base.update(kw)
    return SubmitRevalidationInput(**base)


@pytest.fixture(autouse=True)
def _band_env(monkeypatch):
    """Pin the lane band + fidelity master independent of ambient .env."""
    monkeypatch.setenv("MERID_CHEAP_NO_PRICE_LO", "37")
    monkeypatch.setenv("MERID_CHEAP_NO_PRICE_HI", "39")
    monkeypatch.setenv("MERID_LANE_BAND_EXECUTION_FIDELITY", "1")
    monkeypatch.setenv("MERID_LANE_BAND_FLOOR_TOLERANCE_C", "1.0")


def test_btc_1415_continuation_fill_is_refused():
    """The exact BTC case: ask drifted to 33 — 4c below the 37-39 band."""
    inp = _inp(book=AcquisitionBook(levels=[(33.0, 500)], book_age_ms=100))
    d = revalidate_entry(inp)
    assert d.outcome == SUBMIT_LANE_BAND_DRIFT
    assert "cheap_no_settle" in d.reason
    assert "33" in d.reason


def test_in_band_fill_proceeds_to_economics():
    """Ask at 38 in-band: no band rejection — economics decide."""
    inp = _inp(book=AcquisitionBook(levels=[(38.0, 500)], book_age_ms=100))
    d = revalidate_entry(inp)
    assert d.outcome != SUBMIT_LANE_BAND_DRIFT
    # economics: max_price = 44 - 1.6 - 0 - 2.9 = 39.5 >= limit 38 -> valid
    assert d.outcome == SUBMIT_EDGE_VALID


def test_floor_tolerance_absorbs_microstructure_noise():
    """36.5 ask with floor 37 and 1c tolerance: within noise, no veto."""
    inp = _inp(book=AcquisitionBook(levels=[(36.5, 500)], book_age_ms=100),
               proposed_limit_cents=37.0)
    d = revalidate_entry(inp)
    assert d.outcome != SUBMIT_LANE_BAND_DRIFT


def test_beyond_tolerance_is_refused():
    """35.9 ask is 1.1c below the floor — beyond tolerance, refused."""
    inp = _inp(book=AcquisitionBook(levels=[(35.9, 500)], book_age_ms=100))
    d = revalidate_entry(inp)
    assert d.outcome == SUBMIT_LANE_BAND_DRIFT


def test_above_band_is_refused():
    """Upward drift out of the cohort is equally out-of-band."""
    inp = _inp(book=AcquisitionBook(levels=[(40.0, 500)], book_age_ms=100),
               proposed_limit_cents=40.0)
    d = revalidate_entry(inp)
    assert d.outcome == SUBMIT_LANE_BAND_DRIFT


def test_unowned_intent_unaffected():
    """No decision_lane -> no band check (generic machinery governs)."""
    inp = _inp(decision_lane=None,
               book=AcquisitionBook(levels=[(33.0, 500)], book_age_ms=100))
    d = revalidate_entry(inp)
    assert d.outcome != SUBMIT_LANE_BAND_DRIFT


def test_unbanded_lane_unaffected():
    """settlement_convergence carries no fixed validated band."""
    inp = _inp(decision_lane="settlement_convergence",
               book=AcquisitionBook(levels=[(33.0, 500)], book_age_ms=100))
    d = revalidate_entry(inp)
    assert d.outcome != SUBMIT_LANE_BAND_DRIFT


def test_maker_path_unaffected(monkeypatch):
    """post_only orders keep the maker path's own band-fidelity machinery
    (the bounded-lane reprice floor, 2026-10-29) — this check is the taker
    completion and must not double-fire on resting orders."""
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_LO", "91")
    monkeypatch.setenv("MERID_PINNED_FAV_MAKER_HI", "96")
    inp = _inp(decision_lane="pinned_fav", post_only=True,
               held_side="yes", proposed_limit_cents=88.0,
               book=AcquisitionBook(levels=[(90.0, 500)], book_age_ms=100))
    d = revalidate_entry(inp)
    assert d.outcome != SUBMIT_LANE_BAND_DRIFT


def test_master_rollback(monkeypatch):
    """MERID_LANE_BAND_EXECUTION_FIDELITY=0 restores legacy behavior."""
    monkeypatch.setenv("MERID_LANE_BAND_EXECUTION_FIDELITY", "0")
    inp = _inp(book=AcquisitionBook(levels=[(33.0, 500)], book_age_ms=100))
    d = revalidate_entry(inp)
    assert d.outcome != SUBMIT_LANE_BAND_DRIFT


def test_band_resolver_lane_coverage(monkeypatch):
    monkeypatch.setenv("MERID_DRIFT_PRICE_LO", "40")
    monkeypatch.setenv("MERID_DRIFT_PRICE_HI", "74")
    assert lane_entry_band_cents("cheap_no_settle", False) == (37.0, 39.0)
    assert lane_entry_band_cents("drift_fav", False) == (40.0, 74.0)
    assert lane_entry_band_cents("settlement_convergence", False) is None
    assert lane_entry_band_cents(None, False) is None


def test_fidelity_enabled_default_and_rollback(monkeypatch):
    monkeypatch.delenv("MERID_LANE_BAND_EXECUTION_FIDELITY", raising=False)
    # ambient .env may set it; explicit values win either way
    monkeypatch.setenv("MERID_LANE_BAND_EXECUTION_FIDELITY", "1")
    assert lane_band_execution_fidelity_enabled() is True
    monkeypatch.setenv("MERID_LANE_BAND_EXECUTION_FIDELITY", "0")
    assert lane_band_execution_fidelity_enabled() is False
