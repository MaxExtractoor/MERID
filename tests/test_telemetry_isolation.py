import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import utils.logger as utils_logger
from merid.observability.entry_markout import _log_path as entry_markout_log_path


PROJECT_LOG_DIR = (Path(__file__).resolve().parents[1] / "logs").resolve()


def _resolved(path) -> Path:
    return Path(path).resolve()


def test_utils_logger_file_targets_are_test_isolated():
    assert _resolved(utils_logger.LOG_FILE) != PROJECT_LOG_DIR / "full.log"
    assert PROJECT_LOG_DIR not in _resolved(utils_logger.LOG_FILE).parents
    assert PROJECT_LOG_DIR not in _resolved(utils_logger.PRODUCTION_LOG_FILE).parents

    logger = utils_logger.get_logger("telemetry_isolation_test")
    file_paths = [
        _resolved(handler.baseFilename)
        for handler in logger.handlers
        if isinstance(handler, logging.FileHandler)
    ]
    assert file_paths
    assert all(PROJECT_LOG_DIR not in path.parents for path in file_paths)


def test_markout_log_env_pins_are_test_isolated():
    entry_path = _resolved(entry_markout_log_path())
    assert PROJECT_LOG_DIR not in entry_path.parents

    exit_pin = os.environ.get("MERID_EXIT_MARKOUT_LOG")
    assert exit_pin
    assert PROJECT_LOG_DIR not in _resolved(exit_pin).parents

    log_dir_pin = os.environ.get("MERID_LOG_DIR")
    assert log_dir_pin
    assert PROJECT_LOG_DIR not in _resolved(log_dir_pin).parents


def _probe_logger_paths(args, *, env_updates=None, timeout=20):
    repo_root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env.pop("MERID_LOG_DIR", None)
    env.pop("MERID_ENV", None)
    env.update(env_updates or {})
    proc = subprocess.run(
        args,
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    return _resolved(payload["log"]), _resolved(payload["prod"])


def test_replay_env_defaults_to_isolated_log_files():
    code = (
        "import json; import utils.logger as l; "
        "print(json.dumps({'log': str(l.LOG_FILE), 'prod': str(l.PRODUCTION_LOG_FILE)}))"
    )
    log_path, production_path = _probe_logger_paths(
        [sys.executable, "-X", "utf8", "-c", code],
        env_updates={"MERID_ENV": "replay"},
    )
    assert PROJECT_LOG_DIR not in log_path.parents
    assert PROJECT_LOG_DIR not in production_path.parents


def test_replay_script_name_defaults_to_isolated_log_files(tmp_path):
    script = tmp_path / "incident_replay_probe.py"
    repo_root = Path(__file__).resolve().parents[1]
    script.write_text(
        "import sys; sys.path.insert(0, " + repr(str(repo_root)) + ")\n"
        "import json\n"
        "import utils.logger as l\n"
        "print(json.dumps({'log': str(l.LOG_FILE), 'prod': str(l.PRODUCTION_LOG_FILE)}))\n",
        encoding="utf-8",
    )
    log_path, production_path = _probe_logger_paths(
        [sys.executable, "-X", "utf8", str(script)]
    )
    assert PROJECT_LOG_DIR not in log_path.parents
    assert PROJECT_LOG_DIR not in production_path.parents
