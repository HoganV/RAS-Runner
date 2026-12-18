"""Explicit opt-in acceptance test against a real local HEC-RAS installation.

This test is skipped by default and MUST NEVER be executed automatically against
a live solver without explicit user opt-in.

Required environment variables when ``RPR_RUN_INTEGRATION=1``:
    - ``RPR_PROJECT``: Full path to an existing source HEC-RAS ``.prj`` file.
    - ``RPR_RAS_EXE``: Full path to an existing ``Ras.exe`` binary.
    - ``RPR_PLANS``: Comma-separated plan numbers to execute (e.g. ``01,02``).
    - ``RPR_TEST_ROOT``: Fresh working directory inside the repository's
      git-ignored ``_scratch/`` directory (must not exist yet or must be empty).

Optional environment variables:
    - ``RPR_MAX_RUNTIME_SECONDS``: Positive per-plan timeout in seconds
      (default: ``600``).
    - ``RPR_REQUIRE_LIVE_PROGRESS``: Set to ``1`` on long unsteady samples to
      require multiple distinct progressing ``0 < p < 99`` simulation updates
      before verification, validate progress against available simulation clocks,
      and check emitted startup and geometry progress.
    - ``RPR_REQUIRE_LIVE_PAUSE``: Set to ``1`` for one or two long unsteady
      HEC-RAS 7.0 plans to test real suspension and recovery mid-simulation.

Results under ``RPR_TEST_ROOT`` are intentionally retained for post-run review.
"""

from __future__ import annotations

import json
import math
import os
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from ras_parallel_runner.models import (
    BatchConfig,
    BatchFinishedEvent,
    LogEvent,
    OutputMode,
    PlanFinishedEvent,
    PlanJob,
    PlanProgressEvent,
    PlanQaMetrics,
    PlanState,
    PlanStateEvent,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
APPROVED_SCRATCH_ROOT = (REPO_ROOT / "_scratch").resolve()
DEFAULT_MAX_RUNTIME_SECONDS = 600.0
_GEOMETRY_STAGE = "Geometry Preprocessor"
_LIVE_STARTUP_STAGES = {"Preparing", "Starting HEC-RAS", "Running HEC-RAS"}


@dataclass(frozen=True)
class IntegrationParams:
    """Validated parameters for an explicit real-HEC-RAS acceptance run."""

    project_prj: Path
    ras_exe: Path
    selected_plans: list[str]
    test_root: Path
    max_runtime_seconds: float


def _parse_plan_numbers(raw: str) -> tuple[list[str], list[str]]:
    """Parse ``RPR_PLANS`` into normalized plan numbers and validation errors."""
    errors: list[str] = []
    plans: list[str] = []
    seen: set[str] = set()

    if not raw.strip():
        return [], ["RPR_PLANS is required (example: RPR_PLANS=01,02)."]

    for token in raw.split(","):
        cleaned = token.strip()
        if not cleaned:
            errors.append(f"RPR_PLANS contains an empty entry: {raw!r}.")
            continue
        if cleaned[0].lower() == "p" and len(cleaned) > 1:
            cleaned = cleaned[1:]
        if not cleaned.isdigit():
            errors.append(f"RPR_PLANS entry {token!r} is not a numeric plan number.")
            continue
        normalized = cleaned.zfill(2) if len(cleaned) < 2 else cleaned
        if normalized in seen:
            errors.append(f"RPR_PLANS contains duplicate plan number {normalized!r}.")
            continue
        seen.add(normalized)
        plans.append(normalized)

    if not plans and not errors:
        errors.append("RPR_PLANS must specify at least one plan number.")

    return plans, errors


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _load_integration_params(
    *, opt_in: str = "RPR_RUN_INTEGRATION", root_var: str = "RPR_TEST_ROOT"
) -> IntegrationParams:
    """Validate all required integration environment variables or fail clearly."""
    errors: list[str] = []

    raw_project = os.environ.get("RPR_PROJECT", "").strip()
    raw_exe = os.environ.get("RPR_RAS_EXE", "").strip()
    raw_plans = os.environ.get("RPR_PLANS", "").strip()
    raw_test_root = os.environ.get(root_var, "").strip()
    raw_timeout = os.environ.get("RPR_MAX_RUNTIME_SECONDS", "").strip()

    project_prj: Path | None = None
    if not raw_project:
        errors.append("RPR_PROJECT is required (full path to an existing .prj file).")
    else:
        candidate = Path(raw_project).expanduser()
        if not candidate.is_file():
            errors.append(f"RPR_PROJECT does not point to an existing file: {candidate}")
        elif candidate.suffix.casefold() != ".prj":
            errors.append(f"RPR_PROJECT must have a .prj extension: {candidate}")
        else:
            project_prj = candidate.resolve()

    ras_exe: Path | None = None
    if not raw_exe:
        errors.append("RPR_RAS_EXE is required (full path to an existing Ras.exe).")
    else:
        candidate = Path(raw_exe).expanduser()
        if not candidate.is_file():
            errors.append(f"RPR_RAS_EXE does not point to an existing file: {candidate}")
        elif candidate.name.casefold() != "ras.exe":
            errors.append(f"RPR_RAS_EXE must point to Ras.exe: {candidate}")
        else:
            ras_exe = candidate.resolve()

    selected_plans, plan_errors = _parse_plan_numbers(raw_plans)
    errors.extend(plan_errors)

    test_root: Path | None = None
    if not raw_test_root:
        errors.append(
            f"{root_var} is required (fresh directory inside the repository's "
            f"_scratch/ folder, e.g. {APPROVED_SCRATCH_ROOT / 'real_ras_run_01'})."
        )
    else:
        candidate = Path(raw_test_root).expanduser()
        if not candidate.is_absolute():
            candidate = REPO_ROOT / candidate
        resolved_root = candidate.resolve()

        if resolved_root == APPROVED_SCRATCH_ROOT or not _is_relative_to(
            resolved_root, APPROVED_SCRATCH_ROOT
        ):
            errors.append(
                f"{root_var} must be a subdirectory inside the approved ignored "
                f"_scratch/ root ({APPROVED_SCRATCH_ROOT}); got: {resolved_root}"
            )
        elif resolved_root.exists():
            if not resolved_root.is_dir():
                errors.append(f"{root_var} exists and is not a directory: {resolved_root}")
            elif any(resolved_root.iterdir()):
                errors.append(
                    f"{root_var} must be a fresh (non-existent or empty) directory; "
                    f"existing files found in: {resolved_root}"
                )
            else:
                test_root = resolved_root
        else:
            test_root = resolved_root

    if project_prj is not None and test_root is not None:
        source_dir = project_prj.parent
        if _is_relative_to(test_root, source_dir) or _is_relative_to(source_dir, test_root):
            errors.append(
                f"{root_var} and RPR_PROJECT directory must be disjoint: "
                f"test_root={test_root}, source_dir={source_dir}"
            )

    max_runtime_seconds = DEFAULT_MAX_RUNTIME_SECONDS
    if raw_timeout:
        try:
            parsed_timeout = float(raw_timeout)
        except ValueError:
            errors.append(f"RPR_MAX_RUNTIME_SECONDS must be a number; got: {raw_timeout!r}")
        else:
            if not math.isfinite(parsed_timeout) or parsed_timeout <= 0:
                errors.append(
                    "RPR_MAX_RUNTIME_SECONDS must be a finite positive number; "
                    f"got: {raw_timeout!r}"
                )
            else:
                max_runtime_seconds = parsed_timeout

    if errors:
        bullet_list = "\n".join(f"  - {err}" for err in errors)
        pytest.fail(
            f"Invalid real HEC-RAS integration test configuration ({opt_in}=1):\n"
            f"{bullet_list}\n\n"
            "Expected environment variables:\n"
            f"  {opt_in}=1\n"
            "  RPR_PROJECT=<full-path-to-project.prj>\n"
            "  RPR_RAS_EXE=<full-path-to-Ras.exe>\n"
            "  RPR_PLANS=01,02\n"
            f"  {root_var}=_scratch/<fresh_run_folder>\n"
            "  RPR_MAX_RUNTIME_SECONDS=600  # optional positive timeout",
            pytrace=False,
        )

    assert project_prj is not None
    assert ras_exe is not None
    assert test_root is not None
    return IntegrationParams(
        project_prj=project_prj,
        ras_exe=ras_exe,
        selected_plans=selected_plans,
        test_root=test_root,
        max_runtime_seconds=max_runtime_seconds,
    )


def _format_failure_diagnostics(
    *,
    params: IntegrationParams,
    ras_version: str,
    dest_folder: Path,
    scratch_root: Path,
    batch_event: BatchFinishedEvent | None,
    jobs: list[PlanJob],
    events: list[object],
    fresh_qa: dict[str, PlanQaMetrics],
) -> str:
    """Build a detailed diagnostic dump to aid post-run investigation."""
    lines = [
        "=== Real HEC-RAS Acceptance Test Diagnostics ===",
        f"Project:       {params.project_prj}",
        f"HEC-RAS Exe:   {params.ras_exe} (version={ras_version})",
        f"Selected:      {', '.join(params.selected_plans)}",
        f"Test Root:     {params.test_root} (preserved for review)",
        f"Destination:   {dest_folder}",
        f"Scratch Root:  {scratch_root}",
    ]

    if batch_event is not None:
        lines.append(f"Manifest Path: {batch_event.manifest_path}")
        lines.append(f"Summary:       {batch_event.summary}")

    if jobs:
        lines.append("\n--- Plan Jobs ---")
        for job in jobs:
            qa = job.qa
            lines.append(
                f"  p{job.plan_number}: state={job.state.value} worker={job.worker_id} "
                f"verified={qa.completion_verified} vol_err%={qa.volume_error_pct} "
                f"wsel_err={qa.max_wsel_error} warn={qa.warning_count} err={qa.error_count} "
                f"wall={qa.wall_seconds:.2f}s solver={qa.solver_seconds} "
                f"msg={job.status_message!r}"
            )
            if qa.output_hdf is not None:
                lines.append(f"    output_hdf: {qa.output_hdf}")
            if qa.retained_worker_dir is not None:
                lines.append(f"    retained_worker_dir: {qa.retained_worker_dir}")
            if qa.compute_messages_tail:
                tail_preview = " | ".join(qa.compute_messages_tail[-5:])
                lines.append(f"    compute_tail: {tail_preview}")

    if fresh_qa:
        lines.append("\n--- Fresh Post-Run HDF QA ---")
        for plan_num, metrics in sorted(fresh_qa.items()):
            lines.append(
                f"  p{plan_num}: verified={metrics.completion_verified} "
                f"vol_err%={metrics.volume_error_pct} wsel_err={metrics.max_wsel_error} "
                f"warn={metrics.warning_count} err={metrics.error_count} "
                f"hdf={metrics.output_hdf} msg={metrics.summary_message!r}"
            )

    retained_dirs: list[Path] = []
    for base in (dest_folder, scratch_root):
        failed_root = base / "_failed_workers"
        if failed_root.is_dir():
            retained_dirs.extend(sorted(p for p in failed_root.iterdir() if p.is_dir()))
    if retained_dirs:
        lines.append("\n--- Retained Failed Worker Directories ---")
        for rdir in retained_dirs:
            lines.append(f"  {rdir}")

    log_events = [ev for ev in events if isinstance(ev, LogEvent)]
    if log_events:
        lines.append(f"\n--- Captured Log Events (last {min(len(log_events), 30)}) ---")
        for ev in log_events[-30:]:
            prefix = f"[{ev.timestamp}] [{ev.level}]"
            if ev.worker_id is not None:
                prefix += f" [W{ev.worker_id}]"
            if ev.plan_number:
                prefix += f" [p{ev.plan_number}]"
            lines.append(f"  {prefix} {ev.text}")

    return "\n".join(lines)


def _extract_manifest_records(manifest_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Read per-plan records from the run manifest JSON."""
    raw = manifest_data.get("plans")
    if raw is None:
        raw = manifest_data.get("jobs")
    assert isinstance(raw, list), (
        f"Manifest JSON missing 'plans'/'jobs' list: {manifest_data.keys()}"
    )
    return [item for item in raw if isinstance(item, dict)]


def _assert_scratch_empty(scratch_root: Path) -> None:
    """Assert a dedicated scratch root contains no leftover run directories."""
    leftovers = sorted(p.name for p in scratch_root.iterdir()) if scratch_root.exists() else []
    assert not leftovers, f"Dedicated scratch root not empty ({scratch_root}): {leftovers}"


def _collect_live_progress(
    events: list[object], selected_plans: list[str]
) -> tuple[dict[str, dict[str, Any]], dict[str, list[PlanProgressEvent]]]:
    """Summarize progress and retain every unsteady RUNNING update before VERIFYING."""
    from ras_parallel_runner.engine._pause_state import PAUSE_STAGES

    active: dict[str, PlanState | None] = dict.fromkeys(selected_plans)
    verified: set[str] = set()
    rows: dict[str, list[PlanProgressEvent]] = {p: [] for p in selected_plans}
    running_unsteady: dict[str, list[PlanProgressEvent]] = {p: [] for p in selected_plans}
    for ev in events:
        if isinstance(ev, PlanStateEvent) and ev.plan_number in active:
            active[ev.plan_number] = ev.state
            if ev.state is PlanState.VERIFYING:
                verified.add(ev.plan_number)
        elif isinstance(ev, PlanProgressEvent) and ev.plan_number in rows:
            rows[ev.plan_number].append(ev)
            if (
                active[ev.plan_number] is PlanState.RUNNING
                and ev.plan_number not in verified
                and ev.stage == "Unsteady Flow Simulation"
            ):
                running_unsteady[ev.plan_number].append(ev)
    out: dict[str, dict[str, Any]] = {}
    for p in selected_plans:
        evs = rows[p]
        pcts = [
            round(ev.percent, 2)
            for ev in running_unsteady[p]
            if ev.percent is not None and 0.0 < ev.percent < 99.0
        ]
        head = evs[:: max(1, len(evs) // 10)][:10]
        sampled = head + ([evs[-1]] if evs and evs[-1] not in head else [])
        distinct = list(dict.fromkeys(pcts))
        out[p] = {
            "events": len(evs),
            "stages": list(dict.fromkeys(e.stage for e in evs)),
            "intermediate_sim_percents": distinct[:20],
            "intermediate_sim_distinct": len(distinct),
            "progressing": len(distinct) >= 2 and any(b > a for a, b in pairwise(pcts)),
            "geometry_events": [
                {
                    "stage": e.stage,
                    "percent": e.percent,
                    "sim_time": e.sim_time,
                    "eta_seconds": e.eta_seconds,
                }
                for e in evs
                if e.stage == _GEOMETRY_STAGE or e.stage in _LIVE_STARTUP_STAGES
            ],
            "post_processing": [
                {"stage": e.stage, "percent": e.percent, "eta_seconds": e.eta_seconds}
                for e in evs
                if e.stage in {"Post-Processor", "Floodplain Mapping"}
            ],
            "pause_events": [
                {"stage": e.stage, "percent": e.percent, "sim_time": e.sim_time}
                for e in evs
                if e.stage in PAUSE_STAGES
            ],
            "samples": [
                {"stage": e.stage, "percent": e.percent, "sim_time": e.sim_time} for e in sampled
            ],
        }
    return out, running_unsteady


def _assert_live_clock_progress(events: list[PlanProgressEvent], plan_file: Path) -> None:
    """Check each available in-window clock against the emitted simulation percent."""
    from ras_parallel_runner.engine import progress_parser

    window = progress_parser.parse_plan_simulation_window(plan_file)
    if window is None:
        return

    previous_time = window.start
    for ev in events:
        parts = ev.sim_time.split()
        if len(parts) != 2:
            continue
        sim_time = progress_parser.parse_hecras_datetime(*parts)
        if sim_time is None or not window.start <= sim_time <= window.end:
            continue
        assert sim_time >= previous_time, (
            f"Plan p{ev.plan_number} simulation clock went backwards: "
            f"{previous_time} -> {ev.sim_time!r}"
        )
        previous_time = sim_time
        if ev.percent is None:
            continue
        elapsed = (sim_time - window.start).total_seconds()
        expected = min(99.0, 100.0 * elapsed / window.total_seconds)
        # The emitted timestamp and percentage should agree to 0.01 percentage points.
        assert math.isclose(ev.percent, expected, rel_tol=0.0, abs_tol=0.01), (
            f"Plan p{ev.plan_number} simulation progress mismatch at {ev.sim_time!r}: "
            f"displayed {ev.percent:.4f}%, expected {expected:.4f}% "
            f"(plan window {window.start} to {window.end}, capped at 99%)"
        )


def _exercise_live_pause(
    batch: Any,
    params: IntegrationParams,
    progress: queue.Queue[PlanProgressEvent | BatchFinishedEvent],
) -> BatchFinishedEvent:
    """Compare the Monitor events with actual suspended RasUnsteady children."""
    import psutil

    plans = set(params.selected_plans)
    assert 1 <= len(plans) <= 2, "Live pause requires one or two long unsteady plans"
    latest: dict[str, PlanProgressEvent] = {}

    def wait_for_stage(stage: str, timeout: float, after: dict[str, float]) -> None:
        deadline = time.monotonic() + timeout
        while True:
            try:
                event = progress.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                pytest.fail(f"Timed out waiting for {stage}: {latest}")
            assert isinstance(event, PlanProgressEvent), f"Batch ended before {stage}: {latest}"
            latest[event.plan_number] = event
            assert event.stage not in {"Post-Processor", "Verifying", "Completed"}, (
                "Use longer unsteady plans for the pause exercise"
            )
            if event.stage == "Paused" and event.plan_number in after:
                # A final pre-pause sample may have arrived during the hold.
                after[event.plan_number] = event.percent or 0.0
            if all(
                p in latest
                and latest[p].stage == stage
                and (p not in after or (latest[p].percent or 0.0) > after[p])
                for p in plans
            ):
                return

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(batch.run)
        try:
            wait_for_stage(
                "Unsteady Flow Simulation", params.max_runtime_seconds, dict.fromkeys(plans, 0.0)
            )
            solvers = []
            for child in psutil.Process().children(recursive=True):
                try:
                    if child.name().casefold() == "rasunsteady.exe":
                        solvers.append(child)
                except psutil.NoSuchProcess:
                    continue  # A short-lived launcher helper may have exited.
            assert len(solvers) == len(plans)
            for _ in range(2):
                assert batch.pause_all()
                wait_for_stage("Paused", 10, {})
                assert all(child.status() == psutil.STATUS_STOPPED for child in solvers)
                cpu = [child.cpu_times()[:2] for child in solvers]
                time.sleep(1.0)  # Check that the processes stay frozen for a full second.
                assert [child.cpu_times()[:2] for child in solvers] == cpu
                assert all(child.status() == psutil.STATUS_STOPPED for child in solvers)
                before = {p: latest[p].percent or 0.0 for p in plans}
                assert batch.resume_all()
                wait_for_stage("Unsteady Flow Simulation", 12, before)
                assert all(child.status() == psutil.STATUS_RUNNING for child in solvers)
                assert all(
                    sum(child.cpu_times()[:2]) > sum(stopped)
                    for child, stopped in zip(solvers, cpu, strict=True)
                )
            return future.result(timeout=params.max_runtime_seconds)
        finally:
            if not future.done():
                batch.cancel_all()


@pytest.mark.integration
def test_parallel_real_ras_acceptance(watch_source) -> None:
    """Execute an explicit opt-in parallel batch against real HEC-RAS and verify QA/immutability."""
    if os.environ.get("RPR_RUN_INTEGRATION") != "1":
        pytest.skip(
            "Real HEC-RAS integration test is opt-in. Set RPR_RUN_INTEGRATION=1 along with "
            "RPR_PROJECT, RPR_RAS_EXE, RPR_PLANS, and RPR_TEST_ROOT (inside _scratch/) to run."
        )

    params = _load_integration_params()

    # Import engine modules only when explicitly opted in.
    from ras_parallel_runner.engine import hdf_qa, project_loader, ras_discovery, scheduler

    # Identify installation version without ever auto-accepting TCU.
    installation = ras_discovery.identify_installation(params.ras_exe)
    assert isinstance(installation.version, str) and installation.version.strip(), (
        f"identify_installation returned an empty version for {params.ras_exe}"
    )

    # 1. Check source integrity at teardown even if loading or execution fails.
    watch_source(params.project_prj.parent)

    snapshot = project_loader.load_project(params.project_prj, ras_exe=params.ras_exe)
    available_plan_numbers = {plan.plan_number for plan in snapshot.plans}
    missing_plans = [p for p in params.selected_plans if p not in available_plan_numbers]
    if missing_plans:
        pytest.fail(
            f"Requested RPR_PLANS not found in {params.project_prj.name}: "
            f"missing={missing_plans}, available={sorted(available_plan_numbers)}",
            pytrace=False,
        )

    params.test_root.mkdir(parents=True, exist_ok=True)
    dest_folder = params.test_root / "destination"
    scratch_root = params.test_root / "scratch"
    scratch_root.mkdir(parents=True, exist_ok=True)

    config = BatchConfig(
        project_prj=params.project_prj,
        ras_exe=params.ras_exe,
        ras_version=installation.version,
        selected_plans=list(params.selected_plans),
        max_workers=2,
        num_cores=2,
        output_mode=OutputMode.WORKING_COPY,
        dest_folder=dest_folder,
        scratch_root=scratch_root,
        smart_skip=False,
        dedup_geompre=False,
        keep_failed_workers=True,
        max_runtime_seconds=params.max_runtime_seconds,
    )

    events: list[object] = []
    events_lock = threading.Lock()
    require_pause = os.environ.get("RPR_REQUIRE_LIVE_PAUSE") == "1"
    progress: queue.Queue[PlanProgressEvent | BatchFinishedEvent] = queue.Queue()

    def _record_event(event: object) -> None:
        with events_lock:
            events.append(event)
            if require_pause and isinstance(event, PlanProgressEvent | BatchFinishedEvent):
                progress.put(event)

    run_started_epoch = time.time()
    batch_scheduler = scheduler.BatchScheduler(
        config=config,
        plans=snapshot.plans,
        emit=_record_event,
    )
    batch_event: BatchFinishedEvent | None = None
    fresh_qa: dict[str, PlanQaMetrics] = {}

    try:
        if require_pause:
            batch_event = _exercise_live_pause(batch_scheduler, params, progress)
        else:
            batch_event = batch_scheduler.run()
        progress_summary, running_unsteady = _collect_live_progress(events, params.selected_plans)
        progress_path = params.test_root / "live_progress.json"
        progress_path.write_text(json.dumps(progress_summary, indent=2) + "\n", encoding="utf-8")

        # 2. Verify BatchFinishedEvent emission and manifest location.
        emitted_batch_events = [ev for ev in events if isinstance(ev, BatchFinishedEvent)]
        assert len(emitted_batch_events) == 1, (
            f"Expected exactly 1 BatchFinishedEvent, got {len(emitted_batch_events)}"
        )
        assert emitted_batch_events[0] == batch_event

        assert batch_event.manifest_path is not None, (
            "BatchFinishedEvent.manifest_path is None (batch failed during preflight or setup)."
        )
        manifest_path = Path(batch_event.manifest_path).resolve()
        assert manifest_path.is_file(), f"Manifest file does not exist: {manifest_path}"
        assert _is_relative_to(manifest_path, params.test_root), (
            f"Manifest path {manifest_path} escaped RPR_TEST_ROOT {params.test_root}"
        )

        # 3. Verify scheduler summary and terminal states for every selected plan.
        acceptable_states = {PlanState.COMPLETED, PlanState.COMPLETED_WITH_WARNINGS}
        assert batch_event.summary.get("total") == len(params.selected_plans)
        assert batch_event.summary.get(PlanState.FAILED.value, 0) == 0
        assert batch_event.summary.get(PlanState.CANCELLED.value, 0) == 0
        assert batch_event.summary.get(PlanState.SKIPPED.value, 0) == 0

        finished_by_plan: dict[str, PlanFinishedEvent] = {
            ev.plan_number: ev for ev in events if isinstance(ev, PlanFinishedEvent)
        }
        assert set(finished_by_plan) == set(params.selected_plans), (
            f"PlanFinishedEvent mismatch: expected {params.selected_plans}, "
            f"got {sorted(finished_by_plan)}"
        )

        states_by_plan: dict[str, list[PlanState]] = {p: [] for p in params.selected_plans}
        for ev in events:
            if isinstance(ev, PlanStateEvent) and ev.plan_number in states_by_plan:
                states_by_plan[ev.plan_number].append(ev.state)

        for plan_num in params.selected_plans:
            finished_ev = finished_by_plan[plan_num]
            assert finished_ev.state in acceptable_states, (
                f"Plan p{plan_num} finished in unexpected state {finished_ev.state.value}: "
                f"{finished_ev.metrics.summary_message}"
            )
            seen_states = set(states_by_plan[plan_num])
            for required_stage in (
                PlanState.QUEUED,
                PlanState.STAGING,
                PlanState.RUNNING,
                PlanState.VERIFYING,
                PlanState.CONSOLIDATING,
            ):
                assert required_stage in seen_states, (
                    f"Plan p{plan_num} missing expected lifecycle state {required_stage.value}; "
                    f"observed states={states_by_plan[plan_num]}"
                )

        # 4. Verify manifest JSON contains all selected plans with verified completion.
        manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_records = _extract_manifest_records(manifest_data)
        records_by_plan = {str(rec.get("plan_number", "")).strip(): rec for rec in manifest_records}
        assert set(params.selected_plans).issubset(set(records_by_plan)), (
            f"Manifest missing selected plans: expected {params.selected_plans}, "
            f"found {sorted(records_by_plan)}"
        )
        for plan_num in params.selected_plans:
            rec = records_by_plan[plan_num]
            raw_state = str(rec.get("state", rec.get("status", ""))).strip().lower()
            assert raw_state in {s.value for s in acceptable_states}, (
                f"Manifest recorded non-completed state {raw_state!r} for plan p{plan_num}"
            )

        # 5. Independently inspect every consolidated output HDF via hdf_qa.inspect_hdf.
        resolved_dest = dest_folder.resolve()
        for plan_num in params.selected_plans:
            finished_ev = finished_by_plan[plan_num]
            expected_hdf = (resolved_dest / f"{params.project_prj.stem}.p{plan_num}.hdf").resolve()
            reported_hdf = (
                Path(finished_ev.metrics.output_hdf).resolve()
                if finished_ev.metrics.output_hdf is not None
                else expected_hdf
            )
            assert reported_hdf == expected_hdf, (
                f"Plan p{plan_num} output_hdf mismatch: reported={reported_hdf}, "
                f"expected={expected_hdf}"
            )
            assert _is_relative_to(reported_hdf, resolved_dest), (
                f"Plan p{plan_num} output HDF is outside destination folder: {reported_hdf}"
            )
            assert reported_hdf.is_file(), f"Consolidated output HDF missing: {reported_hdf}"
            assert reported_hdf.stat().st_mtime >= run_started_epoch - 2.0, (
                f"Consolidated output HDF appears stale (not freshly produced): {reported_hdf}"
            )

            qa_metrics = hdf_qa.inspect_hdf(reported_hdf)
            fresh_qa[plan_num] = qa_metrics
            assert qa_metrics.completion_verified is True, (
                f"Fresh hdf_qa.inspect_hdf did not verify completion for p{plan_num}: "
                f"{qa_metrics.summary_message}"
            )
            assert qa_metrics.error_count == 0, (
                f"Fresh hdf_qa.inspect_hdf reported {qa_metrics.error_count} errors for p{plan_num}"
            )

        # 6. Verify dedicated scratch root was emptied on clean success.
        _assert_scratch_empty(scratch_root)

        # 7. Opt-in startup, geometry, and live simulation progress checks.
        if os.environ.get("RPR_REQUIRE_LIVE_PROGRESS") == "1":
            for plan_num, summary in progress_summary.items():
                for event in summary["post_processing"]:
                    assert event["eta_seconds"] is None
                    assert event["percent"] is None or 0 < event["percent"] < 100
                for event in summary["geometry_events"]:
                    detail = f"Plan p{plan_num}: {event}; see {progress_path}"
                    if event["stage"] == _GEOMETRY_STAGE:
                        assert event["percent"] not in (0.0, 100.0), (
                            f"Geometry reported 0% or 100%: {detail}"
                        )
                        assert not event["sim_time"] and event["eta_seconds"] is None, (
                            f"Geometry reported a simulation clock or ETA: {detail}"
                        )
                    elif event["percent"] == 0.0:
                        assert event["sim_time"].strip(), (
                            f"Startup reported 0% without a simulation clock: {detail}"
                        )

            unsteady = [
                p
                for p in snapshot.plans
                if p.plan_number in params.selected_plans and not p.is_steady
            ]
            assert unsteady, "RPR_REQUIRE_LIVE_PROGRESS=1 requires at least one unsteady plan."
            for plan in unsteady:
                if plan.plan_file is not None:
                    _assert_live_clock_progress(running_unsteady[plan.plan_number], plan.plan_file)
            assert any(progress_summary[p.plan_number]["progressing"] for p in unsteady), (
                f"Expected >=2 distinct progressing 0<p<99 simulation updates before VERIFYING "
                f"for at least one unsteady plan; see {progress_path}"
            )
    except AssertionError as exc:
        diagnostics = _format_failure_diagnostics(
            params=params,
            ras_version=installation.version,
            dest_folder=dest_folder,
            scratch_root=scratch_root,
            batch_event=batch_event,
            jobs=batch_scheduler.jobs,
            events=events,
            fresh_qa=fresh_qa,
        )
        raise AssertionError(f"{exc}\n\n{diagnostics}") from exc
