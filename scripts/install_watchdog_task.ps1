# Install/remove the MERID server-watchdog scheduled task.
#
# Closes the dead-supervisor hole documented in the 2026-12-30 postmortem:
# the watchdog itself died silently hours before the 2026-12-29 wedge, so
# the server ran unsupervised through its final day and nobody was alerted.
# The task action IS the watchdog powershell process, so the task instance
# stays Running exactly while the watchdog lives:
#   - a live watchdog makes the 1-minute repeat trigger a silent no-op
#     (MultipleInstancesPolicy=IgnoreNew);
#   - a dead watchdog ends the task instance and is relaunched within 60s.
# Process-level dedupe across manual launches is owned by the single-instance
# mutex inside merid_server_watchdog.ps1 -- a manual WMI launch and a task
# launch can never both supervise.
#
# Usage:
#   powershell -File scripts\install_watchdog_task.ps1            # install
#   powershell -File scripts\install_watchdog_task.ps1 -Remove    # remove
param(
    [switch]$Remove,
    [string]$TaskName = "MERID-ServerWatchdog",
    [string]$RepoRoot = "C:\Dev\MERID"
)

$ErrorActionPreference = "Stop"

if ($Remove) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Output "removed task '$TaskName'"
    } else {
        Write-Output "task '$TaskName' not registered"
    }
    return
}

$script = Join-Path $RepoRoot "scripts\merid_server_watchdog.ps1"
if (-not (Test-Path $script)) {
    throw "watchdog script not found at $script"
}
$psExe = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
if (-not (Test-Path $psExe)) {
    throw "powershell.exe not found at $psExe"
}

# -WindowStyle Hidden: no console window for a permanent background task.
# The watchdog script is pure ASCII by contract -- see the 2026-12-30
# postmortem note on UTF-8 punctuation breaking PowerShell 5.1 ANSI parsing.
$action = New-ScheduledTaskAction `
    -Execute $psExe `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`"" `
    -WorkingDirectory $RepoRoot

# Same supervision shape as the book archiver: at-logon plus a 1-minute
# repeating start attempt; IgnoreNew makes repeat attempts no-ops while a
# live watchdog holds the task instance open.
$triggerLogon = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$triggerRepeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes 1) `
    -RepetitionDuration (New-TimeSpan -Days 7300)

$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 30 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $action `
    -Trigger @($triggerLogon, $triggerRepeat) `
    -Settings $settings `
    -Description "MERID 15m server watchdog supervisor (relaunch-on-death; dead-supervisor hole, 2026-12-30 postmortem)." `
    -Force | Out-Null

Write-Output "installed task '$TaskName' -> $script"
Write-Output "verify: schtasks /query /tn '$TaskName' /v /fo list | findstr Status"
