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
.\.venv\Scripts\ras-parallel-runner.exe
# or:
.\.venv\Scripts\python.exe -m ras_parallel_runner
```

## Where to Edit & What to Test

| Area | Key files | Focused checks |
| --- | --- | --- |
| **Staged UI & Run setup** | `src/ras_parallel_runner/ui/main_window.py`, `workflow_shell.py`, `workflow_layout.py`, `welcome.py`, `resource_panel.py`, `settings_dialog.py`, `worker_strip.py`, `qa_dialog.py` | `tests/unit/test_ui_workflow.py`, `tests/unit/test_ui_main_window.py`, `tests/unit/test_ui_components.py` |
| **Plan view, status labels & filters** | `src/ras_parallel_runner/ui/plan_view.py`, `plan_table_model.py`, `formatting.py` | `tests/unit/test_plan_table_filters.py`, `tests/unit/test_ui_components.py`, `tests/unit/test_qa_display.py` |
| **Solver, scheduler & workspace** | `src/ras_parallel_runner/engine/scheduler.py`, `runner.py`, `workspace.py`, `project_loader.py`, `hdf_qa.py`, `manifest.py`, `progress_parser.py` | `tests/unit/test_batch_workflow.py`, `tests/unit/test_scheduler_queue.py`, `tests/unit/test_runner.py`, `tests/unit/test_workspace.py`, `tests/unit/test_hdf_qa.py` |
| **Packaging & startup smoke** | `packaging/build_windows.ps1`, `packaging/ras_parallel_runner.spec`, `src/ras_parallel_runner/app.py` | `tests/unit/test_app_smoke.py`, `tests/unit/test_project_launch.py`, `.\packaging\build_windows.ps1 -SkipSync -SkipTests` |

## Lint, Unit Tests & Self-Test (No HEC-RAS Required)

```powershell
# Lint (matches CI scope)
.\.venv\Scripts\ruff.exe check src tests packaging

# Offscreen unit & GUI tests (tests/conftest.py also defaults QT_QPA_PLATFORM=offscreen)
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m pytest -m "not integration"

# Focused UI & plan-table tests (offscreen)
.\.venv\Scripts\python.exe -m pytest tests/unit/test_ui_workflow.py tests/unit/test_ui_main_window.py tests/unit/test_ui_components.py tests/unit/test_plan_table_filters.py

# Fake-solver end-to-end batch workflow simulation (Smart Skip, drain/cancel, retry, manifest/export)
.\.venv\Scripts\python.exe -m pytest tests/unit/test_batch_workflow.py

# Source self-test (offscreen)
New-Item -ItemType Directory -Path build -Force | Out-Null
.\.venv\Scripts\python.exe -m ras_parallel_runner --self-test build\self_test_source.json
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

See [Windows validation](docs/windows-validation.md) for the four-plan geometry,
failure isolation, cancellation, affinity and throughput scenarios, and the clean-machine
portable executable check. Record these results before promoting the release candidate.

**CI never runs a real HEC-RAS solver.** `.github/workflows/ci.yml` runs two Windows jobs:
- **Unit tests (Python 3.12 and 3.14):** Ruff (`src tests packaging`), offscreen `pytest -m "not integration"`, and source `--self-test` run on pushes to `main`, `feature/**`, and `fix/**`, on pull requests to `main`, and on `workflow_dispatch`.
- **Frozen EXE smoke (Python 3.14):** `.\packaging\build_windows.ps1 -Python 3.14 -SkipTests -Clean` (PyInstaller build + packaged `--self-test`) runs on **pull requests to `main`**, **pushes to `main`**, and **`workflow_dispatch`** (skipped on `feature/**` and `fix/**` branch pushes).

To run real-solver acceptance tests (`tests/integration/test_parallel_real_ras.py`) locally against your own HEC-RAS install (with accepted Terms & Conditions) and test project, point `RPR_TEST_ROOT` to a **fresh/empty folder under `_scratch/`** (gitignored; outputs are retained for review):

```powershell
$env:RPR_PROJECT = "C:\Models\YourModel\YourModel.prj"            # read-only source .prj
$env:RPR_RAS_EXE = "C:\Program Files (x86)\HEC\HEC-RAS\7.0\Ras.exe" # local Ras.exe (TCU accepted)
$env:RPR_PLANS = "01,02"                                           # comma-separated plan numbers
$env:RPR_RUN_INTEGRATION = "1"                                     # required opt-in flag
$env:RPR_TEST_ROOT = "_scratch\integration_run_01"                 # fresh/empty folder under _scratch/
# Optional: $env:RPR_MAX_RUNTIME_SECONDS = "600"

.\.venv\Scripts\python.exe -m pytest -m integration
```

## Branch, PR, Release & Rollback Workflow

### 1. Feature Branch -> Pull Request -> CI -> Merge

```powershell
$branch = "feature/my-change"

git checkout main
git pull --ff-only origin main
git checkout -b $branch

# Make edits, then run ruff and offscreen pytest before committing
git add README.md
git commit -m "Describe change"
git push -u origin $branch
gh pr create --base main --fill
```

Wait for `.github/workflows/ci.yml` on the PR (unit tests on Python 3.12 & 3.14 + frozen EXE smoke on Python 3.14) to pass and obtain review, then merge the PR into `main`.

### 2. Tag on `main` -> Automated GitHub Release

`src/ras_parallel_runner/__init__.py` is the single source of truth for `__version__` (`pyproject.toml` reads it dynamically via Hatch). When bumping the version, update `src/ras_parallel_runner/__init__.py` and `CHANGELOG.md`, and run `uv lock` (or `& $uv lock`) if dependencies change.

Before tagging, confirm `src/ras_parallel_runner/__init__.py` and `CHANGELOG.md` match the target version, `uv lock --check` (or `& $uv lock --check`) passes, and the commits are merged on `main`. Then fast-forward `main` and push an annotated tag matching `__version__`:

```powershell
git checkout main
git pull --ff-only origin main

$ver = (& .\.venv\Scripts\python.exe -c "import ras_parallel_runner as r; print(r.__version__)").Trim()
$tag = "v$ver"
git tag -a $tag -m "Release $tag"
git push origin $tag
```

Pushing a `v*.*.*` tag triggers `.github/workflows/release.yml`, which verifies the tag matches `src/ras_parallel_runner/__init__.py` and package metadata, confirms the commit is on `origin/main`, runs `.\packaging\build_windows.ps1 -Python 3.14 -ExpectedVersion $env:GITHUB_REF_NAME -CreateZip -Clean`, verifies the SHA-256 checksum, and publishes `RAS-Parallel-Runner-v<version>-win64.zip` and `.sha256` to GitHub Releases. Canonical PEP 440 pre-release tags (`vMAJOR.MINOR.PATCHaN`, `bN`, `rcN`, such as `v1.0.0rc1`) are published as GitHub pre-releases (`--prerelease --latest=false`) without replacing the latest stable release.

### 3. Rollback

- **End users:** Download and extract a previous working release ZIP from [GitHub Releases](https://github.com/HoganV/RAS-Runner/releases).
- **Maintainers:** Open a revert PR against `main`, wait for CI to pass, merge, bump the patch version, and push a new annotated tag on `main`. Do not force-push `main` or overwrite published release assets.

## Repository Hygiene

- Never commit local machine paths, usernames, private models, credentials, or scratch/test outputs.
- Keep local validation runs under `_scratch/` (ignored by `.gitignore`).
- Keep `README.md` aligned with shipped behavior and leave unshipped proposals in [`ras-runner-plan.md`](ras-runner-plan.md).
