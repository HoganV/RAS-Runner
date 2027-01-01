# Changelog

Notable changes to RAS Parallel Runner are documented here (Keep a Changelog / Semantic Versioning).

## [Unreleased]

## [0.1.6] - Pending release

If you use the v0.1.5 launcher, keep your EXE and shortcuts. The [in-app update](docs/user-guide.md#updates-and-rollback) includes the cleanup script.

### Added

- Packaged launches leave a standalone PowerShell cleanup script in Local AppData. **⋯ → Application → Uninstall instructions…** shows how to [preview and remove cached builds, installed updates and logs](docs/user-guide.md#uninstalling-runner). Clearing saved settings is optional. Projects, outputs and scratch are preserved.
- **Resume unfinished** prepares failed and cancelled plans from Results in a fresh working copy.
- [Recovery manager](docs/user-guide.md#recovery-manager) finds unfinished runs, retained workers and pending copy-backs. Inspect sizes, copy files to a separate folder or resume a matching manifest.
- Run manifests and QA exports include the Runner version and WSEL units. Experiment reports also record the Runner version.

### Fixed

- Single-plan runs and retries temporarily disable Smart Skip without changing the saved preference.
- **Open in HEC-RAS** requires verified results. Failed batches can no longer open stale output.
- Results warns when saving the final manifest fails. **Retry saving** restores exports without recomputing plans.
- Locked files no longer hide partially removed runtimes from cleanup. Updates refresh known cleanup scripts and preserve user edits.

## [0.1.5] - 2026-12-18

**Upgrading from v0.1.4 or earlier?** Download `RasParallelRunner.exe` once and point your shortcuts to it. This is the first launcher that can install future stable releases without replacing the EXE. See [updates and rollback](docs/user-guide.md#updates-and-rollback).

### Added

- Runner checks for stable releases in the background and shows **Update available** beside the HEC-RAS selector. Downloads start only when requested. **⋯ → Application** includes a manual check and an option to disable startup checks.
- Updates are verified and saved in Local AppData. Choose **Restart now** or **Later**. The same EXE opens the updated app offline, repairs missing files and supports one-launch rollback with `--bundled`.
- On managed PCs, Runner uses Windows certificate and proxy settings first. **Choose ZIP…** accepts an IT-supplied copy of the update after checking it against GitHub's release metadata.

### Changed

- The startup window now stays visible during cache checks, unpacking, verification and application startup until the main window appears.

### Fixed

- Windows builds now bundle Python's matching OpenSSL libraries so another program's DLLs on the build machine cannot break the HTTPS fallback.
- **Pause all** and **Resume all** now check the native solver state and retry missed clicks. Monitor shows manual HEC-RAS pauses, and **Resume all** leaves them in place.
- Post-processing and floodplain mapping now show their own progress or a moving bar when HEC-RAS has no current reading, clearing the simulation's 99% and ETA.

## [0.1.4] - 2026-12-18

### Fixed

- Clicking empty space or labels no longer outlines the entire worker strip or other scrollable panels. The focus outline still appears when you Tab to a panel.
- Preflight now accepts modified project terrains that link directly to a base HDF in the same folder. Workers retain the edits, and Smart Skip checks both files and their raster dependencies. Repeated Mapper layers no longer duplicate terrain scan errors.

## [0.1.3]

### Changed

- Windows x64 downloads now consist of one `RasParallelRunner.exe` that runs offline without administrator rights. Release notes carry the download's SHA-256, and Windows CI prints it and smoke-tests the launcher.
- A preparing splash appears during first launch of each build while the launcher verifies and extracts the embedded runtime. Later launches reuse the per-user cache, even if the EXE was moved or renamed, and repair incomplete caches. The app retains the current and previous builds and protects runtimes in use.
- Existing run preferences, theme, recent projects, scratch and recovery data stay in place. Unversioned preferences are upgraded on the next normal save.

### Added

- **⋯ → Application** adds About, cache management, and shortcuts to app data, logs and bundled offline guides.

## [0.1.2] - 2026-12-17

This stable release includes the light and dark themes, result verification, Smart Skip and batch fixes documented under 0.1.2rc1 below.

### Added

- Windows CI now tests the production worker and RAS Commander with a simulated solver, including parallel runs, progress, cancellation, timeouts, invalid results and recovery from locked outputs. All pull requests and version branches receive the packaged EXE smoke check.

### Fixed

- In-place copy-back now detects Windows locks that permit writing but prevent file replacement. It checks for project-specific HEC-RAS and RAS Mapper use before computation and again before publishing each plan. Blocked launches offer **Retry**, **Use Working Copy**, or **Cancel**.
- Run manifests and experiment reports now retry brief Windows access denials during replacement. Persistent failures leave the previous file intact and are still reported.
- Volume and WSEL errors now use six decimal places in QA, experiment details, and Markdown reports. Values below the display precision appear as zero. Warning checks use full precision.

## [0.1.2rc1] - 2026-12-16

### Added

- Switch between light and dark mode from the header or application menu. The runner remembers your choice across launches.

### Fixed

- The results banner now distinguishes skipped plans from completed plans, including when every plan was skipped.
- Existing and newly computed HDFs are rejected if the embedded plan filename or compute header identifies another plan. QA reads signed and scientific-notation volume errors and flags malformed values.
- Smart Skip checks prior-water-surface inputs, keeps skipped warnings visible in Issues and QA reports, and budgets disk space for the remaining work. An all-current batch writes only its manifest.
- Workers retain required prior solutions and restart inputs. Local runs collect timestamped restart outputs and publish HEC-RAS 7 embedded geometry tables with their matching run geometry, preserving authored layer associations.
- Plan cancellation and promotion work during startup. Open QA dialogs refresh when a plan finishes, and filtered logs drop expired entries.
- Missing projects fail their own queue rows. Cancelling during cleanup preserves verified trials, and forced Docker and Slurm preprocessing keeps the authored geometry HDF.

## [0.1.1] - 2026-12-16

This stable release includes the features and fixes documented under 1.0.0rc1 and 1.0.0rc2 below.

### Added

- **Pause all** holds the local queue and requests a pause from supported HEC-RAS 7.0 solvers. **Resume all** releases the queue and resumes solvers paused by the Runner.
- Switch between the plans shown in the table from **QA & Compute Details** while keeping the current tab open.

### Fixed

- Log worker and plan filters now list choices in ascending alphanumeric order, with **All** first.
- Selecting a worker card in **Monitor** now filters both the plan table and the run log to that worker.
- Saving RAS Mapper results or view settings no longer marks verified plans **Outdated** when the saved terrain links still match. Hover over **Outdated** to see what triggered the check. [#7](https://github.com/HoganV/RAS-Runner/issues/7)

## [1.0.0rc2] - 2026-12-16

### Fixed

- Fixed cramped tables in the multi-project queue, core-count benchmark, and Monte Carlo sweep. Separate **Setup** and **Progress and results** tabs give the tables more space, and starting a run opens **Progress and results** automatically.
- Fixed **QA & Compute Details** at smaller window heights, where **Summary** hid workspace buttons and metrics and **Full Details** cropped tables and the log.
- Fixed preflight treating valid observed time-series labels in unselected flow files as paths, blocking both **Working copy** and **In-place copy-back** before workers started. Actual DSS files still follow input protection and output routing rules.

## [1.0.0rc1] - 2026-12-16

See the [user guide](docs/user-guide.md) for detailed workflows and options.

- Added saved-version HEC-RAS auto-selection from project/plan `Program Version=` records, falling back to the preferred or newest stable installation with manual header override.
- Added persisted **Recent projects** (paths only, shared between Welcome and the project picker, with **Clear list**) and **Open in HEC-RAS** on **Results** for local projects.
- Added live worker progress from authentic computed `.bco` steps and PID-scoped read-only native solver telemetry, alongside finished-plan batch progress and approximate ETA.
- Added shared geometry preprocessing for compatible unsteady plans (legacy `.g##.hdf` + `.c##` and HEC-RAS 7.0 embedded cross-section tables + `.x##`), reusable worker slots, and disjoint physical-core pinning.
- Geometry preprocessing feedback: the batch bar, worker bars and active plan rows animate when no reliable stage percentage is available. Plans waiting on shared geometry take no worker slots and do not advance the finished-plan count.
- Added confirmed in-place result publication with `_pending_copyback` recovery copies, private input snapshots, protected DSS routing, and opt-in external input imports.
- Added FIFO drag ordering, live promotion and cancellation, worker reduction, per-unit preferences, full QA diagnostics, and JSON snapshot export.
- Added multi-project queues, core benchmarks, seeded parameter sweeps, and optional Docker, Slurm, and PsExec profiles.
- Updated QA to display extra decimal places for plan-level WSEL error, a separately labeled 2D cell max WSEL error in **Full Details**, and informational-only handling of exact Intel OpenMP `#182` for freshly computed local affinity overrides while keeping raw logs intact.
- Hardened local staging and cleanup with NTFS identity checks, static `Terrain` junctions (copy fallback), one working-copy terrain per run or trial, bounded file-lock retries, and retained failure/recovery directories.
- Replaced the welcome illustration with the USACE Baxter River example geometry, added local core and RAM counts beside the project picker, and improved input freshness, cancellation races, reload handling, and process-tree supervision.
- Added optional guarded Windows acceptance scenarios.

## [0.1.0] - 2026-12-15

Initial standalone Windows x64 portable release of RAS Parallel Runner.

### Highlights
- **Welcome page & staged workflow (`Plans → Run setup → Monitor → Results`):** Open `.prj` projects via file picker, drag-and-drop onto the welcome page or `RasParallelRunner.exe`, or optional `--project "path"` CLI launch (opens without auto-running).
- **Header HEC-RAS selector & TCU check:** Choose an auto-detected or manually browsed `Ras.exe` and check/re-check HEC-RAS Terms & Conditions acceptance from the header before headless execution.
- **Plan inventory & selection:** Inspect `.prj` plans, linked geometry/flow files, Steady/Unsteady type, existing `.p##.hdf` status (`No results`, `Outdated`, `Current`, `Incomplete`), and preflight notices, with non-`Current` plans selected by default.
- **Run setup & isolated parallel execution:** Configure **Workers**, requested **Cores per plan**, live **Resource budget**, an immediately visible fresh **Output folder** (sibling suggested by default; any disjoint fresh local folder allowed), **Skip plans with up-to-date results** (Smart Skip referencing verified source HDFs), **Queue order**, **More options** (workspace & preprocessor controls), and **Advanced settings** (QA thresholds, **CPU affinity**, per-plan timeout, optional SHA-256 checksums).
- **Live monitoring & stop controls:** Follow per-worker progress with an optional log view, graceful stop-after-current (drain), and immediate cancel with process-tree cleanup.
- **Results, HDF QA verification & export:** Verify confirmed `.p##.hdf` `Complete Process` status and hydraulic QA metrics, double-click rows for detailed QA/compute messages, open the output folder (`run_manifest.json`), export **CSV** and **Markdown** reports, and retry failed/incomplete plans.
- **Portable Windows packaging:** One-folder `RasParallelRunner.exe` bundle distributed as `RAS-Parallel-Runner-v0.1.0-win64.zip` with a matching `.sha256` checksum.
