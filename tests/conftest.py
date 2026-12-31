"""Global test fixtures for MERID test suite."""

# Explicit test environment. These must be set before any merid module imports
# that initialize settings or singleton clients, and must override the repo-level
# production `.env` values (pydantic BaseSettings gives env precedence over .env).
import os as _os
_os.environ["MERID_ENV"] = "testing"
_os.environ["MERID_LOG_DIR"] = __import__("tempfile").mkdtemp(prefix="merid_pytest_logs_")
_os.environ["MERID_PM_PROFILE"] = "baseline"
_os.environ["MERID_EXIT_FIREWALL_OBSERVE_ONLY"] = "true"
_os.environ["MERID_REQUIRE_EXIT_PARENTAGE"] = "0"
_os.environ["ALLOW_DIRECT_EXECUTION"] = "false"
_os.environ["MERID_ALLOW_CT_SCRIPT_BYPASS"] = "false"
# 2026-08-28: Allow legacy tests that still import the deprecated
# global_execution_guard to collect without failing the test run.
_os.environ["ALLOW_DEPRECATED_RISK_GUARDS"] = "1"
_os.environ["DEBUG_ALLOW_MANUAL_ORDERS"] = "false"
_os.environ["MERID_CFB_RTI_SHADOW_TELEMETRY"] = "0"
# 2026-10-04: the empirical price-calibration overlay defaults to shadow and
# appends to logs/; tests must neither depend on the production artifact nor
# write production telemetry.  EPC tests opt in explicitly.
_os.environ["MERID_EMPIRICAL_CAL_MODE"] = "off"
_os.environ.setdefault(
    "MERID_EMPIRICAL_CAL_LOG_PATH",
    _os.path.join(__import__("tempfile").gettempdir(), "merid_test_epc_obs.jsonl"),
)
# 2026-11-13: the policy give-back reserve is charged off the
# live-written logs/exit_markouts.jsonl; each nightly refit silently
# shifts every decision test's net EV.  Point the loader at a
# nonexistent path so the suite sees the floor reserve it was written
# against.  Tests that exercise give-back write and pin their own
# fixture log explicitly.  (The tail calibrator is intentionally NOT
# pinned here — release-gate tests assert on the shipped artifact.)
_os.environ["MERID_EXIT_MARKOUT_LOG"] = _os.path.join(
    __import__("tempfile").gettempdir(), "merid_test_exit_markouts_absent.jsonl"
)
# 2026-08-24: Force unit tests to run in mock/preview mode so legacy live-mode
# transitions in setUp/tearDown do not throw, and decision-provenance/shared-risk
# guards that require full production stack are not enforced.
_os.environ["MERID_PM_TRADING_MODE"] = "mock"
_os.environ["MERID_ALLOW_LIVE_TRADES"] = "false"
# 2026-09-01: Force the high-level trade mode to paper so the dirty-tree/live-money
# safety gate does not fire on every dev test run with an uncommitted tree.
# Tests that explicitly exercise live-trading startup validation set this to live.
_os.environ["MERID_TRADE_MODE"] = "paper"
# 2026-08-28: The archived crypto15mallocator gate is not available in the
# lean 15m stack; disable it so order-gate unit tests do not fail-closed.
_os.environ["MERID_DISABLE_CRYPTO15M_GATE"] = "1"
_os.environ["MERID_CFB_RTI_ADAPTER"] = "false"
_os.environ["MERID_DISABLE_SHARED_RISK_GUARD"] = "true"
# 2026-08-22: Force direct CF Benchmarks REST source for unit tests that mock
# httpx, otherwise repo .env (MERID_CFB_RTI_SOURCE=kalshi_ws) causes the tests
# to start the live Kalshi WebSocket stream and fail.
_os.environ["MERID_CFB_RTI_SOURCE"] = "direct"
# 2026-09-01: Disable the event-driven bankroll reconciler in unit tests.
# It is tested in tests/monitoring with an explicit instance; live call sites
# must not attempt to fetch a real bankroll service during unrelated tests.
_os.environ["MERID_BANKROLL_RECONCILER_ENABLED"] = "0"
# 2026-08-20: Force the order-router test slippage budget to the default 5c so
# repo .env overrides (e.g. MERID_MAX_SLIPPAGE_CENTS=15) do not break the
# required test suite.
_os.environ["MERID_MAX_SLIPPAGE_CENTS"] = "5"
# 2026-08-31: Legacy velocity tests use seconds-granularity history; allow them
# to be considered fresh without weakening real-time freshness gating.
_os.environ["MERID_VELOCITY_MAX_AGE_MS"] = "60000"
# 2026-09-22 audit: real Kalshi credentials must never be visible to the test
# process. Emptying them makes any direct-auth path fail closed; tests that
# exercise credential handling set their own values via monkeypatch/fixtures.
_os.environ["KALSHI_API_KEY_ID"] = ""
_os.environ["KALSHI_PRIVATE_KEY_PATH"] = ""
# 2026-09-23: Pin the entry-execution hardening knobs so repo `.env` production
# values do not leak into unit tests (merid/settings.py loads .env with
# override=False, and trade_decision reads these at import).  Each feature is
# exercised explicitly in tests/test_entry_execution_hardening.py.
_os.environ["MERID_ANCHOR_VOL_TO_MARKET"] = "0"
_os.environ["MERID_USE_REALIZED_VOL"] = "0"
_os.environ["MERID_MARKET_ANCHOR_MIN_W"] = "0"
_os.environ["MERID_MARKET_ANCHOR_MAX_W"] = "0"
_os.environ["MERID_ENTRY_MIN_SECONDS_TO_EXPIRY"] = "0"
# 2026-11-13: production .env clamps every enabled regime band's min-TTE
# down to 90s (MERID_REGIME_MIN_TTE_FLOOR_S=90, the 2026-10-23 mid-zone
# fix).  market_regime reads it at import; pin it off so the suite sees
# the code-default band floors (balanced >=120s) the regime tests were
# written against.
_os.environ["MERID_REGIME_MIN_TTE_FLOOR_S"] = "0"
_os.environ["MERID_FLB_LONGSHOT_SLOPE"] = "0"
_os.environ["MERID_ENTRY_MAKER_ENABLED"] = "0"
# Settlement-distribution V2 and the settlement-convergence lane: exercised
# explicitly in tests/test_settlement_lane.py; production .env must not enable
# them inside unrelated decision tests.
_os.environ["MERID_SETTLEMENT_DISTRIBUTION_V2"] = "0"
_os.environ["MERID_SETTLEMENT_LANE_ENABLED"] = "0"
_os.environ["MERID_SETTLEMENT_ANCHOR_RELEASE"] = "0"
_os.environ["MERID_SETTLEMENT_MAX_MISSING_SAMPLES"] = "0"
_os.environ["MERID_DISABLE_PRE_SETTLEMENT_CLOSEOUT"] = "0"
_os.environ["MERID_FAV_LOCK_GAIN_CENTS"] = "5"
_os.environ["MERID_DRIFT_LANE_ENABLED"] = "0"
_os.environ["MERID_CHEAP_NO_LANE_ENABLED"] = "0"
_os.environ["MERID_DISABLE_LOSS_STOPS"] = "0"
_os.environ["MERID_SCOPE_PROBE_ENABLED"] = "0"
# Equal-dollar-loss sizing is a production risk layer whose exact contract
# counts would make unrelated legacy cap/Kelly tests order-dependent.  Pin it
# off globally; tests/test_risk_sizing_position_limits_2026_12_21.py opts in
# explicitly and verifies the production behavior.
_os.environ["MERID_RISK_SCALED_SIZING_ENABLED"] = "0"
_os.environ["MERID_PER_TRADE_LOSS_BUDGET_CENTS"] = "50"
# 2026-12-19: the strike-doom entry cushion veto alters terminal reasons for
# legacy decision tests built on adverse spot/strike geometry.  Pin it off
# globally; exercised explicitly in tests/test_strike_doom_entry_veto.py.
_os.environ["MERID_ENTRY_CUSHION_VETO_ENABLED"] = "0"
_os.environ["MERID_NO_EDGE_LOSS_SALVAGE_ENABLED"] = "1"
_os.environ["MERID_NO_EDGE_LOSS_SALVAGE_IGNORE_DISABLE"] = "0"
# 2026-10-01 (post_drawdown epoch): the side-aware conviction gate
# (|p-0.5| >= delta) blocks coin-flip entries by default.  Pin it off here
# so legacy decision tests that exercise other gates with near-50% p values
# keep their expected terminal reasons; it is exercised explicitly in
# tests/test_directional_regime.py.
_os.environ["MERID_CONVICTION_GATE_ENABLED"] = "0"
# 2026-10-07 (moneyness audit): same convention as the conviction gate —
# the coin-flip/price-cap veto is on by default in production but pinned
# off here so legacy decision tests keep their expected terminal reasons;
# it is exercised explicitly in tests/test_directional_regime.py.
_os.environ["MERID_MONEYNESS_GATE_ENABLED"] = "0"
_os.environ["MERID_MONEYNESS_EV_RELIEF_ENABLED"] = "0"
# 2026-11 (pinned-favorite lane): production .env arms the bounded 92-98c
# favorite lane; pin it off here so legacy decision tests keep their
# expected terminal reasons.  Exercised explicitly in
# tests/test_pinned_fav_lane.py.
_os.environ["MERID_PINNED_FAV_ENABLED"] = "0"
# 2026-11-16 (streaming calibration): production .env arms live-settlement
# streaming calibration bounds; pin it off here so unit tests exercising
# decision mechanics are isolated from live outcome state.
_os.environ["MERID_STREAM_CAL_ENABLED"] = "0"
# 2026-11-13: production .env arms lane-scoped moneyness cap overrides
# (MERID_PINNED_FAV_MONEYNESS_CAP_CENTS_{SIDE}_{ASSET}=98/99) that
# supersede the per-asset moneyness cap the suite was written against.
# "" reads as unset (_env_float parse-fail -> None -> per-asset cap),
# and .env cannot override an already-set key.
for _side in ("YES", "NO"):
    for _asset in ("BTC", "ETH", "SOL", "XRP", "DOGE"):
        _os.environ[
            f"MERID_PINNED_FAV_MONEYNESS_CAP_CENTS_{_side}_{_asset}"
        ] = ""
# 2026-10-20 (pinned-fav maker mode): production .env re-centers the lane
# band on the resting-bid window (82-91c).  Pin the mode off globally —
# the taker-mode 92-98c reserved band is the default the suite was
# written against; maker-mode tests opt in via fixture.
_os.environ["MERID_PINNED_FAV_MAKER_MODE"] = "0"
# 2026-11-13 (late-edge probe): production .env arms the bounded TTE-floor
# exception lane (10-69.99c own-side bid, TTE 60-120s); pin it off here so
# legacy decision tests keep their expected terminal reasons — the lane
# also reads MERID_ENTRY_MIN_SECONDS_TO_EXPIRY (pinned "0" above) as its
# domain ceiling, so it is inert either way.  Exercised explicitly in
# tests/test_late_edge_probe.py.
_os.environ["MERID_LATE_EDGE_PROBE_ENABLED"] = "0"
# 2026-10-20 (mid-window NO relief): production .env arms an 8c bound
# relief for the measured-positive NO mid-window cohort — it collapses the
# NO-side dynamic bound and would re-attribute/re-admit candidates in
# suites written against the unrelieved bound.  Pin off globally;
# tests/test_midwin_no_relief.py opts in via monkeypatch.
_os.environ["MERID_EDGE_MIDWIN_RELIEF_CENTS_NO"] = "0"
_os.environ["MERID_EDGE_MIDWIN_RELIEF_CENTS_YES"] = "0"
# 2026-10-17: production .env arms negative per-cohort provisional floors
# (MERID_PROVISIONAL_MIN_EV_C_*) — they change no-edge terminal labels to
# edge_below_lane_floor.  Restore the code defaults (positive bounds) via
# explicit sets — popping does not work because merid.settings runs
# load_dotenv(override=False) at its first import and re-fills absent
# vars from .env.  Lane tests opt in explicitly.
_os.environ["MERID_PROVISIONAL_MIN_EV_FLOOR_C"] = "0"
_os.environ.pop("MERID_PROVISIONAL_MIN_EV_C", None)
for _pf_k, _pf_v in {
    "MERID_PROVISIONAL_MIN_EV_C_BTC_YES": "2.5",
    "MERID_PROVISIONAL_MIN_EV_C_BTC_NO": "2.0",
    "MERID_PROVISIONAL_MIN_EV_C_ETH_YES": "2.5",
    "MERID_PROVISIONAL_MIN_EV_C_ETH_NO": "2.0",
    "MERID_PROVISIONAL_MIN_EV_C_SOL_YES": "3.0",
    "MERID_PROVISIONAL_MIN_EV_C_SOL_NO": "2.5",
    "MERID_PROVISIONAL_MIN_EV_C_XRP_YES": "3.0",
    "MERID_PROVISIONAL_MIN_EV_C_XRP_NO": "2.5",
    "MERID_PROVISIONAL_MIN_EV_C_DOGE_YES": "3.0",
    "MERID_PROVISIONAL_MIN_EV_C_DOGE_NO": "2.5",
}.items():
    _os.environ[_pf_k] = _pf_v
# Markout telemetry must not write into production logs during tests.
_os.environ["MERID_ENTRY_MARKOUT_LOG"] = str(
    __import__("pathlib").Path(
        __import__("tempfile").gettempdir()
    ) / "merid_test_entry_markouts.jsonl"
)

# ── Durable-state isolation (2026-09-22 audit) ─────────────────────────────
# Tests must never read or write the production-like durable state under the
# repository ``data/`` directory.  Redirect every env-overridable write path to
# a per-process scratch directory (each xdist worker gets its own).  Paths that
# point at checked-in read-only config/calibration artifacts are intentionally
# left alone.
import tempfile as _tempfile
_TEST_STATE_DIR = _tempfile.mkdtemp(prefix="merid_pytest_state_")
_os.makedirs(_TEST_STATE_DIR, exist_ok=True)
for _env_key, _fname in {
    "MERID_RISK_KS_FILE": "risk_kill_switch.json",
    "MERID_GAUNTLET_VERDICTS": "gauntlet_verdicts.jsonl",
    "MERID_DEPLOYMENT_STATE": "deployment_state.json",
    "MERID_PORTFOLIO_EVENT_LOG_DB": "portfolio_event_log.db",
    "MERID_FILLS_DB_PATH": "kalshi_fills.db",
    "MERID_FILLS_INTENT_INDEX_PATH": "kalshi_fills_intent_index.json",
    "MERID_APPLIED_FILL_IDS_PATH": "kalshi_applied_fill_ids.json",
    "MERID_PENDING_TP_TARGETS_PATH": "kalshi_pending_tp_targets.json",
    "MERID_ORDER_ID_CLIENT_TAG_PATH": "kalshi_order_id_to_client_tag.json",
    "MERID_EXIT_INTENT_PERSISTENCE_PATH": "exit_intents.json",
    "MERID_LIVE_RUNTIME_STATE_PATH": "live_runtime_state.json",
    "MERID_WINDOW_STATE_FILE": "window_state.json",
    "MERID_SETTLEMENT_OUTCOMES_PATH": "settlement_outcomes.jsonl",
    "MERID_LOOP_DIAG_FILE": "loop_diag.jsonl",
    "MERID_REJECTED_CANDIDATES_LOG": "rejected_candidates.jsonl",
    "MERID_HYBRID_SIGNAL_AUDIT_PATH": "hybrid_signal_audit.jsonl",
    "MERID_TAIL_AB_SHADOW_LOG_PATH": "tail_ab_shadow.jsonl",
    "MERID_MODEL_CAL_LOG_PATH": "model_calibration_observations.jsonl",
    "MERID_SHADOW_SIDE_TELEMETRY_PATH": "shadow_side_telemetry.jsonl",
    "MERID_DECISION_TELEMETRY_PATH": "decision_telemetry.jsonl",
    "MERID_DECISION_AUDIT_DB_PATH": "decision_audit.db",
    "MERID_GOLDEN_RECORDS_DB": "golden_records.db",
    "MERID_EDGE_DB": "edge.db",
    "MERID_BETTING_DB": "betting.db",
    "MERID_COGNITIVE_DB": "cognitive.db",
    "MERID_FLOW_DB": "flow.db",
    "MERID_LLM_GOVERNANCE_DB": "llm_governance.db",
    "MERID_TRADE_ATTRIBUTION_DB_PATH": "trade_attribution.db",
    "MERID_CALIBRATION_DB": "calibration.db",
    "MERID_AUDIT_DECOMPOSITION_PATH": "audit_decomposition.json",
    "MERID_MODEL_DECOMPOSITION_PATH": "model_decomposition.json",
    "MERID_EV_EXIT_LOG_DIR": "ev_exit_log",
    "MERID_SHADOW_TELEMETRY_DIR": "shadow_telemetry",
    "MERID_AUDIT_OUTPUT_DIR": "audit_output",
    "MERID_PROBE_OUTPUT_DIR": "probe_output",
    "MERID_REPLAY_STATE_DIFF_DIR": "replay_state_diff",
    "MERID_INGRESS_RECORDING_DIR": "ingress_recording",
    "MERID_HEDGE_DATA_DIR": "hedge_data",
    "MERID_CB_HTTP_WATERMARK_PATH": "cb_http_watermark.json",
    "MERID_CB_HALT_STATE_PATH": "cb_halt.json",
    "MERID_RECONCILIATION_REPORT_PATH": "reconciliation_report.json",
    "MERID_SESSION_METADATA_PATH": "kalshi_session_metadata.json",
    "MERID_PAPER_LADDER_STATE_PATH": "paper_ladder_state.json",
    "MERID_PAPER_POSITIONS_PATH": "paper_positions.json",
    "MERID_PROB_ACCURACY_DB": "prob_accuracy.db",
    "MERID_ENTRY_PROVENANCE_PATH": "entry_provenance_snapshots.json",
    "MERID_PROMOTION_STATES_PATH": "promotion_states.json",
    "MERID_RISK_STATE_PATH": "risk_state.json",
    "MERID_RISK_AUDIT_LOG": "risk_audit_chain.jsonl",
    "MERID_HEALTH_DIAGNOSTIC_PATH": "health_diagnostic.txt",
    "MERID_TRADE_TRACE_PATH": "kalshi_trade_trace.jsonl",
    "MERID_WINDOW_STATE_FILE": "window_exposure_state.json",
    "MERID_REWARD_ENGINE_DB": "reward_engine.db",
    "MERID_WARMUP_SNAPSHOTS_DIR": "warmup_snapshots",
    "MERID_RUN_SUMMARIES_DIR": "run_summaries",
    "MERID_INGRESS_DIR": "ingress",
    "MERID_KALSHI_ARCHIVE_DIR": "kalshi_archive",
    "MERID_CREDENTIALS_PATH": "credentials/kalshi.json",
    "MERID_PROFILE_SNAPSHOTS_DIR": "profile_snapshots",
    "MERID_KALSHI_ORDER_ATTEMPT_DB": "kalshi_order_attempts.db",
    "MERID_SESSION_LOG_PATH": "session_log.jsonl",
    "MERID_REJECTIONS_DIR": "rejections",
    "MERID_BACKUP_DIR": "backups",
    # Threshold-cell lane: state, lifecycle log, and fill-quality records are
    # live-trading evidence — tests must never write to the real files.
    "MERID_THRESHOLD_CELL_STATE_PATH": "threshold_cell_lane.json",
    "MERID_THRESHOLD_CELL_LIFECYCLE_PATH": "threshold_cell_lifecycle.jsonl",
    "MERID_FILL_QUALITY_PATH": "fill_quality.jsonl",
    # Current-build provisional lane: same isolation contract.
    "MERID_PROVISIONAL_STATE_PATH": "current_build_provisional_lane.json",
    "MERID_PROVISIONAL_LIFECYCLE_PATH": "current_build_provisional_lifecycle.jsonl",
    "MERID_PROVISIONAL_EVIDENCE_DIR": "cbp_evidence",
    # Directional side-throttle (post_drawdown epoch): the seeded production
    # file holds both sides in manual-review suspension — tests must start
    # from a clean throttle and exercise suspensions explicitly.
    "MERID_DIRECTIONAL_THROTTLE_PATH": "directional_throttle.json",
    # Late-edge probe lane (2026-11-13): the durable daily emission counter
    # must never read production state.
    "MERID_LATE_EDGE_PROBE_STATE_PATH": "late_edge_probe_fills.json",
    # Regime EMA/hysteresis state: production persistence must not leak into
    # tests (stale confirmed labels would change gate verdicts).
    "MERID_DIRECTIONAL_REGIME_STATE_PATH": "directional_regime_state.json",
    # Exit lifecycle: arbiter attempts + trailing-stop state persist under
    # data/ in production; any test touching position fills can write them.
    "MERID_EXIT_STATE_PATH": "position_exit_state.json",
    "MERID_EXIT_ATTEMPTS_PATH": "exit_attempts.json",
    # Fade gate (drift-lane cohort evidence): state + samples persist under
    # data/ and the settlement read-source under logs/ in production.  Any
    # trade-decision test that reaches the drift lane writes them — redirect
    # all three so the durable-state diff stays clean.  The settlements
    # source shares the redirected settlement_outcomes.jsonl so the gate
    # reads the same isolated file the rest of the suite writes.
    "MERID_FADE_GATE_STATE_PATH": "fade_gate_state.json",
    "MERID_FADE_GATE_SAMPLES_PATH": "fade_gate_samples.jsonl",
    "MERID_FADE_GATE_SETTLEMENTS_PATH": "settlement_outcomes.jsonl",
    # Lane state / evidence stores that persist under data/ in production.
    # Any trade-decision test reaching these lanes writes fills counters,
    # daily budgets, or cohort state — redirect so the durable diff stays
    # clean.  (2026-11-17: fade_gate + drift/pf/cheap lane states surfaced
    # as pollution when the trading server was down.)
    "MERID_DRIFT_LANE_STATE_PATH": "drift_lane_state.json",
    "MERID_PINNED_FAV_STATE_PATH": "pinned_fav_fills.json",
    # NOTE: MERID_LIVE_EVIDENCE_PATH is intentionally NOT redirected here —
    # trade_decision._load_live_evidence and the ledger refresh treat an
    # unset var under pytest as "ignore the machine-local artifact" and
    # tests opt in by setting it explicitly.  Force-setting it to an empty
    # tmp file flips the gate to artifact_missing/unusable and changes
    # unrelated decision outcomes.
    "MERID_EVIDENCE_ESCAPE_STATE_PATH": "evidence_escape_fills.json",
    "MERID_EVIDENCE_REHAB_STATE_PATH": "evidence_rehab_probes.json",
    "MERID_CANARY_DAILY_FILE": "canary_taker_lane.json",
    "MERID_EMM_DAILY_FILE": "emm_lane.json",
    "MERID_MAKER_BID_DAILY_FILE": "maker_bid_lane.json",
    "MERID_MBAND_DAILY_FILE": "marginal_band_lane.json",
    "MERID_GOLDEN_RECORDS_JSONL": "golden_records.jsonl",
    "MERID_SETTLEMENT_GRADED_PATH": "settlement_graded_keys.jsonl",
    "MERID_WINDOW_PLAN_STATE_PATH": "window_plan_state.json",
    "MERID_WINDOW_QUOTA_STATE_PATH": "window_quota_fills.json",
}.items():
    # Force-set (not setdefault): a developer env pointing at real data/ paths
    # must not leak production state into the test process.
    _os.environ[_env_key] = _os.path.join(_TEST_STATE_DIR, _fname)

# ── Env-clear protection (2026-09-22 audit) ────────────────────────────────
# Tests that do ``patch.dict(os.environ, clear=True)`` wipe every redirect above
# mid-test, so durable writers fall back to repo ``data/`` defaults and pollute
# production-like state.  Replace os.environ with a subclass whose clear()
# re-pins the test-isolation keys.  patch.dict patches the environ object in
# place, so the pin survives any env-clearing block; outside the block the
# pinned values are identical to the ones conftest already set.
class _PinnedEnviron(type(_os.environ)):  # type: ignore[misc]
    _pinned: dict = {}

    def clear(self) -> None:  # type: ignore[override]
        super().clear()
        self.update(self._pinned)


_PINNED_KEYS = [
    "MERID_ENV", "MERID_LOG_DIR", "MERID_PM_PROFILE", "MERID_EXIT_FIREWALL_OBSERVE_ONLY",
    "MERID_REQUIRE_EXIT_PARENTAGE", "ALLOW_DIRECT_EXECUTION",
    "MERID_DISABLE_LOSS_STOPS", "MERID_NO_EDGE_LOSS_SALVAGE_ENABLED",
    "MERID_NO_EDGE_LOSS_SALVAGE_IGNORE_DISABLE",
    "MERID_ALLOW_CT_SCRIPT_BYPASS", "ALLOW_DEPRECATED_RISK_GUARDS",
    "DEBUG_ALLOW_MANUAL_ORDERS", "MERID_CFB_RTI_SHADOW_TELEMETRY",
    "MERID_PM_TRADING_MODE", "MERID_ALLOW_LIVE_TRADES", "MERID_TRADE_MODE",
    "MERID_DISABLE_CRYPTO15M_GATE", "MERID_CFB_RTI_ADAPTER",
    "MERID_DISABLE_SHARED_RISK_GUARD", "MERID_CFB_RTI_SOURCE",
    "MERID_BANKROLL_RECONCILER_ENABLED", "MERID_MAX_SLIPPAGE_CENTS",
    "MERID_VELOCITY_MAX_AGE_MS", "KALSHI_API_KEY_ID", "KALSHI_PRIVATE_KEY_PATH",
] + [k for k in _os.environ if isinstance(k, str) and (
    k.startswith("MERID_") and _os.environ.get(k, "").startswith(_TEST_STATE_DIR))]

_new_environ = _PinnedEnviron(
    _os.environ._data,
    _os.environ.encodekey,
    _os.environ.decodekey,
    _os.environ.encodevalue,
    _os.environ.decodevalue,
)
_new_environ._pinned = {k: _os.environ[k] for k in _PINNED_KEYS if k in _os.environ}
_os.environ = _new_environ

# Orphan / optional-dep modules — would break ``pytest --collect-only`` (CI gate).
collect_ignore = [
    "analytics/test_roi_integration.py",
    "integration/test_web3_integration.py",
    "test_agent_wiring.py",
    # Orphan: targets web/api/websocket_health.py, a module deleted with the
    # legacy stack — collection errors out on the missing file.
    "web/test_websocket_health.py",
    # Removed non-existent files: test_consensus_loop2.py, test_consensus_loop3.py, test_consensus_loop4.py
    "legacy/test_dev_swarm.py",
    # test_forecasters.py - Fixed and now passes (21 passed, 3 skipped for legacy consensus modules)
    # test_metrics.py - Fixed and now passes (51 passed)
    "test_logging/test_merid_adapted_patterns.py",
    "test_logging/test_merid_canonical_patterns.py",
    "test_logging/test_merid_cohesive_patterns.py",
    "test_logging/test_merid_dropin_patterns.py",
    "test_logging/test_merid_end_to_end_patterns.py",
    "test_logging/test_merid_focused_patterns.py",
    "test_logging/test_merid_logging.py",
    "test_logging/test_merid_production_patterns.py",
    # Tests with missing imports (legacy modules not present in current codebase)
    "test_kalshi_signals.py",
    "test_live_feeds.py",
    "test_logging/test_run_logging.py",
    "test_logging/test_structured_logging.py",
    "test_loop.py",
    "test_loop_tick_optimizations.py",
    "test_opinion_strategy_eval.py",
    "test_paper_session.py",
    "test_per_market_kill_switch.py",
    "test_pm_agent_opinions.py",
    "test_promotion_api.py",
    "test_promotion_e2e.py",
    "test_promotion_log.py",
    "test_promotion_report.py",
    "test_proposal_generation.py",
    "test_regime_system.py",
    "test_replay_grading.py",
    "test_sections_1_7.py",
    "test_settlement_poller_contract_audit.py",
    "test_signal_layer.py",
    "test_signals.py",
    "test_social_broadcaster.py",
    "test_strategy_real_eval.py",
    "test_telegram_execute.py",
    "test_telegram_market_batch.py",
    "test_trading_agent_canonical_config.py",
    "test_trading_hours_guard.py",
    "test_unified_edge_integration.py",
    "test_unified_pipeline.py",
    "test_ws_price_feed.py",
    # Additional tests with missing imports or legacy dependencies
    "core/test_oracle.py",
    "core/test_system_orchestrator.py",
    # tests/core is a legacy multi-agent / blockchain / generic subsystem
    # test directory and is not part of the 15m Kalshi crypto production
    # stack.  The production path is covered by tests/event_venues/kalshi,
    # tests/position_management, tests/test_loop_15m_*, merid/tests, etc.
    "core",
    # Non-15m legacy subsystems that fail against the current code base
    # (outdated RiskController API, generic trading guard, legacy Kalshi client,
    # non-Kalshi executors). They are not on the 15m production release path.
    "merid/event_venues/test_kalshi_client_batch66_fixed.py",
    "merid/event_venues/test_kalshi_client_batch71.py",
    "merid/execution/executors/test_alpaca_batch112.py",
    "merid/execution/executors/test_alpaca_executor_coverage.py",
    "risk/test_kill_switch_ci.py",
    "risk/test_risk_limits.py",
    "trading/guards/test_trading_guard.py",
    # Legacy data feed / schema tests that drifted from the current
    # UnifiedSpotService / MAX_SPOT_AGE_HARD / Decimal handling. Not on the
    # 15m production path; the spot SLA contract tests above still exercise
    # data.spot_sla_config.
    "data/test_live_price_feed.py",
    "data/test_market_data_schemas.py",
    "data/test_spot_service_regression.py",
    "data/test_unified_spot_service_health.py",
    # Legacy integration tests that use stale mocks, Redis, the old
    # kalshi_api module, or e2e simulators not wired to the 15m stack.
    "integration/test_http_mocks.py",
    "integration/test_integration_components.py",
    "integration/test_kalshi_api.py",
    "integration/test_kalshi_e2e_stress.py",
    "integration/test_trade_flow.py",
    "integration/test_trading_flow_e2e.py",
    "event_venues/polymarket/test_polymarket_client_refactored.py",
    "event_venues/polymarket/test_polymarket_venue_client.py",
    "event_venues/polymarket/test_polymarket_venue_models.py",
    "event_venues/polymarket/test_trading.py",
    "event_venues/polymarket/test_ws.py",
    "event_venues/polymarket/test_ws_reconnect.py",
    "event_venues/test_polymarket_client.py",
    "event_venues/test_polymarket_models.py",
    "execution/executors/test_coinbase.py",
    "execution/executors/test_jupiter.py",
    "execution/executors/test_kalshi_enhanced.py",
    "execution/executors/test_kalshi_enhanced_resilience_contract.py",
    "execution/test_additional_executors.py",
    "executors/test_coinbase_executor.py",
    "integration/test_scalability.py",
    "integration/test_swarm_health_gating.py",
    "integration/test_venue_failure_modes.py",
    "legacy/test_governance_notifier.py",
    "legacy/test_sports_live_betting.py",
    "legacy/test_swarm_vs_single_agent_benchmark.py",
    "merid/execution/executors/test_coinbase_batch114.py",
    "merid/execution/executors/test_coinbase_executor_coverage.py",
    "merid/execution/executors/test_cronos_onchain.py",
    "merid/execution/executors/test_cronos_onchain_batch56.py",
    "merid/execution/executors/test_cronos_onchain_batch65.py",
    "merid/execution/executors/test_cronos_onchain_coverage.py",
    "merid/execution/executors/test_crypto_com.py",
    "merid/execution/executors/test_crypto_com_batch118.py",
    "merid/execution/executors/test_crypto_com_batch57.py",
    "merid/execution/executors/test_crypto_com_batch61.py",
    "merid/execution/executors/test_crypto_com_coverage.py",
    "merid/execution/executors/test_fulcrom.py",
    "merid/execution/executors/test_fulcrom_batch117.py",
    "merid/execution/executors/test_fulcrom_batch58.py",
    "merid/execution/executors/test_fulcrom_batch62.py",
    "merid/execution/executors/test_fulcrom_coverage.py",
    "merid/execution/executors/test_jupiter_batch115.py",
    "merid/execution/executors/test_jupiter_batch59.py",
    "merid/execution/executors/test_jupiter_batch63.py",
    "merid/execution/executors/test_jupiter_coverage.py",
    "merid/execution/executors/test_merid_coinbase_executor.py",
    "merid/execution/executors/test_merid_jupiter_executor.py",
    "merid/execution/executors/test_webull.py",
    "merid/execution/executors/test_webull_batch116.py",
    "merid/execution/executors/test_webull_batch60.py",
    "merid/execution/executors/test_webull_batch64.py",
    "merid/execution/executors/test_webull_coverage.py",
    "merid/test_agent_grid_startup_health.py",
    "merid/test_neutral_streak_tracker.py",
    "pipeline/test_robustness.py",
    "pipelines/test_backtest_harness.py",
    "pipelines/test_feature_bundle.py",
    "pipelines/test_observability.py",
    "pipelines/test_orchestrator_integration.py",
    "pipelines/test_pipeline_schema.py",
    "pipelines/test_pre_trade_risk.py",
    "policy/test_qinline_policy.py",
    "prediction/test_golden_path_15m.py",
    "publishing/test_kalshi_insight_pipeline.py",
    "reconciliation/test_kalshi_reconciler_kill_guard.py",
    "reconciliation/test_kalshi_reconciler_operator_matrix.py",
    "risk/test_integration_lifecycle.py",
    "risk/test_invariants.py",
    "risk/test_kalshi_crypto_risk.py",
    "rti/test_rti_settlement_contracts.py",
    "rti/test_settlement_abuse.py",
    "safety/test_integration_validator.py",
    "scenario/test_pass9_scenarios.py",
    "signals/test_btc_anchor_gate.py",
    "signals/test_decision_logger.py",
    "signals/test_momentum_ranker.py",
    "signals/test_regime_engine.py",
    "signals/test_timeframe_fusion.py",
    "signals/test_unified_regime_classifier.py",
    "test_asset_extraction.py",
    "test_band_strategy_15m.py",
    "test_bankroll_reconciliation_fixes.py",
    "test_canonical_agents.py",
    "test_continuous_trader_vol_benchmark.py",
    "test_crypto_alert_router.py",
    "test_crypto_kalshi_sizing_fix.py",
    "test_crypto_threshold_matrix_v2.py",
    "test_crypto_top_edge.py",
    "test_crypto_top_edge_stress.py",
    "test_e2e_golden_path.py",
    "test_edge_priority_enforcement.py",
    "test_entry_window_metrics.py",
    "test_full_pipeline_integration.py",
    "test_fvg_hierarchy.py",
    "test_fvg_integration.py",
    "test_hardening.py",
    "test_inference_explainability.py",
    "test_kalshi_crypto_e2e_coverage.py",
    "test_kalshi_grid_integration.py",
    "test_kalshi_reconciler.py",
    # Legacy generic trading adapter / strategy tests not part of the 15m
    # Kalshi crypto production stack.  Re-enable individually if they are
    # migrated to the profile-driven, centi-contract, kill-switch-aware API.
    "trading",
    "trading/test_global_execution_guard_reset.py",
    "trading/test_global_risk_guard_singleton.py",
    "trading/test_kalshi_crypto_configurator.py",
    "trading/test_kalshi_ct_bankroll_refactor.py",
    "trading/test_risk_oversizing_regression.py",
    "trading/test_scalper_single_batch.py",
    "trading/test_topn_allocator.py",
    "trading/test_topn_integration.py",
    "trading/test_topn_top3_alignment.py",
    "web/api/test_explainability_decisions_endpoint.py",
    # Logging tests with missing imports (already in list above, removing duplicates)
    # Legacy / hang-prone Kalshi sub-modules not on the 15m production gate.
    "event_venues/kalshi/test_concurrent_fills_postgres.py",
    "event_venues/kalshi/test_fills_ledger.py",
    "event_venues/kalshi/test_kalshi_lag_classification.py",
    "event_venues/kalshi/test_kalshi_market_state.py",
    "event_venues/kalshi/test_kalshi_market_state_regression.py",
    "event_venues/kalshi/test_ws.py",
    "event_venues/kalshi/test_ws_bridge_dual_queue.py",
    "event_venues/kalshi/test_ws_bridge_fvg_integration.py",
    "event_venues/kalshi/test_ws_reconnect.py",
    # Legacy non-15m executor / client tests with stale attribute contracts.
    "execution/executors/test_alpaca.py",
    "execution/executors/test_kalshi.py",
    "kalshi/test_auth_and_transport.py",
    # Legacy generic Kalshi strategy / paper-trading / stress suites not on
    # the 15m production path.  The canonical 15m venue coverage is in
    # tests/event_venues/kalshi and the required verification list.
    "kalshi/",
]

import logging as _stdlib_logging
import os
import shutil
import sys
import tempfile
import types
from pathlib import Path

# ── Prevent 49-second Neo4j/Redis cold-start ────────────────────────────────
# utils.logger connects to external services on first import.  Replace
# get_logger with stdlib logging before any merid module is loaded so that
# --checklist-collect=merid,trading,core doesn't trigger the retry chain.
if "utils.logger" not in sys.modules:
    import contextvars as _contextvars
    import json as _json
    import datetime as _datetime
    _ul = types.ModuleType("utils.logger")
    # Use a temp directory so tests that write through the logger don't
    # touch the production log files, but still see the expected handlers.
    _ul._log_dir = Path(tempfile.mkdtemp(prefix="merid_test_logs_"))  # type: ignore[attr-defined]
    _ul.LOG_FILE = _ul._log_dir / "full.log"  # type: ignore[attr-defined]
    _ul.PRODUCTION_LOG_FILE = _ul._log_dir / "server_output.log"  # type: ignore[attr-defined]
    _ul.startup_log_cleanup = lambda: None  # type: ignore[attr-defined]

    # Shared test handlers so every logger looks like the real one.
    _ul._test_text_formatter = _stdlib_logging.Formatter(
        "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        "%Y-%m-%d %H:%M:%S",
    )
    _ul._test_file_handler = _stdlib_logging.FileHandler(
        _ul.LOG_FILE, encoding="utf-8"
    )
    _ul._test_file_handler.setFormatter(_ul._test_text_formatter)
    _ul._test_prod_handler = _stdlib_logging.FileHandler(
        _ul.PRODUCTION_LOG_FILE, encoding="utf-8"
    )
    _ul._test_prod_handler.setFormatter(_ul._test_text_formatter)
    # Bind to the real process stderr, not the capture stream active at
    # conftest-import time — a captured sys.stderr is closed when the phase
    # ends and every later emit raises "I/O operation on closed file".
    _ul._test_stream_handler = _stdlib_logging.StreamHandler(sys.__stderr__)
    _ul._test_stream_handler.setFormatter(_ul._test_text_formatter)

    def _ul_get_logger(name: str) -> _stdlib_logging.Logger:
        """Test-safe get_logger with the same handler shape as utils/logger.py."""
        logger = _stdlib_logging.getLogger(name)
        if not logger.handlers:
            logger.addHandler(_ul._test_file_handler)
            logger.addHandler(_ul._test_prod_handler)
            logger.addHandler(_ul._test_stream_handler)
        logger.setLevel(_stdlib_logging.INFO)
        # Propagate to root so pytest's caplog fixture can capture records.
        logger.propagate = True
        return logger  # type: ignore[return-value]

    _ul.get_logger = _ul_get_logger  # type: ignore[attr-defined]
    _ul.getLogger = _ul_get_logger  # type: ignore[attr-defined]

    # Lazily delegate attributes the stub doesn't provide (JsonFormatter,
    # SensitiveDataFilter, format_price, cleanup_old_logs, ...) to the real
    # utils/logger.py loaded under a private module name — the stub keeps
    # ownership of get_logger/log paths while source-level tests see the
    # real implementations.
    def _ul_real_module():
        real = getattr(_ul, "_real_mod", None)
        if real is None:
            import importlib.util as _ilu
            spec = _ilu.spec_from_file_location(
                "_merid_utils_logger_real",
                str(Path(__file__).resolve().parent.parent / "utils" / "logger.py"),
            )
            real = _ilu.module_from_spec(spec)
            spec.loader.exec_module(real)
            _ul._real_mod = real  # type: ignore[attr-defined]
        return real

    def _ul_module_getattr(name: str):
        try:
            return getattr(_ul_real_module(), name)
        except Exception as exc:
            raise AttributeError(name) from exc

    _ul.__getattr__ = _ul_module_getattr  # type: ignore[attr-defined]

    # Provide correlation-ID helpers used by web/main.py middleware
    _ul.correlation_id_var = _contextvars.ContextVar("correlation_id", default=None)  # type: ignore[attr-defined]
    _ul.get_correlation_id = lambda: _ul.correlation_id_var.get()  # type: ignore[attr-defined]
    _ul.set_correlation_id = lambda cid: _ul.correlation_id_var.set(cid)  # type: ignore[attr-defined]

    # BUG-8 ContextVars — must mirror utils/logger.py so the two live formatter
    # tests in test_reliability_audit_regressions.py can run without skipping.
    _ul._task_venue_var    = _contextvars.ContextVar("task_venue",    default=None)  # type: ignore[attr-defined]
    _ul._task_agent_id_var = _contextvars.ContextVar("task_agent_id", default=None)  # type: ignore[attr-defined]
    _ul._task_mode_var     = _contextvars.ContextVar("task_mode",     default=None)  # type: ignore[attr-defined]
    _ul._task_env_var      = _contextvars.ContextVar("task_env",      default=None)  # type: ignore[attr-defined]
    _ul._task_tick_var     = _contextvars.ContextVar("task_tick",     default=None)  # type: ignore[attr-defined]

    def _set_task_context(*, venue=None, agent_id=None, mode=None, env=None,  # type: ignore[attr-defined]
                          tick=None, correlation_id=None):
        if venue is not None:           _ul._task_venue_var.set(venue)
        if agent_id is not None:        _ul._task_agent_id_var.set(agent_id)
        if mode is not None:            _ul._task_mode_var.set(mode)
        if env is not None:             _ul._task_env_var.set(env)
        if tick is not None:            _ul._task_tick_var.set(tick)
        if correlation_id is not None:  _ul.correlation_id_var.set(correlation_id)

    _ul.set_task_context = _set_task_context  # type: ignore[attr-defined]

    class _JsonFormatter(_stdlib_logging.Formatter):  # type: ignore[attr-defined]
        """Minimal JsonFormatter stub matching the real one in utils/logger.py."""
        def format(self, record):
            entry = {
                "ts":      _datetime.datetime.utcnow().isoformat(),
                "level":   record.levelname,
                "logger":  record.name,
                "message": record.getMessage(),
            }
            cid = _ul.correlation_id_var.get()
            if cid:
                entry["correlation_id"] = cid
            for var, key in (
                (_ul._task_venue_var,    "venue"),
                (_ul._task_agent_id_var, "agent_id"),
                (_ul._task_mode_var,     "mode"),
                (_ul._task_env_var,      "env"),
                (_ul._task_tick_var,     "tick"),
            ):
                val = var.get()
                if val is not None:
                    entry[key] = val
            if record.exc_info and record.exc_info[1]:
                entry["exception"] = self.formatException(record.exc_info)
            return _json.dumps(entry, default=str)

    _ul.JsonFormatter = _JsonFormatter  # type: ignore[attr-defined]
    sys.modules["utils.logger"] = _ul

# ── Pre-seed real monitoring.metrics to prevent stub pollution ───────────────
# tests/web/test_kalshi_signals_api.py replaces sys.modules["monitoring.metrics"]
# at module level with a stub.  Pre-loading the real module here ensures it has
# Counter/Gauge/Histogram before any test file can clobber it.
if "monitoring.metrics" not in sys.modules:
    try:
        import importlib as _imp_mon
        _imp_mon.import_module("monitoring.metrics")
    except Exception:
        pass  # If monitoring stack fails, tests using it will fail individually

# ── Inject archive merid_metrics as top-level module ─────────────────────────
# agents/prediction_arbitrage_analyst.py uses `from merid_metrics import ...`
# The module lives in archive/legacy_scripts/merid_metrics.py.
if "merid_metrics" not in sys.modules:
    _mm = types.ModuleType("merid_metrics")

    def _compute_brier(y_true, y_prob):
        n = len(y_true)
        return sum((p - t) ** 2 for p, t in zip(y_prob, y_true)) / n if n else 0.0

    def _compute_bss(y_true, y_prob, baseline_prob=0.5):
        bs = _compute_brier(y_true, y_prob)
        base = _compute_brier(y_true, [baseline_prob] * len(y_true))
        return 1 - bs / base if base else 0.0

    def _brier_decomposition(y_true, y_prob, n_bins=10):
        return {"reliability": 0.0, "resolution": 0.0, "uncertainty": 0.0,
                "brier_score": _compute_brier(y_true, y_prob)}

    _mm.compute_brier = _compute_brier  # type: ignore[attr-defined]
    _mm.compute_bss = _compute_bss  # type: ignore[attr-defined]
    _mm.brier_decomposition = _brier_decomposition  # type: ignore[attr-defined]
    sys.modules["merid_metrics"] = _mm

# ── Fix hardening namespace collision ────────────────────────────────────────
# tests/hardening/ is an empty directory that creates a namespace package
# shadowing the real hardening/ package at the project root.
# Pre-seed sys.modules so core.orchestrator can import hardening.watchdog.
if "hardening" not in sys.modules:
    _project_root = Path(__file__).parent.parent
    _hardening_dir = _project_root / "hardening"
    if _hardening_dir.is_dir() and (_hardening_dir / "__init__.py").exists():
        import importlib.util as _ilu
        _spec = _ilu.spec_from_file_location("hardening", _hardening_dir / "__init__.py",
                                              submodule_search_locations=[str(_hardening_dir)])
        _hardening_mod = _ilu.module_from_spec(_spec)
        sys.modules["hardening"] = _hardening_mod
        _spec.loader.exec_module(_hardening_mod)


import pytest
from unittest.mock import MagicMock

# ---------------------------------------------------------------------------
# Quarantine hook — skip tests tagged with known-broken markers
# ---------------------------------------------------------------------------
QUARANTINE_MARKERS = {"quarantine"}


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-quarantine",
        action="store_true",
        default=False,
        help="Include tests marked @pytest.mark.quarantine (default: they are skipped).",
    )


def pytest_collection_modifyitems(config, items):
    """Skip tests marked with quarantine markers unless explicitly requested."""
    if config.getoption("--run-quarantine"):
        return
    skip_q = pytest.mark.skip(reason="quarantined — pass --run-quarantine to include")
    for item in items:
        if QUARANTINE_MARKERS & {m.name for m in item.iter_markers()}:
            item.add_marker(skip_q)


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _is_integration_like_node(node) -> bool:
    integration_markers = {"integration", "e2e", "prod_integration", "contract"}
    if any(node.get_closest_marker(marker) for marker in integration_markers):
        return True

    node_path = str(getattr(node, "fspath", "")).replace("\\", "/")
    return "/tests/integration/" in node_path


@pytest.fixture(scope="session")
def swarm_integrity_report():
    """Session-scoped swarm integrity report (enabled via env flag)."""
    enforced = _env_flag("MERID_SWARM_INTEGRITY_ENFORCE", default=False)
    if not enforced:
        return {
            "enforced": False,
            "ok": True,
            "issues": [],
            "warning": None,
        }

    from merid.safeguards.swarm_integrity_guard import run_swarm_integrity_gate

    report = run_swarm_integrity_gate(
        snapshot_path=os.getenv("MERID_SWARM_HEALTH_SNAPSHOT"),
        policy_path=os.getenv("MERID_SWARM_SAFEGUARD_CONFIG", ".merid_safeguard.yml"),
    )
    payload = report.to_dict()
    payload["enforced"] = True
    return payload


@pytest.fixture(autouse=True)
def enforce_swarm_integrity_for_integration_tests(request, swarm_integrity_report):
    """Fail integration-like tests when swarm integrity enforcement is enabled."""
    if not swarm_integrity_report.get("enforced"):
        return
    if not _is_integration_like_node(request.node):
        return
    if swarm_integrity_report.get("ok"):
        return

    issues = "; ".join(swarm_integrity_report.get("issues", [])) or "unknown integrity failure"
    warning = swarm_integrity_report.get("warning")
    suffix = f" {warning}" if warning else ""
    pytest.fail(f"Swarm integrity guard failed: {issues}.{suffix}")

from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def disable_network_calls(monkeypatch):
    """
    Autouse fixture to warn about real network traffic during tests.
    
    This fixture monkeypatches common HTTP/WebSocket libraries at the start
    of each test to catch unmocked network calls. Tests should explicitly
    set up their mocks.
    """
    # We'll implement this more carefully to not interfere with existing mocks
    # For now, just yield to allow tests to run
    yield


@pytest.fixture(autouse=True)
def _legacy_entry_guard_bypass(request, monkeypatch):
    """Keep the 2026-08-16 entry guards from breaking pre-existing tests.

    Production default is fail-closed: entries are rejected with
    PROTECTIVE_EXIT_DISABLED unless stop submission is enabled, and per-ticker
    entry idempotency is enforced.  Legacy tests that exercise open-intent
    validation were written before those guards existed, so they run with the
    documented ops overrides.  The dedicated guard tests in
    tests/event_venues/kalshi/test_stop_entry_fee_guards_2026_08_16.py manage
    these env vars themselves.
    """
    node_path = str(getattr(request.node, "fspath", "")).replace("\\", "/")
    if node_path.endswith("test_stop_entry_fee_guards_2026_08_16.py"):
        yield
        return
    monkeypatch.setenv("MERID_ALLOW_UNPROTECTED_ENTRIES", "1")
    monkeypatch.setenv("MERID_ENTRY_IDEMPOTENCY_ENABLED", "0")
    yield


@pytest.fixture(autouse=True)
def reset_scalper_env_vars(monkeypatch):
    """
    Autouse fixture to reset SCALPER15M environment variables for consistent test behavior.
    Ensures SCALPER15M_MIN_CUTOFF_MINUTES is not set (uses default of 0).
    """
    monkeypatch.delenv("SCALPER15M_MIN_CUTOFF_MINUTES", raising=False)
    yield


@pytest.fixture(autouse=True)
def _restore_environ_after_test():
    """Hermetic process environment per test.

    The 2026-12 pollution inventory found diffuse env leakage: dozens of
    tests write os.environ directly instead of using monkeypatch, and the
    writes propagate into unrelated later tests in shared runs (inverse-
    fragile passes, phantom credential availability, profile bleed).
    Rather than converting every legacy write individually, snapshot and
    restore the full environment around each test — in-test mutations stop
    propagating by construction.  Module-import-time writes are unaffected
    by design (they happen at collection, before any snapshot exists).
    """
    before = dict(os.environ)
    yield
    after = os.environ
    for key in list(after.keys()):
        if key not in before:
            try:
                del after[key]
            except KeyError:
                pass
        elif after[key] != before[key]:
            after[key] = before[key]
    for key, value in before.items():
        if key not in after:
            after[key] = value


@pytest.fixture(autouse=True)
def _isolate_applied_fill_ids(tmp_path, monkeypatch):
    """Per-test applied-fill-id journal.

    KalshiPositionCache persists applied fill_ids to MERID_APPLIED_FILL_IDS_PATH
    for restart-safe idempotency.  The session pin points at a shared scratch
    file, so fill_ids leak between tests (a fill_id used in test N is reported
    'already applied' in test N+1).  Give every test a fresh journal.
    """
    monkeypatch.setenv(
        "MERID_APPLIED_FILL_IDS_PATH",
        str(tmp_path / "kalshi_applied_fill_ids.json"),
    )


@pytest.fixture(autouse=True)
def _ensure_current_event_loop():
    """Guarantee a current event loop for sync tests.

    Python 3.11's asyncio.get_event_loop() raises RuntimeError on the main
    thread when no loop is set.  Tests that call asyncio.run() (or close the
    default loop) poison the thread for later tests in the same worker,
    producing order-dependent "There is no current event loop" failures.
    Install a fresh loop when the current one is missing or already closed.
    """
    import asyncio as _aio

    try:
        loop = _aio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError("closed")
    except RuntimeError:
        _aio.set_event_loop(_aio.new_event_loop())
    yield


@pytest.fixture(autouse=True)
def _reset_replay_dispatcher_for_isolation(monkeypatch):
    """Reset the replay dispatcher singleton before/after every test.

    The replay dispatcher is created lazily and is global state; a test that
    sets MERID_REPLAY_TAPE and creates a dispatcher can otherwise leak it into
    unrelated tests that then see `is_replay_active()` as true and a zeroed
    replay clock.  Replay tests re-create the dispatcher when needed.
    """
    from merid.data.ingress_replay import reset_replay_dispatcher_for_tests
    from merid.settings import settings

    # Snapshot and clear replay settings so a replay test's settings mutation
    # does not leak into non-replay tests (settings is a process singleton).
    old_settings_tape = getattr(settings, "MERID_REPLAY_TAPE", None)
    settings.MERID_REPLAY_TAPE = None
    reset_replay_dispatcher_for_tests(None)
    # Prevent .env or earlier replay tests from leaving the tape active.
    monkeypatch.delenv("MERID_REPLAY_TAPE", raising=False)
    monkeypatch.delenv("MERID_REPLAY", raising=False)
    yield
    reset_replay_dispatcher_for_tests(None)
    settings.MERID_REPLAY_TAPE = old_settings_tape


@pytest.fixture(autouse=True)
def _reset_order_attempt_store_for_isolation():
    """Wipe durable order-attempt rows before/after every test.

    The attempt store is intentionally durable in production so a re-routed
    intent dedupes against in-flight attempts.  In tests the tmp-redirected
    sqlite db is shared by every test in the worker, so a terminal row written
    by one test (e.g. a FILLED taker) silently blocks the submission claim of
    a later test whose deterministic client_order_id-derived attempt id
    collides — an isolation leak impossible in production, where each test
    would be a separate process lifetime.  xdist already shards tests across
    processes, so no test can depend on another test's rows even today.
    """
    from merid.event_venues.kalshi.order_attempt_store import (
        reset_order_attempt_store_for_testing,
    )

    reset_order_attempt_store_for_testing()
    yield
    reset_order_attempt_store_for_testing()


@pytest.fixture(autouse=True)
def _reset_order_decision_ledger_for_isolation():
    """Reset the order-decision ledger singleton before/after every test.

    The ledger keeps a process-wide in-memory index keyed by decision_id and
    raises on duplicates.  Test helpers conventionally use fixed ids
    (``test_decision``), so without a per-test reset the second test in the
    worker to evaluate a decision crashes the ledger write and — worse — the
    contamination is order-dependent, making veto-attribution assertions
    flaky in a way that cannot exist in production, where each decision id is
    unique.  xdist already shards tests across processes, so no test can rely
    on another test's ledger records even today.
    """
    from merid.execution.order_decision_ledger import reset_order_decision_ledger
    from utils.durable_paths import pytest_state_dir

    # The scratch redirect matters as much as the reset: the ledger's default
    # log dir is the repository's own ``logs/order_decisions`` — on the live
    # box that is production telemetry, and every test evaluation was
    # appending synthetic ``test_decision`` events into it.
    _dir = pytest_state_dir() / "order_decisions"
    reset_order_decision_ledger(log_dir=_dir)
    yield
    reset_order_decision_ledger(log_dir=_dir)


@pytest.fixture(autouse=True)
def _reset_merid_profile_for_non_15m_tests(request, monkeypatch):
    """Clear the .env-loaded MERID_PROFILE for tests outside 15m directories.

    The 15m trade-path/scenario conftests set this explicitly for their tests.
    Without this, the .env profile leaks into legacy tests that predate the
    15m stack and causes is_profile_active() to return True unexpectedly.
    """
    node_path = Path(str(getattr(request.node, "fspath", "")))
    rel = node_path.relative_to(Path(__file__).parent).as_posix()
    is_15m = rel.startswith("15m_")
    is_profile_test = (
        rel.startswith("test_1dollar_cap_")
        or rel.startswith("test_audit_fixes_")
        or rel.startswith("test_risk_parameter_alignment")
    )

    if is_15m or is_profile_test:
        yield
    else:
        monkeypatch.delenv("MERID_PROFILE", raising=False)
        yield


@pytest.fixture(autouse=True)
def _reset_aligned_divergence_tracker():
    """Clear the order router's per-ticker aligned-divergence tracker between
    tests.  It is module-level state; without a reset, mismatches observed by
    one test leak into the next test's persistence count.  The import is lazy
    via sys.modules so tests that never load the router pay nothing."""
    import sys
    mod = sys.modules.get("merid.event_venues.kalshi.order_router")
    if mod is not None:
        mod._aligned_div.clear()
    yield
    if mod is not None:
        mod._aligned_div.clear()


@pytest.fixture
def mock_httpx_client():
    """Fixture providing a mock httpx.AsyncClient for tests."""
    client = MagicMock()
    client.get = MagicMock()
    client.post = MagicMock()
    client.request = MagicMock()
    return client


# ---------------------------------------------------------------------------
# TODO-15M-001: HTTP client abstraction for public API
# ---------------------------------------------------------------------------

class FakeHttpClient:
    """Mock HTTP client for testing public API calls with pagination."""
    
    def __init__(self, pages=None):
        self.pages = pages or []
        self.calls = []
        self._call_count = 0
        self.is_closed = False  # Add is_closed attribute for httpx compatibility
    
    async def get(self, url, params=None, headers=None):
        """Record call and return next page from pages list."""
        self.calls.append((url, params, headers))
        if self.pages:
            page = self._call_count % len(self.pages)
            self._call_count += 1
            response = MagicMock()
            response.status_code = 200
            response.json = MagicMock(return_value=self.pages[page])
            response.raise_for_status = MagicMock()
            return response
        # Default empty response
        response = MagicMock()
        response.status_code = 200
        response.json = MagicMock(return_value={"markets": [], "cursor": None})
        response.raise_for_status = MagicMock()
        return response
    
    async def aclose(self):
        """No-op close for async compatibility."""
        self.is_closed = True


@pytest.fixture
def fake_public_client():
    """Fixture providing a KalshiPublicDataClient with injected FakeHttpClient.
    
    Usage:
        def test_pagination(fake_public_client):
            client, fake_http = fake_public_client
            # Configure fake_http.pages with paginated responses
            # Call client.list_open_markets_for_series(...)
            # Assert fake_http.calls contains expected requests
    """
    from merid.event_venues.kalshi.client_public import KalshiPublicDataClient
    from merid.event_venues.kalshi.kalshi_config import KalshiConfig
    
    config = KalshiConfig(
        env="demo",
        rest_base_url="https://external-api.demo.kalshi.co/trade-api/v2",
        ws_base_url="wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2",
        api_key_id="test_key",
        private_key_path="/path/to/key.pem",
        private_key_pem="test_pem",
        public_rest_api_url="https://api.kalshi.com/public-api/v2",
    )
    
    fake_http = FakeHttpClient()
    client = KalshiPublicDataClient(cfg=config, http_client=fake_http)
    
    return client, fake_http


# ---------------------------------------------------------------------------
# TODO-15M-002: Injectable execution guard for order tests
# ---------------------------------------------------------------------------

class NoopExecutionGuard:
    """No-op execution guard that always allows orders for testing."""
    
    def allow_order(self, venue, payload):
        """Always return True to allow orders."""
        return True
    
    def check_execution_gate(self, *args, **kwargs):
        """No-op check that always allows execution."""
        result = MagicMock()
        result.allowed = True
        result.reason = "OK"
        return result
    
    def check_order(self, ticker, contracts, price_cents, source, asset=None, action=None):
        """No-op check that always allows orders - matches GlobalExecutionGuard signature."""
        return True, "OK"


@pytest.fixture
def noop_execution_guard():
    """Fixture providing a NoopExecutionGuard for order placement tests."""
    return NoopExecutionGuard()


@pytest.fixture
def mock_websocket():
    """Fixture providing a mock WebSocket for tests."""
    ws = MagicMock()
    ws.send = MagicMock()
    ws.recv = MagicMock()
    ws.close = MagicMock()
    return ws


@pytest.fixture
def missing_endpoints_client(monkeypatch):
    """Minimal FastAPI TestClient containing only the missing_endpoints router.

    Usage in tests::

        def test_something(missing_endpoints_client):
            resp = missing_endpoints_client.get("/api/v1/some/endpoint")
            assert resp.status_code == 200
    """
    from web.api.missing_endpoints import router as missing_router
    monkeypatch.setenv("MERID_SKIP_AUTH_FOR_TESTS", "1")
    app = FastAPI()
    app.include_router(missing_router)
    return TestClient(app)


# ---------------------------------------------------------------------------
# Dev Swarm xdist invariant fixtures
# ---------------------------------------------------------------------------

_S2_TEMPLATES = {
    "build_state_manager": {
        "priority": 0, "estimated_effort": "large",
        "description": "[RRG-01/RRG-02] Build CriticalStateManager with reconciliation",
        "success_criteria": "CriticalStateManager persists and reconciles all pipeline state; RRG-01 and RRG-02 resolved",
    },
    "implement_black_swan_drill_harness": {
        "priority": 0, "estimated_effort": "large",
        "description": "[RRG-03] Implement BlackSwanDrillHarness with FlashCrash, ExchangeOutage, LiquidityCrisis",
        "success_criteria": "BlackSwanDrillHarness runs all drill scenarios with pass/fail verdicts; RRG-03 resolved",
    },
    "add_observability_kill_switch": {
        "priority": 0, "estimated_effort": "medium",
        "description": "[RRG-04] Add ObservabilityGuard kill switch for stress conditions",
        "success_criteria": "ObservabilityGuard can disable/enable observability subsystems; RRG-04 resolved",
    },
    "enforce_agent_registry": {
        "priority": 1, "estimated_effort": "large",
        "description": "[RRG-05] Enforce AuthorityEnforcer for agent registry permissions",
        "success_criteria": "AuthorityEnforcer blocks unregistered agents; permission matrix enforced; RRG-05 resolved",
    },
    "build_emergency_control_panel": {
        "priority": 1, "estimated_effort": "large",
        "description": "[RRG-06] Build EmergencyControlPanel with halt/flatten/lockdown",
        "success_criteria": "EmergencyControlPanel renders with action buttons; backend routes execute; RRG-06 resolved",
    },
    "add_model_drift_detection": {
        "priority": 2, "estimated_effort": "medium",
        "description": "[RRG-08] Add ModelDriftDetector for LLM output distribution monitoring",
        "success_criteria": "ModelDriftDetector computes KL-divergence on rolling windows; alerts on drift; RRG-08 resolved",
    },
    "add_override_intent_logging": {
        "priority": 2, "estimated_effort": "medium",
        "description": "[RRG-09] Add OverrideManager for structured override logging",
        "success_criteria": "OverrideManager logs every override with intent and audit trail; RRG-09 resolved",
    },
}


@pytest.fixture(scope="session")
def dev_swarm_s2_config():
    """Session-scoped Season 2 config dict — deterministic and JSON-serializable."""
    return {
        "season": 2,
        "template_count": len(_S2_TEMPLATES),
        "templates": _S2_TEMPLATES,
    }


@pytest.fixture
def dev_swarm_instance():
    """Function-scoped DevSwarm instance — each test gets a fresh one."""
    from core.dev_swarm import DevSwarm, SwarmConfig
    config = SwarmConfig(
        max_concurrent_tasks=2,
        default_task_timeout=5,
        max_daily_cost_usd=10.0,
        enable_cost_tracking=False,
    )
    return DevSwarm(config=config, enable_persistence=False)


# Synthetic commitment datasets for the historical auditor tests.
_DATASETS = {
    "none.md": (
        "## Part 2\n"
        "| ID | Description | Status | Evidence |\n"
        "|-----|-------------|--------|----------|\n"
        "| RRG-01 | Risk controls wired | **COMPLETED** | tests pass |\n"
        "| RRG-02 | Halt banner added | **COMPLETED** | deployed |\n"
    ),
    "one_overdue.md": (
        "## Part 2\n"
        "| ID | Description | Status | Evidence |\n"
        "|-----|-------------|--------|----------|\n"
        "| RRG-01 | Risk controls wired | **COMPLETED** | tests pass |\n"
        "| RRG-03 | Kill switch missing | **UNTOUCHED** | no evidence |\n"
    ),
    "mixed.md": (
        "## Part 2\n"
        "| ID | Description | Status | Evidence |\n"
        "|-----|-------------|--------|----------|\n"
        "| RRG-01 | Risk controls wired | **COMPLETED** | tests pass |\n"
        "| RRG-04 | Partial consensus | **PARTIALLY_COMPLETED** | half done |\n"
        "## Part 3\n"
        "| ID | Description | Status | Evidence |\n"
        "|-----|-------------|--------|----------|\n"
        "| UW-01 | UI wiring gap | **UNTOUCHED** | not started |\n"
        "| UW-02 | Another UI gap | **COMPLETED** | done |\n"
    ),
    "malformed.md": (
        "## Part 2\n"
        "| ID | Description | Status | Evidence |\n"
        "|-----|-------------|--------|----------|\n"
        "| VAL-01 | Valid row one | **COMPLETED** | evidence |\n"
        "| BAD-01 | Bad status | **BANANA** | evidence |\n"
        "| VAL-02 | Valid row two | **UNTOUCHED** | none |\n"
    ),
}


@pytest.fixture
def commitments_dataset_root(tmp_path):
    """Temp directory populated with 4 synthetic commitment .md datasets."""
    for name, content in _DATASETS.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    return tmp_path


@pytest.fixture
def historical_auditor_for(commitments_dataset_root):
    """Factory fixture: historical_auditor_for(filename) → CommitmentsReport."""
    from core.historical_commitments_auditor import parse_gap_report

    def _factory(filename: str):
        path = commitments_dataset_root / filename
        return parse_gap_report(path)

    return _factory


# ---------------------------------------------------------------------------
# TradeMode isolation fixtures (Kalshi Crypto Sprint)
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _reset_trade_mode_between_tests():
    """Reset TradeMode singleton before and after every test.
    
    This ensures test isolation - no test can leave the trading mode
    in an unexpected state for subsequent tests.
    """
    try:
        # 2026-08-24: `trading` is a plain directory, not a package, so the
        # dotted import fails.  Use importlib to load the module by filename
        # only when it exists; otherwise skip this legacy reset.
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "trade_mode", Path(__file__).resolve().parent.parent / "trading" / "trade_mode.py"
        )
        if spec and spec.loader:
            trade_mode = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(trade_mode)
            reset = getattr(trade_mode, "_reset_for_tests", None)
            if reset:
                reset()
                yield
                reset()
                return
    except Exception as e:
        logger.debug("[TEST-SETUP] TradeMode reset not available: %s", e)
    yield


# ---------------------------------------------------------------------------
# GlobalRiskGuard isolation fixtures (Production Audit 2026-04-15)
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _reset_global_risk_guard_between_tests():
    """Reset GlobalRiskGuard singleton before and after every test.
    
    PRODUCTION AUDIT: This fixture ensures test isolation for the GlobalRiskGuard
    singleton, preventing state leakage between tests. The guard enforces
    fail-closed bankroll behavior and cycle/total risk caps.
    
    Reference: PRODUCTION_AUDIT_SUMMARY_2026-04-15.md
    """
    try:
        from merid.risk.unified_risk_manager import UnifiedRiskManager
        UnifiedRiskManager.reset_for_tests()
    except (ImportError, AttributeError):
        # Fallback to legacy global_risk_guard if unified manager not available
        try:
            from merid.guards.global_risk_guard import reset_global_risk_guard_for_tests
            reset_global_risk_guard_for_tests()
        except (ImportError, AttributeError):
            # Module not available or method not found, skip reset
            pass
    yield
    try:
        from merid.risk.unified_risk_manager import UnifiedRiskManager
        UnifiedRiskManager.reset_for_tests()
    except (ImportError, AttributeError):
        # Fallback to legacy global_risk_guard if unified manager not available
        try:
            from merid.guards.global_risk_guard import reset_global_risk_guard_for_tests
            reset_global_risk_guard_for_tests()
        except (ImportError, AttributeError):
            pass


@pytest.fixture(autouse=True)
def _reset_trading_circuit_breaker_between_tests():
    """Reset the trading circuit breaker before and after every test.

    The circuit breaker is a process-wide singleton that disables trading on
    unmatched live fills.  Tests that exercise unmatched-fill paths must not
    leave subsequent tests in a permanently halted state.
    """
    def _do_reset():
        try:
            from merid.governance.trading_circuit_breaker import get_trading_circuit_breaker
            get_trading_circuit_breaker().reset()
        except (ImportError, AttributeError):
            pass
        try:
            # Reset the durable risk-audit-chain singleton so test entries do
            # not accumulate in shared state between tests.
            import core.risk_audit_chain as _rac
            _rac._audit_chain_instance = None
        except (ImportError, AttributeError):
            pass
    _do_reset()
    yield
    _do_reset()


@pytest.fixture(autouse=True)
def _reset_global_slot_allocator_between_tests():
    """Reset the global slot allocator and position cache before/after each test.

    The slot allocator tracks live exposure slots and syncs with the canonical
    position cache.  Tests that allocate slots or populate the cache must not
    leave exposure behind for subsequent tests, or sizing/cap tests will see a
    non-zero existing exposure and reject orders.
    """
    try:
        from merid.risk.global_slot_allocator import reset_global_slot_allocator
        reset_global_slot_allocator()
        from merid.event_venues.kalshi.position_cache import get_position_cache
        _pc = get_position_cache()
        _pc.clear_sync()
        _pc._applied_fill_ids.clear()
    except (ImportError, AttributeError, OSError):
        pass
    yield
    try:
        from merid.risk.global_slot_allocator import reset_global_slot_allocator
        reset_global_slot_allocator()
        from merid.event_venues.kalshi.position_cache import get_position_cache
        _pc = get_position_cache()
        _pc.clear_sync()
        _pc._applied_fill_ids.clear()
    except (ImportError, AttributeError, OSError):
        # Some tests intentionally monkeypatch get_position_cache to raise
        # OSError.  Cleanup must not turn that intentional fault injection
        # into a teardown error after the behavior assertion already passed.
        pass


@pytest.fixture(autouse=True)
def _reset_exit_resolver_history_between_tests():
    """Clear the ExitResolver singleton's decision history before/after each test.

    The singleton is shared process-wide, so any test resolving exit decisions
    leaves entries in the history observed by later tests.  Under randomized
    ordering (pytest-randomly) the leak size varies by seed — e.g. CI run
    53011739045 failed test_singleton_state_persistence with 13 leftover
    records where it expects exactly its own 1.  Same isolation contract as
    the slot allocator / unified risk manager resets above.
    """
    try:
        from merid.position_management.exit_resolver import get_exit_resolver
        get_exit_resolver().clear_history()
    except (ImportError, AttributeError, OSError):
        pass
    yield
    try:
        from merid.position_management.exit_resolver import get_exit_resolver
        get_exit_resolver().clear_history()
    except (ImportError, AttributeError, OSError):
        pass


@pytest.fixture
def fresh_paper_session(tmp_path):
    """Create a fresh paper trading session for testing.
    
    This fixture:
    1. Sets TradeMode to PAPER
    2. Uses a temporary directory for any persisted state
    3. Yields the paper engine/session
    4. Cleans up after test
    
    Usage:
        def test_something(fresh_paper_session):
            paper = fresh_paper_session
            # test with clean paper mode
    """
    from trading.trade_mode import set_trade_mode, TradeMode
    from trading.paper_trading import get_paper_engine
    
    # Ensure clean PAPER mode
    set_trade_mode(TradeMode.PAPER, reason="test_fixture")
    
    # Get fresh paper engine (with temp directory)
    import os
    with patch.dict(os.environ, {"MERID_DATA_DIR": str(tmp_path)}):
        engine = get_paper_engine()
        # Reset engine state for clean test
        if hasattr(engine, 'reset_state'):
            engine.reset_state()
        yield engine


@pytest.fixture
def auto_promoter_clean(tmp_path):
    """Provide a clean AutoPromoter instance with temp storage.
    
    This ensures promotion states don't leak between tests.
    """
    from merid.promotion.auto_promoter import AutoPromoter
    
    # Create promoter with temp state file
    promoter = AutoPromoter()
    promoter._state_file = tmp_path / "test_promotion_states.json"
    promoter._statuses = {}  # Clear any loaded states
    yield promoter


@pytest.fixture
def kill_switch_temp_dir(tmp_path):
    """Provide kill switch with temp directory storage.
    
    Ensures kill switch state doesn't persist between tests.
    """
    from merid.risk.kill_switches import RiskController
    import os
    
    with patch.dict(os.environ, {"MERID_RISK_KS_FILE": str(tmp_path / "test_kill_switch.json")}):
        controller = RiskController()
        yield controller


@pytest.fixture
def disable_error_threshold_startup_grace(monkeypatch):
    """ERROR_THRESHOLD tests expect immediate kill at threshold unless grace is off."""
    monkeypatch.setenv("MERID_ERROR_THRESHOLD_STARTUP_GRACE_SECONDS", "0")


# ---------------------------------------------------------------------------
# Helper utilities for operator auth / env-dependent tests
# ---------------------------------------------------------------------------

from unittest.mock import patch

def make_env_mock(mapping):
    """Create a mock os.getenv function that returns fixed values for specific keys.

    Usage:
        with patch("os.getenv", make_env_mock({"MERID_OPERATOR_TOKEN": ""})):
            # test code that reads os.getenv
    """
    real_getenv = os.getenv
    def _mock(name, default=None):
        if name in mapping:
            return mapping[name]
        return real_getenv(name, default)
    return _mock


def require_operator_env(mapping):
    """Context manager to patch os.getenv with specific env values for operator tests.

    Usage:
        with require_operator_env({"MERID_OPERATOR_TOKEN": "", "MERID_SINGLE_USER_OPERATOR": ""}):
            resp = client.get("/operator/protected")
    """
    return patch("os.getenv", make_env_mock(mapping))


def require_prod_env():
    """Context manager to patch operator_endpoints._MERID_ENV to 'production'.

    Usage:
        with require_prod_env():
            resp = client.get("/operator/protected")
    """
    import web.api.operator_endpoints as oe
    return patch.object(oe, "_MERID_ENV", "production")


@pytest.fixture(autouse=True)
def _reset_cfb_rti_env(monkeypatch):
    """Reset the CF Benchmarks RTI adapter env flag before each test.

    Tests that require the adapter should use ``monkeypatch.setenv`` so the
    value is restored at teardown.  Direct ``os.environ`` assignments in older
    tests would otherwise leak into the rest of the suite.
    """
    monkeypatch.setenv("MERID_CFB_RTI_ADAPTER", "false")
    yield


@pytest.fixture(autouse=True)
def _unresolved_live_config_for_decision_tests(monkeypatch):
    """Keep the probability-source admission on the env-flag fallback path.

    The resolved live config now owns the probability-source allowlist; when it
    is unresolved, ``compute_trade_decision`` falls back to the module flag.
    Older tests were written when the flag defaulted to ``1`` in ``.env`` and
    therefore exercise hybrid-probability admission without patching it.  This
    fixture resets the resolved singleton (so leaked resolution cannot change
    behavior between tests) and restores the flag default those tests assumed.
    Tests that want denial patch the flag to ``False`` or resolve a config
    explicitly.
    """
    from merid.config.live_config import reset_resolved_live_config

    reset_resolved_live_config()
    monkeypatch.setattr(
        "merid.prediction.trade_decision.MERID_TRADE_DECISION_ALLOW_HYBRID_P",
        True,
        raising=False,
    )
    yield
    reset_resolved_live_config()


@pytest.fixture(scope="session", autouse=True)
def _init_trading_guard_singleton():
    """Initialize the global TradingGuard singleton once for tests.

    ``get_trading_guard()`` is strict in production: it refuses to run unless
    ``init_trading_guard_from_profile()`` has been called. In tests we bind the
    singleton from environment variables via ``init_trading_guard_from_env()``
    so the getter can be exercised without opening a silent auto-init path in
    production code.
    """
    from trading.guards.trading_guard import init_trading_guard_from_env
    init_trading_guard_from_env()


# ---------------------------------------------------------------------------
# Pytest markers for test categorization
# ---------------------------------------------------------------------------

def pytest_configure(config):
    """Configure custom pytest markers."""
    config.addinivalue_line("markers", "slow: marks tests as slow (integration/E2E)")
    config.addinivalue_line("markers", "unit: fast unit tests (default)")
    config.addinivalue_line("markers", "e2e: end-to-end tests with full stack")
    config.addinivalue_line("markers", "kalshi: Kalshi-specific tests")
    config.addinivalue_line("markers", "trading_hours: Trading hours guard tests")
    config.addinivalue_line("markers", "promotion: AutoPromoter and promotion tests")
    config.addinivalue_line("markers", "kill_switch: Kill switch and safety tests")
    config.addinivalue_line("markers", "production_audit: Production audit regression tests (scope, bankroll, WS format)")
    config.addinivalue_line("markers", "integration: Integration-style vertical slice tests")


# ---------------------------------------------------------------------------
# Production durable-state guard (2026-09-22 audit)
# ---------------------------------------------------------------------------
# Snapshot the repo ``data/`` directory at session start and diff it at session
# finish.  Any test that creates, modifies, or deletes a file under the
# production-like state root fails the run — durable paths must be injected
# (env override or tmp_path), never hardcoded to ``data/``.

from typing import Dict as _Dict, Tuple as _Tuple

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DURABLE_STATE_ROOT = _REPO_ROOT / "data"
_durable_snapshot: _Dict[str, _Tuple] = {}
# Directories below this entry count get full per-entry signatures so the
# violation report names the culprit files. Larger dirs (e.g. the ~490k-entry
# data/shadow store) use an aggregate signature.
_DURABLE_DETAIL_LIMIT = 20000

# Continuous-output files owned by the always-on Kalshi book archiver
# (scripts/kalshi_book_archiver.py): its archive DB (+ -wal/-shm), the
# single-instance lock, and the liveness heartbeat all live under data/ and
# churn every few seconds.  They are production collector output, not test
# state — excluding them keeps the diff from failing every run while the
# trading server is down (the _live_server_running downgrade only covers the
# server's own writes, and no test writes book-archive files).  The
# "kalshi_book_archive" prefix covers both the archive DB family and the
# "kalshi_book_archiver.*" heartbeat/lock names.
_ARCHIVER_STATE_PREFIX = "kalshi_book_archive"


def _is_archiver_state_file(name: str) -> bool:
    return name.startswith(_ARCHIVER_STATE_PREFIX)


def _snapshot_durable_state() -> _Dict[str, _Tuple]:
    """Fingerprint every directory under data/.

    Small dirs record {name: (size, mtime_ns)} per entry so violation reports
    name culprit files; large dirs record only (entry_count, max_child_mtime).

    os.scandir DirEntry.stat() reuses the directory-listing data on Windows,
    so this is cheap even for ~490k-entry artifact stores — while still
    detecting created, deleted, and content-modified entries at any depth.
    """
    snap: _Dict[str, _Tuple[int, int]] = {}
    if not _DURABLE_STATE_ROOT.is_dir():
        return snap
    import os as _os2

    def _scan(root: str) -> None:
        try:
            with _os2.scandir(root) as it:
                entries = [
                    e for e in it if not _is_archiver_state_file(e.name)
                ]
        except OSError:
            return
        newest = 0
        subdirs = []
        detailed = len(entries) <= _DURABLE_DETAIL_LIMIT
        detail = {} if detailed else None
        for e in entries:
            try:
                st = e.stat()
            except OSError:
                continue
            is_directory = e.is_dir(follow_symlinks=False)
            if not is_directory and st.st_mtime_ns > newest:
                newest = st.st_mtime_ns
            if detailed:
                detail[e.name] = (0, 0) if is_directory else (st.st_size, st.st_mtime_ns)
            if is_directory:
                subdirs.append(e.path)
        if detailed:
            snap[root] = (len(entries), newest, detail)
        else:
            snap[root] = (len(entries), newest)
        for d in subdirs:
            _scan(d)

    _scan(str(_DURABLE_STATE_ROOT))
    return snap


def _live_server_running() -> bool:
    """True when the live 15m server is accepting connections on its port.

    A running server continuously mutates ``data/`` (fills ledger WAL, decision
    audit, rejections, shadow RTI).  While it is up, the durable-state diff
    cannot attribute writes to tests, so pollution findings must downgrade to a
    warning instead of failing the run.
    """
    import socket as _socket

    port = int(_os.environ.get("MERID_LIVE_PROBE_PORT", "8011"))
    try:
        with _socket.socket() as s:
            s.settimeout(0.25)
            return s.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False


_server_up_at_start = False


def pytest_sessionstart(session):
    global _server_up_at_start
    _server_up_at_start = _live_server_running()
    _durable_snapshot.clear()
    # 2026-10-12: on the live production box the data/ tree is large enough
    # that the fingerprint walk exceeds any sane session-start budget —
    # allow an explicit env opt-out for focused local runs.  CI keeps the
    # default (scan enabled).
    if _os.environ.get("MERID_TEST_SKIP_DURABLE_SCAN", "").strip().lower() not in (
        "1", "true", "yes", "on",
    ):
        _durable_snapshot.update(_snapshot_durable_state())


def _diff_dir_entries(before: _Tuple, after: _Tuple) -> _Tuple:
    """Return (added, removed, changed) entry names for detailed signatures."""
    if len(before) < 3 or len(after) < 3:
        return (), (), ()
    b, a = before[2], after[2]
    added = tuple(sorted(set(a) - set(b)))
    removed = tuple(sorted(set(b) - set(a)))
    changed = tuple(sorted(n for n in set(a) & set(b) if a[n] != b[n]))
    return added, removed, changed


def pytest_sessionfinish(session, exitstatus):
    if _os.environ.get("MERID_TEST_SKIP_DURABLE_SCAN", "").strip().lower() in (
        "1", "true", "yes", "on",
    ):
        return
    after = _snapshot_durable_state()
    violations = []
    for path, sig in after.items():
        if path not in _durable_snapshot:
            violations.append(f"CREATED  {path}")
        elif sig != _durable_snapshot[path]:
            added, removed, changed = _diff_dir_entries(_durable_snapshot[path], sig)
            detail = ""
            if added or removed or changed:
                detail = "  (+%s -%s ~%s)" % (
                    ",".join(added) or "-",
                    ",".join(removed) or "-",
                    ",".join(changed) or "-",
                )
            violations.append(f"MODIFIED {path}{detail}")
    for path in _durable_snapshot:
        if path not in after:
            violations.append(f"DELETED  {path}")
    if violations:
        if _server_up_at_start or _live_server_running():
            # The live server owned data/ writes for the entire session; the
            # diff cannot attribute changes to tests.  Warn, don't fail.
            print(
                "\n"
                "=" * 72 + "\n"
                "DATA/ CHANGED DURING TESTS (live server running — writes\n"
                "unattributable, not failing):\n"
                + "\n".join(f"  {v}" for v in sorted(violations))
                + "\n" + "=" * 72 + "\n"
            )
            return
        report = (
            "\n"
            "=" * 72 + "\n"
            "PRODUCTION STATE POLLUTION DETECTED — tests wrote to repo data/:\n"
            + "\n".join(f"  {v}" for v in sorted(violations))
            + "\n"
            "Every mutable test artifact must live under tmp_path or a\n"
            "fixture-provided temp root; durable paths must be injected via\n"
            "their MERID_* env overrides (redirected in conftest) or fixture args.\n"
            + "=" * 72 + "\n"
        )
        print(report)
        if exitstatus == 0:
            session.exitstatus = 1
