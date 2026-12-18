<#
.SYNOPSIS
Build and verify the Windows launcher and in-app update ZIP for RAS Parallel Runner.

.DESCRIPTION
Locates `uv`, syncs the locked project environment, runs lint/unit tests and source self-test,
embeds the PyInstaller runtime in a .NET Framework launcher, and exercises the final
EXE in an isolated user data directory. The SHA-256 is printed for verification.

.EXAMPLE
# Full release build:
.\packaging\build_windows.ps1 -Clean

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

    $bundleRoot = Join-Path $BuildDir "bundle"
    $bundleDir = Join-Path $bundleRoot "RasParallelRunner"
    $exePath = Join-Path $DistRoot "RasParallelRunner.exe"
    $updatePath = Join-Path $DistRoot "RasParallelRunner-update-win-x64.zip"
    $noticesBuildPath = Join-Path $BuildDir "THIRD_PARTY_NOTICES.txt"

    if (-not $SkipBuild) {
        Write-Step "Generating third-party dependency notices"
        & $pythonExe $NoticesScript --output $noticesBuildPath
        if ($LASTEXITCODE -ne 0) {
            throw "generate_notices.py failed with exit code $LASTEXITCODE"
        }

        Write-Step "Building the embedded runtime with PyInstaller"
        $pyinstallerArgs = @(
            "-m", "PyInstaller",
            "--noconfirm",
            "--distpath", $bundleRoot,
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

        Copy-Item -LiteralPath $noticesBuildPath -Destination (Join-Path $bundleDir "THIRD_PARTY_NOTICES.txt") -Force
        $guideDir = Join-Path $bundleDir "docs"
        New-Item -ItemType Directory -Path $guideDir -Force | Out-Null
        foreach ($guide in @("user-guide.md", "experiments.md", "remote.md")) {
            Copy-Item -LiteralPath (Join-Path $RepoRoot "docs\$guide") -Destination $guideDir -Force
        }
        $repoLicense = Join-Path $RepoRoot "LICENSE"
        Copy-Item -LiteralPath $repoLicense -Destination (Join-Path $bundleDir "LICENSE") -Force

        Write-Step "Embedding the runtime in RasParallelRunner.exe"
        & $pythonExe (Join-Path $PSScriptRoot "build_launcher.py") $bundleDir $exePath $appVersion
        if ($LASTEXITCODE -ne 0) {
            throw "Windows launcher build failed with exit code $LASTEXITCODE"
        }
    }

    $productVersion = (Get-Item -LiteralPath $exePath).VersionInfo.ProductVersion
    if ($productVersion -ne $appVersion) {
        throw "Launcher version '$productVersion' does not match project version '$appVersion'."
    }
    $frozenReport = Join-Path $BuildDir "self_test_frozen.json"
    if (-not $SkipSelfTest) {
        Write-Step "Testing standalone EXE, cache lifecycle and frozen worker spawn"
        if (Test-Path -LiteralPath $frozenReport) {
            Remove-Item -LiteralPath $frozenReport -Force
        }

        & $pythonExe (Join-Path $PSScriptRoot "verify_launcher.py") `
            $exePath $frozenReport --timeout $SelfTestTimeoutSeconds
        if ($LASTEXITCODE -ne 0) {
            if (Test-Path -LiteralPath $frozenReport -PathType Leaf) {
                Write-Host "Self-test failure report:" -ForegroundColor Yellow
                Get-Content -LiteralPath $frozenReport -Raw | Write-Host
            }
            throw "Windows launcher verification failed."
        }
        Assert-SelfTestReport -ReportPath $frozenReport -ExpectedAppVersion $appVersion -ExpectFrozen $true
    }

    Write-Step "Build summary"
    $hash = (Get-FileHash -LiteralPath $exePath -Algorithm SHA256).Hash.ToLowerInvariant()
    Write-Host "Version:          $appVersion"
    Write-Host "Executable:       $exePath"
    Write-Host "SHA256:           $hash"
    Write-Host "Update ZIP:       $updatePath"
    Write-Host "ZIP SHA256:       $((Get-FileHash -LiteralPath $updatePath -Algorithm SHA256).Hash.ToLowerInvariant())"
    if (-not $SkipSelfTest) {
        Write-Host "Frozen self-test: $frozenReport"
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
