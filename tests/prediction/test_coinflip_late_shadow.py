"""Tests for the frozen late-window coinflip shadow cohort."""

import json
import time
from types import SimpleNamespace

from merid.prediction import coinflip_late_shadow as shadow


def _breakdown(*, net_edge=0.045, price=0.58):
    return SimpleNamespace(
        p_selected=0.62,
        p_opposite=0.38,
        executable_entry_price=price,
        entry_fee=0.017,
        exit_cost_reserve=0.0,
        model_risk_reserve=0.0,
        gross_edge=net_edge + 0.017,
        net_edge=net_edge,
        adverse_selection_reserve=0.0,
    )


def _decision(
    *,
    net_edge=0.045,
    tte=170.0,
    price=0.58,
    ticker="KXDOGE15M-26DEC231200-00",
    decision_id="cand-1:taker",
    no_trade_reason="moneyness_coin_flip_no",
    raw_block="moneyness_coin_flip",
):
    return SimpleNamespace(
        decision_id=decision_id,
        run_id="run-1",
        ticker=ticker,
        asset="DOGE",
        best_side="no",
        selected_outcome=None,
        no_trade_reason=no_trade_reason,
        seconds_to_expiry=tte,
        no_edge_breakdown=_breakdown(net_edge=net_edge, price=price),
        yes_edge_breakdown=_breakdown(net_edge=net_edge, price=price),
        indicators={
            "coinflip_block_raw": raw_block,
            "no_coinflip_block": raw_block,
            "moneyness_dist_frac": -0.00031,
            "coinflip_spot_z": 0.11,
            "z_score": 0.11,
            "bachelier_spot": 0.15001,
            "strike": 0.15,
            "no_epc_eff_edge_cents": 3.5,
            "no_effective_gate_edge_cents": 2.0,
        },
    )


def _state():
    return SimpleNamespace(
        best_ask_cents=43,
        best_bid_cents=41,
        best_no_ask_cents=58,
        best_no_bid_cents=56,
        min_depth_no=4,
        min_depth_yes=7,
        quote_owner="ws",
        degraded_mode=False,
        book_initialized=True,
        live_sequence_confirmed=True,
        last_book_update_ts=100.0,
    )


def _configure(monkeypatch, tmp_path):
    path = tmp_path / "coinflip_late_shadow.jsonl"
    monkeypatch.setenv("MERID_COINFLIP_LATE_SHADOW_LOG", str(path))
    monkeypatch.setenv("MERID_COINFLIP_LATE_SHADOW_ENABLED", "1")
    monkeypatch.setenv("MERID_COINFLIP_LATE_SHADOW_PERSISTENCE_ENABLED", "0")
    shadow._DEDUPER.clear()
    shadow._PLAN_EMITTED_PATHS.clear()
    return path


def _eval_rows(path):
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and json.loads(line).get("type") == "coinflip_late_shadow_eval"
    ]


def test_hard_floor_uses_raw_net_edge_not_dynamic_relief(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    emitted = shadow.maybe_log_from_decision(
        decision=_decision(net_edge=0.045),
        route="taker",
        market_state=_state(),
        yes_bid_cents=41,
        yes_ask_cents=43,
        no_bid_cents=56,
        no_ask_cents=58,
        yes_depth_visible_contracts=4.0,
        no_depth_visible_contracts=7.0,
        quote_age_ms=120,
        rti_age_ms=900,
    )
    assert emitted is True
    rows = _eval_rows(path)
    assert len(rows) == 1
    row = rows[0]
    assert row["hard_net_edge_4c_pass"] is True
    assert row["net_edge_cents"] == 4.5
    assert row["effective_net_edge_cents"] == 3.5
    assert row["promotion_eligible_pre_quote"] is True
    assert row["parent_decision_id"] == "cand-1:taker"
    assert row["candidate_id"] == "cand-1"
    assert row["episode_key"] == "KXDOGE15M-26DEC231200-00|no"
    assert row["coinflip_resolution"] == "terminal_veto"
    assert row["tte_bucket"] == "lt180"
    assert row["edge_bucket"] == "4.5_5.0"
    assert "core_50_65" in row["price_cohorts"]
    assert "doge_55_65" in row["price_cohorts"]
    assert row["depth_touch_contracts"] == 7.0
    assert row["depth_visible_contracts"] == 7.0
    assert row["quote_age_ms"] == 120
    assert row["spot_feed_source"] == "cf_rti"
    assert row["spot_feed_age_ms"] == 900


def test_control_edge_rows_log_but_sub_1c_and_late_boundaries_do_not(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert shadow.maybe_log_from_decision(
        decision=_decision(net_edge=0.025),
        route="taker",
        market_state=_state(),
    )
    assert shadow.maybe_log_from_decision(
        decision=_decision(net_edge=0.009, decision_id="cand-2:taker"),
        route="taker",
        market_state=_state(),
    ) is False
    assert shadow.maybe_log_from_decision(
        decision=_decision(net_edge=0.045, tte=300.0, decision_id="cand-3:taker"),
        route="taker",
        market_state=_state(),
    ) is False
    rows = _eval_rows(path)
    assert len(rows) == 1
    assert rows[0]["edge_bucket"] == "2.0_3.0"
    assert rows[0]["hard_net_edge_4c_pass"] is False
    assert rows[0]["promotion_eligible_pre_quote"] is False


def test_first_entry_dedupe_is_market_side_edge_bucket(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    first = _decision(net_edge=0.041)
    assert shadow.maybe_log_from_decision(decision=first, route="taker", market_state=_state())
    repeat = _decision(net_edge=0.041, decision_id="cand-1-repeat:taker")
    assert shadow.maybe_log_from_decision(decision=repeat, route="taker", market_state=_state()) is False
    higher_bucket = _decision(net_edge=0.046, decision_id="cand-1-higher:taker")
    assert shadow.maybe_log_from_decision(decision=higher_bucket, route="taker", market_state=_state())
    rows = _eval_rows(path)
    assert len(rows) == 2
    assert [row["edge_bucket"] for row in rows] == ["4.0_4.5", "4.5_5.0"]


def test_raw_block_is_required_even_when_post_exemption_side_key_absent(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    decision = _decision(raw_block=None)
    assert shadow.maybe_log_from_decision(decision=decision, route="taker", market_state=_state()) is False
    assert _eval_rows(path) == []


def test_non_taker_routes_are_not_logged(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    assert shadow.maybe_log_from_decision(decision=_decision(), route="maker", market_state=_state()) is False
    assert _eval_rows(path) == []


def test_concurrent_structural_blocks_are_recorded_for_joint_dedupe(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    jointly_blocked = _decision(net_edge=0.045, decision_id="cand-joint:taker")
    jointly_blocked.indicators["no_orbiter_block"] = "strike_orbiter_no"
    assert shadow.maybe_log_from_decision(
        decision=jointly_blocked, route="taker", market_state=_state()
    )
    rows = _eval_rows(path)
    assert len(rows) == 1
    row = rows[0]
    assert row["orbiter_block"] == "strike_orbiter_no"
    assert row["coinflip_only_structural_block"] is False
    assert sorted(row["concurrent_structural_blocks"]) == ["coinflip", "orbiter"]
    assert row["concurrent_structural_block_count"] == 2

    coinflip_only = _decision(
        net_edge=0.046,
        decision_id="cand-solo:taker",
        ticker="KXDOGE15M-26DEC231215-00",
    )
    assert shadow.maybe_log_from_decision(
        decision=coinflip_only, route="taker", market_state=_state()
    )
    rows = _eval_rows(path)
    assert len(rows) == 2
    solo = rows[1]
    assert solo["coinflip_only_structural_block"] is True
    assert solo["concurrent_structural_blocks"] == ["coinflip"]
    assert solo["orbiter_block"] is None


def test_persistence_sample_same_or_better_uses_executable_side_ask():
    state = _state()
    initial = 58.0
    sample = shadow.evaluate_persistence_sample(
        market_state=state,
        side="no",
        initial_ask_cents=initial,
        horizon_ms=250,
        created_mono=100.0,
        now_mono=100.25,
    )
    assert sample["current_ask_cents"] == 58.0
    assert sample["same_price"] is True
    assert sample["same_or_better"] is True
    assert sample["current_touch_depth_contracts"] == 7.0

    state.best_no_ask_cents = 57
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

    state.best_no_ask_cents = 59
    worse = shadow.evaluate_persistence_sample(
        market_state=state,
        side="no",
        initial_ask_cents=initial,
        horizon_ms=250,
        created_mono=100.0,
        now_mono=100.25,
    )
    assert worse["same_price"] is False
    assert worse["same_or_better"] is False
    assert worse["ask_change_cents"] == 1.0

    state.best_no_ask_cents = 58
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
    state.best_bid_cents = 42
    price, depth = shadow.side_ask_snapshot(state, "no")
    assert price == 58.0
    assert depth == 7.0


def test_quote_persistence_worker_emits_joinable_result(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("MERID_COINFLIP_LATE_SHADOW_PERSISTENCE_ENABLED", "1")
    probe_id = shadow.schedule_quote_persistence_probe(
        probe_id="probe-test-1",
        decision_id="cand-probe:taker",
        candidate_id="cand-probe",
        dedupe_key="KXDOGE15M-26DEC231200-00|no|4.0_4.5",
        asset="DOGE",
        ticker="KXDOGE15M-26DEC231200-00",
        side="no",
        initial_ask_cents=58.0,
        initial_touch_depth_contracts=7.0,
        market_state=_state(),
        horizons_ms=(5,),
    )
    assert probe_id == "probe-test-1"
    deadline = time.time() + 2.0
    rows = []
    while time.time() < deadline:
        if path.exists():
            rows = [
                json.loads(line)
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()
                and json.loads(line).get("type") == "coinflip_late_shadow_quote_persistence"
            ]
            if rows:
                break
        time.sleep(0.02)
    assert rows
    row = rows[0]
    assert row["probe_id"] == "probe-test-1"
    assert row["decision_id"] == "cand-probe:taker"
    assert row["horizons"]["5"]["same_or_better"] is True
    assert row["horizons"]["5"]["current_touch_depth_contracts"] == 7.0


def test_model_spot_age_remains_rti_when_binance_auxiliary_is_fresh(monkeypatch, tmp_path):
    path = _configure(monkeypatch, tmp_path)
    import merid.data.binance_spot_ws as spot_ws

    monkeypatch.setattr(
        spot_ws,
        "spot_feed_health",
        lambda: {
            "enabled": True,
            "running": True,
            "assets": {"DOGE": {"age_ms": 25, "price": 0.15}},
        },
    )
    assert shadow.maybe_log_from_decision(
        decision=_decision(),
        route="taker",
        market_state=_state(),
        rti_age_ms=900,
    )
    row = _eval_rows(path)[0]
    assert row["spot_feed_source"] == "cf_rti"
    assert row["spot_feed_age_ms"] == 900
    assert row["binance_spot_age_ms"] == 25
    assert row["binance_spot_feed_enabled"] is True
