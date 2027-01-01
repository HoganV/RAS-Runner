# Windows release validation

Contributor guide for verifying the Windows EXE and running the optional real HEC-RAS acceptance suites locally on Windows 10/11 (x64).

## Build and packaged smoke test

From the repository root in PowerShell with `uv` available (or `$env:UV_EXE` set):

```powershell
.\packaging\build_windows.ps1 -Python 3.14 -Clean
```

This runs lint, the [solver-free suite including simulated Windows execution](../CONTRIBUTING.md#continuous-integration-and-solver-validation), and the source `--self-test` (`build\self_test_source.json`). It embeds the internal PyInstaller one-folder runtime in `dist\RasParallelRunner.exe` and runs the frozen `--self-test` through that launcher (`build\self_test_frozen.json`). The Windows frozen CI job also checks the launcher and prints the EXE's SHA-256.

For a manual check on a clean Windows machine or VM, get `RasParallelRunner.exe`
from a release or a [candidate CI build](../CONTRIBUTING.md#packaging-windows-exe). Sign in as a standard user;
Python, `uv` and a repository checkout are unnecessary. From the download folder,
compare `Get-FileHash .\RasParallelRunner.exe -Algorithm SHA256` to the hash in the
release notes or CI output. Run the downloaded EXE normally while offline and
verify the first-launch behavior below. Then close it and run the packaged self-test:

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
$report = Join-Path $env:TEMP ('rpr-smoke-' + [guid]::NewGuid() + '.json')
$exe = Join-Path $PWD 'RasParallelRunner.exe'
$proc = Start-Process -FilePath $exe -ArgumentList @('--self-test', ('"{0}"' -f $report)) -PassThru
if (-not $proc.WaitForExit(120000)) {
    $proc.Kill()
    throw 'Packaged smoke test timed out'
}
if ($proc.ExitCode -ne 0) { throw "Packaged smoke test failed: $($proc.ExitCode)" }
$result = Get-Content -LiteralPath $report -Raw | ConvertFrom-Json
if ($result.status -ne 'passed' -or $result.environment.frozen -ne $true) {
    throw "Unexpected smoke report: $report"
}
Remove-Item Env:QT_QPA_PLATFORM
```

### Launcher compatibility

The [v0.1.5 compatibility contract](launcher-compatibility.md) applies even
when a PR changes the launcher and updater together. Both Windows frozen CI
and the release workflow run `packaging/verify_launcher.py` before publishing
artifacts. To repeat it offline against an existing build in `dist`:

```powershell
.\packaging\build_windows.ps1 -SkipSync -SkipTests -SkipBuild
```

For versions newer than v0.1.5 the check requires the local **v0.1.5 Git tag**
(use a checkout with tags). It compiles that tag's `packaging/Launcher.cs`
without an embedded fallback, stages the candidate through the current receipt
writer in isolated Local AppData and checks the actual child EXE, runtime path
and self-test report. A missing tag fails the check. The v0.1.5 build
uses its own source so it can be tested before tagging. It and prereleases use a simulated
newer stable package; subsequent stable builds must pass with their exact ZIP.

### Manual launcher checks

Use a disposable Windows account or VM for cache repair and concurrency checks.
For a first-launch check without a GitHub request, set
`$env:RPR_DISABLE_UPDATE_CHECK = '1'` in the launching PowerShell session.
`--version` and `--self-test` always skip both the splash and the network check.

To exercise the update dialog and transfer failures without a live release, run
`uv run --no-sync pytest tests/unit/test_updates.py tests/unit/test_update_ui.py`.
These tests use local fixtures, including a simulated Windows networking client.
The Windows client uses WinHTTP first for both the release check and the ZIP,
with Python HTTPS as a fallback for an interrupted connection. An HTTP denial,
invalid certificate or checksum mismatch stops the transfer. A ZIP selected
manually must match the same release metadata.

| Scenario | What to verify |
| --- | --- |
| First launch | A startup window appears immediately, stays responsive through unpacking and verification, then disappears when the main window opens without elevation. A complete cache appears at `%LOCALAPPDATA%\RasParallelRunner\runtime\<version>-<hash>` and contains licenses, notices and offline guides. The project picker and settings dialogs work, and the app closes cleanly. |
| Warm launch, move and rename | Close, move the EXE to another local folder, and rename it. Relaunch and confirm it reuses the same cache without extracting again. |
| Concurrent launch | With no cache for the build, start two copies together. Confirm extraction completes without conflicts and any app windows use the same complete cache. |
| Cache repair | With all app instances closed in the test account, remove a bundled file from that build's cache to simulate an incomplete extraction. Relaunch and confirm the file is restored and the app opens. |
| Shortcut and project argument | Point a Windows shortcut at the downloaded EXE in a path with spaces, set **Start in** to a different folder, and pass `--project "C:\path with spaces\sample.prj"`. Confirm the requested project opens without starting a run. |
| Update across releases | Start with the original v0.1.5 EXE. Confirm **Update available** appears beside the engine picker. Test **Later**, cancellation, download and restart. Check the new app version in **About**. Repeat for a second stable release using the same shortcut. Relaunch offline and confirm the newest installed app opens. |
| Rollback and cleanup | Run with `--bundled` to open the EXE's original version. In **⋯ → Application → Manage cached versions…**, verify unused caches can be cleared and a runtime in use is protected. Check **About RAS Parallel Runner** and the app data, logs and offline guides shortcuts. |
| Uninstall | In a disposable profile, open **⋯ → Application → Uninstall instructions…**. Verify cleanup stops while Runner is open. Close all copies, move the EXE away, then [preview and apply cleanup](user-guide.md#uninstalling-runner). Check that the runtime, update and default logs are gone. A test project, retained scratch, custom logs and preferences should remain. Relaunch the EXE to rebuild the cache. |
| Existing user data | In an account with pre-0.1.3 data, verify that opening the new EXE preserves run preferences, theme, recent projects, scratch and recovery files. Confirm an old unversioned preferences file is upgraded on the next normal save. |

`--self-test` does not run HEC-RAS. To verify packaged computation, run the downloaded
EXE on a machine with HEC-RAS installed and terms accepted. Open a disposable sample
copy, run four plans in **Working Copy** mode (`2 workers × 2 cores`) with fresh
destination and scratch folders separate from the sample and runtime cache, and
confirm four verified output HDFs, `run_manifest.json`, and the finished Results view.

## Sample model requirements

- Use a disposable local copy of a small standard example (such as Bald Eagle Creek or Muncie 2D unsteady). Use a separate 1D steady example with `test_parallel_real_ras.py` when validating steady plans.
- The extended scenario suite (`test_real_ras_windows_scenarios.py`) requires exactly four compatible 1D, 2D, or mixed unsteady plans sharing geometry `g01`. The last plan in `RPR_PLANS` must have its own unique `.u##` file, and the first two plans must overlap in compute for more than three seconds (long enough to observe all four slots in pinned benchmarks). For shared-geometry preprocessing, leave the source model untouched—the test itself removes only disposable `.c01` / `.x01` files in the trial while preserving the authored `.g01.hdf` and associations (HEC-RAS 7.0 embeds compiled 1D tables under `/Geometry/Cross Sections/Property Tables` or 2D cell/face tables in `.g##.hdf` together with a fresh `.x##` file instead of legacy standalone `.c##`, falling back to independent runs if unsupported).
- Keep the project self-contained with relative internal paths (terrain, DSS, and other inputs). Avoid absolute or escaping paths, symlinks, junctions, cloud-synced folders, and network shares, and keep the project closed in HEC-RAS / RAS Mapper during the run.
- Use short local NTFS paths with enough free space for independent model copies, outputs, and worker scratch. Point each run to a fresh, empty directory under git-ignored `_scratch\`.
- Launch the target HEC-RAS installation once as the test user to accept Terms & Conditions, then close it. Run the cancellation test with no other HEC-RAS processes active (it checks OS-wide for newly spawned solver processes). Run throughput benchmarks on an idle host with at least 8 physical cores (and 8 physical cores in a single Windows processor group for disjoint pinning).

## Opt-in real-solver suites

Both integration suites are skipped unless explicitly enabled via environment variables:

| Variable | Suite | Purpose |
| --- | --- | --- |
| `RPR_PROJECT` | Both | Full path to a read-only source `.prj` file |
| `RPR_RAS_EXE` | Both | Full path to local `Ras.exe` (Terms & Conditions accepted) |
| `RPR_PLANS` | Both | Comma-separated plan numbers (extended suite requires 4 plans) |
| `RPR_MAX_RUNTIME_SECONDS` | Both (optional) | Per-plan timeout in seconds (default: `600`) |
| `RPR_RUN_INTEGRATION=1` | Acceptance | Enables `tests/integration/test_parallel_real_ras.py` |
| `RPR_TEST_ROOT` | Acceptance | Fresh/empty directory under `_scratch\` |
| `RPR_REQUIRE_LIVE_PROGRESS=1` | Acceptance (optional) | Requires multiple distinct intermediate `0 < p < 99` progress updates on long unsteady plans |
| `RPR_REQUIRE_LIVE_PAUSE=1` | Acceptance (optional) | Pause and resume twice on one or two long HEC-RAS 7.0 unsteady plans. Checks solver suspension, CPU time, and renewed simulation progress. |
| `RPR_RUN_WINDOWS_SCENARIOS=1` | Extended | Enables `tests/integration/test_real_ras_windows_scenarios.py` |
| `RPR_SCENARIO_ROOT` | Extended | Fresh/empty directory under `_scratch\` |
| `RPR_RUN_DISJOINT_AFFINITY=1` | Extended (optional) | Enables `test_throughput_benchmark[disjoint]` |

Run from the repository root using regular `pytest` (without parallel test runners) and a fresh root directory on each run:

```powershell
uv sync --locked --python 3.14 --extra dev
$py = '.\.venv\Scripts\python.exe'
$env:RPR_PROJECT = 'C:\Models\Muncie-validation\Muncie.prj'
$env:RPR_RAS_EXE = 'C:\Program Files (x86)\HEC\HEC-RAS\6.6\Ras.exe'
$env:RPR_PLANS = '01,02,03,04'
$env:RPR_MAX_RUNTIME_SECONDS = '600'

# End-to-end acceptance (2 workers × 2 cores).
# Optional on long unsteady runs: $env:RPR_REQUIRE_LIVE_PROGRESS = '1'
# To exercise pause, select 7.0 and one or two long unsteady plans (e.g. Muncie 03,04)
# and set $env:RPR_REQUIRE_LIVE_PAUSE = '1' before the acceptance run.
$env:RPR_RUN_INTEGRATION = '1'
$env:RPR_TEST_ROOT = '_scratch\acceptance-01'
& $py -m pytest -v tests/integration/test_parallel_real_ras.py
Remove-Item Env:RPR_RUN_INTEGRATION

# Extended shared-geometry, failure, cancellation, and default throughput scenarios.
$env:RPR_RUN_WINDOWS_SCENARIOS = '1'
$env:RPR_SCENARIO_ROOT = '_scratch\scenarios-01'
& $py -m pytest -v -s tests/integration/test_real_ras_windows_scenarios.py

# Disjoint CPU affinity throughput matrix (requires its own fresh root).
$env:RPR_RUN_DISJOINT_AFFINITY = '1'
$env:RPR_SCENARIO_ROOT = '_scratch\pinned-01'
& $py -m pytest -v -s 'tests/integration/test_real_ras_windows_scenarios.py::test_throughput_benchmark[disjoint]'
Remove-Item Env:RPR_RUN_WINDOWS_SCENARIOS, Env:RPR_RUN_DISJOINT_AFFINITY
```

Add `-k 'not throughput'` to run only the functional scenarios without benchmarks. When switching to a steady fixture or shorter unsteady runs, use a fresh `RPR_TEST_ROOT` and clear `RPR_REQUIRE_LIVE_PROGRESS` if set.

## Verification checks

| Scenario | Expected outcome & outputs |
| --- | --- |
| Packaged smoke | Exit code `0`, JSON with `status: passed` and `environment.frozen: true`, normal GUI launch/close, and (when tested with HEC-RAS) verified Working Copy outputs. |
| Four-plan acceptance | Four verified `.p##.hdf` outputs, matching `run_manifest.json` records, unchanged source hashes, intermediate live progress when `RPR_REQUIRE_LIVE_PROGRESS=1`, and an empty scratch directory. |
| Shared geometry | Test removes only disposable `.c01` / `.x01` in the trial while preserving authored `.g01.hdf` (source untouched); four verified HDFs using cached geometry (HEC-RAS 7.0 embedded 1D property or 2D cell/face tables with fresh `.x##`, or legacy `.c##`) with no individual geometry preprocessor rows in seeded results, one `Cached shared geometry g01` entry in `runs\phase0\scheduler.log` with no per-plan fallback, and empty scratch. |
| Intentional failure | Three verified HDFs and one `failed` record; retained worker under `_failed_workers\` contains the broken flow file; `runs\failure\failure-tail.txt` shows readable diagnostics. |
| Cancel All | Two `cancelled` records, no published HDFs, live solver PIDs in `runs\cancel\cancel-processes.json`, empty scratch, and no leftover `Ras.exe`, `RasUnsteady*.exe`, or `RasGeomPreprocess*.exe`. |
| Throughput & affinity | `runs\benchmark-default.json` and `runs\benchmark-disjoint.json` record batch wall time and speedup over `1 × 8` for `1 × 8`, `2 × 4`, and `4 × 2`; all four plans pass and pinned runs match assigned disjoint CPU masks on live solver processes. |

Batch wall time covers staging, solver execution, QA, and consolidation. There is no fixed speedup threshold; compare affinity modes on the same host and model and repeat with fresh scratch roots if results vary materially.

## Interactive GUI and scratch checks

| Area | What to verify |
| --- | --- |
| Geometry preprocessing | Use a shared-geometry batch with a long enough preprocessing pass to observe the Monitor over several frames. Verify that one representative prepares the geometry and waiting plans take no worker slots or finished-plan credit. When no reliable stage percentage is available, verify actual motion in the batch bar, worker bar and active plan row. Any displayed preprocessing percentage is stage-local. Check that the busy indicators clear on transition to hydraulic progress and the batch bar returns to finished-plan progress. Repeat with cancellation and a preprocessing failure; verify that indicators clear and statuses reflect cancellation, failure or fallback as applicable. |
| Live progress & ETA | Multi-second unsteady plans advance through intermediate percentages in Monitor worker cards/table, batch progress counts finished plans, and ETA updates as an estimate. |
| Hydraulic telemetry sources | Hydraulic progress advances only from computed `.bco` step records or read-only PID-scoped native HEC-RAS Computations dialog readings (e.g., HEC-RAS 7.0 2D) — never `.bco` header dates — with no UI interaction and no fake progress when unavailable. |
| Scratch cleanup | After a clean **Working Copy** batch (no retained failures) and after **Cancel all now**, worker slots, `_model_seed`, `_geom_cache`, and the scratch run directory are removed (including transient lock retries). |
| Recovery directories | `_failed_workers\` retains a failed slot when **Keep failed worker folders** is enabled, `_pending_copyback\` stores verified artifacts if publication hits a locked target, and **In-place copy-back** keeps `run_manifest.json` in the scratch run directory. |
| No-junction fallback | On volumes without NTFS junctions, static `Terrain` folders fall back to copies, plans pass QA, and temporary scratch copies are cleaned up. |
| QA & Results actions | Exact `#182` is informational only on freshly computed local OS-balanced/disjoint runs (still in raw compute log), while normal QA applies on Default affinity and existing HDFs; **Full Details** shows higher-precision max WSEL error and separate 2D cell max without altering summary QA/thresholds; **Open in HEC-RAS**, **Open Output Folder**, and shared **Recent projects** / **Clear list** work across Welcome and the project picker. |
