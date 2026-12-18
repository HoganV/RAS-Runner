# Contributing to RAS Parallel Runner

Guide for reporting issues, local development, testing, packaging, pull requests, and releases on Windows x64.

## Reporting Issues

For security concerns, follow [SECURITY.md](SECURITY.md).
For bugs and feature requests, check existing issues for duplicates and use the
[issue forms](https://github.com/HoganV/RAS-Runner/issues/new/choose). For bugs, include:

- App version from **⋯ → Application → About RAS Parallel Runner** (or commit SHA for source builds), Windows version, and HEC-RAS version
- Clear steps to reproduce and expected vs. actual behavior
- Relevant `run_manifest.json` or error-log excerpts (**⋯ → Application → Open logs folder**)
- A minimal reproducer based on a small public sample project (such as a standard HEC-RAS example)

**Do not attach proprietary, client, or sensitive models, credentials, or private local machine paths.**

## Prerequisites

- **OS:** Windows 10 or Windows 11 (64-bit / x64)
- **Package manager:** [`uv`](https://docs.astral.sh/uv/) on `PATH` (or set `$env:UV_EXE` for packaging scripts)
- **Python:** Python 3.14 for local development (`pyproject.toml` supports `>=3.11`; CI tests Python 3.12 and 3.14)
- **HEC-RAS:** Not required for lint, unit tests, or packaging self-tests; required only for opt-in local Windows integration tests

## Local Setup & Launch

Sync the locked environment with Python 3.14 and the `dev` extra:

```powershell
uv sync --locked --python 3.14 --extra dev
```

Launch the desktop app from source:

```powershell
.\.venv\Scripts\ras-parallel-runner.exe
# or:
.\.venv\Scripts\python.exe -m ras_parallel_runner
```

## Tests & Quality Checks

All automated checks below run without a HEC-RAS installation:

```powershell
# Lint (matches CI)
.\.venv\Scripts\ruff.exe check src tests packaging

# Offscreen unit, GUI and simulated solver tests
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -m pytest -m "not integration"

# Just the Windows process and publication scenarios
.\.venv\Scripts\python.exe -m pytest -m simulated_ras -v

# Source self-test (offscreen)
New-Item -ItemType Directory -Path build -Force | Out-Null
.\.venv\Scripts\python.exe -m ras_parallel_runner --self-test build\self_test_source.json
```

Focused unit suites live under `tests/unit/` (for example, `test_ui_workflow.py`, `test_ui_main_window.py`, `test_plan_table_filters.py`, `test_batch_workflow.py`, `test_experiments.py`, and `test_remote.py`).

### Coverage and property tests

After syncing the `dev` extra, run these commands from the repository root.

```powershell
uv run --no-sync pytest -m "not integration" --cov --cov-config=pyproject.toml --cov-report=term --cov-report=html:build/coverage/html
Start-Process build/coverage/html/index.html

uv run --no-sync pytest tests/unit/test_properties.py --hypothesis-show-statistics
```

Coverage includes all of `src/ras_parallel_runner`, including unimported modules, threads
and multiprocessing workers that exit normally. The total combines executed statements
and branch outcomes. The separate application self-test and real solver runs are outside
this measurement. There is no minimum coverage gate.

Both Windows CI jobs publish a per-file table in the job summary and a
`coverage-windows-py<version>` artifact for 14 days. Extract the archive and open
`html/index.html` to explore missed lines and branches. The archive also contains
`pytest.xml` (JUnit results), `coverage.xml` and `coverage.json`. Compare runs on
the same OS and Python version.

Hypothesis generates CPU topologies, plan selections, workspace reuse sequences,
simulation dates and solver timestamps. If it finds a failure, rerun the reported
test and keep the smallest reproducing input as an `@example` when fixing the bug.

### Source integrity

In a working-copy test, call the `watch_source` fixture with the **directory** of
the finished input project before loading or running it. Register external input
directories separately. Pytest checks each tree at teardown, including on failure.
The snapshot records relative paths, empty directories and streaming SHA-256
digests. It rejects links and reports added, removed and modified paths. Renames
appear as a removal and an addition. The check compares final contents, so it
cannot detect temporary edits restored before teardown or metadata-only changes.

For in-place tests, compare `snapshot_tree` results from `tests/source_integrity.py`
and explicitly account for the selected outputs allowed to change. These helpers
run only in tests and add no hashing overhead to normal simulations.

### Continuous integration and solver validation

**CI runs without a HEC-RAS installation.** Every PR, manual dispatch and push to
`main`, a numeric version branch (e.g. `0.1.5`) or `release/**` gets all three
Windows checks. Pushes to `feature/**`, `fix/**` and `bugfix/**` run the two
Python jobs. Both run lint, offscreen `pytest -m "not integration"` and the source
`--self-test`. CI fails if no simulator cases run or any of them skip.

`tests/simulated/` builds `RprSim.exe` once per pytest session in a temporary
directory. It receives the staged `-c` command from the production worker via
RAS Commander. Tests use synthetic projects, progress files and HDFs, and wait
for live progress before releasing or cancelling concurrent plans. They exercise
Windows Job Object cleanup and real file sharing. The distinct executable name
keeps the fixture separate from installed versions. It does not test hydraulic
accuracy, native dialogs or cooperative cancellation specific to `Ras.exe`.

**Merge protection is a separate GitHub setting.** Once the workflow is present
on a candidate branch, include that branch in the repository's **Main Windows CI**
ruleset (Settings → Rules → Rulesets). Require the branch to be up to date and
select these checks from GitHub Actions:

- `Windows Unit Tests (Python 3.12)`
- `Windows Unit Tests (Python 3.14)`
- `Windows Frozen EXE Smoke (Python 3.14)`

For opt-in local tests against a real HEC-RAS installation (`tests/integration/test_parallel_real_ras.py` and `tests/integration/test_real_ras_windows_scenarios.py`), see [Windows validation](docs/windows-validation.md). Keep all local validation outputs under git-ignored `_scratch/`.

## Packaging (Windows EXE)

**Compatibility requirement:** The original v0.1.5 EXE must continue to open
later stable releases, including after skipped versions and repeated updates.
Read the [RPR1 launcher contract](docs/launcher-compatibility.md) before editing
the launcher, updater, runtime cache, packaging or release workflow.

Pushes to numeric version branches and `release/**` produce a candidate build. For other
branches, choose **Actions → CI → Run workflow** on GitHub and select the candidate branch.
After all three Windows jobs pass, get `RasParallelRunner.exe` and the corresponding
`RasParallelRunner-update-win-x64.zip` from the run's **Artifacts** section. The frozen Windows
job exercises both and prints their SHA-256 hashes. Candidate builds retain the artifacts for
30 days without publishing a release.

`packaging/build_windows.ps1` resolves `uv` via `$env:UV_EXE`, `PATH`, or standard user
install locations, then runs lint, unit tests and the source `--self-test`. It builds
an internal PyInstaller one-folder bundle with licenses, notices and offline guides,
and uses the built-in Windows .NET Framework C# compiler
(`%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe`) to wrap it in
`dist\RasParallelRunner.exe`. The update ZIP is the identical embedded payload. The script
verifies `--self-test` through the EXE, then simulates a newer build, offline repair,
`--bundled` rollback and fallback from a damaged package in isolated Local AppData:

```powershell
# Clean build and validation
.\packaging\build_windows.ps1 -Python 3.14 -Clean

# Fast rebuild & packaged self-test reusing .venv
.\packaging\build_windows.ps1 -SkipSync -SkipTests
```

## Pull Requests

1. Branch from an up-to-date `main` or the active release candidate (e.g., `feature/<topic>` or `fix/<topic>`).
2. Keep changes focused and update tests and documentation alongside code changes.
3. Run `ruff check src tests packaging` and offscreen `pytest -m "not integration"` locally before pushing.
4. Open a pull request against the branch you started from and wait for all three CI checks and review.
5. Never commit local machine paths, usernames, proprietary models, credentials, or scratch/test outputs.

## Releases & Rollback (Maintainers)

`src/ras_parallel_runner/__init__.py` is the single source of truth for `__version__` (`pyproject.toml` reads it dynamically via Hatch).

**Version branches and release tags are different.** For example, `0.1.5`
is the branch for testing candidate builds. The annotated tag `v0.1.5` on
the merged commit triggers publication and permanently identifies the first
in-app update launcher.

1. On the version branch, set `__version__`, match `version` in `CITATION.cff`
   and move the release notes from **Unreleased** to a dated `CHANGELOG.md`
   section. Update the user guide and the bug report's version example.
2. Verify `uv lock --check`, the three Windows checks and the
   [launcher compatibility checklist](docs/launcher-compatibility.md#before-releasing).
   Merge the reviewed PR to `main` before tagging.
3. Tag the verified commit on `main`. Use `vMAJOR.MINOR.PATCH` for a stable
   release or `vMAJOR.MINOR.PATCH(a|b|rc)N` for a pre-release. Both must
   match `__version__` exactly after removing the leading `v`.

From a clean `main` checkout after the PR merges:

```powershell
if ((git branch --show-current) -ne "main" -or (git status --porcelain)) {
    throw "Use a clean main checkout."
}
git pull --ff-only origin main
if ($LASTEXITCODE -ne 0 -or (git rev-parse HEAD) -ne (git rev-parse origin/main)) {
    throw "Check the release commit against origin/main."
}
$ver = (& .\.venv\Scripts\python.exe -c "import ras_parallel_runner as r; print(r.__version__)").Trim()
if ($LASTEXITCODE -ne 0 -or -not $ver) { throw "Cannot read the Runner version." }
$tag = "v$ver"
git tag -a $tag -m "RAS Parallel Runner $tag"
if ($LASTEXITCODE -ne 0) { throw "Tag creation failed." }
git push origin "refs/tags/$tag"
```

Pushing a `v*.*.*` tag triggers `.github/workflows/release.yml`, which verifies the tag format, `__version__`, package metadata, and `origin/main` ancestry. It publishes the verified launcher and update ZIP with both SHA-256 hashes in the notes. Pre-release tags (`aN`, `bN`, `rcN`) publish with `--prerelease --latest=false` without replacing the latest stable release.

**After publication:** Verify the release links to its tagged documentation
and lists `RasParallelRunner.exe` and `RasParallelRunner-update-win-x64.zip`
with matching hashes. Keep the annotated `v0.1.5` tag intact: future Windows
builds use it to compile the original launcher for compatibility checks.

- **User rollback:** Close the app and run an older `RasParallelRunner.exe` from [GitHub Releases](https://github.com/HoganV/RAS-Runner/releases) with `--bundled` (v0.1.5+). Earlier launchers already use their embedded version. Releases before 0.1.3 use their original ZIP packaging.
- **Maintainer rollback:** Merge a revert PR into `main`, bump the patch version, and push a new annotated tag. Do not force-push `main` or overwrite published release assets.
