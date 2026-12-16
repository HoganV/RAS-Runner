# Changelog

Notable changes to RAS Parallel Runner are documented here (Keep a Changelog / Semantic Versioning).

## [1.0.0rc1] - Unreleased

- Added confirmed in-place result publication with recovery copies, private input snapshots, protected DSS routing and opt-in external input imports.
- Added shared geometry preprocessing for eligible unsteady plans, reusable worker slots and disjoint physical-core pinning.
- Added FIFO drag ordering, live promotion and cancellation, worker reduction, per-unit preferences, full QA diagnostics and JSON snapshot export.
- Added multi-project queues, core benchmarks, seeded parameter sweeps and optional Docker, Slurm and PsExec profiles.
- Replaced the welcome illustration with the USACE Baxter River example geometry, and added local core and RAM counts beside the project picker.
- Improved input freshness detection, HDF failure classification, cancellation races, failed reload handling, and local process-tree supervision.
- Added guarded Windows acceptance scenarios. Real Windows solver, portable executable and live remote acceptance are pending.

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

### Deferred to Future Roadmap
In-place source writes, shared geometry preprocessing deduplication, explicit CPU core pinning, and remote/distributed execution are not included in `0.1.0` (see [`ras-runner-plan.md`](ras-runner-plan.md)).
