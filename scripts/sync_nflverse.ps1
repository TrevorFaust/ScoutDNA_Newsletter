param(
    [switch]$RostersOnly,
    [switch]$DepthOnly,
    [switch]$CoachingOnly,
    [switch]$DraftOnly,
    [switch]$UsageOnly,
    [switch]$SkipCompose
)

$Root = Split-Path $PSScriptRoot -Parent
$Pipeline = Join-Path $Root "pipeline"
$VenvPython = Join-Path $Pipeline ".venv\Scripts\python.exe"
$LogDir = Join-Path $Root "logs"
if (-not (Test-Path $LogDir)) { New-Item -ItemType Directory -Path $LogDir | Out-Null }

$tz = [System.TimeZoneInfo]::FindSystemTimeZoneById("Pacific Standard Time")
$nowPt = [System.TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, $tz)
$isTuesdayPt = $nowPt.DayOfWeek -eq [DayOfWeek]::Tuesday
$today = $nowPt.ToString("yyyy-MM-dd")
$LogFile = Join-Path $LogDir "nflverse_sync_$today.log"

function Write-Status([string]$Status, [string]$Detail) {
    $line = "[{0}] STATUS {1} {2} {3}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Status, $today, $Detail
    Add-Content -Path $LogFile -Value $line
    Write-Host $line
}

if (-not (Test-Path $VenvPython)) {
    Write-Status "failed" "missing-venv"
    exit 1
}

Push-Location $Pipeline
try {
    $pyArgs = @("-m", "src.run_sync_nflverse")
    if ($RostersOnly) { $pyArgs += "--rosters-only" }
    if ($DepthOnly) { $pyArgs += "--depth-only" }
    if ($CoachingOnly) { $pyArgs += "--coaching-only" }
    if ($DraftOnly) { $pyArgs += "--draft-only" }
    if ($UsageOnly) { $pyArgs += "--usage-only" }
    & $VenvPython -m src.run_with_recovery --label "nflverse sync" -- $VenvPython @pyArgs *>> $LogFile
    if ($LASTEXITCODE -ne 0) {
        Write-Status "failed" "sync-exited-$LASTEXITCODE"
        exit $LASTEXITCODE
    }
} finally {
    Pop-Location
}

function Test-CollectDone {
    $latest = Get-ChildItem $LogDir -Filter "daily_collect_*.log" -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending |
        Select-Object -First 1
    if (-not $latest) { return $false }
    if ($latest.LastWriteTime.Date -ne $nowPt.Date) { return $false }
    $tail = (Get-Content $latest.FullName -Tail 8) -join "`n"
    return $tail -match "Done\."
}

$partial = $RostersOnly -or $DepthOnly -or $CoachingOnly -or $DraftOnly
if (-not $SkipCompose -and $isTuesdayPt -and -not $partial -and -not (Test-CollectDone)) {
    Write-Status "failed" "collect-not-finished"
    exit 1
}
if (-not $SkipCompose -and $isTuesdayPt -and -not $partial) {
    Write-Status "composing" "weekly"
    $compose = Join-Path $PSScriptRoot "compose_weekly.ps1"
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $compose -Date $today *>> $LogFile
    if ($LASTEXITCODE -ne 0) {
        Write-Status "failed" "compose-exited-$LASTEXITCODE"
        exit $LASTEXITCODE
    }
    Write-Status "done" "weekly"
} else {
    Write-Status "done" "sync-only"
}
