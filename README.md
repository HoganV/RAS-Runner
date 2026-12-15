# RAS Parallel Runner

Standalone Windows desktop GUI for running multiple independent HEC-RAS plans concurrently in isolated working copies, with live progress monitoring and post-run HDF QA verification.

**Download:** [Latest Windows x64 Portable Release](https://github.com/HoganV/RAS-Runner/releases/latest)

## Download & Launch (Windows x64)

1. Download `RAS-Parallel-Runner-v<version>-win64.zip` and its matching `.sha256` file from [GitHub Releases](https://github.com/HoganV/RAS-Runner/releases/latest).
2. *(Optional, recommended)* Verify the SHA-256 checksum in PowerShell:
   ```powershell
   Get-FileHash .\RAS-Parallel-Runner-v<version>-win64.zip -Algorithm SHA256
   Get-Content .\RAS-Parallel-Runner-v<version>-win64.zip.sha256
   ```
3. **Extract the entire ZIP archive** to a short local folder (for example, `C:\Tools\RAS-Parallel-Runner`).
   - Do not launch from inside Windows Explorer's ZIP preview.
   - Keep `RasParallelRunner.exe` together with all sibling DLLs and folders inside `RasParallelRunner\`.
   - Avoid cloud-synced folders (OneDrive, SharePoint, Dropbox, Google Drive).
4. Launch `RasParallelRunner\RasParallelRunner.exe`.

## Requirements

- **OS:** Windows 10 or Windows 11 (64-bit / x64).
- **HEC-RAS (installed separately):** HEC-RAS is not bundled. Install a supported Windows HEC-RAS version separately (modern 64-bit releases, including HEC-RAS 7.0 as a target; verify behavior on your local HEC-RAS build and model before production use).
- **HEC-RAS Terms & Conditions (TCU) accepted:** Accept the Terms & Conditions for your selected HEC-RAS version before headless runs by opening that HEC-RAS version once interactively (or using the in-app preflight prompt).
- **Local NTFS storage:** Free space on both the **scratch** and **output** drives for isolated worker copies and HDF outputs, outside cloud-synced folders.

## Quick Workflow

1. **Open a project:** Browse to your HEC-RAS `.prj` file and review discovered plans, flow types, existing `.p##.hdf` status, and any preflight path notices.
2. **Confirm `Ras.exe` & TCU:** Verify the detected (or manually browsed) `Ras.exe` and confirm Terms & Conditions status is accepted.
3. **Set output & scratch folders:**
   - Use a **short, fresh (non-existing) sibling output folder** (for example, `C:\Models\Proj_Run1` or the default timestamped sibling `<Project>_Parallel_<timestamp>`).
   - Keep the **scratch** folder on a short local non-synced path (defaults to `%LOCALAPPDATA%\RasParallelRunner\scratch`).
4. **Select plans & concurrency:** Check plans to run and set **Simultaneous Plans (Workers)** and **Cores/Plan**.
   - As a starting point, keep `workers × cores` at or below physical cores (leaving headroom for Windows and the GUI) and well within available RAM.
   - Because individual plans often see diminishing returns at high core counts, running more plans with fewer cores each can improve throughput depending on model size, memory, and disk I/O.
5. **Run & monitor:** Track live per-worker progress and logs. Use **Stop After Current (Drain)** to finish active plans without starting remaining queued plans, or **Cancel All** to stop active solver processes immediately.
6. **Review QA, retry & export:** Inspect each plan's post-run HDF QA metrics and compute messages, retry failed/incomplete plans if needed, and export **CSV** or **Markdown** reports alongside `run_manifest.json` in the output folder.

## Scope & Roadmap

**Included:**
- Project inventory (`.prj` plans, linked geometry/flow files, Steady/Unsteady type, and existing `.p##.hdf` status: `Missing`, `Stale`, `Complete`, `Incomplete`).
- Dynamic parallel workers in isolated temporary worker slots, consolidating outputs into a separate working-copy output folder rather than editing the source folder in place. *(Keep backups of source models and verify external/relative paths before running; model-specific configurations can still fail or behave unexpectedly.)*
- Editable workers, cores per plan, output folder, and scratch folder with live CPU/RAM budget feedback.
- Live progress/logs, graceful drain and immediate cancel, post-run `.p##.hdf` verification, `run_manifest.json`, retry of failed/incomplete plans, and CSV/Markdown report export.

**Out of scope for this release (future roadmap):** in-place writes to the source folder, shared geometry preprocessing deduplication, explicit CPU core pinning / affinity masks, and remote or distributed execution. See [`ras-runner-plan.md`](ras-runner-plan.md) for the separate technical architecture and multi-phase roadmap.

## QA Interpretation & Limits

HEC-RAS can exit with code `0` even when a simulation diverges or fails to finish. RAS Parallel Runner therefore inspects each output `.p##.hdf` after execution:

- **Completed (`OK`):** `.p##.hdf` is readable, compute messages confirm `Complete Process`, and extracted metrics are within warning thresholds.
- **Completed (Warn):** `Complete Process` is verified, with one or more warnings (default thresholds: absolute volume error `> 1.0%`, max WSEL error `> 0.10 ft` US / `> 0.03 m` Metric, or `WARNING` compute messages).
- **Failed:** `.p##.hdf` is missing/unreadable, `Complete Process` is absent, or the run crashed/timed out.
- **Cancelled / Skipped:** Stopped by user request, or skipped when current verified results already exist (when **Smart Skip Current** is enabled).

**Limits:** Automated QA is a screening check, not an engineering sign-off. It does not validate calibration, boundary conditions, geometry/mesh quality, local instabilities, or regulatory compliance. Unsteady metrics (volume error, max WSEL error) may appear as `--` for steady plans or depending on HEC-RAS version/HDF output structure. Always review results and full logs in HEC-RAS and RASMapper.

## Troubleshooting

- **App fails to start:** Confirm the entire ZIP was extracted to a local folder and `RasParallelRunner.exe` remains beside its extracted DLLs/folders. If Windows SmartScreen prompts on an unsigned portable binary, verify the `.sha256` checksum from GitHub Releases before running.
- **HEC-RAS not found or headless run hangs:** Browse directly to `Ras.exe` and open that HEC-RAS version once interactively to ensure its Terms & Conditions are accepted.
- **File locks, sync conflicts, or long-path errors:** Use short, fresh local NTFS paths outside OneDrive/SharePoint/Dropbox/Google Drive for both scratch (e.g., `C:\Temp\RPR`) and output folders, and close the output project in HEC-RAS/RASMapper before running.
- **High RAM usage or slow staging:** Reduce workers or cores per plan. Real-time antivirus scanning on the scratch folder can also slow staging and HDF writes. On non-NTFS drives where directory junctions are unavailable, staging falls back to copying and uses more disk space.
- **Inspecting failures:** Review the plan's compute log/QA details in the app. When **Keep Failed Workers** is enabled, failed worker slots are retained under `_failed_workers`.

## More Information

- Release notes: [`CHANGELOG.md`](CHANGELOG.md)
- Building from source, tests & release process: [`CONTRIBUTING.md`](CONTRIBUTING.md)
- Technical architecture & future roadmap: [`ras-runner-plan.md`](ras-runner-plan.md)
