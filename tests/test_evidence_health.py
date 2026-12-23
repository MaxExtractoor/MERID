"""Tiered evidence-artifact health (FRESH / DEGRADED / STALE / UNUSABLE)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

import merid.prediction.trade_decision as _td
from merid.prediction import evidence_health as eh
from merid.prediction import evidence_policy
from merid.prediction.threshold_cells import SOFT_EVIDENCE_CODES
from merid.prediction.trade_decision import _clear_live_evidence_cache

NOW = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    for k in (
        "MERID_EVIDENCE_OPERATOR_OVERRIDE_UNTIL",
        "MERID_EVIDENCE_DEGRADED_AFTER_S",
        "MERID_EVIDENCE_STALE_AFTER_S",
        "MERID_EVIDENCE_UNUSABLE_AFTER_S",
        "MERID_EVIDENCE_DEGRADED_MAX_CONTRACTS",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("MERID_LIVE_EVIDENCE_EXPORT", "1")
    eh._reset_for_tests()
    yield
    eh._reset_for_tests()


def _art(age_s: float) -> dict:
    return {"generated_at": NOW - age_s, "cells": {"7": {}}}


@pytest.mark.parametrize(
    "age_s,state,action",
    [
        (60, eh.FRESH, "allow"),
        (900, eh.FRESH, "allow"),
        (1800, eh.DEGRADED, "downsize"),
        (7200, eh.STALE, "fallback"),
        (8 * 3600, eh.UNUSABLE, "block"),
    ],
)
def test_age_tiers(age_s, state, action):
    h = eh.assess(_art(age_s), now=NOW)
    assert h.state == state
    assert h.decision_action == action
    assert h.age_s == pytest.approx(age_s)


def test_missing_or_corrupt_artifact_is_unusable():
    h = eh.assess({"artifact_missing": True, "generated_at": 0.0}, now=NOW)
    assert h.state == eh.UNUSABLE
    assert h.artifact_parse_ok is False
    assert h.age_s is None


def test_age_falls_back_to_mtime_without_generated_at():
    h = eh.assess({"cells": {}}, artifact_mtime=NOW - 1800, now=NOW)
    assert h.state == eh.DEGRADED


def test_degraded_controls(monkeypatch):
    # Pin the degraded cap so the assertion does not depend on the ambient
    # default (raised to 11 with the 2026-11-14 contract policy).
    monkeypatch.setenv("MERID_EVIDENCE_DEGRADED_MAX_CONTRACTS", "4")
    monkeypatch.setenv("MERID_EVIDENCE_DEGRADED_MARGIN_C", "1.0")
    # Per-tier static properties are verified through boot pass-through
    # assessments (first assessment emits the raw state immediately);
    # intra-process transition dynamics — including the 2026-12-22 demotion
    # hysteresis — are covered by the dedicated sticky-tier tests below.
    fresh = eh.assess(_art(60), now=NOW)
    eh._reset_for_tests()
    deg = eh.assess(_art(1800), now=NOW)
    eh._reset_for_tests()
    stale = eh.assess(_art(7200), now=NOW)
    assert fresh.max_contracts is None and fresh.margin_uplift_frac == 0.0
    assert deg.max_contracts == 4
    assert deg.margin_uplift_frac == pytest.approx(0.01)
    assert deg.score_cells and fresh.score_cells
    assert not stale.score_cells and stale.max_contracts == 1


def test_demotion_requires_sustained_breach(monkeypatch):
    """2026-12-22 anti-flap: a raw state worse than the emitted tier is held
    back until the breach persists for demote_after_s — one rebuild-sawtooth
    crossing must not downsize entries."""
    monkeypatch.setenv("MERID_EVIDENCE_DEMOTE_AFTER_S", "240")
    monkeypatch.delenv("MERID_EVIDENCE_PROMOTE_AFTER_S", raising=False)
    assert eh.assess(_art(60), now=NOW).state == eh.FRESH  # boot pass-through
    # Breach begins: raw is DEGRADED but the emitted tier holds FRESH.
    assert eh.assess(_art(1000), now=NOW + 100).state == eh.FRESH
    assert eh.assess(_art(1100), now=NOW + 200).state == eh.FRESH
    # Breach sustained past 240s: demotion lands.
    assert eh.assess(_art(1200), now=NOW + 400).state == eh.DEGRADED


def test_demotion_clock_cancels_on_recovery(monkeypatch):
    """A brief excursion that heals before demote_after_s never demotes —
    the rebuild-landed recovery path."""
    monkeypatch.setenv("MERID_EVIDENCE_DEMOTE_AFTER_S", "240")
    assert eh.assess(_art(60), now=NOW).state == eh.FRESH
    assert eh.assess(_art(1000), now=NOW + 100).state == eh.FRESH
    # Artifact rebuilt: raw returns to FRESH before the breach matures.
    assert eh.assess(_art(200), now=NOW + 150).state == eh.FRESH
    # A later breach restarts the clock from zero.
    assert eh.assess(_art(1000), now=NOW + 300).state == eh.FRESH
    assert eh.assess(_art(1000), now=NOW + 400).state == eh.FRESH
    assert eh.assess(_art(1000), now=NOW + 600).state == eh.DEGRADED


def test_promotion_still_requires_sustained_health(monkeypatch):
    """The promotion side is unchanged: one lucky rebuild does not restore
    full trust."""
    monkeypatch.setenv("MERID_EVIDENCE_DEMOTE_AFTER_S", "240")
    monkeypatch.setenv("MERID_EVIDENCE_PROMOTE_AFTER_S", "600")
    eh._reset_for_tests()
    assert eh.assess(_art(7200), now=NOW).state == eh.STALE  # boot pass-through
    # Raw heals to FRESH but promotion holds at STALE.
    assert eh.assess(_art(100), now=NOW + 100).state == eh.STALE
    assert eh.assess(_art(100), now=NOW + 500).state == eh.STALE
    assert eh.assess(_art(100), now=NOW + 700).state == eh.FRESH


def test_operator_override_holds_unusable_at_stale_until_expiry(monkeypatch):
    monkeypatch.setenv("MERID_LIVE_EVIDENCE_EXPORT", "0")
    monkeypatch.setenv("MERID_EVIDENCE_OPERATOR_OVERRIDE_UNTIL", str(NOW + 3600))
    h = eh.assess(_art(8 * 3600), now=NOW)
    assert h.state == eh.STALE
    assert h.age_state == eh.UNUSABLE
    assert h.mode == "DISABLED_OPERATOR_OVERRIDE"
    expired = eh.assess(_art(8 * 3600), now=NOW + 7200)
    assert expired.state == eh.UNUSABLE
    assert expired.mode == "EXPORT_DISABLED"


def test_override_never_upgrades_a_better_state(monkeypatch):
    monkeypatch.setenv("MERID_EVIDENCE_OPERATOR_OVERRIDE_UNTIL", str(NOW + 3600))
    assert eh.assess(_art(60), now=NOW).state == eh.FRESH


def test_override_iso_requires_timezone(monkeypatch):
    monkeypatch.setenv("MERID_EVIDENCE_OPERATOR_OVERRIDE_UNTIL", "2030-01-01T00:00:00")
    assert eh.override_until() is None
    monkeypatch.setenv("MERID_EVIDENCE_OPERATOR_OVERRIDE_UNTIL", "2030-01-01T00:00:00+00:00")
    assert eh.override_until() == pytest.approx(1893456000.0)


def test_transition_logged_once_per_state(monkeypatch):
    calls = []

    class _Stub:
        def __getattr__(self, level):
            return lambda msg, *a: calls.append((level, msg % a))

    monkeypatch.setattr(eh, "logger", _Stub())
    monkeypatch.setenv("MERID_EVIDENCE_HEALTH_ALERT_EVERY_S", "600")
    eh.assess(_art(60), now=NOW)
    eh.assess(_art(61), now=NOW + 1)
    assert [c[0] for c in calls] == ["info"]
    # 2026-12-22 demotion hysteresis: a lone raw-state crossing is held back
    # for demote_after_s, so the transition log fires only once the breach
    # has persisted — assert no premature transition at the crossing itself.
    eh.assess(_art(1800), now=NOW + 2)
    assert len(calls) == 1
    eh.assess(_art(1800), now=NOW + 300)
    assert calls[-1][0] == "warning" and "[EVIDENCE_DEGRADED] transition" in calls[-1][1]
    eh.assess(_art(1801), now=NOW + 301)
    assert len(calls) == 2
    # recurring reminder while non-FRESH
    eh.assess(_art(2500), now=NOW + 998)
    assert "[EVIDENCE_DEGRADED] still" in calls[-1][1]


def test_refresh_status_feeds_health():
    eh.record_refresh_attempt(NOW - 30)
    eh.record_refresh_result(False, "query: timeout")
    eh.record_refresh_result(False, "query: timeout")
    h = eh.assess(_art(60), now=NOW)
    assert h.refresh_failure_streak == 2
    assert h.last_refresh_attempt_at == NOW - 30
    assert h.last_refresh_success_at == pytest.approx(NOW - 60)
    eh.record_refresh_result(True, ts=NOW - 5)
    h = eh.assess(_art(60), now=NOW)
    assert h.refresh_failure_streak == 0
    assert h.last_refresh_success_at == NOW - 5


def test_unusable_verdict_is_hard_and_unescapable():
    d = evidence_policy.evaluate_unusable(
        "BTC", "no", 55.0, 400.0, age_s=99999.0, reason="test"
    )
    assert d.allowed is False
    assert d.code == "EVIDENCE_UNUSABLE"
    assert d.code not in SOFT_EVIDENCE_CODES
    assert d.escape_required is False


def test_stale_fallback_is_coded_distinctly():
    d = evidence_policy.evaluate_missing_artifact(
        "BTC", "no", 55.0, 400.0, 0.01, 0.015, 10.0, artifact_state="stale"
    )
    assert d.code.startswith("EVIDENCE_ARTIFACT_STALE")
    assert d.escape_required is True


# ── compute_trade_decision integration ───────────────────────────────


@pytest.fixture
def _evidence_path(monkeypatch, tmp_path):
    path = tmp_path / "live_entry_evidence.json"
    # Pin the freshness tiers: the production .env now widens them (48h FRESH,
    # 96h DEGRADED, 7d STALE) and dotenv leaks them into the test process.
    monkeypatch.setenv("MERID_EVIDENCE_DEGRADED_AFTER_S", "900")
    monkeypatch.setenv("MERID_EVIDENCE_STALE_AFTER_S", "3600")
    monkeypatch.setenv("MERID_EVIDENCE_UNUSABLE_AFTER_S", "10800")
    monkeypatch.setenv("MERID_EVIDENCE_DEGRADED_MAX_CONTRACTS", "1")
    monkeypatch.setenv("MERID_LIVE_EVIDENCE_PATH", str(path))
    monkeypatch.setattr(_td, "MERID_LIVE_EVIDENCE_GATE", True)
    monkeypatch.setattr(_td, "MERID_CALIBRATION_CAP_FULL_RANGE", False)
    monkeypatch.setattr(_td, "MERID_MARKET_ANCHOR_MIN_W", 0.0)
    monkeypatch.setattr(_td, "MERID_MARKET_ANCHOR_MAX_W", 0.0)
    _clear_live_evidence_cache()
    yield path
    _clear_live_evidence_cache()


def _write(path: Path, age_s: float) -> None:
    path.write_text(json.dumps({
        "version": 2, "generated_at": time.time() - age_s, "window_hours": 48,
        "assets": {}, "cells": {"7": {}},
    }))
    _clear_live_evidence_cache()


def _decide(**kw):
    args = dict(
        run_id="r", decision_id="d", ticker="KXBTC15M-26SEP282100-00",
        asset="BTC", spot_price=99.5, strike_price=100.0, seconds_to_expiry=900.0,
        yes_bid_cents=40.0, yes_ask_cents=42.0, no_bid_cents=56.0, no_ask_cents=58.0,
        yes_depth_cc=200.0, no_depth_cc=200.0, fee_per_contract_cents=1.0,
        data_quality="live", regime="normal", settlement_reference="cfb_rti_live",
    )
    args.update(kw)
    return _td.compute_trade_decision(**args)


@pytest.mark.parametrize(
    "age_s,state", [(60, "FRESH"), (1800, "DEGRADED"), (7200, "STALE"), (8 * 3600, "UNUSABLE")]
)
def test_decision_records_evidence_state_per_side(_evidence_path, age_s, state):
    _write(_evidence_path, age_s)
    d = _decide()
    ind = d.indicators
    assert ind["evidence_health"]["evidence_state"] == state
    for side in ("yes", "no"):
        assert ind[f"{side}_evidence_state"] == state
        assert ind[f"{side}_evidence_binding_gate"]
        assert ind[f"{side}_evidence_action"] in ("allow", "downsize", "fallback", "block")
    if state == "UNUSABLE":
        assert ind["yes_evidence_binding_gate"] == "EVIDENCE_UNUSABLE"
        assert ind["no_evidence_action"] == "block"
    if state == "STALE":
        assert ind["no_evidence_binding_gate"].startswith("EVIDENCE_ARTIFACT_STALE")


def test_unusable_evidence_blocks_evidence_dependent_entry(_evidence_path):
    """Outside the provisional/settlement lanes (TTE 900s), an 8h-old
    artifact must not admit: the side is blocked by EVIDENCE_UNUSABLE."""
    _write(_evidence_path, 8 * 3600)
    d = _decide()
    assert d.selected_outcome is None
    # Another gate (price-band) may own the headline no_trade_reason; the
    # evidence assertion lives on the per-side binding gate.
    assert d.indicators["yes_evidence_binding_gate"] == "EVIDENCE_UNUSABLE"
    assert d.indicators["no_evidence_action"] == "block"


def test_degraded_caps_size_to_one_contract(_evidence_path, monkeypatch):
    monkeypatch.setenv("MERID_MAX_CONTRACTS_PER_ORDER", "3")
    _write(_evidence_path, 1800)
    d = _decide()
    if d.selected_outcome is None:
        pytest.skip("fixture candidate not admitted under DEGRADED margin")
    assert int(d.approved_size_cc) == 100
    assert d.indicators["evidence_size_cap"]["capped_contracts"] == 1


# ---------------------------------------------------------------------------
# 2026-12-18: data-age honesty + sticky promotion hysteresis
# ---------------------------------------------------------------------------


def _art_v2(build_age_s: float, data_age_s: float | None, rows: int = 100) -> dict:
    """New-format artifact: build age, data age (None = empty window)."""
    out = {
        "generated_at": NOW - build_age_s,
        "rows_in_window": rows,
        "cells": {"7": {}},
    }
    if data_age_s is not None:
        out["data_asof_ts"] = NOW - data_age_s
    else:
        out["data_asof_ts"] = None
    return out


def test_rebuild_over_stalled_data_is_not_fresh():
    """The 2026-12-18 production bug: extraction frozen for days while the
    exporter kept rebuilding — generated_at fresh, data dead.  Build-age-only
    measurement read FRESH forever; data-age honesty must not."""
    # built 2min ago over data whose newest settlement is 80min old:
    # grace 1800 consumed -> effective data age ~3000s -> DEGRADED band,
    # never FRESH.  Deeply stalled data (4h) degrades further, to UNUSABLE.
    h = eh.assess(_art_v2(120, 80 * 60), now=NOW)
    assert h.state in (eh.STALE, eh.DEGRADED)
    assert h.state != eh.FRESH
    eh._reset_for_tests()
    h_dead = eh.assess(_art_v2(120, 4 * 3600), now=NOW)
    assert h_dead.state == eh.UNUSABLE


def test_empty_window_artifact_is_unusable_regardless_of_build_age():
    h = eh.assess(_art_v2(30, None, rows=0), now=NOW)
    assert h.state == eh.UNUSABLE
    assert h.age_s is not None and h.age_s < float("inf")  # finite sentinel


def test_legacy_artifact_without_data_fields_uses_build_age():
    # pre-2026-12-18 artifacts have neither data_asof_ts nor rows_in_window
    art = {"generated_at": NOW - 120, "cells": {"7": {}}}
    h = eh.assess(art, now=NOW)
    assert h.state == eh.FRESH


def test_settlement_batching_sawtooth_inside_grace_stays_fresh():
    # newest settlement 20min old (quarter-hour batching sawtooth) but inside
    # the 30min grace: a healthy pipeline must not flap degraded.
    h = eh.assess(_art_v2(60, 20 * 60), now=NOW)
    assert h.state == eh.FRESH


def test_data_age_worse_than_build_age_governs(monkeypatch):
    monkeypatch.setenv("MERID_EVIDENCE_DATA_GRACE_S", "0")
    # built just now, but data 50min old and zero grace -> DEGRADED band
    h = eh.assess(_art_v2(5, 50 * 60), now=NOW)
    assert h.state in (eh.DEGRADED, eh.STALE)


def test_build_age_still_tiers_when_data_is_fresh():
    # data fresh but the artifact itself hasn't been rebuilt in 2h (exporter
    # dead) — build age alone must degrade it.
    h = eh.assess(_art_v2(2 * 3600, 5 * 60), now=NOW)
    assert h.state in (eh.DEGRADED, eh.STALE)


def test_missing_artifact_demotion_requires_sustained_breach(monkeypatch):
    """2026-12-22: even artifact-missing demotion is hysteresis-covered.  On
    Windows the exporter's atomic rewrite can collide with a concurrent
    reader for milliseconds (sharing violation reads as unreadable); without
    the grace a single unlucky assessment would fail entries closed for the
    full 600s promotion window.  A genuinely dead exporter is still detected
    within demote_after_s — trivially fast against the 10800s UNUSABLE
    threshold the ladder was designed around.
    """
    monkeypatch.setenv("MERID_EVIDENCE_DEMOTE_AFTER_S", "240")
    assert eh.assess(_art_v2(60, 5 * 60), now=NOW).state == eh.FRESH
    missing = {"artifact_missing": True, "generated_at": 0.0}
    assert eh.assess(missing, now=NOW + 5).state == eh.FRESH
    assert eh.assess(missing, now=NOW + 200).state == eh.FRESH
    assert eh.assess(missing, now=NOW + 300).state == eh.UNUSABLE


def test_boot_passthrough_reads_missing_artifact_immediately():
    """A process booting into a missing artifact must never be shielded by
    the demotion clock — first assessment passes through directly."""
    h = eh.assess({"artifact_missing": True, "generated_at": 0.0}, now=NOW)
    assert h.state == eh.UNUSABLE


def _good_at(t: float) -> dict:
    """Fresh artifact as of time t (timestamps track the fake clock)."""
    return {
        "generated_at": t - 60,
        "rows_in_window": 100,
        "cells": {"7": {}},
        "data_asof_ts": t - 5 * 60,
    }


def test_promotion_requires_sustained_health(monkeypatch):
    monkeypatch.setenv("MERID_EVIDENCE_PROMOTE_AFTER_S", "600")
    bad = {"artifact_missing": True, "generated_at": 0.0}
    assert eh.assess(bad, now=NOW).state == eh.UNUSABLE
    # one healthy read does not promote
    assert eh.assess(_good_at(NOW + 10), now=NOW + 10).state == eh.UNUSABLE
    # still inside the sustain window
    assert eh.assess(_good_at(NOW + 400), now=NOW + 400).state == eh.UNUSABLE
    # sustained past promote_after -> promotes
    assert eh.assess(_good_at(NOW + 700), now=NOW + 700).state == eh.FRESH


def test_promotion_timer_resets_on_relapse(monkeypatch):
    monkeypatch.setenv("MERID_EVIDENCE_PROMOTE_AFTER_S", "600")
    bad = {"artifact_missing": True, "generated_at": 0.0}
    assert eh.assess(bad, now=NOW).state == eh.UNUSABLE
    assert eh.assess(
        _good_at(NOW + 10), now=NOW + 10).state == eh.UNUSABLE  # timer starts
    # relapse before sustain completes — back to bad, timer must reset
    assert eh.assess(bad, now=NOW + 300).state == eh.UNUSABLE
    assert eh.assess(
        _good_at(NOW + 610), now=NOW + 610).state == eh.UNUSABLE  # new timer
    assert eh.assess(
        _good_at(NOW + 1250), now=NOW + 1250).state == eh.FRESH
