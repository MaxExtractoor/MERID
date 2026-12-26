"""Tests for the favorite-band threshold-shadow report builder."""

from scripts import analyze_favorite_band_shadow as analyzer


def _eval(
    *,
    ticker="KXXRP15M-26DEC251200-00",
    side="no",
    decision_id="cand-1:taker",
    event_ts="2026-12-25T12:00:00+00:00",
    price=76.0,
    fee=1.2,
    otherwise=True,
    raw=True,
):
    return {
        "type": "favorite_band_threshold_shadow_eval",
        "schema_version": 1,
        "plan_version": analyzer.PLAN_VERSION,
        "route": "taker",
        "entry_price_basis": "ask",
        "event_ts_utc": event_ts,
        "ticker": ticker,
        "side": side,
        "asset": "XRP",
        "decision_id": decision_id,
        "held_price_cents": price,
        "entry_fee_cents": fee,
        "net_edge_cents": 0.6,
        "gross_edge_cents": 2.6,
        "required_edge_cents": 2.0,
        "effective_gate_edge_cents": 2.0,
        "gate_ev_cents": 0.6,
        "episode_key": f"{ticker}|{side}",
        "raw_episode_member": raw,
        "primary_episode_member": otherwise,
        "raw_screen_member": raw,
        "otherwise_admissible_pre_quote": otherwise,
        "price_bucket": "75_80",
        "tte_bucket": "450_600",
        "edge_bucket": "0.5_1.0",
        "edge_shortfall_bucket": "1.0_1.5",
        "utc_day": event_ts[:10],
    }


def _probe(decision_id="cand-1:taker", persistent=True):
    return {
        "decision_id": decision_id,
        "quote_persistent_250ms": persistent,
        "quote_persistent_500ms": persistent,
        "quote_persistent_1000ms": persistent,
    }


def test_prepare_rows_computes_hold_to_settlement_cf_and_report_dedupes_restart_episodes():
    first = _eval(decision_id="cand-1:taker", event_ts="2026-12-25T12:00:00+00:00")
    duplicate = _eval(decision_id="cand-2:taker", event_ts="2026-12-25T12:01:00+00:00")
    rows, skipped = analyzer.prepare_rows(
        [duplicate, first],
        {"cand-1:taker": _probe("cand-1:taker", True)},
        {"KXXRP15M-26DEC251200-00": 0},
    )
    assert len(rows) == 2  # arm-level restart dedupe happens in build_report
    row = rows[0]
    assert row["decision_id"] == "cand-1:taker"
    assert row["won"] is True  # NO wins when resolved_yes=0
    assert row["cf_c"] == 22.8  # 100 - 76 - 1.2
    assert row["quote_persistent_500ms"] is True

    report = analyzer.build_report(rows, skipped)
    assert report["counts"]["raw_screen"] == 1
    assert report["counts"]["otherwise_admissible_pre_quote"] == 1
    assert report["counts"]["raw_restart_duplicates_dropped"] == 1
    assert report["counts"]["primary_restart_duplicates_dropped"] == 1


def test_prepare_rows_skips_unsettled_and_missing_entry_fee():
    rows, skipped = analyzer.prepare_rows(
        [_eval(ticker="KXUNSETTLED"), _eval(fee=None, ticker="KXNOFEE")],
        {},
        {"KXNOFEE": 1},
    )
    assert rows == []
    assert skipped["unsettled"] == 1
    assert skipped["missing_cost_basis"] == 1


def test_prepare_rows_excludes_rows_that_cannot_prove_corrected_instrumentation():
    legacy = _eval(ticker="KXLEGACY")
    legacy.pop("entry_price_basis")
    wrong_basis = _eval(ticker="KXWRONGBASIS")
    wrong_basis["entry_price_basis"] = "bid"
    missing_gate = _eval(ticker="KXMISSINGGATE")
    missing_gate["effective_gate_edge_cents"] = None
    rows, skipped = analyzer.prepare_rows(
        [legacy, wrong_basis, missing_gate],
        {},
        {"KXLEGACY": 0, "KXWRONGBASIS": 0, "KXMISSINGGATE": 0},
    )
    assert rows == []
    assert skipped["noncompliant_measurement_schema"] == 2
    assert skipped["missing_effective_gate_fields"] == 1


def test_raw_diagnostic_and_primary_admissible_episodes_are_independent_clocks():
    raw_only = _eval(
        decision_id="raw-1:taker",
        event_ts="2026-12-25T12:00:00+00:00",
        otherwise=False,
    )
    raw_only["primary_episode_member"] = False
    primary_later = _eval(
        decision_id="primary-1:taker",
        event_ts="2026-12-25T12:02:00+00:00",
        raw=False,
    )
    primary_later["raw_episode_member"] = False
    rows, skipped = analyzer.prepare_rows(
        [raw_only, primary_later],
        {"primary-1:taker": _probe("primary-1:taker", True)},
        {"KXXRP15M-26DEC251200-00": 0},
    )
    report = analyzer.build_report(rows, skipped)
    assert report["counts"]["raw_screen"] == 1
    assert report["counts"]["otherwise_admissible_pre_quote"] == 1
    assert report["counts"]["execution_adjusted_primary"] == 1


def test_report_uses_missing_persistence_probes_as_nonpersistent():
    persistent = _eval(ticker="KX1", decision_id="cand-1:taker")
    missing_probe = _eval(ticker="KX2", decision_id="cand-2:taker")
    rows, skipped = analyzer.prepare_rows(
        [persistent, missing_probe],
        {"cand-1:taker": _probe("cand-1:taker", True)},
        {"KX1": 0, "KX2": 1},
    )
    report = analyzer.build_report(rows, skipped)
    assert report["counts"]["otherwise_admissible_pre_quote"] == 2
    assert report["counts"]["execution_adjusted_primary"] == 1
    check = report["promotion_checks"]["minimum_500ms_quote_persistence_fraction"]
    assert check["actual"] == 0.5
    assert check["missing_probes_counted_nonpersistent"] is True


def test_concentration_positive_contribution_semantics_are_conservative():
    rows = []
    for idx, (day, ticker, cf) in enumerate(
        [
            ("2026-12-25", "KXWIN", 10.0),
            ("2026-12-26", "KXLOSE", -4.0),
        ]
    ):
        row = _eval(ticker=ticker, decision_id=f"cand-{idx}:taker", event_ts=f"{day}T12:00:00+00:00")
        row["cf_c"] = cf
        rows.append(row)
    metrics = analyzer.concentration_metrics(rows)
    assert metrics["total_cf_c"] == 6.0
    assert metrics["max_single_day_positive_contribution_share"] == round(10.0 / 6.0, 4)
    assert metrics["concentration_pass"] is False


def test_edge_inversion_requires_strictly_decreasing_sufficiently_populated_buckets():
    rows = []
    for bucket, cf in [("0.0_0.5", 5.0), ("0.5_1.0", 3.0), ("1.0_1.5", 1.0)]:
        for idx in range(10):
            row = _eval(
                ticker=f"KX-{bucket}-{idx}",
                decision_id=f"{bucket}-{idx}:taker",
                event_ts="2026-12-25T12:00:00+00:00",
            )
            row["edge_bucket"] = bucket
            row["cf_c"] = cf
            rows.append(row)
    result = analyzer.edge_inversion(rows)
    assert result["status"] == "fail"
    assert result["monotonic_decreasing"] is True
