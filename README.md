# RAS Parallel Runner

Standalone Windows desktop GUI for running multiple independent HEC-RAS plans concurrently in isolated working copies, with live progress monitoring and post-run HDF QA verification.

**Download:** [Latest Windows x64 Portable Release](https://github.com/HoganV/RAS-Runner/releases/latest)

## Download & Launch (Windows x64)

1. Download `RAS-Parallel-Runner-v<version>-win64.zip` and its matching `.sha256` file from [GitHub Releases](https://github.com/HoganV/RAS-Runner/releases/latest).
2. *(Optional, recommended)* Verify the SHA-256 checksum in PowerShell (adjust the version as needed):
   ```powershell
   $zip = ".\RAS-Parallel-Runner-v0.1.0-win64.zip"
   Get-FileHash -LiteralPath $zip -Algorithm SHA256
   Get-Content -LiteralPath "$zip.sha256"
   ```
3. **Extract the entire ZIP archive** to a short local folder (for example, `C:\Tools\RAS-Parallel-Runner`).
   - Do not launch from inside Windows Explorer's ZIP preview.
   - Keep `RasParallelRunner.exe` together with all sibling DLLs and folders inside `RasParallelRunner\`.
   - Avoid cloud-synced folders (OneDrive, SharePoint, Dropbox, Google Drive).
4. Launch `RasParallelRunner\RasParallelRunner.exe`.

## Requirements

- **OS:** Windows 10 or Windows 11 (64-bit / x64).
- **HEC-RAS (installed separately):** HEC-RAS is not bundled. Install a 64-bit Windows HEC-RAS release separately (this release was validated with **HEC-RAS 7.0**; see [Release Validation](#release-validation)).
- **HEC-RAS Terms & Conditions (TCU) accepted:** Accept the Terms & Conditions for your selected HEC-RAS version in HEC-RAS itself for the current Windows user by opening that HEC-RAS version once interactively (the app's preflight prompt only checks and re-checks acceptance).
- **Self-contained project & local NTFS storage:** Models must be **self-contained** inside the source project folder (preflight rejects symlinks/NTFS junctions and external or absolute file paths). Keep free space on both **scratch** and **output** drives on local NTFS paths outside cloud-synced folders.

## Quick Workflow

1. **Open a project:** Browse to your HEC-RAS `.prj` file and review discovered plans, flow types, existing `.p##.hdf` status, and any preflight path notices.
2. **Confirm `Ras.exe` & TCU:** Verify the detected (or manually browsed) `Ras.exe` and confirm Terms & Conditions status is accepted.
3. **Set output & scratch folders:**
   - Use a **short, fresh (missing or empty) sibling output folder** (for example, `C:\Models\Proj_Run1` or the default timestamped sibling `<Project>_Parallel_<timestamp>`). Non-empty destination folders are rejected.
   - Keep the **scratch** folder on a short local non-synced path (defaults to `%LOCALAPPDATA%\RasParallelRunner\scratch`).
4. **Select plans & concurrency:** Check plans to run and set **Simultaneous Plans (Workers)** and **Cores/Plan**.
   - As a starting point, keep `workers × cores` at or below physical cores (leaving headroom for Windows and the GUI) and well within available RAM.
   - Because individual plans often see diminishing returns at high core counts, running more plans with fewer cores each can improve throughput depending on model size, memory, and disk I/O.
5. **Run & monitor:** Track live per-worker progress and logs. Use **Stop After Current (Drain)** to finish active plans without starting remaining queued plans, or **Cancel All** to stop active solver processes immediately.
6. **Review QA, retry & export:** Inspect each plan's post-run HDF QA metrics and compute messages, retry failed/incomplete plans if needed, and export **CSV** or **Markdown** reports alongside `run_manifest.json` in the output folder.

## Scope & Roadmap

**Included:**
- Project inventory (`.prj` plans, linked geometry/flow files, Steady/Unsteady type, and existing `.p##.hdf` status: `Missing`, `Stale`, `Complete`, `Incomplete`).
- Dynamic parallel workers in isolated temporary worker slots for **self-contained models**, writing confirmed plan `.p##.hdf` outputs into a separate fresh (missing or empty) working-copy output folder rather than editing the source folder in place.
- Preflight safety checks that reject non-empty destinations, overlapping source/scratch/destination paths, symlinks or NTFS junctions, and external or absolute model file references.
- Editable workers, cores per plan, output folder, and scratch folder with live CPU/RAM budget feedback, plus CPU affinity selection (**Disable OMP Affinity** default, or **HEC-RAS Default Affinity** in Advanced Settings).
- Live progress/logs, graceful drain and immediate cancel, post-run `.p##.hdf` verification, **Smart Skip Current**, `run_manifest.json`, retry of failed/incomplete plans, and CSV/Markdown report export.

**Out of scope for this release (future roadmap):** in-place writes to the source folder, worker `.dss` output consolidation, shared geometry preprocessing deduplication, explicit CPU core pinning / affinity masks, and remote or distributed execution. See [`ras-runner-plan.md`](ras-runner-plan.md) for the separate technical architecture and multi-phase roadmap.

## Release Validation

- **Validated environment:** Windows x64 with **HEC-RAS 7.0**.
- **Release testing:** **7 unsteady plans** completed and verified current on official HEC-RAS sample models — `JunctionHydraulics` (`p01`–`p04`) and `Muncie` (`p01`, `p03`, `p04`) — at **2 workers × 2 requested cores/plan**, with **no compute errors**.
- **Observed OpenMP warning:** Under the default **Disable OMP Affinity** (`disable_omp`) mode, HEC-RAS 7.0 emitted `OMP: Warning #182: OMP_PLACES: ignored because KMP_AFFINITY has been defined`. This warning is still reported in compute logs/QA for review; **HEC-RAS Default Affinity** is available in Advanced Settings if preferred.
- Other HEC-RAS versions, steady plans, and custom models have not been validated to the same level; test on a backup copy before production use.

## QA Interpretation & Limits

HEC-RAS can exit with code `0` even when a simulation diverges or fails to finish. RAS Parallel Runner therefore inspects each output `.p##.hdf` after execution:

- **Completed (`OK`):** `.p##.hdf` is readable, compute messages confirm `Complete Process`, and extracted metrics are within warning thresholds.
- **Completed (Warn):** `Complete Process` is verified, with one or more warnings (default thresholds: absolute volume error `> 1.0%`, max WSEL error `> 0.10 ft` US / `> 0.03 m` Metric, or `WARNING` compute messages).
- **Failed:** `.p##.hdf` is missing/unreadable, `Complete Process` is absent, or the run crashed/timed out.
- **Cancelled / Skipped:** Stopped by user request, or skipped when **Smart Skip Current** verifies the existing source `.p##.hdf` is current; smart-skip references the verified source HDF in results and `run_manifest.json` rather than copying it into the output folder.

**Limits:**
- **Self-contained projects & path rejection:** Preflight rejects symlinks/NTFS junctions (in source, scratch, or destination) and external or absolute file references outside the source project folder.
- **Confirmed outputs & no DSS consolidation:** Confirmed consolidated outputs are verified plan `.p##.hdf` files (alongside `run_manifest.json` and any exported CSV/Markdown reports). Workers execute against private `.dss` copies, and worker `.dss` outputs are **not** consolidated back into the output folder.
- **Automated QA is screening only:** QA is not an engineering sign-off and does not validate calibration, boundary conditions, geometry/mesh quality, local instabilities, or regulatory compliance. Unsteady metrics (volume error, max WSEL error) may appear as `--` for steady plans or depending on HEC-RAS version/HDF output structure. Always review results and full logs in HEC-RAS and RASMapper.

## Troubleshooting

- **App fails to start:** Confirm the entire ZIP was extracted to a local folder and `RasParallelRunner.exe` remains beside its extracted DLLs/folders. If Windows SmartScreen prompts on an unsigned portable binary, verify the `.sha256` checksum from GitHub Releases before running.
- **HEC-RAS not found or headless run hangs:** Browse directly to `Ras.exe` and open that HEC-RAS version once interactively to ensure its Terms & Conditions are accepted.
- **Preflight rejections, file locks, or long-path errors:** Point output to a fresh (missing or empty) folder, ensure the source project is self-contained without symlinks/junctions or external/absolute paths, use short local NTFS paths outside OneDrive/SharePoint/Dropbox/Google Drive (e.g., `C:\Temp\RPR`), and close the project in HEC-RAS/RASMapper before running.
- **High RAM usage or slow staging:** Reduce workers or cores per plan. Real-time antivirus scanning on the scratch folder can also slow staging and HDF writes. On non-NTFS drives where directory junctions are unavailable, staging falls back to copying and uses more disk space.
- **Inspecting failures:** Review the plan's compute log/QA details in the app. When **Keep Failed Workers** is enabled, failed worker slots are retained under that run's unique scratch directory (`<scratch>\<project>_run_<id>\_failed_workers\`).

## More Information

- Release notes: [`CHANGELOG.md`](CHANGELOG.md)
- Building from source, tests & release process: [`CONTRIBUTING.md`](CONTRIBUTING.md)
- Technical architecture & future roadmap: [`ras-runner-plan.md`](ras-runner-plan.md)
