"""Regression tests for live-resolved position-count limits.

The original 2026-07-14 test asserted the then-current single-contract doctrine
(``max_single_order_contracts == 1`` and per-side contract caps of 1).  That
doctrine is obsolete: production now uses fractional contracts with a higher
hard per-order ceiling, while the independent safety invariant is the number of
*open positions* per asset.  These tests verify the current resolver contract:
the profile carries the ceiling and the production env may lower, but never
raise, the per-asset/global position-count caps.
"""

from pathlib import Path

import yaml

from merid.config.live_config import reset_resolved_live_config, resolve_live_config


def _profile_data() -> dict:
    profile_path = Path("config/profiles/kalshi_crypto_15m_v2.yaml")
    assert profile_path.exists(), "Profile YAML not found"
    with open(profile_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def test_profile_has_explicit_positions_per_asset_key():
    """Position-count cardinality must not be inferred only from contract caps."""
    agent_defaults = _profile_data().get("agent_defaults", {})
    assert "max_positions_per_asset" in agent_defaults
    assert int(agent_defaults["max_positions_per_asset"]) >= 1
    assert int(agent_defaults.get("max_concurrent_positions", 0)) == 5


def test_resolved_position_caps_honor_lower_env_values(monkeypatch):
    """Production's 1-per-asset / 5-global posture resolves through live config."""
    monkeypatch.setenv("MERID_MAX_POSITIONS_PER_ASSET", "1")
    monkeypatch.setenv("MERID_MAX_CONCURRENT_POSITIONS", "5")
    monkeypatch.setenv("MERID_MAX_CONTRACTS_PER_ORDER", "6")
    reset_resolved_live_config()
    try:
        cfg = resolve_live_config(force=True)
        assert cfg.max_positions_per_asset == 1
        assert cfg.max_concurrent_positions == 5
        assert cfg.max_contracts_per_order == 6
    finally:
        reset_resolved_live_config()


def test_env_cannot_raise_positions_per_asset_above_profile(monkeypatch):
    """A hostile or mistaken env raise must resolve to the safer profile ceiling."""
    profile_cap = int(
        _profile_data().get("agent_defaults", {}).get("max_positions_per_asset", 11)
    )
    monkeypatch.setenv("MERID_MAX_POSITIONS_PER_ASSET", str(profile_cap + 1))
    reset_resolved_live_config()
    try:
        cfg = resolve_live_config(force=True)
        assert cfg.max_positions_per_asset == profile_cap
        assert any("Max positions-per-asset override rejected" in c for c in cfg.conflicts_caught)
    finally:
        reset_resolved_live_config()


def test_env_cannot_raise_global_concurrent_positions(monkeypatch):
    """The global concurrent-position count is likewise a one-way safety cap."""
    monkeypatch.setenv("MERID_MAX_CONCURRENT_POSITIONS", "99")
    reset_resolved_live_config()
    try:
        cfg = resolve_live_config(force=True)
        assert cfg.max_concurrent_positions == 5
        assert any("Max concurrent-positions override rejected" in c for c in cfg.conflicts_caught)
    finally:
        reset_resolved_live_config()
