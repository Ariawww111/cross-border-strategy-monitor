<#
.SYNOPSIS
    Register or unregister the daily Windows Scheduled Task for Platform Strategy Monitor Agent.
.DESCRIPTION
    Configures a daily Windows Task Scheduler job (default 08:30) with:
      - WakeToRun = $true (wake computer from sleep to run)
      - StartWhenAvailable = $true (run ASAP after missed scheduled start)
      - AllowStartIfOnBatteries & DontStopIfGoingOnBatteries = $true
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File deploy\windows\register_task.ps1 -RunTime "08:30"
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File deploy\windows\register_task.ps1 -Unregister
#>
[CmdletBinding()]
param(
    [string]$TaskName = "CrossBorderStrategyMonitorDaily",
    [string]$RunTime = "08:30",
    [switch]$Unregister
)

$ErrorActionPreference = "Stop"

if ($Unregister) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -ne $existing) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Output "Unregistered scheduled task: $TaskName"
    } else {
        Write-Output "Scheduled task not found: $TaskName"
    }
    exit 0
}

if ($RunTime -notmatch '^([01]\d|2[0-3]):([0-5]\d)$') {
    Write-Error "Invalid -RunTime format '$RunTime'. Expected 24-hour HH:MM (e.g., 08:30)."
    exit 1
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$RunnerScript = Join-Path $PSScriptRoot "run_monitor.ps1"
if (-not (Test-Path $RunnerScript)) {
    Write-Error "Runner script not found: $RunnerScript"
    exit 1
}

$ActionArgs = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$RunnerScript`""
$Action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument $ActionArgs `
    -WorkingDirectory $RepoRoot

$Trigger = New-ScheduledTaskTrigger -Daily -At $RunTime

$Settings = New-ScheduledTaskSettingsSet `
    -WakeToRun `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 20) `
    -MultipleInstances IgnoreNew

$Principal = New-ScheduledTaskPrincipal `
    -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive `
    -RunLevel Limited

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Settings $Settings `
    -Principal $Principal `
    -Description "Daily cross-border e-commerce platform strategy monitor (TikTok Shop / Lazada / Temu / SHEIN / Shopee)" `
    -Force | Out-Null

$Registered = Get-ScheduledTask -TaskName $TaskName
$Info = Get-ScheduledTaskInfo -TaskName $TaskName

Write-Output "Registered Windows Scheduled Task successfully:"
Write-Output ("  TaskName          : {0}" -f $Registered.TaskName)
Write-Output ("  State             : {0}" -f $Registered.State)
Write-Output ("  Daily RunTime     : {0}" -f $RunTime)
Write-Output ("  WakeToRun         : {0}" -f $Registered.Settings.WakeToRun)
Write-Output ("  StartWhenAvailable: {0}" -f $Registered.Settings.StartWhenAvailable)
Write-Output ("  NextRunTime       : {0}" -f $Info.NextRunTime)
Write-Output ("  WorkingDirectory  : {0}" -f $RepoRoot)
