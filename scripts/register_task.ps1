# Register run_morning.bat in Windows Task Scheduler (daily 7:00, task "GyakusanMorning").
# An existing task with the same name is overwritten.
# Keep this file ASCII only (Windows PowerShell 5.1 misreads UTF-8 without BOM).
$ErrorActionPreference = 'Stop'

$bat = Join-Path $PSScriptRoot 'run_morning.bat'
$root = Split-Path -Parent $PSScriptRoot

$action = New-ScheduledTaskAction -Execute "`"$bat`"" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Daily -At '07:00'
# Run later if the PC was off at 7:00, also on battery, and stop a stuck run after 1 hour.
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 1)

Register-ScheduledTask -TaskName 'GyakusanMorning' -Action $action -Trigger $trigger `
    -Settings $settings -Force | Out-Null

Write-Output "Registered task GyakusanMorning (daily 07:00): $bat"
