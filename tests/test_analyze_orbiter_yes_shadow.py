"""Tests for the orbiter-YES shadow report builder."""

from scripts import analyze_orbiter_yes_shadow as analyzer


def _eval(
    *,
    ticker="KXBTC15M-26DEC261200-00",
    decision_id="cand-1:taker",
    event_ts="2026-12-26T12:00:00+00:00",
    price=68.0,
    fee=1.4,
    otherwise=True,
    raw=True,
    primary_band=True,
    family="exact",
):
    return {
        "type": "orbiter_yes_shadow_eval",
        "schema_version": 1,
        "plan_version": analyzer.PLAN_VERSION,
        "route": "taker",
        "entry_price_basis": "ask",
        "terminal_orbiter": True,
        "orbiter_family": family,
        "event_ts_utc": event_ts,
        "ticker": ticker,
        "side": "yes",
        "asset": "BTC",
        "decision_id": decision_id,
        "held_price_cents": price,
        "entry_fee_cents": fee,
        "net_edge_cents": 3.0,
        "gross_edge_cents": 5.0,
        "effective_gate_edge_cents": 2.0,
        "gate_ev_cents": 3.0,
        "edge_ev_surplus_cents": 1.0,
        "episode_key": f"{ticker}|yes",
        "raw_episode_member": raw,
        "primary_episode_member": otherwise,
        "raw_screen_member": raw,
        "otherwise_admissible_pre_quote": otherwise,
        "primary_price_band": primary_band,
        "evidence_ok": True,
        "hard_safety_block": False,
        "concurrent_non_orbiter_block_count": 0,
        "price_bucket": "65_80" if price < 80 else "90_100",
        "tte_bucket": "300_600",
        "edge_bucket": "gte2.0",
        "utc_day": event_ts[:10],
    }


def _probe(
    decision_id="cand-1:taker",
    *,
    persistent=True,
    chase=True,
    horizon_ask=68.0,
):
    sample = {
        "executable_same_or_better": persistent,
        "chase_executable": chase,
        "chase_fill_price_cents": horizon_ask if chase else None,
        "ask_change_cents": horizon_ask - 68.0,
        "same_price": horizon_ask == 68.0,
        "depth_available": True,
    }
    return {
        "decision_id": decision_id,
        "horizons": {str(h): dict(sample) for h in analyzer.HORIZONS_MS},
    }


def test_prepare_rows_computes_strict_chase_and_optimistic_cfs():
    ev = _eval()
    rows, skipped = analyzer.prepare_rows(
        [ev],
        {"cand-1:taker": _probe("cand-1:taker", persistent=True, chase=True, horizon_ask=69.0)},
        {"KXBTC15M-26DEC261200-00": 1},
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["won"] is True
    # optimistic: 100 - 68 - 1.4 = 30.6
    assert row["cf_optimistic_c"] == 30.6
    # strict at every horizon: persistent -> same as optimistic
    assert row["cf_strict_2000ms_c"] == 30.6
    # chase: fill at adverse 69c -> 100 - 69 - 1.4 = 29.6
    assert row["cf_chase_2000ms_c"] == 29.6


def test_nonpersistent_probe_scores_zero_under_strict():
    ev = _eval()
    rows, _ = analyzer.prepare_rows(
        [ev],
        {"cand-1:taker": _probe("cand-1:taker", persistent=False, chase=False, horizon_ask=75.0)},
        {"KXBTC15M-26DEC261200-00": 1},
    )
    row = rows[0]
    assert row["cf_optimistic_c"] == 30.6
    assert row["cf_strict_2000ms_c"] == 0.0
    assert row["cf_chase_2000ms_c"] == 0.0


def test_missing_probe_scores_zero_not_dropped():
    ev = _eval()
    rows, _ = analyzer.prepare_rows([ev], {}, {"KXBTC15M-26DEC261200-00": 1})
    row = rows[0]
    assert row["probe_seen"] is False
    assert row["cf_strict_2000ms_c"] == 0.0
    assert row["cf_chase_2000ms_c"] == 0.0
    report = analyzer.build_report(rows, {})
    assert report["counts"]["otherwise_admissible_primary"] == 1
    # the row stays in the denominator — mean is zeroed by the missing probe
    assert report["arms"]["primary_strict_2000ms"]["mean_cf_c"] == 0.0


def test_prepare_rows_skips_noncompliant_and_unsettled():
    unverified = _eval(ticker="KXUNVERIFIED")
    unverified["orbiter_family"] = "unverified"
    legacy = _eval(ticker="KXLEGACY")
    legacy.pop("entry_price_basis")
    missing_gate = _eval(ticker="KXMISSINGGATE")
    missing_gate["effective_gate_edge_cents"] = None
    rows, skipped = analyzer.prepare_rows(
        [unverified, legacy, missing_gate, _eval(ticker="KXUNSETTLED")],
        {},
        {"KXUNVERIFIED": 1, "KXLEGACY": 1, "KXMISSINGGATE": 1},
    )
    assert rows == []
    assert skipped["noncompliant_measurement_schema"] == 2
    assert skipped["missing_effective_gate_fields"] == 1
    assert skipped["unsettled"] == 1


def test_cluster_bootstrap_pools_rows_within_clusters():
    """Heavy markets must carry their row weight in each replicate."""
    rows = []
    # one market with many rows, several sparse markets
    for idx in range(20):
        row = _eval(ticker="KXHEAVY", decision_id=f"h-{idx}:taker")
        row["cf_strict_2000ms_c"] = 5.0
        rows.append(row)
    for m in range(5):
        row = _eval(ticker=f"KXSPARSE{m}", decision_id=f"s-{m}:taker")
        row["cf_strict_2000ms_c"] = -20.0
        rows.append(row)
    means, nclusters = analyzer.cluster_bootstrap_means(rows, "cf_strict_2000ms_c", bootstrap_iters=200)
    assert nclusters == 6
    assert means
    # weighted mean is dominated by the heavy cluster: (20*5 + 5*-20)/25 = 0
    # cluster-mean weighting would be negative — the pooled weighting must
    # produce a materially higher mean distribution than equal-weighted.
    avg = sum(means) / len(means)
    assert avg > -10.0


def test_report_arms_and_promotion_structure():
    evs = []
    probes = {}
    outcomes = {}
    for idx in range(6):
        ticker = f"KXBTC15M-T{idx}"
        ev = _eval(ticker=ticker, decision_id=f"cand-{idx}:taker")
        evs.append(ev)
        probes[f"cand-{idx}:taker"] = _probe(f"cand-{idx}:taker", persistent=True)
        outcomes[ticker] = 1
    rows, skipped = analyzer.prepare_rows(evs, probes, outcomes)
    report = analyzer.build_report(rows, skipped)
    assert report["counts"]["raw_screen"] == 6
    assert report["counts"]["otherwise_admissible_primary"] == 6
    assert report["arms"]["primary_strict_2000ms"]["mean_cf_c"] == 30.6
    assert report["arms"]["primary_chase_2000ms"]["mean_cf_c"] == 30.6
    checks = report["promotion_checks"]
    assert checks["minimum_independent_market_side_clusters"]["pass"] is False
    # homogeneous positive rows across 6 markets give a positive bootstrap
    # lower bound — the small-sample rejection comes from the cluster floor
    assert checks["primary_endpoint_strict_2000ms_ci_lo_positive"]["pass"] is True
    assert checks["adverse_selection_robustness_chase_2000ms_mean_positive"]["pass"] is True
    assert report["promotion_pass"] is False
    # persistence curve fully persistent
    curve = report["persistence_curve"]["2000"]
    assert curve["persistent_fraction_of_primary"] == 1.0
    assert curve["probe_coverage"] == 1.0


def test_raw_exclusion_reason_breakdown_categories():
    band_outside = _eval(ticker="KXDEEP", decision_id="d-1:taker", price=93.0, primary_band=False)
    band_outside["primary_episode_member"] = False
    band_outside["otherwise_admissible_pre_quote"] = False
    evidence_blocked = _eval(ticker="KXEV", decision_id="d-2:taker")
    evidence_blocked["primary_episode_member"] = False
    evidence_blocked["otherwise_admissible_pre_quote"] = False
    evidence_blocked["evidence_ok"] = False
    structural = _eval(ticker="KXSTRUCT", decision_id="d-3:taker")
    structural["primary_episode_member"] = False
    structural["otherwise_admissible_pre_quote"] = False
    structural["concurrent_non_orbiter_block_count"] = 2
    rows, _ = analyzer.prepare_rows(
        [band_outside, evidence_blocked, structural],
        {},
        {"KXDEEP": 1, "KXEV": 0, "KXSTRUCT": 1},
    )
    report = analyzer.build_report(rows, {})
    reasons = report["raw_breakdowns_optimistic"]["excluded_from_primary_reason"]
    assert "outside_primary_price_band" in reasons
    assert "evidence_or_hard_block" in reasons
    assert "concurrent_non_orbiter_structural" in reasons
