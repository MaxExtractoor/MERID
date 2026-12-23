"""Deterministic per-window trade plan — unit tests.

Covers: $3 budget cap, integer centi-contract fit, contract/submission
quotas, per-asset cap, correlated same-side cap, TTE pacing with
carry-forward, pending reservation release, durable submission counting,
and deterministic candidate ordering.  No fills ledger / resting monitor
singletons exist in this process, so the authoritative committed scan
returns zeros — committed exposure under test is driven through the
plan's own pending reservation map plus monkeypatched scans.
"""

import asyncio
import os
import sys
import threading
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from merid.prediction import window_plan as wp
from merid.prediction import basket_direction as bd


@pytest.fixture(autouse=True)
def _plan_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MERID_WINDOW_PLAN_ENABLED", "1")
    monkeypatch.setenv("MERID_SCALP_EXECUTION_PROFILE", "legacy")
    monkeypatch.setenv("MERID_WINDOW_PLAN_BUDGET_USD", "3.00")
    monkeypatch.setenv("MERID_WINDOW_PLAN_MAX_CONTRACTS", "5")
    monkeypatch.setenv("MERID_WINDOW_PLAN_MAX_SUBMISSIONS", "6")
    monkeypatch.setenv("MERID_WINDOW_PLAN_ORDER_CAP_USD", "3.00")
    monkeypatch.setenv("MERID_WINDOW_PLAN_MAX_QTY_CC", "400")
    monkeypatch.setenv("MERID_WINDOW_PLAN_MIN_QTY_CC", "25")
    monkeypatch.setenv("MERID_WINDOW_PLAN_PER_ASSET_CAP_USD", "3.00")
    monkeypatch.setenv("MERID_WINDOW_PLAN_CORR_CAP_PCT", "0.75")
    monkeypatch.setenv("MERID_WINDOW_PLAN_CELL_SHARES", "0.35,0.45,0.20")
    monkeypatch.setenv("MERID_WINDOW_PLAN_PENDING_TTL_S", "45")
    monkeypatch.setenv("MERID_WINDOW_PLAN_LIFT_SIZING", "1")
    # Legacy deterministic lift tests opt into Kelly explicitly; do not
    # inherit the production .env Kelly-enabled sizing policy.
    monkeypatch.setenv("MERID_KELLY_SIZING_ENABLED", "0")
    monkeypatch.setenv("MERID_MAX_CONTRACTS_PER_ORDER", "4")
    monkeypatch.setenv("MERID_WINDOW_PLAN_STATE_PATH", str(tmp_path / "wp.json"))
    wp.reset_for_tests()
    bd.clear()
    yield
    wp.reset_for_tests()
    bd.clear()


def _no_committed():
    return Decimal("0"), 0, {}, {}, {}, True


def _pending_cost_real(st, now):
    """Real pending-cost total without the monitor/ledger reconciliation
    scan (no singletons in this process)."""
    total = Decimal("0")
    for p in st.pending.values():
        total += Decimal(str(p.get("cost_usd", 0) or 0))
    return total


def _patches(committed=None):
    return (
        patch.object(wp, "_committed_from_authoritative",
                     return_value=committed if committed is not None else _no_committed()),
        patch.object(wp, "_reconcile_pending", side_effect=_pending_cost_real),
        patch("merid.prediction.window_quota.quota_basket_leader_side",
              return_value=None),
    )


@pytest.mark.parametrize("profile,cap", [("conservative", 4), ("mixed", 6), ("aggressive", 11)])
def test_profile_preserves_shared_caps_and_leaves_mixed_capacity(monkeypatch, profile, cap):
    monkeypatch.setenv("MERID_SCALP_EXECUTION_PROFILE", profile)
    monkeypatch.setenv("MERID_WINDOW_PLAN_BUDGET_USD", "11")
    monkeypatch.setenv("MERID_WINDOW_PLAN_MAX_CONTRACTS", "11")
    monkeypatch.setenv("MERID_WINDOW_PLAN_ORDER_CAP_USD", "11")
    monkeypatch.setenv("MERID_WINDOW_PLAN_PER_ASSET_CAP_USD", "11")
    monkeypatch.setenv("MERID_WINDOW_PLAN_CORR_CAP_PCT", "1")
    monkeypatch.setenv("MERID_WINDOW_PLAN_MAX_QTY_CC", "1100")
    monkeypatch.setenv("MERID_MAX_CONTRACTS_PER_ORDER", "11")
    p1, p2, p3 = _patches()
    with p1, p2, p3, patch("merid.risk.global_slot_allocator.MAX_CONTRACTS_PER_ORDER", 11):
        first = wp.admit(
            ticker="KXBTC15M-26OCT251445-45", asset="BTC", side="yes",
            price_cents=90, requested_count=11, tte_s=500, decision_id="first", post_only=True,
        )
        second = wp.admit(
            ticker="KXETH15M-26OCT251445-45", asset="ETH", side="yes",
            price_cents=90, requested_count=11, tte_s=500, decision_id="second", post_only=True,
        )
    assert first[0] and first[1] == cap
    if profile == "mixed":
        assert second[0] and second[1] == 5
    if second[0]:
        assert first[1] + second[1] <= 11
        assert sum(Decimal(p[3]["reserved_usd"]) for p in (first, second)) <= 11
    else:
        assert profile == "aggressive" and second[2] == "window_plan_contract_cap"


def test_mixed_ignores_uncommitted_btc_but_honors_real_exposure(monkeypatch):
    monkeypatch.setenv("MERID_SCALP_EXECUTION_PROFILE", "mixed")
    monkeypatch.setenv("MERID_WINDOW_PLAN_ENFORCE_BASKET_LEADER", "1")
    bd.record_direction("BTC", "yes")
    p1, p2, p3 = _patches()
    with p1, p2, p3:
        ok, _, reason, _ = wp.admit(
            ticker="KXETH15M-26OCT251445-45", asset="ETH", side="no",
            price_cents=50, requested_count=1, tte_s=500, decision_id="independent",
        )
    assert ok, reason
    committed = (Decimal("0.5"), 100, {"BTC": Decimal("0.5")},
                 {"yes": Decimal("0.5")}, {"BTC": "yes"}, True)
    p1, p2, p3 = _patches(committed)
    with p1, p2, p3:
        ok, _, reason, _ = wp.admit(
            ticker="KXSOL15M-26OCT251445-45", asset="SOL", side="no",
            price_cents=50, requested_count=1, tte_s=500, decision_id="exposure",
        )
    assert not ok and reason == "window_plan_basket_dissenter"


def test_invalid_execution_profile_fails_closed():
    with pytest.raises(ValueError, match="Unknown scalp execution profile"):
        wp.execution_profile_settings("unbounded")


def test_admit_async_offloads_authoritative_scan(monkeypatch):
    loop_thread = threading.get_ident()
    scan_threads = []
    admission_threads = []

    def committed_scan(suffix):
        scan_threads.append(threading.get_ident())
        return _no_committed()

    def pending_cost(st, now):
        admission_threads.append(threading.get_ident())
        return Decimal("0")

    monkeypatch.setattr(wp, "_committed_from_authoritative", committed_scan)
    monkeypatch.setattr(wp, "_reconcile_pending", pending_cost)

    async def admit():
        return await wp.admit_async(
            ticker="KXBTC15M-26OCT251445-45",
            asset="BTC",
            side="yes",
            price_cents=50,
            requested_count=1,
            tte_s=500,
            decision_id="async-scan",
        )

    allowed, _, reason, _ = asyncio.run(admit())

    assert allowed, reason
    assert scan_threads and scan_threads[0] != loop_thread
    assert admission_threads == [loop_thread]


def test_budget_fit_and_lift():
    """90c taker: corr cap leaves a $2.25 same-side room ->
    floor(2.25/0.9063 * 100) = 248cc = 2.48 contracts (~$2.25)."""
    p1, p2, p3 = _patches()
    with p1, p2, p3:
        ok, count, reason, detail = wp.admit(
            ticker="KXBTC15M-26OCT251445-45", asset="BTC", side="yes",
            price_cents=90, requested_count=1.0, tte_s=500, decision_id="d1",
        )
    assert ok and reason == "window_plan_admitted"
    assert count == pytest.approx(2.48)
    assert float(detail["reserved_usd"]) <= 3.0


def test_no_lift_clamps_only(monkeypatch):
    monkeypatch.setenv("MERID_WINDOW_PLAN_LIFT_SIZING", "0")
    p1, p2, p3 = _patches()
    with p1, p2, p3:
        ok, count, _, _ = wp.admit(
            ticker="KXBTC15M-26OCT251445-45", asset="BTC", side="yes",
            price_cents=90, requested_count=1.0, tte_s=500, decision_id="d1",
        )
    assert ok and count == 1.0


def test_bounded_lane_never_lifted():
    p1, p2, p3 = _patches()
    with p1, p2, p3:
        ok, count, _, _ = wp.admit(
            ticker="KXBTC15M-26OCT251445-45", asset="BTC", side="yes",
            price_cents=90, requested_count=1.0, tte_s=500,
            decision_id="d1", allow_lift=False,
        )
    assert ok and count == 1.0


def test_budget_exhausted():
    """$2.90 already committed on the NO side: only $0.10 room -> no size."""
    committed = (Decimal("2.90"), 300, {"SOL": Decimal("2.90")}, {"no": Decimal("2.90")}, {"SOL": "no"}, True)
    p1, p2, p3 = _patches(committed)
    with p1, p2, p3:
        ok, count, reason, _ = wp.admit(
            ticker="KXETH15M-26OCT251445-45", asset="ETH", side="yes",
            price_cents=90, requested_count=1.0, tte_s=500, decision_id="d2",
        )
    assert not ok and reason == "window_plan_no_size"
    assert count == 0.0


def test_corr_cap_same_side_blocks_opposite_allows(monkeypatch):
    """$2.25 same-side committed: another YES admission is corr-capped,
    a NO admission fits in the remaining $0.75."""
    monkeypatch.setenv("MERID_WINDOW_PLAN_ENFORCE_BASKET_LEADER", "0")
    monkeypatch.setenv("MERID_WINDOW_PLAN_CORR_CAP_PCT", "0.75")
    committed = (Decimal("2.25"), 250, {"BTC": Decimal("2.25")}, {"yes": Decimal("2.25")}, {"BTC": "yes"}, True)
    p1, p2, p3 = _patches(committed)
    with p1, p2, p3:
        ok_yes, _, reason_yes, _ = wp.admit(
            ticker="KXETH15M-26OCT251445-45", asset="ETH", side="yes",
            price_cents=60, requested_count=1.0, tte_s=500, decision_id="dy",
        )
        ok_no, count_no, reason_no, _ = wp.admit(
            ticker="KXETH15M-26OCT251445-45", asset="ETH", side="no",
            price_cents=60, requested_count=1.0, tte_s=500, decision_id="dn",
        )
    assert not ok_yes and reason_yes == "window_plan_corr_cap"
    assert ok_no and reason_no == "window_plan_admitted"
    # $0.75 room at ~$0.617/ct -> floor(0.75/0.6168*100)=121cc = 1.21 contracts
    assert count_no == pytest.approx(1.21)


def test_basket_leader_dissenter():
    """When BTC has committed YES this window, sibling alts (ETH, SOL, XRP, DOGE)
    are forbidden from trading NO (fighting the basket leader)."""
    committed = (Decimal("1.00"), 100, {"BTC": Decimal("1.00")}, {"yes": Decimal("1.00")}, {"BTC": "yes"}, True)
    p1, p2, p3 = _patches(committed)
    with p1, p2, p3:
        # Sibling on same side (YES) is allowed
        ok_same, _, reason_same, _ = wp.admit(
            ticker="KXETH15M-26OCT251445-45", asset="ETH", side="yes",
            price_cents=60, requested_count=1.0, tte_s=500, decision_id="d_same",
        )
        # Sibling on opposite side (NO) is vetoed as dissenter
        ok_opp, _, reason_opp, det = wp.admit(
            ticker="KXSOL15M-26OCT251445-45", asset="SOL", side="no",
            price_cents=60, requested_count=1.0, tte_s=500, decision_id="d_opp",
        )
        # BTC itself on any side is never vetoed by the leader rule
        ok_btc, _, _, _ = wp.admit(
            ticker="KXBTC15M-26OCT251445-45", asset="BTC", side="no",
            price_cents=60, requested_count=1.0, tte_s=500, decision_id="d_btc",
        )
    assert ok_same and reason_same == "window_plan_admitted"
    assert not ok_opp and reason_opp == "window_plan_basket_dissenter"
    assert det.get("leader_side") == "yes" and det.get("candidate_side") == "no"
    assert det.get("leader_source") == "committed"
    assert ok_btc


def test_basket_leader_live_read_veto():
    """BTC with no committed exposure but a fresh live directional read
    (r60/confirmed-label stamped by agent evaluation) still vetoes
    dissenting siblings; an undirected leader fails open."""
    bd.record_direction("BTC", "no", source="agent_r60")
    p1, p2, p3 = _patches()
    with p1, p2, p3:
        ok_opp, _, reason_opp, det = wp.admit(
            ticker="KXETH15M-26OCT251445-45", asset="ETH", side="yes",
            price_cents=60, requested_count=1.0, tte_s=500, decision_id="lv_opp",
        )
        ok_same, _, reason_same, _ = wp.admit(
            ticker="KXSOL15M-26OCT251445-45", asset="SOL", side="no",
            price_cents=60, requested_count=1.0, tte_s=500, decision_id="lv_same",
        )
    assert not ok_opp and reason_opp == "window_plan_basket_dissenter"
    assert det.get("leader_source") == "live"
    assert ok_same and reason_same == "window_plan_admitted"

    # Fresh but undirected read -> no veto (fail open to independence).
    bd.clear()
    bd.record_direction("BTC", None, source="agent_r60")
    p1, p2, p3 = _patches()
    with p1, p2, p3:
        ok, _, reason, _ = wp.admit(
            ticker="KXETH15M-26OCT251445-45", asset="ETH", side="yes",
            price_cents=60, requested_count=1.0, tte_s=500, decision_id="lv_open",
        )
    assert ok and reason == "window_plan_admitted"


def test_basket_leader_committed_outranks_live():
    """A committed BTC direction binds over a conflicting fresh live read:
    the emitted-record discipline is whole-window, per the documented
    0430-window loss the veto was built for."""
    bd.record_direction("BTC", "no", source="agent_r60")  # live says down
    committed = (Decimal("1.00"), 100, {"BTC": Decimal("1.00")}, {"yes": Decimal("1.00")}, {"BTC": "yes"}, True)
    p1, p2, p3 = _patches(committed)
    with p1, p2, p3:
        ok_opp, _, reason_opp, det = wp.admit(
            ticker="KXETH15M-26OCT251445-45", asset="ETH", side="no",
            price_cents=60, requested_count=1.0, tte_s=500, decision_id="c_opp",
        )
    assert not ok_opp and reason_opp == "window_plan_basket_dissenter"
    assert det.get("leader_side") == "yes" and det.get("leader_source") == "committed"


def test_basket_leader_disabled(monkeypatch):
    monkeypatch.setenv("MERID_WINDOW_PLAN_ENFORCE_BASKET_LEADER", "0")
    committed = (Decimal("1.00"), 100, {"BTC": Decimal("1.00")}, {"yes": Decimal("1.00")}, {"BTC": "yes"}, True)
    p1, p2, p3 = _patches(committed)
    with p1, p2, p3:
        ok, _, reason, _ = wp.admit(
            ticker="KXETH15M-26OCT251445-45", asset="ETH", side="no",
            price_cents=60, requested_count=1.0, tte_s=500, decision_id="off1",
        )
    assert ok and reason == "window_plan_admitted"


def test_per_asset_cap():
    committed = (Decimal("1.80"), 200, {"BTC": Decimal("1.80")}, {"yes": Decimal("1.80")}, {"BTC": "yes"}, True)
    p1, p2, p3 = _patches(committed)
    with p1, p2, p3, patch.object(wp, "plan_per_asset_cap_usd", return_value=Decimal("2.00")):
        ok, count, reason, detail = wp.admit(
            ticker="KXBTC15M-26OCT251445-45", asset="BTC", side="yes",
            price_cents=90, requested_count=1.0, tte_s=500, decision_id="d1",
        )
    # $0.20 asset room at ~$0.91/ct -> 0 contracts fit under the asset cap
    assert not ok and reason == "window_plan_no_size"


def test_submission_cap_and_pacing():
    """Cell allowances: early(>300s)=2, mid(120-300)=4, late(<=120)=6."""
    st = wp._get_state("26OCT251445")
    st.submissions = 2  # early allowance exhausted
    p1, p2, p3 = _patches()
    with p1, p2, p3:
        ok_early, _, reason_early, _ = wp.admit(
            ticker="KXBTC15M-26OCT251445-45", asset="BTC", side="yes",
            price_cents=50, requested_count=1.0, tte_s=500, decision_id="e3",
        )
        ok_mid, count_mid, reason_mid, _ = wp.admit(
            ticker="KXBTC15M-26OCT251445-45", asset="BTC", side="yes",
            price_cents=50, requested_count=1.0, tte_s=200, decision_id="m1",
        )
    assert not ok_early and reason_early == "window_plan_pacing"
    assert ok_mid and reason_mid == "window_plan_admitted"

    st2 = wp._get_state("26OCT251445")
    st2.submissions = 6
    p3, p4, p5 = _patches()
    with p3, p4, p5:
        ok, _, reason, _ = wp.admit(
            ticker="KXBTC15M-26OCT251445-45", asset="BTC", side="yes",
            price_cents=50, requested_count=1.0, tte_s=60, decision_id="l1",
        )
    assert not ok and reason == "window_plan_submission_cap"


def test_contract_cap():
    committed = (Decimal("1.0"), 500, {}, {}, {}, True)  # 5.00 contracts already open
    p1, p2, p3 = _patches(committed)
    with p1, p2, p3:
        ok, _, reason, _ = wp.admit(
            ticker="KXBTC15M-26OCT251445-45", asset="BTC", side="yes",
            price_cents=20, requested_count=1.0, tte_s=500, decision_id="d1",
        )
    assert not ok and reason == "window_plan_contract_cap"


def test_record_submission_durable_and_release(tmp_path):
    p1, p2, p3 = _patches()
    with p1, p2, p3:
        ok, _, _, _ = wp.admit(
            ticker="KXBTC15M-26OCT251445-45", asset="BTC", side="yes",
            price_cents=90, requested_count=1.0, tte_s=500, decision_id="d1",
        )
        assert ok
        wp.record_submission("d1", client_order_id="coid_1", ticker="KXBTC15M-26OCT251445-45")
    st = wp._get_state("26OCT251445")
    assert st.submissions == 1
    # Restart simulation: state reloads the durable count for this window.
    wp.reset_for_tests()
    st2 = wp._get_state("26OCT251445")
    assert st2.submissions == 1
    assert "coid_1" in st2.submitted_ids

    # Pre-wire death releases the budget reservation.
    p3, p4, p5 = _patches()
    with p3, p4, p5:
        ok2, _, _, _ = wp.admit(
            ticker="KXETH15M-26OCT251445-45", asset="ETH", side="no",
            price_cents=50, requested_count=1.0, tte_s=500, decision_id="d2",
        )
        assert ok2
        wp.release_reservation("d2")
        st3 = wp._get_state("26OCT251445")
        assert "d2" not in st3.pending


def test_terminal_zero_fill_release_and_wire_attempt_detection():
    """Router-side terminal zero-fill outcomes free budget immediately.

    The 2026-12-22 live replay showed a pre-submit router veto leave a 0.5ct
    reservation in place for the 45s pending TTL, blocking three later valid
    retries as window_plan_no_size.  Terminal zero-fill is certain — no
    resting order or fill can materialize — so it must not wait for the TTL.
    """
    p1, p2, p3 = _patches()
    with p1, p2, p3:
        ok, _, _, _ = wp.admit(
            ticker="KXBTC15M-26OCT251445-45", asset="BTC", side="yes",
            price_cents=90, requested_count=1.0, tte_s=500, decision_id="dz",
        )
        assert ok
        st = wp._get_state("26OCT251445")
        assert "dz" in st.pending

        terminal_zero = SimpleNamespace(
            is_terminal=True,
            has_execution=False,
            requires_recovery=False,
            submission_attempted=False,
            exchange_request_sent=False,
        )
        assert wp.order_result_wire_attempted(terminal_zero) is False
        assert wp.release_terminal_zero_fill_reservation("dz", terminal_zero) is True
        assert "dz" not in st.pending

        wire_ioc = SimpleNamespace(
            is_terminal=True,
            has_execution=False,
            requires_recovery=False,
            submission_attempted=True,
            exchange_request_sent=True,
        )
        assert wp.order_result_wire_attempted(wire_ioc) is True

        intent = SimpleNamespace(
            _final_wire_client_order_id="wire_final",
            _wire_client_order_id="wire_retry",
            client_order_id="wire_intent",
        )
        assert wp.order_result_wire_client_order_id(wire_ioc, intent) == "wire_final"
        result_with_wire = SimpleNamespace(wire_client_order_id="wire_result")
        assert wp.order_result_wire_client_order_id(result_with_wire, intent) == "wire_result"
        assert wp.order_result_wire_client_order_id(None, None) is None


def test_terminal_zero_fill_release_protects_live_or_unknown_exposure():
    p1, p2, p3 = _patches()
    with p1, p2, p3:
        ok, _, _, _ = wp.admit(
            ticker="KXBTC15M-26OCT251445-45", asset="BTC", side="yes",
            price_cents=90, requested_count=1.0, tte_s=500, decision_id="dlive",
        )
        assert ok
        st = wp._get_state("26OCT251445")

        resting = SimpleNamespace(is_terminal=False, has_execution=False, requires_recovery=False)
        assert wp.release_terminal_zero_fill_reservation("dlive", resting) is False
        assert "dlive" in st.pending

        partial = SimpleNamespace(is_terminal=True, has_execution=True, requires_recovery=False)
        assert wp.release_terminal_zero_fill_reservation("dlive", partial) is False
        assert "dlive" in st.pending

        unknown = SimpleNamespace(is_terminal=False, has_execution=False, requires_recovery=True)
        assert wp.release_terminal_zero_fill_reservation("dlive", unknown) is False
        assert "dlive" in st.pending

        unacked_wire = SimpleNamespace(
            is_terminal=True,
            has_execution=False,
            requires_recovery=False,
            submission_attempted=True,
            exchange_request_sent=True,
            exchange_ack_received=False,
        )
        assert wp.release_terminal_zero_fill_reservation("dlive", unacked_wire) is False
        assert "dlive" in st.pending

        acked_zero_fill = SimpleNamespace(
            is_terminal=True,
            has_execution=False,
            requires_recovery=False,
            submission_attempted=True,
            exchange_request_sent=True,
            exchange_ack_received=True,
        )
        assert wp.release_terminal_zero_fill_reservation("dlive", acked_zero_fill) is True
        assert "dlive" not in st.pending

        ok, _, _, _ = wp.admit(
            ticker="KXBTC15M-26OCT251445-45", asset="BTC", side="yes",
            price_cents=90, requested_count=1.0, tte_s=500, decision_id="dprewire",
        )
        assert ok
        st = wp._get_state("26OCT251445")
        prewire_not_submitted = SimpleNamespace(
            status="not_submitted",
            is_terminal=False,
            has_execution=False,
            requires_recovery=False,
            submission_attempted=False,
            exchange_request_sent=False,
            exchange_ack_received=False,
        )
        assert wp.release_terminal_zero_fill_reservation("dprewire", prewire_not_submitted) is True
        assert "dprewire" not in st.pending


def test_sort_deterministic():
    cands = [
        {"ticker": "KXSOL15M-26OCT251445-45", "edge_pct": 0.05, "confidence": 0.9, "candidate_id": "c3"},
        {"ticker": "KXBTC15M-26OCT251445-45", "edge_pct": 0.07, "confidence": 0.5, "candidate_id": "c1"},
        {"ticker": "KXETH15M-26OCT251445-45", "edge_pct": 0.07, "confidence": 0.5, "candidate_id": "c2"},
    ]
    out = wp.sort_candidates(cands)
    # equal edge -> confidence tie -> candidate_id tie-break keeps order stable
    assert [c["candidate_id"] for c in out] == ["c1", "c2", "c3"]
    out2 = wp.sort_candidates(reversed(cands))
    assert [c["candidate_id"] for c in out2] == ["c1", "c2", "c3"]


def test_disabled_passthrough_not_used_here():
    # plan_enabled is checked by callers; module functions still behave when
    # invoked directly — the flag gates call sites, not the math.
    assert wp.plan_enabled() is True


def test_order_and_asset_caps_derive_from_loss_budget_when_env_unset(monkeypatch):
    """2026-12-23 regression: the static $0.50 per-order/per-asset pins silently
    resized every entry back to bounded-tuition sizes after the per-trade loss
    budget became equity-scaled (live: count=1.02 -> 0.51 at 97c,
    room_usd=0.5000).  For a binary buy, worst-case loss = entry cost, so the
    plan's notional ceilings must DERIVE from the same equity-scaled budget
    when no explicit env override is set."""
    monkeypatch.delenv("MERID_WINDOW_PLAN_ORDER_CAP_USD", raising=False)
    monkeypatch.delenv("MERID_WINDOW_PLAN_PER_ASSET_CAP_USD", raising=False)

    # Equity unavailable (cold cache): conservative static-50c fallback,
    # matching the loss budget's own fallback semantics.
    monkeypatch.setattr(
        "merid.prediction.unified_sizing._cached_total_equity_usd", lambda: None
    )
    assert wp.plan_order_cap_usd() == Decimal("0.5")
    assert wp.plan_per_asset_cap_usd() == Decimal("0.5")

    # Warm equity: caps scale with the budget (clamped by floor/ceiling).
    monkeypatch.setattr(
        "merid.prediction.unified_sizing._cached_total_equity_usd", lambda: 19.97
    )
    order_cap = wp.plan_order_cap_usd()
    asset_cap = wp.plan_per_asset_cap_usd()
    assert order_cap == asset_cap
    # 5% of $19.97 = $0.9985 — double the legacy static cap.
    assert abs(float(order_cap) - 0.9985) < 1e-9

    # Larger account: ceiling clamp at 500c = $5.00.
    monkeypatch.setattr(
        "merid.prediction.unified_sizing._cached_total_equity_usd", lambda: 200.0
    )
    assert wp.plan_order_cap_usd() == Decimal("5.0")

    # Tiny account: floor clamp at 25c = $0.25.
    monkeypatch.setattr(
        "merid.prediction.unified_sizing._cached_total_equity_usd", lambda: 2.0
    )
    assert wp.plan_order_cap_usd() == Decimal("0.25")


def test_order_cap_explicit_env_overrides_outright(monkeypatch):
    """An explicit env value wins outright — the loss budget independently
    binds upstream in decision/sizing, so the plan knob cannot actually
    loosen per-trade worst-case loss; it exists to tighten or decouple."""
    monkeypatch.setattr(
        "merid.prediction.unified_sizing._cached_total_equity_usd", lambda: 19.97
    )
    monkeypatch.setenv("MERID_WINDOW_PLAN_ORDER_CAP_USD", "3.00")
    monkeypatch.setenv("MERID_WINDOW_PLAN_PER_ASSET_CAP_USD", "0.30")
    assert wp.plan_order_cap_usd() == Decimal("3.0")
    assert wp.plan_per_asset_cap_usd() == Decimal("0.3")
