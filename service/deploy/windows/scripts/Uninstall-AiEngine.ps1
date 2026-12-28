<#
.SYNOPSIS
Removes the AI engine: its service, its firewall group, its status task and its folder.

.DESCRIPTION
Stops the service with the drain and deletes it, removes only the firewall rules of the
group 'AI Engine', the scheduled task AiEngine-Status and the Event Log source AiEngine,
then deletes the install folder unless -KeepData. It touches nothing else: no other port,
certificate, binding or firewall rule.

IIS mode: it also removes the IIS site and app pool 'AI-Engine' (only if the site serves
<root>\iis), win-acme's 'ai-engine-acme renew (...)' task and our certificate (for our host
name alone, or our self-signed one, and used by no other site). <root>\iis, <root>\tools
(our win-acme) and <root>\logs\iis go with the install folder. Every other site, task,
certificate and win-acme stays.

.EXAMPLE
.\Uninstall-AiEngine.ps1 -Root D:\ai-engine
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Root,
    [switch]$KeepData
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'AiEngine.Common.ps1')

try {
    Test-Elevated
    $installRoot = Resolve-InstallRoot $Root
    $files = Get-EngineFiles $installRoot
    $service = Get-CimInstance Win32_Service -Filter "Name='$ServiceName'"
    $accountSid = $null
    if ($null -ne $service) {
        $expected = Join-Path $installRoot "services\$ServiceName\$ServiceName.exe"
        if ($service.PathName.Trim('"') -ne $expected) {
            throw "The $ServiceName service runs from $($service.PathName), not from $installRoot. Nothing was changed."
        }
        $parts = $service.StartName -split '\\', 2
        if ($parts.Count -eq 2) { $accountSid = Get-AccountSid $parts[0] $parts[1] }
        Write-Step "Stopping $ServiceName"
        [void](Stop-EngineService $files.Logs)
        Write-Step "Deleting the $ServiceName service"
        if (Test-Path -LiteralPath $expected) { Invoke-Native 'Deleting the service' $expected @('uninstall') }
        else { [void](Invoke-CimMethod -InputObject $service -MethodName Delete) }
        for ($attempt = 0; $attempt -lt 30 -and $null -ne (Get-Service -Name $ServiceName -ErrorAction SilentlyContinue); $attempt++) {
            Start-Sleep -Seconds 1
        }
        if ($null -ne (Get-Service -Name $ServiceName -ErrorAction SilentlyContinue)) { throw "The $ServiceName service is still registered." }
    }

    Write-Step "Firewall group '$FirewallGroup'"
    Remove-EngineFirewall
    Write-Step 'Status task and Event Log source'
    Unregister-StatusMonitoring

    $summary = Read-JsonFile $files.Summary
    $hostName = [string](Get-JsonValue $summary 'iis_host_name')
    if ($hostName -or (Test-OurSiteExists)) {
        Write-Step "IIS site $IisSiteName, its app pool, renewal task and certificate"
        Remove-IisFront $installRoot $hostName
    }

    if ($KeepData) { Write-Step "Kept $installRoot (-KeepData)" }
    elseif (Test-PathExists $installRoot) {
        Write-Step "Deleting $installRoot"
        Test-InstallDrive $installRoot $false
        if ($null -ne $accountSid) { Stop-EngineProcesses $accountSid }
        Remove-Folder $installRoot
    }
    Write-Step 'Uninstalled'
}
catch {
    Write-Host "Uninstall failed: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host $_.ScriptStackTrace
    exit 1
}
exit 0
