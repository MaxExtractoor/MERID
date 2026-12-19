"""Regression tests for the measurement-backed doom-salvage exit (2026-12-19).

Pins the behavior of position_monitor._evaluate_doom_salvage at the winning
parameter-sweep configuration: cushion >=20bp against the held side,
persisted ~18s (time-based), TTE (120, 180], deep-breach >=30bp immediate,
salvage floor 6c — 99%+ measured precision at ~49% loser capture.

The XRP-2030 failure mode: NO@35 collapsed mid-window with no exit path and
rode to zero behind an empty terminal book.  These tests pin the trigger,
the symmetry, the fail-closed inputs, and the plumbing exemptions that keep
the salvage from being re-gated by the envelope, EV gate, or breakeven floor.
"""
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

os.environ.setdefault("MERID_DISABLE_LOSS_STOPS", "1")
os.environ.setdefault("MERID_LOSS_EXITS_ENABLED", "0")

from merid.position_management.position_monitor import (
    _evaluate_doom_salvage,
    _doom_asset_from_market,
)
from merid.position_management.exit_policy import ExitReason

STRIKE = 0.7793  # the real KXXRP15M-26DEC182030 window strike


class _FakeObs:
    def __init__(self, value, age_ms=250):
        self.value = value
        self.age_ms = age_ms


class _FakeState:
    def __init__(self, strike):
        self.window_strike_price = strike
        self.strike_price = strike


class _FakeStore:
    def __init__(self, state):
        self._state = state

    def get(self, market_id):
        return self._state


class _FakeSnapshot:
    def __init__(self, bid):
        self.own_side_bid_cents = bid


class _FakeSide:
    def __init__(self, v):
        self.value = v


class _FakePosition:
    def __init__(self, market_id="KXXRP15M-26DEC182030-30", side="no"):
        self.position_id = "testpos123"
        self.market_id = market_id
        self.side = _FakeSide(side)
        self.outcome_side = side
        self.thesis_side = side


def _spot(cushion_bps, strike=STRIKE):
    """Spot at a cushion AGAINST a NO position (positive = above strike)."""
    return strike * (1 + cushion_bps * 1e-4)


class DoomSalvageTests(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ, {"MERID_DOOM_SALVAGE_ENABLED": "1"})
        self._env.start()
        self.addCleanup(self._env.stop)

    def _patched(self, spot, strike=STRIKE):
        obs = _FakeObs(spot)
        store = _FakeStore(_FakeState(strike))
        return (
            mock.patch("merid.data.cf_rti_adapter.get_live_rti", return_value=obs),
            mock.patch(
                "merid.event_venues.kalshi.market_state.get_kalshi_market_state_store",
                return_value=store,
            ),
        )

    def _drive(self, pos, snap, tte, spot, strike=STRIKE, evals=1, age_breach_s=0.0):
        """Run evals; optionally backdate the breach timestamp after eval 1
        so the persistence wait is satisfied."""
        p_rti, p_store = self._patched(spot, strike)
        result = None
        with p_rti, p_store:
            for i in range(evals):
                result = _evaluate_doom_salvage(pos, snap, tte)
                if age_breach_s and getattr(pos, "_doom_first_breach_ts", None):
                    pos._doom_first_breach_ts = time.time() - age_breach_s
        return result

    def test_asset_from_market(self):
        self.assertEqual(_doom_asset_from_market("KXXRP15M-26DEC182030-30"), "XRP")
        self.assertEqual(_doom_asset_from_market("KXBTC15M-x"), "BTC")
        self.assertIsNone(_doom_asset_from_market("SOMETHING-ELSE"))

    def test_xrp_failure_mode_fires(self):
        """The 2030-window shape: NO position, spot 25bp through strike at
        TTE 170, book bidding 15c, breach persisted — must salvage."""
        pos = _FakePosition(side="no")
        result = self._drive(pos, _FakeSnapshot(bid=15), 170.0, _spot(25), evals=2, age_breach_s=30)
        self.assertIsNotNone(result)
        self.assertGreaterEqual(result["cushion_bps"], 20)
        self.assertEqual(result["executable_bid_cents"], 15)

    def test_yes_side_mirror_fires(self):
        """YES position with spot below strike — symmetric cushion."""
        pos = _FakePosition(market_id="KXBTC15M-26DEC182030-30", side="yes")
        strike = 70000.0
        spot = strike * (1 - 25e-4)  # 25bp below strike — against YES
        result = self._drive(pos, _FakeSnapshot(bid=18), 160.0, spot, strike=strike, evals=2, age_breach_s=30)
        self.assertIsNotNone(result)
        self.assertGreaterEqual(result["cushion_bps"], 20)

    def test_winning_position_does_not_fire(self):
        pos = _FakePosition(side="no")
        result = self._drive(pos, _FakeSnapshot(bid=60), 170.0, _spot(-30), evals=3, age_breach_s=30)
        self.assertIsNone(result)

    def test_shallow_cushion_never_fires(self):
        """The measured-catastrophic zone: 12-19bp is one-sigma chop noise
        with 80%+ false-fire rates.  The trigger must not exist there."""
        pos = _FakePosition(side="no")
        result = self._drive(pos, _FakeSnapshot(bid=15), 170.0, _spot(15), evals=3, age_breach_s=60)
        self.assertIsNone(result)

    def test_tte_window_bounds(self):
        strike = STRIKE
        spot = _spot(25)
        # too early — outside the measured window
        pos1 = _FakePosition(side="no")
        self.assertIsNone(self._drive(pos1, _FakeSnapshot(bid=15), 300.0, spot, evals=2, age_breach_s=30))
        # too late — the terminal window owns TTE<=120
        pos2 = _FakePosition(side="no")
        self.assertIsNone(self._drive(pos2, _FakeSnapshot(bid=15), 110.0, spot, evals=2, age_breach_s=30))
        # boundary: strictly inside fires
        pos3 = _FakePosition(side="no")
        self.assertIsNotNone(self._drive(pos3, _FakeSnapshot(bid=15), 179.0, spot, evals=2, age_breach_s=30))
        # 181-240 is the measurement-falsified band (marginal precision ~78%,
        # negative marginal EV) — must NOT fire
        pos4 = _FakePosition(side="no")
        self.assertIsNone(self._drive(pos4, _FakeSnapshot(bid=15), 200.0, spot, evals=2, age_breach_s=30))

    def test_bid_floor(self):
        pos = _FakePosition(side="no")
        self.assertIsNone(self._drive(pos, _FakeSnapshot(bid=4), 170.0, _spot(25), evals=2, age_breach_s=30))
        pos2 = _FakePosition(side="no")
        self.assertIsNotNone(self._drive(pos2, _FakeSnapshot(bid=6), 170.0, _spot(25), evals=2, age_breach_s=30))

    def test_time_based_persistence(self):
        """Shallow-deep breach (20-30bp) must hold for the persistence
        window — first eval never fires, backdated breach does."""
        pos = _FakePosition(side="no")
        snap = _FakeSnapshot(bid=15)
        spot = _spot(25)
        # first eval — breach just started, no fire
        self.assertIsNone(self._drive(pos, snap, 170.0, spot, evals=1))
        # simulate 30s of persistence — fires on the next eval
        pos._doom_first_breach_ts = time.time() - 30
        p_rti, p_store = self._patched(spot)
        with p_rti, p_store:
            self.assertIsNotNone(_evaluate_doom_salvage(pos, snap, 170.0))

    def test_persistence_resets_when_cushion_recovers(self):
        pos = _FakePosition(side="no")
        snap = _FakeSnapshot(bid=15)
        obs = _FakeObs(_spot(25))
        store = _FakeStore(_FakeState(STRIKE))
        with mock.patch("merid.data.cf_rti_adapter.get_live_rti", return_value=obs), mock.patch(
            "merid.event_venues.kalshi.market_state.get_kalshi_market_state_store",
            return_value=store,
        ):
            self.assertIsNone(_evaluate_doom_salvage(pos, snap, 170.0))  # breach starts
            self.assertIsNotNone(pos._doom_first_breach_ts)
            obs.value = _spot(5)  # cushion collapses — reset
            self.assertIsNone(_evaluate_doom_salvage(pos, snap, 170.0))
            self.assertIsNone(pos._doom_first_breach_ts)
            obs.value = _spot(25)  # breach restarts — clock restarts
            self.assertIsNone(_evaluate_doom_salvage(pos, snap, 170.0))
            pos._doom_first_breach_ts = time.time() - 30
            self.assertIsNotNone(_evaluate_doom_salvage(pos, snap, 170.0))

    def test_deep_breach_fires_immediately(self):
        """>=30bp: 100% measured precision across the sweep — no wait."""
        pos = _FakePosition(side="no")
        snap = _FakeSnapshot(bid=15)
        p_rti, p_store = self._patched(_spot(35))
        with p_rti, p_store:
            self.assertIsNotNone(_evaluate_doom_salvage(pos, snap, 170.0))

    def test_fail_closed_on_missing_inputs(self):
        pos = _FakePosition(side="no")
        snap = _FakeSnapshot(bid=15)
        spot = _spot(30)
        # no RTI observation at all
        with mock.patch("merid.data.cf_rti_adapter.get_live_rti", return_value=None):
            self.assertIsNone(_evaluate_doom_salvage(pos, snap, 170.0))
        # stale RTI
        obs = _FakeObs(spot, age_ms=9000)
        store = _FakeStore(_FakeState(STRIKE))
        with mock.patch("merid.data.cf_rti_adapter.get_live_rti", return_value=obs), mock.patch(
            "merid.event_venues.kalshi.market_state.get_kalshi_market_state_store",
            return_value=store,
        ):
            self.assertIsNone(_evaluate_doom_salvage(pos, snap, 170.0))
        # missing strike
        obs2 = _FakeObs(spot)
        with mock.patch("merid.data.cf_rti_adapter.get_live_rti", return_value=obs2), mock.patch(
            "merid.event_venues.kalshi.market_state.get_kalshi_market_state_store",
            return_value=_FakeStore(_FakeState(None)),
        ):
            self.assertIsNone(_evaluate_doom_salvage(pos, snap, 170.0))
        # missing bid
        self.assertIsNone(self._drive(pos, _FakeSnapshot(bid=None), 170.0, spot, evals=1))

    def test_refire_throttle(self):
        """2026-12-19: NOT one-shot.  A first fire that dies unfilled must not
        permanently disable salvage — the re-fire loop is the chase mechanism
        the time-critical-exit literature prescribes.  Inside the throttle
        window the trigger is suppressed; past it the trigger re-fires."""
        import time as _time
        pos = _FakePosition(side="no")
        # fired 5s ago — inside the 15s throttle: suppressed
        pos._doom_salvage_last_fire_ts = _time.time() - 5
        self.assertIsNone(self._drive(pos, _FakeSnapshot(bid=15), 170.0, _spot(30), evals=1))
        # fired 20s ago — past the throttle: re-fires (the chase)
        pos._doom_salvage_last_fire_ts = _time.time() - 20
        # breach persistence state must already be established so the re-fire
        # does not re-wait the persistence window
        pos._doom_first_breach_ts = _time.time() - 20
        self.assertIsNotNone(self._drive(pos, _FakeSnapshot(bid=15), 170.0, _spot(30), evals=1))

    def test_legacy_one_shot_flag_ignored(self):
        """The retired one-shot latch must not suppress the trigger — positions
        carrying the old attribute (e.g. deserialized state) still salvage."""
        import time as _time
        pos = _FakePosition(side="no")
        pos._doom_salvage_fired = True
        pos._doom_first_breach_ts = _time.time() - 20
        self.assertIsNotNone(self._drive(pos, _FakeSnapshot(bid=15), 170.0, _spot(30), evals=1))

    def test_disabled_flag(self):
        with mock.patch.dict(os.environ, {"MERID_DOOM_SALVAGE_ENABLED": "0"}):
            pos = _FakePosition(side="no")
            self.assertIsNone(self._drive(pos, _FakeSnapshot(bid=15), 170.0, _spot(30), evals=1))


class DoomSalvagePlumbingTests(unittest.TestCase):
    """The exit-reason plumbing: the salvage must never be re-gated."""

    def test_canonical_classification_operational(self):
        from merid.event_venues.kalshi.settlement_aligned_exit import classify_exit_reason, ExitClass
        orig, canon, cls = classify_exit_reason("doom_salvage")
        self.assertEqual(canon, "doom_salvage")
        self.assertEqual(cls, ExitClass.OPERATIONAL)

    def test_envelope_does_not_gate(self):
        from merid.event_venues.kalshi.settlement_aligned_exit import exit_envelope_allows
        allows, detail = exit_envelope_allows("doom_salvage", 15, 200, entry_price_cents=35)
        self.assertTrue(allows)

    def test_breakeven_floor_exempt(self):
        """The XRP-2030 regression pin: selling at 12c with a 35c entry must
        not be suppressed by the entry-anchor floor — that suppression IS the
        trapped-to-zero bug."""
        from merid.event_venues.kalshi.stop_candidate import loss_sell_blocked
        blocked = loss_sell_blocked(ExitReason.DOOM_SALVAGE, 12, 35, hold_value_cents=6)
        self.assertFalse(blocked)

    def test_priority_outranks_profit_family(self):
        from merid.position_management.exit_decision import get_priority_for_reason
        doom = get_priority_for_reason(ExitReason.DOOM_SALVAGE)
        tp = get_priority_for_reason(ExitReason.TAKE_PROFIT)
        self.assertGreater(doom.value, tp.value)

    def test_quarantine_allowed(self):
        from merid.position_management.exit_policy import is_exit_reason_allowed_for_quarantine
        self.assertTrue(is_exit_reason_allowed_for_quarantine(ExitReason.DOOM_SALVAGE))


if __name__ == "__main__":
    unittest.main()
