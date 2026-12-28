<#
.SYNOPSIS
Installs the AI engine from a release zip on Windows Server (kept for compatibility).

.DESCRIPTION
Deploy-AiEngine.ps1 is the one command that installs, updates and rolls back: it also picks
the engine's own port, makes its certificate and opens its firewall rule. This script keeps
the two entry points of the first kit:

  -Prepare -Root <folder>   creates the install folder and its services\ folder, closed to
                            everyone but Administrators and SYSTEM, so that host.toml (which
                            holds every secret) is written into a folder that is already locked.
  -Zip <zip> -HostConfig    runs Deploy-AiEngine.ps1 with the same arguments.

The installer functions live in AiEngine.Common.ps1, shared by every script of the kit.

.EXAMPLE
.\Install-AiEngine.ps1 -Prepare -Root D:\ai-engine

.EXAMPLE
.\Install-AiEngine.ps1 -Zip .\ai-engine-0.2.0-abc1234-win-amd64.zip -HostConfig D:\ai-engine\services\host.toml
#>
[CmdletBinding(DefaultParameterSetName = 'Install')]
param(
    [Parameter(Mandatory = $true, ParameterSetName = 'Install')][string]$Zip,
    [Parameter(Mandatory = $true, ParameterSetName = 'Install')][string]$HostConfig,
    # There is no IIS front end any more (the engine serves HTTPS itself): accepted, ignored.
    [Parameter(ParameterSetName = 'Install')][switch]$SkipIis,
    [Parameter(Mandatory = $true, ParameterSetName = 'Prepare')][switch]$Prepare,
    [Parameter(Mandatory = $true, ParameterSetName = 'Prepare')][string]$Root
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if ($PSCmdlet.ParameterSetName -eq 'Prepare') {
    . (Join-Path $PSScriptRoot 'AiEngine.Common.ps1')
    try { Invoke-Prepare $Root }
    catch {
        Write-Host "Prepare failed: $($_.Exception.Message)" -ForegroundColor Red
        Write-Host $_.ScriptStackTrace
        exit 1
    }
    exit 0
}

if ($SkipIis) { Write-Host '-SkipIis: there is no IIS step any more.' }
& (Join-Path $PSScriptRoot 'Deploy-AiEngine.ps1') -Zip $Zip -HostConfig $HostConfig
exit $LASTEXITCODE
