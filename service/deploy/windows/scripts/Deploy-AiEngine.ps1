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

IIS mode (host.toml has an [iis] table): the engine listens on 127.0.0.1 only, on an internal
port (the previous one, else 9548-9598), over plain HTTP, behind the engine's OWN IIS site
'AI-Engine' and app pool 'AI-Engine' (physical path <root>\iis: index.html and web.config,
which forwards only /api/ to the engine). The site's bindings are http *:80:<host_name> (for
Let's Encrypt's check only) and https <ip>:<public port>:<host_name> with SNI. The public
port is our binding's port if the site has one, else chosen as in step 3. The certificate is
the engine's own Let's Encrypt one, from its own win-acme in <root>\tools\win-acme (client
'ai-engine-acme', its own data folder and renewal task); win-acme runs only when the binding
has no certificate for host_name good for more than 30 days, or with -RenewCertificate.
certificate = "self-signed" uses make_cert.py's certificate instead (CI, offline hosts). The
site logs to <root>\logs\iis; the status task deletes those logs after [iis]
log_retention_days (30). An existing site, binding, certificate, win-acme and task are
adopted as they are. Nothing of another site, app pool, binding, certificate, task, firewall
rule or win-acme is touched.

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

# The summary in IIS mode. No secrets.
function Write-IisDeploySummary($Files, [string]$Version, $PreviousVersion, $Iis, [int]$PublicPort, [int]$InternalPort, $Cert, [string]$Account, $Allow) {
    $hostName = [string]$Iis.host_name
    $summary = [ordered]@{
        version                = $Version
        previous_version       = $PreviousVersion
        mode                   = 'iis'
        url                    = "https://${hostName}:$PublicPort/api/"
        port                   = $PublicPort
        public_port            = $PublicPort
        internal_port          = $InternalPort
        iis_site               = $IisSiteName
        iis_site_id            = $Cert.SiteId
        iis_app_pool           = $IisAppPoolName
        iis_host_name          = $hostName
        iis_ip                 = [string]$Iis.ip
        iis_log_folder         = (Get-IisPaths $Files.Root).Logs
        iis_log_retention_days = [int]$Iis.log_retention_days
        certificate_mode       = [string]$Iis.certificate
        certificate_thumbprint = $Cert.Thumbprint
        certificate_store      = "LocalMachine\$($Cert.Store)"
        certificate_expires    = $Cert.Expires
        certificate_issuer     = $Cert.Issuer
        service_name           = $ServiceName
        service_account        = $Account
        firewall_group         = $FirewallGroup
        firewall_allow         = @($Allow)
        log_folder             = $Files.Logs
        deployed_at            = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
    }
    if ([string]$Iis.certificate -eq 'self-signed') { $summary['certificate_file'] = $Files.Der }
    Write-JsonFile $Files.Summary $summary
    Write-Step 'Summary'
    $summary.GetEnumerator() | ForEach-Object { '{0,-22} {1}' -f $_.Key, (@($_.Value) -join ', ') } | Write-Host
    if ([string]$Iis.certificate -eq 'self-signed') {
        Write-Host "Give the Backend team $($Files.Der) to trust; they call $($summary.url)"
    }
    else { Write-Host "The Backend calls $($summary.url); the certificate is a public Let's Encrypt one, so it needs no .cer." }
    Write-Host "Saved to $($Files.Summary)."
}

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

function Write-EnginePorts($Files, [string]$Mode, [int]$Port, $PublicPort) {
    if ($Mode -eq 'iis') { Write-JsonFile $Files.PortsJson ([ordered]@{ port = $Port; mode = 'iis'; public_port = [int]$PublicPort }) }
    else { Write-JsonFile $Files.PortsJson ([ordered]@{ port = $Port }) }
}

# Brings the previous release back after a failed update, as it ran before: same mode, same
# ports, same certificate. In IIS mode the site and its certificate stay; only web.config
# gets the old internal port back. `RenderScript` is the new release's (it knows [iis]).
function Restore-PreviousRelease($Files, [string]$Version, $Old, $Allow, [string]$RenderScript) {
    Write-Step "Rolling back to $Version"
    [void](Stop-EngineService $Files.Logs)
    Switch-EngineRelease $Files $Version $Old.Port $Old.Mode $RenderScript
    if ($null -ne $Allow -and $null -ne $Old.PublicPort) { Set-EngineFirewall $Old.PublicPort $Allow }
    Write-EnginePorts $Files $Old.Mode $Old.Port $Old.PublicPort
    Start-EngineService $Files $Old.Port
    if ($Old.Mode -eq 'iis') { Start-OurSite }
    Write-Host "Release $Version runs again on port $($Old.Port) ($($Old.Mode) mode)."
}

function Invoke-Rollback([string]$Path) {
    Test-Elevated
    $files = Get-EngineFiles (Resolve-InstallRoot $Path)
    $summary = Read-JsonFile $files.Summary
    if ($null -eq $summary -or -not $summary.previous_version) {
        throw "No previous release is recorded in $($files.Summary): there is nothing to roll back to."
    }
    $state = Get-EngineState $files
    $port = $state.Port
    if ($null -eq $port) { throw "$($files.PortsJson) is missing: deploy first." }
    $from = Get-InstalledVersion $files.Root
    $to = [string]$summary.previous_version
    # In IIS mode the release rolled back FROM renders the service: it knows [iis].
    $renderer = if ($null -ne $from) { Join-Path $files.Releases "$from\deploy\render_service.py" } else { '' }
    Write-Step "Rolling back from $from to $to (port $port, $($state.Mode) mode)"
    [void](Stop-EngineService $files.Logs)
    Switch-EngineRelease $files $to $port $state.Mode $renderer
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
    $oldState = $null
    $port = $null
    $publicPort = $null
    $allow = $null
    $renderScript = ''
    $mode = 'tls'
    $iis = $null
    $hostName = $null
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
        $iis = Get-JsonValue $settings 'iis'
        if ($null -ne $iis) {
            $mode = 'iis'
            $hostName = [string]$iis.host_name
            Write-Host "IIS mode: the engine's own site $IisSiteName for $hostName ($($iis.certificate) certificate)."
            Test-IisPrerequisites
        }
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
        if ($mode -eq 'iis') { Test-IisOwnership $installRoot $hostName }
        if (Test-PathExists $installRoot) {
            $previous = Get-InstalledVersion $installRoot
            $oldState = Get-EngineState $files
            $oldPort = $oldState.Port
            if ($mode -eq 'iis' -and $oldState.Mode -eq 'iis' -and $null -eq $oldState.PublicPort) { $oldState.PublicPort = Get-OurPublicPort $hostName }
            if ($null -ne $oldPort) { Write-Host "Running now in $($oldState.Mode) mode: engine port $oldPort, public port $($oldState.PublicPort)." }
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
        $renderScript = Join-Path $release 'deploy\render_service.py'

        Write-Step 'Models'
        Install-Models $archive $check $models

        if ($mode -eq 'iis') {
            Write-Step 'Ports'
            # Public: our own https binding's port if there is one (never moved), else as in mode tls.
            $publicPrevious = Get-OurPublicPort $hostName
            if ($null -eq $publicPrevious -and $null -ne $oldState) { $publicPrevious = $oldState.PublicPort }
            $facts = Get-IisPortFacts $hostName
            $publicPort = Select-EnginePort $stagedPython (Join-Path $stage 'ports.py') $facts $publicPrevious (Join-Path $stage 'port-facts.json')
            if ($null -ne $publicPrevious -and $publicPrevious -ne $publicPort) { Write-Warning "Port $publicPrevious is taken now: the public port moves to $publicPort. Tell the Backend team." }
            # Internal: the engine's loopback port, kept while nothing else listens on it.
            $internalPrevious = if ($null -ne $oldState -and $oldState.Mode -eq 'iis') { $oldState.Port } else { $null }
            $port = Select-EnginePort $stagedPython (Join-Path $stage 'ports.py') $facts $internalPrevious (Join-Path $stage 'port-facts.json') @(
                '--first', "$InternalPortFirst", '--last', "$InternalPortLast", '--preferred', "$InternalPortFirst",
                '--strict-previous', '--avoid', "$publicPort")
            if ($null -ne $internalPrevious -and $internalPrevious -ne $port) { Write-Warning "Internal port $internalPrevious is taken now: the engine moves to $port (web.config follows)." }
            Write-EnginePorts $files 'iis' $port $publicPort
            Write-Host "Public port $publicPort (IIS, https://${hostName}:$publicPort/api/); engine on 127.0.0.1:$port"
        }
        else {
            Write-Step 'Port'
            $tlsPrevious = if ($null -ne $oldState) { $oldState.PublicPort } else { $null }
            $port = Select-EnginePort $stagedPython (Join-Path $stage 'ports.py') (Get-PortFacts) $tlsPrevious (Join-Path $stage 'port-facts.json')
            Write-EnginePorts $files 'tls' $port $null
            if ($null -ne $tlsPrevious -and $tlsPrevious -ne $port) { Write-Warning "Port $tlsPrevious is taken now: the engine moves to $port. Tell the Backend team." }
            Write-Host "Port $port"

            Write-Step 'Certificate'
            $names = Get-CertificateNames $settings
            New-TlsFolder $files.Tls $accountSid
            $cert = Invoke-MakeCert $releasePython (Join-Path $release 'deploy\make_cert.py') $files.Tls $names ([bool]$RenewCertificate)
            Write-Host "Certificate for $($names.Names -join ', ') / $($names.Ips -join ', '): SHA-256 $($cert.sha256_fingerprint), expires $($cert.not_after)"

            Write-Step 'Firewall'
            Set-EngineFirewall $port $allow
        }

        Write-Step 'Current release'
        Set-CurrentRelease $installRoot $release

        Write-Step 'Windows service'
        Install-Service $installRoot $release $hostToml $service $port

        Write-Step 'Status monitoring'
        Register-StatusMonitoring $installRoot

        Write-Step 'Starting the service'
        Start-Service -Name $ServiceName
        Wait-EngineReady $releasePython (Join-Path $release 'deploy\status.py') $port $files.Cert 60 $mode

        $iisCert = $null
        if ($mode -eq 'iis') {
            Write-Step "IIS site $IisSiteName"
            Enable-ArrProxy
            Install-IisSite $installRoot $hostName
            Install-IisFiles $installRoot $releasePython $renderScript $hostToml $port

            Write-Step 'Certificate (IIS)'
            $iisCert = Install-IisCertificate $files $iis $publicPort $releasePython (Join-Path $release 'deploy\make_cert.py') $accountSid ([bool]$RenewCertificate)
            Write-Host "Certificate $($iisCert.Thumbprint) from $($iisCert.Issuer), expires $($iisCert.Expires)."
            Start-OurSite

            Write-Step 'Firewall'
            Set-EngineFirewall $publicPort $allow
        }

        Write-Step 'Self-test (offline, about 90 s)'
        Invoke-SelfTest $release $version $files.Services

        if ($mode -eq 'iis') {
            Write-Step "Signed probe through IIS (https://${hostName}:$publicPort)"
            $probe = @('-I', (Join-Path $release 'deploy\probe_signed.py'), '--base', "https://${hostName}:$publicPort", '--host-config', $hostToml)
            if ([string]$iis.certificate -eq 'self-signed') { $probe += @('--ca-file', $files.Cert) }
            Invoke-Native 'The signed probe through IIS' $releasePython $probe
        }
        else {
            Write-Step 'Signed probe'
            Invoke-Native 'The signed probe' $releasePython @(
                '-I', (Join-Path $release 'deploy\probe_signed.py'), '--base', "https://localhost:$port",
                '--ca-file', $files.Cert, '--host-config', $hostToml)
        }

        $recordedPrevious = if ($previous -ne $version) { $previous } else { $null }
        if ($null -eq $recordedPrevious) {
            $before = Read-JsonFile $files.Summary
            if ($null -ne $before -and $before.previous_version -and $before.previous_version -ne $version) {
                $recordedPrevious = [string]$before.previous_version
            }
        }
        if ($mode -eq 'iis') {
            Write-IisDeploySummary $files $version $recordedPrevious $iis $publicPort $port $iisCert $account $allow
            Write-Step "Deployed $version behind IIS: https://${hostName}:$publicPort/api/ (engine on 127.0.0.1:$port)"
        }
        else {
            Write-DeploySummary $files $version $recordedPrevious $port $cert $account $allow $names.Names
            Write-Step "Deployed $version on port $port"
        }
        $script:DeployExitCode = 0
    }
    catch {
        Write-Host "Deploy failed: $($_.Exception.Message)" -ForegroundColor Red
        Write-Host $_.ScriptStackTrace
        if ($touched -and $null -ne $previous -and $null -ne $files) {
            $back = $oldState
            if ($null -eq $back -or $null -eq $back.Port) {
                $back = $null
                if ($null -ne $port) {
                    $backPublic = if ($mode -eq 'iis') { $publicPort } else { $port }
                    $back = [pscustomobject]@{ Mode = $mode; Port = $port; PublicPort = $backPublic }
                }
            }
            if ($null -eq $back) { Write-Host "No port is known for ${previous}: start it with Deploy-AiEngine.ps1 -Rollback." -ForegroundColor Red }
            else {
                $renderer = if ($renderScript -and (Test-Path -LiteralPath $renderScript)) { $renderScript } else { '' }
                try { Restore-PreviousRelease $files $previous $back $allow $renderer }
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
