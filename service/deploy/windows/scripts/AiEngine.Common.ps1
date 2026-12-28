<#
Shared functions of the AI engine's Windows scripts (Deploy-, Install-, Start-, Stop-,
Uninstall-AiEngine.ps1 and Get-AiEngineStatus.ps1). Dot-source it; it runs nothing itself.
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$ServiceName = 'ai-engine'
$MinimumBuild = 17763
$MinimumFreeBytes = 20GB
# Everything the kit puts in the install folder. Anything else means it is shared.
# iis\ (the IIS site's files) and tools\ (our own win-acme) exist in IIS mode only.
$RootEntries = @('current', 'iis', 'logs', 'models', 'python', 'releases', 'services', 'state', 'tools')
$AdministratorsSid = New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')
$SystemSid = New-Object Security.Principal.SecurityIdentifier('S-1-5-18')
# Access-mask bits (FileSystemRights plus the generic rights an ACE may carry).
$ReadMask = [int64]0x1 -bor [int64]0x10000000 -bor [int64]2147483648
$WriteMask = [int64](0x2 -bor 0x4 -bor 0x10 -bor 0x40 -bor 0x100 -bor 0x10000 -bor 0x40000 -bor 0x80000 -bor 0x10000000 -bor 0x40000000)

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

# --- paths, links and owners -------------------------------------------------

# The attributes of a path without following it, or $null if there is nothing there
# (a link whose target is gone still counts as there).
function Get-PathAttributes([string]$Path) {
    try { return [IO.File]::GetAttributes($Path) }
    catch {
        $problem = $_.Exception
        if ($problem -is [Management.Automation.MethodInvocationException] -and $null -ne $problem.InnerException) {
            $problem = $problem.InnerException
        }
        if ($problem -is [IO.FileNotFoundException] -or $problem -is [IO.DirectoryNotFoundException]) { return $null }
        throw
    }
}

function Test-PathExists([string]$Path) {
    return ($null -ne (Get-PathAttributes $Path))
}

function Test-ReparsePoint([string]$Path) {
    $attributes = Get-PathAttributes $Path
    return ($null -ne $attributes -and ($attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)
}

# Refuses a layout folder that is a link or junction (or a file): creating children in it
# or changing its permissions would act on whatever it points at.
function Assert-RealFolder([string]$Path) {
    $attributes = Get-PathAttributes $Path
    if ($null -eq $attributes) { return }
    if (($attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        throw "$Path is a link or junction; it must be a real folder. Remove the link itself (never its contents), check what it pointed at, then run this again."
    }
    if (($attributes -band [IO.FileAttributes]::Directory) -eq 0) {
        throw "$Path is a file; it must be a folder. Move it away, then run this again."
    }
}

# Removes the link itself, never what it points at: a non-recursive delete of a junction or
# directory symlink removes only the reparse point. No path ever goes through cmd.exe.
function Remove-Link([string]$Path) {
    if (([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::Directory) -ne 0) {
        [IO.Directory]::Delete($Path, $false)
    }
    else {
        [IO.File]::Delete($Path)
    }
}

function Get-JunctionTarget([string]$Path) {
    if (-not (Test-ReparsePoint $Path)) { return $null }
    $item = Get-Item -LiteralPath $Path -Force
    if ([string]$item.LinkType -ne 'Junction') { return $null }
    $target = [string]@($item.Target)[0]
    return [IO.Path]::GetFullPath(($target -replace '^\\\?\?\\', ''))
}

# Every file and folder under `Path`. Links are listed but never followed; folders in
# `Skip` are listed but not entered.
function Get-TreeEntries([string]$Path, [string[]]$Skip = @()) {
    $pending = New-Object 'Collections.Generic.Stack[string]'
    $pending.Push($Path)
    while ($pending.Count -gt 0) {
        $folder = $pending.Pop()
        try { $items = (New-Object IO.DirectoryInfo($folder)).GetFileSystemInfos() }
        catch {
            throw "Cannot list $folder ($($_.Exception.Message)). Check what it holds, delete it, then run this again."
        }
        foreach ($item in $items) {
            $item
            $isLink = ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0
            if ($item -is [IO.DirectoryInfo] -and -not $isLink -and $Skip -notcontains $item.FullName) {
                $pending.Push($item.FullName)
            }
        }
    }
}

function Get-AccountName($Sid) {
    try { return $Sid.Translate([Security.Principal.NTAccount]).Value }
    catch { return $Sid.Value }
}

function Get-OwnerSid([string]$Path) {
    try { $acl = Get-Acl -LiteralPath $Path }
    catch { throw "Cannot read the permissions of $Path ($($_.Exception.Message))." }
    return $acl.GetOwner([Security.Principal.SecurityIdentifier])
}

function Test-TrustedOwner([string]$Path) {
    $owner = Get-OwnerSid $Path
    return ($owner.Equals($AdministratorsSid) -or $owner.Equals($SystemSid))
}

# An access mask as an unsigned number: GENERIC_READ is the sign bit.
function Get-RightsMask($Rights) {
    return [int64][BitConverter]::ToUInt32([BitConverter]::GetBytes([int]$Rights), 0)
}

# True when the folder is as this script leaves it: owned by Administrators or SYSTEM, no
# inherited permissions, and nobody else may write to it.
function Test-Locked([string]$Path) {
    if (-not (Test-TrustedOwner $Path)) { return $false }
    $acl = Get-Acl -LiteralPath $Path
    if (-not $acl.AreAccessRulesProtected) { return $false }
    foreach ($rule in $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
        if ($rule.AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow) { continue }
        if ($rule.IdentityReference.Equals($AdministratorsSid) -or $rule.IdentityReference.Equals($SystemSid)) { continue }
        if (((Get-RightsMask $rule.FileSystemRights) -band $WriteMask) -ne 0) { return $false }
    }
    return $true
}

# --- preflight ---------------------------------------------------------------

function Test-Elevated {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Run this script from an elevated PowerShell (Run as administrator).'
    }
    if (-not [Environment]::Is64BitProcess) { throw 'Run this script in 64-bit PowerShell.' }
}

function Test-Machine {
    Test-Elevated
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

# A local, absolute folder that is not a drive root.
function Resolve-InstallRoot([string]$Path) {
    if (-not [IO.Path]::IsPathRooted($Path) -or $Path.StartsWith('\\')) {
        throw "The install folder must be an absolute path on a local drive, such as D:\ai-engine (got '$Path')."
    }
    $full = [IO.Path]::GetFullPath($Path).TrimEnd('\')
    if ($null -eq [IO.Path]::GetDirectoryName($full)) { throw "The install folder cannot be a drive root ($full)." }
    return $full
}

function Test-InstallDrive([string]$Root, [bool]$CheckSpace) {
    $drive = New-Object IO.DriveInfo([IO.Path]::GetPathRoot($Root))
    if (-not $drive.IsReady -or $drive.DriveType -ne [IO.DriveType]::Fixed -or $drive.DriveFormat -ne 'NTFS') {
        throw "$Root must be on a fixed NTFS drive."
    }
    if ($CheckSpace -and $drive.AvailableFreeSpace -lt $MinimumFreeBytes) {
        throw "At least 20 GB must be free on $($drive.Name)"
    }
    # Every folder above the root must be real, or the install would land somewhere else.
    $parent = [IO.Path]::GetDirectoryName($Root)
    while ($parent) {
        if (Test-ReparsePoint $parent) { throw "$parent is a link or junction. Install into a folder whose parents are all real folders." }
        $parent = [IO.Path]::GetDirectoryName($parent)
    }
    if (Test-PathExists $Root) {
        Assert-RealFolder $Root
        # The folder's permissions are replaced below, so it must be the engine's own.
        $other = @(Get-ChildItem -LiteralPath $Root -Force | Where-Object { $RootEntries -notcontains $_.Name })
        if ($other.Count -ne 0) {
            throw "$Root holds $($other[0].Name), which is not part of the engine. Give the engine a folder of its own."
        }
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

    $required = @('bin/WinSW-x64.exe', 'python/python.exe', 'app/service/requirements.lock', 'deploy/render_service.py',
        'deploy/install_check.py', 'deploy/ports.py', 'deploy/make_cert.py', 'deploy/probe_signed.py', 'deploy/status.py',
        'deploy/iis/web.config', 'deploy/iis/index.html')
    foreach ($needed in $required) {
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

# host.toml holds every secret: refuse it while anyone else can read it.
function Test-HostConfigAcl([string]$Path, $AccountSid) {
    if (Test-ReparsePoint $Path) { throw "$Path is a link. Give the path of the real file." }
    $me = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $allowed = @($AdministratorsSid, $SystemSid, $AccountSid, $me)
    $acl = Get-Acl -LiteralPath $Path
    foreach ($rule in $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
        if ($rule.AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow) { continue }
        if (((Get-RightsMask $rule.FileSystemRights) -band $ReadMask) -eq 0) { continue }
        $sid = $rule.IdentityReference
        if (@($allowed | Where-Object { $_.Equals($sid) }).Count -ne 0) { continue }
        throw ("$Path can be read by $(Get-AccountName $sid). Only Administrators, SYSTEM, the service " +
            'account and you may read it: keep it in <root>\services (run Deploy-AiEngine.ps1 -Prepare ' +
            'first) or remove the other permissions. If others could read it, rotate every secret in it ' +
            '(both HMAC secrets, the API keys and the account password) before installing.')
    }
}

# An installed service must be this one: same folder, same account.
function Test-ExistingService($Service, [string]$Root, $AccountSid) {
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
}

# The engine refuses to start beside a .env, and the legacy modules would load one.
function Test-NoDotEnvAbove([string]$Root) {
    $folder = $Root
    while ($folder) {
        $candidate = Join-Path $folder '.env'
        if (Test-PathExists $candidate) { throw "Remove $candidate : a .env file overrides the service settings." }
        $folder = [IO.Path]::GetDirectoryName($folder)
    }
}

# Inside the root, once it is locked and holds no links. state\ holds only the running
# engine's working files, which come and go.
function Test-NoDotEnvInside([string]$Root) {
    $found = @(Get-TreeEntries $Root @((Join-Path $Root 'state')) | Where-Object { $_.Name -eq '.env' })
    if ($found.Count -ne 0) { throw "Remove $($found[0].FullName) : a .env file overrides the service settings." }
}

# --- ownership and permissions -----------------------------------------------

# Processes running as the service account (they could write into state\ and logs\).
# Processes whose owner Windows may refuse to tell even an administrator: the kernel's own
# (PID 0 and 4, and the path-less ones it starts itself, such as Registry and Memory
# Compression), the protected system processes in System32, and Defender's engine. Matched
# by PID or by executable path, never by name alone.
function Test-ProtectedSystemProcess($Process) {
    if ($Process.ProcessId -eq 0 -or $Process.ProcessId -eq 4) { return $true }
    $path = [string]$Process.ExecutablePath
    if ($path -eq '') { return ($Process.ParentProcessId -eq 4) }
    $system32 = (Join-Path $env:SystemRoot 'System32') + '\'
    $systemNames = @('smss.exe', 'csrss.exe', 'wininit.exe', 'services.exe', 'lsass.exe', 'lsaiso.exe',
        'winlogon.exe', 'fontdrvhost.exe', 'dwm.exe', 'svchost.exe', 'sgrmbroker.exe')
    $folder = [IO.Path]::GetDirectoryName($path) + '\'
    $name = [IO.Path]::GetFileName($path).ToLowerInvariant()
    if ($folder -eq $system32 -and $systemNames -contains $name) { return $true }
    $defender = @(
        (Join-Path $env:ProgramData 'Microsoft\Windows Defender\Platform') + '\',
        (Join-Path $env:ProgramFiles 'Windows Defender') + '\')
    foreach ($prefix in $defender) {
        if ($path.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) -and
            @('msmpeng.exe', 'nissrv.exe', 'mpdefendercoreservice.exe') -contains $name) { return $true }
    }
    return $false
}

# Processes that run, or may run, as the service account. Fails closed: a process whose
# owner cannot be read, that still exists and is not a protected system process, counts.
function Get-AccountProcesses($AccountSid) {
    foreach ($process in @(Get-CimInstance Win32_Process)) {
        if ($process.ProcessId -eq 0 -or $process.ProcessId -eq 4) { continue }
        $owner = $null
        try { $owner = Invoke-CimMethod -InputObject $process -MethodName GetOwnerSid }
        catch { $owner = $null }
        if ($null -ne $owner -and $owner.ReturnValue -eq 0) {
            if ($owner.Sid -eq $AccountSid.Value) { $process }
            continue
        }
        $still = Get-CimInstance Win32_Process -Filter "ProcessId=$($process.ProcessId)"
        if ($null -eq $still -or $still.CreationDate -ne $process.CreationDate) { continue }
        if (-not (Test-ProtectedSystemProcess $still)) { $still }
    }
}

# Stops the service and waits until nothing runs as its account, so nothing can change the
# folders while they are checked. It stays stopped until the install starts it at the end.
function Stop-EngineProcesses($AccountSid) {
    $running = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if ($null -ne $running -and $running.Status -ne 'Stopped') {
        Write-Host "Stopping the $ServiceName service."
        Stop-Service -Name $ServiceName
    }
    $left = @()
    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        $left = @(Get-AccountProcesses $AccountSid)
        if ($left.Count -eq 0) { return }
        Start-Sleep -Seconds 5
    }
    $listed = @($left | ForEach-Object { "$($_.ProcessId) ($($_.Name) $($_.ExecutablePath))" }) -join ', '
    throw "These processes run as the service account, or their owner cannot be read: $listed. Stop them, then run this again."
}

# The install folder is adopted only if this script locked it (-Prepare or an earlier
# install), or if it is empty, or if it holds nothing but services\host.toml (written by
# hand before -Prepare existed). Anything else may hold planted files: refused.
function Test-AdoptableRoot([string]$Root) {
    if (-not (Test-PathExists $Root) -or (Test-Locked $Root)) { return }
    $entries = @((New-Object IO.DirectoryInfo($Root)).GetFileSystemInfos())
    if ($entries.Count -eq 0) { return }
    $real = { param($Item) ($Item.Attributes -band [IO.FileAttributes]::ReparsePoint) -eq 0 }
    if ($entries.Count -eq 1 -and $entries[0].Name -eq 'services' -and $entries[0] -is [IO.DirectoryInfo] -and (& $real $entries[0])) {
        $inner = @($entries[0].GetFileSystemInfos())
        if ($inner.Count -eq 1 -and $inner[0].Name -eq 'host.toml' -and $inner[0] -isnot [IO.DirectoryInfo] -and (& $real $inner[0])) { return }
    }
    throw ("$Root already exists, is not empty and was not locked by this script, so it may hold " +
        'planted files. Check what it holds and delete it (or pick a new folder), run ' +
        'Deploy-AiEngine.ps1 -Prepare -Root <folder>, then run this again.')
}

# Every folder of the layout, parents first. `Versions` are python\<v> and releases\<v>.
function Get-LayoutFolders([string]$Root, [string[]]$Versioned = @()) {
    $folders = @($Root)
    foreach ($relative in @('logs', 'logs\ai-engine', 'services', 'services\ai-engine', 'python', 'releases', 'models', 'state', 'state\scratch', 'state\scratch\backend-v2', 'state\tmp')) {
        $folders += Join-Path $Root $relative
    }
    return $folders + $Versioned
}

# A protected ACL: no inheritance; owner Administrators; Administrators and SYSTEM full
# control; the service account (if given) `AccountRights`.
function New-FolderSecurity($AccountSid, [string]$AccountRights) {
    $acl = New-Object Security.AccessControl.DirectorySecurity
    $acl.SetOwner($AdministratorsSid)
    $acl.SetAccessRuleProtection($true, $false)
    $grants = @(
        @{ Sid = $AdministratorsSid; Rights = 'FullControl' },
        @{ Sid = $SystemSid; Rights = 'FullControl' }
    )
    if ($null -ne $AccountSid) { $grants += @{ Sid = $AccountSid; Rights = $AccountRights } }
    foreach ($grant in $grants) {
        $rule = New-Object Security.AccessControl.FileSystemAccessRule(
            $grant.Sid,
            [Security.AccessControl.FileSystemRights]$grant.Rights,
            [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit',
            [Security.AccessControl.PropagationFlags]::None,
            [Security.AccessControl.AccessControlType]::Allow)
        $acl.AddAccessRule($rule)
    }
    return $acl
}

# Replaces the folder's owner and permissions with New-FolderSecurity's.
function Set-FolderAcl([string]$Path, $AccountSid, [string]$AccountRights) {
    Assert-RealFolder $Path
    [IO.Directory]::SetAccessControl($Path, (New-FolderSecurity $AccountSid $AccountRights))
}

# `current` is the one link the layout expects: a junction to a folder in releases\.
function Repair-CurrentJunction([string]$Root) {
    $current = Join-Path $Root 'current'
    if (-not (Test-ReparsePoint $current)) { return }
    $target = Get-JunctionTarget $current
    $releases = (Join-Path $Root 'releases') + '\'
    $ok = $null -ne $target -and $target.StartsWith($releases, [StringComparison]::OrdinalIgnoreCase) -and
        $target.Length -gt $releases.Length -and $target.Substring($releases.Length).IndexOf('\') -lt 0
    if (-not $ok) {
        Write-Warning "$current pointed at '$target', not at a release: removed the link."
        Remove-Link $current
    }
}

# Links found under the root are removed (the link only). Returns the layout folders that
# are links: those stop the install, because what they point at has to be checked by hand.
function Remove-StrayLinks([string]$Root, [string[]]$Layout) {
    $current = Join-Path $Root 'current'
    $layoutLinks = @()
    foreach ($item in @(Get-TreeEntries $Root)) {
        if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -eq 0) { continue }
        if ($item.FullName -eq $current) { continue }
        if ($Layout -contains $item.FullName) {
            $layoutLinks += $item.FullName
            continue
        }
        Write-Warning "Removed the link $($item.FullName): the install folder never holds links."
        Remove-Link $item.FullName
    }
    return $layoutLinks
}

function Test-TrustedOwnerSafely([string]$Path) {
    try { return (Test-TrustedOwner $Path) }
    catch { return $false }
}

# The code folders (python, releases, models, services\ai-engine, and every python\<v> and
# releases\<v>) that
# must be deleted rather than reused. Decided BEFORE anything changes an owner or a
# permission, because Lock-Root makes Administrators the owner of everything:
#   - the root was not locked before this run (others could write in it): all of them;
#   - otherwise: each one whose owner is not Administrators or SYSTEM.
# Links are left out: Lock-Root removes them or stops on them.
function Get-UntrustedCodeFolders([string]$Root) {
    $untrusted = @()
    if (-not (Test-PathExists $Root) -or (Test-ReparsePoint $Root)) { return $untrusted }
    $locked = $false
    try { $locked = Test-Locked $Root }
    catch { $locked = $false }
    foreach ($name in @('python', 'releases', 'models', 'services\ai-engine')) {
        $folder = Join-Path $Root $name
        if (-not (Test-PathExists $folder) -or (Test-ReparsePoint $folder)) { continue }
        if (-not $locked -or -not (Test-TrustedOwnerSafely $folder)) {
            $untrusted += $folder
            continue
        }
        if ($name -eq 'models' -or $name -eq 'services\ai-engine') { continue }
        try { $children = @((New-Object IO.DirectoryInfo($folder)).GetFileSystemInfos()) }
        catch {
            $untrusted += $folder
            continue
        }
        foreach ($child in $children) {
            if (($child.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
            if (-not (Test-TrustedOwnerSafely $child.FullName)) { $untrusted += $child.FullName }
        }
    }
    return $untrusted
}

function Remove-UntrustedFolders([string[]]$Untrusted, [bool]$Strict) {
    $failed = @()
    foreach ($folder in $Untrusted) {
        if (-not (Test-PathExists $folder) -or (Test-ReparsePoint $folder)) { continue }
        Write-Warning "Deleting $folder : it was not made by this installer (its owner, or the install folder's permissions, were not Administrators' own)."
        try { Remove-Folder $folder }
        catch {
            if ($Strict) { throw }
            $failed += $folder
        }
    }
    return $failed
}

# Takes the root back before anything in it is trusted, in this order:
#   1. refuse a root that someone else owns;
#   2. remove every link under it (a layout folder that is a link stops the install) and
#      delete the code folders found untrusted beforehand. This comes first because
#      `icacls /T` recurses THROUGH junctions even with /L (/L only stops it acting on the
#      target as an object), and an inheritable permission set on a folder could reach
#      through one too;
#   3. take the service account's write access to state\ and logs\ai-engine away (no
#      process runs as it: Stop-EngineProcesses), and look for links once more;
#   4. make Administrators the owner of everything, replace the permissions top-down;
#   5. delete what step 2 could not, now that Administrators own it.
# Planted code is deleted in the same run even if a later step fails, so a failed run
# cannot leave it owned by Administrators for the next run to trust.
function Lock-Root([string]$Root, [string[]]$Layout, $AccountSid, [string[]]$Untrusted) {
    if (-not (Test-PathExists $Root)) {
        # Created closed: there is no moment at which other users may add to it. If someone
        # made the folder first, CreateDirectory succeeds anyway: check what we got.
        [void][IO.Directory]::CreateDirectory($Root, (New-FolderSecurity $AccountSid 'ReadAndExecute'))
        Assert-RealFolder $Root
        if (-not (Test-Locked $Root) -or @((New-Object IO.DirectoryInfo($Root)).GetFileSystemInfos()).Count -ne 0) {
            throw "$Root was created by someone else at the same moment (it is not locked, or not empty). Check what it holds, delete it, then run this again."
        }
        return
    }
    Assert-RealFolder $Root
    if (-not (Test-TrustedOwner $Root)) {
        throw ("$Root is owned by $(Get-AccountName (Get-OwnerSid $Root)), not by Administrators or SYSTEM. " +
            'Someone else made it: check what it holds, delete it, then run this again.')
    }
    Repair-CurrentJunction $Root
    $layoutLinks = @(Remove-StrayLinks $Root $Layout)
    $remaining = @(Remove-UntrustedFolders $Untrusted $false)
    if ($layoutLinks.Count -ne 0) {
        # Nothing below may change an owner or a permission while a link is there.
        if ($remaining.Count -ne 0) { [void](Remove-UntrustedFolders $remaining $true) }
        throw "$($layoutLinks[0]) is a link or junction; it must be a real folder. Remove the link itself (never its contents), check what it pointed at, then run this again."
    }

    $failures = @()
    try {
        # No process runs as the service account now (Stop-EngineProcesses), so nothing can
        # add to state\ or logs\ while this runs. Their files may be hard links to protected
        # files, so no recursive owner or permission change ever runs over them:
        Clear-ServiceWritableFolders $Root $AccountSid
        $layoutLinks = @(Remove-StrayLinks $Root $Layout)
        if ($layoutLinks.Count -ne 0) { Assert-RealFolder $layoutLinks[0] }
        $codeFolders = @('python', 'releases', 'models', 'services') | ForEach-Object { Join-Path $Root $_ } |
            Where-Object { (Test-PathExists $_) -and -not (Test-ReparsePoint $_) }
        $ownOnly = @($Root, (Join-Path $Root 'logs'), (Join-Path $Root 'logs\ai-engine'), (Join-Path $Root 'state')) |
            Where-Object { (Test-PathExists $_) -and -not (Test-ReparsePoint $_) }
        foreach ($folder in $ownOnly) {
            Invoke-Native "Taking ownership of $folder" 'icacls.exe' @($folder, '/setowner', '*S-1-5-32-544', '/C', '/L', '/Q')
        }
        foreach ($folder in $codeFolders) {
            Invoke-Native "Taking ownership of $folder" 'icacls.exe' @($folder, '/setowner', '*S-1-5-32-544', '/T', '/C', '/L', '/Q')
        }
        # IIS mode: the site's files and our win-acme. Owned by Administrators; their own
        # permissions stay (the app pool's read grant on iis\, win-acme's on its data).
        foreach ($folder in @('iis', 'tools') | ForEach-Object { Join-Path $Root $_ } |
            Where-Object { (Test-PathExists $_) -and -not (Test-ReparsePoint $_) }) {
            Invoke-Native "Taking ownership of $folder" 'icacls.exe' @($folder, '/setowner', '*S-1-5-32-544', '/T', '/C', '/L', '/Q')
        }
        Set-FolderAcl $Root $AccountSid 'ReadAndExecute'
        foreach ($folder in $codeFolders) {
            Invoke-Native "Resetting the permissions under $folder" 'icacls.exe' @($folder, '/reset', '/T', '/C', '/L', '/Q')
        }
        $logs = Join-Path $Root 'logs'
        if (Test-PathExists $logs) { Invoke-Native "Resetting the permissions of $logs" 'icacls.exe' @($logs, '/reset', '/C', '/L', '/Q') }
    }
    catch { $failures += $_.Exception.Message }
    [void](Remove-UntrustedFolders $remaining $true)
    if ($failures.Count -ne 0) { throw $failures[0] }
}

# The rule for the folders the service account can write (state\ and logs\ai-engine):
#   - state\ is emptied (its scratch and tmp folders are wiped at every start anyway) and
#     recreated by New-Layout; deleting a hard link removes only its name;
#   - logs\ holds only ai-engine\; logs\ai-engine keeps its files and their permissions
#     when the folder's own permissions are already this script's. Otherwise it is
#     emptied, because setting them would propagate to every file in it.
# Owners and permissions are then set on these folders only, never recursively.
function Clear-ServiceWritableFolders([string]$Root, $AccountSid) {
    $state = Join-Path $Root 'state'
    if ((Test-PathExists $state) -and -not (Test-ReparsePoint $state)) {
        foreach ($item in @((New-Object IO.DirectoryInfo($state)).GetFileSystemInfos())) { Remove-Folder $item.FullName $true }
    }
    $logs = Join-Path $Root 'logs'
    if ((Test-PathExists $logs) -and -not (Test-ReparsePoint $logs)) {
        foreach ($item in @((New-Object IO.DirectoryInfo($logs)).GetFileSystemInfos())) {
            # iis\ is our IIS site's log folder (IIS mode); it keeps its files.
            if ($item.Name -ne 'ai-engine' -and -not ($item.Name -eq 'iis' -and $item -is [IO.DirectoryInfo] -and
                    ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -eq 0)) {
                Write-Warning "Removing $($item.FullName): logs\ holds only ai-engine\ and iis\."
                Remove-Folder $item.FullName $true
            }
        }
    }
    $engineLogs = Join-Path $Root 'logs\ai-engine'
    if ((Test-PathExists $engineLogs) -and -not (Test-ReparsePoint $engineLogs) -and
        -not (Test-FolderAclIs $engineLogs $AccountSid 'Modify')) {
        Write-Warning "$engineLogs did not have this script's permissions: its old log files are removed."
        Remove-Folder $engineLogs $true
    }
}

# True when the folder's owner and permissions are exactly what Set-FolderAcl writes.
function Test-FolderAclIs([string]$Path, $AccountSid, [string]$AccountRights) {
    if ($null -eq $AccountSid) { return $false }
    $acl = Get-Acl -LiteralPath $Path
    if (-not $acl.GetOwner([Security.Principal.SecurityIdentifier]).Equals($AdministratorsSid)) { return $false }
    if (-not $acl.AreAccessRulesProtected) { return $false }
    $rules = @($acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]))
    $want = @{ $AdministratorsSid.Value = 'FullControl'; $SystemSid.Value = 'FullControl'; $AccountSid.Value = $AccountRights }
    if ($rules.Count -ne $want.Count) { return $false }
    $both = [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
    $sync = [Security.AccessControl.FileSystemRights]::Synchronize
    foreach ($rule in $rules) {
        $sid = $rule.IdentityReference.Value
        if (-not $want.ContainsKey($sid) -or $rule.IsInherited -or
            $rule.AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow -or
            $rule.InheritanceFlags -ne $both -or
            $rule.PropagationFlags -ne [Security.AccessControl.PropagationFlags]::None -or
            ($rule.FileSystemRights -bor $sync) -ne ([Security.AccessControl.FileSystemRights]$want[$sid] -bor $sync)) {
            return $false
        }
        $want.Remove($sid)
    }
    return $true
}

function New-Layout([string]$Root, $AccountSid, [string[]]$Layout, [string[]]$Versioned) {
    foreach ($folder in $Layout) {
        Assert-RealFolder $folder
        # python\<v> and releases\<v> exist only once unpacked.
        if ($Versioned -notcontains $folder) { [void][IO.Directory]::CreateDirectory($folder) }
    }
    # The service reads its code and its settings, and writes only its state and its logs.
    # Those two get an inheritable Modify grant: look for links in them once more first.
    foreach ($writable in @((Join-Path $Root 'state'), (Join-Path $Root 'logs\ai-engine'))) {
        $layoutLinks = @(Remove-StrayLinks $writable $Layout)
        if ($layoutLinks.Count -ne 0) { Assert-RealFolder $layoutLinks[0] }
    }
    Set-FolderAcl $Root $AccountSid 'ReadAndExecute'
    foreach ($code in @('python', 'releases', 'models', 'services', 'services\ai-engine')) {
        Set-FolderAcl (Join-Path $Root $code) $AccountSid 'ReadAndExecute'
    }
    # state\ was emptied by Lock-Root; its scratch and tmp folders are new and empty.
    Set-FolderAcl (Join-Path $Root 'state') $AccountSid 'Modify'
    # Set only when needed: setting it propagates to the log files, which may be hard links.
    $engineLogs = Join-Path $Root 'logs\ai-engine'
    if (-not (Test-FolderAclIs $engineLogs $AccountSid 'Modify')) {
        if (@((New-Object IO.DirectoryInfo($engineLogs)).GetFileSystemInfos()).Count -ne 0) {
            throw "$engineLogs is not empty and does not have this script's permissions. Run this again."
        }
        Set-FolderAcl $engineLogs $AccountSid 'Modify'
    }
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

# --- reused folders ----------------------------------------------------------

# What install_check.py finds wrong with a folder, run by the Python from the verified zip.
function Get-FolderProblems($Check, [string]$Kind, [string]$Folder) {
    $output = Get-NativeOutput "Checking $Folder" $Check.Python @(
        '-I', $Check.Script, '--manifest', $Check.Manifest, '--kind', $Kind, '--folder', $Folder)
    return @(($output | ConvertFrom-Json).problems)
}

# True when a folder found on disk (whose owner Lock-Root has already vouched for) holds
# exactly what the release unpacks; otherwise it is unpacked again.
function Test-ReusedFolder($Check, [string]$Kind, [string]$Folder) {
    $problems = @(Get-FolderProblems $Check $Kind $Folder)
    if ($problems.Count -eq 0) { return $true }
    Write-Warning "$Folder does not match the release ($($problems.Count) problem(s), first: $($problems[0])): unpacking it again."
    return $false
}

# Deletes a folder or file and everything in it. Links inside are removed first, as links,
# so nothing outside the folder is ever reached; read-only files are made writable.
# In folders the service account can write (`KeepAttributes`), a file may be a hard link to
# a protected file elsewhere: deleting removes only its name, but changing its attributes
# would change that file, so they are left alone there.
function Remove-Folder([string]$Path, [bool]$KeepAttributes = $false) {
    if (Test-ReparsePoint $Path) {
        Remove-Link $Path
        return
    }
    try {
        if (([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::Directory) -eq 0) {
            if (-not $KeepAttributes) { [IO.File]::SetAttributes($Path, [IO.FileAttributes]::Normal) }
            [IO.File]::Delete($Path)
            return
        }
        foreach ($item in @(Get-TreeEntries $Path)) {
            if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { Remove-Link $item.FullName }
            elseif (-not $KeepAttributes -and $item -isnot [IO.DirectoryInfo] -and ($item.Attributes -band [IO.FileAttributes]::ReadOnly) -ne 0) { $item.Attributes = [IO.FileAttributes]::Normal }
        }
        [IO.Directory]::Delete($Path, $true)
    }
    catch { throw "Cannot delete $Path ($($_.Exception.Message)). Stop the $ServiceName service, then run this again." }
}

# Bytecode caches can hide code that the manifest check would not see: they are deleted
# before every check, and Python writes them again.
function Remove-BytecodeCaches([string]$Folder) {
    $caches = @(Get-TreeEntries $Folder | Where-Object { $_ -is [IO.DirectoryInfo] -and $_.Name -eq '__pycache__' })
    foreach ($cache in $caches) {
        if (Test-PathExists $cache.FullName) { Remove-Folder $cache.FullName }
    }
}

function Install-Python($Archive, $Check, [string]$Destination) {
    if (Test-PathExists $Destination) {
        Remove-BytecodeCaches $Destination
        if (Test-ReusedFolder $Check 'python' $Destination) {
            Write-Host "Python is already there and matches the release: $Destination"
            return
        }
        Remove-Folder $Destination
    }
    $partial = "$Destination.partial"
    if (Test-PathExists $partial) { Remove-Folder $partial }
    Expand-ReleaseFolder $Archive 'python/' $partial
    [IO.Directory]::Move($partial, $Destination)
}

function Test-SameManifest([string]$Release, $Manifest) {
    $marker = Join-Path $Release 'MANIFEST.json'
    if (-not (Test-Path -LiteralPath $marker -PathType Leaf)) { return $false }
    $expected = Get-StreamSha256 (New-Object IO.MemoryStream(, $Manifest.Bytes))
    return ((Get-FileHash -LiteralPath $marker -Algorithm SHA256).Hash -eq $expected)
}

# MANIFEST.json is written last: a release folder without it is a failed attempt.
function Install-Release($Archive, $Manifest, [string]$Release, [string]$Python) {
    if (Test-PathExists $Release) { Remove-Folder $Release }
    foreach ($prefix in @('app', 'wheels', 'bin', 'deploy')) {
        Expand-ReleaseFolder $Archive "$prefix/" (Join-Path $Release $prefix)
    }
    New-ReleaseVenv $Release $Python
    [IO.File]::WriteAllBytes((Join-Path $Release 'MANIFEST.json'), $Manifest.Bytes)
}

# A reused release keeps its checked files; its venv, which no manifest covers, is always
# built again from the verified wheels.
function Update-ReleaseVenv($Archive, $Check, $Manifest, [string]$Release, [string]$Python) {
    $venv = Join-Path $Release 'venv'
    if (Test-PathExists $venv) { Remove-Folder $venv }
    Remove-BytecodeCaches $Release
    if (-not (Test-ReusedFolder $Check 'release' $Release)) {
        Install-Release $Archive $Manifest $Release $Python
        return
    }
    Write-Host 'The release files match; building its virtual environment again.'
    New-ReleaseVenv $Release $Python
}

function New-ReleaseVenv([string]$Release, [string]$Python) {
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
}

# models\ is shared by every release; files of other releases may stay, executables may not.
function Install-Models($Archive, $Check, [string]$Models) {
    $empty = (Test-PathExists $Models) -and @((New-Object IO.DirectoryInfo($Models)).GetFileSystemInfos()).Count -eq 0
    if (-not $empty -and (Test-PathExists $Models)) {
        if (Test-ReusedFolder $Check 'models' $Models) {
            Write-Host 'The models are already there and match the release.'
            return
        }
        Remove-Folder $Models
        [void][IO.Directory]::CreateDirectory($Models)
    }
    Expand-ReleaseFolder $Archive 'models/' $Models
}

function Set-CurrentRelease([string]$Root, [string]$Release) {
    $current = Join-Path $Root 'current'
    if ((Get-JunctionTarget $current) -eq $Release) { return }
    if ((Test-PathExists $current) -and -not (Test-ReparsePoint $current)) {
        throw "$current is a real folder; it must be a junction. Move it away."
    }
    # Removes the junction only, never what it points at.
    if (Test-ReparsePoint $current) { Remove-Link $current }
    New-Item -ItemType Junction -Path $current -Value $Release | Out-Null
}

function Install-Service([string]$Root, [string]$Release, [string]$HostToml, $Service, [int]$Port) {
    $folder = Join-Path $Root "services\$ServiceName"
    $xml = Join-Path $folder "$ServiceName.xml"
    $before = if (Test-Path -LiteralPath $xml) { (Get-FileHash -LiteralPath $xml).Hash } else { '' }
    # The wrapper runs as a service: next to it, a file such as ai-engine.exe.config or a DLL
    # would be loaded too. Only the wrapper and its XML stay (both are written again below);
    # WinSW writes its own logs to logs\ai-engine.
    $keep = @("$ServiceName.exe", "$ServiceName.xml")
    foreach ($item in @((New-Object IO.DirectoryInfo($folder)).GetFileSystemInfos())) {
        if ($keep -notcontains $item.Name -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0 -or $item -is [IO.DirectoryInfo]) {
            Write-Warning "Removing $($item.FullName): only the service wrapper and its XML belong there."
            Remove-Folder $item.FullName
        }
    }
    # The folder was closed to other users before this: the XML holds every secret.
    Invoke-Native 'Rendering the service XML' (Join-Path $Release 'venv\Scripts\python.exe') @(
        '-I', (Join-Path $Release 'deploy\render_service.py'), '--host-config', $HostToml, '--out', $folder,
        '--port', "$Port")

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

# --- -Prepare ----------------------------------------------------------------

# Creates <root> and <root>\services closed to everyone but Administrators and SYSTEM, so
# that host.toml is written into a folder that is already locked.
function Invoke-Prepare([string]$Path) {
    Test-Elevated
    $prepareRoot = Resolve-InstallRoot $Path
    Test-InstallDrive $prepareRoot $false
    $services = Join-Path $prepareRoot 'services'
    if (Test-PathExists (Join-Path $services $ServiceName)) {
        throw "$prepareRoot is already installed. Edit $services\host.toml and run the install again instead."
    }
    Test-AdoptableRoot $prepareRoot
    $untrusted = @(Get-UntrustedCodeFolders $prepareRoot)
    Write-Step "Locking $prepareRoot"
    Lock-Root $prepareRoot (Get-LayoutFolders $prepareRoot) $null $untrusted
    Assert-RealFolder $services
    [void][IO.Directory]::CreateDirectory($services)
    Set-FolderAcl $services $null ''
    Write-Step "Prepared $prepareRoot"
    Write-Host "Copy host.example.toml to $services\host.toml, fill it in, then run:"
    Write-Host "  .\Deploy-AiEngine.ps1 -Zip <release zip> -HostConfig $services\host.toml"
}

# --- operations: files, port, certificate, firewall, service ----------------

$FirewallGroup = 'AI Engine'
$StatusTaskName = 'AiEngine-Status'
$EventSource = 'AiEngine'
# WinSW's <stoptimeout> (the drain, the callback flush and a margin) plus 15 s.
$StopWaitSeconds = 195

# The files the operations scripts read and write under the install folder.
function Get-EngineFiles([string]$Root) {
    $services = Join-Path $Root 'services'
    $tls = Join-Path $services 'tls'
    return [pscustomobject]@{
        Root        = $Root
        Services    = $services
        HostToml    = Join-Path $services 'host.toml'
        Tls         = $tls
        Cert        = Join-Path $tls 'cert.pem'
        Der         = Join-Path $tls 'ai-engine.cer'
        PortsJson   = Join-Path $services 'ports.json'
        Summary     = Join-Path $services 'deploy-summary.json'
        StatusState = Join-Path $services 'status-last.json'
        ServiceDir  = Join-Path $services $ServiceName
        Logs        = Join-Path $Root "logs\$ServiceName"
        Current     = Join-Path $Root 'current'
        Releases    = Join-Path $Root 'releases'
    }
}

# The install folder: -Root if given, else the one this script was run from
# (<root>\current\deploy\scripts or <root>\releases\<v>\deploy\scripts).
function Resolve-EngineRoot([string]$Root, [string]$ScriptRoot) {
    if ($Root) { return (Resolve-InstallRoot $Root) }
    $folder = $ScriptRoot
    for ($up = 0; $up -lt 4 -and $folder; $up++) {
        $folder = [IO.Path]::GetDirectoryName($folder)
        if ($folder -and (Test-Path -LiteralPath (Join-Path $folder 'services\ports.json'))) { return $folder }
    }
    throw 'Could not tell the install folder from where this script is: give -Root, such as -Root D:\ai-engine.'
}

function Write-JsonFile([string]$Path, $Value) {
    $text = ($Value | ConvertTo-Json -Depth 5) + "`n"
    $partial = "$Path.partial"
    [IO.File]::WriteAllText($partial, $text, (New-Object Text.UTF8Encoding($false)))
    Move-Item -LiteralPath $partial -Destination $Path -Force
}

function Read-JsonFile([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    return ([IO.File]::ReadAllText($Path) | ConvertFrom-Json)
}

function Get-SavedPort($Files) {
    $saved = Read-JsonFile $Files.PortsJson
    if ($null -eq $saved) { return $null }
    return [int]$saved.port
}

function Get-InstalledVersion([string]$Root) {
    $target = Get-JunctionTarget (Join-Path $Root 'current')
    if ($null -eq $target) { return $null }
    return [IO.Path]::GetFileName($target)
}

# Every port something else on this host uses or has reserved (read only). -SkipIis leaves
# the IIS bindings to the caller (IIS mode reads them per site: Get-IisPortFacts).
function Get-PortFacts([switch]$SkipIis) {
    $listening = @(Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
            ForEach-Object { [int]$_.LocalPort } | Sort-Object -Unique)
    $excluded = Get-NativeOutput 'Listing the excluded port ranges' 'netsh.exe' @('int', 'ipv4', 'show', 'excludedportrange', 'protocol=tcp')
    $urlacl = Get-NativeOutput 'Listing the HTTP.sys URL reservations' 'netsh.exe' @('http', 'show', 'urlacl')
    $servicestate = Get-NativeOutput 'Listing the HTTP.sys registrations' 'netsh.exe' @('http', 'show', 'servicestate')
    $iis = @()
    if (-not $SkipIis -and (Get-Module -ListAvailable -Name WebAdministration)) {
        try {
            Import-Module WebAdministration -ErrorAction Stop
            foreach ($binding in @(Get-WebBinding -ErrorAction Stop)) {
                if ([string]$binding.bindingInformation -match ':(\d+):[^:]*$') { $iis += [int]$Matches[1] }
            }
        }
        catch { Write-Warning "Could not read the IIS bindings ($($_.Exception.Message)); they are not checked." }
    }
    return @{
        listening       = $listening
        excluded_ranges = $excluded
        http_sys        = "$urlacl`n$servicestate"
        iis_bindings    = @($iis | Sort-Object -Unique)
    }
}

# ports.py: the previous port if still usable, else 9443, else the lowest free one up to 9543
# (`Extra`: another range, --strict-previous, --avoid N).
function Select-EnginePort([string]$Python, [string]$PortsScript, $Facts, $Previous, [string]$FactsFile, [string[]]$Extra = @()) {
    Write-JsonFile $FactsFile $Facts
    $arguments = @('-I', $PortsScript, '--facts', $FactsFile) + $Extra
    if ($null -ne $Previous) { $arguments += @('--previous', "$Previous") }
    $chosen = Get-NativeOutput 'Choosing the port' $Python $arguments
    if ($chosen -notmatch '^\d+$') { throw "ports.py printed '$chosen', not a port." }
    return [int]$chosen
}

# Certificate names: [tls] names, else this host's name and FQDN; always localhost and
# 127.0.0.1 too, for the checks this host runs against itself.
function Get-CertificateNames($Settings) {
    $names = @($Settings.tls_names | Where-Object { $_ })
    if ($names.Count -eq 0) {
        $names = @($env:COMPUTERNAME.ToLowerInvariant())
        try {
            $fqdn = [Net.Dns]::GetHostEntry($env:COMPUTERNAME).HostName.ToLowerInvariant()
            if ($fqdn -and $names -notcontains $fqdn) { $names += $fqdn }
        }
        catch { Write-Warning "Could not look up this host's DNS name; the certificate names $($names[0]) only." }
    }
    if ($names -notcontains 'localhost') { $names += 'localhost' }
    $ips = @($Settings.tls_ips | Where-Object { $_ })
    if ($ips -notcontains '127.0.0.1') { $ips += '127.0.0.1' }
    return [pscustomobject]@{ Names = $names; Ips = $ips }
}

# services\tls: Administrators and SYSTEM, and the service account may read (the key too).
function New-TlsFolder([string]$Tls, $AccountSid) {
    Assert-RealFolder $Tls
    [void][IO.Directory]::CreateDirectory($Tls)
    Set-FolderAcl $Tls $AccountSid 'ReadAndExecute'
}

# make_cert.py keeps a certificate that is still good for these names unless -Force.
function Invoke-MakeCert([string]$Python, [string]$Script, [string]$Tls, $Names, [bool]$Force) {
    $arguments = @('-I', $Script, '--out', $Tls)
    foreach ($name in $Names.Names) { $arguments += @('--name', $name) }
    foreach ($ip in $Names.Ips) { $arguments += @('--ip', $ip) }
    if ($Force) { $arguments += '--force' }
    return ((Get-NativeOutput 'Making the certificate' $Python $arguments) | ConvertFrom-Json)
}

# Only the rules in our own group are ever removed or created.
function Set-EngineFirewall([int]$Port, [string[]]$Allow) {
    Remove-EngineFirewall
    New-NetFirewallRule -DisplayName "AI Engine HTTPS (TCP $Port)" -Group $FirewallGroup -Direction Inbound `
        -Protocol TCP -LocalPort $Port -RemoteAddress $Allow -Action Allow -Profile Any | Out-Null
    Write-Host "Firewall: inbound TCP $Port from $($Allow -join ', ') (group '$FirewallGroup')."
}

function Remove-EngineFirewall {
    # Never piped empty: Remove-NetFirewallRule must only ever see our own group's rules.
    foreach ($rule in @(Get-NetFirewallRule -Group $FirewallGroup -ErrorAction SilentlyContinue)) {
        if ($rule.Group -ne $FirewallGroup) { continue }
        Remove-NetFirewallRule -Name $rule.Name
    }
}

function Register-StatusMonitoring([string]$Root) {
    if (-not [Diagnostics.EventLog]::SourceExists($EventSource)) {
        New-EventLog -LogName Application -Source $EventSource
    }
    $script = Join-Path $Root 'current\deploy\scripts\Get-AiEngineStatus.ps1'
    $powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $action = New-ScheduledTaskAction -Execute $powershell `
        -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$script`" -Root `"$Root`" -Alert"
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Minutes 5)
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 4) -MultipleInstances IgnoreNew -StartWhenAvailable
    Register-ScheduledTask -TaskName $StatusTaskName -Action $action -Trigger $trigger -Principal $principal `
        -Settings $settings -Force | Out-Null
    Write-Host "Scheduled task ${StatusTaskName}: Get-AiEngineStatus.ps1 -Alert every 5 minutes as SYSTEM."
}

function Unregister-StatusMonitoring {
    if (Get-ScheduledTask -TaskName $StatusTaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $StatusTaskName -Confirm:$false
    }
    if ([Diagnostics.EventLog]::SourceExists($EventSource)) { Remove-EventLog -Source $EventSource }
}

# The size of each log file now, to read only what is written after.
function Get-LogSizes([string]$LogDir) {
    $sizes = @{}
    if (Test-Path -LiteralPath $LogDir) {
        foreach ($file in @(Get-ChildItem -LiteralPath $LogDir -Filter '*.log' -File)) { $sizes[$file.Name] = $file.Length }
    }
    return $sizes
}

function Test-LogSince([string]$LogDir, $Sizes, [string]$Text) {
    if (-not (Test-Path -LiteralPath $LogDir)) { return $false }
    foreach ($file in @(Get-ChildItem -LiteralPath $LogDir -Filter '*.log' -File)) {
        $start = 0
        if ($Sizes.ContainsKey($file.Name) -and $Sizes[$file.Name] -le $file.Length) { $start = $Sizes[$file.Name] }
        $stream = New-Object IO.FileStream($file.FullName, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]'ReadWrite, Delete')
        try {
            [void]$stream.Seek($start, [IO.SeekOrigin]::Begin)
            $reader = New-Object IO.StreamReader($stream, [Text.Encoding]::UTF8)
            if ($reader.ReadToEnd().Contains($Text)) { return $true }
        }
        finally { $stream.Dispose() }
    }
    return $false
}

# Stops the service the way WinSW does it (Ctrl+C, so the engine drains) and waits for it.
# Returns $null if it was not running, else whether the log shows the drain.
function Stop-EngineService([string]$LogDir) {
    $service = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if ($null -eq $service -or $service.Status -eq 'Stopped') { return $null }
    $sizes = Get-LogSizes $LogDir
    Write-Host "Stopping $ServiceName (it drains: up to $StopWaitSeconds s)."
    if ($service.Status -ne 'StopPending') { $service.Stop() }
    try { $service.WaitForStatus('Stopped', [TimeSpan]::FromSeconds($StopWaitSeconds)) }
    catch { throw "$ServiceName did not stop within $StopWaitSeconds s." }
    # WinSW writes the engine's last lines as the process exits.
    Start-Sleep -Seconds 2
    $drained = Test-LogSince $LogDir $sizes 'stateless.drained'
    if ($drained) { Write-Host 'The engine drained (stateless.drained is in the log).' }
    else { Write-Warning 'The log does not show stateless.drained for this stop: the engine may have been killed.' }
    return $drained
}

# Mode 'tls': the engine's own HTTPS. Mode 'iis': plain HTTP on loopback, behind IIS.
function Wait-EngineReady([string]$Python, [string]$StatusScript, [int]$Port, [string]$Cert, [int]$Seconds = 60, [string]$Mode = 'tls') {
    if ($Mode -eq 'iis') {
        Invoke-Native "Waiting for http://127.0.0.1:$Port/ready" $Python @(
            '-I', $StatusScript, '--url', "http://127.0.0.1:$Port", '--wait-ready', "$Seconds")
        return
    }
    Invoke-Native "Waiting for https://127.0.0.1:$Port/ready" $Python @(
        '-I', $StatusScript, '--url', "https://127.0.0.1:$Port", '--ca-file', $Cert, '--wait-ready', "$Seconds")
}

function Start-EngineService($Files, [int]$Port) {
    Start-Service -Name $ServiceName
    $current = $Files.Current
    $mode = (Get-EngineState $Files).Mode
    Wait-EngineReady (Join-Path $current 'venv\Scripts\python.exe') (Join-Path $current 'deploy\status.py') $Port $Files.Cert 60 $mode
}

# A property of a JSON object, or $null when it is not there.
function Get-JsonValue($Object, [string]$Name) {
    if ($null -eq $Object) { return $null }
    $property = $Object.PSObject.Properties[$Name]
    if ($null -eq $property) { return $null }
    return $property.Value
}

# Where the rendered service listens: { Host, Port } from its XML, or $null. The XML holds
# secrets: only these two values are read, and nothing of it is printed.
function Get-ServiceListener([string]$Xml) {
    if (-not (Test-Path -LiteralPath $Xml -PathType Leaf)) { return $null }
    try {
        $document = New-Object Xml.XmlDocument
        $document.XmlResolver = $null
        $document.Load($Xml)
    }
    catch { return $null }
    $values = @{}
    foreach ($node in @($document.SelectNodes('/service/env'))) {
        $name = $node.GetAttribute('name')
        if ($name -eq 'AI_ENGINE_HOST' -or $name -eq 'AI_ENGINE_PORT') { $values[$name] = $node.GetAttribute('value') }
    }
    if (-not $values.ContainsKey('AI_ENGINE_PORT') -or $values['AI_ENGINE_PORT'] -notmatch '^\d+$') { return $null }
    return [pscustomobject]@{ Host = [string]$values['AI_ENGINE_HOST']; Port = [int]$values['AI_ENGINE_PORT'] }
}

# How the engine runs now: Mode ('tls' or 'iis'), Port (what the engine listens on) and
# PublicPort (what the Backend calls; the same port in mode 'tls'). The rendered XML says
# what really runs (a hand-built IIS front included); ports.json fills in the rest.
function Get-EngineState($Files) {
    $saved = Read-JsonFile $Files.PortsJson
    $mode = [string](Get-JsonValue $saved 'mode')
    if (-not $mode) { $mode = 'tls' }
    $port = Get-JsonValue $saved 'port'
    $public = Get-JsonValue $saved 'public_port'
    $listener = Get-ServiceListener (Join-Path $Files.ServiceDir "$ServiceName.xml")
    if ($null -ne $listener) {
        $port = $listener.Port
        $mode = if ($listener.Host -eq '127.0.0.1') { 'iis' } else { 'tls' }
    }
    if ($mode -eq 'tls') { $public = $port }
    return [pscustomobject]@{
        Mode       = $mode
        Port       = if ($null -ne $port) { [int]$port } else { $null }
        PublicPort = if ($null -ne $public) { [int]$public } else { $null }
    }
}

# Points `current` at another installed release and renders the service for it, on the
# same port with the same certificate. The service must be stopped. In mode 'iis' the
# service is rendered by `RenderScript` (a release that knows [iis]; the target may be
# older) and the IIS site's web.config gets the same port.
function Switch-EngineRelease($Files, [string]$Version, [int]$Port, [string]$Mode = 'tls', [string]$RenderScript = '') {
    $release = Join-Path $Files.Releases $Version
    $python = Join-Path $release 'venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $python)) { throw "Release $Version is not installed (no $python)." }
    Set-CurrentRelease $Files.Root $release
    if ($Mode -eq 'iis') {
        if (-not $RenderScript -or -not (Test-Path -LiteralPath $RenderScript)) {
            throw 'No release that knows the IIS mode is installed to render the service.'
        }
        Invoke-Native 'Rendering the service XML' $python @(
            '-I', $RenderScript, '--host-config', $Files.HostToml, '--out', $Files.ServiceDir, '--port', "$Port", '--mode', 'iis')
        Install-IisFiles $Files.Root $python $RenderScript $Files.HostToml $Port
        return
    }
    if (Test-IisInstalled) { Stop-OurSite }
    Invoke-Native 'Rendering the service XML' $python @(
        '-I', (Join-Path $release 'deploy\render_service.py'), '--host-config', $Files.HostToml,
        '--out', $Files.ServiceDir, '--port', "$Port")
}

# Command-line arguments for Start-Process, each one quoted.
function Join-ProcessArguments([string[]]$Arguments) {
    return (@($Arguments | ForEach-Object { '"' + ($_ -replace '"', '\"') + '"' }) -join ' ')
}

. (Join-Path $PSScriptRoot 'AiEngine.Iis.ps1')
