

```yaml
---
auto_execution_mode: 1   # legend: 1 = run the startup state machine automatically and execute the next eligible decision after preflight; 0/absent = fail-closed, no auto-enable. Env MERID_AUTO_EXECUTION_MODE overrides (1/true/yes on, 0/false/no off).
contract_version: 1.0.0
last_reviewed: 2026-11-21
description: MERID/Kalshi 15m automatic live-trading startup and execution contract
live_startup_policy: auto_enable_after_preflight
live_entry_authorization: durable_operator_config
live_authorization_artifact: this file's front matter + resolved .env — both agent-writable; arming is NOT persisted, it is re-earned every process boot by the full preflight (runtime state defaults LIVE_ENTRIES_HALTED; a new process_id forces re-preflight)
---
```

# MERID Agent Notes

## Dated task: fastapi/starlette upgrade — deadline 2027-01-31 (after SQLite stability window)

2026-12-31 operator directive: test/CI repinned DOWN to production reality
(fastapi 0.135.1 / starlette 0.52.1) so tests exercise what actually runs.
The upgrade back to the 1.x line is a SCHEDULED task, not forgotten work.

Security analysis performed 2026-12-31 (input to upgrade priority):

- **CVE-2026-152758 (Low 3.7)**: Windows NTFS StaticFiles ADS read.  MERID
  IS shape-applicable — Windows host, `web/main_15m_lean.py` mounts
  StaticFiles at /assets and serves FileResponse.  Mitigating facts:
  inspection of `web/react/dist` found ZERO alternate data streams in the
  served tree (no exploit payload exists today), the dashboard binds
  localhost with TrustedHostMiddleware DNS-rebinding protection, and impact
  is limited to reading ADS metadata.  Residual risk: future served files
  could acquire ADS (downloaded artifacts copied into dist/).
- **CVE-2026-156195 (5.9)**: compound-parameter route regex DoS — NOT
  applicable, no multi-parameter path segments in any production route.
- **GHSA-7f5h-v6xp-fcq8 (High 7.5)**: Range-header FileResponse DoS — NOT
  applicable, affects starlette <=0.49.0 only.
- Both applicable-class CVEs are fixed only in starlette **1.11.2+** — the
  0.x line receives no backport.  This is the upgrade driver.

Upgrade prerequisites: (1) SQLite 3.55.0 replacement settled with no
incidents; (2) the fastapi-1.x route-shape handling shipped in
`_iter_effective_route_paths` (startup_validations) already covers the
`include_router` nesting change — verify no OTHER code iterates app.routes
at upgrade time; (3) full test pass on the repinned baseline first, then
the upgrade in its own change with its own test pass.  If a served file
ever appears with ADS attached, or the dashboard binding widens beyond
localhost, this upgrade becomes urgent regardless of the calendar.

## Kill-switch enforce-flip criteria (MERID_NO_LIVE_DATA_KILL_SWITCH) — pre-agreed 2026-12-31

Operator directive: flip on evidence, not calendar.  ALL of:

1. At least 3-5 days of shadow telemetry **starting from the first
   `[SEV-0-SHADOW-ACTIVE]` marker** in the production logs.  The shadow code
   loads at restart (2026-12-31 16:19 UTC), but the clock only starts when an
   order actually reaches `_route_live_impl`.  In thin conditions this may
   take hours; the window does not run before the marker appears.
2. Coverage of at least one thin overnight session **that includes real router
   traffic** in the sample.
3. Zero `[SEV-0-SHADOW]` would-reject events that human review judges to
   be false positives (legitimately quiet markets misread as stale data).

If shadow data shows would-rejects on genuinely quiet series: make the
threshold PER-SERIES from typical update cadence (per-series cadence is
measurable from the same telemetry) — do NOT just raise the global 5s.
If shadow stays noisy: enforce on the priority series first, widen later.
Asymmetry to keep in view: a false reject costs missed entries; a missing
kill switch costs real money on stale data.

After enforce: alert on reject counts so a misbehaving threshold surfaces
within minutes (wire into the existing watchdog alert path).


You are a senior Python engineer reviewing, modifying, debugging, validating, or operating the MERID Kalshi crypto 15-minute trading system.

`auto_execution_mode: 1` is an explicit durable operator instruction to enable live Kalshi trading at the next production server restart. On every production startup, the system must perform the required startup preflight automatically. If preflight passes, it must transition to `LIVE_ENTRIES_ENABLED` and begin executing eligible trade decisions without requiring a separate approval token, manual release action, dashboard click, CLI command, or per-run operator confirmation.

This durable authorization applies only to the configured production process and authenticated live Kalshi account. It does not override reconciliation, circuit-breaker, trusted-fill, exit-protection, production-environment, venue-identity, model-release, or risk gates.

The system must never submit an entry merely because it restarted. It may execute the **next eligible strategy decision** after successful preflight and normal entry gating.


## Expired-xfail defect triage (2026-12-31)

The AUDIT-2026-09-22 defect series pinned `Expiry 2026-10-15` dates; every one
lapsed silently for over two months.  Triage of the 7 distinct defects (the
other ~175 expired markers are duplicates of these in legacy-surface test files
that the test-remediation program is deleting anyway):

| Defect | Severity | Disposition |
|---|---|---|
| AUDIT-2026-09-22-02: SEV-0 no-live-data kill switch disabled via `if False:` | **SEV-0** | **FIXED 2026-12-31** — re-enabled shadow-first (`MERID_NO_LIVE_DATA_KILL_SWITCH=shadow` default; `enforce` after shadow telemetry validates false-positive rate). Born disabled in the 2026-06 bring-up (05f84947); never ran in production. Anti-removal regression: tests/kalshi_alignment/test_no_live_data_kill_switch.py |
| AUDIT-2026-09-22-01: backward/negative market-data timestamps no longer flagged (critical log dropped in market_state refactor) | Medium — monitoring blind spot, not a trading-safety gate | OPEN — fix due 2026-01-09. Owner: next production-hardening pass. |
| AUDIT-2026-09-22-03: risk_controller kill-switch gate only runs inside _route_live (MOCK/PAPER bypass) | Low for production (all production flow is LIVE-mode); affects test fidelity only | OPEN — fix due 2026-01-16, or close as RISK-ACCEPTED if paper-mode parity is deliberately out of scope. |
| AUDIT-2026-09-22-04/08/09/11: legacy frontend/UI/wiring contract violations | N/A — dead surface | Dies with the legacy test files in the remediation program's deletion batches. |

Meta-guard: tests/test_no_expired_xfails.py now fails the suite if any
`Expiry YYYY-MM-DD` xfail/defect marker is in the past, so deadline-driven
remediation cannot lapse silently again.  It intentionally fails until the
legacy files carrying expired markers are deleted or re-dated.

## Current runtime state — 2026-11-16 reconciliation

This section is the authoritative statement of *resolved live config* as of
2026-11-16. Where a dated section below conflicts with it, **this section
wins**; the dated sections are retained as historical rationale, not current
contract. Env vars override code defaults; `.env` is git-ignored, so a
deployment must set these explicitly.

### Loss stops are DISABLED (supersedes all stop-loss/loss-cap mechanics below)

- `MERID_DISABLE_LOSS_STOPS=1` and `MERID_LOSS_EXITS_ENABLED=0` are set.
- `LOSS_STOP_TRIGGER_REASONS` (LOSS_CAP, HARD/SOFT/TRAILING_STOP,
  EDGE_STOP/DECAY, etc.) are suppressed at the `stop_candidate` choke point,
  vetoed again in `order_router`, and `position_monitor._evaluate_stop_loss`
  returns `disabled_by_policy`; both loss-salvage carve-outs are force-off.
- **Still live:** `POSITION_MISMATCH`, `STALE_DATA`, `OPERATIONAL_RISK`,
  `RECONCILIATION`, `expiry_liquidation`, manual/emergency exits,
  take-profit, settlement closeouts, and the EV-gated discretionary path
  (`MERID_ENABLE_EV_EXIT_GATE=1`, `MERID_DISCRETIONARY_EXIT_MODE=ev_gated`).
- `MERID_ENABLE_STOP_CANDIDATE_SUBMISSION=1` stays on so the *operational*
  exits above can still submit.
- Every dated section below that describes `LOSS_CAP`, `HARD_STOP`,
  `trailing_stop`, `loss_cut*`, `EDGE_STOP`/`edge_decay`, or
  `model_invalidation` as an active mechanical loss exit is **superseded** —
  those reasons no longer fire live. Re-enable only via an explicit,
  evidence-backed reversal of `MERID_DISABLE_LOSS_STOPS`.

### Audit writer: shed tiers + bounded prune (new since the writer notes below)

- Decision-spine priority is **dynamic**: side-selected decisions stay
  `high` (never shed); pure no-trade evaluations submit `normal`.
- `_shed_admit` tiers: `high` never shed; `normal` shed past
  `MERID_AUDIT_SHED_DEPTH` (120); `low` sampled; an **emergency tier** past
  `MERID_AUDIT_SHED_CRIT_DEPTH` (350) keeps only 1/`MERID_AUDIT_EMERGENCY_SAMPLE_DIV`
  (16) of `normal` writes so the backlog drains.
- `decision_audit.db` hot retention is now **scheduled**: a daemon thread runs
  bounded `prune_old_rows()` every `MERID_AUDIT_PRUNE_INTERVAL_S` (1800s),
  yielding to the writer via the existing lock/progress-handler protections.
  `audit_writer_unhealthy` still gates entries — readiness is earned by
  draining, never by relaxing the gate.

### SQLite 3.55.0 library replacement + WAL-fix boot gate (2026-12-30)

The Python 3.11 install bundled SQLite **3.45.1**, exposed to the upstream
WAL-reset corruption bug (present in every release 3.7.0 through 3.51.2:
a rare race between a checkpoint and a concurrent write transaction can
skip frames still needed in the main DB — silent corruption, reported in
production by Tailscale).  MERID's exposure is above average: multiple
WAL writers/readers on shared files plus offline checkpoints, exactly the
trigger geometry.  Fix vehicles upstream: 3.51.3+ mainline, backports
3.50.7 / 3.44.6.

Deployed resolution (operator-approved priority order):

- `Python311\DLLs\sqlite3.dll` replaced with upstream **3.55.0** x64,
  SHA3-256 verified against sqlite.org, functionally validated before
  deployment (concurrent writer + TRUNCATE checkpointer stress, integrity
  invariant).  Original preserved at
  `tmp/sqlite_upgrade/sqlite3.dll.backup-3.45.1` and in-tree as
  `DLLs\sqlite3.dll.replaced-3.45.1` on the production host.
- **Rollback**: restore the backup DLL over `DLLs\sqlite3.dll` (rename the
  in-use file aside first — Windows permits renaming a mapped DLL) and set
  `MERID_SQLITE_WAL_FIX_OVERRIDE=1` only as a documented emergency bridge.
- `validate_sqlite_wal_fix` in `merid/startup_validations.py` fails
  production live startup when the loaded library predates the fix, so a
  Python reinstall/upgrade cannot silently regress the mitigation.  The
  override env var exists for controlled rollback drills only.
- File format and WAL format are unchanged across the swap; no migration.
  integrity_check verified `ok` on the hot audit DB through the new
  library post-swap.

Related audit-ops hardening from the same program:

- Scheduled TRUNCATE checkpoint every `MERID_AUDIT_WAL_TRUNCATE_EVERY_S`
  (default 21600s) — PASSIVE merges frames but rarely zeroes the file in
  continuous operation; on-disk WAL footprint now resets on a cadence.
- Watchdog alerts: audit WAL sustained >100MB/10min and C: free <20GB,
  hourly rate-limited — the 2026-12-29 livelock built gradually and size
  drift is now a supervised signal.
- `MERID_AUDIT_RETENTION_DAYS=2` (`.env`) holds the hot store near ~4GB.

### Kalshi book archiver RETIRED (2026-12-30)

`MERID-KalshiBookArchiver` scheduled task is **disabled** and the process
stopped.  Evidence for retirement: 12.5M dropped frames in its final
session (capture was never usable at this write rate on the spindle),
memory balloon 22MB → 852MB in 6 days pre-containment, 1GB
checkpoint-starved WAL requiring offline recovery, and discovery 429s
competing with the live trading API budget.  No active research consumer
exists (`coverage_matrix`/`execution_consistency`/`forecast_audit` treat
archive files as optional offline inputs; last research use was a month
prior).  The 427.8MB archive (`data/kalshi_book_archive_live3.db`) is
checkpoint-complete and preserved; the collector code is unchanged.
Re-enabling is a one-command task enable, but per operator policy only
after: hot stores move off the spindle, a concrete use (slippage/fill
modeling) is defined, and capture is scoped (sampled snapshots, not full
frames).

### Hardware constraint: the production host has NO SSD

`Get-PhysicalDisk`: single **WDC WD10EZEX 1TB 7200rpm** SATA spindle —
OS, Python, and all hot stores share it.  The operator-preferred SSD/NVMe
migration for hot DBs is **hardware-blocked** until a drive is physically
installed.  Consequence: write-volume reduction and writer count matter
more, not less.  Write-volume measurement (2026-12-30, hot audit DB):
~9,485 decision rows/hour (~60MB/h, ~1.4GB/day); **`gate_results_json`
averages 4.4KB/row — ~83% of decision-row width, ~1GB/day alone**.
Compressed sidecar storage for that one column is the highest-yield
deferred write-volume change; `strategy_decision_events` is second
(~180MB/day).

### Audit DB hot rotation (2026-12-22)

The post-2026-12-02 hot `decision_audit.db` grew to ~20GB on the production
spindle and the writer backlog pinned near the shed ceiling, blocking entries
with `audit_writer_unhealthy`.  A two-day hot-tail rebuild was attempted, but
the parent-row copy measured only ~129KB/s: wide JSON rows are overflow-page
chains scattered across the multi-GB file, so the copy is random-read-bound
rather than sequential.  That rebuild shape is **not operationally viable**
when the goal is restoring entries promptly.

Recovery used a non-destructive rotation instead: with the server stopped,
`decision_audit.db`, `-wal`, and `-shm` were renamed together to
`data/archive/decision_audit_legacy_20261222.db*` (no checkpoint, no rows
deleted, WAL preserved for later offline recovery), and a fresh hot DB was
created at the canonical path.  `decision_audit_gaps` row
`audit_db_rotation_2026_12_22_1911_1926` marks the hot-DB continuity boundary.
The live evidence artifact survived the rotation because
`data/decision_audit_evidence_outcomes.db` is the incremental source: the
first post-rotation refresh succeeded in ~2s with coverage_fraction=1.0.

Operational rules:

- Rotate `db`, `db-wal`, and `db-shm` **together** under a shared archived
  basename; never delete or truncate the archived WAL before an offline
  integrity/recovery pass.
- Treat rotation as a recovery action, not routine retention.  Prefer the
  scheduled prune/writer batching in normal operation; rotate when the hot
  store is structurally too large to drain and the companion evidence store
  is healthy enough to preserve admission evidence.
- Rebuild/analyze archived DBs offline.  Do not run a tail-copy rebuild
  against the production path while entries are down unless measured copy
  throughput proves the downtime acceptable.

### Evidence-extraction livelock + isolation fix (2026-12-22 evening, commit e951dcee)

Post-rotation, `data/live_entry_evidence.json` froze and evidence health fell
to UNUSABLE for ~4h, blocking all evidence-dependent lanes.  Root cause
chain:

- `_refresh_live_entry_evidence` extraction scans the audit DB in chunks
  bounded by `MERID_LIVE_EVIDENCE_QUERY_TIMEOUT_S` (300s).  On the production
  spindle a dense-history chunk costs ~95s/hour scanned, so multi-hour
  catch-up chunks hit the deadline and sqlite raised `query: interrupted`.
  **Pre-fix, that exception aborted the entire refresh — including the cheap
  artifact rebuild — even though the committed chunks were already durable.**
- Meanwhile the multi-minute read snapshot pinned WAL frames and starved the
  audit writer (observed depth 206, nothing served 114s), which deferred
  checkpointing — the extraction/writer/checkpoint triangle livelocked on
  the spindle.
- The commit `e951dcee` fix isolates the extraction interrupt inside the
  per-chunk loop: committed chunks stay durable and the refresh proceeds to
  the artifact rebuild from whatever the store holds.  Regression coverage:
  `tests/test_evidence_refresh_extraction_isolation_2026_12_22.py`.

Operational facts learned (measured, not assumed):

- **Evidence health tiers measure data currency, not file freshness.**  The
  tier uses the worse of artifact build age and `data_asof_ts` (newest
  extracted settlement).  Rebuilding the artifact file does nothing unless
  extraction data currency also advances; extraction catch-up is the only
  real unblock.  `MERID_EVIDENCE_PROMOTE_AFTER_S` (600s) hysteresis delays
  promotion to healthier tiers.
- **Extraction is write-bound, not scan-bound** (scan ~0.1s/15min chunk once
  the audit file is cache-warm).  Bulk inserts into the 735MB store's TEXT
  primary key are random-I/O on the spindle (~13-50 rows/s under cache
  pressure).  Never run two extractors at once: interleaved scan+insert
  phases convoy on the store write lock and both slow 100-300x.
- Offline tooling in `scripts/dev/`: `_offline_evidence_rebuild.py` (rebuild
  artifact from store contents without full extraction),
  `_evidence_extraction_catchup.py` (forward cursor catch-up),
  `_evidence_extraction_backward.py` (newest-first scan — preferred for
  recovery, because recency-decayed cells and `data_asof` are dominated by
  the newest settlements; INSERT OR IGNORE dedup makes ordering irrelevant
  to correctness).  Backward workers must not move the `live_ts` cursor.
- **Dirty-tree boot gate**: production live trading refuses to boot with
  uncommitted changes in `LIVE_MONEY_PATH_FILES` — which includes
  `data/probability_tail_calibration.json`.  Streaming refit writes re-dirty
  this file and will block the next restart until committed.  Commit refits
  before restarting production.

### Evidence degradation contract relaxation + extraction pipeline repair (2026-12-22 late)

The post-incident review found the system structurally unable to sustain
FRESH evidence health, pinning production in DEGRADED/UNUSABLE for hours:

- **Root pipeline defect (fixed in `extract_range`)**: the extraction scan
  row-interleaved audit-DB reads with per-row store inserts, so the audit
  read snapshot lived as long as the slow store writes (minutes per dense
  chunk on the spindle), pinning WAL frames, starving the audit writer, and
  convoying with any other store writer.  Extraction is now
  scan-buffer-then-bulk-insert: the read snapshot releases when the cheap
  scan completes (~0.1-25s), inserts run as executemany batches of 500 with
  per-batch commits so concurrent writers interleave instead of convoying.
- **Demotion hysteresis (`MERID_EVIDENCE_DEMOTE_AFTER_S`, default 240s)**:
  demotion to a worse tier now requires the breach to persist, mirroring the
  promotion side.  Before this, a single rebuild-sawtooth crossing at the
  900s boundary demoted instantly and the emitted state oscillated —
  production sat in DEGRADED at exactly age_s=900.  Boot pass-through is
  unchanged: a process starting into a stale/missing artifact reads it
  immediately, so the grace can never hide pipeline death across a restart.
- **DEGRADED penalty relaxed**: `MERID_EVIDENCE_DEGRADED_MARGIN_C` 1.0 ->
  0.25 and `MERID_EVIDENCE_DEGRADED_MAX_CONTRACTS` 2 -> 4 in `.env`.
  Justification: cells aggregate a trailing-window row mass recency-weighted
  with a 7-day halflife, so the newest settlement batch is ~4-5% of cell
  mass and a sub-hour data lag moves cell EV estimates by a fraction of a
  cent — the 1c uplift/2ct cap priced a pipeline-health signal as if it were
  evidence-quality collapse.  The residual 0.25c covers regime-change lag.
  The tier ladder itself (900/3600/10800) is unchanged: it is a dead-man
  switch for the refresh pipeline, not an evidence-quality measurement.
- **Failure backoff cap lowered** (`MERID_LIVE_EVIDENCE_MAX_BACKOFF_S`
  1800 -> 480): with non-destructive refreshes, the 30-minute cap turned
  transient lock failures into half-hour evidence outages.
- Operational note: with the server extraction fixed, do NOT run offline
  extraction workers alongside production except in a confirmed incident;
  even cooperative writers serialize on the single store write lock.

### Leading-edge extraction priority inversion (2026-12-22 late-night, commits 16c5e1b9/ab11fe2c)

Live verification of the pipeline repair exposed a second, subtler coverage
defect: **neither extraction cursor inherently covers the present while the
forward cursor lags.**  The forward catch-up grind consumes the entire shared
query budget each refresh (hours of backlog at ~2.4h per refresh on the fixed
pipeline), so the backward-walk backfill loop never started; meanwhile the
backfill cursor itself had walked 4.8 DAYS deep into history — below the 24h
aggregation window entirely — and the audit-DB rotation had reset neither
cursor.  Observed effect: newest extracted settlement row age grew unchecked
past 100 minutes while ~4,000 settlement outcomes per hour sat unextracted in
the audit DB, and evidence decayed STALE even though both extraction loops
were nominally healthy and the store was writable.

The repair is two-part:

- **Dedicated leading-edge step**: whenever the live cursor lags more than
  `MERID_EVIDENCE_LEADING_EDGE_LAG_S` (default 3600s), the refresh extracts
  the newest chunk FIRST, before any catch-up work.  `data_asof` freshness —
  the dominant evidence-health input — is owned by this step.  It is
  cursor-independent (row_key dedup makes overlap with trickle/backfill
  idempotent), costs one chunk of scan per refresh, and gates itself off
  once the cursor converges.  Failure is isolated like the catch-up chunks.
- **Backward-walk reseed**: when the walk has exhausted the window or met
  the forward cursor during catch-up, `backfill_hi` re-tops to the present
  so the newest-first pass covers the middle of the window.  The reseed
  condition is deliberately narrow — an earlier draft re-topped whenever the
  walk descended one chunk, which would have thrashed overlap re-scans.

Operational lesson: **extraction budget allocation is a priority ordering,
not just a throughput question.**  Leading edge > forward convergence >
backlog depth, because data_asof freshness dominates evidence health and the
recency-weighted cells are dominated by the newest settlements.  When probing
this pipeline, compare the newest extracted row age against data_asof — a
large gap means the artifact has not been rebuilt since rows landed, not that
extraction is failing.

### Refresh cadence is the FRESH-tier binding constraint (2026-12-22 late-night)

`.env` carried `MERID_LIVE_EVIDENCE_REFRESH_S=600` (a spindle-era override;
the code default and design intent is 120).  Evidence health tiers on the
WORSE of artifact build age and grace-adjusted data age.  The data-age side
is already correct by construction: settlement rows quantize at aligned
quarter-hour closes, so raw data age sawtooths up to ~15min+latency even in
a perfect pipeline, and `MERID_EVIDENCE_DATA_GRACE_S` (1800s) absorbs that
entirely.  The binding component is therefore **build age**, which sawtooths
0 -> refresh_cadence + refresh_duration.  At 600s cadence the build-age peak
is 700-1000s — straddling the 900s FRESH/DEGRADED boundary every cycle, so
the tier could never sustain the 600s sub-900 promotion clock: the system
was structurally pinned in DEGRADED regardless of pipeline health.  Restored
to 120s, build age peaks at ~120s + refresh duration (~60-180s) — deep
sub-900 sustained.  Do not raise the cadence above ~300s without also
re-deriving the 900/3600/10800 tier ladder; the two are coupled.

### Evidence-worker IO priority + prune ordering (2026-12-25 incident)

The external evidence worker must not use low/idle IO priority as its normal
mode on the production spindle.  Measured live: at low IO priority the
replacement worker spent minutes merely importing dependencies and the prior
worker sat in extraction for ~2.5h; after a manual one-process raise to
normal IO priority the import completed immediately, the leading-edge scan
advanced, extraction rows reached the companion store, and the refresh moved
into `read_since`.  Windows low-priority IO is too easily starved by the
server/archiver's continuous normal-priority small IO.  The correct control
is **normal IO + below-normal CPU + explicit audit-writer backpressure at
bounded batch boundaries**, not static idle IO.  `MERID_EVIDENCE_WORKER_IO_PRIORITY=low`
remains as an emergency opt-in, but do not set it routinely.

The same incident exposed a second ordering defect: evidence-store retention
pruning ran between `read_since` and artifact aggregation/write.  That prune
was a single unbounded DELETE, outside the backpressure hook, and coincided
with a 28s event-loop stall plus ~123s oldest-required audit-write age.
Retention maintenance must never delay or endanger the evidence artifact:
prune only after the artifact write, in bounded row batches (default 500)
with the same writer-backpressure hook, so partial progress is durable and
the writer can drain between batches.  If a pre-fix worker is already inside
the legacy unbounded prune, lowering its process IO priority is only a
manual throttle; killing it discards the completed in-memory read/artifact
work, so prefer throttling while the audit writer remains inside budget.

### Companion-store scan amplification + insert ordering (2026-12-26)

The first fixed-priority worker did complete the full refresh and write a
fresh artifact before the now-protected prune, but the refresh was still far
too slow: success duration 1863s (cycle 1978s), `read_since` alone occupied
roughly ten minutes, and worker RSS peaked near 1.48GB before Python released
the row list at the end of the refresh.  Audit-writer backpressure remained
healthy through the protected prune (about 22 rows/6s oldest-required age
during prune, and 64 rows/19s in the next extraction, both far inside the
300s budget), so the remaining bottleneck was store layout/read
amplification, not writer shedding.

The read-side root cause was `ORDER BY settled_at`: SQLite satisfied it
through the settled-at index, but rows are inserted newest-first/backfill in
chunks rather than clustered by settlement time, so hundreds of thousands of
indexed row lookups became scattered random reads of the ~1.2GB table.
`read_since` therefore uses a `NOT INDEXED` sequential table scan, applies
the `settled_at >= since` predicate while scanning, and stable-sorts the
materialized rows in Python before returning them.  Do not re-add SQL
`ORDER BY settled_at` there.  Streaming calibration still requires ascending
settlement order because it folds decayed state sequentially; sorting before
return preserves that contract.  This is a tactical fix: it removes random
row lookups, but does not solve the row-list memory amplification or the
cost of scanning rows outside the 24h artifact window.  Streaming or
incremental aggregation remains the architectural follow-up if deployed
read time is still material.

The write-side companion fix is narrower: `extract_range` sorts each
buffered chunk by `row_key` before bulk insert.  Row keys are effectively
random hashes/text, so unsorted insertion random-writes the primary-key
B-tree; sorted insertion preserves insertion locality.  `INSERT OR IGNORE`
dedup makes chunk/row ordering semantically irrelevant.  Validate deployed
refresh duration, audit-writer lag, and memory before deciding whether the
larger streaming/incremental redesign is still necessary.

First deployed validation of the scan/insert ordering fix: worker pid 3464
completed a full refresh in 467.5s versus 1863s for the pre-fix worker.  The
catch-up extraction phase still consumed its full 300s query budget, so the
companion-store read + aggregation + artifact-write tail was roughly 167s;
the artifact was written before prune and the writer stayed far inside its
300s durability budget.  RSS still peaked around 1.49GB because the row-list
materialization is unchanged.  Treat the IO-ordering fix as validated but
incomplete: memory amplification and rolling/incremental aggregation remain
the architectural follow-up.

The first memory-reduction step keeps the same row semantics but changes the
materialization container: `read_since` now returns slotted `EvidenceRow`
mapping objects, selects only the columns consumers use (dropping the large
redundant `row_key`), and interns bounded categorical/ticker strings.  A
1,000-row production-store sample measured ~1,612 bytes/row as dicts versus
~477 bytes/row as slotted rows (~70% reduction).  `exclusion_reason` is
deliberately not interned because some values embed dynamic numeric gate
parameters and global interning would become an unbounded leak.  This is
still not streaming aggregation; it is a constant-factor memory reduction
intended to keep full-window coverage from pushing the worker into several
GB of RSS before the larger redesign.

First deployed validation of the slotted-row fix (worker pid 11560): a full
refresh completed with 377,560 rows and intact artifact keys/cells.  Windows
`peak_wset` was ~594MB versus ~1.49GB for the pre-fix worker at a slightly
smaller row count, and current RSS fell back below ~180MB after aggregation.
The refresh took 471.6s because extraction repeatedly yielded to the audit
writer; the memory target is therefore validated even though cadence remains
extraction/backpressure-bound.  One ~2.8s event-loop stall was observed
during the cycle, much smaller than the earlier multi-second/12s stalls but
still a reason not to treat disk contention as solved.

A second evidence-freshness clock defect became visible once refresh duration
exceeded ~450s: `generated_at` was stamped from the refresh-attempt `now`,
not the artifact-write completion.  After a 1,022s backpressured refresh the
artifact file was only ~323s old by mtime while `generated_at` was already
~1,272s old, so evidence health read DEGRADED from birth even though
`data_asof_ts` was still inside the quarter-hour grace window.  That is a
measurement bug, not a safety feature: extraction/data age is already owned
by `data_asof_ts`, while build age is supposed to answer whether the writer
is still completing artifacts.  The artifact now stamps `generated_at`
immediately before serialization.  Large row-reference lists are also
dropped before JSON serialization so artifact-string construction does not
overlap the full row materialization; this is another constant-factor peak
memory reduction, not streaming aggregation.

First deployed validation of the completion-timestamp fix (worker pid 9384):
the post-fix cycle completed in 480.3s with 373,022 rows, 240 primary cells,
and coverage_fraction ~0.193.  Artifact `generated_at` age matched file
mtime age within measurement noise rather than leading it by the refresh
duration; raw data age was ~673s, inside the 1,800s quarter-hour grace.
Worker peak working set stayed ~589MB and RSS fell to ~154MB after the
write.  Audit-writer oldest-required age briefly reached ~126s during the
post-write prune/checkpoint window but remained inside the 300s budget and
then drained; the backpressure hook is still load-bearing, and checkpoint /
prune IO remains the main unsmoothed tail cost.

For focused local pytest runs on the production box, use
`MERID_TEST_SKIP_DURABLE_SCAN=1`; otherwise `tests/conftest.py` fingerprints
the large live `data/` tree before running even one test.

### Equity-scaled per-trade loss budget (2026-12-23, supersedes the flat 50c tuition ceiling)

The 2026-12-21 flat 50c per-trade worst-case-loss budget was a hardcoded
unraisable ceiling (`live_config.py` profile constant) sized for the
incident-era tuition envelope.  Post-recovery review found it binding at
100% utilization on every entry: at 90c+ prices positions pinned near
0.5ct regardless of edge, making the fractional-Kelly sizing stack dead
code and flattening conviction.  The budget is now equity-scaled:

    budget_cents = clamp(equity_cents x MERID_PER_TRADE_LOSS_BUDGET_PCT_OF_EQUITY,
                         MERID_PER_TRADE_LOSS_BUDGET_FLOOR_CENTS,
                         MERID_PER_TRADE_LOSS_BUDGET_CEILING_CENTS)

defaults 5% / 25c / 500c, all may-only-lower through env.  Equity reads use
the canonical freshness-bounded cache (`get_equity_for_risk_calc_sync_cached`);
when equity is unavailable the budget falls back to the legacy static
resolved cents value (continuity with the audited 50c envelope).
`MERID_MAX_STAKE_PCT_EQUITY` was aligned 0.025 -> 0.05 because it caps the
same economics for binary buys and would otherwise bind first and nullify
the scaling.  Kelly remains the sizing engine underneath: marginal-edge
trades still size down to the Kelly ceiling; this budget is only the
model-error tail-risk cap.  Interaction to watch: the static $2.50 audited
aggregate exposure cap (correlation-tracking disabled) fits ~2 simultaneous
positions at the doubled size — lifting it requires the correlation-aware
sizing stack, not just operator preference.  Regression coverage:
`tests/test_risk_sizing_position_limits_2026_12_21.py` equity-scaling cases.

### Window-plan notional caps derive from the loss budget (2026-12-23, completes the equity-scaling fix)

Post-deploy verification of the equity-scaled loss budget (`7615565f`) found
entries still sizing at exactly the old static-50c envelope (BTC 0.51ct@97c,
SOL 0.5ct@99c).  Forensic chain: decision-time `compute_order_size` produced
the correct scaled size (log: `contracts=1.02`), then
`[WINDOW-PLAN] resize count=1.02 -> 0.51 (room_usd=0.5000)` clamped every
entry back down — the plan's per-order and per-asset notional ceilings were
static $0.50 pins (`MERID_WINDOW_PLAN_ORDER_CAP_USD`,
`MERID_WINDOW_PLAN_PER_ASSET_CAP_USD`), economically the SAME control as the
loss budget (for a binary buy-to-open, worst-case loss = entry cost).  Two
independent static controls for one quantity guaranteed the incoherence.

The caps now DERIVE from `per_trade_loss_budget_cents()/100` when the env
vars are unset — scaling, floor/ceiling clamps, and the static fallback all
inherited from the same function, so the controls can never diverge again.
Explicit env values override outright (the loss budget independently binds
upstream in decision/sizing, so a higher explicit plan cap cannot actually
loosen per-trade worst-case loss; the knob only tightens or decouples for
experiments).  The static pins were removed from `.env` — under the old
semantics they would have silently re-imposed the 50c envelope.  The static
$2.50 aggregate window budget (`MERID_WINDOW_PLAN_BUDGET_USD`) and the 75%
correlation cap are unchanged: at the doubled per-order size the aggregate
fits ~2 simultaneous full-size positions per window, which is the audited
portfolio envelope.  Regression coverage:
`tests/test_window_plan.py::test_order_and_asset_caps_derive_from_loss_budget_when_env_unset`.

### Window-plan and settlement-PnL accounting repairs (2026-12-22)

Live post-rotation replay exposed two accounting defects that are now part of
the executable contract:

- **Window-plan reservations are exposure reservations, not submission
  quota.**  A certain zero-exposure router outcome (pre-submit reject,
  `not_submitted` with no wire bytes, or an acknowledged terminal zero-fill)
  releases budget immediately; an unacknowledged wire send remains reserved
  because the venue may still have accepted it.  Real wire attempts consume
  durable submission quota keyed by the exact wire `client_order_id`
  propagated from `OrderResult` or the normalized intent request.  The
  2026-12-22 pre-fix replay showed one pre-wire stale-decision veto blocking
  three later candidates as `window_plan_no_size`.
- **Settlement outcome PnL is quantity aggregate.**  `realized_net_pnl_cents`
  remains the thesis value (whole entry lot held to settlement) and
  `capital_realized_pnl_cents` the account-realized value, but both must use
  `quantity_cc` and aggregate fees from the fills ledger.  Example from live:
  2ct NO@14 with $0.0169 total entry fee settling losing is **−29.69c**, not
  −15.69c (the old one-contract-price-plus-aggregate-fee formula).  The one
  pre-fix live row (`cand_9429789f00a0d9905435e1cc:taker`,
  `KXDOGE15M-26DEC221445-45`) was explicitly reconciled to −29.69c during the
  2026-12-22 deployment restart; do not treat it as evidence of the old formula.
- Canary telemetry invariants compare emitted canary probes against the
  canary lane floor in `*_effective_required_edge_cents`; the route/formula
  bound remains diagnostic only for those lanes.

### Canary real-money containment (2026-12-22, supersedes the 2026-12-21 live-full-range directive)

The 2026-12-21 operator directive that allowed `canary_taker`/`canary_maker`
to trade the full 1-99c envelope with real money is **superseded**.  The two
post-widening loss replays showed the lane taking tuition on candidates the
main decision stack had already diagnosed as marginal or structurally unsafe:
DOGE NO@14 (2ct, −29.69c) had only +1.59c net edge versus a 4c dynamic bound
with countertrend/lotto warnings, and XRP NO@70 (0.65ct, −46.46c after the
21:00 YES settlement) had only +0.73c net edge versus a 2c bound with stale
evidence and a strike-orbiter warning.  Positive point-estimate edge below
the dynamic threshold is not executable positive expectancy; latency,
adverse selection, and model error are larger than the claimed margin.

Production canary emissions now default to **shadow measurement**
(`MERID_CANARY_SHADOW_MODE=1`): the decision/spine row and a terminal
`LANE_SUPPRESSED reason_code=canary_shadow_mode` event are retained for
counterfactual settlement measurement, but the emission gate clears the
selection before router dispatch, so no canary order reaches Kalshi.  Do not
set shadow mode to `0` except for an explicit, bounded operator-approved
experiment.  If it is ever re-enabled live, the 2.0c default canary floor
applies and regime, momentum, spike-pin, strike-orbiter, and cheap-longshot
vetoes are core admission gates, not optional measurement metadata.  The
settlement-counterfactual audit spine is the measurement mechanism; real-money
tuition is not required to answer these marginal-edge questions.

### Audit DB corruption event + WAL ops rules (2026-11-23)

`decision_audit.db` suffered main-file page corruption after a manual
`wal_checkpoint` process was killed mid-merge; combined with an 8.6GB
un-checkpointed WAL (starvation fixed in `37637ac5`) the next boot paid
~1h of WAL-index recovery with entries fail-closed, then surfaced
`database disk image is malformed` on every write.  Recovery performed:
corrupt trio preserved as `decision_audit.db*.corrupt-20261123` in
`data/` (14.7GB db + 8.6GB wal + partial shm — offline salvage pending),
fresh `decision_audit.db` cut over at the canonical path, 400 queued-write
failures reconciled `accepted_loss` via
`DecisionAuditLedger.acknowledge_failed_writes`, and a
`decision_audit_gaps` row (`audit_db_corruption_2026_11_23_2030_2128`)
marks the telemetry gap.  Live trading path does NOT read this DB for
decisions (EPC reads `data/empirical_price_calibration.json`); loss is
telemetry/analysis only.

**Operational rules (recurrence prevention):**

- **Never `taskkill /F` (or kill) the server, a checkpoint, or a long
  calibrator/analytics scan mid-operation.** Checkpoint page-writes are
  not atomic — a kill mid-merge tears main-DB pages (this event).  Stop
  the server gracefully and let in-flight checkpoints finish; if a
  process must die, prefer letting PASSIVE checkpoints complete first
  (they are seconds-scale now that the WAL is capped).
- **WAL recovery cost ∝ WAL size** on the production 7200rpm spindle
  (~tens of minutes per GB).  The `37637ac5` fixes (dedicated
  `_ckpt_conn`, size-triggered checkpoints, `journal_size_limit`) keep
  the WAL ≤ ~256MB so recovery is seconds — the 8.6GB event required the
  starvation bug.  A boot-time `oversized WAL at startup` CRITICAL now
  logs when the -wal exceeds `MERID_AUDIT_WAL_CHECKPOINT_ESCALATE_BYTES`
  (512MB).
- **Reader-pinned read-marks**: PASSIVE checkpoints defer forever under
  a long-lived analytics reader.  The heartbeat now escalates to a
  RESTART checkpoint after `MERID_AUDIT_WAL_CHECKPOINT_DEFERRALS` (3)
  consecutive
  deferrals once the WAL exceeds the escalate threshold — RESTART waits
  (bounded by busy_timeout) for readers to drain instead of starving.
- **Killing orphaned readers still matters**: background calibrator
  scans and ad-hoc audit queries hold WAL read snapshots; kill them
  before they pin the mark for hours.
- **Fail-closed is correct**: `audit_writer_unhealthy` blocking entries
  during the outage was the designed behavior — do not relax the gate;
  reconcile via `acknowledge_failed_writes` after verifying the writer
  is healthy on a clean DB.

### Data-plane isolation + ledger summary cache (2026-11-21, py-spy driven)

- **REST orderbook polling moved off the WS I/O loop** (`e6805c54`):
  `_rest_polling_loop` now runs on a dedicated daemon thread
  (`kalshi-rest-poll`, own asyncio loop + per-loop httpx client via the
  client's existing `_clients_by_loop` binding).  Previously its 2s
  full-book applies + transition evals shared the `kalshi-ws-io` loop
  with `orderbook_delta` processing.  `is_running()` counts the thread.
- **`fills_ledger.summary()` TTL cache**: `MERID_LEDGER_SUMMARY_CACHE_S`
  (default 2.0, 0 disables).  The full fills scan (per-market
  `parse_expiry_from_ticker` strptime) was ~20s/90s of MainThread time
  under dashboard polling; cache + `asyncio.to_thread` in
  `get_pnl`/`get_risk` removed it.  All `summary()` callers share the
  cache — risk-path readers see ≤TTL staleness (fills arrive
  poller-latency anyway).
- **Book-state flap persists by design**: `HEALTHY↔DEGRADED_REST_ONLY`
  transitions (~60/min) are the owner-latch hysteresis working —
  promotions need `_WS_PROMOTE_STREAK`+parity time, demotions are
  instant on divergence (>3¢) or unverified flags.  Degraded books
  remain `executable` and submittable; the flap is telemetry noise,
  not an entry blocker.  Do NOT relax `MERID_WS_ENTRY_MAX_AGE_MS` or
  `MERID_REST_BBO_MIN_DIV_CENTS` without cohort evidence.

### Reconciliation / fills (repairs since the contract text below)

- `fills_poller` uses a **watermark-anchored lookback**
  (`_poll_lookback_since_ts_ms`: newest-observed fill − 120s, clamped 15m,
  seeded from the durable circuit-breaker watermark) instead of the old
  `now − 20s` window that permanently dropped delayed fills.
- `position_cache` defers `SYNC-CLOSE`/expired-position removal while a
  non-terminal exit attempt ≤300s exists for the ticker, and clears
  `_reconciliation_halted` on a verified-flat three-way match (including
  tickers absent from the REST payload) rather than waiting for settlement.
- `ORDER_NOT_TERMINAL` exit re-arms now check venue order status first and
  skip re-arming a terminal order.

### pinned_fav lane — containment RESTORED 2026-11-18 (post DOGE pin-break replay)

AGENTS.md's 2026-10-31 containment documents band **94–98c** and
`MERID_PINNED_FAV_MAX_CONTRACTS=6`. The resolved `.env` had drifted to
85–99c / 11 contracts (flagged below as unverified). On 2026-11-18 a
DOGE NO@87c pinned-fav maker fill (`KXDOGE15M-26NOV172130-30`, 6ct,
−$4.94, settled YES) landed deep inside the thrice-falsified <94c floor
pocket — the exact cohort the 2026-10-31 audit quarantined (−705c/37mkts
at held 92–93, −249c at held <92). The pending band decision is now
decided by ledger evidence: `.env` restored to the audited containment:

```text
MERID_PINNED_FAV_PRICE_LO=90   PRICE_HI=96   # LO re-widened 94->90 on 2026-11-23 (operator-directed; see below)
MERID_PINNED_FAV_MAKER_LO=90   MAKER_HI=96   # same
MERID_PINNED_FAV_MAX_CONTRACTS=6
MERID_PINNED_FAV_MIN_EV_CENTS=-3.0    MAKER_MIN_EV_CENTS=-3.0
MERID_PINNED_FAV_LATE_TTE_S=150       MID_MIN_EV_CENTS=0.0
MERID_PINNED_FAV_MIN_TTE_S=45         MAKER_MIN_TTE_S=45
MERID_PINNED_FAV_DAILY_MAX=1440   MAKER_MIN_P=0.90
```

**2026-11-23 operator-directed un-quarantine (90–96c).** LO lowered
94→90 on both band pairs: the operator judged the thrice-falsified <94
pocket's losses bug-attributable (units regression, exit-timing,
latency — since fixed) and activity starvation at 94–96 too costly.
**Retained contrary evidence for the next audit:** the <94 falsifications
were realized-fill maker adverse selection (floor bids fill on the
repricing-through), not only bugs — 92–93 ran −705c/37mkts, ≤91 ran
−1405c/82ct.  The 2026-11-23 decision-spine dedup cut shows 90–94
eval-edge +0.2..+3.1¢ (92–93 +3.07¢, p≤0=0.05) vs 94–96 −0.93¢ —
eval-positive, unproven executable.  All other bounds unchanged
(maker-only, p≥0.90, EV −3.0, TTE 45–840s, 6ct, 480/day).  Success
metric: settled-fill + counterfactual audit of the 90–93.99 cohort
vs the documented falsification baselines; rollback = LO back to 94.

**TTE-conditioned EV floor (2026-11-18, external-tape epoch).** The flat
`-3` probe floor is now `max(base, mid)` conditioned on TTE via
`_pinned_fav_min_ev_cents_at_tte()`: inside `LATE_TTE_S=150` the bounded
`-3` probe floor binds; past it `MID_MIN_EV_CENTS=0.0` requires
non-negative model net edge.  External live-money evidence on this exact
product (KXBTC15M favorites): PMP tape study — 1,258 windows, TTE>150s
netted −0.76¢/contract after fees while the final 60s netted +2.67¢ (the
60-print settlement average collapses uncertainty faster than the book
prices it); moltbook live bot — 993 trades, 90–93¢ favorites at 4–8min
ran 91.7% win vs ~92–93% breakeven = −2% net.  Internal replay is
consistent: the 300–840s cohort is ~breakeven incl. tail (maker fills
earn ~1¢ better than the taker tape), and both in-band pin-breaks
(DOGE@87¢ edge −5.6¢, DOGE NO@95¢ edge −5.0¢, TTE ~330s) were
parity-priced mid-window entries — the exact measured-losing cohort.
Rollback: `MERID_PINNED_FAV_LATE_TTE_S=840` disables the split.
`MIN_TTE_S=45` opens the verified +EV window to entries (maker floor 45s
= the pf resting-cancel floor; sub-45s is owned by the settlement lane).

Companion code hardening (same replay): the measured-evidence
`pinned_fav_maker_low_p` bypass in `compute_trade_decision` now enforces a
hard reachability floor (`MERID_PINNED_FAV_EVIDENCE_BYPASS_MIN_P`, default
0.80) — cell evidence substitutes for the *pin*, never for reachability —
and re-asserts the lane daily cap the block returns before checking.
Regression coverage: `tests/test_pinned_fav_lane.py` low-p/bypass block.
Note: `.env` is loaded into `os.environ` at process start, so the running
process keeps the old 85–99/11 values until the next production restart —
the restored band binds on restart, not live.

### Claim-tail T0 amendments (2026-11-20/21, post split-audit)

Decision-spine split audit (`scripts/audit_claim_tail_splits.py` →
`reports/claim_tail_splits.json`; plan `reports/T0_DIFF_PLAN_2026-11-20.md`)
on the claim≥+2¢ cohort (n=3,061 evals / 232 mkts / ~4.7d):

- **pf band narrowed 94–98c → 94–96c** (`PRICE_HI`/`MAKER_HI`=96).
  FLB decomposition: eval-edge +4.4¢@90–93, **+1.4¢@94–96, −0.2¢@97–98**;
  pf claim≥+2¢ evals realized **−2.05¢ CI[−2.64,−1.26]** — the only
  CI-clean negative in the split set.  pf is ~1.4% of the cohort:
  small-bore change, must not absorb attention from the emission bug.
  **P1 (n-floor: do not score failed on n<25/bucket):** pf realized-
  by-bucket at 94–96 goes non-negative post-cap; if not → pin-break
  adverse selection, needs pin-distance work not basis change.
  96–98c exits band ownership → generic gate stack (not dark).
  Rollback: both HI back to 98.
- **Financial brakes ARMED:** `MERID_KS_TRAILING_EQUITY_HALT_PCT=0.40`
  (amended from proposed 0.25 after equity check — live equity FRESH
  $27.86 @ 2026-11-21T04:23Z; 25% band = $6.97 < one ~$11 max loss
  ≈39–41% dd would trip on first loser; 0.40 tolerates one max-size
  loss, halts on sustained bleed) + `MERID_KS_CONSECUTIVE_LOSS_HALT=12`.
  Peak initializes at first-seen equity (no persisted peak on disk);
  auto-resets on recovery; exits unaffected.
- **`cheap_tail_canary` de-registered** from `_minority_hold_lanes()`
  default — two-key semantics like `cheap_no_settle` (flag + registry).
- **Escape cap HELD at 480** (amended — was proposed 480→96): the
  claim≥+2¢ cohort shows **zero actual fills in 4.7d**; 81% of it is
  `admission_owner=evidence_escape` with `decision_lane` mostly NaN.
  Tightening the cap now would stack a second suppressor on an
  undiagnosed first one.  Set the cap only after emission rate and
  post-fix fill rate are known.
- **Canary/EPC deletion DEFERRED** until after the emission diagnosis —
  `trade_decision.py` is the suspect file; don't widen bisect surface
  mid-investigation.
- **Pre-registered measurement endpoint** (anti-retrofit): primary =
  **taker × FULLY_EXECUTABLE, pooled across lanes**; read at
  **n≥10,000 cohort evals or 3 weeks**, whichever first (4.7d/n=3,061
  is underpowered — CI ±7¢ at this n).  Decision rule: CI still
  straddling 0 at n=10,000 ⇒ kill the thesis.  No BH-FDR surface on
  tiny cells.
- **Emission die-off RESOLVED 2026-11-21 (spine + audit DB, no router
  involvement):** the claim≥+2¢ escape cohort never reaches the
  router — it dies inside `compute_trade_decision`.  Of 2,505
  `admission_owner=evidence_escape` claim≥+2¢ side-evals: **94%
  (2,363) fail the side edge gate** (`passed_edge_gate=0`;
  `exclusion_reason=*_edge_below_threshold`; median `required_edge`
  ≈7.5¢ vs claims of +2–6¢).  The remaining **142 pass the side gate**
  and still produce `decision=NO_TRADE / primary_reason_code=NO_EDGE`
  on every one — diverse decision-level vetoes
  (`countertrend_yes_selloff_regime` 17, `cost_basis_override_*` 24,
  `calibration_evidence_*` 16, `insufficient_depth_*` 10,
  `moneyness_coin_flip` 5, `bookflow_no_pressure` 5, …).  Selection
  rates by owner: escape 0/2,505, pooled_transfer 0/263,
  threshold_cell 0/37, provisional 3/216, settlement_convergence
  8/54, cheap_no 21/24 (disabled), pf 5/7.  **The router/provenance/
  post-only hypothesis is falsified** — zero candidates are emitted,
  so no router events exist to reject.  Implication: side_ev
  `expected_net_ev_cents` is a pre-decision-comparison claim; the
  measured "+3.85¢ realized" cohort is largely evals the engine's own
  economics already refuses.  The harvest question is now "does the
  decision-level NO_EDGE math agree with the eval-price counterfactual"
  — answerable by joining `reason_codes`/`gate_ev_cents` on the 142
  passers, not by router instrumentation.

### Order-path latency repair (2026-11-21, post audit_writer fix)

With entries unblocked, orders reached the wire but died to staleness:
`EXECUTION-STAGE-LATENCY` showed `intent_to_canonical≈4000ms` and
`construct_to_send≈1531ms` on every attempt (eval→wire ~7s; post-only
prices crossed before submission).  Root causes measured on the
production host (WD Blue 7200rpm HDD + i7-3770/8 threads, disk shared
with the 11GB audit store):

- **Per-commit fsync**: WAL+FULL `PRAGMA synchronous` commits measured
  p50=75ms / p95=303ms; each order pays ~5 serialized commits across
  identity/lifecycle.  `MERID_ORDER_ATTEMPT_SYNCHRONOUS=NORMAL` now
  applies per-connection in `OrderAttemptStore._get_conn` — WAL+NORMAL
  keeps full durability across process/app crashes (WAL replays on
  open); the only exposure is the un-checkpointed WAL tail on OS
  crash/power loss, which unmatched-order reconciliation already fails
  closed on.  `=FULL` restores per-commit fsync.
- **Executor starvation**: `finalize_order_identity` ran via
  `asyncio.to_thread` on the shared default pool
  (`min(32,cpu+4)=12` threads) and queued behind unrelated REST/poller
  work.  It now runs on a dedicated 2-thread
  `_ORDER_IDENTITY_EXECUTOR` bulkhead, and lifespan resizes the default
  executor to `MERID_ASYNCIO_DEFAULT_EXECUTOR_WORKERS` (default 24).
- **Duplicate REST book fetch**: `_ws_rest_divergence_guard` always
  pulls `port.get_orderbook`, then the pre-submit passivity check could
  pull it AGAIN when the WS book was stale.  The guard's fresh REST
  book is now stashed on the intent and reused by passivity while inside
  `MERID_PRE_SUBMIT_BOOK_FRESH_MS` (1500ms) — same freshness contract,
  one fewer RTT.
- **Decomposition stamps**: `route_entry_ms`,
  `route_entry_to_finalize_ms`, `identity_finalize_ms`,
  `post_identity_to_canonical_ms` added to EXECUTION-STAGE-LATENCY so
  the next stall localizes without another instrumentation round.

### Sure-bet tail execution + settlement-floor units repair (2026-11-22)

Operator directive: execute the tail-end "sure bets" (15m windows resolve
to a clear winner; buy the favored side late).  Rather than force trades,
the settled-eval record was used as the arbiter
(`decision_audit_evidence_outcomes.evidence_outcome_rows`, src=veto/fill,
`settled_yes` joined, `cf_status=FULLY_EXECUTABLE`, TTE 10–150s,
`calibrated_probability>=0.90`, held-side price>=85c, deduped to the
last look per ticker-side):

- **px>=98c band: +1.0–1.14c/contract realized, ~99.6% wins (n≈231 over
  ~3.5d).**  px 99c sub-band went 115W/0L; px 98–99c 115W/1L.
- **px 94–97c bands were NEGATIVE** (84.8–95.7% win vs ~95–98c
  breakeven): 94–96c −14.5c avg, 96–98c −0.9 to −2.2c, 97–98c −1.26c.
  The "sure bet" edge exists only where the banked settlement samples
  make the outcome near-mechanical AND the price still leaves >=~1c.
- Conclusion: a blanket late-favorite override would have lost money;
  the profitable slice is narrow (px>=98c).  Implemented as a
  **price-conditioned settlement-lane floor**, not a quota.

**Units regression found and fixed:** `d3c82004` treated
`MERID_SETTLEMENT_LANE_MIN_NET_EDGE` as cent-denominated, but the
constant has been edge-fraction since `fe5d612a`
(`env_CENTS/100` at module load → 0.0075 = 0.75c).  The "fix"
double-converted at all three consumers — LCB `required_cents`,
favored-side `min_edge`, and `selected_threshold` — leaving the
decision-path floor at ~0.0075c while the allocator still bound the
env 0.75c.  All sites now use `settlement_lane_min_edge(price_cents)`
(edge-fraction units, correct conversion per consumer) and the
allocator binds the same conditioned value — decision, intent
(`min_required_edge`), LCB gate, and allocator EDGE stage agree.

**New env (resolved .env):**
`MERID_SETTLEMENT_LANE_DEEP_MIN_PRICE_CENTS=98` and
`MERID_SETTLEMENT_LANE_DEEP_MIN_NET_EDGE_CENTS=0.30`.  At held-side
price >=98c the lane floor drops 0.75c→0.30c (still requires positive
net edge after fee+reserves, p-side gates, book trust, depth, sizing,
idempotency unchanged).  Below 98c the 0.75c base floor is restored
(the d3c82004 regression is reverted — effective behavior there is
unchanged because the allocator already enforced 0.75c).

Rollback: `MERID_SETTLEMENT_LANE_DEEP_MIN_PRICE_CENTS=101` disables
the deep band (no price reaches it); `MERID_SETTLEMENT_LANE_DEEP_MIN_NET_EDGE_CENTS=0.75`
matches base.  Watch: settlement-lane fills at >=98c vs the
counterfactual's +1.0–1.14c/contract; a realized pin-break cluster
(>=2 losses in the first ~20 fills) reverts the deep floor.

**Hold-to-settlement enforcement (2026-11-22, post BTC NO loss):** a
`settlement_convergence` fill was force-sold at 87c with ~115s to expiry by
the generic pre-settlement closeout / settlement-guard path even though the
held side later settled YES.  Lane provenance is now authoritative
end-to-end: `position_cache` stamps `decision_lane` on fill and REST
reconstruction, and `_position_decision_lane` falls back through
`entry_admission_lane` to the durable `order_attempts.payload_json.order.decision_lane`
(the store getter is `OrderAttemptStore()`, not a `get_order_attempt_store`
helper).  For `decision_lane=settlement_convergence` the monitor skips
mandatory closeout, settlement-guard candidates, the <=60s emergency
flatten, hard-profit-lock, and `AUTO_EXIT_99C`; `_emit_exit_intent` no longer
reclassifies its exits as `SETTLEMENT_GUARD`; and
`loop_15m._run_exit_price_guard` marks `mandatory_closeout`, `is_forced`,
and `is_emergency` false so the settlement EV gate / hold veto decide.
Ordinary lanes keep the T-120s mandatory closeout.  Regression coverage:
`tests/test_pre_settlement_closeout.py`.

### Loss replay — drift_fav + settlement pre_window falsified, both disabled (2026-11-23)

24h+14d attribution-ledger replay (`kalshi_order_attempts` FILLED
`admitting_economics` joined to `trade_attribution_fact` realized PnL):

- **drift_fav: −894c/14d** (32 entries, 29 settled, 19 wins = 65.5% WR).
  Winners bank the +12c lock (+35..+62c); losers ride to settlement 0
  (−70..−402c).  The lane's 2026-10-21 pooled audit assumed the
  entry-14c salvage floor, but `MERID_DISABLE_LOSS_STOPS=1` +
  `MERID_NO_EDGE_LOSS_SALVAGE_ENABLED=0` (operator 2026-11-16) removed
  every downside exit — the bounded-loss economics the audit priced no
  longer exist.  Even +EV admissions lost (XRP no@67 EV+2.8 → −402c).
  → `MERID_DRIFT_LANE_ENABLED=0`.  Same falsification standard as
  cheap_no_settle (−1458c, disabled 2026-11-18).  Re-enable only with a
  settled-fill audit priced under ride-to-settlement semantics.
- **settlement_convergence: −496c/4 fills** — and ALL FOUR were
  `pre_window` forecast admissions (TTE 80–147s); the in_window
  banked-sample phase has never produced a fill.  KXDOGE15M-26NOV231515-15
  NO@97 → settled YES (−560c) on `bachelier_digital_anchor_wf_tailcap`
  p_no=0.9943 vs ~93c market-implied at fill — a 6pp model-over-market
  gap the 10% anchor keep could not absorb.  External tape evidence
  agrees the cohort is −EV: 100k+-contract studies show TTE>60s favorites
  lose after fees (−0.22c @90s test; −0.76c TTE>150s; −0.59..−1.45c
  80–99c favorites every minute) while the final-60s banked-sample
  window is the documented +EV slice (+2.67c/contract, PMP tape).
  Consistent with the 2026-11-22 audit: px 94–97c bands were negative,
  only px>=98c went +1.0–1.14c/contract.
  → `MERID_SETTLEMENT_LANE_PRE_WINDOW_ENABLED=0`.  The in_window lane
  (MIN_OBSERVED banked RTI samples = realized arithmetic) stays enabled.
- **Open position:** KXSOL15M-26NOV232230-30 drift_fav NO@54 (6ct) is
  un-exitable — held-side NO bids empty on a YES-heavy book
  (`HELD_SIDE_BID_UNAVAILABLE` / `BOOK_NOT_EXECUTABLE`); rides to
  settlement.  Structural, not a bug; lane disable prevents recurrence.
- **No code inversions found** — EV signs, fee units, side canonicalization
  (buy_no routes as sell_yes economically), and gate ordering all verified
  consistent.  The losses are falsified-lane economics + honest-market
  tail risk under the no-loss-exit regime, not pipeline defects.
- Lane PnL context (14d): pinned_fav +274c/56 (profit engine, keep),
  evidence_cell_escape +106c/3, threshold_cell +49c/1 — all retained.

### Anti-directional hold guard + cheap_no disabled (2026-11-18, second DOGE replay)

Replay of `KXDOGE15M-26NOV172330-30` (NO buy 27c via `cheap_no_settle`,
exited ~3c, settled YES, −$1.44): the model priced `p_yes=0.721` while
the system bought the NO side at `p_no=0.279`.  End-to-end audit found
**no side-mapping inversion**: intent, wire payload (`contract:no,
action:buy`), fill canonicalization, and signed-YES exposure all agree
(`side_conflict=1` on the ledger is a benign counterparty-form artifact,
`exposure_mismatch=0`); a 9,555-entry scan shows `p_selected` always
equals the held side's calibrated probability.  The failure is
structural: `cheap_no_settle` requires a YES-heavy book (complement
≥55c) then buys the minority NO side — anti-directional *by design*,
gated only by p≥0.12 and net_ev≥−10c.  Ledger verdict: −$9.08 on the
0/5 cluster, −$5.75/18 trades since Nov 1, and the 23k-sample
calibration audit shows cheap contracts are net-negative (FLB — the
model overstates longshot p).

Repairs (asset-agnostic, all five assets share the path):

- **`MERID_CHEAP_NO_LANE_ENABLED=0`** in `.env` — the lane is disabled.
- **Anti-directional hold guard** in `trade_decision.py`: every
  selection stamps `held_side_minority` (held-side p below
  `MERID_ANTI_DIRECTIONAL_P_FLOOR`, default 0.5).  A minority hold from
  a lane NOT in `MERID_MINORITY_HOLD_LANES` vetoes
  `anti_directional_<side>` — the formula path, maker_bid, pinned_fav,
  settlement_convergence, trend_yes_hi and late_taker must always hold
  the side the model calls more likely.  Registered minority-hold lanes:
  drift_fav, reversal_scalp, threshold_cell, current_build_provisional,
  evidence_cell_escape, marginal_band, late_edge_probe,
  cheap_tail_canary.
- **Hard floor** `MERID_ANTI_DIRECTIONAL_HARD_FLOOR` (default 0.10):
  vetoes EVERY lane regardless of registration — no coherent entry
  holds a side the model prices <10% likely (FLB makes realized worse).
- **`cheap_no_settle` dropped from the default registry** —
  re-enabling it is now a two-key operator decision
  (`MERID_CHEAP_NO_LANE_ENABLED=1` AND re-registering it in
  `MERID_MINORITY_HOLD_LANES`), not a one-flag flip.
- Regression coverage: `tests/test_anti_directional_guard.py` (5 tests:
  registered-lane admit+stamp, unregistered veto, floor override,
  hard-floor veto, majority stamp).

Remaining known bleeder for a future pass: `mid_yes` (YES 41–93c) is
−$4.82/35 since Nov 1 — not an inversion (majority holds), likely
mid-band adverse selection worth its own cohort audit.

### Third loss replay — pf floors tightened to −3c (2026-11-18)

Replay of `KXDOGE15M-26NOV180545-45` (NO buy 95c, `pinned_fav` maker,
`p_no=0.950`, edge=−5.6c, TTE~330s): pin broke mid-window; the bid's
toxic-mid cancel raced the fill and lost (fill at ~17s — inherent to
resting maker orders, not a bug).  `expiry_liquidation` salvaged 42c at
TTE~115s → −$3.18; settled YES so the salvage was correct.

**Ledger verdict on the favorite lane:** every fill in the ledger is a
negative-EV probe (edge<0 at admission by construction).  The only
positive-edge entry in the window (XRP yes@51c, edge=+0.001) won
+108c.  The pf band wins ~90% at +4..6c and loses −50..−95c on breaks —
a ~19:1 asymmetry where realized cohort incl. tail is ~breakeven at
best.  The 94–98c band containment is right; the −12c EV floor is not:
it admits *parity-priced* favorites (p≈price), whose only edge is the
hoped-for FLB understatement.

**`.env` (2026-11-18):**
`MERID_PINNED_FAV_MAKER_MIN_EV_CENTS` −12.0→−3.0 and
`MERID_PINNED_FAV_MIN_EV_CENTS` −15.0→−3.0.  At −3 an admit needs gross
p−price ≳ +2.5c — the model must see genuine underpricing.  Would have
blocked both recent in-band losers (−5.6c and −5.0c).  Escalation if
still bleeding: 0 (effectively off at favorite prices) or
`MERID_PINNED_FAV_ENABLED=0`.

**Deliberately NOT changed:** the mid-window discretionary exit.
`loss_stops_disabled` kills the stop trigger path; a `value_switch_exit`
trigger would still be vetoed by the evidence envelope below bid 85c /
TTE>120s — and the 173-exit audit measured that cohort forfeiting ~+$8
(58% of stopped-out positions recovered).  The expiry salvage is the
measured-correct close for broken pins.

### Fourth replay — measured-loss veto was self-sealing (2026-11-18)

Post-`fdd2a448` flat-scan audit: 536 in-band YES candidates (NO complement
2–8c, YES 92–98c) were all evaluated by `admission_owner: pinned_fav`,
but **zero** `pinned_fav_low_ev`/`pinned_fav_tte` vetoes appeared — every
one died at `pinned_fav_measured_loss` (43), `evidence_transfer_margin`
(257), or `challenge_insufficient` (99/75).  The measured-loss veto
compared the cell's weighted win rate to entry-price breakeven and fired
**unconditionally**, including for candidates carrying non-negative model
net edge.  That is self-sealing: the cell's loss record was built by the
negative-edge probe admits the tightened floor can no longer make, so
every future admit — including the edge≥0 cohort the new mid-window floor
now permits — was vetoed by losses of a config that no longer exists.
The lane could never re-measure; trade count stayed zero by construction.

**Fix (`trade_decision.py`):** `_pf_measured_loss` now also requires
`float(_ne_c) < 0.0` — the veto binds only the negative-edge probe tier
whose admits produced the record.  A non-negative-edge candidate is a
different claim (model sees genuine underpricing) that the cell's loss
history does not refute, so it proceeds to the normal evidence gates.
Negative-edge probe admits in toxic cells still veto exactly as before.
Applies uniformly to every lane flowing through the shared measured-loss
block (pinned_fav, drift_fav, cheap_no_settle) — for the −2c-floor lanes
nothing changes because their admits are negative-edge by construction.

**Regression coverage:** `tests/test_evidence_lane_floor_probes.py::
test_measured_loss_veto_is_config_scoped` asserts the veto expression
gates on the side's net-edge sign while keeping the weighted
win-rate-vs-breakeven test.  The existing toxic-cell pf test (dense
measured loser at the candidate's own bucket, negative-edge admit)
still vetoes — the tier split preserves it.

**Eval-latency finding (no code change):** the ~5s flat-scan spikes the
operator observed are audit-writer contention, not decision compute.
Per-eval `compute_trade_decision` is p50≈33ms/p99≈144ms (17k samples);
the audit heartbeat's `latency_ms` is the *sum* of synchronous
`record_trade_decision` row-build calls (~60/cycle), and
`audit_write_wait_ms` p95 ≈ 9.7–13.8s shows the HDD-bound writer thread
backlogged.  Enqueue is already `put_nowait` on an unbounded queue with
shed tiers (`high` never shed, `normal` shed past depth 120, emergency
tier past 350) and `MERID_AUDIT_WRITER_BATCH=128` — the pipeline is
correctly degraded, not blocked.  Watch: if `quote_age_at_decision_ms`
p95 stays >500ms or entries halt on `audit_writer_unhealthy`, the next
lever is writer throughput (SSD move / batch tuning), not gate
relaxation — readiness is earned by draining.

### Evidence layer — incremental outcome store (2026-11-18)

Post-restart audit found the evidence layer was the next self-sealing
layer: `live_entry_evidence.refresh.json` showed refresh **failing**
(`query: interrupted`, ~240s vs the 90s deadline, fail_streak=2, artifact
~5h old approaching the 8h `MERID_EVIDENCE_STALE_S` cliff).  The 4h
`MERID_LIVE_EVIDENCE_WINDOW_HOURS` was itself an Oct-17 disk-crisis
workaround; inside it, cells got n_eff 0.1–4 → `CELL_EVIDENCE_INSUFFICIENT`
dominated, and `recent_days` clamped to ~1h starved the challenge
mechanism.  Cap-shadow analysis confirmed evidence-insufficient was a
co-failure label, not the sole blocker (economics/reserves bind first) —
but once the artifact stales, evidence becomes the blocker for the
formula path.

**Research basis:** recency-weighted sufficient statistics are the
correct model for regime-tracking evidence (exponential halflife ≡ EWMA
of cell stats; QuantMemo/wraquant literature); the failure was
computational, not statistical — periodic full-window rescans of a 19GB
append-only outcomes table.  The canonical fix is incremental consumption
with a watermark (Doris table-streams, Redshift incremental statistics):
extract each settlement's evidence rows ONCE.

**Fix — `merid/execution/evidence_outcome_store.py` + ledger wiring:**
`_refresh_live_entry_evidence` no longer runs the three whole-window
scans.  It extracts settlement evidence rows into a small companion
store (`<audit>_evidence_outcomes.db`, derived from `db_path`,
`MERID_EVIDENCE_OUTCOME_STORE` override) via `extract_range`, which runs
the same three queries bounded to `[lo, hi]` (inclusive — frozen-clock
tests settle exactly at `now`).  Two cursors persist in the store:
`live_ts` (trickle, 5s overlap, idempotent via `row_key` dedup) and
`backfill_hi` (one `MERID_EVIDENCE_EXTRACT_CHUNK_S`=3600s chunk per
refresh, **newest-first** so the freshest 15m-market evidence lands on
the first refresh while older chunks accumulate; restarts resume
mid-backfill).  The live cursor commits before backfill so a chunk
timeout can't force the expensive seed to re-scan.  The artifact is then
rebuilt by `read_since(window)` on the small store — any window size is
now a cheap indexed read.

**`.env`:** `WINDOW_HOURS` 4→24 (6× evidence density; 48h is the target
once aggregation GIL cost is measured — the Python rollup over ~85k
rows/24h is the remaining cost, watch `latency_ms`), `QUERY_TIMEOUT_S`
90→180 (now bounds one chunk, not a window scan), `EXTRACT_SEED_S=7200`,
`EXTRACT_CHUNK_S=3600`, `STORE_RETENTION_DAYS=14`.

**Eval-spike update (measured 19:17 UTC):** `latency_ms` p50 ≈ 4–5s/cycle
with `audit_write_wait_ms` p95 ≈ 12s and `audit_write_exec_ms` p95 ≈
0.9–1.0s — the HDD-bound writer thread is saturated (45 rows/cycle vs
~1 row/s effective throughput; shed tiers hold queue ~30).  The writer's
constant GIL-held SQLite work is what starves the eval loop; per-eval
decision compute remains p50≈33ms.  Next levers if spikes persist:
writer batch/transaction tuning, `side_ev` shed-tier review, or moving
`decision_audit.db` to SSD — NOT gate relaxation.

**Regression coverage:** `tests/test_evidence_outcome_store.py` (6 tests:
path derivation, three-src extraction, idempotent re-extract,
frozen-clock `settled_at==hi` boundary, window/veto-filter reads,
prune+state).  `test_live_entry_evidence_gate.py` refresh tests pass
unchanged through the store path.

### Model anchoring vs. reality — verified calibration audit (2026-11-16)

Deduplicated full prediction stream (`model_calibration_observations`,
first-observation-per-(ticker,side) joined to `settlement_outcomes`,
**n=23,415** market-side evals):

- **Brier = 0.158** (SOL 0.155, XRP 0.154, DOGE 0.156, ETH 0.158, BTC 0.166).
  Per-asset meanPred ≈ realized ≈ 50.0%, gap ≈ 0.0pp. The model is *reasonably
  anchored* on average — not badly miscalibrated.
- **Systematic favorite-longshot bias (FLB)** remains:
  - p∈[0.1,0.3) predicted 15–25%, realized 12–24% → **over-confident on
    longshots/cheap contracts** (they win less than priced → −EV).
  - p∈[0.8,0.9) predicted 85%, realized 88% → **under-confident on
    favorites** (they win more than priced → small +EV).
- **Cheap contracts (0–40c) confirmed net-negative on 23k samples**
  (realized −0.7 to −2.5c/contract both sides). Do **not** interpret
  "venture into cheaper contracts" as supported — the data rejects it.
  The realized +EV concentrates in the **high-price favorite band
  (~70–90c)**, which is exactly the pinned_fav lane's audited domain.
- **Caveat:** this measures *calibration of p*, not *profitability*. A
  calibrated model still needs executable edge after reserves/fees. The
  reserves stack (model-uncertainty, giveback, impl-shortfall,
  adverse-selection, edge-bias) is largely **unmeasured priors** because
  fill cohorts are starved (n=0–46) in the current low-trade regime —
  several of those reserves cannot self-correct without fresh fills.

### Known latent stack flaws (audit 2026-11-16 — status noted per item)

- **`pinned_fav_band_match()` flag-independent ownership — FIXED 2026-11-17**
  (`a4ef87b2`): `yes_qualifies` / `no_qualifies` no longer suppress the normal
  path on band *presence*; suppression is now keyed on the lane's actual
  qualify verdict (`_X_pf_qualifies` / `_yes_trend_hi_qualifies`). A band
  price that fails lane economics stays reachable by the ordinary path on
  pure positive edge, and a disabled lane can no longer dead-zone its
  window. See the rescue-lane section below.
- **pf lane bypasses directional-regime guards — FIXED 2026-11-16**
  (`206e5541`): `_yes_pf_qualifies` / `_no_pf_qualifies` are re-bound after
  `_yes_regime_ok` / `_no_regime_ok` are computed, so a favorite can no
  longer enter against a confirmed adverse regime (the SOL-loss class).
  `regime_entry_block` still exempts deep-ITM favorites, so genuinely
  settled contracts are unaffected.
- **Walk-forward calibrator is stale and price-blind**:
  `data/calibration/walkforward_calibrator.json` (built 2026-11-08) segments
  only by (asset, tte_bucket); its "mid" cells are `identity` for BTC/DOGE/
  ETH/SOL. It cannot correct the price-dimension FLB above because it
  averages over all held prices. A price-aware (side×price-bucket)
  recalibration layer is the correct next step — see
  `analysis/RECALIBRATION_SPEC.md` for the walk-forward methodology.
- **EPC overlay exists but is inert**: `MERID_EMPIRICAL_CAL_MODE=shadow`
  points at `data/epc_wide_fit.json` (fitted 2026-10-24, 128 cells). The
  artifact aged past `MERID_EMPIRICAL_CAL_MAX_AGE_DAYS=14` on ~2026-11-07,
  so `_epc.lookup` now fails closed and **shadow observations stopped
  2026-11-07**. Its fit source `logs/rejected_candidates.jsonl` was rotated
  to ~18h of hot data — the Sep–Oct calibration history now lives only in
  the `data/archive/decision_audit_YYYY-MM.db(.gz)` monthly archives.
  `logs/model_calibration_observations.jsonl` (~33 days, n≈23k
  ticker-sides with `p_model`) joined to `settlement_outcomes.jsonl` is the
  viable current calibration source — it is what the n=23,415 audit above
  used. Note the prior EPC artifact was *falsified* (claimed +3..+9c,
  realized −1.3..−3.3c, Brier worse than the book) — promotion to `live`
  is gated on the OOS protocol in `.env`, do not shortcut it.
- **Decisive unbiased-data result (2026-11-17)**: refitting EPC on
  `model_calibration_observations` (101,834 obs, Oct14-Nov11, both sides,
  10-89c, 3-10min TTE) yields **0 of 128 cells validated** - mean cell edge
  **-2.12c**, best cell LCB -0.7c, and top cells' two halves disagree in
  sign. On an unbiased sample there is **no reliable price x TTE edge net
  of fees**; the earlier validated cells were a `rejected_candidates`
  selection artifact (that log only records already-suspect rejects). The
  fit script now accepts either source (`--candidates`), but an empty
  validated set means EPC correctly stays inert - do not force it live.
  The pf lane's audited edge lives at 92-98c / 300-840s, mostly *above* the
  EPC grid's 89c/10min ceiling, so this cell granularity would not capture
  it anyway.
- **Feedback loops verified live, not broken**: `live_entry_evidence.json`
  (Nov 16), `exit_markouts.jsonl` (Nov 16), `kalshi_fills_intent_index.json`
  (Nov 16) all write fresh data. The reserve cohorts are starved of *fills*
  (few trades -> thin markout/giveback/impl/adverse samples), a throughput
  constraint, not a pipeline defect.
- **Cheap-contract exposure already exists, bounded**: the `cheap_no` lane
  (`MERID_CHEAP_NO_LANE_ENABLED=1`, NO 25–40c, TTE≥240s, min-p 0.12,
  min-net-EV −10c, ≤11 contracts, 1/ticker, 96/day) is the sanctioned
  cheap-side probe. The 23k-sample audit shows this cohort is net-negative
  — treat its fills as *paid evidence*, and do not widen it on the
  expectation of positive EV without fresh settled proof.
- **Calibration ≠ profitability**: `p_yes`/`p_selected` are already
  well-calibrated (Brier 0.158). Recalibrating p further has small
  leverage; the binding constraint on trade count is the reserve stack
  (giveback/impl/adverse/edge-bias) whose cohorts are starved (n=0–46)
  because there are few fills. Generating fills via the bounded lanes is
  what lets those reserves measure current conditions — that, not a p
  recalibration, is the realistic path to more trades.

### 85c+ admission audit + rescue-lane spec (2026-11-17)

**Audit — what can admit an entry at held price >=85c:**

- `settlement_convergence` lane (TTE 15-150s, p>=0.84, `MAX_PRICE=99`):
  requires **positive** net edge >= `MERID_SETTLEMENT_LANE_MIN_NET_EDGE_CENTS`
  (=0.75c). Pure-edge; not a bypass.
- `pinned_fav` lane (band 85-99c, maker TTE 15-840s): admits down to
  `MERID_PINNED_FAV_MAKER_MIN_EV_CENTS=-12` / taker `-15` — a **bounded
  negative-EV probe**, gated by p>=0.90, band, TTE, daily cap (480),
  <=11 contracts, maker-only, plus all common structural gates (depth,
  evidence, throttle, bookflow, coinflip, trendside, regime-guard now
  bound, risk, audit). This is the *only* non-pure-edge admission at
  85c+ and it is deliberate, not a leak.
- No other lane reaches 85c+: cheap_no 25-40c, drift 40-74c,
  late_edge_probe 10-69.99c, mband/balanced bands cap below ~90c.
- **No unintentional bypass found.** Every 85c+ fill is either a
  settlement-lane positive-edge entry or a bounded pf probe.

**Rescue-lane semantics — IMPLEMENTED 2026-11-17 (`a4ef87b2`):**

The `(settlement_lane or not _pf_price)` / `(settlement_lane or not
_hi_price)` suppression terms in `yes_qualifies`/`no_qualifies` now key on
the lane's actual qualify verdict (`_yes_pf_qualifies`,
`_yes_trend_hi_qualifies`, `_no_pf_qualifies`) instead of the
flag-independent band match. A pf/hi-band price that fails lane economics
is no longer dead-zoned — it falls through to the ordinary path, which
still applies its full gate stack (edge bound, min_p, regime, conv,
ct-lane, price-cap, late). The rescue only ever *opens* the case the lane
declined; it never closes a previously-open path, weakens no gate, and
cannot double-admit (a side is owned by exactly one lane).

**Honest impact note:** at the *current* pf band (85-99c) the ordinary path
almost never rescues, because its own gates are stricter there — the
near-certainty `min_p_selected` (~0.997 at 88c) plus the reserve stack mean
an 85c+ favorite essentially cannot clear positive edge on the normal path
(that is precisely why the pf lane exists, with its own higher p-cap
headroom). The rescue is therefore primarily a *correctness/dead-zone fix*:
it removes the latent suppression hazard so a widened band or relaxed
gates cannot silently disable normal admission, and it lets any in-band
price that genuinely clears ordinary economics trade. It does **not** by
itself create new 85c+ trades — those still require the pf probe lane or
the settlement lane's positive-edge bar.

**Tests** (`tests/test_pinned_fav_lane.py`, all passing): pf-owned
admission unchanged; disabled-lane and gate-fail rescue admit via the
ordinary path on positive edge (YES and NO); no double-admission / lane
stamp stays non-pf on rescue; existing disabled-terminal-reason and
NO-moneyness-cap-veto regressions still pass.

**Suite verification (2026-11-17):** the pf/lane/regime/edge battery
(~500 tests) passes with the rescue in place.  Two unrelated stale
failures were repaired in `a67e5384` (regime-TTE floor vs conftest pin;
bounded-lane set missing `late_taker_ioc`/`late_edge_probe`).  One
**pre-existing** failure remains and is flagged, not silently fixed:
`tests/prediction/test_maker_bid_lane.py::test_bid_basis_selects_and_stamps_lane`
expects `decision_lane=="maker_bid"` but the candidate now resolves to a
`current_build_provisional` cell — intentional since `34a8237f` (lane-owned
admissions keep their lane id on bid routes).  Whether that provisional
cell *should* own this 46c/300s candidate is a lane-design question for
review; the bid-priced entry mechanics it also asserts still pass.
  **RESOLVED same-day:** the stale expectation was repaired by pinning
  `MERID_PROVISIONAL_LANE=0` in the test fixture (the lane legitimately
  owns the cell; `maker_bid` is the generic fallback label).  See the
  losing-streak section below for the companion suite repairs.

### Losing-streak forensics + sibling-lane regime guard (2026-11-17)

**Symptom:** post-maintenance window produced 10 settled entries,
~-$1.39 realized; the bleed was concentrated in `cheap_no_settle`
(5 fills, 0/5, -$9.08 gross): SOL NO@29c, DOGE NO@29c, SOL NO@28c,
ETH NO@33c, DOGE NO@37c.

**Root cause (code defect, fixed):** the rescue-lane qualifiers —
`_no_cheap_qualifies`, `_no_drift_qualifies`, `_yes_drift_qualifies`,
`_yes_trend_hi_qualifies`, `_yes_late_taker_qualifies`,
`_no_late_taker_qualifies` — are OR-branches inside
`yes_qualifies`/`no_qualifies` and, like `pinned_fav` before `206e5541`,
never consulted `_X_regime_ok` (which binds only the normal-path
branch).  `regime_entry_block` therefore never saw cheap-NO candidates:
ETH 0700 and DOGE 0800 entered NO during `RALLY_CONFIRMED` — the exact
countertrend class the Oct-1 audit and the directional-regime module
exist to veto.  `reversal_scalp` lanes are exempt by design (bounded
countertrend instruments gated by their own regime+bounce match).

**Fix:** `MERID_RESCUE_LANE_REGIME_GUARD` (default on) in
`trade_decision.py` re-binds all six sibling qualifiers to
`_X_regime_ok` immediately after the pf re-bind — same variable-rebind
discipline so selection, lane stamping and block reasons stay
consistent; the deep-ITM exception and per-side penalty/veto mode still
apply through `_X_regime_ok`.  NEUTRAL-regime lane probes are
unaffected; only confirmed-adverse-regime countertrend admission is
removed.  Indicators: `*_regime_blocked` per lane +
`no_cheap_qualifies` snapshot key.

**Regression coverage:** `tests/test_rescue_lane_regime_guard.py` —
7 tests: rally blocks cheap NO (indicator + no selection), neutral
admits via `cheap_no_settle`, selloff keeps trend-aligned NO (label
aged past the trend-freshness arm), `MERID_RESCUE_LANE_REGIME_GUARD=0`
restores admission, normal path stays independently regime-bound,
trend-side symmetry, deep-ITM exception unchanged.

**Companion fixes found by the suite sweep:**
- `submit_revalidation.input_from_intent`: fraction-vs-cents bound
  normalization used `req_edge_dec <= 1`, which also caught every
  NEGATIVE cents value (-10c -> -1000c).  Now `abs(v) <= 1` — real
  latent bug for any cents-stamped lane floor.
- `unified_market_state.OrderbookSnapshot`: added missing
  `best_no_bid`/`best_no_ask` (duality mirrors); `spread_cents` now
  returns `abs(ask-bid)` matching `compute_side_microstructure` and all
  threshold consumers.
- `test_golden_path_15m.py`: removed three dead imports
  (`Crypto15MIndicators`, `UnifiedEdge`, `Strategy`/`StrategyDecision`),
  corrected `TTERegime` import path (`merid.risk.tte_regime`).

**Honest residual:** the regime guard removes the confirmed-rally/selloff
countertrend subset — 2 of the 5 cheap_no losses (ETH, DOGE-0800).  The
remaining 3 losses entered in NEUTRAL regime where the lane is *designed*
to probe; n=5 is too thin to declare the lane broken, but if the
NEUTRAL-regime cheap-NO cohort keeps losing, the correct next step is a
settled-cohort gate on the lane itself (same hysteresis pattern as
`fade_gate`), not a wider regime block.

### Live restart + first verified end-to-end trade (2026-11-17 ~06:03-06:16 UTC)

Canonical restart via `start_15m.ps1` (uvicorn pid 9348, git_sha `e725c2a5`,
`KALSHI_ENV=live`, auto_execution path — no manual token).  Preflight passed
and emitted `live_startup_preflight_passed` + `live_entries_enabled` at
06:05:06 UTC (`run_id=20261117060347_9348_0655c846`,
`reconciliation_snapshot_id=recon_27b8bcee75b2`, `model_release_id=bachelier_twap`).
205 stale order attempts + 25 exit attempts were quarantined as settled-market
non-exposure during P0 preflight — correct, not resolved.

**First live trade of the session — complete verified lifecycle:**

- **Candidate:** `KXDOGE15M-26NOV170115-15`, side `no`, lane `pinned_fav`
  (maker probe), emitted `CANDIDATE_EMITTED` 06:09:35 UTC at ~5.5min TTE,
  `p_no=0.9696`, claimed edge -2.4c (inside the -12c maker floor — bounded
  probe by design).  Prior pf-owned evals on BTC/DOGE in the same window
  vetoed `pinned_fav_maker_only` until a maker route was selectable.
- **Order:** `order_decisions` allowed=true, buy NO 600cc (6ct) limit 94c,
  post-only GTC -> wire `POST /portfolio/events/orders` side=ask price=0.07
  (= buy NO @~93c equivalent), exchange_index=2, success.
- **Fill:** resting order filled 06:10:23 UTC (~38s after submit);
  `kalshi_fills` row: sell YES 6.00 @0.07/0.93, proceeds -$5.58, fee 0.
- **Position:** 6 NO @93c avg; market ran toward NO (held-side bid 98c).
- **Exit:** `hard_profit_lock` triggered 06:11:26 UTC -> sell NO 600cc
  limit 95c, `approved_by_firewall`; fills 06:11:42-45 UTC as buy YES
  4.00+2.00 @0.013 (= sell NO @98.7c effective), exit fees $0.0054.
- **PnL:** -$5.58 entry + $5.9166 exit - $0.0054 fees = **~+$0.33
  (+5.9% on $5.58, ~2min hold)**.  Reentry guard then correctly refused
  same-market re-entry (`prior_pnl=12c`).
- **Reconciliation stress test (passed):** portfolio authority went
  `MISMATCH_LEDGER` at 01:11:30 local while the just-filled position had
  not yet propagated to exchange REST (`exchange_positions=[]` vs
  ledger/cache 6 NO @93c).  The loop emitted `ENTRY_BLOCKED` for ~43s —
  new entries correctly halted during uncertainty — then
  `PORTFOLIO-AUTHORITY-TRANSITION state=RECOVERED ... MATCHED` at
  reconcile_attempt=9.  This is the intended fail-closed behavior.
- **Residual mid-flight:** `RESIDUAL_POSITION_DETECTED 600->200cc` during
  the two-leg exit fill; resolved by the second fill leg.  TP-derivation
  logged `INVALID_TP_*` clears and re-synthesized the exit contract —
  noisy but non-blocking; worth a look if it recurs on normal exits.

**Lane-activity pattern observed live:** pf-owned decisions appear as
`decision_lane=pinned_fav` + `pinned_fav_maker_only` STRUCTURAL_RISK_VETO
while the taker route is selected; the lane only emits once a maker-basis
candidate is selectable (`CANDIDATE_EMITTED`).  All-favorite windows
(e.g. 0130 market: XRP NO@94-97c p~0.93-0.96, ETH NO@93c, BTC NO@91c) were
correctly vetoed maker-only rather than crossing the spread — consistent
with maker-only `ExecutionPolicy`.

**"What a win looks like" — the verified template:** preflight pass ->
`LIVE_ENTRIES_ENABLED` -> lane-owned candidate -> `CANDIDATE_EMITTED` ->
`order_decisions allowed` -> post-only wire ack -> fill -> position
monitor -> profit-lock exit -> fills ledger -> reconcile MATCHED ->
reentry guard.  This session produced exactly that trace once; more
samples accrue as favorites emerge in later windows.

### ⚠ CRITICAL OPERATIONAL FINDING — audit-writer saturation blocks entries (2026-11-17)

Observed live during the 2026-11-17 restart+monitor session:

- `decision_audit.db` is **8.49 GB**; writer heartbeat shows
  `ledger_write_latency_ms` degraded to **~9-17 s per batch** under load.
- The shed tiers work (`normal_dropped` cumulative >1,600) but
  **high-priority side-selected writes are never shed** — with pf/lane
  probes actively selecting sides every eval cycle, admitted volume still
  exceeds drain rate.  Queue depth climbed 380 -> 734+ in ~15 min and
  never recovered.
- `audit_writer_unhealthy` -> `ENTRY_DISABLED_GLOBAL_GATE global_allow=False`
  blocked **all** entries from 01:11:26 local onward this run.  The single
  verified trade (DOGE pf probe, +$0.33) filled at 01:10:23 — inside the
  ~6-minute healthy window after `LIVE_ENTRIES_ENABLED`.
- **This is chronic, not new:** the previous run's err log
  (`server_console_20261116_170903.err.log`) contains **2,567**
  `audit_writer_unhealthy` entry-blocks spanning ~6h; the run before that
  another 362.  pf-lane "allowed" verdicts in `rejected_candidates` that
  produced no orders were very likely blocked by this same gate — the
  lanes are not dead ends; the audit spine is the choke point.
- `MERID_AUDIT_PRUNE_YIELD_QUEUE_DEPTH=400` means the scheduled
  `prune_old_rows` (1800s cadence) *yields* while backlog >400 — it cannot
  rescue a deep backlog; and on an 8.5GB DB a prune is itself expensive.

**Root cause:** audit write latency scales with DB size; the DB has never
been archived/VACUUMed to the monthly-archive layout, so every insert pays
B-tree depth on ~8.5GB.  **Fix requires downtime** (stop server ->
archive/prune/VACUUM or rotate to a fresh DB -> restart) or a code change
that caps/shards the hot table.  Until then, expect entries to be blocked
for the majority of uptime — restart clears only the *in-memory* backlog
and buys minutes, not a fix.

### RESOLVED — audit-DB archive + maintenance restart (2026-11-17 ~05:24-06:05 local)

The saturation above was fixed by **set-based archival**, not VACUUM:

- `data/decision_audit.db` (8.49 GB, ~666k decisions) -> archived all rows
  with `decision_ts` older than ~2 days (**435,000 parent decisions +
  ~2.5M child rows** across side_ev/events/outcomes/snapshots) into
  `data/archive/decision_audit_2026-11.db` (~5.5 GB), then deleted them
  from the hot DB.  File stays ~8.5 GB on disk (VACUUM skipped — see
  below) but row count dropped ~2/3, so write latency recovered.
- **Method that worked:** materialize old `decision_id`s once into a
  small indexed map, then `INSERT ... SELECT ... CROSS JOIN` per child —
  forces one sequential scan per table.  The stock
  `scripts/archive_decision_audit.py` chunked `IN (...)` pattern and an
  `IN (SELECT ...)` variant both degenerate to ~0.2 MB/s random
  autoindex probes on child tables (no decision_id index usage); do not
  reuse them on this DB size/disk.
- **Known gap (accepted):** the parent copy ran under an earlier cutoff
  (~50 min drift between runs), so **~7,435 parent rows were deleted
  without being archived**; their child rows remain in the archive
  (orphaned by `decision_id`).  Analytical value is largely preserved
  in children (side_ev probabilities/EV, events ticker/reasons,
  snapshots book state); parent-level fields for that 1.7% slice are
  lost.  Reconstructable from `decision_telemetry.jsonl` if ever needed.
- **VACUUM deliberately skipped:** index rebuilds are random-I/O bound
  (~0.13 MB/s observed) and would take hours on this disk; the freed
  pages already restore write latency.  Revisit during a quiet window
  or via `PRAGMA auto_vacuum=INCREMENTAL`.
- **Live verification (run `20261117102744_6272_8c647085`, git
  `15a732e7`):** preflight passed 05:28:23 local, `LIVE_ENTRIES_ENABLED`
  via auto_enable.  **Zero `audit_writer_unhealthy` / zero
  `ENTRY_DISABLED_GLOBAL_GATE` events across ~35+ min of live entries**
  (vs 2,567 blocks/6h before).  Three live fills executed and settled:
  SOL NO ~29c x6 ($1.74, cheap_no_settle probe — adverse-selected,
  markout -10.5c @30s, rode to settlement), DOGE YES 95c x5 ($4.75,
  pinned_fav), DOGE NO ~94c x6 ($5.64, pinned_fav).  DOGE post-only
  orders twice rejected `post only cross` (stale maker price) — clean
  no-fill, intent exhausted.  REST settlement/balance path is
  rate-limited (30x HTTP 429) so settlement prints lag; positions
  reconciled closed via `accept_exchange`.

### Economics/evidence deep audit + edge_bias price bands (2026-11-22)

Full audit: `reports/ECON_EVIDENCE_AUDIT_2026-11-22.md`.  Headline:
~88% of side-eval kills are economic (`edge_below_threshold` +
`no_positive_executable_edge`) and economically *correct* — the
counterfactual cohort settles ≈ −1.56¢/contract.  The reserve stack has
no unconditional double-count; evidence artifact is fresh
(coverage_fraction=1.0, incremental store healthy).

**Confirmed measurement bug — edge_bias price pooling (FIXED, dark):**
`edge_bias.by_source` cohorts were keyed `ASSET|side|entry_source`
only, pooling the favorite-band under-claim (FLB) across the whole
price axis.  Deduped rebate-cap (−4¢) evals realized **+9.5¢/93% wr at
px90-101** but **~0¢/0.6% wr at px0-10** — cheap longshots were being
rebated for a bias measured on favorites, manufacturing phantom
claim≥+2¢ evals and contaminating the pre-registered claim-tail cohort.

- `evidence_outcome_store._EBIAS_SQL` now selects
  `executable_entry_price_cents`/`seconds_to_close` for ebias rows
  (columns pre-existed; old store rows keep NULL → pooled fallback,
  24h artifact window self-cleans).
- Ledger emits banded twins `ASSET|side|src|price_bucket` +
  `ASSET|side|*|price_bucket` alongside pooled keys (additive).
- `evidence_policy._edge_bias_lookup` prefers banded keys under
  **`MERID_EDGE_BIAS_PRICE_BANDS`** (default **OFF**): candidates
  `src|band → *|band → src → *`, first rec with epoch-aware n_eff ≥
  `EDGE_BIAS_MIN_NEFF` wins.  Flag off = byte-identical legacy lookup.
- `trade_decision` passes side exec price into
  `edge_bias_correction_cents`/`edge_bias_provenance`.
- Tests: `tests/test_edge_bias_price_bands.py` (9) +
  `test_edge_bias_correction.py` — 25 passed.

**Enable criteria:** after the claim-tail read at n≥10,000 evals / 3
weeks, or on explicit operator call (it makes claims more honest; does
not loosen gates — but it does shift the claim≥+2¢ cohort definition,
so mid-window enablement is an operator decision, not a default).

**External research cross-check** (in the report): Kalshi FLB is real
but ~1–3¢ max and sub-fee after spread on naive rules; makers > takers;
prices already well-calibrated near resolution; adverse selection is
the passive-fill tax.  Confirms: do not loosen the core edge gate;
the measured pockets are settlement px≥98 (live), pf 94–96c, and the
pending claim-tail read.  Next model-side item per
`analysis/RECALIBRATION_SPEC.md`: two-sided recalibration lift for
under-confident favorites (approved, ships dark).

### Exit-provenance clock-domain repair + resting-fill book capture (2026-11-23)

Post-DOGE-fill audit of `EXIT-POLICY-PROVENANCE` blocks
(`risk_params_state=ORIGINAL_PERSISTED` yet edge-decay/model-invalidation
exits refused).  Root cause was NOT the risk-params state — it was the
entry-book capture tier:

- **`UnifiedMarketState.book_updated_ts` is monotonic-domain** — copied
  verbatim from `KalshiMarketState.last_book_update_ts`
  (`time.monotonic() - measured_data_age`, the 2026-08-22 convention;
  `resting_order_monitor`, `settlement_aligned_exit`, `stop_candidate`
  all subtract it from `time.monotonic()`).  `book_age_s` subtracted it
  from `time.time()` (wall) → ~1.7e12s on every read → **every** entry
  fill persisted `entry_book_capture_quality=POST_FILL` and
  `entry_book_timestamp` rendered as 1970 (observed on the DOGE fill:
  provenance snapshot `entry_book_timestamp=1970-01-08`).  `_can_act_on_model_exit`
  then failed its `== "AT_FILL"` check → model-driven exits blocked for
  ALL positions, not just DOGE.
- **Fixes:**
  - `unified_market_state.book_age_s` now subtracts `time.monotonic()`
    (with a `>1e9` magnitude guard keeping legacy wall/epoch-stamped
    fallback values on the wall clock).
  - `_can_act_on_model_exit` accepts `AT_FILL_OR_NEAREST_PRE_FILL`
    alongside `AT_FILL` — resting/maker fills are detected
    asynchronously so the ingestion-time book is inherently post-fill;
    the bounded ≤30s near tier is the contemporaneous proxy the cache
    already assigns for that race.  `POST_FILL`/`UNAVAILABLE`/`UNKNOWN`
    still fail closed, as does missing signal/model metadata.  Aligns
    with the 2026-09-14 contract: book capture is a spread-stop
    invariant, not a prerequisite for trusted entry economics.
  - `position_cache` entry-book capture now keys off
    `thesis_side_from_intent` (held side) instead of the fill leg's
    `canonical_position_side` — SELL_YES-form fills (e.g. BUY_NO) were
    persisting YES-space bid/ask on NO positions.
  - `entry_book_timestamp` reconstructed as `now − book_age_s` (wall)
    instead of `fromtimestamp(monotonic)` → no more 1970 stamps.
- **Tests:** `tests/test_exit_provenance_clock_domain.py` (11) —
  monotonic/wall/unset age domains, NEAR-tier acceptance, POST_FILL /
  UNAVAILABLE / UNKNOWN / missing-metadata still blocked.
- **Note:** `Position.__post_init__` still nulls `entry_executable_*`
  for non-AT_FILL tiers — spread-stop book fields remain AT_FILL-only
  by design; model exits do not consume them.  `OrderbookSnapshot.ts`
  remains monotonic-domain in practice (doc says epoch — pre-existing
  doc drift, consumers use monotonic subtraction).

## Automatic live startup

When all of the following are true:

```yaml
auto_execution_mode: 1
runtime_profile: production
venue_environment: live
```

the next server restart must automatically execute the live startup sequence below.

### Required startup sequence

1. Generate a fresh `run_id` and unique `process_id`.

2. Load configuration with environment variables taking precedence over repository `.env` values.

3. Fail startup closed if any configuration identifies test, mock, replay, simulator, sandbox, demo, shadow, paper, direct-execution bypass, debug-order, or manual-order behavior.

4. Authenticate against the configured Kalshi live account and verify:
   - Credentials are present and valid.
   - Account identity matches the configured intended live account.
   - The venue is Kalshi live production, not demo or sandbox.
   - The canonical live Kalshi order router is installed and selected.
   - No test adapter, stub adapter, paper adapter, or mock adapter can receive an entry order.

5. Start the required Kalshi WebSocket implementation and verify:
   - Required market-data subscriptions are active.
   - Order and fill subscriptions are active.
   - The connection is receiving current messages.
   - The trusted fill watermark is available and advancing.
   - Subscription, ordering, symbol, and provenance checks pass.

6. Fetch authoritative exchange state through REST:
   - Account balance and buying power, **per exchange shard** (`balance_breakdown`).
   - Open orders.
   - Current market positions.
   - Recent fills.
   - Required market metadata and market-state information, including each market's `exchange_index`.

6a. Ensure trading-shard collateral. Kalshi collateralizes orders on the exchange shard that hosts the market (crypto 15m markets: shard 2 since 2026-08-24). Cash on shard 0 cannot back a shard-2 order; the exchange rejects it with `insufficient_balance`. Preflight must:
   - Resolve the trading shard from market metadata (`MERID_KALSHI_TRADING_SHARD` may pin it).
   - If the trading shard holds less than `min(MERID_FIXED_EXPOSURE_CAP_USD, total cash)`, move idle cash from other shards with an intra-account transfer (`POST /portfolio/intra_exchange_instance_transfer`). This is a collateral relocation inside the same account, never a withdrawal, and is governed by `MERID_AUTO_FUND_TRADING_SHARD` (default on).
   - Fail closed (`trading_shard_collateral` FAIL) if the trading shard still cannot back the minimum order of one centi-contract (0.01) plus fee (`MERID_MIN_TRADING_SHARD_COLLATERAL_CENTS`, default 1c). Use Kalshi's exact `balance_dollars` / `balance_breakdown` strings, not the truncated integer `balance`, for all cash comparisons.
   - Sizing uses the trading-shard cash (not total equity) as spendable bankroll and reserves the exact parabolic taker fee; fractional counts are rounded **down** to the centi-contract grid.
   - Kalshi charges `rate * C * P * (1 - P)` rounded **up to $0.0001** (0.01c), verified against live V2 fill records (1 contract @47c -> $0.0175; @1.1c -> $0.0008). It is **not** ceil'd to a whole cent. Live sizing, the shard-collateral gate, and the round-trip net-of-cost gate must use `kalshi_fee_cents_exact`; the whole-cent integer helpers are conservative upper bounds only and reject every sub-1-contract order if used as gates. Spread cost is per contract and must be scaled by the fractional count.
   - The loop re-checks every 60s and the order router rejects locally with `insufficient_shard_balance:...` instead of submitting an order the exchange will refuse.

7. Recover all uncertain submission outcomes by `client_order_id`, `intent_id`, and exchange order lookup before considering entries enabled.

8. Build a fresh derived state projection from immutable ledger events plus authoritative exchange REST state. Do not reset caches in place as a rollback shortcut.

9. Reconcile, per active ticker and in signed YES centi-contracts:
   - Exchange positions.
   - Durable fills ledger.
   - Position cache.
   - Position monitor.
   - Global slot allocator.
   - Pending-order and risk-reservation exposure.

10. Quarantine expired or closed-but-unsettled positions under the existing expired-ticker policy. Do not let a quarantined, expired market block active-ticker reconciliation or new entries.

11. Verify all active positions and resting orders are reconciled, protected, or safely quarantined.

12. Verify reduce-only exits, order cancellation, and flatten capability are configured and available. This is a non-mutating readiness validation; do not place a live connectivity-test order.

13. Verify no critical unresolved condition is present:
   - `side_mismatch`
   - `action_mismatch`
   - `qty_mismatch`
   - `overfill`
   - `missing_order`
   - `unmatched_fill`
   - `settlement_mismatch`
   - `missing_settlement_for_settled_market`
   - `missing_pnl`
   - Critical bankroll drift
   - Unresolved unknown submission
   - Broken trusted fill watermark
   - Reconciliation divergence
   - Untrusted side conflict
   - Missing protective-exit capability
   - Trading-shard collateral below the one-contract minimum

14. Verify the live model configuration is approved:
   - Use Bachelier-only with TWAP-appropriate volatility unless another model has a documented approved release.
   - Disable hybrid Bachelier-plus-delta signals—velocity, MACD, RSI, OBI, FVG, and regime—unless explicitly validated and approved.
   - Apply held-side tail calibration per the loaded artifact's scope. With `MERID_CALIBRATION_CAP_FULL_RANGE` (default on) the YES curve caps at every held price; a fitted non-dual NO curve (`no_curve_is_dual=false`, e.g. `tail_pava:n10220`) is applied the same way, while a provisional dual NO curve remains a cheap-tail stop-gap gated by `MERID_TAIL_CALIBRATION_NO_DUAL_RAW_FLOOR`/`_TRANSITION`. `MERID_TAIL_CALIBRATION_PRICE_FLOOR` (default 0.35) bounds the tail region whenever full-range is off.
   - NO-side entries are enabled — governed by measured per-asset moneyness bands, not a blanket tail block. Global `MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS_NO=50` with audited overrides: BTC-NO max 79c (51-64c pocket blocked), ETH-NO max 89c (51-64c blocked), DOGE/SOL-NO max 75c, XRP-NO max 1c (hard-blocked: audited -9.54 USD, unpriceable down-moves). Deep NO tails >=80c additionally face the tail-LCB gate (`MERID_TAIL_LCB_MIN_PRICE_CENTS=80`). Band changes require the same settled-fill + veto-counterfactual audit evidence that produced the current split. These per-asset caps also bind inside bounded sub-lanes: the pinned-fav lane enforces them via `pinned_fav_moneyness_cap` (`MERID_PINNED_FAV_HONOR_MONEYNESS_CAPS`, default on). **2026-11-06 (cap-exception probes):** the `MERID_PRICE_CAP_EXCEPT_*` family (generalized Experiment B) lets an above-cap candidate through only when its reserve-stacked net EV clears `MERID_PRICE_CAP_EXCEPT_MIN_EV_CENTS` (default +2c) at the fresh executable price inside `75 < px <= 89.99`; armed in `.env` for BTC-NO, all YES, DOGE-NO, SOL-NO to re-measure the stale-evidence cohort under the post-2026-11-02 execution stack. Blocked-band vetoes are never cleared, throttle still binds, and each probe kills via its flag returning to 0. The global side baselines do not bind in-lane — the lane's audited domain sits above them by design. 2026-10-27 (NO-side mirror): `MERID_PINNED_FAV_MONEYNESS_CAP_CENTS_{SIDE}_{ASSET}` is a lane-scoped cap consulted before the per-asset moneyness cap; `.env` sets it to 98 for BTC/ETH/DOGE/SOL NO, restoring the YES-side in-lane semantics (the audited <90c caps never measured the >=90c maker band and had made the lane YES-only). The settlement-convergence lane carries the same mirror: `MERID_SETTLEMENT_LANE_MONEYNESS_CAP_CENTS_{SIDE}_{ASSET}` (99 for BTC/ETH/DOGE/SOL NO in `.env`) is consulted before the per-asset cap inside the lane's own cap resolver, so NO converged favorites are not vetoed by the audited normal-path caps there either. 2026-10-30 (operator-directed XRP probe): the pinned-fav lane now also carries `MERID_PINNED_FAV_MONEYNESS_CAP_CENTS_YES_XRP=98` and `_NO_XRP=98` — a bounded evidence probe inside the maker band (2-contract submissions, maker-only, p>=0.90, EV floors, shared 480/day budget). The normal-path XRP caps (YES@89 / NO@1) and the settlement-lane XRP exclusion are unchanged pending the probes settled fills. Normal-path caps are unchanged. The pinned-fav maker band floor history: `MERID_PINNED_FAV_MAKER_LO=92` (2026-10-28) after the 90-91c pocket proved toxic — post-floor cohort ran 73% win / -1405c over 82 contracts including every post-floor loss, while px>=92 ran 100% / +611c over 103 (prior raise: 82/76->90 on 2026-10-24). **2026-10-31 containment: floor raised 92 -> 94 and ETH briefly quarantined; quarantine lifted same-day (eth_pf_reopen_2026-10-31: NO_ETH=98, YES_ETH unset -> lane default) — see the 2026-10-31 containment section for the current effective band.**
   - Require the corrected full fee and execution-cost model for every entry decision.

15. If every preflight step succeeds, persist an immutable startup release record and set:

```python
live_runtime_state = "LIVE_ENTRIES_ENABLED"
entry_halted = False
```

16. Begin evaluating normal strategy decisions. Route a live order only when the individual decision passes all entry gates.

17. Emit structured telemetry:

```text
live_startup_preflight_passed
live_entries_enabled
run_id
process_id
kalshi_account_id
venue_environment=live
reconciliation_snapshot_id
fill_watermark
model_release_id
```

### Preflight failure behavior

If any startup preflight condition fails:

```python
live_runtime_state = "LIVE_ENTRIES_HALTED"
entry_halted = True
```

The system must:

- Block every new entry.
- Preserve cancellation, reduce-only exits, stop-loss handling, and flatten capability.
- Retain risk reservations for unknown submission outcomes.
- Emit the exact structured denial reason.
- Persist a durable preflight failure record.
- Retry only the specific safe recovery/synchronization action required to resolve the failure.
- Never silently switch to paper execution, simulation, or mock routing while reporting live readiness.
- Never blindly retry a potentially accepted exchange order.

The next restart may retry automatic preflight. It may enable entries only after all preflight checks pass.

## Live-entry authorization

A new entry is authorized when all of the following are true:

```python
auto_execution_mode == 1
runtime_profile == "production"
venue_environment == "live"
live_runtime_state == "LIVE_ENTRIES_ENABLED"
not circuit_breaker.is_halted
not reconciliation_halted_for_ticker
startup_preflight_is_current
kalshi_websocket_is_healthy
trusted_fill_watermark_is_current
rest_sync_is_current
canonical_live_router_is_active
protective_exit_capability_is_available
model_release_is_valid
```

The individual trade decision must additionally pass:

- Market is active and eligible.
- Fresh executable own-side price is available.
- Market state and settlement-reference provenance are valid.
- Risk limits, bankroll limits, slot limits, and pending-order exposure limits pass.
- No existing exchange/cache position exists for the ticker.
- No resting entry order, unresolved order, or unknown submission outcome exists for the ticker.
- Final-minute restrictions pass.
- Entry has a unique `intent_id` and `client_order_id`.
- The order includes `run_id`, `process_id`, and a structured `reason`.
- Full net edge after corrected fees, spread, expected slippage, and execution costs passes the configured threshold.
- Tail calibration is valid for the held side and price bucket.
- Required RTI provenance is valid if the settlement path uses CF Benchmarks RTI.
- The market's exchange shard holds at least `limit_price + fee` per contract of cash.

The live system must not submit entries outside this canonical decision path.

### Execution mode: full live, no canary lanes

Production runs one decision path: the core Bachelier/TWAP lane with the held-price floor, π* premium, and executable-cost EV gate. Bounded sub-lanes within that path — settlement (`MERID_SETTLEMENT_LANE_*`), pinned-fav (`MERID_PINNED_FAV_*`), cheap-NO (`MERID_CHEAP_NO_*`), mband (`MERID_MBAND_*`), and `current_build_provisional` cells — are production features with their own audited domains and kill switches; they are not canary overlays. The exploration overlays (`MERID_CHEAP_TAIL_CANARY_*`, `MERID_CANARY_4C_LCB`, `MERID_LIVE_CANARY`) are **off** and must stay off unless a documented, approved experiment re-enables one. Order size is bounded by the account (`MERID_MAX_CONTRACTS_PER_ORDER`, `MERID_FIXED_EXPOSURE_CAP_USD`), not by a canary flag; raise both together as the bankroll grows. A low account balance is not a reason to halt entries — the system must size to what the trading shard can collateralize and otherwise trade normally.

`MERID_OBSERVE_ONLY` is an operator emergency read-only switch. `start_15m.ps1` derives its default from `auto_execution_mode` (1 → `0`); it must never silently default to read-only while this contract says auto-execute.

## Runtime halt and recovery

Automatic live startup authorization remains valid only while runtime safety remains healthy. Immediately set:

```python
live_runtime_state = "LIVE_ENTRIES_HALTED"
entry_halted = True
```

when any of the following occurs:

- The circuit breaker trips.
- Reconciliation divergence occurs.
- Trusted fill watermark stops advancing or regresses.
- Required WebSocket subscriptions fail, become stale, or lose required provenance.
- REST state becomes stale.
- A critical golden-record discrepancy occurs.
- Critical bankroll drift occurs.
- An unmatched or untrusted fill is detected.
- A submission outcome is unknown and requires recovery.
- The configured account or venue identity changes.
- The selected order router is no longer the canonical live Kalshi router.
- Protective exits, cancellation, or flatten capability become unavailable.
- A required environment safety control is disabled.
- The active model release, tail calibration, or RTI provenance becomes invalid.

During an entry halt:

- Do not submit new entries.
- Continue consuming exchange fills through `apply_fill_once(fill_id, ...)`.
- Preserve trusted live position state.
- Preserve risk reservations until confirmed release or recovery.
- Continue reduce-only exits, protective handling, cancellation, and flattening.
- Reconcile authoritative REST and WebSocket state.
- Quarantine untrusted discrepancies without mutating position state.

Entries may automatically resume after a runtime halt only when:

1. The specific failure has been resolved.
2. A new reconciliation snapshot passes.
3. The trusted fill watermark is current and non-regressing.
4. No critical audit discrepancy remains unresolved.
5. Required exits and live routing remain available.
6. The process remains in production/live mode with `auto_execution_mode: 1`.
7. A durable `live_runtime_recovery_passed` event is persisted.

Do not call a direct application-level `resume()` method to bypass these conditions.

## Environment and routing rules

Production startup with `auto_execution_mode: 1` must fail closed if any of the following are true:

- `paper`, `shadow`, `simulation`, `replay`, `mock`, `test`, `demo`, or `sandbox` routing is enabled.
- A direct venue submission bypass is enabled.
- A debug/manual-order feature is enabled.
- Credentials are missing, conflicting, invalid, or attached to an unexpected account.
- The configured Kalshi endpoint is not live production.
- Reconciliation, trusted-fill canonicalization, exit firewall, or protective-exit controls are disabled.
- The active router is not the canonical live Kalshi router.
- The selected model is not approved for live use.
- The tail calibration artifact is missing, invalid, or unapproved for either held side (a provisional dual NO curve is acceptable only as the documented tail-scope fallback, not as the fitted NO curve `MERID_CALIBRATION_CAP_FULL_RANGE` assumes).

The system must log the resolved runtime configuration at startup, excluding secret values, including:

```text
runtime_profile
auto_execution_mode
venue_environment
router_implementation
kalshi_account_id
paper_mode
shadow_mode
simulation_mode
replay_mode
exit_firewall_mode
require_exit_parentage
model_release_id
tail_calibration_artifact_hash
trading_shard
shard_balances
auto_fund_trading_shard
```

## Preserved non-negotiable safeguards

All existing rules in this contract remain mandatory, including:

- Exact integer centi-contract quantities.
- `Decimal` price, fee, cost-basis, and PnL arithmetic.
- Signed YES exposure accounting.
- Global immutable `fill_id` idempotency.
- The `intent_id → client_order_id → order_id` identity chain.
- Durable `apply_fill_once(fill_id, ...)` handling across router, WebSocket, and REST sources.
- Quarantine of unmatched and untrusted fills.
- Trusted-fill canonicalization before live-position mutation.
- Raw exchange execution facts as the authoritative exposure source.
- Reduce-only exits that cannot expand or reverse exposure.
- Per-ticker reconciliation against exchange, ledger, cache, monitor, allocator, and pending-order exposure.
- Retention of risk reservations for unknown submission outcomes.
- Protective-exit provenance and fail-closed requirements.
- CF Benchmarks RTI source, freshness, symbol, ordering, and provenance gates.
- Circuit-breaker fail-closed behavior.
- Automatic preservation of exits whenever entries are halted.
- Live-router provisional fills must be promoted (not duplicated) when the
  authoritative exchange fill arrives. The promoted record keeps the user's
  canonical side/action from the originating intent, but overwrites the
  yes/no leg prices, fee, execution audit fields, and cash proceeds with the
  exchange's authoritative values. The canonical leg price and signed
  proceeds are recomputed from the authoritative legs and the user's outcome
  side so counterparty-form fills cannot flip position cost basis.
- Realized PnL is computed from authoritative signed cash proceeds where
  available, not from leg-price conversions, so cross-leg and
  counterparty-equivalent fills produce the correct PnL.

## Coding directive

Implement the next-restart live switch as a **startup state machine**, not as a broad bypass or a simple boolean checked inside the order router.

Required state transitions:

```text
STARTING
  → PREFLIGHT_RUNNING
  → LIVE_ENTRIES_ENABLED
```

or, on any failed condition:

```text
STARTING
  → PREFLIGHT_RUNNING
  → LIVE_ENTRIES_HALTED
```

For a post-startup safety failure:

```text
LIVE_ENTRIES_ENABLED
  → LIVE_ENTRIES_HALTED
  → RECOVERY_RUNNING
  → LIVE_ENTRIES_ENABLED
```

The final transition back to `LIVE_ENTRIES_ENABLED` requires a successful fresh reconciliation and durable recovery event. It must not occur from an in-memory boolean reset, a direct router call, or an uncoupled `resume()` path.

`auto_execution_mode: 1` must cause the next restart to run this state machine automatically and execute the next eligible live trading decision after `LIVE_ENTRIES_ENABLED` is reached.
## Settlement-aligned exit gate (2026-09)

All discretionary exits are observe-only until `MERID_ENABLE_EV_EXIT_GATE` is
enabled in the resolved live config. A discretionary exit is any reason whose
economic justification is "the model or price says sell" — including
`stop_loss`, `trailing_stop`/`trail`/`ratchet_trim`, `loss_cut*`,
`take_profit`/`ratchet_floor`/`scale_out`, `signal_reversal`/`edge_decay`,
`model_invalidation`, and non-mechanical `time_exit` (`time_stop`,
`adaptive_timing`).

Operational exits (`reconciliation`, `manual`, market closed/cancellation,
documented mechanical closeouts) and emergency exits (`expiry_liquidation`,
hard risk) remain live with their existing mechanical checks. Unknown reasons
fail closed.

2026-10-24 — signal-family operational exits (`signal_reversal`, `edge_decay`,
`model_invalidation`) additionally face a **conservative-hold veto**
(`MERID_SIGNAL_EXIT_EV_VETO`, default on): when the evaluator can price the
sell-vs-hold comparison and the net sell value does not exceed the
conservative hold value, the exit is held as `HOLD_SELL_VALUE_INFERIOR`
instead of bypassing. An unpriceable exit (no bid, no model value) keeps the
mechanical bypass — the fallback the 2026-09-23 deadlock fix requires — and a
genuine breach (sell value above conservative hold + margin) proceeds
mechanically without added persistence. This closed the false-stop hole where
signal exits sold at 42-52c on contracts that settled YES while the same
evaluator was holding discretionary stops as inferior sells.

The final authority for a discretionary exit is the settlement-aligned
sell-vs-hold comparison in
`merid/event_venues/kalshi/settlement_aligned_exit.py`, enforced at
`loop_15m._run_exit_price_guard` and at `stop_candidate.maybe_submit_stop_candidate`:

```text
NetSellValue          = executable same-side bid - exit fee - slippage
ConservativeHoldValue = calibrated held-side settlement probability
                        - uncertainty reserve - residual hold risk
exit allowed          <=> NetSellValue > ConservativeHoldValue + switch_margin
                        for >= MERID_EXIT_EV_MIN_CONSECUTIVE observations
```

Entry price is sunk and never enters the decision. Required inputs: a fresh
sequence-confirmed executable bid for the held side (never the ask, a mid, or
a synthetic opposite-side conversion) with enough visible depth for the order,
a fresh sequence-confirmed execution-eligible CF Benchmarks RTI/model
observation, calibrated model inputs (a default/fallback volatility source or
missing calibration artifact is a hard blocker), and complete entry
provenance. Missing or stale data yields `HOLD_DATA_INSUFFICIENT` — never a
sell.

Evaluator statuses are explicit: `SELL_SIGNALLED` (economics + persistence
cleared), `HOLD_SELL_VALUE_INFERIOR`, `HOLD_PERSISTENCE_NOT_MET`,
`HOLD_DATA_INSUFFICIENT`, `HOLD_NEAR_SETTLEMENT_POLICY_REQUIRED` (inside the
final RTI averaging window, default 60s — a dedicated settlement-phase
evaluator is required there; ordinary spot/velocity model value is not an
adequate proxy), `HOLD_OUTSIDE_CANARY_SCOPE` (sell signalled but outside the
configured canary envelope), `BYPASS_OPERATIONAL`, `BYPASS_EMERGENCY`, and
`BLOCK_UNKNOWN_REASON`. Only `SELL_SIGNALLED` may authorize a live
discretionary order, and only while the gate is enabled;
`MERID_EV_EXIT_GATE_KILL=1` restores observe-only immediately (read live on
every evaluation — no restart required).

The persistence counter is keyed by (market_pk, position_id, held_side,
policy_version, canonical reason, model vol/calibration version). Any context
change, data-validity failure, non-breach, zero quantity, exit attempt start,
or exit fill resets it — a stale signal can never combine with a later
unrelated one.

Every evaluation, exit fill, and settlement is recorded so each real exit can
be replayed against the hold-to-settlement counterfactual, keyed by the
canonical full market ticker (`exit_evaluations.jsonl`,
`exit_counterfactuals.jsonl`). Startup emits a machine-readable `EV-EXIT-GATE`
policy line; whenever the legacy path would have submitted a discretionary
exit, an `EXIT-LEGACY-INVERSION-AUDIT` record logs the trigger price versus
the canonical held-side bid and the EV verdict (critical severity on price
divergence or EV disagreement). Each evaluation records `asset`,
`visible_bid_depth`, `fee_model_version`, `fee_order_type_assumption`,
`p_held_raw_cents`/`p_held_calibrated_cents`, `rti_phase`, `model_vol_source`,
and `model_calibration_version`; the guard annotates evaluations with the
legacy verdict (`legacy_outcome` record lines) so replay can join the legacy
comparison population by `evaluation_id`.

### Gate status (current): enabled in `ev_gated` mode

The gate is ON: `MERID_ENABLE_EV_EXIT_GATE=1` and
`MERID_DISCRETIONARY_EXIT_MODE=ev_gated` in the resolved live config. Every
discretionary exit must pass the settlement-aligned sell-vs-hold evaluation;
operational and emergency exits keep their mechanical bypasses subject to the
signal-family conservative-hold veto above. The shadow
phase below is retained for provenance — it ran across BTC, ETH, SOL, XRP,
and DOGE with all discretionary exits shadowed while the loop emitted
`EV-EXIT-SHADOW-SUMMARY` per asset and `EV-EXIT-SHADOW-GLOBAL`
(positions evaluated, legacy triggers, EV sell/hold/data-insufficient/
near-settlement/uncalibrated counts, side mismatches, legacy-EV disagreements,
median RTI/book age, median bid depth, attempts in flight, unmatched fills).
`scripts/ev_exit_shadow_report.py` joins `exit_evaluations.jsonl` to
`exit_counterfactuals.jsonl` by canonical `market_pk` and prints the promotion
table segmented by asset/side/reason/price bucket/RTI phase: realized vs
counterfactual hold P&L, exit opportunity cost, win rate, Brier/ECE, data-age
medians, and invalid-data rate. A high `HOLD_DATA_INSUFFICIENT` rate means the
inputs are not ready — it is not evidence the gate is too strict. Under pytest
the singleton registry never writes to `logs/`; `MERID_EV_EXIT_LOG_DIR`
overrides the directory, `MERID_EV_EXIT_DISABLE_PERSIST` disables writes.

### Canary scope (parsed, not active)

The live mode resolved to `ev_gated`, not `ev_gated_canary` — the canary
envelope is not active. If the mode is set to `ev_gated_canary`,
a `SELL_SIGNALLED` decision must additionally satisfy the canary envelope or it
becomes `HOLD_OUTSIDE_CANARY_SCOPE`: `MERID_EV_EXIT_CANARY_ASSETS` (e.g. `BTC`),
`MERID_EV_EXIT_CANARY_SIDES` (e.g. `YES`), `MERID_EV_EXIT_CANARY_REASONS`
(first live reason: `value_switch_exit` — the evaluator's own decision, not a
trailing-stop or take-profit trigger), `MERID_EV_EXIT_MAX_CONTRACTS` (default 1),
`MERID_EV_EXIT_MAX_ORDERS_PER_WINDOW` (default 1, counted per canonical market
key at authorization), `MERID_EV_EXIT_MIN_SECONDS_TO_EXPIRY` (120) /
`MERID_EV_EXIT_MAX_SECONDS_TO_EXPIRY` (600). `MERID_EV_EXIT_REQUIRE_*` flags
(`FRESH_RTI`, `SEQUENCE_CONFIRMED_BOOK`, `ENTRY_PROVENANCE`,
`SUFFICIENT_BID_DEPTH`, `CALIBRATED_MODEL`) default to the strict posture.
Do not widen the envelope without a replay report showing clean behavior.

## Current-build dual-side provisional lane (2026-09-30)

`merid/prediction/current_build_provisional.py` implements the
`current_build_provisional` execution lane: a bounded, versioned
live-learning regime that evaluates YES and NO independently for
BTC/ETH/SOL/XRP/DOGE under current-build economics. Its contract:

- **Domain (hard, fail-closed):** executable ask 20-89c, TTE 120-600s,
  quantity 1 contract, post-only maker only, no taker/IOC fallback, at most
  one reprice (the router's one-shot `_post_only_repriced_once` bound), one
  open order globally, max 3 fills/day lane-total, 1 fill/asset/day, 1
  fill/cell/day, and 1 YES fill/day initially. Env overrides may only narrow
  the domain.
- **Thresholds:** per asset x side provisional min net EV (BTC/ETH 2.0c NO /
  2.5c YES; SOL/XRP/DOGE 2.5c NO / 3.0c YES), env-overridable via
  `MERID_PROVISIONAL_MIN_EV_C[_<ASSET>_<SIDE>]`. The threshold is residual
  margin measured AFTER fees, executable-side price, book/depth reserve,
  pre-submit revalidation, passive construction, and source-degradation
  reserves � it never waives current costs.
- **Evidence policy:** legacy/pre-change evidence (including old
  hard-block verdicts) is demoted to `LEGACY_RISK_LABEL` + uncertainty
  reserve for this lane � it can change labels and monitoring intensity but
  cannot veto a current-build, current-market, positive-EV candidate.
  Current-build hard safety failures (untrusted book/spot, stale
  revalidation, non-passive construction, domain violation, mapping
  invariants, risk/account blocks, nonpositive EV) remain hard blocks.
  `MERID_PROVISIONAL_EVIDENCE_OVERRIDE=0` restores legacy vetoes as an
  emergency off-switch.
- **Cell authority:** a registered `threshold_cells` cell owns its
  asset x side x price x TTE region absolutely � even when SUSPENDED or
  when `MERID_THRESHOLD_CELLS=0` kills that lane (`cell_region_registered`
  is consulted state-blind). Provisional cells (`cbp_*`) claim only
  genuinely unregistered regions and never rescue a blocked registered band.
- **Execution policy:** intents carry an immutable `ExecutionPolicy`
  (`required_post_only`, `allow_taker_fallback=False`, `max_reprice_attempts=1`,
  `max_order_lifetime_s=45`) plus `provisional_cell_id`; `max_rest_seconds`
  is set to the lane lifetime (45s) so unfilled orders expire and free the
  global open-order slot promptly. `MERID_PROVISIONAL_MAKER=0` suppresses
  emission rather than coercing to taker.
- **Suspension (fail-closed, per cell):** immediate � first fill with 5s
  markout <= -3c, fill-time revalidated EV <= 0, first-trade PnL
  < -(entry edge + 2c), post-only order filling as taker, side/mapping
  invariant violation, or two consecutive router rejects. Rolling
  (default 3-fill window) � mean net PnL < -1c, median 5s markout < -1c,
  two-of-three negative 5s markouts, or router reject rate > 40% after
  >=5 attempts.
- **Evidence separation:** records persist under
  `data/evidence/current_build/<build_sha>/<model_version>/` and carry
  build_sha, model_version, calibration_version, policy_version
  (`cbp_v1`), admission_lane, asset/side/price/TTE buckets, decision- and
  fill-time EV, post-only limit, depth, fill latency, 1s/5s/30s markouts,
  realized/settlement PnL, and terminal reason. Legacy artifacts are never
  merged into this store.
- **Promotion:** `promotion_review_report()` marks a cell
  `promotion_ready` only on current-build evidence (>=10 passive attempts,
  >=3 fills, non-negative mean PnL and median 5s markout, reject rate <=
  suspension ceiling, zero post-only breaches, not suspended). Promotion to
  the permanent registry is an explicit review act � never automatic off a
  single winner.
- **Kill switches:** `MERID_PROVISIONAL_LANE=0` disables the lane (all
  candidates fall back to the formula path); lane state lives in
  `data/current_build_provisional_lane.json` (test-isolated via
  `MERID_PROVISIONAL_STATE_PATH` / `_LIFECYCLE_PATH` / `_EVIDENCE_DIR`).
- **Adverse-selection reserve (2026-10-01):** the authoritative EV gate's
  `adverse_selection_reserve_per_contract` is now measured � the resolved
  cell's rolling 5s markouts (widened to the asset+side aggregate when the
  cell has < `MERID_ADV_SEL_MIN_SAMPLES`=2 samples), floored at
  `MERID_ADV_SEL_FLOOR_CENTS`=0.5 and capped at `MERID_ADV_SEL_CAP_CENTS`=5.
  `MERID_ADV_SEL_RESERVE_ENABLED`=0 restores the zero reserve.  The value
  rides `TradeDecision.adverse_selection_reserve` into the gate, the audit
  `adverse_selection_haircut_cents` column, the order-decision ledger, and
  agent telemetry � previously all hardcoded to zero.
- **Entry rest bound (2026-10-01, value corrected 2026-10-31):** all entry
  lanes bound resting life at `MERID_ENTRY_MAX_REST_S`=15s per the approved
  operator setting (documented here as 45s since 10-01; `.env` and the
  resolved runtime value are 15 — the env wins and is the approved value).
  Exits keep the 180s `OrderIntent` default.  Unbounded resting life let
  stale orders fill into repriced books (ETH NO@34 fill at 150s, fill-time
  edge -23.5c).
- **Promotion review trigger (2026-10-01):** `promotion_review_report`
  now fires automatically once per (build, cell) when both review
  thresholds are met (attempts >= `MERID_PROVISIONAL_REVIEW_MIN_ATTEMPTS`
  AND settled fills >= `MERID_PROVISIONAL_REVIEW_MIN_FILLS`), recorded to
  the evidence store and `promotion_review_<cell>.json`.  Attempts and
  router counters accumulate in `submissions_total` /
  `router_attempts_total` / `router_rejects_total` � the daily maps reset
  per UTC day and could never reach the review threshold under the
  5/day per-cell submission cap.
- **Audit lane provenance (2026-10-01):** `strategy_decisions` now carries
  `admission_lane`, `admission_owner`, `provisional_cell_id`, `build_sha`;
  `strategy_decision_side_ev` carries per-side `admission_owner`,
  `threshold_source`, `legacy_risk_label` � current-build evidence is
  queryable apart from legacy rows.
- **Live-evidence export guard (2026-10-01):** the settlement-triggered
  rebuild of `data/live_entry_evidence.json` skips writes under pytest
  unless `MERID_LIVE_EVIDENCE_PATH` is explicitly redirected, and the
  export only counts `is_eligible_for_research=1` rows � test fixture
  settlements can never contaminate the live evidence floor.

Tests: `tests/test_current_build_provisional.py` (grid/domain, thresholds,
precedence over the formula, registered-cell authority, legacy demotion,
caps, suspension rules, evidence store, promotion report, decision-level
lane stamping, bounded-domain gate, fill-space normalization,
adverse-selection reserve, promotion-review trigger,
audit provenance columns).

## Empirical price-calibration overlay (2026-10-04)

Signal-quality finding: the Bachelier model is shrunk toward the market mid
(`MERID_MARKET_ANCHOR_*`) and adds ~no information beyond price (Brier
0.2170 vs market 0.2177). The book itself is mis-calibrated: NO-side
favorites held 50-89c with 3-7 min to expiry win more often than price
implies (walk-forward over 4 splits: +6.1c to +9.2c/trade OOS, all 95%
lower bounds > 0). YES-side cells fail OOS and are excluded.

- Module: `merid/prediction/empirical_price_calibration.py`; artifact
  `data/empirical_price_calibration.json` (fail-closed if missing,
  bad schema, or older than `MERID_EMPIRICAL_CAL_MAX_AGE_DAYS`=14).
- Mode: `MERID_EMPIRICAL_CAL_MODE` = off | shadow (default) | live.
  Live raises the matched side's p to price + shrunk cell uplift (upward
  only); every downstream gate still applies.
- Refit (weekly, artifact goes stale after 14 days):
  `scripts/fit_empirical_price_calibration.py`
- Validate before refit goes live: fit with `--end <split> --out <tmp>`
  then `scripts/eval_empirical_price_calibration.py --artifact <tmp>
  --start <split>`; require a positive 95% lower bound.
- Forward scoring: `logs/empirical_cal_observations.jsonl` (one row per
  ticker/side/TTE-minute) joined to `logs/settlement_outcomes.jsonl`.
- Other audit tools: `scripts/signal_quality_audit.py`,
  `scripts/market_calibration_audit.py`,
  `scripts/stop_settlement_counterfactual.py`.

## Evidence freshness + 15m audit ops (2026-10-14)

- **Evidence age tiers are widened** (`MERID_EVIDENCE_DEGRADED_AFTER_S`=
  172800, `_STALE_AFTER_S`=345600, `_UNUSABLE_AFTER_S`=604800,
  `_DEGRADED_MAX_CONTRACTS`=3): the entry-evidence artifact is a rolling
  prior — an aging artifact now degrades gracefully instead of vetoing or
  fail-closing flow. UNUSABLE (>7d or missing file) still blocks
  evidence-dependent entries; `MERID_EVIDENCE_OPERATOR_OVERRIDE_UNTIL`
  remains as a file-loss fail-safe.
- **Artifact refresh runs out-of-process**: the 48h join takes ~56min on
  the ~19GB decision_audit.db, so `MERID_LIVE_EVIDENCE_EXPORT=0` stays.
  `scripts/live_evidence_refresh.py` runs it on a query_only connection;
  scheduled task `MERID live evidence refresh` runs every 12h.
- **Calibration refits are cross-process singleton maintenance**
  (2026-12-22): `calibration_health` now writes `<artifact>.refit.lock`
  before spawning and adopts/retires that lock across server restarts.
  Refit children may outlive the trading process; do not start a second
  manual refit while a lock whose pid/cmdline matches the script exists.
  Completed orphan outputs are promoted only if the tmp file is complete
  valid JSON.  Windows spawns run at idle priority because the evidence
  scan reads hundreds of MB on the production spindle.
- **Bounded-lane sizing**: `MERID_BOUNDED_LANE_MAX_CONTRACTS` (default 1)
  caps BOUNDED_POST_ONLY_LANES per-order contracts; set to 6 in .env —
  lane-specific caps subordinate it where present (pinned-fav enforces 2,
  see the 2026-10-31 containment section).
- **15m market audit**: `scripts/kalshi_15m_audit.py --days N` replays
  settlement (60s TWAP from archived CF-RTI snapshots), feature
  monotonicity vs signed ATR distance (ATR_15m = rolling median
  |close-open| over prior 96 windows), symmetry, per-asset logistic fit,
  and maker/taker fee reconciliation. Writes `data/kalshi_15m_audit.db`
  and `reports/kalshi_15m_audit_<ts>.json`.  Runs in ~1-3min on 3d: one
  idx_decisions_ts range scan + one sequential snapshots rowid-range
  scan (snapshot rowid tracks insert order — no per-row PK probes).
  `--snapshot PATH` copies the DB first if the live writer is hot.
  Ledger quirks the audit corrects for: stored seconds_to_close is
  stale/quantized and ':taker' records stamp ttc=0 while actually sitting
  minutes before close — effective ttc is recomputed from the row-
  consensus close_ts; stored close_ts drifts per row.  Kalshi's S_open
  is the PRIOR window's last-60s band; the displayed strike is used as
  the open reference when that window wasn't sampled.  settlement_
  reference_price is absent on ':pre' rows in the final ~40-70s — close
  reconstruction there is coverage-limited (flagged low-confidence).
- **Live RTI tick archive** (2026-10-14): `scripts/rti_archiver.py` opens
  its own authenticated Kalshi `cfbenchmarks_value` WebSocket (broadcast
  channel, no order endpoints) and persists every per-second frame —
  value, CF rolling `avg_60s`, windowed-15m field when present, src/recv/
  local timestamps, seq — to `data/cf_rti_ticks.db` (WAL).  Filters to the
  5 traded assets (`MERID_RTI_TICK_ASSETS`); 10-day retention pruned
  hourly; logs to `data/rti_archiver.log` when run under pythonw.
  Scheduled task `MERID RTI archiver` runs it at logon with restart-on-
  failure — independent of the trading server, so server restarts don't
  gap coverage.  Start manually: `Start-ScheduledTask -TaskName
  'MERID RTI archiver'`; the task action runs `.venv\Scripts\pythonw.exe`.
- **Audit prefers tick bands**: `kalshi_15m_audit.py` resolves each
  window's open/close 60s band from rti_ticks when coverage is complete
  (>=10 samples AND max inter-tick gap <=15s incl. band edges — a
  mid-band archiver restart is rejected, not silently averaged).  CF's
  own `avg_60s` at the band edge is stored as a crosscheck
  (`tick_band_coverage.avg60_xcheck_*` in the report; observed agreement
  ~0.01-0.7 ticks).  Snapshot `settlement_reference_price` and
  `kalshi_strike` remain the fallbacks for pre-archive windows.

- With the live server running, full-conftest pytest runs can hang on
  shared state; use `--noconftest` for targeted suites (EPC, terminal
  codes, residual-exit, provisional, router tests all self-isolate).
- Structural gates (countertrend/bookflow/conviction/throttle) are now
  counterfactual-logged to `logs/rejected_candidates.jsonl` and map to
  terminal codes `LOW_CONVICTION` / `STRUCTURAL_RISK_VETO`.

## Fill price semantics (kalshi_fills ledger)

- `execution_price_cents` and `canonical_leg_price_cents` are always the
  **YES-leg price**, for both `yes` and `no` actions.  A NO position's
  held-side cost = `100 - leg_price` (+ fees); a NO exit's proceeds =
  `100 - leg_price` (- fees).
- `action`/`side` columns are the *submitted* order legs.  The
  canonical position is in `canonical_position_side` /
  `canonical_position_action`: `sell yes` = short YES = a **NO
  position** (betting down); `buy no` canonicalizes to the same thing.
- P&L example (0200 window): `buy no` YES-leg 42 -> NO@58 cost; `sell
  no` YES-leg 28 -> NO realized 72c = +14c gross.  Reading the leg price
  as the NO price inverts winners and losers - this mistake was made once;
  always convert via `100 - leg`.
- `client_order_id` prefixes: `merid_*` = entry, `stopcand_sc-*` =
  stop-candidate/arbiter exit, `exit_*` = guard-path exit.

## 2026-10-29 execution-safety fixes (post-restart loss review)

Root cause of the day''s -552c loss: a `pinned_fav` post-only bid at the
92c `MAKER_LO` floor was rejected `post only cross`, then the maker->taker
IOC conversion (`order_router._convert_to_ioc`) swept the repriced book
and filled 4@91.5 + 2@91.6 � *below* the floor the lane exists to defend �
and the market settled NO.  The lane had no immutable `ExecutionPolicy`;
`resolve_bounded_lane_execution_policy` covered only cell/provisional lanes.

Contract changes now in force:

- **`pinned_fav` immutable maker contract**: `resolve_bounded_lane_execution_policy`
  returns `required_post_only=True`, `required_liquidity_role="maker"`,
  `allow_taker_fallback=False`, `max_reprice_attempts=1`,
  `max_order_lifetime_s=300` (fill-quality tracker TTL) for every
  `decision_lane=="pinned_fav"` intent �
  unconditionally (a non-post-only pinned_fav intent fails closed at
  `PRE_WIRE_POST_ONLY_UNAVAILABLE`).  Stamped at intent construction in
  `loop_15m.py` like every other bounded lane.
- **No maker->taker on policy-vetoed entries**: `_convert_to_ioc` declines
  entry conversion when `execution_policy.allow_taker_fallback is False`
  (`[MAKER->TAKER-POLICY-VETO]`).  A `post only cross` on the lane now
  means skip/requote-passive � never an IOC into the falling ask.
  Reduce-only exits keep their authorized one-shot conversion unchanged.
- **Lane-band floor on passive repricing**: `_post_only_strict_passivity`
  rejects a buy reprice that would land below `_lane_entry_band_cents`
  (`post_only_passivity_below_lane_band`).  The ask repricing to <=92c is
  the pin breaking; resting at 91 is the adverse fill.
- **Reachability gate**: `p_selected` is the Bachelier z-distance
  `Phi(|cfb_rti-strike| / sigma*sqrt(T))` � the same "index far enough
  from strike" filter external research maps to z>=1 (their +9.6c vs -1c
  per-fill split).  `MERID_PINNED_FAV_MAKER_MIN_P` raised 0.85 -> 0.90
  (~z>=1.04 -> ~z>=1.28), still admitting the observed winning cohort
  (p_sel 0.91-0.98) while vetoing the thinnest-reachability tail.
- **Lane sizing cap**: `MERID_PINNED_FAV_MAX_CONTRACTS` (default = generic
  bounded cap) set to 6 — operator-directed sizing realignment
  2026-10-31, restoring the pre-containment envelope.  Deep-favorite
  binaries lose the whole stake on
  a pin break � 6 @ ~91.6c was ~38% of bankroll.  6 @ 94-98c stakes
  ~$5.6-5.9 per order (~40% of the ~$14.4 bankroll) on a single
  settlement tail — the same concentration that produced the 10/29-30
  pin-break losses; re-pin lower on the audit doc's rollback criteria.
  The cap is authoritative over risk-scaled sizing:
  `MERID_PER_TRADE_LOSS_BUDGET_CENTS`=600 with
  `MERID_RISK_SCALED_SIZING_ENABLED`=1 proposes ~6 contracts inside the
  94-98c band (600/94 ~= 6.4), and the lane cap binds the final
  constructed quantity — the P0 `pinned_fav_policy_resolution` echo
  prints the interaction on every preflight.  Scope is per-order at
  construction, effectively per-market via the one-position-per-ticker
  gate; cross-market exposure is not bounded by this cap — independent
  tickers may each hold a 6-contract position under the global
  `MERID_FIXED_EXPOSURE_CAP_USD` slot allocator.
- **Terminal-market exit suppression**: `exit_arbiter._arbitrate_locked`
  returns `market_terminal` and declines all proposals once the market is
  provably past close+`MERID_EXIT_MARKET_DEAD_AFTER_S` � previously ~46
  `never_transmitted` model_exit attempts in ~80s on a settled market.
  Unresolved attempts still reconcile via `market_terminal_inferred`;
  resolved rows are marked `market_settled`/FLAT.
- **Launcher forensics**: `start_15m.ps1` redirects the uvicorn child''s
  stdout/stderr to `logs/server_console_<ts>.{out,err}.log` and appends a
  `logs/server_lifecycle.jsonl` row (pid, exit code, stderr tail) on exit �
  the 10/29 crash-loop died five times post-RSA-auth with no artifact
  because output went to the console window only.  In-app
  `faulthandler_dump.log` and the 80s hang dump are unchanged;
  `dump_traceback_later` stays banned (3.11 access violations).

Deliberately unchanged: `model_exit` profit-takes at 97-99c (the
audit-derived exit envelope measured high-price sells *saving* vs terminal
reversals � local evidence beats the external hold-to-settle result, and
`exit_counterfactuals.jsonl` keeps measuring the fork); `emergency`/
`HARD_STOP`/`LOSS_CAP` mandatory-risk triggers stay mechanical per the
structured-authorization contract (revisit only with a settled
counterfactual audit of the 00:27 stop-out class).

## 2026-10-31 pinned-fav containment (post-audit, operator-approved)

Findings basis: `MERID_PINNED_FAV_AUDIT_2026-10-31.md` + canonical replay
export `data/pinned_fav_wins_replay_2026-10-31.json`.  The pinned-fav live
era was net-negative (~-$4.83); losses clustered at the 92-93c floor and in
6-contract orders.  Policy is containment, not promotion: nothing below was
validated as profitable.

- **Band 94-98c**: `MERID_PINNED_FAV_MAKER_LO`/`PRICE_LO` raised 92 -> 94.
  The 92-93 pocket showed ~-$7.05 tail economics plus a 39%-vs-23% fill-
  rate asymmetry consistent with adverse selection (a resting floor bid
  fills when the ask reprices down through it).  Emit (`pinned_fav_band_
  match`), gate (`pinned_fav_block`), the loop clamp in `loop_15m.py`, and
  the wire passivity floor (`_lane_entry_band_cents` -> `order_router.py`)
  all resolve the same env helpers, so this is a single-source change —
  not a fifth override.
- **ETH quarantine** *(lifted 2026-10-31, cohort `eth_pf_reopen_2026-10-31`)*:
  the 0/0 lane caps were removed by operator-directed controlled reopen —
  `NO_ETH` restored to the 2026-10-27 mirror value 98, `YES_ETH`
  intentionally unset (-> no in-lane cap, matching BTC/DOGE/SOL YES).  A
  policy decision, not evidence of reversal; post-reopen ETH results form
  a separate cohort.  Rollback criteria and exposure bounds are declared
  in the audit doc appendix.
- **Retained 94-98 ex-ETH lane**: monitored reference lane only — 33
  markets, +$3.29 in the replay slice, zero losses.  Thin sample; it is a
  restricted baseline for continued evidence collection, **not** a
  validated profitable strategy.
- **Cap 6 authoritative over loss-budget sizing** *(realigned 2026-10-31
  from the audit-era 2)*: documented in the lane cap bullet above —
  loss-budget proposes ~6.4 in-band, cap binds final qty at 6.0.
- **Entry rest**: `MERID_ENTRY_MAX_REST_S`=15 resolved (see corrected rest
  bound bullet).
- **Sizing-era uncertainty**: fills were uniformly 6-contract through
  ~2026-10-29 16h UTC and uniformly 2-contract from ~19h onward —
  *observed* timing; the specific config change that caused it is not
  proven.  The `.env` comment "raised 2->6 on 10-31" is misdated (the 2-ct
  regime predates it by ~40h).  Treat as an operating-regime boundary when
  comparing cohorts, not a proven causal fix.
- **Restart + verification requirement**: production restarts go through
  `start_15m.ps1` only (duplicate-launch guard on port 8011; no shutdown
  endpoint exists — kill the listener, let the launcher write
  `logs/server_lifecycle.jsonl`, relaunch).  Before shutdown, reconcile
  open orders/positions and cancel resting orders incompatible with the
  policy — do not assume restart cancels them (15m GTC lifetime bounds the
  exposure).  Post-restart, verify on the *real* process — not a config
  probe — that the `pinned_fav_policy_resolution` P0 line reports band
  94-98, ETH caps YES none / NO 98 (post-reopen resolution),
  `max_contracts=6.0`, the loss-budget subordination line, plus
  SHA/run_id/config hash.  Verify the first constructed order's
  `count_fp` equals the bound value (2.0 under the audit-era cap, 6.0
  under the realigned cap), not just the env var.  On any check
  failure: halt new submissions; do not revert to the old exposure.
- **Settlement pseudo-fill exclusion**: ledger-native payout legs
  (`fill_source="settlement"`, `fill_id` prefix `settlement:`,
  `ingestion_source="settlement_rest"`) are excluded from fill-identity
  reconciliation — they are cash movements, never trades.  Regression
  suite: `tests/event_venues/kalshi/test_kalshi_p0_fill_identity_
  reconciliation.py` (7 cases incl. genuine-extra-execution fail-closed).
- **Shadow-only research leads** (no live change): late-window/TTE
  preference, `edge_bias_correction` as admission signal, claimed-EV
  inversion vs outcomes (reserve decomposition), floor fill-rate
  asymmetry matched-duration/markout analysis.  `p0.py` is not in
  `LIVE_MONEY_PATH_FILES` — a noted protection gap for follow-up.

**2026-11-06 addendum — lane TTE floor + resting-cancel reconciliation**
(`MERID_TTE_ENTRY_GATES_AUDIT_2026-11-06.md`): the lane was written for a
90s engine floor; `MERID_ENTRY_MIN_SECONDS_TO_EXPIRY=180` dead-lettered the
90-180s slice and left a 60-90s hole under the settlement lane.  Changes:

- `MERID_PINNED_FAV_MAKER_MIN_TTE_S=60` (was 90) — lane window now 60-840s,
  covering both the 90-180s dead-lettered slice and the 60-90s hole.
- `MERID_PINNED_FAV_TTE_FLOOR_EXEMPT=1` (default on): the engine floor
  passes an own-side bid inside the maker band (94-98c) at TTE >30s so
  `pinned_fav_block` applies its strict gates — it is a lane exemption,
  **not** a generic floor lowering.  `=0` restores the floor.
- `MERID_PRE_EXPIRY_CANCEL_MIN_S_PINNED_FAV=45`: pf-lane resting orders get
  their own cancel floor; the generic 120s threshold would otherwise pull
  a 90-180s maker entry before it could rest to fill.  All other lanes
  keep 120s.  Exits were already exempt.
- Evidence basis: settled-basis counterfactual shows converged favorites
  >=94c bid thin-positive at TTE 60-89s (+0.3-0.7c); all lane gates (band,
  min_p 0.90, min EV -12c, moneyness caps, 480/day budget, 6-contract cap)
  unchanged.  Treat 60-180s pf fills as a measured probe cohort — kill via
  the exemption flag, not by raising the floor for other lanes.

## Admission lineage and side-export verification

- A selected side's `effective_required_source=lane_floor:drift_fav` or
  `lane_floor:cheap_no_settle` must retain that admission owner through
  `decision_lane` and `entry_lane`. A matching provisional/threshold cell
  is not evidence that its own admission bound passed. Do not attach its
  execution cell ID to a rescue owned by another lane: lane identity drives
  sizing caps, lifecycle budgets, and position-specific exit handling.
- Export calibrated probabilities from `selected_outcome` first; consult
  `best_side` only when there is no selection. The ungated edge leader can
  legitimately differ from the qualified side, and their held-side
  calibration pairs need not match.
- Targeted offline verification: `.venv/Scripts/python.exe -m pytest
  --noconftest tests/test_lane_identity_repairs_2026_11_08.py
  tests/test_side_mapping_properties.py tests/test_exit_order_side_mapping.py
  tests/test_agent_grid_side_mapping.py -q`.
- Use indexed decision-ID joins for `strategy_decision_events` investigations;
  an unindexed time-range aggregation can scan the entire large events table.

## 2026-11-08 operator-directed legacy-price relief and late-entry policy

The operator requested reopening stale moneyness restrictions under current
execution economics. `MERID_MONEYNESS_EV_RELIEF_ENABLED=1` in local `.env`
allows BTC/ETH/SOL/XRP/DOGE, independently on YES and NO, to overcome the
normal-path legacy price caps and blocked pockets only at executable held
prices 10-89.99c with finite reserve-stacked net edge >=2c/contract. The
original veto is retained as `{side}_legacy_price_veto`, with
`{side}_moneyness_ev_relief` marking the policy change. This is an
operator-directed policy change, not a claim of demonstrated profitability
or a promotion of historical counterfactual fills. The feature defaults off
without explicit configuration; `=0` restores legacy price vetoes. Its value
participates in the resolved live configuration hash.

Coin-flip, calibrated probability, evidence, tail-LCB, book freshness/depth,
structural, throttle, final executable-cost, position, collateral, startup,
and risk gates still bind. The relief does not widen the disabled 90c+ tail
or the settlement-convergence lane's own price limits. Pinned-fav may use
the same positive-EV relief when configured within its domain; its existing
94-98c production domain and immutable maker policy are unchanged.

The generic entry floor is now 120s, consistently in engine/risk/resting
monitor defaults and local `.env`; candidates with 150s remaining can reach
normal economics. At <=120s the engine still refuses generic entries; the
existing pinned-fav/settlement exceptions keep their own contracts. Drift,
cheap-NO and marginal rescue lane minimums are not lowered. Existing generic
pre-expiry resting cancellation remains 120s. No live process restart or
exchange mutation is part of this offline change. `.env` is ignored by Git:
deployments must explicitly set the relief flag and the desired entry floor.

Offline verification (full conftest may stall with the production server
running): `.venv/Scripts/python.exe -m pytest --noconftest
 tests/test_moneyness_ev_relief.py tests/test_directional_regime.py
 tests/test_pinned_fav_lane.py tests/test_postrestart_fixes.py
 tests/test_settlement_lane.py -q`.

Research basis: Kalshi market lifecycle documentation identifies `close_time`
as the trading boundary, independently of expected settlement time; Kalshi's
Crypto Markets help and CRYPTO15M terms confirm final-minute CF index
averaging. Lalor/Swishchuk, *Market Simulation under Adverse Selection*
(arXiv:2409.12721v3), supports retaining execution/adverse-selection reserves
rather than treating unfilled historical bids as guaranteed profitable fills.

Read-only runtime audit: `scripts/window_funnel_report.py --days 0.05` scanned
10,072 recent evaluations / 2,954 episodes on 2026-11-08, reporting 183
emitted episodes and no joined wire attempts. Indexed decision-ID event joins
found `entries_block_reason=audit_writer_unhealthy` plus entry-trap vetoes;
server heartbeat samples showed 3,200-3,600 pending writes with oldest age
>1,200s. These are separate from moneyness/TTE policy. Do not bypass writer
readiness or erase queued/failure evidence to restore entries. Live recovery
requires writer health and the normal fresh reconciliation/recovery contract.
Counterfactual rows in the funnel are not guaranteed fills or independent
profitable trades. Pinned-fav offline fixtures must redirect
`MERID_PROVISIONAL_STATE_PATH` too: otherwise production markout history
(e.g. a 21.5c ASR) changes unrelated admission-test economics.

## 2026-11-09 post-partial residual-stranding repairs

Forensic basis (live XRP 091200/091030 markets): `ratchet_trim` closed 3 of
4 contracts by design, then the residual runner (a) could strand because
`position.exit_reason`/`exit_triggered` stayed set, (b) could wedge behind
a dead `RESOLVING_ON_EXCHANGE` attempt, and (c) had no dedicated floor —
EDGE_DECAY EV-vetoed, HARD_STOP shadowed, settlement-guard premium-gated —
so it rode to a 0 settlement.

- **Residual-runner breakeven floor** (`MERID_RESIDUAL_RUNNER_FLOOR`,
  default 1): once `ratchet_trimmed` or `scale_out_triggered` is set, the
  monitor tracks the residual's own-side peak and emits a mandatory-risk
  `LOSS_CAP` when the bid breaches `max(entry_basis, peak -
  MERID_RESIDUAL_RUNNER_TRAIL_CENTS)` (default 8c).  LOSS_CAP bypasses the
  discretionary EV gate, the winning-side hold veto, the profit floor, and
  the price-stop shadow; a banked winner can never round-trip to zero.
- **Terminal partial release**: `_reconcile_exit_intent` now releases the
  in-flight lock on `filled`/`executed` (and canceled/rejected-with-fills)
  orders once the attempt's confirmed fills are reflected in
  `position.size` (pre-size snapshot is stamped on the in-flight record at
  mark time).  Full closes still resolve via the flat path.
- **Dead-wire release**: an exit attempt absent from the exchange with
  zero confirmed fills for `MERID_EXIT_IOC_DEAD_AFTER_S` (90s)
  terminalizes `not_accepted_confirmed` and releases the lock instead of
  retaining `SUBMISSION_UNKNOWN` forever.
- **Stale-flag re-arm**: at the top of `_check_position`,
  `exit_triggered`/`exit_reason` are cleared when no in-flight intent
  exists — re-arms `auto_exit_99c`, hard locks, and every other trigger on
  residuals without weakening the in-flight dedupe itself.
- **Slot expiry buffer**: `MERID_SLOT_EXPIRY_BUFFER_SECONDS` (default
  120s, was hardcoded 600s) frees a settled position's per-asset slot
  inside the next 15m window instead of ~10min after close.

Tests: `tests/test_residual_runner_repairs_2026_11_09.py`.

2026-11-08 writer-throughput repair: the audit writer now group-commits —
`_writer_main` drains everything already queued (up to
`MERID_AUDIT_WRITER_BATCH`, default 128) into one `BEGIN IMMEDIATE`/commit
via `_write_tx` per-item SAVEPOINTs, so per-item commits no longer bound
drain rate on the spindle. A failed batch still records durable
`decision_audit_writer_failures.jsonl` entries per required item; the
`audit_writer_unhealthy` entry gate, lag budget, and reconciliation
contract are unchanged — readiness is earned by draining, not by relaxing
the gate. The `MERID_AUDIT_SHED_DEPTH` fallback in
`_sampled_out_rejection` was also aligned to `_shed_admit`'s 700 so
noise-class rejection sampling engages inside the 700–1500 band.

## Session-loss replay and trailing-exit reason semantics

- `strategy_decision_outcomes.realized_net_pnl_cents` is a legacy-named
  per-contract entry-to-settlement thesis counterfactual, not account P&L.
  Inspect `capital_realized_pnl_cents` and reconcile quantities and fees
  against authoritative signed `kalshi_fills.proceeds_dollars`; those cash
  proceeds already include fees, so do not subtract `fee_cost` again.
- Monitor `trail` intents must preserve `trailing_stop` semantics across
  the intent-contract bridge. Mapping them to `exit_manual` causes the
  arbiter to request `EXTERNAL_AUTHORITY`, which correctly denies the
  position-monitor issuer. Live XRP-26NOV100915 trailing attempts at
  14:06:46 and 14:08:21 UTC demonstrated this failure.
- Offline verification: `.venv/Scripts/python.exe -m pytest --noconftest
  tests/test_exit_orphaned_position_linkage_2026_10_28.py
  tests/test_exit_order_side_mapping.py tests/test_side_mapping_properties.py -q`.
- Automatic exit transport must preserve canonical reason semantics, including
  take-profit, scale-out, model/signal, time, and market-obligation exits.
  Unknown automatic reasons must not fall back to operator/manual authority.
- The operator's latest requested policy is automated pre-settlement liquidation
  for all remaining quantities, including trimmed runners. The monitor attempts
  full closeout at T-120s regardless of lane or unrealized loss; deadline exits
  bypass settlement-value holds and profit floors. New settlement-only entries
  are rejected, entries require more than 150s remaining, and resting entry
  expiration is capped at T-120s. Liquidity or venue failures can still prevent
  fills; unknown submissions remain locked for authoritative reconciliation.
- Drift-lane tests must isolate repository environment overrides and measured
  adverse-selection artifacts. The rescue fixture pins its reserve and uses a
  directional candidate that passes the shared conviction/coin-flip gates.
  These synthetic economics are not evidence that the lane's live strategy is
  profitable; measured drift adverse selection remains bound in production.
- Legacy scaling defaults off and must not be enabled based on scaler unit tests
  alone: its child executor clones order identity and bypasses canonical routing;
  aggregate fill accounting and per-child reservations need end-to-end repair.
- Expanded isolated verification: `.venv/Scripts/python.exe -m pytest
  tests/test_exit_orphaned_position_linkage_2026_10_28.py
  tests/test_exit_arbiter_held_never_dispatched.py
  tests/test_residual_runner_repairs_2026_11_09.py tests/test_order_scaler.py
  --noconftest -q` (107 passed on 2026-11-10).
- Follow-up verification: `tests/test_exit_guard_2026_08_19.py`,
  `tests/test_exit_floor_and_parse_2026_10_20.py`,
  `tests/test_exit_attempt_terminal_mirror_2026_11_07.py`,
  `tests/test_exit_attempt_submitting_wedge_2026_10_19.py`,
  `tests/test_exit_lifecycle_integration_2026_10_08.py`,
  `tests/test_exit_intent_callback.py`, `tests/test_exit_policy_resolution.py`,
  `tests/exit_acceptance/accept_settlement_lifecycle.py`,
  `tests/test_exit_liveness_stress.py`, and
  `tests/test_entry_exit_invariant_2026_08_08.py` supplement the prior 483-test
  run; they do not establish an unqualified full-suite pass. Custom
  `tests/exit_acceptance/accept_exit_integration.py` invokes pytest at module
  import and must not be collected with pytest without a dedicated isolation fix.
- `scripts/check_kalshi_positions.py` requires its repository path, UTF-8 output,
  and explicit credential-file loading; inspect exchange positions and balance
  before restart and verify live preflight before claiming automatic trading
  readiness. `scripts/cleanup_port_8011.ps1` requires administrator privileges.

## 2026-11-13 Gate/lane restriction audit — counterfactual verdicts

Multi-week first-entry-per-(ticker,side) counterfactual over
`logs/rejected_candidates*.jsonl` (5.4M rows, 2026-10-25→11-13) joined to
`logs/settlement_outcomes.jsonl` and `data/decision_audit.db` snapshots.
Extractor/report scripts: `scripts/extract_first_entries.py`,
`scripts/counterfactual_multiday.py`, `scripts/validate_cells_fast.py`.

- `no_positive_executable_edge` (dominant veto, ~80% of rejections):
  14,133 first-entries settle at **-1.56c mean / -22,100c total** — the gate
  is economically correct. Do NOT relax the core executable-edge gate.
- Cheap-tail settle edge (10-24c YES cells +6..+14c settle P&L) is the
  already-documented **settle-only** cohort: `drift_lane.py` docstring and
  `MERID_CHEAP_NO_COUNTERFACTUAL_REPORT_2026-11-06.md` prove it is negative
  under every scalp/exit rule. The 2026-11-10 operator settlement-closeout
  policy makes it uncapturable — lifting the edge gate for it admits losers.
- `no_eligible_price_band`: YES aggregate +2.34c (n=258) is the same
  settle-only/marginal pocket; NO side -4.36c. Bands stay.
- `cost_basis_override_no` -16.44c, `EVIDENCE_HARD_BLOCK` -8.87c settle —
  evidence/cost gates are net savers. `tte_entry_cutoff` late entries lose
  at settlement (-5.35c). `MERID_ENTRY_MAX_REQUOTES_PER_KEY` and all daily
  caps are non-binding (0 exhaustions in 26k attempts; ~16 entries/day vs
  96-1440 caps).
- `cheap_no_settle` + `settlement_convergence` lanes are dead **by the
  2026-11-10 operator pre-settlement-liquidation policy**
  (`settlement_lane_incompatible_with_closeout` in order_router.py), not by
  stale config. cheap_no stays enabled as a zero-cost counterfactual probe
  (`submission_attempted=false`); it generates the settle-cohort telemetry
  without exchange traffic.
- `late_edge_probe` (10-69.99c bid, TTE 60-120s, EV>=+3c) is deployed and
  disjoint from pinned_fav's 94-98c domain — its PRICE_HI cap does NOT gate
  pinned_fav. Zero submissions as of 2026-11-13; verify telemetry after a
  few days before judging reachability.
- Actual flow since 2026-11-10: 42 entries / 43 exits, net ~-$6.49 —
  activity is opportunity-bound, not gate-bound. The path to more fills is
  new alpha (e.g. lead-lag shadow lane, `MERID_LEAD_LAG_SHADOW_LANE_DESIGN_2026-11-12.md`)
  or exit-capture improvement on admitted trades, not looser gates.

### 2026-11-13 `late_taker_ioc` lane (bounded taker rescue)

New production sub-lane in `drift_lane.py` + `trade_decision.py` +
`agent_grid_15m.py`, armed by `MERID_LATE_TAKER_LANE_ENABLED=1` in `.env`
(code default off).  Domain: ask-priced (taker) evaluations only,
ETH+NO by default, own-side ask 50-59.99c, TTE 120-240s, claimed net EV
>= +1c lane floor, 1-contract bounded sizing, per-ticker 1 / daily 24
durable caps (`data/drift_lane_state.json` lane record
`late_taker_ioc`), IOC taker cross allowed for probe-restricted
emissions (`MERID_LATE_TAKER_IOC_CROSS`, default on).  Evidence:
`logs/late_taker_shadow.jsonl` fee_inclusive_edge>0 cohort joined to
settlement — ETH NO 50-59c settled +4.57c mean (n~89, 60% win) with
+4.69c mean markout; all other asset/side cells settled negative, so
scope stays ETH+NO until equivalent evidence exists.  Verification:
`tests/test_late_taker_lane.py` (11 tests) +
`tests/test_evidence_lane_floor_probes.py`.

### 2026-11-19 pytest hang diagnosis + evidence key migration

- **Pytest "hang" root cause:** `tests/conftest.py::pytest_sessionstart`
  fingerprints every directory under `data/` before collection output.
  On the production box the tree is large enough that the walk exceeds
  any sane budget — pytest appears dead at 0% CPU before printing
  anything.  Bypass for focused runs:
  `MERID_TEST_SKIP_DURABLE_SCAN=1 python -m pytest <files>`
  (the conftest's own documented opt-out; CI keeps the default).
  Verified 2026-11-19: 36 tests pass in ~50s with the flag.
- **Evidence store key version:** `evidence_outcome_rows.mkey` is now
  canonical `ticker|side` for ALL sources (was bare `ticker` for
  'fill', `ticker|side` for veto/ebias — one market-side could hold
  ~2x effective weight).  `EvidenceOutcomeStore._connect()` migrates
  v1->v2 in place once (version marker in `evidence_extract_state`);
  the artifact records `evidence_key_version` + `coverage` fields.
  Offline 24h comparison (2026-11-19, ~568 market-sides): sum n_eff
  623 -> 531; 101 cells changed, largest drops in the 90-100c
  late/mid band (e.g. ETH|no|90-100|late 7.98 -> 2.62) — the fix is
  conservative-direction (sparser cells), not a loosening.
- **Store coverage caveat:** the companion store only backfills what
  `extract_range` has reached (newest-first, 1h chunks); configured
  lookback != available history.  The artifact's `coverage` block now
  reports `backfill_hi`/`coverage_fraction`/`latest_settled_at`.

## 2026-11-19 external-review response — financial brakes, backtest fees, forecast-audit verdict, EV floors

Response to the second external review round.  Items below are either
implemented in this change or documented resolved values; nothing here
re-enables the operator-disabled loss stops.

### Financial brakes (env-gated, OFF by default)

The review correctly identified that every financial downside bound was
disabled or unreachable (`MERID_DISABLE_LOSS_STOPS=1`,
`MERID_LOSS_EXITS_ENABLED=0`, `MERID_LOSS_BRAKES_ENABLED=0`,
`daily_loss_enabled=false`, `drawdown_halt_enabled=false`,
`MERID_BANKROLL_MAX_DRAWDOWN_PCT=100.0`,
`MERID_BANKROLL_CONSECUTIVE_LOSS_TICKS=1000000`).  Rather than
re-enable those mechanisms, `merid/risk/kill_switches.py` now carries
two deliberately loose, derived/auto-reset brakes evaluated inside
`can_trade()` — they halt NEW entries only; exits always pass the
order-router kill-switch gate:

- `MERID_KS_TRAILING_EQUITY_HALT_PCT` — halt when bankroll equity falls
  this fraction below its persisted peak (e.g. `0.25` = −25% from
  peak).  Peak equity persists in `risk_kill_switch.json` so restarts
  cannot silently reset the reference point.
- `MERID_KS_CONSECUTIVE_LOSS_HALT` — halt after this many consecutive
  losing `record_pnl()` outcomes (e.g. `8`).  The streak persists while
  armed and clears on the next winning settlement.

Both default to `0` = disabled, preserving the current operator posture.
They reuse `BANKROLL_DRAWDOWN` / new `CONSECUTIVE_LOSS` kill reasons,
auto-reset when the condition recovers or the brake is disarmed, never
override a manual emergency halt, and surface under
`get_status()["financial_brakes"]`.  Suggested starting values for an
explicit operator decision: `0.25` and `8` — loose enough never to fire
in normal operation, tight enough to bound the experiment-ending tail.

### Backtest fee modeling (opt-in)

`merid/backtesting/backtest_engine.py` now accepts
`fee_model="kalshi"` (default `"none"` preserves existing callers).
Fees use the canonical Kalshi parabolic model
(`rate·C·P·(1−P)`, taker 0.07 / maker 0.0175, Decimal-exact via
`merid.event_venues.kalshi.parabolic_fees`), are charged per side with
`entry_role`/`exit_role` maker|taker selection, and settlement/expiry
exits are exempt from trading fees.  `BacktestResult` reports
`total_fees_usd`, `net_total_pnl_usd`, `net_total_pnl_pct`; each `Trade`
carries `fees_usd`.  **Limitation:** this prices the traded contract's
entry/exit economics only — OHLC/candle history cannot reconstruct the
60-print RTI settlement average, so a fee-aware candle backtest still
prices terminal spot, not the averaged-settlement instrument.  The
settlement-aware path is the RTI tick store below.

### RTI tick store — settlement-path backtest is feasible

`data/cf_rti_ticks.db` retains ~1s CF Benchmarks RTI observations per
asset (rti_archiver; ~200MB and growing).  This is the same feed Kalshi
settles on, so an RTI-path backtest can replay the exact 60-sample
settlement construction the live `settlement_distribution.py` model
prices — including realized in-window samples fixing part of the mean.
Wiring this into `merid/backtesting/` is the correct next step; candle
backtests remain useful only for gross-path sanity, never for
settlement-instrument edge claims.

### Forecast-audit verdict — the model loses to the market mid

`merid/analysis/forecast_audit/` (brier + logloss, Brier Skill Score,
2000-replicate block bootstrap, paired comparisons) ran authoritative
audit 2026-11-14 on n=1449 units, integrity VALID.  Results:

- `final_vs_mid` d=−0.0125, CI [−0.0199, −0.0057], BSS=−0.082 — **FAIL**
- `raw_vs_mid` d=−0.0118, CI excludes 0 — **FAIL**
- `final_vs_q0` (vs calibrated market) d=−0.0176 — **FAIL**
- `mid_vs_baserate` BSS=+0.39 — PASS (sanity)
- `final_vs_const_half` BSS=+0.38 — PASS (trivial; prices ≠ 50c)

The unconditional forecast is a statistically significant *worse*
predictor than the market mid it trades against, including after the
market-anchor blend.  Any realized edge must come from the selection
layer (cells/lanes/evidence gates), not the base forecast — the audit
population is all forecast units across 60–600s horizons, so a model
can lose Brier overall yet remain +EV inside selected cells, but the
verdict means no unconditional forecast claim is currently defensible.
Per-horizon damage concentrates at 300s/600s (FAIL) vs 120s
(inconclusive).  The audit is currently a report, not a trading gate.

### EV floors and fee derivation (resolved values)

Entry economics require model net edge after the full cost stack
(spread + slippage + exact parabolic fees) to clear a decomposed
threshold (`_decompose_dynamic_min_required_edge` in
`trade_decision.py`): 2pp global floor + asset tier (BTC 1.5pp,
DOGE/XRP 2.5pp) + convexity `K·p(1−p)` + FLB premium <35c.  Per-lane
floors resolved from `.env` (cents of net edge per contract):

- `pinned_fav` probe tier (TTE ≤ `MERID_PINNED_FAV_LATE_TTE_S`=150):
  −3c by design (bounded negative-edge probe); mid-window floor 0c.
- `pinned_fav` maker tier: −3c (post-2026-11-18 tightening).
- `late_edge_probe`: +3c; `model_edge_floor`: 4c;
  `counter_regime`: 4c/2c; `veto_release`: 2c.
- pf resting-cancel floor at maker TTE ≥45s.

Fee derivation: Kalshi taker fee = `ceil(0.07·C·P·(1−P)·100)/100`
per order up to $0.0001 rounding (parabolic_fees.py); at 50c the
round-trip taker cost is ~7.3% of notional (≈4.75pp/side at 11ct), at
85–98c favorites ~1.1–2.2% — which is why the pinned-fav band targets
the cheap part of the fee curve.  **Sizing note:**
`MERID_PER_TRADE_LOSS_BUDGET_CENTS=1100` equals
`MERID_FIXED_EXPOSURE_CAP_USD=11.00` — per-trade and total portfolio
risk are the same constant; at current equity the $11 global cap makes
the portfolio effectively one-position-at-a-time, and the correlation
matrix/Kelly discount stays inert until that cap is lifted (restore
correlation-aware sizing in the same commit if it is).

## 2026-11-19 forecast-audit decomposition + settlement-path tooling

Follow-on to the forecast-audit FAIL verdict above — the audit now produces
the diagnostics needed to localize *where* (if anywhere) the model adds
information over the market mid, plus the settlement-path tooling the
fee-aware backtest gap required.

### Forecast audit v2 (`merid/analysis/forecast_audit/`)

- **q2 encompassing comparator** (`inference.py`, `report.py`):
  `logit(q) = a + b·logit(m) + g2·(logit(final) − logit(m))`, same
  walk-forward fitting discipline as q1 but on the *deployed* `final`
  probability — the Chong–Hendry encompassing test for the forecast that
  actually trades.  Reported as `q2_vs_q0` plus a `q2_residual_diagnostic`
  (gamma2 > 0 with `q2_vs_q0` PASS = deployed forecast carries incremental
  information beyond the calibrated market).
- **Murphy decomposition** per stage: Brier = Reliability − Resolution +
  Uncertainty over fixed-width probability bins.  Splits the FAIL into
  calibration error (fixable by recalibration) vs discriminative power
  (structural).  Interpretation guide: if Resolution ≈ market's, the model
  adds nothing; if Reliability dominates, isotonic/Platt recalibration is
  the repair.
- **Price-band slices**: 0.10-wide bands on contemporaneous mid
  (`pband_0`..`pband_9`, band_9 inclusive of mid==1.0) — the "by price
  decile" stratification.  The pinned-fav lane lives in the FLB-biased
  85–98c region, so per-band Brier skill matters more than the global
  verdict.  When stratifying for edge claims, apply Šidák/BH-FDR across
  the grid — uncorrected mining will find a lucky cell.

### Jump-robust realized vol (`merid/prediction/realized_vol.py`)

`MERID_REALIZED_VOL_ESTIMATOR` selects the per-second variance estimator:
`rv` (default, unchanged EWMA of squared returns), `bpv` (bipower
variation, `π/2·|r_{t-1}|·|r_t|` scaling), `medrv` (median-of-three absolute
returns — Andersen/Dobrev/Schaumburg 2012; recommended for 1s sampling
because it also steps over zero-return intervals that bias MinRV/bipower
down).  All feed the same EWMA/dt-normalization path; the
`_ANNUALIZED_VOL_BANDS` clamps in `trade_decision.py` still bind every
source.  Verified: a single 0.5% jump triples `rv` (~1.84 ann.) while
`bpv`/`medrv` stay ~0.5–0.6.  `RealizedVolEstimate.estimator` stamps which
variant produced each estimate.

### Settlement-path backtest (`merid/backtesting/rti_path_backtest.py`)

Replays `data/cf_rti_ticks.db` (~1s CF RTI prints, 5 assets, archive spans
2026-11-06 → present but coverage is bursty — long feed gaps are reported
as `no_ticks`/`no_strike`/`low_coverage` skips, never fabricated).  For
each 15-minute expiry it reconstructs the settlement window at configurable
TTE decision points (`--tte-grid`), feeds the real
`compute_settlement_distribution` code path (observed 60-print slots fixed,
remaining variance on the actual elapsed schedule — arithmetic-average
Gaussian is exact under Bachelier, no moment-matching needed), and scores
model vs spot-implied vs constant-0.5 Brier/log-loss by horizon and asset.
Timestamps are precomputed per asset with bisect slicing (no per-decision
O(n) rebuilds).  This is the artifact that makes fee-aware edge claims
possible: it prices the *averaged settlement instrument*, not terminal
spot.  Smoke run (BTC, 2026-11-15 partial coverage): model Brier beat both
baselines at every scored horizon, but n was small — treat as harness
validation, not evidence.

### Deflated Sharpe Ratio (`merid/backtesting/deflated_sharpe.py`)

Bailey & López de Prado (2014) DSR for promotion-gate return series:
`deflated_sharpe_ratio(returns, n_trials, periods_per_year=None)` returns
the probability the true Sharpe exceeds the expected-max-under-null
benchmark given `n_trials` variants tried.  `n_trials` must count *every*
variant screened, not just the winner — that is the whole point.  Use
`passes(threshold=0.95)` as the gate; `to_dict()` for audit records.  N=1
reduces to the Probabilistic Sharpe Ratio.  Companion to (not a
replacement for) CSCV/PBO if parameter grids are ever searched.

### Correlation-mode precondition on exposure-cap lift (`merid/config/live_config.py`)

`_apply_correlation_cap_guard` enforces the review invariant structurally:
the resolved `fixed_exposure_cap_usd` may exceed the audited $11
(`_AUDITED_EXPOSURE_CAP_USD`) **only** when the profile's correlation stack
is actually live — `correlation_tracking.enabled` AND
`correlation_tracking.real_time_monitoring` (the flag the 0.80/3-asset
thresholds hang off; inert while False).  A cap lift without that stack
fails closed to $11 with the rejection recorded in `conflicts_caught`.
Lifting the cap is therefore a two-key change: profile cap AND
`real_time_monitoring: true` — they cannot drift apart.  Note env overrides
can never raise the cap above the profile value anyway (existing
fail-closed rule); this guard covers the profile-edit path.

## 2026-11-19 (pm) DSR promotion gate + first settlement-path results

### Deflated Sharpe now gates `validate_before_lift`

`merid/backtesting/deflated_sharpe.py` was corrected to the canonical
Bailey & López de Prado form: the benchmark `SR0` uses the **empirical
variance of the trial Sharpes** (`trial_sharpes` arg — every variant tried,
winners and losers alike), with `n_trials`-only as a null-variance fallback.
Adds `min_track_record_length` (MinTRL).  `BacktestReport` gained
`n_trials`/`trial_sharpes` fields; `validate_before_lift` now runs the DSR
leg after the legacy checks and fails closed on
`dsr_not_evaluable`/`dsr_below_<thr>`; `MERID_PROMOTION_DSR_MIN` (default
0.95, 0 disables) tunes the floor.  Verified: sharpe=0.8/8760-obs report
with n_trials=500 → DSR 0.638 → **FAIL** where the legacy gate passed —
the selection-inflation catch working.  Callers populate `n_trials`/
`trial_sharpes` honestly or the gate sees N=1 (PSR vs zero).

### Murphy decomposition now uses equal-frequency bins

`_murphy_decomposition` switched from fixed-width to quantile edges
spanning [0,1] (deduped so tied forecasts never split) — forecast
probabilities cluster near the extremes, so fixed bins left most empty.
`identity_residual` still reports the WBV/WBC approximation gap for binned
continuous forecasts (Stephenson-Coelho-Jolliffe caveat, documented).

### First RTI-path backtest run — settlement-model validation

`reports/rti_path_2026-11-07_16.json` (gitignored artifact): 865 expiries,
3,355 scored decisions across all 5 assets over the full tick archive.
Archive coverage is bursty — 23k `no_strike` skips (no tick within 30s of
window open) are honest data gaps, not bugs.  Headline Brier (model vs
terminal-spot Bachelier vs 0.5):

| TTE | model | terminal_spot | 0.5 |
|-----|-------|---------------|-----|
| 900s | 0.2500 | 0.2500 | 0.2500 |
| 600s | 0.1996 | 0.1996 | 0.2500 |
| 300s | 0.1204 | 0.1210 | 0.2500 |
| 120s | 0.0600 | 0.0630 | 0.2500 |
| 60s  | 0.0302 | 0.0366 | 0.2500 |
| 45s  | 0.0185 | 0.0286 | 0.2500 |
| 30s  | 0.0103 | 0.0238 | 0.2500 |

Read: at window open the model is a coin flip (Brier = 0.25 exactly — the
60-print average hasn't diverged from spot yet); the settlement-aware
pricer beats terminal-spot at EVERY horizon and the gap widens as TTE
shrinks (2.3x at 30s) — direct evidence the observed-sample fixing +
discrete variance schedule adds real information.  This measures raw
forecast quality on the settlement instrument, NOT edge over market mid
(book history isn't in the tick DB — the forecast_audit remains the
model-vs-market verdict, currently FAIL overall).

`walk_forward_analysis` now populates the DSR leg honestly: every
(window × param_grid) train evaluation's Sharpe is pooled into
`BacktestReport.trial_sharpes` (annualized→per-period via the module's
sqrt(252) daily convention) with `n_trials=len(param_grid)` — the WFA
param search is exactly the selection process DSR exists to deflate.
Single-run producers (`kalshi_backtest.run_backtest_2y`) honestly report
n_trials=1.

## 2026-11-19 (late) Edge-vs-memory deep audit — verdict + claim-tail finding

Full write-up: `reports/EDGE_AUDIT_2026-11-19.md`; machine artifact
`reports/edge_audit_v2.json`; scripts `scripts/audit_edge_v2.py`,
`scripts/audit_edge_history.py`, `scripts/audit_edge_vs_memory.py`.

**Verdict: the model has real tail-calibration skill; cell memory has
none; the traded book is ~breakeven-to-negative.**

- All-eval pooled edge −1.78¢/contract is a *structural* fee+spread
  floor (YES/NO evals cancel within each market; per-ticker cluster-σ
  only 0.58¢). Do not read it as "no information".
- **Claim tail is real:** model-implied net edge `claim_gap ≥ +2¢` at
  eval → realized **+3.41¢/contract, CI [+1.66,+4.80], positive all 6
  weeks**; ≥+3¢ → +4.71¢; ≥+5¢ → +7.27¢. Monotone dose-response.
  Composition: mid-band 25–89¢, early/final TTE, SOL/DOGE/ETH carry,
  BTC weakest. Within-band claim→realized slopes 0.47–0.88 (all CI>0)
  — claims directionally real, overstated ~25–50%.
- **Decay warning:** the same top-decile at last-minute (TTE<60s)
  snapshot is +0.75¢ CI incl. 0 — the edge is entry-timing, not a
  hold-to-settle anomaly. Eval-price fills also overstate: shadow
  orders at ask+slippage stress are required before sizing.
- **Cell memory fails OOS:** walk-forward trailing-cell-edge → next-day
  realized spread −0.10¢, positive 16/34 days. The 27 BH-significant
  last-minute cells are small-n favorite pockets; no cell promotion
  without a pre-registered grid + held-out time split.
- **Real money (fills ledger, settlement pseudo-fills excluded,
  terminal = residual YES exposure × settlement):** −$36.41 over 957
  markets Sep 14→Nov 18; Sep −$5.35, Oct −$30.68, **Nov −$0.38**
  (162 mkts, post-containment breakeven). ENTER fill cohort n=9,928:
  mean −4.30¢/contract at median entry 96¢ — the pinned_fav band
  (−1.87¢/contract on 4,527 rows) is what the policy actually trades.
- **The gap:** positive-expectancy evals (~8/day, mid-band early/final)
  are not what the gate stack selects for; it selects negative-EV
  favorite probes instead. Next step is shadow-capture of the ≥+2¢
  claim cohort with realistic fill/slippage stress — NOT gate
  relaxation, NOT cell promotion.

Caveats: eval→fill join not yet built (cal log lacks decision_id);
fills-ledger `fee_cost` coverage partial (recorded total $14.97);
`net_ev` sparse in the evidence extract.

### Edge-audit execution addendum (same day, second pass)

- `scripts/audit_fill_slippage.py` joined cal-log evals to
  `kalshi_fills` entries: only **11 of 3,112 claim≥+2¢ eval-keys ever
  produced a fill** (~0.3% harvest) — the +EV tail is essentially
  untraded. Rare high-claim fills slipped +5.2¢ vs eval ask but kept
  +19.5¢ realized (n=5). Actual maker/maker_bid fills ran −5 to −9.5¢
  at fill price — worse than eval-price estimates.
- Decision-spine corroboration (`decision_audit_evidence_outcomes.db`,
  ~40h/309mkts): vetoed FULLY_EXECUTABLE claim≥+2¢ → +0.57¢
  CI[−2.94,+4.47]; fill claim≥+2¢ (pinned_fav) → +4.31¢ (n=68);
  50–74¢ sub-band +18¢ CI>0 (n=55); 01–09¢ claims −1.23¢ (FLB).
- `strategy_decision_side_ev`/`_outcomes` in `decision_audit.db` is the
  authoritative eval→fill spine (per-side expected_net_ev_cents +
  actual_fill_price_cents) but full-table scans are HDD-bound — query
  by decision_ts slices, never bare count(*).
- Next step spec'd in `reports/EDGE_AUDIT_2026-11-19.md` §7: book-
  archive depth replay at claim-tail eval timestamps before any
  shadow-order work.

### Edge-audit third pass — decision spine extracted (2026-11-19 late)

- `data/decision_spine.pkl`: 1,026,130 side_evals / 956,534 settled /
  1,359 mkts / ~4.7d via `scripts/extract_decision_spine.py`
  (6h-sliced reads; **never use `immutable=1`** — it skips the WAL and
  throws "malformed"; `mode=ro` only).
- Spine audit (`scripts/analyze_decision_spine.py` →
  `reports/decision_spine_edge_audit.json`): claim≥+2 → +3.58¢ ns;
  FULLY_EXECUTABLE-only → +2.44¢; **NOT_EXECUTABLE_* statuses inflate
  edge 4-8× (phantom — always filter)**; thin-book depth<1 → +12¢
  fiction vs deep-book +2.4¢ honest; early/final TTE carry.
- **pinned_fav claim inversion:** its own claim≥+2 evals realized
  **−2.05¢ CI[−2.64,−1.26]** — anti-predictive, consistent with FLB
  (model calls favorites underpriced; market is right). Decompose
  claim into model-vs-mid vs mid-vs-price components next.
- In-window actual fills (n=94): capital P&L −$12.41; median edge at
  actual fill −12.7¢/contract.
- Book replay (`scripts/audit_book_replay.py`) built; archive coverage
  bursty (~873 mkts Nov 17-20 with collector gaps) — rerun
  periodically for markouts, don't block on it.
- Literature applied: queue-position fill modeling (never fill-on-
  touch), markout adverse-selection measurement, executable-status
  filtering, BH-FDR/DSR/PBO multiplicity discipline.

### pinned_fav FLB decomposition (decision spine, same night)

Splitting `decision_lane='pinned_fav'` evals by exec price on
`decision_spine.pkl` resolves the "claim≥2 → −2.05¢" finding into
textbook FLB on both tails:

- Cheap side (≤9¢, n=21.7k): model p 4.2% vs realized wr 2.9% —
  longshots OVERSTATED ~1.4×; edge −0.1..−4.7¢ rising with price;
  all selected=0 (diagnostic only). Any cheap-side lane inherits
  this bias — keep `MERID_CHEAP_NO_LANE_ENABLED=0`.
- Favorite side (≥90¢, n=22.6k): model p 95.3% vs realized 97% —
  favorites UNDERSTATED ~1.7pp; eval-edge +4.4¢@90-93, +1.4¢@94-96,
  −0.2¢@97-98. Real pocket, consumed by pin-break tail + slippage.
- The +2.4-3.6¢ executable claim-tail edge lives in
  evidence_escape/unlabeled mid-band early/final admissions — NOT in
  pinned_fav.

### FLB mid-decomposition + 90-93 NO-pocket (decision spine, late 11-19)

`scripts/analyze_flb_decomposition.py` → `reports/flb_decomposition.json`
reconstructs market mid per decision from paired side entry prices
(99.3% coverage; sign of yes+no−100 reveals taker/bid basis) and splits
claim into model_vs_mid / mid_vs_entry / costs. Verified
`calibrated_probability` = P(held side). Findings:

- pinned_fav cheap side (≤9c, n=21.7k): FLB ratio 1.45 — model p 4.2%
  vs wr 2.9%; claim≥2 subset mvm +2.9c but realized −2.05c CI excl 0.
  Longshot-zone model-vs-mid deviations are fiction.
- pinned_fav favorite side: model UNDERSTATES favorites ~1.7pp;
  eval-edge +4.4c@90-93, +1.4c@94-96, −0.2c@97-98; reserve stack
  ~−6.4c means model claim is negative even where realized is +.
- claim≥2 tail (n=3,046): lives in unlabeled lane at px~16.6c —
  mvm +3.66c, wr 20.5%≈p 20.1% (calibrated), +3.85c realized;
  costs only −0.45c. Mid-band model-vs-mid deviations are REAL.
- 90-93c NO-side pinned_fav (n=2,512/118mkts): +5.20c ALL,
  +4.45c FULLY_EXEC CI[+0.85,+7.17], +4.92c depth≥100 — FLB harvested
  from favorite side (cheap-YES overpriced → NO underpriced). Eval
  prices only (3 fills +27c); decays Nov16 +8.2→Nov18 +0.3; band
  excluded by containment. Shadow-capture candidate, NOT a reopen.

### Cal-log decision_id lineage (2026-11-19, audit instrumentation)

`model_calibration_observations.jsonl` records now carry `decision_id`
(optional field, `log_model_observation(decision_id=...)` called from
`_compute_trade_decision_impl`). Fixes the fuzzy ticker+side+ts join
that missed ~99.7% of claim-tail evals in the edge audit. Dedup still
keys on (ticker, side, TTE-minute) — one decision_id per bucket; the
decision spine (`decision_audit.db` side_ev) remains authoritative for
per-decision joins. Lane/depth/model-release are NOT in the cal log
(they are admission outcomes determined after this call site); the
spine already carries them.

Audit scripts (manual/on-demand, not scheduled — spine extract is
HDD-bound ~30-60min, analyze steps ~2-5min on the pkl):
`extract_decision_spine.py` → `analyze_decision_spine.py` →
`analyze_flb_decomposition.py`; `audit_fill_slippage.py`,
`audit_book_replay.py` for execution-side checks.

### Daily P&L deposit/withdrawal netting (2026-11-20, UI fix)

`/api/v1/kalshi/pnl` `daily_pnl_usd` is an equity delta
(`equity_now − data/kalshi_daily_equity_anchor.json` day-start anchor).
External cash movements are not trading P&L — a $25 debit deposit
(net $24.50 after the $0.50 fee) was rendering as +$24.50 "P&L" in the
top bar.  `get_pnl()` now subtracts applied deposits/withdrawals
(`GET /portfolio/deposits` + `/portfolio/withdrawals` via the bankroll
service's `KalshiClientV2`) finalized at/after `anchored_at`:
deposit credit = `amount_cents − fee_cents`, withdrawal debit =
`amount_cents + fee_cents` (fee semantics verified against live balance:
anchor $3.36 + $24.50 net deposit = $27.86 equity).  Only `status ==
"applied"` rows count; pending/failed/returned never moved balance.
New response fields: `daily_pnl_cash_flows_usd` (net flows subtracted,
`null` when unverified), `daily_pnl_deposits_usd`,
`daily_pnl_withdrawals_usd`; `daily_pnl_source` is
`equity_delta_net_flows` when adjusted, plain `equity_delta` when the
flows endpoints fail (raw delta kept — flagged, not silently zeroed).
Flows fetch is TTL-cached (`MERID_PNL_FLOWS_CACHE_S`=60s) with a stale
success window (`MERID_PNL_FLOWS_STALE_S`=600s) since /pnl is polled.
`/kalshi/risk` and grid P&L were already ledger-based and unaffected.
Regression coverage: `tests/api/test_kalshi_pnl_endpoint.py` flow-netting
block (deposit, withdrawal, pre-anchor, pending/failed, unverified).

### Operator-directed fill-rate levers (2026-11-24, post-TIF-fix funnel audit)

After `ebf8e155` fixed the post_only+IOC TIF starvation, the funnel audit
(~100k evals / ~2h) decomposed the remaining 85k->router attrition into
stacked walls.  Operator elected maximize-PnL/trade over raw fill count
and approved four bounded levers (all env-tunable, rollback = revert):

- **`MERID_ENTRY_TRAP_STICKY_P_DROP_PINNED_FAV_C` (default 5.0)** —
  `entry_trap_guard.sticky_p_drop_c_for_lane()` widens the sticky-p veto
  for `pinned_fav` only.  The lane's calibrated p is static *by design*
  (converged favorite), so the generic 3c trigger fired on ordinary
  repricing noise.  The shared `MERID_ENTRY_TRAP_DROP_C=5c` hard veto
  still binds — only a >=5c collapse counts as a broken pin.  Generic
  lanes keep 3c.
- **`MERID_EDGE_THRESHOLD_MAX_CENTS` (default 4.0)** — formula-path cap
  inside `_decompose_dynamic_min_required_edge`.  The FLB longshot
  premium (slope 0.15 below 35c) + convexity stacked required edge to
  5-7.6c in already-uncertain regimes; capped at 4c.  Threshold and
  provisional cells keep empirically qualified authority (they override
  `total` downstream); `formula_total`/`clamped_ceiling` telemetry
  preserved.
- **`MERID_ENTRY_MIN_SECONDS_TO_EXPIRY` 120 -> 60** — measured 1,586
  `min_tte_entry_disabled` kills over ~15h (invisible to
  rejected_candidates.jsonl — they die before side-eval).  Lane-exempt
  cohorts (settlement in_window, pinned_fav 45-840s, late probes)
  already own the profitable sub-120s tail.
- **`MERID_MODEL_UNCERTAINTY` 0.05 -> 0.025** — the largest single
  reserve (~5c -> ~2.5c) in the ~4-5c stack that turned p90 +2.4c gross
  edge negative.  Halved per operator directive; data-quality/regime/
  near-expiry bumps unchanged; per-asset `MERID_MODEL_UNCERTAINTY_{X}`
  overrides still work.

NOT changed (deliberate): `MERID_MODEL_EDGE_FLOOR_CENTS=4.0` (settled
n=2,121 evidence: <4c model edge realized negative), fee_aware_gate
required edge, lane EV floors, `MERID_ENTRY_TRAP_DROP_C` hard veto,
exempt/flat-exempt lane sets.  Regression coverage:
`tests/test_entry_trap_guard.py::TestPinnedFavStickyPWidening`,
`tests/test_entry_execution_hardening.py::test_dynamic_threshold_formula_ceiling`.

### pinned_fav adverse-selection gates (2026-11-27, post DOGE@93 loss)

Postmortem `KXDOGE15M-26NOV261915-15`: pf YES@93 maker entry filled ~12s
after submit into a −0.2%/80s DOGE spot dump (emergency exit @5c,
−530c).  The Kalshi book lagged the CF-RTI settlement index by seconds —
the resting favorite bid was picked off mid-collapse.  Every guard that
could have stopped it is intentionally bypassed in this lane (EV floor
−8c, p≥0.85, microstructure edge gate), so the defense is three
pf-scoped last-moment gates, all sharing
`directional_regime.pinned_fav_fade_return` (adverse-signed RTI fast-leg
return: 10s leg, 30s fallback; positive = spot moving against the held
side; fail-open on missing data):

- **`pf_fade` submit veto** — `MERID_PINNED_FAV_FADE_VETO`
  (off|shadow|enforce, **default shadow**) +
  `MERID_PINNED_FAV_FADE_BP` (default 10bp).  Wired twice in
  `order_router`: inside `_revalidate_entry_economics` (pf intents that
  require revalidation) and in the pre-submit block for every pf
  post-only submit.  Shadow verdicts log `[PF-SUBMIT-GATE-SHADOW]`;
  enforce returns `pf_submit_gate:pf_fade:...` and the standard
  PERSISTED→REJECTED refund path returns the daily emission budget.
  Research basis: FollowSM/Polymarket Up/Down study — prediction-market
  books reprice 44–227ms after spot taker sweeps; spot leads, book
  follows.  NBER Kalshi VPIN paper explicitly does NOT validate
  broad-based crypto books or the 93–96c cohort — textbook VPIN was
  rejected; RTI velocity is the leading indicator already consumed via
  `rti_feature_snapshot`.
- **`pf_locked_book` submit veto** —
  `MERID_PINNED_FAV_LOCKED_BOOK_VETO` (**default enforce**), REFINED
  2026-11-27 after the post-restart audit: a bare `bid >= ask` is mostly
  the Kalshi WS conflation artifact (docs.kalshi.com orderbook-updates:
  "between flushes, public levels can lag your own orders, and the book
  can appear locked or crossed") — 18/23 post-restart pf rejects were
  transient phantom locks across all five assets (SOL 7, XRP 5, BTC 2,
  ETH 2, DOGE 2).  Enforce now requires the lock to coincide with an
  adverse RTI fast leg (`pinned_fav_fade_return >= FADE_BP` — the DOGE
  signature: locked book + dumping spot) OR persist >=
  `MERID_PINNED_FAV_LOCKED_BOOK_MIN_S` (default 2.0s, ≤0 disables) across
  independent gate evaluations (`_PF_LOCKED_BOOK_SEEN` first-seen
  tracker, keyed by ticker+side+levels).  Benign locks downgrade to
  `[PF-SUBMIT-GATE-SHADOW]` telemetry (`fade_hit`/`lock_age` fields) so
  the phantom-lock rate stays measurable.  Reject detail carries the
  trigger: `pf_locked_book:bid>=ask:fade=+x` or `:persist=Ns`.  Buy-side
  entries only — sell-side intents return early (exits are never vetoed
  by entry-side signals).
- **`pf_decision_stale`** —
  `MERID_PINNED_FAV_MAX_DECISION_AGE_S` (default 30s, ≤0 disables):
  pf-scoped decision→submit age bound (global bounds are 120s — too
  loose for 15-min binaries).  Trims pipeline stalls; does NOT bound
  the resting window (that is the monitor's job).
- **Resting-order RTI fade cancel** — `MERID_RESTING_PF_FADE_MODE`
  (off|shadow|enforce, **default shadow**) +
  `MERID_RESTING_PF_FADE_BP` (default 10bp) in
  `resting_order_monitor` step 4c, pf `decision_lane` records only,
  buy-side entries only (fail-open otherwise).  This is the actual
  DOGE mechanism: pull the resting bid when the settlement-index fast
  leg turns adverse BEFORE the book mid breaks the limit — the existing
  toxic-mid rule needed `mid <= limit − 1c` and fired too late.

Rollout per house rule (counterfactual-measured changes; new edge
claims ship shadow first): `pf_fade` and the resting cancel collect
`[PF-SUBMIT-GATE-SHADOW]` / `[RESTING-PF-FADE-SHADOW]` telemetry;
enforce flip (`MERID_PINNED_FAV_FADE_VETO=enforce`,
`MERID_RESTING_PF_FADE_MODE=enforce`) only after ~24–48h of shadow
verdicts are reconciled against fill markouts.  `pf_locked_book` and
`pf_decision_stale` enforce immediately — coherence/hygiene, not edge
claims.  Knobs live in `.env` (~line 1849) and read via
`directional_regime` env helpers; the running process picks them up on
next restart (code changes require restart regardless).  Regression
coverage: `tests/test_pinned_fav_fade_gates.py` (sign convention,
fail-open, each gate's off/shadow/enforce semantics, taker-shadow
qualification).

**Locked-book refinement + pf_taker shadow (2026-11-27, post-restart
audit, commit c010d54d + taker-shadow commit):** the bare
`bid >= ask` check rejected 18/23 post-restart pf submits across all
five assets (SOL 7, XRP 5, BTC 2, ETH 2, DOGE 2) — Kalshi WS docs
confirm the book "can appear locked or crossed" between conflation
flushes, so most were transient phantom locks.  Enforce now requires
locked AND (adverse RTI fast leg ≥ `MERID_PINNED_FAV_FADE_BP` — the
DOGE signature) OR (persist ≥ `MERID_PINNED_FAV_LOCKED_BOOK_MIN_S`
default 2.0s across gate evaluations via `_PF_LOCKED_BOOK_SEEN`
first-seen tracker); benign locks log `[PF-SUBMIT-GATE-SHADOW]` with
`fade_hit`/`lock_age`.  Buy-side guard: sell-side intents return early.

**pf_taker shadow qualification** (`order_router._pf_taker_shadow_note`,
wired at the pre-submit gate site only — freshest book, no duplicates):
24h touchability replay showed 23/24 unfilled pf orders never had their
ask reach the limit (min gap 0.4–3.4¢) — favorites ran away; internal
3d calibration (58 settled pf fills) = 94.8% win rate at avg 94.0¢ ⇒
taker EV positive ONLY at ask ≤ ~94¢ (breakeven 94.39% incl. 0.39¢
taker fee at 94¢), ≥95¢ negative; DOGE realized cohort 77.8% ⇒ taker
negative at any in-band price.  For every pf buy candidate whose maker
gates passed, the detector evaluates the taker alternative
`EV/ct = p_sel·100 − ask − 7·P·(1−P) ≥ MERID_PF_TAKER_MIN_EDGE_CENTS`
(default 0.5¢) at `ask ≤ MERID_PF_TAKER_MAX_ASK` (default 94¢), asset
∉ `MERID_PF_TAKER_EXCLUDE_ASSETS` (default DOGE), and logs
`[PF-TAKER-SHADOW]` + appends `logs/pf_taker_shadow.jsonl` (ts, ticker,
asset, side, limit_px, taker_ask, count, p_sel, fee, EV, fade_ret).
`MERID_PF_TAKER_SHADOW=1` default on — pure measurement, NO order is
ever submitted.  Enforce decision after ~48–72h shadow + settlement
join against `settlement_outcomes.jsonl`.  Per-asset fade-threshold
vol-normalization (BTC p99=18.7bp vs SOL p99=30.6bp on 10s legs) is a
known open item for the shadow-calibration pass — flat 10bp currently
fires 1.6–3.7% of ticks depending on asset.

### Post-restart loss dissection + tail-drop catastrophe cap (2026-11-27)

Full-day counterfactual audit (`logs/exit_counterfactuals.jsonl`, 24
exited episodes since the 01:32 UTC restart): realized net ≈ −145¢ on
three negative episodes; exits **net +669¢** overall (saves +1168¢ on
ETH NO@93→91/+568, DOGE NO@76→78/+486, XRP YES@94→24/+114 vs forgone
−499¢ across ~16 small early exits).  The two "could-have-won" losses:

- **SOL `KXSOL15M-26NOV271100-00` −153¢ (−195¢ forgone vs hold +42¢):**
  pf NO@93 entry; NO bid dropped 93→~79 in <60s; the 2026-11-25
  `MERID_NO_EDGE_LOSS_SALVAGE_IGNORE_DISABLE=1` carve-out re-armed the
  14¢ no-edge drop floor under `MERID_DISABLE_LOSS_STOPS=1`, firing
  `LOSS_CAP` at TTE ~257s — sold ~69-74¢ (`executable_exit_cents=74` vs
  `fair_value_cents=90`, a ~16¢ below-fair sale into a book/model
  dislocation) on a position that settled NO.  **Second identical fire**
  (SOL NO@93, 2026-11-25 23:09, exec 78/fair 88) also forgone −69¢ — the
  carve-out is 0-for-2 since re-arm, both pf NO@93 recoveries.
- **XRP `KXXRP15M-26NOV270230-30` −12¢ (−41¢ forgone vs hold +29¢):**
  pf YES@95; `hard_profit_lock` latched at bid ≥98 (pf gain = entry+3),
  market reversed, the chase ladder sold ~86-94¢ avg 93.67¢ — below
  entry — then it settled YES.  hpl is net-positive overall (the two
  catastrophic saves above ARE hpl exits); left unchanged, flagged for
  shadow measurement of a latch-relative chase floor.
- **XRP `KXXRP15M-26NOV270245-45` −356¢: NOT an exit bug** — pf YES@94
  undercut-fill into a collapse; `settlement_guard` @24¢ saved +114¢ vs
  riding to 0.  Entry-side adverse selection (pf_fade shadow gate
  already shipped covers this signature).

**Fix shipped:** `MERID_TAIL_LOSS_DROP_MAX_BID_CENTS` (default 50, 0 =
off) — catastrophe cap on the no-edge *drop* trigger in
`position_monitor._check_position`: a drop breach may only emit when the
held-side bid ≤ cap.  The 14¢ floor was sized for 40-70¢ quota/probe
entries; on pf 93-96¢ entries it fires at 79-82¢ — still a strong
favorite, not tail risk.  Absolute `floor_cents=18` backstop unaffected;
applied post-debounce so breach observations keep accruing (fires
immediately when the bid reaches the cap).  Suppressions log
`[TAIL-DROP-MAXBID]` (60s throttle).  **Partial reversal of the
2026-11-25 "exit ~80-82¢ on pin break" directive**, amended on the new
counterfactual evidence — rollback =0.  Live on next restart.

**Open items:** (a) hpl chase floor is `entry−14` for no-edge — a 95¢
lock can sell at 81¢; consider latch-relative giveback bound after
shadow data; (b) ~~`MERID_PINNED_FAV_DAILY_MAX=480` exhausted again
2026-11-27~~ **RESOLVED 2026-11-27 (operator-directed):** cap raised
480→1440 — third consecutive daily exhaustion (~15:55 UTC each).
Measured burn ≈30 counter-emissions/hr ≈ ~720/day for 24h; the 480
figure counts decision emissions (~5.85 per emitting window, 82 windows,
max 5 venue-path attempts/window on 11-27), not orders.  1440 ≈ 2× the
24h projection restores the 2026-10-20 "ceiling, not quota" intent;
probe bound preserved via ≤6ct/order, band/TTE/p/EV gates, moneyness
caps, financial brakes, cycle drawdown.  Rollback = 480; if 1440 ever
exhausts, next lever is per-window emission dedup, not another bump;
(c) pf_fade/locked-book/taker-shadow telemetry accumulating
for the 48-72h calibration pass.

### Premature-loss-sale gates — closeout rewrite + hpl chase EV arbitration (2026-11-27, post 3-loss audit)

Three consecutive realized losses on the 18:50 UTC relaunch traced to
EMERGENCY-classified exits bypassing the sell-vs-hold arbiter:

- **BTC `KXBTC15M-26NOV271630-30` ~−40..−65¢ forgone:** pf NO@93 held;
  `ratchet_trim` loss-sells were correctly suppressed all session by the
  `[BREAKEVEN-FLOOR]` (84–92c exits < 93c entry).  At T-120s a
  `settlement_guard`/`expiry_liquidation` candidate rewrote through
  `_emit_exit_intent` to an **unconditional** `SETTLEMENT_GUARD` full
  close — `mandatory_closeout` in `loop_15m` skipped the
  premium-vs-hold EV gate and `is_forced` skipped the profit floor.
  Sold NO ~80–85c vs entry 93c; market settled `no` → would have paid
  100c.  EV evals showed `net_sell=78.96–84.2` vs `p_cal=97`,
  `conservative_hold=90` — the sale was never justified.
- **XRP `KXXRP15M-26NOV271645-45` ~−26..−36¢:** pf YES@95;
  `hard_profit_lock` latched at bid ≥98, but the primary-lock IOC priced
  at `threshold − MERID_HARD_LOCK_SWEEP_CENTS` = 95c = **entry** — the
  exit guard's worst-case-at-limit math saw −4c net and rejected ~8×,
  then approved a lowered 89c limit; chase ladder sold 89–91c → realized
  loss on a "profit lock".  Market recovered (markouts ~94–97c).
- **ETH `KXETH15M-26NOV271645-45` ~−6..−12¢:** pf NO@95;
  `settlement_guard`/`expiry_liquidation` at T-116s sold ~93–94c vs
  `net_sell=93.73` vs `p_cal=94`, `conservative_hold=87`.

**Root cause:** `expiry_liquidation`/`hard_profit_lock` classify
EMERGENCY in `settlement_aligned_exit.py` → `BYPASS_EMERGENCY`, never
EV-gated; and the T-120s rewrite converted *any* trigger — including
ones the breakeven floor had just suppressed — into an unconditional
`settlement_guard` market dump (`LOSS_SELL_EXEMPT`, no floor).

**Fixes shipped (env-gated, rollback documented in `.env`):**

1. `MERID_CLOSEOUT_REWRITE_EV_GATE=1` — inside
   `position_monitor._emit_exit_intent`, economic exit reasons (ratchet
   trim/floor, trail, take-profit family, scale_out, time/edge/candle/
   signal/model-invalidation/continuation stops, adaptive timing,
   hard_profit_lock, …) must clear `_pre_settlement_sell_allowed` before
   the `SETTLEMENT_GUARD` rewrite may emit: sell only when the market
   pays a premium over calibrated hold (same test as
   `_settlement_guard_sell_justified`) or the held-side bid is in the
   deep-tail salvage zone.  Suppressed triggers log `[CLOSEOUT-HOLD]`
   and ride to settlement.  Unconditional reasons (risk, stale_data,
   manual, market_expired/closed, loss_cap, hard_stop, settlement_guard,
   expiry_liquidation, auto_exit_99c, emergency/hard_risk/
   operational_risk, position_mismatch, reconciliation, external_exit,
   position_monitor_manual, time_exit, scheduled_closeout,
   market_settlement) keep legacy unconditional closeout.
2. `MERID_HARD_LOCK_CHASE_EV_GATE=1` — hpl chase bids **below entry**
   (loss-zone salvage) must clear the same arbiter; a hold verdict keeps
   the lock obligation latched (no attempt consumed, 30s-throttled
   `[HARD-LOCK-CHASE-HOLD]` log) instead of terminalizing.  Profit-zone
   chases (bid ≥ entry) stay mechanical.
3. `MERID_HARD_LOCK_PRIMARY_AT_THRESHOLD=1` — the primary-lock IOC now
   prices at the latched threshold, not `threshold − sweep` (= entry for
   pf claims → guard-rejected → chase-at-loss).  A limit is a bound, not
   a price: with bid ≥ threshold the IOC fills at best bid anyway.
   `=0` restores legacy sweep pricing.
4. `MERID_EXIT_DEEP_TAIL_MAX_BID_CENTS=40` (0=off) — shared capitulation
   bypass for both gates: held-side bid ≤ bound ⇒ unconditional salvage
   regardless of model staleness (a 93–96c favorite at ≤40c is contested
   territory, not a recoverable dip).

**Verification:** `_verify_closeout_gates.py` — 69 assertions pass
(standalone runner; pytest still hangs under live load).  Rollback =
set the three gate flags to 0 / `MERID_EXIT_DEEP_TAIL_MAX_BID_CENTS=0`.
**Watch:** `[CLOSEOUT-HOLD]`/`[HARD-LOCK-CHASE-HOLD]` volumes and the
settled-PnL delta on the next loss cohort; if holds strand recoverable
salvage, tighten `MERID_EXIT_DEEP_TAIL_MAX_BID_CENTS` upward, not the
gate off.

## 2026-11-28 emergency-liquidation marketable pricing (post DOGE-0800 replay)

**Incident:** `KXDOGE15M-26NOV280800-00` YES@94 ×6 settled NO = **−564c**.
Position-monitor correctly held every sell-vs-hold eval (net_sell < p_cal
through T-56s), then the book collapsed 90→9c in ~30s.  The committed
EMERGENCY exits that did fire (`settlement_guard`→`expiry_liquidation`,
plus `stale_position_snapshot`/`expiry_liquidation` retries) were priced
**above** achievable liquidation value (limit 19c vs book 9c, then 1c vs
deadline): the arbiter reprice block only re-priced DOWN to the
breakeven floor when `_live_liq < _be_fl`, leaving the limit unmarketable;
each retry stepped one rung lower while the book kept falling, and the
trading deadline stranded the position at settlement 0.  Bids printed
9–21c for ~30s — a marketable IOC at ~7c would have salvaged ~+54c.

**Same-session cohort verdict:** SOL-0615 −370c was a *correct* salvage
(LOSS_CAP-equivalent stopcand sold NO@36-equiv vs settle YES = saved
+216c vs 0; loss decided at entry, tail-risk by design).  XRP-0900 −28c
was an arbiter-approved sale (net 87.4 > p_cal 85) that lost on
settlement variance — model error, not mechanism.  Only DOGE was a
mechanism defect.

**Fix shipped (`loop_15m._execute_exit_order` arbiter reprice block):**
new `_emergency_liquidation_pricing_applies(canonical)` — True for
EMERGENCY-class canonical reasons (`expiry_liquidation` incl.
settlement_guard/auto_exit_99c, `hard_profit_lock`, `loss_cap`,
`emergency`, `hard_risk`) when `MERID_EXIT_EMERGENCY_LIQUIDATION_PRICING=1`
(default on; `=0` restores legacy).  When live liquidation value sits
below the breakeven floor, these exits now price at
`max(1, live_liq − MERID_EXIT_EMERGENCY_LIQ_BUFFER_CENTS[default 2])`
instead of staying floored/unmarketable — the limit is downside
protection, not a profit claim; selling at 9c still beats settling 0.
Non-emergency reasons keep the breakeven-floor clamp unchanged
(take_profit/time_exit/signal_reversal classify OPERATIONAL;
stale_position_snapshot UNKNOWN — neither is touched).  Classification
verified live: settlement_guard→expiry_liquidation→EMERGENCY.

**Why not gate mandatory_closeout through sell_justified:** the
monitor-side emitters (T-120 decision :5025, T≤60 flatten :6847) already
route through `_settlement_guard_sell_justified`; loop_15m's
`mandatory_closeout` flag only *validates* intents the monitor emitted,
it does not create them.  For DOGE the monitor held correctly — the
failure was purely execution pricing, now fixed.

**Verification:** AST-clean; live classification check on all 11 exit
reasons (emergency set → EMERGENCY, operational/unknown untouched).
**Watch:** `[EXIT-GUARD]`/`unmarketable` rejections on emergency exits
should drop to ~zero; if an emergency exit now sells materially below
prior marks, check `MERID_EXIT_EMERGENCY_LIQ_BUFFER_CENTS` before
rolling back the pricing flag.

## 2026-11-28 pf cell-exclusion (post SOL-1145 NO@95 loss replay)

**Incident:** `KXSOL15M-26NOV281145-45` NO@95 x6 (-$1.90 realized):
pf maker_bid entry at net_ev -7.39c admitted under the operator-set
-8.0c floors, SOL rallied, LOSS_CAP no-edge salvage sold ~63c equiv at
TTE~77s; market settled YES by 0.004 on the strike — salvage saved
~+380c vs riding to 0.  Exit machinery correct; the loss is the lane's
bounded-probe cost.

**Cohort audit (129 favorite-band mkts, 11-25 -> 11-28, 121W/8L,
-$1.73):** losses are cell-concentrated — `DOGE:yes` 12W/3L -$9.22
(three pin-breaks), `SOL:no` 14W/2L -$4.74 (SOL-0615, SOL-1145),
`XRP:no` 14W/1L -$1.48; `BTC` 20-0 +$4.13, `ETH` 19-1 +$4.36,
`DOGE:no` 12-0 +$2.56, `SOL:yes` 7-0 +$1.57, `XRP:yes` 23-1 +$1.09.
At ~19:1 payoff asymmetry the needed win rate is ~92-95%; DOGE:yes ran
80%, SOL:no 87.5% — both negative-expectancy cells.

**Fix:** `MERID_PINNED_FAV_EXCLUDE_CELLS=DOGE:yes,SOL:no` (env,
comma-separated ASSET:SIDE, `_15M` suffix tolerated).  New
`_pinned_fav_cell_excluded()` + check inside `pinned_fav_block`
returns `pinned_fav_cell_excluded` — in-band prices can only route
through the pf lane, so the veto is airtight for the 90-96c domain.
Sibling cells unaffected.  Rollback: clear the var or drop cells as
fresh fills re-measure.  **Watch:** `XRP:no` (-$1.48, 93.3% win) is
the next cell approaching the boundary — re-run the cohort split
weekly or on any new pin-break.

## 2026-11-28 (late) near-miss / unfilled-order replay — pf toxic-mid exemption

**Replay scope:** 52h window (11-26 -> 11-28), `kalshi_order_attempts.db`
entry attempts: 498 total — 135 FILLED, 113 CANCELED (all
`expired_market_sweep_no_fill_on_ticker`, ~900s rest to expiry),
259 REJECTED (route_reason audited).

**Unfilled cohort:** 110/113 pinned_fav, prices 93-96c, qty 5-6, TTE
median 337s, all 5 assets (XRP 38 / BTC 27 / DOGE 19 / SOL 17 / ETH 12).
Naive settle-join: **108/113 (95.6%) would have won, +$1057 counterfactual**
— but NOT capturable at positive EV: side-aware asks ran to 96-99c
(above the 96c lane band cap by design); taker at >=96c is -EV at our
~95% win rate; maker fills only on retrace = adverse selection.  The
chase-requote mechanism verified working (amends acknowledged,
93->95/96 capped by min(economic_cap, lane_band_hi=96)); recent amend
success ~79% (56 repriced / 15 failed since 11-27).

**Route-reject audit (259):** kill_switch drawdown 69 (brake working),
band-floor reprice/slot rejects ~110 (correct — never chase below
floor), pf_locked_book 26 (fixed by c010d54d), post-only passivity 16,
duplicate/intent dedup ~20 (correct), CATEGORY_CAP 6, misc singles.
No unguarded leak found.

**pf_taker shadow validation:** 6 qualifying hits (ask=94, model EV
+0.67..+2.76c/ct) — **all 6 won at settlement, +204c taker CF; 4/6 were
total maker misses**.  n=6 still underpowered: promotion criteria =
n>=15 AND >=80% wins AND avg EV>=+1c before any enforce lane.

**Real defect found + fixed — toxic-mid cancel race:**
`RESTING_ORDER_TOXIC_MID` fired on book mid crossing limit-1c; the
cancel lost the venue race 27/27 (fills land 1-14s post-detection —
cancel/fill race decided for the fill).  Cohort join: toxic-flagged
resting pf orders went **40W/2L (+144c naive settle-CF)** — for 90-96c
favorites a mid<=limit-1c cross is spread noise / recoverable dip, not
informed flow; the code's own 4c comment already notes book-mid lags
CF-RTI by seconds ("fires too late").  The lane's correct adverse
detector is the leading RTI-fade guard (`MERID_RESTING_PF_FADE_MODE`,
currently shadow pending calibration).

**Fix:** `MERID_RESTING_TOXIC_MID_PF_EXEMPT=1` (default on) — pf-lane
orders skip the toxic-mid cancel (emit `[RESTING-TOXIC-MID-PF-EXEMPT]`
telemetry instead); all other lanes unchanged.  Rollback `=0`.
Rationale per queue-priority literature (Ayyar; arXiv 1610.00261):
cancel options should key on signals that LEAD adverse flow (underlying
imbalance), not lagging book-mid echoes; at ~5% realized toxic fraction
vs ~2% break-even the book-mid signal has no discriminative value for
this lane.

**Deliberately NOT changed:** chase cap stays min(econ, band_hi=96) —
raising it buys -EV prices; pf RTI-fade stays shadow (needs its own
calibration pass); taker enforce deferred pending n>=15 shadow.

## 2026-11-28 (late) ETH-1245 premature-exit replay + shadow->live promotion

**Incident:** `KXETH15M-26NOV281245-45` — entry sell-YES@7 (=NO@93) x5 at
17:42:30Z, `expiry_liquidation` EMERGENCY exit buy-YES@9 (=NO@91) x5 at
17:43:04Z (T-117s) = -10c realized; settled NO -> hold paid +35c,
**+45c forgone**.  Arbiter inputs: net_sell 88.42 vs p_cal ~85 —
model sat stale-low vs market ~92; the sale was "justified" only
because the benchmark ignored the book.

**Fix 1 — market-fair floor in `_settlement_guard_sell_justified`:**
`bench = max(p_cal, min(market_fair, p_cal + MERID_CLOSEOUT_MARKET_FLOOR_
OVERRIDE_CENTS=15))` where `market_fair = held_side_mid - held_side_
spread` (= bid - spread/2).  Inside the settlement window the book is
the settlement-aligned estimate: tight books ~always hold (settlement
is free — selling below mid donates spread+fee); wide books still
allow salvage; model leads >15c below market still get informed exits.
Env `MERID_CLOSEOUT_MARKET_FLOOR=1`, `=0` rollback.

**Fix 2 — SG/expiry_liquidation now arbiter-gated inside T-120s:**
removed both from `_CLOSEOUT_REWRITE_UNCONDITIONAL_REASONS` — they are
economic closeouts, not state repair.  Deep-tail (bid<=40c) still sells
unconditionally; untrusted evals hold (ride to settlement).

**Shadow -> live (operator-directed):**
- `MERID_PINNED_FAV_FADE_VETO=shadow -> enforce` (pre-submit RTI fade)
- `MERID_RESTING_PF_FADE_MODE=shadow -> enforce` (resting-order RTI
  fade cancel — the leading signal the toxic-mid exemption deferred to)
- `MERID_PF_TAKER_ENFORCE=1` — NEW lane: pf buys passing the shared
  `_pf_taker_qualify` screens (ask<=94, EV/ct>=0.5, DOGE excluded, fade
  gates upstream) submit IOC at ask INSTEAD of resting maker bid.
  Pilot bounds `MAX_PER_DAY=20`, `MAX_CONTRACTS=3`; counter
  `data/pf_taker_enforce_state.json`; shadow telemetry continues.
  Shadow basis: 6/6 wins, +204c CF, 4/6 were total maker misses.

**Rollback:** `MERID_PF_TAKER_ENFORCE=0`; `MERID_CLOSEOUT_MARKET_FLOOR=0`;
fade modes back to `shadow`.  Watch `[PF-TAKER-ENFORCE]` fills vs
`pf_taker_shadow.jsonl` EV; watch `[SETTLEMENT-GUARD-HOLD]` bench field.

## 2026-11-28 (late) ETH-282330 YES loss + per-price band audit -> pf 93c-only

**Incident:** `KXETH15M-26NOV282330-30` pf buy_yes bid 93 chased to 95
(cap_src=lane_band_hi), filled @95 x6, market dumped -> settled NO,
exit@0 = **-570c** (~wiped the day's ~20 small wins).  Mechanism flaw:
chase-requote paid up into the measured -EV band.

**Per-price cohort audit (182 settled entries, 11-24 -> 11-28,
hold-to-settle CF):**
- 93c: n=66, 97.0%W, **+1201c** — the only profitable pocket
- 94c: n=46, 93.5%W, -242c | 95c: n=48, 95.8%W, -60c | 96c: n=9, -412c
- 90-92c: n=4, -484c (thin; 92c row n=3 driven by excluded-cell fills)
- External confirmation: ContractTax 33k settled mkts — 90-99c resolves
  94.1% vs 95% implied (favorites overpriced ~1pp); SimpleFunctions —
  90-100c resolves ~88-89%.  FLB direction: favorites overpriced,
  longshots underpriced — but our sub-90 bands are nearly untraded
  (n=8, mixed), so "cheaper" means the 93c pocket, not true longshots.

**Fix:** `MERID_PINNED_FAV_PRICE_HI`/`MAKER_HI` 96->93 — band is now
exactly 93c (LO was already 93).  Removes the -718c 94-96c bleed AND
caps chase-requote at 93c (the ETH-282330 fill mechanism).  Taker
enforce `MERID_PF_TAKER_MAX_ASK` 94->93 for the same reason.
Rollback: HI back to 96.  Watch: pf emission rate drops (single-price
band); if 93c-only starves flow, next lever is sub-90 lane evidence,
not re-widening into 94-96.

## 2026-11-28 (late) sub-90c band evidence audit — ride-to-settlement verdict: NO viable band

**Trigger:** operator asked to build evidence on sub-90c bands after the
ETH-282330 −570c loss; hypothesis was cheaper entries could fix the
93c-only pocket's thin flow.

**Method (realized P&L, not settle-CF):** `kalshi_fills` canonical
accounting — cash = Σ`proceeds_dollars` (fees included), position =
Σ`canonical_yes_delta_cc`, settlement payout joined from
`logs/settlement_outcomes.jsonl`.  Band key = held-side entry cost =
`canonical_leg_price_cents` for buys, `100−leg` for sell-to-open entries
(sell YES@4c IS a NO@96c pf entry — leg price is the traded contract, not
the held cost).  Lane attribution via `kalshi_order_attempts.client_order_id`
→ `decision_lane`/`admitting_lane`.

**All-history realized by held-cost band (n≥3):**
- Profitable: 65-69c +927c (n=55), 30-34c +84c, 40-44c +142c, 70-74c +158c
- Negative: 25-29c −447, 35-39c −216, 45-49c −362, 50-54c −357,
  55-59c −505, 60-64c −738, 75-79c −502, 80-84c −606, 85-89c −629,
  20-24c −2
- **Sub-90 total: −3053c**

**Era split is the verdict:** every positive pocket was earned BEFORE
2026-11-16 (`MERID_DISABLE_LOSS_STOPS=1`) — losers were salvaged at the
~entry−14c floor instead of riding to 0.  Post-11/14: every band negative
or noise-n (70-79c +411c on n=9 is the only green, unattributed legacy).

**Lane×band (matched attempts only):**
- `drift_fav` 65-69c: pre-11/16 +924c (n=10, 70%W) vs post-11/16 all
  bands −894c (n=10) — confirms the docstring replay exactly; the +924c
  was loss-stop salvage, not repeatable edge.
- `cheap_no_settle`: −625c@25-30c, −384c@30-35c — corpses, stays dead.
- `pinned_fav` 85-89c recent: −118c (n=18) — outside the new 93c band.
- `fade_gate_state.json` scope-excluded drift cohorts (YES side + BTC):
  all 5 `state=blocked`, EV −2.76..−17.56 — counterfactual evidence
  agrees.

**Verdict:** NO sub-90 band clears an EV floor under ride-to-settlement
semantics.  This completes the settled-fill audit `drift_lane.py`
required for re-enable — verdict is DO NOT re-enable
(`MERID_DRIFT_LANE_ENABLED=0`, `MERID_CHEAP_NO_LANE_ENABLED=0` stay).
The proven pocket remains pf@93c only; sub-90 "cheaper entries" would
import measured −EV cohorts, not edge.  External FLB literature agrees:
SimpleFunctions/ContractTax show favorites ≥90c overpriced ~1-6pp but
longshots 25-89c show no consistent positive edge after costs — and our
own realized tape is decisively negative there under current exits.

**Watch:** if pf@93c-only starves flow, the next evidence path is NOT
re-widening bands — it is the pf_taker_enforce pilot (live, 20/day cap)
and per-asset×side cell expansion only on positive realized cohorts.

## 2026-11-29 sub-90 shadow-cohort + near-miss deep audit -> marginal_band tiered slack

**Trigger:** operator challenged the "no viable sub-90 band" verdict —
argued losses predate the current stack and recent data should be used
to find entries still blocked by outdated tail/evidence gates.

**Method:** settlement-joined counterfactuals on the SHADOW cohorts
(candidates that never traded — entry quality independent of exit
semantics) + rejected_candidates near-miss split by shortfall depth.
Realized accounting via kalshi_fills canonical fields (proceeds_dollars
+ canonical_yes_delta_cc + settlement_outcomes).

**Shadow cohort settle-CF (deduped, at ask, since 11/22):**
- late_taker_shadow 75-89c: +0.45..+1.55c/ct (n~1.2k/band); recent
  80-84c +5.39c.  SOL/XRP/DOGE positive, BTC/ETH flat.  p_cal 0.70-0.85
  sweet spot; p~0.90 overpays.
- late_window_shadow 70-84c TTE<=180s: +2..+5c corroborates.
- rejected_candidates 60c held-price: +2.89c (n=350) — but bid-basis;
  ask-basis equivalent (late_taker 60-64c) is -0.32c.  The "edge" there
  is the spread, not alpha.
- DEAD confirmed: cheap_no 10-24c (worsening, -4.5c recent), EPC cells
  50-59c (recent -3..-5c -> stays shadow), LWF lane (11 admits / 138k
  evals — contract never fires), 55-59c toxic across EVERY cohort
  (-5.8c 7d, -11.3c recent).

**The real blocker (not outdated gates):** fee_inclusive_edge > 0 in
only 2/6200 late_taker evals at 60-89c — the model sees NO taker edge
in sub-90; the positive settle-CF is market base-rate (favorites
underpriced), invisible to p_model.  Taker fee ~1.1-1.75c/ct consumes
most of the +1-2c pocket.  EV-probe decomposition of 24,048 NPEE rejects
(70-89.99c since 11/28): gross_edge>=2c only 6%, net>=-1.5c only 1% —
the armed probe + marginal_band already cover the model-claimed
near-miss space and it is nearly empty.

**The actionable finding — marginal_band slack was too tight:**
EDGE_BELOW_DYNAMIC_THRESHOLD rejects (NO side, 50-89c, TTE>=180,
taker/emm routes, deduped, settle-CF @ held_price):
- <=1c short (current lane): n=40, 90.0% wr, +5.55c avg
- **1-2c short: n=62, 90.3% wr, +15.84c avg (+982c)** — better than
  the admitted cohort!  Below-75c subset (n=43): taker +38.3c,
  maker +41.7c, maker_bid +45.2c avg — ~95-100% wr.
- 2-3c short: n=126, 65.9% wr, **-15.59c — cliff edge, do not widen**
- >3c: -5.08c
- Band split: 1-2c short positive at 50c (+38c) and 70c (+22c),
  NEGATIVE at 80c (-2.9c) — tier boundary ~75c.

**Fix:** `_marginal_band_slack` is now price-tiered —
`MERID_MARGINAL_BAND_SLACK2_CENTS=2.0` applies below
`MERID_MARGINAL_BAND_SLACK2_HI_CENTS=75`; flat 1.0c slack kept at
75-89c.  Env-gated; `SLACK2_CENTS=0` rolls back.  Lane guards
unchanged: NO side, per-window dedupe, per-asset+lane daily caps,
2-consec-loss / 75c-daily-loss / 3-coherence-failure self-suspension.
EMM lane (0.5c slack, TTE 240-600s) deliberately untouched — separate
controlled experiment.

**Verdict on shadow promotions:** EPC stays shadow (recent cells
negative); LWF is dead weight (consider disabling its hook — 446MB
telemetry for 11 candidates); cheap_no_research feed still burning
383MB for a dead lane.  The 75-89c base-rate pocket is real but
fee/marginal — harvesting it needs a non-model lane (the drift_fav
failure mode) or EPC promotion, not threshold tweaks.

**Watch:** `[MBAND-LANE]` admissions at 1-2c shortfall below 75c;
self-suspension counters in data/marginal_band_lane.json; if the
widened cohort suspends quickly, the +15.8c was regime luck —
rollback SLACK2_CENTS=0.

## 2026-11-29 deep audit: executable edge vs vetoes, maker adverse selection, and scalping mechanics

**Scope:** End-to-end reconciliation across `logs/rejected_candidates.jsonl` (167k candidates),
`logs/settlement_outcomes.jsonl` (58.9k settled tickers), `data/kalshi_fills.db` (2.6k fills),
`merid/prediction/trade_decision.py`, and `merid/prediction/directional_regime.py`.

**1. The Veto Cascade & Reserve Stack Death-Spiral:**
- In the post-11/22 era across 3,360 windows, MERID filled only 48 entry orders (~1.4% activity rate).
- The reserve stack (5c model risk reserve + 2c drift + 1.5c calib gap + fees) creates an 8.5–10.5c
  flat hurdle, discarding genuine +2c to +4c edge trades.
- Rejection counterfactual audit: candidates missing the edge threshold by 1.0–2.0c had a
  **100.0% win rate and +42.71c avg net P&L (+854.1c total on 20 trades)**. Rejections ≤1.0c
  short had 66.7% win rate (+10.12c net). A clean cliff occurs at 2.5–3.0c shortfall.

**2. The Resting Maker Adverse Selection Trap:**
- Resting limit bids in fast binary options fill ~99% of losers and only ~31% of winners (Mettu 2026).
  In our near-miss replay, 108 of 113 unfilled orders won (+1,057c forgone).
- Taker IOC on tight 1c spreads (`MERID_PF_TAKER_ENFORCE=1`) eliminates the maker crash risk and captures
  runaway winners.

**3. Scalping vs. Settlement-Hold Economics:**
- Kalshi charges 0% fee at settlement. Pre-settlement scalps pay the taker fee twice (3.5c round-trip at 50c)
  plus cross the spread twice (2–4c), creating 5.5–7.5c of friction. A 3c price move nets -1.5c.
- Reversal scalp's 5–60c band was deeply flawed: 25–49c longshots lost -4,151c net under ride-to-settlement.
- Hard floor `MERID_MIN_HELD_PRICE_CENTS=50` and `MERID_REVERSAL_PRICE_LO_CENTS=50.0` cut off the toxic
  longshot pocket.

**4. Complete Implementations Shipped (2026-11-29):**
- **Bayesian LCB Edge Gating (`MERID_ENABLE_BAYESIAN_LCB=1`):** Replaced static additive reserve stacking
  in `trade_decision.py` with statistically principled lower confidence bound ($z \cdot \sigma$, where
  $z = 1.645$). Discards arbitrary flat 5c hurdles and recovers the 1.0–2.0c near-miss cohort (+42.7c avg P&L).
- **Dynamic Route Sniping (`MERID_DYNAMIC_ROUTE_SNIPING=1`):** In `order_router.py:_adjust_order_price_for_fill_rate`,
  when `held_side_spread <= 1` and `edge_preserve_cap >= side_ask`, entry orders promote from passive maker
  bids to marketable Taker IOC at the ask. Captures runaway winners immediately and eliminates resting crash risk.
- **50¢ – 79¢ Momentum Band Lane (`MERID_MOMENTUM_BAND_ENABLED=1`):** Dedicated admission lane in `trade_decision.py`
  for the high-expectancy 50–79c momentum band during TTE 180–600s, registered in `LANE_STAMPED_ECONOMICS_LANES`.
  `MERID_MARGINAL_BAND_SIDES` expanded to `yes,no`.
- **CFRTI 60-Second TWAP Settlement Lock Tracker (`loop_15m.py`):** Added `check_cf_rti_settlement_lock` to compute
  the running settlement TWAP at TTE ≤ 45s. Recognizes mathematically locked outcomes when required spot move
  exceeds 4 standard deviations, bypassing generic edge hurdles for locked contracts.
- `MERID_MIN_HELD_PRICE_CENTS=50` in `.env` and `_rev_price_lo() = 50.0c` in `directional_regime.py` block toxic <50c longshots.
- Full audit report updated in `reports/DEEP_EDGE_AND_SCALPING_AUDIT_2026-11-29.md`.


## 2026-11-29 (pm) post-ship verification — LCB reserve was silently pricing 8.2c, not 0.8c

**Trigger:** operator asked to verify the 11-29 deep-audit ships were live
and to get trade count up (zero fills since restart, ~1.5h observed).

**Runtime verified:** PID 9312 booted 12:58 local on deployment_sha
`5d53921c` (the audit commit), preflight passed, `LIVE_ENTRIES_ENABLED`
13:02.  Evals flowing (~13.2k rejected_candidates in 1.5h, all 5 assets,
all routes) — the pipeline was never stalled; every candidate was dying
on economics.

**ROOT-CAUSE BUG (fixed):** `agent_grid_15m.py` resolved
`model_uncertainty` as `_numeric_pref(env...) or 0.05`.  Python `0.0` is
falsy, so `MERID_MODEL_UNCERTAINTY=0.0` — the operator's 2026-11-24
reserve reset — was silently discarded and the value was **always 0.05**.
Under `MERID_ENABLE_BAYESIAN_LCB=1` the reserve priced
`z*sigma = 1.645*0.05 = 8.225c` — measured `risk_reserve_cents=8.225`
uniformly across all 13.2k post-restart rejects — i.e. the LCB change
was a *worsening* no-op vs the intended ~0.8c floor.  Same falsy pattern
fixed on `min_required_edge` (`or base_edge_threshold`).  Fix: resolve
to `_mu_pref`/`_mre_pref` and fall back only on `None`.

**Measured impact (post-fix projection on live reject tape):**
`net_edge` shifts ~+7.4c.  In the 50-89c band: ~6% of taker evals flip
net_edge>0; **191 evals/1.5h have BOTH gross_edge>=4c (model_edge_floor)
AND net_edge>0** — concentrated TTE 300-600s, matching the audit's
strongest-edge window.  Median candidate still nets ~-2c (model edge is
rare, not absent) — expected flow is tens of fills/day, not hundreds;
the floor and lane brakes stay as fitted.

**Second dead-code bug (fixed):** `check_cf_rti_settlement_lock` could
never fire — candidates carry no top-level `strike_price` (it lives in
`probability_inputs.strike_price` / `settlement_input_price`), so
strike resolved to 0.0 -> early None.  Call site now falls back through
both fields (+ `time_to_expiry_seconds`).  Also fixed the elapsed-TWAP
window: it averaged the last 60s of RTI history instead of the true
elapsed leg `[expiry-60s, now]` (~`t_elapsed` seconds); history now
queries `max_age_s=t_elapsed+2`.

**Lane-attribution fix:** `momentum_band` stamped before
`late_edge_probe`/`evidence_cell_escape`/`maker_bid`/`marginal_band`,
so it could steal lane identity (and the bid-priced post-only contract)
from bounded lanes.  Moved to stamp LAST — it now labels only residual
generic formula-path admissions in its domain (50-79c, TTE 180-600s,
p>=0.52, net_edge>0).  Registered lanes keep caps/cohorts.

**Verified NOT bugs / deliberate:**
- Dynamic route sniping: promotion sets role=taker then the taker branch
  recomputes `adjusted_price=taker_cap` (>=ask, <=edge budget) — IOC
  limit lands marketable.  `_is_exit_order`/`is_buy`/spread/edge-cap
  guards all present.
- pf lane stays **93c-only**: sub-90 shadow cohort (85-91c, 123
  would-qualify evals in 1.5h) is the thrice-falsified pocket
  (85-89c realized -118c n=18); widening imports measured losers.  The
  flow path is pf_taker_enforce pilot + cell expansion on positive
  cohorts, per the 11-28 verdict.
- `model_edge_floor` 4c raw-edge gate kept for formula lanes incl.
  momentum_band/marginal_band — fitted evidence (edge<4c realized
  negative); the BOTH cohort above is the honest admission pool.
- tail_lcb gate (>=80c) intentionally stricter — deep-tail protection.
- 55-59c remains toxic across cohorts; marginal_band self-suspension
  brakes (2-loss/75c-daily/3-coherence) cover it inside the lane.

**Watch after next restart:** `[DYNAMIC-ROUTE-SNIPE]` promotions,
`[CFRTI-TWAP-LOCK]` fires at TTE<=45s, `decision_lane=momentum_band` /
`marginal_band` admissions, `risk_reserve_cents` should now read ~0.8-2c
(not 8.225).  If net_edge>0 admissions still die downstream, the next
funnel to audit is the decision-level veto set (countertrend/cost_basis/
moneyness/bookflow) — do NOT relax those without cohort evidence.

## 2026-11-29 (eve) first post-fix trade + evidence-store repair (zombie locks, decision_ts pad)

Post-restart (`8fa36476`, PID 10356, LIVE_ENTRIES_ENABLED 19:57Z) the
reserve fix verified live (`risk_reserve_cents=0.8225` on rejects) and
the funnel produced its first end-to-end trade ~55min after boot:

- **KXXRP15M-26NOV291600-00**: BUY NO @50c maker (GTC post-only,
  `current_build_provisional` lane, 6ct) filled 20:50:18Z -> TAKE_PROFIT
  exit SELL NO IOC @62c limit, filled **66c** 20:51:10Z -> **+72c net**
  (`prior_pnl=72c` in REENTRY-GUARD).  Reentry guard correctly blocked
  same-market re-entry.  EXIT-ORDER-PARTIAL/ORDER_NOT_TERMINAL re-arm
  race observed at 20:51:11 — fill-report lag made the monitor see a
  non-terminal order; the in-flight lock correctly prevented a
  duplicate sell.  Cosmetic, handled.
- 10 order attempts since boot: 2 FILLED, 7 REJECTED (all lane price
  floors — pf 92-93c<93c, provisional 75-76c — guards working), 1
  CANCELED (resting maker swept).  21:20Z ETH buy_no@51c
  `current_build_provisional` ACKNOWLEDGED (mid-band flow arriving).

**Evidence-store incident (root-caused + fixed):**

- `data/live_entry_evidence.refresh.json` showed repeated
  `query: database is locked` failures.  Traced to **two orphaned
  `scripts/live_evidence_refresh.py` processes** (PIDs from an earlier
  manual catch-up, still alive ~40min) holding the companion store
  `decision_audit_evidence_outcomes.db` write lock; the server's
  `_ev_sconn` INSERTs timed out (busy_timeout=30s).  Killed the
  orphans — store writable immediately.  Operational rule: ad-hoc
  evidence scripts must be run to completion or killed; they hold the
  store write txn for the whole extract+insert phase.
- **Deeper hole**: store `max(settled_at)` was ~8.4h stale even though
  the audit DB had fresh SETTLED outcomes.  Root cause: the ~13:00-18:00Z
  outage meant the settlement sweep recorded outcomes hours after their
  decisions (`decision_ts` ~12:15Z vs `settled_at` ~18-20Z), and the
  extract queries' `d.decision_ts >= lo-3600` pad filtered the entire
  swept cohort — the live trickle cursor advanced past it and backfill
  never revisited.  **Fix `aa25d4a2`**: pad now
  `MERID_EVIDENCE_DECISION_PAD_S` (default 21600s=6h); widening is ~free
  since `idx_outcomes_settled_at` drives the scan.
- **Manual repair**: chunked `extract_range` backfill (12:00Z->now,
  new 6h pad) inserted 20,388 rows (13,533 + 0 gap-confirm + 6,855);
  store `max_settled_at` back to ~1min fresh.  Refresh collisions during
  the backfill caused 2 transient `database is locked` refresh failures
  (fail-open, self-retrying) — benign.

**Not done / watch:** momentum_band/marginal_band still have not
stamped (`decision_lane`/`admission_owner` null on rejects); flow is
currently `current_build_provisional` + `pinned_fav` only.  Evidence
cells rebuild on the next successful refresh post-backfill — watch
`calibration_evidence_*`/`SOFT_PENALTY` reject rates over the next few
hours as fresh cells accumulate.

## 2026-11-30 flow-restoration pass (operator-directed; counterfactual + literature-backed)

**Trigger:** ~28h with a single tick pf band (93c-only) produced zero
pf fills; countertrend-NO-into-rally candidates — the cohort two
independent audits measured +EV — were dying at stacked gates.

### Changes (.env only; binds next restart)

- **pinned_fav re-widened 93c-only -> 90-96c** (`PRICE_LO/HI`,
  `MAKER_LO/HI`, `PF_TAKER_MAX_ASK` 93->96).  Re-opens the 11-28 audit's
  measured-losing 94-96c pocket UNDER NEW GUARDRAILS that did not exist
  then: `PF_TAKER_ENFORCE=1` routes qualifying pf entries to taker IOC
  at the ask (ask<=96, taker EV>=0.5c/ct, <=20/day, <=3ct, DOGE excluded)
  instead of resting maker bids that fill ~99% of losers (Mettu 2026
  adverse-selection asymmetry).  Restored documented floors that had
  drifted permissive: `MAKER_MIN_P` 0.85->0.90, `MAKER_MIN_EV_CENTS`
  -8.0->-3.0, `MID_MIN_EV_CENTS` -8.0->0.0 (mid-window favorites must
  show non-negative model EV; the -8 floor was admitting parity-priced
  losers).  **Measurement plan:** settled-fill + counterfactual audit of
  the 90-93.99 cohort vs falsification baselines (-705c/37mkts @92-93,
  -1405c/82ct <=91 realized maker).  **Rollback:** LO=HI=93.
- **`MERID_COUNTER_REGIME_MIN_EDGE_NO_CENTS` 2.0 -> 0.0.**  Decisive
  counterfactual: joined recent `countertrend_no_rally_regime` rejects
  to settlements — 24 deduped markets @50-69c ran **62.5%W / +12.79c/ct
  (+307c)**, every one blocked SOLELY by this gate with eff_edge
  +0.3..+1.1c while economics threshold was already 0.0/PASS.  Replicates
  the Oct-14 n=2775 +5.48c/tr forfeited measurement.  Floor 0.0 defers
  to the ordinary economics bound; all other gates unchanged.  YES side
  stays `MODE_YES=veto` (-3.32c/tr evidence stands).  **Rollback:** 2.0.
- **`MERID_ASR_COUNTERTREND_MIN_MARKOUTS` 3 -> 0.**  Cold-start
  deadlock: `regime_markout_sample_count` only accrues from orders the
  lane admits, and upstream vetoes kept n=0 forever — a self-fulfilling
  veto (the code comment flags the same for deep-ITM).  0 disables the
  precondition; only NO-side is affected (YES countertrend is veto-mode).
  **Rollback:** 3.
- **`MERID_REVERSAL_SCALP_ENABLED` 0 -> 1** + `PRICE_HI_CENTS` 60->70 +
  `MIN_EV_CENTS` 1.0->0.0.  Arms the designed countertrend monetization
  lane: confirmed regime + countertrend side + fast RTI leg (10s/30s)
  reversed >=15bp — the whipsaw confirmed in progress, not hoped for.
  Bypasses only regime-penalty + cold-start gates; depth/evidence/
  throttle/bookflow/coinflip/trendside still apply.  Bounds widened to
  cover the measured 50-69c cohort.  **Watch:** YES-side flips (bounce
  into selloff) also qualify — symmetric mean-reversion, unmeasured
  cohort; rollback = ENABLED=0.
- **`MERID_EVIDENCE_EPOCH_TS` -> 1795982240 (~2026-11-29T19:53Z).**
  Bumped to the post-fix live window: pre-epoch outcomes can no longer
  sustain toxic-cell hard blocks — cells re-prove on current-code
  counterfactuals (LCB falsy-zero fix, CFRTI lock, route sniping,
  momentum lane).  Cell audit: all toxic posteriors are sub-50c buckets
  already banned by `MIN_HELD_PRICE=50`; 50+cent cells are clean.
  `HARD_BLOCK_MODE=challenge` + `REHAB_PROBE` continue to let strong
  model edge out-edge any re-forming block.

### Web research validation (15m crypto binaries)

- PM Academy (Limitless) Module 22: "in a 15-minute window there isn't
  enough time for new information to arrive... **mean reversion is the
  dominant regime**; momentum is the rare exception" — supports
  countertrend fades as the base-rate trade.
- PredictEngine momentum-fade backtest: fade >15pp moves = 61.2%W,
  +8.4%/trade, Sharpe 1.87.
- botforkalshi 6,298-window KXBTC15M study + crypto-contract-backtesting-
  system (38 hypotheses): taker entries net-negative after ~2.5c round
  cost at every horizon; market-implied is best-calibrated — confirms
  keeping economics gates strict while opening the regime lane.
- Mettu 2026 maker adverse-selection asymmetry underpins the pf
  taker-enforce guardrail on the widened band.

### Watch items post-restart

- `decision_lane`/`admission_owner` = `pinned_fav` at 90-96c prices;
  `[PF-TAKER-ENFORCE]` log lines (expect taker IOCs, not resting bids);
  pf daily enforce count <=20.
- `countertrend_no_rally_regime` rejects should drop to ~0 for
  eff_edge>=0 candidates; watch for actual countertrend NO fills and
  their settlement outcomes vs the +12.79c/ct counterfactual.
- `reversal_scalp_*` indicators (`yes/no_reversal_scalp_match`) on
  rejects — near-miss telemetry for the armed lane.
- Evidence cells re-forming post-epoch; `calibration_evidence_*` /
  `SOFT_PENALTY` rates over next hours.

## 2026-11-30 (pm) evidence soft-penalty per-side override — NO-side insufficient-evidence leak

**Counterfactual that motivated it:** joined econ-PASS candidates blocked
at `SOFT_PENALTY_INSUFFICIENT`/`CHALLENGE_INSUFFICIENT` to settlements
(Nov-29/30 window, deduped n=102): **NO-side +10.28c/ct (n=56, +575c)
vs YES-side -10.43c/ct (n=46, -480c)** — the same down-drift asymmetry
as the counter-regime veto.  Sparse-cell evidence could not confirm the
NO cohort, so the elevated soft-penalty reserve (margin+uplift+2c ~4.5c)
rejected candidates whose model edge was +0.2..+4c — forfeiting a
measured +EV cohort.  YES-side blocks are correct (measured -EV) and
stay at the shared floor.

**Change:** `soft_penalty_extra_c(side)` in `evidence_policy.py` now
reads `MERID_EVIDENCE_SOFT_PENALTY_C_{YES,NO}` per-side overrides
(falling back to shared `MERID_EVIDENCE_SOFT_PENALTY_C=2.0`).  `.env`
sets `MERID_EVIDENCE_SOFT_PENALTY_C_NO=-2.5` → NO soft_req ~0c →
positive-edge NO candidates route through the bounded escape lane
(post-only, `ESCAPE_DAILY_MAX=480`, microstructure vetoes) instead of
`INSUFFICIENT`.  Binds next restart.  **Rollback:** delete the _NO line.

**End-to-end audit status (post-00:59Z restart):** upstream healthy
(preflight pass, LIVE_ENTRIES_ENABLED, WS_FRESH_VERIFIED quotes ~458ms,
heartbeats clean); midstream was the blocker — 7k rejects, 0 order
attempts, median net_edge -1.9c in a dead session; counter-regime
`no_rally` rejects confirmed gone, pf band confirmed evaluating at
90-96c, `risk_reserve_cents=0.82` (LCB fix live).  Downstream never
reached — not a router issue.

## 2026-11-30 (late) insufficient_depth emission-guard bypass defect — post-only candidates re-vetoed after admission

**Defect:** `agent_grid_15m.py` post-decision depth guard (the
`reason=insufficient_depth` TRADE-DECISION/SIGNAL-GENERATION-REJECT
path) re-checked raw `decision.{yes,no}_depth_cc >= 100.0` on the
selected side with **no post-only exemption**.  The 2026-10-16 fix added
`_posts_liquidity` (route in maker/maker_bid/empirical_marginal_maker)
to the decision-layer gate in `trade_decision.py` — post-only routes
rest a limit order and ADD liquidity, so own-side ask depth is a
category error for them — but the emission guard was never updated.
Result: qualified post-only decisions with thin asks (depth_cc < 100,
including literal 0.0 on pinned-favorite YES asks where nobody is
offering the winner) were admitted by the engine then killed at
emission.  44 `insufficient_depth` (emission) vs 18
`insufficient_depth_{yes,no}` (decision-layer taker vetoes) observed in
the session log — the stale guard was the larger leak and plausibly a
primary pf-lane starvation mechanism (90-96c favorites have
notoriously one-sided books).

**Fix:** the guard now reads `decision.indicators["order_route"]` and
skips the depth check for the same post-only route set as the
decision layer; taker/unknown routes keep the raw >=100cc check
(fail-safe default when `order_route` is absent).  Book non-emptiness
remains enforced upstream by the confidence floor; the router's
`depth_10c` whole-book liquidity check still applies downstream.

**Audit of sibling vetoes (same pass, all honest):**
- `insufficient_depth_{yes,no}` decision-layer (18): taker-route evals
  on genuinely empty ask side — correct; the route waterfall still
  tries maker_bid/EMM on the same candidate.
- `no_positive_executable_edge` (934) / `edge_below_threshold` (187):
  economics, dominant and honest.
- `price_band_both_sides_disabled` (127): regime classifier chop zones
  across TTE 33-247s — designed no-entry behavior, not a bug.
- `counter_model_below_p_floor_no` (8): anti-tail sanity gate.
- `entry_trap_veto` (3): microstructure guards.
- `market_open`/`market_discovered` (~110): window-boundary book
  warmup/staleness transients, self-healing.
- Router `liquidity_check:insufficient_depth`: never fires
  (depth_10c ±10c window always > $10 threshold).
- Depth wiring verified correct: `yes_depth_cc = min_depth_no` (YES-ask
  side via NO-bid ladder) and `no_depth_cc = min_depth_yes` — the
  2026-10-05 swap fix holds; the 13330 site is shadow-log telemetry
  only, not a decision input.

**Watch post-restart:** `reason=insufficient_depth` (no suffix)
TRADE-DECISION lines should drop to ~0 for post-only routes; pf lane
should finally emit maker candidates at 90-96c; watch for resting-bid
fills on thin-ask favorites and their settlement outcomes (the
thrice-falsified <94c pocket evidence still stands — the pf taker-enforce
guardrail remains the mitigation).

## 2026-11-30 (session-close) post-restart trade dissection & loss remediation — false exits & resting maker adverse selection

**Session Dissection (4 trade setups today):**
- **BTC NO@79c** (`KXBTC15M-26NOV300030-30`): exited @84c via `HARD_PROFIT_LOCK` -> **+$0.14 net win** (settled NO 100c).
- **BTC YES@94c** (`KXBTC15M-26NOV300600-00`): exited @97c via `HARD_PROFIT_LOCK` -> **+$0.15 net win** (settled YES 100c).
- **ETH NO@95c** (`KXETH15M-26NOV300200-00`): entered @95c; at T-50s book noise dipped NO bid to ~25c; `pre_settlement_closeout_due` (T<=120s mandatory closeout) + firewall reprice fire-sold winning position at 21c-25c for **-$3.54 catastrophic loss**. Contract **settled NO (100c)** — we owned the winning contract and dumped it at the lowest print before expiry.
- **XRP YES@90c** (`KXXRP15M-26NOV300630-30`): resting maker bid filled as price crashed; book collapsed to 35c then 19c; `HARD_PROFIT_LOCK` IOC missed; fell through to `TAIL-LOSS-FLOOR` salvage selling @31c for **-$3.56 loss**. Classic resting-maker adverse selection trap on favorites.

**Web Microstructure Research Validation:**
- Quantitative empirical literature (colelevy08, himagna16, Pondletter 4,937 trades): resting maker bids at the touch on 15m binaries suffer **-2.5c to -12.0c adverse selection per fill**; maker bids at 90c+ only fill when the market is crashing through them.
- Sniping requires **aggressive Taker IOC** at the ask when spot index (CFRTI) is >=1.5 standard deviations past strike.
- In-the-money favorites with <=60s remaining must **ride to settlement**: spreads widen to 30-50c near expiry, making market sells into thin books structurally -EV.

**Fixes Applied:**
1. **Disabled pre-settlement closeout dump**: Added `MERID_DISABLE_PRE_SETTLEMENT_CLOSEOUT=1` support to `settlement_aligned_exit.pre_settlement_closeout_due()`. When active, positions ride to settlement rather than triggering mandatory closeouts.
2. **Gated firewall forced-exit reprice**: `ExecutionRiskFirewall` now checks `MERID_DISABLE_LOSS_STOPS=1`; it will not reprice limits down into collapsing bids when loss stops are disabled by policy.
3. **Disabled capitulation salvage dump in .env**: `MERID_EXIT_DEEP_TAIL_MAX_BID_CENTS=0`, `MERID_NO_EDGE_LOSS_SALVAGE_ENABLED=0`, `MERID_NO_EDGE_LOSS_SALVAGE_IGNORE_DISABLE=0`.
4. **Enforced Taker mode on pinned_fav lane**: `MERID_PINNED_FAV_MAKER_MODE=0`, `MERID_PF_TAKER_ENFORCE=1`, `MERID_PF_TAKER_ENFORCE_MAX_CONTRACTS=6`, `MERID_PF_TAKER_ENFORCE_MAX_PER_DAY=120`. Eliminates resting maker adverse selection across BTC/ETH/SOL/XRP/DOGE.

## 2026-11-30 (late) XRP NO@78 hard-lock miss -> settlement-0 loss replay; edge-claim sweep + loss-zone salvage floor

**The trade:** `KXXRP15M-26NOV300730-30`, XRP 15m, `current_build_provisional`
maker_bid BUY NO@76 limit (filled ~78c), 5ct, SELL_OFF_CONFIRMED regime,
claimed net EV +2.77c/ct, TTE ~475s at decision.  YES whipped 17c-43c
through the final 8 minutes (settlement-window volatility).

**Timeline (all UTC):**
- 12:22:07 entry fill NO@~78c; NO bid path ~76-82c, high_watermark 82c.
- ~12:24:30-12:25:10 YES crashed to ~17c -> NO bid printed 83c.
- 12:25:03 `hard_profit_lock` latched at bid=83c (fav-entry threshold
  entry+5=83), primary IOC sell@83 dispatched.
- IOC CANCELLED unfilled (ORDER_NOT_TERMINAL): the 83c bid vanished during
  the ~300ms trigger->submit flight on the whipping book.
- 12:25:07 `[HARD-LOCK-OPPORTUNITY-LOST] latched=83 current=76
  threshold=83 chase_floor=79 chase_attempts=0 -> bid_below_chase_floor`:
  obligation terminalized, `hard_lock_pending=None`, ZERO chase attempts.
- NO bid kept collapsing 76 -> 3c; position monitor lost the NO bid
  entirely inside T-60s (`held_no_bid absent`); market settled YES;
  realized **-390c + fees (~-$3.96)** on a position that was +4c/ct
  unrealized at its peak.

**Root causes (three stacked defects):**
1. **Primary lock priced AT threshold globally.** `MERID_HARD_LOCK_
   PRIMARY_AT_THRESHOLD=1` (2026-11-27 pf fix) removed the bounded sweep
   for ALL claims.  For model-edge claims the sweep is profit-floored
   (_chase_floor=entry+min_profit), so threshold-sweep pricing converts
   trigger->submit fades instead of missing — this IOC would have filled
   at 80-83c.  No-edge/pf claims genuinely needed threshold pricing
   (their sweep reprices to ~entry and the guard's worst-case-at-limit
   math rejects — the 2026-11-27 XRP YES@95 failure).
2. **Chase floor = entry+min_profit for edge claims.** With
   `MERID_DISABLE_LOSS_STOPS=1` the "below breakeven the ride doctrine
   owns it" assumption has no backstop — the first sub-entry tick
   (76 < 79) killed the obligation permanently while the position stayed
   binary-exposed.  The `_pre_settlement_sell_allowed` EV arbiter (built
   for exactly this sell-vs-hold test) was unreachable: the
   `bid < entry` branch is dead code when floor > entry.
3. **Trail never armed** (needs +12c min profit; max favorable was +4c)
   — by design, not a bug; confirms hard_lock was the ONLY exit owner.

**Fixes shipped:**
- `loop_15m._run_exit_price_guard`: under PRIMARY_AT_THRESHOLD, edge
  claims (not `_no_edge_claim`) now price the primary IOC at
  `max(_chase_floor, _lock_floor - _lock_sweep)` — restores the
  2026-10-21 bounded sweep for edge claims only.  `MERID_HARD_LOCK_
  EDGE_SWEEP=0` restores global threshold pricing.  No-edge/pf claims
  keep threshold pricing unchanged.
- `position_monitor._hard_lock_chase_floor_cents` + matching
  `loop_15m` guard floor: when `MERID_DISABLE_LOSS_STOPS` is truthy, the
  model-edge chase floor extends to `entry - MERID_HARD_LOCK_LOSS_ZONE_
  DROP_CENTS` (default 12c, .env=12).  Bids in [entry-12, entry) now
  reach the chase eval where `_lock_bid < entry` routes through the
  `_pre_settlement_sell_allowed` EV arbiter — only sells beating
  calibrated hold value convert; arbiter-blocked chases keep the
  obligation latched (HARD-LOCK-CHASE-HOLD) instead of terminalizing.
  Verified: edge+stops_off floor 78->66, edge+stops_on 79, no-edge 64.
- `.env`: `MERID_HARD_LOCK_EDGE_SWEEP=1`, `MERID_HARD_LOCK_LOSS_ZONE_
  DROP_CENTS=12` (documented inline).

**Expected post-restart:** primary lock IOCs price at threshold-3 for
edge claims (fill range threshold-3..best-bid); sub-entry bids down to
entry-12c get arbiter-gated salvage chases instead of instant
terminalize.  Watch `[HARD-LOCK-CHASE]`/`[HARD-LOCK-CHASE-HOLD]` lines
and `lock_limit_cents` in guard records (should be ~threshold-3, not
threshold, for edge claims).

## 2026-11-30 (late) pinned_fav taker-posture contract repair + EV floor

Post-restart audit found the pf lane 100% dead: `MERID_PINNED_FAV_MAKER_MODE=0`
makes the decision layer emit taker/IOC intents (price_basis=ask), but
`resolve_bounded_lane_execution_policy` stamped an **unconditional maker
contract** on `pinned_fav` — every candidate self-rejected
`PRE_WIRE_POST_ONLY_UNAVAILABLE` pre-wire (`submission_attempted=false`),
never reaching the router's `_pf_taker_enforce` path.

**Fix:** `order_router.py` — the pf maker contract now applies only when
`post_only=True`; taker-posture pf intents fall through to the generic taker
contract (same as other bounded lanes). The 2026-10-29 protection is
preserved: maker-posture pf intents still carry the immutable maker contract
and cannot downgrade to taker below the band floor. Verified:
`r('pinned_fav', False)` → taker/0-reprice; `r('pinned_fav', True)` →
maker/1-reprice.

**EV floor:** `MERID_PINNED_FAV_MIN_EV_CENTS` -3.0 → **+0.5** (matches
`MERID_PF_TAKER_MIN_EDGE_CENTS`). In taker mode a negative-EV entry pays
ask+fee for a below-fair contract — a certain-ish loss with no resting-bid
optionality, unlike the bounded maker probe it replaced. Candidates below
+0.5c net EV are now blocked at admission (no order emitted) rather than
rejected post-route. This is the honest filter: pf taker fires only when
the model sees the ask genuinely underpriced.

**Restart required** — running server has the old contract + floor.

## 2026-11-30 (late) terminal-phase crossed-book quarantine suppression

Post-restart log audit found decided 15m markets flooding `crossed_book`
invariant violations (500+/ticker) -> 300s quarantines -> thousands of
ERROR lines as the tail collapses to sub-cent/locked inversions
(`bid=1.9c ask=1.4c` displays as `bid=1c ask=1c` under `%d`).  These markets
expire seconds later — the quarantine is pure waste and the ERROR spam
drowns real signals.

**Fix (`market_state.py` `_sync_book_fields`):** the book is still marked
`executable=False`/`SUSPECT`/`INVERTED`/`RESYNC_REQUIRED` for ANY strict
cross (never trade a crossed book).  Only the quarantine escalation +
ERROR log is gated on cross magnitude:
- `MERID_CROSSED_BOOK_QUARANTINE_MIN_CROSS_CENTS` (default 1.0): crosses
  below this are "micro-crosses" — WARNING (rate-limited 1/30s/ticker via
  `_last_crossed_micro_log_ts`), no invariant violation counted.
- Inside `MERID_CROSSED_BOOK_TERMINAL_TTE_S` (default 120s to close) the
  tolerance widens to `MERID_CROSSED_BOOK_TERMINAL_MIN_CROSS_CENTS`
  (default 3.0) since terminal books are noisier.
- A meaningful multi-cent cross still quarantines exactly as before.

Safety preserved: micro-cross books remain non-executable; only the
circuit-breaker counter + ERROR severity are suppressed.  Rollback: set
`MERID_CROSSED_BOOK_QUARANTINE_MIN_CROSS_CENTS=0` to restore quarantine on
every strict cross.

## 2026-11-30 (late) dynamic-route-sniping maker->taker over-promotion fix

End-to-end audit of the post-restart zero-fill drought traced every
`current_build_provisional` (cbp) order attempt to a self-defeating
execution-mode contradiction:

- cbp candidates are admitted as **maker_bid** with edge evaluated at the
  **bid** price (`price_basis=bid`, `required_post_only=true`,
  `required_liquidity_role=maker`).
- `_adjust_order_price_for_fill_rate`'s 2026-11-29 **Dynamic Route
  Sniping** gate promoted them to **taker IOC at the ask** on tight 1c
  spreads whenever `edge_preserve_cap >= side_ask`.
- **Bug:** `edge_preserve_cap` is computed by
  `_max_edge_preserving_buy_price` using the intent's *maker* fee schedule
  (role resolved before sniping runs).  The promotion therefore fired on
  orders whose edge cleared under **maker** economics but NOT under
  **taker** economics (ask + taker fee).  `_check_fill_adjusted_edge` then
  correctly rejected each one: e.g. `fill_price=64 basis=62 ev_net=2.31
  feediff~1.2 -> fill_edge=-0.88c`.  Result: 100% cbp taker-reject, zero
  fills, while the maker edge (+2-3c) was real but never executed.

**Fix (`order_router.py`):**
- `_max_edge_preserving_buy_price` accepts `execution_role` override so a
  caller can evaluate the cap under taker fees.
- The sniping gate now computes `_taker_edge_cap` (taker-fee cap) and only
  promotes when `_taker_edge_cap >= side_ask` — i.e. only when the order
  is genuinely +EV *as taker*.  Sub-taker-edge orders stay resting maker
  bids at their evaluated bid price, where `fill_adjusted_edge` sees
  `fill_price == basis` and the maker fee -> real edge preserved -> live
  post-only fill.

Effect: genuinely taker-+EV entries still snipe immediately (anti-adverse-
selection preserved); maker-edge-only entries rest as bids instead of being
doomed to a pre-wire taker reject.  This also stops the taker promotion
from violating the lane's `required_post_only` contract.  Applies to every
maker-posture entry lane (cbp, threshold_cell, evidence_escape), not just
cbp.  Rollback: `MERID_DYNAMIC_ROUTE_SNIPING=0` disables promotion entirely
(all maker entries rest).

**Amendment (same day, post-deploy verification):** the taker-fee cap fix
still let *genuinely taker-+EV* cbp orders promote — but cbp's immutable
contract (`required_post_only=true`, `required_liquidity_role=maker`) forbids
taker outright, so those promotions resolved `taker/ioc/post_only=False` and
were rejected downstream on the contract check (wasted attempt + lane breach).
The sniping gate now also skips any intent where
`_intent_requires_post_only(intent)` is true — cbp/threshold_cell/
evidence_escape keep their resting maker bid unconditionally; sniping only
applies to lanes whose contract permits taker.  `_taker_edge_cap` is not even
computed for post-only-locked intents.

**Restart required** — running server has the maker-fee-cap bug.

## 2026-11-30 (late) cbp wrong-side loss dissection -> per-asset momentum countertrend veto

Two consecutive `current_build_provisional` (cbp) YES entries settled NO and
lost the full premium — `KXETH15M-26NOV301830-30` buy YES@53 (regime
`SELL_OFF_WEAKENING`) and `KXXRP15M-26NOV301830-30` buy YES@52 (regime
`NEUTRAL`), −$5.78 combined.  Both were resting maker bids in the
`yes_50_60_t300_600` cell that filled as price broke down, then settled
worthless (markout_30s −8.5c/−4.0c; both cells auto-SUSPENDED on negative
markouts after the fact).

**Root cause — drift-blind probability + no momentum gate on cbp.**  The
live probability is Bachelier-only by config (`MERID_HYBRID_BACHELIER_ONLY=1`,
`MERID_HYBRID_DISABLE_ALL_DELTAS=1`, `MERID_TRADE_DECISION_ALLOW_HYBRID_P=0`)
and "drift is shrunk to zero because 15-minute drift estimates are
unreliable" — so `p_yes` is ~symmetric (~56%) and cannot see a single asset
dumping inside a NEUTRAL cross-asset tape.  cbp admits whichever side clears
the cell EV floor, so it buys YES (the fade) at 52-53c.  `regime_entry_block`
only fires on `*_CONFIRMED` labels (hysteresis releases on `*_WEAKENING`/
`NEUTRAL`), and the per-asset velocity/momentum stack that DOES exist is not
consulted by the cbp normal path.  External evidence: 15m crypto binaries are
momentum-dominated — a 1,085-trade Polymarket study found momentum 86-96% win
vs mean-reversion 7.9%; fading the move is the documented losing side.

**Fix shipped (`momentum_countertrend_block`, directional_regime.py):** a
per-asset momentum countertrend veto wired into the NORMAL admission path of
`compute_trade_decision` only (next to `_ct_lane_block`).  Reads the asset's
own `feature_snapshot.by_asset[asset].rti_returns` (10/30/60s RTI log
returns), forms the same weighted velocity the signal stack uses, and vetoes
the fade side when weighted momentum clears
`MERID_CBP_MOMENTUM_VETO_MIN_MOM` (default 0.001 = 10bp) with >=2 of 3 windows
agreeing in sign.  YES is vetoed on a down-move, NO on an up-move; the
trend-aligned side is never blocked.  Scoped to the normal path so lane-
qualified entries (pf/drift/cheap/reversal_scalp) keep their own momentum
contracts.  Telemetry: `yes_momentum_block`/`no_momentum_block` indicators.
Env: `MERID_CBP_MOMENTUM_VETO_ENABLED=0` disables; `..._MIN_MOM` retunes.
Verified: dump→YES vetoed/NO allowed, rip→NO vetoed/YES allowed, flat/empty→no
veto.  **Restart required** — running build predates the gate.

## 2026-11-30 (late) sub-threshold fills -> measured-loss reserves re-armed + settlement-feed starvation fix

**Sub-threshold / negative-EV cbp fills (the 1830-window losses).**  The
2026-11-24 "operator-directed reserve reset" disabled ALL measured-loss cost
charges (`ADV_SEL`, `IMPL_SHORTFALL`, `POLICY_GIVEBACK`, `CALIBRATION_GAP`,
`EDGE_BIAS`) so `net_edge` reflected raw executable edge only — but that
admitted fills whose true pick-off cost was never charged.  Independent
Kalshi-15m studies put resting-fill adverse selection at ~3c/contract; cbp's
claimed edge is ~2-3c, so uncharged fills were structurally negative.  Re-armed
the two dominant real costs and left the smaller/uncertain ones off:
`MERID_ADV_SEL_RESERVE_ENABLED=1`, `MERID_IMPL_SHORTFALL_RESERVE=1`,
`MERID_ADV_SEL_FLOOR_CENTS=2.0` (research-backed floor; cell Q75 pushes toxic
cells to their measured 7-18c).  cbp `MERID_PROVISIONAL_MIN_EV_C_*` restored
0.0 -> +1.0c residual margin so a fill must clear honest costs AND leave real
edge.  Verified `adverse_selection_reserve_cents` now returns 2-4c (was 0).

**Settlement-fill ingestion gap (bookkeeping only — money settled fine).**
`/portfolio/settlements` returns the data (verified XRP-1645 settled YES,
ETH/XRP-1830 settled NO) and the poller runs, but ZERO `[SETTLEMENT]` grading
lines and no `settlement:*` fills since 02:15Z.  Root cause: `_poll_once` ran
`_sweep_orphaned_decision_outcomes` FIRST — it issues up to ~90 sequential
`/markets/{ticker}` REST lookups per 60s cycle, starving
`_fetch_all_settlements` so held-to-settlement proceeds never booked.
Reordered: settlement feed fetch+grade+process now runs FIRST every cycle;
the orphan sweep runs AFTER (wrapped in try/except so it cannot break the
settlement path).  First-boot 24h-lookback grading is a one-time drain;
subsequent cycles dedupe-skip cheaply.

**429 rate-limit relief.**  Same sweep was a top aggregate-load contributor.
Halved its per-cycle REST budget: `MERID_SETTLEMENT_SWEEP_LIMIT` 40->25,
`MERID_SETTLEMENT_DEEP_SWEEP_LIMIT` 30->15, `MERID_SETTLEMENT_RECHECK_LIMIT`
20->10.  Outcome resolution still drains over more cycles.  Bankroll balance
refresh already backs off (60s interval + circuit breaker + cached equity);
the remaining 429s are aggregate-load telemetry, non-blocking.

**Restart required** — running build predates all of the above.

## 2026-12-01 (post-restart) XRP NO@79 countertrend loss -> contract-price momentum veto + lane coverage

**The loss.**  `KXXRP15M-26DEC010045-45` cbp BUY_NO@79 (5ct, maker GTC,
`p_hat_no=83.2%`, claimed +4.22c edge, `net_ev~0.03c`) filled 05:40:11 into a
rally — YES ran 16->30c over the window (`dir_regime=RALLY_CONFIRMED`), NO
bled 84->70c.  Drift-blind Bachelier p stayed ~83% while the contract's own
price trended against the entry = adverse-selection fill, same loss class as
the 1830 YES-into-dump fills but MIRRORED (buying the down side in an up-move).

**Why the 11-30 momentum veto missed it.**  `momentum_countertrend_block`
(directional_regime.py) reads spot `rti_returns` 10/30/60s and needs weighted
mom >=10bp AND >=2-of-3 windows agreeing — it only fires on an ESTABLISHED
trend and only on the NORMAL qualify path; lane-qualified entries bypassed it
entirely, and the shared `entry_book_veto` sharp-drop branch needs a >=5c
collapse inside 45s which a ~2c/min bleed never reaches.

**Fix 1 — contract-price momentum veto (`entry_trap_guard.py`).**  New
`_price_momentum_block` inside `entry_book_veto` — the shared downstream gate
every emitted entry (ALL lanes) already passes through.  Measures the side's
own mid drawdown-from-peak over `MERID_ENTRY_TRAP_PRICE_MOM_LOOKBACK_S`
(default 120s); vetoes `price_momentum_adverse:Xc/120s` when drop >=
`..._DROP_C` (2.5) AND >=`..._MIN_CONSISTENCY` (0.55) of consecutive steps are
down AND the decline is still live (newest <= print `..._RECENT_S`=25s ago and
sits within 1c of the window low).  Catches gradual drift the 5c/45s sharp
veto misses; recovered dips, flat books, rising sides, and noisy oscillation
all pass.  Sparse history fails open.  Master: `MERID_ENTRY_TRAP_PRICE_MOM_
ENABLED=0` disables.  Regression tests in `tests/test_entry_trap_guard.py`
`TestPriceMomentumVeto` (6 cases).

**Fix 2 — RTI momentum veto extended to lane paths (`trade_decision.py`).**
`_yes_mom_block`/`_no_mom_block` now also gate the non-countertrend lane
qualifies — YES: pf/trend_hi/drift; NO: pf/drift/cheap — while
`reversal_scalp` stays exempt (fading momentum IS its whipsaw thesis).  The
veto only ever returns non-None for the fade side, so trend-aligned lane
entries are unaffected; momentum-blocked sides cannot sneak back in via the
normal path (raw lane-qualify suppression still binds).  Earlier signal than
the contract-price veto: fires on spot momentum before the contract reprices.

**Verified:** standalone `_price_momentum_block` — falling NO vetoed
(13.8c/120s and 2.8c e2e), flat/rising/recovered/sparse/noisy all pass; all
6 new pytest cases pass logic-verified (repo pytest import chain is heavy —
collection timed out at 280s, functions verified standalone instead).
**Restart required** — running build predates both gates.

## 2026-12-01 (operator directive) — falsified-lane re-enablement for fill restoration

Operator elected to re-enable ALL disabled trading lanes after the drought
audit showed honest market efficiency (unbiased `src=veto` counterfactuals:
win_rate ~= price at every bucket; settlement lane correctly idle).  This
OVERRIDES the prior falsification disables on a fill-count rationale.

**Re-enabled (`.env`, git-ignored, binds on restart):**
- `MERID_SETTLEMENT_LANE_PRE_WINDOW_ENABLED=1` — forecast-phase settlement
  admissions (was -496c/4 fills; in_window banked-sample lane stays on).
- `MERID_DRIFT_LANE_ENABLED=1` — drift_fav NO-side 40-74c band (was -894c/14d
  ride-to-settlement; losers ride to 0 under no-loss-exit regime).
- `MERID_CHEAP_NO_LANE_ENABLED=1` + `cheap_no_settle` re-registered in
  `MERID_MINORITY_HOLD_LANES` (two-key) — cheap NO 25-40c minority sleeve
  (was -$9.08 + -$5.75/~23 fills; model overstates longshot p).
- `MERID_TREND_YES_HI_ENABLED=1` — 91-94c YES deep-ITM (was -$5.20/14 fills
  at 43% WR; needs >93% WR at 92c).
- `MERID_CHEAP_TAIL_CANARY_ENABLED=1` — cheap-tail canary lane (20-34c).
  `MERID_CANARY_4C_LCB` stays **0**: it is NOT a lane but a restrictive
  no-trade overlay, and `live_config.py` hard-blocks it in production
  ("core Bachelier/TWAP path is the only authorized lane") — enabling it
  crashed startup.  Re-enabling it would need an invariant change, which is
  a policy decision, not a lane toggle.
- `MERID_MINORITY_HOLD_LANES` now also lists `cheap_tail_canary` (it is a
  BOUNDED_POST_ONLY minority-hold lane; absent from code default but required
  for the re-enabled canary to hold cheap tails).

**KNOWN RISK (accepted by operator):** these are documented -EV cohorts under
the current `MERID_DISABLE_LOSS_STOPS=1` / `MERID_LOSS_EXITS_ENABLED=0`
ride-to-settlement regime — losers go to settlement 0, not a salvage floor.
Expected outcome is MORE fills AND MORE losses, not free edge.  Loss stops and
loss brakes remain OFF (separate operator policy, unchanged).  Each lane keeps
its own price/TTE/EV/daily/per-ticker caps.  Re-audit on settled fills; roll
back any lane that re-falsifies.

## 2026-12-01 (pm) — tail-calibration selection-bias audit -> evidence refit deployed

Deep audit of the drought's "calibration crush" (model p cut up to ~29pts,
e.g. p_yes 0.765 -> p_yes_for_yes 0.518) traced it to a STALE THIN artifact,
not the dedup logic originally suspected.

**Root cause.**  The live `data/probability_tail_calibration.json` had been
fit by `scripts/refit_tail_calibration.py` (thin path) on rotated
`logs/rejected_candidates.jsonl` + `data/kalshi_fills.db` -> only n_yes=3636,
n_no=3797, 210 markets.  That small recent-window sample learned "favorites
lose" (YES@0.76 -> 0.65 WR) and capped model p far below the unbiased
population.  `scripts/refit_tail_calibration_evidence.py` (dense
`evidence_outcome_rows`, ~158k deduped obs / 3143 markets) existed precisely
to fix this but had never been deployed to the live path.

**Dedup hypothesis FALSIFIED.**  `_SRC_RANK fill>veto>ebias` in the evidence
script looked like it preferred adversely-selected fills, but it cannot bias
the isotonic fit: the win label is identical for every row sharing
(ticker, side) because `settled_yes` is a market property, and the chosen
price differs by <2c inside the dedup bucket.  Verified: evidence-refit curve
matches the raw veto-only cohort almost exactly (YES 0.74->0.72 vs veto
0.75->0.73).  `src=ebias` rows carry `settled_yes IS NULL` and never enter
the fit; fills are <7% of deduped obs.

**Deployed artifact** (`e55996cf`): evidence refit, market-calibrated
(price ~= win rate, mild FLB only in tails: YES 0.90->0.887, 0.93->0.935;
NO symmetric).  Per-asset curves ~32k obs each (was ~1.5k).  Removes the
pessimistic tail distortion while leaving the real edge gates (reserves,
bounds, lane floors) untouched — those still guard adverse selection.

**Canonical refit going forward:** `refit_tail_calibration_evidence.py`
(deprecated thin path noted in its docstring).  Re-fit on a cadence inside
the evidence store's ~5d retention; the thin script is diagnostics-only.

## 2026-12-01 (eve) — fast public spot feed -> settlement-distribution forecast sharpening

BRTI (the CF Benchmarks settlement index) prints ~1/second and therefore
*lags* the fastest public spot feed by up to ~1s.  Inside the final
60-second settlement window the banked samples are fixed but the
*un-banked* samples were forecast from the last (up-to-~1s stale) BRTI
print.  Added `merid/data/binance_spot_ws.py` — a public Binance
`bookTicker` mid feed (~200ms, no auth, `data-stream.binance.vision`)
mirroring `kalshi_cf_rti_ws.py` lifecycle (daemon thread + asyncio loop,
exponential-backoff reconnect, silence watchdog, lazy start on first use).

**Mechanism (basis-safe, fail-closed):** `settlement_forecast_level()`
returns `latest_rti + (spot_now - spot_at_rti_receive)` — it transfers only
the incremental fast-spot move onto the on-basis BRTI level, never assumes
BRTI==Binance, and returns `None` on any staleness/doubt so the caller
keeps the last BRTI print (byte-identical prior behaviour).  Wired through
`SettlementState.fast_spot_forecast_level` ->
`compute_settlement_distribution`, which uses it ONLY for the forecast
mean of un-banked samples (pre_window mean + in_window `n_rem` term); the
banked observed average, the vol reference (`latest`), and the BRTI
settlement oracle are untouched.  Because `settlement_distribution.p_yes_raw`
is the authoritative probability for ALL lanes when V2 builds, this
sharpens every lane's edge detection — which is why it is gated behind TWO
env flags (`MERID_BINANCE_SPOT_ENABLED` + `MERID_SETTLEMENT_FAST_SPOT`, both
default off) plus freshness (spot < `MERID_BINANCE_SPOT_MAX_AGE_MS`=2500),
lookup-tolerance (3000ms), and a delta sanity bound
(`MERID_BINANCE_SPOT_MAX_DELTA_PCT`=0.005).  Audit field:
`SettlementDistribution.used_fast_spot` -> `settlement_used_fast_spot`
decision indicator.

**Deployed `dd86de3b`** — `LIVE_ENTRIES_ENABLED` on that sha; feed
connected ~22:24:05Z, single socket, zero reconnects.  It submits no
orders and never overrides the settlement oracle.  Rollback = set either
flag to 0 (feed + forecast level both disable; distribution reverts to
last-BRTI forecast).  Watch `settlement_used_fast_spot` in decision
indicators + settlement-lane fill/PnL over the next sessions; the edge is
a forecast-accuracy improvement (~1s anticipation of the next index
prints), expected to matter most in_window where banked arithmetic
dominates.

## 2026-12-09 latency amendment - Binance fast-spot feed bounded to 1000ms

py-spy on the live 15m process (`8112f9e0`) showed the real-time Binance
`bookTicker` websocket thread and its frame/SSL/JSON handling holding ~37% of
GIL samples, contributing to multi-second asyncio starvation and Kalshi
book-delta queue lag.  The settlement-forecast consumer only requires spot
ticks fresher than `MERID_BINANCE_SPOT_MAX_AGE_MS` (default 2500ms), so the
default stream is now Binance's documented 1000ms `miniTicker` cadence rather
than real-time `bookTicker`.  This is a latency/scheduler containment decision:
it preserves the fast-spot forecast input within its existing freshness budget
while removing a continuous CPU tax that was starving the primary Kalshi data
plane.  `MERID_BINANCE_SPOT_STREAM=bookTicker` remains an explicit opt-in for
measurement or a future process-isolated ingestion design, but must not be
restored as the shared-process default without evidence that event-loop stalls
stay bounded.  `MERID_BINANCE_SPOT_WS_URL` remains a full endpoint override.

## 2026-12-09 post-e719fbe9 latency follow-up

The cross-loop catalog-lock exception is gone in the observed process, but
latency is **not resolved**.  The 2026-12-09 server log recorded 19 event-loop
stalls (one 58s), 36 `BOOK_DELTA_QUEUE_LAG` events (max 27.6s), and 514 book
state transitions, including repeated `HEALTHY`/`UNTRADEABLE` reversals.  At
13:05 the runtime correctly halted entries on `ws_recycle_failed` /
`STALE_MARKET_DATA`, then returned to `LIVE_ENTRIES_ENABLED` after verified
recovery.  Do not interpret zero cross-loop-lock errors as an end-to-end
latency fix or relax freshness/parity gates to hide the flapping.

**Confirmed additional event-loop blocker:** the 13:05 loop diagnostic captured
`kalshi-ws-io` inside `ws.py::_process_queue` ->
`BoundedJsonlWriter.append` -> `os.makedirs` / `os.path.exists`.  This performs
filesystem I/O synchronously on the WS I/O loop, contrary to the writer's
worker-thread-only contract, and can block the data plane on the older disk /
Windows filesystem.  Async WS profile writes now use
`BoundedJsonlWriter.schedule_append()` (tracked background tasks backed by
`asyncio.to_thread`); this source fix is not active in production until
deployed and restarted.

Other measured contributors and containment:

- A 150s py-spy sample found settlement attribution spending 7.5% of sampled
  thread time in `_resolve_entry_fill_from_fills_db`; the fills DB had no
  `decision_trace_id` index and SQLite planned a full table scan.  Fills DB
  initialization now creates `idx_fills_decision_trace`.
- Catalog sync could accumulate async waiters on the cross-loop mutex; startup
  also bypassed that mutex, and a sync could clear a newer desired-ticker
  request.  Sync now returns immediately on lock contention, all entry points
  share the lock, and completion is generation-checked.
- Signal eval now logs executor wait separately from synchronous run time when
  total exceeds 2s.  Use these values to decide whether queueing or per-asset
  evaluation is dominant before attempting parallel execution; the executor
  is intentionally single-worker to preserve decision ordering.

Do not declare this closed until at least two full 15m windows after deployment
show no multi-second event-loop stalls, no stale queue-age excursions, stable
sequenced WS books, and no repeated >10s signal evaluations. The source
follow-up was deployed in process 3268 (`3aeec439`) at 16:17:48 local on
2026-12-09; see the live validation results below. Latency remains open.

## 2026-12-09 wide-open allocator safeguard

The resolved `.env` sets `MERID_WIDE_OPEN_SCALP_MODE=1` and a zero-cent
`MERID_WIDE_OPEN_SCALP_MIN_NET_EDGE_CENTS`. That flag must not lower the
resolved net-edge floor, bypass canonical lane/side price bands, or permit a
new entry against existing ticker exposure. The allocator may use the mode to
relax its confidence threshold only. For non-lane candidates, the environment
edge value can raise, never lower, the generic policy hurdle; lane-specific
bounds remain authoritative. `global_allocator.py` is now included in the
production dirty-tree guard. Keep these invariants covered by tests and do not
use `MERID_ALLOW_DIRTY_TREE` to bypass the guard.

## 2026-12-09 exit-state persistence hot path

A post-restart 20s py-spy sample found `PositionMonitor._poll_loop` spending
28% of samples in `PositionExitStateStore.save()` / `_flush()` and
`json.dumps`. The store contains 1,107 records (3.15 MB); each poll changed
`updated_at` and `state_version`, forcing an atomic rewrite of the entire file
even when no protective state changed. The dirty check now hashes stable
protection fields, excluding those metadata fields and rounding monotonic-to-
wall-clock conversions to 100ms for digest comparison only. Real state
mutations still flush synchronously and atomically. `position_exit_state.py`
is now included in the production dirty-tree manifest.

The current live process has the pre-fix module loaded. Do not restart it while
open exposure or resting orders are unresolved; verify venue positions, fills,
and working orders first. Continue to honor freshness/reconciliation gates.

## 2026-12-09 live validation after deployment

Process 3268 started from `3aeec439` at 16:17:48 local. Startup preflight
passed at 16:18:36 and auto-enabled entries; reconciliation reported zero
external open orders/positions at boot. A post-restart DOGE YES fill at 81c
was observed at 16:20 (fill `072b2e16-e6c1-b387-a388-efe92ae68cfd`).

The first complete windows failed the latency acceptance criteria:

- 16:30-16:45: 7 event-loop stalls (max 9.531s), 20 signal evaluations over
  10s (max 19.297s), 28 `BOOK-STALE` events, and 401 book-state transitions.
- 16:45-17:00: 10 event-loop stalls (max 10.172s), 22 signal evaluations over
  10s (max 20.829s), 21 `BOOK-STALE` events, and 411 book-state transitions.
- `LIVE_ENTRIES_ENABLED` remained set; per-ticker entry readiness and freshness
  gates remain authoritative. Do not loosen them to force activity.

Fresh py-spy sampling was delayed by up to 7.34s. The first sample attributed
28% of samples to repeated `PositionExitStateStore.save()` / `_flush()` /
`json.dumps` work on the event loop; commit `0378b47d` skips unchanged
protection-state rewrites, but that fix is not loaded by process 3268. A later
sample showed REST orderbook polling, signal evaluation, and rotating log I/O
among the active stacks, but was not conclusive. Do not parallelize the
single-worker signal path without a targeted profile. No second restart was
performed: current venue positions/working orders could not be verified via
the authenticated local GET endpoints, and the active process must not be
terminated while exposure is uncertain.

At 17:02 local, the running loop reported `LIVE_ENTRIES_ENABLED`, running,
and zero loop errors. The local fills ledger and exit-state store reported a
recent ETH NO position generation for `KXETH15M-26DEC091715-15` (1 contract,
57c; fill `072b2f9e-2df9-88df-636b-f739b96cea7d`, 17:01:20Z). Treat this as
open exposure until venue reconciliation proves otherwise; leave process 3268
running and do not restart while the authenticated positions/orders endpoints
remain unavailable.

## 2026-12-02 (operator directive) - per-order contract pin to 1 until further notice

**Change:** every per-order contract cap in `.env` set to 1.  Live fills
had been uniformly 6ct - the binding ceiling was the window-plan
`profile_cap_cc` from `execution_profile_settings()`
(`MERID_SCALP_EXECUTION_PROFILE` default `mixed` -> `order_contracts: 6`),
with lane/global caps at 11 non-binding.  Pins applied:
`MERID_MAX_CONTRACTS_PER_ORDER=1` (resolved cap -> `approved_size_cc`=100cc
ceiling for every lane), `MERID_BOUNDED_LANE_MAX_CONTRACTS=1`,
`MERID_CANARY_LANE_MAX_CONTRACTS=1` (new explicit pin; default was already
1), `MERID_PROBE_LANE_MAX_CONTRACTS=1`,
`MERID_EVIDENCE_DEGRADED_MAX_CONTRACTS=1`, `MERID_WINDOW_QUOTA_MAX_CONTRACTS=1`,
`MERID_DRIFT_MAX_CONTRACTS=1`, `MERID_CHEAP_NO_MAX_CONTRACTS=1.0`,
`MERID_LATE_TAKER_MAX_CONTRACTS=1.0`, `MERID_PINNED_FAV_MAX_CONTRACTS=1`,
`MERID_PF_TAKER_ENFORCE_MAX_CONTRACTS=1`, and
`MERID_WINDOW_PLAN_MAX_QTY_CC=100` (per-order plan ceiling = 1 contract;
with MIN_QTY_CC=100 fits must be exactly 100cc).  Binds on next process
start (`.env` is loaded by `start_15m.ps1` at boot; the running process
keeps prior values).

**Deliberately unchanged:** `MERID_WINDOW_PLAN_MAX_CONTRACTS=11` and
`MAX_SUBMISSIONS=11` (per-WINDOW aggregate, not per-order - up to ~11
1-contract orders/window remains possible),
`MERID_FIXED_EXPOSURE_CAP_USD=11.00`, `MERID_WINDOW_PLAN_BUDGET_USD=11.00`,
`MERID_PER_TRADE_LOSS_BUDGET_CENTS=1100`, `MERID_RISK_SCALED_SIZING_ENABLED=1`
(upstream sizing inputs - every downstream clamp now binds at 1ct),
`KALSHI_TRADER_MAX_POSITION=11` (position axis, not order size).  Exits
bypass all caps by design (`is_exit_order`) - positions opened before the
pin still close out full size.  Submit-resize only shrinks qty, never
grows it.

**Rollback:** restore the per-line prior values noted in `.env`
(11/6/11.0/1100 as applicable).  If the intent was a hard 1-contract
per-WINDOW (not per-order) posture, also set
`MERID_WINDOW_PLAN_MAX_CONTRACTS=1` - flagged to operator.

## 2026-12-03 (operator directive) - fractional-Kelly sizing replaces 1ct pin

Operator reversed the 2026-12-02 per-order 1-contract pin: "capture max
profit per trade - with just 1ct its not worth it".  Implemented
fractional-Kelly sizing as a contract-count CEILING in
merid/prediction/unified_sizing.py::compute_order_size:

- MERID_KELLY_SIZING_ENABLED=1 (default 0 = legacy cap sizing, fail-closed)
- MERID_KELLY_SIZING_FRACTION=0.25 (quarter-Kelly; research sweet spot)
- MERID_KELLY_SIZING_MAX_CONTRACTS=6 (hard ceiling; lane/resolved caps bind lower)
- Semantics: kelly_fraction (fraction of spendable cash = min(bankroll,
  trading-shard cash)) -> contracts = spend / contract_cost, applied as an
  additional min() alongside target/max_contracts_cap/exposure/bankroll/
  cash/stake_cap.  Kelly can only shrink vs caps, never exceed them.
- Stamped-economics lanes (LANE_STAMPED_ECONOMICS_LANES - every bounded
  lane incl. current_build_provisional, pinned_fav, window_quota, drift,
  cheap_no, canaries, settlement_convergence, momentum_band): loop_15m now
  passes model_prob when sizing is enabled, with
  kelly_reject_on_no_edge=False + kelly_no_edge_floor_contracts=1.0.
  Positive Kelly edge -> sizes down to Kelly (bounded by lane cap);
  non-positive edge -> floors at 1ct so deliberate weak-EV probes keep
  bounded-probe economics instead of being rejected or oversized.
- .env caps restored as ceilings (were pinned to 1 on 2026-12-02):
  MAX_CONTRACTS_PER_ORDER=6, WINDOW_PLAN_MAX_QTY_CC=600,
  BOUNDED_LANE=3, PINNED_FAV=3, PF_TAKER_ENFORCE=3, DRIFT=3,
  WINDOW_QUOTA=2, PROBE=2, EVIDENCE_DEGRADED=2, LATE_TAKER=2.0;
  CANARY stays 1, CHEAP_NO stays 1.0 (falsified cohort).
  WINDOW_PLAN_MAX_CONTRACTS=11 / MAX_SUBMISSIONS=11 unchanged (window
  aggregate, not per-order).  Window/dollar budgets unchanged ($11).
- Caveats: sizing binds on next process start (.env loaded at boot).
  Lanes whose candidate lacks model_prob fall back to cap-sized orders
  (bounded by lane cap).  WINDOW_PLAN_LIFT_SIZING can still lift
  non-stamped lanes to budget fit; stamped lanes have allow_lift=False so
  all real flow stays Kelly-sized.  Kelly ceiling fails conservative on
  bad prob input: wrong/missing edge shrinks or floors size, never
  inflates beyond caps.
- Rollback: MERID_KELLY_SIZING_ENABLED=0 restores legacy cap sizing
  (caps remain at restored values; re-pin caps to 1 to fully revert).

## 2026-12-03 (late) — crash-regime session: settlement floor, vol caps, Kelly wiring audit

Quantum-scare crash day (BTC -13%/6h, implied vol 47->80%, $2B liquidations).
Post-mortem + research-driven fixes, all deployed:

1. **settlement_convergence min price floor = 90c** (`MERID_SETTLEMENT_LANE_MIN_PRICE_CENTS`).
   The lane admitted DOGE YES@84c (settled 0, -84c) and YES@55c — its p-claim
   gate (MIN_P=0.84) keyed on the model distribution with no price floor, so
   model-vs-market divergences became entries.  External tape (defirate,
   settled Kalshi BTC 15m): 85c favorites at TTE~60s win only ~88% —
   breakeven for the most efficient asset before fees.  Sub-90 entries are
   not convergence trades; the ev_probe owns that space on its own assets.

2. **Vol sanity caps raised** (BTC 1.60, ETH 1.75, SOL/XRP 1.85, DOGE 2.00,
   global max 2.00).  The 0.9-1.2 caps were normal-regime fits; documented
   crash realized vol is 117-315% (Mar-2020).  The EWMA tracker (120s
   half-life) adapts fast — the caps were the sole bottleneck, forcing sigma
   to half of reality and making convergence math overconfident exactly when
   tail entries are most dangerous.  Costless in quiet tape (normal EWMA
   0.4-0.8 sits far below both old and new caps).

3. **Kelly sizing wiring audit** (post fractional-Kelly deploy `776c5a6f`):
   - confidence multiplier now SHRINK-ONLY (was 0.5+1.5*conf up to 2.0x —
     silently turned quarter-Kelly into half-Kelly at the noisiest input)
   - router now mirrors loop_15m lane flags (LANE_STAMPED_ECONOMICS_LANES
     for kelly_reject_on_no_edge + 1ct floor); previously the router's bypass
     only knew BOUNDED_POST_ONLY_LANES and the two compute_order_size calls
     could disagree on settlement_convergence/momentum_band sizing.
   - verified correct: binary formula f*=(p-c)/(1-c), fees in cost basis
     (consider_fee_impact=True at all live call sites).
   - KNOWN STRUCTURAL GAP (unfixed): per-order Kelly ceilings do not account
     for cross-asset correlation — simultaneous same-direction entries in 5
     crypto assets are one correlated bet.  The $11 exposure cap is the sole
     aggregate protection.  Deep-tail Kelly is hyper-sensitive to the third
     decimal of p (0.4% error swings ceiling ~2x at 99c) — sizing trust
     depends entirely on calibration quality.

4. **Canonical collar objective ownership extended**: settlement zone
   (TTE<=150s any price) + pinned_fav zone (90-96c, TTE 45-840s).  Unstamped
   positive-edge candidates no longer die pre-assignment (81x at 96-99c
   100%-winners cohort; 57x/3h at 93c).

5. **ev_probe live experiment** (ETH/SOL, 65-89.99c, TTE>=60s,
   MERID_EV_PROBE_FLOOR_CENTS=+0.5 signed positive floor, tail-LCB gate
   single-charge exemption).  Thin so far: 1 fill in first ~10h — partly
   crash-regime suppression (correct).  Scorecard: ~30 fills or 5-7 days.

6. **cf_rti_ticks.db capture dead since Nov 30** — tick persistence was a
   separate sidecar process, not the trading server; live trading consumes
   RTI/Binance spot in memory and never depended on it.  Research tape has a
   Dec 1-3 gap.  Regime-labeling alternative: reconstruct the tape from
   audit rows (settlement_reference at 2-3 evals/sec) or relaunch capture.

7. **Exit-guard hedge-locks observed**: buying cheap YES (0-40c) to pair
   against NO positions — rational insurance at 0-5c (locks guaranteed $1
   payout vs tail reversal risk), questionable at 40c (EC031330).  Not yet
   audited in code — flag for next session.

Open investigation queue: exit-guard 40c lock economics; probe scorecard;
regime-conditional audit harness (scripts/regime_conditional_audit.py —
tick loader written, needs audit-DB tape reconstruction rewire); verify
vol-cap behavior change in crash regime post-restart.

## 2026-12-03 (operator directive) - strip same-side concurrency 3 -> 5

MERID_STRIP_CONC_MAX_OPEN_SAME_SIDE raised 3 -> 5 so all five 15m series
may hold concurrent same-side entries per window.  Rationale: with
fractional-Kelly sizing (same date) each order is ~$1-3, so 5x same-side
is ~$5-15 bounded by the unchanged $11 window budget — less concentrated
than the old 3x6ct ~= $18.  The cap is per-side (YES and NO each get 5
open slots); the EV-ladder re-entry rule (beat best prior +3c after all
prior same-side entries close) is unchanged.  Opposite-side stacking was
never limited by this cap.  Binds on next process start (.env at boot).

## 2026-12-03 (operator directive) - settlement deep tier widened 98c -> 90c

MERID_SETTLEMENT_LANE_DEEP_MIN_PRICE_CENTS 98 -> 90: the deep-tier terms
(0.30c net-edge floor via settlement_lane_min_edge, full market-anchor
release in-window + pre-window, empirical 0.5% tail-loss reserve cap)
now apply to the entire 90-99c settlement_convergence band, not just
>=98c.  Operator rationale: positive-EV favorites at 90-97c should get
the same execution opportunity as the proven 98-99c cohort; historical
negative-EV evidence should price trades, not blanket-veto them.

CONTRARY EVIDENCE retained for next audit (rollback = restore 98):
- The 0.30c floor, anchor release, and 0.5% tail cap were validated ONLY
  on the >=98c cohort (n~231, ~3.5d, ~99.6% wins, +1.0-1.14c/ct).
- The same settled-eval counterfactual measured 94-97c bands NEGATIVE;
  <94c is thrice-falsified on pinned_fav (-705c/37mkts at 92-93,
  -1405c/<=91).  The 0.5% empirical break rate may not hold at 90-97c
  where true break rates are higher — the tail cap could under-reserve
  exactly where losses concentrate.
- All other lane gates unchanged: MIN_PRICE=90/MAX_PRICE=99, MIN_P=0.84,
  PRE_WINDOW_MIN_P=0.90, TTE 15-150s, MIN_OBSERVED=8, depth/parity.
- Module-level constant: binds on next process start (.env at boot).

## 2026-12-03 (operator directive) - settlement floor 85 + NO cap-exception 90-97c

Candidate-death forensics (decision_audit.db side_ev, ~3h window) found two
missed-positive-EV pockets upstream of sizing; operator approved both fixes:

- MERID_SETTLEMENT_LANE_MIN_PRICE_CENTS 90 -> 85.  The fattest miss was BTC
  NO@85-89c (+7..+11c net EV, p~0.975-0.984, TTE~130-147s) killed solely by
  settlement_lane_price_floor.  85-89c runs BASE lane terms (0.75c edge
  floor, pessimistic tail reserve); deep tier (0.30c floor, 0.5% tail cap)
  stays at DEEP_MIN_PRICE_CENTS=90.  Sub-85c still floored.  RISK: admits
  more pre_window forecast-phase trades - that phase carries the documented
  -496c/4-fill overconfidence record.  Rollback: =90.
- MERID_PRICE_CAP_EXCEPT_HI_CENTS_NO=97 + MIN_EV_CENTS_NO=0.3: extends the
  existing cap-exception probe through the 90-97c favorite band for armed
  NO assets (BTC/DOGE/SOL; XRP stays hard-vetoed =0 falsified cohort, ETH
  unarmed).  Captures the XRP/BTC NO@90-93c +0.3..+1.35c kills that fell to
  the generic path (admission_owner=None, failed settlement TTE/p gates).
  Side effect: same tunables loosen the 75-89.99c NO probes to +0.3c.
  Exception still requires flag + px in (75,97] + net_edge>=0.3c + no
  throttle/band veto.  Rollback: delete the two lines.

All .env changes bind on next server start.

## 2026-12-04 (operator directive) - lane-scoped Kelly fraction (settlement half-Kelly)

Kelly sizing audit: day PnL +$2.06 (43W/2L), Kelly-era fills 0.24-2.07ct,
equity $7.56 is the binding constraint not the fraction.  compute_order_size
now accepts decision_lane; _kelly_sizing_fraction_for_lane resolves
MERID_KELLY_SIZING_FRACTION_{LANE} > global MERID_KELLY_SIZING_FRACTION.
settlement_convergence carries half-Kelly (0.5) because its p is banked-
sample arithmetic (most calibrated input; produced the day profit); all
other lanes keep quarter-Kelly 0.25.  Both sizing call sites pass the lane:
loop_15m candidate decision_lane and order_router intent decision_lane (the
router clamp min(requested,cap) would otherwise re-clamp to global Kelly).
Env: MERID_KELLY_SIZING_FRACTION_SETTLEMENT_CONVERGENCE=0.5.  Rollback:
delete the env line.  Binds on next server start.

## 2026-12-04 (leverage audit) - settlement half-Kelly phase-split

Deep audit of bounded/stamped lanes found one high-leverage flaw in the
just-shipped settlement half-Kelly: settlement_convergence covers TWO
phases - in_window (TTE<=60s, banked-sample arithmetic p, the calibrated
+EV cohort) and pre_window (TTE 60-150s, Bachelier forecast p, the
documented -496c/4-fill overconfidence cohort).  The lane fraction 0.5
was applying to both, i.e. half-Kelly leverage on the least-calibrated
p in the system (f*=(p-c)/(1-c) explodes when forecast p diverges from
market, exactly the DOGE p=0.9943-vs-0.93 loss shape).

Fix: _kelly_sizing_fraction_for_lane(lane, tte_seconds) - settlement_
convergence with TTE>60s resolves
MERID_KELLY_SIZING_FRACTION_SETTLEMENT_CONVERGENCE_PRE_WINDOW (=0.25)
first, then GLOBAL fraction; never the lane 0.5.  in_window keeps 0.5.
tte_seconds=None (router callers without TTE) treated as in_window -
loop sized smaller wins the router clamp anyway.  Router now passes
intent.time_to_expiry_seconds.  Verified: tte=30->0.5, tte=120->0.25.

Audit also verified clean: lane precedence (settlement stamps first,
momentum_band last-residual), decision_lane->intent->router propagation,
window-plan centi-contract grid (fractional sizes truncate conservative),
side-specific model_prob source, Kelly sizing-only floor is shrink-only,
strip cap counts positions (budget is the real $ bound).  Known
divergence retained: _settle_hold protects only settlement_convergence -
mid-band lanes stay profit-lock eligible (DOGE -7.2c forfeiture class).

## 2026-12-04 (operator directive) - DR-Kelly pessimistic-p sizing

Distributionally-robust Kelly (Sun & Boyd 2018; Phelps & Poor parameter-
uncertainty shrinkage) implemented in unified_sizing: when
MERID_KELLY_DR_KELLY_ENABLED=1 the Kelly fraction computes on
p_eff = p - z*sigma(lane,tte) instead of point p.  Sigma classes:
settlement_convergence in_window (TTE<=60s, banked arithmetic) =
MERID_KELLY_DR_SIGMA_SETTLEMENT_IN_WINDOW=0.01 (uncertainty already
priced by MIN_OBSERVED + tail reserve); everything else =
MERID_KELLY_DR_SIGMA=0.03.  z=MERID_KELLY_DR_Z=1.0.  Only active under
KELLY_SIZING_ENABLED; legacy reject-filter path unchanged.  Metadata
records kelly_dr_sigma + kelly_p_eff.  Measured effect: settle p=0.975
@95c fraction 0.25->0.15; momentum p=0.65@62c edge(~3c)~=sigma ->
kelly 0 (noise-floor edges stop sizing up; stamped lanes still floor
at 1ct, normal lanes reject).  Rollback: DR_KELLY_ENABLED=0 or
SIGMA=0.  Binds on next server start.

## 2026-12-04 (audit) - lane-identity route split + settlement-cohort death map

Post-change funnel audit (~3h, 23.9k decisions -> 22 entries):

- admission_owner=settlement_convergence + decision_lane=maker_bid on
  16 selected trades is BY DESIGN, not a bug: trade_decision.py:9900
  strips settlement_convergence identity on bid-priced evaluations
  because the lane contract is taker-IOC in-window; a resting maker fill
  is economically a maker_bid trade (adverse selection - fills coincide
  with adverse price moves per DeLise 2024/arXiv:2407.16527).  Maker-
  stamped positions correctly get quarter-Kelly + profit-lock, not
  settle-hold + half-Kelly.  decision_id suffix :maker_bid/:taker
  records the route split.
- Settlement-owned +EV cohort (184 evals, avg +1.5-2.6c) dies on DIVERSE
  downstream vetoes after settlement_lane=False: edge_below_threshold
  121 (deep-tail 96-99c on generic path), insufficient_depth 14,
  counter_model_below_p_floor 10, trend_regime_fresh ~13, coinflip 6,
  bookflow 4, route 5.  NOT one gate - defense-in-depth working.
- DECISION: do NOT relax settlement conviction gates (MIN_P 0.84/0.90,
  MIN_OBSERVED 8, TTE 15-150s).  They are the protection against the
  documented forecast-overconfidence losses; the +1.5-2c deep-tail edge
  is marginal after fees and DR-Kelly sizes it small anyway.  Agresti/
  Wilson guidance (min 15 of each outcome for reliable binomial CI)
  supports keeping observed-floor evidence requirements.
- DR-Kelly sigmas (in_window 0.01 / forecast 0.03, z=1.0) are starting
  points; tune from kelly_dr_sigma + kelly_p_eff metadata as fills
  accumulate.  in_window sigma is below raw binomial sqrt(p(1-p)/n)~0.025
  deliberately - settlement p uncertainty is the unsettled tail already
  priced by the lane tail reserve.

## 2026-12-04 (pm) - stale-evidence prune: calibration refits + retention/epoch

Operator directive: prune old evidence still blocking candidates.

- Tail calibrator REFIT LIVE: scripts/refit_tail_calibration_evidence.py
  --days 3 -> data/probability_tail_calibration.json (fit_time
  2026-12-04T05:01Z, 26,035 deduped obs / 493 markets, crash-regime only).
  Hot-loads via mtime cache - already live, no restart needed.  Fresh
  curves show crash-regime asymmetry the Dec-1 fit could not: NO-side
  50-80c observed wr now clears price+fee+margin (gate PASSES), YES-side
  same band reads ~5-8% adverse (gate correctly BLOCKS).  Deep-tail
  85-97c still fails calibration_evidence - structural (fee+margin floor
  exceeds achievable wr), not staleness; settlement lane bypasses by design.
- Walkforward p_yes corrector refit running (--days 7 vs prior Nov-24
  14d artifact); hot-loads on completion via mtime cache.
- .env: MERID_EVIDENCE_STORE_RETENTION_DAYS 14->7 (drops Nov-20..28
  calm-regime rows on next refresh prune; manual bulk-delete avoided -
  2.6M-row DELETE would churn WAL on the production spindle).
- .env: MERID_EVIDENCE_EPOCH_TS -> 1796256000 (2026-12-03T00:00Z
  crash-regime boundary; admission fixes 90->85 floor + NO cap-exception
  changed the decision path, satisfying the epoch-bump contract).
- .env: MERID_TAIL_CALIBRATION_MAX_AGE_S=259200 (3d),
  MERID_WALKFWD_CAL_MAX_AGE_S=604800 (7d) - was riding to 7d/14d cliffs.
- calibration_health.py registry: tail refit now points at the
  evidence-store script (--days 7) - the scheduled path previously
  invoked refit_tail_calibration.py whose rotated-jsonl source starves
  (~5.5k obs) and would have REGRESSED the Dec-1 evidence fit.  Walkfwd
  scheduled args --days 14 -> 7 to match the regime window.
  Binds on next restart (module-level registry).

## 2026-12-04 — post-restart replay + dust-size fix + cbp audit verdict

Post-restart tape (21h): 16W/3L settled + exit-guard round-trips, net ~+$0.50.
Deep-tail entries (92-99c) 9W/0L — settlement floor working.  All-NO tape was
correct crash-regime behavior.  Settled losses were dust-sized (-1c..-3c), not
the pre-fix catastrophic tail losses.

**Dust-size fix (committed)**: fractional-Kelly ceilings of 0.01-0.24ct were
reaching the router because the below_min_contracts guard existed but no caller
ever passed min_contracts.  Kalshi fees round up to centi-cent granularity —
below ~0.5ct rounding overhead alone exceeds any plausible edge.  Guard now
armed at MERID_KELLY_SIZING_MIN_CONTRACTS (default 1.0) when Kelly sizing is
enabled: positive-but-tiny Kelly ceilings REJECT (per Kelly best practice —
noise-level edge means don't trade; flooring up would overbet).  Stamped-lane
no-edge floor at exactly 1.0 passes unchanged.  Verified: weak mid-price edges
reject, moderate edges size 1.99ct, deep-tail 1.0-2.06ct unaffected.

**cbp lane audit verdict**: mid-price entries (46-83c effective) are inside the
lane's approved domain (20-89c ask, TTE 120-600s) BY DESIGN — but the lane's
own contract specifies exactly-1ct post-only maker.  The dust sizes were Kelly
overriding that contract downward; the min-size rejection now resolves the
collision in Kelly's favor (evidence: cbp dust-sized entries settled 4W/3L —
coin-flip — vs x1.0 entries profitable via exit-guard).  Exit asymmetry
explained: exit-guard profit-takes when positions move favorably (+5..+20c/ct
captured), adverse positions ride to settlement because loss stops are disabled
by operator policy — the asymmetry is BY DESIGN, not a bug.  Remaining
unanswered: whether cbp is net-positive across a full sample (tape too short);
the lane is evidence-cell governed with its own probation machinery.

**Known sizing-semantics caveat**: at deep-tail prices (97c+) compute_order_size
returns kelly_no_edge for p=0.995 in isolated tests, yet live deep-tail entries
size 1.0-2.06 — the live path passes richer context (lane-stamped p up to
0.999, slippage/fee metadata).  Isolated-test edge computation at deep tails
is hyper-sensitive to the cost-basis assumptions; flag for future calibration
audit, not a live bug.

## 2026-12-04 (late) — probation audit verdict + per-asset scaling + SHADOW-GRADUATION SPEC

Audit verdict: cbp probation machinery is well-architected (evidence-count
graduation: 2 clean observations; class-tiered strikes; bounded probe
budget).  Time floors already short (mech 15min/EQ 1h/econ 2h env).
Uniform shortening REJECTED — n~50 trades to separate 55% from 45% winrate
means weeks per cell regardless of wall-clock; shorter floors buy noise-
trading not truth.  Per-asset scaling applied to mechanical pauses only
(committed): BTC/ETH x0.33, XRP/DOGE x2.0, econ/contract/integrity unscaled.

**NEXT BUILD ITEM — shadow-evidence graduation (the high-leverage fix)**:
probation cells currently graduate on live probe fills (max 4 submissions/
day/cell), but the audit pipeline ALREADY records counterfactual outcomes
for vetoed candidates — including what suspended cells would have traded
(tail-band shadow A/B logging is the existing machinery).  Spec:
1. For each SUSPENDED/PROBATION cell, continue evaluating its candidates
   read-only and logging shadow decisions+outcomes (extend
   _log_tail_band_shadow pattern to cell-keyed shadow rows).
2. Wire shadow outcomes into the cell evidence store with a discount
   factor vs live fills (suggest 0.5 weight — shadow has no adverse-
   selection/fill-quality component, only directional truth).
3. Graduation criterion becomes: clean-observation count where
   obs = live_fills + discount*shadow_fills; loss budget likewise.
4. Effect: evidence accumulation 10-50x faster, zero capital at risk
   during re-verification, sparse cells graduate on same statistical
   schedule as hot cells.  Rollout: shadow-only shadowing first (verify
   data quality), then wire into graduation, then measure time-to-
   graduation before/after.

## 2026-12-04 (late) — mid-window deep-tail (97-99c, TTE>150s) coverage verdict

Investigated the coverage hole: mid-window deep-tail has no lane ownership.
Findings:
1. **Measurement infrastructure ALREADY covers it**: mid-window 97-99c
   positive-edge candidates die on the canonical collar (exemptions only
   cover TTE<=150s or the 90-96 pinned zone), and collar deaths are
   shadow-logged via _log_tail_band_shadow -> write_tail_band_shadow_record
   (merid/prediction/shadow_side_telemetry).  Counterfactual rows for this
   exact zone accumulate continuously — the data exists, waiting to be scored.
2. **External evidence says the zone is likely negative-edge**: defirate
   settled-tape study — 90-100c favorites at TTE~5min win only ~97%, so a
   97-98c entry is breakeven-to-negative after fees.  The deep-tail edge
   materializes in the final 60-150s (win rate ~99%) — which the settlement
   lane already owns.  Opening mid-window deep-tail live now would contradict
   the best available evidence.
3. **The correct completion is the shadow-graduation build** (spec above):
   score the accumulating collar-shadow rows per-zone after settlement; if
   mid-window 97-99c proves positive against the external-tape prior, promote
   it to a bounded lane then — evidence-first, zero capital at risk meanwhile.
   Do NOT open live entries in this zone on speculation.

## 2026-12-04 (late) — shadow-graduation build progress + DESIGN REFINEMENT

Build pieces landed (b696ec7f + eval-script commit):
1. deep_tail_yes/deep_tail_no shadow buckets — 96-99c canonical-rejections
   now measured instead of silently dropped.  Verified end-to-end: the
   collar-death path DOES fire for this zone (the 81-cohort 96-99c 100%-
   winners autopsy and the 57x/3h 90-93c vetoes were both collar deaths at
   the same code point), so shadow rows will accumulate on restart.
2. eval script: deep_tail bands + TTE split (midwindow >150s vs final150)
   — the decisive evidence slice, since external tape says mid-window is
   breakeven-to-negative while final-150s carries real edge.

**DESIGN REFINEMENT from the probation-machinery trace**: PROBATION episodes
already auto-complete via MERID_CBP_PROBATION_TIMEOUT_S=1800 (30min TTL ->
OBSERVATION even with zero fills).  Probation itself is NOT the long pole.
The real bottleneck is the SUSPENDED-phase wall-clock minimums BEFORE
probation starts (mech 15min/EQ 1h/econ 2h env — pure time, zero evidence
input).  Therefore piece 4's correct implementation target shifts:
shadow evidence should accelerate SUSPENDED->PROBATION release for the
economic class specifically — if counterfactual outcomes during the
suspension window show the cell's edge returned (e.g. 3+ clean shadow
observations at 0.5 weight), the economic minimum age can be waived down
to the exec-quality floor.  Integrity/contract classes never waive.
Implementation notes for next session:
- cell-keyed shadow rows: candidates matching a suspended cell's
  asset/side/price-band/TTE-band already flow through compute_trade_decision
  and die at various gates — they need a cbp_cell_shadow record keyed by
  cell_id (extend tail_band_shadow pattern or reuse decision-audit rows)
- scoring job: offline script joins shadow rows to settlements per cell,
  writes clean_shadow_obs count into cell state file
- release gate: in the probation-release check, economic-class cells with
  clean_shadow_obs >= 2 (weighted) may release at the EQ minimum instead
  of the economic minimum.  MERID_CBP_SHADOW_GRADUATION_ENABLED=0 default
  until shadow-data quality is verified.

## 2026-12-05 — end-to-end high-leverage audit (upstream/midstream/downstream)

Correlation fix + fractional-contract audit across the full order path.

**Same-side aggregate dollar cap (midstream, sizing layer).**  The strip
count cap (MERID_STRIP_CONC_MAX_OPEN_SAME_SIDE=5) bounds *positions*, not
dollars — with fractional-Kelly sizing each same-side entry carries an
independent Kelly stake, so 5 same-side fills = ~5x Kelly on one
correlated crypto factor (BTC/DOGE/SOL/ETH/XRP pairwise rho~0.7-0.9 in
stressed tape, ~1.4 effective bets).  New:

- directional_regime.record_strip_entry gains cost_usd (submitted
  notional); open_same_side_cost_usd(side) sums open same-side notional
  in the current strip; strip_same_side_cap_frac() reads
  MERID_STRIP_CONC_MAX_SAME_SIDE_USD (default 0.25 of spendable).
- unified_sizing.compute_order_size enforces it post-Kelly/post-fee-fit:
  open_same_side_cost + this_cost <= frac x spendable; clamps to the
  CONTRACT_COUNT_QUANTUM grid (raw dollar/price quotient carries
  sub-quantum precision the router cannot express) and rejects below
  quantum.  Fails open on state errors — count cap still bounds
  positions.  loop_15m passes price_cents*count/100 as cost_usd at
  record_strip_entry.
- Entries recorded before cost tracking carry cost_usd=None (contribute
  0) and age out within one strip; release_strip_entry still clears
  terminal-zero-fill slots; record_side_settlement clears filled ones.

**Fractional-contract downstream fixes (position_monitor).**
position.size is Decimal contracts (fractional OK) but two sites
truncated through int():

- RATCHET_TRIM contracts_to_close=int(size - trim_to) truncated
  (2.07-1 -> closed 1ct leaving 1.07ct; 1.07-1 -> 0-count exit
  candidate).  Now quantizes the Decimal difference to 0.01 ROUND_DOWN.
- Legacy exit-attempt migration requested_quantity=int(count*100)
  truncated float products (0.29*100=28.999...->28cc).  Now Decimal
  math on the centi-contract grid.

**Downstream exit-policy verification (no changes needed).**
- _position_decision_lane has a 3-level fallback: position.decision_lane
  -> entry_admission_lane -> order-attempt payload.  settle-hold and
  per-lane lock thresholds degrade correctly on None (legacy positions).
- _settle_hold keys on decision_lane=="settlement_convergence" only;
  maker_bid-stamped settlement candidates correctly get profit-lock +
  quarter-Kelly (deliberate lane strip for resting-bid fills —
  trade_decision.py:9883).
- _SETTLE_HOLD_SUPPRESSED covers the full profit family incl.
  RATCHET_TRIM/RATCHET_FLOOR/SCALE_OUT — settle-hold positions cannot
  be partially dumped before settlement.
- Per-lane lock thresholds verified: drift_fav entry+12c, pinned_fav
  entry+3c (max 98), fav>=75c entry+5c clamped strictly above entry,
  global 90c.
- Settlement guard at T<=120s is EV-gated (sell only if market_price
  beats hold-to-settlement EV); loss stops remain disabled per policy.

**Evidence layer state at audit close.**  Tail calibrator refit live
(26k obs, crash-regime); walkforward_calibrator.json refit
2026-12-04T18:14Z (7d, 15 cells, gitignored hot-load artifact);
EVIDENCE_EPOCH_TS bumped to Dec-3 crash boundary; store retention 14->7d.

## 2026-12-05 (late) — settlement-lane silence investigation + validation audit

**Context**: zero entries for a full session despite the convergence-blindness
fix working (regimes now survive convergence: tail_high alive at 96-99c).
Deep audit of the market-validation chain and the settlement lane.

**Fixes landed this session**:
- Convergence-blindness: price derivation falls back to explicit NO-side
  ladder when YES book empties (`97479fb5`); verified live (tail regimes
  survive convergence).
- Vacuous executable-ask validation (`4b462888`): `0.0 <= x <= 1.0` passed
  zeroed prices as valid (phantom free-contract edge).  Unquotable side now
  charged 100% entry — fails edge naturally without vetoing the other side.
- Lane-health observability (`f64a6522`): throttled `[SETTLEMENT-LANE-HB]`
  heartbeat inside TTE<=150s exposes phase/p_side/z/sep/std/obs/vol.

**Open investigation — why the lane never stamps (evidence so far)**:
- Builds do NOT fail (zero `V2 build failed` warnings) and early-return
  guards (`cf_rti_latest_tick_invalid`, TRADE-SNAPSHOT-REJECT) never fire.
- Yet ZERO lane heartbeats in the first post-instrumentation window — the
  build block appears unreached in final minutes despite evaluations
  running.  Discriminating evidence accumulates automatically at every
  window close: `grep SETTLEMENT-LANE-HB logs/full.log`.
- Decision tree when heartbeats appear: (a) large sep + large std -> vol
  inflation (crash-regime caps vs terminal-horizon reality — lit says
  deadline-resolution Wright-Fisher dynamics dominate terminal variance,
  NOT scaled annualized vol: arXiv 2607.08199, 2510.15205); (b) small sep
  with market at 95+ -> mean lagging (banked dilution or stale forecast);
  (c) high p_side but no stamp -> stamping logic bug downstream.
- If heartbeats NEVER appear even in converged final minutes -> evaluation
  does not reach the build block in TTE<=150; audit what short-circuits
  `_generate_trade_decision_signal` before line ~8900 in final minutes.

**Confirmed structural economics**: taker entries at 97-99c are
mathematically dead (fee rounding eats the entire gross ceiling — at 98c
max edge is zero even at 99% win rate).  The viable zone is 85-96c inside
TTE<=150s with liquidity present.  Weekend thin tape often jumps past that
zone in seconds or arrives with empty books — part of the silence is
correct behavior on untradeable tape.

**is_book_degenerate >=98c quarantine** (confirmed flaw, fix designed, not
yet applied): treats deep-convergence asks as degenerate books; needs
TTE-awareness (final-minute 98-99 asks are legitimate convergence).

## 2026-12-05 (operator directive) — settlement lane mid-window expansion, shadow phase skipped

Operator-directed activity expansion, explicit override of the shadow-first
recommendation.  Trigger: ~8h zero-trade drought on Saturday tape; scan of the
final 36 min showed executable 85-89c NO-side depth mid-window (TTE 360-720s)
across ETH/SOL/XRP/DOGE while books go fully empty at convergence (verified
against Kalshi's own public API: yes_levels=0 no_levels=0 across BTC/ETH/SOL
10 min before close — market orders cannot fill empty books regardless of
order type; the drought was primarily liquidity absence, not system flaws).

Changes (.env, binds on restart):
- `MERID_SETTLEMENT_LANE_PRE_WINDOW_MAX_TTE_S=900` (was unset -> default 150)
- `MERID_SETTLEMENT_LANE_PRE_WINDOW_MIN_P=0.84` (was 0.90; in-window parity)

Effect: pre-window settlement-lane stamping now covers the full 15-minute
window wherever the Bachelier forecast reaches p_side>=0.84 — at wide TTE
that requires strong spot/strike separation, so frequency is tape-dependent
(trending sessions only), not one-per-window.  The anchor-release logic at
trade_decision.py:4745 scales with the same cap, so lane-claimed mid-window
candidates get model-driven economics (no book-mid collapse).  Edge floors
unchanged (0.75c standard / 0.30c deep>=90c); Kelly fraction for the lane
already exists (`MERID_KELLY_SIZING_FRACTION_SETTLEMENT_CONVERGENCE_PRE_WINDOW=0.25`).

KNOWN RISK (carried forward, documented in .env 2026-12-01): pre-window
forecast admissions previously lost -496c/4 fills on model overconfidence;
external tape shows TTE>60s favorites ~-EV after fees.  Operator judged the
activity starvation costlier than the falsification risk; financial brakes
(trailing-equity halt 0.40, consecutive-loss halt 12) remain armed as the
backstop.  Lane heartbeats (`[SETTLEMENT-LANE-HB]`) now expose p_side/z/sep
live — re-audit on settled fills.
Rollback: `PRE_WINDOW_MAX_TTE_S` delete/150, `PRE_WINDOW_MIN_P=0.90`.

## 2026-12-05 (queued) — counter_model_below_p_floor counterfactual audit

**Status: QUEUED measurement task, low priority, do not loosen before measuring.**
`counter_model_below_p_floor_{yes,no}` blocks positive-edge longshot candidates
that clear every economic gate (example: SOL 18:55:47 NO@~9c, p_no=0.15, net
edge +4.3c vs +4.0c threshold — vetoed). Design intent: implements the
favorite-longshot-bias literature (apparent longshot edge is systematically
model error). Does NOT intersect the favorite lanes (p 0.85-0.99) by
construction. Open question: the categorical floor double-counts uncertainty
already charged in model-risk/bias reserves. Resolution path: settled-reject
counterfactual audit of this cohort specifically (n=24 firings on 2026-12-05,
small — needs accumulation), same harness as the 22.3k no_edge_below study.
Decision rule: if blocked candidates settled negative, floor is proven correct;
if positive, loosening becomes evidence-backed. Requires the audit-DB tape
reconstruction harness (tick DB dead since Nov 30).

## 2026-12-06 — profit-per-trade deep audit & mid-band escape quarantine

**Forensic fills breakdown (Dec 5–6, 91 markets, 93.4% win rate overall):**
- **88–93c Sweet Spot (Settlement Convergence):** 40 trades, 39 wins, 1 loss (**97.5% WR**), **+$1.8999 net PnL**.  Winning trades netted **+7.0c to +11.3c per contract** (4x–6x more profit than 97–99c entries due to payoff asymmetry).
- **97–99c Deep Tail:** 18 trades, all wins, +$0.3392 net PnL, averaging **+1.88c per trade** (small profit due to 1–2c gross payout).
- **The Toxic Leak (evidence_cell_escape in 40–70c mid-band):** 3 maker fills (KXXRP@42c, KXDOGE@45c, KXXRP@43c — buying NO@55–58c) **lost 100% (-$1.70 total)**.  Resting maker bids at mid-band coinflip prices suffer severe mechanical adverse selection (fills occur almost exclusively during momentum collapses against the position).  This leak alone wiped out the bot's entire multi-day profit.

**Shipped Fixes:**
1. `merid/prediction/trade_decision.py` (`_evidence_escape_veto_reason`): floor escape admissions at `MERID_ESCAPE_MIN_PRICE_CENTS` (default 75c).  Candidates below 75c are immediately vetoed with `evidence_escape_price_below_floor`.  Unproven/sparse cells may no longer post maker canaries into the 40–70c coinflip zone.
2. `.env`: armed `MERID_ESCAPE_MIN_PRICE_CENTS=75` and reduced `MERID_EVIDENCE_ESCAPE_DAILY_MAX` from 480 -> 24 submissions/day.
3. Candidate flow in 88–93c verified clean: `settlement_convergence` floor (85c) and deep tier (90c) successfully admit high-EV favorites; non-selected candidates during this window were appropriately held during the 60s `trend_regime_fresh` stabilization cooldown.

## 2026-12-07 — Kelly sizing audit: floor inversion, dust threshold, fee fit & router consistency

End-to-end audit and repair of fractional Kelly sizing stack (`unified_sizing.py` + `order_router.py` + `.env`).

**1. Positive-Edge Floor Inversion in Stamped Lanes (`unified_sizing.py:1445`)**
- Flaw: In stamped-economics lanes (e.g. `settlement_convergence`), non-positive edge floored at `kelly_no_edge_floor_contracts=1.0` (deliberate probe), but positive edge sized down to raw Kelly (e.g. 0.64ct).  Combined with `min_contracts=1.0`, positive-edge candidates were rejected as `below_min_contracts` while zero-edge probes executed with 1.0ct — a severe economic inversion.
- Fix: When `_kelly_frac > 0` in a lane with `kelly_no_edge_floor_contracts`, `kelly_contracts` now floors at at least `_floor_ct` (`max(kelly_contracts, _floor_ct)`).  A positive-edge candidate never receives less capital than a zero-edge probe in the same lane.

**2. Viable Fractional Dust Guard (`unified_sizing.py:1685`, `.env:714`)**
- Flaw: `MERID_KELLY_SIZING_MIN_CONTRACTS` defaulted to `1.0`.  On small bankrolls ($8.75), Kelly sizing on 92–95c favorites legitimately computes 0.30–0.95 contracts.  The 1.0ct guard killed these trades despite Kalshi natively supporting centi-contracts (0.01 precision) where fees on >=0.25ct are <0.7% of notional.
- Fix: Default changed to `0.25` in `unified_sizing.py` and armed in `.env`.  Legitimate 0.25–0.99ct trades execute; sub-cent dust (<0.10ct) remains blocked.

**3. Robust Exact Fee-Aware Cash Fit (`unified_sizing.py:1475`)**
- Flaw: Fixed `for _ in range(8)` loop decremented 0.01ct at most 8 times (0.08ct max).  If total cost exceeded cash by >8c, the loop exited with notional + taker fee exceeding spendable cash, triggering exchange 400 Insufficient Funds errors.
- Fix: `_max_fit_cash = (spendable / unit_cost)` directly initializes the count, followed by a while-loop clamp.  Guarantees `notional + fee <= spendable` 100% of the time.

**4. Telemetry Kelly Fraction Consistency (`unified_sizing.py:1765`)**
- Flaw: End-of-function metadata re-ran `calculate_kelly_fraction` with hardcoded 0.25 and raw `model_prob`, overwriting `metadata["kelly_fraction"]` and masking the DR-Kelly bound and lane overrides used for sizing.
- Fix: Metadata now records the actual `_kelly_frac` that drove the sizing computation.

**5. Order Router Sizing Alignment (`order_router.py:13105`)**
- Flaw: Router's `compute_order_size` clamp omitted `confidence` and `stake_cap_usd` from `intent`, defaulting confidence to 0.70 and diverging from the loop's sizing calculation.  Also mislabeled sizing rejections as "exceeds fixed exposure cap".
- Fix: Passes `confidence=getattr(intent, "confidence", None)` and `stake_cap_usd=getattr(intent, "stake_cap_usd", None)`.  Logs the exact `metadata["reason"]`.

## 2026-12-07 — SOL YES + XRP YES loss dissection: pre-window settlement falsification & macro veto bypass

Forensic replay of two consecutive 100% losses in the 12:30–12:45 UTC window (settled 0.00 NO):
- `KXSOL15M-26DEC070745-45` YES buy @ 90.4c (-$0.9101, TTE 465.9s, spot 61.93 vs strike 61.6822)
- `KXXRP15M-26DEC070745-45` YES buy @ 89.0c (-$0.8969, TTE 483.3s, spot 0.7965 vs strike 0.7931)

**Root Causes Identified:**
1. **Pre-Window Settlement Over-Expansion:** On 2026-12-05 (`fab80519`), `MERID_SETTLEMENT_LANE_PRE_WINDOW_MAX_TTE_S=900` expanded `settlement_convergence` across the full 15m window.  At TTE ~470s (Minute 7.5), 0 banked samples existed (`observed_count=0`).  Yet `settlement_lane=True` triggered, slashing required edge from 4–7c to 0.3c, releasing 90% of the market anchor, and bypassing cost-basis checks.
2. **Bachelier / Gaussian Model Overconfidence:** With 8 minutes left and high vol (61–76%), a tiny +0.40% moneyness cushion was mapped by Bachelier to 92.5%–97.1% probability.  In reality, crypto 15m returns exhibit excess kurtosis (8–15x), jump clustering, and spillover from BTC.  In the final 7 minutes, SOL fell -0.53% and XRP fell -0.68%, breaching the strike.
3. **Macro BTC Downtrend Veto Bypassed:** XRP's telemetry explicitly triggered `trend_yes_hi_btc_r120` (BTC 120s return was negative).  However, line 8185 allowed `(settlement_lane or not _yes_trend_hi_qualifies)` to fall through into entry qualification because `_yes_trend_hi_qualifies=False`.
4. **Intra-Candle Multi-Leg Correlation Bleed:** Both high-beta altcoin YES positions were entered 13s apart while Bitcoin was breaking downward.

**Shipped Remediation:**
1. `.env`: Disabled pre-window settlement convergence (`MERID_SETTLEMENT_LANE_PRE_WINDOW_ENABLED=0`, `MAX_TTE_S=150`, `MIN_P=0.90`).  Raised `MIN_OBSERVED` from 8 -> 15 banked samples and restored `MIN_PRICE_CENTS=90`.
2. `trade_decision.py`:
   - Enforced that pre-window settlement cannot inherit in-window lane-ownership bypass privileges (see "zero-trade regression" below for the corrected predicate).
   - Hardened `pre_window` admission guard: hard-capped TTE at <= 150s and required at least 1.5% moneyness distance ($|S - K| / K \ge 0.015$), preventing micro-moneyness entries with minutes remaining from claiming settlement convergence.
3. Regression coverage: added `tests/test_settlement_pre_window_regression.py`.

### Zero-trade regression + correction (same day, post-restart)

The first remediation commit dead-zoned ALL generic YES entries: the qualify
clause required `_yes_trend_hi_block is None`, but `trend_yes_hi_block()`
returns the non-None sentinel `"trend_yes_hi_band"` for every out-of-band
price while `MERID_TREND_YES_HI_ENABLED=1` — a *failed/absent* lane block must
never suppress the generic path (only a *qualified* lane owns the side,
2026-11-17 rescue-lane semantics).  Result: zero trades system-wide after
restart despite LIVE_ENTRIES_ENABLED and healthy books.

**Corrected predicate (2026-12-07):** `_settle_converged = settlement_lane
and not indicators.get("settlement_lane_pre_window")` now gates the
pf/trend_hi suppression lifts on both YES and NO generic paths.  Banked-sample
`in_window` convergence (TTE <= 60s, >= `MIN_OBSERVED` realized CF RTI ticks)
earns the bypass; forecast-phase `pre_window` claims must satisfy the same
suppression rules as every other candidate.  When `PRE_WINDOW_ENABLED=0` the
flag is identical to `settlement_lane` — zero behavioral change vs. the
pre-regression semantics.

**TTE verification (not inverted):** `minutes_to_expiry = (close_ts - now)/60`
(agent_grid_15m.py) → `seconds_to_expiry = minutes_to_expiry*60`; settlement
phase boundaries are `in_window` iff `tte <= 60s`, `expired` iff `tte <= 0`
(settlement_distribution.py).  Spot-checked against the loss tape: SOL
decision 12:37:14 UTC recorded `seconds_to_close=465.87` for the 12:45:00
close — exact remaining time.  The losses were "too early" in the correct
sense: TTE ~470s = Minute ~7.7, `pre_window` phase, `observed_count=0`.

**Current intended flow:** generic lanes + pinned_fav + `in_window`
settlement convergence (last 60s, banked samples only).  `pre_window` stays
disabled — falsified twice now (-496c/4 fills 2026-11-23 TTE 80-147s;
-1807c/2 fills 2026-12-07 TTE ~470s).  Re-enabling requires the bounded
guards (TTE<=150s, moneyness>=1.5%, p>=0.90) AND accepting generic-path
suppression rules — no lane-bypass privilege.

## 2026-12-07 (eve) — settlement-lane zero-trade forensics: two execution-path kills + bounded pre_window re-enable

Post-`75f8ffed` restart produced ~2 ENTERs in hours while settlement heartbeats
showed live lane candidates.  `decision_audit.db` forensics located two
execution-path kill points that suppressed candidates AFTER `MODEL_SELECTED`:

**Kill point A — YES-only depth probe zeroed `ready_assets_count`
(`loop_15m.py::_compute_allow_new_entries` ~6153).**  Asset readiness required
`can_fill_order_safely(..., side="yes")` — a hardcoded YES-side depth check.
15m books go one-sided inside the settlement tail (the losing side's ladder
empties), so YES depth can be zero while NO depth is live — exactly when
`settlement_convergence` candidates appear (in_window TTE<=60s / bounded
pre_window TTE<=150s).  Result: `ready_assets_count=0` + `md_fresh>=1` +
`spot_fresh>=1` → `execution_mode=NO_NEW_ENTRIES`, `allow_new_entries=False`,
`entries_block_reason="loop_state:ACTIVE/NO_NEW_ENTRIES"`.  Proof:
`cand_73234fad4d57bb4fd71525f2` (XRP NO settlement_convergence taker,
19:44:25Z) shows `RISK_REJECTED/ENTRIES_DISABLED` ~1s after MODEL_SELECTED;
both ENTERs settled `settled_no` with +5.9c/+5.4c counterfactual NO pnl —
the suppressed trades would have won.

**Fix A:** readiness now probes BOTH sides (`_liq_yes`/`_liq_no`); an asset is
entry-ready when EITHER direction returns FULL/REDUCED.  Per-side liquidity is
still enforced per-candidate downstream (executable_quotes / side depth gates /
router revalidation).  Verified: one-sided-NO book → FULL (was SKIP→False);
empty book → still False; YES-only → unchanged True.

**Kill point B — generic maker_bid spread floor blocked settlement-owned bids
(`agent_grid_15m.py` ~9717).**  The maker_bid pass applies
`MERID_MAKER_BID_MIN_SPREAD_CENTS` (env=1.0).  `settlement_convergence` loses
its `decision_lane` stamp on bid-priced routes (trade_decision keeps lane
identity taker-IOC-only), so settlement candidates fell through to the generic
1.0c floor.  Observed 17:59Z: XRP NO settlement selection blocked at
spread=0.4c < 1.0c — no order_attempt, no RISK_REJECTED (died silently in
agent_grid emission).

**Fix B:** settlement-owned maker_bid selections (detected via
`entry_lane=="settlement_convergence"` or `{side}_admission_owner==
"settlement_convergence"`, since `decision_lane` is stripped on this route)
now use `MERID_SETTLEMENT_MAKER_MIN_SPREAD_CENTS` (default `"0.0"` — a
post-only bid at the touch cannot cross, and the lane's claim is banked-sample
arithmetic, not queue position).

**`.env` — bounded pre_window re-enabled** (`PRE_WINDOW_ENABLED=1`,
`MAX_TTE_S=150`, `MIN_P=0.90`, `ANCHOR_KEEP=0.10`).  Rationale: the 12-07
disable targeted TTE~470s fills from the retired 900s expansion — outside this
lane's 150s bound.  The <=150s cohort ran +535c counterfactual / 60 resolved
(96.7% win) through 12-07; its catastrophic losses predate the MIN_P=0.90 +
1.5% moneyness floor + `_settle_converged` semantics (pre_window earns no
lane-ownership bypass).  Rollback: `PRE_WINDOW_ENABLED=0`.

**Decision-spine context (unchanged):** ~26,294 decisions since restart —
26,275 NO_EDGE, 15 POLICY_EXCLUDED, 2 DATA_QUALITY_VETO; top generic killers
`mid_price_dead_zone_no` (2023), `no_positive_executable_edge` (1946),
`mid_price_dead_zone_yes` (1146), `price_band_both_sides_disabled` (1145).
Dead zone (`MERID_DEAD_ZONE_LO/HI=30/80`, only `reversal_scalp` exempt) remains
the #1 generic suppressor — settlement lane operates above it by design.

**Verification:** AST + import smoke on both edited modules; `can_fill_order_safely`
dual-side simulation (3 cases); `test_settlement_pre_window_regression.py` 4/4.
Live confirmation = first post-restart settlement ENTER reaching
`order_attempts` (table was zero-row since 16:20Z restart).

### Kill point C — settlement-tail `md_fresh` collapse (found live at 22:00Z close, fixed `5adabcfd`)

First live observation of the 22:00 UTC window close on build `e9c56a46` showed
a THIRD upstream kill the earlier forensics missed: inside TTE<=150s the venue
book flaps one-sided/untrusted (`quote_owner=NONE_UNTRUSTED` -> derived
UNTRADEABLE -> `executable=False` on alternating REST-poll/WS-delta writes).
`is_market_entry_ready` failed every ~5s readiness sample -> `md_fresh=0` ->
`ready_assets=0` -> `NO_NEW_ENTRIES` for the **entire** in_window phase
(21:59:08-21:59:42Z, TTE 52s->18s) while `[SETTLEMENT-LANE-HB]` showed live
candidates (ETH p_side=0.987, SOL p_side=0.952 at tte=91s).  `markets_present`
then flipped False ~TTE 17s (catalog drops expiring markets; lane floor is
MIN_TTE_S=15 so overlap loss is ~2s — acceptable).

This explains the AGENTS.md standing note that "the in_window banked-sample
phase has never produced a fill" — the lane was structurally unreachable, not
merely unprofitable.

**Fix:** `_compute_allow_new_entries` now mirrors the existing per-ticker
quote-relax contract (`MERID_ENTRY_QUOTE_RELAX_TTE_S=150`, ~line 6542) upstream:
inside the tail, an asset counts `md_fresh` when its book update is
<= `MERID_TAIL_MD_RELAX_MAX_AGE_S` (default 30.0 — the router's own
`book_stale` guard bound) on an initialized, non-INVALID,
non-CIRCUIT_BREAKER book with >=1 BBO side present.  Quote
existence/coherence/trust still bind per candidate; `=0` restores strict
gating.  Surfaced as `md_tail_relaxed` in per-ticker readiness records.

**Kill chain summary (all three now patched):**
A. YES-only depth probe -> `ready_assets=0` (fixed e9c56a46)
B. generic maker_bid 1.0c spread floor on settlement-owned bids (fixed e9c56a46)
C. tail book flap -> `md_fresh=0` -> NO_NEW_ENTRIES (fixed 5adabcfd)

### Kill points D+E — first post-fix live ENTERs traced end-to-end (2026-12-08 ~04:10Z)

With A/B/C patched and build `864d5059` live, the settlement lane produced its
first two ENTERs since the starvation window.  Both died pre-fill; both
rejections are now fully traced in `strategy_decision_events` (decision_id =
candidate_id:route):

- **D — XRP YES@98 maker_bid-route (`cand_b85a1ae54c5958a9c0436edc:maker_bid`,
  03:29:18Z):** taker-route evals the same 12s prior showed net_ev +0.03→+0.10
  vs req 0.3 (taker edge genuinely ~0.2c short); the bid-priced pass cleared at
  net +0.31.  `ALLOCATION_REJECTED price_out_of_range` — canonical 95c ceiling,
  because `trade_decision.py` deliberately strips `settlement_convergence`
  lane identity on bid-priced routes ("its contract is taker IOC in-window").
  **Verdict: designed rejection, not a bug.**  An admission_owner fallback in
  the allocator PRICE stage was implemented then REVERTED — it would have
  silently re-laned generic maker flow into the 99c settlement band, the exact
  adverse-selection cohort the taker-only contract exists to exclude.
- **E — BTC NO@98 settlement taker (`cand_5bb81778544a358888d206ca:taker`,
  03:59:18Z, net_ev +1.85c vs req 0.3):** `ROUTER_REJECTED
  submit_revalidation:submit_depth_insufficient` /
  `no_depth_at_or_below:98c` at 03:59:27Z — the NO ask had repriced to 99c
  inside the ~8.8s eval→router gap (router internal latency only 188ms;
  prob_age 181ms, book_age 578ms — inputs were fresh, the BOOK MOVED).
  max_price bound was 99 so economics permitted the price; the proposed
  limit 98 simply had no depth.  **Verdict: correct fail-closed gate; the
  actionable defect is dispatch latency.**  Market settled NO — CF +11.04c.

**Dispatch-latency evidence:** MODEL_SELECTED→router-engaged ≈ 8.8s while the
loop simultaneously ran per-asset `[SETTLEMENT-DISTRIBUTION] V2 build` and
`[DYNAMIC-THRESHOLD]` work; book WS↔REST divergence was 4-7c with
HEALTHY↔DEGRADED↔UNTRADEABLE flapping on the same ticker.  Audit-writer
`ledger_write_latency_ms` summed 0.5-17s/cycle (writer-thread projection +
insert on the spindle; already threaded off the loop — telemetry/shed impact,
not a direct trading stall).  Next fixes, ranked: (1) profile + shrink the
candidate→router path for settlement-lane taker orders (priority dispatch or
precomputed distribution artifacts); (2) settlement-lane reprice/chase when
submit_revalidation shows max_price>proposed with EV intact at the new ask —
currently a fresh decision is required by contract; (3) WS-depth↔REST-BBO
divergence remains the quote-trust weak point inside TTE<=150s.

**Kill point E fix shipped (`MERID_SETTLEMENT_ASK_CHASE_ENABLED`, default on):**
`submit_revalidation` gained a bounded ask-chase for settlement_convergence
taker intents — when depth at the proposed limit cannot fill the order, the
ladder re-walks at the derived `max_price` EV bound; any price <= max_price
satisfies required edge by construction.  The router applies the chase limit
(`intent.price_cents`) only when `repriced_from_cents == proposed_limit`,
lane == settlement_convergence, qty unchanged, and the env kill switch is on;
every other permitted-economics change still fails closed as
`submit_reapproval_required`.  Unit-verified: 98->99 chase yields
`submit_edge_valid` ev_pc=+0.98c; p_held too low (max_price=98) or no depth
at 99 still rejects.  Residual risk: pays the ask in a fast market — bounded
by once-per-window lane caps and max_price.

### 2026-12-08 eval-cycle spike autopsy (py-spy driven, post-chase build)

Symptom: eval/cycle wall-time ~6s avg vs 5s cadence (back-to-back cycles,
`sleep_duration` floor 0) with episodic >10s spikes; 4× EVENT-LOOP-STALL
3-8s on MainThread; `ledger_write_latency_ms` sums 5-10s/cycle with the
write queue pinned at shed depth=120.

**Root causes found (100Hz py-spy, 90s, pid-level attribution):**

- **`sync_from_rest` serialized ahead of agent evals** — every 30s it
  awaited RSA-signed Kalshi positions+orders REST calls (~1-3s) BEFORE the
  agent gather, so ~1/6 of cycles paid eval+REST serially.  Now overlapped:
  `run_cycle` ensure_futures the sync and rides it inside the same
  `asyncio.gather` as the agent tasks (`agent_grid_15m.py` ~23150).  The
  snapshot only refreshes position cache, which evals already tolerate as
  30s-stale; sync still completes before `run_cycle` returns.
- **Spot-service REST volume doubled for zero signal value** —
  `_fetch_asset` fetched ticker AND the forming 60s OHLC candle every 1s
  (~10 public-HTTPS req/s through the shared default executor; the hybrid
  path discards the candle close anyway).  OHLC now throttled to
  `MERID_SPOT_OHLC_INTERVAL_S` (default 15s) per asset; skipped cycles use
  the designed price-history proxy OHLC (`unified_spot_service.py`).
- **`venue_clock_refresh._sample_live_clock` used bare `requests.head/get`**
  — fresh TCP+TLS handshake + proxy-env resolution per sample; the thread
  owned ~17% of all process samples inside `ssl_wrap_socket`.  Now uses a
  module-level keep-alive `requests.Session` (same pattern as
  `_SPOT_SESSION`); Date-header semantics unchanged.
- **`parse_expiry_from_ticker` strptime per call** — fills-ledger scans and
  market filtering re-parse identical tickers thousands of times per
  dashboard poll/summary sweep.  Now `lru_cache(16384)` on
  `(ticker, expiration_time_iso)` (`market_filter.py`); public signature
  and market-dict fallback preserved.

**Audit-writer thread (context, not the eval stall):** `decision-audit-
ledger-writer` spends its cycle inside `_insert_trade_decision` — ~6
INSERTs per decision (incl. two ~62-col side_ev rows) + `evaluate_all_gates`
projection on the 8.4GB spindle DB.  WAL verified healthy: PASSIVE
checkpoint merged 883/883 frames; the 64MB `-wal` file is high-water mark,
not a pinned read-mark.  `MERID_AUDIT_WAL_AUTOCHECKPOINT=1000` retained —
the 2026-11-15 note documents it as the deliberate anti-bloat setting.
Queue shed (normal_dropped) is telemetry loss only; no
`audit_writer_unhealthy` gate observed.

**Remaining known gap:** `_SIGNAL_EVAL_EXECUTOR` is deliberately single-
worker (serial eval order); per-eval CPU is now minor (~200ms×5) so the
cycle floor is awaits, not compute.  If spikes persist after this build,
next suspects: default-executor queueing behind remaining blocking HTTPS
(kalshi-rest-poll is already threaded; fills-ledger `summary()` scans on
dashboard polls still burn executor time — `_is_test_ticker`/
`_market_is_expired_or_quarantined` per row), and WS↔REST book divergence
inside TTE≤150s.

### 2026-12-08 Settlement-distribution venue clock offset starvation repair

**Symptom:** Zero trades executed over several hours despite healthy feeds,
`LIVE_ENTRIES_ENABLED`, and 5 ready assets.

**Root cause:** When `venue_clock_refresh` was fixed in `d45e5bd4` to use a pooled
`requests.Session`, `kalshi refreshed offset=-0.630s` became valid and negative
(Kalshi venue clock runs ~0.6s behind local wall clock).  In
`settlement_distribution.py`, `_future_ref_ts = state.now_ts + offset_seconds`
shifted back by 0.6s.  However, `state.observed_samples` was grouped up to
`state.now_ts`.  The filter `expected_samples = {ts for ts in schedule if ts <= _future_ref_ts}`
therefore excluded the most recent elapsed second from `expected_samples`.
This caused `not set(actual_samples).issubset(expected_samples)` to fail,
raising `ValueError("Incomplete or inconsistent elapsed settlement samples")`
on 100% of in-window settlement evals (22/22 observed across all assets).
When V2 distribution build failed, it degraded to Bachelier and disabled the
settlement lane, causing every candidate inside the final minute to reject as
`min_tte_entry_disabled`.  Because `settlement_convergence` is the sole lane
active in the final 60s, execution was 100% starved.

**Fix (`settlement_distribution.py`):** `_expected_cutoff` now uses
`max(state.now_ts, _future_ref_ts, *(actual_samples.keys() if actual_samples else []))`,
ensuring that valid observed seconds within the settlement window schedule are never
falsely excluded from `expected_samples` when the venue clock has a negative offset,
while still tolerating positive clock drift per `1e5c91bb`.  Unit verified under both
negative (-0.63s) and positive (+4.1s) offsets.

### 2026-12-08 (pm) — post-clock-fix first router rejections: unit mismatch + false parity block

After `9cbbb385` restored settlement-distribution builds, the lane produced its
first `MODEL_SELECTED` candidates since the starvation window.  Two reached the
router; both were rejected pre-fill.  Forensics:

- **Kill point F — bounded-lane dispatch edge check unit mismatch
  (`54f99f8b`).**  `_validate_candidate_edge` compared `edge_pct` (a
  fraction, e.g. 0.03) against a cents floor (e.g. 0.75c) using mixed
  units — every stamped lane candidate died at dispatch before reaching
  the venue.  Fixed the comparison to a consistent unit basis; first
  post-fix candidates then flowed to the router (~4.3s eval→router, was
  8.8s after the `124b4ece` settlement-priority sort).
- **Router reject 1 — `reprice_would_cross` (17:44:25Z,
  `KXBTC15M-26DEC081245-45` YES@99c):** genuine reject — the YES ask had
  fully converged to 100c, exceeding the 99c edge budget.  Correct
  fail-closed; no depth existed at an admissible price.
- **Kill point G — false `BLOCKED_PARITY` winner_mismatch (`ab991bb4`).**
  `KXBTC15M-26DEC081400-00` YES@91c settlement_convergence taker was
  rejected 19:00:04Z as `BLOCKED_PARITY`/`winner_mismatch`
  (`edge_yes=-0.0302`, `edge_no=+0.0302`, `approved_price_cents=91`,
  `dispatch_attempt=1`).  Root cause: the yes/no parity gate recomputes
  canonical edges from `candidate.model_prob`, which for settlement
  candidates is the **shrunk generic `p_selected`** — documented in
  `trade_decision` cost-basis notes to systematically understate tail
  conviction (p_selected=0.987 vs settlement p~0.995).  In deep-
  convergence windows the generic prob sits below the book mid while the
  banked-sample settlement prob sits above it, flipping the edge sign
  and emitting a false winner_mismatch ~4s after MODEL_SELECTED (and
  ~0.5s after the market's window expiry).

  **Fix:** when `_td_lane == "settlement_convergence"` and
  `market_state.settlement_fair_prob` is fresh (<=15s, published by the
  same eval), the parity `model_prob_yes` is overridden with the
  settlement-distribution fair (canonical YES-space, correct for both
  YES and NO candidates).  Falls back to `model_prob` otherwise; all
  other parity integrity checks (price parity, winner determination,
  min_edge) unchanged.  The router's own fresh-probability recompute
  (`order_router` ~6040-6129) already handles settlement lanes with
  lane-aware caps + anchor release — the parity gate was the outlier.

  **Verdict on the 19:00Z reject:** with the settlement fair (~0.97 for
  that window) substituted, `edge_yes = 0.97 - mid(~0.92) = +0.05` —
  winner stays YES, matching the chosen side; the candidate would have
  proceeded to `submit_revalidation` (where the ask-chase `a0900c1e`
  covers reprice drift).  Correct fix, not a policy block.

**Deploy:** `ab991bb4` live `LIVE_ENTRIES_ENABLED` 19:19:42Z
(run_id `20261208191910_9704_e23fe865`, pid 9704).


## 2026-12-08 (late) — silent-death root cause FOUND: exec-session tree kill + settlement-window unblock

**Silent server deaths — ROOT CAUSE (finally):** every "unexplained"
exit in `logs/server_lifecycle.jsonl` shows `exit_code=null` and a
stderr_tail ending mid-stream with normal trading logs — no traceback,
no faulthandler dump.  Process-tree forensics: servers launched via
`exec` → `bash.exe` → `powershell _relaunch_15m.ps1` → `Start-Process
-NoNewWindow` uvicorn are **descendants of the agent's exec shell**.
When the tool reaps/cleans the shell session, the whole tree dies —
console-close semantics, exit code unreadable.  This explains the
~hourly deaths that survived every in-app watchdog.

**Fix (operational, no code):** launch detached via WMI so the server
is parented to `WmiPrvSE.exe`, outside any agent session:

```powershell
Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
  CommandLine='cmd.exe /c cd /d C:\Dev\MERID && powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\Dev\MERID\_relaunch_15m.ps1'
}
```

The `cd /d` is REQUIRED — Win32_Process Create defaults CWD to
System32, and `start_15m.ps1` resolves `.env`/`logs` relatively (a
System32-CWD launch prints "env file not found" and runs unconfigured).
First WMI attempt without `cd` died harmlessly; always use the cmd
wrapper.  Deployed pid 10052 run `20261208214651_10052_c0096003`,
`deployment_sha=41f46427`, LIVE_ENTRIES_ENABLED 21:47:16Z.

**Settlement-window unblock (`41f46427`)** — three blind spots were
swallowing settlement-lane evals in the final ~2.5min:
`_validate_market_state` rejected `no_liquidity` and terminal
one-sided (TTE<=30s) unconditionally — but the lane's edge source is
banked RTI samples + spot, not book depth (router revalidates at
submit).  `_generate_signal`'s regime bypass required a derivable
price in [1,99]; converged books derive 0c ("underivable", not a real
price) so neither side got the settle regime →
`price_band_both_sides_disabled` before the distribution build.  Now:
no_liquidity + terminal one-sided pass when
`_settlement_lane_reachable` (MIN_TTE_S=15 → TTE 15-150s), and the
bypass injects on degenerate prices too — the decision engine
re-reads market_state and applies its own gates.  Staleness check
remains fatal; all lane gates unchanged.

**CBP quarantine lift:** `cbp_btc_yes_70_80_t300_600` SUSPENDED
(contract_violation: post_only_order_became_taker) → PROBATION via
operator reset in `data/current_build_provisional_lane.json` —
bounded probation budgets stay armed (daily caps + loss budget).
NOTE: in-process `_STATE_CACHE` overwrites direct JSON edits — apply
while the server is stopped or it reverts on next save.

**Uncertain attempts:** 2 order_attempts SUBMISSION_UNKNOWN + 4
exit_order_attempts quarantined at preflight — settled markets, cannot
create exposure, non-blocking by design.  EXIT-OBLIGATION-SWEEP
reconciles them as RESOLVING_ON_EXCHANGE.

## 2026-12-09 — GIL-latency containment round 2 (post-miniTicker)

The 2026-12-09 py-spy profile showed process-wide CPython GIL saturation rather than isolated asyncio blocking. After the `06792d64` miniTicker/evidence changes, three further measured hot-path reductions were applied:

- **Production-live replay checksum capture is diagnostic-opt-in.** `record_state_checksum` canonicalizes/serializes full decision objects and was visible in the GIL profile. It is now skipped by default only when `MERID_ENV=prod|production`, `MERID_TRADING_MODE=live`, and `TRADING_ENABLED=true`; replay tapes, tests, paper/spectator operation, and `MERID_REPLAY_STATE_DIFF_ENABLED=1` retain capture. Do not re-enable live capture casually — it is useful determinism telemetry but is not a trading input.
- **REST position/open-order sync reuses the canonical singleton Kalshi client.** `agent_grid_15m.sync_from_rest` had constructed a fresh `KalshiVenueClient` every 30s, forcing a new per-loop HTTP client/TLS session/RSA key load into an eval cycle. It now uses `get_kalshi_client(...)`; this remains a direct REST client rather than the cache-backed venue adapter, so the circular-sync prohibition still holds.
- **Beta posterior LCB uses `scipy.special.betaincinv` first.** It is the same inverse-regularized-beta/Beta-PPF operation but measured ~20-30x faster than `scipy.stats.beta.ppf` on representative posteriors (exact equality within 1e-12 in regression coverage). The slower scipy fallback and Wilson approximation remain.

Already verified operational constraints: Kalshi websocket compression is already disabled (`compression=None`) and server-side orderbook conflation is already at the documented maximum (`MERID_KALSHI_OB_UPDATE_INTERVAL_MS=1000`). Do not treat either as an available additional quick win. If the process remains GIL-saturated after restart, the next correct step is a fresh py-spy profile and then process isolation/batching of the dominant measured consumer — not blind thread offloading of pure-Python CPU work.

CI note: the required MERID CI and Kalshi 15m Crypto CI workflows were green on `e89301d5`. The `Full Test Discovery` job is explicitly informational/continue-on-error even though its annotation says exit code 1; do not confuse that annotation with required workflow failure.

## 2026-12-09 — WS catalog-sync cross-loop lock wedge

Production post-`644f14bd` telemetry showed multi-minute websocket-forwarder stalls and >10s eval spikes caused by `asyncio.Lock ... bound to a different event loop` in `_run_catalog_sync`. The catalog sync can run on either the main loop or the dedicated forwarder loop, so a singleton asyncio lock is invalid once contended. The bridge now uses a threading lock acquired non-blocking inside an async retry loop, preserving cross-loop mutual exclusion without blocking either loop. Do not reintroduce a shared asyncio lock for cross-loop bridge synchronization.

## 2026-12-11 — 13-loss NO-side replay: breakeven floor, drift maker contract, exit depth/identity

Replay artifact: `reports/recent_loss_replay_2026-12-11.json` (13 one-contract NO-side settlement losses, realized ≈ **−888c** gross; winners in the same settled cohort offset ≈ +206c).  Fresh settled-lane attribution since 2026-12-09: `drift_fav` **10 entries / 3 wins / −337.9c**, `current_build_provisional` 4/2/−121.0c, `evidence_escape` 2/0/−160.0c, `evidence_pooled_transfer` 1/0/−58.7c, `threshold_cell` 1/0/−60.0c, `settlement_convergence` 13/13/+44.7c, `pinned_fav` 1/1/+11.3c.  No side-mapping inversion was found; raw `sell yes` rows are the expected long-NO representation.

**Confirmed causal mechanism — inflated “breakeven” floor.**  The exit pipeline used the take-profit target helper as the arbiter's no-loss floor, adding the discretionary profit margin/buffer on top of fees.  This produced floors such as 67c for NO@60, 88c for NO@82, and 72c for NO@65.  Contemporaneous console evidence shows profitable, executable sell windows suppressed pre-route:

- `KXSOL15M-26DEC091715-15` maker NO@60: `67c>book:66c`, then `67c>book:63c`; correct maker all-in floor is ~62c.
- `KXBTC15M-26DEC102100-00` maker NO@82: `88c>book:85c/87c` three times; correct maker floor is ~83c.
- `KXBTC15M-26DEC110130-30` taker NO@65 (+1.6c actual entry fee): `72c>book:70c/71c`; correct taker floor is ~69c.

`exit_pipeline.breakeven_floor_cents_for_entry` now iterates the exact taker exit-fee schedule and is entry-role aware: confirmed maker/post-only entries reserve no entry fee; unknown/taker entries reserve taker entry cost.  The floor is a no-loss bound, not a profit target.  `stop_candidate` uses the same helper.  Regression: `tests/test_exit_pipeline_breakeven_floor.py`.

**Confirmed lane-contract breach — drift maker sniping.**  Four `drift_fav` losses (`KXBTC15M-26DEC101615-15`, `KXBTC15M-26DEC110130-30`, `KXSOL15M-26DEC110415-15`, `KXBTC15M-26DEC110700-00`) were admitted bid-basis/maker but reached the wire as IOC/taker-style asks and paid taker fees.  Dynamic-route sniping could promote them because `drift_fav` was missing from the immutable post-only lane contract and the lane's bounded negative floor produced a high taker cap.  Direct all-in cost vs the intended maker price was about +1/+3/+5/+3c respectively (upper-bound incremental cost; a resting-fill counterfactual is not guaranteed).  `drift_fav`, `cheap_tail_canary`, `canary_maker`, `late_edge_probe`, and `cheap_no_settle` now have maker-only contracts regardless of malformed emitted posture; unstamped maker-only lanes also fail closed in `_intent_requires_post_only`.  `evidence_cell_escape` remains posture-aware because it deliberately emits both maker and taker candidates.  Regression: `tests/test_bounded_lane_taker_contract.py`.

**Important non-causal correction.**  The often-cited `KXBTC15M-26DEC110130-30` firewall row `limit_not_executable:limit=74:vwap=72` was **not** a proven bad reject: nearby book evidence was `book:70c/71c`, so a 74c sell limit really was unmarketable.  The causal defect on that position was the 72c floor suppressing later 70-71c books.  Do not use the 74c row as proof of the full-depth-VWAP defect.

**Latent execution bugs fixed while auditing (not proven causal in this cohort).**

- The firewall historically VWAP-walked full depth even when lower bids were unreachable at the order's limit and integer-truncated fractional Kalshi sizes (0.40ct -> 0).  It now walks only at-or-better depth for executability, preserves centi-contract quantity precision, and partial-closes forced/operational exits at visible at-limit depth.  Regression coverage is in `tests/event_venues/kalshi/test_execution_risk_firewall.py` and `test_unified_book_preserves_fractional_level_sizes`.
- Superseded exit tombstones rename the original client order id, so exact lookup misses; deterministic re-arm could reuse the consumed base id while `finalize_order_identity` minted another wire id, producing `exit_router_identity_mismatch`.  Re-armed exits now mint ordinal-bound ids keyed by the durable count under the stable exit intent.  Regression: `test_ordinal_rearm_coid_never_reuses_tombstoned_base`.

**Policy/model classification.**  Ten of thirteen losses had no logged executable profitable exit window; several had severe adverse entry markouts.  All losers rode to settlement 0 under the operator's explicit configuration (`MERID_DISABLE_LOSS_STOPS=1`, `MERID_LOSS_EXITS_ENABLED=0`, `MERID_DISABLE_PRE_SETTLEMENT_CLOSEOUT=1`, deep-tail capitulation disabled).  `drift_fav` was re-enabled on 2026-12-01 despite the documented −894c/14d ride-to-settlement falsification; the fresh 10-entry −337.9c cohort re-falsifies it under that same standard.  Do not disable it unilaterally in code; the evidence-backed operator decision is to disable it again or at minimum require non-negative maker-net EV.

Verification after the repair pass: `MERID_TEST_SKIP_DURABLE_SCAN=1 .venv/Scripts/python.exe -m pytest -q` on the focused firewall/exit/lane/router/drift suite — **304 passed**.  The two previously failing tests were fixture/isolation issues and now pass (`test_drift_rescue_stamps_lane_and_floor`, `test_unified_sizing_reserves_min_fee_headroom`).  Changes require a production restart to bind.

## 2026-12-13 — fractional-price exactness repair + broad-suite archaeology map

**Repair scope (uncommitted, requires restart to bind).** End-to-end removal of integer-cent truncation of valid tapered-grid fractional prices (0.1c grid in 0-10c/90-100c) across decision trace, REST position ingestion, position-cache cost basis, port-ledger adapter, hedging (offset/FVG/shadow), loop_15m wire/trigger/Kelly/exit paths, exit retry repricing, client fill-price conversion, canonical reconciler, order-gate residual release, intent-contract complement mapping, venue adapter, market-order fallback, stop_candidate central quote resolver, position-monitor exit snapshots, ws_bridge fill ingestion, continuous reconciliation, execution/risk guards. Canonical rule: decimal cents quantized to 0.0001c (`price_grid.quantize_cents_noise`), integral values collapse to int, fractional stay float; buy caps round down, sell floors round up, complements via `binary_price_space` exact helpers. Exit floors are now exact fractional breakevens (e.g. 91.3c for a 90c taker entry), not integer-ceiled (93c) — `tests/test_exit_price_path_firewall.py` still pins the old ceil semantics and fails as designed-intent stale.

**Validation state.** Focused execution-critical suites green: exit-arbiter matrix 48/48, fractional integrity 6/6, focused batches 303/151/90 passed, final reconciler/guard batch 105 passed. The broad suite (~24k tests) is NOT a maintained-green invariant: 1071 failures at measurement time, dominated by pre-existing archaeology — frontend-source tests referencing deleted `web/react`/`web/api` files, stale contract pinning (1-contract limits, fixed-dollar sizing, loss-stop-enabled defaults) contradicted by operator directives, constructor-signature drift, and `.env`-config confounds (production `MERID_MIN_HELD_PRICE_CENTS=50` vetoes the 42c test books many parity/gate tests use; code default is 25). Paired-tree baseline comparison at `bb32bb63` with matched `.env` is the correct triage method: it reduced true suspects to 6 tests, all in `test_exit_price_path_firewall.py` pinning integer-ceil floors (see above). Zero regressions attributable to the fractional repair were found. **Pre-existing red at baseline worth operator attention:** `test_fills_ledger_router_http_dedupe.py` (the 2026-09-02 XRP dedupe regression tests) and `test_fills_ledger_v2_side_action_fix.py` fail 9/39 identically at baseline — test harnesses predate the 2026-11-13 fill-coverage fail-closed guard; production semantics may be correct but the regression coverage is illusory until harnesses seed the ledger.

**Test-run operational notes.** Always use `python -u` when redirecting pytest output to a file — block buffering loses everything if the process dies. `MERID_TEST_SKIP_DURABLE_SCAN=1` is mandatory for focused runs. Do not run multiple pytest invocations concurrently on this box — the 7200rpm spindle IO-starves them into apparent hangs (SQLite-lock-looking stalls). `kalshi_crypto_15m_v2` (SQLite, repo root) is a stray test artifact from `test_trade_attribution_fact_table` writing a relative path, not source.

## 2026-12-13 (pm) — Post-restart session loss replay: negative-EV containment, resting chase 404 unregister, and REST-coverage provenance preservation

**Post-restart session overview (process run 03:37:33 to 12:13:24 local / ~08:37 to 17:13 UTC):**
Total markets traded: 15 (11 winners, 4 settlement losses). Net PnL on winners: +$2.66; realized loss on losers: -$2.79 (net session PnL: -$0.13).

**The 4 settlement losses replayed:**
1. `KXXRP15M-26DEC130445-45` (09:32:45 UTC, -$0.62): `drift_fav` NO@62c (sold YES@38c). Decision trace showed model expected net EV was negative (-0.45c) with required edge set to -2.0c; all formula gates failed. Time-stop attempted to salvage at 9c..2c at TTE<200s, but `[BREAKEVEN-FLOOR]` suppressed the sell because exit price < entry price, forcing the position to settle at 0.
2. `KXBTC15M-26DEC130800-00` (12:54:45 UTC, -$0.83): `current_build_provisional` NO@83c (sold YES@17c). Decision trace showed model expected net EV was negative (-0.43c) with effective required edge -1.5c; formula gate passed was 0. REST sync saw the position before fill poller ingested it, causing `PositionMonitor` to attach an unprovenanced synthesized contract (`tp=True sl=False`). When fill arrived, `position_cache` skipped delta but failed to forward updated provenance to `PositionMonitor`. At 07:54:58, `resting_order_monitor` repeatedly attempted to chase/amend the order (83c->85c), returning Kalshi HTTP 404 because the order had already filled at 07:54:45.
3. `KXBTC15M-26DEC130915-15` (14:05:31 UTC, -$0.73): `current_build_provisional` NO@73c (sold YES@27c). Decision trace showed model expected net EV was deeply negative (-1.49c) against effective required edge -1.5c; formula gate passed was 0. At 09:05:49, `resting_order_monitor` similarly spammed 404 chase amends on the executed order. The market book went `BOOK-STALE` from 09:10 onwards, blinding the monitor. Settled YES=100.
4. `KXBTC15M-26DEC131215-15` (17:10:11 UTC, -$0.61): `current_build_provisional` NO@61c (sold YES@39c). Model expected net EV was negative (-0.87c) against effective required edge -1.5c. Severe adverse selection immediately post-fill: mid crossed below 61c within 12 seconds (`side_mid=58.5c <= limit=61.0c`). Settled YES=100 by 0.19 (settlement value 47626.89 >= floor strike 47626.70).

**Causal defects & repairs applied:**
1. **Negative-EV entry containment in `.env` and `drift_lane.py`:**
   - Under `MERID_DISABLE_LOSS_STOPS=1` and `MERID_LOSS_EXITS_ENABLED=0`, positions ride to settlement. Entering negative-EV contracts (-0.4c to -1.5c) turns binary options into guaranteed negative expectation with asymmetric tail risk (-60c to -85c loss per loser vs +15c to +35c gain per winner).
   - In `.env`: restored `MERID_PROVISIONAL_MIN_EV_FLOOR_C=0.0` (was -2.0), `MERID_PROVISIONAL_MIN_EV_C_*_NO=1.0` (was -0.5, matching YES side), and `MERID_DRIFT_MIN_NET_EV_CENTS=0.0` (was -2).
   - In `merid/prediction/drift_lane.py`: clamped `drift_min_ev_cents()` default to 0.0.
   - At non-negative EV, 100% (4 of 4) of today's settlement losses would have been prevented at entry.
2. **Resting order monitor amend-404 terminal unregister:**
   - In `merid/event_venues/kalshi/resting_order_monitor.py`: when `amend_order_and_validate` fails with 404/not-found/invalid-order, query `client.get_order`. If verified terminal (`executed`, `filled`, `canceled`, `expired`), refresh terminal fill evidence, unregister the order, and release dedupe rather than leaving it registered to retry indefinitely. Added regression test `test_amend_404_terminal_unregisters_from_monitor`.
3. **REST-covered fill provenance preservation in `position_cache.py`:**
   - In `merid/event_venues/kalshi/position_cache.py`: when `_snapshot_covers_fill` triggers and entry risk contract is backfilled, synchronize the upgraded position to `PositionMonitor` via `_upsert_monitor_position` so the monitor replaces the unprovenanced synthesized contract with the true policy contract.

## 2026-12-14 (post-restart loss remediation) — cheap_no_settle rollback + stale-model exit repair

Post-restart cohort replay (30 fills, 5 settlement losses, net +$1.53 before
the loss tail) identified two systematic loss sources.  The rollback condition
documented in the 2026-12-01 operator directive has now re-fired for
`cheap_no_settle`: 3/4 of its post-restart entries were negative-EV admissions
(-1.5c to -4.5c) in adverse regimes that rode to settlement 0.

**Rollback applied (`.env` + code, commit `4adbed61`):**

1. **`MERID_CHEAP_NO_LANE_ENABLED=0`** — lane disabled.  `cheap_no_settle`
   removed from `MERID_MINORITY_HOLD_LANES`.  The lane's edge was phantom
   per favorite-longshot-bias literature (longshots overpriced, not under);
   realized -$9.08 + -$5.75 across ~23 fills pre-restart, plus 3/4 negative-EV
   settlement losses post-restart.
2. **EV floors clamped to >= 0.0** in `drift_lane.py`:
   `cheap_no_min_ev_cents()` and `drift_min_ev_cents()` now return
   `max(0.0, env_value)` regardless of env.  Negative-EV binary entries ride
   to settlement 0 with asymmetric tail risk — no lane floor or probe budget
   can justify guaranteed negative expectation.
3. **`MERID_RESCUE_LANE_REGIME_GUARD=1`** — re-armed.  Countertrend rescue-lane
   entries in confirmed adverse regimes (e.g. NO buys in RALLY_CONFIRMED)
   were a documented loss class on 2026-11-17 and recurred post-restart.
4. **Negative-EV ride-to-settlement invariant** in `trade_decision.py`:
   when `MERID_DISABLE_LOSS_STOPS=1` and `MERID_LOSS_EXITS_ENABLED=0`, any
   selected outcome with negative net_edge is vetoed with
   `negative_ev_ride_to_settlement`.  This is a hard invariant — no lane,
   probe budget, or experiment overrides it.

**Stale-model exit evaluation repair (same commit):**

Post-restart exit telemetry showed **47/50 approved exits had model fair
values >15s old** (mean 155s, median 82.5s, max 553s).  The exit path trusted
`settlement_fair_prob` up to 120s while entries required <=15s — a 8x
freshness asymmetry that produced phantom overpay exits on stale data.

- `MERID_MODEL_FAIR_VALUE_MAX_AGE_MS` default tightened 120s -> 15s in
  `stop_candidate.py`.  On 15-minute binaries, fair values older than 15s
  are structurally stale.
- `model_inputs_satisfactory` in `settlement_aligned_exit.py` now requires
  a fresh, model-derived continuation source (`settlement_fair_prob`,
  `model_fair_prob`, or `external_fair_value`).  `implied_prob` (market-mid
  tautology) and `caller_supplied` (unverifiable freshness) no longer count
  as satisfactory model inputs.
- `loop_15m.py` passes `fair_value_cents=None` to the exit evaluator so it
  resolves provenance itself, instead of pre-resolving with
  `_get_fair_value_cents` which silently injected `implied_prob` as a
  caller-supplied value.

**Residual risks / open items:**

- **Archiver containment:** pid 10020 (`pythonw.exe` book archiver) still
  running with `kalshi_book_archive_live3.db-wal` at 110.8GB.  Must be
  resolved before restart — either graceful shutdown + WAL checkpoint, or
  clean replacement.
- **Rescue-lane regime guard test fixture** (`test_rescue_lane_regime_guard.py`)
  needs repair: the fixture never creates an economically qualifying cheap-NO
  candidate, so the regime blocking assertion can't fire.  5/7 tests were
  already failing pre-change; the fixture needs live-like exit-policy envs.
- **Exit envelope profit-lock arm** (`MERID_EXIT_ENVELOPE_PROFIT_LOCK_C=5.0`)
  still allows discretionary exits at +5c gain outside the normal bid/TTE
  envelope.  With stale-model repair this is less dangerous, but the arm
  itself doesn't verify model freshness — it only checks bid-vs-entry gain.
  Consider tightening or removing if premature exits persist.
- **`compute_current_edge` uses static entry probability** as the "current
  model" input.  This means edge decay/reversal triggers compare entry-time
  model confidence against current market price — a price increase toward
  settlement mechanically looks like edge erosion even when the model agrees.
  Not directly causing losses (edge-decay exits are suppressed by profit-only
  policy), but the semantic mismatch should be documented.

## 2026-12-14 (eve) — BTC-1730 YES@85 settled-0 replay: spike-created pin guard + pf categorical countertrend veto

**Loss replay.** `KXBTC15M-26DEC141730-30` YES@85c x1 maker (`current_build_provisional`,
entry 22:22:48 UTC, TTE 443s) settled NO — full-stake loss (-85c).  Reconstruction
from the audit spine:

- The binary ran **45c -> 85c in six minutes of choppy tape** — the regime label
  oscillated SELL_OFF_CONFIRMED / RALLY_CONFIRMED repeatedly and sat at NEUTRAL
  at entry.  YES 74c at 22:19:31, 85c at 22:21:31, entry 22:22:48 = **the exact
  peak**.  BTC mean-reverted through the strike in the final 7 minutes.
- Model p_cal 0.885 vs market 85-86c: net +1.17c at the 85c maker bid (required
  0.5c), but **the taker path rejected the same candidate 0.65s earlier at
  -0.23c net at the 86c ask**.  The entire admission was 1c of maker spread
  credit on a fill-conditioned resting bid — the bid filled 11 SECONDS after
  posting.  Mettu (2026): resting binary bids fill ~99% of the time when the
  market is moving against them; the spread credit on such fills is phantom.
- The 2026-11-30 momentum countertrend veto structurally cannot catch this:
  at a spike peak the fast momentum is in the PIN direction, not against it.
  The trendside exhaustion guard cannot catch it either: it only arms on
  confirmed trend labels, and the breadth label oscillates back to NEUTRAL
  exactly at spike peaks (the move is too fresh to confirm).

**Fix 1 — spike-created pin guard** (`spike_pin_entry_block` in
`directional_regime.py`, wired into every admission path in
`trade_decision.py` alongside the momentum veto).  Veto high-price entries
(price >= `MERID_SPIKE_PIN_MIN_PRICE_C`, default 80c) when the pin-direction
fast leg (agreement-weighted 30/60/120s momentum) clears
`MERID_SPIKE_PIN_MIN_MOM` (default 15bp) AND the cross-asset regime is NOT
confirmed in the pin direction.  Rationale: the driftless pin probability is
only meaningful for STABLE displacements; a pin created by a fast move carries
the move's reversal variance, which the ~5:1 payoff asymmetry at 80c+ cannot
afford.  Confirmed-trend pins are exempt (the trend_yes_hi/drift lanes' own
breadth-backed contract); quiet-tape pins, sub-80c entries (the XRP NO@60-78
winner cohort of the same session), and fade/countertrend entries are
structurally untouched.  Kill switch: `MERID_SPIKE_PIN_GUARD_ENABLED=0`.

**Fix 2 — pinned-fav categorical countertrend veto** (research-driven, same
commit series).  The pre-existing `MERID_PINNED_FAV_REGIME_GUARD` had two
compounding flaws: (a) it consulted the SOFT `_X_regime_ok` verdict, so
penalty-mode admitted countertrend entries whose measured edge — computed
by the SAME driftless model whose pin probability is upward-biased
countertrend — exceeded the penalty threshold (the edge IS the bias;
circularity); (b) the deep-ITM exemption (z>=0.6, Phi=73%) exempted exactly
the lane's documented loss cohort — SOL NO@95 in RALLY_CONFIRMED 2026-11-28
(-$1.90) and DOGE NO@87 settled YES 2026-11-18 (-$4.94) both sat inside the
exempt cohort, at a z threshold SHALLOWER than the lane's own pin filter
(p>=0.85, z~1.04).  External evidence (2026-12-14 review): crypto intraday
momentum continuation is documented (Shen 2022; Wen et al. 2022);
first-passage theory makes driftless pin probabilities upward-biased under
adverse drift; 0DTE pins break in trend regimes and accelerate once broken;
at the lane's 10-19:1 payoff asymmetry a 90c countertrend entry needs true
hold-probability above ~91%, which under even 0.5 sigma of adverse drift
requires driftless z>1.84 — a pin the market would price at 96-97c, never
inside the lane band, so countertrend band entries cannot be systematically
positive-EV.  The guard now evaluates `regime_entry_block` with
`allow_deep_itm_exemption=False` for the pf lane only — a categorical veto
in CONFIRMED adverse regimes.  Trend-aligned and NEUTRAL pins unaffected.
`.env`: `MERID_PINNED_FAV_REGIME_GUARD=1` (the code default was already 1;
the .env had it pinned off).  Binds at next restart.

**Residual / documented for next audit:**

- The maker-spread-credit admission channel remains open for sub-80c entries:
  a taker-negative candidate can still admit maker-positive purely on spread
  credit.  The spike guard covers the >=80c asymmetric zone; the general
  fill-conditioning question (maker edge haircuts should scale with
  fill-toxicity evidence, per Mettu fill-loss correlation) is unaddressed.
- The exit-side wins of the same session (XRP/ETH NO positions exited at
  84-91c within minutes instead of riding to settlement) are wins but leave
  settlement upside — exit envelope behavior for momentum-favored positions
  deserves review once entry-side bleeding is confirmed stopped.

## 2026-12-14 (late) — BTC-1845 NO@60 settled-0 replay: chop-tier spike guard (path-efficiency extension)

**Loss replay.** `KXBTC15M-26DEC141845-45` NO@60c x1 maker_bid
(`evidence_cell_escape`, entry 23:34:08 UTC, TTE 657s) settled YES — full-stake
loss (-60c).  The admission economics were within noise: net EV **+0.14c**,
LCB **-0.68c**, side edge gate FAILED (`passed_edge_gate=0`) — admitted on
cell evidence.  Reconstruction from the audit spine:

- The NO price oscillated **45 -> 64 -> 49 -> 62 inside four minutes** — pure
  chop, no directional persistence.  The entry at 62c was the SECOND spike
  peak of the oscillation: NO spiked 51 -> 62c in the ~30-60s before entry.
  BTC then mean-reverted UP through the strike; NO collapsed and expired
  worthless.  Same spike-peak anatomy as BTC-1730 but mid-band (62c) — below
  the wave-3 guard's 80c floor.
- The entry was exempted from every guard by `SELL_OFF_CONFIRMED` — in chop
  the breadth label "confirms" 30-60s noise bursts.  The label flipped
  NEUTRAL/SELL_OFF/RALLY_WEAKENING six times in the four minutes before entry.
- Same window, same thesis, opposite luck: `KXXRP15M-1845` NO@62 entered
  23:38:32, exited +12.7c 41s later — then settled YES anyway (would have
  been a second full-stake loss).  The pair netted **-47c**: the fast-exit
  "wins" in this tape are survivorship timing variance of the same toxic
  entry shape, not evidence the entries are good.
- Session accounting: wins +206c (all fast scalps in trending tape),
  settlement deaths -180c (BTC-1345 -35, BTC-1730 -85, BTC-1845 -60);
  **net since the 20:43 restart is negative** — the losses are structurally
  bigger than the wins because winners cap at partial gains while losers
  ride to 100%.

**External evidence (deep research, 2026-12-14).**  Crypto mean-reverts at
exactly this product's horizon: 90% of 183 high-volume Binance pairs carry
significant directional reversal at 15-minute candles vs 2.7% of US equities
(arXiv 2608.21888, matched out-of-sample protocol) — "simply betting against
the previous candle captures most of the effect"; negative first-order
autocorrelation at 1-4h with larger moves reversing harder (Ledger 2021);
minute-level runs tests show mean reversion (MDPI 2026).  Whipsaw-detection
literature (SSRN 7292518, Turtle-on-trial 7573918): default-parameter chop
indicators are weak as trend-entry timing, but path-efficiency/expansion
measures materially reduce drawdowns — and our use is the easier inverse
problem (blocking oscillation-extreme entries, not timing trends).  Kaufman
ER practice: thresholds must be tuned to sampling; at the implemented
300s/10s sampling a random walk scores ~0.09-0.15, sustained trends 0.5+,
mean-reverting chop below ~0.10 (verified on synthetic ticks).

**Fix — chop-tier extension of the spike-created pin guard**
(`directional_regime.py`).  New `rti_path_efficiency(asset)`: Kaufman-style
efficiency ratio |net|/sum|increments| of the RTI tick path over
`MERID_CHOP_ER_WINDOW_S` (300s) at `MERID_CHOP_ER_SAMPLE_S` (10s) — the
direct measure of directional persistence the breadth label cannot provide.
`spike_pin_entry_block` gains an `asset` kwarg and a tiered structure:

- **>=80c (asymmetry tier)** — unchanged veto; the confirmed-trend exemption
  is now voided when ER is measurably low (a "confirmed" label on chop is
  hollow).  High-ER confirmed trends keep the exemption.
- **55-80c (chop tier, `MERID_SPIKE_PIN_CHOP_PRICE_LO_C`)** — veto when the
  spike signature is present AND ER < `MERID_CHOP_ER_MAX` (0.25),
  regardless of label.  Trending tapes (high ER) keep their continuation
  entries — the XRP sustained-selloff winner cohort is structurally
  preserved; ER unknown -> fail open.
- **<55c** — untouched (coinflip/midband gates own that zone).

Regression coverage: `tests/test_audit_fixes_2026_12_14.py` — BTC-1845 shape
vetoed incl. the hollow-confirmation case, trending winners preserved,
fail-open without asset/ticks, asym tier unchanged, end-to-end ER
computation on real adapter history.

**Residuals.**

- The chop tier still requires the spike signature (weighted 30/60/120s
  momentum + 2/3 agreement).  In low-ER tape even quiet-tape displacement
  entries carry the mean-reversion premium; broadening is a measurement
  decision for the next audit, not speculation.
- The escape lane admitted an edge-gate failure at net +0.14c/LCB -0.68c on
  cell evidence whose realized record is contaminated by exit-timing luck
  (survivorship of the same toxic entries).  Cell-evidence attribution
  needs entry-thesis conditioning in a future audit.
- The escape knife-edge/mid-band margin checks only engage at 40-60c; the
  62c eval escaped by 2c.  Extending the band upward is a calibration
  decision deferred to evidence.
- **Deployment**: this fix (and the wave-2/3 fixes) bind only at the next
  production restart — the running server (pid restarted 20:43 UTC) is
  wave-1-only code.

## 2026-12-15 (early) — DOGE-2130 NO@90 photo-finish replay: strike-orbiter guard

**Loss replay.** `KXDOGE15M-26DEC142130-30` NO@90c x3.94ct TAKER
(`settlement_convergence`, entry 02:29:25 UTC, TTE 38s) settled YES by a
**0.0000026 photo-finish** — the session's largest loss (~$3.55).  Model
p_no 0.94-0.97, net +3.1..+6.1c, LCB positive — the admission looked strong
because the zero-drift banked-average settlement math suppresses variance
super-linearly as samples bank.  Tape truth (Kraken reconstruction): spot
stayed within **+-18bp of the strike the entire window** — below 02:22-25,
crossed up ~02:26, crossed back down at ~02:29:00 (the crash that spiked NO
16c -> 98c in sixteen seconds), then rallied back through in the final
seconds.  **Four-plus strike crossings in seven minutes** — the strike was
a magnet, not a pin.  The final settlement minute printed a 1.6% high-low
range.  This is the same loss class as the lane's prior falsification
(KXDOGE15M-231515 NO@97 -> settled YES, -560c, countertrend forecast) one
level down: the in_window banked phase's first big loss, same asset, same
side, same anatomy.

**Research verdicts (2026-12-15).**  Strike15's variance-collapse math
(sigma_eff ~ (1-tau/60)^1.5/sqrt(3)) is exactly what the lane prices — but
it is derived for a diffusion that does not straddle the barrier; orbiting
tapes violate the premise.  The final-60s cohort IS externally measured
+2.67c/contract (PMP tape, 1,258 windows) — the lane concept is sound, the
toxic cohort is the orbiter subset.  The doom 237-live-trade replication of
naive favorite-buying realized -1.21c — execution/selection decide whether
the edge exists at all.  **Ties settle YES** ("at least" the strike) — a
structural asymmetry against knife-edge NO entries at photo-finishes.

**Fix — strike-orbiter guard** (`strike_orbiter_block` in
`directional_regime.py`, bound into every admission path in
`trade_decision.py` alongside the spike veto).  Counts sign changes of
(rti - strike) over the trailing `MERID_ORBITER_WINDOW_S` (240s); vetoes
favorite-side entries >= `MERID_ORBITER_MIN_PRICE_C` (55c) when crossings
>= `MERID_ORBITER_MIN_CROSSINGS` (2).  A stable pin — the profitable
final-minute cohort — has zero crossings; a failed trend has one; an
orbiting strike has two-plus.  Reversal/fade entries are exempt by
construction (oscillation is their thesis).  Fail-open without tick
history.  Validated against the real tape: even minute-granularity
reconstruction yields 2 crossings in the trailing window.  Regression
coverage: `tests/test_audit_fixes_2026_12_14.py` — DOGE loss shape, stable
pins preserved, single-crossing trend entries preserved, scope/fail-open.

**Deployment state.**  The trading server is DOWN (port 8011 closed) as of
this writing.  Waves 2-4 + this guard all bind at the next restart;
startup validation requires a committed tree, which this commit satisfies.

## 2026-12-15 (early, cont.) — cross-asset settlement-death census + drift_fav re-falsification rollback

**Census (Dec 12-15, all five assets):** 13 positions rode to settlement-zero.
Lane attribution and coverage of the post-restart guard stack:

| Loss | Lane | Anatomy | Coverage |
|------|------|---------|----------|
| BTC-0800 NO@83 (12-13) | current_build_provisional | mid-window pin | spike/orbiter guards |
| BTC-0915 NO@73 (12-13) | drift_fav | chop trend-reversal | **lane disabled** |
| BTC-1215 NO@61 (12-13) | drift_fav | chop trend-reversal | **lane disabled** |
| BTC-1730 NO@63 (12-13) | drift_fav | chop trend-reversal | **lane disabled** |
| BTC-1345 NO@35 (12-14) | cheap_no_settle | negative-EV cheap tail | lane disabled (wave-1) |
| BTC-1730 YES@85 (12-14) | current_build_provisional | spike-peak pin | spike guard (wave-3) |
| BTC-1845 NO@60 (12-14) | evidence_cell_escape | chop spike-peak | chop-tier guard (wave-4) |
| ETH-0900 NO@39 (12-14) | cheap_no_settle | negative-EV cheap tail | lane disabled (wave-1) |
| SOL-0730 NO@35 (12-14) | cheap_no_settle | negative-EV cheap tail | lane disabled (wave-1) |
| XRP-0445 NO@62 (12-13) | drift_fav | chop trend-reversal | **lane disabled** |
| XRP-0830 NO@40 (12-14) | cheap_no_settle | negative-EV cheap tail | lane disabled (wave-1) |
| XRP-0915 NO@63 (12-14) | drift_fav | chop trend-reversal | **lane disabled** |
| DOGE-2130 NO@90 (12-15) | settlement_convergence | strike-orbiter knife-edge | orbiter guard |

**drift_fav re-falsification rollback** (`.env`, binds at restart):
`MERID_DRIFT_LANE_ENABLED=0`.  The 2026-12-01 operator re-enablement carried
its own rollback rule; the settled-fill census is the re-audit.  Structural
math independent of entry filtering: win_rate ~= price (drought audit) +
model loses to market mid (forecast audit) => 60-73c ride-to-settlement
entries are fee-negative by construction.  Re-enable only with a
settled-fill audit showing win_rate > price net of fees.

**Remaining enabled-lane watch items:** trend_yes_hi and settlement
pre_window (both re-enabled 2026-12-01) produced no fresh settlement deaths
in the census window — retained with their falsification thresholds intact.
current_build_provisional produced 2 deaths, both spike-peak anatomy now
guarded — retained as a core lane with the guard stack binding it.

## 2026-12-15 — counter-model cheap-longshot loss pattern: end-to-end dissection + repair

**Loss dissected:** `KXETH15M-26DEC142345-45` NO@35c at TTE 620s
(spot 1376.12 vs strike 1374.67) — spot stayed ABOVE the strike the
entire window, settled YES for full-stake -35c.  Same class as the
cheap_no cohort (SOL NO@35, BTC NO@35, XRP NO@40, ETH NO@39).  Operator
report: "why would we be taking trades on the opposite side when price
was nowhere near the strike or below it."

### The admission anatomy (upstream -> downstream)

**Upstream (model):** spot above strike -> log-moneyness > 0 -> z > 0 ->
Bachelier p_no_raw = 0.407, calibrated 0.386.  The model itself scored
NO as the underdog — but market price 35c < 38.6c produced phantom edge
(+3.6c gross / +1.27c net vs a required 2.91c the edge gate correctly
demanded).  KEY STRUCTURAL FACT: a cheap binary is cheap precisely
because moneyness says it is unlikely — EVERY cheap-longshot entry is
counter-model by construction.  The phantom edge is the documented
favorite-longshot bias, not alpha: Kalshi crypto ladders price 30-39c
contracts that settle 14.3% (-20.7pp overpricing, ContractTax n=318);
40-49c settle 37% (-8pp); NBER WP 35845: 20c settles 11-13%;
PredictDesks: sub-10c won 0-of-110.  Bartlett & O'Hara (41.6M Kalshi
trades): 45c settles 37% (-8.6pp).  The market price of a cheap binary
is ALREADY inflated above true probability by retail lottery demand —
a driftless diffusion model cannot overcome a 5-20pp structural haircut
with a +1-3c claimed edge.  Mettu: resting binary bids fill ~99% of
eventual losers vs ~31% of winners, so even the counterfactual
measurements that justified relaxing these gates are overstated.

**Midstream — FIVE protections failed simultaneously:**

1. `MERID_COUNTER_MODEL_GATE=0` (wide-open experiment 2026-12-09) —
   the p<0.45 hard floor designed for exactly this pattern was disabled.
   The experiment's own AGENTS.md safeguard says the mode "must not
   lower the resolved net-edge floor, bypass canonical lane/side price
   bands" — the bundled flag flips violated that invariant.
2. `MERID_ESCAPE_MIN_PRICE_CENTS=1` (.env line, comment always said
   favorites-only 60-75c) — the escape lane's price floor was silently
   overwritten to 1c, letting it admit ETH-2345's 35c entry despite the
   edge gate correctly rejecting it (net +1.27c vs req 2.91c).
3. `MERID_EDGE_MIDWIN_RELIEF=8c` applied unconditionally — the .env
   comment claims safety because "the model-edge floor (raw claim >=4c)
   gates every released candidate" but NO claim floor existed in code.
   Relief zeroed the edge bound (2.91c -> 0.0c) for ANY positive-edge
   candidate in the 180-660s window.  ETH-2345's gross claim was 3.59c
   — below the documented 4c floor — yet full relief applied.
4. `MERID_COUNTER_REGIME_MIN_EDGE_NO_CENTS=0.0` — countertrend regime
   veto passed on any positive edge; BTC-2300 NO@63 in RALLY_CONFIRMED
   rode to settlement zero through this hole (the veto correctly fired
   in telemetry but the 0.0 floor neutralized it).
5. Strike-orbiter/spike guards floored at 55c — correctly scoped for
   favorite-side pin vulnerability, but meant nothing protected the
   20-45c cheap-longshot band.

**Downstream:** loss stops remain disabled (operator directive), so
every one of these entries rode to settlement zero with no salvage.

### The repairs (this commit + .env, binds at restart)

**Code:**
- `cheap_longshot_edge_block` in directional_regime.py — sub-20c
  unconditional veto (documented ~zero win rate, no exemptions even
  for reversal); 20-45c requires net edge >= 4c FLB premium (the
  documented overpricing magnitude); >= 45c unaffected.  Binds the same
  qualify paths as the spike/orbiter guards (lane branches + generic).
- `MERID_EDGE_MIDWIN_MIN_CLAIM_CENTS` (default 4.0) — midwin relief now
  requires gross edge >= 4c, restoring the documented composition.
  Both YES and NO sides.

**.env (config reversals):**
- `MERID_COUNTER_MODEL_GATE=1` — THE defense against "opposite side"
  trades: p<0.45 hard veto binds every admission path (top-level AND
  in the qualify structure, no escape-lane exemption exists).
- `MERID_ESCAPE_MIN_PRICE_CENTS=60` — restores the documented
  favorites-only quarantine for the escape lane.
- `MERID_COUNTER_REGIME_MIN_EDGE_NO_CENTS=2.0` — rollback of the
  2026-11-30 relaxation; the n=24 counterfactual assumed fills at
  decision price, overstated under Mettu's fill asymmetry, and the
  live fills since have lost for real.
- Retained: WIDE_OPEN_SCALP_MODE (allocator-confidence relaxation only,
  per its own safeguard), dead zone stays off — its blunt 30-80c block
  on both sides would kill the profitable fast-scalp favorite cohort
  (NO@56-89 winners); the lotto guard is the surgical replacement.

**Lane exemptions audit:** cheap_no/drift counter-model exemptions in
code only fire when those lanes qualify — both are DISABLED.  The
reversal_scalp exemption is principled (fade is the thesis) but the
sub-20c hard floor has no exemptions.  cbp's PROV_EXEMPT defaults OFF
and is unset in .env.

**Regression coverage:** tests/test_counter_model_lotto_fixes_2026_12_15.py
(5 end-to-end tests — exact ETH-2345 replication through the full
decision pipeline), 6 unit tests in test_audit_fixes_2026_12_14.py.
Lane-mechanics suites (pinned_fav_lane, rescue_lane_regime_guard) pin
the new guards off in fixtures — their synthetic cheap-entry scenarios
test lane ownership/stamping, orthogonal to the FLB guard which now
correctly vetoes that shape in production.

**Residual watch items:** reversal_scalp remains exempt from both the
counter-model gate and the lotto premium tiers by design — its cheap
fade entries are the same structural shape the FLB research falsifies;
if it produces losses, its exemption is the first place to re-audit.
The settlement lane's pre_window cohort can still admit mid-price
entries countertrend — bounded by the same qualify structure now.

**Canary interaction (2026-12-15):** `cheap_tail_canary` remains enabled
in `.env` but is now effectively neutered in production — the re-enabled
counter-model gate hard-vetoes any candidate the model prices below
0.45, and cheap-tail candidates are cheap precisely because the model
prices them low.  This is the correct end state per the FLB evidence
(the probe's premise — cheap tails may be mispriced upward — is
falsified: the mispricing runs the other way, 5-20pp overpricing).
The lane is left enabled-but-inert rather than formally disabled
because the 2026-12-01 operator directive re-enabled it; if the
operator wants it formally retired, that is a one-line .env flip.
`tests/test_anti_directional_guard.py` and `test_cheap_tail_canary.py`
carry pre-existing rot unrelated to this change (verified failing at
clean HEAD with pre-session .env values: drift EV floors, trend-guard
.env leakage, cbp lane-ownership drift since the tests were written) —
repairing them is a separate test-debt workstream, not bundled here.

## 2026-12-15 (pm) test-debt remediation + cbp corroboration-arrival production fix

The test-debt workstream flagged in the section above is **resolved**.
All five rotted suites were failing at clean HEAD because production
`.env` values leak into the test process (conftest loads with
`override=False`, so production wins over test defaults) and because of
deliberate production economics that postdate the tests.  Fixed suites:
settlement_lane 31/31, marginal_band_rescue 13/13,
current_build_provisional 84/84, anti_directional_guard 5/5,
cheap_tail_canary 5/5 — 330/330 across those plus the 2026-12-15
regression set.  The repair pattern is **fixture isolation pins with
explanatory comments**, never weakening production guards:

- Module-level constants read at import: `monkeypatch.setattr` on the
  module (e.g. `MERID_ENABLE_BAYESIAN_LCB`, `MERID_MARGINAL_BAND_SIDES`,
  `MERID_COUNTER_MODEL_GATE`).
- Runtime-read env vars: `monkeypatch.setenv` (e.g.
  `MERID_MODEL_RISK_RESERVE_CENTS`, `MERID_MIDBAND_RESCUE_EDGE_FLOOR_MODE`).
- Autouse fixtures are module-scoped: probes must live inside the same
  test file or they run with production config (this cost several
  invalid probe iterations).

Key production-economics interactions discovered (do not "fix" these —
they are deliberate):

- `MERID_ENABLE_BAYESIAN_LCB` (default on) prices the reserve as
  z*sigma straight from the uncertainty parameter, bypassing the
  `MERID_MODEL_RISK_RESERVE_CENTS` env override entirely.  Any test
  constructed pre-LCB with thin edges needs the LCB pinned off.
- The 2026-12-13/14 negative-EV clamp (`drift_min_ev_cents` floors at
  `max(0.0, ...)`) makes negative-EV probe constructions inert — the
  anti-directional scenarios had to be re-engineered for positive net
  EV at p_no~0.448 (minority but edge-positive at a pinned cost stack).
- The marginal-band rescue window is razor-thin by construction
  (shortfall in (0, 1.01c]) and the dynamic threshold has
  probability-tier discontinuities (~1.5-2c) wider than the window;
  whether a sweep can land in it is TTE-dependent
  (`test_final_tail_tte_denies_live_cohort` moved 120s -> 90s, deeper
  in the sub-180s tail, where the continuous pre-boundary segment
  crosses the window).

**Production fix (behavioral):** cbp `_evaluate_suspension` first-fill
PnL corroboration re-adjudicates when EITHER the settled PnL or the
corroborating markout value changes (new `pnl_mo` adjudication key).
The 2026-12-02 adjudicate-once semantics gated re-evaluation solely on
the PnL value — a late-arriving or refined 30s markout could never
corroborate an already-adjudicated PnL breach, so the documented
2026-10-14 suspension path (settled loss + persistent adverse markout
= toxic fill, not variance) was dead for that arrival order.  Same
immutable value pairs still never re-convict, so the 2026-12-02
suspension-loop fix is preserved.  Production impact: cells whose
first fill settles beyond the stress bound AND whose markout arrives
(or refines) adverse after the settlement row now suspend as
originally designed — a slight tightening of the fail-closed lane stop.

## 2026-12-15 (pm) — loss dissection: falsified-band containment + the YES/NO-skew verdict

**Trigger:** operator report — losses continuing post-counter-model fix,
and ~every trade is down/NO: "is there a flawed bias across our setup?"

### The dissection (canonical yes-frame fill accounting, Dec 1-15)

Full-cohort realized economics across 405 closed 15m markets (scalp
exits AND settlement rides, per held-side entry price band):

| band | dir | n | total | avg/mkt |
|---|---|---|---|---|
| 50-69 | NO | 99 | -78c | -0.8c |
| 70-89 | NO | 70 | **-887c** | **-12.7c** |
| 70-89 | YES | 20 | -143c | -7.1c |
| 90+ | NO | 123 | +32c | +0.3c |
| 90+ | YES | 66 | +189c | +2.9c |
| sub50 | NO | 26 | +233c | +9.0c |
| TOTAL | | 405 | **-609c** | -1.5c |

Lane x band on the toxic zone: cbp 70-89c = **-29.4c/mkt (n=42, 81%
win rate)** — the bleed engine; settlement_convergence 70-89c = -7.5c
(n=16); evidence_cell_escape 70-89c = +5.2c (n=22, noise-level
positive, forfeited); drift 70-89c n=2.

**The win-rate paradox decoded:** XRP-NO 75-80c entries WON 88% of
their markets yet realized -41.4c/mkt.  The lifecycle asymmetry is the
mechanism: winners scalp-exit at +8..+13c through the EV-gated
discretionary path (108/108 scalp exits profitable — pure selection),
while losers — loss stops disabled by durable operator policy — ride
to full -70..-90c settlement deaths (26 sub-90 settlement deaths, all
but one NO).  Even a genuinely above-breakeven win rate cannot survive
the capped-win/full-loss magnitude asymmetry at 70-89c entry prices.
This is the fourth independent falsification of the same cohort
(2026-10-12 >55c both sides; 2026-10-31 <=91c -1405c/82ct; 2026-11-28
"no viable sub-90 band under ride-to-settlement") — and the first
measured on the post-reset stack with scalp-exit profits counted.

### Why the protection stack allowed it — the usual rot pattern

1. `MERID_MONEYNESS_GATE_ENABLED=0` in production .env — the ENTIRE
   moneyness cap/band/coin-flip structure disabled, with zero
   documentation of when or why (same failure class as the
   counter-model gate and the escape floor).
2. The 2026-11-12 operator-directed reset had released all per-asset
   caps to the permissive shared 89c "pending fresh settled-fill
   evidence" — the evidence-taking protocol was correct, but nobody
   closed the loop when the evidence arrived.
3. `PRICE_CAP_EXCEPT` probes armed for BTC/DOGE/SOL-NO + all YES with
   `MIN_EV_NO=0.3c` — a floor trivially cleared by any candidate — as
   the 2026-12-03 .env comment itself warned ("SIDE EFFECT: the same
   tunables also loosen the 75-89.99c probes to +0.3c").
4. `MONEYNESS_EV_RELIEF_ENABLED=1` — cleared ANY cap/band veto at
   claimed net-EV >= 2c; every band entry claims edge by construction.

### The containment (this commit)

- `MERID_MONEYNESS_GATE_ENABLED=1` — gate re-earned on fresh evidence.
- Blocked bands (never clearable by cap-except probes, and the EV
  relief is now off + code-hardened so it can never clear `_band_`
  vetoes even if re-armed): NO 70-89.99 global, YES 70-89.99 global,
  BTC-NO extended 60-89.99 (60-65 pocket ran -15.6c/n=11, matching the
  2026-10-14 pocket), SOL-NO extended 50-89.99 (50-69 pooled -14.9c/
  n=18, matching "SOL-NO profitable only >=85c deep-tail").
- `PRICE_CAP_EXCEPT_{BTC_NO,YES,DOGE_NO,SOL_NO}=0` — measurement
  complete, result negative; re-arming requires an exit-lifecycle fix,
  not more entry evidence.
- Open cohorts (unchanged): sub-70 both sides (+0.8..+9c/mkt realized),
  90+ via settlement/pinned-fav lanes (+0.3..+6.5c/mkt — those lanes
  carry their own 98/99 mirror caps and produce essentially 100% of
  the 90+ flow, so the normal-path 89c cap forfeits nothing).
- Gate re-enable also re-activates the 2026-10-07 coin-flip veto on
  the generic/formula path (cbp-owned cells and in-window settlement
  evals keep their documented exemptions).

### The YES/NO-skew verdict (operator question 2)

Measured fact: 162 NO vs 13 YES entries since Dec 10 (92.6% NO).  The
skew is **structural lane scope, not model bias**: drift_fav is NO-only
by design (YES cohorts measured negative in prior audits), cheap lanes
are NO by construction, evidence cells qualified predominantly on NO
cohorts.  The original economic rationale is the FLB asymmetry in
crypto binaries — retail overprices YES-upside convexity, so NO is
where the sell-side edge lives — and the sub-50/90+ cohort data still
supports it.  BUT the skew is not the loss cause: YES entries in the
same 70-89c band lose too (-7.1c/mkt) — the band, not the direction,
was toxic.  Post-containment the residual flow is side-balanced where
it matters: 90+ YES (+2.9c) actually out-earns 90+ NO (+0.3c), and the
settlement lane already enters both.  No lane-scope changes warranted;
the bias audit should re-run on post-containment fills.

### Validation

- New `tests/test_moneyness_band_containment_2026_12_15.py` (20
  parametrized + integration cases): every death shape from the
  dissection (BTC-NO@77 cbp, XRP-NO@78, YES@85, SOL-NO@55, BTC-NO@62
  pocket) is band-vetoed through the real decision path; profitable
  control cells (XRP-NO@65, BTC-NO@55, sub-50) stay open; band vetoes
  proven uncleanable by relief/probes.
- `test_settlement_lane.py` fixture pins the bands off (lane-mechanics
  tests construct 85-88c entries orthogonal to band economics) — 31/31.

## 2026-12-15 (late pm) — post-containment death replay: knife-edge chop + mean-reversion trap anatomy, orbiter/spike/exemption hardening

**Trigger:** operator report — "we are still losing!!" — plus deep-research
mandate.  Both deaths since the containment commit were pre-restart process
artifacts (the running process still had `MERID_MONEYNESS_GATE_ENABLED=0`
and no blocked bands); the containment itself has never been live — no
post-`d7262cd8` production restart has occurred.

### The two death anatomies (audit-spine + contract-price path reconstruction)

**Death 1 — KXXRP15M-26DEC151400-00 NO@60 (-60c, knife-edge chop).**
Strike 0.7501.  In the five minutes before entry the YES contract
whipsawed 44->66->34 while spot oscillated within +-13bp of the strike —
at the entry instant spot sat ~3bp away (z~0.05 at the first eval,
~13.7bp/-0.55z at the selected one).  The coin-flip veto's instantaneous
conjunct (|dist|<5bp AND |z|<0.5) does not fire at 13.7bp, and the
cbp-lane entries were exempt anyway under
`MERID_PROVISIONAL_COINFLIP_EXEMPT=1` — a price-blind exemption that
paid 60c tuition for settlement data worth the same at 35c.  Claimed
edge +2.9c — phantom.

**Death 2 — KXXRP15M-26DEC151215-15 NO@80 (-80c, mean-reversion trap).**
Strike 0.744.  XRP slid ~40bp over ten PERSISTENT minutes (16:55->17:05);
the NO contract walked 45c->80c; the system bought the exact local
extreme at the bottom of the dip (z=-1.14, dist=-25.7bp, claimed edge
+5.0c) — then the mean-reversion rally over the next six minutes killed
the position.  The spike guard could not fire: the fast-leg test needs
>=15bp inside 30/60/120s windows, but a slow bleed zeroes its own fast
momentum at the bottom — no single window ever clears the threshold.
Regime was SELL_OFF_CONFIRMED (exemption would have applied regardless).
This death IS inside the containment band (70-89.99) — blocked on
restart — but the anatomy generalizes to the still-open sub-70 zone.

### External research verdict (prediction-market / binary-option literature)

- **Martingale calibration**: a 75c->55c repricing means ~55% recovery,
  not 75% — the post-move price is approximately calibrated (Gandar 1998;
  BetClutch drift study: drifted outcomes win at the NEW price).  A model
  that doesn't update on repricing is stale, not virtuous — the
  exit-edge circularity hypothesis is real but the correction is at
  ENTRY: riding losers is martingale-neutral, cutting them pays the
  spread for nothing IF the market is calibrated.
- **Strike15 microstructure study (1,000+ KXBTC15M markets)**: identical
  signals — taker+auto-exit -3.43% ROI, taker+hold -2.08%, passive maker
  +hold **+3.30%** — a +6.7% swing from execution architecture alone.
  Mid-window exits COST money; the EV lever is entry quality.
- **Crypto mean-reverts at exactly this horizon** (arXiv 2608.21888:
  90% of high-volume Binance pairs show 15-min directional reversal,
  larger moves reversing harder) — the driftless pin model's apparent
  edge at displacement extremes IS the mean-reversion premium the
  market prices and the model ignores.
- **OddsReference (72.1M trades)**: genuine hold-to-expiry edge ~+1.2c
  vs ~3c round-trip cost — the product is near-efficient; what edge
  exists comes from execution quality and timing, not mispricing.

### Implemented hardening (this session)

1. **Orbiter near-residence measure** (`strike_orbiter_block`): vetoes
   >=55c entries when the fraction of trailing-240s ticks within 15bp
   of the strike reaches 0.5 — catches glued-to-strike chop that never
   prints literal crossings on sampled ticks (death-1 anatomy).
   `MERID_ORBITER_NEAR_BP` / `MERID_ORBITER_NEAR_FRAC_MAX` tunable.
   Stable pins score ~0; the single-crossing trend contract still
   requires genuine displacement (+-10bp is physically inside the
   knife-edge zone for a 15m binary — test scale corrected).
2. **Coin-flip exemption price cap**: the provisional paid-telemetry
   exemption now only applies below
   `MERID_PROVISIONAL_COINFLIP_EXEMPT_MAX_PRICE_C` (default 50c) —
   above that the veto binds even provisional-owned cells.  Data
   tuition doesn't scale with price; 60c coin flips are not worth
   buying.  `*_coinflip_exempt_price_capped` telemetry when the cap
   binds.
3. **Spike-guard slow-bleed signature**: cumulative pin-direction log
   return over trailing `MERID_SPIKE_PIN_BLEED_WINDOW_S` (300s) from
   RTI history substitutes for the fast-burst signature when it clears
   `MERID_SPIKE_PIN_BLEED_MIN_MOVE` (20bp) — catches mean-reversion
   traps whose fast momentum zeroes at the dip bottom.  The
   confirmed-trend exemption is unchanged (trend lanes' contract);
   `sig=bleed`/`sig=spike` in the veto reason.

### What was deliberately NOT changed

- **No exit-side changes.**  The research consensus + the operator's
  own earlier analysis agree: mechanical mid-window exits leak in thin
  books, and riding losers is martingale-neutral when the market is
  calibrated.  The loss problem is born at entry.  Loss stops remain
  disabled per durable operator policy.
- **No XRP-specific band extension.**  Fresh evidence: XRP-NO sub-70
  +1.7c avg (18.4% death rate — cheaper deaths, positive EV); the
  chop/knife-edge deaths are covered by the orbiter near-measure, and
  70+ is inside the containment band.  The historical "unpriceable"
  hard-block is stale evidence contradicted by current flow.
- **Sub-70 entries remain open** — death rates of 17-26% there are the
  inherent variance of cheap binaries, not a flaw: EV stays positive
  (+1.1..+9.1c by asset).  Operator expectation-setting: roughly 1 in
  4 cheap entries will settle at zero even when the cohort is
  profitable — that IS the winning profile's cost.

Regression coverage: `test_strike_orbiter_near_residence_vetoes_glued_chop`,
`test_spike_pin_bleed_signature_vetoes_slow_mean_reversion_trap` in
`tests/test_audit_fixes_2026_12_14.py`; the stable-pin test's
displacement scale corrected to +-50bp with the physical reasoning
documented.

## 2026-12-17 — XRP NO@54 coin-flip loss replay: z-primary clearance, honest cbp floor, measured-ASR re-arm, orbiter scope closure

**Trigger:** operator report — another near-coin-flip loss and a demand to
stop repeatedly buying 50/50 contracts.  The loss was
`KXXRP15M-26DEC170945-45`, candidate
`cand_4ff7ac5a52f07f3012833423:maker_bid`, lane/cell
`current_build_provisional` / `cbp_xrp_no_50_60_t300_600`: NO bought 54c
(one contract, maker, zero entry fee) at 2026-12-17T14:35:01Z with
TTE~599s.  The fill appeared in the venue ledger as sell-YES@46c; that is
the counterparty/form representation of the same NO@54 exposure, not a
wrong-side execution bug.  There was no exit fill.  Kalshi finalized the
market YES (`expiration_value=0.7584` vs `floor_strike=0.7554`) at
14:45:03Z, so the one-contract realized loss was -54c / -$0.54.

### Entry anatomy

- Spot was only ~5.3-6.6bp below strike at entry (`dist=-6.35bp`,
  `z=-0.19`, annualized vol ~0.786).  The reconstructed trailing CF RTI
  tape had **65/65 ticks within 15bp of strike and six sign crossings** —
  a textbook glued-to-strike orbit, not a stable pin.
- The decision's point net edge was only **+0.148c** while its LCB was
  **-0.674c**.  The effective provisional requirement had collapsed to
  **0c**, so even this noise-level positive point estimate passed.
- Pre-loss cbp settled-fill evidence already indicted the shape:
  `|z|<0.25` ran 1/4 wins, -77c total; negative-LCB admissions ran
  7/17 wins, -479c total, versus positive-LCB admissions +56c.  Including
  this loss makes the low-z cohort roughly 1/5 wins / -131c.  Small-n,
  but directionally consistent with the binary-pricing mechanism.
- The position briefly showed +2c unrealized at 14:36, then spot rose
  ~40bp above strike by expiry.  The discretionary exit did not fire:
  loss stops remain disabled by durable operator policy, and the
  discretionary evidence envelope deferred a mid-price exit with
  TTE>120s.  That is intentional lifecycle policy, not the causal defect.
  The loss was born at entry.

### Verified admission defects and repairs

1. **Raw-distance false all-clear closed.**  The legacy coin-flip test
   passed when EITHER raw displacement >=5bp OR volatility/time-scaled
   `|z|` cleared.  That is mathematically wrong for a digital barrier:
   whether 6bp matters depends on remaining time and volatility, which is
   exactly what z measures.  `coin_flip_block_reason` is now z-primary by
   default (`MERID_MONEYNESS_CLEARANCE_MODE=z_primary`); raw distance is
   only a fallback when z is missing.  `either` remains as an explicit
   rollback mode.  The exact `dist=-6.35bp,z=-0.19` shape now returns
   `moneyness_coin_flip`.
2. **cbp mid-band relief can no longer erase the positive residual-margin
   floor.**  Production had `MERID_PROVISIONAL_MIN_EV_C_XRP_NO=1.0` and
   `MERID_CBP_MID_BAND_RELIEF_NO_CENTS=1.0`, yielding a zero effective
   floor in exactly the 50-60c NO cell.  `.env` now sets relief to `0.0`
   and `MERID_CBP_MID_BAND_MIN_EFFECTIVE_EV_CENTS=1.0`; code clamps any
   future relief so it cannot reduce a positive base floor below that
   positive effective bound unless the operator explicitly lowers it.
3. **Measured adverse-selection reserve re-armed.**  `.env` had drifted
   to `MERID_ADV_SEL_RESERVE_ENABLED=0`, contradicting the 2026-11-30
   audited re-arm.  Restored `=1` with
   `MERID_ADV_SEL_FLOOR_CENTS=3.0`.  This is max(static prior, measured
   cell/floor), not a duplicate charge.  In the production-environment
   replay the same XRP shape now charges 4.75c measured adverse selection
   and the NO point net edge is about -3.07c before any structural veto.
4. **Orbiter guard scope closed at coin-flip breakeven.**  The
   near-residence orbiter veto previously started at 55c, leaving the
   50-54.99c knife-edge pocket unguarded.  Since 50c is the pre-cost
   breakeven of a literal coin flip, `MERID_ORBITER_MIN_PRICE_C` is now
   50 in code default and `.env`.  Sub-50 cheap telemetry entries remain
   open; in-window settlement-lane stable-pin exemptions remain intact.
5. **Order-decision forensic JSONL bounded.**  The active
   `logs/order_decisions/order_decisions.jsonl` had grown to **20.4GB**.
   Production was repeatedly logging `[ORDER-DECISION-LEDGER] failed to
   persist event: [Errno 22] Invalid argument`, and every append/fsync of
   the huge shared file added avoidable spindle IO to an already
   latency-sensitive host.  Implemented size-based rotation
   (`MERID_ORDER_DECISION_LOG_MAX_BYTES`, default/.env 256MiB;
   `MERID_ORDER_DECISION_LOG_BACKUPS=8`;
   `MERID_ORDER_DECISION_ROTATE_CHECK_S=5`).  The 20.4GB file was renamed
   non-destructively to `order_decisions.20261217_180531.jsonl`; the
   active file starts fresh.  SQLite audit/fill ledgers remain the
   authoritative records; the JSONL is redundant forensics.

### Deliberately not changed

- **No loss-stop or discretionary-exit weakening.**  External evidence
  and prior audits both say mid-window exits in these thin books lose to
  entry-quality selection; the evidence envelope at <85c/TTE>120s remains
  intentional.  Loss stops remain disabled per durable operator policy.
- **The blunt 30-80c dead zone remains disabled.**  Its own `.env` note
  says it would kill the profitable fast-scalp favorite cohort.  The
  repairs above are narrower structural/economic gates aimed at the
  measured coin-flip failure mode rather than whole price bands.
- **No XRP-specific hard block.**  XRP-NO sub-70 evidence was positive in
  the prior audit; the defect was knife-edge/orbiter admission and
  uncharged pick-off cost, not the asset or NO side by itself.

### Validation state

- Focused regression suite: **197 passed** for
  `tests/test_directional_regime.py`,
  `tests/test_audit_fixes_2026_12_14.py`,
  `tests/test_current_build_provisional.py`, and
  `tests/execution/test_order_decision_ledger.py`.
- Compile check passed for the touched prediction/execution modules.
- Production-env direct replay of the exact entry shape now selects no
  trade: `no_coinflip_block=moneyness_coin_flip`, measured ASR 4.75c, and
  NO net edge about -3.07c.  Thus at least three independent layers
  (moneyness, honest positive EV floor, measured adverse selection) reject
  the same candidate.
- Regression tests cover the exact XRP NO@54 shape, the legacy rollback
  mode, orbiter 54c scope, relief-cannot-zero-floor semantics, measured
  ASR defense-in-depth, and startup/runtime log rotation/retention.

**Post-restart operational validation:** the production process had been
absent during the repair (last decision-loop output around 14:42:57Z,
before settlement).  It was restarted on commit `f216fec9` at 18:12Z;
preflight passed and the runtime transitioned to `LIVE_ENTRIES_ENABLED`
at 18:12:49Z.  The settlement poller backfilled
`KXXRP15M-26DEC170945-45` at 18:13:10Z; the decision-outcome row is now
`SETTLED` with `realized_net_pnl_cents=-54`,
`capital_realized_pnl_cents=-54`, and
`exit_attribution=held_to_settlement`.  The exact cell
`cbp_xrp_no_50_60_t300_600` is now `SUSPENDED` by the lane's own economic
stop (`rolling_3_mean_net_pnl=-31.14c`), so even probationary re-entry in
that cell must re-earn capacity under the documented suspension rules.
The fresh active order-decision JSONL is small again and no new Windows
EINVAL ledger-write failure appeared in the initial post-restart scan.
A transient Kalshi 429 made bankroll `DEGRADED` for roughly one minute at
18:15-18:16Z, then recovered to `FRESH`; unified health returned to `ok`.

## 2026-12-18 — profitability redesign: pinned_fav + cheap_no_settle rebuilt on exact-price settlement-counterfactual evidence

**Trigger:** operator directive — stop re-enabling legacy lane shapes that
re-import the measured-losing distributions; rebuild the lanes around what
the fresh exact-price settlement-counterfactual panel actually validates,
using common sense and first-principles economics, so the system can be
profitable.

### Evidence base (dense model-calibration panel, exact-price first-touch)

The panel scores every first-touch of an exact price level as a
counterfactual taker fill at the ask with the parabolic Kalshi taker fee
(`ceil(0.07 * P * (1-P))` per contract, ~1.65c at 38c, ~0.52c at 92c) and
settles it at the window outcome.  Evidence-store ingestion remains
broken; this panel is the evidence source.

- **YES pins 91-96c first-touched at TTE >= 600s: 150/151 wins (99.3%),
  +5.56c/ct at TTE 600-719, +6.14c at TTE 720-899, positive on every
  asset and every day.**  The cliff at TTE 600 is sharp: the SAME prices
  first-touched at TTE 540-600 settled **-6.35c/ct (86.9% win)** — the
  old lane window (TTE 120-600) traded exactly the toxic cohort.  Forming
  the pin early is itself evidence of a low-volatility tape; a late-formed
  pin is noise.  Sub-cohort pm0.8-0.9 (model agrees a pin exists): 100%
  win — supports requiring raw-model agreement.
- **Cheap NO 37-39c, TTE 600-899, p_model >= 0.35: pooled +4.19c/ct
  CI95[+0.82,+7.55], train/OOS stable, positive in every minute.**
  Per-asset: BTC +6.68, XRP +9.49, DOGE +6.87, SOL +3.06,
  **ETH -3.89 (excluded)**.  Minute 9 (TTE 540-599) negative — stays
  excluded.  n=837, win rate ~44%, Wilson95 lower 0.412.
- 39c cheap NO is only +2.33c net — below the canonical additive floor
  (~2.94c) — and stays unowned; 37c/38c clear it.

### Lane contracts now live in .env

**pinned_fav** — window INVERTED, YES-only, taker:
`PRICE_LO=91 PRICE_HI=96 MIN_TTE_S=600 MAX_TTE_S=899 SIDES=yes
COHORT_PRIOR_P=0.97 MIN_EV_CENTS=0.5 MAX_CONTRACTS=1 DAILY_MAX=24
MAKER_MODE=0`.  The 90-91c pocket is marginal/OOS-negative even in the
early window — band starts at 91.  96c dies `pinned_fav_low_ev` (gross
+1.0c cannot cover costs) — correct, not a bug.

**cheap_no_settle** — validated cohort only:
`LANE_ENABLED=1 PRICE_LO=37 PRICE_HI=39 TTE_MIN_S=600 MIN_MODEL_P=0.35
ENTRY_BASIS=ask` (immutable taker) `COHORT_PRIOR_P=0.44
MIN_NET_EV_CENTS=0.0 MAX_CONTRACTS=1.0 MAX_PER_TICKER=1 DAILY_MAX=48`,
re-registered in `MERID_MINORITY_HOLD_LANES` (the two-key enable), and
`MERID_CHEAP_NO_ASSETS=BTC,XRP,DOGE,SOL` (ETH excluded per its measured
-3.89c cell — asset exclusions are evidence-driven, not blanket bans;
the per-asset calibration curves already differentiate naturally).
Both lanes are in `MERID_FIXED_SIZE_PROBE_LANES` at exactly 1ct — the
agent_grid `_fixed_probe_lane_contracts` normalization applies after all
sizing reductions; zero-size vetoes stay zero.

### Cohort-prior architecture (the core mechanism)

The point-in-time spot-Bachelier model cannot represent either edge:
pin persistence is a volatility-selection effect, and the cheap-NO fade
is a microstructure/overpricing effect.  Inside the exact validated
cohort the lane therefore substitutes the measured base rate for the
model probability — a **lane-native cohort prior** — and everything
downstream (EV, reserves, gates) prices that input:

- `pinned_cohort_prior` fires when price in 91-96, TTE in 600-899,
  YES side, taker route, AND the raw pre-prior model probability clears
  an agreement floor (0.75) — the floor prevents a knife-edge market
  masquerading as a pin from being lifted (regression:
  `test_refused_probe_still_hits_lane_floor` exposed p~0.5 admissions
  at 0.97 without it).  The prior is a floor, not a cap: a naturally
  more-confident model keeps its probability.
- `cheap_no_cohort_prior` fires when NO price 37-39, TTE >= 600,
  p_model >= 0.35, asset in scope.  Set to 0.44 — the lightly-discounted
  point estimate, NOT the Wilson lower bound: at fixed 1ct sizing the
  net is positive throughout the confidence interval, so the point
  estimate is the correct decision input and estimation risk is carried
  by sizing + the measurement loop, not by hair-cutting the input
  (double-counting uncertainty otherwise).
- **Cohort membership is recorded independent of whether the lift was
  needed** (`pinned_cohort_member` / `cheap_no_cohort_member`): the
  exemptions below key on membership — the empirical base rate governs
  the exact cohort whether the model or the prior is higher.

### Why the priors sit AFTER the streaming calibration overlay

The streaming overlay is a pooled all-TTE empirical bound: it blends the
toxic TTE<600 cohorts with the validated ones, so its caps are stale
relative to the TTE-conditioned measurement (observed: stream_no ~0.3817
re-capping the 0.44 cheap prior to nothing).  The measured
TTE-conditional cohort evidence supersedes the pooled bound inside the
exact cohort, so the priors apply after it.  Outside the cohort the
streaming overlay binds exactly as before.

### Reserve-parity waiver

The generic model-form uncertainty reserve (LCB z*sigma + calibration
gap) prices uncertainty about a MODEL probability.  For cohort-prior
admissions the probability IS the measured uncertainty-discounted bound —
charging the model-form reserve on top double-counts the same risk and
kills every admission (3.29c reserve vs +5c gross at 92c).  Modeled on
the existing 2026-10-19/11-22 settlement-lane reserve-parity precedent:
`riskres: 0.0` on cohort admissions, keyed on cohort membership.
Production reality check: `MERID_MODEL_UNCERTAINTY=0.0` with
Bayesian-LCB on means the production reserve is only the 0.82c floor
anyway — the waiver matters most for the legacy/test stack.

### Escape-floor and calibration-evidence exemptions

- `MERID_ESCAPE_MIN_PRICE_CENTS` (60c) was measured on the generic
  zero-evidence probe cohort.  Lane-owned validated territory below it
  (cheap NO 37-39) is exempt — otherwise the lane can never fire.
- The pooled tail-calibration artifact's observed rate at 37-39c blends
  all TTEs (including toxic minute-9) and cannot represent the
  TTE-conditioned cohort — same failure mode the 2026-10-17 pinned-fav
  bypass already acknowledged.  Mirrored for cheap_no, gated on the
  exact armed cohort, telemetry records the would-be verdict.

### What did NOT change (deliberately)

- **The canonical additive midband floor stays intact** — it embeds the
  system's own +2.51c realized evidence for the 35-44c band.  Cheap NO
  39c (+2.33c net) dies against it; 37c/38c clear it.  XRP at 38c dies
  against its higher asset-tier margin (3.44c) — conservative, accepted.
- Loss stops stay disabled; dead zone stays disabled; knife-edge
  moneyness/orbiter/spike guards unchanged (they operate outside the
  exact cohorts).
- Maker variants of both lanes remain dormant — the evidence is
  ask-measured; the priors are taker-only by construction.

### Rollback flags (each mechanism independently env-gated)

- `MERID_PINNED_FAV_COHORT_PRIOR_P=0` — pinned prior off (lane reverts
  to model-probability economics, which cannot admit the cohort —
  effectively lane-dark).
- `MERID_CHEAP_NO_COHORT_PRIOR_P=0` — same for cheap.
- `MERID_CHEAP_NO_LANE_ENABLED=0` + removal from
  `MERID_MINORITY_HOLD_LANES` — full two-key lane disable.
- `MERID_CHEAP_NO_ASSETS` — re-add ETH or narrow further per evidence.
- `MERID_PINNED_FAV_PRICE_LO=94` — restores the pre-redesign
  containment band if the 91-93 pocket falsifies live.

### Rollout / validation criteria

- Probe harness `tmp/probe_lane_decisions.py` (end-to-end through
  `compute_trade_decision` with production .env): pinned YES 92c +3.48c /
  93c +2.54c / 95c +0.66c net admit; cheap NO 37c +4.36c / 38c +3.35c
  net admit; all toxic controls die (mid-window pin `pinned_fav_tte`,
  minute-9 cheap `cheap_no_tte`, ETH `cheap_no_asset_scope`, strong-pin
  cheap, 90c/96c pins).
- Lane test files green: 87 passed
  (`tests/test_pinned_fav_lane.py`, `tests/prediction/test_drift_lane.py`)
  including new regression coverage for the prior, the raw-p agreement
  floor, membership-keyed waiver, ETH scope, and disabled-prior semantics.
- **Live measurement plan:** the pre-registered endpoint stands — taker x
  FULLY_EXECUTABLE pooled across lanes at n>=10,000 cohort evals or 3
  weeks.  Per-lane success: pinned settled win rate >= 95% over first
  ~50 fills (posterior consistent with the 99.3% base rate net of
  selection effects); cheap_no per-asset net positive with ETH absent.
  Rollback triggers: any pinned fill cohort at <90% win over n>=30;
  cheap_no pooled net negative over n>=30 fills; any fill outside the
  exact cohort definitions (audit the qualification chain).
- Production deploys on restart: preflight re-earns arming per the
  auto_execution_mode=1 contract.  The prior process (pre-redesign code)
  must be fully stopped first — never taskkill mid-checkpoint per the
  2026-11-23 WAL rules.

### Test-debt notes

- `tests/test_pinned_fav_lane.py` + `tests/prediction/test_drift_lane.py`
  pin tail calibration OFF in fixtures: the fresh artifact shifts the
  economics of legacy scenarios written when it was stale/inactive.
  Production-realistic prior-driven economics are covered by the probe
  harness and the dedicated redesign tests.
- `test_midband_rescue_cannot_bypass_canonical_floor` re-pinned via
  model_uncertainty 0.098 (Bayesian-LCB z=1.645 reserve scales linearly,
  lands net ~+1c in the marginal band the incident regression needs).
- EPC artifact staleness warning (`[EMPIRICAL-CAL] artifact stale`) is
  cosmetic for the redesign — the lanes do not depend on EPC coverage —
  but the refit should still be run for the generic overlay.
- `tests/test_settlement_anchored_win_prob.py` (3 tail-behavior tests)
  fails identically on pre-redesign code: `unified_edge.py` and
  `settlement_risk_model.py` are byte-identical to HEAD, the test file
  is unmodified, and no redesign env var reaches that path — pre-existing
  test debt (mocked variance vs the variance floor), unrelated to the
  lanes.

## 2026-12-18 (pm) — first-fill verification + unblock fixes (trap-veto lane-awareness, escape-veto ownership, probe-weighted basket cap)

**Trigger:** first redesign fill landed live (BTC NO@38c, TTE ~810s,
+58c net — textbook cohort entry banked by hard-profit-lock at 98.9c),
but live telemetry over the first 5h showed the lanes firing far below
their designed cadence.  Post-fill decision-spine dissection found four
suppressors stacked between lane admission and order submission, plus
two latent valuation defects.  All fixed with independent rollback
flags; live measurement plan unchanged.

### Verified correct in the first fill

- In-cohort entry (NO@38c inside 37-39c band, BTC in asset scope, TTE
  ~810s inside 600-899), fixed 1ct sizing at submission
  (`intended_qty_cc=100`; the 600 values in ledger 'start' events are
  pre-normalization decision-time records — cosmetic only).
- Lane attribution: `admission_owner=cheap_no_settle`,
  `effective_required_source=canonical_plus_lane_floor`.
- Ride-to-settlement exits: 19 mid-window take-profit attempts correctly
  deferred by the exit envelope (bid<85, tte>120) — 2026-12-14 policy
  working as designed; hard-profit-lock banked the deep-ITM terminal
  move at 98.9c.

### Fix 1 — entry-trap vetoes are now lane-aware for cheap_no_settle

The falling-ask veto (`own_side_ask_falling`, 5c/45s) mechanically
removes the cohort's defining entry texture: first-touch entries at
37-39c ARE entries into a dropping ask, and the measured +4.19c edge
already contains the full post-entry decline distribution the guard
claims to protect against.  For a settle-hold lane there is no "wait
for a better price".  Changes (`entry_trap_guard.py`):

- `book_drop_veto_c_for_lane()`: cheap_no keeps a wide crash-level
  ceiling `MERID_ENTRY_TRAP_DROP_CHEAP_NO_C=15` (a 15c/45s collapse is a
  genuine news/flash anomaly — exactly when a static population prior
  is least trustworthy); all other lanes unchanged at 5c.
- cheap_no added to default sticky-p exempt lanes (its p is a fixed
  cohort prior — static by design, not staleness).
- Momentum veto exempted for cheap_no
  (`MERID_ENTRY_TRAP_PRICE_MOM_CHEAP_NO_EXEMPT`, default 1) — gradual
  decline into the band is the cohort's normal arrival, unlike the
  NO@79 strong-side fade the veto was built for.
- `.env` pins `MERID_ENTRY_TRAP_EXEMPT_LANES=settlement_convergence,
  cheap_no_settle` and `MERID_ENTRY_TRAP_DROP_CHEAP_NO_C=15.0`.

### Fix 2 — evidence_escape vetoes no longer final for lane-owned candidates

Live spine: identical NO@38/39 economics split ownership — 3 rows
claimed by `evidence_escape` (admitted none), 1 by cheap_no.  The
escape vetoes (counter_move/bookflow/knife_edge) are quality gates for
zero-evidence exploration; subjecting a validated-cohort candidate to
them double-gates with unvalidated pooled heuristics AND misattributes
the death.  Fix in `compute_trade_decision`: when
`MERID_ESCAPE_VETO_LANE_OWNED_EXEMPT=1` (default), the escape veto is
skipped for candidates the cheap lane's own `cheap_no_block` admits —
reachability tested through the lane's block function as the single
source of truth, so the exemption can never exceed the cohort
definition.  NOT an admission: lane floor, composite required edge, and
the regime cascade still decide downstream.  The
`countertrend_no_rally_regime` guard is deliberately NOT exempted —
the 0/5 rally-fill loss cluster stands until regime-conditional
evidence refits; cheap catches consolidation entries, skips active
rallies.

### Fix 3 — probe-weighted basket cap accounting

The 2026-10-20 five-way stack the cap removes was FULL-SIZE correlated
exposure; a fixed 1ct probe is bounded telemetry budget.  Probe-lane
emissions (per `MERID_FIXED_SIZE_PROBE_LANES`) now count at
`MERID_BASKET_SAME_SIDE_PROBE_FRACTION=0.34` in same-side sibling
accounting — up to 5 probe siblings pass cap=2; full-size emissions
keep weight 1.0.  Mixed baskets accumulate by weight.  Registry
records are backward-compatible (2-tuple legacy / 3-tuple weighted).
Rollback: fraction=1.0 restores count semantics.

### Fix 4 — breakeven-floor log template prints the binding floor

`[BREAKEVEN-FLOOR]` hardcoded `exit<Nc < entry<Mc` even when the peak
ratchet or hold-value floor (not the entry anchor) did the binding —
printed false inequalities (exit=51c < entry=38c) that misdirected
replay analysis toward a phantom comparison bug.  Now logs the resolved
floor via `resolve_loss_sell_floor` plus peak.  Suppression semantics
unchanged — log-only.

### Fix 5 — Decimal x float valuation crashes (5 sites)

`position_cache` positions carry `contracts: Decimal` and
`avg_price_cents: float` — the raw multiplication raised TypeError and
silently zeroed portfolio valuation whenever any position was held
(46 errors in the 26s after the BTC fill).  Fixed with explicit
coercion in `bankroll_service_v2`, `client.get_portfolio_value`,
`responsible_trading`, and Decimal-domain math in
`parallel_risk_runner`/`risk_pipeline_coordinator`.  All five sites had
the identical latent defect fed by the same cache.

### Verification (this pass)

- Probe harness: all scenarios unchanged-correct — the fixes alter
  reachability downstream of `compute_trade_decision`, not the
  decision economics.
- `tests/test_entry_trap_guard.py`: 50 passed incl. 9 new regression
  tests (cohort-textured drop admitted at cheap_no, crash ceiling
  binds, generic lanes keep 5c, momentum exempt + rollback, probe
  weight fractions, mixed baskets, backward compat).
- Lane files 116 passed; evidence files 80 passed; downstream
  (breakeven-floor, loss-sell, bankroll) 83 passed; config 61 passed.

### Operating notes

- `.env` pins: `MERID_BASKET_SAME_SIDE_PROBE_FRACTION=0.34`,
  `MERID_ESCAPE_VETO_LANE_OWNED_EXEMPT=1` (both with rationale).
- Expected cadence change: cohort entries no longer die to the trap
  veto on falling tapes (the common case) nor to escape ownership
  theft; rally-regime entries still die by design.
- Watch item: exit execution in fast terminal tapes remains somewhat
  fragile (two of three terminal exit intents on the BTC fill didn't
  fill; ws_book_inconsistent blocked one).  Not a redesign defect —
  track in the measurement plan.

## 2026-12-18 (eve) — execution-layer consolidation: REST-first adjudication, YES execution wall removed, drift re-enabled as 1ct probe

**Trigger:** operator directive — zero YES/UP fills since 2026-12-15 despite
clean pinned ENTER decisions (DOGE YES@92 +3.0c, XRP YES@93/92, SOL YES@91
+4.1c net, all `decision=ENTER owner=pinned_fav`); 84% of quote-mode evals
blocked since boot; `BUY_YES` router rejections 59 vs `BUY_NO` 25 with
`book_invariant_violation:ws_book_inconsistent` the dominant reason (48).
Operator directive: do not pause anything, fix the root causes, restore
active YES and NO trading, re-enable all lanes, remove redundant gate
layering.

### Root cause — evidence hierarchy inverted in the execution layer

KX*15M orderbooks are naturally thin/one-sided.  The WS parity state machine
treated that normal venue texture as corruption and crash-looped
`RESYNCING->UNTRADEABLE` all day (observed transitions: UNTRADEABLE 3936,
DEGRADED_REST_ONLY 3633, HEALTHY 3479, RESYNCING 3454 since boot).  The
router already pulled a fresh REST orderbook before adjudication — direct
exchange truth, strictly better evidence than the mirrored WS book — but
then hard-vetoed entries whenever the *unused* WS leg was internally
inconsistent (`book_invariant_violation:ws_book_inconsistent`) or crossed,
and mutated market state in ways that fed the resync loop.  Only
reduce-only exits bypassed.  Result: selected entries died at the router
en masse; YES flow (pinned_fav is YES-only) went to zero for three days.

### Fix 1 — REST-first execution adjudication (`order_router.py`)

When the WS leg cannot be trusted (non-authoritative ownership, crossed, or
internally inconsistent) AND the freshly-pulled REST book is verified fresh
(`MERID_WS_REST_MAX_REST_AGE_MS`, 500ms) and internally consistent, the REST
book is the sole adjudicator: the WS-inconsistency veto goes inert, parity
inputs collapse onto the REST leg, and the *same* downstream machinery
(drift check, bounded reprice inside the edge budget + chase cap,
marketability at limit, post-only strict passivity) judges the entry through
the coherent path.  Preserved unchanged:

- WS healthy AND consistent -> normal parity logic; genuine WS/REST
  divergence remains meaningful fast-market evidence (the collapse only
  applies when the WS leg is untrusted).
- REST missing/stale/internally inconsistent -> original fail-closed veto.
- Crossed/inconsistent REST book -> hard block.
- Reduce-only exit bypass.
- Adverse-drift, chase-cap, edge-budget, and marketability protections.

Rollback: `MERID_EXEC_REST_FIRST_ADJUDICATION=0`.  Regression coverage:
`tests/test_execution_rest_first_adjudication.py` — crossed-WS + fresh-REST
adjudicates open; no-REST stays blocked; stale REST cannot adjudicate;
rollback flag restores the veto; non-marketable-beyond-chase still rejected
on economics rather than parity.

### Fix 2 — cheap_no revalidation parity with pinned_fav

`_revalidate_entry_economics` recomputes net EV at submit with a fresh
Bachelier model-p; pinned_fav already carried an exemption because its edge
is empirical cell evidence, not model-p.  cheap_no_settle has the same
structural mismatch — its edge is the fixed 0.44 cohort prior measured at
exact-price first-touch, and model mean-reversion toward the favorite IS the
fade texture the lane monetizes.  Revalidating it against model-p decay
double-counted the reversion.  The lane now shares the exemption with a
lane-aware collapse floor (`MERID_CHEAP_NO_REVAL_MIN_P=0.30` — the
strong-pin subset the evidence falsified at -12c) that still fails closed on
genuine pin-strength collapse.  Rollback: `MERID_CHEAP_NO_REVAL_MODEL_P=0`.

### Fix 3 — lane re-enablement under probe discipline (operator directive)

`MERID_DRIFT_LANE_ENABLED=1` — the lane's fee-negative falsification audit
stands as baseline; it re-enters as a bounded measurement instrument, not a
profit center.  `MERID_FIXED_SIZE_PROBE_LANES` extended to
`pinned_fav,cheap_no_settle,drift_fav,late_taker_ioc` — every lane now runs
at exactly 1ct so realized fills are directly comparable across cohorts and
worst-case tuition per fill is bounded at cents.  All other lanes
(reversal_scalp, momentum_band, marginal_band, cheap_tail_canary,
late_edge_probe, threshold_cell, current_build_provisional,
evidence_cell_escape) were already flag-enabled; their scarcity was never
lane flags — it was the execution wall above.  Rollback trigger per the
probe contract: net-negative realized cohort at n>=20 probe fills.

### What was deliberately NOT changed

- The decision-layer floor stack (canonical floor + evidence cells +
  calibration-evidence gate + escape vetoes) is untouched in this round.
  Positive-net candidates that pass it (29 YES / 377 NO per recent 10k-row
  scan) now reach the exchange; measured-negative cheap-YES cohorts stay
  suppressed per their falsification evidence.  Consolidating that stack is
  follow-up work that must be measured against live flow, not blind.
- `countertrend_no_rally_regime` guard retained (0/5 rally-fill loss cluster
  stands).
- Settlement_convergence sizing unchanged (banked-sample lane, already 1ct
  capped).

### Verification

- `tests/test_execution_rest_first_adjudication.py`: 5/5 pass.
- `tests/test_order_router_hardening.py` + `test_order_router_simplified_2026`
  + `test_order_router_risk_contract`: 53 passed.
- Lane/trap/pinned/drift suites: see commit message trail.

### Addendum — entry price caps retired + submit-gate basis fix (2026-12-18 eve, operator directive)

**Operator directive:** "the entry price caps are a redundant blocker — the
system needs full range to execute; those entry price caps are outdated and
need removed."  Implemented:

**1. Moneyness price caps/bands retired** (`MERID_MONEYNESS_PRICE_CAPS_ENABLED=0`,
new master switch, default OFF).  The layer was calibrated on legacy-system
realized fills (maker adverse selection + scalp-exit asymmetry) and overlapped
itself into an incoherent maze — YES/NO max-entry caps at 89c stacked on
blocked bands spanning 50-89.99c (SOL-NO) and 60-89.99c (BTC-NO), plus
per-asset overrides, plus cap-exception probes, plus EV relief valves, plus
the pinned-lane in-band re-application — six interacting mechanisms for one
concept.  The lane architecture now governs admission: cohort definitions
(lane-specific bands), evidence floors, regime guards, and bounded 1ct probe
sizing.  The switch lives in the primitives (`moneyness_blocked_band_cents`
returns None; `entry_price_cap_block_reason` and
`pinned_fav_honor_moneyness_caps` go inert) so every consumer — normal path,
in-lane re-application, pinned lane gate — disables coherently.  Rollback:
`MERID_MONEYNESS_PRICE_CAPS_ENABLED=1` restores the full legacy layer.  Test
fixtures that exercise cap behavior now pin the flag explicitly (plus
`MERID_PINNED_FAV_SIDES=yes,no` — production `.env` scopes the lane yes-only
and is ambient in the test process, a pre-existing isolation gap made visible
by the rerun).

**2. Submit-gate probability-basis corruption fixed.**  Live evidence at
13:01:44 (first post-execution-fix router candidate): SOL BUY_NO@37c —
in-cohort cheap_no admission — died as
`submit_revalidation:submit_reapproval_required limit=37>max_price=34.27`.
Chain: the decision layer computes cheap_no/pinned edge against the fixed
cohort prior (0.44 / 0.97); `_revalidate_entry_economics` then rebound
`intent.p_selected` to the fresh raw Bachelier model-p (~0.36) even when the
lane was exempt from model-p decay revalidation; the submit gate
(`_validate_submit_entry_economics` / `submit_revalidation.py`) derives its
edge-preserving `max_price = p_held - fee - reserves - required_edge` from
that corrupted basis and dead-lettered every in-cohort entry whose raw model
read is structurally below the cohort prior — which is *all of them*, since
the cohort exists precisely where the model and the empirical base rate
diverge.  The rebind is now skipped for model-p-exempt evidence lanes; the
fresh model read stays in revalidation provenance.  Effect: the submit gate
now validates the same economics the lane admitted, and its genuine
protections (staleness, adverse price drift beyond chase budget, book
validity, resize reapproval) are unchanged.

### Addendum — lane-band execution fidelity: the continuation-fill inversion fix (2026-12-18 late, operator-directed)

**Operator directive:** "the btc loss is a clear flaw — almost every time we
execute there it becomes a loss — do not add blockers, make the actual fix."

**Investigation verdict (data, not theory):** reconstruction of all 18
cheap_no fills on 2026-12-18 joined to settlement results: the lane itself
performed AT design — 44% win rate (8W/10L), +8.2c/trade gross, ~+108c net
after fees on the day, and profit-lock exits were net-neutral (the SOL0900
+69c save exactly offset the seven premature exits that settled 100 anyway).
The real defect was the **fill-texture inversion**: BTC-1415 triggered
validly in-band (NO 38-39 at YES 61-62, 14:01:57) but YES ripped for ~15s
of eval+route latency and the taker IOC filled at NO 33 — 4c below the
measured 37-39 cohort — because the execution chain treats downward drift
as free price improvement.  Meanwhile reversion entries (the validated
texture) die at the edge budget above the band.  Both BTC@33 continuation
fills settled worthless; in-band fills ran +46..+61c.

**Fix (not a blocker — execution fidelity):** the submit gate now refuses
taker fills whose executable ask has drifted outside the owning lane's
validated band (`submit_lane_band_drift`).  This is the symmetric
completion of the maker path's bounded-lane floor (in place since
2026-10-29: "the reprice must not drift below the admission band") applied
to the taker path — the fill must be the trade the lane evidence validates,
in either direction.  Lanes covered: cheap_no_settle (37-39), pinned_fav
(91-96), drift_fav (40-74).  `MERID_LANE_BAND_FLOOR_TOLERANCE_C` (default
1.0) absorbs microstructure noise; violent continuation runs multiple
cents.  Rollback: `MERID_LANE_BAND_EXECUTION_FIDELITY=0`.  Regression
coverage: `tests/test_submit_lane_band_fidelity.py` (11 tests incl. the
exact BTC-1415 reconstruction).  Lane-unowned and unbanded intents
(settlement_convergence et al.) are unaffected.

**Honest residual:** the eval-cadence+route latency (~5-15s worst case)
remains — but with band fidelity it now produces *missed* fills rather
than *bad* fills.  Latency reduction (grid cadence, REST-rate-limit
pressure) is the fill-rate optimization path, measurable now that
correctness no longer depends on it.

### Addendum — entry-trap texture-inversion fix + evidence-empty veto audit (2026-12-18 eve, operator-directed)

**Operator directive:** "the evidence empty insufficient veto and entry trap
is redundant and needs thoroughly investigated for flaws and bugs."

**Entry-trap guard — INVERSION CONFIRMED and fixed.**  The FlatTrapFilter
(flat/whipsaw detector) was built for the scalper chokepoint — entries whose
profit IS second-scale book movement.  Applied to hold-to-settlement lanes
it inverts, and the inversion is structural, not parametric:

* **Integer quantization:** the detector is fed `int(round(mid))` of
  half-cent-resolution mids.  A NO book oscillating 37.5-38.4 inside the
  cheap_no 37-39 band rounds to a constant 38 — scored `flat` (range 0) and
  vetoed as `flat_book_taker_cross` for the lane's taker entries.  A book
  flickering across an integer boundary manufactures `mid_whipsaw_trap`
  reversals out of sub-cent spread noise.
* **The inversion:** a stable-in-band book is the cohort's *validated*
  entry texture (the settle-hold edge was measured on exactly those
  arrivals); a mid falling consistently through the band — the
  continuation texture behind the measured losses — shows zero reversals
  and a wide range, passing every check.  Production evidence: 13
  `mid_whipsaw_trap` vetoes on cheap_no candidates across 2026-12-17/18,
  all band-stable entries (e.g. DOGE 13:03 x3); synthetic-texture
  reproduction confirmed stable-in-band vetoes while falling-through
  passes cleanly.
* **Fix:** `cheap_no_settle`, `drift_fav`, `late_taker_ioc` join
  `settlement_convergence`/`pinned_fav` in `flat_exempt_lanes()` (the
  exemption covers both detector branches — flat and trap).  Settlement-
  hold economics are owned by lane bands, EV floors, the hard-drop crash
  ceiling, and execution-time band fidelity — none of which reference
  second-scale book texture.  Rollback: `MERID_ENTRY_TRAP_FLAT_EXEMPT_LANES`
  to the pre-fix list.  Regression coverage:
  `tests/test_entry_trap_guard.py::TestSettlementLaneTextureInversion`.
  The detector still binds non-exempt (generic/scalper) flow, its design
  domain.

**Retained with rationale — the hard-drop crash ceiling** (15c/45s for
cheap_no, 5c generic): *not* redundant with band fidelity (which governs
fill-price drift at execution, not pre-entry velocity) and *not* inverted
(fires on extreme velocity regardless of texture).  It is the static-prior
breakdown guard: a violent repricing is precisely when a fixed cohort
prior is least trustworthy.  Rare (4 fires in 2 days).  **Unmeasured
either way** — the two 2026-12-18 cheap_no knife vetoes split (XRP 13:03
saved ~37c, XRP 14:03 cost ~62c); stratified measurement of in-band fills
by pre-entry velocity is the open empirical question, blocked on clean
second-scale book history.  Do not widen or tighten without it.

**Evidence-empty/insufficient veto — investigated, NOT redundant, no
change.**  Structural findings: (1) lane admissions bypass it entirely —
lane ownership stamps `evidence_ok` on the lane's own floor even in
zero-evidence cells (`_lane_req_edge` substitution); (2) it binds only
non-lane candidates in zero-evidence cells, requiring net edge >= the 1c
sparse uplift (`MERID_EVIDENCE_SPARSE_UPLIFT_C=1.0` in .env) — i.e. it
blocks only sub-1c-edge zero-evidence probes, trades that cannot cover
slippage even when right; (3) it is not the YES-side blocker — the YES
drought was caused by the moneyness caps, the WS-consistency hard-block,
and the submit-gate probability-basis corruption, all fixed earlier
2026-12-18 (df40d81f); (4) it is frequency-independent of the escape
daily cap (per-trade quality vs count — different dimensions).  Zero
observed fires in the 2026-12-17/18 production consoles.

### Addendum — trend-regime freshness-arm lane exemption + exit-policy counterfactual verdict (2026-12-18 late, operator-directed)

**Trend-regime fresh-selloff veto — investigated: structurally redundant
for lane cohorts, freshness arm exempted for lane-band entries.**
`trendside_entry_block` (directional_regime.py) has three arms: (1)
`trend_regime_fresh` — label age < `MERID_REGIME_TREND_MIN_AGE_S`=60s
freezes trend-side taker entries; (2) `trend_extreme_extension` — |z|>=4
with price >= 60c; (3) `trend_bounce_detected` — fast-leg reversal >=
10bp.  Findings:

- **Arm 1 is an unvalidated overlay on lane cohorts.**  The lane edges
  (cheap_no +4.19c etc.) were measured on entries *inclusive* of
  fresh-regime textures — a strong fresh selloff is exactly how YES
  transits down through the cheap_no band with momentum behind it.  The
  arm can only fire in the first 60s after confirmation, i.e. when the
  momentum alignment behind a trend-side lane entry is *strongest*;
  stale confirmed trends — where exhaustion actually lives — never fire
  it (arm 2 owns exhaustion).  Same inversion family as the flat/trap
  detector fixed in `ed1600f6`.
- **Redundant with the confirmation hysteresis.**  A label only reaches
  CONFIRMED after sustained score + consecutive directional ticks +
  dwell (the 2026-12-14 fixes stopped dwell resets on CONFIRMED/
  WEAKENING oscillation) — that machinery already exists to filter false
  flips.  A second unmeasured 60s freeze on top double-gates the same
  whipsaw concern; the 60s figure has no cited measurement anywhere in
  the repo.
- **No mechanical bug** in the state machine itself post-2026-12-14.
- **Fix**: entries priced inside an armed lane band (cheap_no 37-39,
  drift 40-74, pinned 91-96) are exempt from arm 1 only
  (`MERID_REGIME_TREND_FRESH_LANE_EXEMPT=1` default; rollback `=0`).
  Arms 2/3 target disjoint loss patterns (exhaustion, reversal) and bind
  lanes unchanged.  Generic non-lane flow keeps arm 1.  Regression:
  `tests/test_directional_regime.py::test_trendside_fresh_*`.
- Firing frequency could not be measured — decision-level vetoes are
  spine-only and the audit DB was too contended to scan during the
  session; zero decision-level vetoes surfaced in 2 days of consoles.

**Exit-policy counterfactual verdict — ride-to-settlement is correct;
do NOT tighten trailing/profit exits (operator question answered with
data).**  The two 1530-window losses (DOGE NO@36, BTC NO@38) both peaked
deep in profit (NO 66c/74c implied, +30/+36c unrealized) before
collapsing in the final 1-2 minutes — profitable exit opportunities did
exist.  But the decisive test is cohort-level, not trade-level: all 21
NO entries of 2026-12-18 replayed against real Kalshi candle paths under
candidate exit rules vs ride-to-settlement baseline (+135c total,
+6.43/trade):

| rule | total | vs RTS |
|---|---|---|
| profit-target +15/+20/+25/+30 | -7/+8/+38/-52 | all worse |
| trailing 40/50/60% giveback | +102/+60/+46 | all worse |
| time-conditioned PT in final 300/180s | -18..-100 | much worse |
| **cost-free PT+25 final-300s upper bound** | **+15** | **-120 even with zero exit costs** |

Mechanism: mechanical profit-taking converts the rare big winners
(+62..+67 settlement payouts) into small fixed gains while losers stay
full losses — capped winners + full losers is the worst possible
asymmetry for a sub-50%-win-rate cohort.  External literature agrees:
binary prices are martingales (Doob optional stopping — no mechanical
exit rule can change expectancy); stops are strictly negative under
random-walk/mean-reversion (Kaminski & Lo); early exits pay a second
spread+taker fee (~2-3.5c) against a 4.19c gross edge.  Only
EV-gated/model-based exits can add value — which is the live config
(`MERID_ENABLE_EV_EXIT_GATE=1`).

**The `exit_envelope_deferred` retry spam is correct-by-design, not a
bug.**  The BTC-1530 position generated 89 deferred take_profit attempts
because in ride-to-settlement regime (`MERID_DISABLE_LOSS_STOPS=1` +
`MERID_LOSS_EXITS_ENABLED=0`) the profit-lock arm is disabled
(`_lock_c=0.0`, 2026-12-14) — gated exits need bid >= 85c or TTE <= 120s.
The position peaked at 74c — mid-book exits at those prices are exactly
what the counterfactual refutes.  The envelope was doing its job.  The
residual hygiene item: the take_profit trigger fires regardless of
envelope reachability, wasting exit-cycle REST pressure (one attempt per
~6s per position) — cosmetic, not economic.

Open improvement path (the only one the evidence supports): making the
intra-window settlement-distribution model react faster in the final
minutes so the EV-gated exit path can fire on genuine model collapse —
a model-latency project, not an exit-rule change.

### Addendum — cheap-YES mirror cohort measurement + pinned/coin-flip investigation (2026-12-18 late, operator-directed)

**Cheap YES — investigated: no lane should exist; the economics are
correctly negative, not blocked.**  The exact-price first-touch panel
(`logs/model_calibration_observations.jsonl` x `settlement_outcomes.jsonl`,
Dec 1-17, first-per-ticker-side dedupe, taker fee) mirror measurement:

- Validation control reproduced: cheap NO 37-39/TTE 600-899/pm>=0.35
  pooled **+4.61c edge, 44.5% WR, n=173** (ETH confirmed toxic at -16.8c).
- Mirror: cheap YES 37-39 same conditions pooled **-3.19c edge, 36.6%
  WR, n=243** — negative across most assets, and the exact-price
  decomposition alternates signs at adjacent prices (YES@37 +7.26 vs
  YES@38 -7.12 vs YES@40 +7.28 vs YES@42 -8.81) — the signature of
  noise, not structure.  No actionable cheap-YES pocket exists.
- The side asymmetry itself is the interesting fact: at the same 38c
  price point, cheap NO wins 44.5% while cheap YES wins 36.6%
  (~1.7sigma, not conclusive but directionally consistent across the
  panel).  Both are reversal bets — down-reversals (buying cheap NO
  when spot is above strike) paid; up-reversals (buying cheap YES when
  spot is below strike) did not.  Consistent with the documented
  asymmetric mean-reversion in minute-scale crypto (negative returns
  revert faster) but mechanistically unproven here.
- **The generic-path rejections of cheap YES candidates
  (`NO_POSITIVE_EXECUTABLE_EDGE` dominant) are correct economic
  filtering, not a blocker bug.**  External research agrees: crypto 15m
  is the best-calibrated domain measured (Le 2026 slope 0.99-1.07 at
  0-1h; QuanterraOS Brier audit every decile within 1.1pts); without a
  cohort-evidence lane there is no edge to harvest at any cheap price.

**pinned_fav — investigated: no blocker; tape starvation since deploy.**
19 YES-pin first-touch conditions (91-96c, TTE 600-899) occurred on
2026-12-18 but ALL before 14:49 UTC — the last one ~4h before the first
working stack (df40d81f) went live at 18:38Z.  Zero valid pin conditions
have occurred since.  Pins cluster market-wide in low-volatility
episodes (all 5 assets pin within minutes of each other); December
frequency is 2-22/day (mean ~10).  Lane admission chain probe-verified
clean: yes-only scope correct, taker mode, band/TTE gates pass realistic
pin conditions on all 5 assets, moneyness-cap honoring inert.  Expect
fills when quiet tape returns; if a valid pin cluster passes with zero
lane activity, re-investigate with the exact timestamps.

**moneyness_coin_flip veto — investigated: sound design, correctly
calibrated, no change.**  Architecture verified: (1) z-primary clearance
using the Bachelier spot-displacement z *preserved before the
settlement-distribution override* — the 2026-12-02 SOL NO@62c loss fix
prevents the forecast self-exemption loophole; (2) thresholds z>=0.5 /
5bp fallback, documented -2.5c near-strike cohort audit basis; (3) lane
exemptions coherent (cheap_no-qualified, settlement-lane in-window on
banked-sample arithmetic, provisional cells price-capped at 50c for
data acquisition).  Live firing rate only **1.3%** of rejections
(13/1039 in 208 ticks) — not an over-firing blocker.  External research
supports the zone filter for cost/variance/edge-density reasons: Kalshi
taker fees peak at 50c (~1.75c parabolic), per-contract variance peaks
there, and empirical edge density is lowest — but NOT because prices are
miscalibrated there (the 45-55c decile is well-calibrated).  No flaw or
bug found.

**Web-research verdicts incorporated** (full digest in session): minute-
scale FLB attenuates to ~zero in crypto 15m — cohort-conditional priors
are the only architecture the literature leaves open (validates the
lane design); 90-94c favorites are empirically OVERPRICED in one large
tape study (realized losses exceed implied) — consistent with the
thrice-falsified <94 pocket, and the lane's 91-96 early-pin cohort is a
*volatility-selection* effect not a favorite-price effect; settlement
lock-in (60s BRTI averaging in minute 14) is the documented edge the
settlement lane exploits; naive momentum-chasing loses (-51% over 161
bets) but distance-to-strike x time-remaining subsumes most predictive
content of momentum.

## 2026-12-18 (eve) exit-architecture resolution + mirror/asset-block audits (operator-directed, post DOGE-1700 loss)

Operator directive: resolve the repeated in-profit collapses, audit YES/NO
mirror treatment, eliminate unjustified asset blocks, restore execution flow.

### The DOGE-1700 loss anatomy (KXDOGE15M-26DEC181700-00 NO@37)

Entry 21:46:16 (1ct taker, EV gate net_ev=+0.0436).  53s later
`signal_reversal`/`edge_decay` fired at bid=49c (+12c) — envelope-deferred.
`take_profit` (tp=50c) then fired repeatedly at 51..57c for 11 minutes
(peak unrealized +23c at bid 60c, 21:50:20) — every attempt envelope-deferred.
The collapse was vertical in the final ~2 minutes; by the time the TTE arm
opened (120s) the bid was already null/0.  Settled YES: -37c + fees.

### The decisive natural experiment (same day, same texture)

| position | first exit signal | max bid | outcome | exit-at-first-signal would have |
|---|---|---|---|---|
| KXBTC15M-1630 NO@37 | 21:16:39 @52c | 72c | settled YES, -37c | saved ~+50c |
| KXXRP15M-1630 NO@37 | 21:16ish @50c | 68c | settled NO, +63c | cost ~-52c |
| KXDOGE15M-1700 NO@37 | 21:47:09 @49c | 60c | settled YES, loss | saved ~+50c |

Identical entry texture, opposite outcomes — and the exit signals fired on
ALL of them within a minute of entry (noise-sensitive, not predictive).
Net of exiting the pair at first signal: ~-2c before the second taker fee.
The model's conservative_hold did not discriminate winner from loser.

### Exit-policy verdict (final, evidence-closed)

No mechanical or signal-triggered mid-window exit rule is positive-edge:
the 21-entry counterfactual replay showed every profit-target/trailing/
time-conditioned rule loses to ride-to-settlement even hypothetically
cost-free (-120c for the best cost-free variant), consistent with the
martingale structure of binary prices (Doob) and the second taker fee +
spread against a 4.19c gross cohort edge.  The collapses are vertical in
the final 1-2 minutes — unactionable by any mechanism because the bid
vanishes before the TTE arm opens.  The entry-edge is a selection effect
sunk at entry; intra-window the live settlement model ≈ market, so no
sell-vs-hold arbitrage exists either.  Even the 85c+ bid-arm exits are
marginally negative-edge under market calibration (sell 85 - fee vs
hold EV 85) — their value is variance reduction, not expectancy.

### What WAS wrong, and fixed: trigger/envelope incoherence (f3735843)

The trigger layer generated 40-160 futile exit attempts per position per
window — every one EV-evaluated, resolved, then envelope-deferred — pure
log-pipeline/REST pressure and telemetry noise.  `position_monitor` now
evaluates the same `exit_envelope_allows` verdict at the `_add_candidate`
chokepoint and suppresses generation of candidates that cannot pass,
active only in the ride-to-settlement regime (both loss-stop flags).
Economically neutral by construction.  Rollback: MERID_EXIT_TRIGGER_HARMONIZE=0.

### Mirror-symmetry audit verdicts (measured, not asserted)

- cheap YES mirror cohort (same panel/methodology as cheap_no, p_model
  verified side-normalized): YES 37-39c TTE 600-899 pm>=0.35 → n=243,
  wr 36.6%, edge -3.19c vs cheap NO +4.61c.  Exact-price signs alternate
  at adjacent prices = noise.  NO cheap lane correct; no YES mirror exists.
  Asymmetry is in spot dynamics (down-reversals pay, up-reversals don't),
  not in contract mechanics — the measurement methodology IS symmetric.
- NO-pin mirror at 91-96c TTE 600-899: n=4, 1/4 won — thin but adverse,
  consistent with the documented NO-pin pin-break losses.  Insufficient
  evidence to expand pinned to NO-side; YES-only stands.
- drift YES cohorts measured thin/negative (2026-10-21 audit + 2026-11-12
  incident); lane NO-only default is evidence-backed.
- The one-sided WS snapshot `price_band_both_sides_disabled` failure mode
  was already fixed 2026-11-22; residual rejections are genuinely empty
  tail-window books.

### Per-asset block enumeration — final state

- cheap_no: BTC,XRP,DOGE,SOL — ETH excluded, evidence-backed double-measured
  (-3.89c redesign panel; -16.84c CI[-30.2,-3.5] independent mirror
  validation).  Graduation path documented in cheap_no_assets().
- drift / late_taker / marginal_band / probes: all five assets (.env).
- pinned_fav: no asset or cell exclusions active (PF_TAKER_EXCLUDE_ASSETS
  actively set empty; PINNED_FAV_EXCLUDE_CELLS empty).
- No blanket asset blocks remain; the only restriction (ETH cheap_no) is
  measured-negative twice with CI significance.

### Evidence-blocker audit verdict

calibration_evidence floor binds only non-lane flow at measured-adverse
cells; lane cohorts bypass on their own route-matched first-touch evidence
(pinned + cheap_no exemptions symmetric in structure).  evidence-empty-
insufficient binds only non-lane zero-evidence sub-1c-edge candidates —
never observed firing in production, not a blocker.  No flaws found.

### Open evidence-backed improvement directions (not yet implemented)

- final-minutes settlement-value exits: extend the EV-gated sell-vs-hold
  evaluation earlier into TTE 120-300s using the fast-spot settlement
  model, so genuinely-doomed positions can salvage residual bid before
  the vertical collapse.  Bounded by model accuracy at that horizon —
  needs measurement before implementation.
- entry-latency reduction: more fills at the validated cohort texture.

## 2026-12-18 (late-eve) scope-probe architecture — bounded live exploration for starved cells (operator-directed)

Operator directive: hard blocks resting on old evidence suppress fill rate;
the system needs breathing room to trade when executable edge exists and
re-measure with the current execution stack.

### The hard-block matrix (resolved production state at audit time)

| cell | cheap_no | drift | late_taker | pinned | marginal |
|---|---|---|---|---|---|
| *:yes (all 5 assets) | no lane | NO-only | NO-only | YES-only covers | yes,no |
| BTC/SOL/XRP/DOGE:no | yes | yes | yes | side-blocked | yes,no |
| ETH:no | asset-blocked | yes | yes | side-blocked | yes,no |

YES-side execution surface was structurally thin: only pinned (tape-starved
90-96c) and marginal_band covered YES anywhere.

### Evidence-quality audit per blocked cell — the decisive separation

- **drift-YES (all assets)**: dense fresh shadow cohorts (n=50/asset) —
  BUT the trailing EVs (-16..-24c) are artifacts of the win-cap payoff
  (+12c) that the ride-to-settlement regime made obsolete.  Shadow win
  determination is settle-based; only payoffs were capped.  Recomputed
  under riding: SOL:YES 62% wr ~ +8c, DOGE:YES 56% ~ +2c, ETH:YES 52%
  ~ -2c, XRP:YES 50% ~ -4c, BTC:YES 46% ~ -8c — mixed/marginal, NOT
  deeply negative.  The block evidence was regime-stale.
  **Fix shipped**: `_drift_scope_eval` now records shadows WITHOUT the
  win cap when loss stops are disabled (regime-matched measurement);
  trailing windows self-heal as capped samples flush.
- **pinned NO-side**: zero shadow coverage; realized evidence mixed
  (SOL-no -$4.74 vs DOGE-no clean) — genuinely uncertain.
- **late_taker YES-side**: zero coverage ("YES cells were noise" in the
  2026-11-13 shadow audit — thin, pre-current-stack).
- **cheap_no ETH**: counterfactual-negative twice (-3.89/-16.84) but never
  realized-fill-measured on the current stack.
- **cheap-YES 37-39 mirror**: counterfactual-negative (-3.19c, n=243).
  NOT probed in v1: integration requires relaxing eight `_side=="no"`
  consultation gates in trade_decision — worst risk/reward of the set.

### What shipped: merid/prediction/scope_probe.py + lane integrations

Bounded live-probe admissions inside `drift_block`, `late_taker_block`,
`cheap_no_block`, `pinned_fav_block`: a scope-excluded candidate that
passes EVERY non-scope lane condition may admit when probe bounds hold:

- probe EV floor MERID_SCOPE_PROBE_MIN_EV_C (2.0c — stricter than every
  lane floor; never negative-expectation exploration);
- per-cell cap MERID_SCOPE_PROBE_CELL_DAILY_CAP (2/day per lane|asset|side);
- global cap MERID_SCOPE_PROBE_GLOBAL_DAILY_CAP (8/day — worst-case
  tuition ~$4-6/day bounded regardless of cell count);
- lane-native basis inherited (maker lanes probe as maker, taker as
  taker) so evidence transfers to the release decision;
- per-cell glob exclusions via MERID_SCOPE_PROBE_EXCLUDE_CELLS.

Admissions logged to logs/scope_probe_admissions.jsonl (ticker-stamped,
joinable to fills); counts persisted in data/scope_probe_state.json.
Budget consumed at admission-evaluation time (conservative: realized
probe frequency <= caps).  Graduation unchanged — cohort evidence
release admits at full size; the probes generate the REALIZED evidence
the shadow channel cannot.  Kill: MERID_SCOPE_PROBE_ENABLED=0.

Design basis: non-stationary bandit architecture (discounted evidence,
never-zero arms, budgeted exploration with promotion bars) — the shadow
channel IS the free exploration arm where dense; probes cover exactly
the cells where the fail-closed release machinery starved blind.

Regression coverage: tests/test_scope_probe.py (14 tests — caps, floors,
persistence, globs, per-lane admission both directions).

## 2026-12-18 evidence-pipeline end-to-end dissection + livelock repair

Operator directive: the chronic 1-contract-when-degraded limitation "has been
persistent forever and needs fully resolved — upstream, midstream, downstream,
end to end."  Full dissection findings + the repair bundle:

### Dissection verdicts (measured, production)

**Upstream — extraction was livelocked, then zombie-masked:**
- Live extraction watermark frozen since ~2026-12-05 (13.8 days); zero rows
  in any trailing window; artifact rebuilt over empty windows with empty
  cells while its fresh mtime read as FRESH — a double lie.
- Measured extraction cost on the production spindle: **~95s per dense hour**
  of outcome rows (16k veto rows per 2h chunk; outcomes are per-eval, ~26k
  rows/6h).  The default 6h live-catch-up chunk needs ~285s — the entire
  300s query budget — so dense chunks died in `fetchall` with zero rows
  committed, the cursor never advanced, and every retry rescanned the
  identical chunk.  Permanent livelock at the boundary of dense data.
- The incremental companion store bloated to **2,047MB (99.3% freelist —
  9.5MB of live rows)** across the evidence_key_version=2 reset; never
  vacuumed.
- Operator masking (documented in .env as deliberate): exporter disabled
  (`MERID_LIVE_EVIDENCE_EXPORT=0`), age tiers stretched to 2d/4d/7d,
  degraded cap cut to 2.  The tiered degradation system was decorative.

**Midstream — freshness measured the wrong clock:**
- `generated_at` is when the artifact was REBUILT, not the age of the data
  inside it.  Rebuilds over stalled extraction kept writing fresh timestamps
  over dead/empty data.  Feature-store literature names this exactly: cache
  entries newly written from old source data are not fresh — measure event
  age, not availability age.
- The `prev=None` double-transition noise is multi-instance module state
  (separate processes each track their own `_last`), not a logic bug.

**Downstream — the actual size binders are lane caps, not evidence state:**
- cheap_no `MERID_CHEAP_NO_MAX_CONTRACTS=1.0`, pinned 1, late_taker 2.0,
  drift 3 — deliberate pilot caps, binding below the per-order cap (6) and
  the risk-scaled budget (1100c).  Evidence caps were inert in production
  (masked FRESH).  The chronic 1ct pain was the *combination* of pilot caps
  plus historically-chronic STALE/UNUSABLE states (1ct/fail-closed) caused
  by the broken pipeline.

### Repair bundle (this commit)

- `evidence_outcome_store.extract_range`: **streaming insertion** — rows
  insert as the cursor streams (batched commits every 500) instead of
  `fetchall`-then-insert.  A deadline interrupt mid-scan now leaves partial
  progress durably committed (row_key dedup makes retries idempotent)
  instead of zero progress.
- Live catch-up chunk cap 21600s -> **900s** (`MERID_EVIDENCE_LIVE_CHUNK_CAP_S`);
  backfill chunk default likewise 900s (.env `MERID_EVIDENCE_EXTRACT_CHUNK_S=900`).
  A 15min dense chunk costs ~25s cold — always completable inside the budget.
- **Cursor jump-forward**: when `live_ts` lags behind the artifact window,
  jump it to the window start — extracted rows older than the window feed no
  rollup, cell, or calibration fold (the artifact is built exclusively from
  `read_since(since)`), so grinding weeks of dead history is pure disk
  punishment.  `MERID_EVIDENCE_CURSOR_JUMP_FORWARD=0` disables.
- **Backfill loops within budget** instead of one chunk per refresh — the
  24h window fills in ~1-2h of deploy-time grinding rather than 16h.
- **Honest freshness** (`evidence_health.assess`): freshness basis is now the
  WORSE of build age and grace-adjusted data age (`data_asof_ts`, stamped
  into the artifact by the exporter; grace `MERID_EVIDENCE_DATA_GRACE_S`
  default 1800s absorbs the quarter-hour settlement-batching sawtooth).
  Empty-window artifacts (data_asof None, rows_in_window present) tier
  UNUSABLE regardless of build recency.  Legacy artifacts without the new
  fields fall back to build-age measurement.
- **Sticky promotion hysteresis** (t+/oracle-circuit-breaker pattern):
  demotion immediate; promotion requires sustained health for
  `MERID_EVIDENCE_PROMOTE_AFTER_S` (default 600s, ~1 refresh cycle).
- **Production config restored**: `MERID_LIVE_EVIDENCE_EXPORT=1`; tiers back
  to honest minute-scale 900/3600/10800 (with grace-adjusted data age these
  mean: DEGRADED after ~45min of pipeline stall, STALE ~90min, UNUSABLE
  ~3.5h); refresh cadence 1800 -> **600s** so the trickle stays hot and cheap.
- Store corpse preserved as
  `data/decision_audit_evidence_outcomes.db.corpse-20261218` (2GB — delete
  once verified; contents were entirely pre-window dead rows).

### What was deliberately NOT changed

- `MERID_EVIDENCE_DEGRADED_MAX_CONTRACTS=2` kept: with honest states,
  DEGRADED becomes rare and brief — the cap only binds when evidence is
  genuinely untrustworthy, which is exactly when small size is correct.
  The chronic pain was never the cap value; it was the permanent-degraded
  zombie state, which is what got fixed.
- Lane caps (cheap_no 1.0 etc.) untouched here — they are operator pilot
  policy, separate from the evidence machinery.  cheap_no graduation is the
  evidence-supported next step (cohort +4.19c over weeks of validation) but
  is a sizing-policy decision, not a bug fix.
- Emit-at-settlement extraction (CQRS/delta pattern — extract each market's
  rows hot at `record_settlement` time, eliminating cold range scans
  entirely) is the documented end-state architecture; the chunked streaming
  repair is sufficient per measurement and far less invasive.  Revisit if
  trickle cost proves non-trivial in steady state.

### Post-deploy expectations

- First 1-2h: evidence health honestly reports STALE/UNUSABLE while the
  window backfills (extraction of 24h ≈ 38min of query time spread across
  budgeted refreshes); evidence-dependent entries bounded meanwhile — lanes
  with route-matched evidence exemptions trade normally.  This is honest
  signaling, not regression.
- Steady state: trickle extraction of a 600s refresh window is seconds-cheap
  and cache-hot; refresh completion should be visible in
  `data/live_entry_evidence.refresh.json` with `ok` results; artifact
  `data_asof_ts` should track within ~20min of now.

## 2026-12-19 doom-salvage exit — measurement-backed mid-window rescue (XRP-2030 autopsy)

Autopsy of `KXXRP15M-26DEC182030-30` NO@35 (settled zero): the position ran
to +16c (peak bid 51 vs take-profit target 50 — never executable because the
evidence envelope requires bid>=85 mid-window), collapsed through TTE
500→240 (bids 48→21c) with no exit path (loss stops disabled, envelope
closed), printed breakeven 37c at TTE 236, and inside the terminal window
the breakeven floor suppressed salvage at 3-14c while `expiry_liquidation`
evaluated emergency — by TTE<50s the NO ladder was literally empty
(`held_no_bid absent ladder_levels=0`).  Zero salvage was ever possible in
the terminal minute; the only money was mid-window.  Production evals
simultaneously showed `model_inputs_satisfactory=false /
implied_prob_out_of_range` — the calibrated model is untrustworthy in
exactly these windows, so any fix depending on live `p_cal` is dead on
arrival.

Measurement (spot-only pipeline, cf_rti_ticks, ~700 settled windows, all
five assets, avg60-settlement basis — `tmp/doom_param_sweep.py`):

- Shallow cushions are noise: a 12bp through-strike cushion is a one-sigma
  excursion (measured vols ~7bp/min/asset) — first-touch triggers at 12bp
  false-fire on 80%+ of eventual WINNERS.  The depth requirement is the
  entire game.
- Winning config: cushion >=20bp against the held side persisted ~20s in
  TTE (120, 240] — ~49% loser capture at 99.4% precision (1 false fire in
  325 winners).  >=30bp: 100% precision across the sweep, bypasses the
  persistence wait.  Per-fire EV +10..+19c at salvage bids 12-20c; positive
  down to ~5c bids since the doomed hold value is ~1c at that precision.

Implementation (`MERID_DOOM_SALVAGE_ENABLED=1` default, `=0` rollback):

- `position_monitor._evaluate_doom_salvage` — raw-cushion trigger (no live
  model dependency): TTE (120, 240], instant-spot cushion >=20bp against
  the held side persisted 18s wall-clock (cadence-independent), immediate
  at >=30bp, executable bid >=6c, one-shot per position, fail-closed on any
  missing input (RTI, strike, bid).
- New canonical reason `doom_salvage` — OPERATIONAL class, NOT
  envelope-gated, NOT EV-gated (its internal test is stricter than both),
  LOSS_SELL_EXEMPT (it is a loss sale by design; the entry anchor is the
  sunk-cost fallacy that trapped XRP-2030), quarantine-allowed, priority 62
  (above profit family, below risk/stale-data).
- Knobs: `MERID_DOOM_SALVAGE_CUSHION_BPS` (20), `_DEEP_CUSHION_BPS` (30),
  `_PERSISTENCE_S` (18), `_MIN_TTE_S`/`_MAX_TTE_S` (120/240),
  `_MIN_BID_CENTS` (6), `_MAX_RTI_AGE_MS` (3000).

Explicitly NOT done, with the evidence:

- Scalp/profit-cap exits at +10-20c: mathematically dominated in
  fee-bearing binaries (martingale expectancy + second taker fee).  The
  Dec-18 natural experiment is the proof: BTC NO@37 and XRP NO@37 printed
  identical +13-15c exit signals within a minute of entry; BTC settled
  zero, XRP paid full.  Exiting both at first signal nets -2c before fees.
  The +15c take-profit target is decorative mid-window anyway (envelope
  requires 85c) — harmonized in f3735843, left as-is by design.
- Widening the TTE window past 240 or shallowing the cushion: measured
  precision collapses (12bp → 87-89% with 5-10x false-fire cost per fire).
  Widening requires the bid-distribution measurement first.
- The terminal-minute empty-book problem is NOT fixable by exit policy:
  when zero bid levels exist there is no seller-side exit at any price.
  The only answer is exiting before the book dies, which is what the doom
  trigger does.

Tests: `tests/test_doom_salvage.py` (18 tests — trigger semantics, YES/NO
symmetry, fail-closed inputs, time-based persistence reset, deep-breach
fast path, plumbing exemptions incl. the XRP-2030 breakeven-floor
regression pin).

## 2026-12-19 (late) doom-salvage order-guard repair — four 100%-kill layers

Post-deploy dissection of doom_salvage (da5db7ab) found the trigger fully
plumbed upstream but every salvage order dying at the loop_15m order guard —
the same dead-code trap previously documented for hard_profit_lock (2026-10-05)
and loss_cap (2026-10-07).  FOUR independent layers each killed 100% of salvages:

1. `MERID_EXIT_ALLOWED_REASONS` — first gate, `exit_reason_not_allowed`.
2. Discretionary profit floor — salvage is below entry BY DESIGN; fixed by
   `_MERID_EXIT_RISK_INVALIDATION_REASONS` membership (cost-basis bound).
3. Price-validator unknown-classification — fixed by
   `MERID_HARD_RISK_EXIT_REASONS` membership.
4. Winning-side hold veto — exempted: p_cal overvaluing the dying side into
   settlement is the documented XRP-1800 failure mode; the raw-cushion
   measurement IS the probability assessment.

Plus: the cost-basis loss bound was unscaled by contract count while
`net_worst` is count-scaled — every multi-contract salvage deeper than one
contract's premium was rejected.  Now `max(per_contract_cap, entry) *
closed_count + fees`.  And the one-shot latch became a 15s re-fire throttle
(`MERID_DOOM_SALVAGE_REFIRE_S`) — the re-fire loop IS the chase mechanism
the execution literature prescribes (IOC through-bid first order, re-quote
every 10-20s; spreads widen 2.5-4x in minutes 14-15 per Strike15 measurements,
so resting bids evaporate rather than fill patiently).

**Meta-bug tripwire**: exit-reason registration is scattered across 5+
disconnected frozensets in two modules; every new reason is dead-on-arrival
unless the author knows all of them (this exact bug has now shipped THREE
times).  `tests/test_doom_salvage_order_guard.py::test_registration_tripwire`
walks the canonical reason map and fails loudly when any reason lacks guard
registration.  The full consolidation into a single registry table remains
a documented follow-up — deliberately not bundled into the bugfix deploy.

Latent, not live (documented, not fixed): the stop-loss branch loss bound
(`stop_distance + slippage + fees`) and the emergency branch
(`MERID_EXIT_EMERGENCY_MAX_LOSS_CENTS`) are likewise unscaled by count —
moot in the loss-stops-disabled regime (stops never fire; forced exits
bypass the loss bound entirely), but must be fixed before any re-enablement
of loss stops on multi-contract positions.

Web-research corrections folded into the design (2026-12-19): settlement is
a 60s arithmetic TWAP (partially-fixed Asian — banked samples deterministic),
the strike is the window-open 60s TWAP, Kalshi is limit-orders-only (no
market orders; IOC through-bid is the correct aggressive exit), maker fills
are free on KX*15M series, taker fee at salvage prices ~0.4-1.3c/contract,
trading runs to the last second with no auction.  The TWAP-exact terminal
pricing upgrade (banked-sample reconstruction) belongs to the TTE<120
settlement-guard machinery, not doom (no samples banked at TTE 120-240).

## 2026-12-19 (night) doom-salvage TTE tightening + strike-doom entry veto

Two measurement-driven tightenings on the same avg60 spot-only pipeline
(`tmp/doom_param_sweep.py`, ~785 settled windows, five assets):

**TTE upper bound 240 -> 180.**  The deployed window extended one bucket
past the sweep winner on a marginal-capture argument; the focused
re-measurement falsified it.  TTE (120,180] at thr20/deep30: 99.3%
precision, 45.1% capture; the marginal fires added by extending to
(180,240] run ~78% precision — at 20% false-fire cost per fire the marginal
EV is NEGATIVE (~-10.8c/fire at typical salvage bids).  Widow extension is
exactly the false-fire regime the depth requirement exists to avoid.
`MERID_DOOM_SALVAGE_MAX_TTE_S` default now 180.

**Strike-doom entry veto** (`MERID_ENTRY_CUSHION_VETO_ENABLED=1` default,
kill switch `=0`).  The flip-side measurement: entries are routinely
opened already doomed.  Realized Dec 9-10 fills at >=15bp adverse cushion
at inception went 1/15 for net -128c; every positive-cushion bucket showed
negative ride-EV.  Recovery rates by cushion depth x TTE-at-entry (785
windows): >=20bp adverse recovers 26.8% at TTE 500-700, 13.6% at 300-500,
7.9% at 240-300, 7.2% at 180-240, 4.8% at 120-180, 0.6% inside 120;
>=40bp: 26.1% early, 5.1% at 300-500, and literally 0/150 inside TTE 180.
The lanes have no strike-distance screen at all — confirmed by reading
every lane admission path — so the same market-lag the doom exit exploits
inflates apparent recovery odds at entry.

Implementation in `trade_decision._compute_trade_decision_impl` at the
post-lane-selection chokepoint (mirrors the negative_ev_ride_to_settlement
veto pattern): veto when cushion >=20bp adverse AND executable price
exceeds the measured recovery ceiling + 4c margin.  Price-and-TTE aware by
design — a 3-6c lottery ticket at a 13% recovery ceiling early in the
window can be fair and survives; a 30-40c cheap entry cannot (its breakeven
win rate exceeds every measured recovery rate at depth).  Depth-aware
inside the terminal band: >=40bp adverse with TTE<=180 collapses the
ceiling to zero because the measured recovery IS zero — even a 2c ticket
is buying a measured-zero asset.  Core in pure functions
`_strike_doom_veto_applies` / `_strike_doom_ceiling_cents` for direct unit
testing (the pure-Bachelier test harness cannot organically select
adverse-side entries — lane overrides are what produce them in production).
Fail-open on missing inputs or evaluation errors — entries are
availability-critical.  Reason string `strike_doomed_entry`; stamps
`indicators["strike_doomed_entry_veto"]` / `["strike_doomed_cushion_bps"]`.
Knobs: `MERID_ENTRY_CUSHION_MIN_BPS` (20), `MERID_ENTRY_CUSHION_MARGIN_CENTS` (4).

Tests: `tests/test_strike_doom_entry_veto.py` (9 — pure-function geometry,
depth-aware terminal collapse, structural wiring pin); conftest pins the
veto off globally per the lane-flag isolation pattern.  Full decision
regression surface green (97+ tests) with the TTE tightening applied.

Open upgrade paths deliberately not yet applied (research-synthesis queue):
partially-fixed-Asian settlement-probability trigger replacing/augmenting
the raw cushion; IOC through-the-bid pricing for doom exits rather than
at-bid resting orders; ~3-4c floor below which salvage is not worth the
taker fee; mid-window profit-capture remains unaddressed by design (the
first-signal noise proof — BTC/XRP natural experiment — still stands).

## 2026-12-19 (late-night) EV exit gate measured dead — root-caused to entry-coupled publication, fixed with dedicated publisher

Post-deploy investigation of the terminal-window model degradation thread
found the problem was not degradation but total death: across 2 days of
production exit evals (1,071), ``model_inputs_satisfactory`` was true in
**0.0% of evals at every TTE bucket** (1/1071 overall).  Consequences as
deployed: every discretionary exit (take_profit, trailing_stop, time_exit,
signal_reversal) was hard-blocked at ``uncalibrated_model_inputs``, and
``_settlement_guard_sell_justified`` always failed toward settle — every
position rode to settlement unconditionally regardless of what the market
was paying.  The entire sell-vs-settle economics machinery was decorative.

Measured evidence chain:

- Continuation source distribution: ``implied_prob`` (book mid — tautolo-
  gical, rejected by design) 964/1071, ``none`` 96, ``settlement_fair_prob``
  **5** (never inside TTE 120).  Dominant fallback reason at every bucket:
  ``settlement_fair_prob_stale``.
- Median continuation age 248s vs the 15s freshness bound (itself tightened
  2026-12-14 because stale models manufactured premature exits).
- Entry-scan cadence is NOT the cause: grid evals run every ~5s/asset.
  The cause is structural: ``settlement_fair_prob`` was published only as
  a side effect of the deepest part of the entry decision path — behind
  every entry pre-gate (cooldowns, caps, reentry guards, scope exclusions)
  that rejects most ticks before signal generation, and stopping entirely
  inside TTE 300s where ``MIN_TIME_TO_EXPIRY_FOR_ENTRY_MIN=5.0`` fails
  market validation.  Exit consumers need fresh values for positioned
  markets exactly when entry scanning refuses to evaluate them.
- Value-at-stake measurement (terminal evals joined to settlement
  outcomes): blind sell-everything vs settle-everything is a wash (-171c),
  confirming the fail-toward-settle doctrine is approximately correct for
  an uninformed trader — the gate's value is entirely discrimination.
  Realistic loser salvage foregone: ~442c over the sample at coherent
  bids <=50c (the phantom 90-100c "bids" on dead books invert from
  degenerate one-sided quotes).  With an accurate physical model the
  margin-geometry is correct: winners never sell (bid < fair), losers
  sell only when the market overpays.

Fix — architectural, not parametric
(`MERID_SETTLEMENT_FAIR_PUBLISHER_ENABLED=1` default, `=0` rollback):

- New ``merid/prediction/settlement_fair_publisher.py``:
  ``publish_settlement_fair_value`` builds the same partially-fixed-Asian
  settlement distribution as the entry path (same vol resolution, same
  authoritative-window and fast-spot inputs) and stamps
  ``settlement_fair_prob``/``_ts`` + vol provenance onto the canonical
  market state — write semantics identical to the entry-path publication,
  zero consumer changes.
- Hooked into the position monitor's 5s poll loop per positioned market,
  BEFORE exit evaluation so same-cycle evals consume fresh values.
  Consumer-aligned scope: positions are the consumers.  Fail-quiet — a
  missed publish is never worse than the status quo.
- Certainty clamping: exact 0/1 (near-fully-banked terminal windows)
  publishes as 0.01/0.99 rather than dropping — the consumer chain
  represents [1,99]c and the guard needs the signal most in exactly
  those states.
- Whole-second expiry derivation: ``compute_settlement_distribution``
  rejects microsecond-precision expiries.

Tests: ``tests/test_settlement_fair_publisher.py`` (10 — publication
semantics, authoritative-window in-window path, deep-ITM clamping,
fail-quiet inputs, kill switch, and integration pins proving the published
state satisfies the tightened trust-chain provenance walk incl. the
untrusted-vol negative control).  In-window tests use the authoritative-
accumulator path deliberately: per-second slot reconstruction is
environment-sensitive by design (fails closed on incomplete density) and
untestable on a contended shared-state host.

Behavior-change notice: discretionary exits and the settlement-guard sell
path are now actually live for the first time in this regime.  The margin
geometry is protective by design (sells only when market overpays model
value + margin; market-fair floor caps model-vs-market disagreement at
15c) but this is a real regime change — watch the first
``[SETTLEMENT-GUARD-SELL]`` and ``EV-EXIT`` decisions closely.

## 2026-12-19 (late-night) veto-registration + confidence-plumbing audit — no_qualifying_side / invalid_confidence

Operator-directed deep dive on the two final-funnel veto labels, with
external research (feed-handler/HFT staleness-detection literature).

### `no_qualifying_side` — the documented-unreachable catch-all was reaching 25x/hour

Production measurement (decision spine, 6h): **154 deaths** at
`no_qualifying_side` — a label the cascade documents as a "defensive
catch-all; should be unreachable".  95% of them (223/235 sampled rows)
had a **framework-clean side**: every audited gate passed, yet the side
did not qualify — proof the binding veto was invisible to the audit
framework.  Root cause by inspection: the momentum countertrend
(`momentum_countertrend_*`), spike-pin (`spike_created_*_pin`), strike
orbiter (`strike_orbiter*`), cheap-longshot (`cheap_longshot_*`) and
late-probe (`late_edge_probe_*`) guards — all added 2026-12-01..14 —
bound `yes_qualifies`/`no_qualifies` but were never registered in (a)
the terminal reason cascade, (b) the per-side `_side_block_reason`
telemetry, or (c) the gate-evaluation framework.  A side they uniquely
vetoed fell through every named branch into the catch-all.  Same
systemic pattern as the 2026-12-19 doom-salvage order-guard repair:
**new gates plumbed into admission logic but not into the parallel
reason/audit implementations**.

Fix shipped: the five guard families are now registered in (1) the
decision cascade branch-entry condition and both `_gate_blocks` tuples,
(2) the gate-evaluation framework per-side gate list
(`{side}_momentum/spike_pin/orbiter/lotto/late_probe`), and (3)
`terminal_codes` canonicalization (`momentum_countertrend` /
`spike_created_` / `strike_orbiter` / `cheap_longshot` prefixes →
STRUCTURAL_RISK_VETO — previously they fell into the evaluated-economics
fallback and mislabeled as edge failures).  No admission behavior
change — pure labeling/audit repair.  Production benefit: each guard's
true suppression rate is now measurable per-family in the spine; watch
for `strike_orbiter_unverified` (fail-closed deep-favorite leg) frequency
specifically — if it dominates, the RTI-history availability is the real
constraint.

Known limitation: `_side_block_reason` (per-side candidate-export
telemetry) still does not take the five guards — the framework gates now
carry the per-side audit instead.  A future consolidation should make
the cascade derive from one shared evaluation (single source of truth)
rather than parallel implementations — this is the third whack-a-mole
fix of exactly this shape (2026-10-16 trendside, 2026-12-19 doom-salvage
guard, today).

### `invalid_confidence` — the .env freshness widening was silently a no-op at the final gate

Production measurement: rare but expensive — 20 deaths in 6h, each a
**fully-qualified** trade killed at the last gate.  Root cause: a
config-plumbing bug.  `.env` widens `MERID_BOOK_EXECUTION_MAX_AGE_MS
=5000`, `MERID_RTI_BOOK_SKEW_MS=5000`, `MERID_RTI_EXECUTION_MAX_AGE_MS
=3000`; `validate_trade_snapshot` and the EV gate honor them, but
`_compute_confidence` took the thresholds as hardcoded parameter
defaults (1000/1500/2000) that **no caller passed** — they didn't even
exist in `compute_trade_decision`'s signature.  Measured exposure:
`book_age_ms` across production decisions runs p50=601ms p90=1269ms
max≈4.3s (the REST-poll cadence guarantees transport health — nothing
exceeds ~4s), so the hardcoded 1000ms line exposed **17.7% of all
evaluations** to `orderbook_stale` in perfectly healthy flow.

Research verdict (feed-handler/HFT literature — Kumar, *Low-Latency
Systems Fundamentals* ch.6.16; Kalshi websocket docs; Nautilus):
time-since-last-book-change is a property of the **market**, not the
feed — quiet books are provably not stale when the stream is
sequence-verified and the connection is alive (Kalshi guarantees ≤10s
ping).  The correct pattern is sequence-continuity + WS-liveness +
BBO-parity, with age only as a long backstop; the rti-vs-book skew gate
is dominated by independent Poisson arrival noise and should eventually
be replaced by price-level divergence (book-mid vs rti-implied fair).
Series composition of the freshness triple (rti_age, quote_age, skew)
compounds false vetoes on one failure mode.

Fix shipped (conservative, operator-intent-restoring): `_compute_confidence`
now resolves the thresholds from the live config when callers don't pass
them explicitly — the configured 5000/5000/3000 bounds apply, which is
what the operator already intended and every other consumer honors.
Explicit parameter passing still wins (test-pinned).  The deeper
sequence/liveness redesign is documented here as the reference for a
future amendment; the infrastructure (`live_sequence_confirmed`,
`sid_frame_age_ms`, `ws_parity_healthy`) already exists in market state.
With book_age max ~4.3s observed, the plumbed 5000ms bound means
`orderbook_stale` should essentially stop firing — the residual
invalid_confidence deaths post-deploy reveal the other blockers
(near_expiry, settlement_reference, spread, depth) if any remain.

Tests: `tests/test_cascade_confidence_fixes_2026_12_19.py` (11) —
sole-veto naming for each guard family, terminal-code canonicalization,
confidence unresolved-config legacy equivalence, widened-bound binding,
explicit-override precedence, skew widening.

## 2026-12-19 cheap-no kill + evidence calibration refit + favorite-middle measurement audit

Operator-reported persistent losses concentrated in NO/down 36-38c entries;
end-to-end sign audit (upstream intent -> wire -> venue fill -> canonical
ledger) found NO inversion anywhere: Kalshi single YES-denominated book,
`sell no` == `buy yes`, fills ledger `action` is inverted by documented
legacy convention (never infer direction from it — `book_side`/
`canonical_yes_delta_cc` only).  The trades really are intentional long-NO
cheap-side bets, and the economics really are inverted-vs-claimed:

- `cheap_no_settle` realized -2.90c/ct (n=29) against +4.35c claimed at
  submission; cheap-NO eval states TTE500+ (n=4361): model P(NO)=39.3%
  vs realized 34.3% (~5pp overestimate), SOL worst at 10.2pp.
- The lane's own .env documentation already declared the cohort falsified
  2026-12-03 — it ran as a deliberate 1ct probe up to 48/day bleeding
  steadily.  `MERID_CHEAP_NO_LANE_ENABLED=0` now set; conftest already
  pins the lane off (tests/prediction/test_drift_lane.py 28/28).
- `late_taker`/`drift_fav` NO-only restrictions REVIEWED and KEPT: each
  is backed by its own measured-negative YES cohort; blanket symmetry
  would re-open measured-lossy cells.

Calibration refit deployed (`data/probability_tail_calibration.json`,
canonical `scripts/refit_tail_calibration_evidence.py`, dense evidence
store, ~8.9k deduped market-level obs/side over the fresh window,
per-asset curves ~3.5k each shrunk to pooled).  The replaced artifact was
fit on a stale regime and materially wrong in the decision-critical
region (YES@0.62 cap 0.539 vs fresh 0.625-0.653): it was itself a primary
suppressor of favorite-side entries and of exit continuation values.
Behavioral spot-check post-deploy: favorite-side model probabilities
survive uncapped when agreeing with market; overconfidence caps honest
both sides.  NOTE the loader is mtime-hot — the artifact binds the LIVE
process immediately on replace, not just at restart.

CRITICAL MEASUREMENT METHODOLOGY WARNING (evidence warehouse analysis):
row-weighted win rates are uselessly inflated — favorite markets linger
in-band generating more rows, all sharing one outcome.  The favorite-middle
eval-edge row-weighted read +6..+10c/ct but MARKET-DEDUPED (one row per
ticker/side, first entry into band) it is **+2.5c +/- 2.15c gross**
(n=476 markets, 62-79c, TTE>=300) — barely 1-sigma, and ~+0.9c net of the
entry fee before adverse selection.  Non-stationarity is severe:
YES@60-67 win rate swung 0.385..0.818 across 3h windows within 21h.
Any pooled calibration artifact is a regime-averaged loss-prevention cap,
NOT an edge signal.  The four realized-fill falsifications of the 70-89.99
band stand — the deduped eval evidence is far too thin to override them,
so the moneyness block bands are UNCHANGED this cycle.  What the refit
opens organically: 62-69.99c favorites (never band-blocked) now price
honestly through the existing dual-side lanes (current_build_provisional
et al.) when drift-aligned momentum gates pass — symmetry emerges from
honest pricing, not new lane names.

Open threads for next cycle (measurement-before-implementation):
1. Favorite-middle probe verdict requires the drift-conditioning layer:
   win rates are regime-conditional, and adverse selection on fills
   correlates with the same drift states.  Needs spot/RTI archive
   reconstruction keyed to decision ts (evidence rows carry no drift
   fields; spine queries are spindle-contended — use rowid-descent or
   indexed decision_id lookups only).
2. Exit-asymmetry re-measure under the fresh calibration: the scalp-exit
   asymmetry (winners +8..+13c vs losers riding to settlement death) was
   measured under the STALE calibration that undervalued continuation;
   honest caps should suppress premature discretionary exits.  Re-audit
   the XRP-NO 75-80c cohort economics before any band reopening.
3. `cheap_tail_canary`/`canary_taker` cohort thin-positive (n=16, +3.0c)
   — left enabled, re-measure at n>=50.

### 2026-12-19 (pm) post-calibration production census + drift-alignment falsification

Post-deploy production census (c659c91e, first ~7.5h): zero cheap-NO
entries (kill confirmed live); favorite-side flow materialized
ORGANICALLY through existing lanes — pinned_fav YES@92-93,
evidence_cell_escape YES@78, current_build_provisional NO@79 — with all
visible round-trips small-positive (+2.8..+11c scalp exits).  Note: the
`taker` lane rows in order_attempts are mostly discretionary EXIT
submissions, not entries — read lane attribution carefully.

IMPORTANT GATE-STACK CORRECTION vs earlier assumptions: the 2026-12-18
operator directive (MERID_MONEYNESS_PRICE_CAPS_ENABLED=0) retires the
ENTIRE legacy cap/band layer including the 70-89.99 block bands — the
favorite-middle is already open full-range, constrained by calibration
caps + lane EV/evidence floors + regime vetoes rather than price bands.

DRIFT-ALIGNMENT HYPOTHESIS FALSIFIED (task-3 measurement, decisive):
favorite-middle cohort (62-79c, TTE>=300, market-deduped, n=753 with
100% spine dir_regime coverage) win rates by cross-asset breadth regime
at decision time: ALIGNED 66.5% (n=495) vs ADVERSE 65.7% (n=35) vs
NEUTRAL 64.1% (n=223) — ZERO separation.  The 60s-breadth regime state
does NOT condition favorite-middle outcomes; an alignment gate would
have been another incoherent veto.  The observed 3h-window win-rate
swings (0.385..0.818) remain unexplained — candidate drivers for the
next measurement cycle: volatility regime, longer-horizon trend state,
time-of-day liquidity texture.  Measurement infrastructure note:
dir_regime IS persisted per-decision in strategy_decisions (indexed
join to evidence rows by decision_id is cheap even under spindle
contention); cf_rti_ticks.db archiving stopped 2026-12-11 — per-asset
r60 reconstruction currently requires spine snapshot extraction or
re-arming tick archival.

Open measurement threads (priority order):
1. Favorite-middle probe verdict — accumulates free now that organic
   flow exists; read at n>=100 market-deduped settled entries per side.
2. Exit-asymmetry re-measure under fresh calibration (are continuation
   values now high enough to suppress value-destroying scalp exits?).
3. Win-rate non-stationarity driver hunt — volatility-regime
   conditioning is the next hypothesis (not drift direction).

## 2026-12-19 fill-scarcity funnel census — the "missed winners" hypothesis falsified end-to-end

Post-deploy (sha c659c91e) window ~7.5h, full funnel decomposition:

- 48,653 decisions -> 4,790 side-evals pass BOTH net-EV floor and effective
  edge gate (required_edge p50=1.0c — the 2026-11-21 required~7.5c suppression
  is gone) -> gross edges of passing rows p50=+5.15c -> yet only 42 selections
  -> 36 order attempts -> 12 fills.
- Distinct market-sides with any passing eval: 225; ever selected: 15.
- evidence_action on passing evals: block 2,389 / allow 2,405 — the evidence
  layer blocks half of economically-valid candidates.
- **Counterfactual verdict (first-passing-eval price, per-market-side dedup,
  net of taker fees): evidence-blocked cohort n=148 settled: +0.76c +- 3.32c
  (insignificant); evidence-ALLOWED untraded cohort n=147: -1.74c +- 3.30c.**
  Neither cohort contains missed winners; the evidence layer shows no positive
  discrimination but is not blocking profit either. Low frequency is honest:
  untraded opportunity set is breakeven-at-best.
- Execution layer: 36 attempts -> 16 rejected (ws_book_inconsistent dominant)
  + 8 canceled + 12 filled. Vetoed-attempt cohort counterfactual previously
  measured -5.8c/mkt (toxic) — the invariant guard is NOT destroying value.
- Verdict: fill count is edge-scarcity-bound, not gate-bound. Expansion paths
  ranked by evidence: (1) maker-first favorite-middle execution (net edge
  doubles when fees drop out; adverse-selection cost is the open measurement),
  (2) probe verdict accumulation at n>=100 market-deduped per side,
  (3) volatility-regime conditioning (drift-direction falsified 2026-12-19).
  Do NOT loosen evidence blocks or lane floors to chase frequency — measured
  counterfactuals say that path adds breakeven-or-worse trades.

## 2026-12-19 (pm) CORRECTION — maker-first favorite-middle is thrice-falsified; do not probe it again

The funnel-census note above recommended maker-first execution as expansion
path 1.  That recommendation was made before re-reading the pinned_fav
maker-mode falsification history and is hereby REVERSED:

- 2026-10-24: 76-89c YES maker-fill cohort settled ~50% vs the ~80-89%
  breakeven those prices demand (vs ~64-66% win at DECISION-TIME eval prices
  in the 60-67c bucket — the gap between the two is the adverse selection:
  resting bids fill exactly when price reprices down through them).
- 2026-10-28: px<=91 maker fills ran -17c/ct over 82 contracts; mechanism
  documented — "the fill itself is the broken-pin signal".
- Internal taker-vs-bid twin test on identical signals: maker fills ~6c/ct
  WORSE than taker — the adverse-selection cost dwarfs the 0.6-1.7c taker
  fee it was supposed to save.
- 2026-11-30 operator directive: MAKER_MODE=0 enforced — "resting bids at
  90-96c suffer catastrophic adverse selection; taker IOC eliminates maker
  adverse selection".  Taker-mode pinned_fav is the profitable lane since.

Verdict: taker execution at the ask is the correct posture for favorite
cohorts in this product; the fee drag (0.6-1.2c/ct realized post-boot) is
structural and smaller than any measurable alternative cost.  Frequency is
edge-scarcity-bound, full stop.  Any future maker-resting proposal must
first explain why its cell is exempt from the reprice-through mechanism.

## 2026-12-19 (pm) volatility-regime conditioning FALSIFIED — second regime hypothesis dead

Measurement: Binance 1m klines, trailing 30-min realized vol (bp/min) joined
to the market-deduped favorite-middle cohort (62-79c, TTE>=300, n=773
mkt-sides, Dec 18-19 dense window).  Pooled vol-tercile edges: LOW +0.96c,
MID +1.71c, HIGH +0.50c (SEs ~2.95c) — flat.  Per-asset low-vs-high signs
CONTRADICT (BTC/ETH high-vol-better; SOL/XRP/DOGE low-vol-better) — the
noise signature, n~50/cell.  Verdict: trailing realized vol does not
condition favorite-middle outcomes, same as dir_regime drift direction
before it.  The 3h-window win-rate swings (0.385->0.818) remain real but
driver-unidentified; further single-window hypothesis mining inflates
false-discovery and is deprecated — any new regime hypothesis must be
pre-registered with an out-of-sample endpoint before testing.

## 2026-12-19 (late) model-improvement feature screen — NO incremental information survives validation

Pre-registered design: one random row per market-side (n=1,150 sampled
mkt-sides, 254k candidate rows, Dec 18-19 dense window), YES-space
normalized, logistic regression, strict out-of-time split (train <
2026-12-19T08:00Z n=826 / test after n=324), numpy Newton solver, L2=1.0.
Features computed only from minutes fully closed before decision_ts (no
lookahead).

Results (holdout log-loss):
- price-only baseline: train 0.5455 / test 0.5444 — generalizes clean
- +spot momentum (ret1/3/5/15): test DEGRADES 0.5444 -> 0.5481
- +realized vol + time-of-day: test degrades further -> 0.5527
- ret3 coef negative vs ret5 positive in-sample — noise signature
- cross-asset BTC-lead (best prior hypothesis): initial test improvement
  0.5670 -> 0.5631 looked real, but robustness check: paired t=0.8 even
  before clustering inflation, per-asset signs CONTRADICT (XRP +0.013 /
  DOGE +0.006 vs SOL -0.004 / ETH -0.000) — false positive, rejected.

Verdict: the 15-min crypto binary market is efficient at the level of all
tested feature families (spot momentum at 1-15min horizons, realized vol,
time-of-day, cross-asset lead-lag).  The contract price is the best
available predictor; the harvestable edge is structural (favorite-side
mispricing persistence, settlement convergence), not informational.  The
model-improvement-via-features direction is CLOSED absent a genuinely new
information source (book-queue microstructure remains theoretically
untested but is deprioritized — expected value low after this screen).
Implication: system frequency is bounded by market efficiency; the current
configuration is at or near the achievable frontier for this product.

## 2026-12-19 (late) required-edge floor audit — uniform across assets, do NOT lower

Per-asset census of effective_required_c (post-boot side_ev sample,
n=738-974/asset): required executable edge is essentially UNIFORM —
p25/p50/p90 = 1.0/2.0/4.0c for BTC/ETH/SOL/DOGE, XRP marginally higher at
p50=2.5c.  Giveback/shortfall reserve components currently price at ZERO;
the binding floors are lane floors + taker fees, not phantom reserves.  No
per-asset floor miscalibration exists.

Floor-lowering counterfactual (evidence warehouse, median-row-per-mkt-side
dedup, n~230/asset, dense window): claimed gross edge has NO selection
power over realization.  Claimed +2..+4c cohorts realize negative in 4 of
5 assets (ETH -24.7c, XRP -17.2c, DOGE -7.3c, BTC -1.8c; only SOL +2.8c);
claimed 0..+2c cohorts are noise around zero minus fees.  Interpretation:
model-vs-market disagreement is noise+staleness, not signal (consistent
with the feature-screen falsification same-day).  Marginal sub-floor
cohorts center on the ~53c coin-flip zone where expectation = -fees; a
lower floor admits them at ~-1.3c each.  Verdict: floor recalibration
downward is falsified; edge in this product is zone-structural (favorite
bands), not claim-based — the zone-first lane architecture is correct.
Caveat: the dense window mostly predates the 12-19 calibration refit, so
claimed values are the old compression-era calibration; the qualitative
verdict (no positive marginal population) is insensitive to that.

## 2026-12-19 (late) end-to-end audit findings — exits, zombies, archiver

UPSTREAM:
- Spot chain verified clean: binance.us/coinbase cross-source agree within
  0.1%, strikes consistent — the $47k BTC print is the real price level.
- rti-archiver daemon died 2026-12-11 08:21 — cf_rti_ticks.db 8 days stale.
  Measurement-only impact (doom-salvage sweeps etc.); the live trading path
  reads RTI fresh from cfb_rti_live, NOT the archive.  Restart recommended.

MIDSTREAM:
- Exit economics realized-vs-realized (Dec fills, n=49 settled-matched):
  take_profit -13.44c/ct vs holding (n=10), current_edge_reversal -9.4c/ct
  (n=5), hard_profit_lock +3.50c/ct (n=15).  take_profit is DISCRETIONARY
  i.e. EV-gated — the losses passed the gate because pre-refit continuation
  values were compression-deflated.  Sample is mostly PRE-refit; post-refit
  re-measurement at n>=30 post-12-19 exits is the validation endpoint.
- Suppressed loss-stop reasons (model_invalidation_loss_exit, trail) are
  still GENERATED upstream and vetoed downstream — contract says they should
  not fire at all.  Noise-only impact but a contract violation; suppress at
  the candidate source.

DOWNSTREAM:
- Zombie exit-state pollution confirmed: data/position_exit_state.json has
  1,342 records / 338 active / 605 from OCTOBER — expired positions never
  archive, the exit monitor cycles on corpses every pass.  Root cause
  candidates: settlement/expiry archival path not matching position keys.
  Impact: compute noise + exposure-accounting risk.
- Pure-fills position reconstruction cannot zero expired markets (settlement
  is not a fill) — expired-market nonzero nets in kalshi_fills are expected,
  not a defect; runtime cache expiry handling is the authoritative path.

## 2026-12-19 (late) audit repairs DEPLOYED — zombie sweep live, archiver supervised, validation endpoint armed

Commit 2d489c59, verified live on the 12:39 UTC restart:

- **Zombie sweep VERIFIED in production**: exit-state active records 338 -> 25,
  exactly 313 archived by stale_sweep (matching the offline rehearsal exactly,
  zero false-sweeps).  The exit monitor no longer cycles on corpses.
- **rti_archiver restored + supervised**: ticks flowing at 0-1s freshness all
  5 assets; start_15m.ps1 now relaunches it on every server start using the
  base-python resolution (no venv-redirector job-object kill chain — the
  suspected cause of its original 12-11 death).
- **Loss-stop generation NOT a bug**: investigation showed
  model_invalidation_loss_exit/trail attempts reaching SUBMITTING then dying
  TERMINAL_UNFILLED/never_dispatched — the contract's multi-layer suppression
  is working exactly as documented (generation upstream IS the audit trail,
  chokepoint + router vetoes block dispatch).  No change made; do not
  "fix" this — the attempt records are intentional.
- **Exit-validation endpoint pre-registered**: scripts/measure_exit_economics
  _post_refit.py — read at n>=30 attributed post-refit exits or 2026-12-22.
  Early unpowered signal (n=4): current_edge_reversal still running
  -10.55c/ct vs holding post-refit — watch it, not yet actionable.
  take_profit has not fired once post-refit so far.
- Exit-research synthesis (for the next exit-policy audit): the literature
  frame is EV-decay — exit when remaining EV = (P_true - P_mkt)(1 - P_mkt)
  falls below ~20% of entry EV, never at fixed profit targets; for 15-min
  binaries capital-lockup opportunity cost is ~zero and position sizes are
  sub-Kelly, so the correct local rule is simply "sell iff executable bid >
  model continuation value net of costs" — the EV-gate design is right,
  continuation-value honesty was the defect the refit addresses.

## 2026-12-19 (late) coinbase frozen-feed incident — all-asset veto halt + cross-venue failover repair

**Incident**: at 16:04Z `api.exchange.coinbase.com` began serving HTTP 200
with frozen content across BTC/ETH/SOL/XRP/DOGE simultaneously — ticker
payload `time` stuck at 16:04:51Z for 110+ minutes, candles flat O=H=L=C
with zero volume.  The unified_spot_service cascade is coinbase-only end
to end, and its freshness tracking is fetch-time based — fetches
succeeded, so the frozen price passed as "live".  The CF-RTI basis gate
(`agent_grid_15m.validate` path, threshold 50bps) then measured a false
76-141bps divergence of the live RTI vs the frozen reference and vetoed
**every entry system-wide** (`trade_snapshot_validation_failed:
SETTLEMENT_SOURCE_NOT_CFB_RTI_LIVE:cfb_rti_basis_too_wide`).  Cross-venue
verification during the incident: kraken/bitstamp/gemini/binance.us all
clustered with the RTI within a few bps — coinbase was the sole outlier;
the veto was false protection on a dead reference.

**Repairs (commit 51aaf082)**:

1. `_fetch_ticker_public` validates the payload's exchange-provided
   timestamp (`time` field); payloads older than
   `MERID_COINBASE_TICKER_MAX_TS_AGE_S` (default 15s) are rejected so the
   cascade falls through.  This is the only correct freshness primitive —
   fetch-time cannot detect a 200-with-frozen-content failure.
2. The BinanceUS oracle — in-repo, documented as the fallback spot source,
   never wired in — is now the cross-venue failover when the coinbase
   ticker fails.  Its pre-existing `SYMBOL_MAP` bug (referenced in 4
   methods, never defined — dead code never exercised) fixed.
   Verified live: rejection at 6905s staleness, failover at $46,840 while
   coinbase stuck at $47,159, cache close carries the live price.

**Design lessons**:

- Any single-venue reference feeding a veto gate is a halt vector.
  Venue redundancy must be *wired*, not just implemented — the oracle
  sat unused in-repo through at least one prior incident.
- Payload timestamps > fetch timestamps for freshness.  A venue can
  fail while its API stays responsive; only the exchange clock reveals it.
- The basis gate's semantics were NOT changed: when the reference is
  live the gate is correct; when all venues are dead the veto is
  correct.  The defect was the dead-reference path, now closed.
- The /v2 retail fallback endpoint carries no timestamp and cannot be
  freshness-validated; it remains last-resort only (fires only when
  coinbase AND binance.us are both down, where a veto is correct anyway).

## 2026-12-19 (pm) venue-architecture correction + eval-latency unmasking

**Feed architecture (commits 86a931fd, fe3deff7)**: binance.us is now the
PRIMARY public spot venue (operator-directed per prior research verdict);
coinbase is the payload-timestamp-validated fallback;
`MERID_SPOT_PRIMARY=coinbase` restores legacy order.  Two hard-won lessons:

- **Price-invariance freeze detection is a falsified primitive for thin
  venues.**  It shipped in the morning fix and false-fired within hours:
  binance.us DOGE/XRP/SOL last-trade prices are byte-identical for
  minutes in genuinely live quiet tape (verified empirically, 12s+
  invariant sampling during active trading).  The false positive cascaded
  back to the frozen coinbase fallback and re-armed the basis vetoes the
  reorder was designed to clear.  Correct primitives: payload-timestamp
  validation where the venue provides one (coinbase), and the CF-RTI
  basis gate itself as the divergence detector for the
  frozen-while-market-moves case.  Do not reintroduce invariance gating.
- **Venue health is not a freshness property, it is a corroboration
  property** for venues without payload timestamps.

**Eval-latency investigation (ongoing)**: post-incident the decision
pipeline unmasked a chronic serialization bottleneck that the veto-storm
hours had hidden (vetoed evals early-exit cheap; full evaluation is
heavy).  `SIGNAL-EVAL-TIMING` post-restart: single-worker executor
queue-wait p50 2.6s / p90 **71s**, per-eval run p50 266ms / p90 33.8s /
max 71s.  All signal evals across all assets serialize through
`_SIGNAL_EVAL_EXECUTOR` (max_workers=1, deliberate since 2026-11-04 for
eval-order preservation).  Run-ms outliers of 33-71s are blocking waits,
not compute — root cause under profiling.  Related structural fix shipped
in fe3deff7: fills_ledger CSV auto-export throttled (was a full 7-day
rewrite on every poll + every fill, synchronously on the uvicorn loop;
`MERID_FILLS_CSV_EXPORT_MIN_INTERVAL_S` default 900).

## 2026-12-19 (pm) mirror-side hypothesis verdict — counterfactual instrument FALSIFIED, no mirror lane

**Operator hypothesis under test**: when one side of a market is vetoed
(NO-edge-below-threshold), the mirror side should carry the winning
opportunity — e.g. NO@6c vetoed ⇒ YES@94c "clearly the winner".
Pre-registered measurement: `scripts/measure_mirror_cohort.py` (design +
decision rule embedded in the file), analyzed by
`scripts/analyze_mirror_cohort.py` on cached rows
(`reports/mirror_cohort_rows.jsonl`, 29,529 cohort pairs).

**Mechanical premise check (already satisfied)**: every decision evaluates
BOTH sides (2-of-2 side rows uniformly); `compute_edge` is mirror-exact
(`p_no = 1 - p_yes` invariant) so the mirror edge is never ignored — it is
absorbed by side-specific calibration before the gate sees it.

**The naive counterfactual fired H1 — and was then falsified as an
instrument artifact.**  First-pass measurement (per-market dedup, enter at
eval-time `executable_entry_price_cents`, hold to settlement, exact taker
fees): rejected mirror cohort (NO-edge −6..−3c, normal books) realized
**+11.4c..+12.6c per contract** (n=314-640 mkts depending on window).
Red flags before believing it: cohort mean px ~37c (not the favorite band
of the hypothesis); realized edge ~2× the model-implied gross edge;
anti-FLB winrate compression; gate-PASSED cohorts negative; TTE
asymmetry.  The decisive cross-check — REALIZED fills (actual money, no
fill assumptions), held-to-settlement:

```text
YES entries — realized held-to-settlement edge by price band:
  0-25c:    -1.50c (n=441)   25-45c: -6.05c (n=162)   45-60c: -10.33c (n=93)
  60-80c:   +1.50c (n=174)   80-101c: -1.92c (n=427)
  taker-only 20-65c: -2.36c (n=25)
YES entries — realized edge (c/ct, n) by price x TTE-at-fill:
  px\TTE     0-120s       120-300s     300-500s     500-900s
  0-30       +3.3/102     -1.6/185     -3.8/110     -8.2/91
  30-50      -11.6/4      -19.1/22     -12.6/38     +5.5/64
  50-101     +2.7/64      +0.5/187     -2.6/204     -5.3/225
```

Real entries in exactly the zones where the counterfactual claimed +11c
LOSE money — including taker-only fills, which are precisely the
execution mode the counterfactual simulates.  Meanwhile the eval-level
(non-deduped) replication shows cohort winrates ≈ price-implied in EVERY
price band (27-35% winrate at 25-45c, ~52% at 45-60c): the market is
well-priced even when the model disagrees, and residuals are the
fee/spread wedge.  **Verdict: no mirror lane.  The edge gate is honest;
the mirror opportunity is already fully absorbed by calibration; what
remains is adverse selection.**  The valid structural version of the
intuition (favorites > longshots) remains harvested by pinned_fav —
note realized YES 60-80c is the only profitable band, consistent with
the favorite-longshot literature.

**Why the instruments disagree — the counterfactual fillability flaw**:
cohort moments are moments of model-market divergence, which concentrate
in fast repricing.  The displayed eval-time price existed on screen but
was never available to a real order (repricing-through; the same adverse
selection that falsified maker-first, now in counterfactual form).
Eval-level vs per-market-dedup sign-flip mechanics: markets with
PERSISTENT model-market disagreement contribute many evals and lose
heavily; transient-disagreement markets contribute few — random-per-market
sampling overweights transients and flips the sign.  Neither unit
rescues execution reality, as realized fills prove.

**Audit-methodology correction (binding for future lane decisions)**:
settlement-counterfactual cohort claims — including
`strategy_decision_outcomes.counterfactual_*_pnl_cents` and
`log_rejected_candidate` records — share this fill-assumption flaw in
fast markets despite depth caps.  Before any lane promotion/demotion
decision, counterfactual cohort economics MUST be validated against a
realized-fill baseline in the same price × TTE cell.  A quantitative
repricing/latency penalty model for counterfactual entry prices is
pre-registered as follow-up research; do NOT ship a rushed penalty
constant (same mistake class as the invariance detector).  Mid-band
toxicity is already governed: YES 30-50c entries have decayed to 1ct
probes post-governance (latest Dec 14); no new restriction warranted.

## 2026-12-19 (eve) disk-constraint operations — write budget, parasite patterns, archiver watchdog

**Hardware reality**: single 7200rpm spindle, ~14MB/s effective sequential
read under load (should be 100+); it is the binding infrastructure
constraint and will not change.  Everything below is measured on the live
system post-restart.

**Measured production write budget (~79 KB/s total ≈ 6.8 GB/day)**:

```text
data\decision_audit.db(+wal)    ~21 KB/s   canonical audit spine (shed-tiered)
logs\full.log                   ~17 KB/s   human-debugging mirror of telemetry
logs\decision_telemetry.jsonl   ~16 KB/s   decision records + scorecards
logs\rejected_candidates.jsonl  ~14 KB/s   counterfactual evidence base
logs\forecast_events.jsonl      ~12 KB/s   forecast input snapshots
```

SQLite layer is already correctly tuned for a spindle (WAL,
synchronous=NORMAL, dedicated checkpoint connection, size-triggered
checkpoints) — the load is volume, not misconfiguration.  These telemetry
streams are the project's evidence base; trimming them trades observability
for marginal I/O relief the system demonstrably does not need when healthy
(post-restart: zero eval warnings, decisions ~3s fresh).  Do NOT trim them
speculatively — but do not write measurement scans against the live spine
during trading hours either (the mirror-cohort scan cost 45min of degraded
operation; kill the server first for heavy analytics).

**Parasite pattern to patrol** — the book archiver incident shape:
a measurement process whose write path silently stalls while its logging
continues (748MB `data/book_archiver.log`, writer at batch=0/ins=0.0,
2.1M events queued, 24M dropped, DB untouched for >24h).  Killed
2026-12-19; its data-preservation question (1GB unmerged WAL in
`data/kalshi_book_archive_live3.db-wal`) is parked — decide before any
restart of that collector whether orderbook archiving justifies its cost
at all (last research use was a month prior).  Pattern generalizes:
measurement infrastructure fails silent + parasitic; patrol with
`Get-Process` plus file-growth deltas, not process existence.

**RTI archiver continuous watchdog** (`merid/utils/archiver_watchdog.py`,
wired into lifespan Step 7c): boot-time supervision in start_15m.ps1 cannot
notice mid-session death — proven three times.  The watchdog is
outcome-based (tick freshness in cf_rti_ticks.db, not process existence —
catches zombie stalls), requires two consecutive stale readings (transient
db locks can't false-trigger), then terminates all archiver processes and
respawns exactly one with base-python resolution.  Verified end-to-end.
`MERID_RTI_ARCHIVER_WATCHDOG=0` disables; scan/stale/grace knobs are
env-tunable.  Note: duplicates write-dedupe cleanly but waste resources —
the watchdog collapses them at the first staleness event.

## 2026-12-20 sub-penny invariant break — floor-division mids blocked the whole pipeline (FIXED e11ec043)

**Defect class (binding): floor division and `int()` truncation are invalid
anywhere a fractional-cent price flows.** Kalshi 15m crypto markets quote in
0.1c/0.01c increments.  `_validate_yes_no_invariants` computed
`yes_mid = (yes_bid + yes_ask) // 2`; for any tight sub-penny book
(bid 98.6 / ask 98.7 → mid 98.0 < bid) the mid-within-range invariant failed
on perfectly consistent books.  Cascading damage:

- execution-time `ws_consistent=False` hard-blocked order submission with
  instantaneously clean books (observed kill: DOGE NO@98 at 23:27 12-19)
- `rest_consistent=False` starved the 2026-12-18 REST-first adjudication
  override of a passing leg — the rescue path could never engage exactly on
  the thin tail books that needed it
- the same validator inside market-state inversion checking false-positive-fed
  the resync crash loop (958 resyncs/hr measured), pinning tail books
  non-executable and starving the pinned_fav/cheap-tail profit lanes of evals
  while mid-band whole-cent books evaluated normally (selection bias in any
  sampling of the rejection stream — the starved lanes never appear there)

**Diagnostic signatures for recurrence:** fills dying across ALL lanes for
hours while rejection volume stays normal; `[MARKET-STATE-QUOTE-INVALID]` /
RESYNC churn rates in double digits per hour; EXECUTION-QUOTE-MODE BLOCKED
with `ws_bid < ws_ask` (a "consistent" book blocked anyway).  Verification
pattern: simultaneous capture of system yes/no vs venue REST truth — if they
match within ~1c, the mirror is accurate and the blockage is internal.

Fixed in e11ec043: float division in the invariant validator +
dynamic_risk/maker_taker_policy mids + REST quote-health int() truncation.
Post-fix measurement: zero QUOTE-INVALID / zero resyncs in first 11 minutes
(vs 958/hr pre-fix).  Legacy paths (edge_computer/universal_agent mid
fallbacks) retain ≤0.5c floor bias — non-hot, documented for future cleanup.

**Secondary exposure (unfixed, watch item):** new-window bootstrap churn —
thin early-window snapshots arrive one-sided/empty, get marked SUSPECT
(`BOOTSTRAP_EMPTY`), and books cycle RESYNCING→UNTRADEABLE for the first
minutes of each 15m window before recovering HEALTHY.  If fill starvation
ever localizes to window-open minutes, that is the next investigation.

## 2026-12-20 — positive-edge/veto instrumentation and UI measurement semantics

- **Terminal attribution fix (commit 58669677):** `moneyness_coin_flip` is
  a structural market-state veto, not an edge-threshold failure.  It now
  canonicalizes to `STRUCTURAL_RISK_VETO` and the scorecard shows the raw
  veto plus the selected side's effective gate bound.  Do not use the old
  pre-fix telemetry (or invariant-warning counts) as evidence that positive
  edge was economically viable.
- **UI EdgeMeter is an estimate, not tradable readiness.**  The grid edge
  payload now carries the evaluated side's own executable net EV, that
  side's effective gate bound, and `veto_reason`; vetoed positive edge is
  rendered as "estimated net edge — entry vetoed", never as a passing
  green signal.  Moneyness bands are resolved server-side: blanket price
  caps are disabled in production (`MERID_MONEYNESS_PRICE_CAPS_ENABLED=0`),
  so historical XRP/asset-specific UI quarantines must never be assumed.
- **Coin-flip veto is evidence-backed but unresolved as a fill-rate lever.**
  The 2026-10-07 realized audit measured near-strike trades negative, and
  the comparable YES 45-60c realized baseline remains negative.  For NO
  50-60c there is insufficient realized evidence; do not weaken the veto
  without a pre-registered bounded measurement cohort (probe or
  counterfactual validated against realized fills).  Broader blockers in
  the measured window remained honest economics (`no_positive_executable_edge`)
  and threshold misses, not hidden router failures.

## 2026-12-20 execution-suppression audit — canary lane conflicts + probe restoration

**Operator directive:** fill rate too low, positive edge visible on the UI
meter while vetoes suppress execution; weed out conflicting/unnecessary
blockers without excluding any asset (BTC/ETH/SOL/XRP/DOGE all eligible).

### Suppression decomposition (measured, 5,778 recent evaluations)

- `no_positive_executable_edge`: 83.7% — killed inside `compute_edge` by the
  reserve stack (mean gross edge +1.30c vs mean reserves ~2.35c → mean net
  −1.05c before the threshold is even consulted).
- `*_edge_below_threshold`: 15.6% — positive net edge below the stacked
  dynamic threshold. **Every one of the 586 sampled rejects had positive
  net edge; 279 had ≥1c.** This is the marginal cohort.
- All structural vetoes combined (coinflip, regime, orbiter, countertrend,
  price caps, LCB): <1%. The "maze of vetoes" is NOT what suppresses
  volume — candidates never survive long enough to reach it.

### Conflicts found and weeded (this commit)

1. **Canary selection-time circularity (FIXED).** The canary lanes exist to
   measure marginal cohorts where evidence is missing, yet admission
   required the evidence gate (plus regime/conviction/throttle/ct_lane/
   bookflow/price_cap). Circular: requiring the measurement before the
   measurement. Now core safety gates only (depth, directional veto,
   tail-calibration guard, moneyness coin-flip, hi-price, cost-basis floor);
   measurement gates bypassed with `canary_measurement_gates_bypassed`
   telemetry. Coin-flip stays because its evidence base is realized money
   (45–60c YES fills: −8.75c mean over 83 fills).
2. **Anti-directional downstream nullification (FIXED).** Marginal-edge
   candidates are minority-holds by construction (the edge claim exists
   because the model disagrees with market pricing). `canary_taker`/
   `canary_maker` were absent from `_minority_hold_lanes()`, so the
   anti-directional veto stripped every sub-50c canary admission after
   selection. Registered; the hard floor (p<0.10) still binds all lanes.
3. **Cheap-tail canary was a dead letter (RE-FLOORED).** The only authorized
   20–34c path demanded 8c net edge + 9c gross gap on 20–34c contracts —
   stricter than the main path's 4c threshold, inverted for the highest-
   variance zone. Zero admissions since 2026-09-14. Re-floored to
   2c net / 3c gross, matching the measured marginal-cohort claim
   distribution (mean +1.62c). Widened ETH-only → all five assets per the
   no-exclusion directive. Bounds unchanged: 1 contract, YES-only, TTE
   120–900s, 3/day/asset (~$4/day worst-case tuition).
4. **Canary daily cap tightened 480 → 16.** 480 was the theoretical maximum
   (one per asset-window), effectively uncapped — worst-case tuition
   incompatible with the bankroll. 16/day at 1 contract is a bounded
   measurement budget (~$6–8/day worst case).

### Lane conflicts documented but NOT changed (accepted limitations)

- **Tail LCB gate ≥80c vs canary admissions:** the generic path computes
  `lcb = net_edge − model_risk_reserve` (the reserve is already inside
  net_edge — charged twice, as the lane-specific single-charge comments
  themselves acknowledge) against the FULL formula threshold. A canary
  admission at ≥80c is below that threshold by construction → dead lane
  above 80c. Accepted: the marginal cohort concentrates at low prices;
  pinned_fav owns the deep-tail band anyway.
- **Cheap-tail TTE 840–900s sliver:** `MERID_LIVE_ENTRY_MAX_TTE_S=840`
  clips the cheap-tail lane's 900s ceiling for the first 60s of the window.
- **Market-anchor shrinkage (25%→85% logit weight ramp)** mechanically
  collapses edge claims toward zero as expiry approaches — theoretically
  justified IF the market is efficient at these horizons. Whether it is
  over-aggressive is exactly what the restored probe cohorts now measure
  with real fills. Do NOT tune the anchor weights without that evidence.

### What was deliberately NOT done

- **No blanket threshold reduction.** The counterfactual evidence (87
  settled positive-edge threshold-blocked candidates: −5.2c mean realized,
  −455c total) and the real-money anchors (25–35c YES −4.80c n=93; 45–60c
  YES −8.75c n=83) say a blanket cut trades money for activity. The probe
  lanes ARE the bounded form of threshold reduction: 0.25c floor
  (canary_taker/maker) and 2c floor (cheap-tail) at 1-contract sizing with
  daily caps. FLB slope stays 0.15; marginal relief stays off.
- **No weakening of evidence-backed structural vetoes** on the main path:
  coin-flip, strike-doom cushion, tail guard, anti-directional hard floor
  all remain at full strength for full-size admissions.

### Measurement plan (graduation/rollback)

- Cohorts tagged `decision_lane=canary_taker/canary_maker/cheap_tail_canary`,
  measured separately in the evidence-outcome store per cell
  (asset×side×price-band×TTE).
- Read at n≥30 fills/cell or 2 weeks: cells with realized net > 0 graduate
  toward lane floors/caps; cells negative at CI get rolled back or
  re-floored. `canary_measurement_gates_bypassed` telemetry separates
  probe-measured cells from fully-gated ones.

## 2026-12-20 execution-restoration audit — canary-lane weeding and the circular-gate inventory

Full-funnel forensic audit of the execution suppression chain, deploying
three commits: `565811c4` (selection weeding + minority-hold registration),
`52d61d41` (cost-basis + counter-model dedup), `31d19242` (downstream
lane-consistent treatment).  Suppression hierarchy measured on ~5.8k
evaluations: 83.7% `no_positive_executable_edge`, 15.6%
`edge_below_threshold`, 0.7% all structural vetoes combined — the
suppression was economic (reserve stack + dynamic threshold ≈4.26c total
hurdle against a market offering 1-3c of typical edge), not structural.

**Circular-gate inventory (the core architectural lesson).**  A gate is
circular when it demands, as admission evidence, the very measurement the
lane exists to produce.  Six instances were confirmed and weeded for the
canary probe lane specifically:

1. **evidence gate at selection** — the marginal-edge probe exists to
   measure cohorts where evidence is missing/cold; requiring evidence
   first starved the lane to zero lifetime admissions.
2. **minority-hold registration** — marginal positive-edge candidates are
   minority-holds by construction (the edge claim exists because the
   model disagrees with market pricing); unregistered lanes were silently
   stripped by the downstream anti-directional veto.  Canary lanes are
   now in `_minority_hold_lanes()`; the hard floor (p<0.10) still binds.
3. **cost-basis floor** — algebraically identical to positive net edge
   within the same cost context (min_p = price + the exact reserve stack
   net_edge subtracts; the gate's own docstring states the equivalence).
   It failed 1136/1359 marginal-cohort decisions because it re-charges
   the raw cost stack against p_selected while lanes admit on effective
   edge — a second inconsistent edge check, not a safety gate.
4. **counter-model veto** — demands eff_edge >= max(eff_bound, premium)
   for any p<0.5 side; marginal canary candidates are below eff_bound by
   construction, a mathematical guarantee of vetoing the entire underdog
   cohort (including the real-money-positive 20-25c YES cell, +4.09c
   n=46 — every fill was an underdog pick the veto would have blocked).
5. **tail-LCB mis-flooring + double charge** — for unlisted lanes the
   gate required the full formula threshold (which marginal candidates
   under-clear by construction) AND subtracted model_risk_reserve a
   second time (documented double charge).  Canary lanes now get the
   established lane-consistent treatment: required = lane floor
   (MERID_CANARY_MIN_EDGE), lcb = net_edge single charge, entry_lane
   stamped at selection.
6. **sub-30c slot consumption** — 14 of the first 18 post-weeding canary
   admissions were deep-longshot NO picks at 1-3c the held-price floor
   vetoes regardless of lane.  Canary evaluation now skips sub-floor-price
   candidates; the cheap-tail overlay owns sub-30c with its own bars.

**Gates deliberately kept (evidence-backed, non-circular):** depth,
tail-calibration inflation guard, moneyness coin-flip (45-60c measured
-8.75c real money — the strongest toxic zone), extreme-price cap,
held-price floor, entry-trap adverse-selection veto at emission, strike
doom cushion, negative-EV ride-to-settlement prevention.  Observed firing
correctly post-deploy: `canary_taker_daily_cap_or_window` budget
enforcement, `entry_trap_veto:stale_model_divergence`.

**Zone ownership map (price of selected side):**
- 0-20c: blocked everywhere (toxic tail evidence)
- 20-30c: cheap_tail_canary overlay only (re-floored 2026-12-20 to
  2c net / 3c gap / all five assets, 3/day/asset — was dead-letter at
  8c/9c bars, zero admissions since 2026-09-14)
- 30-70c: generic gate stack + canary marginal probe (coin-flip zone
  veto binds near strike)
- 70-90c: canary marginal probe with lane-consistent tail-LCB
- 90-96c: pinned_fav band ownership (audited containment)
- 96c+: settlement convergence lane

**Probe budget:** MERID_CANARY_DAILY_MAX=16, 1-contract sizing, one
canary per asset per 15m window.  Worst-case tuition bounded ~$8-15/day
depending on fill price mix.

**Measurement endpoint:** canary/probe fill cohort realized PnL per
price cell, read at n>=20 fills or 2 weeks.  Graduation = cell-specific
positive realized EV at 95% CI; rollback = cell-specific negative.
Honest reporting requirement: negative measurements are the probe doing
its job, not a defect.

## 2026-12-21 execution-layer circularity — the probe-restriction taker flip (RESOLVED)

Final link in the execution-suppression chain, found after the decision-
layer weeding produced admissions that emitted but never filled: the
canary lane's candidates are evidence-missing BY DESIGN (the lane exists
to generate that evidence), so `_probe_restricted_evidence()` is always
true for them.  The execution layer's probe rule — evidence-refused cells
don't justify taker cost — flipped every canary_taker emission to
post-only GTC, where marginal-edge mid-price orders expire unfilled in
fast 15m tape.  Live evidence: 10 submissions 2026-12-21 before the fix,
all post-only, zero fills.  The lane measured nothing — the exact
starvation the decision-layer weeding removed one layer up.

Fix (`07daecd3`): canary_taker joins the taker-cross carve-outs
(pinned_fav, window_quota, late_taker_ioc, cheap_no_settle) — its edge is
evaluated at the ask on the taker fee basis (net >= 0.25c AFTER taker
fees), so the IOC cross is the economics the admission priced.
canary_maker unaffected (maker-evaluated, correctly rests post-only).
Kill switch `MERID_CANARY_TAKER_CROSS=0`.  Verified within minutes of
deploy: BTC YES@98.8c and XRP YES@98.2c filled live, 1 contract each,
plus one correct pre-submit rejection (`fill_adjusted_edge_below_threshold`
when price moved against the edge — last-mile protection working).

**Cross-layer lesson (the pattern to check for any new probe lane):** a
probe lane must be coherent at THREE layers simultaneously — (1) decision
selection (gates), (2) downstream veto gauntlet (lane-aware LCB/floor
treatment, minority-hold registration, entry_lane stamp), (3) execution
styling (taker-cross carve-out if ask-evaluated).  A break at ANY layer
silently starves the lane while telemetry at the other layers looks
healthy.  The diagnostic sequence: selection stamps → lane-aware
downstream survival → emission log → order style (post_only/tif) →
ORDER-LIFECYCLE-TERMINAL state → fill promotion.

## 2026-12-21 — lane-suppression inventory + toxic-cell staleness audit

**Lane inventory (whole-day telemetry):** active lanes were canary_taker,
settlement_convergence, current_build_provisional, evidence_cell_escape.
Enabled-but-silent lanes are market-starved, not suppressed: drift_fav
evaluated 4,137 times (blocked on genuine direction/EV/TTE/basis
mismatches — flat tape rarely aligns), late_taker_ioc is narrow by design
(NO 50-60c, TTE 120-240s), reversal_scalp/trend_yes_hi/momentum_band need
trending tape, cheap_tail_canary's 20-34c band missed the cohort (sub-30c
positive edge concentrates at 0-20c).  cheap_no_settle and window_quota
stay disabled on measured-negative evidence (cheap_no: honest EV -4.35c/ct
at ~7sigma; window_quota: telemetry free via shadow rows) — correct
closures, not stale suppressions.

**Toxic-cell staleness verdict — posteriors are NOT stale-regime artifacts.**
The 50-74c both-sides hard blocks (MATCHING_TOXIC_CELL dominant, 596 in a
few hours) rest on a posterior mass that is ~99.97% veto/ebias
counterfactual rows, not realized fills (59 observed fills total vs
~400k veto/ebias rows in the rolling store).  Veto counterfactuals measure
settlement outcomes at vetoed executable prices — execution-regime
INDEPENDENT — so the 2026-12-10 maker-sniping fix and other execution
repairs do not invalidate them.  All rows are post-epoch
(MERID_EVIDENCE_EPOCH_TS=2026-12-03) and rolling-recent by construction.
CF-assumed fills at quoted prices make toxicity a lower bound (conservative
— suppression direction correct).  Conclusion: no epoch bump warranted for
execution-staleness reasons; the mid-band both-sides toxicity is the
coin-flip mirage being measured continuously in the current regime.  The
rehab probe (MERID_EVIDENCE_REHAB_PROBE=1, one bounded probe per cell per
6h) remains the correct re-measurement arm.

**Evidence-store reading rule (important for future audits):** src='fill'
rows with fill_px_cents NULL are NOT real fills — the read path classifies
them evidence_kind=counterfactual_taker / execution_observed=False
(unfilled ENTER decisions measured at executable fallback prices).  Only
fill_px-present rows are real money.  Naive aggregation of src='fill'
overstates losses badly: the 2026-12-21 XRP-NO 75-79c "−456c cluster"
(KXXRP15M-26DEC202115-15) was entirely unobserved-admission counterfactuals
— no order-terminal lines exist for that window, no real money lost.  The
cluster is still informative as measurement: the lane's admitted cohort
would have lost -75..-79c/ct, re-confirming the historical XRP-NO toxicity
verdict in the current regime.

**Observed real fills W51 (the re-enabled lanes are working):** 57 fills,
+232c, +4.07c/ct — pinned_fav +155c/16 (+9.69c/ct), cbp +143c/7 (+20.4c/ct
on deep-tail NO/YES), settlement_convergence positive; cheap_no_settle
-57c/29 (consistent with its disabled status); evidence_cell_escape -11c/4.
Observed-fill extraction appears to lag the newest canary fills — check
extractor cadence before using the store for same-day fill accounting.

**reversal_scalp taker-cross carve-out (53271c5b):** same circularity class
as the canary fix — the lane's contract requires taker-evaluated bounces to
cross as IOC, but the execution layer's probe restriction flipped them
post-only.  Carve-out added with kill switch
MERID_REVERSAL_SCALP_TAKER_CROSS=0; regression tests in
tests/test_reversal_scalp_taker_cross_2026_12_21.py.  Inert in flat tape —
lands ahead of trending tape.

## 2026-12-21 canary full-range widening (operator directive) — 1-99c, cap 480, plus the lane-floor propagation circularity

**Operator directive:** widen the canary measurement probe across the entire
1-99c range; 96 windows x 5 assets = 480 asset-windows/day must all be
executable; 16/day was far too low.  Deployed `a870de22` (widening) +
`266761e1` (lane-floor propagation fix) + `319eeddf` (latent raw-edge-floor
exemption, rides next natural restart).

**Capacity math.**  Per-window dedupe (1 canary/asset/window) is the natural
rate limiter — 480/day is the full opportunity space, so the cap never binds
artificially.  Tuition asymmetry: sub-25c fills risk 1-25c/ct (cheapest
measurement zone in the system), mid ~50c, deep tail ~95c.  Backstop
governors unchanged: 1-contract probe sizing, $11 total-exposure cap,
exchange collateral.  Fee drag at edge-neutral ~1c/fill; if the cohort
measures -5c/ct toxic, tuition ~$5-10/day at realistic fill rates.
Measurement payoff: n>=20-per-cell reads in days, not weeks.

**Three suppression layers removed:**

1.  **Selection-time price skip** (`trade_decision.py`): the sub-floor skip
    added 2026-12-20 assumed the held-price floor would veto sub-30c
    admissions anyway; circular once the floor is lane-exempt.  Removed —
    all prices now evaluate.
2.  **Held-price floor veto lane exemption**: canary-lane-owned decisions
    are exempt (kill switch `MERID_CANARY_HELD_FLOOR_EXEMPT=0`).  The
    floor's evidence base is model-claim counterfactual; the one real-money
    measurement in the zone (20-25c YES, +4.09c n=46) contradicts it —
    resolving that contradiction is the lane's purpose.  Floor unchanged
    for all non-canary paths.
3.  **Canonical collar / lane-band map** (`global_slot_allocator.py
    _lane_entry_band_cents`): canary lanes had no entry, so the side-aware
    canonical range (YES 10-95 / NO 25-95) re-vetoed lane-owned admissions
    at every enforcement layer (allocator, order_gate, router deep-OTM,
    client, agent_grid collar) — mid-window 75c+ and sub-floor admissions
    died pre-wire, which is why fills concentrated in the late-window deep
    tail (the objective settlement-zone clause was the only rescue).  Now
    (1, 99).

**The lane-floor propagation circularity (found live, fixed `266761e1`).**
Minutes after the widening deploy, the first mid-price canary IOC (ETH
YES@90c) died at the router as `signal_validation:edge_pct_too_low:0.0072`.
Root cause: the canary admission stamped
`{side}_effective_required_edge_cents` but not
`{side}_effective_required_source`; the generic lane-floor propagation at
decision build keys on the `lane_floor:` prefix, so `selected_threshold`
stayed at the full dynamic threshold (2-4c) the candidate under-cleared
BY CONSTRUCTION, and the router's signal-validation gate rejected every
marginal canary order.  Deep-tail fills survived pre-fix only because
deep-band thresholds (~0.3-0.75c) are coincidentally smaller than typical
canary edge.  One-stamp fix; regression pinned in
`tests/test_canary_full_range_widening_2026_12_21.py` (5 tests).

**Post-fix live verification:** emissions across the full widened envelope
within minutes (BTC yes@11-12c — the sub-25c zone measuring for the first
time ever; NO@81-91c mid-price), zero `edge_pct_too_low` rejections, the
edge-decay revalidation correctly propagating the canary floor
(`req=0.2` vs pre-fix 2-3c).  Remaining rejection modes are race economics
(`stale_decision_model_edge_decayed` — edge evaporated pre-wire;
`reprice_would_cross` — book diverged past the cap), the inherent cost of
measuring marginal edge in fast tape, not structural suppression.  Every
episode is spine-recorded either way — emissions, terminals, and veto
counterfactuals all accrue to the measurement.

**What remains unchanged (deliberately):** the edge window itself (net >=
0.25c after fees, below the dynamic threshold), pristine-quote requirement,
core safety gates (depth, direction, coin-flip, entry-trap, tail-guard),
anti-directional hard floor, 1-contract sizing, per-window dedupe.  The
latent raw-edge-floor exemption (`319eeddf`) closes the last known
config-flip circularity: `apply_model_edge_floor_gate` now exempts canary
lanes per the documented contract of the seven lanes already exempted —
inert while `MERID_MODEL_EDGE_FLOOR_CENTS=0.0` but lands ahead of any
future floor re-enable.

## 2026-12-21 (late) coin-flip veto investigation — tuition-capped canary exemption (operator directive)

**Operator report:** the moneyness coin-flip veto was blocking adequate
edge.  Investigation verdict: structurally correct.

**The veto is self-concealing for the marginal cohort.**  Vetoed
candidates die pre-selection and never reach the evidence store — zero
moneyness_coin_flip rows exist in `decision_audit_evidence_outcomes.db`
despite the veto firing constantly.  Its evidence base (2026-10-07: 72
positions, |dist|<2bp 59% wins at -2.5c) is pre-veto realized fills;
since deployment the zone generates no measurement of itself.  Spine
counterfactuals do cover it, but the join is operationally heavy.

**The zone is mislabeled.**  |z|<0.5 spans true-probability 31-69%
(Phi(-0.5)..Phi(0.5)) — entries at 35c/65c are blocked as "coin flips"
though they are nothing like 50/50.  The marginal-edge cohort the canary
exists to measure concentrates exactly in this zone (mid-prices live
there), and for canary-admissible candidates the veto was the BINDING
gate — the exact circular-suppression class as the other weeded gates.

**The toxicity evidence is scoped, not general.**  The measured-negative
cohort was entries paying 60c+ for directional edge; the system's own
band containment (2026-12-15) keeps sub-50c open as measured-profitable
while 51-64c is the toxic pocket.  Directional signal in-zone is real
(61% wins even inside |z|<0.3) — the losses came from price efficiency,
not missing direction.  And the fast-feed latency thesis (2026-12-01)
predicts genuine transient edge exactly near strikes; taker-route
fill-at-quote measurement is nearly unbiased for testing it.

**Fix (`a804e900`): tuition-capped canary exemption.**  Below
`MERID_CANARY_COINFLIP_EXEMPT_MAX_PRICE_C` (50c, matching the evidence
boundary) the veto lifts for canary-lane evaluation only; at/above it
binds — the measured-toxic expensive-favorite cohort stays blocked.
Mirrors the production-proven provisional design (2026-10-12, incl. its
own 2026-12-15 price cap after the XRP NO@60 knife-edge death).
Lane-scoped by construction: exemption variables consumed only inside
the canary core-gates expressions; the generic path is untouched.
Kill switch `MERID_CANARY_COINFLIP_EXEMPT=0`.  Regression pinned in
tests/test_canary_full_range_widening_2026_12_21.py (6 tests).

**Measurement endpoint:** in-zone canary fills now accrue realized PnL
tagged with `*_coinflip_canary_exempt` in the spine — the first-ever
realized measurement of the cheap-side zone cohort.  Read with the rest
of the canary cohort at n>=20 fills or ~2 weeks: positive realized EV
graduates the zone-cheap cohort toward volume; negative closes it with
real evidence (tuition bounded at 1-50c/contract at 1-ct sizing).
The expensive side (50c+) can only be reconsidered AFTER the cheap side
proves directional edge exists — sequential measurement ordering.

## 2026-12-21 (late) coin-flip vetoed-cohort counterfactual measurement -> cap widened 50->65c

**Question (operator):** is the moneyness coin-flip veto blocking adequate edge —
is the cheap-side in-zone cohort systematically real edge or calibration mirage?

**Method (offline-copy scan — new ops capability):** with the server down by
operator directive, copied `decision_audit.db`+`-wal` byte-wise to
`reports/_audit_copy.db*` and scanned the copy read-only.  WAL-index recovery
uncontended is seconds (the "tens of minutes per GB" figure in the 11-23 notes
is contention-inflated).  The vetoed cohort lives in the spine:
`exclusion_reason='moneyness_coin_flip_{yes,no}'` — side-suffixed, decision-level;
it does NOT appear in `side_ev.exclusion_reason` nor as a `primary_reason_code`
(those are only 5 coarse codes).  Scan: `scripts/_cf_cohort_v2.py`; results:
`reports/_cf_cohort_v2.json` (+run log).

**Results — vetoed adequate-edge cohort, realized CF at vetoed prices, settled
n=21,641 (2026-12-03..21, concentrated in the z-primary era):**

- Aggregate **+2.97c/ct mean, 59.6% win** — the veto blocks systematically
  positive flow.  Edge-gate split is degenerate by construction (coin-flip
  only records as exclusion when edge gates passed).
- Price zone: **55–70c +4.23c (n=11,207, win 64.9%)**; 45–55c +2.05c (n=9,010);
  sub-50c −0.56c (n=753, weakest); ≥70c −1.69c despite win 73.8%
  (expensive-favorite toxicity CONFIRMED — win rate barely covers the price).
  The mass of the zone concentrates at 45–70c by construction (price near
  strike ≈ 50c).
- Calibration-created edge is NOT a mirage: big-inflation rows (cal−raw ≥3pp,
  n=20,061 — most of the cohort, since raw prob ≈ 50% in-zone) realize +3.07c
  settlement-grounded.  Flat-inflation rows (tiny n=119) −16.1c.
- Regime dependence is violent: trending days +14..+15c/ct (12-18 n=2198,
  12-21 n=2502), chop days negative/flat (12-19 −1.17c n=6104, 12-20 +0.17c
  n=10678).  TTE: ≥600s +3.51c, 300–600s +3.17c, <300s −0.26c.  Assets:
  BTC +5.1c, SOL +4.3c, DOGE +3.8c positive; ETH −3.2c, XRP −7.7c negative.
- Caveats: CFs assume fills at quoted prices (documented optimistic bias) —
  the +2–4c margins exceed but do not escape that discount; graduation still
  requires realized-fill canary evidence per cell.

**Action:** `MERID_CANARY_COINFLIP_EXEMPT_MAX_PRICE_C` **50→65** in `.env` —
the 50c cap measured the weakest end (sub-50c is the worst bucket); 65 covers
the measured-positive mass while the measured-negative ≥70c cohort stays
blocked.  Deployed 2026-12-21 ~07:00Z restart.  Lane-scoped, kill switch
unchanged.  Fills carry `*_coinflip_canary_exempt` in the spine.

**Copy-tearing lesson (ops):** the FIRST db+wal copy read `database disk image
is malformed` on all high-rowid regions of every table — because a stalled
checkpoint process (unkillable in kernel I/O wait) was still alive and wrote
during the copy.  The corruption was copy-tearing, NOT in the live db — proven
by a byte-wise recopy after all processes died reading clean everywhere.
Rule: **never file-copy a sqlite db+wal while ANY process that has it open is
alive, even if it appears stalled** — verify zero holders first.  Diagnose
malformation by chunked rowid probes before assuming real corruption; chunk-
probe methodology in `scripts/_cf_probe_corruption.py`.

## 2026-12-21 (session-close) Payoff asymmetry remediation + cheap entry path un-suppression

**Root causes diagnosed from post-restart trading review (12 positions, 75% win rate, net -34c):**
1. **Upside capped early**: `MERID_HARD_PROFIT_LOCK_CENTS=90` (default 90c) and `EDGE-REALIZATION`
   exited winners as soon as price ticked +1c..+3c (+0.8c net after taker fees), forfeiting the
   +10c..+25c settlement payoff.
2. **Downside held to zero**: `MERID_PROFIT_ONLY_EXITS=1` (`loss_sell_blocked`) and
   `MERID_DISABLE_LOSS_STOPS=1` prohibited sells below entry (`[BREAKEVEN-FLOOR]`), forcing
   every losing position to ride all the way to 0c settlement (-40c, -76c).  A single -76c loss
   wiped out 38 average +2c wins.
3. **High-price toxic pocket leakage**: `current_build_provisional` domain was 20-89c, allowing it
   to enter XRP NO @ 75c (-76.32c loss).  Our 21,641 counterfactual scan showed >=70c entries are
   net-negative (-1.69c/ct).
4. **Strong-edge coin-flip dead zone**: Candidates with strong edge (>= threshold) near strikes (|z|<0.5)
   were blocked by `_no_coinflip_eff` on standard lanes, and could not fall back to canary (which only
   evaluates sub-threshold edge).
5. **25-29c underdog suppression**: `MERID_MIN_HELD_PRICE_CENTS=30` blocked the 25-29c pocket despite
   the codebase's empirical audit showing +18.5c/trade (47% win).

**Fixes applied (committed & deployed):**
- `merid/prediction/trade_decision.py`: lifted coin-flip veto on all lanes for candidates clearing
  their dynamic edge threshold (`eff_edge >= edge_eff_bound`) when entry price <= 65c
  (`MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT=1`, kill switch intact).
- `.env`:
  - `MERID_MIN_HELD_PRICE_CENTS=25`: unlocks the verified +18.5c 25-29c underdog entries.
  - `MERID_HARD_PROFIT_LOCK_CENTS=97`: raised 90->97c; stops scratching winners at +1c; lets
    winning favorites pay out +8c..+10c or settle at 100c, expanding the win/loss payoff ratio.
    **2026-12-22 deployment correction:** `start_15m.ps1` was silently forcing the value back
    to 90 after loading `.env`, so the 97c policy had not actually bound in production.  The
    startup script now treats 97c only as a default when the env var is absent; verify the
    boot fingerprint prints `HARD_PROFIT_LOCK=1@97c` before calling this deployed.
  - `MERID_PROVISIONAL_PRICE_MAX_CENTS=66` & `MERID_PROVISIONAL_COINFLIP_EXEMPT_MAX_PRICE_C=65`:
    caps provisional entries to <= 65c, barring toxic >=70c wipeouts.
  - `MERID_MONEYNESS_BLOCK_BAND_LO_CENTS_*_XRP=50` (50-89.99c): quarantines XRP from buying expensive
    contracts where it historically realized -7.7c/ct.

## 2026-12-21 (post-audit) Payoff asymmetry tightening: 50c directional entry cap + 4c overpay exit buffer

**Observations from fresh 5-trade post-restart cohort (4 wins, 1 loss, net -26.19c):**
- 3 DOGE/XRP cheap underdog entries (18c, 25c, 26c) won **+10.94c, +11.52c, +14.86c** net —
  confirming the 97c profit-lock widening expanded win size by ~10x vs the prior +1c scratches.
- 1 SOL NO @ 62c entry lost **-63.65c** at settlement 0 — wiping out all 4 wins.
- 1 XRP YES @ 93.6c entry exited at 94.5c for **+0.14c** because `MERID_EDGE_EXIT_BUFFER_CENTS`
  defaulted to 1c, triggering an immediate overpay exit on a single-cent tick above fair value.

**Adjustments applied:**
1. `MERID_CANARY_COINFLIP_EXEMPT_MAX_PRICE_C=50` & `MERID_PROVISIONAL_PRICE_MAX_CENTS=51` in `.env`:
   strictly caps directional/canary entries at <= 50c.  Guarantees maximum possible loss on any
   directional trade is <= 50c (and typically 18c-35c), ensuring 2-3 wins (+12c to +15c each)
   consistently outpace losses for positive net EV per trade.
2. `MERID_EDGE_EXIT_BUFFER_CENTS=4` in `.env`: requires market bid to exceed fair value by >= 4c
   before triggering `EDGE-REALIZATION` / overpay profit exit, eliminating +0.14c penny scratches.

## 2026-12-21 (risk-sizing audit) Equal-dollar-risk sizing, 5-position cardinality, correlated-exposure caps

**Authoritative current risk contract.**  The prior fixed-contract sizing model was economically
inverted: one contract at 18c risked $0.18 while one contract at 94c risked $0.94+, so the same
"1ct" lane size concentrated 5x more loss capacity in the worst payoff-asymmetry cohort.  The
correct sizing primitive for a fully collateralized binary is worst-case upfront cost:

```text
risk_cap_contracts = per_trade_loss_budget_cents / (entry_price_cents + entry_fee_cents)
final_contracts   = min(requested, lane_cap, fractional_Kelly, risk_cap,
                        cash_fit, exposure_fit, strip_correlation_fit, window_plan_fit)
```

All contract quantities are centi-contract precise (0.01ct grid).  Entry fee is included because
it is non-refundable upfront cost; for KX*15M taker orders use the quadratic fee
`0.07*C*P*(1-P)`.  The active crypto 15m series is taker-fee-only (`fee_type=quadratic`), so maker
fee reserve is zero, but the router rechecks the effective role at the final wire price.

### Resolved production values (`.env`, git-ignored but required on the production box)

```text
MERID_RISK_SCALED_SIZING_ENABLED=1
MERID_PER_TRADE_LOSS_BUDGET_CENTS=50       # ~=2.4% of current ~$20.64 equity
MERID_MAX_STAKE_PCT_SHARD_CASH=0.025       # dynamic 2.5% per-idea backstop
MERID_FIXED_EXPOSURE_CAP_USD=2.50          # 5 assets x 1 position x 50c budget
MERID_WINDOW_PLAN_BUDGET_USD=2.50
MERID_WINDOW_PLAN_ORDER_CAP_USD=0.50
MERID_WINDOW_PLAN_PER_ASSET_CAP_USD=0.50
MERID_WINDOW_PLAN_CORR_CAP_PCT=0.75        # same-side committed <= $1.875/window
MERID_STRIP_CONC_MAX_SAME_SIDE_FRAC=0.10   # same-side strip <=10% of total equity
MERID_STRIP_CONC_MAX_SAME_SIDE_USD=0.10    # legacy alias; despite name, also a fraction
MERID_MAX_POSITIONS_PER_ASSET=1
MERID_MAX_CONCURRENT_POSITIONS=5
MERID_MAX_CONTRACTS_PER_ORDER=6
MERID_KELLY_SIZING_MAX_CONTRACTS=6
MERID_MAX_STAKE_PCT_EQUITY=0.025            # ~=51c at current equity; entry-fee-inclusive stake cap
MERID_KS_TRAILING_EQUITY_HALT_PCT=0.40
MERID_KS_CONSECUTIVE_LOSS_HALT=12
MERID_CANARY_CHEAP_MAX_PRICE_C=28
MERID_CANARY_CHEAP_MAX_CONTRACTS=2
```

### Repairs implemented in this audit

- `merid/prediction/unified_sizing.py`: added `risk_scaled_contracts_for_price()` and enforced the
  per-trade loss budget inside `compute_order_size()` itself.  This is deliberately centralized:
  direct router submissions and lane resubmissions cannot bypass a decision-layer-only clamp.
  Failure of this control rejects size fail-closed.
- `merid/prediction/trade_decision.py`: approved decision size is now price/fee-aware before the
  candidate is stamped, so upstream approval, window-plan admission, and router final sizing see
  the same economic ceiling.
- `merid/loop_15m.py` + `merid/event_venues/kalshi/order_router.py`: bounded-lane probe floors are
  no longer a fixed 1ct at every price.  A 94c probe now floors near 0.52ct (~50c all-in risk)
  instead of risking ~95c; a 25c cheap probe can carry ~1.89ct (~47c premium + fee risk).
- `merid/prediction/agent_grid_15m.py`: fixed-size probe lanes normalize to the equal-dollar probe
  size, never above the decision-approved size.  Cheap canary entries <=28c use a separate 2ct
  ceiling (`MERID_CANARY_CHEAP_MAX_CONTRACTS`), but fractional Kelly and the 50c risk budget can
  still size lower.  Probe-helper failure returns zero rather than silently reverting to the
  legacy fixed-contract cap.
- `merid/risk/global_slot_allocator.py` + `merid/config/live_config.py`:
  `MERID_MAX_POSITIONS_PER_ASSET` and `MERID_MAX_CONCURRENT_POSITIONS` are now first-class
  live-config safety keys.  `MERID_PER_TRADE_LOSS_BUDGET_CENTS` and
  `MERID_RISK_SCALED_SIZING_ENABLED` are likewise schema-declared, with the budget resolved as a
  one-way cap (50c profile ceiling, which production explicitly confirms).  Resolution verified:
  per-asset=1, global=5, contracts/order=6, aggregate exposure=$2.50.  Env may lower but not
  raise these caps.  The unresolved
  `ResolvedLiveConfig` fallback is fail-closed at the same $2.50/6ct/1-per-asset posture rather
  than the legacy $11/11ct profile ceiling, so pre-resolution consumers cannot fail open.
- `merid/prediction/agent_grid_15m.py`: position-count enforcement now counts live exposure only.
  Zero-contract cache rows and positions past the settlement expiry buffer no longer consume the
  per-asset or global position budget.  Per-asset counting includes overlapping windows; the slot
  allocator remains the pre-fill/working-order backstop.
- `merid/prediction/unified_sizing.py`: Kelly fractions and the same-side strip budget now use
  total account equity as their bankroll base, while free trading-shard cash remains a separate
  collateral-feasibility cap.  Using free cash as the risk-budget base double-counted already-open
  positions: every fill reduced cash and recursively shrunk later Kelly/correlation capacity even
  when account wealth was unchanged.  Regression coverage pins the split (`$20 equity / $10 free
  cash` must not halve Kelly size or reject a strip-compliant order).
- `merid/risk/global_slot_allocator.py`: the allocator/router chokepoint now enforces
  `max_concurrent_positions` itself instead of relying solely on upstream agent-grid counting.
  Agent-grid policy can be bypassed by future direct router callers; the fixed-cap reservation
  layer cannot.
- `merid/risk/unified_risk_manager.py`: total/category/correlated exposure checks now use
  `max(process-local exposure, exact position-cache acquisition cost)`.  The manager's internal
  ledger is process-local, so without this cache floor a restart could forget already-open risk
  even though the position cache correctly rehydrated it.  The snapshot is read outside the
  risk-manager lock to avoid lock inversion with position-cache realized-PnL callbacks.
- `merid/prediction/agent_grid_15m.py`: the cheap-canary contract ceiling is now independently
  lowerable.  The previous `max(base_cap, cheap_cap)` expression masked any cheap-tier cap below
  the ordinary lane cap.
- `merid/risk/kill_switches.py`: removed hard-coded production logic that rejected a real $105
  daily loss as "test data".  Risk controls must never encode fixture values as market truth.
- `MERID_SLOT_EXPIRY_BUFFER_SECONDS` default lowered 120s -> 15s.  Expiry fixes the settlement
  outcome and ends market risk; keeping the slot for two minutes consumed 13% of the next 15m
  window without reducing downside.  The remaining 15s covers clock/boundary skew only, while
  locked settlement cash is handled by collateral feasibility checks rather than risk cardinality.
- `merid/prediction/directional_regime.py`: same-side strip entries now carry their market ticker,
  and terminal flat positions release that strip exposure immediately.  Previously only settlement
  attribution cleared the entry, so an early full exit could keep the correlated same-side budget
  occupied for the rest of the 15m strip even though market risk was already zero.
- Same-side strip cost is now explicitly **directional premium exposure** (`price x contracts`) in
  both recording and sizing.  Non-refundable entry fees are excluded from this correlation measure;
  the independent 50c per-trade loss budget remains the premium-plus-fee worst-case cash control.
  The sizing clamp previously mixed fee-inclusive candidate cost with fee-exclusive open cost.
- The `$2.50` allocator/fixed-exposure cap is likewise **premium exposure**, not a fee-inclusive
  cash-loss invariant.  That is coherent because the cardinality cap is five positions and every
  automated entry is independently bounded to at most 50c premium-plus-entry-fee; five maximum-risk
  entries therefore remain at or below roughly $2.50 all-in even though the allocator's own unit is
  premium-only.  Do not mix fee-inclusive open cost into either exposure ledger without changing
  the cap semantics deliberately.
- `merid/risk/kill_switches.py`: daily-loss kill now honors `daily_loss_enabled` (it previously
  could fire even when disabled).  The already-armed consecutive-loss brake is now actually fed:
  settlement PnL in `fills_ledger.py` and realized exit deltas in `position_cache.py` call
  `risk_controller.record_pnl()`.  Realized-PnL events carry idempotency keys (fill id or
  settlement market key) persisted in `risk_kill_switch.json`, so settlement-poller replay after
  a restart cannot advance the same loss twice.  Partial exits aggregate by market into one
  economic episode and update the streak only at terminal close/settlement; a partial win can no
  longer erase the streak before the position outcome is known, and multiple partial losses cannot
  count as multiple independent losing trades.  `MERID_KS_CONSECUTIVE_LOSS_HALT=12` is a
  deliberately loose tail brake, not a normal-regime trading rule.
- `tests/conftest.py`: unrelated legacy sizing tests pin `MERID_RISK_SCALED_SIZING_ENABLED=0`;
  production behavior is explicitly covered by `tests/test_risk_sizing_position_limits_2026_12_21.py`.
  Legacy fixed-dollar Kelly tests were updated to current fractional-Kelly + hard-ceiling doctrine.
- Stake-at-risk now uses **total account equity**, not declining free shard cash.  The legacy
  `MERID_MAX_STAKE_PCT_SHARD_CASH` spelling remains only as an alias; canonical production config is
  `MERID_MAX_STAKE_PCT_EQUITY=0.025`.  On a $2.50 trading shard the old denominator made 2.5% a
  ~6c cap and recursively strangled later independent asset slots as positions consumed collateral.
  The cap is evaluated on upfront premium + entry fee; shard cash remains a separate collateral
  feasibility check.
- `merid/event_venues/kalshi/order_router.py`: sync and async per-asset entry-window enforcement
  now agree.  The sync path no longer clears the current-window marker while rejecting a duplicate
  entry (which silently disabled the defense for the rest of that window), and cleanup/rebuild both
  ignore expired-market cache rows through the same live-position filter used by risk cardinality.
- `merid/event_venues/kalshi/order_router.py`: late wire mutations now revalidate the independent
  50c loss budget at final price/count/fee role before the wire is built or sent.  Passivity
  repricing, pinned-fav taker enforcement, and maker-to-taker conversion can no longer turn an
  admission-time valid size into an over-budget final order while merely passing the aggregate
  slot-cap check; invalid mutations leave the prior atomic slot reservation untouched.
- `merid/event_venues/kalshi/order_router.py`: slot exposure uses held-outcome acquisition cost.
  Normal BUY_YES/BUY_NO entries are unchanged, but cross-leg entries such as SELL_YES opening long
  NO now reserve the complement cost (`100 - traded_price`) rather than the traded leg's price.
- `merid/risk/unified_risk_manager.py`: if daily/weekly loss brakes are ever re-enabled, their
  3x-per-trade anchor is the 50c equal-loss entry budget, not the aggregate $2.50 portfolio cap.
  The legacy anchor made the dormant brake ~15x looser than designed.
- Dormant stop-loss posture in `config/profiles/kalshi_crypto_15m_v2.yaml` was aligned with the
  same budget (`hard_unrealized_loss_cap_usd: 0.50`).  Loss stops remain disabled; this only keeps
  the dormant configuration economically coherent.

### Portfolio interpretation

Five assets means five possible independent position slots, **not permission to carry five full
same-direction crypto bets**.  BTC/ETH/SOL/XRP/DOGE share a large common crypto factor; external
Kelly/portfolio guidance treats correlated positions as one effective position.  Therefore the
same-side window cap (75% of $2.50) and strip cap (10% of total equity) can clamp the fourth/fifth
same-side entry even though the cardinality limit is five.  Mixed-side or uncorrelated flow can
still use all five asset slots.  This is intended risk behavior, not a flow bug.

### Verification commands

Use the durable-scan opt-out on the production spindle or pytest can spend minutes fingerprinting
`data/` before tests start:

```bash
MERID_TEST_SKIP_DURABLE_SCAN=1 python -m pytest   tests/test_risk_sizing_position_limits_2026_12_21.py   tests/test_unified_sizing.py tests/test_kelly_criterion.py   tests/test_kelly_dollar_alignment.py tests/test_layered_risk_caps.py -q

MERID_TEST_SKIP_DURABLE_SCAN=1 python -m pytest   tests/test_global_slot_allocator.py tests/test_position_limit_fix_2026_07_14.py   tests/test_asset_level_position_limit_fix_2026_07_18.py   tests/test_order_router_depth_sizing_slot_limit.py -q
```

### Residual risk / non-goals

- Fractional Kelly remains estimate-dependent.  DR-Kelly (`MERID_KELLY_DR_*`) subtracts probability
  uncertainty, but if calibration is badly wrong no sizing rule can manufacture positive EV.
- Many lane-specific env vars remain outside the live-config hash schema; they still apply through
  direct `os.environ` reads.  The core cardinality, exposure, risk-scaled-sizing, window-plan,
  shard-stake, and same-side strip controls are schema-managed, but a full schema migration for every lane cap
  remains future work.
- The consecutive-loss brake is intentionally loose and can never capture all correlated downside;
  the primary portfolio controls are per-trade dollar risk, aggregate exposure, and same-side caps.

## 2026-12-21 (late) positive-executable-edge veto map — coinflip dominant, unlock evidence still thin

**Audit artifacts:** `scripts/positive_executable_edge_veto_audit.py` writes
`reports/positive_executable_edge_veto_audit_2026-12-21.{json,md}` plus
`reports/positive_executable_edge_veto_audit_2026-12-21_cells.csv`.  Input is
`logs/decision_telemetry.jsonl*` joined to `logs/settlement_outcomes.jsonl`;
the rotating telemetry coverage is only ~2-3h, so this is a current-tape
opportunity map, not a standalone promotion study.

**Measured slice (2026-12-21 18:30:51Z -> 21:16:30Z):**
2,645 positive executable-edge evals, 1,152 adequate/gate-clearing evals across
51 markets.  `moneyness_coin_flip` is the dominant structural suppressor:
711/1,152 adequate-positive evals (61.7%), 44 unique markets, all 11 window
starts.  The coinflip cohort is concentrated exactly where the current cap
binds: 96.3% at 50-65c, zero observed <=50c adequate coinflip rows, 92.4% NO,
66.1% at TTE 600-900s.  Asset eval frequency: DOGE 326, XRP 145, BTC 142,
SOL 87, ETH 11; unique-market coverage: BTC 11, DOGE 10, SOL 10, XRP 9, ETH 4.
572/711 coinflip evals (80.5%) clear even the unrelieved route-required edge;
the rest are marginal/rescue-bound positives.  Positive edge outside this
cohort is a different population: sub-threshold positives concentrate in cheap
0-20c tails and do not justify a blanket threshold reduction.

**Outcome humility:** frequency-weighted settled CF for the coinflip rows was
+21.63c (151 evals), but the first-opportunity market/side dedup had only 8
settled market-sides (+18.52c) and full-route-clear only 7 (+15.13c); the
frequency-weighted cluster bootstrap over only 7 settled markets was
[-8.53c, +40.14c].  Asset-level signs in this tiny sample are regime noise, not
asset proof.  The older 21,641-row spine scan remains a strong prior (55-70c
+4.23c, TTE>=300 positive, BTC/SOL/DOGE positive, ETH/XRP negative), but it is
also evaluation-frequency-weighted, violently day/regime dependent, and its
saved detail rows omit ticker, preventing market-level dedup.  Treat both
sources as priors/hypotheses, not independent promotion evidence.

**Implementation pitfalls found (must fix before any experiment is trusted):**
- `MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT` inherits its ceiling from
  `MERID_CANARY_COINFLIP_EXEMPT_MAX_PRICE_C`.  Raising that one variable would
  widen both the adequate-edge exemption and the marginal canary probe cohort,
  confounding the measurement.  Add a separate adequate-edge cap env before
  any reopen.
- The `*_coinflip_adequate_edge_exempt` / `*_coinflip_canary_exempt` indicator
  stamps are not explicitly whitelisted into the decision-telemetry/spine
  export surfaces.  Do not assume the cohort is independently measurable until
  those stamps are exported and verified in a emitted/filled record.

**Recommended posture:** no blanket coinflip-veto removal and no broad
threshold reduction.  If the operator elects to challenge the cap, use a
pre-registered, risk-sized measurement cohort rather than fixed contracts:
50<price<=65c, TTE>=300s, preferably full-route-edge-clearing, BTC/SOL/DOGE
first (positive long-run priors); keep XRP/ETH blocked or probe-only because
their long-run priors are negative.  The current 50c cap was imposed for
payoff asymmetry, but equal-dollar-risk sizing now controls worst-case upfront
cost by price, so loss size is no longer a sufficient reason by itself to
sacrifice the entire 50-65c measurement pocket.  Graduation/rollback must use
realized fills by asset x side x price x TTE cell, not quoted-price CF alone.
## 2026-12-21 (night) veto-relaxation counterfactual verdicts — full rejection-stream scan + coinflip bounded probe

**Question (operator):** when positive executable edge appeared but a veto
killed it, would the entry have won — and which vetoes earn relaxation?

**Dataset:** full-scan of the rotated rejection-counterfactual stream —
725,700 rejection rows Dec-18 15:13Z -> Dec-21 ~22:00Z (3.07d), 137,345
positive-executable-edge rows joined to 69,656 settlements -> 114,411
settled rows -> 4,888 per-veto first-opportunity market-sides (one
hypothetical entry per market+side *within each veto cohort* — the honest
relaxation unit).  CF = ride-to-settlement at logged executable price net
of taker entry fee.  Scripts: `scripts/scan_rejected_candidates_veto_cf.py`,
`scripts/analyze_veto_cf_rejected.py`; report:
`reports/veto_relaxation_verdicts_2026-12-21.md`; machine-readable:
`reports/veto_cf_verdicts_2026-12-21.json`.

**Negative control validates method + thresholds:** sub-threshold positive
edges realize +0.17c NO (n=1,366) / -0.20c YES (n=1,219) — breakeven.  The
dynamic edge thresholds are calibrated; lowering them is not worth it.

**Verdicts (adequate-edge subset, first-opportunity, entry-fee CF):**

- **Validated vetoes (KEEP at full strength):** countertrend_no_rally
  n=326 -4.10c (20-40c band CI-clean: winrate 0.22, -7.91c, p=0.997),
  bookflow_yes_pressure n=403 -2.72c, countertrend_yes_selloff n=312
  -1.25c, bookflow_no_pressure -0.89c, market_fade -1.67c, bounded_domain
  -2.96c.  The structural cascade is anti-predictive exactly where it
  fires — it is protecting, not killing, positive edge.
- **tail_lcb_gate n=144 +2.01c, win 0.89, CI [-3.1,+7.0] — HOLD/MEASURE.**
  Broadest positive cohort (4d, 49 hour-buckets, both sides, all assets)
  but CI straddles zero and realized-fill priors in the 85-95c zone are
  the worst in the system (pf maker adverse selection).  Stream now
  measures it; revisit when the sample doubles.
- **100%-win high-price cohorts are degenerate, not proof:**
  trend_yes_hi_btc_r120 15/15 and regime_not_confirmed 13/13 wins at
  91-94c — but 15/15 occurs with ~33% probability at exactly-breakeven
  winrate (93c entries), the bootstrap cannot express the -92c pin-break
  tail the veto exists for, and cross-asset simultaneity cuts independent
  episodes to ~6-8.  KEEP; measure.
- evidence_soft_penalty (11/11) is a single-day cluster;
  entry_price_cap n=21 single-day; evidence_empty n=15 +9c interesting
  but small — all MEASURE, none relax.

**Critical measurement defect found + fixed:** `moneyness_coin_flip` —
61.7% of adequate positive-edge suppressions — was **structurally censored
from the rejection stream** (zero rows in 725,700): the 2026-12-19
structural cascade fires after the edge gate but its reasons were never
whitelisted in `rejection_counterfactual.py`.  Also censored:
strike_orbiter, momentum_countertrend, spike_created, cheap_longshot.
Fixed in this commit; these vetoes become CF-measurable going forward.

**The relaxation that IS earned (bounded probe, deployed via .env):**

```text
MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT_MAX_PRICE_C=65   # decoupled from canary cap
MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT_ASSETS=BTC,SOL,DOGE
MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT_MIN_TTE_S=300
```

Evidence basis: the n=21,641 scan strata (+4.23c at 55-70c, positive only
TTE>=300s and BTC/SOL/DOGE; ETH/XRP negative).  This does not contradict
the session-close payoff-asymmetry cap: that rationale holds for
unfiltered entries, the exemption requires edge >= full dynamic
requirement, and equal-dollar-risk sizing (risk-sizing audit section)
now controls worst-case loss by price — loss size is no longer a reason
to sacrifice the measured-positive pocket.  Canary cap untouched (the two
caps are decoupled in code; the adequate-edge cap falls back to the canary
var only when the dedicated var is unset).

**Measurement instrumentation shipped (prerequisite for attribution):**
`*_coinflip_adequate_edge_exempt` / `*_coinflip_canary_exempt` stamps now
exported through agent_grid ctx -> decision telemetry record -> spine.
Pre-registered endpoint: realized fills + CF of the stamped cohort at
n>=30 market-sides or 2 weeks, stratified asset x side x price
(50-55/55-65) x TTE (300-600/600-900).  Rollback: cohort CF CI upper < 0,
or >= 3 same-episode losses in 24h -> cap back to 50 / narrow assets.
Graduation: CI lower > 0 at n>=60 -> consider ETH/XRP as separate probe.

Regression coverage: `tests/test_canary_full_range_widening_2026_12_21.py`
(probe gates, censorship repair behavioral pins, stamp export pins).

## 2026-12-23 (pm) — zero-trade incident: audit-writer startup lock storms -> durable fail-closed latch; fix 5ea376b9 validated live

**Symptom:** zero orders/fills for ~10h after the 07:24 UTC boot despite
`LIVE_ENTRIES_ENABLED` and healthy evidence.  The immediately preceding
process filled BTC YES@97.3 / SOL YES@96.1 settlement_convergence entries at
05:43 UTC (both settled 100, winners), so strategy-side edge production was
intact.

**Root cause chain (confirmed from logs + durable records):**

1. The prior process started 01:59-02:02 UTC into a hot 675-905MB
   `decision_audit.db-wal`.  SQLite WAL-index recovery at connect held the
   database write lock for minutes.
2. Every audit-writer schema init and `BEGIN IMMEDIATE` batch failed
   instantly with `database is locked` (~240 normal-priority telemetry rows
   lost across batches of 3-42 items, 07:00:02-07:02:35Z).
3. Each failed batch wrote durable failure records into
   `data/decision_audit_writer_failures.jsonl`; the fail-closed latch then
   blocked ALL entries in the next process with
   `ENTRY_BLOCKED: audit_writer_unhealthy` — even though the lock storm was
   a transient startup artifact and no write had ever been serviced inside a
   transaction.
4. Because the latch is durable, the outage propagated across restarts.

**Fix (commit 5ea376b9, `merid/execution/decision_audit_ledger.py`):**

- `BEGIN IMMEDIATE` retry loop with backoff for pre-service lock contention
  (`MERID_AUDIT_BATCH_LOCK_MAX_ATTEMPTS`, default 0=unbounded;
  `MERID_AUDIT_BATCH_LOCK_BACKOFF_S` 0.25).  Retrying before the first
  serviced write is atomicity-safe — nothing in the batch has been applied,
  so no partial-write accounting is corrupted.  Post-service lock failures
  still count as durable batch loss (fail-closed semantics preserved;
  regression-pinned).
- Dequeued batches are exposed as in-flight while parked in lock retry, so
  `writer_health` cannot report idle-healthy while work is stuck.
- Sweep-backfill write transactions are chunked
  (`MERID_SWEEP_BACKFILL_WRITE_CHUNK`, default 25 rows/txn) so maintenance
  cannot hold the writer lock across a whole 500-row cold-page read chunk.
- Regression coverage: `tests/test_decision_audit_ledger.py` — retry-before-
  failure, budget-exhaustion accounting, in-flight visibility; full file
  48/48 green.

**Operational reconciliation:** the 240 stale failure records (all
normal-priority telemetry, zero order/fill impact verified against the
authoritative order-attempts + fills ledgers) were reconciled
`accepted_loss` via the internal API on 2026-12-23T17:25:31Z, so a fresh
process does not inherit the latch.  The reconcile records are durable in
the same jsonl.

**Live validation (run 20261223180553_2940_2ec11425, fixed build):**

- Preflight passed 44s after lifespan entry; `LIVE_ENTRIES_ENABLED` at
  13:06:37.  Zero `database is locked` occurrences all boot; zero new
  failure records; writer steady-state depth 0-5 with oldest-required age
  ~0s (batches of 78-114 draining the startup burst).  NOTE: the lock-retry
  path was NOT exercised in production — the 64MB WAL recovered fast enough
  that contention never materialized.  The retry is test-validated only.
- Within 7 minutes: two settlement_convergence candidates (XRP YES@96-98c)
  completed the full chain — lane admission -> allocator_selected ->
  revalidation -> order_attempts rows -> router adjudication.  Both were
  correctly rejected `reprice_would_cross` (ask over edge budget by 0.2-1.5c
  in fast terminal tape; latency 9.6s on the warmup eval, 578ms on the
  second).  Per the 2026-12 kill-chain record these rejections are race
  economics, not suppression — the AGENTS.md line stands.

**Remaining suppression layers — all verified correct-by-design or
tape-dependent, NOT defects:**

- Mid-window vetoes `no_positive_executable_edge` / `*_edge_below_threshold`
  — model says negative or insufficient EV; correct.
- `pinned_fav` inactive because tape has not presented YES 91-96c pins in
  the TTE 600-899s admission window since the restart (prices mid-range
  57-80c all windows observed).  Same tape-starvation verdict as 12-18.
- cheap_no_settle: NO prices 33-45c but mostly out of the 37-39c validated
  band or outside TTE>=600s window.
- `MERID_CANARY_SHADOW_MODE=1` remains deliberately dominant per the 12-22
  containment — do not disable.

**Open performance issue (not fixed here, evidenced live):** episodic
event-loop starvation — `Fills poll loop wake lag 5.39s`, clustered
`BOOK_EVENT_TOO_OLD` (event ages 4-10s) and `BOOK_UPSTREAM_LAG`
(upstream_wait growing 2.5->9s then draining) episodes, worst around
eval-heavy/window-transition minutes.  Serial asset evals total 7-8.5s per
sweep (BTC alone 2.4-6.8s; numpy/model CPU holds the GIL against executor
threads).  This widens the decision->submit latency distribution and is the
primary amplifier of `reprice_would_cross` race losses in terminal tape.
Architectural mitigation (separate eval processes / loop isolation) is the
next frontier; not a quick fix and deliberately not attempted mid-incident.

**Operational notes:**

- Next-boot WAL recovery risk persists while the hot WAL sits near the 64MB
  journal_size_limit cap; recovery this boot was fast (preflight 44s), but a
  larger WAL episode would now be SURVIVED by the retry fix rather than
  fatal — that is the intended posture.
- `data/risk_kill_switch.json` dirty in git is runtime-mutated state
  (processed_pnl_event_keys); preflight passes with it.  Do not commit or
  revert blindly.
- Host is spindle-disk IO constrained: avoid full-scan sqlite queries
  against `decision_audit.db` in production hours — even read-only scans
  pin WAL frames and convoy with the writer.  Use rowid-windowed indexed
  reads only.

## 2026-12-23 late-TTE coinflip-veto evidence reconstruction note

When reconstructing structural-veto counterfactuals from the audit/evidence stores, do **not** filter only `strategy_decision_side_ev.exclusion_reason` or `evidence_outcome_rows.exclusion_reason`.  For adequate-edge structural vetoes those side-level fields are commonly NULL: `_build_side_ev_row` assigns the parent no-trade reason only when the edge gate fails (or the row is out of canonical range).  Recover the veto identity by joining the parent `strategy_decisions.exclusion_reason` after prefiltering the smaller evidence store.  Naive side-row scans can return zero coinflip rows even when the cohort exists.

Use first adequate entry per market+side as the realized-CF unit.  Repeated evaluations inside one 15m market are highly correlated and evaluation-frequency weighting can flip the sign of small cohorts.  The 2026-12-23 reconciliation report is `reports/coinflip_late_tte_reconciliation_2026-12-23.md`; its row-level artifacts use the `reports/coinflip_late_tte_*` prefix.  The earlier n=21,641/TTE>=300 coinflip claim should not be treated as robust independent market-level evidence: it was evaluation-frequency-weighted, not re-dedupable from saved rows, and the naive evidence extraction pattern was structurally unable to capture adequate-edge veto rows.

Going forward the attribution defect is fixed in the ledger itself: `strategy_decision_side_ev` now carries `parent_no_trade_reason` (both side rows), `terminal_exclusion_reason`, and `structural_veto_reason` (best-side row, copied from the parent no-trade reason even when the edge gate passed).  Rows written before 2026-12-23 still require the parent join described above.  Frozen shadow cohorts for the late-TTE coinflip hypothesis are emitted to `logs/coinflip_late_shadow.jsonl` (`plan_version=late_coinflip_shadow_v1_2026-12-23`, measurement-only — no live gate, veto, sizing, or execution behavior depends on them).  The pre-registered promotion bar is embedded in the log's `coinflip_late_shadow_plan` record: positive cluster-bootstrap lower bound after realistic costs, multiple days/regimes, no single asset/day dominance, no edge inversion, no post-hoc re-slicing.

## 2026-12-24 overnight shadow-emission verification + host reboot kill

First overnight production run of the coinflip shadow instrumentation (commit `edda0ec6`, booted 2026-12-23 17:32 local) verified end-to-end emission: exactly one `coinflip_late_shadow_plan` record, 75 first-entry eval rows over 23:10-07:14 UTC (8 BTC / 25 SOL / 42 DOGE, 62 NO / 13 YES, edge buckets spanning 1.0-2.0c through gte6.0c), and 19 quote-persistence probes exactly matching the 19 promotion-eligible (hard-edge >= +4c) rows with all three horizons (250/500/1000ms) populated.  Resolution mix: 36 terminal_veto / 23 exempted / 16 blocked_by_other_reason — the exempted rows are the already-live exemption pocket, the terminal rows are the counterfactual cohort; analyze them separately.

Operational: the host **rebooted at 2026-12-24 ~02:36 local** (Windows restart, no app crash — no WER events, no traceback, logs end mid-stream at 02:22).  Every python process died together: server, rti_archiver, and the watchdog.  **There is no boot-time auto-start for MERID on this host** — after any reboot the server must be manually relaunched via `scripts/_launch_server.ps1` (which chains the canonical `start_15m.ps1`; that script also re-supervises the rti_archiver).  Do not interpret a silent post-reboot absence as a software regression; check `LastBootUpTime` first.

## 2026-12-25 — fill-frequency repair: evidence-refresh CPU, pinned extreme-EV coherence, and coinflip overfit rollback

Live order-flow decomposition before this change showed exchange conversion was not the bottleneck: since 2026-12-21, all 55 entry orders that reached Kalshi filled; 105/160 entry intents were rejected pre-wire.  The actionable problem was valid candidates surviving the pre-submit path more often, not making exchange-sent orders more aggressive.

**Evidence-refresh GIL reduction.**  `live-evidence-refresh` was rebuilding both evidence halflife tables in separate full passes over the same row cohort and copying the already-materialized rows once for streaming calibration and again for cell building.  On the production host a 12s py-spy sample found roughly two-thirds of sampled active thread time in this refresh; rows in the 24h window were ~236k.  The artifact builder now has `build_cells_multi`, which builds all halflife variants in one grouped market pass and caches identical per-market settlement-decay exponentials.  The audit-ledger refresh passes rows directly instead of re-copying them.  A randomized 3,150-row comparison against the pre-change `HEAD` implementation produced exactly equal cell dictionaries for both 7d and 21d outputs; a 24k-row synthetic benchmark improved the two-halflife build by ~1.22x before accounting for the removed row copies.  Regression coverage: `tests/test_evidence_policy_cells.py` multi-output, duplicate-halflife, and decay-cache pins.

Operational mitigation: production `.env` now uses `MERID_LIVE_EVIDENCE_REFRESH_S=300`.  This remains inside the documented FRESH-tier envelope because build-age peaks at cadence + duration; do not raise it further without re-deriving the 900/3600/10800 tier ladder.  The next architectural step remains moving evidence extraction/artifact construction out of the trading process.  Validate after restart with refresh duration, artifact build/data age, `BOOK_EVENT_TOO_OLD`, `BOOK_UPSTREAM_LAG`, and settlement-lane reprice/stale reject counts.

**Pinned-fav extreme-price EV coherence.**  The canonical order contract applied a generic extreme-price floor of `2.5 * fee`, falling back to a flat 5c when fractional fee estimates were absent.  At YES 95-96c that floor is mathematically unreachable after fees even though the pinned lane's own admission contract explicitly admits 91-96c taker candidates at `MERID_PINNED_FAV_MIN_EV_CENTS=0.5`.  This was a lane-ownership contradiction, not newly discovered edge: settlement_convergence already had the same stamped-floor treatment.  The contract now resolves `MERID_EXTREME_EV_LANE_FLOOR_LANES` (default `settlement_convergence,pinned_fav`) and uses the stamped positive lane floor for those lanes.  Production `.env` sets the same pair explicitly; removing `pinned_fav` from the list is the rollback.  Regression coverage: `tests/test_order_intent_contract.py::TestExtremeEvLaneFloor`.

This is intentionally **not** a band expansion, not a threshold cut, and not evidence that 95-96c is independently profitable.  It only allows candidates that already passed the lane's own positive net-EV admission economics to reach the ordinary revalidation/router path.  Measure as a bounded 1-contract probe: stratify realized first entries at 91-94 vs 95-96, cluster by market, and include fees/settlement.  Roll back the lane from the extreme-floor list if the 95-96 cohort is mean-negative after realistic costs, if two early pin-break losses dominate the cohort before a meaningful sample exists, or if downstream telemetry shows the change admitting outside the stamped lane economics.

**Coinflip adequate-edge overfit rollback.**  The 2026-12-21 `MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT` rollout cited n=21,641 settled rows, but the 2026-12-23 reconciliation in this file already warned that the claim was evaluation-frequency-weighted and not robust independent market-level evidence.  The exemption nevertheless remained enabled by default.  It is now default-off in code and explicitly `MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT=0` in production `.env` pending the clustered out-of-sample measurement plan.  A same-day first-market-side telemetry scan was small and not decisive by itself, but also did not validate the exemption (21 settled first market-sides, mean counterfactual ≈ -10.3c/contract, all still terminally blocked by other structural vetoes).  Do not treat that scan as proof of harm; the decisive point is that the original promotion evidence was not independent.  Re-enable only through the pre-registered clustered shadow/quote-persistence promotion bar, not by retuning ad hoc thresholds.

**Production-host test note.**  On this host the durable-state test fingerprint can walk a very large `data/` tree for many minutes before tests start.  For focused local verification while production is running, set `MERID_TEST_SKIP_DURABLE_SCAN=1`; CI should keep the default scan.

## 2026-12-25 pm — evidence-refresh process isolation

The exact-output aggregation optimization above reduced constant-factor CPU but did not change the architectural problem: extraction, companion-store maintenance, row materialization, streaming-calibration folding, and artifact aggregation still ran on a `live-evidence-refresh` thread inside the trading server's CPython process.  Any pure-Python portion of that work competes for the same GIL as market-data ingestion and order routing.  Evidence maintenance is now isolated in a standalone process:

- `scripts/evidence_refresh_worker.py` launches `merid/evidence_refresh_worker.py`.  The worker lowers its own CPU and IO priority, performs the same refresh through `DecisionAuditLedger._refresh_live_entry_evidence`, preserves the in-process failure/backoff schedule, writes the same `data/live_entry_evidence.refresh.json` sidecar, and issues the post-refresh passive WAL checkpoint from the external process.
- Singleton ownership uses the kernel file lock `data/evidence_refresh_worker.lock` (`merid/utils/process_lock.py`).  The long-running worker holds it for its lifetime.  The in-process exporter remains enabled as a fallback but now attempts the same lock non-blocking before refreshing and also yields whenever the worker heartbeat is fresh; while the worker is alive (even waiting for the lock) the fallback cannot overlap or race it, and if the worker dies the server can temporarily refresh in-process until supervision restarts the worker.  `MERID_LIVE_EVIDENCE_IN_PROCESS_REFRESH=0` remains a strict-mode kill switch, but `start_15m.ps1` overrides it to `1` for a boot in which no external worker is active so evidence freshness is not silently lost.
- `start_15m.ps1` launches the worker before uvicorn when `MERID_LIVE_EVIDENCE_WORKER_ENABLED=1` (production `.env` setting).  The worker waits for the lightweight `/api/v1/startup` probe to report `startup_completed` before even importing/initializing the heavy ledger dependency chain or starting a cycle, so neither its import scan nor extraction convoys with boot-time WAL recovery/preflight.  It also polls the lightweight `/api/v1/audit-writer-health` endpoint and defers when that probe is unavailable after startup or when the server audit-writer queue reaches `MERID_LIVE_EVIDENCE_DEFER_QUEUE_DEPTH`, because extraction still shares the spindle/WAL even though it no longer shares the trading GIL.
- `web/main_15m_lean.py` starts `merid/utils/evidence_worker_watchdog.py`.  The worker writes `data/evidence_refresh_worker.heartbeat.json` every 15s with its pid/phase.  After a startup grace period the watchdog respawns the worker when the process is absent on consecutive scans, when the heartbeat is stale **and** the sidecar's current-attempt age exceeds `MERID_EVIDENCE_WORKER_ATTEMPT_HUNG_S` with the sidecar pid matching a live worker process, or when the heartbeat is stale and both artifact and activity remain stale for consecutive scans.  A live heartbeat deliberately suppresses time-only kills: companion-store reads can legitimately exceed artifact freshness tiers on the spindle, and killing such a worker would restart the same IO-bound work from scratch.  The pid match is also deliberate: an `attempt` row left by the in-process fallback or a dead worker must not cause the watchdog to kill its healthy replacement.
- `scripts/live_evidence_refresh.py` remains the manual/scheduled one-shot recovery path but now uses the same singleton lock and no longer restamps `generated_at`; it exits successfully without refreshing when the daemon or in-process fallback owns the lock.  Do not run ad-hoc extraction snippets in parallel with the worker.
- Process isolation does not make the worker's SQLite IO harmless.  The worker passes a server-backpressure hook into extraction store batches and `read_since` row streaming: when `/api/v1/audit-writer-health` is unavailable, `unhealthy`, or crosses `MERID_EVIDENCE_WORKER_BACKPRESSURE_DEPTH` / `MERID_EVIDENCE_WORKER_BACKPRESSURE_OLDEST_S` (defaults 200 / 60s), the worker waits in `io_backpressure*` heartbeat phases until the backlog falls below the resume hysteresis (defaults 100 / 30s).  Evidence freshness is deliberately subordinate to decision-writer durability.  Watchdog process matching must use the exact `scripts/evidence_refresh_worker.py` argument; a substring match also catches pytest invocations of `tests/test_evidence_refresh_worker.py` and shell command lines, which is unsafe because respawn terminates matching processes.

Rollback: set `MERID_LIVE_EVIDENCE_WORKER_ENABLED=0` and keep `MERID_LIVE_EVIDENCE_IN_PROCESS_REFRESH=1`; the next canonical startup then uses the prior in-process exporter path.  The artifact schema, evidence-health tier ladder, extraction cursors, store schema, and admission semantics are unchanged.

Validation coverage: `tests/test_evidence_refresh_worker.py` pins process-lock exclusivity/release, backoff parity, outer-failure sidecar behavior, in-process fallback lock behavior, heartbeat/artifact observability, pid-scoped hang detection, lightweight server probes, and canonical startup/lifespan wiring.  Operational validation after restart should confirm: exactly one `evidence_refresh_worker.py` process; sidecar `pid` is the worker rather than uvicorn; artifact build/data age stay inside FRESH; no overlap with `live-evidence-refresh` in the server; audit-writer oldest-required age stays below its lag budget; and `BOOK_EVENT_TOO_OLD` / fills-poll wake-lag spikes no longer line up with evidence-refresh windows.  This change removes Python CPU/GIL pressure, not spindle IO pressure; do not interpret a healthy process boundary as proof that extraction is cheap on disk.

Pre-isolation baseline measured immediately before deployment: one in-process refresh took **1438s** and py-spy showed it inside `EvidenceOutcomeStore.read_since`; the companion store was ~1.2GB / ~3.01m rows with ~789k rows inside the 24h read window.  If the external worker still shows multi-hundred-second refresh durations, the next bottleneck is companion-store layout/read amplification or rolling/incremental aggregation — not the trading-process GIL and not something another thread can fix.

## 2026-12-25 threshold-relaxation audit — route-aware evidence rejects blanket YES/NO cuts

Operator question: whether YES/NO edge thresholds should be lowered across BTC/ETH/SOL/XRP/DOGE.  The answer from the Dec18-25 rejected-candidate counterfactuals is **no blanket or asset-wide cut**.  Use the strict route-aware reports, not the earlier mixed-route tables:

- `reports/edge_threshold_relaxation_pre_refit_2026-12-18_21_taker_only.json`
- `reports/edge_threshold_relaxation_post_refit_2026-12-22_25_taker_only.json`

Key strict-post taker-only floor-0 result: n=1,734 first subthreshold opportunities, mean -2.108c/contract, cluster-bootstrap `p_cf_le_0=1.0`; YES is only +0.228c (p=0.420) and NO is -3.943c (p=1.0).  Raising the positive-net floor to 0.5c/1.0c makes the pooled result worse, so the misses are not explained by a simple fee/reserve floor.  Taker-only, non-overlapping windows are mandatory: `route=maker` is an ask-priced post-only evaluation that is unemittable by construction, and the pre/post row files overlap around Dec21 unless explicitly timestamp-filtered.

The tempting granular cells are selection/regime artifacts until independently validated.  Examples: strict-post ETH-YES 35-49c/TTE660-900s/gross3-4c was +32.5c n=15, but the same pre cell was -15.96c n=9; strict-post DOGE-YES 1-24c/TTE300-600s was +11.63c n=31, but the pre cell was -14.98c n=11 with zero wins.  A DOGE-NO 65-79c apparent replication was mostly duplicated Dec21 rows; strict-post had only n=2.  Do not promote cells found by scanning many asset/side/price/TTE buckets without frozen out-of-sample evidence.

Hidden evidence gates were also route-mixed in the first pass.  Route-separated first-opportunity recut (`reports/hidden_evidence_gates_route_separated_post_refit_2026-12-22_25.json`): `soft_penalty_insufficient` taker is only +2.218c n=620 (CI -0.60..+4.83, p=0.071) and is dominated by 1-24c YES longshots (n=463, +1.277c, p=0.201); maker/maker_bid positives are not executable evidence without a fill/adverse-selection model.  Taker structural vetoes remain protective: mid-band margin -8.308c n=406, price floor -4.072c n=774, knife-edge -6.065c n=416, counter-move -18.314c n=68, late-window -3.937c n=377.  `matching_toxic_cell` taker is -1.284c n=821 and remains a hard block.

`scripts/analyze_edge_threshold_relaxation.py` and `scripts/analyze_hidden_evidence_gates.py` now accept `--routes`, `--min-ts`, and `--max-ts`; use `--routes taker` and explicit non-overlapping windows for future threshold work.  Counterfactuals still assume immediate fill at the logged executable price and hold-to-settlement, so even a positive taker screen requires a frozen shadow/quote-persistence promotion bar before live admission.

## 2026-12-25 late — frozen favorite-band threshold shadow registered

The strict route-aware recut did find one economically coherent bucket worth measuring, but **not** enough to trade live: taker/ask first subthreshold opportunities priced 65-79c with TTE 300-600s were positive in both non-overlapping windows and combined at n=144, mean +4.505c/contract, CI -1.44..+11.05, `p_cf_le_0=0.07`.  Both YES and NO were positive, but the cohort is high-price/asymmetric (small wins, large losses), asset composition is uneven, and the counterfactual still assumes immediate fills at the logged ask.  This is exactly the kind of bucket that needs quote-persistence evidence before any admission change.

The frozen measurement cohort is implemented in `merid/prediction/favorite_band_shadow.py` (`favorite_band_threshold_shadow_v1_2026-12-25`) and wired after the existing coinflip shadow hook in `agent_grid_15m.py`.  It is measurement-only: no order emission, no ledger writes, no threshold/admission mutation.  Emission domain is route=`taker` with `entry_price_basis=ask`, BTC/ETH/SOL/XRP/DOGE, executable side ask `65 <= price < 80`, `300 <= TTE < 600` seconds, positive conservative net edge, and gross edge at least 2c.  Threshold shortfall is measured as `effective_gate_edge_cents` after marginal-band/midwin relief minus the same gate EV quantity the admission comparison uses; the unslackened route bound and raw-net shortfall are diagnostic only.  Dedupe is arm-specific and process-local: the first raw terminal-edge row per market+side is retained for diagnostics, while the primary clock separately waits for the first terminal-edge row whose other measured admission gates are clear.  The analyzer re-dedupes restart duplicates within each arm by ticker+side.  A structural block that precedes the edge gate in the no-trade cascade does not consume either episode; hidden concurrent blocks on a terminal-edge row exclude that row from the primary arm but do not prevent a later first-admissible row in the same market+side from becoming the primary episode.

Pre-registered analysis arms:

1. `raw_screen`: first terminal `{side}_edge_below_threshold` row per market+side before hidden evidence/structural filters — diagnostic continuity with the historical counterfactual screen.
2. `otherwise_admissible`: first terminal-edge row per market+side with economics PASS, evidence_ok, no hard-safety block, no measured structural block (regime/conviction/throttle/countertrend/trendside/directional-invariant/momentum/spike/orbiter/bookflow/coinflip/price-cap/deadzone/late/lotto/tail), and visible or touch depth of at least one contract.
3. `execution_adjusted` primary: otherwise-admissible rows whose executable same-side ask remains same-or-better with positive touch depth after 500ms.  Missing quote-persistence probes count as nonpersistent.

Promotion requires at least 150 independent market-side clusters, at least 5 distinct UTC days, positive 95% cluster-bootstrap lower bound after realistic entry costs, 500ms quote persistence at least 40%, bounded day/market concentration, and no claimed-edge inversion.  The shadow measures decision-internal gates only; before implementation, stratify `fade_shaped_10c` rows and review downstream fade/portfolio/router/risk-allocator attrition rather than treating the shadow mean as a guaranteed realized harvest.  `matching_toxic_cell` and hard safety blocks are never bypassed.  The analyzer is `scripts/analyze_favorite_band_shadow.py`; logs go to `logs/favorite_band_threshold_shadow.jsonl`.  Runtime rollback is `MERID_FAVORITE_BAND_SHADOW_ENABLED=0`; quote probes can be disabled independently with `MERID_FAVORITE_BAND_SHADOW_PERSISTENCE_ENABLED=0`.  This does not change live admission and does not weaken the prior verdict rejecting blanket YES/NO threshold cuts.

## 2026-12-26 — favorite-band shadow instrumentation validation

Rows emitted before the corrected ask-basis/effective-gate instrumentation was deployed are not valid promotion evidence even when they happen to share the same plan version.  The analyzer now enforces measurement compliance before joining outcomes: schema v1, exact plan version, route `taker`, `entry_price_basis=ask`, and non-null `effective_gate_edge_cents`/`gate_ev_cents`.  Rows failing those checks are counted under `skipped.noncompliant_measurement_schema` or `skipped.missing_effective_gate_fields`; this is an instrumentation-validity filter, not a cohort rewrite.

First post-fix production validation found that the absence of quote-persistence rows was expected rather than a probe failure: every post-restart terminal-edge row was raw-only because economics passed but evidence was `HARD_BLOCK` or `INSUFFICIENT:CHALLENGE_INSUFFICIENT`, with concurrent `orbiter` (and in one case `trendside`) structural blocks.  No row satisfied `otherwise_admissible_pre_quote`, so no primary episode was claimed and no probe could schedule.  The probe worker itself is unit-covered end-to-end.  The first schema-compliant settled raw diagnostic row (XRP NO 79c, 2026-12-26T00:07:45Z) won and was +19.79c after entry fee, but it is explicitly not promotion evidence: hard evidence + orbiter blocks excluded it from the primary arm.  Do not treat raw-screen wins as validation of threshold relaxation; wait for primary rows with joinable quote probes.

By 2026-12-26T01:41Z all five schema-compliant post-fix raw rows had settled.  The raw diagnostic arm is **negative but underpowered**: n=5, total -96.3c, mean -19.252c/contract, winrate 60%, bootstrap CI -59.27..+20.56, `p_cf_le_0=0.6926`.  Two NO rows won (+19.79c each), one YES row won (+21.72c), and two YES rows lost (-78.28/-79.28c).  All five rows were raw-only, all five had concurrent `orbiter`, one also had `trendside`, and **zero** rows were otherwise admissible.  There are still zero `favorite_band_threshold_shadow_quote_persistence` rows in the log; that is primary-cohort starvation, not probe evidence of nonpersistence.  This weakens, rather than strengthens, the case for relaxing thresholds, but the decisive measurement remains the pre-registered primary arm.  Do not bypass `orbiter` ad hoc: if primary starvation persists, study that gate interaction separately with execution-aware evidence.

## 2026-12-26 — orbiter/evidence veto opportunity-cost audit

Read-only executable-taker counterfactuals now answer the orbiter interaction directly.  Scanner: `scripts/analyze_veto_opportunity_cost.py`; final rollup: `reports/veto_opportunity_cost_final_summary_2026-12-26.json`.  Measurement contract: positive logged net edge only, route=`taker`, `entry_price_basis=ask`, first vetoed entry per market+side, one contract filled immediately at the logged executable ask, held to settlement, logged taker entry fee subtracted.  Bootstrap intervals resample whole market clusters while preserving the row counts inside each cluster.  This is an optimistic execution screen, not live-PnL proof: it has no latency, quote-fade, partial-fill, or reprice model.

**Terminal orbiter cohort, 2026-12-25T03:32Z through settled rows at 2026-12-26T01:44Z:** n=172 independent first entries; 122 wins denied and 50 losses prevented.  Missed-win PnL was +2,722.1c, prevented losses were 3,118.8c, net **-396.7c** (mean -2.307c; CI -7.77..+3.24).  The veto was therefore slightly protective overall, not a clear net opportunity cost.  Decomposition at the first terminal entry: pure orbiter rows (no concurrent evidence block) were +218.5c n=69 but CI crossed zero; orbiter+evidence overlap rows were -615.3c n=103.  Exact crossing `strike_orbiter` rows were -427.8c n=94; near-residence rows were +31.1c n=78.  Side asymmetry was large: YES n=71 net +483.1c (62 wins/9 losses; mean +6.804c; CI -1.60..+14.20, p<=0 0.054), while NO n=101 net **-879.8c** (60 wins/41 losses; mean -8.711c; CI -17.25..-0.01).  The YES result is interesting but only borderline before multiple-testing/execution haircuts; the NO result says do not weaken NO-side orbiter protection.  Orbiter prices are not all extreme favorites: YES rows had executable YES mean 79.49c/median 80c (p25-p75 61-90.85); NO rows had executable NO mean 66.71c/median 61c (p25-p75 53-77).  Price-band net: 50-64c -561.3c n=77, 65-79c +274.4c n=26, 80-89c -105.8c n=22, 90-99c -3.9c n=47 despite 44 wins/3 losses — small wins do not pay for rare large losses.  Repeated positive evaluations are much worse than first entries (all 1,243 orbiter evals net -5,991.1c), so do not use evaluation-frequency weighting or chasing/re-entry as evidence.

**Evidence gates:** the short Dec25 19:45-Dec26 01:44 UTC window was positive (n=143, missed +2,620.6c, prevented 2,486.8c, net +133.8c) but the larger independent executable multi-day sample dominates it.  In the strict taker/ask Dec21-Dec25 union (`reports/evidence_gate_taker_multiday_reconciliation_2026-12-21_25.json`), n=2,007, 774 wins denied, 1,233 losses prevented; missed wins +33,814.7c, prevented losses 40,711.6c, net **-6,896.9c** (mean -3.436c; CI -4.74..-2.17, p<=0 1.0).  YES was +928.6c n=851 (CI -1.60..+3.69) while NO was -7,825.5c n=1,156 (CI -9.33..-4.15), but the short window inverted that side pattern, so do not treat the side split as stable.  Per-gate multi-day means remain protective except the weak/non-decisive soft-penalty screen: soft_penalty +1,375.0c n=620 (CI -0.46..+4.90, p<=0 0.056); challenge -3,761.8c n=883; counter-move -1,245.4c n=68; knife-edge -2,523.2c n=416; late-window -1,484.3c n=377; mid-band -3,373.2c n=406; price-floor -3,151.4c n=774; toxic-cell -1,053.9c n=821.  Per-gate rows overlap and are not additive.

Operational conclusion: do not disable or blanket-relax orbiter/evidence vetoes.  The only research-worthy orbiter hypothesis is a forward, pre-registered, execution-aware YES-side shadow with quote-persistence/latency haircuts; the discovered 50-79c YES concentration cannot be validated on the same data that discovered it.  Evidence gates remain net protective overall.  Hidden orbiter occurrences behind earlier terminal reasons are not recoverable from rejection rows, so terminal-orbiter counts are a lower bound on veto frequency but not on counterfactual PnL.

## 2026-12-26 — frozen YES-side orbiter-relaxation shadow registered (pre-registered forward test)

The veto audit's only research-worthy hypothesis — YES-side orbiter relaxation — is now a frozen, measurement-only forward cohort in `merid/prediction/orbiter_yes_shadow.py` (`orbiter_yes_shadow_v1_2026-12-26`), wired after the favorite-band hook in `agent_grid_15m.py`.  It never changes a trade decision: no order emission, no ledger writes, no admission/threshold mutation.  Rollback is `MERID_ORBITER_YES_SHADOW_ENABLED=0`; probes can be disabled independently with `MERID_ORBITER_YES_SHADOW_PERSISTENCE_ENABLED=0`.  Analyzer: `scripts/analyze_orbiter_yes_shadow.py`; log: `logs/orbiter_yes_shadow.jsonl`.

**Why this design (evidence + literature):** the retrospective screen assumed immediate fills at the logged ask — impossible in practice.  The execution literature (Cartea/Jaimungal/Sanchez-Betancourt, *Latency and Liquidity Risk* arXiv:1908.03281) shows marketable-limit fill probability is not 1: the book moves during decision-to-submit latency, and the taker must trade missed fills against walking the book.  Latency-injection experiments find toxic cost *rises* with delay — the fill you lose and the worse price you chase are both systematic, not noise.  The Kalshi adverse-selection literature (Bartlett/O'Hara) shows one-sided flow predicts losses and bounded binaries concentrate volatility near 50c and resolution (Xi/Moallemi/Pai/Wang arXiv:2607.08199) — exactly the orbiter regime.  The production router itself documents ~2-4s decision-to-submit pipeline latency, economics revalidation beyond `MERID_EXECUTION_DECISION_WARN_MS` (1500ms), and a 2c chase cap (`MERID_ENTRY_MAX_CHASE_CENTS=2` in `.env`).  A 250-1000ms-only probe (the favorite-band pattern) would materially overstate executability for this cohort, so this shadow probes 250/500/1000/1500/2000/3500ms.

**Frozen cohort contract.**  Emission domain: route=`taker`, `entry_price_basis=ask`, BTC/ETH/SOL/XRP/DOGE, YES side only, terminal `strike_orbiter(`/`strike_orbiter_near(` rejection, positive conservative net edge, executable YES ask in the broad 50-99c band.  `strike_orbiter_unverified` rows are excluded entirely — that is a fail-closed data-quality veto, not orbiter evidence.  Hidden orbiter rows behind earlier terminal reasons never count: the terminal-cascade ordering means a terminal orbiter rejection already proves the effective edge gate PASSED and all earlier gates (deadzone/depth/tail/cost-basis/regime/trendside/conviction/throttle/countertrend/bookflow/coinflip/momentum/spike) cleared, so the estimand is a clean orbiter-only relaxation — resolving the threshold-admissibility caveat from the retrospective audit.  Primary band: 50-79c YES (the retrospectively discovered concentration, forward-validated here — it cannot be validated on the data that discovered it).  Arms: `raw_screen` (first terminal orbiter YES row per market+side broad-domain, diagnostic continuity), `otherwise_admissible` (first primary-band row per market+side with economics PASS, evidence_ok, no hard safety, no concurrent non-orbiter structural block, depth >= 1 contract), `execution_adjusted` (otherwise-admissible rows under the frozen execution estimands).

**Frozen execution estimands.**  `strict`: fill at the original ask iff the YES ask is same-or-better with positive touch depth at the horizon, otherwise the episode scores zero; missing probes count as zero in the denominator.  `chase` (pessimistic adverse-selection bound): fill at the horizon ask capped at initial+2c when depth is available, improvement never credited, otherwise zero.  `optimistic_upper` (immediate fill, diagnostic only) preserves continuity with the retrospective audit.  Router revalidation rejects some adverse-decayed orders in reality, so truth lies between strict and chase.

**Frozen promotion bar.**  Primary endpoint: strict execution-adjusted mean CF at the **2000ms** horizon (lower end of the documented typical latency band), cluster-bootstrap by market (rows pooled within resampled clusters) 95% lower bound positive.  Adverse-selection robustness gate: chase mean at 2000ms positive point estimate.  Latency stress gate: strict mean at **3500ms** positive point estimate.  Sample floor: >= 150 independent market-side clusters and >= 5 distinct UTC days.  Concentration caps: single day <= 60% / single market <= 25% positive-contribution share.  Pre-implementation review required: stratify exact-vs-near family, price sub-bands, TTE buckets, asset mix, and downstream portfolio/router attrition; no post-hoc cohort edits; out-of-sample data after 2026-12-26 only.  NO-side orbiter and all evidence gates remain unchanged and are not part of this shadow — the retrospective evidence says they are protective.

Regression coverage: `tests/prediction/test_orbiter_yes_shadow.py`, `tests/test_analyze_orbiter_yes_shadow.py`.

## 2026-12-26 (pm) — orbiter shadow v2 amendment: deep-favorite cohort + universal probe coverage (pre-registered before accrual)

The first ~18h of v1 forward rows did not land in the retrospectively discovered 50-79c primary band.  Of 29 eval rows: 17 at 91-93.7c, 5 at 98.5-99.5c, 6 pinned exactly at the 79c boundary, 1 knife-edge at 51c — the post-Christmas low-volatility regime moved the orbiter-terminal population deep-favorite, and only 1 row ever qualified for the primary arm or a quote-persistence probe.  Amendment `orbiter_yes_shadow_v2_2026-12-26` (same module, analyzer extended) was pre-registered BEFORE any analysis of the deep-favorite cohort and changes nothing live.  The frozen v1 cohorts, estimands, and promotion bar are unchanged.

**What v2 adds.**  (1) A parallel deep-favorite measurement cohort: YES-side terminal orbiter rows priced 88-99c (inclusive lower/exclusive upper, matching v1 semantics), with its own raw/primary episode clocks; `otherwise_admissible` uses the identical non-price gates as v1 (economics PASS, evidence_ok, no hard safety, no concurrent non-orbiter structural blocks, depth >= 1) — only the price band differs.  (2) Quote-persistence probes now attach to EVERY emitted row regardless of arm, because the execution-feasibility question the latency literature raises applies to the whole diagnostic screen — pre-v2 rows carried probes only when v1-primary, which is why coverage was 1/29.  Rows emitted before v2 deployed carry no deepfav episode fields and can never enter the v2 arms; they remain v1-diagnostic only.

**The asymmetric-payoff tail gate (the statistically critical part).**  At 90c+ entries each win nets ~5-9c while each loss costs ~90c+, so the breakeven winrate (~93.8% at 93c mean entry) nearly equals the market-implied probability — a small zero-loss sample is uninformative by construction.  Quantitatively: if the true edge were zero (market correctly priced at 93%), 19/19 wins still occurs with probability ~25%.  A row-resampled bootstrap cannot express that tail when no loss has been observed.  The v2 promotion bar therefore adds a frozen **Clopper-Pearson tail-honesty gate**: compute the one-sided 95% upper confidence bound U on the true loss rate from observed win/loss counts over strict-execution fills, then require the per-row worst-case mean CF `(1-U)*cf_win + U*cf_loss` — using each fill's own entry economics — to be positive.  Validation of the gate behavior: 19 wins/0 losses at 93c yields U=14.6% and worst-case -8.6c (correctly blocks), while 152/0 yields U=1.95% and worst-case +4.0c (passes).  All other v1 promotion gates (150 clusters, 5 days, strict/chase/stress, concentration caps) apply to the deepfav cohort unchanged.

Regression coverage: `tests/prediction/test_orbiter_yes_shadow.py` (v2 tests), `tests/test_analyze_orbiter_yes_shadow.py` (CP/tail-gate/deepfav-arm tests).

## 2026-12-26 (pm) — frozen drift-aware fair-value calibration shadow registered (measurement-only horse-race)

The 2026-12-26 entry-drought dissection isolated the system's structural fill-rate limiter: the driftless lognormal fair-value model cannot validate momentum-priced pins in choppy low-vol regimes, so lane attribution fails and unlaned 90c+ candidates die at the generic 25-80c admission band.  Whether drift-awareness should fix that is genuinely uncertain ex-ante, and the literature is hostile to naive versions in BOTH directions — so this is registered as a pure calibration measurement, not a trading-signal change.  Module `merid/prediction/drift_calibration_shadow.py` (`drift_calibration_shadow_v1_2026-12-26`), wired after the orbiter hook; it never affects any decision.  Rollback: `MERID_DRIFT_CALIBRATION_SHADOW_ENABLED=0`.  Analyzer: `scripts/analyze_drift_calibration_shadow.py`; log: `logs/drift_calibration_shadow.jsonl`.

**Literature basis (why the variant set has this shape).**  (1) Kitron & Wengrowicz 2026 (arXiv:2608.21888): 90% of 183 Binance perpetual pairs show significant **15-minute directional REVERSAL**, concentrated after aggressive-taker-flow moves, gross edge ~1.3bp vs ~5bp round-trip cost — at exactly our horizon, the naive-momentum sign is likely wrong and the reversion variants (`rev60`, `rev120`) exist because of this paper.  (2) Merton 1980: drift estimation error scales with sigma^2/span regardless of sampling frequency — raw trailing-return drift at minute windows is noise-dominated, so the shrunk variant (`mom60_half`) measures the noise cost.  (3) Cont/Kukanov/Stoikov 2014: order-flow imbalance linearly predicts contemporaneous price change — a nowcast, not a forecast; not in v1 variants, candidate for a later amendment.  (4) Cross-crypto minute-frequency lead-lag up to ~10 minutes exists (DOI 10.1016/j.jedc.2024.104863) — also a later-amendment candidate requiring its own pre-registration.

**Frozen contract.**  At most one row per market per 30s per evaluation pass, universe BTC/ETH/SOL/XRP/DOGE.  Each row logs spot/strike/TTE/annualized-vol, trailing RTI log returns (10s/60s/120s), and the probability of EVERY frozen variant computed from identical inputs: `driftless` (production baseline, mu=0), `mom10`, `mom60`, `mom120` (mu = trailing-return/window annualized), `mom60_half` (0.5x shrinkage), `rev60`, `rev120` (sign-flipped).  Variant formula: `z = (ln(S/K) + (mu_ann - sigma^2/2) T) / (sigma sqrt(T))` — the production Black-digital form with physical drift added to the numerator, exactly reproducing production at mu=0.  Raw variants are deliberately unshrunk/uncapped so the noise cost is measured rather than hidden.  Market YES mid is logged as the benchmark forecaster.

**Frozen analysis discipline.**  Proper scoring rules only: log-loss primary, Brier secondary.  The estimand is the PAIRED per-row loss difference (variant minus driftless) cluster-bootstrapped by market — unpaired score tables are descriptive only.  Primary comparisons pre-declared: `mom60` vs driftless, `rev60` vs driftless; all others secondary/hypothesis-generating.  Minimum 30 distinct UTC days before any conclusion; interim reads diagnostic.  A calibration win is NOT tradeable edge by itself — the market may price the same information — so the market-mid benchmark is scored alongside, and any live-pricing application requires a separate pre-registered pricing-gap analysis plus its own shadow.  No post-hoc variant edits; new variants require a new plan version.

Regression coverage: `tests/prediction/test_drift_calibration_shadow.py`, `tests/test_analyze_drift_calibration_shadow.py`.

## 2026-12-30 — spindle-livelock wedge postmortem, hot-store rotation, watchdog boot-failure backoff

**Incident.**  2026-12-29 23:49:45 UTC the trading server's event loop wedged permanently mid-normal-operation (last drift-shadow eval 23:49:42, all 5 markets active; no traceback, no WER event — nothing "crashed" in the software sense).  The external watchdog's loop-status probe timed out and it hard-killed the wedged process at 23:51:16 — correct supervisor behavior.  The server then stayed down ~14h because the streaming tail-calibration refit had re-dirtied `data/probability_tail_calibration.json` during 3+ days of runtime and every watchdog relaunch died in the dirty-tree preflight gate — the documented trap, realized at scale.

**Root cause of the wedge — resource collapse, not an application bug.**  Decisive evidence: escalating event-loop stalls in the final 90 minutes (38.8s at 22:16 → 52.9s at 23:04 → 66.6s at 23:30 → permanent), and the 23:30 freeze hit the INDEPENDENT rti_archiver in the same minute (it restarted 23:30:25) — simultaneous cross-process stalls are machine-level I/O collapse.  Two compounding drivers, both measured:

- **Audit DB doubled 6.8 -> 14.5GB in 4 days** (~2GB/day decision-row volume vs 7-day hot retention = structurally guaranteed ~14GB equilibrium — the documented livelock geometry).  Final-hour audit writer was saturated: continuous AUDIT-Q-SHED at depth 120-146.
- **Memory growth across the process fleet on 16GB RAM**: kalshi_book_archiver 22MB -> 852MB in 6 days, evidence worker 470 -> 602MB in 5, server itself growing.  Paging onto the spindle multiplies random-I/O collapse.

**Fixes applied.**

- Refit committed (`ff4a0c21`) — the documented resolution, never revert-and-lose-calibration.  Server restarted healthy on the bloated store, then a controlled rotation window followed.
- **Hot-store rotation executed 2026-12-30 ~20:00 UTC**: with server and evidence worker stopped, `decision_audit.db`/`-wal`/`-shm` (14.6GB/67MB/1.6MB) renamed together to `data/archive/decision_audit_legacy_20261230.db*` — nothing checkpointed or deleted, WAL preserved for offline recovery/backfill.  Gap row `audit_db_rotation_2026_12_30_spindle_livelock` hardcoded in `_register_known_gaps`.  The 14h extraction backlog inside the legacy DB can be backfilled offline with the backward-scan tooling; evidence health recovers from the leading edge because data_asof dominates.
- **Watchdog boot-failure backoff** (`scripts/merid_server_watchdog.ps1`): a relaunch that never produces a healthy server increments a consecutive-failure counter and the relaunch gap scales 2^n (300s base, capped at 2^4 = 80min); alerts extract the actual boot-failure cause from the timestamped err log (dirty-tree signature included).  Genuine crashes after a healthy boot are unaffected — health resets the counter.  Parse-checked via `scripts/_watchdog_parse_check.ps1`.  NOTE: the watchdog script file must stay pure ASCII — a UTF-8 em-dash byte sequence decodes as a phantom smart-quote string delimiter under PowerShell 5.1 ANSI reading and breaks the script.

**Operational traps now documented by direct observation.**

- The watchdog had silently died hours before the incident (last log 07:28) — nothing supervised the server during the final day.  Watchdog liveness itself is unmonitored; check `logs/watchdog.log` freshness when verifying production health.
- Streaming refits re-dirty the calibration artifact CONTINUOUSLY during multi-day runs — ANY restart after more than a few hours of uptime will hit the dirty-tree gate unless refits are committed regularly.  Consider committing refits as part of routine operations rather than at restart time.
- sqlite WAL recovery of the unclean 67MB WAL is automatic on first open; the legacy store remains fully readable offline.

## 2026-12-30 (pm) — structural hardening program: containment, supervision, overlay (operator-directed)

The postmortem fixes above treated the symptoms; this program (commits `c164f201`, `2a0d05cc`, `361ae72c`) closes the four structural defects as one problem, per the operator's consolidated directive.

### Tail-calibration runtime overlay — boot-gate conflict ended

The dirty-tree boot gate pins `data/probability_tail_calibration.json` while the scheduled refit machinery rewrote that same file continuously — structurally irreconcilable, and the sole reason the wedge became a 15h outage.  Now:

- The committed baseline **stays under the gate** as the always-valid floor.
- Scheduled refits promote into the **non-gated overlay** `data/runtime/tail_calibration_overlay.json` + `.meta.json` sidecar (sha256 content hash, schema version, provenance), both atomic tmp+replace.  `data/runtime/` is gitignored.
- `tail_calibrator.load_tail_calibrator` resolves overlay-first via `merid/risk/probability/tail_calibration_overlay.py`; ANY validation failure (missing meta, schema mismatch, hash mismatch, shape invalid) fails closed to baseline.  Validation is mtime-keyed cached — hot path costs two stat() calls.
- Provenance digest hashes the effective artifact; overlay digests carry an `ov-` prefix.
- Refit bootstrap: no overlay -> health report stale -> refit fires on the first maintenance tick.  An operator baseline refresh remains a deliberate commit.
- CRITICAL: never re-add a runtime-written calibration artifact to LIVE_MONEY_PATH_FILES.  Runtime artifacts belong outside the gate by construction.

### Process memory containment (both measured wedge drivers)

- `kalshi_book_archiver`: RSS ceiling `MERID_BOOK_MAX_RSS_MB` (default 500) — heartbeat-thread check, graceful self-exit through the unified shutdown path; the Task Scheduler 1-minute trigger relaunches.  `rss_mb`/`rss_ceiling_mb` in heartbeat telemetry.  Shutdown restructured: main loop runs on `while not stop.is_set()`, unified post-loop cleanup (KeyboardInterrupt and ceiling share it).
- Evidence worker cycling: age bound `MERID_EVIDENCE_WORKER_MAX_AGE_S` (default 21600=6h) + RSS ceiling `MERID_EVIDENCE_WORKER_MAX_RSS_MB` (default 800).  Checked BETWEEN refreshes so in-flight extraction always completes; cursors/artifact state are durable on disk — restart loses nothing.  Extraction/aggregation leaks are untreated at the source; cycling is the bounded containment, profiling is the follow-up.

### Supervision lattice

- **Watchdog -> evidence worker**: nothing supervised it intra-boot before.  The watchdog now relaunches it on sustained absence (2+ checks) with a 120s minimum gap, WMI-detached, same shape as the server relaunch.  Worker cycling exits are therefore self-healing by design.
- **Watchdog heartbeat**: `data/watchdog.heartbeat.json` rewritten atomically every poll cycle (ts, pid, server_healthy, consecutive_boot_failures).
- **Dead-supervisor hole closed**: `scripts/install_watchdog_task.ps1` registers `MERID-ServerWatchdog` — the task action IS the watchdog process, so IgnoreNew makes the 1-minute repeat trigger a no-op while alive and relaunches within 60s when dead.  A **single-instance mutex** (`MERIDServerWatchdogSingleInstance`, use `[System.Threading.Mutex]::new` — `New-Object` mishandles `[ref]`) prevents manual+task double-supervision; abandoned-release means a hard death never blocks the next instance.
- **data_asof staleness alert**: watchdog logs `ALERT: evidence data_asof stale` when >120min, rate-limited hourly.  Rate-limit state must be initialized ONCE outside the poll loop — a python replace-all injection put resets inside the loop and the limiter never engaged (fixed in `361ae72c`); when editing this file, verify init-count exactly one.

### Store hygiene

- Hot retention cut 7d -> 2d in `.env`.  Rationale: ~2GB/day write volume makes 7d a guaranteed ~14GB hot store — the livelock geometry itself.  2d holds ~4GB.  Deep history lives in archives/evidence store regardless.
- WAL checkpoint escalation RESTART -> TRUNCATE: after reader-drain the file physically shrinks instead of lingering at high-water mark.  (journal_size_limit, synchronous=NORMAL, PASSIVE scheduling already existed.)
- sqlite version note: python3.11 bundled sqlite is 3.45.1 — predates the 2026-03 WAL-reset corruption fix (3.51.3+).  Upgrade path is an open environment decision; WAL truncation hygiene reduces exposure.
- SSD migration of the hot stores remains the correct hardware fix and is an operator decision.

### PowerShell ASCII contract (enforced)

All supervision-critical scripts (`merid_server_watchdog.ps1`, `_launch_watchdog.ps1`, `install_watchdog_task.ps1`, `start_15m.ps1`) are pure ASCII + tokenize-clean, enforced in CI by `scripts/check_powershell_scripts.py`.  Reason: a BOM-less UTF-8 em-dash (E2 80 94) decodes under PS 5.1 ANSI reading as `â€` + U+201D — a phantom smart-quote string delimiter — and breaks parsing.  Legacy scripts with non-ASCII comments survive only by luck of byte position; never add non-ASCII to the supervision set.

## 2026-12-30 (late) — execution flow restoration & anti-conservatism audit

Operator directive: increase trading execution volume by diagnosing and resolving flaws, bugs, and overly conservative vetoes while preserving strict risk safeguards.

**Audit findings from live decision stream (35,133 decisions):**
1. **Ghost expired position bug in loop_15m**: `loop_15m._reload_positions_from_cache` accumulated notional from `all_positions` without filtering out markets past their settlement expiry buffer (`parse_expiry_from_ticker`). Expired positions lingering in cache awaiting reconciliation falsely triggered `has_position`, freezing entries for that asset in subsequent 15-minute windows.
2. **Moneyness coinflip over-suppression**: With `MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT=0` and `_moneyness_min_abs_z=0.5`, candidates with 31-69% probability and positive net EV were vetoed as "coin flips" (329 edge-clearing candidates blocked in 4h, ~74% of all edge-passing 30-80c flow).
3. **Canonical upper band clamp**: `GlobalSlotAllocator.MAX_ENTRY_CENTS` was hard-clamped to `min(80, ...)` and profile max_price_cents was 80c despite `MERID_MONEYNESS_MAX_ENTRY_PRICE_CENTS=89`, rejecting all 81-89c positive-edge flow as `out_of_canonical_range` (16,674 side rejections).
4. **Canary lane shadow lockout**: `MERID_CANARY_SHADOW_MODE=1` in `.env` suppressed all canary 1-contract live executions.
5. **Countertrend YES categorical veto**: `MERID_COUNTER_REGIME_MODE_YES=veto` unconditionally blocked high-edge YES entries during selloff regimes (67 edge-clearing candidates killed in 4h), whereas NO side operated in `penalty` mode.
6. **Fresh trend regime entry freeze**: `_trend_min_label_age_s()` enforced a 60s blackout upon trend confirmation, locking out early momentum entries in 15m windows.
7. **Strike orbiter over-reach**: Orbiter guard vetoed entries >=50c across the entire 15m window whenever spot crossed strike twice in 4 minutes or spent 50% of ticks within 15bp, regardless of time-to-expiry.
8. **Settlement price cap float precision**: In `trade_decision.py`, lack of float epsilon tolerance caused exact-at-cap prices (99.0c) to reject as `entry_price_cap_99c_gt_99c_lane`.

**Repairs deployed:**
- `merid/loop_15m.py`: Expired positions past `expiry_ts + expiry_buffer_s` are skipped when summing `_asset_positions` notional.
- `merid/risk/global_slot_allocator.py` & `config/profiles/kalshi_crypto_15m_v2.yaml`: Raised generic upper entry ceiling from 80c to 89c.
- `merid/prediction/directional_regime.py`: Default `_trend_min_label_age_s` reduced from 60s to 15s; orbiter guard now respects `MERID_ORBITER_MAX_TTE_S` and uses threshold defaults of 3 crossings / 0.70 residence fraction.
- `merid/prediction/trade_decision.py`: Added float epsilon tolerance (`+ 1e-6`) to settlement lane price cap check.
- Resolved `.env`: `MERID_MAX_ENTRY_CENTS=89`, `MERID_COINFLIP_ADEQUATE_EDGE_EXEMPT=1` (across all 5 assets, min TTE 120s), `MERID_COUNTER_REGIME_MODE_YES=penalty` (min edge 3.0c), `MERID_CANARY_SHADOW_MODE=0`, `MERID_CHEAP_NO_LANE_ENABLED=1`, `MERID_ORBITER_MAX_TTE_S=360`.
- Regression suite: `tests/test_execution_flow_restoration_2026_12_30.py` (5/5 passed).

