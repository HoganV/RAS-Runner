# RAS Parallel Runner — user guide

## First batch

1. Open the installed HEC-RAS version once and accept its terms. In the runner,
   choose **HEC-RAS** in the header, select that installation and check its status.
2. Open or drop a `.prj` file. Review the project notices, geometry, flow type,
   configured core count and existing results. Select **independent** plans:
   a queue priority does not make one plan wait for another plan's output.
3. Check the desired plans. Filtering hides rows without changing checkmarks.
   Drag rows to set FIFO order, click a column to sort, or right-click a row
   and choose **Run Only This Plan** to review a single forced rerun in setup.
4. Continue to **Run setup**. Start with a small batch and **Working copy**.
   Choose workers, requested cores per plan and a fresh local output folder.
   Use **More options** for scratch, RAM, preprocessing, imports and remote execution.
5. Click **Run selected**. Watch the worker cards and table. Click **Run log**
   for searchable messages. A process exit alone does not establish completion.

## Resource budget

Start with `workers × cores per plan ≤ physical cores − 1`. For many independent
plans, try more workers with fewer cores per plan. The solver may use fewer than
requested, especially in 1D. These are starting points for 2D models:

| Machine | Under 25k cells | 25k–150k cells | Over 150k cells |
| --- | --- | --- | --- |
| 8 physical cores / 32 GB | 3–4 × 2 | 2 × 4 | 1–2 × 4–6 |
| 16 physical cores / 64 GB | 6–7 × 2 | 4 × 4 | 2 × 6–8 |
| 32 physical cores / 128 GB | 12–15 × 2 | 7–8 × 4 | 4 × 8 |

Adjust RAM per worker to an observed peak. Amber indicates logical-core use or
tight memory; red requires confirmation. Prefer short local NTFS paths outside
OneDrive or SharePoint. The default scratch location is
`%LOCALAPPDATA%\RasParallelRunner\scratch`. A failed junction probe means extra
copies and disk space. If scans dominate staging, discuss a narrowly scoped
temporary scratch-folder exclusion with your administrator.

**Advanced settings** controls QA thresholds, per-plan timeouts, checksums and
CPU affinity. OS-balanced scheduling disables OpenMP pinning. Disjoint pinning
assigns each worker a separate set of physical cores, preferring performance
cores and excluding SMT siblings. It requires a supported, verifiable topology
and sufficient cores. HEC-RAS Default delegates affinity to the solver.

## Inputs, preprocessing and results

- **Smart Skip** rechecks existing source HDF completion and audited inputs.
  The terrain check includes HEC Terrain tiles, relative VRT raster sources,
  and companion files such as world files and masks. Changes to a `.rasmap`
  with terrain layers can also mark results outdated. Resolve missing or unsafe
  terrain references before launching, including nested VRT sources.
  Skipped records refer to the source HDF. Clear or force preprocessing bypasses
  Smart Skip. Reload the project after editing its file references.
- **Reuse shared geometry** runs one separate preprocessing pass for compatible
  unsteady plans sharing missing, stale or explicitly rebuilt geometry products.
  Verified `.g##.hdf` and `.c##` files seed private workers. Unsupported or failed
  preprocessing falls back to independent runs with diagnostics in the log.
- **Import supported parent-relative inputs** copies supported DSS, terrain,
  raster and GIS files and rewrites only the staged references. Move unsupported
  assets into the project and update their references in HEC-RAS. Absolute paths,
  linked folders and external output paths are blocked.
- **Working copy** writes into a fresh folder separate from both source and
  scratch. The original model is preserved. The run manifest is in that folder.
- **In-place copy-back** runs from a private snapshot and requires confirmation
  each time. Close RAS Mapper first. Verified outputs can replace existing
  selected plan results, restart and auxiliary files, and missing or outdated
  geometry products. The `.prj`, plan, flow and geometry text files stay intact.
  The manifest is under the unique scratch run directory; see **Run log**.
- Local DSS inputs stay private. Unique declared DSS exports go to their
  model-relative paths. Look under `_dss_outputs/p##/` for shared or ambiguous
  exports. They are kept separate rather than merged.
- Files are replaced individually, with the final plan HDF last. If publication
  fails, earlier auxiliary files may have been published. Check the log for
  `_pending_copyback` and the retained worker, close open files, and compare
  outputs before recovering them. Do not delete scratch while investigating.

## Monitor, inspect and retry

Right-click to promote or cancel one plan. **Reduce workers** lets excess slots
retire when their current jobs finish. **Stop after current** drains active
plans. **Cancel all now** terminates local worker trees. An already-started
publication finishes. Closing the window during execution requires a choice.

Double-click a result and open **Full Details** for compute messages, runtime
breakdown and available hydraulic diagnostics. Default warning limits are
1% absolute volume error and 0.10 ft / 0.03 m WSEL error. A warning needs review;
missing metrics are shown as unavailable. Failure diagnostics may include a
retained worker under `_failed_workers`. Right-click the plan to open that folder.

Export a CSV, Markdown QA report or JSON snapshot from **Results**. To resume,
open the same project, press **Ctrl+Shift+M**, select its manifest and review
the incomplete or failed plan selection. Retries default to a fresh working copy.
Desktop preferences remember resource choices and unit-specific thresholds.
Copy-back consent, remote profiles and external imports are never restored.

See [Batch tools](experiments.md) for queues, benchmarks and reproducible
parameter sweeps, and [Remote execution](remote.md) for profile examples,
requirements, artifact retrieval and backend-specific cancellation limits.
