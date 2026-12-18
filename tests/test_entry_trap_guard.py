"""Regression tests for the shared entry-trap gate (2026-10-20 audit).

The gate generalizes the quota-lane book-drop veto to every emitted lane
and adds the sticky-calibration veto, flat/trap mid-regime veto, and the
same-direction basket cap.  All functions under test are pure; the basket
registry is process-local and reset per test.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from merid.prediction import entry_trap_guard as etg
from merid.prediction import window_quota as wq


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Pin all guard knobs so repo .env values cannot leak in."""
    monkeypatch.setenv("MERID_ENTRY_TRAP_VETO_ENABLED", "1")
    monkeypatch.setenv("MERID_ENTRY_TRAP_LOOKBACK_S", "45")
    monkeypatch.setenv("MERID_ENTRY_TRAP_DROP_C", "5.0")
    monkeypatch.setenv("MERID_ENTRY_TRAP_STICKY_P_DROP_C", "3.0")
    monkeypatch.setenv("MERID_ENTRY_TRAP_STICKY_P_DROP_PINNED_FAV_C", "5.0")
    monkeypatch.setenv("MERID_ENTRY_TRAP_STICKY_P_MAX_DP", "0.02")
    monkeypatch.setenv("MERID_ENTRY_TRAP_EXEMPT_LANES", "settlement_convergence")
    monkeypatch.setenv(
        "MERID_ENTRY_TRAP_FLAT_EXEMPT_LANES",
        "settlement_convergence,pinned_fav",
    )
    monkeypatch.setenv("MERID_ENTRY_FLAT_TRAP_ENABLED", "1")
    monkeypatch.setenv("MERID_BASKET_SAME_SIDE_MAX", "2")
    etg._reset_registry_for_tests()
    yield
    etg._reset_registry_for_tests()


def _hist(rows):
    return {"T": rows}


def _s(ts, yb, ya, nb, na, py=None, pn=None):
    return (ts, yb, ya, nb, na, py, pn)


class TestSampleAccessors:
    def test_seven_tuple_layout(self):
        s = _s(100.0, 49, 50, 49, 51, 0.60, 0.40)
        assert etg.side_ask(s, "yes") == 50.0
        assert etg.side_ask(s, "no") == 51.0
        assert etg.side_bid(s, "yes") == 49.0
        assert etg.side_bid(s, "no") == 49.0
        assert etg.side_p(s, "yes") == 0.60
        assert etg.side_p(s, "no") == 0.40
        assert etg.side_mid_cents(s, "yes") == 49.5

    def test_legacy_three_tuple_layout(self):
        s = (100.0, 50.0, 51.0)
        assert etg.side_ask(s, "yes") == 50.0
        assert etg.side_ask(s, "no") == 51.0
        assert etg.side_bid(s, "yes") is None
        assert etg.side_p(s, "yes") is None

    def test_record_sample_bounds_deque(self):
        hist = {}
        for i in range(300):
            etg.record_sample(hist, "K", float(i), 49, 50, 49, 51)
        assert len(hist["K"]) == 240


class TestFallingBookVeto:
    def test_vetoes_falling_own_side_ask(self):
        now = 1000.0
        rows = [
            _s(now - 40, 64, 66, 33, 35, 0.60, 0.40),
            _s(now - 20, 60, 62, 37, 39, 0.60, 0.40),
            _s(now - 5, 57, 59, 40, 42, 0.60, 0.40),
        ]
        reason = etg.entry_book_veto(
            _hist(rows)["T"], "yes", lane="window_quota", now=now
        )
        assert reason is not None
        assert reason.startswith("own_side_ask_falling")

    def test_no_veto_on_rising_ask(self):
        now = 1000.0
        rows = [
            _s(now - 40, 50, 52, 47, 49, 0.60, 0.40),
            _s(now - 20, 54, 56, 43, 45, 0.60, 0.40),
            _s(now - 5, 57, 59, 40, 42, 0.60, 0.40),
        ]
        assert (
            etg.entry_book_veto(_hist(rows)["T"], "yes", now=now) is None
        )

    def test_no_veto_on_stable_book(self):
        now = 1000.0
        rows = [
            _s(now - 40, 49, 51, 48, 50, 0.60, 0.40),
            _s(now - 20, 50, 52, 47, 49, 0.60, 0.40),
            _s(now - 5, 49, 51, 48, 50, 0.60, 0.40),
        ]
        assert (
            etg.entry_book_veto(_hist(rows)["T"], "yes", now=now) is None
        )

    def test_requires_three_samples(self):
        now = 1000.0
        rows = [
            _s(now - 20, 64, 66, 33, 35, 0.60, 0.40),
            _s(now - 5, 57, 59, 40, 42, 0.60, 0.40),
        ]
        assert (
            etg.entry_book_veto(_hist(rows)["T"], "yes", now=now) is None
        )

    def test_stale_samples_outside_lookback_ignored(self):
        now = 1000.0
        rows = [
            _s(now - 400, 64, 66, 33, 35, 0.60, 0.40),
            _s(now - 300, 60, 62, 37, 39, 0.60, 0.40),
            _s(now - 200, 57, 59, 40, 42, 0.60, 0.40),
        ]
        assert (
            etg.entry_book_veto(_hist(rows)["T"], "yes", now=now) is None
        )


class TestStickyModelVeto:
    def test_static_p_plus_falling_book_vetoes_below_drop_threshold(self):
        """3-5c ask drop + static p: under the drop veto but still phantom."""
        now = 1000.0
        rows = [
            _s(now - 40, 62, 64, 35, 37, 0.64, 0.36),
            _s(now - 20, 61, 62, 37, 39, 0.64, 0.36),
            _s(now - 5, 59, 61, 38, 40, 0.645, 0.355),
        ]
        # yes_ask fell 64 -> 61 (3c < 5c drop threshold); p moved 0.005.
        reason = etg.entry_book_veto(
            _hist(rows)["T"], "yes", lane="current_build_provisional",
            now=now,
        )
        assert reason is not None
        assert reason.startswith("stale_model_divergence")

    def test_moving_p_defeats_sticky_veto(self):
        """Model tracking the book (p fell with the ask) is real repricing."""
        now = 1000.0
        rows = [
            _s(now - 40, 62, 64, 35, 37, 0.64, 0.36),
            _s(now - 20, 61, 62, 37, 39, 0.60, 0.40),
            _s(now - 5, 59, 61, 38, 40, 0.57, 0.43),
        ]
        assert (
            etg.entry_book_veto(_hist(rows)["T"], "yes", now=now) is None
        )

    def test_exempt_lane_skips_sticky_veto(self):
        """settlement_convergence: banked-sample p is legitimately static."""
        now = 1000.0
        rows = [
            _s(now - 40, 96, 98, 1, 3, 0.995, 0.005),
            _s(now - 20, 95, 97, 2, 4, 0.995, 0.005),
            _s(now - 5, 95, 97, 2, 4, 0.995, 0.005),
        ]
        assert (
            etg.entry_book_veto(
                _hist(rows)["T"], "yes",
                lane="settlement_convergence", now=now,
            )
            is None
        )

    def test_exempt_lane_still_gets_drop_veto(self, monkeypatch):
        """Exemption covers only the sticky-p check, not a collapsing book."""
        now = 1000.0
        rows = [
            _s(now - 40, 96, 98, 1, 3, 0.995, 0.005),
            _s(now - 20, 93, 95, 4, 6, 0.995, 0.005),
            _s(now - 5, 90, 92, 7, 9, 0.995, 0.005),
        ]
        reason = etg.entry_book_veto(
            _hist(rows)["T"], "yes",
            lane="settlement_convergence", now=now,
        )
        assert reason is not None
        assert reason.startswith("own_side_ask_falling")


class TestPinnedFavStickyPWidening:
    """2026-11-24: pinned_fav's calibrated p is static by design, so the
    generic 3c sticky-p trigger fired on ordinary repricing noise.  The
    lane gets its own threshold (default = hard-veto level) via
    ``sticky_p_drop_c_for_lane``; the shared 5c drop veto still binds."""

    @staticmethod
    def _rows_3c_drop(now):
        return [
            _s(now - 40, 62, 64, 35, 37, 0.64, 0.36),
            _s(now - 20, 61, 62, 37, 39, 0.64, 0.36),
            _s(now - 5, 59, 61, 38, 40, 0.645, 0.355),
        ]

    def test_pinned_fav_tolerates_3c_static_p_dip(self):
        """3c ask drop + static p: vetoes generic lanes, not pinned_fav."""
        now = 1000.0
        rows = self._rows_3c_drop(now)
        assert (
            etg.entry_book_veto(
                _hist(rows)["T"], "yes", lane="pinned_fav", now=now,
            )
            is None
        )
        # Same rows, generic lane still vetoes.
        reason = etg.entry_book_veto(
            _hist(rows)["T"], "yes", lane="maker_bid", now=now,
        )
        assert reason is not None
        assert reason.startswith("stale_model_divergence")

    def test_pinned_fav_hard_drop_veto_still_binds(self):
        """A >=5c collapsing ask is a real pin-break for pinned_fav too."""
        now = 1000.0
        rows = [
            _s(now - 40, 96, 98, 1, 3, 0.995, 0.005),
            _s(now - 20, 93, 95, 4, 6, 0.995, 0.005),
            _s(now - 5, 91, 92, 6, 8, 0.995, 0.005),
        ]
        reason = etg.entry_book_veto(
            _hist(rows)["T"], "yes", lane="pinned_fav", now=now,
        )
        assert reason is not None
        assert reason.startswith("own_side_ask_falling")

    def test_lane_threshold_env_override(self, monkeypatch):
        """MERID_ENTRY_TRAP_STICKY_P_DROP_PINNED_FAV_C retunes the lane."""
        monkeypatch.setenv("MERID_ENTRY_TRAP_STICKY_P_DROP_PINNED_FAV_C", "2.5")
        now = 1000.0
        rows = self._rows_3c_drop(now)
        reason = etg.entry_book_veto(
            _hist(rows)["T"], "yes", lane="pinned_fav", now=now,
        )
        assert reason is not None
        assert reason.startswith("stale_model_divergence")


class TestFlatTrapVeto:
    def test_whipsaw_mid_vetoes(self):
        now = 1000.0
        rows = [
            _s(now - d, 49 + (i % 2) * 4, 51 + (i % 2) * 4,
               48 - (i % 2) * 4, 50 - (i % 2) * 4)
            for i, d in enumerate((35, 30, 25, 20, 15, 10, 5))
        ]
        reason = etg.entry_book_veto(
            _hist(rows)["T"], "yes", lane="core", now=now
        )
        assert reason == "mid_whipsaw_trap"

    def test_flat_book_vetoes_taker_only(self):
        now = 1000.0
        rows = [
            _s(now - d, 49, 51, 48, 50) for d in (35, 30, 25, 20, 15, 10, 5)
        ]
        assert (
            etg.entry_book_veto(
                _hist(rows)["T"], "yes", lane="core",
                crosses_spread=True, now=now,
            )
            == "flat_book_taker_cross"
        )
        # A resting maker bid in a flat book is the validated edge.
        assert (
            etg.entry_book_veto(
                _hist(rows)["T"], "yes", lane="maker_bid",
                crosses_spread=False, now=now,
            )
            is None
        )

    def test_pinned_fav_flat_exempt_keeps_book_vetoes(self):
        """pinned_fav is a taker lane whose normal state IS a flat 92-98c
        book — exempt from the flat veto, but the drop and sticky-p vetoes
        still fire: a repricing 'pin' is a broken thesis, not an edge."""
        now = 1000.0
        flat = [
            _s(now - d, 94, 95, 4, 5, 0.95, 0.05)
            for d in (35, 30, 25, 20, 15, 10, 5)
        ]
        assert (
            etg.entry_book_veto(
                _hist(flat)["T"], "yes", lane="pinned_fav",
                crosses_spread=True, now=now,
            )
            is None
        )
        # Same flat book on a non-exempt taker lane still vetoes.
        assert (
            etg.entry_book_veto(
                _hist(flat)["T"], "yes", lane="core",
                crosses_spread=True, now=now,
            )
            == "flat_book_taker_cross"
        )
        # A gently repricing core lane (>=3c drop, static p) hits sticky-p.
        drifting = [
            _s(now - 35, 96, 98, 1, 3, 0.96, 0.04),
            _s(now - 20, 95, 96, 3, 5, 0.96, 0.04),
            _s(now - 5, 93, 95, 4, 6, 0.96, 0.04),
        ]
        reason = etg.entry_book_veto(
            _hist(drifting)["T"], "yes", lane="core",
            crosses_spread=True, now=now,
        )
        assert reason is not None
        assert reason.startswith("stale_model_divergence")
        # A collapsing pin (>=5c drop) hits the drop veto regardless.
        collapsing = [
            _s(now - 35, 96, 98, 1, 3, 0.96, 0.04),
            _s(now - 20, 94, 95, 4, 6, 0.96, 0.04),
            _s(now - 5, 90, 92, 7, 9, 0.96, 0.04),
        ]
        reason = etg.entry_book_veto(
            _hist(collapsing)["T"], "yes", lane="pinned_fav",
            crosses_spread=True, now=now,
        )
        assert reason is not None
        assert reason.startswith("own_side_ask_falling")


class TestBasketSameSideCap:
    W = "26OCT200515"

    def _tick(self, series):
        return f"KX{series}15M-{self.W}-15"

    def test_allows_up_to_cap(self):
        etg.record_window_emission(self._tick("BTC"), "yes")
        assert etg.basket_same_side_veto(self._tick("ETH"), "yes") is None
        etg.record_window_emission(self._tick("ETH"), "yes")
        reason = etg.basket_same_side_veto(self._tick("SOL"), "yes")
        assert reason is not None
        assert reason.startswith("basket_same_side_cap")

    def test_opposite_side_not_capped(self):
        etg.record_window_emission(self._tick("BTC"), "yes")
        etg.record_window_emission(self._tick("ETH"), "yes")
        assert etg.basket_same_side_veto(self._tick("SOL"), "no") is None

    def test_other_window_isolated(self):
        etg.record_window_emission(self._tick("BTC"), "yes")
        etg.record_window_emission(self._tick("ETH"), "yes")
        nxt = "KXXRP15M-26OCT200530-30"
        assert etg.basket_same_side_veto(nxt, "yes") is None

    def test_cap_zero_disables(self, monkeypatch):
        monkeypatch.setenv("MERID_BASKET_SAME_SIDE_MAX", "0")
        etg.record_window_emission(self._tick("BTC"), "yes")
        etg.record_window_emission(self._tick("ETH"), "yes")
        etg.record_window_emission(self._tick("SOL"), "yes")
        assert etg.basket_same_side_veto(self._tick("DOGE"), "yes") is None

    def test_own_series_resubmission_not_capped(self):
        """A retry on the same series is not a *new* correlated bet."""
        etg.record_window_emission(self._tick("BTC"), "yes")
        etg.record_window_emission(self._tick("ETH"), "yes")
        assert etg.basket_same_side_veto(self._tick("BTC"), "yes") is None


class TestMasterSwitch:
    def test_disabled_gate_returns_none(self, monkeypatch):
        monkeypatch.setenv("MERID_ENTRY_TRAP_VETO_ENABLED", "0")
        now = 1000.0
        rows = [
            _s(now - 40, 64, 66, 33, 35, 0.60, 0.40),
            _s(now - 20, 60, 62, 37, 39, 0.60, 0.40),
            _s(now - 5, 57, 59, 40, 42, 0.60, 0.40),
        ]
        assert (
            etg.entry_book_veto(_hist(rows)["T"], "yes", now=now) is None
        )


class TestQuotaBookFellLayoutCompat:
    """window_quota.quota_side_book_fell must read both the legacy 3-tuple
    and the new 7-tuple history layouts."""

    def test_seven_tuple_falling_yes(self, monkeypatch):
        monkeypatch.setenv("MERID_WINDOW_QUOTA_BOOK_LOOKBACK_S", "45")
        monkeypatch.setenv("MERID_WINDOW_QUOTA_BOOK_DROP_VETO_C", "6")
        now = 1000.0
        hist = [
            _s(now - 40, 42, 43, 56, 58),
            _s(now - 20, 38, 39, 60, 62),
            _s(now - 5, 33, 34, 65, 67),
        ]
        assert wq.quota_side_book_fell(hist, "yes", 34.0, now=now)

    def test_seven_tuple_falling_no(self, monkeypatch):
        monkeypatch.setenv("MERID_WINDOW_QUOTA_BOOK_LOOKBACK_S", "45")
        monkeypatch.setenv("MERID_WINDOW_QUOTA_BOOK_DROP_VETO_C", "6")
        now = 1000.0
        hist = [
            _s(now - 40, 30, 32, 67, 69),
            _s(now - 20, 33, 35, 64, 66),
            _s(now - 5, 37, 39, 60, 62),
        ]
        assert wq.quota_side_book_fell(hist, "no", 62.0, now=now)

    def test_legacy_three_tuple_still_works(self, monkeypatch):
        monkeypatch.setenv("MERID_WINDOW_QUOTA_BOOK_LOOKBACK_S", "45")
        monkeypatch.setenv("MERID_WINDOW_QUOTA_BOOK_DROP_VETO_C", "6")
        now = 1000.0
        hist = [
            (now - 40, 43.0, 58.0),
            (now - 20, 39.0, 62.0),
            (now - 5, 34.0, 67.0),
        ]
        assert wq.quota_side_book_fell(hist, "yes", 34.0, now=now)

    def test_stable_book_no_veto(self, monkeypatch):
        monkeypatch.setenv("MERID_WINDOW_QUOTA_BOOK_LOOKBACK_S", "45")
        monkeypatch.setenv("MERID_WINDOW_QUOTA_BOOK_DROP_VETO_C", "6")
        now = 1000.0
        hist = [
            _s(now - 40, 49, 51, 48, 50),
            _s(now - 20, 50, 52, 47, 49),
            _s(now - 5, 49, 51, 48, 50),
        ]
        assert not wq.quota_side_book_fell(hist, "yes", 51.0, now=now)


class TestToxicityKillSwitchFailClosed:
    """2026-10-20: entry orders must fail closed when the entropy kill
    switch check itself errors — a broken check silently admitting entries
    was the gap behind toxic-mid fills landing before the cancel ran."""

    def _intent(self):
        class _I:
            ticker = "KXBTC15M-TEST-15"
            action = "buy"
            side = "yes"
        return _I()

    def test_check_failure_rejects_entry(self, monkeypatch):
        monkeypatch.delenv("MERID_TOXICITY_CHECK_FAIL_OPEN", raising=False)
        from merid.event_venues.kalshi import order_router as or_

        monkeypatch.setattr(or_, "_is_exit_order", lambda i: False)
        monkeypatch.setattr(
            or_,
            "get_entropy_kill_switch",
            lambda: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        assert or_._check_toxicity_kill_switch(self._intent()) == (
            "kill_switch_check_failed"
        )

    def test_fail_open_override_restores_legacy(self, monkeypatch):
        monkeypatch.setenv("MERID_TOXICITY_CHECK_FAIL_OPEN", "1")
        from merid.event_venues.kalshi import order_router as or_

        monkeypatch.setattr(or_, "_is_exit_order", lambda i: False)
        monkeypatch.setattr(
            or_,
            "get_entropy_kill_switch",
            lambda: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        assert or_._check_toxicity_kill_switch(self._intent()) is None

    def test_exit_order_still_bypasses(self, monkeypatch):
        monkeypatch.delenv("MERID_TOXICITY_CHECK_FAIL_OPEN", raising=False)
        from merid.event_venues.kalshi import order_router as or_

        monkeypatch.setattr(or_, "_is_exit_order", lambda i: True)

        def _boom():
            raise RuntimeError("must not be called for exits")

        monkeypatch.setattr(or_, "get_entropy_kill_switch", _boom)
        assert or_._check_toxicity_kill_switch(self._intent()) is None

    def test_active_switch_rejects(self, monkeypatch):
        monkeypatch.delenv("MERID_TOXICITY_CHECK_FAIL_OPEN", raising=False)
        from merid.event_venues.kalshi import order_router as or_

        monkeypatch.setattr(or_, "_is_exit_order", lambda i: False)

        class _KS:
            def is_trading_allowed(self, ticker):
                return False, "entropy_high"

        monkeypatch.setattr(or_, "get_entropy_kill_switch", lambda: _KS())
        reason = or_._check_toxicity_kill_switch(self._intent())
        assert reason is not None and reason.startswith("kill_switch_active")


class TestPriceMomentumVeto:
    """2026-12-01: gradual-drift contract-price momentum veto.

    The sharp own_side_ask_falling veto needs a >=5c collapse inside 45s; a
    favorite bleeding ~2-3c/min into a reversal (the KXXRP15M-...0045
    BUY_NO@79 countertrend fill) never reaches it.  _price_momentum_block
    measures the side's own mid over a longer window and only fires while the
    decline is still live.
    """

    def _rows_falling_no(self, now, n=14, span=125.0, lo=70.0, hi=85.0):
        # NO mid drifts hi->lo linearly; YES is the complement.
        rows = []
        for i in range(n):
            ts = now - span + i * (span / (n - 1))
            frac = i / (n - 1)
            na = hi - (hi - lo) * frac
            nb = na - 1.0
            ya = 100.0 - nb
            yb = 100.0 - na
            rows.append(_s(ts, yb, ya, nb, na, 0.20, 0.80))
        return rows

    def test_vetoes_live_downtrend(self):
        now = 10000.0
        rows = self._rows_falling_no(now)
        reason = etg._price_momentum_block(rows, "no", now=now)
        assert reason is not None
        assert reason.startswith("price_momentum_adverse")

    def test_no_veto_on_flat_book(self):
        now = 10000.0
        rows = [
            _s(now - 120 + i * 9, 80, 81, 19, 20, 0.5, 0.5)
            for i in range(14)
        ]
        assert etg._price_momentum_block(rows, "no", now=now) is None

    def test_no_veto_on_rising_side(self):
        # NO rising = favorable for a NO buy; the veto only blocks the fade.
        now = 10000.0
        rows = []
        for i in range(14):
            ts = now - 125 + i * (125 / 13)
            na = 70 + (15 * i / 13)
            nb = na - 1.0
            rows.append(
                _s(ts, 100 - na, 100 - nb, nb, na, 0.2, 0.8)
            )
        assert etg._price_momentum_block(rows, "no", now=now) is None

    def test_no_veto_on_recovered_dip(self):
        # NO dips then recovers — newest is back near the peak, not the low.
        now = 10000.0
        rows = []
        for i in range(14):
            ts = now - 125 + i * (125 / 13)
            frac = i / 13
            if frac < 0.5:
                na = 85 - 14 * (frac / 0.5)      # 85 -> 71
            else:
                na = 71 + 13 * ((frac - 0.5) / 0.5)  # 71 -> 84
            nb = na - 1.0
            rows.append(_s(ts, 100 - na, 100 - nb, nb, na, 0.2, 0.8))
        assert etg._price_momentum_block(rows, "no", now=now) is None

    def test_no_veto_on_sparse_history(self):
        now = 10000.0
        rows = self._rows_falling_no(now, n=3)
        assert etg._price_momentum_block(rows, "no", now=now) is None

    def test_entry_book_veto_surfaces_momentum_reason(self):
        # End-to-end: a gradual drift that stays under the 5c/45s sharp-drop
        # threshold still vetoes via the momentum branch.
        now = 10000.0
        rows = self._rows_falling_no(now, n=14, span=125.0, lo=82.0, hi=85.0)
        # 3c drift over 125s: under book_drop_veto (5c) and lookback (45s),
        # but over the momentum window it must surface.
        reason = etg.entry_book_veto(rows, "no", lane="cbp", now=now)
        assert reason is not None
        assert reason.startswith("price_momentum_adverse")

    def test_own_side_ask_falling_skips_bounced_dip(self):
        """2026-12-14: A drop that occurred earlier in the 45s window but has since
        bounced or stabilized is a repriced base, not an active collapse."""
        now = 1000.0
        # Ask was 95c at t=0, fell to 88c at t=15s, then bounced to 92c at t=40s.
        rows = [
            _s(now - 40, 93, 95, 4, 6, 0.95, 0.05),
            _s(now - 25, 86, 88, 11, 13, 0.88, 0.12),
            _s(now - 5, 90, 92, 7, 9, 0.92, 0.08),
        ]
        reason = etg.entry_book_veto(_hist(rows)["T"], "yes", lane="core", now=now)
        assert reason is None

    def test_release_window_emission_releases_sibling_capacity(self):
        """2026-12-14: Unfilled or rejected emissions must release their basket slot."""
        etg._reset_registry_for_tests()
        ticker_btc = "KXBTC15M-26OCT200515-15"
        ticker_eth = "KXETH15M-26OCT200515-15"
        ticker_sol = "KXSOL15M-26OCT200515-15"

        etg.record_window_emission(ticker_btc, "yes")
        etg.record_window_emission(ticker_eth, "yes")
        # With cap=2, a third sibling is blocked.
        assert etg.basket_same_side_veto(ticker_sol, "yes") is not None

        # When ETH is rejected downstream, release its emission slot.
        etg.release_window_emission(ticker_eth, "yes")
        assert etg.basket_same_side_veto(ticker_sol, "yes") is None


class TestCheapNoLaneAwareThresholds:
    """2026-12-18: cheap_no_settle's validated cohort IS first-touch entries
    into a falling NO ask — the measured settle-hold edge was measured at
    exactly those entries.  The lane gets a widened hard-drop ceiling
    (crash-level protection only), sticky-p exemption (fixed cohort prior is
    static by design), and momentum-veto exemption; every protection still
    binds at its generic level for other lanes."""

    @staticmethod
    def _no_rows_drop(now, pairs):
        # (dt, no_ask) — yes side is the complement
        return [
            _s(now - dt, 100 - a - 1, 100 - a, a - 1, a, 0.6, 0.4)
            for dt, a in pairs
        ]

    def test_cheap_no_admits_cohort_textured_drop(self, monkeypatch):
        """10c/45s live drop — the exact texture the cohort enters on."""
        monkeypatch.setenv("MERID_ENTRY_TRAP_EXEMPT_LANES", "settlement_convergence,cheap_no_settle")
        monkeypatch.setenv("MERID_ENTRY_TRAP_DROP_CHEAP_NO_C", "15.0")
        now = 1000.0
        rows = self._no_rows_drop(now, [(30, 47.0), (20, 43.0), (10, 40.0), (0, 37.0)])
        assert etg.entry_book_veto(
            _hist(rows)["T"], "no", lane="cheap_no_settle", now=now
        ) is None

    def test_cheap_no_crash_ceiling_still_binds(self, monkeypatch):
        """A 20c/45s collapse is a news/flash anomaly — veto retained."""
        monkeypatch.setenv("MERID_ENTRY_TRAP_EXEMPT_LANES", "settlement_convergence,cheap_no_settle")
        monkeypatch.setenv("MERID_ENTRY_TRAP_DROP_CHEAP_NO_C", "15.0")
        now = 1000.0
        rows = self._no_rows_drop(now, [(30, 57.0), (15, 48.0), (5, 42.0), (0, 37.0)])
        reason = etg.entry_book_veto(
            _hist(rows)["T"], "no", lane="cheap_no_settle", now=now
        )
        assert reason is not None
        assert reason.startswith("own_side_ask_falling")

    def test_generic_lane_still_vetoes_cohort_textured_drop(self, monkeypatch):
        """The widened ceiling is lane-scoped — other lanes keep the 5c veto."""
        monkeypatch.setenv("MERID_ENTRY_TRAP_EXEMPT_LANES", "settlement_convergence,cheap_no_settle")
        monkeypatch.setenv("MERID_ENTRY_TRAP_DROP_CHEAP_NO_C", "15.0")
        now = 1000.0
        rows = self._no_rows_drop(now, [(30, 47.0), (20, 43.0), (10, 40.0), (0, 37.0)])
        reason = etg.entry_book_veto(
            _hist(rows)["T"], "no", lane="drift_fav", now=now
        )
        assert reason is not None
        assert reason.startswith("own_side_ask_falling")

    def test_cheap_no_momentum_veto_exempt(self, monkeypatch):
        """Gradual decline into the band is the cohort's normal arrival."""
        monkeypatch.setenv("MERID_ENTRY_TRAP_EXEMPT_LANES", "settlement_convergence,cheap_no_settle")
        monkeypatch.setenv("MERID_ENTRY_TRAP_DROP_CHEAP_NO_C", "15.0")
        monkeypatch.setenv("MERID_ENTRY_TRAP_PRICE_MOM_ENABLED", "1")
        monkeypatch.setenv("MERID_ENTRY_TRAP_PRICE_MOM_CHEAP_NO_EXEMPT", "1")
        now = 1000.0
        rows = self._no_rows_drop(
            now,
            [(100, 44.0), (85, 43.0), (70, 42.0), (55, 41.0),
             (40, 40.0), (28, 39.0), (15, 38.0), (0, 37.0)],
        )
        assert etg.entry_book_veto(
            _hist(rows)["T"], "no", lane="cheap_no_settle", now=now
        ) is None

    def test_cheap_no_momentum_exempt_rollback(self, monkeypatch):
        """MERID_ENTRY_TRAP_PRICE_MOM_CHEAP_NO_EXEMPT=0 restores the veto."""
        monkeypatch.setenv("MERID_ENTRY_TRAP_EXEMPT_LANES", "settlement_convergence,cheap_no_settle")
        monkeypatch.setenv("MERID_ENTRY_TRAP_DROP_CHEAP_NO_C", "15.0")
        monkeypatch.setenv("MERID_ENTRY_TRAP_PRICE_MOM_ENABLED", "1")
        monkeypatch.setenv("MERID_ENTRY_TRAP_PRICE_MOM_CHEAP_NO_EXEMPT", "0")
        now = 1000.0
        rows = self._no_rows_drop(
            now,
            [(100, 44.0), (85, 43.0), (70, 42.0), (55, 41.0),
             (40, 40.0), (28, 39.0), (15, 38.0), (0, 37.0)],
        )
        reason = etg.entry_book_veto(
            _hist(rows)["T"], "no", lane="cheap_no_settle", now=now
        )
        assert reason is not None
        assert "momentum" in reason or "falling" in reason or "stale" in reason


class TestSettlementLaneTextureInversion:
    """2026-12-18: the FlatTrapFilter was built for the scalper chokepoint —
    entries whose profit IS second-scale book movement.  Applied to
    hold-to-settlement lanes it is inverted: integer-rounded sub-cent mids
    score the cohort's validated stable-in-band texture as flat/trap while
    a mid falling consistently through the band (the continuation texture
    behind the measured losses) passes every check.  The settlement-hold
    lanes (cheap_no_settle, drift_fav, late_taker_ioc — joining the already
    exempt settlement_convergence/pinned_fav) are exempt from the detector;
    their economics are owned by lane bands, EV floors, the hard-drop crash
    ceiling, and execution-time band fidelity.
    """

    PROD_EXEMPT = (
        "settlement_convergence,pinned_fav,cheap_no_settle,drift_fav,late_taker_ioc"
    )

    @staticmethod
    def _oscillating_rows(now):
        """NO ask whipsawing across the 37-39 band width — mid ints alternate
        40/37/40/37... (range 3c, reversal rate 1.0 -> 'trap' for the generic
        detector) but ending on a HIGH print so the drop/sticky-p branches
        cannot fire and isolate the texture-detector behavior.  This is the
        exact texture of the 2026-12-18 DOGE 13:03 vetoes: price stabilized
        inside the cohort band flickering across its width."""
        seq = [40.4, 37.4, 40.4, 37.4, 40.3, 37.5, 40.4]
        dts = [35, 30, 25, 20, 15, 10, 5]
        return [
            _s(now - dt, 100 - a - 1, 100 - a, a - 1, a, 0.62, 0.38)
            for dt, a in zip(dts, seq)
        ]

    @staticmethod
    def _flat_in_band_rows(now):
        """NO ask rock-stable at 38c — the best possible cheap_no entry
        state; integer-collapsed range reads 'flat' to the detector."""
        return [
            _s(now - dt, 61, 62, 37.4, 38.4, 0.62, 0.38)
            for dt in (35, 30, 25, 20, 15, 10, 5)
        ]

    def test_cheap_no_whipsaw_texture_not_vetoed(self, monkeypatch):
        monkeypatch.setenv("MERID_ENTRY_TRAP_FLAT_EXEMPT_LANES", self.PROD_EXEMPT)
        now = 1000.0
        rows = self._oscillating_rows(now)
        assert etg.entry_book_veto(
            _hist(rows)["T"], "no", lane="cheap_no_settle",
            crosses_spread=True, now=now,
        ) is None

    def test_cheap_no_flat_in_band_taker_not_vetoed(self, monkeypatch):
        monkeypatch.setenv("MERID_ENTRY_TRAP_FLAT_EXEMPT_LANES", self.PROD_EXEMPT)
        now = 1000.0
        rows = self._flat_in_band_rows(now)
        assert etg.entry_book_veto(
            _hist(rows)["T"], "no", lane="cheap_no_settle",
            crosses_spread=True, now=now,
        ) is None

    def test_control_lane_still_vetoes_identical_texture(self, monkeypatch):
        """The detector still exists for its design domain — a non-exempt
        taker lane on the identical texture still vetoes."""
        monkeypatch.setenv("MERID_ENTRY_TRAP_FLAT_EXEMPT_LANES", self.PROD_EXEMPT)
        now = 1000.0
        rows = self._oscillating_rows(now)
        reason = etg.entry_book_veto(
            _hist(rows)["T"], "no", lane="core",
            crosses_spread=True, now=now,
        )
        assert reason == "mid_whipsaw_trap"
        flat_reason = etg.entry_book_veto(
            _hist(self._flat_in_band_rows(now))["T"], "no", lane="core",
            crosses_spread=True, now=now,
        )
        assert flat_reason == "flat_book_taker_cross"

    def test_drift_and_late_taker_flat_exempt(self, monkeypatch):
        monkeypatch.setenv("MERID_ENTRY_TRAP_FLAT_EXEMPT_LANES", self.PROD_EXEMPT)
        now = 1000.0
        rows = self._oscillating_rows(now)
        for lane in ("drift_fav", "late_taker_ioc"):
            assert etg.entry_book_veto(
                _hist(rows)["T"], "no", lane=lane,
                crosses_spread=True, now=now,
            ) is None, lane

    def test_production_default_includes_settlement_lanes(self, monkeypatch):
        """The code default — what production resolves when .env does not
        override — must carry every settlement-hold lane."""
        monkeypatch.delenv("MERID_ENTRY_TRAP_FLAT_EXEMPT_LANES", raising=False)
        lanes = etg.flat_exempt_lanes()
        for lane in (
            "settlement_convergence", "pinned_fav", "cheap_no_settle",
            "drift_fav", "late_taker_ioc",
        ):
            assert lane in lanes, lane

    def test_crash_ceiling_unaffected_by_texture_exemption(self, monkeypatch):
        """The texture exemption never touches the hard-drop crash ceiling —
        a 20c/45s collapse still vetoes cheap_no."""
        monkeypatch.setenv("MERID_ENTRY_TRAP_FLAT_EXEMPT_LANES", self.PROD_EXEMPT)
        monkeypatch.setenv("MERID_ENTRY_TRAP_DROP_CHEAP_NO_C", "15.0")
        now = 1000.0
        rows = [
            _s(now - dt, 100 - a - 1, 100 - a, a - 1, a, 0.6, 0.4)
            for dt, a in ((30, 57.0), (15, 48.0), (5, 42.0), (0, 37.0))
        ]
        reason = etg.entry_book_veto(
            _hist(rows)["T"], "no", lane="cheap_no_settle", now=now
        )
        assert reason is not None
        assert reason.startswith("own_side_ask_falling")


class TestProbeWeightedBasket:
    """2026-12-18: fixed-size probe emissions count at fractional weight in
    same-side basket accounting — a 1ct probe is bounded telemetry budget,
    not the full-size correlated exposure the cap was built against."""

    W = "26OCT200515"

    def _tick(self, series):
        return f"KX{series}15M-{self.W}-15"

    def test_probe_weight_fractional_for_probe_lanes(self, monkeypatch):
        monkeypatch.setenv("MERID_FIXED_SIZE_PROBE_LANES", "pinned_fav,cheap_no_settle")
        monkeypatch.setenv("MERID_BASKET_SAME_SIDE_PROBE_FRACTION", "0.34")
        assert etg.emission_weight_for_lane("pinned_fav") == pytest.approx(0.34)
        assert etg.emission_weight_for_lane("cheap_no_settle") == pytest.approx(0.34)
        assert etg.emission_weight_for_lane("drift_fav") == pytest.approx(1.0)
        assert etg.emission_weight_for_lane("") == pytest.approx(1.0)

    def test_probe_siblings_do_not_cap_at_two(self, monkeypatch):
        """Five probe emissions at 0.34 = 1.7 weighted — under cap=2."""
        monkeypatch.setenv("MERID_BASKET_SAME_SIDE_PROBE_FRACTION", "0.34")
        w = 0.34
        for series in ("BTC", "ETH", "SOL", "DOGE"):
            etg.record_window_emission(self._tick(series), "yes", weight=w)
        # 4 siblings at 0.34 = 1.36 < 2 — a fifth probe series passes
        assert etg.basket_same_side_veto(self._tick("XRP"), "yes") is None
        etg.record_window_emission(self._tick("XRP"), "yes", weight=w)
        # Now every series has emitted; re-checking any series sees 4
        # weighted siblings = 1.36 — still no veto.
        assert etg.basket_same_side_veto(self._tick("BTC"), "yes") is None

    def test_full_weight_emissions_still_cap_at_two(self, monkeypatch):
        """Backward compatibility: two full-size emissions still bind."""
        monkeypatch.setenv("MERID_BASKET_SAME_SIDE_PROBE_FRACTION", "0.34")
        etg.record_window_emission(self._tick("BTC"), "yes", weight=1.0)
        etg.record_window_emission(self._tick("ETH"), "yes", weight=1.0)
        reason = etg.basket_same_side_veto(self._tick("SOL"), "yes")
        assert reason is not None
        assert reason.startswith("basket_same_side_cap")

    def test_mixed_weights_accumulate(self, monkeypatch):
        """One full + three probes = 1.0 + 1.02 = 2.02 — caps."""
        monkeypatch.setenv("MERID_BASKET_SAME_SIDE_PROBE_FRACTION", "0.34")
        etg.record_window_emission(self._tick("BTC"), "yes", weight=1.0)
        for series in ("ETH", "SOL", "DOGE"):
            etg.record_window_emission(self._tick(series), "yes", weight=0.34)
        reason = etg.basket_same_side_veto(self._tick("XRP"), "yes")
        assert reason is not None

    def test_default_weight_unchanged_callers(self):
        """Callers that pass no weight keep count-of-one semantics."""
        etg.record_window_emission(self._tick("BTC"), "yes")
        n = etg.same_side_sibling_count(self._tick("ETH"), "yes")
        assert n == pytest.approx(1.0)
