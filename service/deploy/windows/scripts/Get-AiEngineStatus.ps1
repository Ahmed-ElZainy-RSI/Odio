<#
.SYNOPSIS
Checks the AI engine and prints its alerts; with -Alert, writes them to the Application log.

.DESCRIPTION
Event IDs (source AiEngine): 1001 service not running, 1002 /ready not 200, 1003 callbacks
pending on two runs, 1004 parked callbacks, 1005 force-failed pages, 1006 provider budget
ran out, 1007 queue full, 1008 low disk or high RAM, 1009 lost callbacks in the log, 1010
certificate expires within 30 days. The scheduled task AiEngine-Status runs this with
-Alert every 5 minutes as SYSTEM. Exits 1 when there is an Error-level alert.

.EXAMPLE
.\Get-AiEngineStatus.ps1 -Root D:\ai-engine
#>
[CmdletBinding()]
param([string]$Root, [switch]$Alert)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'AiEngine.Common.ps1')

# The largest private memory of the wrapper's descendants (the engine's Python processes).
function Get-EnginePrivateBytes($Service) {
    if ($null -eq $Service -or $Service.ProcessId -eq 0) { return 0 }
    $all = @(Get-CimInstance Win32_Process)
    $ids = @($Service.ProcessId)
    $largest = [int64]0
    for ($depth = 0; $depth -lt 4; $depth++) {
        $children = @($all | Where-Object { $ids -contains $_.ParentProcessId })
        foreach ($child in $children) { if ([int64]$child.PrivatePageCount -gt $largest) { $largest = [int64]$child.PrivatePageCount } }
        $ids = @($children | ForEach-Object { $_.ProcessId })
        if ($ids.Count -eq 0) { break }
    }
    return $largest
}

try {
    $files = Get-EngineFiles (Resolve-EngineRoot $Root $PSScriptRoot)
    $alerts = @()
    $service = Get-CimInstance Win32_Service -Filter "Name='$ServiceName'"
    if ($null -eq $service -or $service.State -ne 'Running') {
        $state = if ($null -eq $service) { 'not installed' } else { $service.State }
        $alerts += [pscustomobject]@{ event_id = 1001; level = 'Error'; message = "The $ServiceName service is not running ($state)." }
    }
    $port = Get-SavedPort $files
    if ($null -eq $port) { throw "$($files.PortsJson) is missing: run Deploy-AiEngine.ps1 first." }
    $python = Join-Path $files.Current 'venv\Scripts\python.exe'
    $ram = [int64](Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory
    $free = (New-Object IO.DriveInfo([IO.Path]::GetPathRoot($files.Root))).AvailableFreeSpace
    $output = Get-NativeOutput 'Checking the engine' $python @(
        '-I', (Join-Path $files.Current 'deploy\status.py'), '--url', "https://127.0.0.1:$port", '--ca-file', $files.Cert,
        '--state', $files.StatusState, '--log-dir', $files.Logs, '--private-bytes', "$(Get-EnginePrivateBytes $service)",
        '--ram-bytes', "$ram", '--disk-free-bytes', "$free")
    $result = $output | ConvertFrom-Json
    $alerts += @($result.alerts)

    Write-Host "$ServiceName on port ${port}: service $(if ($null -eq $service) { 'not installed' } else { $service.State }), ready $($result.ready)"
    if ($alerts.Count -eq 0) { Write-Host 'No alerts.' }
    else { $alerts | Format-Table event_id, level, message -AutoSize -Wrap | Out-String -Width 200 | Write-Host }

    if ($Alert -and $alerts.Count -ne 0) {
        if (-not [Diagnostics.EventLog]::SourceExists($EventSource)) { New-EventLog -LogName Application -Source $EventSource }
        foreach ($item in $alerts) {
            Write-EventLog -LogName Application -Source $EventSource -EventId ([int]$item.event_id) `
                -EntryType ([string]$item.level) -Message ([string]$item.message)
        }
    }
    if (@($alerts | Where-Object { $_.level -eq 'Error' }).Count -ne 0) { exit 1 }
}
catch {
    Write-Host "Status check failed: $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
exit 0
