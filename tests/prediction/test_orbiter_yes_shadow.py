"""Tests for the frozen YES-side strike-orbiter relaxation shadow cohort."""

import json
import time
from types import SimpleNamespace

import pytest

from merid.prediction import orbiter_yes_shadow as shadow


def _breakdown(*, net_edge=0.03, gross_edge=0.05, price=0.68):
    return SimpleNamespace(
        p_selected=0.73,
        p_opposite=0.27,
        executable_entry_price=price,
        entry_fee=0.014,
        exit_cost_reserve=0.004,
        model_risk_reserve=0.002,
        gross_edge=gross_edge,
        net_edge=net_edge,
        adverse_selection_reserve=0.002,
    )


def _decision(
    *,
    net_edge=0.03,
    gross_edge=0.05,
    tte=450.0,
    price=0.68,
    ticker="KXBTC15M-26DEC261200-00",
    decision_id="cand-1:taker",
    no_trade_reason="strike_orbiter(crossings=3,span=180s,window=240s)",
    best_side="yes",
    evidence_ok=True,
    economics_verdict="PASS",
    evidence_verdict="SUFFICIENT",
    orbiter_block="strike_orbiter(crossings=3,span=180s,window=240s)",
):
    return SimpleNamespace(
        decision_id=decision_id,
        run_id="run-1",
        ticker=ticker,
        asset="BTC",
        best_side=best_side,
        selected_outcome=None,
        no_trade_reason=no_trade_reason,
        seconds_to_expiry=tte,
        edge_threshold=0.02,
        yes_edge_breakdown=_breakdown(net_edge=net_edge, gross_edge=gross_edge, price=price),
        no_edge_breakdown=_breakdown(net_edge=net_edge, gross_edge=gross_edge, price=1.0 - price),
        indicators={
            "yes_orbiter_block": orbiter_block,
            "yes_route_required_edge_cents": 4.0,
            "yes_effective_required_edge_cents": 2.0,
            "yes_effective_gate_edge_cents": 2.0,
            "yes_gate_ev_cents": 3.0,
            "yes_effective_edge_gate_passed": True,
            "yes_evidence_ok": evidence_ok,
            "side_verdicts": {
                "yes": {
                    "admission_verdict": "PRODUCTION_ECONOMICS_AND_EVIDENCE_PASS" if evidence_ok else "ECONOMICS_PASS_EVIDENCE_INSUFFICIENT",
                    "economics_verdict": economics_verdict,
                    "evidence_verdict": evidence_verdict,
                    "exploration_verdict": "NONE",
                },
                "no": {},
            },
            "tail_guard_violation_yes": False,
            "moneyness_dist_frac": 0.00031,
            "z_score": 0.8,
            "bachelier_spot": 0.5004,
            "strike": 0.5,
        },
    )


def _state():
    return SimpleNamespace(
        best_ask_cents=68,
        best_bid_cents=66,
        best_no_ask_cents=34,
        best_no_bid_cents=32,
        min_depth_no=5,
        min_depth_yes=8,
        quote_owner="ws",
        degraded_mode=False,
        book_initialized=True,
        live_sequence_confirmed=True,
        last_book_update_ts=100.0,
    )


def _configure(monkeypatch, tmp_path):
    path = tmp_path / "orbiter_yes_shadow.jsonl"
    monkeypatch.setenv("MERID_ORBITER_YES_SHADOW_LOG", str(path))
    monkeypatch.setenv("MERID_ORBITER_YES_SHADOW_ENABLED", "1")
    monkeypatch.setenv("MERID_ORBITER_YES_SHADOW_PERSISTENCE_ENABLED", "0")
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
    return _rows(path, "orbiter_yes_shadow_eval")


def test_terminal_exact_orbiter_yes_row_logs_predeclared_fields(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    emitted = shadow.maybe_log_from_decision(
        decision=_decision(),
        route="taker",
        market_state=_state(),
        yes_bid_cents=66,
        yes_ask_cents=68,
        no_bid_cents=32,
        no_ask_cents=34,
        yes_depth_visible_contracts=5.0,
        no_depth_visible_contracts=8.0,
        quote_age_ms=120,
        rti_age_ms=900,
    )
    assert emitted is True
    rows = _eval_rows(path)
    assert len(rows) == 1
    row = rows[0]
    assert row["plan_version"] == shadow.PLAN_VERSION
    assert row["asset"] == "BTC"
    assert row["route"] == "taker"
    assert row["entry_price_basis"] == "ask"
    assert row["side"] == "yes"
    assert row["terminal_orbiter"] is True
    assert row["orbiter_family"] == "exact"
    assert row["orbiter_family_agrees"] is True
    assert row["primary_price_band"] is True
    assert row["raw_episode_member"] is True
    assert row["primary_episode_member"] is True
    assert row["episode_role"] == "raw_and_primary_first"
    assert row["otherwise_admissible_pre_quote"] is True
    assert row["net_edge_cents"] == 3.0
    assert row["gate_ev_cents"] == 3.0
    assert row["effective_gate_edge_cents"] == 2.0
    assert row["effective_edge_gate_passed"] is True
    assert row["edge_ev_surplus_cents"] == 1.0
    assert row["price_bucket"] == "65_80"
    assert row["tte_bucket"] == "300_600"
    assert row["depth_touch_contracts"] == 5.0
    assert row["entry_fee_cents"] == pytest.approx(1.4)

    plans = _rows(path, "orbiter_yes_shadow_plan")
    assert len(plans) == 1
    assert plans[0]["primary_price_domain_cents"] == [50.0, 80.0]
    assert plans[0]["primary_horizon_ms"] == 2000
    assert plans[0]["stress_horizon_ms"] == 3500
    assert plans[0]["chase_cap_cents"] == 2.0
    assert plans[0]["persistence_horizons_ms"] == [250, 500, 1000, 1500, 2000, 3500]


def test_near_orbiter_family_classified(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    near = "strike_orbiter_near(near_frac=0.62,near_bp=15,span=200s,window=240s)"
    decision = _decision(no_trade_reason=near, orbiter_block=near)
    assert shadow.maybe_log_from_decision(decision=decision, route="taker", market_state=_state())
    row = _eval_rows(path)[0]
    assert row["orbiter_family"] == "near"


def test_unverified_orbiter_never_emitted(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    unverified = "strike_orbiter_unverified(insufficient_rti_history)"
    decision = _decision(no_trade_reason=unverified, orbiter_block=unverified)
    assert shadow.maybe_log_from_decision(decision=decision, route="taker", market_state=_state()) is False
    assert _eval_rows(path) == []


def test_no_side_rows_never_emitted(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    decision = _decision(best_side="no")
    assert shadow.maybe_log_from_decision(decision=decision, route="taker", market_state=_state()) is False
    assert _eval_rows(path) == []


def test_hidden_orbiter_behind_earlier_terminal_reason_not_emitted(monkeypatch, tmp_path):
    """Orbiter rows behind an earlier terminal gate are not the estimand."""
    path = _configure(monkeypatch, tmp_path)
    decision = _decision(no_trade_reason="yes_edge_below_threshold")
    assert shadow.maybe_log_from_decision(decision=decision, route="taker", market_state=_state()) is False
    decision2 = _decision(no_trade_reason="moneyness_coin_flip_yes")
    assert shadow.maybe_log_from_decision(decision=decision2, route="taker", market_state=_state()) is False
    assert _eval_rows(path) == []


def test_non_positive_net_edge_not_emitted(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert shadow.maybe_log_from_decision(
        decision=_decision(net_edge=0.0), route="taker", market_state=_state()
    ) is False
    assert shadow.maybe_log_from_decision(
        decision=_decision(net_edge=-0.01), route="taker", market_state=_state()
    ) is False
    assert _eval_rows(path) == []


def test_non_taker_and_bid_basis_not_emitted(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert shadow.maybe_log_from_decision(decision=_decision(), route="maker", market_state=_state()) is False
    assert shadow.maybe_log_from_decision(
        decision=_decision(), route="taker", price_basis="bid", market_state=_state()
    ) is False
    assert _eval_rows(path) == []


def test_outside_broad_price_domain_not_emitted(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    # YES at 45c cannot be orbiter-blocked in production (guard floor is 50c),
    # but the emission filter must independently enforce the broad domain.
    assert shadow.maybe_log_from_decision(
        decision=_decision(price=0.45), route="taker", market_state=_state()
    ) is False
    assert _eval_rows(path) == []


def test_deep_favorite_raw_but_not_primary_price_band(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    decision = _decision(price=0.93)
    state = _state()
    state.best_ask_cents = 93
    assert shadow.maybe_log_from_decision(decision=decision, route="taker", market_state=state)
    row = _eval_rows(path)[0]
    assert row["raw_episode_member"] is True
    assert row["primary_episode_member"] is False
    assert row["primary_price_band"] is False
    assert row["otherwise_admissible_pre_quote"] is False
    assert row["price_bucket"] == "90_100"
    assert row["persistence_probe_scheduled"] is False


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


def test_episode_dedupe_is_market_side(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert shadow.maybe_log_from_decision(decision=_decision(), route="taker", market_state=_state())
    repeat = _decision(decision_id="cand-repeat:taker", net_edge=0.04)
    assert shadow.maybe_log_from_decision(decision=repeat, route="taker", market_state=_state()) is False
    rows = _eval_rows(path)
    assert len(rows) == 1
    assert rows[0]["dedupe_key"] == "KXBTC15M-26DEC261200-00|yes"


def test_concurrent_evidence_or_structural_blocks_exclude_primary_but_not_raw(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    blocked = _decision()
    blocked.indicators["yes_late_probe_block"] = "late_window_probe"
    assert shadow.maybe_log_from_decision(decision=blocked, route="taker", market_state=_state())
    row = _eval_rows(path)[0]
    assert row["raw_episode_member"] is True
    assert row["primary_episode_member"] is False
    assert row["otherwise_admissible_pre_quote"] is False
    assert row["concurrent_non_orbiter_blocks"] == ["late_window"]
    assert row["episode_role"] == "raw_first_terminal"

    admissible_later = _decision(decision_id="cand-later:taker")
    assert shadow.maybe_log_from_decision(decision=admissible_later, route="taker", market_state=_state())
    rows = _eval_rows(path)
    assert len(rows) == 2
    later = rows[1]
    assert later["episode_role"] == "primary_first_admissible"
    assert later["raw_episode_member"] is False
    assert later["primary_episode_member"] is True
    assert later["otherwise_admissible_pre_quote"] is True

    shadow.reset_for_tests()
    monkeypatch.setenv("MERID_ORBITER_YES_SHADOW_LOG", str(path))
    evidence_blocked = _decision(evidence_ok=False, evidence_verdict="INSUFFICIENT:CHALLENGE_INSUFFICIENT")
    assert shadow.maybe_log_from_decision(decision=evidence_blocked, route="taker", market_state=_state())
    rows = _eval_rows(path)
    assert rows[-1]["otherwise_admissible_pre_quote"] is False
    assert rows[-1]["primary_episode_member"] is False


def test_persistence_sample_strict_and_chase_semantics():
    state = _state()
    initial = 68.0
    sample = shadow.evaluate_persistence_sample(
        market_state=state,
        side="yes",
        initial_ask_cents=initial,
        horizon_ms=2000,
        created_mono=100.0,
        now_mono=102.0,
    )
    assert sample["current_ask_cents"] == 68.0
    assert sample["same_or_better"] is True
    assert sample["executable_same_or_better"] is True
    assert sample["chase_executable"] is True
    # improvement never credited: same price fills at initial
    assert sample["chase_fill_price_cents"] == 68.0

    state.best_ask_cents = 66  # improved quote
    better = shadow.evaluate_persistence_sample(
        market_state=state,
        side="yes",
        initial_ask_cents=initial,
        horizon_ms=2000,
        created_mono=100.0,
        now_mono=102.0,
    )
    assert better["same_or_better"] is True
    assert better["chase_executable"] is True
    # improvement NOT credited under conservative chase accounting
    assert better["chase_fill_price_cents"] == 68.0

    state.best_ask_cents = 69  # adverse within the 2c cap
    worse_in_cap = shadow.evaluate_persistence_sample(
        market_state=state,
        side="yes",
        initial_ask_cents=initial,
        horizon_ms=2000,
        created_mono=100.0,
        now_mono=102.0,
    )
    assert worse_in_cap["same_or_better"] is False
    assert worse_in_cap["executable_same_or_better"] is False
    assert worse_in_cap["within_chase_cap"] is True
    assert worse_in_cap["chase_executable"] is True
    # adverse move charged in full
    assert worse_in_cap["chase_fill_price_cents"] == 69.0

    state.best_ask_cents = 71  # adverse beyond the 2c cap
    beyond = shadow.evaluate_persistence_sample(
        market_state=state,
        side="yes",
        initial_ask_cents=initial,
        horizon_ms=2000,
        created_mono=100.0,
        now_mono=102.0,
    )
    assert beyond["within_chase_cap"] is False
    assert beyond["chase_executable"] is False
    assert beyond["chase_fill_price_cents"] is None

    state.best_ask_cents = 68
    state.min_depth_no = 0  # no touch depth
    empty = shadow.evaluate_persistence_sample(
        market_state=state,
        side="yes",
        initial_ask_cents=initial,
        horizon_ms=2000,
        created_mono=100.0,
        now_mono=102.0,
    )
    assert empty["same_or_better"] is True
    assert empty["depth_available"] is False
    assert empty["executable_same_or_better"] is False
    assert empty["chase_executable"] is False


def test_quote_persistence_worker_emits_joinable_result(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("MERID_ORBITER_YES_SHADOW_PERSISTENCE_ENABLED", "1")
    probe_id = shadow.schedule_quote_persistence_probe(
        probe_id="probe-test-orbiter-1",
        decision_id="cand-probe:taker",
        candidate_id="cand-probe",
        dedupe_key="KXBTC15M-26DEC261200-00|yes",
        asset="BTC",
        ticker="KXBTC15M-26DEC261200-00",
        side="yes",
        initial_ask_cents=68.0,
        initial_touch_depth_contracts=5.0,
        market_state=_state(),
        horizons_ms=(5,),
    )
    assert probe_id == "probe-test-orbiter-1"
    deadline = time.time() + 2.0
    rows = []
    while time.time() < deadline:
        rows = _rows(path, "orbiter_yes_shadow_quote_persistence")
        if rows:
            break
        time.sleep(0.02)
    assert rows
    row = rows[0]
    assert row["probe_id"] == "probe-test-orbiter-1"
    assert row["decision_id"] == "cand-probe:taker"
    assert row["horizons"]["5"]["same_or_better"] is True
    assert row["horizons"]["5"]["chase_executable"] is True
    assert row["chase_cap_cents"] == 2.0
