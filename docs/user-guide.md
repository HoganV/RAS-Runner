# RAS Parallel Runner — user guide

## Install and HEC-RAS setup

For a first installation, download **`RasParallelRunner.exe`** from the
[latest Windows x64 release](https://github.com/HoganV/RAS-Runner/releases/latest).
Run it from any local folder. You only need the EXE. The app works offline
and needs no installer or administrator rights. To verify the download, run
`Get-FileHash .\RasParallelRunner.exe -Algorithm SHA256` in PowerShell from the
download folder and compare the `Hash` to the SHA-256 in that release's notes.

Before headless runs, open your target HEC-RAS installation once interactively
under your Windows user account and accept its Terms & Conditions (TCU). The
runner checks TCU status but cannot accept it on your behalf.

### Runtime cache and application menu

The startup window shows progress while the launcher checks the cache, unpacks
new files, verifies them and opens the app. It stays visible until the main
window appears. Each cached build includes licenses, notices and offline guides
and uses about 200 MiB under
`%LOCALAPPDATA%\RasParallelRunner\runtime\<version>-<hash>`. Allow extra
space for temporary extraction and for your separate HEC-RAS scratch and outputs.
Later launches reuse the cache even if you move or rename the downloaded EXE.
Launching again repairs an incomplete cache. Keep projects, outputs and any
other files you want to keep outside `runtime`.

Open **⋯ → Application** for:

- **Manage cached versions… → Remove unused builds** to clear unused runtime
  caches. Automatic cleanup after launch keeps the current and previous builds;
  runtimes in use are protected.
- **About RAS Parallel Runner** to see the app version and runtime folder.
- **Open application data folder**, **Open logs folder**, and **Open offline guides**.

### Updates and rollback

**Upgrading from v0.1.4 or earlier?** Download and run `RasParallelRunner.exe`
from v0.1.5 or later once. Point your shortcuts at that file, never at the
runtime cache. Earlier EXEs always start their own version.

**Already using v0.1.5 or later?** The EXE is your launcher. You can skip
releases and keep using that file for future stable updates on this PC.

1. At launch, Runner quietly checks GitHub for a newer stable release. You can
   start working immediately. When a release is available, **Update available**
   appears just left of the HEC-RAS selector. Finish any active batch first.
2. Click the button to see the version, download size and **Release notes**.
   Choose **Download update** or **Later**. Only the release check is automatic.
3. Runner verifies the update ZIP against GitHub's SHA-256 and checks its files
   before saving it in Local AppData. Select **Restart now** to close the project
   and open the new version, or **Later** to finish your work. Your usual EXE
   and shortcuts open the new version on the next launch, even offline.
   If you chose **Later**, click **Restart to update** when you're ready.

The update applies to your Windows account on this PC. The version in the
EXE's Windows file properties stays the same. To confirm the update, check
**⋯ → Application → About RAS Parallel Runner** in the running app.

**Managed PCs and offline use.** Under **⋯ → Application**, use **Check for
updates…** to check manually or turn off **Check for updates on startup**.
Setting the environment variable `RPR_DISABLE_UPDATE_CHECK=1` disables startup
checks before the first launch. The check requests public release information
from `api.github.com`; it sends no project data. Both checks and downloads use
Windows' certificate and proxy settings first. An interrupted connection can
retry once using Python HTTPS.

If IT provides `RasParallelRunner-update-win-x64.zip` for the offered version,
click **Update available → Choose ZIP…** and select the file without extracting
it. Runner still needs GitHub's release metadata to verify the ZIP. If GitHub
is unavailable altogether, use the standalone EXE supplied by IT.

**Recovery.** Runner keeps one verified update ZIP for offline repair. If the
update cannot be prepared, the launcher falls back to its embedded version.
To use the embedded version for one launch, run `.\RasParallelRunner.exe --bundled`
in PowerShell, or add `--bundled` to a shortcut's Target after the quoted EXE path.
For a different version, use that release's EXE (`--bundled` for v0.1.5 or
later). Your regular shortcut still opens the installed update.

If upgrading from before 0.1.3, just run the new download and replace shortcuts
that point to the old extracted bundle. You can remove the old ZIP's extracted
folder manually after checking it for projects, outputs or other user files.
Leave user scratch and recovery files in place. Run preferences stay at their
existing path; old unversioned `preferences.json` files are upgraded on the next
normal save. The theme and recent projects stay in their existing Windows
settings (Qt `QSettings`).

### Uninstalling Runner

Runner is portable. There is no entry in Windows Installed apps. Starting
with v0.1.6, the packaged app leaves `Cleanup-RasParallelRunner.ps1` in
`%LOCALAPPDATA%\RasParallelRunner`, so you can clean up even after deleting
the downloaded EXE. Find it through **⋯ → Application → Open application data
folder** or copy the command under **Uninstall instructions…**. If you update
through the v0.1.5 launcher, the script appears when you start the updated app.

1. Finish or cancel any runs and close **all** copies of Runner.
2. In PowerShell under your usual Windows account, preview the files to remove.

   ```powershell
   & "$env:LOCALAPPDATA\RasParallelRunner\Cleanup-RasParallelRunner.ps1"
   ```

3. Review the list. To remove the listed files, run the command with `-Apply`.

   ```powershell
   & "$env:LOCALAPPDATA\RasParallelRunner\Cleanup-RasParallelRunner.ps1" -Apply
   ```

4. Delete the downloaded EXE, any shortcuts you made and the cleanup script
   when you're done.

This removes recognized runtime builds, the installed update and its cached
ZIP, and Runner's default logs for **all launchers in your account**. Opening
a launcher again recreates its bundled runtime. To clear run preferences,
theme, update-check preference, recent projects and recovery locations, add
`-IncludeSettings` to both commands. The projects themselves stay in place.

Runner updates the cleanup script when it recognizes an earlier shipped copy.
If you edited the script, move your copy aside and launch Runner to get a fresh one.
If Windows locks a runtime file, close any programs using it and retry cleanup.
Partially removed builds keep their inventory so cleanup can finish later.

The script leaves HEC-RAS, projects, outputs, custom logs and scratch alone.
It keeps unrecognized or modified builds for review. **Do not delete the whole
application data folder.** Retained scratch may hold the only copy of results
awaiting recovery. See [scratch and recovery](#storage-and-scratch-lifecycle).

## Light and dark mode

Click the **moon** in the upper-right corner to turn on dark mode or the **sun**
to return to light mode. You can also use **⋯ → Dark mode**. The change takes
effect immediately, including during a run, and the app remembers your choice.

## First batch

1. Open or drop a `.prj` file, or pick from persisted **Recent projects** (paths
   only, shared between the Welcome page and the project picker, with
   **Clear list**).
2. On opening a project, the runner looks for a recorded `Program Version=`
   first in `.prj`, then typically `Current Plan`'s `.p##` (falling back to the
   latest modified listed plan with a readable version if unavailable). A
   matching installed stable version is preferred (for example, `6.60` maps to
   `6.6`); otherwise your preferred installation, or the newest stable release,
   is selected. You can manually change the installation and check its status
   via **HEC-RAS** in the header.
3. Review the project notices, geometry, flow type, configured core count and
   existing results, then check the **independent** plans you want to run (a
   queue priority does not make one plan wait for another plan's output).
   Filtering hides rows without changing checkmarks. Drag rows to set FIFO
   order, click a column to sort, or right-click a row and choose **Run Only
   This Plan** to review a single forced rerun in setup.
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
OneDrive or SharePoint.

**Advanced settings** controls QA thresholds (with WSEL warning thresholds
configurable to four decimal places), per-plan timeouts, checksums and
CPU affinity. Local **OS-balanced** (`disable_omp`) disables OpenMP pinning by
overriding Intel `KMP_AFFINITY`. **Disjoint** pinning assigns each worker a
separate set of physical cores (preferring performance cores, excluding SMT
siblings, and overriding `KMP_AFFINITY`); it requires a supported, verifiable
topology and sufficient cores. **HEC-RAS Default** delegates affinity to the
solver.

## Storage and scratch lifecycle

- **Output vs. temporary scratch:** A **Working copy** batch or experiment
  trial that runs plans creates **one full working-copy output (including
  terrain)**. If all plans are current, only `run_manifest.json` is written.
  Disk checks for workers and new outputs cover the plans left after Smart Skip.
  Temporary execution files live separately under
  `%LOCALAPPDATA%\RasParallelRunner\scratch\<project>_run_<id>\` (or your chosen
  scratch root): `_model_seed`, optional `_geom_cache`, and per-plan worker
  slots (`worker_NN_pMM_SSS`).
- **Static `Terrain` junctions & fallback:** On NTFS, pure static `Terrain` (and
  similar static geospatial) folders are staged once and shared into local
  worker slots via NTFS directory junctions, avoiding duplicate terrain copies
  per worker. When junctions are unavailable (for example, on non-NTFS volumes),
  staging falls back to private copies and uses more scratch disk space.
- **Automatic cleanup & transient lock retries:** Completed or cancelled worker
  slots, `_model_seed`, `_geom_cache`, and the empty scratch run directory are
  removed automatically using bounded retries for transient Windows file locks
  (for example, brief waits while endpoint security scans newly created files).
  Unlocked sibling files and folders are still removed while locked items are
  retried; if retries expire, check **Run log** for the exact paths still
  locked, and leave any recovery data alone.
- **Retention & recovery exceptions:** A scratch run directory stays on disk
  when needed for diagnostics, recovery, or provenance:
  - **Keep failed worker folders** (under **More options**) moves failed slots
    into `_failed_workers\` (or preserves a slot in place if moving fails).
  - Blocked copy-back publications save verified artifacts under
    `_pending_copyback\` (and retain the original slot if recovery fails).
  - **In-place copy-back** writes its `run_manifest.json` inside the scratch
    run directory, so that directory remains as the run record.
- **Closing, crashes & safe manual cleanup:** Closing the window mid-run prompts
  to cancel active workers and clean up; an abrupt crash or persistent external
  file lock can still leave scratch remnants. Before manually deleting old
  scratch run directories, confirm no runner or HEC-RAS processes are active and
  check that no `_failed_workers\`, `_pending_copyback\`, or needed in-place
  `run_manifest.json` files remain inside. Never delete the source project or
  working-copy output folders, never delete scratch while investigating a
  failure or recovery, and avoid tools that follow NTFS junctions into their
  targets when inspecting retained slots.

### Recovery manager

Open **⋯ → Recovery manager…** or use the button on **Results**. First check
that other Runner and HEC-RAS sessions have stopped. An unfinished run can
still be active elsewhere.

Runner checks the default and configured scratch roots and remembers up to 16
recent local scratch roots and working-copy manifest paths. **Forget recent
locations** clears this history and leaves all files in place. Use **Scan
folder…** for a different scratch root, individual run directory or working
copy containing `run_manifest.json`. Select an entry to see its full path.

- **Unfinished run** shows the size of the manifest. Load the project listed
  in the details, select the run and choose **Resume unfinished**. Runner
  checks the manifest against the loaded project and prepares only unfinished
  plans, including plans left queued or running when the session ended.
- **Retained worker**, **Worker slot**, **Model seed** and **Pending copy-back**
  show the size of the files in each folder. **Open folder** lets you inspect
  them. **Copy to new folder…** creates a separate copy under the destination
  you choose. Runner skips links and junctions, checks copied files against
  the originals and leaves interrupted copies marked `.partial`.
- Check that the file set is complete and review the hydraulic results before
  using any recovered data. A successful file copy only confirms that the bytes
  match. Recovery manager never publishes files back to a project or deletes
  scratch.

## Inputs, preprocessing and results

- **Existing Results** checks the `.p##.hdf` beside the project you opened.
  **No results** means the file is missing. **Incomplete** means the runner
  could not verify completion. A verified result is **Current** unless an
  audited input is newer, missing or unverifiable. In that case, hover over
  **Outdated** to see why. A **Working copy** has its own results; open its
  `.prj` to check them.
- RAS Mapper can save result layers or view settings after a run. When a
  `.rasmap` with terrain layers is newer than the result, the runner checks
  the terrain filenames and layer names saved in the result's geometry and
  2D flow areas. A matching registration lets the result stay current. A
  changed or unverifiable link keeps it **Outdated**, even if the replacement
  terrain file is older.
- **Smart Skip** rechecks existing source HDF completion and audited inputs.
  A conflicting plan filename in the HDF metadata or compute log invalidates
  a result, including newly computed results. **Current** means up to date;
  skipped results with hydraulic warnings appear under **Issues** and are
  flagged in the manifest and QA reports.
  Prior-water-surface inputs include the referenced file and any existing
  `.p##.hdf` and `.o##` results for a referenced plan. Workers read the
  pre-batch snapshot. Run dependent plans in separate batches if they need
  a new result produced by an earlier plan. Use **Working copy** when rerunning
  a plan whose saved HDF is also an input; in-place copy-back protects that file.
  The terrain check includes HEC Terrain tiles, relative VRT raster sources,
  and companion files such as world files and masks. For modified terrain,
  keep the modified HDF registered in Mapper so the edits apply. Its `/Terrain`
  link can point directly to `/Terrain` in a base HDF in the same project
  folder, using just the filename. Smart Skip checks both files and their
  dependencies. Chained links and links in imported terrains are unsupported.
  Resolve missing or unsafe terrain references before launching, including
  nested VRT sources.
  Skipped records refer to the source HDF. Clear or force preprocessing bypasses
  Smart Skip. Reload the project after editing its file references.
- **Reuse shared geometry** runs one separate preprocessing pass for compatible
  1D, 2D, or mixed unsteady plans sharing missing, stale or explicitly rebuilt
  geometry products. One representative plan prepares the geometry; the other
  participating plans wait without occupying worker slots or counting as
  finished. Verified HDF tables and matching native run geometry
  (`.g##.hdf` with `.c##` or `.x##` as produced by that HEC-RAS version) seed
  private workers. Unsupported or failed preprocessing falls back to independent
  runs with diagnostics in the log.
- **Import supported parent-relative inputs** copies supported DSS, terrain,
  raster and GIS files and rewrites only the staged references. Move unsupported
  assets into the project and update their references in HEC-RAS. Absolute paths,
  linked folders and external output paths are blocked.
- **Workspace preparation errors:** The runner scans all model files, including
  unused flow files, before workers start. An unsafe path reported at this stage
  stops the run before execution or copy-back. Check the reported file and line
  for the actual file reference: observed time series names like `XS: ...` and
  DSS record IDs are labels. The observed DSS file itself must stay within the
  project and is protected from replacement. If the log instead reports a
  copy-back failure, see the publication recovery guidance below.
- **Working copy** writes into a fresh folder separate from both source and
  scratch, preserving the original model (see [Storage and scratch lifecycle](#storage-and-scratch-lifecycle)).
  The run manifest is saved in that output folder.
- **In-place copy-back** runs from a private snapshot and requires confirmation
  each time. Keep this project closed in HEC-RAS and RAS Mapper until the
  batch finishes. Verified outputs can replace existing
  selected plan results, restart and auxiliary files, and missing or outdated
  geometry products. The `.prj`, plan, flow and geometry text files stay intact.
  The manifest stays in the unique scratch run directory; see **Run log**.
- **If copy-back is blocked:** Before workers start, the Runner checks Windows
  write and replacement access for existing outputs of plans left after Smart
  Skip. It also checks for open HEC-RAS or RAS Mapper handles to those files
  and this project's `.prj` and `.rasmap`. Other projects can stay open.
  Close the listed files or correct their permissions, then choose **Retry**.
  **Use Working Copy** starts the batch in a new sibling folder. **Cancel**
  returns to setup. Windows may not identify every application, and an idle
  window may hold no files open.
- Local publication includes timestamped restart outputs such as
  `Model.p01.02JAN1900 1200.rst`. Explicit restart inputs are protected from
  replacement. For HEC-RAS 7 embedded geometry, publication checks the compiled
  tables, authored layer associations and the matching `.x##` before replacing
  an incomplete pair. If the HDF is locked, the Runner attempts to restore the
  previous run geometry.
- Local DSS inputs stay private. Unique declared DSS exports go to their
  model-relative paths. Look under `_dss_outputs/p##/` for shared or ambiguous
  exports. They are kept separate rather than merged.
- Before copying back each plan, the Runner rechecks its full output set.
  Files are then replaced individually, with the final plan HDF last. If a
  conflict appears during publication, earlier auxiliary files may already
  have been published. Check the log for
  `_pending_copyback` and the retained worker, close open files, and compare
  outputs before recovering them. Do not delete scratch while investigating.

## Monitor, inspect and retry

**Pause all** holds the queue so no new plans start. For local Windows HEC-RAS
7.0 runs, the Runner requests native **Pause** only when it can match the
Computations dialog to a solver it owns. **Queue held** describes dispatch,
not the state of every solver. Check the worker cards and plan rows:

- **Pausing** and **Resuming** are requests. The Runner checks the native
  button and computation process before confirming a change. If a click has
  no effect, it rechecks the target and retries a limited number of times.
- **Paused** is a confirmed Runner pause. **Paused (manual)** means the
  computation was paused in HEC-RAS. Resume it in that Computations dialog.
  If you manually resume a solver during a hold, it can continue while the
  queue stays held. A new **Pause all** request will include it again.
- **Unconfirmed** or **Pause state unknown** means the Runner cannot verify
  the state. If a request fails, check the affected worker’s Computations
  dialog. In-flight shared geometry preprocessing, verification and
  publication may finish while the queue is held.

**Resume all** releases the queue and requests native **Resume** for pauses
initiated by the Runner. Batch pause is disabled for remote runs.
Confirmed pause time does not count toward a plan’s maximum
runtime, but wall-clock elapsed time keeps running. **Stop after current**
keeps the queue closed and resumes Runner-paused solvers so active plans can
finish. **Cancel all now** remains available while paused.

During geometry preprocessing, the batch bar, worker bars and active plan rows
show a moving busy indicator when the preprocessor does not report a reliable
percentage. Any preprocessing percentage applies only to that stage. The batch
count continues to track finished plans.

Once hydraulic computation starts, live worker progress follows reported solver
time steps from computed `.bco` records (never header metadata) or, when available
(such as HEC-RAS 7.0 2D runs), readings from the PID-scoped native
HEC-RAS Computations dialog. Updates can pause between reported steps, and
steady-flow progress is indeterminate. Each plan’s ETA is an estimate.

**Post-processing** and **Floodplain mapping** clear the simulation ETA.
Their percentages follow the current HEC-RAS task and can restart when the next
task starts. When the reading is missing, finished or stale, the bar moves
without a percentage. The batch count still tracks finished plans.

Click a **W1**, **W2**, or other worker card in **Monitor** to show that worker’s
assigned plans and log messages. The table updates as new plans are assigned.
Click the same card again to show the whole batch, or click another card to
switch workers. This view leaves plan checkmarks and batch totals unchanged,
and **Results** clears the worker filter automatically.

Right-click to promote or cancel one plan. **Reduce workers** lets excess slots
retire when their current jobs finish. **Stop after current** drains active
plans. **Cancel all now** terminates local worker trees. An already-started
publication finishes. Closing the window during execution requires a choice.

Double-click a plan to open **QA & Compute Details**. Use the **Plan** selector
at the bottom to switch between the plans shown in the table, in table order,
without closing the dialog or changing tabs. In **Full Details**, click
**Load Details** for the selected plan's compute messages, runtime breakdown
and available hydraulic diagnostics. Switching plans leaves these details
unloaded until you request them.

QA and Markdown reports show volume and WSEL errors to six decimal places.
Magnitudes below `0.000001` display as zero. Warning checks and numeric CSV and
JSON exports use the original values. New run manifests and CSV exports include
`runner_version` and `wsel_unit` (`ft` or `m`). Markdown labels both the WSEL
error column and warning threshold. Reports from older manifests show
`unknown` for missing metadata.

When available, **Runtime & Diagnostics** shows a separate 2D cell max WSEL error with
its 2D flow area, cell ID and timestamp (HEC-RAS plan summary can report zero
while a 2D cell max error is nonzero). This separate cell diagnostic is
informational only and does not change plan summary QA status or warning
thresholds. Default warning limits are 1% absolute volume error and 0.10 ft /
0.03 m WSEL error. For freshly computed local staged results under OS-balanced
(`disable_omp`) or disjoint-pinned overrides of Intel `KMP_AFFINITY`, only the
exact message `OMP: Warning #182: OMP_PLACES: ignored because KMP_AFFINITY has been defined`
is treated as informational in QA while remaining preserved in the raw compute
log; **HEC-RAS Default** affinity, remote runs, and standalone or unproven
existing HDFs continue to use normal QA. A warning needs review; missing metrics
are shown as unavailable. Failure diagnostics may include a retained worker under
`_failed_workers`, preserved alongside `_pending_copyback` recovery artifacts
during scratch cleanup. Right-click the plan to open that folder.

From **Results**, **Open in HEC-RAS** opens a working copy with verified
results. A confirmed in-place run or an entirely Smart Skipped batch opens the
source project when results are verified. **Open output folder** remains
available for inspecting failures.

If the final manifest could not be saved, resolve the error shown in Results
and choose **Retry saving** before leaving that page. This saves the final
snapshot without rerunning any plans. CSV, Markdown and JSON exports become
available once the save succeeds.

**Resume unfinished** selects only failed and cancelled plans from this batch
and opens Setup with a fresh working copy. Review the settings and choose
**Run selected** to recompute those plans from the beginning. To recover
after a restart, use [Recovery manager](#recovery-manager) or open the same
project and press **Ctrl+Shift+M** to select a manifest. Retries and **Run
Only This Plan** temporarily turn off Smart Skip. Backing out or finishing
the run restores your preference unless you changed the checkbox.

Desktop
preferences remember resource choices and unit-specific thresholds. Copy-back
consent, remote profiles and external imports are never restored.

See [Batch tools](experiments.md) for queues, benchmarks and reproducible
parameter sweeps, and [Remote execution](remote.md) for profile examples,
requirements, artifact retrieval and backend-specific cancellation limits.
