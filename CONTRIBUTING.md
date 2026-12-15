# Contributing to RAS Parallel Runner

Guide for local development, testing, packaging, pull requests, releases, and rollbacks on Windows x64.

## Prerequisites

- **OS:** Windows 10 or Windows 11 (64-bit / x64)
- **Package manager:** [`uv`](https://docs.astral.sh/uv/)
- **Python:** Python 3.14 for local development (`pyproject.toml` supports `>=3.11`; CI tests Python 3.12 and 3.14)
- **HEC-RAS:** Not required for lint, unit tests, or packaging self-tests; required only for opt-in local integration tests.

## Local Setup & Launch

Sync the locked environment with Python 3.14 and the `dev` extra (falls back to `$env:LOCALAPPDATA\OpenCodeWorkspace\tools\uv.exe` if `uv` is not on `PATH`):

```powershell
$uvCmd = Get-Command uv -ErrorAction SilentlyContinue
$uv = if ($uvCmd) { $uvCmd.Source } else { Join-Path $env:LOCALAPPDATA "OpenCodeWorkspace\tools\uv.exe" }

& $uv sync --locked --python 3.14 --extra dev
```

Launch the desktop app from source:

```powershell
.venv\Scripts\ras-parallel-runner
# or:
.venv\Scripts\python.exe -m ras_parallel_runner
```

## Lint, Unit Tests & Self-Test (No HEC-RAS Required)

```powershell
# Lint (matches CI scope)
.venv\Scripts\ruff.exe check src tests packaging

# Offscreen unit & GUI tests (tests/conftest.py also defaults QT_QPA_PLATFORM=offscreen)
$env:QT_QPA_PLATFORM = "offscreen"
.venv\Scripts\python.exe -m pytest -m "not integration"

# Source self-test (offscreen)
New-Item -ItemType Directory -Path build -Force | Out-Null
.venv\Scripts\python.exe -m ras_parallel_runner --self-test build\self_test_source.json
```

## Local Packaging & Frozen Self-Test

`packaging/build_windows.ps1` auto-detects `uv` (including `$env:UV_EXE`, `PATH`, and `$env:LOCALAPPDATA\OpenCodeWorkspace\tools\uv.exe`), runs lint/tests/source `--self-test`, builds `dist\RasParallelRunner\RasParallelRunner.exe`, and runs the packaged `--self-test`:

```powershell
# Full validation build (no ZIP)
.\packaging\build_windows.ps1

# Clean build + portable ZIP + SHA-256 checksum
.\packaging\build_windows.ps1 -Python 3.14 -CreateZip -Clean

# Fast rebuild & packaged self-test reusing .venv
.\packaging\build_windows.ps1 -SkipSync -SkipTests
```

## Opt-In Integration Tests (Local HEC-RAS Only)

**CI never runs a real HEC-RAS solver.** `.github/workflows/ci.yml` runs Ruff (`src tests packaging`), offscreen `pytest -m "not integration"`, source `--self-test` (Python 3.12 and 3.14), and the frozen PyInstaller build + packaged `--self-test` smoke job (`.\packaging\build_windows.ps1 -Python 3.14 -SkipTests -Clean`).

To run real-solver acceptance tests (`tests/integration/test_parallel_real_ras.py`) locally against your own HEC-RAS install (with accepted Terms & Conditions) and test project, point `RPR_TEST_ROOT` to a **fresh/empty folder under `_scratch/`** (gitignored; outputs are retained for review):

```powershell
$env:RPR_PROJECT = "C:\path\to\YourModel\YourModel.prj"           # read-only source .prj
$env:RPR_RAS_EXE = "C:\Program Files (x86)\HEC\HEC-RAS\7.0\Ras.exe" # local Ras.exe (TCU accepted)
$env:RPR_PLANS = "01,02"                                           # comma-separated plan numbers
$env:RPR_RUN_INTEGRATION = "1"                                     # required opt-in flag
$env:RPR_TEST_ROOT = "_scratch\integration_run_01"                 # fresh/empty folder under _scratch/
# Optional: $env:RPR_MAX_RUNTIME_SECONDS = "600"

.venv\Scripts\python.exe -m pytest -m integration
```

## Branch, PR, Release & Rollback Workflow

### 1. Feature Branch -> Pull Request -> CI -> Merge

```powershell
git checkout main
git pull --ff-only origin main
git checkout -b feature/<name>

# Make edits, then run ruff and offscreen pytest before committing
git add <files>
git commit -m "Describe change"
git push -u origin feature/<name>
gh pr create --base main --fill
```

Wait for `.github/workflows/ci.yml` (unit tests + frozen EXE smoke check) to pass and obtain review, then merge the PR into `main`.

### 2. Tag on `main` -> Automated GitHub Release

Before tagging, confirm `pyproject.toml`, `src/ras_parallel_runner/__init__.py`, and `CHANGELOG.md` share the target version and are merged on `main`. Then fast-forward `main` and push an annotated tag matching the source version:

```powershell
git checkout main
git pull --ff-only origin main

$ver = (& .venv\Scripts\python.exe -c "import ras_parallel_runner as r; print(r.__version__)").Trim()
$tag = "v$ver"
git tag -a $tag -m "Release $tag"
git push origin $tag
```

Pushing a `v*.*.*` tag triggers `.github/workflows/release.yml`, which verifies the tag matches `src/ras_parallel_runner/__init__.py` and package metadata, confirms the commit is on `origin/main`, runs `.\packaging\build_windows.ps1 -Python 3.14 -ExpectedVersion $env:GITHUB_REF_NAME -CreateZip -Clean`, verifies the SHA-256 checksum, and publishes `RAS-Parallel-Runner-v<version>-win64.zip` and `.sha256` to GitHub Releases.

### 3. Rollback

- **End users:** Download and extract a previous working release ZIP from [GitHub Releases](https://github.com/HoganV/RAS-Runner/releases).
- **Maintainers:** Open a revert PR against `main`, wait for CI to pass, merge, bump the patch version, and push a new annotated tag on `main`. Do not force-push `main` or overwrite published release assets.

## Repository Hygiene

- Never commit local machine paths, usernames, private models, credentials, or scratch/test outputs.
- Keep local validation runs under `_scratch/` (ignored by `.gitignore`).
- Keep `README.md` aligned with shipped behavior and leave unshipped proposals in [`ras-runner-plan.md`](ras-runner-plan.md).
