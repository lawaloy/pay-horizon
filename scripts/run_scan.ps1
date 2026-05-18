#requires -Version 5.1
<#
.SYNOPSIS
  Run `payhorizon scan` reliably on Windows (default: own process + combined log).

.DESCRIPTION
  The profile YAML selects repository, adapter (language/stack), and runtime — this
  script does not hardcode a stack.

  By default, starts the scan in a separate hidden `cmd` process so it survives
  IDE shells and streams stdout/stderr into one log file (`PYTHONUNBUFFERED=1`
  for timely writes). A second run against the same profile output while the
  first is active is rejected by `payhorizon scan` (lock file next to the JSONL).
  Use `-Foreground` to run in the current window instead.

.PARAMETER Profile
  Path to the scan profile YAML. If relative, resolved from the repository root
  (parent of `scripts/`).

.PARAMETER LogPath
  Log file path. If relative, resolved from the repository root. Default:
  `scan_run.log`. Ignored when `-Foreground` is set.

.PARAMETER Foreground
  Run in the current console instead of a separate process.

.PARAMETER ScanArgs
  Extra CLI flags after `--profile`, e.g. `--resume`, `--skip-doctor`.
  Example: .\scripts\run_scan.ps1 profiles/foo/changed_tests.yaml --resume

.EXAMPLE
  .\scripts\run_scan.ps1 profiles/mastodon/changed_tests.yaml

.EXAMPLE
  .\scripts\run_scan.ps1 profiles/mastodon/changed_tests.yaml -LogPath outputs/last_scan.log

.EXAMPLE
  .\scripts\run_scan.ps1 profiles/mastodon/changed_tests.yaml -Foreground --resume
#>
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string] $Profile,

    [string] $LogPath = "",

    [switch] $Foreground,

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $ScanArgs
)

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$venvPy = Join-Path $repoRoot ".venv\Scripts\python.exe"
$python = if (Test-Path -LiteralPath $venvPy) { $venvPy } else { "python" }

$profilePath = if ([System.IO.Path]::IsPathRooted($Profile)) {
    (Resolve-Path -LiteralPath $Profile).Path
} else {
    $rel = Join-Path $repoRoot $Profile
    if (-not (Test-Path -LiteralPath $rel)) {
        throw "Profile not found: $rel"
    }
    (Resolve-Path -LiteralPath $rel).Path
}

if (-not $LogPath) {
    $LogPath = Join-Path $repoRoot "scan_run.log"
} elseif (-not [System.IO.Path]::IsPathRooted($LogPath)) {
    $LogPath = Join-Path $repoRoot $LogPath
}
$LogPath = [System.IO.Path]::GetFullPath($LogPath)

function Format-CmdToken([string] $s) {
    if ($null -eq $s) { return '""' }
    if ($s -match '[\s"]') {
        return '"' + ($s -replace '"', '""') + '"'
    }
    return $s
}

$scanTokens = @(
    (Format-CmdToken $python),
    "-u",
    "-m", "payhorizon.cli", "scan", "--profile", (Format-CmdToken $profilePath)
)
foreach ($t in $ScanArgs) {
    $scanTokens += (Format-CmdToken $t)
}
$scanPart = ($scanTokens -join " ")

if ($Foreground) {
    $env:PYTHONUNBUFFERED = "1"
    Push-Location $repoRoot
    try {
        $pyArgs = @("-u", "-m", "payhorizon.cli", "scan", "--profile", $profilePath) + $ScanArgs
        & $python @pyArgs
    } finally {
        Pop-Location
    }
} else {
    $logTok = Format-CmdToken $LogPath
    $inner = "cd /d $(Format-CmdToken $repoRoot) && set PYTHONUNBUFFERED=1 && $scanPart > $logTok 2>&1"
    Start-Process -FilePath "cmd.exe" -ArgumentList @("/c", $inner) -WorkingDirectory $repoRoot `
        -WindowStyle Hidden
    Write-Host "Scan started. Log: $LogPath"
}
