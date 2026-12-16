# RAS Parallel Runner

Standalone Windows desktop GUI for running multiple independent HEC-RAS plans concurrently in isolated working copies, with live progress monitoring and post-run HDF QA verification.

**Download:** [Latest Windows x64 Portable Release](https://github.com/HoganV/RAS-Runner/releases/latest)

**Source build: 1.0.0rc1.** The workflow below describes the release candidate. The published 0.1.0 ZIP predates copy-back, shared preprocessing, pinning and batch tools. See the [user guide](docs/user-guide.md), [batch tools](docs/experiments.md) and [Windows validation plan](docs/windows-validation.md).

<details>
<summary>Preview the workflow</summary>

The welcome page shows the Baxter River upper reach (river stations 75654–68774) from the [USACE HEC-RAS 7.0.2 Example Projects](https://www.hec.usace.army.mil/software/hec-ras/download.aspx). The map uses the **Baxter RAS Mapper** example's terrain, centerline, cross sections and bank stations from `Baxter.g02.hdf` and `Terrain.vrt`. The four workflow steps use a synthetic Cedar Creek project with example warnings and a failure.

![Welcome stage — open or drag and drop a HEC-RAS project (.prj)](docs/screenshots/welcome.png)

![Plans stage — review discovered plans, existing HDF result status, and selection](docs/screenshots/plans.png)

![Run setup stage — configure parallel workers, cores per plan, resource budget, and output folder](docs/screenshots/setup.png)

![Monitor stage — track live batch progress, active worker slots, and per-plan elapsed times](docs/screenshots/monitor.png)

![Results stage — inspect post-run QA summary, warning and failure examples, report exports, and run manifest](docs/screenshots/results.png)

</details>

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
- **HEC-RAS (installed separately):** Select an installation that supports plan HDF results. See [Release Validation](#release-validation) for tested versions.
- **HEC-RAS Terms & Conditions (TCU) accepted:** Accept the Terms & Conditions for your selected HEC-RAS version in HEC-RAS itself for the current Windows user by opening that HEC-RAS version once interactively (the app's preflight prompt only checks and re-checks acceptance).
- **Local storage:** Prefer a self-contained model and local NTFS scratch and output paths outside cloud-synced folders. **More options** can import supported parent-relative model inputs into a private copy.

## Quick Workflow

The app opens on a project welcome page and guides you through four stages: **Plans → Run setup → Monitor → Results**.

1. **Open a project:** Browse to a HEC-RAS `.prj` file from the welcome page, drag and drop a `.prj` onto the welcome page or onto `RasParallelRunner.exe`, or launch from PowerShell with `.\RasParallelRunner\RasParallelRunner.exe --project "C:\Models\YourModel\YourModel.prj"` (opens the project for review; never auto-runs).
2. **Choose HEC-RAS & check TCU:** Use the HEC-RAS button in the header to select (or browse to) `Ras.exe` and check/re-check Terms & Conditions (TCU) acceptance.
3. **Plans:** Review discovered plans, flow types, existing `.p##.hdf` status (`No results`, `Outdated`, `Current`, `Incomplete`), and preflight notices. Non-`Current` plans are checked by default (`Current` unchecked); searching or filtering keeps existing checkmarks, and **Table Order (FIFO)** submits all selected plans in sorted table order (including rows hidden by a filter) when you continue to **Run setup**.
4. **Run setup:**
   - Set **Workers** and **Cores per plan** using the live **Resource budget**. **Cores per plan** is requested — 1D HEC-RAS may use fewer (e.g., `2` requested can report `1`).
   - Choose **Working copy** (default) for a fresh sibling output folder. **In-place copy-back** requires separate confirmation for each batch and can replace existing result files.
   - Checkboxes set batch scope; **Skip plans with up-to-date results** (Smart Skip, on by default) skips verified `Current` selections (referencing source HDFs) unless unchecked or overridden by preprocessor flags.
   - Adjust **More options** (workspace/preprocessor) or **Run summary** (**Queue order**, **Advanced settings**; see [Scope & Roadmap](#scope--roadmap)) if needed, then start.
5. **Monitor:** Right-click to promote or cancel a plan, reduce workers, stop after active plans or cancel all. See [remote execution](docs/remote.md) for backend-specific cancellation limits.
6. **Results:** Double-click a plan for hydraulic QA and compute messages. Export **CSV**, **Markdown** or **JSON**. Press `Ctrl+Shift+M` to select unfinished plans from a previous manifest. Working-copy manifests live in the output folder; copy-back manifests live under scratch.

## Scope & Roadmap

- **Local batches:** Drag plans into FIFO order or prioritize long or short runs. Worker slots isolate writable inputs, reuse static geospatial junctions, and can share verified geometry preprocessing for compatible unsteady plans.
- **Run controls:** Live CPU and RAM budget, optional disjoint physical-core affinity, timeout, failed-worker retention, QA thresholds and SHA-256 reporting.
- **Batch tools:** Open the top-right menu for a [multi-project queue, core-count benchmarks and seeded parameter sweeps](docs/experiments.md). These use distinct working copies.
- **Remote adapters:** Select a [Docker, Slurm or Windows PsExec profile](docs/remote.md) under **More options**. These optional backends require separately configured infrastructure and return the final HDF for local QA.

## Release Validation

The following real-solver results are for **0.1.0**. The candidate requires a new [Windows acceptance run](docs/windows-validation.md), packaged smoke test and live backend checks.

- **Validated environment:** Windows x64 with **HEC-RAS 7.0**.
- **Release testing:** **7 unsteady plans** completed and verified current on official HEC-RAS sample models — `JunctionHydraulics` (`p01`–`p04`) and `Muncie` (`p01`, `p03`, `p04`) — at **2 workers × 2 requested cores/plan**, with **no compute errors** (as expected for 1D unsteady plans, HEC-RAS may use fewer than the requested cores — e.g., reporting `1` core when `2` are requested).
- **Observed OpenMP warning:** Under the default **Disable OMP Affinity** (`disable_omp`) mode, HEC-RAS 7.0 emitted `OMP: Warning #182: OMP_PLACES: ignored because KMP_AFFINITY has been defined`. This warning is still reported in compute logs/QA for review; **HEC-RAS Default Affinity** is available in **Advanced settings** if preferred.
- Other HEC-RAS versions, steady plans, and custom models have not been validated to the same level; test on a backup copy before production use.

## QA Interpretation & Limits

HEC-RAS can exit with code `0` even when a simulation diverges or fails to finish. RAS Parallel Runner therefore inspects each output `.p##.hdf` after execution:

- **Completed (`OK`):** `.p##.hdf` is readable, compute messages confirm `Complete Process`, and extracted metrics are within warning thresholds.
- **Completed (Warn):** `Complete Process` is verified, with one or more warnings (default thresholds: absolute volume error `> 1.0%`, max WSEL error `> 0.10 ft` US / `> 0.03 m` Metric, or `WARNING` compute messages).
- **Failed:** `.p##.hdf` is missing/unreadable, `Complete Process` is absent, or the run crashed/timed out.
- **Cancelled / Skipped:** Stopped by user request, or skipped when **Skip plans with up-to-date results** (Smart Skip) verifies a selected plan's existing source `.p##.hdf` is `Current`; Smart Skip references the verified source HDF in results and `run_manifest.json` rather than copying it into the output folder.

**Limits:**
- **Input isolation:** Preflight rejects unsupported external references, absolute model paths, symlinks and existing NTFS junctions. The opt-in importer supports selected DSS and GIS inputs, not arbitrary directories.
- **DSS handling:** Local workers use private `.dss` copies. Declared unique plan exports can be published directly; shared, protected or ambiguous exports go into `_dss_outputs/p##/`. No DSS records are merged.
- **Automated QA is screening only:** QA is not an engineering sign-off and does not validate calibration, boundary conditions, geometry/mesh quality, local instabilities, or regulatory compliance. Unsteady metrics (volume error, max WSEL error) may appear as `--` for steady plans or depending on HEC-RAS version/HDF output structure. Always review results and full logs in HEC-RAS and RASMapper.

## Troubleshooting

- **App fails to start:** Confirm the entire ZIP was extracted to a local folder and `RasParallelRunner.exe` remains beside its extracted DLLs/folders. If Windows SmartScreen prompts on an unsigned portable binary, verify the `.sha256` checksum from GitHub Releases before running.
- **HEC-RAS not found or headless run hangs:** Browse directly to `Ras.exe` and open that HEC-RAS version once interactively to ensure its Terms & Conditions are accepted.
- **Preflight rejections, file locks, or long-path errors:** Point output to a fresh (missing or empty) folder, ensure the source project is self-contained without symlinks/junctions or external/absolute paths, use short local NTFS paths outside OneDrive/SharePoint/Dropbox/Google Drive (e.g., `C:\Temp\RPR`), and close the project in HEC-RAS/RASMapper before running.
- **High RAM usage or slow staging:** Reduce workers or cores per plan. Real-time antivirus scanning on the scratch folder can also slow staging and HDF writes. On non-NTFS drives where directory junctions are unavailable, staging falls back to copying and uses more disk space.
- **Inspecting failures:** Review the plan's compute log/QA details in the app. When **Keep failed worker folders** (under **More options**) is enabled, failed worker slots are retained under that run's unique scratch directory (`<scratch>\<project>_run_<id>\_failed_workers\`).

## More Information

- Release notes: [`CHANGELOG.md`](CHANGELOG.md)
- Building from source, tests & release process: [`CONTRIBUTING.md`](CONTRIBUTING.md)
- Technical architecture & future roadmap: [`ras-runner-plan.md`](ras-runner-plan.md)
