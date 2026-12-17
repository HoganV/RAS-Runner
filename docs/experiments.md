# HEC-RAS experiments

Use **Batch tools** from the top-right menu to run a multi-project batch queue,
a core-count benchmark, or a seeded Monte Carlo parameter sweep. Open a project,
select plans, and choose your local HEC-RAS version, **Working Copy** output, and
batch settings before opening a tool. Each dialog manages its own settings and
output folder.

In each tool, use **Setup** to edit settings. **Start** opens **Progress and
results** automatically, where you can follow the run and review the results.
When the run ends, return to **Setup** to change settings for the next run.

## Multi-project batch queue

The first row contains the current project and selected plans. **Add projects…**
can add more `.prj` files at once. Edit a row's plan list, for example `01, 03`,
or enter `*` to run all plans in that project. Use **Move up**, **Move down**,
and **Remove** to set the batch order. Each row runs one batch, with the current
worker/core settings. Its plans can run in parallel; projects run sequentially.
A missing or invalid project fails its own row. The queue records that failure
in `experiment.json` and proceeds to the next project. For a mixed-unit
queue, the current project's WSEL warning threshold is converted to each project's
length units, and the report labels each project's QA metrics in its native units.

## Core-count benchmark

Edit the suggested worker × cores-per-worker rows, or add your own. Use at least
two different settings. A trial cannot use more workers than the number of
selected plans. For example, with four plans and a sufficient resource budget,
compare `1 × 8`, `2 × 4`, and `4 × 2`.

Every trial runs the same plans from the same input snapshot with smart skip off.
Timing is elapsed batch wall time, including the scheduler's preflight, staging,
solving, verification, and output consolidation. The experiment's initial
snapshot and per-trial input copying are outside the timed interval.

A trial is comparable if every selected plan has a verified output and there is
a run manifest. Cancelled trials, solver retries, and plans reporting errors are
excluded. Verified runs may have non-fatal hydraulic QA warnings; inspect them
before choosing a setting for production work. The first comparable trial is the
baseline. Speedup is baseline time divided by the trial's time; above `1×` is
faster. The fastest measured setting is shown only when at least two trials
qualify. Timing reflects this model and machine under current load; repeat the
benchmark if timings are close or the machine was busy.

## Monte Carlo parameter sweep

Choose a seed, sample count (1–1,000), and one or more plan options with minimum
and maximum values. A sample applies the same sampled values to every selected
plan. Real values use independent uniform draws; iteration counts use inclusive
discrete uniform draws. Equal bounds pin a parameter. The seed, option order, and
ranges determine the sample sequence. Save and load reusable versioned JSON
templates. The report includes the template and the values actually used.

Supported options for unsteady plans:

| Exact plan key | Values |
| --- | --- |
| `UNET Theta`, `UNET D2 Theta` | Real, 0.6–1.0 |
| `UNET ZTol`, `UNET D2 Z Tol` | Real, 0.000001–100, in the project's length units |
| `UNET MxIter`, `UNET D2 Max Iterations` | Integer, 1–1,000 |

The numeric ranges are input limits; select bounds appropriate for your model.
For a length tolerance, specify `m` or `ft` in the template. Sweeps require an
exact match to the project's units and never silently convert template values.
Select parameters relevant to the plan's active solver (1D or 2D).
Each option must exist exactly once as a scalar field outside the plan
description. Named 2D area settings, repeated keys, missing fields, steady
plans, and compound values are refused. The sweep only replaces the numeric
text in a private plan copy. It does not edit geometry, boundary-condition
series, or binary inputs.

## Output, cancellation, and limits

- **Start** checks local CPU/RAM budgets. Red budgets block execution; amber
  warnings are shown and retained in the report. Workspace staging also checks
  disk space. Choose a short local output path outside every queued source
  directory and separate from the scratch directory. Experiments can require
  significant disk space: each successful output is a full working copy, and
  snapshots use temporary storage in the output directory.
- **Cancel run** stops the active scheduler and prevents later trials from
  starting. The window stays open while copying, solver cancellation, or
  workspace cleanup finishes. A trial that already produced all verified results
  and its manifest stays verified if you cancel during cleanup. Later rows are
  marked `not_run`.
- Use **Open output folder** for the experiment directory or **Open trial
  folder** for the selected trial's outputs and standard `run_manifest.json`.
  `experiment.json` is the aggregate report with per-plan verification, timing,
  native length units, QA values, input snapshot fingerprints, and any
  benchmark speedups or sweep samples.
- To retry unfinished plans, open the `.prj` **in the trial folder**, press
  `Ctrl+Shift+M`, and choose that folder's `run_manifest.json`. This keeps the
  trial's sampled inputs. Check the worker and core counts before starting the
  new batch. The original project is recorded as `project.experiment_source_prj`.
- Experiments use local execution and working copies only. Active absolute or escaping
  model references, external import, symlinks, junctions, and other redirected
  paths are unsupported. Prepare a self-contained project and close other
  software editing the model before starting. Existing plan results are not
  used to skip computations.
