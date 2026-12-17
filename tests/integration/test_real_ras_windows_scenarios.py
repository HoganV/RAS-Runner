"""Opt-in Windows acceptance scenarios for the real HEC-RAS scheduler."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

import psutil
import pytest

from ras_parallel_runner.models import (
    AffinityMode,
    BatchConfig,
    BatchFinishedEvent,
    LogEvent,
    OutputMode,
    PlanFinishedEvent,
    PlanProgressEvent,
    PlanState,
    PlanStateEvent,
    WorkerStatusEvent,
)

from ..source_integrity import assert_source_unchanged, snapshot_tree
from .test_parallel_real_ras import (
    REPO_ROOT,
    IntegrationParams,
    _assert_scratch_empty,
    _extract_manifest_records,
    _load_integration_params,
)

if TYPE_CHECKING:
    from ras_parallel_runner.engine.project_loader import ProjectSnapshot
    from ras_parallel_runner.engine.scheduler import BatchScheduler

OPT_IN = "RPR_RUN_WINDOWS_SCENARIOS"
PINNED_OPT_IN = "RPR_RUN_DISJOINT_AFFINITY"
ROOT_VAR = "RPR_SCENARIO_ROOT"
COMPLETED = {PlanState.COMPLETED, PlanState.COMPLETED_WITH_WARNINGS}
BENCHMARK_LAYOUTS = ((1, 8), (2, 4), (4, 2))

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        sys.platform != "win32" or os.environ.get(OPT_IN) != "1",
        reason=f"Requires Windows and explicit {OPT_IN}=1.",
    ),
]


@pytest.fixture(scope="module")
def scenario_params() -> Iterator[IntegrationParams]:
    from ras_parallel_runner.engine._workspace_fs import is_link_or_junction

    params = _load_integration_params(opt_in=OPT_IN, root_var=ROOT_VAR)
    assert len(params.selected_plans) == 4, "RPR_PLANS must specify exactly four plans."

    scratch = REPO_ROOT / "_scratch"
    assert not is_link_or_junction(scratch), "_scratch must be a real directory."
    assert params.test_root.is_relative_to(scratch), f"{ROOT_VAR} escaped _scratch."

    source = params.project_prj.parent
    source_before = snapshot_tree(source)

    # Reserve the empty root so a second process cannot use it at the same time.
    params.test_root.mkdir(parents=True, exist_ok=True)
    runs = params.test_root / "runs"
    runs.mkdir()
    try:
        yield replace(params, test_root=runs)
    finally:
        assert_source_unchanged(source, source_before)


def _load_sample(params: IntegrationParams, project: Path) -> ProjectSnapshot:
    from ras_parallel_runner.engine.project_loader import load_project

    snapshot = load_project(project, ras_exe=params.ras_exe)
    assert not snapshot.external_paths, f"External project paths: {snapshot.external_paths}"
    assert not snapshot.missing_files, f"Incomplete sample project: {snapshot.missing_files}"
    by_number = {plan.plan_number: plan for plan in snapshot.plans}
    assert set(params.selected_plans) <= by_number.keys(), (
        f"Selected plans {params.selected_plans} not found; found {sorted(by_number)}"
    )
    return snapshot


def _copy_project(params: IntegrationParams, run_dir: Path) -> Path:
    from ras_parallel_runner.engine._workspace_fs import safe_copy_dir_no_links

    run_dir.mkdir(parents=True)
    copy_dir = run_dir / "model"
    safe_copy_dir_no_links(params.project_prj.parent, copy_dir, skip_suffixes_cf=())
    project = copy_dir / params.project_prj.name
    for number in params.selected_plans:
        project.with_suffix(f".p{number}.hdf").unlink(missing_ok=True)
    return project


@dataclass
class BatchResult:
    manifest: Path
    plans: dict[str, PlanFinishedEvent]
    logs: list[LogEvent]
    seconds: float
    affinity_masks: tuple[tuple[int, ...], ...]
    events: list[object]


def _run_batch(
    params: IntegrationParams,
    snapshot: ProjectSnapshot,
    selected: list[str],
    *,
    workers: int = 2,
    cores: int = 2,
    dedup: bool = False,
    pinned: bool = False,
    observe: Callable[[BatchScheduler, threading.Event], None] | None = None,
) -> BatchResult:
    from ras_parallel_runner.engine.ras_discovery import identify_installation
    from ras_parallel_runner.engine.scheduler import BatchScheduler

    run_dir = snapshot.project_dir.parent
    config = BatchConfig(
        project_prj=snapshot.project_prj,
        ras_exe=params.ras_exe,
        ras_version=identify_installation(params.ras_exe).version,
        selected_plans=selected,
        max_workers=workers,
        num_cores=cores,
        output_mode=OutputMode.WORKING_COPY,
        dest_folder=run_dir / "output",
        scratch_root=run_dir / "scratch",
        smart_skip=False,
        dedup_geompre=dedup,
        keep_failed_workers=True,
        affinity_mode=AffinityMode.DISJOINT_PINNED if pinned else AffinityMode.DISABLE_OMP,
        max_runtime_seconds=params.max_runtime_seconds,
    )
    events: list[object] = []
    scheduler = BatchScheduler(config=config, plans=snapshot.plans, emit=events.append)
    done = threading.Event()
    try:
        with ThreadPoolExecutor(max_workers=1) as observer:
            observation = observer.submit(observe, scheduler, done) if observe else None
            start = time.monotonic()
            try:
                batch = scheduler.run()
            finally:
                done.set()
            elapsed = time.monotonic() - start
            if observation is not None:
                observation.result()
    finally:
        logs = [event for event in events if isinstance(event, LogEvent)]
        text = "\n".join(
            f"{event.timestamp} [{event.level}] p{event.plan_number or '-'} {event.text}"
            for event in logs
        )
        (run_dir / "scheduler.log").write_text(text + "\n", encoding="utf-8")

    assert [event for event in events if isinstance(event, BatchFinishedEvent)] == [batch]
    manifest = batch.manifest_path
    assert manifest and manifest.is_file() and manifest.resolve().is_relative_to(run_dir), (
        f"No manifest written inside {run_dir}. See {run_dir / 'scheduler.log'}."
    )
    finished = [event for event in events if isinstance(event, PlanFinishedEvent)]
    assert batch.summary["total"] == len(selected)
    assert len(finished) == len(selected)
    plans = {event.plan_number: event for event in finished}
    assert set(plans) == set(selected)
    records = _extract_manifest_records(json.loads(manifest.read_text(encoding="utf-8")))
    assert {record["plan_number"]: record["state"] for record in records} == {
        number: plan.state.value for number, plan in plans.items()
    }
    return BatchResult(manifest, plans, logs, elapsed, scheduler.config.affinity_masks, events)


def _verify_completed(result: BatchResult, snapshot: ProjectSnapshot, expected: list[str]) -> None:
    from ras_parallel_runner.engine.hdf_qa import inspect_hdf

    assert {number for number, plan in result.plans.items() if plan.state in COMPLETED} == set(
        expected
    ), f"Unexpected terminal plan states; see {result.manifest}"
    for number in expected:
        plan = result.plans[number]
        hdf = snapshot.project_dir.parent / "output" / f"{snapshot.project_prj.stem}.p{number}.hdf"
        assert plan.metrics.output_hdf == hdf and hdf.is_file()
        qa = inspect_hdf(hdf)
        assert qa.completion_verified and qa.error_count == 0, (hdf, qa.summary_message)


def _verify_shared_geometry_progress(
    result: BatchResult, members: list[str], report_path: Path
) -> None:
    starts = []
    handoffs = []
    assignments = set()
    for number in members:
        states = [
            (index, event)
            for index, event in enumerate(result.events)
            if isinstance(event, PlanStateEvent) and event.plan_number == number
        ]
        preprocessing = [
            index
            for index, (_, event) in enumerate(states)
            if event.state is PlanState.PREPROCESSING
        ]
        assert len(preprocessing) == 1, f"Expected one shared preprocessing phase for p{number}"
        position = preprocessing[0]
        start, entry = states[position]
        assert position + 1 < len(states), f"Missing shared geometry handoff for p{number}"
        end, handoff = states[position + 1]
        assert handoff.state is PlanState.QUEUED and handoff.worker_id is None, handoff
        if entry.worker_id is not None:
            assignments.add((number, entry.worker_id))
        starts.append(start)
        handoffs.append(end)

    phase = result.events[min(starts) : max(handoffs)]
    progress = [
        event
        for event in phase
        if isinstance(event, PlanProgressEvent) and event.plan_number in members
    ]
    report_path.write_text(
        json.dumps([asdict(event) for event in progress], indent=2) + "\n", encoding="utf-8"
    )
    assert len(assignments) == 1, f"Expected one assigned representative; got {assignments}"
    assert {
        (event.plan_number, event.worker_id)
        for event in phase
        if isinstance(event, WorkerStatusEvent) and event.plan_number in members
    } == assignments
    assert {(event.plan_number, event.worker_id) for event in progress} == assignments
    # Changing only the percentage in a repeated label doesn't count as a new stage.
    stages = {
        re.sub(r"\d+(?:\.\d+)?\s*%", "", event.stage).strip().casefold() for event in progress
    }
    assert len(stages - {""}) >= 2, f"Expected distinct geometry stages; see {report_path}"
    for event in progress:
        assert not event.sim_time and event.eta_seconds is None, event
        assert event.percent is None or round(event.percent) < 100, event


def test_phase0_shared_geometry(scenario_params: IntegrationParams) -> None:
    params = scenario_params
    project = _copy_project(params, params.test_root / "phase0")
    # Remove only disposable preprocessed tables/run-geom files; keep .g01.hdf because
    # it may store authored land-cover associations. Missing .c01 triggers Phase-0 preprocessing.
    for suffix in (".c01", ".x01"):
        project.with_suffix(suffix).unlink(missing_ok=True)
    snapshot = _load_sample(params, project)
    assert {
        plan.geometry_number for plan in snapshot.plans if plan.plan_number in params.selected_plans
    } == {"01"}, "All four selected plans must share geometry g01."
    result = _run_batch(params, snapshot, params.selected_plans, dedup=True)
    _verify_shared_geometry_progress(
        result, params.selected_plans, project.parent.parent / "geometry-progress.json"
    )
    _verify_completed(result, snapshot, params.selected_plans)
    _assert_scratch_empty(snapshot.project_dir.parent / "scratch")
    cached = [event.text for event in result.logs if "Cached shared geometry g01" in event.text]
    assert len(cached) == 1, f"Expected one successful Phase-0 cache build; see {result.manifest}"
    assert not any("without geometry cache" in event.text for event in result.logs), (
        f"A plan had to fall back to independent geometry processing; see {result.manifest}"
    )

    import h5py

    from ras_parallel_runner.engine._copyback import geometry_associations
    from ras_parallel_runner.engine.geom_dedup import _geometry_files, _needs_preprocessing
    from ras_parallel_runner.engine.hdf_qa import _read_compute_messages

    # Validate the final working copy, not just the private preprocessor cache.
    published = result.manifest.parent / project.name
    geometry = _geometry_files(published, "g01")
    assert not _needs_preprocessing(*geometry), f"Published geometry not reusable: {published}"
    original = project.with_suffix(".g01.hdf")
    if original.is_file():
        assert geometry_associations(original).items() <= geometry_associations(geometry[1]).items()

    # Guard against silent native re-preprocessing on seeded plans via version-agnostic
    # preprocessor rows only; do not rely on the unrelated "Completing Geometry, Flow and Plan"
    # row, which still appears when shared geometry is reused.
    for number in params.selected_plans:
        hdf = result.plans[number].metrics.output_hdf
        assert hdf is not None
        with h5py.File(hdf, "r") as handle:
            messages = _read_compute_messages(handle)
        assert messages.strip(), f"Empty HDF compute messages for p{number}: {hdf}"
        reprocessed = [
            line.strip()
            for line in messages.splitlines()
            if any(
                marker in line.casefold()
                for marker in ("geometric preprocessor", "preprocessing geometry")
            )
        ]
        assert not reprocessed, f"Seeded plan p{number} ran geometry preprocessing: {reprocessed}"


def test_one_broken_flow_retains_worker(scenario_params: IntegrationParams) -> None:
    params = scenario_params
    project = _copy_project(params, params.test_root / "failure")
    snapshot = _load_sample(params, project)
    broken_number = params.selected_plans[-1]
    broken = next(plan for plan in snapshot.plans if plan.plan_number == broken_number)
    flow_tag = f"u{broken.flow_number}"
    flow = project.with_suffix(f".{flow_tag}")
    assert not broken.is_steady and flow in broken.input_files and flow.is_file(), (
        f"Last selected plan p{broken_number} must use a local unsteady flow file."
    )
    assert all(
        flow not in plan.input_files
        for plan in snapshot.plans
        if plan.plan_number in params.selected_plans[:-1]
    ), f"Broken flow {flow.name} must be unique among selected plans."

    invalid_flow = b"Deliberately invalid unsteady flow file for Windows validation\r\n"
    flow.with_suffix(f".{flow_tag}.hdf").unlink(missing_ok=True)
    snapshot = _load_sample(params, project)
    flow.write_bytes(invalid_flow)

    result = _run_batch(params, snapshot, params.selected_plans)
    _verify_completed(result, snapshot, params.selected_plans[:-1])
    failed = result.plans[broken_number]
    assert failed.state is PlanState.FAILED and not failed.metrics.completion_verified
    assert failed.metrics.output_hdf is None
    assert not (project.parent.parent / "output" / f"{project.stem}.p{broken_number}.hdf").exists()
    retained = failed.metrics.retained_worker_dir
    assert retained and retained.is_dir() and retained.resolve().is_relative_to(params.test_root)
    assert retained.parent.name == "_failed_workers"
    assert (retained / flow.name).read_bytes() == invalid_flow
    scratch = (project.parent.parent / "scratch").resolve()
    retained_res = retained.resolve()
    assert retained_res.is_relative_to(scratch)
    assert [p.resolve() for p in scratch.iterdir()] == [retained_res.parent.parent]
    assert [p.resolve() for p in retained_res.parent.parent.iterdir()] == [retained_res.parent]
    assert [p.resolve() for p in retained_res.parent.iterdir()] == [retained_res]
    error_tail = failed.metrics.compute_messages_tail or [
        event.text
        for event in result.logs
        if event.plan_number == broken_number and event.level.upper() == "ERROR"
    ]
    assert any(line.strip() for line in error_tail), f"No readable error tail in {result.manifest}"
    (snapshot.project_dir.parent / "failure-tail.txt").write_text(
        "\n".join(error_tail[-20:]) + "\n", encoding="utf-8"
    )


def _is_solver(name: str) -> bool:
    lower = name.casefold()
    return lower == "ras.exe" or (
        lower.endswith(".exe") and lower.startswith(("rasunsteady", "rasgeompreprocess"))
    )


def _solver_descendants() -> Iterator[psutil.Process]:
    for process in psutil.Process().children(recursive=True):
        try:
            if _is_solver(process.name()):
                yield process
        except psutil.NoSuchProcess:
            continue


def _system_solver_ids() -> set[tuple[int, float]]:
    """Identify existing solvers by PID and creation time, even after reparenting."""
    solvers = set()
    for process in psutil.process_iter(["name"]):
        if _is_solver(process.info["name"] or ""):
            try:
                solvers.add((process.pid, psutil.Process(process.pid).create_time()))
            except psutil.NoSuchProcess:
                continue
    return solvers


def test_mid_run_cancellation(scenario_params: IntegrationParams) -> None:
    params = scenario_params
    run_dir = params.test_root / "cancel"
    snapshot = _load_sample(params, _copy_project(params, run_dir))
    selected = params.selected_plans[:2]
    baseline = _system_solver_ids()

    def cancel_during_compute(scheduler: BatchScheduler, done: threading.Event) -> None:
        running_since = None
        while not done.wait(0.1):
            active = {job.plan_number for job in scheduler.jobs if job.state is PlanState.RUNNING}
            descendants = [proc.pid for proc in _solver_descendants()]
            if not set(selected) <= active or not descendants:
                running_since = None
                continue
            now = time.monotonic()
            if running_since is None:
                running_since = now
            if now - running_since >= 3.0:
                scheduler.cancel_all()
                (run_dir / "cancel-processes.json").write_text(
                    json.dumps({"plans": selected, "solver_pids_at_cancel": descendants}, indent=2),
                    encoding="utf-8",
                )
                return
        pytest.fail(
            "Sample must keep both plans running with a live solver for at least 3 seconds."
        )

    try:
        result = _run_batch(params, snapshot, selected, observe=cancel_during_compute)
    finally:
        leftovers = _system_solver_ids() - baseline
        assert not leftovers, f"New HEC-RAS solver processes still alive: {sorted(leftovers)}"
    assert all(plan.state is PlanState.CANCELLED for plan in result.plans.values())
    assert all(plan.metrics.output_hdf is None for plan in result.plans.values())
    assert not list((run_dir / "output").glob(f"{snapshot.project_prj.stem}.p*.hdf"))
    _assert_scratch_empty(run_dir / "scratch")


def _observe_affinity(scheduler: BatchScheduler, done: threading.Event) -> None:
    observed: set[tuple[int, ...]] = set()
    while not done.wait(0.1):
        for process in _solver_descendants():
            try:
                observed.add(tuple(sorted(process.cpu_affinity())))
            except psutil.NoSuchProcess:
                continue
    config = scheduler.config
    masks = config.affinity_masks
    assert len(masks) == config.max_workers
    assert all(len(mask) == config.num_cores for mask in masks)
    assert len({cpu for mask in masks for cpu in mask}) == config.total_solver_cores
    expected = {tuple(sorted(mask)) for mask in masks}
    assert observed == expected, (
        f"Expected live HEC-RAS affinity masks {sorted(expected)}, observed {sorted(observed)}."
    )


@pytest.mark.parametrize(
    "pinned",
    [
        pytest.param(False, id="default"),
        pytest.param(
            True,
            id="disjoint",
            marks=pytest.mark.skipif(
                os.environ.get(PINNED_OPT_IN) != "1", reason=f"Requires {PINNED_OPT_IN}=1."
            ),
        ),
    ],
)
def test_throughput_benchmark(scenario_params: IntegrationParams, pinned: bool) -> None:
    params = scenario_params
    assert (psutil.cpu_count(logical=False) or 0) >= 8, "Benchmark requires eight physical cores."
    mode = "disjoint" if pinned else "default"
    report: list[dict[str, object]] = []
    baseline_seconds = None
    for workers, cores in BENCHMARK_LAYOUTS:
        layout = f"{workers}x{cores}"
        project = _copy_project(params, params.test_root / f"bench-{mode}-{layout}")
        snapshot = _load_sample(params, project)
        result = _run_batch(
            params,
            snapshot,
            params.selected_plans,
            workers=workers,
            cores=cores,
            pinned=pinned,
            observe=_observe_affinity if pinned else None,
        )
        _verify_completed(result, snapshot, params.selected_plans)
        _assert_scratch_empty(snapshot.project_dir.parent / "scratch")
        baseline_seconds = result.seconds if baseline_seconds is None else baseline_seconds
        report.append(
            {
                "layout": layout,
                "wall_seconds": result.seconds,
                "speedup_over_1x8": baseline_seconds / result.seconds,
                "affinity_masks": result.affinity_masks,
                "manifest": str(result.manifest),
            }
        )
    report_path = params.test_root / f"benchmark-{mode}.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Throughput benchmark ({mode}): {report_path}")
