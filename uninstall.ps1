# Removes the scheduled reminder and the installed skill. Keeps your config, state and manifests.
[CmdletBinding(SupportsShouldProcess)]
param([string]$TaskName = 'Inbox Sweep Reminder')
$ErrorActionPreference = 'Stop'
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    if ($PSCmdlet.ShouldProcess($TaskName, 'Remove scheduled task')) { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false }
}
$skill = Join-Path $env:USERPROFILE '.claude\skills\inbox-sweep\SKILL.md'
if ((Test-Path -LiteralPath $skill) -and $PSCmdlet.ShouldProcess($skill, 'Remove installed skill')) {
    Remove-Item -LiteralPath $skill
}
