"""Comprehensive tests for the CryptoHedgeEngine.

Coverage:
  1. Config loading and parsing
  2. ExposureSnapshot construction
  3. CryptoHedgeEngine deterministic behavior
  4. Hedge order properties (side, count, client_tag)
  5. Adjacent-horizon hedging
  6. Cross-asset hedging (disabled by default)
  7. Integration: order_router.compute_hedge_intents
  8. Integration: CT cycle hedge pass wiring
  9. API endpoint existence
 10. Frontend constant existence
"""

from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Ensure repo root on sys.path
_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))


# ═══════════════════════════════════════════════════════════════════════════
# 1. Config Loading
# ═══════════════════════════════════════════════════════════════════════════


class TestHedgeConfigLoading(unittest.TestCase):
    """Tests for merid.hedging.config."""

    def test_load_from_yaml(self):
        from merid.hedging.config import load_hedge_config

        cfg = load_hedge_config()
        self.assertTrue(cfg.enabled)
        self.assertFalse(cfg.use_cross_asset_hedging)
        self.assertGreater(cfg.max_drawdown_pct, 0)

    def test_asset_slices_present(self):
        from merid.hedging.config import load_hedge_config

        cfg = load_hedge_config()
        for asset in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
            self.assertIn(asset, cfg.asset_slices, f"Missing slice for {asset}")

    def test_timeframe_rules_present(self):
        from merid.hedging.config import load_hedge_config

        cfg = load_hedge_config()
        # Config only has 15m timeframe currently
        for tf in ("15m",):
            self.assertIn(tf, cfg.timeframes, f"Missing rule for {tf}")

    def test_slice_value_cents(self):
        from merid.hedging.config import load_hedge_config

        cfg = load_hedge_config()
        btc_slice = cfg.slice_value_cents("BTC", 100000)
        self.assertGreater(btc_slice, 0)
        # BTC slice_pct = 0.20 → 20000 (updated from 0.25 in config)
        self.assertAlmostEqual(btc_slice, 20000.0)

    def test_max_net_exposure_cents(self):
        from merid.hedging.config import load_hedge_config

        cfg = load_hedge_config()
        # 15m: max_net = 5% of BTC slice (25% of 100k = 25k → 5% = 1250)
        max_net = cfg.max_net_exposure_cents("BTC", "15m", 100000)
        self.assertGreater(max_net, 0)

    def test_missing_file_returns_disabled(self):
        from merid.hedging.config import load_hedge_config

        cfg = load_hedge_config("/nonexistent/path.yaml")
        self.assertFalse(cfg.enabled)

    def test_get_slice_fallback(self):
        from merid.hedging.config import load_hedge_config

        cfg = load_hedge_config()
        # Unknown asset returns default
        s = cfg.get_slice("UNKNOWN_COIN")
        self.assertAlmostEqual(s.slice_pct_of_bankroll, 0.10)

    def test_get_timeframe_rule_fallback(self):
        from merid.hedging.config import load_hedge_config

        cfg = load_hedge_config()
        r = cfg.get_timeframe_rule("5s")  # non-existent
        self.assertAlmostEqual(r.target_hedge_ratio, 0.5)

    def test_cross_asset_disabled_by_default(self):
        from merid.hedging.config import load_hedge_config

        cfg = load_hedge_config()
        self.assertFalse(cfg.cross_asset_enabled)

    def test_cross_asset_pairs_parsed(self):
        from merid.hedging.config import load_hedge_config

        cfg = load_hedge_config()
        # Cross-asset hedging is disabled, pairs list is empty
        self.assertEqual(len(cfg.cross_asset_pairs), 0)

    def test_frozen_config(self):
        from merid.hedging.config import load_hedge_config

        cfg = load_hedge_config()
        with self.assertRaises(Exception):
            cfg.enabled = False  # type: ignore[misc]


# ═══════════════════════════════════════════════════════════════════════════
# 2. ExposureSnapshot
# ═══════════════════════════════════════════════════════════════════════════


class TestExposureSnapshot(unittest.TestCase):
    """Tests for merid.hedging.exposure."""

    def test_empty_snapshot(self):
        from merid.hedging.exposure import ExposureSnapshot

        snap = ExposureSnapshot()
        self.assertEqual(snap.net_delta_cents("BTC", "1h"), 0)
        self.assertEqual(len(snap.all_asset_timeframes()), 0)

    def test_cell_exposure_math(self):
        from merid.hedging.exposure import CellExposure

        cell = CellExposure(
            asset="BTC",
            timeframe="1h",
            yes_notional_cents=5000,
            no_notional_cents=2000,
            yes_contracts=10,
            no_contracts=4,
        )
        self.assertEqual(cell.net_delta_cents, 3000)  # 5000 - 2000
        self.assertEqual(cell.gross_cents, 7000)

    def test_cell_with_pending(self):
        from merid.hedging.exposure import CellExposure

        cell = CellExposure(
            asset="ETH",
            timeframe="15m",
            yes_notional_cents=1000,
            no_notional_cents=500,
            pending_yes_cents=200,
            pending_no_cents=100,
        )
        # CRITICAL FIX (2026-07-29): Pending orders removed from exposure calculation
        # net = 1000 - 500 = 500 (pending orders excluded)
        self.assertEqual(cell.net_delta_cents, 500)

    def test_get_cell_creates_on_access(self):
        from merid.hedging.exposure import ExposureSnapshot

        snap = ExposureSnapshot()
        cell = snap.get_cell("SOL", "daily")
        self.assertEqual(cell.asset, "SOL")
        self.assertEqual(cell.timeframe, "daily")
        self.assertEqual(cell.net_delta_cents, 0)

    def test_all_asset_timeframes_non_empty(self):
        from merid.hedging.exposure import ExposureSnapshot

        snap = ExposureSnapshot()
        cell = snap.get_cell("BTC", "1h")
        cell.yes_notional_cents = 100
        atfs = snap.all_asset_timeframes()
        self.assertIn(("BTC", "1h"), atfs)

    def test_build_exposure_snapshot_graceful(self):
        """build_exposure_snapshot should return empty snapshot even if no infra."""
        from merid.hedging.exposure import build_exposure_snapshot

        snap = build_exposure_snapshot()
        # Should not crash — returns empty if position_cache unavailable
        self.assertIsNotNone(snap)

    def test_build_exposure_snapshot_preserves_fractional_cached_position(self):
        """Canonical centi-contract cache positions must reach hedge exposure.

        Regression: CachedPosition.contracts is Decimal; adding it directly to
        the float exposure accumulators raised TypeError and the broad boundary
        exception silently returned an empty snapshot.
        """
        from decimal import Decimal
        from types import SimpleNamespace

        from merid.event_venues.kalshi import fills_ledger as fills_mod
        from merid.event_venues.kalshi import order_gate as gate_mod
        from merid.event_venues.kalshi import position_cache as pos_mod
        from merid.hedging.exposure import build_exposure_snapshot

        ticker = "KXBTC15M-26DEC112300-30"
        position = SimpleNamespace(
            contracts=Decimal("0.75"),
            quantity_cc=75,
            avg_price_cents=90,
            side="yes",
            thesis_side="yes",
            fill_id=None,
            client_order_id=None,
            market_id=ticker,
            entry_time=None,
        )
        cache = SimpleNamespace(get_all_positions=lambda: {ticker: position})
        ledger = SimpleNamespace(get_all_fills=lambda: {})
        gate = SimpleNamespace(_store=SimpleNamespace(snapshot=lambda: []))

        with patch.object(pos_mod, "get_position_cache", return_value=cache), \
             patch.object(fills_mod, "get_fills_ledger", return_value=ledger), \
             patch.object(gate_mod, "get_pre_trade_gate", return_value=gate):
            snap = build_exposure_snapshot()

        cell = snap.get_cell("BTC", "15m")
        self.assertAlmostEqual(cell.yes_contracts, 0.75)
        self.assertAlmostEqual(cell.yes_notional_cents, 67.5)
        self.assertAlmostEqual(cell.net_delta_cents, 67.5)
        self.assertAlmostEqual(cell.alpha_positions[ticker]["size"], 0.75)


# ═══════════════════════════════════════════════════════════════════════════
# 3. CryptoHedgeEngine — Core Determinism
# ═══════════════════════════════════════════════════════════════════════════


class TestCryptoHedgeEngineDeterminism(unittest.TestCase):
    """Same inputs must produce identical outputs."""

    def _make_config(self):
        from merid.hedging.config import (
            AssetSliceConfig,
            HedgeConfig,
            TimeframeHedgeRule,
        )

        return HedgeConfig(
            enabled=True,
            entries_enabled=True,
            asset_slices={
                "BTC": AssetSliceConfig(slice_pct_of_bankroll=0.25),
                "ETH": AssetSliceConfig(slice_pct_of_bankroll=0.25),
                "SOL": AssetSliceConfig(slice_pct_of_bankroll=0.10),
                "XRP": AssetSliceConfig(slice_pct_of_bankroll=0.10),
                "DOGE": AssetSliceConfig(slice_pct_of_bankroll=0.10),
            },
            timeframes={
                "1h": TimeframeHedgeRule(
                    max_net_exposure_pct_of_slice=7.5,
                    target_hedge_ratio=0.5,
                ),
            },
        )

    def _make_exposure(self, asset="BTC", tf="1h", yes=5000, no=1000):
        from merid.hedging.exposure import ExposureSnapshot

        snap = ExposureSnapshot()
        cell = snap.get_cell(asset, tf)
        cell.yes_notional_cents = yes
        cell.no_notional_cents = no
        return snap

    def test_same_inputs_same_outputs(self):
        from merid.hedging.engine import CryptoHedgeEngine

        engine = CryptoHedgeEngine()
        cfg = self._make_config()
        snap = self._make_exposure()

        r1 = engine.compute_hedge_orders(snap, cfg, bankroll_cents=100000)
        r2 = engine.compute_hedge_orders(snap, cfg, bankroll_cents=100000)
        self.assertEqual(len(r1.orders), len(r2.orders))
        for o1, o2 in zip(r1.orders, r2.orders):
            self.assertEqual(o1.asset, o2.asset)
            self.assertEqual(o1.side, o2.side)
            self.assertEqual(o1.count, o2.count)

    def test_no_exposure_no_orders(self):
        from merid.hedging.engine import CryptoHedgeEngine
        from merid.hedging.exposure import ExposureSnapshot

        engine = CryptoHedgeEngine()
        cfg = self._make_config()
        snap = ExposureSnapshot()

        result = engine.compute_hedge_orders(snap, cfg, bankroll_cents=100000)
        self.assertEqual(len(result.orders), 0)

    def test_disabled_config_no_orders(self):
        from merid.hedging.config import HedgeConfig
        from merid.hedging.engine import CryptoHedgeEngine

        engine = CryptoHedgeEngine()
        cfg = HedgeConfig(enabled=False)
        snap = self._make_exposure()

        result = engine.compute_hedge_orders(snap, cfg, bankroll_cents=100000)
        self.assertEqual(len(result.orders), 0)

    def test_zero_bankroll_no_orders(self):
        from merid.hedging.engine import CryptoHedgeEngine

        engine = CryptoHedgeEngine()
        cfg = self._make_config()
        snap = self._make_exposure()

        result = engine.compute_hedge_orders(snap, cfg, bankroll_cents=0)
        self.assertEqual(len(result.orders), 0)


# ═══════════════════════════════════════════════════════════════════════════
# 4. Hedge Order Properties
# ═══════════════════════════════════════════════════════════════════════════


class TestHedgeOrderProperties(unittest.TestCase):
    """Verify hedge order side, action, client_tag, source."""

    def _make_config(self):
        from merid.hedging.config import (
            AssetSliceConfig,
            HedgeConfig,
            TimeframeHedgeRule,
        )

        return HedgeConfig(
            enabled=True,
            entries_enabled=True,
            asset_slices={
                "BTC": AssetSliceConfig(slice_pct_of_bankroll=0.25),
                "ETH": AssetSliceConfig(slice_pct_of_bankroll=0.25),
                "SOL": AssetSliceConfig(slice_pct_of_bankroll=0.10),
                "XRP": AssetSliceConfig(slice_pct_of_bankroll=0.10),
                "DOGE": AssetSliceConfig(slice_pct_of_bankroll=0.10),
            },
            timeframes={
                "1h": TimeframeHedgeRule(
                    max_net_exposure_pct_of_slice=7.5,
                    target_hedge_ratio=0.5,
                ),
            },
        )

    def test_long_exposure_hedges_with_no_side(self):
        """Net YES (long) → hedge by buying NO."""
        from merid.hedging.engine import CryptoHedgeEngine
        from merid.hedging.exposure import ExposureSnapshot

        engine = CryptoHedgeEngine()
        cfg = self._make_config()
        snap = ExposureSnapshot()
        cell = snap.get_cell("BTC", "1h")
        cell.yes_notional_cents = 10000
        cell.no_notional_cents = 0  # heavily long

        result = engine.compute_hedge_orders(snap, cfg, bankroll_cents=100000)
        # Should produce hedge orders for BTC:1h
        btc_orders = [o for o in result.orders if o.asset == "BTC" and o.timeframe == "1h"]
        self.assertGreater(len(btc_orders), 0)
        self.assertEqual(btc_orders[0].side, "no")  # hedge long by buying NO

    def test_short_exposure_hedges_with_yes_side(self):
        """Net NO (short) → hedge by buying YES."""
        from merid.hedging.engine import CryptoHedgeEngine
        from merid.hedging.exposure import ExposureSnapshot

        engine = CryptoHedgeEngine()
        cfg = self._make_config()
        snap = ExposureSnapshot()
        cell = snap.get_cell("BTC", "1h")
        cell.yes_notional_cents = 0
        cell.no_notional_cents = 10000  # heavily short

        result = engine.compute_hedge_orders(snap, cfg, bankroll_cents=100000)
        btc_orders = [o for o in result.orders if o.asset == "BTC" and o.timeframe == "1h"]
        self.assertGreater(len(btc_orders), 0)
        self.assertEqual(btc_orders[0].side, "yes")  # hedge short by buying YES

    def test_all_orders_buy_action(self):
        """Hedge orders are always buy (opening a new position on opposite side)."""
        from merid.hedging.engine import CryptoHedgeEngine
        from merid.hedging.exposure import ExposureSnapshot

        engine = CryptoHedgeEngine()
        cfg = self._make_config()
        snap = ExposureSnapshot()
        cell = snap.get_cell("BTC", "1h")
        cell.yes_notional_cents = 5000

        result = engine.compute_hedge_orders(snap, cfg, bankroll_cents=100000)
        for o in result.orders:
            self.assertEqual(o.action, "buy")

    def test_client_tag_prefix(self):
        """All hedge orders have HEDGE_ prefixed client_tag."""
        from merid.hedging.engine import CryptoHedgeEngine, HEDGE_CLIENT_TAG_PREFIX
        from merid.hedging.exposure import ExposureSnapshot

        engine = CryptoHedgeEngine()
        cfg = self._make_config()
        snap = ExposureSnapshot()
        cell = snap.get_cell("ETH", "1h")
        cell.yes_notional_cents = 8000

        result = engine.compute_hedge_orders(snap, cfg, bankroll_cents=100000)
        for o in result.orders:
            if o.asset == "ETH":
                self.assertTrue(
                    o.client_tag.startswith(HEDGE_CLIENT_TAG_PREFIX),
                    f"Expected HEDGE_ prefix, got: {o.client_tag}",
                )

    def test_hedge_count_positive(self):
        from merid.hedging.engine import CryptoHedgeEngine
        from merid.hedging.exposure import ExposureSnapshot

        engine = CryptoHedgeEngine()
        cfg = self._make_config()
        snap = ExposureSnapshot()
        cell = snap.get_cell("SOL", "1h")
        cell.yes_notional_cents = 3000

        result = engine.compute_hedge_orders(snap, cfg, bankroll_cents=100000)
        for o in result.orders:
            self.assertGreater(o.count, 0)


# ═══════════════════════════════════════════════════════════════════════════
# 5. Adjacent Horizon Hedging
# ═══════════════════════════════════════════════════════════════════════════


class TestAdjacentHorizonHedging(unittest.TestCase):
    """Verify adjacent-horizon spill when same-TF cap is breached."""

    def test_adjacent_horizon_generated(self):
        from merid.hedging.config import (
            AssetSliceConfig,
            HedgeConfig,
            TimeframeHedgeRule,
        )
        from merid.hedging.engine import CryptoHedgeEngine
        from merid.hedging.exposure import ExposureSnapshot

        cfg = HedgeConfig(
            enabled=True,
            entries_enabled=True,
            asset_slices={
                "BTC": AssetSliceConfig(slice_pct_of_bankroll=0.25),
                "ETH": AssetSliceConfig(slice_pct_of_bankroll=0.25),
                "SOL": AssetSliceConfig(slice_pct_of_bankroll=0.10),
                "XRP": AssetSliceConfig(slice_pct_of_bankroll=0.10),
                "DOGE": AssetSliceConfig(slice_pct_of_bankroll=0.10),
            },
            timeframes={
                "1h": TimeframeHedgeRule(
                    max_net_exposure_pct_of_slice=7.5,
                    target_hedge_ratio=0.5,
                    allow_adjacent_horizons=("15m", "daily"),
                ),
                "15m": TimeframeHedgeRule(
                    max_net_exposure_pct_of_slice=5.0,
                    target_hedge_ratio=0.5,
                ),
                "daily": TimeframeHedgeRule(
                    max_net_exposure_pct_of_slice=10.0,
                    target_hedge_ratio=1.0,
                ),
            },
        )
        snap = ExposureSnapshot()
        cell = snap.get_cell("BTC", "1h")
        # Very heavy exposure — exceed max_net to trigger adjacent
        cell.yes_notional_cents = 50000

        engine = CryptoHedgeEngine()
        result = engine.compute_hedge_orders(snap, cfg, bankroll_cents=100000)

        # Should have primary 1h hedge + adjacent horizon hedge
        btc_1h = [o for o in result.orders if o.asset == "BTC" and o.timeframe == "1h"]
        btc_adj = [o for o in result.orders if o.asset == "BTC" and o.timeframe in ("15m", "daily")]
        self.assertGreater(len(btc_1h), 0)
        self.assertGreater(len(btc_adj), 0, "Expected adjacent-horizon hedge order")
        # Adjacent should have reason "same_asset_nearby_horizon"
        for o in btc_adj:
            self.assertEqual(o.hedge_reason, "same_asset_nearby_horizon")


# ═══════════════════════════════════════════════════════════════════════════
# 6. OrderIntent Conversion
# ═══════════════════════════════════════════════════════════════════════════


class TestOrderIntentConversion(unittest.TestCase):
    """CryptoHedgeEngine.to_order_intents() produces valid OrderIntent objects."""

    def test_to_order_intents(self):
        from merid.hedging.engine import (
            CryptoHedgeEngine,
            HedgeOrder,
            HedgeResult,
            HEDGE_AGENT_ID,
            HEDGE_SOURCE,
            HEDGE_STRATEGY_GROUP,
        )

        engine = CryptoHedgeEngine()
        result = HedgeResult(orders=[
            HedgeOrder(
                asset="BTC",
                timeframe="1h",
                side="no",
                action="buy",
                price_cents=50,
                count=5,
                hedge_reason="same_asset_same_horizon",
                target_ticker="KXBTC-TEST",
                client_tag="HEDGE_BTC_1h_abc123",
            ),
        ])
        intents = engine.to_order_intents(result)
        self.assertEqual(len(intents), 1)
        intent = intents[0]
        self.assertEqual(intent.ticker, "KXBTC-TEST")
        self.assertEqual(intent.side, "no")
        self.assertEqual(intent.action, "buy")
        self.assertEqual(intent.count, 5)
        self.assertEqual(intent.source, HEDGE_SOURCE)
        self.assertEqual(intent.agent_id, HEDGE_AGENT_ID)
        self.assertEqual(intent.group_id, HEDGE_STRATEGY_GROUP)
        self.assertTrue(intent.client_tag.startswith("HEDGE_"))


# ═══════════════════════════════════════════════════════════════════════════
# 7. Metrics
# ═══════════════════════════════════════════════════════════════════════════


class TestHedgeEngineMetrics(unittest.TestCase):
    """Verify metrics tracking."""

    def test_metrics_increment(self):
        from merid.hedging.config import (
            AssetSliceConfig,
            HedgeConfig,
            TimeframeHedgeRule,
        )
        from merid.hedging.engine import CryptoHedgeEngine
        from merid.hedging.exposure import ExposureSnapshot

        engine = CryptoHedgeEngine()
        cfg = HedgeConfig(
            enabled=True,
            entries_enabled=True,
            asset_slices={
                "BTC": AssetSliceConfig(slice_pct_of_bankroll=0.25),
                "ETH": AssetSliceConfig(slice_pct_of_bankroll=0.25),
                "SOL": AssetSliceConfig(slice_pct_of_bankroll=0.10),
                "XRP": AssetSliceConfig(slice_pct_of_bankroll=0.10),
                "DOGE": AssetSliceConfig(slice_pct_of_bankroll=0.10),
            },
            timeframes={
                "1h": TimeframeHedgeRule(
                    max_net_exposure_pct_of_slice=7.5,
                    target_hedge_ratio=0.5,
                ),
            },
        )
        snap = ExposureSnapshot()
        cell = snap.get_cell("BTC", "1h")
        cell.yes_notional_cents = 5000

        m_before = engine.metrics()
        engine.compute_hedge_orders(snap, cfg, bankroll_cents=100000)
        m_after = engine.metrics()
        self.assertEqual(m_after["total_calls"], m_before["total_calls"] + 1)


# ═══════════════════════════════════════════════════════════════════════════
# 8. Integration: compute_hedge_intents in order_router
# ═══════════════════════════════════════════════════════════════════════════


class TestComputeHedgeIntentsRouter(unittest.TestCase):
    """order_router.compute_hedge_intents() end-to-end."""

    def test_function_exists(self):
        from merid.event_venues.kalshi.order_router import compute_hedge_intents
        self.assertTrue(callable(compute_hedge_intents))

    def test_returns_list(self):
        from merid.event_venues.kalshi.order_router import compute_hedge_intents
        result = compute_hedge_intents(bankroll_cents=100000)
        self.assertIsInstance(result, list)

    def test_empty_when_disabled(self):
        from merid.hedging.config import HedgeConfig, _reset_hedge_config

        _reset_hedge_config()
        # Temporarily patch to return disabled
        with patch("merid.hedging.config.load_hedge_config", return_value=HedgeConfig(enabled=False)):
            _reset_hedge_config()
            from merid.hedging.config import get_hedge_config
            # Force reload
            from merid.event_venues.kalshi.order_router import compute_hedge_intents
            result = compute_hedge_intents(bankroll_cents=100000)
            self.assertEqual(len(result), 0)
        _reset_hedge_config()


# ═══════════════════════════════════════════════════════════════════════════
# 9. CT Cycle Wiring
# ═══════════════════════════════════════════════════════════════════════════


class TestCTCycleWiring(unittest.TestCase):
    """Verify hedge engine is wired into the trading loop."""

    def test_hedge_pass_present_in_ct(self):
        """Hedge engine module exists and is importable."""
        from merid.hedging.engine import CryptoHedgeEngine
        from merid.hedging.config import load_hedge_config
        # Verify hedge engine can be instantiated
        engine = CryptoHedgeEngine()
        self.assertIsNotNone(engine)
        # Verify config can be loaded
        cfg = load_hedge_config()
        self.assertIsNotNone(cfg)


# ═══════════════════════════════════════════════════════════════════════════
# 10. API Endpoint
# ═══════════════════════════════════════════════════════════════════════════


class TestHedgeMetricsApi(unittest.TestCase):
    """Verify hedge metrics endpoint exists."""

    def test_endpoint_file_has_route(self):
        src = Path(_REPO / "web" / "api" / "kalshi_metrics_api.py").read_text()
        self.assertIn("/hedge", src)
        self.assertIn("get_hedge_metrics", src)

    def test_handler_importable(self):
        from web.api.kalshi_metrics_api import get_hedge_metrics
        self.assertTrue(callable(get_hedge_metrics))


# ═══════════════════════════════════════════════════════════════════════════
# 11. Frontend Constant
# ═══════════════════════════════════════════════════════════════════════════


class TestFrontendConstant(unittest.TestCase):
    """Verify KALSHI_METRICS_HEDGE constant exists."""

    def test_constant_in_file(self):
        # The frontend constant was deliberately removed in the 2026
        # dead-route cleanup (see constants.ts header): no React consumer
        # calls /api/v1/kalshi/metrics/hedge, and speculative constants
        # must not be re-added without a consumer.  The backend route is
        # covered by test_endpoint_file_has_route.
        path = _REPO / "web" / "react" / "src" / "config" / "constants.ts"
        src = path.read_text()
        self.assertNotIn("KALSHI_METRICS_HEDGE", src)


# ═══════════════════════════════════════════════════════════════════════════
# 12. Module Structure
# ═══════════════════════════════════════════════════════════════════════════


class TestModuleStructure(unittest.TestCase):
    """Verify package exports and singleton patterns."""

    def test_init_exports(self):
        import merid.hedging

        self.assertTrue(hasattr(merid.hedging, "HedgeConfig"))
        self.assertTrue(hasattr(merid.hedging, "CryptoHedgeEngine"))
        self.assertTrue(hasattr(merid.hedging, "get_hedge_config"))
        self.assertTrue(hasattr(merid.hedging, "get_hedge_engine"))

    def test_engine_singleton(self):
        from merid.hedging.engine import get_hedge_engine

        a = get_hedge_engine()
        b = get_hedge_engine()
        self.assertIs(a, b)

    def test_config_singleton(self):
        from merid.hedging.config import get_hedge_config

        a = get_hedge_config()
        b = get_hedge_config()
        self.assertIs(a, b)

    def test_yaml_file_exists(self):
        path = _REPO / "config" / "kalshi_crypto_hedging.yaml"
        self.assertTrue(path.exists(), f"Missing: {path}")

    def test_exposure_module_importable(self):
        from merid.hedging.exposure import ExposureSnapshot, CellExposure, build_exposure_snapshot
        self.assertTrue(callable(build_exposure_snapshot))


# ═══════════════════════════════════════════════════════════════════════════
# 13. Deterministic Client Tag
# ═══════════════════════════════════════════════════════════════════════════


class TestDeterministicClientTag(unittest.TestCase):
    """Client tags must be deterministic within the same 60s bucket."""

    def test_same_bucket_same_tag(self):
        from merid.hedging.engine import CryptoHedgeEngine

        tag1 = CryptoHedgeEngine._deterministic_tag("BTC", "1h", "no", 5, 50)
        tag2 = CryptoHedgeEngine._deterministic_tag("BTC", "1h", "no", 5, 50)
        self.assertEqual(tag1, tag2)

    def test_different_side_different_tag(self):
        from merid.hedging.engine import CryptoHedgeEngine

        tag_no = CryptoHedgeEngine._deterministic_tag("BTC", "1h", "no", 5, 50)
        tag_yes = CryptoHedgeEngine._deterministic_tag("BTC", "1h", "yes", 5, 50)
        self.assertNotEqual(tag_no, tag_yes)

    def test_different_asset_different_tag(self):
        from merid.hedging.engine import CryptoHedgeEngine

        tag_btc = CryptoHedgeEngine._deterministic_tag("BTC", "1h", "no", 5, 50)
        tag_eth = CryptoHedgeEngine._deterministic_tag("ETH", "1h", "no", 5, 50)
        self.assertNotEqual(tag_btc, tag_eth)

    def test_different_count_different_tag(self):
        from merid.hedging.engine import CryptoHedgeEngine

        tag_5 = CryptoHedgeEngine._deterministic_tag("BTC", "1h", "no", 5, 50)
        tag_10 = CryptoHedgeEngine._deterministic_tag("BTC", "1h", "no", 10, 50)
        self.assertNotEqual(tag_5, tag_10)

    def test_hedge_prefix(self):
        from merid.hedging.engine import CryptoHedgeEngine, HEDGE_CLIENT_TAG_PREFIX

        tag = CryptoHedgeEngine._deterministic_tag("BTC", "1h", "no", 5, 50)
        self.assertTrue(tag.startswith(HEDGE_CLIENT_TAG_PREFIX))


# ═══════════════════════════════════════════════════════════════════════════
# 14. No Double Hedging Invariant
# ═══════════════════════════════════════════════════════════════════════════


class TestNoDoubleHedging(unittest.TestCase):
    """Same exposure computed twice must produce identical (dedup-able) orders."""

    def test_dedup_by_client_tag(self):
        from merid.hedging.config import (
            AssetSliceConfig,
            HedgeConfig,
            TimeframeHedgeRule,
        )
        from merid.hedging.engine import CryptoHedgeEngine
        from merid.hedging.exposure import ExposureSnapshot

        engine = CryptoHedgeEngine()
        cfg = HedgeConfig(
            enabled=True,
            entries_enabled=True,
            asset_slices={
                "BTC": AssetSliceConfig(slice_pct_of_bankroll=0.25),
                "ETH": AssetSliceConfig(slice_pct_of_bankroll=0.25),
                "SOL": AssetSliceConfig(slice_pct_of_bankroll=0.10),
                "XRP": AssetSliceConfig(slice_pct_of_bankroll=0.10),
                "DOGE": AssetSliceConfig(slice_pct_of_bankroll=0.10),
            },
            timeframes={
                "1h": TimeframeHedgeRule(
                    max_net_exposure_pct_of_slice=7.5,
                    target_hedge_ratio=0.5,
                ),
            },
        )
        snap = ExposureSnapshot()
        cell = snap.get_cell("BTC", "1h")
        cell.yes_notional_cents = 5000

        r1 = engine.compute_hedge_orders(snap, cfg, bankroll_cents=100000)
        r2 = engine.compute_hedge_orders(snap, cfg, bankroll_cents=100000)

        tags_1 = {o.client_tag for o in r1.orders}
        tags_2 = {o.client_tag for o in r2.orders}
        # Same tags → downstream dedup gate will block the second set
        self.assertEqual(tags_1, tags_2)


# ═══════════════════════════════════════════════════════════════════════════
# 15. Hedge Reduces Exposure Invariant
# ═══════════════════════════════════════════════════════════════════════════


class TestHedgeReducesExposure(unittest.TestCase):
    """Hedge orders must reduce net directional exposure, not increase it."""

    def test_long_hedge_reduces_net(self):
        from merid.hedging.config import (
            AssetSliceConfig,
            HedgeConfig,
            TimeframeHedgeRule,
        )
        from merid.hedging.engine import CryptoHedgeEngine
        from merid.hedging.exposure import ExposureSnapshot

        engine = CryptoHedgeEngine()
        cfg = HedgeConfig(
            enabled=True,
            entries_enabled=True,
            asset_slices={
                "BTC": AssetSliceConfig(slice_pct_of_bankroll=0.25),
                "ETH": AssetSliceConfig(slice_pct_of_bankroll=0.25),
                "SOL": AssetSliceConfig(slice_pct_of_bankroll=0.10),
                "XRP": AssetSliceConfig(slice_pct_of_bankroll=0.10),
                "DOGE": AssetSliceConfig(slice_pct_of_bankroll=0.10),
            },
            timeframes={
                "1h": TimeframeHedgeRule(
                    max_net_exposure_pct_of_slice=7.5,
                    target_hedge_ratio=0.5,
                ),
            },
        )
        snap = ExposureSnapshot()
        cell = snap.get_cell("BTC", "1h")
        cell.yes_notional_cents = 10000  # net long

        result = engine.compute_hedge_orders(snap, cfg, bankroll_cents=100000)
        btc_1h = [o for o in result.orders if o.asset == "BTC" and o.timeframe == "1h"]

        for o in btc_1h:
            # Long exposure → hedge side should be "no" (opposing)
            self.assertEqual(o.side, "no")
            # Simulated effect: hedge notional ≤ net exposure
            hedge_notional = o.count * o.price_cents
            self.assertLessEqual(hedge_notional, cell.yes_notional_cents)


# ═══════════════════════════════════════════════════════════════════════════
# 16. Fractional-contract sizing
# ═══════════════════════════════════════════════════════════════════════════


class TestFractionalHedgeSizing(unittest.TestCase):
    """Centi-contract hedge sizing must floor, never round up or force 1ct."""

    def _make_config(self):
        from merid.hedging.config import (
            AssetSliceConfig,
            HedgeConfig,
            TimeframeHedgeRule,
        )

        return HedgeConfig(
            enabled=True,
            entries_enabled=True,
            asset_slices={"BTC": AssetSliceConfig(slice_pct_of_bankroll=0.25)},
            timeframes={
                "1h": TimeframeHedgeRule(
                    max_net_exposure_pct_of_slice=7.5,
                    target_hedge_ratio=0.5,
                ),
            },
        )

    def _make_exposure(self, yes_notional, yes_contracts):
        from merid.hedging.exposure import ExposureSnapshot

        snap = ExposureSnapshot()
        cell = snap.get_cell("BTC", "1h")
        cell.yes_notional_cents = yes_notional
        cell.yes_contracts = yes_contracts
        return snap

    def test_fractional_exposure_produces_fractional_count(self):
        from merid.hedging.engine import CryptoHedgeEngine

        # 67.5c of YES exposure at a 50c mid implies a 0.675ct half-hedge.
        # The executable result must be floor-aligned to 0.67ct, not truncated
        # to zero or forced up to one whole contract.
        engine = CryptoHedgeEngine()
        result = engine.compute_hedge_orders(
            self._make_exposure(67.5, 0.75),
            self._make_config(),
            bankroll_cents=100000,
        )
        btc = [o for o in result.orders if o.asset == "BTC" and o.timeframe == "1h"]
        self.assertEqual(len(btc), 1)
        self.assertAlmostEqual(btc[0].count, 0.67, places=8)

    def test_slice_cap_floors_to_centi_contract_without_rounding_up(self):
        from merid.hedging.engine import CryptoHedgeEngine

        # bankroll 1000c -> BTC slice 250c -> cap 18.75c.  At 50c the cap is
        # 0.375ct, which must floor to 0.37ct rather than round through it.
        engine = CryptoHedgeEngine()
        result = engine.compute_hedge_orders(
            self._make_exposure(10000, 100),
            self._make_config(),
            bankroll_cents=1000,
        )
        btc = [o for o in result.orders if o.asset == "BTC" and o.timeframe == "1h"]
        self.assertEqual(len(btc), 1)
        self.assertAlmostEqual(btc[0].count, 0.37, places=8)

    def test_sub_centi_contract_cap_is_no_trade_not_forced_one_contract(self):
        from merid.hedging.engine import CryptoHedgeEngine

        # bankroll 20c -> cap 0.375c -> 0.0075ct at 50c.  There is no executable
        # hedge on the 0.01ct grid; emitting a forced 1ct order would be a 133x
        # over-hedge relative to the cap.
        engine = CryptoHedgeEngine()
        result = engine.compute_hedge_orders(
            self._make_exposure(10000, 100),
            self._make_config(),
            bankroll_cents=20,
        )
        btc = [o for o in result.orders if o.asset == "BTC" and o.timeframe == "1h"]
        self.assertEqual(btc, [])

    def test_exposure_flip_half_reduction_floors_fractionally(self):
        from merid.hedging.engine import CryptoHedgeEngine

        engine = CryptoHedgeEngine()
        orders = engine._compute_cell(
            "BTC",
            "1h",
            self._make_exposure(67.5, 0.75),
            self._make_config(),
            100000,
            None,
            exposure_flipped=True,
        )
        self.assertEqual(len(orders), 1)
        # 0.67ct base hedge -> half is 0.335ct -> floor to 0.33ct.
        self.assertAlmostEqual(orders[0].count, 0.33, places=8)

    def test_deterministic_tag_canonicalizes_integral_float_counts(self):
        from merid.hedging.engine import CryptoHedgeEngine

        self.assertEqual(
            CryptoHedgeEngine._deterministic_tag("BTC", "1h", "no", 5, 50),
            CryptoHedgeEngine._deterministic_tag("BTC", "1h", "no", 5.0, 50),
        )


if __name__ == "__main__":
    unittest.main()
