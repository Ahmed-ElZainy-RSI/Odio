<#
IIS mode of the AI engine's Windows scripts (host.toml has an [iis] table). Dot-sourced by
AiEngine.Common.ps1; it runs nothing itself.

Everything here is the engine's own and is matched by its exact name only:
  - the app pool and the site 'AI-Engine' (physical path <root>\iis);
  - its bindings: http *:80:<host_name> (for Let's Encrypt's HTTP check only) and
    https <ip>:<public port>:<host_name> with SNI;
  - its own win-acme in <root>\tools\win-acme, client name 'ai-engine-acme', configuration
    in <root>\tools\win-acme\data, and the renewal task win-acme creates for that client
    ('ai-engine-acme renew (acme-v02.api.letsencrypt.org)');
  - its certificate in LocalMachine\WebHosting.
No other site, app pool, binding, certificate, scheduled task or win-acme copy is ever
changed. The only server-level change is enabling the ARR proxy when it is off.
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$IisSiteName = 'AI-Engine'
$IisAppPoolName = 'AI-Engine'
$IisCertificateStore = 'WebHosting'
# The friendly name of the self-signed certificates this kit imports (certificate = "self-signed").
$IisSelfSignedFriendlyName = 'AI-Engine self-signed'
$WinAcmeClientName = 'ai-engine-acme'
$WinAcmeUrl = 'https://github.com/win-acme/win-acme/releases/download/v2.4.2/win-acme.v2.4.2.2566.x64.trimmed.zip'
$WinAcmeSha256 = '40BDBA93A99E1A0151077163932C30125AC5F7C134958EA8422DB9FE72E7709C'
$AcmeBaseUri = 'https://acme-v02.api.letsencrypt.org/'
# win-acme names its task '<client name> renew (<ACME server host>)'.
$WinAcmeTaskPrefix = "$WinAcmeClientName renew ("
$CertificateRenewDays = 30
# The engine's loopback port behind IIS (ports.py --first/--last/--preferred).
$InternalPortFirst = 9548
$InternalPortLast = 9598

# The first item, or $null (strict mode refuses an index past the end).
function Get-FirstOrNull($Items) {
    $all = @($Items)
    if ($all.Count -eq 0) { return $null }
    return $all[0]
}

function Get-IisPaths([string]$Root) {
    $winAcme = Join-Path $Root 'tools\win-acme'
    return [pscustomobject]@{
        Site     = Join-Path $Root 'iis'
        Logs     = Join-Path $Root 'logs\iis'
        Tools    = Join-Path $Root 'tools'
        WinAcme  = $winAcme
        Wacs     = Join-Path $winAcme 'wacs.exe'
        Data     = Join-Path $winAcme 'data'
        Settings = Join-Path $winAcme 'settings.json'
    }
}

function Test-IisInstalled {
    return (Test-Path -LiteralPath (Join-Path $env:windir 'System32\inetsrv\Microsoft.Web.Administration.dll'))
}

# IIS, URL Rewrite and ARR must be there; nothing is installed for the operator.
function Test-IisPrerequisites {
    $inetsrv = Join-Path $env:windir 'System32\inetsrv'
    if (-not (Test-IisInstalled) -or $null -eq (Get-Service -Name W3SVC -ErrorAction SilentlyContinue)) {
        throw ('IIS is not installed (no W3SVC service or Microsoft.Web.Administration.dll). Install the Web Server ' +
            '(IIS) role, or remove [iis] from host.toml to let the engine serve HTTPS itself.')
    }
    if (-not (Test-Path -LiteralPath (Join-Path $inetsrv 'rewrite.dll'))) {
        throw "IIS URL Rewrite is not installed ($inetsrv\rewrite.dll is missing). Install URL Rewrite 2.1, then run this again."
    }
    $arr = Join-Path $env:ProgramFiles 'IIS\Application Request Routing\requestRouter.dll'
    if (-not (Test-Path -LiteralPath $arr)) {
        throw "IIS Application Request Routing is not installed ($arr is missing). Install ARR 3.0 (after URL Rewrite), then run this again."
    }
}

function Get-ServerManager {
    Add-Type -Path (Join-Path $env:windir 'System32\inetsrv\Microsoft.Web.Administration.dll')
    return (New-Object Microsoft.Web.Administration.ServerManager)
}

# Our site, matched by its exact name, or $null.
function Get-OurSite($Manager) {
    return (Get-FirstOrNull ($Manager.Sites | Where-Object { $_.Name -eq $IisSiteName }))
}

function Get-OurAppPool($Manager) {
    return (Get-FirstOrNull ($Manager.ApplicationPools | Where-Object { $_.Name -eq $IisAppPoolName }))
}

function Get-SitePhysicalPath($Site) {
    $application = Get-FirstOrNull ($Site.Applications | Where-Object { $_.Path -eq '/' })
    if ($null -eq $application) { return $null }
    $directory = Get-FirstOrNull ($application.VirtualDirectories | Where-Object { $_.Path -eq '/' })
    if ($null -eq $directory) { return $null }
    return [IO.Path]::GetFullPath([Environment]::ExpandEnvironmentVariables([string]$directory.PhysicalPath)).TrimEnd('\')
}

# `ip:port:host` of a binding, split; $null for a binding that is not of that form.
function Split-BindingInformation([string]$Information) {
    if ($Information -notmatch '^(.*):(\d+):([^:]*)$') { return $null }
    return [pscustomobject]@{ Ip = $Matches[1]; Port = [int]$Matches[2]; Host = $Matches[3] }
}

function Get-BindingSslFlags($Binding) {
    try { return [int]$Binding.GetAttributeValue('sslFlags') }
    catch { return 0 }
}

# Our site's https binding for our host name, or $null.
function Get-OurHttpsBinding($Site, [string]$HostName) {
    if ($null -eq $Site) { return $null }
    foreach ($binding in @($Site.Bindings)) {
        if ($binding.Protocol -ne 'https') { continue }
        $parts = Split-BindingInformation $binding.BindingInformation
        if ($null -ne $parts -and $parts.Host -eq $HostName) { return $binding }
    }
    return $null
}

# Checks made before anything is touched: our name is not another project's site, and no
# other site already answers for our host name.
function Test-IisOwnership([string]$Root, [string]$HostName) {
    $manager = Get-ServerManager
    try {
        $expected = Join-Path $Root 'iis'
        $site = Get-OurSite $manager
        if ($null -ne $site) {
            $path = Get-SitePhysicalPath $site
            if ($path -ne $expected) {
                throw "An IIS site named $IisSiteName already serves $path, not $expected. It is not this engine's: rename it or give it back, then run this again."
            }
        }
        foreach ($other in @($manager.Sites)) {
            if ($other.Name -eq $IisSiteName) { continue }
            foreach ($binding in @($other.Bindings)) {
                $parts = Split-BindingInformation ([string]$binding.BindingInformation)
                if ($null -ne $parts -and $parts.Host -eq $HostName) {
                    throw "The IIS site '$($other.Name)' already has a binding for $HostName ($($binding.Protocol) $($binding.BindingInformation)). Use another host name in [iis] host_name."
                }
            }
        }
        $pool = Get-OurAppPool $manager
        if ($null -ne $pool) {
            foreach ($other in @($manager.Sites)) {
                if ($other.Name -eq $IisSiteName) { continue }
                if (@($other.Applications | Where-Object { $_.ApplicationPoolName -eq $IisAppPoolName }).Count -ne 0) {
                    throw "The app pool $IisAppPoolName is used by the IIS site '$($other.Name)': it is not this engine's alone. Move that site to another pool, then run this again."
                }
            }
        }
    }
    finally { $manager.Dispose() }
}

# The facts for ports.py in IIS mode: our own site's bindings are ours, every other site's
# are taken, and HTTP.sys registrations for our host name are our site's.
function Get-IisPortFacts([string]$HostName) {
    $facts = Get-PortFacts -SkipIis
    $others = @()
    $own = @()
    $manager = Get-ServerManager
    try {
        foreach ($site in @($manager.Sites)) {
            foreach ($binding in @($site.Bindings)) {
                $parts = Split-BindingInformation ([string]$binding.BindingInformation)
                if ($null -eq $parts) { continue }
                if ($site.Name -eq $IisSiteName) { $own += $parts.Port }
                else { $others += $parts.Port }
            }
        }
    }
    finally { $manager.Dispose() }
    $facts['iis_bindings'] = @($others | Sort-Object -Unique)
    $facts['own_ports'] = @($own | Sort-Object -Unique)
    $facts['own_host_name'] = $HostName
    return $facts
}

# The port of our https binding today, or $null.
function Get-OurPublicPort([string]$HostName) {
    if (-not (Test-IisInstalled)) { return $null }
    $manager = Get-ServerManager
    try {
        $binding = Get-OurHttpsBinding (Get-OurSite $manager) $HostName
        if ($null -eq $binding) { return $null }
        return (Split-BindingInformation $binding.BindingInformation).Port
    }
    finally { $manager.Dispose() }
}

# True when a site with our name exists (uninstall without a summary).
function Test-OurSiteExists {
    if (-not (Test-IisInstalled)) { return $false }
    $manager = Get-ServerManager
    try { return ($null -ne (Get-OurSite $manager)) }
    finally { $manager.Dispose() }
}

# The server-level ARR proxy: enabled if it is off (said so); the URL encoding is only checked.
function Enable-ArrProxy {
    $manager = Get-ServerManager
    try {
        $proxy = $manager.GetApplicationHostConfiguration().GetSection('system.webServer/proxy')
        if (-not [bool]$proxy['enabled']) {
            $proxy['enabled'] = $true
            $manager.CommitChanges()
            Write-Host 'The server-level ARR proxy was off: enabled it (system.webServer/proxy enabled=true). Nothing else at server level was changed.'
        }
        else { Write-Host 'ARR proxy: enabled.' }
        $encoding = $null
        try { $encoding = $proxy['useOriginalURLEncoding'] } catch { $encoding = $null }
        if ($null -eq $encoding) {
            Write-Warning 'This ARR has no useOriginalURLEncoding setting: if signed requests with encoded characters get 401, update ARR to 3.0 (latest).'
        }
        elseif (-not [bool]$encoding) {
            Write-Warning ('The server-level ARR setting useOriginalURLEncoding is False: IIS may re-encode URLs and break ' +
                'the signatures of requests with encoded characters. It was NOT changed (server-level); set it to True if the probe fails.')
        }
    }
    finally { $manager.Dispose() }
}

# The app pool, the site, its anonymous identity and its http binding (adopted if they are
# there; created otherwise). The https binding is left to Install-IisCertificate.
function Install-IisSite([string]$Root, [string]$HostName) {
    $paths = Get-IisPaths $Root
    $manager = Get-ServerManager
    try {
        $changes = @()
        $pool = Get-OurAppPool $manager
        if ($null -eq $pool) {
            $pool = $manager.ApplicationPools.Add($IisAppPoolName)
            $changes += "created the app pool $IisAppPoolName"
        }
        if ([string]$pool.ManagedRuntimeVersion -ne '') {
            $pool.ManagedRuntimeVersion = ''
            $changes += 'app pool: no managed code'
        }
        if ([string]$pool.StartMode -ne 'AlwaysRunning') {
            $pool.StartMode = [Microsoft.Web.Administration.StartMode]::AlwaysRunning
            $changes += 'app pool: AlwaysRunning'
        }

        $site = Get-OurSite $manager
        if ($null -eq $site) {
            $site = $manager.Sites.Add($IisSiteName, 'http', "*:80:$HostName", $paths.Site)
            $site.ServerAutoStart = $true
            $changes += "created the site $IisSiteName ($($paths.Site), http *:80:$HostName)"
        }
        $application = Get-FirstOrNull ($site.Applications | Where-Object { $_.Path -eq '/' })
        if ($application.ApplicationPoolName -ne $IisAppPoolName) {
            $application.ApplicationPoolName = $IisAppPoolName
            $changes += "site: app pool $IisAppPoolName"
        }
        $http = @($site.Bindings | Where-Object { $_.Protocol -eq 'http' -and $_.BindingInformation -eq "*:80:$HostName" })
        if ($http.Count -eq 0) {
            [void]$site.Bindings.Add("*:80:$HostName", 'http')
            $changes += "binding http *:80:$HostName (for Let's Encrypt's HTTP check)"
        }

        # The site's own log folder (IIS adds W3SVC<site id>\u_ex*.log). Old logs elsewhere stay.
        Assert-RealFolder (Join-Path $Root 'logs')
        Assert-RealFolder $paths.Logs
        [void][IO.Directory]::CreateDirectory($paths.Logs)
        $logDirectory = [IO.Path]::GetFullPath([Environment]::ExpandEnvironmentVariables([string]$site.LogFile.Directory)).TrimEnd('\')
        if ($logDirectory -ne $paths.Logs) {
            $site.LogFile.Directory = $paths.Logs
            $changes += "site logs: $($paths.Logs) (was $logDirectory; the old files stay there)"
        }

        $anonymous = $manager.GetApplicationHostConfiguration().GetSection(
            'system.webServer/security/authentication/anonymousAuthentication', $IisSiteName)
        if ([string]$anonymous['userName'] -ne '') {
            $anonymous['userName'] = ''
            $changes += 'anonymous authentication: the app pool identity'
        }

        if ($changes.Count -ne 0) {
            $manager.CommitChanges()
            foreach ($change in $changes) { Write-Host "IIS: $change." }
        }
        else { Write-Host "IIS: the app pool and the site $IisSiteName are already as they should be (site id $($site.Id))." }
    }
    finally { $manager.Dispose() }
}

# Copies index.html and web.config (with the engine's port) into <root>\iis, and lets the
# app pool's identity read them.
function Install-IisFiles([string]$Root, [string]$Python, [string]$RenderScript, [string]$HostToml, [int]$InternalPort) {
    $paths = Get-IisPaths $Root
    Assert-RealFolder $paths.Site
    [void][IO.Directory]::CreateDirectory($paths.Site)
    Invoke-Native 'Writing the IIS site files' $Python @(
        '-I', $RenderScript, '--host-config', $HostToml, '--iis-out', $paths.Site, '--port', "$InternalPort")
    Invoke-Native "Letting IIS AppPool\$IisAppPoolName read $($paths.Site)" 'icacls.exe' @(
        $paths.Site, '/grant', "IIS AppPool\${IisAppPoolName}:(OI)(CI)RX", '/Q')
}

function Start-OurSite {
    $manager = Get-ServerManager
    try {
        $pool = Get-OurAppPool $manager
        if ($null -ne $pool -and [string]$pool.State -ne 'Started') { [void]$pool.Start() }
        $site = Get-OurSite $manager
        if ($null -ne $site -and [string]$site.State -ne 'Started') {
            [void]$site.Start()
            Write-Host "Started the IIS site $IisSiteName."
        }
    }
    finally { $manager.Dispose() }
}

# Used when a rollback brings back a release that serves HTTPS itself on that port.
function Stop-OurSite {
    if (-not (Test-IisInstalled)) { return }
    $manager = Get-ServerManager
    try {
        $site = Get-OurSite $manager
        if ($null -ne $site -and [string]$site.State -eq 'Started') {
            [void]$site.Stop()
            Write-Host "Stopped the IIS site $IisSiteName (it stays in place)."
        }
    }
    finally { $manager.Dispose() }
}

# --- certificates --------------------------------------------------------------

function Open-CertificateStore([string]$Name, [string]$Flags = 'ReadOnly') {
    $store = New-Object Security.Cryptography.X509Certificates.X509Store(
        $Name, [Security.Cryptography.X509Certificates.StoreLocation]::LocalMachine)
    $store.Open([Security.Cryptography.X509Certificates.OpenFlags]$Flags)
    return $store
}

function Get-CertificateDnsNames($Certificate) {
    $names = @()
    foreach ($extension in @($Certificate.Extensions)) {
        if ($extension.Oid.Value -ne '2.5.29.17') { continue }
        foreach ($part in ($extension.Format($false) -split ',\s*')) {
            if ($part -match '^\s*DNS Name=(.+)$') { $names += $Matches[1].Trim().ToLowerInvariant() }
        }
    }
    if ($names.Count -eq 0) {
        $simple = $Certificate.GetNameInfo([Security.Cryptography.X509Certificates.X509NameType]::DnsName, $false)
        if ($simple) { $names += $simple.ToLowerInvariant() }
    }
    return $names
}

# The certificate our https binding uses, as { Certificate, Store, Thumbprint }, or $null.
function Get-BindingCertificate($Binding) {
    if ($null -eq $Binding) { return $null }
    $hash = $Binding.CertificateHash
    if ($null -eq $hash -or $hash.Length -eq 0) { return $null }
    $thumbprint = ([BitConverter]::ToString($hash) -replace '-', '').ToUpperInvariant()
    $storeName = [string]$Binding.CertificateStoreName
    if (-not $storeName) { $storeName = 'My' }
    $store = Open-CertificateStore $storeName 'ReadOnly, OpenExistingOnly'
    try {
        $found = $store.Certificates.Find([Security.Cryptography.X509Certificates.X509FindType]::FindByThumbprint, $thumbprint, $false)
        if ($found.Count -eq 0) { return $null }
        return [pscustomobject]@{ Certificate = $found[0]; Store = $storeName; Thumbprint = $thumbprint }
    }
    finally { $store.Close() }
}

# True when the certificate is for the host name and good for more than `Days` days.
function Test-CertificateGood($Certificate, [string]$HostName, [int]$Days = $CertificateRenewDays) {
    if ($null -eq $Certificate) { return $false }
    if ($Certificate.NotAfter.ToUniversalTime() -le (Get-Date).ToUniversalTime().AddDays($Days)) { return $false }
    return ((Get-CertificateDnsNames $Certificate) -contains $HostName.ToLowerInvariant())
}

# Our https binding and its certificate, read fresh from IIS: { Binding info, SslFlags, Cert }.
function Get-OurCertificateState([string]$HostName) {
    $manager = Get-ServerManager
    try {
        $site = Get-OurSite $manager
        $binding = Get-OurHttpsBinding $site $HostName
        $siteId = if ($null -ne $site) { [long]$site.Id } else { $null }
        if ($null -eq $binding) { return [pscustomobject]@{ SiteId = $siteId; Binding = $null; SslFlags = 0; Cert = $null } }
        return [pscustomobject]@{
            SiteId   = $siteId
            Binding  = [string]$binding.BindingInformation
            SslFlags = Get-BindingSslFlags $binding
            Cert     = Get-BindingCertificate $binding
        }
    }
    finally { $manager.Dispose() }
}

# Points our https binding at `ip:port:host` with SNI and the given certificate (if any).
# Only our own site's https binding for our host name is ever changed.
function Set-OurHttpsBinding([string]$Ip, [int]$Port, [string]$HostName, [byte[]]$Hash, [string]$Store) {
    $manager = Get-ServerManager
    try {
        $site = Get-OurSite $manager
        if ($null -eq $site) { throw "The IIS site $IisSiteName is missing." }
        $information = "${Ip}:${Port}:$HostName"
        $binding = Get-OurHttpsBinding $site $HostName
        $sameHash = $false
        if ($null -ne $binding -and $null -ne $Hash) {
            $current = $binding.CertificateHash
            $sameHash = $null -ne $current -and ([BitConverter]::ToString($current) -eq [BitConverter]::ToString($Hash)) -and
                [string]$binding.CertificateStoreName -eq $Store
        }
        if ($null -ne $binding -and $binding.BindingInformation -eq $information -and
            ($null -eq $Hash -or $sameHash) -and ((Get-BindingSslFlags $binding) -band 1) -eq 1) {
            return $false
        }
        if ($null -eq $Hash -and $null -ne $binding) {
            $Hash = $binding.CertificateHash
            $Store = [string]$binding.CertificateStoreName
        }
        if ($null -ne $binding) { $site.Bindings.Remove($binding) }
        if ($null -ne $Hash -and $Hash.Length -ne 0) {
            [void]$site.Bindings.Add($information, $Hash, $Store, [Microsoft.Web.Administration.SslFlags]::Sni)
        }
        else {
            $new = $site.Bindings.Add($information, 'https')
            $new.SetAttributeValue('sslFlags', 1)
        }
        $manager.CommitChanges()
        Write-Host "IIS: binding https $information (SNI)."
        return $true
    }
    finally { $manager.Dispose() }
}

# Our own win-acme: the pinned release, checked against its SHA-256, in <root>\tools\win-acme,
# with its own client name and configuration folder (so its data and its renewal task are
# apart from any other win-acme on this host). An existing copy is adopted as it is.
function Install-WinAcme([string]$Root) {
    $paths = Get-IisPaths $Root
    foreach ($folder in @($paths.Tools, $paths.WinAcme)) {
        Assert-RealFolder $folder
        [void][IO.Directory]::CreateDirectory($folder)
    }
    if (-not (Test-Path -LiteralPath $paths.Wacs -PathType Leaf)) {
        $download = Join-Path ([IO.Path]::GetTempPath()) ('ai-engine-win-acme-' + [guid]::NewGuid().ToString('N'))
        [void][IO.Directory]::CreateDirectory($download)
        try {
            $zip = Join-Path $download 'win-acme.zip'
            Write-Host "Downloading win-acme from $WinAcmeUrl"
            [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
            $previousProgress = $ProgressPreference
            $ProgressPreference = 'SilentlyContinue'
            try { Invoke-WebRequest -Uri $WinAcmeUrl -OutFile $zip -UseBasicParsing }
            finally { $ProgressPreference = $previousProgress }
            $hash = (Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash
            if ($hash -ne $WinAcmeSha256) { throw "The win-acme download has SHA-256 $hash, not ${WinAcmeSha256}: refused." }
            $unpacked = Join-Path $download 'unpacked'
            Expand-Archive -LiteralPath $zip -DestinationPath $unpacked
            if (-not (Test-Path -LiteralPath (Join-Path $unpacked 'wacs.exe'))) { throw 'The win-acme zip has no wacs.exe.' }
            foreach ($item in @(Get-ChildItem -LiteralPath $unpacked -Force)) {
                Copy-Item -LiteralPath $item.FullName -Destination $paths.WinAcme -Recurse -Force
            }
            Write-Host "Installed win-acme in $($paths.WinAcme) (SHA-256 checked)."
        }
        finally { Remove-Item -LiteralPath $download -Recurse -Force -ErrorAction SilentlyContinue }
    }
    else { Write-Host "win-acme: using $($paths.Wacs)." }

    if (-not (Test-Path -LiteralPath $paths.Settings -PathType Leaf)) {
        $default = Join-Path $paths.WinAcme 'settings_default.json'
        if (-not (Test-Path -LiteralPath $default -PathType Leaf)) { throw "$default is missing: the win-acme copy is incomplete." }
        Copy-Item -LiteralPath $default -Destination $paths.Settings
    }
    $text = [IO.File]::ReadAllText($paths.Settings)
    try { $settings = $text | ConvertFrom-Json }
    catch { throw "Cannot read $($paths.Settings) as JSON ($($_.Exception.Message)). Fix it by hand: Client.ClientName '$WinAcmeClientName', Client.ConfigurationPath '$($paths.Data)', Acme.DefaultBaseUri '$AcmeBaseUri'." }
    $wanted = @(
        @{ Section = 'Client'; Name = 'ClientName'; Value = $WinAcmeClientName },
        @{ Section = 'Client'; Name = 'ConfigurationPath'; Value = $paths.Data },
        @{ Section = 'Acme'; Name = 'DefaultBaseUri'; Value = $AcmeBaseUri }
    )
    $changed = @()
    foreach ($item in $wanted) {
        $section = $settings.PSObject.Properties[$item.Section]
        if ($null -eq $section) {
            $settings | Add-Member -NotePropertyName $item.Section -NotePropertyValue ([pscustomobject]@{})
            $section = $settings.PSObject.Properties[$item.Section]
        }
        $property = $section.Value.PSObject.Properties[$item.Name]
        if ($null -eq $property) {
            $section.Value | Add-Member -NotePropertyName $item.Name -NotePropertyValue $item.Value
            $changed += "$($item.Section).$($item.Name)"
        }
        elseif ([string]$property.Value -ne $item.Value) {
            $property.Value = $item.Value
            $changed += "$($item.Section).$($item.Name)"
        }
    }
    if ($changed.Count -ne 0) {
        $json = $settings | ConvertTo-Json -Depth 32
        [IO.File]::WriteAllText($paths.Settings, $json, (New-Object Text.UTF8Encoding($false)))
        Write-Host "win-acme settings: set $($changed -join ', ')."
    }
    else { Write-Host "win-acme settings: client $WinAcmeClientName, data in $($paths.Data), Let's Encrypt." }
}

function Get-OurRenewalTasks {
    return @(Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object {
            $_.TaskName.StartsWith($WinAcmeTaskPrefix, [StringComparison]::Ordinal) })
}

# Our own Let's Encrypt certificate through our own win-acme (http-01 on port 80, stored in
# WebHosting, bound to our https binding, renewed by the task win-acme creates).
function Invoke-WinAcme([string]$Root, [long]$SiteId, [string]$HostName, [string]$Ip, [int]$Port, [bool]$Force) {
    $paths = Get-IisPaths $Root
    $arguments = @('--baseuri', $AcmeBaseUri, '--source', 'iis', '--siteid', "$SiteId", '--host', $HostName,
        '--installation', 'iis', '--installationsiteid', "$SiteId", '--sslport', "$Port", '--sslipaddress', $Ip,
        '--accepttos', '--closeonfinish')
    if ($Force) { $arguments += '--force' }
    Write-Host "Running win-acme: $($paths.Wacs) $($arguments -join ' ')"
    $process = Start-Process -FilePath $paths.Wacs -ArgumentList (Join-ProcessArguments $arguments) `
        -WorkingDirectory $paths.WinAcme -NoNewWindow -PassThru
    $null = $process.Handle
    if (-not $process.WaitForExit(900000)) {
        $process.Kill()
        throw "win-acme did not finish within 15 minutes; see its log in $($paths.Data)."
    }
    if ($process.ExitCode -ne 0) { Write-Warning "win-acme exited with code $($process.ExitCode); checking the binding anyway." }
}

# The self-signed certificate (certificate = "self-signed"): make_cert.py's, imported into
# WebHosting once, with the friendly name that marks it as ours.
function Install-SelfSignedIisCertificate($Files, [string]$Python, [string]$MakeCert, $AccountSid, [string]$HostName, [string]$Ip, [bool]$Force) {
    New-TlsFolder $Files.Tls $AccountSid
    $names = [pscustomobject]@{ Names = @($HostName); Ips = @($Ip | Where-Object { $_ -ne '*' }) }
    $variable = 'AI_ENGINE_PFX_PASSWORD'
    $password = [guid]::NewGuid().ToString('N') + [guid]::NewGuid().ToString('N')
    $pfx = Join-Path $Files.Tls 'ai-engine.pfx'
    [Environment]::SetEnvironmentVariable($variable, $password, 'Process')
    try {
        $arguments = @('-I', $MakeCert, '--out', $Files.Tls, '--pfx-password-env', $variable)
        foreach ($name in $names.Names) { $arguments += @('--name', $name) }
        foreach ($address in $names.Ips) { $arguments += @('--ip', $address) }
        if ($Force) { $arguments += '--force' }
        $made = (Get-NativeOutput 'Making the certificate' $Python $arguments) | ConvertFrom-Json
        $der = New-Object Security.Cryptography.X509Certificates.X509Certificate2(, [IO.File]::ReadAllBytes($Files.Der))
        $thumbprint = $der.Thumbprint.ToUpperInvariant()
        $store = Open-CertificateStore $IisCertificateStore 'ReadWrite'
        try {
            $found = $store.Certificates.Find([Security.Cryptography.X509Certificates.X509FindType]::FindByThumbprint, $thumbprint, $false)
            if ($found.Count -eq 0) {
                $flags = [Security.Cryptography.X509Certificates.X509KeyStorageFlags]'MachineKeySet, PersistKeySet'
                $imported = New-Object Security.Cryptography.X509Certificates.X509Certificate2($pfx, $password, $flags)
                $imported.FriendlyName = $IisSelfSignedFriendlyName
                $store.Add($imported)
                Write-Host "Imported the self-signed certificate $thumbprint into LocalMachine\$IisCertificateStore."
            }
        }
        finally { $store.Close() }
        return [pscustomobject]@{ Thumbprint = $thumbprint; Hash = $der.GetCertHash(); Made = $made }
    }
    finally {
        [Environment]::SetEnvironmentVariable($variable, $null, 'Process')
        if (Test-Path -LiteralPath $pfx) { Remove-Item -LiteralPath $pfx -Force }
    }
}

# Removes our self-signed certificates that no binding uses any more (never another's).
function Remove-UnusedSelfSigned([string]$Keep) {
    $used = Get-AllBindingThumbprints
    $store = Open-CertificateStore $IisCertificateStore 'ReadWrite, OpenExistingOnly'
    try {
        foreach ($certificate in @($store.Certificates)) {
            if ($certificate.FriendlyName -ne $IisSelfSignedFriendlyName) { continue }
            $thumbprint = $certificate.Thumbprint.ToUpperInvariant()
            if ($thumbprint -eq $Keep -or $used.ContainsKey($thumbprint)) { continue }
            $store.Remove($certificate)
            Write-Host "Removed our old self-signed certificate $thumbprint from LocalMachine\$IisCertificateStore."
        }
    }
    finally { $store.Close() }
}

# Every certificate thumbprint any IIS binding uses, with the sites using it.
function Get-AllBindingThumbprints {
    $used = @{}
    $manager = Get-ServerManager
    try {
        foreach ($site in @($manager.Sites)) {
            foreach ($binding in @($site.Bindings)) {
                if ($binding.Protocol -ne 'https') { continue }
                $hash = $binding.CertificateHash
                if ($null -eq $hash -or $hash.Length -eq 0) { continue }
                $thumbprint = ([BitConverter]::ToString($hash) -replace '-', '').ToUpperInvariant()
                if (-not $used.ContainsKey($thumbprint)) { $used[$thumbprint] = @() }
                $used[$thumbprint] += [string]$site.Name
            }
        }
    }
    finally { $manager.Dispose() }
    return $used
}

# Our https binding with a good certificate. Keeps what is there while it is for our host
# name and good for more than 30 days (unless -RenewCertificate). Returns the summary facts.
function Install-IisCertificate($Files, $Iis, [int]$PublicPort, [string]$Python, [string]$MakeCert, $AccountSid, [bool]$Renew) {
    $hostName = [string]$Iis.host_name
    $ip = [string]$Iis.ip
    if ([string]$Iis.certificate -eq 'self-signed') {
        $made = Install-SelfSignedIisCertificate $Files $Python $MakeCert $AccountSid $hostName $ip $Renew
        [void](Set-OurHttpsBinding $ip $PublicPort $hostName $made.Hash $IisCertificateStore)
        Remove-UnusedSelfSigned $made.Thumbprint
    }
    else {
        # The binding moves first if the port or the address changed; its certificate goes along.
        $state = Get-OurCertificateState $hostName
        if ($null -ne $state.Binding) { [void](Set-OurHttpsBinding $ip $PublicPort $hostName $null $null) }
        $state = Get-OurCertificateState $hostName
        $good = $null -ne $state.Cert -and (Test-CertificateGood $state.Cert.Certificate $hostName)
        if ($good -and -not $Renew) {
            Write-Host "Certificate: kept $($state.Cert.Thumbprint) (LocalMachine\$($state.Cert.Store)), for $hostName until $($state.Cert.Certificate.NotAfter.ToString('yyyy-MM-dd')). win-acme was not run."
        }
        else {
            $why = if ($Renew) { '-RenewCertificate' } elseif ($null -eq $state.Binding) { 'there is no https binding yet' } else { 'the binding has no certificate for this name good for more than 30 days' }
            Write-Host "Certificate: asking Let's Encrypt through our own win-acme ($why)."
            Install-WinAcme $Files.Root
            Invoke-WinAcme $Files.Root $state.SiteId $hostName $ip $PublicPort $Renew
            $state = Get-OurCertificateState $hostName
            if ($null -eq $state.Cert -or -not (Test-CertificateGood $state.Cert.Certificate $hostName 1)) {
                throw "win-acme did not leave a valid certificate for $hostName on the https binding. See the win-acme log in $((Get-IisPaths $Files.Root).Data)\log."
            }
            # SNI, in case win-acme made the binding without it.
            [void](Set-OurHttpsBinding $ip $PublicPort $hostName $null $null)
        }
        if (@(Get-OurRenewalTasks).Count -eq 0) {
            Write-Warning "There is no '$WinAcmeTaskPrefix...)' scheduled task: the certificate will not renew by itself. Run the deploy with -RenewCertificate to have win-acme create it."
        }
    }
    $final = Get-OurCertificateState $hostName
    if ($null -eq $final.Cert) { throw "The https binding of $IisSiteName has no certificate." }
    $certificate = $final.Cert.Certificate
    return [pscustomobject]@{
        SiteId     = $final.SiteId
        Thumbprint = $final.Cert.Thumbprint
        Store      = $final.Cert.Store
        Expires    = $certificate.NotAfter.ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ')
        Issuer     = $certificate.Issuer
        DaysLeft   = ($certificate.NotAfter.ToUniversalTime() - (Get-Date).ToUniversalTime()).TotalDays
    }
}

# Days left on our https binding's certificate, or $null (status checks; read only).
function Get-IisCertificateDaysLeft([string]$HostName) {
    if (-not $HostName -or -not (Test-IisInstalled)) { return $null }
    $state = Get-OurCertificateState $HostName
    if ($null -eq $state.Cert) { return $null }
    return ($state.Cert.Certificate.NotAfter.ToUniversalTime() - (Get-Date).ToUniversalTime()).TotalDays
}

# Deletes our IIS log files older than `Days` days: *.log under <root>\logs\iis only, never
# through a link. Run by Get-AiEngineStatus.ps1 (the 5-minute status task).
function Remove-OldIisLogs([string]$Root, [int]$Days) {
    $folder = (Get-IisPaths $Root).Logs
    if ($Days -lt 1 -or -not (Test-PathExists $folder) -or (Test-ReparsePoint $folder)) { return 0 }
    $cutoff = (Get-Date).ToUniversalTime().AddDays(-$Days)
    $removed = 0
    foreach ($item in @(Get-TreeEntries $folder)) {
        if ($item -is [IO.DirectoryInfo] -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
        if ($item.Extension -ne '.log' -or $item.LastWriteTimeUtc -ge $cutoff) { continue }
        try {
            [IO.File]::Delete($item.FullName)
            $removed++
        }
        catch { Write-Warning "Could not delete the old IIS log $($item.FullName): $($_.Exception.Message)" }
    }
    return $removed
}

# --- uninstall -----------------------------------------------------------------

# Removes our site, app pool, renewal task and certificates. Every other site, pool, task and
# certificate stays: a certificate is removed only if it is for our host name alone (or is
# our self-signed one) and no other site's binding uses it.
function Remove-IisFront([string]$Root, [string]$HostName) {
    $expected = Join-Path $Root 'iis'
    $ourThumbprints = @()
    if (Test-IisInstalled) {
        $manager = Get-ServerManager
        try {
            $changed = $false
            $site = Get-OurSite $manager
            if ($null -ne $site) {
                $path = Get-SitePhysicalPath $site
                if ($path -ne $expected) {
                    Write-Warning "The IIS site $IisSiteName serves $path, not ${expected}: it is not this engine's and was left alone."
                    $site = $null
                }
            }
            if ($null -ne $site) {
                foreach ($binding in @($site.Bindings)) {
                    if ($binding.Protocol -ne 'https') { continue }
                    $hash = $binding.CertificateHash
                    if ($null -ne $hash -and $hash.Length -ne 0) {
                        $ourThumbprints += ([BitConverter]::ToString($hash) -replace '-', '').ToUpperInvariant()
                    }
                }
                try { [void]$site.Stop() } catch { Write-Verbose "The site was not running: $($_.Exception.Message)" }
                $manager.Sites.Remove($site)
                $changed = $true
                Write-Host "Removed the IIS site $IisSiteName."
            }
            $pool = Get-OurAppPool $manager
            if ($null -ne $pool) {
                $users = @($manager.Sites | Where-Object { $_.Name -ne $IisSiteName } | ForEach-Object {
                        @($_.Applications | Where-Object { $_.ApplicationPoolName -eq $IisAppPoolName }) })
                if ($users.Count -eq 0) {
                    $manager.ApplicationPools.Remove($pool)
                    $changed = $true
                    Write-Host "Removed the app pool $IisAppPoolName."
                }
                else { Write-Warning "The app pool $IisAppPoolName is used by another site: left alone." }
            }
            if ($changed) { $manager.CommitChanges() }
        }
        finally { $manager.Dispose() }
    }

    foreach ($task in @(Get-OurRenewalTasks)) {
        Unregister-ScheduledTask -TaskName $task.TaskName -TaskPath $task.TaskPath -Confirm:$false
        Write-Host "Removed the scheduled task '$($task.TaskName)'."
    }

    $used = if (Test-IisInstalled) { Get-AllBindingThumbprints } else { @{} }
    foreach ($storeName in @($IisCertificateStore, 'My')) {
        $store = $null
        try { $store = Open-CertificateStore $storeName 'ReadWrite, OpenExistingOnly' }
        catch { continue }
        try {
            foreach ($certificate in @($store.Certificates)) {
                $thumbprint = $certificate.Thumbprint.ToUpperInvariant()
                if ($used.ContainsKey($thumbprint)) { continue }
                $names = @(Get-CertificateDnsNames $certificate)
                $forUs = $HostName -and $names.Count -ne 0 -and @($names | Where-Object { $_ -ne $HostName.ToLowerInvariant() }).Count -eq 0
                $ours = ($storeName -eq $IisCertificateStore -and $certificate.FriendlyName -eq $IisSelfSignedFriendlyName) -or
                    ($forUs -and ($ourThumbprints -contains $thumbprint -or $storeName -eq $IisCertificateStore))
                if (-not $ours) { continue }
                $store.Remove($certificate)
                Write-Host "Removed the certificate $thumbprint ($($names -join ', ')) from LocalMachine\$storeName."
            }
        }
        finally { $store.Close() }
    }
}
