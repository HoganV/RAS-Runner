#Requires -Version 5.1
<#
.SYNOPSIS
Preview removal of RAS Parallel Runner's per-user files after closing Runner.
.PARAMETER Apply
Remove the listed files. Without this switch nothing is changed.
.PARAMETER IncludeSettings
Also clear run preferences, recent project paths, theme and update preferences.
#>
[CmdletBinding()]
param([switch]$Apply, [switch]$IncludeSettings)

$ErrorActionPreference = 'Stop'
if (-not [IO.Path]::IsPathRooted($env:LOCALAPPDATA)) {
    throw 'Windows Local AppData is unavailable.'
}
$app = [IO.DirectoryInfo]::new((Join-Path $env:LOCALAPPDATA 'RasParallelRunner'))
$runtime = [IO.DirectoryInfo]::new((Join-Path $app.FullName 'runtime'))
$logs = [IO.DirectoryInfo]::new((Join-Path $app.FullName 'logs'))
$preferences = [IO.DirectoryInfo]::new((Join-Path $app.FullName 'RAS Parallel Runner'))
$targets = [Collections.Generic.List[IO.FileSystemInfo]]::new()

function Assert-PlainItem([IO.FileSystemInfo]$Item) {
    if ($Item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Refusing to follow a link or junction at $($Item.FullName)"
    }
}

function Get-RunnerHash([IO.FileInfo]$File) {
    # Windows PowerShell can lack Get-FileHash when started by a newer PowerShell.
    $sha256 = [Security.Cryptography.SHA256]::Create()
    $stream = $null
    try {
        $stream = $File.OpenRead()
        return [BitConverter]::ToString($sha256.ComputeHash($stream)).Replace('-', '').ToLowerInvariant()
    } finally {
        if ($stream) { $stream.Dispose() }
        $sha256.Dispose()
    }
}

function Add-RunnerFile([IO.FileInfo]$File) {
    if ($File.Exists) {
        Assert-PlainItem $File
        Write-Host "  $($File.FullName)"
        $targets.Add($File)
    }
}

function Add-RunnerBuild([IO.DirectoryInfo]$Folder) {
    # Match the RPR1 launcher. Never turn paths supplied by ready.json into targets.
    if ($Folder.Name -cnotmatch '^(\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?)-([a-f0-9]{16})$') {
        return $false
    }
    $version = $Matches[1]
    $fingerprint = $Matches[2]
    Assert-PlainItem $Folder
    $marker = [IO.FileInfo]::new((Join-Path $Folder.FullName 'ready.json'))
    if (-not $marker.Exists) { return $false }
    Assert-PlainItem $marker
    # The launcher holds this file open for the entire lifetime of its child.
    try {
        $marker.Open('Open', 'Read', 'None').Dispose()
    } catch {
        throw "Close all copies of Runner and retry. Cannot lock $($marker.FullName)"
    }
    if ($marker.Length -gt 4MB -or (Get-RunnerHash $marker).Substring(0, 16) -ne $fingerprint) {
        return $false
    }
    try {
        $manifest = [IO.File]::ReadAllText($marker.FullName) | ConvertFrom-Json
    } catch { return $false }
    if ($manifest.schema -ne 1 -or $manifest.version -cne $version -or
        -not $manifest.files.'RasParallelRunner.exe') { return $false }

    # Inspect one directory at a time. Keep the whole build on any unexpected,
    # modified or linked entry. Delete only inspected entries, children first.
    $entries = [Collections.Generic.List[IO.FileSystemInfo]]::new()
    $entries.Add($Folder)
    $entries.Add($marker)
    for ($i = 0; $i -lt $entries.Count; $i++) {
        $item = $entries[$i]
        if ($item -is [IO.DirectoryInfo]) {
            $children = $item.GetFileSystemInfos()
            if (-not $children.Length) {
                # An interrupted cleanup can leave an empty bundle subfolder.
                $prefix = $item.FullName.Substring($Folder.FullName.Length + 1).Replace('\', '/') + '/'
                $known = $false
                foreach ($key in $manifest.files.PSObject.Properties.Name) {
                    if ($key.StartsWith($prefix, [StringComparison]::Ordinal)) { $known = $true; break }
                }
                if (-not $known) { return $false }
            }
            foreach ($child in $children) {
                if ($child.Attributes -band [IO.FileAttributes]::ReparsePoint) { return $false }
                if ($child.FullName -cne $marker.FullName) { $entries.Add($child) }
            }
        } elseif ($item -ne $marker) {
            $name = $item.FullName.Substring($Folder.FullName.Length + 1).Replace('\', '/')
            $expected = $manifest.files.PSObject.Properties[$name].Value
            if (-not $expected -or (Get-RunnerHash $item) -ne $expected) {
                return $false
            }
        }
    }
    $entries.Reverse()
    $targets.AddRange($entries)
    return $true
}

if ($Apply) { Write-Host 'Runner files selected for removal' }
else { Write-Host 'Preview only. Run again with -Apply to remove the listed files.' }
Write-Host 'Projects, results and scratch (including recovery files) are left alone.'
if ($app.Exists) { Assert-PlainItem $app }

# Serialize the entire operation with launch, update and cache maintenance.
# Check every active build before deleting anything, including the update receipt.
$lock = $null
try {
    if ($runtime.Exists) {
        Assert-PlainItem $runtime
        $lockFile = [IO.FileInfo]::new((Join-Path $runtime.FullName '.prepare.lock'))
        if ($lockFile.Exists) {
            Assert-PlainItem $lockFile
            try {
                $lock = $lockFile.Open('Open', 'ReadWrite', 'None')
            } catch {
                throw "Close all copies of Runner and retry. Cannot lock $($lockFile.FullName)"
            }
        } elseif ($runtime.GetFileSystemInfos().Length) {
            throw "Missing Runner lock file in $($runtime.FullName). No files removed."
        }
        foreach ($folder in $runtime.GetDirectories()) {
            if (Add-RunnerBuild $folder) {
                Write-Host "  $($folder.FullName)"
            } else {
                Write-Warning "Keeping unrecognized or changed folder $($folder.FullName)"
            }
        }
        Add-RunnerFile (Join-Path $runtime.FullName '.update')
        foreach ($file in $runtime.GetFiles()) {
            if ($file.Name -cmatch '^update-([a-f0-9]{64})\.zip$') {
                Assert-PlainItem $file
                if ((Get-RunnerHash $file) -eq $Matches[1]) {
                    Add-RunnerFile $file
                } else {
                    Write-Warning "Keeping changed archive $($file.FullName)"
                }
            }
        }
    }
    if ($logs.Exists) {
        Assert-PlainItem $logs
        foreach ($suffix in '', '.1', '.2', '.3') {
            Add-RunnerFile (Join-Path $logs.FullName "ras_parallel_runner.log$suffix")
        }
    }
    if ($IncludeSettings -and $preferences.Exists) {
        Assert-PlainItem $preferences
        Add-RunnerFile (Join-Path $preferences.FullName 'preferences.json')
    }
    if ($Apply) {
        foreach ($item in $targets) { $item.Delete() }
    }

    if ($IncludeSettings -and (Test-Path -LiteralPath 'HKCU:\Software')) {
        $root = 'HKCU:\Software\RASParallelRunner\RAS Parallel Runner'
        $settings = @{appearance = 'theme'; updates = 'checkOnStartup'; welcome = 'recent_projects'; recovery = 'locations'}
        foreach ($group in $settings.Keys) {
            $key = Join-Path $root $group
            $name = $settings[$group]
            if ((Test-Path -LiteralPath $key) -and
                (Get-Item -LiteralPath $key).GetValueNames() -contains $name) {
                Write-Host "  $key\$name"
                if ($Apply) { Remove-ItemProperty -LiteralPath $key -Name $name }
            }
        }
    }
} finally {
    if ($lock) { $lock.Dispose() }
}

if ($Apply) {
    if ($lock -and $lockFile.Length -eq 0 -and $runtime.GetFileSystemInfos().Length -eq 1) {
        $lockFile.Delete()
    }
    $folders = @($runtime, $logs)
    if ($IncludeSettings) { $folders += $preferences }
    foreach ($folder in $folders) {
        if ($folder.Exists -and -not $folder.GetFileSystemInfos().Length) { $folder.Delete() }
    }
    Write-Host 'Cleanup complete. You can now delete this script, your downloaded EXE and shortcuts.'
} elseif (-not $IncludeSettings) {
    Write-Host 'Add -IncludeSettings to also select saved preferences and recent project paths.'
}
