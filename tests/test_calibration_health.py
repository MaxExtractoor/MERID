"""Cross-process calibration-refit lock regression tests."""

import json
import time
from pathlib import Path

from merid.prediction import calibration_health as ch


def _spec(script_name: str = "refit_dummy.py") -> dict:
    return {
        "name": "tail_calibration",
        "path": "data/probability_tail_calibration.json",
        "refit": {"script": f"scripts/{script_name}", "args": []},
    }


def _write_lock(root: Path, artifact: Path, payload: dict) -> Path:
    lock = ch._refit_lock_path(artifact)
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(json.dumps(payload), encoding="utf-8")
    return lock


def test_active_external_refit_lock_is_respected(tmp_path, monkeypatch):
    monkeypatch.setattr(ch, "_ROOT", tmp_path)
    artifact = tmp_path / "data/probability_tail_calibration.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("{}", encoding="utf-8")
    script = tmp_path / "scripts/refit_dummy.py"
    script.parent.mkdir(parents=True)
    script.write_text("# dummy\n", encoding="utf-8")
    tmp_out = artifact.with_name("probability_tail_calibration.json.refit-test.tmp.json")
    lock = _write_lock(tmp_path, artifact, {
        "pid": 12345,
        "started_at": time.time(),
        "tmp": str(tmp_out),
        "artifact": str(artifact),
        "script": str(script),
    })

    monkeypatch.setattr(ch, "_pid_matches_script", lambda pid, script_path: True)

    assert ch._promote_or_clear_dead_refit_lock(_spec(), time.time()) is True
    assert lock.exists()
    assert artifact.read_text(encoding="utf-8") == "{}"


def test_dead_external_refit_lock_promotes_complete_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(ch, "_ROOT", tmp_path)
    artifact = tmp_path / "data/probability_tail_calibration.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("{\"old\": true}", encoding="utf-8")
    script = tmp_path / "scripts/refit_dummy.py"
    script.parent.mkdir(parents=True)
    script.write_text("# dummy\n", encoding="utf-8")
    tmp_out = artifact.with_name("probability_tail_calibration.json.refit-test.tmp.json")
    tmp_out.write_text('{"yes_held_prices": [0.5], "metadata": {"source": "test"}}', encoding="utf-8")
    lock = _write_lock(tmp_path, artifact, {
        "pid": 12345,
        "started_at": time.time() - 600,
        "tmp": str(tmp_out),
        "artifact": str(artifact),
        "script": str(script),
    })

    monkeypatch.setattr(ch, "_pid_matches_script", lambda pid, script_path: False)

    assert ch._promote_or_clear_dead_refit_lock(_spec(), time.time()) is True
    assert not lock.exists()
    assert not tmp_out.exists()
    promoted = json.loads(artifact.read_text(encoding="utf-8"))
    assert promoted["metadata"]["source"] == "test"


def test_dead_external_refit_lock_without_tmp_is_cleared(tmp_path, monkeypatch):
    monkeypatch.setattr(ch, "_ROOT", tmp_path)
    artifact = tmp_path / "data/probability_tail_calibration.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("{\"old\": true}", encoding="utf-8")
    tmp_out = artifact.with_name("probability_tail_calibration.json.refit-test.tmp.json")
    lock = _write_lock(tmp_path, artifact, {
        "pid": 12345,
        "started_at": time.time() - 600,
        "tmp": str(tmp_out),
        "artifact": str(artifact),
        "script": str(tmp_path / "scripts/refit_dummy.py"),
    })

    monkeypatch.setattr(ch, "_pid_matches_script", lambda pid, script_path: False)

    assert ch._promote_or_clear_dead_refit_lock(_spec(), time.time()) is False
    assert not lock.exists()
    assert json.loads(artifact.read_text(encoding="utf-8")) == {"old": True}
