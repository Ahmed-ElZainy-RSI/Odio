<#
.SYNOPSIS
Installs the AI engine from a release zip on Windows Server.

.DESCRIPTION
Run from an elevated Windows PowerShell 5.1. Running it again with the same zip changes
nothing except regenerating the service XML from host.toml. To move an installed host to
another release, use Update-AiEngine.ps1 instead.

.EXAMPLE
.\Install-AiEngine.ps1 -Zip .\ai-engine-0.2.0-abc1234-win-amd64.zip -HostConfig D:\ai-engine\services\host.toml
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Zip,
    [Parameter(Mandatory = $true)][string]$HostConfig,
    [switch]$SkipIis
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$ServiceName = 'ai-engine'
$Port = 9099
$MinimumBuild = 17763
$MinimumFreeBytes = 20GB
# Everything the kit puts in the install folder. Anything else means it is shared.
$RootEntries = @('current', 'logs', 'models', 'python', 'releases', 'services', 'state')
$AdministratorsSid = New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')
$SystemSid = New-Object Security.Principal.SecurityIdentifier('S-1-5-18')

function Write-Step([string]$Message) {
    Write-Host "== $Message"
}

# Native programs report through their exit code. Their stderr must not stop the script,
# which Windows PowerShell 5.1 would do when the caller redirects it.
function Invoke-Native([string]$What, [string]$FilePath, [string[]]$Arguments) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $FilePath @Arguments | Out-Host
    }
    finally {
        $ErrorActionPreference = $previous
    }
    if ($LASTEXITCODE -ne 0) { throw "$What failed (exit code $LASTEXITCODE)." }
}

function Get-NativeOutput([string]$What, [string]$FilePath, [string[]]$Arguments) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $FilePath @Arguments
    }
    finally {
        $ErrorActionPreference = $previous
    }
    if ($LASTEXITCODE -ne 0) { throw "$What failed (exit code $LASTEXITCODE). $output" }
    return (@($output) -join "`n").Trim()
}

# --- preflight ---------------------------------------------------------------

function Test-Machine {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Run this script from an elevated PowerShell (Run as administrator).'
    }
    if (-not [Environment]::Is64BitProcess) { throw 'Run this script in 64-bit PowerShell.' }

    $build = [Environment]::OSVersion.Version.Build
    if ($build -lt $MinimumBuild) {
        throw "Windows Server build $MinimumBuild (2019) or later is required; this is build $build."
    }

    $key = 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem'
    $longPaths = Get-ItemProperty -Path $key -Name LongPathsEnabled -ErrorAction SilentlyContinue
    if ($null -eq $longPaths -or $longPaths.LongPathsEnabled -ne 1) {
        New-ItemProperty -Path $key -Name LongPathsEnabled -Value 1 -PropertyType DWord -Force | Out-Null
        Write-Host 'Long paths were disabled: set LongPathsEnabled=1.'
    }

    if (-not (Test-Path -LiteralPath (Join-Path $env:SystemRoot 'System32\msvcp140.dll'))) {
        throw ('msvcp140.dll is missing. Install the Microsoft Visual C++ 2015-2022 x64 ' +
            'redistributable (onnxruntime and ctranslate2 need it), then run this again.')
    }

    # Signatures are valid for 5 minutes, so the clock has to follow a real time source.
    $source = Get-NativeOutput 'w32tm /query /source (is the Windows Time service running?)' 'w32tm.exe' @('/query', '/source')
    if ($source -eq '' -or $source -match 'Local CMOS Clock|Free-running System Clock') {
        throw "The clock is not synchronised (time source: '$source'). Configure NTP with w32tm, then run this again."
    }
}

function Get-StreamSha256([IO.Stream]$Stream) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        return ([BitConverter]::ToString($sha.ComputeHash($Stream)) -replace '-', '').ToLowerInvariant()
    }
    finally {
        $sha.Dispose()
        $Stream.Dispose()
    }
}

function Get-EntryBytes($Entry) {
    $buffer = New-Object IO.MemoryStream
    $reader = $Entry.Open()
    try { $reader.CopyTo($buffer) }
    finally { $reader.Dispose() }
    return , $buffer.ToArray()
}

# Checks every entry against MANIFEST.json and returns the manifest.
function Test-Release($Archive) {
    $entry = $Archive.GetEntry('MANIFEST.json')
    if ($null -eq $entry) { throw 'The zip has no MANIFEST.json: it is not a release zip.' }
    $bytes = Get-EntryBytes $entry
    # ConvertFrom-Json in Windows PowerShell limits the size; a manifest lists thousands of files.
    $serializer = New-Object Web.Script.Serialization.JavaScriptSerializer
    $serializer.MaxJsonLength = [int]::MaxValue
    $manifest = $serializer.DeserializeObject([Text.Encoding]::UTF8.GetString($bytes))
    $version = [string]$manifest['version']
    if ($version -notmatch '^[A-Za-z0-9][A-Za-z0-9._+-]*$') {
        throw "MANIFEST.json has an unusable version: '$version'."
    }

    $files = @{}
    foreach ($file in $manifest['files'].GetEnumerator()) { $files[$file.Key] = $file.Value }
    $missing = @{} + $files
    foreach ($item in $Archive.Entries) {
        $name = $item.FullName
        if ($name -eq 'MANIFEST.json') { continue }
        if ($name -match '\\|:|^/|(^|/)\.\.(/|$)') { throw "Unsafe path in the zip: $name" }
        if (-not $missing.ContainsKey($name)) { throw "Not listed in MANIFEST.json (or listed once, stored twice): $name" }
        if ((Get-StreamSha256 $item.Open()) -ne $missing[$name]) { throw "Hash mismatch in the zip: $name. Copy the release zip again." }
        $missing.Remove($name)
    }
    if ($missing.Count -ne 0) { throw "Missing from the zip: $(@($missing.Keys)[0])" }

    foreach ($needed in @('bin/WinSW-x64.exe', 'python/python.exe', 'deploy/render_service.py', 'app/service/requirements.lock')) {
        if (-not $files.ContainsKey($needed)) { throw "The release is incomplete: $needed is not in it." }
    }
    if (@($files.Keys | Where-Object { $_ -like 'models/*' }).Count -eq 0) {
        throw 'The release is incomplete: it has no models.'
    }
    return [pscustomobject]@{ Version = $version; Files = $files; Bytes = $bytes }
}

function Expand-ReleaseEntry($Entry, [string]$Destination) {
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($Destination))
    [IO.Compression.ZipFileExtensions]::ExtractToFile($Entry, $Destination, $true)
}

# Unpacks the entries under `Prefix` (such as 'app/') into `Destination`.
function Expand-ReleaseFolder($Archive, [string]$Prefix, [string]$Destination) {
    foreach ($entry in $Archive.Entries) {
        if ($entry.FullName.StartsWith($Prefix, [StringComparison]::Ordinal)) {
            $relative = $entry.FullName.Substring($Prefix.Length) -replace '/', '\'
            Expand-ReleaseEntry $entry (Join-Path $Destination $relative)
        }
    }
}

function Get-AccountSid([string]$Domain, [string]$User) {
    if ($Domain -eq '.') { $Domain = $env:COMPUTERNAME }
    try {
        $account = New-Object Security.Principal.NTAccount($Domain, $User)
        return $account.Translate([Security.Principal.SecurityIdentifier])
    }
    catch {
        throw "The service account $Domain\$User does not exist. Create it first."
    }
}

function Test-ReparsePoint([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    return ($null -ne $item -and ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)
}

function Get-JunctionTarget([string]$Path) {
    if (-not (Test-ReparsePoint $Path)) { return $null }
    $target = [string]@((Get-Item -LiteralPath $Path -Force).Target)[0]
    return [IO.Path]::GetFullPath(($target -replace '^\\\?\?\\', ''))
}

# An installed service must be this one: same folder, same account, same release.
function Test-ExistingService($Service, [string]$Root, [string]$Release, $AccountSid) {
    if ($null -eq $Service) { return }
    $expected = Join-Path $Root "services\$ServiceName\$ServiceName.exe"
    if ($Service.PathName.Trim('"') -ne $expected) {
        throw "A service named $ServiceName already runs from $($Service.PathName). Uninstall it first."
    }
    $parts = $Service.StartName -split '\\', 2
    if ($parts.Count -ne 2 -or -not (Get-AccountSid $parts[0] $parts[1]).Equals($AccountSid)) {
        throw ("The service is installed for the account $($Service.StartName). Run " +
            "'$expected uninstall', then run this again.")
    }
    $installed = Get-JunctionTarget (Join-Path $Root 'current')
    if ($null -ne $installed -and $installed -ne $Release) {
        throw "Another release is installed ($installed). Use Update-AiEngine.ps1 to change releases."
    }
}

function Test-PortFree($Service) {
    $listeners = @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
    foreach ($listener in $listeners) {
        # Our own engine is a child (or grandchild, through the venv launcher) of the wrapper.
        $processId = $listener.OwningProcess
        $ours = $false
        for ($depth = 0; $depth -lt 4; $depth++) {
            if ($null -ne $Service -and $Service.ProcessId -ne 0 -and $processId -eq $Service.ProcessId) {
                $ours = $true
                break
            }
            $process = Get-CimInstance Win32_Process -Filter "ProcessId=$processId"
            if ($null -eq $process) { break }
            $processId = $process.ParentProcessId
        }
        if (-not $ours) {
            throw "Port $Port is in use by process $($listener.OwningProcess). Stop it, then run this again."
        }
    }
}

# The engine refuses to start beside a .env, and the legacy modules would load one.
function Test-NoDotEnv([string]$Root) {
    $folder = $Root
    while ($folder) {
        $candidate = Join-Path $folder '.env'
        if (Test-Path -LiteralPath $candidate) { throw "Remove $candidate : a .env file overrides the service settings." }
        $folder = [IO.Path]::GetDirectoryName($folder)
    }
    if (-not (Test-Path -LiteralPath $Root)) { return }
    # state\ holds only the running engine's working files, which come and go.
    foreach ($child in @(Get-ChildItem -LiteralPath $Root -Force | Where-Object { $_.PSIsContainer -and $_.Name -ne 'state' })) {
        $found = @(Get-ChildItem -LiteralPath $child.FullName -Recurse -Force -Filter '.env')
        if ($found.Count -ne 0) { throw "Remove $($found[0].FullName) : a .env file overrides the service settings." }
    }
}

function Test-InstallTarget([string]$Root, [bool]$Installed) {
    $drive = New-Object IO.DriveInfo([IO.Path]::GetPathRoot($Root))
    if (-not $drive.IsReady -or $drive.DriveType -ne [IO.DriveType]::Fixed -or $drive.DriveFormat -ne 'NTFS') {
        throw "$Root must be on a fixed NTFS drive."
    }
    if (-not $Installed -and $drive.AvailableFreeSpace -lt $MinimumFreeBytes) {
        throw "At least 20 GB must be free on $($drive.Name)"
    }
    if (Test-Path -LiteralPath $Root) {
        # The folder's permissions are replaced below, so it must be the engine's own.
        $other = @(Get-ChildItem -LiteralPath $Root -Force | Where-Object { $RootEntries -notcontains $_.Name })
        if ($other.Count -ne 0) {
            throw "$Root holds $($other[0].Name), which is not part of the engine. Give the engine a folder of its own."
        }
    }
}

# --- layout and release ------------------------------------------------------

# Replaces the folder's permissions: no inheritance; Administrators and SYSTEM full
# control; the service account `AccountRights`.
function Set-FolderAcl([string]$Path, $AccountSid, [string]$AccountRights) {
    $acl = New-Object Security.AccessControl.DirectorySecurity
    $acl.SetAccessRuleProtection($true, $false)
    $grants = @(
        @{ Sid = $AdministratorsSid; Rights = 'FullControl' },
        @{ Sid = $SystemSid; Rights = 'FullControl' },
        @{ Sid = $AccountSid; Rights = $AccountRights }
    )
    foreach ($grant in $grants) {
        $rule = New-Object Security.AccessControl.FileSystemAccessRule(
            $grant.Sid,
            [Security.AccessControl.FileSystemRights]$grant.Rights,
            [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit',
            [Security.AccessControl.PropagationFlags]::None,
            [Security.AccessControl.AccessControlType]::Allow)
        $acl.AddAccessRule($rule)
    }
    [IO.Directory]::SetAccessControl($Path, $acl)
}

function New-Layout([string]$Root, $AccountSid) {
    foreach ($relative in @('python', 'releases', 'services\ai-engine', 'state\scratch\backend-v2', 'state\tmp', 'models', 'logs\ai-engine')) {
        [void][IO.Directory]::CreateDirectory((Join-Path $Root $relative))
    }
    # The engine empties its scratch folder at start and refuses to follow a link.
    foreach ($relative in @('state', 'state\scratch', 'state\scratch\backend-v2', 'state\tmp')) {
        if (Test-ReparsePoint (Join-Path $Root $relative)) { throw "$Root\$relative must be a real folder, not a link." }
    }
    # A folder made at the root of a drive lets any user add files, and these are run by
    # the service: start from a closed root.
    Set-FolderAcl $Root $AccountSid 'ReadAndExecute'
    Set-FolderAcl (Join-Path $Root 'services') $AccountSid 'ReadAndExecute'
    Set-FolderAcl (Join-Path $Root 'services\ai-engine') $AccountSid 'ReadAndExecute'
    Set-FolderAcl (Join-Path $Root 'state') $AccountSid 'Modify'
    Set-FolderAcl (Join-Path $Root 'logs\ai-engine') $AccountSid 'Modify'
}

function Install-HostConfig([string]$Source, [string]$Root) {
    $target = Join-Path $Root 'services\host.toml'
    if ($Source -ne $target) {
        if (-not (Test-Path -LiteralPath $target) -or (Get-FileHash -LiteralPath $Source).Hash -ne (Get-FileHash -LiteralPath $target).Hash) {
            Copy-Item -LiteralPath $Source -Destination $target -Force
            Write-Host "Copied the host config to $target."
        }
    }
    # Drop permissions a moved or hand-made file may have brought along.
    Invoke-Native "Resetting the permissions of $target" 'icacls.exe' @($target, '/reset', '/q')
    return $target
}

function Install-Python($Archive, [string]$Destination) {
    if (Test-Path -LiteralPath $Destination) {
        Write-Host "Python is already there: $Destination"
        return
    }
    $partial = "$Destination.partial"
    if (Test-Path -LiteralPath $partial) { [IO.Directory]::Delete($partial, $true) }
    Expand-ReleaseFolder $Archive 'python/' $partial
    [IO.Directory]::Move($partial, $Destination)
}

function Test-ReleaseInstalled([string]$Release, $Manifest) {
    $marker = Join-Path $Release 'MANIFEST.json'
    if (-not (Test-Path -LiteralPath $marker)) { return $false }
    $expected = Get-StreamSha256 (New-Object IO.MemoryStream(, $Manifest.Bytes))
    if ((Get-FileHash -LiteralPath $marker -Algorithm SHA256).Hash -ne $expected) {
        throw "$Release holds a different build with the same version. Build the zip under a new version."
    }
    return $true
}

# MANIFEST.json is written last: a release folder without it is a failed attempt.
function Install-Release($Archive, $Manifest, [string]$Release, [string]$Python) {
    if (Test-Path -LiteralPath $Release) { [IO.Directory]::Delete($Release, $true) }
    foreach ($prefix in @('app', 'wheels', 'bin', 'deploy')) {
        Expand-ReleaseFolder $Archive "$prefix/" (Join-Path $Release $prefix)
    }
    # A venv cannot be moved, so it is created where it will run.
    $venv = Join-Path $Release 'venv'
    Invoke-Native 'Creating the virtual environment' $Python @('-I', '-m', 'venv', $venv)
    $venvPython = Join-Path $venv 'Scripts\python.exe'
    $wheels = Join-Path $Release 'wheels'
    $engine = @(Get-ChildItem -LiteralPath $wheels -Filter 'reading_first_ai_engine-*.whl')
    if ($engine.Count -ne 1) { throw "Expected one reading_first_ai_engine wheel in the release, found $($engine.Count)." }
    $pip = @('-I', '-m', 'pip', '--isolated', '--disable-pip-version-check')
    Invoke-Native 'Installing the dependencies' $venvPython ($pip + @(
            'install', '--no-index', '--only-binary=:all:', '--find-links', $wheels,
            '-r', (Join-Path $Release 'app\service\requirements.lock')))
    Invoke-Native 'Installing the engine' $venvPython ($pip + @('install', '--no-index', '--no-deps', $engine[0].FullName))
    Invoke-Native 'pip check' $venvPython ($pip + @('check'))
    [IO.File]::WriteAllBytes((Join-Path $Release 'MANIFEST.json'), $Manifest.Bytes)
}

function Install-Models($Archive, $Manifest, [string]$Models) {
    foreach ($entry in $Archive.Entries) {
        if (-not $entry.FullName.StartsWith('models/', [StringComparison]::Ordinal)) { continue }
        $destination = Join-Path $Models ($entry.FullName.Substring(7) -replace '/', '\')
        if ((Test-Path -LiteralPath $destination) -and
            (Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash -eq $Manifest.Files[$entry.FullName]) {
            continue
        }
        Expand-ReleaseEntry $entry "$destination.partial"
        if (Test-Path -LiteralPath $destination) { Remove-Item -LiteralPath $destination -Force }
        [IO.File]::Move("$destination.partial", $destination)
    }
}

function Set-CurrentRelease([string]$Root, [string]$Release) {
    $current = Join-Path $Root 'current'
    if ((Get-JunctionTarget $current) -eq $Release) { return }
    if (Test-Path -LiteralPath $current) {
        if (-not (Test-ReparsePoint $current)) { throw "$current is a real folder; it must be a junction. Move it away." }
    }
    # Removes the junction only, never what it points at.
    if (Test-ReparsePoint $current) { [IO.Directory]::Delete($current) }
    New-Item -ItemType Junction -Path $current -Value $Release | Out-Null
}

function Install-Service([string]$Root, [string]$Release, [string]$HostToml, $Service) {
    $folder = Join-Path $Root "services\$ServiceName"
    $xml = Join-Path $folder "$ServiceName.xml"
    $before = if (Test-Path -LiteralPath $xml) { (Get-FileHash -LiteralPath $xml).Hash } else { '' }
    # The folder was closed to other users before this: the XML holds every secret.
    Invoke-Native 'Rendering the service XML' (Join-Path $Release 'venv\Scripts\python.exe') @(
        '-I', (Join-Path $Release 'deploy\render_service.py'), '--host-config', $HostToml, '--out', $folder)

    $exe = Join-Path $folder "$ServiceName.exe"
    $winsw = Join-Path $Release 'bin\WinSW-x64.exe'
    if (-not (Test-Path -LiteralPath $exe) -or (Get-FileHash -LiteralPath $exe).Hash -ne (Get-FileHash -LiteralPath $winsw).Hash) {
        Copy-Item -LiteralPath $winsw -Destination $exe -Force
    }
    if ($null -eq $Service) {
        Invoke-Native 'Installing the service' $exe @('install')
    }
    elseif ($Service.State -eq 'Running' -and (Get-FileHash -LiteralPath $xml).Hash -ne $before) {
        Write-Warning 'The service settings changed. Restart the service to apply them.'
    }
}

# --- later steps -------------------------------------------------------------

# TASK 9: IIS front end (URL Rewrite, ARR, HTTPS binding, web.config).
function Install-IisFrontEnd([string]$Root, [string]$Release) {
    Write-Warning "The IIS step is not part of this release yet: the engine listens on 127.0.0.1:$Port only."
}

# TASK 10: the AiEngine-Status scheduled task and the AiEngine Event Log source.
function Register-StatusMonitoring([string]$Root) {
    Write-Warning 'The status task is not part of this release yet.'
}

function Start-Engine {
    $start = Join-Path $PSScriptRoot 'Start-AiEngine.ps1' # TASK 10
    if (Test-Path -LiteralPath $start) { & $start }
    else { Start-Service -Name $ServiceName }

    $url = "http://127.0.0.1:$Port/ready"
    $last = 'no answer'
    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        try {
            $response = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 5
            Write-Host "$url -> $($response.StatusCode) $($response.Content)"
            return
        }
        catch {
            $last = $_.Exception.Message
            if ($null -ne $_.ErrorDetails) { $last = "$last $($_.ErrorDetails.Message)" }
            Start-Sleep -Seconds 1
        }
    }
    throw "The service did not become ready within 60 s: $last. See the logs\ai-engine folder."
}

# --- main --------------------------------------------------------------------

$archive = $null
$stage = $null
try {
    Write-Step 'Preflight'
    $zipPath = (Resolve-Path -LiteralPath $Zip).ProviderPath
    $configPath = (Resolve-Path -LiteralPath $HostConfig).ProviderPath
    Test-Machine

    Write-Step 'Verifying the release zip'
    Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem, System.Web.Extensions
    $archive = [IO.Compression.ZipFile]::OpenRead($zipPath)
    $manifest = Test-Release $archive

    # host.toml is read by the release's own Python and renderer.
    $stage = Join-Path ([IO.Path]::GetTempPath()) ('ai-engine-install-' + [guid]::NewGuid().ToString('N'))
    Expand-ReleaseFolder $archive 'python/' (Join-Path $stage 'python')
    Expand-ReleaseEntry $archive.GetEntry('deploy/render_service.py') (Join-Path $stage 'render_service.py')
    $stagedPython = Join-Path $stage 'python\python.exe'
    $settings = Get-NativeOutput 'Reading the host config' $stagedPython @(
        '-I', (Join-Path $stage 'render_service.py'), '--host-config', $configPath, '--describe') | ConvertFrom-Json
    $pythonVersion = Get-NativeOutput 'Running the bundled Python' $stagedPython @(
        '-I', '-c', 'import platform; print(platform.python_version())')

    $root = [IO.Path]::GetFullPath($settings.root)
    $release = Join-Path $root "releases\$($manifest.Version)"
    $python = Join-Path $root "python\$pythonVersion"
    $accountSid = Get-AccountSid $settings.account_domain $settings.account_user
    $service = Get-CimInstance Win32_Service -Filter "Name='$ServiceName'"
    $installed = Test-ReleaseInstalled $release $manifest
    Test-InstallTarget $root $installed
    Test-ExistingService $service $root $release $accountSid
    Test-PortFree $service
    Test-NoDotEnv $root

    Write-Step "Folders and permissions under $root"
    New-Layout $root $accountSid
    $hostToml = Install-HostConfig $configPath $root

    Write-Step "Python $pythonVersion"
    Install-Python $archive $python

    Write-Step "Release $($manifest.Version)"
    if ($installed) { Write-Host 'Already installed.' }
    else { Install-Release $archive $manifest $release (Join-Path $python 'python.exe') }

    Write-Step 'Models'
    Install-Models $archive $manifest (Join-Path $root 'models')

    Write-Step 'Current release'
    Set-CurrentRelease $root $release

    Write-Step 'Windows service'
    Install-Service $root $release $hostToml $service

    if ($SkipIis) { Write-Step 'IIS: skipped (-SkipIis)' }
    else {
        Write-Step 'IIS'
        Install-IisFrontEnd $root $release
    }

    Write-Step 'Status monitoring'
    Register-StatusMonitoring $root

    Write-Step 'Starting the service'
    Start-Engine
    Write-Step "Installed $($manifest.Version)"
}
catch {
    Write-Host "Install failed: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host $_.ScriptStackTrace
    exit 1
}
finally {
    if ($null -ne $archive) { $archive.Dispose() }
    if ($null -ne $stage -and (Test-Path -LiteralPath $stage)) {
        Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    }
}
