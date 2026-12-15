# Changelog

Notable changes to RAS Parallel Runner are documented here (Keep a Changelog / Semantic Versioning).

## [0.1.0] - 2026-12-15

Initial standalone Windows x64 portable release of RAS Parallel Runner.

### Highlights
- **Project inventory:** Inspect `.prj` plans, linked geometry/flow files, Steady/Unsteady type, and existing `.p##.hdf` status (`Missing`, `Stale`, `Complete`, `Incomplete`).
- **HEC-RAS discovery & TCU preflight:** Auto-detect local `Ras.exe` installations (with manual browse) and check HEC-RAS Terms & Conditions acceptance before headless execution.
- **Parallel execution in isolated working copies:** Run selected plans concurrently across isolated worker slots with editable simultaneous workers, cores per plan, working-copy output folder, and scratch folder.
- **Live monitoring & stop controls:** Per-worker progress and log streaming, graceful **Stop After Current (Drain)**, and immediate **Cancel All** with process-tree cleanup.
- **Post-run HDF verification & reporting:** Verify `.p##.hdf` `Complete Process` status and hydraulic QA metrics, write `run_manifest.json`, retry failed/incomplete plans, and export **CSV** and **Markdown** summaries.
- **Portable Windows packaging:** One-folder `RasParallelRunner.exe` bundle distributed as `RAS-Parallel-Runner-v0.1.0-win64.zip` with a matching `.sha256` checksum.

### Deferred to Future Roadmap
In-place source writes, shared geometry preprocessing deduplication, explicit CPU core pinning, and remote/distributed execution are not included in `0.1.0` (see [`ras-runner-plan.md`](ras-runner-plan.md)).
