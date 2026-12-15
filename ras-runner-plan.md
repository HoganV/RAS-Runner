# RAS Parallel Runner — Full Project Plan & Technical Architecture

**Document Version:** 1.0  
**Date:** December 15, 2026  
**Target Platform:** Windows 10 / 11 (64-bit)  
**Target HEC-RAS Versions:** HEC-RAS 6.0 – 7.0+ (with best-effort 5.x compatibility via `ras-commander`)  
**Core Engine:** Python 3.11+ · PySide6 (Qt 6) · `ras-commander` (>= 0.125) · `psutil` · `h5py`

---

## 1. Executive Summary

### 1.1 Problem Statement
HEC-RAS 6.x and 7.0 do not natively support concurrent execution of multiple independent plans. While HEC-RAS 7.0 expanded `Run → Run Multiple Plans` with core-count benchmarking (*Explore 2D Computation Cores*) and P-core CPU affinity controls, multi-plan batch runs still execute **serially**. For modern flood studies involving dozens of AEP events, calibration trials, breach scenarios, or climate/land-use alternatives, serial execution severely underutilizes modern 12–64+ core workstations because individual HEC-RAS 2D models typically hit diminishing returns at 2–8 solver cores.

Running multiple `Ras.exe -c` processes directly against the same project directory fails due to shared file locks and state corruption (`.prj` current-plan pointer, shared `.g##.hdf` / `.c##` preprocessor caches, temporary `.b##` / `.x##` / `.o##` files, and DSS file contention).

### 1.2 Product Vision
**RAS Parallel Runner** is a lightweight, standalone Windows desktop GUI that lets hydraulic engineers:
1. Open any HEC-RAS `.prj` file and inspect all plans, geometries, flows, and existing result status.
2. Select which plans to execute (individually, by filter, stale-only, or failed-only).
3. Configure **Simultaneous Plans (`max_workers`)** and **Cores per Plan (`num_cores`)** with live CPU and RAM budget guardrails.
4. Execute plans concurrently in fast, isolated worker workspaces with live progress, stage tracking, cancellation, and post-run hydraulic QA verification.
5. Consolidate verified results safely back into a working copy (or explicitly opted-in source project) with a full reproducible run manifest.

### 1.3 Scope Boundaries

| Phase | In Scope | Out of Scope |
|---|---|---|
| **v1.0 (MVP + Production Local)** | Single-project local parallel execution; PySide6 desktop GUI; NTFS-junction workspace staging; dynamic worker-slot queue; `.p##` core patching; live progress & logs; HDF completion + WSEL/volume QA; safe copy-back; clean cancellation; retry failed; CSV/JSON manifest export. | Multi-machine / LAN / cloud dispatch; geometry or hydrograph editing; RASMapper rendering; COM/Win32 GUI automation of HEC-RAS menus. |
| **v2.0 (Planned Expansion)** | Multi-project batch queue; automated core-count benchmark wizard; remote worker dispatch (PsExec / Docker / Slurm via `ras-commander`); Monte Carlo parameter sweep templates. | Replacing HEC-RAS or RASMapper as a model-building environment. |

### 1.4 Core Engineering Principles
1. **Preserve Source Models by Default:** Never mutate the user's original project folder unless the user explicitly selects *In-Place Copy-Back* mode.
2. **Never Trust Exit Code `0`:** HEC-RAS frequently exits with code `0` on unstable or crashed runs. Every plan is verified by inspecting its output `.p##.hdf` compute messages (`Complete Process`) and extracting hydraulic QA metrics.
3. **Zero-Copy Large Assets:** Never duplicate multi-gigabyte `Terrain/`, `LandCover/`, or `Infiltration/` directories across workers when NTFS directory junctions can stage a worker in under one second.
4. **Dynamic Scheduling Over Static Assignment:** Feed a shared queue into reusable worker slots so fast plans never leave cores sitting idle behind a single slow plan.
5. **No Orphaned Solver Processes:** Every launched `Ras.exe` tree is tracked and killed cleanly on cancel, timeout, or app exit.

---

## 2. System Architecture & Technology Stack

### 2.1 Technology Stack Selection

| Layer | Selected Choice | Rationale |
|---|---|---|
| **Desktop GUI** | **PySide6 (Qt 6)** | Native Windows look and feel; mature `QTableView`/Model-View architecture for live plan grids; clean worker-to-UI thread signaling (`Signal`/`Slot`); LGPL-friendly; packages cleanly with PyInstaller/Nuitka. *(Tkinter lacks rich table/progress ergonomics; a local web UI adds browser/port friction for desktop engineers.)* |
| **HEC-RAS Automation** | **`ras-commander` (>= 0.125)** | Proven project/plan parsing (`init_ras_project`, `RasPrj`, `plan_df`), `.p##` core-count modification (`RasPlan.set_num_cores`), headless CLI execution (`RasCmdr.compute_plan` with `stream_callback`, `dialog_watchdog`, `disable_omp_affinity`, `max_runtime`, `verify`), TCU preflight (`RasTcu`), process cancellation (`RasCmdr.cancel_plan`), and HDF QA (`HdfResultsPlan`). |
| **System Telemetry** | **`psutil`** | Cross-version physical/logical CPU count, available RAM, disk free space, per-process CPU affinity masks, and process-tree inspection. |
| **HDF Inspection** | **`h5py` + `HdfResultsPlan`** | Fast read-only inspection of `.p##.hdf` compute messages, runtime, volume accounting, and max WSEL errors without loading heavy spatial grids. |
| **Config & Persistence** | **JSON (`dataclasses`)** | Human-readable user preferences, recent projects, run manifests, and resume/retry state—zero database setup overhead. |
| **Packaging** | **PyInstaller (one-folder) + Inno Setup / ZIP** | Fast startup, predictable DLL bundling for `h5py`/Qt, easy internal distribution without requiring users to configure Python. |

### 2.2 High-Level Component Diagram

```text
+------------------------------------------------------------------------------+
|                              PySide6 Desktop UI                              |
|  +-----------------------+  +----------------------+  +-------------------+  |
|  | Project & Engine Bar  |  | Plan Selection Grid  |  | Resource & Run    |  |
|  | (.prj, Ras.exe, TCU)  |  | (QAbstractTableModel)|  | Controls + Gauges |  |
|  +-----------+-----------+  +----------+-----------+  +---------+---------+  |
|  +------------------------------------------------------------------------+  |
|  | Live Worker Cards  |  Filterable Log Console  |  Post-Run QA Summary   |  |
|  +------------------------------------+-----------------------------------+  |
+---------------------------------------|--------------------------------------+
                                        | Qt Signals / Commands (Thread-Safe)
+---------------------------------------v--------------------------------------+
|                          Application Controller                              |
|  - Holds active ProjectSnapshot, BatchConfig, and RunSession state           |
|  - Translates UI actions into Scheduler commands & updates Qt TableModel     |
+---------------------------------------+--------------------------------------+
                                        |
+---------------------------------------v--------------------------------------+
|                         Batch Scheduler & Worker Pool                        |
|  +------------------------+     +-----------------------------------------+  |
|  | Phase-0 GeomPre Dedup  |---->| Dynamic Priority Queue (FIFO / LPT)     |  |
|  +------------------------+     +----+---------------+---------------+----+  |
|                                      |               |               |       |
|                                 +----v----+     +----v----+     +----v----+  |
|                                 | Slot 1  |     | Slot 2  | ... | Slot N  |  |
|                                 +----+----+     +----+----+     +----+----+  |
+--------------------------------------|---------------|---------------|-------+
                                       |               |               |
       +-------------------------------v---------------v---------------v---+
       |                          Core Engine Services                     |
       |  +------------------+  +------------------+  +-----------------+  |
       |  | WorkspaceManager |  | PlanRunner       |  | HdfQaInspector  |  |
       |  | - NTFS Junctions |  | - RasCmdr wrapper|  | - Complete check|  |
       |  | - Plan file copy |  | - Core patching  |  | - WSEL/Vol err  |  |
       |  | - Atomic copyback|  | - Affinity / Job |  | - Runtime parse |  |
       |  | - Disk preflight |  | - .bco poll/logs |  | - QA status     |  |
       |  +------------------+  +------------------+  +-----------------+  |
       |  +------------------+  +------------------+  +-----------------+  |
       |  | HardwareDetector |  | RasDiscovery/TCU |  | ManifestWriter  |  |
       |  +------------------+  +------------------+  +-----------------+  |
       +-------------------------------------------------------------------+
```

### 2.3 Threading & Concurrency Model
- **UI Thread (Qt Main Thread):** Exclusively owns all widgets and `QAbstractTableModel` mutations. Never performs file copies, HDF reads on large files, or subprocess waits.
- **Background Project Loader (`QThread` / `QRunnable`):** Runs `init_ras_project()` and staleness checks asynchronously when opening a `.prj` so the GUI never freezes on large projects.
- **Scheduler Coordinator Thread (1 daemon thread per active batch):** Runs preflight checks, executes Phase-0 geometry preprocessing (if enabled), spawns `max_workers` slot threads, dispatches plans from the thread-safe queue, handles graceful/hard cancellation, and writes the final `run_manifest.json`.
- **Worker Slot Threads (`N = max_workers`):** Each worker thread exclusively owns one isolated worker folder (`Worker_01` .. `Worker_N`), one isolated `RasPrj` object (never mutating the global `ras` singleton concurrently), and one active `Ras.exe` subprocess at a time.
- **Progress Poller Thread (or per-worker timer):** Polls active workers' `.bco##` / log outputs at a 1–2 second cadence and emits lightweight throttled `PlanProgressEvent` signals to the UI (max ~2 Hz per worker to prevent Qt event-queue saturation).
- **Consolidation Lock (`threading.Lock`):** Serializes artifact copy-back into the destination directory so two workers finishing simultaneously never collide on shared files (e.g., `.g##.hdf` or `.dss`).

### 2.4 Proposed Repository Structure

```text
ras-parallel-runner/
├── pyproject.toml
├── README.md
├── src/
│   └── ras_parallel_runner/
│       ├── __init__.py
│       ├── app.py                     # QApplication bootstrap, exception hook, splash/icon
│       ├── models/
│       │   ├── config.py              # AppSettings, BatchConfig, OutputMode, QueueOrder
│       │   ├── plan.py                # PlanDescriptor, PlanState, PlanJob, PlanQaMetrics
│       │   └── events.py              # Typed progress, log, worker, and batch events
│       ├── engine/
│       │   ├── hardware.py            # CPU topology (physical/P/E cores), RAM, disk checks
│       │   ├── ras_discovery.py       # Locate installed Ras.exe versions + RasTcu preflight
│       │   ├── project_loader.py      # Safe RasPrj loading, staleness check, external path audit
│       │   ├── workspace.py           # Worker staging, NTFS junctions, atomic copy-back, cleanup
│       │   ├── geom_dedup.py          # Phase-0 shared geometry preprocessing orchestrator
│       │   ├── progress_parser.py     # Stream callback + .bco## stage/% complete/ETA parser
│       │   ├── runner.py              # Isolated RasCmdr.compute_plan wrapper, affinity, kill tree
│       │   ├── hdf_qa.py              # Post-run HDF verification & hydraulic diagnostics
│       │   ├── scheduler.py           # Dynamic queue + reusable worker-slot pool
│       │   └── manifest.py            # JSON manifest, CSV/MD summary export, resume state
│       └── ui/
│           ├── main_window.py         # Main layout, toolbar, menus, close-while-running guard
│           ├── plan_table_model.py    # QAbstractTableModel + sorting/filtering proxy
│           ├── resource_panel.py      # Workers/Cores controls, CPU/RAM budget bars, options
│           ├── worker_strip.py        # Live per-worker status cards (slot, plan, stage, elapsed)
│           ├── log_console.py         # Per-plan/per-worker filterable ring-buffer log viewer
│           ├── qa_dialog.py           # Detailed compute messages & QA inspector per plan
│           └── tcu_dialog.py          # Guided HEC-RAS TCU preflight resolution dialog
├── tests/
│   ├── unit/
│   │   ├── test_workspace_junctions.py
│   │   ├── test_scheduler_queue.py
│   │   ├── test_progress_parser.py
│   │   ├── test_hardware_budget.py
│   │   └── test_hdf_qa.py
│   └── integration/
│       └── test_parallel_real_ras.py  # Skipped unless HEC-RAS installed + opt-in marker
└── packaging/
    ├── ras_parallel_runner.spec       # PyInstaller build specification
    └── build_windows.ps1              # Reproducible Windows build script
```

---

## 3. Core Subsystems — Detailed Technical Design

### 3.1 Project Discovery & Plan Inventory (`engine/project_loader.py`)

When the user selects a `.prj` file:
1. **Isolated `RasPrj` Initialization:** Instantiate a fresh `RasPrj()` and call `init_ras_project(project_dir, ras_version, ras_object=prj_obj)` so multiple loads never bleed state into `ras_commander`'s global singleton.
2. **Plan Table Extraction:** Read `prj_obj.plan_df` and enrich each plan row with:
   - `plan_number` (e.g., `"01"`), `plan_title`, `short_id`
   - Linked geometry (`g##`), flow (`u##` or `f##`), and flow type (`Unsteady` vs `Steady` via `RasPlan.is_plan_steady_state()`)
   - Configured plan core count (parsed from `.p##` — highlighting `"All Available"` in the UI)
   - Existing `.p##.hdf` status:
     - **Missing** (no HDF)
     - **Stale** (`.p##`, `.g##`, or `.u##`/`.f##` mtime > `.p##.hdf` mtime)
     - **Complete** (HDF exists, newer than inputs, and compute messages contain `Complete Process`)
     - **Incomplete / Failed** (HDF exists but missing `Complete Process`)
   - Prior runtime (from `HdfResultsPlan.get_runtime_data()` if HDF exists) — used to estimate batch duration and optionally sort longest-first.
3. **Project Health & Path Audit (Preflight):**
   - Check whether the project resides inside a cloud-synced directory (`OneDrive`, `SharePoint`, `Dropbox`, `Google Drive`) and show a prominent warning (recommending a local scratch/output folder to avoid file-locking crashes).
   - Scan `.rasmap`, `.u##`, and `.p##` for missing linked files or **external relative paths** (e.g., `..\Terrain\dem.hdf`, `..\..\DSS\inflow.dss`) and absolute paths so `WorkspaceManager` knows how to handle them.
   - Check if any target `.p##.hdf` is currently write-locked (e.g., open in RASMapper) before starting an in-place run.

### 3.2 Hardware Detection, Core Budgeting & CPU Affinity (`engine/hardware.py`)

#### Hardware Discovery
- Query `psutil.cpu_count(logical=False)` (physical cores) and `psutil.cpu_count(logical=True)` (logical processors).
- Query `psutil.virtual_memory()` for total and currently available RAM.
- On Windows 11 with hybrid Intel CPUs (12th–15th gen+), query Windows `GetSystemCpuSetInformation` via `ctypes` (with graceful fallback to physical core count) to detect **Performance Cores (P-cores)** vs **Efficiency Cores (E-cores)**, because HEC-RAS 7.0 defaults to P-core affinity.

#### Core & RAM Budget Formula
```text
total_solver_cores = max_workers * num_cores
recommended_core_cap = max(1, usable_physical_cores - 1)   # reserve 1 core for OS + GUI
estimated_ram_gb = max_workers * ram_per_worker_gb         # default heuristic: 2.5–4 GB (adjustable)
```
- **Green:** `total_solver_cores <= usable_physical_cores` and `estimated_ram_gb <= 0.80 * available_ram_gb`
- **Amber Warning:** `total_solver_cores <= logical_cores` or RAM between 80–95% (hyper-threading / tight RAM)
- **Red Warning:** Oversubscribed cores (`> logical_cores`) or RAM (`> 95%`), requiring explicit confirmation before launching.

#### Preventing HEC-RAS 7.0 Affinity Collisions
HEC-RAS 7.0 introduced `Restricted` and `Pinned` CPU affinity modes. If 4 independent `Ras.exe` processes each pin themselves to P-cores `[0, 1, 2, 3]`, all 4 simulations fight over the exact same 4 cores while P-cores `[4..15]` sit idle.

Two configurable strategies (selectable in Advanced Settings):
1. **Default (`OS-Balanced + No OMP Pinning`):** Pass `disable_omp_affinity=True` to `RasCmdr.compute_plan()` (sets `OMP_PROC_BIND=false` / disables solver self-pinning) and let Windows schedule threads across all physical cores, OR
2. **Disjoint Slot Pinning (`Explicit Affinity Masks`):** Partition the available physical core list into `max_workers` disjoint slices (e.g., Slot 1 → cores `[0,1,2,3]`, Slot 2 → `[4,5,6,7]`, ...) and apply `psutil.Process(pid).cpu_affinity(slot_cores)` to the launched `Ras.exe` (inherited by `RasUnsteady.exe` / `RasGeomPreprocess.exe`). This delivers deterministic throughput and zero cross-worker cache thrashing.

### 3.3 HEC-RAS Version Discovery & TCU Preflight (`engine/ras_discovery.py`)

1. **Auto-Discovery:** Scan `C:\Program Files (x86)\HEC\HEC-RAS\*`, `C:\Program Files\HEC\HEC-RAS\*`, `D:\*` (optional), and user-added custom paths for `Ras.exe`. Read PE file version metadata to display clean labels (`HEC-RAS 7.0.1`, `HEC-RAS 6.6`, `HEC-RAS 6.5`).
2. **TCU Preflight:** Before starting any batch, run `RasTcu.is_accepted(version)` / `RasTcu.status(version)` for the selected HEC-RAS installation.
   - If **Accepted:** Green badge in the top bar; batch can start immediately.
   - If **Not Accepted:** Block launch and open `tcu_dialog.py`, offering a button to invoke `RasTcu.open_gui_to_accept()` (or explain how to accept once) so `Ras.exe -c` never hangs silently on a hidden Terms & Conditions modal.

### 3.4 Fast Worker Folder Staging & NTFS Junctions (`engine/workspace.py`)

Copying a full HEC-RAS model directory for every worker is the #1 bottleneck in naïve parallel runners. `WorkspaceManager` solves this using **selective file copying + NTFS directory junctions**.

#### Directory Layout (Scratch Root)
By default, temporary worker slots live under a dedicated scratch folder (e.g., `<scratch_root>\<project_name>_run_<YYYYMMDD_HHMMSS>\`):

```text
<scratch_root>\CoastalModel_run_20261215_143022\
├── _geom_cache\              # Phase-0 preprocessed .g##.hdf / .c## artifacts
├── worker_01\                # Reusable worker slot 1
│   ├── Coastal.prj           # Copied
│   ├── Coastal.p01           # Copied & core-count patched
│   ├── Coastal.g01           # Copied
│   ├── Coastal.g01.hdf       # Seeded from _geom_cache or source
│   ├── Coastal.u01           # Copied
│   ├── Coastal.rasmap        # Copied (paths normalized if needed)
│   ├── Boundary.dss          # Copied (isolated per worker to avoid DSS locks)
│   ├── Terrain\      <JUNCTION> ---> <source>\Terrain\
│   ├── LandCover\    <JUNCTION> ---> <source>\LandCover\
│   └── Infiltration\ <JUNCTION> ---> <source>\Infiltration\
├── worker_02\
└── run_manifest.json
```

#### File Classification Rules

| Category | Examples | Staging Action | Rationale |
|---|---|---|---|
| **Core Model Text Files** | `.prj`, `.p##`, `.g##`, `.u##`, `.f##`, `.s##`, `.q##`, `.rasmap` | **Copy** | Small (< 50 MB), mutated during execution (core count, current plan, flags). |
| **Target Plan Geometry Cache** | Target `.g##.hdf`, `.c##` | **Copy** (from `_geom_cache` or source) | Solver reads/writes `.g##.hdf` during preprocessing; must be isolated per worker. |
| **DSS Files** | `.dss` referenced by `.u##` / `.p##` | **Copy** (or hardlink if read-only input) | HEC-DSS opens files with write/lock semantics during runs; sharing one `.dss` causes intermittent crashes. |
| **Large Read-Only Geospatial Dirs** | `Terrain/`, `LandCover/`, `Infiltration/`, `Soils/`, `GIS/`, `Spatial/` (or any subdirectory containing `.tif`/`.vrt`/`.hdf` terrain assets with no `.p##`/`.g##` files) | **NTFS Junction** (`cmd /c mklink /J`) | Zero disk duplication; works on Windows without Administrator privileges; instant creation (< 10 ms). |
| **Unrelated Plan Results** | Other `.pXX.hdf`, `.bcoXX`, `.oXX`, `.tmp`, `.log` | **Skip** | Not needed by the assigned plan; saves massive I/O. |

#### Fallback & Edge-Case Handling
- **Non-NTFS / Network Share Source:** Test junction creation once during preflight; if unsupported (e.g., exFAT or certain SMB mounts), automatically fall back to `shutil.copytree` with a clear UI notice and updated disk-space estimate.
- **External Relative Paths (`..\Terrain\...`):** If `.rasmap` or `.u##` references files *above* the project directory, rewrite those relative paths inside the worker's copied `.rasmap` / `.u##` to absolute paths pointing to the resolved source files (for read-only Terrain/GIS) or copy external `.dss` files into the worker and repoint the copy.
- **Safe Junction Deletion:** When cleaning up a worker slot, remove directory junctions using `os.rmdir(junction_path)` (which removes only the reparse point, **never** deleting files inside the target `Terrain/` folder). Unit-test this explicitly!
- **Disk Space Preflight:** Estimate `max_workers × (copied_files_size + estimated_output_hdf_size)` before launch. Block or warn if free space on the scratch drive or destination drive is below `1.25×` estimated usage (or `< 5 GB` margin).

### 3.5 Phase-0 Geometry Preprocessor Deduplication (`engine/geom_dedup.py`)

When a user selects 12 plans (`p01`–`p12`) that all reference `g01`, and `g01` needs preprocessing (missing `.g01.hdf`, stale `.g01`, or `Force GeomPre` checked):
1. Group selected plans by their linked geometry number (`g##`).
2. For each geometry group with `>= 2` selected plans where preprocessing is required:
   - Run **geometry preprocessing only** once in a dedicated staging folder (setting `.p##` run flags via `RasPlan.update_run_flags(geom_pre=True, unsteady=False, post=False, ...)` on a representative plan, or running the first plan's preprocessor step).
   - Verify `.g##.hdf` and `.c##` were generated cleanly.
   - Store them in `_geom_cache\`.
3. When worker slots stage subsequent plans using `g01`, seed `_geom_cache\project.g01.hdf` + `.c##` and set `clear_geompre=False`, `force_geompre=False` (and `GeomPre` flag off if unchanged) so all workers jump straight into the hydraulic solver.
4. Provide a checkbox in Options: **"Deduplicate shared geometry preprocessing (Recommended)"** (can be unchecked if a user intentionally wants every plan to re-run GeomPre independently).

### 3.6 Dynamic Queue Scheduler & Worker State Machine (`engine/scheduler.py`)

#### Plan Lifecycle State Machine

```text
                +--> SKIPPED (Smart Skip: HDF current & verified)
                |
PENDING -> QUEUED -> PREPROCESSING (opt) -> STAGING -> RUNNING -> VERIFYING -> CONSOLIDATING
                                                          |           |             |
                                                          v           v             v
                                                      CANCELLED    FAILED       COMPLETED
                                                                                or COMPLETED_WITH_WARNINGS
```

#### Queue Ordering Modes
1. **Table Order (FIFO)** — Default; respects user's drag-and-drop ordering.
2. **Longest-First (LPT Heuristic)** — Uses existing `.p##.hdf` runtime (or simulation time window duration from `.p##`) to launch the slowest plans first. Minimizes makespan tail latency when one plan takes 45 min and others take 5 min.
3. **Shortest-First** — Useful for quick smoke-testing a batch before committing to long runs.

#### Slot Reuse & Clean Cancellation
- **Slot Reuse:** Worker slot `worker_0k` stays alive for the entire batch. Between plans, `WorkspaceManager.reset_slot()` removes the previous plan's temporary outputs while preserving NTFS junctions and shared inputs—cutting inter-plan staging time to milliseconds.
- **Two Stop Actions in the UI:**
  - **Pause / Stop Queue (Graceful):** Stops dequeuing new plans; lets currently running workers finish and consolidate cleanly.
  - **Cancel All Now (Immediate):** Sets global `cancel_event`, invokes `RasCmdr.cancel_plan(plan_number, ras_object=worker_prj)` on every active slot, and falls back to killing the exact process tree (`taskkill /F /T /PID` / Windows Job Object `TerminateJobObject`) so no `RasUnsteady.exe` or `RasGeomPreprocess.exe` process survives.

### 3.7 Execution Engine & Live Progress Monitoring (`engine/runner.py`, `engine/progress_parser.py`)

#### Isolated Plan Execution
Each worker slot executes a plan via `RasCmdr.compute_plan()` against its isolated `worker_prj`:
1. Patch the worker's `.p##` copy to set `num_cores` (`RasPlan.set_num_cores(plan_number, num_cores, ras_object=worker_prj)`).
2. Attach a thread-safe `QtExecutionCallback(ExecutionCallback)` wrapped in `SynchronizedCallback` to receive:
   - `on_prep_start` / `on_prep_complete`
   - `on_exec_start` / `on_exec_message` / `on_exec_complete`
   - `on_verify_result`
3. Call:
   ```python
   result = RasCmdr.compute_plan(
       plan_number=job.plan_number,
       ras_object=worker_prj,
       num_cores=batch_cfg.num_cores,
       clear_geompre=effective_clear_geompre,
       force_geompre=effective_force_geompre,
       force_rerun=True,               # Worker slot always executes assigned job
       verify=True,
       stream_callback=callback,
       dialog_watchdog=True,
       max_runtime=batch_cfg.max_runtime_seconds,
       disable_omp_affinity=batch_cfg.disable_omp_affinity,
   )
   ```
4. If **Disjoint Slot Pinning** is enabled, attach a lightweight watcher immediately after launch (`RasCmdr.inspect_plan_processes` / child PID lookup) to apply the worker slot's dedicated CPU affinity mask.

#### Live Progress Extraction (`progress_parser.py`)
Because `Ras.exe -c` buffers stdout or writes detailed progress to `.bco##` / compute files rather than clean percentage lines:
- Parse the plan's simulation start and end datetime from `.p##` (`Simulation Date=...`) to compute `total_sim_seconds`.
- Poll the worker's `.bco##` file (tailing newly appended bytes only) and callback messages every 1.5 seconds:
  - Detect active stage: `Geometry Preprocessor`, `Unsteady Flow Simulation`, `Steady Flow Simulation`, `Post-Processor`, `Floodplain Mapping`.
  - Extract current simulation timestamp (e.g., `15SEP2024 12:00:00`) or percentage markers when present.
  - Compute `pct = clamp((current_sim_dt - start_sim_dt) / total_sim_dt * 100, 0, 99)`.
  - Compute smoothed ETA from `(elapsed_wall_time / pct) * (100 - pct)` once `pct >= 5%`.
  - If a plan is Steady Flow (no time progression), display an indeterminate animated bar + active stage name + elapsed time.

### 3.8 Post-Run Verification & Hydraulic QA Extraction (`engine/hdf_qa.py`)

Upon subprocess completion, `HdfQaInspector` runs in the worker thread before consolidation:
1. Check `ComputeResult.completion_verified` and verify `project.p##.hdf` exists and is readable by `h5py`.
2. Call `ras-commander` HDF APIs (read-only):
   - `HdfResultsPlan.get_compute_messages(hdf_path)` → confirm `"Complete Process"`, count `ERROR` and `WARNING` lines, capture last 40 lines for quick inspection.
   - `HdfResultsPlan.get_runtime_data(hdf_path)` → exact solver runtime breakdown (GeomPre, Unsteady, Post).
   - `HdfResultsPlan.get_volume_accounting(hdf_path)` (unsteady) → volume accounting error %.
   - `HdfResultsPlan.get_unsteady_summary(hdf_path)` (unsteady) → maximum WSEL error and iteration diagnostics.
3. Classify final plan outcome using configurable QA thresholds (defaults):
   - **`FAILED`:** Missing HDF, `"Complete Process"` absent, `ComputeResult.success == False`, timeout, or solver error code.
   - **`COMPLETED_WITH_WARNINGS`:** `"Complete Process"` verified, **and** any of:
     - `abs(volume_error_pct) > 1.0%`
     - `max_wsel_error > 0.1 ft` (or `0.03 m`, unit-aware from project `.prj`)
     - `warning_count > 0`
   - **`COMPLETED`:** `"Complete Process"` verified and all QA thresholds clean.

### 3.9 Safe Result Consolidation & Source Model Protection (`engine/workspace.py`)

Two explicit output modes presented clearly in the UI:

1. **Working Copy Output (Default & Recommended):**
   - User selects a destination folder (auto-suggested as `<source_parent>\<project>_Parallel_<YYYYMMDD_HHMM>`).
   - Before workers start (or lazily on first completion), create the consolidated project directory (copying core project files + linking or copying Terrain as configured).
   - As each plan finishes and passes (or completes with warnings), acquire `consolidation_lock` and copy that plan's output artifacts atomically into the destination directory.
   - The original source model is **never modified**.

2. **In-Place Artifact Copy-Back (Explicit Opt-In):**
   - Displays a confirmation banner: *"Results will be written back into the source project folder (only selected plan output files; `.prj` will not be modified)."*
   - Acquires `consolidation_lock` and copies back **only** that plan's generated artifacts:
     - `<proj>.p##.hdf`
     - `<proj>.bco##`, `<proj>.o##`, `<proj>.x##`, `<proj>.c##`
     - `<proj>.p##.rst` (if restart files enabled)
     - `<proj>.g##.hdf` (only if newly preprocessed and destination `.g##.hdf` is missing/stale)
     - Plan-specific output `.dss` (only if unique to the plan; warn if multiple plans write to the same shared `.dss` file!)
   - **Atomic Copy Pattern:** Copy to `<target>.rasrunner.tmp`, flush, then `os.replace(tmp, target)`. If the app crashes mid-copy or a file is locked, the previous HDF is never left half-written.

#### Debugging Failed Plans
- Checkbox: **"Keep worker folder when a plan fails"** (enabled by default).
- When a plan fails, its worker directory is moved/retained under `_failed_workers\plan_##\`, and the UI context menu provides **"Open Failed Workspace in Explorer"** and **"View Compute Log"**.

### 3.10 Run Manifest, Reporting & Resume/Retry (`engine/manifest.py`)

At the end of every batch (and updated incrementally after each plan completes so mid-batch crashes preserve progress):
- Write `run_manifest.json` inside the output/scratch directory containing:
  - Schema version, timestamp, host machine specs (CPU, RAM, OS)
  - Source `.prj` path, destination path, HEC-RAS executable path & version
  - Batch settings (`max_workers`, `num_cores`, affinity mode, geom dedup, output mode)
  - Per-plan records: status, start/end ISO timestamps, wall runtime, solver runtime, `completion_verified`, WSEL error, volume error %, warning/error counts, output HDF path + SHA-256 checksum (optional toggle for large HDFs; fast size+mtime by default).
- Export buttons in UI: **Export CSV Summary** and **Export Markdown QA Report**.
- **Retry Failed / Resume Interrupted Batch:** Load any previous `run_manifest.json` (or click *"Select Failed / Incomplete"*) to immediately re-queue only plans that did not reach `COMPLETED`.

---

## 4. User Interface & UX Specification

### 4.1 Main Window Wireframe

```text
+---------------------------------------------------------------------------------------------------+
| RAS Parallel Runner                                                                   [_] [O] [X] |
+---------------------------------------------------------------------------------------------------+
| Project: [ C:\Models\CedarCreek\CedarCreek.prj                     ] [Browse...] [Reload]         |
| HEC-RAS: [ HEC-RAS 7.0.1 (Auto)      v ]  [● TCU OK]   Output: (o) Working Copy  ( ) In-Place     |
| Dest:    [ C:\Models\CedarCreek_Parallel_20261215                  ] [Browse...]                  |
+---------------------------------------------------------------------------------------------------+
| Selection: [All] [None] [Stale/Missing] [Failed]   Filter: [_____________________]  Order: [FIFO v]|
+---------------------------------------------------------------------------------------------------+
| [x] | Plan | Title                 | Geom | Flow | Type     | Status     | Progress | Time  | QA  |
|-----|------|-----------------------|------|------|----------|------------|----------|-------|-----|
| [x] | p01  | 10yr Existing         | g01  | u01  | Unsteady | COMPLETED  | 100%     | 04:12 | OK  |
| [x] | p02  | 50yr Existing         | g01  | u02  | Unsteady | RUNNING    | [====..] | 02:38 | --  |
| [x] | p03  | 100yr Existing        | g01  | u03  | Unsteady | RUNNING    | [===...] | 02:35 | --  |
| [x] | p04  | 500yr Existing        | g01  | u04  | Unsteady | QUEUED     | 0%       | --:-- | --  |
| [ ] | p05  | 100yr Proposed Bridge | g02  | u03  | Unsteady | SKIPPED    | 100%     | --:-- | Cur |
| [x] | p06  | Dam Breach PMF        | g03  | u05  | Unsteady | WARN       | 100%     | 08:41 | 1.4%|
+---------------------------------------------------------------------------------------------------+
| Concurrency & Resources:                                                                          |
|   Simultaneous Plans: [ 4 ^v ]   Cores / Plan: [ 4 ^v ]   Budget: [========..] 16/16 P-Cores (OK) |
|   Est. RAM: ~12 GB / 48 GB free   Scratch: [ C:\Temp\RasParallel ] [Change...]  Free: 342 GB      |
|   Options: [x] Smart Skip Current  [x] Dedup GeomPre  [x] Keep Failed Workers  [Advanced...]      |
|                                                                                                   |
|   [ ▶ Run Selected (5) ]   [ ⏸ Stop After Current ]   [ ■ Cancel All ]        [Export Report...]  |
+---------------------------------------------------------------------------------------------------+
| Active Workers: [W1: p02 (Unsteady 64%)] [W2: p03 (Unsteady 51%)] [W3: Idle] [W4: Idle]           |
+---------------------------------------------------------------------------------------------------+
| Logs [All v] [Plan: All v] [Search...]                                            [Clear] [Save]  |
| 14:32:10 [W1][p02] Unsteady Flow Simulation: 15SEP2024 14:00 (64%) — ETA 01:28                    |
| 14:32:11 [W2][p03] Unsteady Flow Simulation: 15SEP2024 11:30 (51%) — ETA 02:15                    |
| 14:32:14 [W3][p01] Verified Complete Process | Vol Err: 0.03% | Max WSEL Err: 0.01 ft -> Copied   |
+---------------------------------------------------------------------------------------------------+
```

### 4.2 Detailed UI Interactions
- **Double-Click a Plan Row:** Opens `qa_dialog.py` showing full HDF compute messages, runtime breakdown (GeomPre / Unsteady / Post), volume accounting table, max WSEL error, and buttons to open the `.p##.hdf` folder or failed worker folder.
- **Right-Click Context Menu on Plan Row:**
  - *Run Only This Plan*
  - *Move to Top of Queue* (works even while a batch is running for queued plans!)
  - *Cancel This Plan* (cancels only that worker slot; slot then picks up the next queued plan)
  - *View Compute Log / QA Details*
  - *Open Output Folder / Open Failed Worker Folder*
- **Live Concurrency Adjustment (Nice-to-Have in v1.1):** Allow lowering `max_workers` mid-batch so idle slots retire instead of picking up new work (great when you need your workstation back for a Teams call or GIS work without aborting the batch).
- **Advanced Settings Drawer/Dialog:**
  - Force Geometry Preprocessor (`force_geompre`) / Clear GeomPre (`clear_geompre`)
  - Max Runtime per Plan timeout (minutes, optional)
  - CPU Affinity Strategy (`OS Managed + Disable OMP Affinity` vs `Disjoint P-Core Pinning` vs `HEC-RAS Default`)
  - QA Warning Thresholds (Max WSEL error, Max Volume Error %)
  - Compute SHA-256 hashes in manifest (off by default for speed on multi-GB HDFs)
- **Window Close Guard:** If a batch is running and the user clicks `X`, prompt: *"4 HEC-RAS plans are still running. Cancel all runs and exit, or keep running?"* Never silently orphan `RasUnsteady.exe` processes.

---

## 5. Data Models & Internal Contracts

### 5.1 Core Dataclasses (`models/`)

```python
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

class OutputMode(str, Enum):
    WORKING_COPY = "working_copy"
    IN_PLACE = "in_place"

class AffinityMode(str, Enum):
    DISABLE_OMP = "disable_omp"
    DISJOINT_PINNED = "disjoint_pinned"
    HECRAS_DEFAULT = "hecras_default"

class QueueOrder(str, Enum):
    TABLE_ORDER = "table_order"
    LONGEST_FIRST = "longest_first"
    SHORTEST_FIRST = "shortest_first"

class PlanState(str, Enum):
    PENDING = "pending"
    SKIPPED = "skipped"
    QUEUED = "queued"
    PREPROCESSING = "preprocessing"
    STAGING = "staging"
    RUNNING = "running"
    VERIFYING = "verifying"
    CONSOLIDATING = "consolidating"
    COMPLETED = "completed"
    COMPLETED_WITH_WARNINGS = "completed_with_warnings"
    FAILED = "failed"
    CANCELLED = "cancelled"

@dataclass
class BatchConfig:
    project_prj: Path
    ras_exe: Path
    ras_version: str
    selected_plans: list[str]
    max_workers: int
    num_cores: int
    output_mode: OutputMode = OutputMode.WORKING_COPY
    dest_folder: Optional[Path] = None
    scratch_root: Path = Path()
    queue_order: QueueOrder = QueueOrder.TABLE_ORDER
    smart_skip: bool = True
    dedup_geompre: bool = True
    clear_geompre: bool = False
    force_geompre: bool = False
    keep_failed_workers: bool = True
    affinity_mode: AffinityMode = AffinityMode.DISABLE_OMP
    max_runtime_seconds: Optional[float] = None
    max_vol_error_pct_warn: float = 1.0
    max_wsel_error_warn: float = 0.1

@dataclass
class PlanQaMetrics:
    completion_verified: bool = False
    wall_seconds: float = 0.0
    solver_seconds: Optional[float] = None
    geompre_seconds: Optional[float] = None
    volume_error_pct: Optional[float] = None
    max_wsel_error: Optional[float] = None
    warning_count: int = 0
    error_count: int = 0
    summary_message: str = ""
    compute_messages_tail: list[str] = field(default_factory=list)
    output_hdf: Optional[Path] = None
    retained_worker_dir: Optional[Path] = None
```

### 5.2 Scheduler → UI Event Signals
All background-to-UI communication goes through a single Qt `SignalBus(QObject)` with typed payloads:
- `batch_started(run_id: str, total_plans: int)`
- `plan_state_changed(plan_number: str, state: PlanState, worker_id: Optional[int], message: str)`
- `plan_progress(plan_number: str, worker_id: int, stage: str, percent: Optional[float], sim_time: str, eta_seconds: Optional[float])`
- `plan_finished(plan_number: str, state: PlanState, metrics: PlanQaMetrics)`
- `worker_status_changed(worker_id: int, plan_number: Optional[str], status_text: str)`
- `log_emitted(timestamp: str, level: str, worker_id: Optional[int], plan_number: Optional[str], text: str)`
- `batch_finished(manifest_path: Path, summary: dict)`

---

## 6. Edge Cases, Risks & Mitigations

| Risk / Edge Case | Failure Mode | Concrete Mitigation |
|---|---|---|
| **Shared Output DSS File** | Multiple plans write hydrographs to the same `.dss` file; copy-back overwrites another plan's DSS records. | Preflight inspects `.p##` / `.u##` DSS output paths. If 2+ selected plans share an output `.dss`, warn the user clearly and keep per-plan DSS copies in `_dss_outputs\p##\` or suggest unique plan DSS names. |
| **Locked HDF (Open in RASMapper)** | Copy-back fails with `PermissionError` because user has the project open in RASMapper. | Preflight lock-check before In-Place runs; if locked at copy-back time, retry 3× with backoff, then save artifact to `_pending_copyback\` and alert user instead of discarding a 2-hour simulation! |
| **External Relative Paths (`..\Terrain`)** | Worker lives in a different parent directory (`C:\Temp\...`), breaking `..\Terrain\dem.hdf`. | `project_loader` detects parent-traversing relative paths in `.rasmap` and `.u##`; `workspace` rewrites them to resolved absolute paths in the worker copy (or warns if unreachable). |
| **Junction Cleanup Mistake** | Calling `shutil.rmtree()` naively on old Python or misconfigured links could walk into the source `Terrain/` folder. | Strictly remove every created junction explicitly with `os.rmdir()` before calling `shutil.rmtree()` on the worker directory, AND verify junction target isolation in automated unit tests. |
| **OneDrive / SharePoint Sync** | Sync client locks `.hdf` / `.bco` mid-compute, crashing `RasUnsteady.exe`. | Detect `OneDrive` in path during load; default scratch folder to a local non-synced directory (`%LOCALAPPDATA%\RasParallelRunner\scratch`) and strongly recommend Working Copy mode outside OneDrive. |
| **Orphaned `RasUnsteady.exe` on Cancel/Crash** | Killing `Ras.exe` leaves child Fortran solver running at 100% CPU. | Assign each worker subprocess to a Windows Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` (via `ctypes`), plus `RasCmdr.cancel_plan()` and `taskkill /F /T`. |
| **HEC-RAS 7.0 P-Core Stacking** | Multiple workers self-pin to the same P-cores, causing 4× slowdown. | Default `disable_omp_affinity=True`; offer explicit disjoint core-mask pinning per worker slot in Advanced Settings. |
| **Windows 260-Character Path Limit** | Deep project path + long scratch folder name breaks Fortran file opens inside HEC-RAS. | Keep scratch paths short (e.g., `C:\RPR\r01\w1\`), warn if any staged path exceeds 220 characters. |
| **Hidden Modal Dialogs (TCU / Geometry Error)** | Headless `Ras.exe -c` hangs indefinitely waiting for a hidden OK click. | Mandatory `RasTcu` preflight + `dialog_watchdog=True` + optional per-plan `max_runtime` timeout. |
| **Antivirus I/O Throttling** | Windows Defender scans every newly copied `.dss` / `.hdf` across 8 workers. | Document optional exclusion for the scratch directory in Help/Docs; avoid redundant file copies via junctions and slot reuse. |

---

## 7. Testing & Validation Strategy

### 7.1 Unit Tests (`tests/unit/` — No HEC-RAS Required)
- **`test_workspace_junctions.py`:** Verify NTFS junction creation without admin rights, verify `Terrain/` files are readable through the junction, verify worker cleanup removes the junction **without touching a single byte in the source `Terrain/` directory**, verify external `..\Terrain` path rewriting, and verify atomic copy-back preserves existing HDF on simulated copy error.
- **`test_scheduler_queue.py`:** Mock `PlanRunner` with varying synthetic durations (100 ms – 2 s); verify max concurrency never exceeds `max_workers`, verify dynamic work-stealing finishes faster than round-robin on skewed durations, verify graceful stop vs immediate cancel, and verify retry-failed reloads only failed plans.
- **`test_progress_parser.py`:** Replay captured `.bco##` snippets (1D steady, 2D unsteady, mixed 1D/2D, divergence/crash) and verify stage detection, percentage calculation, and ETA smoothing.
- **`test_hardware_budget.py`:** Test budget classification (Green / Amber / Red) across 4-core, 16-core, and hybrid P+E core mocked topologies, plus disjoint affinity slice generation.
- **`test_hdf_qa.py`:** Build minimal synthetic HDF5 files with `h5py` mimicking complete, warning, and crashed HEC-RAS plans; verify QA classification and threshold logic.

### 7.2 Integration Tests (`tests/integration/` — Real HEC-RAS on Windows)
Run against small standard HEC-RAS example projects (e.g., *Bald Eagle Creek* / *Muncie* 2D unsteady + a 1D steady model):
1. **End-to-end 4-plan parallel run** (`max_workers=2`, `num_cores=2`) in Working Copy mode → verify source folder hash unchanged, all 4 `.p##.hdf` verified `Complete Process`, manifest written.
2. **Phase-0 GeomPre deduplication test** → clear `.g01.hdf`, run 4 plans sharing `g01`, verify `GeomPre` executed once and all 4 plans pass.
3. **Intentional failure test** → corrupt/break 1 plan's flow file, run 3 valid + 1 broken plan → verify 3 succeed, 1 marked `FAILED` with retained worker folder and readable error tail.
4. **Mid-run cancellation test** → start 2 plans, click Cancel All after 3 seconds → verify zero remaining `Ras.exe` / `RasUnsteady.exe` / `RasGeomPreprocess.exe` processes via `psutil`.
5. **Throughput benchmark test** → compare serial `1 × 8 cores` vs `2 × 4 cores` vs `4 × 2 cores` wall-clock time on a 4-plan 2D model to validate affinity strategy.

---

## 8. Phased Implementation Roadmap

### Phase 0 — Environment & Project Scaffolding (Day 1)
- Initialize `pyproject.toml` (`PySide6`, `ras-commander>=0.125`, `psutil`, `h5py`, `pytest`).
- Set up package layout, logging configuration, and CI/local `pytest` runner.
- Verify `PySide6` installation and `ras-commander` imports in a clean venv.
- **Exit Criteria:** Blank PySide6 window launches cleanly; `pytest` runs green.

### Phase 1 — Vertical-Slice MVP (Days 2–4)
- Implement `ras_discovery.py` (auto-detect `Ras.exe` + `RasTcu` status check).
- Implement `project_loader.py` (load `.prj` into isolated `RasPrj`, populate `PlanDescriptor` list).
- Implement `workspace.py` (basic worker staging with NTFS junctions + Working Copy consolidation + safe cleanup).
- Implement `runner.py` + `scheduler.py` (dynamic worker-slot pool calling `RasCmdr.compute_plan(..., num_cores=..., verify=True)`).
- Build core `main_window.py` + `plan_table_model.py` + `resource_panel.py` (project picker, checkboxes, `max_workers` & `num_cores` spinboxes, Run / Cancel buttons, live status text).
- **Exit Criteria:** Select a real HEC-RAS project and 4 plans, set `2 workers × 2 cores`, run them in parallel, and get verified consolidated `.p##.hdf` files.

### Phase 2 — Live Telemetry, Hydraulic QA & Safe UX (Days 5–8)
- Implement `progress_parser.py` (`.bco##` + callback stage/% complete/ETA parsing).
- Implement `hdf_qa.py` (runtime, max WSEL error, volume error %, warning/error counts, Green/Amber/Red QA badges).
- Add `worker_strip.py`, filterable `log_console.py`, and double-click `qa_dialog.py`.
- Add `hardware.py` live CPU/RAM budget gauges, disk-space preflight, OneDrive warning, and locked-HDF detection.
- Add In-Place Copy-Back mode with atomic temp-replace and lock-fallback safety.
- **Exit Criteria:** Full live progress bars, per-worker telemetry, actionable QA metrics in the table, and zero risk of silent failure or source corruption.

### Phase 3 — Performance & Reliability Hardening (Days 9–12)
- Implement `geom_dedup.py` (Phase-0 shared geometry preprocessing cache).
- Implement Windows Job Object process-tree isolation for guaranteed orphan-free cancellation and window-close protection.
- Add Disjoint P-Core Affinity Pinning option + hybrid CPU topology detection.
- Implement `manifest.py` (`run_manifest.json`, CSV/Markdown export, and *Load Previous Run / Retry Failed*).
- Handle external relative paths (`..\Terrain\...`, `..\DSS\...`) and shared-DSS warnings.
- Run full unit + real HEC-RAS integration test suite.
- **Exit Criteria:** All unit and integration tests pass; benchmark confirms clean speedup without core thrashing.

### Phase 4 — Packaging & Release (Days 13–15)
- Create PyInstaller one-folder build (`packaging/ras_parallel_runner.spec`) and PowerShell build script.
- Test bundled `.exe` on a clean Windows machine without Python installed.
- Write concise User Guide (including core-budgeting rules of thumb and antivirus scratch-folder tips).
- Tag `v1.0.0`.

---

## 9. Recommended Core-Budgeting Defaults (Built Into UI Help)

| Workstation Size | Small 2D Models (< 25k cells) | Medium 2D Models (25k–150k cells) | Large 2D Models (> 150k cells) |
|---|---|---|---|
| **8 Physical Cores / 32 GB RAM** | 3–4 workers × 2 cores | 2 workers × 4 cores | 1–2 workers × 4–6 cores |
| **16 Physical Cores / 64 GB RAM** | 6–7 workers × 2 cores | 4 workers × 4 cores | 2 workers × 6–8 cores |
| **32 Physical Cores / 128 GB RAM** | 12–15 workers × 2 cores | 7–8 workers × 4 cores | 4 workers × 8 cores |

*Rule of thumb displayed in the UI:* Start with `max_workers × num_cores ≤ physical_cores - 1`, and prefer **more workers with fewer cores per plan** when running many independent plans—total batch throughput almost always beats throwing 16 cores at a single plan.

---

## 10. Immediate Next Steps to Start Building

1. **Confirm workspace location** for the new repository (e.g., `C:\Users\g6cdfhv9\local\Code\ras-parallel-runner`).
2. **Install `PySide6`** into a dedicated project virtual environment alongside `ras-commander`, `psutil`, and `h5py` (keeping the shared `OpenCodeWorkspace` environment clean unless you want it there).
3. **Pick a small local HEC-RAS test project** (3–4 unsteady plans sharing a geometry) to serve as the Phase 1 integration fixture.
4. **Kick off Phase 1 MVP** — scaffold the package and get the first real parallel GUI run working end-to-end before layering Phase 2/3 enhancements.
