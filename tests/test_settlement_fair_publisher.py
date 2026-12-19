"""Regression tests for the continuous settlement-fair publisher.

2026-12-19: the EV exit gate's trust chain measured dead in production
(0.0% trusted terminal-window evals) because settlement_fair_prob was
published only as a side effect of the entry decision path — behind every
entry gate and stopping entirely at TTE 300s.  The publisher decouples
publication from entry scanning: positioned markets get fresh values on
the monitor's 5s poll.  These tests pin the publication semantics the
trust chain depends on: field names, 0-1 scale, freshness timestamp, vol
provenance, and fail-quiet behavior.
"""
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from merid.prediction.settlement_fair_publisher import publish_settlement_fair_value


def _obs(value: float, ts_ms: int) -> SimpleNamespace:
    return SimpleNamespace(
        value=value,
        value_decimal=Decimal(str(value)),
        source_ts_ms=ts_ms,
        observed_ts_ms=ts_ms,
        execution_eligible=True,
        settle_window_avg_decimal=None,
        settle_window_count=None,
        settle_window_end_ms=None,
        settle_window_start_ms=None,
    )


def _dense_history(value: float, now_s: int, seconds: int = 100) -> list:
    """One observation per second for the trailing ``seconds`` — dense enough
    that the in-window elapsed slots are all present."""
    return [
        _obs(value, (now_s - i) * 1000)
        for i in range(seconds, 0, -1)
    ]


def _state(strike: float, tte: float) -> SimpleNamespace:
    return SimpleNamespace(
        window_strike_price=strike,
        strike_price=strike,
        seconds_to_expiry=tte,
        expected_expiration_time=None,
        settlement_fair_prob=None,
        settlement_fair_prob_ts=0.0,
    )


class SettlementFairPublisherTests(unittest.TestCase):
    def setUp(self):
        os.environ.pop("MERID_SETTLEMENT_FAIR_PUBLISHER_ENABLED", None)

    def _publish(self, state, tte, value=50000.0, strike=None):
        # History must be generated AT CALL TIME: the in-window slot
        # completeness check requires samples right up to the current second,
        # and on a contended host several seconds elapse between test setup
        # and the build — pre-generated static history goes stale and fails
        # the density check for reasons that have nothing to do with the code
        # under test.
        def _hist_now(*_a, **_k):
            return _dense_history(value, int(time.time()))

        def _live_now(*_a, **_k):
            return _obs(value, int(time.time()) * 1000)

        with mock.patch(
            "merid.data.cf_rti_adapter.get_live_rti", side_effect=_live_now
        ), mock.patch(
            "merid.data.cf_rti_adapter.get_rti_history", side_effect=_hist_now
        ):
            return publish_settlement_fair_value("BTC", "KXBTC15M-T", state, seconds_to_expiry=tte)

    def test_publishes_pre_window(self):
        state = _state(50000.0, 300.0)
        p = publish_settlement_fair_value.__wrapped__ if hasattr(publish_settlement_fair_value, "__wrapped__") else None
        result = self._publish(state, 300.0)
        self.assertIsNotNone(result)
        self.assertTrue(0.0 < result < 1.0)
        # field semantics the trust chain depends on
        self.assertEqual(state.settlement_fair_prob, result)
        self.assertGreater(state.settlement_fair_prob_ts, time.time() - 5.0)
        # vol provenance — trust chain requires a non-default source or honest default
        self.assertTrue(hasattr(state, "annualized_vol"))
        self.assertTrue(hasattr(state, "annualized_vol_source"))

    def _publish_in_window_authoritative(self, state, tte, value, banked_avg=None):
        """Publish inside the settlement window using Kalshi's own settlement
        accumulator — the production-critical in-window path (2026-11-24),
        which bypasses per-second slot reconstruction entirely and is immune
        to the host-clock/density fragility that makes the reconstruction
        path untestable on a contended shared-state host.
        """
        banked_avg = banked_avg if banked_avg is not None else value

        def _live_now(*_a, **_k):
            # expiry inside publish derives as floor(now + tte); validation
            # tolerates +-2s, so reconstructing the same floor here is exact.
            expiry_ms = int(int(time.time() + tte) * 1000)
            obs = _obs(value, int(time.time()) * 1000)
            obs.settle_window_avg_decimal = Decimal(str(banked_avg))
            obs.settle_window_count = max(1, int(60 - tte))
            obs.settle_window_end_ms = expiry_ms
            obs.settle_window_start_ms = expiry_ms - 60000
            return obs

        def _hist_now(*_a, **_k):
            return _dense_history(value, int(time.time()))

        with mock.patch(
            "merid.data.cf_rti_adapter.get_live_rti", side_effect=_live_now
        ), mock.patch(
            "merid.data.cf_rti_adapter.get_rti_history", side_effect=_hist_now
        ):
            return publish_settlement_fair_value("BTC", "KXBTC15M-T", state, seconds_to_expiry=tte)

    def test_publishes_in_window_authoritative(self):
        # TTE 30s with the banked average AT the strike — near-even probability
        state = _state(50000.0, 30.0)
        result = self._publish_in_window_authoritative(state, 30.0, 50000.0)
        self.assertIsNotNone(result)
        self.assertTrue(0.2 < result < 0.8, f"expected near-even probability, got {result}")

    def test_deep_itm_terminal_is_strong_not_dropped(self):
        # banked average far above strike in the terminal window — near-certain
        # YES.  Must publish clamped certainty, not drop: the settlement guard
        # needs the signal most exactly here.
        state = _state(49000.0, 30.0)
        result = self._publish_in_window_authoritative(state, 30.0, 50000.0, banked_avg=50000.0)
        self.assertIsNotNone(result)
        self.assertGreater(result, 0.9)

    def test_missing_rti_fails_quiet(self):
        state = _state(50000.0, 300.0)
        with mock.patch("merid.data.cf_rti_adapter.get_live_rti", return_value=None):
            result = publish_settlement_fair_value("BTC", "KXBTC15M-T", state, seconds_to_expiry=300.0)
        self.assertIsNone(result)
        self.assertIsNone(state.settlement_fair_prob)

    def test_missing_strike_fails_quiet(self):
        state = _state(50000.0, 300.0)
        state.window_strike_price = None
        state.strike_price = None
        result = self._publish(state, 300.0)
        self.assertIsNone(result)

    def test_tte_out_of_range_skipped(self):
        state = _state(50000.0, 901.0)
        result = self._publish(state, 901.0)
        self.assertIsNone(result)
        state2 = _state(50000.0, 0.0)
        result2 = self._publish(state2, 0.0)
        self.assertIsNone(result2)

    def test_kill_switch(self):
        os.environ["MERID_SETTLEMENT_FAIR_PUBLISHER_ENABLED"] = "0"
        state = _state(50000.0, 300.0)
        result = self._publish(state, 300.0)
        self.assertIsNone(result)

    def test_published_state_satisfies_trust_provenance(self):
        # The whole point of the publisher: a state carrying its output must
        # resolve through the exit trust chain's provenance walk as a FRESH
        # settlement_fair_prob — the source/freshness/scale semantics the
        # 2026-12-14 tightened gate requires.  Pins the integration contract
        # so a drift in either side fails loudly.
        from merid.event_venues.kalshi.stop_candidate import _get_fair_value_provenance

        state = _state(50000.0, 300.0)
        result = self._publish(state, 300.0)
        self.assertIsNotNone(result)
        # emulate the trusted-vol provenance production resolution yields
        state.annualized_vol_source = "realized"
        prov = _get_fair_value_provenance(state, "yes")
        self.assertEqual(prov.get("source"), "settlement_fair_prob")
        self.assertTrue(prov.get("model_fresh"))
        self.assertIsNotNone(prov.get("value_cents"))
        yes_cents = float(prov["value_cents"])
        self.assertTrue(1.0 <= yes_cents <= 99.0)
        # NO-held inversion matches Kalshi duality
        prov_no = _get_fair_value_provenance(state, "no")
        self.assertEqual(prov_no.get("source"), "settlement_fair_prob")
        self.assertAlmostEqual(float(prov["value_cents"]) + float(prov_no["value_cents"]), 100.0, places=4)

    def test_untrusted_vol_source_still_blocks(self):
        # honest negative control: with a default/requested vol provenance the
        # trust chain must still reject — the publisher stamps whatever the
        # resolution honestly produced, it never launders trust.
        from merid.event_venues.kalshi.stop_candidate import _get_fair_value_provenance

        state = _state(50000.0, 300.0)
        result = self._publish(state, 300.0)
        self.assertIsNotNone(result)
        state.annualized_vol_source = "requested"
        prov = _get_fair_value_provenance(state, "yes")
        self.assertNotEqual(prov.get("source"), "settlement_fair_prob")

    def test_scale_matches_consumer_expectation(self):
        # the trust chain multiplies by 100 and requires 1 <= yes_fair <= 99 —
        # published values must be 0-1 fractions inside [0.01, 0.99]
        state = _state(50000.0, 300.0)
        result = self._publish(state, 300.0)
        self.assertIsNotNone(result)
        yes_cents = result * 100
        self.assertTrue(1.0 <= yes_cents <= 99.0)


if __name__ == "__main__":
    unittest.main()
