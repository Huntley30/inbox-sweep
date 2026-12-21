# Registers the weekday reminder and installs the skill for the current user. No admin needed.
# Preview without changing anything:  .\install.ps1 -WhatIf
[CmdletBinding(SupportsShouldProcess)]
param([string]$TaskName = 'Inbox Sweep Reminder')
$ErrorActionPreference = 'Stop'
$cfgPath = Join-Path $PSScriptRoot 'config.local.json'
if (-not (Test-Path -LiteralPath $cfgPath)) { throw 'Copy config.example.json to config.local.json and edit it first.' }
$cfg = Get-Content -LiteralPath $cfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
$python = (Get-Command python).Source
$pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonw)) { throw "pythonw.exe not found next to $python" }

$skillDir = Join-Path $env:USERPROFILE '.claude\skills\inbox-sweep'
if ($PSCmdlet.ShouldProcess($skillDir, 'Install skill')) {
    New-Item -ItemType Directory -Force $skillDir | Out-Null
    $text = [IO.File]::ReadAllText("$PSScriptRoot\skill\inbox-sweep\SKILL.md").Replace('{{REPO}}', $PSScriptRoot)
    [IO.File]::WriteAllText("$skillDir\SKILL.md", $text)
}
if ($PSCmdlet.ShouldProcess($TaskName, "Schedule weekdays at $($cfg.cadence.time)")) {
    $action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$PSScriptRoot\reminder.py`"" -WorkingDirectory $PSScriptRoot
    $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $cfg.cadence.time
    # StartWhenAvailable: catches up after sleep or a missed day.
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 3)
    $who = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $who `
        -Description 'Checks a saved date and offers a Downloads cleanup when due.' | Out-Null
    & $python "$PSScriptRoot\reminder.py" --status
}
