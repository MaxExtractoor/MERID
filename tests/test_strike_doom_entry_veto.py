"""Regression tests for the strike-doom entry cushion veto (2026-12-19).

Measured over ~785 settled windows: entries at >=20bp adverse strike cushion
face settle-win rates far below the prices lanes pay — the lanes are blind
to physical strike distance, and the realized-fill sample (Dec 9-10) showed
entries at >=15bp adverse cushion going 1/15 for net -128c.

The veto is price-and-TTE aware: cheap lottery tickets under the measured
recovery ceiling survive; typical 30-40c lane entries above it die.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from merid.prediction.trade_decision import (
    _strike_doom_ceiling_cents,
    _strike_doom_veto_applies,
)


class StrikeDoomCeilingTests(unittest.TestCase):
    def test_ceiling_ladder_matches_measurement(self):
        self.assertEqual(_strike_doom_ceiling_cents(700.0), 26.8)
        self.assertEqual(_strike_doom_ceiling_cents(600.0), 26.8)
        self.assertEqual(_strike_doom_ceiling_cents(500.0), 13.6)
        self.assertEqual(_strike_doom_ceiling_cents(400.0), 13.6)
        self.assertEqual(_strike_doom_ceiling_cents(300.0), 7.9)
        self.assertEqual(_strike_doom_ceiling_cents(250.0), 7.9)
        self.assertEqual(_strike_doom_ceiling_cents(200.0), 7.2)
        self.assertEqual(_strike_doom_ceiling_cents(150.0), 4.8)
        self.assertEqual(_strike_doom_ceiling_cents(119.0), 0.6)
        self.assertEqual(_strike_doom_ceiling_cents(60.0), 0.6)

    def test_monotonic_nonincreasing_in_tte(self):
        vals = [_strike_doom_ceiling_cents(t) for t in (700, 500, 300, 240, 180, 120, 60)]
        for a, b in zip(vals, vals[1:]):
            self.assertGreaterEqual(a, b)


class StrikeDoomVetoTests(unittest.TestCase):
    def test_noise_band_never_vetoes(self):
        # 15bp adverse is inside the one-sigma noise band — no veto at any price
        self.assertFalse(_strike_doom_veto_applies(15.0, 100.0, 40.0, 4.0, 20.0))
        self.assertFalse(_strike_doom_veto_applies(19.9, 300.0, 90.0, 4.0, 20.0))

    def test_typical_lane_entries_vetoed_mid_window(self):
        # cheap_no-style 38c entry at 25bp adverse, TTE 200 (ceiling 7.2+4=11.2)
        self.assertTrue(_strike_doom_veto_applies(25.0, 200.0, 38.0, 4.0, 20.0))
        # late-taker 20c entry at 20bp adverse, TTE 150 (ceiling 4.8+4=8.8)
        self.assertTrue(_strike_doom_veto_applies(20.0, 150.0, 20.0, 4.0, 20.0))
        # early-window 38c entry at TTE 600 (ceiling 26.8+4=30.8) — 38 > 30.8
        self.assertTrue(_strike_doom_veto_applies(20.0, 600.0, 38.0, 4.0, 20.0))

    def test_cheap_lottery_survives(self):
        # 6c ticket at TTE 400 (ceiling 13.6+4=17.6) — under the ceiling
        self.assertFalse(_strike_doom_veto_applies(25.0, 400.0, 6.0, 4.0, 20.0))
        # 8c ticket at TTE 200 (ceiling 11.2) survives
        self.assertFalse(_strike_doom_veto_applies(25.0, 200.0, 8.0, 4.0, 20.0))

    def test_early_window_marginal_cases(self):
        # 28c at TTE 600 ceiling 30.8 — survives (28 < 30.8): recovery is real early
        self.assertFalse(_strike_doom_veto_applies(20.0, 600.0, 28.0, 4.0, 20.0))
        # 32c same setup — vetoed
        self.assertTrue(_strike_doom_veto_applies(20.0, 600.0, 32.0, 4.0, 20.0))

    def test_terminal_window_vetoed_nearly_always(self):
        # inside TTE 120 the measured recovery at >=20bp is 0.6% — a 5c ticket
        # exceeds even the terminal ceiling (0.6+4=4.6)
        self.assertTrue(_strike_doom_veto_applies(20.0, 100.0, 5.0, 4.0, 20.0))
        # 4c ticket still survives the arithmetic — honest price awareness
        self.assertFalse(_strike_doom_veto_applies(20.0, 100.0, 4.0, 4.0, 20.0))

    def test_zero_recovery_deep_terminal(self):
        # >=40bp inside TTE 180 measured 0/150 — ceiling collapses to zero, so
        # even small lottery tickets die (8c and 5c both vetoed)
        self.assertTrue(_strike_doom_veto_applies(45.0, 150.0, 8.0, 4.0, 20.0))
        self.assertTrue(_strike_doom_veto_applies(45.0, 150.0, 5.0, 4.0, 20.0))
        # but only inside the deep+terminal combination — same depth early keeps
        # the normal ceiling (measured recovery is real there)
        self.assertFalse(_strike_doom_veto_applies(45.0, 600.0, 5.0, 4.0, 20.0))


class StrikeDoomWiringTests(unittest.TestCase):
    """Integration-level: the veto is wired at the decision chokepoint and
    fails open.  The pure-Bachelier harness cannot organically select adverse-
    cushion candidates (the model itself knows the physics — production
    selections at depth require lane evidence overrides), so the wiring is
    pinned structurally."""

    def test_veto_wired_before_decision_construction(self):
        src = open(
            os.path.join(os.path.dirname(__file__), "..", "merid", "prediction", "trade_decision.py"),
            encoding="utf8",
        ).read()
        veto_pos = src.find("strike_doomed_entry")
        decision_pos = src.find("decision = TradeDecision(", veto_pos)
        self.assertGreater(veto_pos, 0)
        self.assertGreater(decision_pos, veto_pos)
        # fail-open semantics pinned
        self.assertIn("fail-open: never block entries on screen evaluation errors", src)



if __name__ == "__main__":
    unittest.main()
