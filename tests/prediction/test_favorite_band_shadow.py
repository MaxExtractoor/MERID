"""Tests for the frozen favorite-band threshold-relaxation shadow cohort."""

import json
import time
from types import SimpleNamespace

from merid.prediction import favorite_band_shadow as shadow


def _breakdown(*, net_edge=0.006, gross_edge=0.026, price=0.76):
    return SimpleNamespace(
        p_selected=0.786,
        p_opposite=0.214,
        executable_entry_price=price,
        entry_fee=0.012,
        exit_cost_reserve=0.004,
        model_risk_reserve=0.002,
        gross_edge=gross_edge,
        net_edge=net_edge,
        adverse_selection_reserve=0.002,
    )


def _decision(
    *,
    net_edge=0.006,
    gross_edge=0.026,
    tte=450.0,
    price=0.76,
    ticker="KXXRP15M-26DEC251200-00",
    decision_id="cand-1:taker",
    no_trade_reason="no_edge_below_threshold",
    evidence_ok=True,
    economics_verdict="PASS",
    evidence_verdict="SUFFICIENT",
    required_edge_cents=2.0,
):
    return SimpleNamespace(
        decision_id=decision_id,
        run_id="run-1",
        ticker=ticker,
        asset="XRP",
        best_side="no",
        selected_outcome=None,
        no_trade_reason=no_trade_reason,
        seconds_to_expiry=tte,
        edge_threshold=required_edge_cents / 100.0,
        no_edge_breakdown=_breakdown(net_edge=net_edge, gross_edge=gross_edge, price=price),
        yes_edge_breakdown=_breakdown(net_edge=net_edge, gross_edge=gross_edge, price=price),
        indicators={
            "no_route_required_edge_cents": 4.0,
            "no_effective_required_edge_cents": required_edge_cents,
            "no_effective_gate_edge_cents": required_edge_cents,
            "no_evidence_ok": evidence_ok,
            "side_verdicts": {
                "no": {
                    "admission_verdict": "ECONOMICS_PASS_EVIDENCE_INSUFFICIENT" if not evidence_ok else "PRODUCTION_ECONOMICS_AND_EVIDENCE_PASS",
                    "economics_verdict": economics_verdict,
                    "evidence_verdict": evidence_verdict,
                    "exploration_verdict": "NONE",
                },
                "yes": {},
            },
            "tail_guard_violation_no": False,
            "moneyness_dist_frac": -0.00031,
            "z_score": 0.11,
            "bachelier_spot": 0.5001,
            "strike": 0.5,
        },
    )


def _state():
    return SimpleNamespace(
        best_ask_cents=23,
        best_bid_cents=21,
        best_no_ask_cents=76,
        best_no_bid_cents=74,
        min_depth_no=4,
        min_depth_yes=7,
        quote_owner="ws",
        degraded_mode=False,
        book_initialized=True,
        live_sequence_confirmed=True,
        last_book_update_ts=100.0,
    )


def _configure(monkeypatch, tmp_path):
    path = tmp_path / "favorite_band_threshold_shadow.jsonl"
    monkeypatch.setenv("MERID_FAVORITE_BAND_SHADOW_LOG", str(path))
    monkeypatch.setenv("MERID_FAVORITE_BAND_SHADOW_ENABLED", "1")
    monkeypatch.setenv("MERID_FAVORITE_BAND_SHADOW_PERSISTENCE_ENABLED", "0")
    shadow.reset_for_tests()
    return path


def _rows(path, row_type=None):
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row_type is None or row.get("type") == row_type:
            out.append(row)
    return out


def _eval_rows(path):
    return _rows(path, "favorite_band_threshold_shadow_eval")


def test_primary_terminal_edge_cohort_logs_predeclared_fields(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    emitted = shadow.maybe_log_from_decision(
        decision=_decision(),
        route="taker",
        market_state=_state(),
        yes_bid_cents=21,
        yes_ask_cents=23,
        no_bid_cents=74,
        no_ask_cents=76,
        yes_depth_visible_contracts=4.0,
        no_depth_visible_contracts=7.0,
        quote_age_ms=120,
        rti_age_ms=900,
    )
    assert emitted is True
    rows = _eval_rows(path)
    assert len(rows) == 1
    row = rows[0]
    assert row["plan_version"] == shadow.PLAN_VERSION
    assert row["asset"] == "XRP"
    assert row["route"] == "taker"
    assert row["entry_price_basis"] == "ask"
    assert row["side"] == "no"
    assert row["shadow_resolution"] == "terminal_edge_gate"
    assert row["terminal_edge_gate"] is True
    assert row["raw_screen_member"] is True
    assert row["otherwise_admissible_pre_quote"] is True
    assert row["episode_role"] == "raw_and_primary_first"
    assert row["raw_episode_member"] is True
    assert row["primary_episode_member"] is True
    assert row["net_edge_cents"] == 0.6
    assert row["gross_edge_cents"] == 2.6
    assert row["required_edge_cents"] == 2.0
    assert row["route_required_edge_cents"] == 4.0
    assert row["effective_gate_edge_cents"] == 2.0
    assert row["threshold_shortfall_cents"] == 1.4
    assert row["edge_shortfall_bucket"] == "1.0_1.5"
    assert row["price_bucket"] == "75_80"
    assert row["tte_bucket"] == "450_600"
    assert row["depth_touch_contracts"] == 7.0
    assert row["depth_visible_contracts"] == 7.0
    assert row["spot_feed_source"] == "cf_rti"
    assert row["spot_feed_age_ms"] == 900

    plans = _rows(path, "favorite_band_threshold_shadow_plan")
    assert len(plans) == 1
    assert plans[0]["promotion_bar"]["primary_arm"] == (
        "otherwise_admissible_terminal_edge_gate_with_500ms_quote_persistence"
    )
    assert plans[0]["price_domain_cents"] == [65.0, 80.0]
    assert plans[0]["tte_domain_seconds"] == [300.0, 600.0]


def test_domain_boundaries_are_frozen(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    base = dict(route="taker", market_state=_state())
    assert shadow.maybe_log_from_decision(
        decision=_decision(price=0.65, decision_id="cand-lo:taker", ticker="KXXRP15M-26DEC251215-00"), **base
    )
    assert shadow.maybe_log_from_decision(
        decision=_decision(price=0.80, decision_id="cand-hi:taker", ticker="KXXRP15M-26DEC251230-00"), **base
    ) is False
    assert shadow.maybe_log_from_decision(
        decision=_decision(tte=300.0, decision_id="cand-tte-lo:taker", ticker="KXXRP15M-26DEC251245-00"), **base
    )
    assert shadow.maybe_log_from_decision(
        decision=_decision(tte=600.0, decision_id="cand-tte-hi:taker", ticker="KXXRP15M-26DEC251300-00"), **base
    ) is False
    rows = _eval_rows(path)
    assert len(rows) == 2
    assert rows[0]["price_bucket"] == "65_70"
    assert rows[1]["tte_bucket"] == "300_450"


def test_positive_net_and_two_cent_gross_floor_are_required(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert shadow.maybe_log_from_decision(
        decision=_decision(net_edge=0.0, decision_id="cand-zero:taker"),
        route="taker",
        market_state=_state(),
    ) is False
    assert shadow.maybe_log_from_decision(
        decision=_decision(gross_edge=0.019, decision_id="cand-thin:taker"),
        route="taker",
        market_state=_state(),
    ) is False
    assert _eval_rows(path) == []


def test_non_taker_routes_are_not_logged(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert shadow.maybe_log_from_decision(decision=_decision(), route="maker", market_state=_state()) is False
    assert _eval_rows(path) == []


def test_bid_priced_taker_pass_is_not_logged(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert shadow.maybe_log_from_decision(
        decision=_decision(), route="taker", price_basis="bid", market_state=_state()
    ) is False
    assert _eval_rows(path) == []


def test_shadow_logging_does_not_mutate_decision(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    decision = _decision()
    indicator_keys = set(decision.indicators)
    before = (
        decision.selected_outcome,
        decision.no_trade_reason,
        decision.best_side,
        decision.edge_threshold,
    )
    assert shadow.maybe_log_from_decision(decision=decision, route="taker", market_state=_state())
    assert (
        decision.selected_outcome,
        decision.no_trade_reason,
        decision.best_side,
        decision.edge_threshold,
    ) == before
    assert set(decision.indicators) == indicator_keys


def test_first_domain_entry_dedupe_is_market_side(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert shadow.maybe_log_from_decision(decision=_decision(), route="taker", market_state=_state())
    repeat = _decision(decision_id="cand-repeat:taker", net_edge=0.012)
    assert shadow.maybe_log_from_decision(decision=repeat, route="taker", market_state=_state()) is False
    rows = _eval_rows(path)
    assert len(rows) == 1
    assert rows[0]["dedupe_key"] == "KXXRP15M-26DEC251200-00|no"


def test_hidden_evidence_or_structural_blocks_do_not_enter_primary_arm(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    blocked = _decision()
    blocked.indicators["no_orbiter_block"] = "strike_orbiter_no"
    assert shadow.maybe_log_from_decision(decision=blocked, route="taker", market_state=_state())
    row = _eval_rows(path)[0]
    assert row["raw_screen_member"] is True
    assert row["otherwise_admissible_pre_quote"] is False
    assert row["concurrent_structural_blocks"] == ["orbiter"]
    assert row["episode_role"] == "raw_first_terminal"
    assert row["raw_episode_member"] is True
    assert row["primary_episode_member"] is False

    admissible_later = _decision(decision_id="cand-later:taker")
    assert shadow.maybe_log_from_decision(decision=admissible_later, route="taker", market_state=_state())
    rows = _eval_rows(path)
    assert len(rows) == 2
    later = rows[1]
    assert later["episode_role"] == "primary_first_admissible"
    assert later["raw_episode_member"] is False
    assert later["raw_screen_member"] is False
    assert later["primary_episode_member"] is True
    assert later["otherwise_admissible_pre_quote"] is True

    shadow.reset_for_tests()
    monkeypatch.setenv("MERID_FAVORITE_BAND_SHADOW_LOG", str(path))
    evidence_blocked = _decision(evidence_ok=False, evidence_verdict="INSUFFICIENT:SOFT_PENALTY_INSUFFICIENT")
    assert shadow.maybe_log_from_decision(decision=evidence_blocked, route="taker", market_state=_state())
    rows = _eval_rows(path)
    assert rows[-1]["otherwise_admissible_pre_quote"] is False
    assert rows[-1]["evidence_verdict"] == "INSUFFICIENT:SOFT_PENALTY_INSUFFICIENT"


def test_non_terminal_edge_rows_do_not_consume_market_side_episode(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    decision = _decision(no_trade_reason="strike_orbiter(crossings=4)")
    decision.indicators["no_orbiter_block"] = "strike_orbiter_no"
    assert shadow.maybe_log_from_decision(decision=decision, route="taker", market_state=_state()) is False
    assert _eval_rows(path) == []

    # Once the upstream structural gate clears and the edge gate becomes the
    # terminal owner, that same market+side is still the first measurement
    # episode.  This matches the historical rejected-candidate screen.
    terminal = _decision(decision_id="cand-terminal:taker")
    assert shadow.maybe_log_from_decision(decision=terminal, route="taker", market_state=_state())
    row = _eval_rows(path)[0]
    assert row["shadow_resolution"] == "terminal_edge_gate"
    assert row["terminal_edge_gate"] is True
    assert row["raw_screen_member"] is True


def test_persistence_sample_same_or_better_uses_executable_side_ask():
    state = _state()
    initial = 76.0
    sample = shadow.evaluate_persistence_sample(
        market_state=state,
        side="no",
        initial_ask_cents=initial,
        horizon_ms=250,
        created_mono=100.0,
        now_mono=100.25,
    )
    assert sample["current_ask_cents"] == 76.0
    assert sample["same_price"] is True
    assert sample["same_or_better"] is True
    assert sample["executable_same_or_better"] is True
    assert sample["current_touch_depth_contracts"] == 7.0

    state.best_no_ask_cents = 75
    better = shadow.evaluate_persistence_sample(
        market_state=state,
        side="no",
        initial_ask_cents=initial,
        horizon_ms=250,
        created_mono=100.0,
        now_mono=100.25,
    )
    assert better["same_price"] is False
    assert better["same_or_better"] is True

    state.best_no_ask_cents = 77
    worse = shadow.evaluate_persistence_sample(
        market_state=state,
        side="no",
        initial_ask_cents=initial,
        horizon_ms=250,
        created_mono=100.0,
        now_mono=100.25,
    )
    assert worse["same_or_better"] is False
    assert worse["ask_change_cents"] == 1.0

    state.best_no_ask_cents = 76
    state.min_depth_yes = 0
    empty = shadow.evaluate_persistence_sample(
        market_state=state,
        side="no",
        initial_ask_cents=initial,
        horizon_ms=250,
        created_mono=100.0,
        now_mono=100.25,
    )
    assert empty["same_or_better"] is True
    assert empty["depth_available"] is False
    assert empty["executable_same_or_better"] is False


def test_no_side_ask_falls_back_to_yes_bid_complement():
    state = _state()
    state.best_no_ask_cents = None
    state.best_bid_cents = 22
    price, depth = shadow.side_ask_snapshot(state, "no")
    assert price == 78.0
    assert depth == 7.0


def test_quote_persistence_worker_emits_joinable_result(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("MERID_FAVORITE_BAND_SHADOW_PERSISTENCE_ENABLED", "1")
    probe_id = shadow.schedule_quote_persistence_probe(
        probe_id="probe-test-favorite-1",
        decision_id="cand-probe:taker",
        candidate_id="cand-probe",
        dedupe_key="KXXRP15M-26DEC251200-00|no",
        asset="XRP",
        ticker="KXXRP15M-26DEC251200-00",
        side="no",
        initial_ask_cents=76.0,
        initial_touch_depth_contracts=7.0,
        market_state=_state(),
        horizons_ms=(5,),
    )
    assert probe_id == "probe-test-favorite-1"
    deadline = time.time() + 2.0
    rows = []
    while time.time() < deadline:
        rows = _rows(path, "favorite_band_threshold_shadow_quote_persistence")
        if rows:
            break
        time.sleep(0.02)
    assert rows
    row = rows[0]
    assert row["probe_id"] == "probe-test-favorite-1"
    assert row["decision_id"] == "cand-probe:taker"
    assert row["horizons"]["5"]["same_or_better"] is True
    assert row["horizons"]["5"]["current_touch_depth_contracts"] == 7.0
