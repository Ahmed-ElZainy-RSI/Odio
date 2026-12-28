<#
.SYNOPSIS
Starts the AI engine's service and waits until /ready answers 200 over HTTPS (up to 60 s).

.EXAMPLE
.\Start-AiEngine.ps1 -Root D:\ai-engine
#>
[CmdletBinding()]
param([string]$Root)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'AiEngine.Common.ps1')

try {
    Test-Elevated
    $files = Get-EngineFiles (Resolve-EngineRoot $Root $PSScriptRoot)
    $port = Get-SavedPort $files
    if ($null -eq $port) { throw "$($files.PortsJson) is missing: run Deploy-AiEngine.ps1 first." }
    Start-EngineService $files $port
}
catch {
    Write-Host "Start failed: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
exit 0
