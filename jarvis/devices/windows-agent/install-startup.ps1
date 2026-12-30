# requires -Version 5.1
<#
.SYNOPSIS
  Install JARVIS Windows Companion as a per-user logon task (no administrator required).
.DESCRIPTION
  The task runs pythonw.exe with RunLevel Limited. It does not create a Windows service,
  does not store credentials, and does not change firewall or Tailscale configuration.
  Configure JARVIS_* user environment variables or a user-only .env beside server.py first.
#>
[CmdletBinding()]
param(
    [string]$PythonDirectory = "$env:LOCALAPPDATA\Programs\Python\Python312",
    [string]$AgentDirectory = $PSScriptRoot,
    [string]$TaskName = "JARVIS Windows Companion",
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$pythonw = Join-Path $PythonDirectory "pythonw.exe"
$server = Join-Path $AgentDirectory "server.py"
if (-not (Test-Path -LiteralPath $pythonw -PathType Leaf)) {
    throw "pythonw.exe not found at $pythonw; pass -PythonDirectory with Python 3.12."
}
if (-not (Test-Path -LiteralPath $server -PathType Leaf)) {
    throw "Agent entry point not found: $server"
}
$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($null -ne $existing -and -not $Force) {
    throw "Task '$TaskName' already exists; inspect it or pass -Force to replace it."
}

$action = New-ScheduledTaskAction `
    -Execute $pythonw `
    -Argument ('"{0}"' -f $server) `
    -WorkingDirectory $AgentDirectory
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$principal = New-ScheduledTaskPrincipal `
    -User $env:USERNAME `
    -LogonType Interactive `
    -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -DisallowStartIfOnBatteries $false `
    -StopIfGoingOnBatteries $false
$task = New-ScheduledTask -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Description "JARVIS normal-user Windows companion"
Register-ScheduledTask -TaskName $TaskName -InputObject $task -Force:$Force |
    Out-Null
Write-Host "Installed per-user logon task: $TaskName (Limited token; no credentials stored)."
