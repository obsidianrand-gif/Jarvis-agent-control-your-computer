# requires -Version 5.1
<#
.SYNOPSIS
  Remove the per-user JARVIS Windows Companion logon task.
.DESCRIPTION
  This does not remove Tailscale, Python, the agent files, or any configuration/secrets.
  Review and remove those separately if desired.
#>
[CmdletBinding()]
param([string]$TaskName = "JARVIS Windows Companion")

$ErrorActionPreference = "Stop"
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($null -eq $task) {
    Write-Host "No per-user task named '$TaskName' is installed."
    return
}
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Host "Removed per-user logon task: $TaskName"
