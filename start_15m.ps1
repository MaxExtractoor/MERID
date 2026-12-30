# start_15m.ps1
# PRODUCTION startup script for the MERID 15m lean trading server.
#
# This is the ONLY startup script for the production 15m Kalshi crypto trading system.
# It sets environment variables and starts the FastAPI server.
# Startup is handled exclusively by FastAPI lifespan events in main_15m_lean.py.
#
# Usage (from repo root):
#   .\start_15m.ps1
#
# Optional overrides:
#   .\start_15m.ps1 -Port 8011 -Profile kalshi_crypto_15m_v2

param(
    [int]$Port = 8011,
    [string]$ServerHost = "127.0.0.1",
    [string]$Profile = "kalshi_crypto_15m_v2",
    [string]$EnvFile = ".\.env",
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

# 0.0a Duplicate-instance pre-check (2026-09-27).  A second uvicorn previously
# ran the entire live trading lifespan for ~60s before its port bind failed
# (the FastAPI lifespan runs before the bind).  Fail fast here so a duplicate
# launch never loads credentials or touches Kalshi.  The authoritative guard
# is the OS mutex inside web/main_15m_lean.py; this check just exits earlier.
$existingOwner = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($existingOwner) {
    $ownerPid = $existingOwner.OwningProcess
    $ownerName = (Get-Process -Id $ownerPid -ErrorAction SilentlyContinue).ProcessName
    Write-Host "[start_15m] REFUSED: port $Port is already bound by PID $ownerPid ($ownerName). Another MERID server instance is running - aborting duplicate launch." -ForegroundColor Red
    exit 3
}

# 0.0b Export the resolved port so the in-process single-instance guard probes
# the same port uvicorn will bind (uvicorn's --port is not visible to the app).
$env:MERID_HTTP_PORT = "$Port"
$env:MERID_SERVER_HOST = "$ServerHost"

# 0.0c Crash forensics: dump interpreter tracebacks on fatal signals
# (SIGSEGV/SIGABRT/...) so a silent server exit cannot vanish without evidence
# again -- three unrecorded exits on 2026-10-31 and watchdog coverage gaps.
$env:PYTHONFAULTHANDLER = "1"

# 0.1 Load .env file so the observe-only guard and all other settings are
# resolved from the operator's persistent configuration before the process
# environment is defaulted.
if (Test-Path $EnvFile) {
    Write-Host "[start_15m] Loading environment variables from $EnvFile" -ForegroundColor Cyan
    Get-Content $EnvFile | ForEach-Object {
        if ($_ -match '^([^#][^=]+)=(.*)$') {
            $name = $matches[1].Trim()
            $value = $matches[2].Trim()
            if ($name -and $value -and !$name.StartsWith('#')) {
                $existing = $null
                if ($name -in @("MERID_MANUAL_EMERGENCY_TOKEN", "MERID_BREAKER_RELEASE_TOKEN")) {
                    $existing = [Environment]::GetEnvironmentVariable($name, "Process")
                }
                if (-not ($existing -and $existing -ne "SET_FROM_SECRET_STORE")) {
                    Set-Item -Path "env:$name" -Value $value
                }
            }
        }
    }
    Write-Host "[start_15m] $EnvFile loaded successfully" -ForegroundColor Green
} else {
    Write-Host "[start_15m] WARNING: env file not found at $EnvFile" -ForegroundColor Yellow
}

# 0. Pre-flight helpers
function Require-ExactEnvValue {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string]$Expected
    )

    $value = [Environment]::GetEnvironmentVariable($Name, "Process")
    if ([string]::IsNullOrWhiteSpace($value) -or $value.Trim().ToLowerInvariant() -ne $Expected.ToLowerInvariant()) {
        throw "[start_15m] LIVE MODE REFUSED: $Name must be exactly '$Expected'; actual value is missing or invalid."
    }
}

function Write-StartupFingerprint {
    $legacy = @(
        "BINANCE_API_KEY", "BINANCE_API_SECRET",
        "COINBASE_API_KEY", "COINBASE_API_SECRET", "COINBASE_CLIENT_API_KEY", "COINBASE_CLIENT_API_SECRET",
        "MERID_COINBASE_API_KEY", "MERID_COINBASE_API_SECRET",
        "KRAKEN_API_KEY", "KRAKEN_PRIVATE_KEY",
        "ALPACA_API_KEY", "ALPACA_API_SECRET",
        "MERID_ALPACA_API_KEY", "MERID_ALPACA_API_SECRET",
        "POLYMARKET_API_KEY", "POLYMARKET_API_SECRET", "POLYMARKET_WALLET_ADDRESS",
        "OKX_API_KEY", "OKX_API_SECRET",
        "BYBIT_API_KEY", "BYBIT_API_SECRET"
    )
    $legacyPresent = @()
    foreach ($var in $legacy) {
        if ([Environment]::GetEnvironmentVariable($var, "Process")) {
            $legacyPresent += $var
        }
    }

    $manualToken = if ([string]::IsNullOrWhiteSpace($env:MERID_MANUAL_EMERGENCY_TOKEN)) { "absent" } else { "present" }
    $breakerToken = if ([string]::IsNullOrWhiteSpace($env:MERID_BREAKER_RELEASE_TOKEN)) { "absent" } else { "present" }
    $circuitDisabledRaw = [Environment]::GetEnvironmentVariable("MERID_CIRCUIT_BREAKER_DISABLED", "Process")
    $circuitBreakerState = if ($circuitDisabledRaw -in ("1", "true")) { "disabled" } else { "enabled" }
    $circuitObserve = [Environment]::GetEnvironmentVariable("MERID_CIRCUIT_BREAKER_OBSERVE_ONLY", "Process")
    if ([string]::IsNullOrWhiteSpace($circuitObserve)) { $circuitObserve = "not_set" }

    $interp = if (Test-Path ".\.venv\Scripts\python.exe") { (Resolve-Path ".\.venv\Scripts\python.exe").Path } else { "py (launcher fallback)" }
    $gitSha = "unknown"
    try { $gitSha = ((git rev-parse HEAD) 2>$null | Select-Object -First 1).Trim() } catch {}
    $envHash = "absent"
    if (Test-Path ".\.env") { $envHash = (Get-FileHash ".\.env" -Algorithm SHA256).Hash.Substring(0,16) }

    Write-Host "[start_15m] === Production startup fingerprint ===" -ForegroundColor Green
    Write-Host "[start_15m] interpreter=$interp script_pid=$PID" -ForegroundColor Green
    Write-Host "[start_15m] git_sha=$gitSha env_sha256=$envHash" -ForegroundColor Green
    Write-Host "[start_15m] MERID_ENV=$($env:MERID_ENV)" -ForegroundColor Green
    Write-Host "[start_15m] MERID_KALSHI_ENV=$($env:MERID_KALSHI_ENV)" -ForegroundColor Green
    Write-Host "[start_15m] KALSHI_ENV=$($env:KALSHI_ENV)" -ForegroundColor Green
    Write-Host "[start_15m] MERID_REQUIRE_EXIT_PARENTAGE=$($env:MERID_REQUIRE_EXIT_PARENTAGE)" -ForegroundColor Green
    Write-Host "[start_15m] MERID_EXIT_FIREWALL_OBSERVE_ONLY=$($env:MERID_EXIT_FIREWALL_OBSERVE_ONLY)" -ForegroundColor Green
    Write-Host "[start_15m] MERID_CIRCUIT_BREAKER_OBSERVE_ONLY=$circuitObserve" -ForegroundColor Green
    Write-Host "[start_15m] MERID_CIRCUIT_BREAKER_DISABLED=$circuitDisabledRaw (breaker=$circuitBreakerState)" -ForegroundColor Green
    Write-Host "[start_15m] MERID_BANKROLL_MAX_DRAWDOWN_PCT=$env:MERID_BANKROLL_MAX_DRAWDOWN_PCT" -ForegroundColor Green
    Write-Host "[start_15m] MERID_BANKROLL_CONSECUTIVE_LOSS_TICKS=$env:MERID_BANKROLL_CONSECUTIVE_LOSS_TICKS" -ForegroundColor Green
    Write-Host "[start_15m] MERID_EXECUTION_DECISION_MAX_AGE_MS=$env:MERID_EXECUTION_DECISION_MAX_AGE_MS" -ForegroundColor Green
    Write-Host "[start_15m] MERID_ASR_COUNTERTREND_MIN_MARKOUTS=$env:MERID_ASR_COUNTERTREND_MIN_MARKOUTS" -ForegroundColor Green
    Write-Host "[start_15m] MERID_PROVISIONAL_MIN_EV_FLOOR_C=$env:MERID_PROVISIONAL_MIN_EV_FLOOR_C" -ForegroundColor Green
    Write-Host "[start_15m] MERID_PROVISIONAL_MIN_EV_C_ETH_YES=$env:MERID_PROVISIONAL_MIN_EV_C_ETH_YES" -ForegroundColor Green
    Write-Host "[start_15m] MERID_PROVISIONAL_MIN_EV_C_SOL_YES=$env:MERID_PROVISIONAL_MIN_EV_C_SOL_YES" -ForegroundColor Green
    Write-Host "[start_15m] MERID_PROVISIONAL_MIN_EV_C_XRP_YES=$env:MERID_PROVISIONAL_MIN_EV_C_XRP_YES" -ForegroundColor Green
    Write-Host "[start_15m] MERID_PROVISIONAL_DAILY_MAX_FILLS_PER_ASSET=$env:MERID_PROVISIONAL_DAILY_MAX_FILLS_PER_ASSET TOTAL=$env:MERID_PROVISIONAL_DAILY_MAX_FILLS_TOTAL YES=$env:MERID_PROVISIONAL_DAILY_MAX_FILLS_YES" -ForegroundColor Green
    Write-Host "[start_15m] MERID_TREND_YES_HI_ENABLED=$env:MERID_TREND_YES_HI_ENABLED" -ForegroundColor Green
    Write-Host "[start_15m] MERID_MANUAL_EMERGENCY_TOKEN=$manualToken" -ForegroundColor Green
    Write-Host "[start_15m] MERID_BREAKER_RELEASE_TOKEN=$breakerToken" -ForegroundColor Green
    Write-Host "[start_15m] legacy_exchange_credentials=$($legacyPresent -join ', ')" -ForegroundColor $(if ($legacyPresent.Count -gt 0) { "Red" } else { "Green" })
    Write-Host "[start_15m] =======================================" -ForegroundColor Green
}

function Remove-LegacyExchangeCredentials {
    $legacy = @(
        "BINANCE_API_KEY", "BINANCE_API_SECRET",
        "COINBASE_API_KEY", "COINBASE_API_SECRET", "COINBASE_CLIENT_API_KEY", "COINBASE_CLIENT_API_SECRET",
        "MERID_COINBASE_API_KEY", "MERID_COINBASE_API_SECRET",
        "KRAKEN_API_KEY", "KRAKEN_PRIVATE_KEY",
        "ALPACA_API_KEY", "ALPACA_API_SECRET",
        "MERID_ALPACA_API_KEY", "MERID_ALPACA_API_SECRET",
        "POLYMARKET_API_KEY", "POLYMARKET_API_SECRET", "POLYMARKET_WALLET_ADDRESS",
        "OKX_API_KEY", "OKX_API_SECRET",
        "BYBIT_API_KEY", "BYBIT_API_SECRET"
    )
    foreach ($var in $legacy) {
        $val = [Environment]::GetEnvironmentVariable($var, "Process")
        if ($val) {
            Remove-Item -Path "env:$var" -ErrorAction SilentlyContinue
            Write-Host "[start_15m] Removed legacy $var from process environment" -ForegroundColor Yellow
        }
    }

    # Fail closed if any legacy credential is still present after removal.
    # This happens when the value is set at user/machine scope and re-inherited,
    # or when a .env file contains it. The persistent source must be cleaned.
    $stillPresent = @()
    foreach ($var in $legacy) {
        if ([Environment]::GetEnvironmentVariable($var, "Process")) {
            $stillPresent += $var
        }
    }
    if ($stillPresent.Count -gt 0) {
        throw "[start_15m] LIVE MODE REFUSED: legacy exchange credentials are still present: $($stillPresent -join ', '). Remove them from the .env file and persistent environment before live trading."
    }
}

# 0.2 Strip legacy exchange credentials from the live 15m process environment.
Remove-LegacyExchangeCredentials

# 0.2a Never allow replay mode in a live trading process. An inherited or stale
# MERID_REPLAY_TAPE would silently switch ingress to a tape and corrupt time math.
@("MERID_REPLAY_TAPE", "MERID_REPLAY_SEED", "MERID_REPLAY_ACTIVE_SOURCES") | ForEach-Object {
    $val = [Environment]::GetEnvironmentVariable($_, "Process")
    if ($val) {
        Remove-Item -Path "env:$_" -ErrorAction SilentlyContinue
        Write-Host "[start_15m] Removed replay env $_ from live process" -ForegroundColor Yellow
    }
}

# 0.3 Canonical environment resolver.
# MERID_ENV=prod is the canonical application mode for this production startup script.
$existingMeridEnv = [Environment]::GetEnvironmentVariable("MERID_ENV", "Process")
if ([string]::IsNullOrWhiteSpace($existingMeridEnv)) {
    $env:MERID_ENV = "prod"
} elseif ($existingMeridEnv.Trim().ToLowerInvariant() -notin ("prod", "production")) {
    throw "[start_15m] LIVE MODE REFUSED: MERID_ENV is '$existingMeridEnv' but must be 'prod' or 'production' for this startup script."
}
Write-Host "[start_15m] MERID_ENV=$($env:MERID_ENV)" -ForegroundColor Cyan

# 1. Risk profile (loop expects kalshi_crypto_15m_v2)
$env:MERID_PROFILE = $Profile
Write-Host "[start_15m] MERID_PROFILE=$($env:MERID_PROFILE)" -ForegroundColor Cyan

# 1.1 Production runtime profile for live Kalshi 15m crypto.
# MERID_PM_PROFILE=production enables production wiring, data guards, and
# fail-closed auth.  It is required for any live 15m crypto run.
$env:MERID_PM_PROFILE = "production"
Write-Host "[start_15m] MERID_PM_PROFILE=$($env:MERID_PM_PROFILE)" -ForegroundColor Cyan

# 1.2 SECURITY: Single-user operator bypass is prohibited when live trading is
# enabled.  Force it off regardless of .env.
$env:MERID_SINGLE_USER_OPERATOR = "0"
Write-Host "[start_15m] MERID_SINGLE_USER_OPERATOR=$($env:MERID_SINGLE_USER_OPERATOR)" -ForegroundColor Cyan

# 1.3 Live trading requires the production WebSocket client (`ws`).
$env:MERID_KALSHI_WS_CLIENT = "ws"
Write-Host "[start_15m] MERID_KALSHI_WS_CLIENT=$($env:MERID_KALSHI_WS_CLIENT)" -ForegroundColor Cyan

# 1.4 Operator directive UPDATED (2026-10-05): the automatic exit policy is
# REQUIRED.  Incident forensics showed MERID_DISABLE_EXIT_POLICY=1 suppressed
# trail + 99c triggers on a realizable 92-99c executable bid and the contract
# settled at zero -- the kill-switch converts profitable marks into
# all-or-nothing settlement exposure.  It must never be set in the live
# startup path again; the unified-sizing daily/weekly loss cap remains
# disabled per the earlier directive (profile already sets
# guardrails.daily_loss_enabled=false).
Remove-Item Env:MERID_DISABLE_EXIT_POLICY -ErrorAction SilentlyContinue
$env:MERID_DISABLE_LOSS_CAP = "1"
$env:MERID_HARD_PROFIT_LOCK_ENABLED = "1"
# 2026-12-22: do not silently overwrite the operator-configured profit-lock
# threshold.  The 97c default keeps winners from being scratched out for a
# penny while preserving the automatic exit policy; .env may tighten it
# explicitly, but this script must not resurrect the stale 90c value.
if ([string]::IsNullOrWhiteSpace($env:MERID_HARD_PROFIT_LOCK_CENTS)) {
    $env:MERID_HARD_PROFIT_LOCK_CENTS = "97"
}
Write-Host "[start_15m] MERID_DISABLE_EXIT_POLICY=(unset) MERID_DISABLE_LOSS_CAP=$($env:MERID_DISABLE_LOSS_CAP) HARD_PROFIT_LOCK=$($env:MERID_HARD_PROFIT_LOCK_ENABLED)@$($env:MERID_HARD_PROFIT_LOCK_CENTS)c" -ForegroundColor Yellow

$env:MERID_ENTRY_MAKER_ENABLED = "1"
Write-Host "[start_15m] MERID_ENTRY_MAKER_ENABLED=$($env:MERID_ENTRY_MAKER_ENABLED) execution_roles=maker+taker (selected by fee-aware strategy)" -ForegroundColor Cyan

# 2. ENABLE live trading.  ALL FOUR latches are required for live; any missing
#    latch demotes to PAPER (orders simulated, not sent).
$env:TRADING_ENABLED = "true"
$env:MERID_PM_TRADING_MODE = "live"
$env:MERID_PM_LIVE_ENABLED = "true"
$env:MERID_ALLOW_LIVE_TRADES = "true"
# CRITICAL 2026-08-14: Re-enable net edge filter.  The previous "disable" allowed
# low/negative edge momentum_fvg signals to execute and lose money.  The filter now
# uses the signal's ev_net_cents or computes canonical edge_cents = (P_true - P_market)*100.
$env:MERID_KALSHI_NET_EDGE_FILTER_ENABLED = "true"
Write-Host "[start_15m] *** LIVE VENUE SELECTED - entries gated by the live runtime state machine (preflight -> LIVE_ENTRIES_ENABLED) ***" -ForegroundColor Red
Write-Host "[start_15m] TRADING_ENABLED=$($env:TRADING_ENABLED)" -ForegroundColor Cyan
Write-Host "[start_15m] MERID_PM_TRADING_MODE=$($env:MERID_PM_TRADING_MODE)" -ForegroundColor Cyan
Write-Host "[start_15m] MERID_PM_LIVE_ENABLED=$($env:MERID_PM_LIVE_ENABLED)" -ForegroundColor Cyan
Write-Host "[start_15m] MERID_ALLOW_LIVE_TRADES=$($env:MERID_ALLOW_LIVE_TRADES)" -ForegroundColor Cyan

# 2.1 PREFLIGHT: live mode requires explicit safety controls.  These must come
#    from the production config source (.env / .env.production / env) and are
#    intentionally fail-closed.  Do not provide silent defaults.
function Get-AutoExecutionModeFromAgentsMd {
    $scriptDir = if ($MyInvocation.MyCommand.Path) { Split-Path -Parent $MyInvocation.MyCommand.Path } else { $PSScriptRoot }
    $agentsPath = Join-Path $scriptDir "AGENTS.md"
    if (-not (Test-Path $agentsPath)) { return 0 }
    try {
        # Use Python for robust parsing; PowerShell regex can backtrack on large files.
        $mode = py -3.11 -c "import re,sys; c=open(r'$agentsPath','r',encoding='utf-8').read(); m=re.search(r'```yaml\s*\n---\s*\n(?P<front>.*?)---\s*\n```', c, re.DOTALL); print(int(re.search(r'auto_execution_mode\s*:\s*(\d+)', m.group('front'), re.DOTALL).group(1))) if m and re.search(r'auto_execution_mode\s*:\s*(\d+)', m.group('front'), re.DOTALL) else print(0)"
        if ($mode -match '^\d+$') { return [int]$mode }
    } catch { }
    return 0
}

$autoExecutionMode = Get-AutoExecutionModeFromAgentsMd
Write-Host "[start_15m] AGENTS.md auto_execution_mode=$autoExecutionMode" -ForegroundColor Cyan

# 2.0 Observe-only resolution (2026-09-14).  AGENTS.md auto_execution_mode is
# the durable operator authorization.  When it is 1, the process must NOT
# default to observe-only; doing so silently contradicted the contract and
# left entries halted after every restart.  An explicit MERID_OBSERVE_ONLY=1
# in the environment/.env still wins (operator emergency read-only mode).
if ([string]::IsNullOrWhiteSpace($env:MERID_OBSERVE_ONLY)) {
    $env:MERID_OBSERVE_ONLY = if ($autoExecutionMode -eq 1) { "0" } else { "1" }
    Write-Host "[start_15m] MERID_OBSERVE_ONLY defaulted to $($env:MERID_OBSERVE_ONLY) from auto_execution_mode=$autoExecutionMode" -ForegroundColor Cyan
}
if ($env:MERID_OBSERVE_ONLY.Trim().ToLowerInvariant() -in @("0", "false", "no")) {
    Write-Host "[start_15m] MERID_OBSERVE_ONLY=0: live entries auto-enable after startup preflight passes." -ForegroundColor Red
} else {
    Write-Host "[start_15m] MERID_OBSERVE_ONLY=$($env:MERID_OBSERVE_ONLY): read-only; live entries stay HALTED (exits/cancels still active)." -ForegroundColor Yellow
}

# 2.0a Kalshi exchange-shard collateral (2026-09-14).  Crypto 15m markets trade
# on exchange shard 2 and Kalshi collateralizes per shard; cash left on shard 0
# gets every entry rejected with insufficient_balance.  Startup preflight moves
# idle cash onto the trading shard (intra-account transfer, never a withdrawal)
# and the loop tops it up.  Set MERID_AUTO_FUND_TRADING_SHARD=0 to fail closed
# instead of transferring.
if ([string]::IsNullOrWhiteSpace($env:MERID_AUTO_FUND_TRADING_SHARD)) { $env:MERID_AUTO_FUND_TRADING_SHARD = "1" }
Write-Host "[start_15m] MERID_AUTO_FUND_TRADING_SHARD=$($env:MERID_AUTO_FUND_TRADING_SHARD)" -ForegroundColor Cyan

if ($env:MERID_PM_TRADING_MODE -eq "live") {
    Require-ExactEnvValue -Name "MERID_REQUIRE_EXIT_PARENTAGE" -Expected "1"
    Require-ExactEnvValue -Name "MERID_EXIT_FIREWALL_OBSERVE_ONLY" -Expected "false"

    # 2026-09-08: AGENTS.md durable operator contract.  When auto_execution_mode
    # is 1, no per-run manual release token is required.  Token checks for
    # explicit manual releases belong in the runtime release API, not startup.
    if ($autoExecutionMode -ne 1) {
        # Production emergency and breaker release tokens must be set and must not be
        # the placeholder values from the template.
        if ([string]::IsNullOrWhiteSpace($env:MERID_MANUAL_EMERGENCY_TOKEN) -or $env:MERID_MANUAL_EMERGENCY_TOKEN -eq "SET_FROM_SECRET_STORE") {
            throw "[start_15m] LIVE MODE REFUSED: MERID_MANUAL_EMERGENCY_TOKEN must be set to a real secret from the secret store."
        }
        if ([string]::IsNullOrWhiteSpace($env:MERID_BREAKER_RELEASE_TOKEN) -or $env:MERID_BREAKER_RELEASE_TOKEN -eq "SET_FROM_SECRET_STORE") {
            throw "[start_15m] LIVE MODE REFUSED: MERID_BREAKER_RELEASE_TOKEN must be set to a real secret from the secret store."
        }
    } else {
        Write-Host "[start_15m] auto_execution_mode=1: skipping per-run startup token check" -ForegroundColor Cyan
    }

    # Circuit breaker must not be disabled.  Observe-only is the canary default
    # and must be explicitly configured.
    if ([Environment]::GetEnvironmentVariable("MERID_CIRCUIT_BREAKER_DISABLED", "Process") -in ("1", "true")) {
        throw "[start_15m] LIVE MODE REFUSED: MERID_CIRCUIT_BREAKER_DISABLED must not be '1' in production."
    }
}

# 3. Kalshi environment and endpoints (use api.elections.kalshi.com per .env configuration)
# Consolidated to single environment variable: MERID_KALSHI_ENV
$env:MERID_KALSHI_ENV = "prod"  # Unified environment variable (prod=demo, prod=live)
$env:KALSHI_USE_DEMO = "false"  # Explicitly disable demo mode for production safety
# 2026-09-02: Use Kalshi's recommended dedicated external Trade API hosts.
# The docs at https://docs.kalshi.com/getting_started/api_environments state
# that external-api.kalshi.com and external-api-ws.kalshi.com are the
# recommended production hosts and support all Kalshi markets, including
# crypto 15-minute markets. The api.elections.kalshi.com legacy host remains
# supported for compatibility only and has shown 10-17s connect/read stalls.
$env:MERID_KALSHI_HTTP_BASE = "https://external-api.kalshi.com/trade-api/v2"
$env:MERID_KALSHI_WS_BASE = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"

# 3.0a Derive the legacy KALSHI_ENV from the canonical MERID_KALSHI_ENV.
# KALSHI_ENV=live is the operational form that the Kalshi client uses to pick
# production endpoints.  MERID_KALSHI_ENV=prod is the canonical setting.
$canonicalKalshi = $env:MERID_KALSHI_ENV.Trim().ToLowerInvariant()
$derivedKalshi = if ($canonicalKalshi -in ("prod", "live")) { "live" } elseif ($canonicalKalshi -eq "demo") { "demo" } else { $canonicalKalshi }
$existingKalshi = [Environment]::GetEnvironmentVariable("KALSHI_ENV", "Process")
if ([string]::IsNullOrWhiteSpace($existingKalshi)) {
    $env:KALSHI_ENV = $derivedKalshi
    Write-Host "[start_15m] KALSHI_ENV=derived-from-MERID_KALSHI_ENV -> $($env:KALSHI_ENV)" -ForegroundColor Cyan
} elseif ($existingKalshi.Trim().ToLowerInvariant() -ne $derivedKalshi) {
    throw "[start_15m] LIVE MODE REFUSED: KALSHI_ENV='$existingKalshi' conflicts with MERID_KALSHI_ENV='$($env:MERID_KALSHI_ENV)' (expected KALSHI_ENV='$derivedKalshi'). Do not set KALSHI_ENV independently; use MERID_KALSHI_ENV."
} else {
    $env:KALSHI_ENV = $existingKalshi
    Write-Host "[start_15m] KALSHI_ENV=$($env:KALSHI_ENV) (consistent with MERID_KALSHI_ENV)" -ForegroundColor Cyan
}

# 3.1 Kalshi API credentials (required for live trading)
# These should be set in your .env file or environment
# Credentials are expected to be already set in environment variables
if (-not $env:KALSHI_LIVE_API_KEY_ID) {
    $env:KALSHI_LIVE_API_KEY_ID = $env:KALSHI_API_KEY_ID
}
if (-not $env:KALSHI_LIVE_PRIVATE_KEY_PATH) {
    $env:KALSHI_LIVE_PRIVATE_KEY_PATH = $env:KALSHI_PRIVATE_KEY_PATH
}

# 3.1a Mirror the live credentials to the canonical Kalshi credential names used by
# merid.settings and the settlement poller.  This ensures the settlement poller and
# balance fetcher can find credentials when only the KALSHI_LIVE_* variants are set.
if (-not $env:KALSHI_API_KEY_ID) {
    $env:KALSHI_API_KEY_ID = $env:KALSHI_LIVE_API_KEY_ID
}
if (-not $env:KALSHI_PRIVATE_KEY_PATH) {
    $env:KALSHI_PRIVATE_KEY_PATH = $env:KALSHI_LIVE_PRIVATE_KEY_PATH
}

Write-Host "[start_15m] MERID_KALSHI_ENV=$($env:MERID_KALSHI_ENV)" -ForegroundColor Cyan
Write-Host "[start_15m] KALSHI_USE_DEMO=$($env:KALSHI_USE_DEMO)" -ForegroundColor Cyan
Write-Host "[start_15m] MERID_KALSHI_HTTP_BASE=$($env:MERID_KALSHI_HTTP_BASE)" -ForegroundColor Cyan
Write-Host "[start_15m] MERID_KALSHI_WS_BASE=$($env:MERID_KALSHI_WS_BASE)" -ForegroundColor Cyan
if ($env:KALSHI_LIVE_API_KEY_ID) {
    Write-Host "[start_15m] KALSHI_LIVE_API_KEY_ID=$($env:KALSHI_LIVE_API_KEY_ID.Substring(0, [Math]::Min(8, $env:KALSHI_LIVE_API_KEY_ID.Length)))****" -ForegroundColor Cyan
} else {
    Write-Host "[start_15m] KALSHI_LIVE_API_KEY_ID=NOT_SET" -ForegroundColor Yellow
}
Write-Host "[start_15m] KALSHI_LIVE_PRIVATE_KEY_PATH=$($env:KALSHI_LIVE_PRIVATE_KEY_PATH)" -ForegroundColor Cyan

# 4. Enable 15M loop diagnostic logging for debugging
$env:MERID_LOOP_DIAG_FILE = "1"
Write-Host "[start_15m] MERID_LOOP_DIAG_FILE=$($env:MERID_LOOP_DIAG_FILE) - loop diagnostics enabled" -ForegroundColor Cyan

# 4b. Cycle-hang faulthandler threshold. Default 150s only catches near-total
# freezes; production has shown ~60-100s event-loop starvations (fills-poller
# wake lag, 55s reconciler snapshot timeouts) that slip under it. 80s stays
# above the 75s legitimate cycle timeout while capturing those stalls to
# logs/faulthandler_dump.log.
$env:MERID_GRID_CYCLE_HANG_DUMP_S = "80"
Write-Host "[start_15m] MERID_GRID_CYCLE_HANG_DUMP_S=$($env:MERID_GRID_CYCLE_HANG_DUMP_S) - stall dumps at 80s" -ForegroundColor Cyan

# 4c. Periodic faulthandler stack sampler -- DISABLED 2026-10-13: correlates
# with three python311.dll 0xc0000005 crashes that day (WER event 1000, dump
# file write timestamp = crash second). CORRECTION 2026-10-28: the unsafe
# mechanism was dump_traceback_later, not a plain Python thread -- its C
# watchdog walks every thread's frame chain WITHOUT the GIL and dereferences
# recycled frames on busy threads (stable fault offset, crashes persisted
# 10/14-10/28 after this sampler was off). All dump_traceback_later call
# sites are now replaced by merid.utils.stack_dump_timer.StackDumpTimer,
# which issues faulthandler.dump_traceback from a GIL-holding Python thread.
# This env-gated sampler stays off anyway -- belt and suspenders.
$env:MERID_FH_PERIODIC_DUMP_S = "0"
Write-Host "[start_15m] MERID_FH_PERIODIC_DUMP_S=$($env:MERID_FH_PERIODIC_DUMP_S) - periodic stack sampler DISABLED (crash risk)" -ForegroundColor Cyan

# 5. CF Benchmarks RTI adapter is the canonical live settlement source.
$env:MERID_CFB_RTI_ADAPTER = "true"
Write-Host "[start_15m] MERID_CFB_RTI_ADAPTER=$($env:MERID_CFB_RTI_ADAPTER) - CF Benchmarks RTI enabled" -ForegroundColor Cyan

# 6. Arbitrage and market making are controlled by the profile
# (kalshi_crypto_15m_v2.yaml).  No hard override here.

# 6. Risk Management Configuration
# DEPRECATED: Environment variable overrides removed in favor of unified risk management
# All risk limits are now configured in config/risk_limits.yaml (single source of truth)
# UnifiedRiskManager reads from this file and enforces all risk checks
Write-Host "[start_15m] Risk limits configured in config/risk_limits.yaml (UnifiedRiskManager)" -ForegroundColor Cyan

# CRITICAL FIX: Disable deprecated GlobalRiskGuard for kalshi_crypto_15m_v2
# The legacy GlobalRiskGuard uses 0.5% cycle cap which is too restrictive for micro accounts
# The risk envelope provides proper risk management with per-asset caps and drawdown tracking
$env:MERID_DISABLE_SHARED_RISK_GUARD = "true"
Write-Host "[start_15m] MERID_DISABLE_SHARED_RISK_GUARD=$($env:MERID_DISABLE_SHARED_RISK_GUARD) - using risk envelope only" -ForegroundColor Cyan

# 2026-07-16: MAX_CYCLE_RISK_PCT REMOVED (percentage-based allocation PRUNED)
# The $2.50 global slot allocator (MERID_FIXED_EXPOSURE_CAP_USD, default 2.50) is the
# single source of truth for exposure. GlobalExecutionGuard is deprecated (import-blocked).
Write-Host "[start_15m] Exposure model: fixed `$2.50 global slot allocator (percentage caps disabled)" -ForegroundColor Cyan

# Market making and correlation tracking are controlled by profile config (kalshi_crypto_15m_v2.yaml)
# These are already enabled in the profile config

# CRITICAL FIX: Event loop policy is now set inside main_15m_lean.py
# This ensures it's set in the same process that runs uvicorn
$env:PYTHONUNBUFFERED = "1"
Write-Host "[start_15m] Event loop policy will be set inside main_15m_lean.py" -ForegroundColor Cyan

Write-StartupFingerprint

Write-Host "[start_15m] Launching server on http://${ServerHost}:${Port}" -ForegroundColor Cyan
Write-Host "[start_15m] Startup is handled by FastAPI lifespan events - no health watcher needed" -ForegroundColor Green
Write-Host "[start_15m] ---- server logs below ----" -ForegroundColor Yellow



# Start the server - FastAPI lifespan will handle startup automatically
# Use --log-level info (less verbose than debug)
# CRITICAL FIX: Remove --log-config to prevent interference with lifespan event
# CRITICAL FIX: Remove --reload after clearing __pycache__ to force fresh import
# CRITICAL FIX: Remove --lifespan on (redundant - app already has lifespan defined)
if ($DryRun) {
    Write-Host "[start_15m] Dry-run complete. Server was NOT started." -ForegroundColor Green
    exit 0
}

$env:PYTHONUNBUFFERED = "1"
$ErrorActionPreference = "Continue"
# Prefer the project virtualenv so the exact package set is used.
# 2026-11-04: bypass the .venv redirector (bpo-35797 / joblib pattern).  The
# redirector wraps its child in a Job Object with KILL_ON_JOB_CLOSE, so any
# redirector-side exit kernel-kills the real interpreter with NO ExitProcess
# or WER event -- the silent-death signature observed on live workers.
# Launching sys._base_executable with __PYVENV_LAUNCHER__=<venv python> gives
# identical venv site-packages semantics without the shim or the job chain.
$venvPython = ".\.venv\Scripts\python.exe"
$python = "py"
if (Test-Path $venvPython) {
    $venvPythonAbs = (Resolve-Path $venvPython).Path
    $baseExe = ((& $venvPythonAbs -c "import sys; print(sys._base_executable)" 2>$null) | Select-Object -Last 1)
    if ($LASTEXITCODE -eq 0 -and $baseExe -and (Test-Path $baseExe.Trim())) {
        $env:__PYVENV_LAUNCHER__ = $venvPythonAbs
        $env:VIRTUAL_ENV = (Resolve-Path ".\.venv").Path
        $python = $baseExe.Trim()
        Write-Host "[start_15m] bypassing venv redirector: base=$python (removes job-object silent-kill chain)" -ForegroundColor Cyan
    } else {
        $python = $venvPython
        Write-Host "[start_15m] WARN: base executable unresolved; falling back to venv redirector" -ForegroundColor Yellow
    }
}
# 2026-12-19: RTI tick archiver supervision.  The standalone collector
# (scripts/rti_archiver.py -> data/cf_rti_ticks.db) feeds settlement-replay
# and parameter-sweep measurement (doom-salvage etc.).  It died silently on
# 2026-12-11 and stayed dead 8 days because nothing restarted it -- no
# trading impact (the live path reads RTI fresh), but measurement coverage
# silently stopped.  Relaunch it here whenever it is not running; use the
# same base-python resolution as uvicorn so it does not inherit the venv
# redirector job-object kill chain either.
$archiverRunning = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match 'rti_archiver\.py' } |
    Select-Object -First 1
if ($archiverRunning) {
    Write-Host "[start_15m] rti_archiver already running (PID $($archiverRunning.ProcessId))" -ForegroundColor DarkGreen
} else {
    try {
        $archiverLog = Join-Path "logs" "rti_archiver_console.log"
        $archiverProc = Start-Process -FilePath $python -ArgumentList @("scripts\rti_archiver.py") -NoNewWindow -PassThru `
            -RedirectStandardOutput $archiverLog -RedirectStandardError "$archiverLog.err"
        Write-Host "[start_15m] rti_archiver launched: pid=$($archiverProc.Id) -> $archiverLog" -ForegroundColor Green
    } catch {
        Write-Host "[start_15m] WARN: rti_archiver launch failed: $_" -ForegroundColor Yellow
    }
}
# 2026-12-25: external evidence-refresh worker supervision.  The worker owns
# the IO/CPU-heavy extraction and artifact rebuild outside the trading server's
# Python GIL.  If the boot-time launch fails, keep the in-process exporter as a
# fallback for this boot; the shared singleton lock prevents overlap if the
# server watchdog later succeeds in spawning the external worker.
$evidenceWorkerEnabled = $false
$evidenceWorkerEnabledRaw = [Environment]::GetEnvironmentVariable("MERID_LIVE_EVIDENCE_WORKER_ENABLED", "Process")
if ($evidenceWorkerEnabledRaw) {
    $evidenceWorkerEnabled = @("1", "true", "yes", "on") -contains $evidenceWorkerEnabledRaw.Trim().ToLowerInvariant()
}
$evidenceWorkerActive = $false
if ($evidenceWorkerEnabled) {
    $evidenceWorkerRunning = Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'evidence_refresh_worker\.py' } |
        Select-Object -First 1
    if ($evidenceWorkerRunning) {
        Write-Host "[start_15m] evidence_refresh_worker already running (PID $($evidenceWorkerRunning.ProcessId))" -ForegroundColor DarkGreen
        $evidenceWorkerActive = $true
    } else {
        try {
            $evidenceWorkerLog = Join-Path "logs" "evidence_refresh_worker_console.log"
            $evidenceWorkerProc = Start-Process -FilePath $python -ArgumentList @("scripts\evidence_refresh_worker.py") -NoNewWindow -PassThru `
                -RedirectStandardOutput $evidenceWorkerLog -RedirectStandardError "$evidenceWorkerLog.err"
            Start-Sleep -Milliseconds 1500
            if ($evidenceWorkerProc.HasExited) {
                Write-Host "[start_15m] WARN: evidence_refresh_worker exited immediately (code $($evidenceWorkerProc.ExitCode)); in-process fallback remains armed" -ForegroundColor Yellow
            } else {
                Write-Host "[start_15m] evidence_refresh_worker launched: pid=$($evidenceWorkerProc.Id) -> $evidenceWorkerLog" -ForegroundColor Green
                $evidenceWorkerActive = $true
            }
        } catch {
            Write-Host "[start_15m] WARN: evidence_refresh_worker launch failed: $_" -ForegroundColor Yellow
        }
    }
}
$existingInProcessRefresh = [Environment]::GetEnvironmentVariable("MERID_LIVE_EVIDENCE_IN_PROCESS_REFRESH", "Process")
$inProcessRefreshDisabled = $false
if ($existingInProcessRefresh) {
    $inProcessRefreshDisabled = @("0", "false", "no", "off") -contains $existingInProcessRefresh.Trim().ToLowerInvariant()
}
if ($evidenceWorkerEnabled -and $evidenceWorkerActive -and $inProcessRefreshDisabled) {
    Write-Host "[start_15m] evidence refresh externalized in strict mode: in-process fallback disabled by env" -ForegroundColor Cyan
} else {
    if ($evidenceWorkerEnabled -and -not $evidenceWorkerActive) {
        Write-Host "[start_15m] WARN: evidence worker unavailable; falling back to in-process refresh for this boot" -ForegroundColor Yellow
    }
    if ($inProcessRefreshDisabled) {
        Write-Host "[start_15m] WARN: MERID_LIVE_EVIDENCE_IN_PROCESS_REFRESH was disabled without an active worker; overriding to preserve evidence freshness" -ForegroundColor Yellow
    }
    $env:MERID_LIVE_EVIDENCE_IN_PROCESS_REFRESH = "1"
    if ($evidenceWorkerEnabled -and $evidenceWorkerActive) {
        Write-Host "[start_15m] evidence refresh externalized: worker owns the singleton lock; in-process fallback remains armed behind it" -ForegroundColor Cyan
    }
}
# Launch via Start-Process -PassThru so the serving PID is recorded in the
# fingerprint trail (previously the blocking call gave us no PID until exit).
$uvicornArgs = @("-m","uvicorn","web.main_15m_lean:app","--host","$ServerHost","--port","$Port","--log-level","info")
# 2026-10-29: durable console capture -- the 10/29 crash-loop died silently
# five times ~30-60s after RSA auth with no artifact anywhere: -NoNewWindow
# sent all child output to the console window only, so interpreter-level
# failures (import/DLL crashes, deaths before faulthandler.enable, external
# kills) left nothing.  Redirect stdout/stderr to timestamped files under
# logs\ so every launch attempt is auditable.  PYTHONUNBUFFERED=1 above
# keeps these files current; in-app faulthandler_dump.log still handles
# Python-level fatal signals inside the lifespan.
$consoleStamp = Get-Date -Format "yyyyMMdd_HHmmss"
$stdoutLog = Join-Path "logs" "server_console_${consoleStamp}.out.log"
$stderrLog = Join-Path "logs" "server_console_${consoleStamp}.err.log"
$proc = Start-Process -FilePath $python -ArgumentList $uvicornArgs -NoNewWindow -PassThru `
    -RedirectStandardOutput $stdoutLog -RedirectStandardError $stderrLog
Write-Host "[start_15m] uvicorn launched: pid=$($proc.Id) exe=$((Resolve-Path $python -ErrorAction SilentlyContinue).Path) at $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" -ForegroundColor Green
Write-Host "[start_15m] child streams -> $stdoutLog | $stderrLog" -ForegroundColor Green
$proc.WaitForExit()
# 2026-09-23: capture the exit path -- the server has died silently twice with
# no traceback.  If uvicorn exits cleanly we get its code here; if this line
# never appears in the console log, the process was terminated externally.
$exitCode = $proc.ExitCode
Write-Host "[start_15m] uvicorn process exited: LASTEXITCODE=$exitCode at $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" -ForegroundColor Red
# 2026-10-29: durable lifecycle record -- survives the console itself dying.
# One JSONL row per server exit: pid, exit code, captured stream paths, and
# the stderr tail so a crash-loop leaves diagnosis on disk.
try {
    $stderrTail = (Get-Content $stderrLog -Tail 5 -ErrorAction SilentlyContinue) -join " | "
    $lifecycle = [ordered]@{
        ts         = (Get-Date).ToUniversalTime().ToString("o")
        event      = "server_process_exit"
        pid        = $proc.Id
        exit_code  = $exitCode
        stdout_log = $stdoutLog
        stderr_log = $stderrLog
        stderr_tail = $stderrTail
        run_id     = $env:MERID_RUN_ID
    }
    Add-Content -Path (Join-Path "logs" "server_lifecycle.jsonl") -Value ($lifecycle | ConvertTo-Json -Compress)
} catch {
    Write-Host "[start_15m] lifecycle record write failed: $_" -ForegroundColor Yellow
}
