<#
.SYNOPSIS
Stops the AI engine's service with the drain and reports whether the engine drained.

.DESCRIPTION
WinSW sends Ctrl+C; the engine stops taking jobs, finishes or fails the running ones, sends
their callbacks and logs stateless.drained. This waits up to 195 s (the stop timeout plus
15 s). If the log does not show stateless.drained for this stop, WinSW had to kill it.

.EXAMPLE
.\Stop-AiEngine.ps1 -Root D:\ai-engine
#>
[CmdletBinding()]
param([string]$Root)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'AiEngine.Common.ps1')

try {
    Test-Elevated
    $files = Get-EngineFiles (Resolve-EngineRoot $Root $PSScriptRoot)
    $drained = Stop-EngineService $files.Logs
    if ($null -eq $drained) { Write-Host "$ServiceName is not running." }
}
catch {
    Write-Host "Stop failed: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
exit 0
