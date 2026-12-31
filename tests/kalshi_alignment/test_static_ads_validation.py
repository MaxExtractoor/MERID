"""Regression tests for the static-tree NTFS ADS boot validation.

2026-12-31: CVE-2026-152758 (starlette StaticFiles/FileResponse on Windows)
makes an alternate data stream inside the served directory an exploit
payload while production runs the vulnerable starlette.  The boot check must
detect planted streams, pass on clean trees, and fail closed for live
trading.  Removal of the check must fail these tests.
"""

import os
import sys
from pathlib import Path

import pytest

from merid.startup_validations import (
    StartupValidationError,
    _enumerate_ntfs_streams,
    validate_static_tree_no_ads,
)

pytestmark = pytest.mark.skipif(os.name != "nt", reason="NTFS streams are Windows-only")


def _plant_ads(path: Path, stream: str = "evilstream", payload: str = "x") -> None:
    with open(str(path) + ":" + stream, "w") as fh:
        fh.write(payload)


def _remove_ads(path: Path, stream: str = "evilstream") -> None:
    try:
        os.remove(str(path) + ":" + stream)
    except OSError:
        pass


class TestStreamEnumeration:
    def test_clean_file_has_no_named_streams(self, tmp_path):
        f = tmp_path / "bundle.js"
        f.write_text("content")
        assert _enumerate_ntfs_streams(f) == []

    def test_planted_stream_is_detected(self, tmp_path):
        f = tmp_path / "bundle.js"
        f.write_text("content")
        _plant_ads(f)
        try:
            streams = _enumerate_ntfs_streams(f)
            assert any("evilstream" in s for s in streams), streams
        finally:
            _remove_ads(f)


class TestValidateStaticTree:
    def test_clean_dist_tree_passes(self, tmp_path, monkeypatch):
        dist = tmp_path / "web" / "react" / "dist" / "assets"
        dist.mkdir(parents=True)
        (dist / "bundle.js").write_text("clean")
        monkeypatch.setenv("MERID_REPO_ROOT", str(tmp_path))
        validate_static_tree_no_ads()  # must not raise

    def test_ads_in_dist_fails_closed_for_live_production(self, tmp_path, monkeypatch):
        dist = tmp_path / "web" / "react" / "dist" / "assets"
        dist.mkdir(parents=True)
        victim = dist / "bundle.js"
        victim.write_text("clean")
        _plant_ads(victim)
        monkeypatch.setenv("MERID_REPO_ROOT", str(tmp_path))
        monkeypatch.setenv("MERID_ENV", "production")
        monkeypatch.setenv("MERID_TRADE_MODE", "live")
        monkeypatch.delenv("MERID_STATIC_ADS_CHECK_OVERRIDE", raising=False)
        try:
            with pytest.raises(StartupValidationError):
                validate_static_tree_no_ads()
        finally:
            _remove_ads(victim)

    def test_override_bypasses_with_noise(self, tmp_path, monkeypatch):
        dist = tmp_path / "web" / "react" / "dist" / "assets"
        dist.mkdir(parents=True)
        victim = dist / "bundle.js"
        victim.write_text("clean")
        _plant_ads(victim)
        monkeypatch.setenv("MERID_REPO_ROOT", str(tmp_path))
        monkeypatch.setenv("MERID_ENV", "production")
        monkeypatch.setenv("MERID_TRADE_MODE", "live")
        monkeypatch.setenv("MERID_STATIC_ADS_CHECK_OVERRIDE", "1")
        try:
            validate_static_tree_no_ads()  # override: must not raise
        finally:
            _remove_ads(victim)

    def test_missing_dist_tree_is_inconclusive_pass(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MERID_REPO_ROOT", str(tmp_path))
        monkeypatch.setenv("MERID_ENV", "production")
        monkeypatch.setenv("MERID_TRADE_MODE", "live")
        validate_static_tree_no_ads()  # no dist tree: dashboard simply unserved
