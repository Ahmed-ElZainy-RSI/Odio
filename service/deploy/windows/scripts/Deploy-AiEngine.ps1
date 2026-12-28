<#
.SYNOPSIS
Deploys the AI engine on Windows Server in one run: install or update, its own port, its own
certificate, its own firewall rule, start, self-test, and roll back on failure.

.DESCRIPTION
Run from an elevated Windows PowerShell 5.1. Safe to run again.

  1. Preflight: checks the machine and every file of the release zip against its manifest.
     A changed zip is refused here, before anything running is touched.
  2. Stops our service if it runs (with the drain), then locks the install folder and
     installs the release (Python, virtual environment from the zip's wheels, models).
  3. Port: the one used last time if it is still free, else 9443, else the lowest free port
     up to 9543. Ports that other programs listen on or have reserved (HTTP.sys, IIS,
     excluded ranges) are never taken. Saved in <root>\services\ports.json.
  4. Certificate: its own self-signed one in <root>\services\tls, for [tls] names and ips of
     host.toml (default: this host's name and FQDN). Kept while it is good for more than 30
     days and for the same names; -RenewCertificate makes a new one.
  5. Firewall: only the rules of the group 'AI Engine' are replaced: inbound TCP on the
     chosen port from [firewall] allow.
  6. Renders and starts the service, waits for /ready over HTTPS, runs the offline self-test
     and a signed probe. If any of that fails after an update, the previous release runs
     again on the same port with the same certificate, and the script exits 1.
  7. Writes <root>\services\deploy-summary.json: the URL, port, certificate fingerprint and
     the .cer file to give the Backend. No secrets.

.EXAMPLE
.\Deploy-AiEngine.ps1 -Prepare -Root D:\ai-engine

.EXAMPLE
.\Deploy-AiEngine.ps1 -Zip .\ai-engine-0.2.0-abc1234-win-amd64.zip -HostConfig D:\ai-engine\services\host.toml

.EXAMPLE
.\Deploy-AiEngine.ps1 -Rollback -Root D:\ai-engine
#>
[CmdletBinding(DefaultParameterSetName = 'Deploy')]
param(
    [Parameter(Mandatory = $true, ParameterSetName = 'Deploy')][string]$Zip,
    [Parameter(Mandatory = $true, ParameterSetName = 'Deploy')][string]$HostConfig,
    [Parameter(ParameterSetName = 'Deploy')][switch]$RenewCertificate,
    [Parameter(Mandatory = $true, ParameterSetName = 'Prepare')][switch]$Prepare,
    [Parameter(Mandatory = $true, ParameterSetName = 'Rollback')][switch]$Rollback,
    [Parameter(ParameterSetName = 'Deploy')]
    [Parameter(Mandatory = $true, ParameterSetName = 'Prepare')]
    [Parameter(Mandatory = $true, ParameterSetName = 'Rollback')]
    [string]$Root
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'AiEngine.Common.ps1')

# The summary for the Backend team and the operators. No secrets.
function Write-DeploySummary($Files, [string]$Version, $PreviousVersion, [int]$Port, $Cert, [string]$Account, $Allow, $Names) {
    $summary = [ordered]@{
        version              = $Version
        previous_version     = $PreviousVersion
        url                  = "https://$($Names[0]):$Port/api/"
        port                 = $Port
        certificate_sha256   = [string]$Cert.sha256_fingerprint
        certificate_expires  = [string]$Cert.not_after
        certificate_file     = $Files.Der
        certificate_names    = @($Names)
        service_name         = $ServiceName
        service_account      = $Account
        firewall_group       = $FirewallGroup
        firewall_allow       = @($Allow)
        log_folder           = $Files.Logs
        deployed_at          = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    }
    Write-JsonFile $Files.Summary $summary
    Write-Step 'Summary'
    $summary.GetEnumerator() | ForEach-Object { '{0,-20} {1}' -f $_.Key, (@($_.Value) -join ', ') } | Write-Host
    Write-Host "Give the Backend team $($Files.Der) and its SHA-256 fingerprint; they call $($summary.url)"
    Write-Host "Saved to $($Files.Summary)."
}

# The offline self-test of a release: a fake Backend, no provider calls, ephemeral loopback
# ports only, so it runs safely beside the live service.
# The report goes to services\, which the service account cannot write (no links planted there).
function Invoke-SelfTest([string]$Release, [string]$Version, [string]$ReportDir) {
    $report = Join-Path $ReportDir "selftest-$Version.json"
    $python = Join-Path $Release 'venv\Scripts\python.exe'
    $arguments = Join-ProcessArguments @('-B', '-m', 'devtools.v2_lab', '--check', 'ALL', '--store', 'memory', '--report', $report)
    $process = Start-Process -FilePath $python -ArgumentList $arguments -WorkingDirectory (Join-Path $Release 'app\service') `
        -NoNewWindow -PassThru
    $null = $process.Handle  # keeps the exit code readable in Windows PowerShell 5.1
    if (-not $process.WaitForExit(300000)) {
        $process.Kill()
        throw 'The self-test did not finish within 5 minutes.'
    }
    if ($process.ExitCode -ne 0) { throw "The self-test failed (exit code $($process.ExitCode)); see $report." }
    Write-Host "Self-test passed; report: $report"
}

# Brings the previous release back after a failed update: same port, same certificate.
function Restore-PreviousRelease($Files, [string]$Version, [int]$Port, $Allow) {
    Write-Step "Rolling back to $Version"
    [void](Stop-EngineService $Files.Logs)
    Switch-EngineRelease $Files $Version $Port
    if ($null -ne $Allow) { Set-EngineFirewall $Port $Allow }
    Write-JsonFile $Files.PortsJson ([ordered]@{ port = $Port })
    Start-EngineService $Files $Port
    Write-Host "Release $Version runs again on port $Port."
}

function Invoke-Rollback([string]$Path) {
    Test-Elevated
    $files = Get-EngineFiles (Resolve-InstallRoot $Path)
    $summary = Read-JsonFile $files.Summary
    if ($null -eq $summary -or -not $summary.previous_version) {
        throw "No previous release is recorded in $($files.Summary): there is nothing to roll back to."
    }
    $port = Get-SavedPort $files
    if ($null -eq $port) { throw "$($files.PortsJson) is missing: deploy first." }
    $from = Get-InstalledVersion $files.Root
    $to = [string]$summary.previous_version
    Write-Step "Rolling back from $from to $to (port $port)"
    [void](Stop-EngineService $files.Logs)
    Switch-EngineRelease $files $to $port
    Start-EngineService $files $port
    $summary.version = $to
    $summary.previous_version = $from
    $summary.deployed_at = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    Write-JsonFile $files.Summary $summary
    Write-Step "Rolled back: $to runs on port $port"
}

function Invoke-Deploy {
    $archive = $null
    $stage = $null
    $touched = $false
    $files = $null
    $previous = $null
    $oldPort = $null
    $port = $null
    $allow = $null
    try {
        Write-Step 'Preflight'
        $zipPath = (Resolve-Path -LiteralPath $Zip).ProviderPath
        $configPath = (Resolve-Path -LiteralPath $HostConfig).ProviderPath
        Test-Machine

        Write-Step 'Verifying the release zip'
        Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem, System.Web.Extensions
        $archive = [IO.Compression.ZipFile]::OpenRead($zipPath)
        $manifest = Test-Release $archive

        # host.toml is read, reused folders are checked and the port is chosen by the zip's own
        # (verified) Python, unpacked into this administrator's temp folder: nothing in the
        # install folder runs yet.
        $stage = Join-Path ([IO.Path]::GetTempPath()) ('ai-engine-deploy-' + [guid]::NewGuid().ToString('N'))
        Expand-ReleaseFolder $archive 'python/' (Join-Path $stage 'python')
        foreach ($name in @('render_service.py', 'install_check.py', 'ports.py')) {
            Expand-ReleaseEntry $archive.GetEntry("deploy/$name") (Join-Path $stage $name)
        }
        [IO.File]::WriteAllBytes((Join-Path $stage 'MANIFEST.json'), $manifest.Bytes)
        $stagedPython = Join-Path $stage 'python\python.exe'
        $check = [pscustomobject]@{
            Python   = $stagedPython
            Script   = Join-Path $stage 'install_check.py'
            Manifest = Join-Path $stage 'MANIFEST.json'
        }
        $settings = Get-NativeOutput 'Reading the host config' $stagedPython @(
            '-I', (Join-Path $stage 'render_service.py'), '--host-config', $configPath, '--describe') | ConvertFrom-Json
        if ($null -eq $settings.firewall_allow) {
            throw ('host.toml has no [firewall] allow: list the Backend''s addresses or networks, such as ' +
                'allow = ["10.0.0.0/8"]. Write allow = ["Any"] only to open the port to every address.')
        }
        $allow = @($settings.firewall_allow)
        $pythonVersion = Get-NativeOutput 'Running the bundled Python' $stagedPython @(
            '-I', '-c', 'import platform; print(platform.python_version())')

        $installRoot = Resolve-InstallRoot $settings.root
        if ($Root -and (Resolve-InstallRoot $Root) -ne $installRoot) {
            throw "host.toml installs into $installRoot, not into $Root. Fix one of them."
        }
        $files = Get-EngineFiles $installRoot
        $version = $manifest.Version
        $release = Join-Path $installRoot "releases\$version"
        $python = Join-Path $installRoot "python\$pythonVersion"
        $models = Join-Path $installRoot 'models'
        $versioned = @($python, $release)
        $layout = Get-LayoutFolders $installRoot $versioned
        $account = "$($settings.account_domain)\$($settings.account_user)"
        $accountSid = Get-AccountSid $settings.account_domain $settings.account_user
        Test-HostConfigAcl $configPath $accountSid
        $service = Get-CimInstance Win32_Service -Filter "Name='$ServiceName'"
        Test-InstallDrive $installRoot (-not (Test-SameManifest $release $manifest))
        Test-ExistingService $service $installRoot $accountSid
        Test-NoDotEnvAbove $installRoot
        Test-AdoptableRoot $installRoot
        if (Test-PathExists $installRoot) {
            $previous = Get-InstalledVersion $installRoot
            $oldPort = Get-SavedPort $files
        }
        if ($null -ne $previous) { Write-Host "Installed now: $previous; deploying $version." }

        Write-Step 'Stopping the engine'
        $touched = $true
        [void](Stop-EngineService $files.Logs)
        Stop-EngineProcesses $accountSid

        Write-Step "Ownership and permissions of $installRoot"
        # Decided before Lock-Root makes Administrators the owner of everything.
        $untrusted = @(Get-UntrustedCodeFolders $installRoot)
        Lock-Root $installRoot $layout $accountSid $untrusted
        Test-NoDotEnvInside $installRoot
        New-Layout $installRoot $accountSid $layout $versioned
        $hostToml = Install-HostConfig $configPath $installRoot

        Write-Step "Python $pythonVersion"
        Install-Python $archive $check $python

        Write-Step "Release $version"
        if (Test-PathExists $release) {
            if ((Test-Path -LiteralPath (Join-Path $release 'MANIFEST.json')) -and -not (Test-SameManifest $release $manifest)) {
                throw "$release holds a different build with the same version. Build the zip under a new version."
            }
            Update-ReleaseVenv $archive $check $manifest $release (Join-Path $python 'python.exe')
        }
        else {
            Install-Release $archive $manifest $release (Join-Path $python 'python.exe')
        }
        $releasePython = Join-Path $release 'venv\Scripts\python.exe'

        Write-Step 'Models'
        Install-Models $archive $check $models

        Write-Step 'Port'
        $port = Select-EnginePort $stagedPython (Join-Path $stage 'ports.py') (Get-PortFacts) $oldPort (Join-Path $stage 'port-facts.json')
        Write-JsonFile $files.PortsJson ([ordered]@{ port = $port })
        if ($null -ne $oldPort -and $oldPort -ne $port) { Write-Warning "Port $oldPort is taken now: the engine moves to $port. Tell the Backend team." }
        Write-Host "Port $port"

        Write-Step 'Certificate'
        $names = Get-CertificateNames $settings
        New-TlsFolder $files.Tls $accountSid
        $cert = Invoke-MakeCert $releasePython (Join-Path $release 'deploy\make_cert.py') $files.Tls $names ([bool]$RenewCertificate)
        Write-Host "Certificate for $($names.Names -join ', ') / $($names.Ips -join ', '): SHA-256 $($cert.sha256_fingerprint), expires $($cert.not_after)"

        Write-Step 'Firewall'
        Set-EngineFirewall $port $allow

        Write-Step 'Current release'
        Set-CurrentRelease $installRoot $release

        Write-Step 'Windows service'
        Install-Service $installRoot $release $hostToml $service $port

        Write-Step 'Status monitoring'
        Register-StatusMonitoring $installRoot

        Write-Step 'Starting the service'
        Start-Service -Name $ServiceName
        Wait-EngineReady $releasePython (Join-Path $release 'deploy\status.py') $port $files.Cert

        Write-Step 'Self-test (offline, about 90 s)'
        Invoke-SelfTest $release $version $files.Services

        Write-Step 'Signed probe'
        Invoke-Native 'The signed probe' $releasePython @(
            '-I', (Join-Path $release 'deploy\probe_signed.py'), '--base', "https://localhost:$port",
            '--ca-file', $files.Cert, '--host-config', $hostToml)

        $recordedPrevious = if ($previous -ne $version) { $previous } else { $null }
        if ($null -eq $recordedPrevious) {
            $before = Read-JsonFile $files.Summary
            if ($null -ne $before -and $before.previous_version -and $before.previous_version -ne $version) {
                $recordedPrevious = [string]$before.previous_version
            }
        }
        Write-DeploySummary $files $version $recordedPrevious $port $cert $account $allow $names.Names
        Write-Step "Deployed $version on port $port"
        $script:DeployExitCode = 0
    }
    catch {
        Write-Host "Deploy failed: $($_.Exception.Message)" -ForegroundColor Red
        Write-Host $_.ScriptStackTrace
        if ($touched -and $null -ne $previous -and $null -ne $files) {
            $backPort = if ($null -ne $oldPort) { $oldPort } else { $port }
            if ($null -eq $backPort) { Write-Host "No port is known for ${previous}: start it with Deploy-AiEngine.ps1 -Rollback." -ForegroundColor Red }
            else {
                try { Restore-PreviousRelease $files $previous $backPort $allow }
                catch { Write-Host "The rollback failed too: $($_.Exception.Message)" -ForegroundColor Red }
            }
        }
        elseif (-not $touched) { Write-Host 'Nothing running was touched.' }
        $script:DeployExitCode = 1
    }
    finally {
        if ($null -ne $archive) { $archive.Dispose() }
        if ($null -ne $stage -and (Test-Path -LiteralPath $stage)) {
            Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

if ($PSCmdlet.ParameterSetName -eq 'Prepare') {
    try { Invoke-Prepare $Root }
    catch {
        Write-Host "Prepare failed: $($_.Exception.Message)" -ForegroundColor Red
        Write-Host $_.ScriptStackTrace
        exit 1
    }
    exit 0
}
if ($PSCmdlet.ParameterSetName -eq 'Rollback') {
    try { Invoke-Rollback $Root }
    catch {
        Write-Host "Rollback failed: $($_.Exception.Message)" -ForegroundColor Red
        Write-Host $_.ScriptStackTrace
        exit 1
    }
    exit 0
}
# Whatever a step writes to the pipeline goes to the console; the exit code is set apart.
$script:DeployExitCode = 1
Invoke-Deploy | Out-Host
exit $script:DeployExitCode
