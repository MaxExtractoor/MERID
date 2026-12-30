# MERID 15m server watchdog -- detached supervisor.
#
# Liveness contract (2026-10-06 rewrite):
#   - "up" requires BOTH the port listening AND the loop healthy
#     (/api/v1/loop-status: running=true, status=running, fresh heartbeat).
#     A hung process that still owns the port is a failure -- the previous
#     version only checked the port and sat through a ~2h dead loop window.
#   - Before relaunching, kill every process whose command line matches the
#     server (main_15m_lean / start_15m.ps1) -- never leave two instances.
#   - Relaunch goes through start_15m.ps1 so startup preflight still gates
#     live entries; the watchdog restores liveness only.
#   - Every state change is appended to logs\watchdog.log with the cause.
#
# Launch via scripts\_launch_watchdog.ps1 (WMI-detached).

$RepoRoot      = "C:\Dev\MERID"
$LogFile       = Join-Path $RepoRoot "logs\watchdog.log"
$Port          = 8011
$PollSeconds   = 20
$FailThreshold = 3
$RelaunchGraceSeconds = 120
$MinRelaunchGapSeconds = 300
# Loop heartbeat older than this while the port is listening = hung.
$HangThresholdSeconds = 240
# A server process younger than this is still booting -- don't count as down.
$BootGraceSeconds = 180
# Evidence-worker supervision (2026-12-30): the worker self-exits on a
# memory/age cycling ceiling by design, and nothing relaunched it intra-boot
# before -- a dead worker silently decayed evidence health until entries
# fail-closed.  The watchdog now owns relaunch with its own minimum gap.
$WorkerScriptRel    = "scripts\\evidence_refresh_worker.py"
$WorkerMinRelaunchGapSeconds = 120
$WorkerPython = "C:\Users\Chris\AppData\Local\Programs\Python\Python311\python.exe"
if ($env:MERID_WATCHDOG_WORKER_PYTHON) { $WorkerPython = $env:MERID_WATCHDOG_WORKER_PYTHON }

# Single-instance guard (2026-12-30): the Task Scheduler supervision entry
# (scripts\install_watchdog_task.ps1) relaunches the watchdog whenever
# no live instance exists -- but manual WMI launches are invisible to the
# task, so process-level dedupe must live here.  Two concurrent supervisors
# would double-kill/double-relaunch the server in a failure window.
# The mutex is abandoned-release on hard process death, so a dead watchdog
# never blocks the next instance.
$script:watchdogMutex = $null
try {
    $created = $false
    $script:watchdogMutex = [System.Threading.Mutex]::new($true, 'MERIDServerWatchdogSingleInstance', [ref]$created)
    if (-not $created) {
        exit 0
    }
} catch {
    # Mutex construction failure must never prevent supervision.
}

function Log($msg) {
    $line = "{0} | watchdog_pid={1} | {2}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $PID, $msg
    try { Add-Content -Path $LogFile -Value $line } catch {}
}

# Supervisor heartbeat (2026-12-30): the watchdog itself died silently hours
# before the 2026-12-29 wedge and nothing noticed.  Every poll cycle rewrites
# this file atomically so ops/server telemetry can alert on a dead supervisor,
# and the Task Scheduler entry (scripts\install_watchdog_task.ps1) uses process
# presence to relaunch it.
$HeartbeatFile = Join-Path $RepoRoot "data\watchdog.heartbeat.json"
function Write-WatchdogHeartbeat($serverHealthy, $bootFailures) {
    try {
        $payload = @{
            ts = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0
            pid = $PID
            server_healthy = [bool]$serverHealthy
            consecutive_boot_failures = [int]$bootFailures
        } | ConvertTo-Json -Compress
        $tmp = $HeartbeatFile + '.tmp'
        Set-Content -Path $tmp -Value $payload -Encoding ascii
        Move-Item -Force -Path $tmp -Destination $HeartbeatFile
    } catch {}
}

function Get-ServerProcesses {
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'main_15m_lean|start_15m\.ps1' }
}

function Test-LoopHealthy {
    # Returns $true only when the port is listening AND the loop reports
    # itself running with a fresh heartbeat.  A bound port alone is not
    # proof of life -- a wedged event loop still owns the socket.
    $listening = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if (-not $listening) { return $false }
    try {
        $st = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/v1/loop-status" -TimeoutSec 8
    } catch {
        Log "loop-status probe failed: $($_.Exception.Message)"
        return $false
    }
    if ($st.running -ne $true -or $st.status -ne 'running') {
        # 'starting' is honest boot state, not a failure.
        if ($st.status -eq 'starting') { return $true }
        Log "loop-status reports status=$($st.status) running=$($st.running)"
        return $false
    }
    $hb = $st.heartbeat_age_seconds
    if ($null -ne $hb) {
        if ([double]$hb -gt $HangThresholdSeconds) {
            Log "loop heartbeat stale: ${hb}s > ${HangThresholdSeconds}s"
            return $false
        }
        return $true
    }
    if ($st.last_cycle_ts) {
        try {
            $cycleAge = ((Get-Date).ToUniversalTime() - [datetimeoffset]::Parse($st.last_cycle_ts).UtcDateTime).TotalSeconds
            if ($cycleAge -gt $HangThresholdSeconds) {
                Log "last_cycle_ts stale: $([int]$cycleAge)s > ${HangThresholdSeconds}s"
                return $false
            }
            return $true
        } catch {
            Log "last_cycle_ts parse failed: $($st.last_cycle_ts)"
            return $false
        }
    }
    # running=true, status=running, but no heartbeat fields at all:
    # accept (older builds), the port check already proved the listener.
    return $true
}

function Stop-ServerProcesses($reason) {
    $procs = @(Get-ServerProcesses)
    foreach ($p in $procs) {
        Log "killing server process pid=$($p.ProcessId) ($reason)"
        try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop } catch {
            Log "Stop-Process pid=$($p.ProcessId) failed: $($_.Exception.Message)"
        }
    }
    return $procs.Count
}

function Get-BootFailureHint {
    # Best-effort extraction of WHY the last boot died, so backoff alerts
    # carry actionable cause instead of bare repetition.  Covers the
    # dirty-tree startup-validation refusal and any other fatal boot error.
    try {
        $log = Get-ChildItem (Join-Path $RepoRoot 'logs\server_console_2*.err.log') -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if (-not $log) { return $null }
        $tail = Get-Content $log.FullName -Tail 80 -ErrorAction SilentlyContinue
        $hit = $tail | Where-Object { $_ -match 'StartupValidationError|CRITICAL SAFETY VIOLATION|uncommitted' } | Select-Object -Last 1
        if ($hit) {
            $clean = ($hit -replace '\s+', ' ').Trim()
            return $clean.Substring(0, [Math]::Min(180, $clean.Length))
        }
        $fatal = $tail | Where-Object { $_ -match 'Error|Traceback|CRITICAL' } | Select-Object -Last 1
        if ($fatal) {
            $clean = ($fatal -replace '\s+', ' ').Trim()
            return $clean.Substring(0, [Math]::Min(180, $clean.Length))
        }
    } catch {}
    return $null
}

function Test-EvidenceWorkerRunning {
    # True when any python process runs the external evidence refresh worker.
    # Match the script-path token and a python image name so query shells
    # (whose command lines mention the script in text) cannot false-positive.
    $procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'evidence_refresh_worker\.py' -and $_.Name -match '^python' }
    return [bool](@($procs).Count -gt 0)
}

function Start-EvidenceWorker {
    # WMI-detached relaunch mirroring the server relaunch path.  The worker
    # self-queues behind server startup and dedupes on its own process lock,
    # so a spawn while one is mid-exit is harmless.
    try {
        # No inner quotes: nested quoting inside cmd /c "..." is fragile, and
        # the default interpreter path has no spaces (same shape as the
        # proven server-relaunch command line).
        $cmd = 'cd /d ' + $RepoRoot + ' && ' + $WorkerPython + ' ' + $WorkerScriptRel + ' >> logs\evidence_refresh_worker_console.log 2>&1'
        $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
            CommandLine = 'cmd /c "' + $cmd + '"'
            CurrentDirectory = $RepoRoot
        }
        if ($r.ReturnValue -eq 0) {
            Log "evidence worker relaunch spawned via WMI pid=$($r.ProcessId)"
            return $true
        }
        Log "evidence worker WMI relaunch failed: ReturnValue=$($r.ReturnValue)"
    } catch {
        Log "evidence worker relaunch exception: $($_.Exception.Message)"
    }
    return $false
}

function Test-EvidenceDataAsOfFresh {
    # 2026-12-30 operator directive: alert when the evidence pipeline's
    # data_asof stops advancing.  Tier demotion already fail-closes entries,
    # but a silently-converging pipeline deserves an explicit supervision
    # trail.  Returns staleness in minutes, or -1 when unreadable.
    try {
        $ev = Get-Content (Join-Path $RepoRoot 'data\live_entry_evidence.json') -Raw -ErrorAction Stop | ConvertFrom-Json
        if (-not $ev.data_asof_ts) { return -1 }
        $ageS = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - [double]$ev.data_asof_ts
        return [math]::Round($ageS / 60.0, 1)
    } catch { return -1 }
}

Log "watchdog started; monitoring port $Port (health=loop-status, hang>${HangThresholdSeconds}s)"
$fails = 0
$lastRelaunch = [DateTime]::MinValue
# Boot-failure backoff state (2026-12-30): the dirty-tree outage proved a
# hard failure mode the flat 300s relaunch floor turns into a doom loop --
# every relaunch dies in preflight, so the watchdog re-broke the boot all
# night, hammering the spindle for zero recovery probability.  Now: a
# relaunch that never produces a healthy server increments the consecutive
# failure counter, and the minimum relaunch gap scales 2^n (capped) until a
# healthy server resets it.  Genuine crashes (process dies AFTER becoming
# healthy) are unaffected because health resets the counter.
$consecutiveBootFailures = 0
$relaunchPendingOutcome = $false
$lastWorkerRelaunch = [DateTime]::MinValue
$workerDownSince = $null
$lastAsofAlert = [DateTime]::MinValue
$lastWalAlert = [DateTime]::MinValue
$lastDiskAlert = [DateTime]::MinValue
$walBreachSince = $null
# 2026-12-30 postmortem follow-up: the 2026-12-29 livelock built up GRADUALLY
# -- the WAL pinned and grew for hours before the wedge, and the legacy store
# rotated out with 67MB unmerged.  Size alerts catch the drift phase.
$WalAlertBytes = 104857600   # 100MB audit WAL
$WalBreachMinutes = 10       # sustained breach before alerting
$DiskFreeAlertBytes = 21474836480  # 20GB free floor (write volume ~2GB/day + archives)
$MaxBackoffShift = 4  # 300s * 2^4 = 80min cap; still supervised, not abandoned

# A supervisor must never die silently: trap terminating errors into the log
# and wrap each poll so a transient failure only costs one cycle.
trap { Log "watchdog fatal: $($_.Exception.Message)"; break }

while ($true) {
    try {
    $healthy = Test-LoopHealthy
    Write-WatchdogHeartbeat $healthy $consecutiveBootFailures
    if ($healthy) {
        if ($fails -ge $FailThreshold) { Log "server recovered on port $Port" }
        if ($relaunchPendingOutcome) { Log "relaunch succeeded: server healthy" }
        if ($consecutiveBootFailures -gt 0) { Log "boot-failure backoff reset (was $consecutiveBootFailures consecutive failures)" }
        $relaunchPendingOutcome = $false
        $consecutiveBootFailures = 0
        $fails = 0
    } else {
        # Do not penalize a server that is still booting: a matching process
        # younger than the boot grace window is mid-startup, not hung.
        $booting = @(Get-ServerProcesses) | Where-Object {
            try {
                ((Get-Date) - [Management.ManagementDateTimeConverter]::ToDateTime($_.CreationDate)).TotalSeconds -lt $BootGraceSeconds
            } catch { $false }
        }
        if ($booting.Count -gt 0) {
            if ($fails -gt 0) { Log "unhealthy but server booting (pid=$($booting[0].ProcessId)); resetting" }
            $fails = 0
        } else {
            $fails++
            if ($fails -eq 1) { Log "server unhealthy or down (check 1/$FailThreshold)" }
            if ($fails -ge $FailThreshold) {
                $shift = [Math]::Min($consecutiveBootFailures, $MaxBackoffShift)
                $effectiveGapSeconds = $MinRelaunchGapSeconds * [Math]::Pow(2, $shift)
                $gap = (New-TimeSpan -Start $lastRelaunch -End (Get-Date)).TotalSeconds
                if ($gap -lt $effectiveGapSeconds) {
                    Log "server unhealthy but last relaunch $([int]$gap)s ago (< $([int]$effectiveGapSeconds)s backoff-adjusted, consecutiveBootFailures=$consecutiveBootFailures); waiting"
                } else {
                    if ($relaunchPendingOutcome) {
                        $consecutiveBootFailures++
                        $hint = Get-BootFailureHint
                        $alert = "ALERT: boot failure #$consecutiveBootFailures consecutive -- server is NOT recovering on relaunch; backoff active (next gap up to $([int]($MinRelaunchGapSeconds * [Math]::Pow(2, [Math]::Min($consecutiveBootFailures, $MaxBackoffShift))))s); operator attention required"
                        if ($hint) { $alert = "$alert | last boot error: $hint" }
                        Log $alert
                    }
                    $lastRelaunch = Get-Date
                    $relaunchPendingOutcome = $true
                    $killed = Stop-ServerProcesses "watchdog relaunch after $fails failed health checks"
                    Log "server down/hung for $fails checks (killed $killed stale processes) - relaunching start_15m.ps1"
                    try {
                        $cmd = 'cd /d ' + $RepoRoot + ' && powershell -NoProfile -ExecutionPolicy Bypass -File start_15m.ps1 >> logs\server_console_detached.log 2>&1'
                        $r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
                            CommandLine = 'cmd /c "' + $cmd + '"'
                            CurrentDirectory = $RepoRoot
                        }
                        if ($r.ReturnValue -eq 0) {
                            Log "relaunch spawned via WMI pid=$($r.ProcessId)"
                        } else {
                            Log "WMI relaunch failed: ReturnValue=$($r.ReturnValue)"
                        }
                    } catch {
                        Log "relaunch exception: $($_.Exception.Message)"
                    }
                    Start-Sleep -Seconds $RelaunchGraceSeconds
                    $fails = 0
                }
            }
        }
    }
    # Evidence-worker supervision: independent of server health handling --
    # even a healthy server decays evidence when the worker is dead.  The
    # worker cycling self-exit is intentional, so a single missed check can
    # be a slow graceful shutdown; relaunch only after it stays missing
    # across the observation window, rate-limited by its own gap.
    try {
        if (Test-EvidenceWorkerRunning) {
            $workerDownSince = $null
        } else {
            if ($null -eq $workerDownSince) {
                $workerDownSince = Get-Date
                Log "evidence worker missing (check 1); watching before relaunch"
            } else {
                $downFor = (New-TimeSpan -Start $workerDownSince -End (Get-Date)).TotalSeconds
                $workerGap = (New-TimeSpan -Start $lastWorkerRelaunch -End (Get-Date)).TotalSeconds
                if ($downFor -ge ($PollSeconds * 2) -and $workerGap -ge $WorkerMinRelaunchGapSeconds) {
                    $lastWorkerRelaunch = Get-Date
                    Log "evidence worker missing for $([int]$downFor)s - relaunching"
                    if (Start-EvidenceWorker) { $workerDownSince = $null }
                }
            }
        }
    # data_asof staleness alert: rate-limited to one log per hour.  Threshold
    # 120min is far beyond the FRESH/DEGRADED ladder, so firing means the
    # pipeline is genuinely converging-broken, not sawtoothing.
    try {
        $asofMin = Test-EvidenceDataAsOfFresh
        if ($asofMin -gt 120) {
            $sinceAlert = (New-TimeSpan -Start $lastAsofAlert -End (Get-Date)).TotalMinutes
            if ($sinceAlert -ge 60) {
                $lastAsofAlert = Get-Date
                Log "ALERT: evidence data_asof stale ${asofMin}min (>120) -- extraction pipeline not converging; check worker/extraction"
            }
        }
    } catch {}
    # audit WAL size alert: sustained breach only -- a checkpoint lag spike
    # that clears within minutes is normal operation.
    try {
        $walFile = Join-Path $RepoRoot "data\decision_audit.db-wal"
        $walNow = 0
        if (Test-Path $walFile) { $walNow = (Get-Item $walFile).Length }
        if ($walNow -ge $WalAlertBytes) {
            if ($null -eq $walBreachSince) { $walBreachSince = Get-Date }
            $breachMin = (New-TimeSpan -Start $walBreachSince -End (Get-Date)).TotalMinutes
            $sinceWalAlert = (New-TimeSpan -Start $lastWalAlert -End (Get-Date)).TotalMinutes
            if ($breachMin -ge $WalBreachMinutes -and $sinceWalAlert -ge 60) {
                $lastWalAlert = Get-Date
                Log "ALERT: audit WAL $([int]($walNow/1MB))MB sustained ${breachMin}min -- checkpoints not resetting the log; check pinned readers"
            }
        } else {
            $walBreachSince = $null
        }
    } catch {}
    # disk-free alert: write volume plus archives consume the spindle steadily.
    try {
        $free = (Get-PSDrive -Name C).Free
        if ($free -lt $DiskFreeAlertBytes) {
            $sinceDiskAlert = (New-TimeSpan -Start $lastDiskAlert -End (Get-Date)).TotalMinutes
            if ($sinceDiskAlert -ge 60) {
                $lastDiskAlert = Get-Date
                Log "ALERT: disk free $([int]($free/1GB))GB below floor $([int]($DiskFreeAlertBytes/1GB))GB -- archives/write volume consuming the spindle"
            }
        }
    } catch {}
    } catch {
        Log "worker-supervision exception (continuing): $($_.Exception.Message)"
    }
    } catch {
        Log "poll-cycle exception (continuing): $($_.Exception.Message)"
    }
    Start-Sleep -Seconds $PollSeconds
}
