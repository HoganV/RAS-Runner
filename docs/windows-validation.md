# Windows release validation

Run the packaged smoke test on a clean Windows 10/11 machine or VM using a standard user account. Run the real HEC-RAS suite separately on a Windows workstation with a local HEC-RAS installation. Record the runner commit/version, HEC-RAS version, Windows build, model and plan set, and CPU/RAM with the results.

## Build and packaged smoke test

On the build machine, open PowerShell at the repository root with `uv` available:

```powershell
.\packaging\build_windows.ps1 -Python 3.14 -CreateZip -Clean
```

This runs lint, solver-free tests and source/frozen self-tests. Keep `build\self_test_source.json` and `build\self_test_frozen.json` with the build results.

Extract the complete one-folder bundle on a clean Windows machine without Python, `uv`, or a development checkout. Open PowerShell in the extracted folder containing `RasParallelRunner.exe`:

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
Start-Process -FilePath $exe
```

Save the JSON report. Check that the app opens, its project picker and settings open, and it closes normally. To smoke-test actual packaged computation, use a machine with HEC-RAS installed and its terms accepted, select a clean sample copy in the app, and run four plans with **Working Copy**, 2 workers × 2 cores, and an empty destination and scratch directory separate from that sample. Save the run manifest and verify the four output HDFs and the finished Results view. A packaged `--self-test` does not run the solver.

## Select a safe sample model

- Use a disposable local copy of a small standard example, such as a Bald Eagle Creek or Muncie 2D unsteady example. Use a separate 1D steady example for the original acceptance test if validating steady plans as well.
- The extended suite needs four known-good 2D unsteady plans using `g01`. The last plan in `RPR_PLANS` must use its own `.u##` file. The first two need to stay in compute together for more than three seconds; use plans long enough to see all four worker slots in the pinned benchmark. Confirm the 2D model can regenerate `.g01.hdf`, `.c01` and `.x01` from its ordinary project inputs.
- Use a self-contained project directory with relative references that stay inside it. Include the terrain, DSS and other required inputs. Avoid absolute paths, parent paths that escape the project, junctions, symlinks, cloud-synced folders and network shares. Keep the project closed in HEC-RAS/RAS Mapper for the entire test. The scenarios reject audited external references and use independent copies for execution and fault injection.
- Use short local NTFS paths and writable files on the disposable copy. Keep enough free space for a separate model copy, output and worker scratch per scenario. Choose a fresh subdirectory under the checkout’s git-ignored `_scratch\` for each command; keep it separate from the source tree. Artifacts are retained.
- Open the selected HEC-RAS installation as the test account and accept its Terms and Conditions interactively before starting. Close it afterwards. Run the cancellation check in a quiet session with no other HEC-RAS activity; it checks OS-wide for any new solver process so an orphan is still visible after its parent exits. Run benchmarks on an otherwise idle host with at least eight physical cores. Disjoint pinning also needs eight available physical cores in a single Windows processor group.

## Run the real suite

Run these commands from the checkout on the workstation. Replace the example paths and plan numbers with those for your model. Use fresh root names on each retry. Both suites skip by default; use regular pytest without parallel test runners for these commands.

```powershell
uv sync --extra dev
$py = '.\.venv\Scripts\python.exe'
$env:RPR_PROJECT = 'C:\Models\Muncie-validation\Muncie.prj'
$env:RPR_RAS_EXE = 'C:\Program Files (x86)\HEC\HEC-RAS\6.6\Ras.exe'
$env:RPR_PLANS = '01,02,03,04'
$env:RPR_MAX_RUNTIME_SECONDS = '600'

# Original end-to-end acceptance: 2 workers × 2 cores.
$env:RPR_RUN_INTEGRATION = '1'
$env:RPR_TEST_ROOT = '_scratch\acceptance-01'
& $py -m pytest -v tests/integration/test_parallel_real_ras.py
Remove-Item Env:RPR_RUN_INTEGRATION

# Extended Phase-0, failure, cancellation and default throughput cases.
$env:RPR_RUN_WINDOWS_SCENARIOS = '1'
$env:RPR_SCENARIO_ROOT = '_scratch\scenarios-01'
& $py -m pytest -v -s tests/integration/test_real_ras_windows_scenarios.py

# Repeat the throughput matrix with disjoint affinity, in its own run root.
$env:RPR_RUN_DISJOINT_AFFINITY = '1'
$env:RPR_SCENARIO_ROOT = '_scratch\pinned-01'
& $py -m pytest -v -s 'tests/integration/test_real_ras_windows_scenarios.py::test_throughput_benchmark[disjoint]'
Remove-Item Env:RPR_RUN_WINDOWS_SCENARIOS, Env:RPR_RUN_DISJOINT_AFFINITY
```

For a host reserved for functional validation, add `-k 'not throughput'` to the extended-suite invocation and use the benchmark host for both throughput variants. When testing a separate steady fixture with the original acceptance test, set its own `RPR_PROJECT`, `RPR_PLANS` and fresh `RPR_TEST_ROOT`.

## Results checklist

| Check | Evidence to retain |
| --- | --- |
| Packaged smoke | Exit code 0, JSON with `status: passed` and `environment.frozen: true`, GUI launch/close, and packaged Working Copy run results. |
| Four-plan acceptance | Four independently verified `.p##.hdf` outputs, matching successful plan records in `run_manifest.json`, and identical original source hashes. |
| Phase-0 | Four verified HDFs and exactly one `Cached shared geometry g01` entry in `runs\phase0\scheduler.log`, with no per-plan fallback. |
| Intentional failure | Three verified HDFs and one `failed` record. The failed worker directory contains the broken flow file; `runs\failure\failure-tail.txt` contains readable diagnostics. |
| Cancel All | Two `cancelled` records and no published HDFs. `runs\cancel\cancel-processes.json` shows live solver descendants at cancellation. The final process check finds no new `Ras.exe`, `RasUnsteady*.exe` or `RasGeomPreprocess*.exe`. |
| Throughput and affinity | `runs\benchmark-default.json` and `runs\benchmark-disjoint.json` report batch wall time and speedup over 1 × 8 for 1 × 8, 2 × 4 and 4 × 2. Verify that all four plans passed in every layout and that pinned runs observed the assigned disjoint masks on live solver processes. Record host and model details when comparing reports. |

Batch timing includes scheduler staging, solver execution, QA and consolidation. There is no fixed speedup threshold; compare both affinity modes on the same host and sample, and repeat with fresh scratch roots if timings vary materially.
