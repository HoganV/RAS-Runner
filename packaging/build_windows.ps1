<#
.SYNOPSIS
Reproducible Windows test, PyInstaller one-folder build, self-test, and portable ZIP workflow
for RAS Parallel Runner.

.DESCRIPTION
Locates `uv`, syncs the locked project environment, runs lint/unit tests and source self-test,
builds the windowed one-folder PyInstaller bundle (`RasParallelRunner.exe`), executes the
packaged `--self-test` verification offscreen, and optionally creates a portable tagged-name
ZIP archive with a SHA256 checksum file.

.EXAMPLE
# Local validation build (no ZIP):
.\packaging\build_windows.ps1

.EXAMPLE
# Full build + portable release ZIP + SHA256:
.\packaging\build_windows.ps1 -CreateZip

.EXAMPLE
# Fast rebuild & packaged self-test using existing .venv:
.\packaging\build_windows.ps1 -SkipSync -SkipTests
#>

[CmdletBinding()]
param(
    [string]$Python = "3.14",
    [string]$OutputDir = "dist",
    [string]$ExpectedVersion = "",
    [int]$SelfTestTimeoutSeconds = 120,
    [switch]$SkipSync,
    [switch]$SkipTests,
    [switch]$SkipBuild,
    [switch]$SkipSelfTest,
    [switch]$CreateZip,
    [switch]$Clean
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$InitFile = Join-Path $RepoRoot "src\ras_parallel_runner\__init__.py"
$BuildDir = Join-Path $RepoRoot "build"
$SpecFile = Join-Path $RepoRoot "packaging\ras_parallel_runner.spec"
$NoticesScript = Join-Path $RepoRoot "packaging\generate_notices.py"

if ([System.IO.Path]::IsPathRooted($OutputDir)) {
    $DistRoot = $OutputDir
} else {
    $DistRoot = Join-Path $RepoRoot $OutputDir
}

function Write-Step {
    param([string]$Message)
    Write-Host ""
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Resolve-UvExecutable {
    $candidates = @()
    if (-not [string]::IsNullOrWhiteSpace($env:UV_EXE)) {
        $candidates += $env:UV_EXE
    }
    $onPath = Get-Command uv -ErrorAction SilentlyContinue
    if ($null -ne $onPath) {
        $candidates += $onPath.Source
    }
    if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $candidates += (Join-Path $env:LOCALAPPDATA "OpenCodeWorkspace\tools\uv.exe")
        $candidates += (Join-Path $env:LOCALAPPDATA "Programs\uv\uv.exe")
    }
    if (-not [string]::IsNullOrWhiteSpace($env:USERPROFILE)) {
        $candidates += (Join-Path $env:USERPROFILE ".local\bin\uv.exe")
    }

    foreach ($candidate in $candidates) {
        if (-not [string]::IsNullOrWhiteSpace($candidate) -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }

    throw "Unable to locate 'uv'. Install uv, add it to PATH, or set UV_EXE."
}

function Read-ProjectVersion {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "Version source file not found: $Path"
    }
    $content = Get-Content -LiteralPath $Path -Raw -Encoding UTF8
    $match = [regex]::Match($content, '(?m)^__version__\s*=\s*["'']([^"'']+)["'']')
    if (-not $match.Success) {
        throw "Could not parse __version__ from $Path"
    }
    return $match.Groups[1].Value
}

function Assert-SelfTestReport {
    param(
        [string]$ReportPath,
        [string]$ExpectedAppVersion,
        [bool]$ExpectFrozen
    )
    if (-not (Test-Path -LiteralPath $ReportPath -PathType Leaf)) {
        throw "Self-test did not produce a JSON report at $ReportPath"
    }
    $report = Get-Content -LiteralPath $ReportPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($report.status -ne "passed") {
        $failed = @()
        foreach ($prop in $report.checks.PSObject.Properties) {
            if (-not $prop.Value.ok) {
                $failed += "$($prop.Name): $($prop.Value.error)"
            }
        }
        throw "Self-test failed ($ReportPath): $($failed -join '; ')"
    }
    if ($report.version -ne $ExpectedAppVersion) {
        throw "Self-test version mismatch: expected '$ExpectedAppVersion', got '$($report.version)'"
    }
    if ([bool]$report.environment.frozen -ne $ExpectFrozen) {
        throw "Self-test frozen flag mismatch: expected $ExpectFrozen, got $($report.environment.frozen)"
    }
    if ($ExpectFrozen -and (-not [bool]$report.checks.multiprocessing_spawn.details.frozen)) {
        throw "Spawned worker child did not report frozen=true"
    }

    foreach ($prop in $report.checks.PSObject.Properties) {
        $mark = if ($prop.Value.ok) { "PASS" } else { "FAIL" }
        Write-Host ("  [{0}] {1}" -f $mark, $prop.Name)
    }
}

$hadQtQpaPlatform = Test-Path Env:QT_QPA_PLATFORM
$previousQtQpaPlatform = if ($hadQtQpaPlatform) { $env:QT_QPA_PLATFORM } else { $null }

Push-Location $RepoRoot
try {
    $appVersion = Read-ProjectVersion -Path $InitFile
    Write-Host "RAS Parallel Runner version: $appVersion"

    if (-not [string]::IsNullOrWhiteSpace($ExpectedVersion)) {
        $normalizedExpected = $ExpectedVersion.TrimStart("v")
        if ($appVersion -ne $normalizedExpected) {
            throw "Version mismatch: project version '$appVersion' does not match expected '$normalizedExpected'."
        }
        Write-Host "Verified expected version match: $normalizedExpected"
    }

    if (-not $SkipSync) {
        Write-Step "Syncing locked environment with uv (Python $Python)"
        $uvExe = Resolve-UvExecutable
        Write-Host "Using uv: $uvExe"
        & $uvExe sync --locked --extra dev --python $Python
        if ($LASTEXITCODE -ne 0) {
            throw "uv sync failed with exit code $LASTEXITCODE"
        }
    }

    $pythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $pythonExe -PathType Leaf)) {
        throw "Project virtual environment python not found at $pythonExe. Run without -SkipSync first."
    }

    $pyVersion = (& $pythonExe -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')").Trim()
    Write-Host "Using Python: $pythonExe ($pyVersion)"

    $env:QT_QPA_PLATFORM = "offscreen"
    New-Item -ItemType Directory -Path $BuildDir -Force | Out-Null

    if (-not $SkipTests) {
        Write-Step "Running ruff lint"
        & $pythonExe -m ruff check src tests packaging
        if ($LASTEXITCODE -ne 0) {
            throw "ruff check failed with exit code $LASTEXITCODE"
        }

        Write-Step "Running offscreen pytest suite"
        & $pythonExe -m pytest -m "not integration"
        if ($LASTEXITCODE -ne 0) {
            throw "pytest failed with exit code $LASTEXITCODE"
        }

        Write-Step "Running source --self-test"
        $sourceReport = Join-Path $BuildDir "self_test_source.json"
        if (Test-Path -LiteralPath $sourceReport) {
            Remove-Item -LiteralPath $sourceReport -Force
        }
        & $pythonExe -m ras_parallel_runner --self-test $sourceReport
        if ($LASTEXITCODE -ne 0) {
            throw "Source --self-test exited with code $LASTEXITCODE"
        }
        Assert-SelfTestReport -ReportPath $sourceReport -ExpectedAppVersion $appVersion -ExpectFrozen $false
    }

    $bundleDir = Join-Path $DistRoot "RasParallelRunner"
    $exePath = Join-Path $bundleDir "RasParallelRunner.exe"
    $noticesBuildPath = Join-Path $BuildDir "THIRD_PARTY_NOTICES.txt"

    if (-not $SkipBuild) {
        Write-Step "Generating third-party dependency notices"
        & $pythonExe $NoticesScript --output $noticesBuildPath
        if ($LASTEXITCODE -ne 0) {
            throw "generate_notices.py failed with exit code $LASTEXITCODE"
        }

        Write-Step "Building Windows one-folder bundle with PyInstaller"
        $pyinstallerArgs = @(
            "-m", "PyInstaller",
            "--noconfirm",
            "--distpath", $DistRoot,
            "--workpath", (Join-Path $BuildDir "pyinstaller")
        )
        if ($Clean) {
            $pyinstallerArgs += "--clean"
        }
        $pyinstallerArgs += $SpecFile

        & $pythonExe @pyinstallerArgs
        if ($LASTEXITCODE -ne 0) {
            throw "PyInstaller build failed with exit code $LASTEXITCODE"
        }

        if (-not (Test-Path -LiteralPath $exePath -PathType Leaf)) {
            throw "Expected executable not found after build: $exePath"
        }

        Copy-Item -LiteralPath $noticesBuildPath -Destination (Join-Path $bundleDir "THIRD_PARTY_NOTICES.txt") -Force
        $guideDir = Join-Path $bundleDir "docs"
        New-Item -ItemType Directory -Path $guideDir -Force | Out-Null
        foreach ($guide in @("user-guide.md", "experiments.md", "remote.md")) {
            Copy-Item -LiteralPath (Join-Path $RepoRoot "docs\$guide") -Destination $guideDir -Force
        }
        $repoLicense = Join-Path $RepoRoot "LICENSE"
        if (Test-Path -LiteralPath $repoLicense -PathType Leaf) {
            Copy-Item -LiteralPath $repoLicense -Destination (Join-Path $bundleDir "LICENSE") -Force
        }
    }

    $frozenReport = Join-Path $BuildDir "self_test_frozen.json"
    if (-not $SkipSelfTest) {
        Write-Step "Running packaged executable --self-test (offscreen)"
        if (-not (Test-Path -LiteralPath $exePath -PathType Leaf)) {
            throw "Packaged executable not found for self-test: $exePath"
        }
        if (Test-Path -LiteralPath $frozenReport) {
            Remove-Item -LiteralPath $frozenReport -Force
        }

        # Windowed (GUI subsystem) executables return immediately when invoked directly
        # in PowerShell; Start-Process + WaitForExit reliably awaits completion and captures ExitCode.
        # Quote the report path explicitly because Start-Process joins ArgumentList elements with spaces.
        $quotedFrozenReport = '"' + $frozenReport.Replace('"', '\"') + '"'
        $proc = Start-Process -FilePath $exePath `
            -ArgumentList @("--self-test", $quotedFrozenReport) `
            -PassThru
        $timeoutMs = $SelfTestTimeoutSeconds * 1000
        if (-not $proc.WaitForExit($timeoutMs)) {
            try {
                $proc.Kill()
            } catch {
                # Best effort cleanup if already exiting.
            }
            throw "Packaged --self-test timed out after $SelfTestTimeoutSeconds seconds."
        }
        $proc.Refresh()
        if ($proc.ExitCode -ne 0) {
            if (Test-Path -LiteralPath $frozenReport -PathType Leaf) {
                Write-Host "Self-test failure report:" -ForegroundColor Yellow
                Get-Content -LiteralPath $frozenReport -Raw | Write-Host
            }
            throw "Packaged --self-test failed with exit code $($proc.ExitCode)."
        }
        Assert-SelfTestReport -ReportPath $frozenReport -ExpectedAppVersion $appVersion -ExpectFrozen $true
    }

    $zipPath = $null
    $shaPath = $null
    if ($CreateZip) {
        Write-Step "Creating portable ZIP archive and SHA256 checksum"
        if (-not (Test-Path -LiteralPath $bundleDir -PathType Container)) {
            throw "Bundle directory not found for ZIP creation: $bundleDir"
        }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $zipName = "RAS-Parallel-Runner-v$appVersion-win64.zip"
        $zipPath = Join-Path $DistRoot $zipName
        $shaPath = "$zipPath.sha256"

        if (Test-Path -LiteralPath $zipPath) {
            Remove-Item -LiteralPath $zipPath -Force
        }
        if (Test-Path -LiteralPath $shaPath) {
            Remove-Item -LiteralPath $shaPath -Force
        }

        [System.IO.Compression.ZipFile]::CreateFromDirectory(
            $bundleDir,
            $zipPath,
            [System.IO.Compression.CompressionLevel]::Optimal,
            $true
        )

        $hash = (Get-FileHash -LiteralPath $zipPath -Algorithm SHA256).Hash.ToLowerInvariant()
        $shaLine = "$hash  $zipName`n"
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($shaPath, $shaLine, $utf8NoBom)

        $zipSizeMb = [math]::Round((Get-Item -LiteralPath $zipPath).Length / 1MB, 2)
        Write-Host "Created ZIP:    $zipPath ($zipSizeMb MB)"
        Write-Host "Created SHA256: $shaPath"
        Write-Host "SHA256:         $hash"
    }

    Write-Step "Build summary"
    Write-Host "Version:          $appVersion"
    Write-Host "Bundle directory: $bundleDir"
    Write-Host "Executable:       $exePath"
    if (Test-Path -LiteralPath $frozenReport -PathType Leaf) {
        Write-Host "Frozen self-test: $frozenReport"
    }
    if ($null -ne $zipPath) {
        Write-Host "Release ZIP:      $zipPath"
        Write-Host "Checksum file:    $shaPath"
    }
}
finally {
    if ($hadQtQpaPlatform) {
        $env:QT_QPA_PLATFORM = $previousQtQpaPlatform
    } else {
        Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
    }
    Pop-Location
}
