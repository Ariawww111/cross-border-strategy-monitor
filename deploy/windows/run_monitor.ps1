<#
.SYNOPSIS
    Windows Task Scheduler wrapper script for Platform Strategy Monitor Agent.
.DESCRIPTION
    Activates the repository .venv, configures UTF-8 output and PYTHONPATH, executes
    `python -m strategy_monitor run`, logs output under data\logs\, and propagates
    the exact exit code back to Windows Task Scheduler.
#>
[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PYTHONUTF8 = "1"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$LogDir = Join-Path $RepoRoot "data\logs"

if (-not (Test-Path $PythonExe)) {
    Write-Error "Virtual environment Python not found at: $PythonExe"
    exit 2
}

if (-not (Test-Path $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

$DateStamp = Get-Date -Format "yyyyMMdd"
$LogFile = Join-Path $LogDir "scheduler_$DateStamp.log"
$StartBanner = "=== [$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] Starting strategy_monitor run ==="
Add-Content -Path $LogFile -Value $StartBanner -Encoding UTF8

Push-Location $RepoRoot
try {
    $env:PYTHONPATH = Join-Path $RepoRoot "src"
    $CmdArgs = @("-m", "strategy_monitor", "run")
    if ($ExtraArgs) {
        $CmdArgs += $ExtraArgs
    }

    & $PythonExe @CmdArgs 2>&1 | ForEach-Object {
        $line = $_.ToString()
        Add-Content -Path $LogFile -Value $line -Encoding UTF8
        Write-Output $line
    }
    $ExitCode = $LASTEXITCODE
}
finally {
    Pop-Location
}

$EndBanner = "=== [$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] Finished with exit code: $ExitCode ==="
Add-Content -Path $LogFile -Value $EndBanner -Encoding UTF8
exit $ExitCode
