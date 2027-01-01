"""Unit tests for the dynamic parallel batch scheduler (fake-injected, no HEC-RAS)."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from ras_parallel_runner.engine.scheduler import (
    BatchScheduler,
    _existing_hdf_is_current,
    build_retry_config,
    order_jobs,
    select_retry_plans,
)
from ras_parallel_runner.models import (
    AffinityMode,
    BatchConfig,
    BatchFinishedEvent,
    CopybackBlockedEvent,
    ExistingResultStatus,
    LogEvent,
    OutputMode,
    PlanDescriptor,
    PlanFinishedEvent,
    PlanJob,
    PlanProgressEvent,
    PlanQaMetrics,
    PlanState,
    PlanStateEvent,
    QueueOrder,
    WorkerStatusEvent,
)

# ---------------------------------------------------------------------------
# Synthetic Project & Fake Dependencies
# ---------------------------------------------------------------------------


def make_project(
    tmp_path: Path,
    plan_numbers: list[str],
    *,
    create_plan_files: bool = True,
    existing_hdfs: dict[str, ExistingResultStatus] | None = None,
    runtimes: dict[str, float | None] | None = None,
    steady_plans: set[str] | None = None,
) -> tuple[Path, Path, list[PlanDescriptor]]:
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    prj = project_dir / "Demo.prj"
    prj.write_text("Proj Title=Demo\n", encoding="utf-8")

    exe = tmp_path / "bin" / "Ras.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text("fake-ras-exe", encoding="utf-8")

    existing_map = existing_hdfs or {}
    runtime_map = runtimes or {}
    steady_set = steady_plans or set()

    descriptors: list[PlanDescriptor] = []
    for num in plan_numbers:
        is_steady = num in steady_set
        plan_file = project_dir / f"Demo.p{num}"
        geom_file = project_dir / f"Demo.g{num}"
        flow_file = project_dir / f"Demo.{'f' if is_steady else 'u'}{num}"
        if create_plan_files:
            plan_file.write_text(f"Plan Title=Plan {num}\n", encoding="utf-8")
            geom_file.write_text("Geom Title=G\n", encoding="utf-8")
            flow_file.write_text("Flow Title=F\n", encoding="utf-8")

        status = existing_map.get(num, ExistingResultStatus.MISSING)
        hdf_file = project_dir / f"Demo.p{num}.hdf"
        if status is not ExistingResultStatus.MISSING:
            hdf_file.write_bytes(b"fake-existing-hdf")

        descriptors.append(
            PlanDescriptor(
                plan_number=num,
                plan_title=f"Plan {num}",
                short_id=f"P{num}",
                geometry_number=num,
                flow_number=num,
                is_steady=is_steady,
                existing_status=status,
                prior_runtime_seconds=runtime_map.get(num),
                plan_file=plan_file,
                hdf_file=hdf_file if status is not ExistingResultStatus.MISSING else None,
            )
        )
    return prj, exe, descriptors


def make_config(
    prj: Path, exe: Path, selected_plans: list[str], **overrides: Any
) -> BatchConfig:
    defaults: dict[str, Any] = {
        "project_prj": prj,
        "ras_exe": exe,
        "ras_version": "6.6",
        "selected_plans": list(selected_plans),
        "max_workers": 2,
        "num_cores": 2,
        "output_mode": OutputMode.WORKING_COPY,
        "scratch_root": prj.parent.parent / "scratch",
        "queue_order": QueueOrder.TABLE_ORDER,
        "smart_skip": False,
        "dedup_geompre": False,
        "clear_geompre": False,
        "force_geompre": False,
        "keep_failed_workers": True,
        "affinity_mode": AffinityMode.DISABLE_OMP,
    }
    defaults.update(overrides)
    return BatchConfig(**defaults)


class FakeWorkspace:
    """Thread-safe fake implementing ``WorkspaceManagerProtocol``."""

    def __init__(
        self,
        config: BatchConfig,
        *,
        prepare_warnings: list[str] | None = None,
        prepare_error: Exception | None = None,
        stage_errors: dict[str, Exception] | None = None,
        consolidate_errors: dict[str, Exception] | None = None,
        retain_errors: dict[str, Exception] | None = None,
        cleanup_errors: dict[int, Exception] | None = None,
        close_error: Exception | None = None,
        call_log: list[tuple[str, str]] | None = None,
    ) -> None:
        self.config = config
        self.destination = config.scratch_root / "working_copy"
        self.run_dir = config.scratch_root / "run_001"
        self._prepare_warnings = list(prepare_warnings or [])
        self._prepare_error = prepare_error
        self._stage_errors = dict(stage_errors or {})
        self._consolidate_errors = dict(consolidate_errors or {})
        self._retain_errors = dict(retain_errors or {})
        self._cleanup_errors = dict(cleanup_errors or {})
        self._close_error = close_error
        self._call_log = call_log if call_log is not None else []

        self.lock = threading.Lock()
        self.closed = False
        self.consolidated: list[tuple[int, str]] = []
        self.retained: list[tuple[int, str, Path]] = []
        self.cleaned: list[int] = []

    def prepare(self) -> list[str]:
        with self.lock:
            self._call_log.append(("prepare", ""))
        if self._prepare_error is not None:
            raise self._prepare_error
        self.destination.mkdir(parents=True, exist_ok=True)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        return list(self._prepare_warnings)

    def stage(self, worker_id: int, plan: PlanDescriptor) -> Path:
        with self.lock:
            self._call_log.append(("stage", plan.plan_number))
        if plan.plan_number in self._stage_errors:
            raise self._stage_errors[plan.plan_number]
        slot_dir = self.run_dir / f"w{worker_id:02d}"
        slot_dir.mkdir(parents=True, exist_ok=True)
        staged_prj = slot_dir / self.config.project_prj.name
        staged_prj.write_text("Proj Title=Staged\n", encoding="utf-8")
        return staged_prj

    def consolidate(self, worker_id: int, plan: PlanDescriptor) -> Path:
        with self.lock:
            self._call_log.append(("consolidate", plan.plan_number))
            self.consolidated.append((worker_id, plan.plan_number))
        if plan.plan_number in self._consolidate_errors:
            raise self._consolidate_errors[plan.plan_number]
        src = self.run_dir / f"w{worker_id:02d}" / (
            f"{self.config.project_prj.stem}.p{plan.plan_number}.hdf"
        )
        dst = self.destination / src.name
        dst.write_bytes(src.read_bytes())
        return dst

    def retain(self, worker_id: int, plan: PlanDescriptor) -> Path:
        with self.lock:
            self._call_log.append(("retain", plan.plan_number))
        if plan.plan_number in self._retain_errors:
            raise self._retain_errors[plan.plan_number]
        retained_dir = self.run_dir / "retained" / f"w{worker_id:02d}_p{plan.plan_number}"
        retained_dir.mkdir(parents=True, exist_ok=True)
        src = self.run_dir / f"w{worker_id:02d}" / (
            f"{self.config.project_prj.stem}.p{plan.plan_number}.hdf"
        )
        if src.is_file():
            (retained_dir / src.name).write_bytes(src.read_bytes())
        with self.lock:
            self.retained.append((worker_id, plan.plan_number, retained_dir))
        return retained_dir

    def cleanup(self, worker_id: int) -> None:
        with self.lock:
            self._call_log.append(("cleanup", f"w{worker_id}"))
            self.cleaned.append(worker_id)
        if worker_id in self._cleanup_errors:
            raise self._cleanup_errors[worker_id]
        slot_dir = self.run_dir / f"w{worker_id:02d}"
        if slot_dir.exists():
            for child in slot_dir.iterdir():
                if child.is_file():
                    child.unlink()

    def close(self) -> None:
        with self.lock:
            self._call_log.append(("close", ""))
            self.closed = True
        if self._close_error is not None:
            raise self._close_error


class FakeManifestWriter:
    """Thread-safe fake verifying serialized incremental writes and failure modes."""

    def __init__(
        self,
        config: BatchConfig,
        destination: Path,
        jobs: list[PlanJob],
        *,
        fail_on_calls: set[int] | None = None,
        write_partial_on_fail: bool = False,
    ) -> None:
        self.path = destination / "ras_parallel_manifest.json"
        self._jobs = jobs
        self._fail_on_calls = set(fail_on_calls or set())
        self._write_partial_on_fail = write_partial_on_fail
        self._guard = threading.Lock()
        self._active = 0
        self.overlap_detected = False
        self.calls = 0
        self.successful_writes = 0

    def write(self) -> None:
        with self._guard:
            self._active += 1
            if self._active > 1:
                self.overlap_detected = True
            self.calls += 1
            call_idx = self.calls
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if call_idx in self._fail_on_calls:
                if self._write_partial_on_fail:
                    self.path.write_text('{"partial": ', encoding="utf-8")
                raise OSError(f"Simulated manifest failure on call #{call_idx}")
            self.path.write_text(
                f'{{"plans": {len(self._jobs)}}}', encoding="utf-8"
            )
            with self._guard:
                self.successful_writes += 1
        finally:
            with self._guard:
                self._active -= 1


    def retry_write(self) -> None:
        self.write()


class FakeRunner:
    """Configurable fake ``PlanRunnerProtocol``."""

    def __init__(
        self,
        *,
        on_run: Callable[
            [BatchConfig, PlanDescriptor, Path, int, Callable[[object], None], threading.Event],
            None,
        ]
        | None = None,
        create_hdf: bool = True,
        call_log: list[tuple[str, str]] | None = None,
    ) -> None:
        self._on_run = on_run
        self._create_hdf = create_hdf
        self._call_log = call_log if call_log is not None else []
        self.lock = threading.Lock()
        self.active = 0
        self.peak_active = 0
        self.started_order: list[str] = []
        self.worker_assignments: dict[str, int] = {}
        self.attempts: dict[str, int] = {}

    def run(
        self,
        config: BatchConfig,
        plan: PlanDescriptor,
        staged_prj: Path,
        worker_id: int,
        emit: Callable[[object], None],
        cancel: threading.Event,
    ) -> None:
        with self.lock:
            self.active += 1
            self.peak_active = max(self.peak_active, self.active)
            self.started_order.append(plan.plan_number)
            self.worker_assignments[plan.plan_number] = worker_id
            self.attempts[plan.plan_number] = self.attempts.get(plan.plan_number, 0) + 1
            self._call_log.append(("run", plan.plan_number))
        try:
            if self._on_run is not None:
                self._on_run(config, plan, staged_prj, worker_id, emit, cancel)
            if self._create_hdf and not cancel.is_set():
                hdf = staged_prj.with_name(f"{staged_prj.stem}.p{plan.plan_number}.hdf")
                hdf.write_bytes(f"hdf-{plan.plan_number}".encode())
        finally:
            with self.lock:
                self.active -= 1


class EventCollector:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.events: list[object] = []

    def __call__(self, event: object) -> None:
        with self._lock:
            self.events.append(event)

    def of_type(self, cls: type) -> list[Any]:
        with self._lock:
            return [ev for ev in self.events if isinstance(ev, cls)]


def ok_tcu(_exe: Path, _version: str) -> tuple[bool, str]:
    return True, "TCU accepted"


def make_inspector(
    *,
    per_plan: dict[str, PlanQaMetrics] | None = None,
    errors: dict[str, Exception] | None = None,
    call_log: list[tuple[str, str]] | None = None,
) -> Callable[..., PlanQaMetrics]:
    def _inspect(
        path: Path,
        *,
        max_vol_error_pct_warn: float = 1.0,
        max_wsel_error_warn: float = 0.1,
    ) -> PlanQaMetrics:
        _ = (max_vol_error_pct_warn, max_wsel_error_warn)
        plan_num = path.stem.rsplit(".p", 1)[-1]
        if call_log is not None:
            call_log.append(("inspect", plan_num))
        if errors and plan_num in errors:
            raise errors[plan_num]
        if per_plan and plan_num in per_plan:
            return per_plan[plan_num]
        return PlanQaMetrics(
            completion_verified=True,
            wall_seconds=0.1,
            volume_error_pct=0.05,
            max_wsel_error=0.01,
            summary_message="Complete Process",
        )

    return _inspect


def classify_qa(metrics: PlanQaMetrics, config: BatchConfig) -> PlanState:
    if not metrics.completion_verified or metrics.error_count > 0:
        return PlanState.FAILED
    if (
        (
            metrics.volume_error_pct is not None
            and metrics.volume_error_pct > config.max_vol_error_pct_warn
        )
        or (
            metrics.max_wsel_error is not None
            and metrics.max_wsel_error > config.max_wsel_error_warn
        )
        or metrics.warning_count > 0
    ):
        return PlanState.COMPLETED_WITH_WARNINGS
    return PlanState.COMPLETED


def make_scheduler(
    config: BatchConfig,
    descriptors: list[PlanDescriptor],
    *,
    emit: Callable[[object], None] | None = None,
    tcu_checker: Any = ok_tcu,
    workspace_factory: Any = FakeWorkspace,
    runner: Any = None,
    runner_factory: Any = None,
    hdf_inspector: Any = None,
    qa_classifier: Any = classify_qa,
    manifest_factory: Any = FakeManifestWriter,
    max_retries: int = 0,
) -> tuple[BatchScheduler, EventCollector]:
    collector = emit if isinstance(emit, EventCollector) else EventCollector()
    if runner is None and runner_factory is None:
        runner = FakeRunner()
    sched = BatchScheduler(
        config=config,
        plans=descriptors,
        emit=emit or collector,
        tcu_checker=tcu_checker,
        workspace_factory=workspace_factory,
        runner=runner,
        runner_factory=runner_factory,
        hdf_inspector=hdf_inspector or make_inspector(),
        qa_classifier=qa_classifier,
        manifest_factory=manifest_factory,
        max_retries=max_retries,
    )
    return sched, collector


def assert_all_finalized_once(
    events: EventCollector,
    result: BatchFinishedEvent,
    expected_plans: list[str],
    expected_state: PlanState | None = None,
) -> list[PlanFinishedEvent]:
    """Assert single final BatchFinishedEvent, zero pending, and one PlanFinishedEvent/plan."""
    batch_events = events.of_type(BatchFinishedEvent)
    assert len(batch_events) == 1
    assert events.events[-1] == result
    assert result.summary[PlanState.PENDING.value] == 0
    assert result.summary["total"] == len(expected_plans)

    finished = events.of_type(PlanFinishedEvent)
    assert sorted(ev.plan_number for ev in finished) == sorted(expected_plans)
    if expected_state is not None:
        assert all(ev.state is expected_state for ev in finished)
        assert result.summary[expected_state.value] == len(expected_plans)
    return finished


# ---------------------------------------------------------------------------
# 1. Concurrency Bounds & Dynamic Work-Stealing (Deterministic, No Sleeps)
# ---------------------------------------------------------------------------


def test_max_workers_concurrency_bound_and_serialized_manifest(tmp_path: Path) -> None:
    plans = [f"{i:02d}" for i in range(1, 7)]
    prj, exe, desc = make_project(tmp_path, plans)
    cfg = make_config(prj, exe, plans, max_workers=3)

    # Barrier guarantees all 3 workers run simultaneously without wall-clock sleep.
    first_wave = threading.Barrier(3, timeout=10.0)
    wave_lock = threading.Lock()
    wave_entered = 0
    ws_box: list[FakeWorkspace] = []
    mf_box: list[FakeManifestWriter] = []

    def _run_hook(
        _cfg: BatchConfig,
        plan: PlanDescriptor,
        _staged: Path,
        worker_id: int,
        emit: Callable[[object], None],
        _cancel: threading.Event,
    ) -> None:
        nonlocal wave_entered
        emit(
            PlanProgressEvent(
                plan_number=plan.plan_number,
                worker_id=worker_id,
                stage="Unsteady",
                percent=50.0,
                sim_time="01JAN2026 12:00",
                eta_seconds=1.5,
            )
        )
        with wave_lock:
            join_barrier = wave_entered < 3
            if join_barrier:
                wave_entered += 1
        if join_barrier:
            first_wave.wait()

    runner = FakeRunner(on_run=_run_hook)
    sched, events = make_scheduler(
        cfg,
        desc,
        runner=runner,
        workspace_factory=lambda c: (ws_box.append(FakeWorkspace(c)) or ws_box[-1]),
        manifest_factory=lambda c, d, j: (
            mf_box.append(FakeManifestWriter(c, d, j)) or mf_box[-1]
        ),
    )

    result = sched.run()

    assert runner.peak_active == 3
    assert_all_finalized_once(events, result, plans, PlanState.COMPLETED)
    assert result.manifest_path == mf_box[0].path
    assert not mf_box[0].overlap_detected
    assert mf_box[0].successful_writes >= len(plans) + 2
    progress_events = events.of_type(PlanProgressEvent)
    assert sum(1 for ev in progress_events if ev.stage == "Unsteady") == len(plans)
    cleanup_progress = [ev for ev in progress_events if ev.stage == "Cleaning up"]
    assert len(cleanup_progress) == len(plans)
    assert all(ev.percent is None and ev.eta_seconds is None for ev in cleanup_progress)
    assert (
        sum(1 for ev in events.of_type(WorkerStatusEvent) if ev.status_text == "Cleaning up")
        == len(plans)
    )
    assert any(
        ev.level == "INFO" and "Cleaning up scratch workspace" in ev.text
        for ev in events.of_type(LogEvent)
    )
    assert ws_box[0].closed is True
    assert len(ws_box[0].consolidated) == len(plans)


def test_dynamic_work_stealing_on_skewed_durations(tmp_path: Path) -> None:
    plans = ["01", "02", "03", "04", "05"]
    prj, exe, desc = make_project(tmp_path, plans)
    cfg = make_config(prj, exe, plans, max_workers=2)

    p01_started = threading.Event()
    release_p01 = threading.Event()
    fast_done: list[str] = []
    fast_lock = threading.Lock()

    def _run_hook(_c: Any, plan: PlanDescriptor, *_rest: Any) -> None:
        if plan.plan_number == "01":
            p01_started.set()
            assert release_p01.wait(timeout=10.0)
        else:
            assert p01_started.wait(timeout=10.0)
            with fast_lock:
                fast_done.append(plan.plan_number)
                if len(fast_done) == 4:
                    release_p01.set()

    runner = FakeRunner(on_run=_run_hook)
    sched, events = make_scheduler(cfg, desc, runner=runner)
    result = sched.run()

    assert_all_finalized_once(events, result, plans, PlanState.COMPLETED)
    p01_worker = runner.worker_assignments["01"]
    assert {runner.worker_assignments[n] for n in ("02", "03", "04", "05")} == {3 - p01_worker}


# ---------------------------------------------------------------------------
# 2. Queue Ordering & Smart Skip
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("order", "expected"),
    [
        (QueueOrder.TABLE_ORDER, ["01", "02", "03", "04", "05"]),
        (QueueOrder.LONGEST_FIRST, ["03", "01", "05", "02", "04"]),
        (QueueOrder.SHORTEST_FIRST, ["02", "01", "05", "03", "04"]),
    ],
)
def test_queue_ordering_modes(tmp_path: Path, order: QueueOrder, expected: list[str]) -> None:
    plans = ["01", "02", "03", "04", "05"]
    runtimes = {"01": 60.0, "02": 10.0, "03": 300.0, "04": None, "05": 60.0}
    prj, exe, desc = make_project(tmp_path, plans, runtimes=runtimes)

    assert [j.plan_number for j in order_jobs([PlanJob(d, True) for d in desc], order)] == expected

    runner = FakeRunner()
    sched, events = make_scheduler(
        make_config(prj, exe, plans, max_workers=1, queue_order=order), desc, runner=runner
    )
    result = sched.run()
    assert_all_finalized_once(events, result, plans, PlanState.COMPLETED)
    assert runner.started_order == expected


def test_smart_skip_skips_only_verified_current_plans(tmp_path: Path) -> None:
    plans = ["01", "02", "03", "04", "05", "06", "07"]
    prj, exe, desc = make_project(
        tmp_path,
        plans,
        existing_hdfs={
            "01": ExistingResultStatus.COMPLETE,  # current + verified -> SKIP
            "02": ExistingResultStatus.COMPLETE,  # newer .u02 -> RUN
            "03": ExistingResultStatus.COMPLETE,  # inspector unverified -> RUN
            "04": ExistingResultStatus.STALE,  # stale -> RUN
            "05": ExistingResultStatus.INCOMPLETE,  # incomplete -> RUN
            "06": ExistingResultStatus.COMPLETE,  # inspector raises -> RUN
            "07": ExistingResultStatus.COMPLETE,  # steady newer .f07 -> RUN
        },
        steady_plans={"07"},
    )
    now = time.time()
    for n in ("01", "03", "06"):
        os.utime(prj.parent / f"Demo.p{n}.hdf", (now + 20, now + 20))
    os.utime(prj.parent / "Demo.p02.hdf", (now - 100, now - 100))
    os.utime(prj.parent / "Demo.u02", (now + 20, now + 20))
    os.utime(prj.parent / "Demo.p07.hdf", (now - 100, now - 100))
    os.utime(prj.parent / "Demo.f07", (now + 20, now + 20))

    def _inspector(path: Path, **_kw: Any) -> PlanQaMetrics:
        plan_num = path.stem.rsplit(".p", 1)[-1]
        if path.parent == prj.parent and plan_num == "03":
            return PlanQaMetrics(completion_verified=False, summary_message="Incomplete HDF")
        if path.parent == prj.parent and plan_num == "06":
            raise OSError("Corrupt HDF header")
        return PlanQaMetrics(completion_verified=True, wall_seconds=0.1, summary_message="OK")

    runner = FakeRunner()
    sched, events = make_scheduler(
        make_config(prj, exe, plans, smart_skip=True), desc, runner=runner, hdf_inspector=_inspector
    )
    result = sched.run()

    assert_all_finalized_once(events, result, plans)
    assert result.summary[PlanState.SKIPPED.value] == 1
    assert result.summary[PlanState.COMPLETED.value] == 6
    assert set(runner.started_order) == {"02", "03", "04", "05", "06", "07"}


def test_smart_skip_bypassed_on_clear_geompre_and_no_workers_when_all_skipped(
    tmp_path: Path,
) -> None:
    prj, exe, desc = make_project(
        tmp_path, ["01"], existing_hdfs={"01": ExistingResultStatus.COMPLETE}
    )
    now = time.time()
    os.utime(prj.parent / "Demo.p01.hdf", (now + 20, now + 20))

    # Bypassed when clear_geompre=True
    runner1 = FakeRunner()
    sched1, events1 = make_scheduler(
        make_config(prj, exe, ["01"], max_workers=1, smart_skip=True, clear_geompre=True),
        desc,
        runner=runner1,
    )
    res1 = sched1.run()
    assert_all_finalized_once(events1, res1, ["01"], PlanState.COMPLETED)
    assert runner1.started_order == ["01"]

    # All skipped -> zero workers spawned
    runner2 = FakeRunner()
    sched2, events2 = make_scheduler(
        make_config(prj, exe, ["01"], max_workers=1, smart_skip=True), desc, runner=runner2
    )
    res2 = sched2.run()
    assert_all_finalized_once(events2, res2, ["01"], PlanState.SKIPPED)
    assert runner2.started_order == []
    assert events2.of_type(WorkerStatusEvent) == []


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing")
def test_in_place_blocks_reader_denying_only_replacement_before_start(tmp_path: Path) -> None:
    import _winapi

    from ras_parallel_runner.engine.workspace import WorkspaceManager

    prj, exe, plans = make_project(tmp_path, ["01"])
    prj.with_suffix(".p01").write_text("Plan Title=Plan 01\nGeom File=g01\nFlow File=u01\n")
    cfg = make_config(
        prj, exe, ["01"], output_mode=OutputMode.IN_PLACE, in_place_confirmed=True
    )
    target = prj.with_suffix(".p01.hdf")
    target.write_bytes(b"fake-existing-hdf")
    plans[0].hdf_file = target
    plans[0].existing_status = ExistingResultStatus.COMPLETE
    before = target.stat().st_mtime_ns
    runner = FakeRunner()
    # FILE_SHARE_READ | FILE_SHARE_WRITE: a write-only probe would miss this lock.
    reader = _winapi.CreateFile(
        str(target), _winapi.GENERIC_READ, 3, 0, _winapi.OPEN_EXISTING, 0, 0
    )
    try:
        batch, events = make_scheduler(
            cfg, plans, runner=runner, workspace_factory=WorkspaceManager
        )
        result = batch.run()
        assert_all_finalized_once(events, result, ["01"], PlanState.FAILED)
        (blocked,) = events.of_type(CopybackBlockedEvent)
        assert str(target) in blocked.message
        assert not runner.started_order and not cfg.scratch_root.exists()
        assert target.stat().st_mtime_ns == before
        assert target.read_bytes() == b"fake-existing-hdf"

        # A fully skipped batch has no copy-back targets, even with the reader open.
        skipped, events = make_scheduler(
            replace(cfg, smart_skip=True), plans, runner=runner, workspace_factory=WorkspaceManager
        )
        assert_all_finalized_once(events, skipped.run(), ["01"], PlanState.SKIPPED)
        assert not events.of_type(CopybackBlockedEvent)
    finally:
        _winapi.CloseHandle(reader)

    retry, events = make_scheduler(cfg, plans, runner=runner, workspace_factory=WorkspaceManager)
    assert_all_finalized_once(events, retry.run(), ["01"], PlanState.COMPLETED)
    assert runner.started_order == ["01"]


@pytest.mark.parametrize("in_place", [False, True])
def test_all_current_writes_only_manifest_and_preserves_qa(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_place: bool, watch_source,
) -> None:
    from ras_parallel_runner.engine import manifest, workspace

    prj, exe, desc = make_project(
        tmp_path, ["01"], existing_hdfs={"01": ExistingResultStatus.COMPLETE}
    )
    watch_source(prj.parent)
    cfg = make_config(
        prj, exe, ["01"], smart_skip=True,
        dest_folder=prj.parent if in_place else tmp_path / "out",
        output_mode=OutputMode.IN_PLACE if in_place else OutputMode.WORKING_COPY,
        in_place_confirmed=in_place,
    )
    monkeypatch.setattr(
        workspace.shutil, "disk_usage", lambda _: type("Usage", (), {"free": 1})()
    )
    runner = FakeRunner()
    scheduler, events = make_scheduler(
        cfg, desc, runner=runner, workspace_factory=workspace.WorkspaceManager,
        manifest_factory=manifest.ManifestWriter,
        hdf_inspector=make_inspector(
            per_plan={"01": PlanQaMetrics(completion_verified=True, volume_error_pct=5.2)}
        ),
    )
    result = scheduler.run()
    assert_all_finalized_once(events, result, ["01"], PlanState.SKIPPED)
    assert runner.started_order == []
    assert result.manifest_path is not None
    assert list(result.manifest_path.parent.iterdir()) == [result.manifest_path]
    assert not (cfg.scratch_root / "_model_seed").exists()
    assert scheduler.jobs[0].needs_review
    assert scheduler.retryable_plans() == []
    assert scheduler.retryable_plans(include_warnings=True) == ["01"]
    assert manifest.retry_plans(result.manifest_path, prj) == []
    assert manifest.retry_plans(result.manifest_path, prj, include_warnings=True) == ["01"]


def test_cancel_and_promote_during_workspace_preparation(tmp_path: Path) -> None:
    plans = ["01", "02", "03", "04"]
    prj, exe, desc = make_project(tmp_path, plans, runtimes={"01": 100, "04": 1})
    runner = FakeRunner()
    actions = []

    class PreparingWorkspace(FakeWorkspace):
        def prepare(self):
            actions.extend([batch.cancel_plan("02"), batch.move_to_top("04")])
            return super().prepare()

    batch, events = make_scheduler(
        make_config(prj, exe, plans, max_workers=1, queue_order=QueueOrder.LONGEST_FIRST),
        desc, runner=runner, workspace_factory=PreparingWorkspace,
    )
    assert batch.cancel_plan("03")
    result = batch.run()
    assert actions == [True, True]
    assert runner.started_order == ["04", "01"]
    assert_all_finalized_once(events, result, plans)
    assert result.summary["cancelled"] == 2


def test_cancel_wins_during_existing_hdf_inspection(tmp_path: Path) -> None:
    prj, exe, desc = make_project(
        tmp_path, ["01"], existing_hdfs={"01": ExistingResultStatus.COMPLETE}
    )
    accepted = []

    def inspect(_path, **_kwargs):
        accepted.append(batch.cancel_plan("01"))
        return PlanQaMetrics(completion_verified=True)

    batch, events = make_scheduler(
        make_config(prj, exe, ["01"], smart_skip=True), desc, hdf_inspector=inspect,
    )
    result = batch.run()
    assert accepted == [True]
    assert_all_finalized_once(events, result, ["01"], PlanState.CANCELLED)


def test_smart_skip_restats_audited_inputs_and_rejects_deleted_or_changed_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert PlanDescriptor(plan_number="99").input_files == ()

    plans = ["01", "02", "03", "04", "05", "06"]
    prj, exe, desc = make_project(
        tmp_path,
        plans,
        existing_hdfs=dict.fromkeys(plans, ExistingResultStatus.COMPLETE),
    )
    proj_dir = prj.parent
    now = time.time()

    # Auxiliary & quasi-unsteady files
    dss_ok = proj_dir / "inflow_ok.dss"
    dss_touched = proj_dir / "inflow_touched.dss"
    rst_deleted = proj_dir / "init_deleted.rst"
    terrain = proj_dir / "Terrain.hdf"
    q05 = proj_dir / "Demo.q05"
    q06 = proj_dir / "Demo.q06"
    for f in (dss_ok, dss_touched, rst_deleted, terrain, q05, q06):
        f.write_bytes(b"input")
        os.utime(f, (now - 100, now - 100))

    # Remove .u05/.u06 so p05/p06 rely strictly on declared .q## in audited input_files
    (proj_dir / "Demo.u05").unlink()
    (proj_dir / "Demo.u06").unlink()

    for n in plans:
        os.utime(proj_dir / f"Demo.p{n}.hdf", (now + 10, now + 10))

    by_num = {d.plan_number: d for d in desc}
    by_num["01"].input_files = (
        proj_dir / "Demo.p01",
        proj_dir / "Demo.g01",
        proj_dir / "Demo.u01",
        dss_ok,
        terrain,
    )
    by_num["02"].input_files = (
        proj_dir / "Demo.p02",
        proj_dir / "Demo.g02",
        proj_dir / "Demo.u02",
        dss_touched,
    )
    by_num["03"].input_files = (
        proj_dir / "Demo.p03",
        proj_dir / "Demo.g03",
        proj_dir / "Demo.u03",
        rst_deleted,
    )
    # p04 keeps input_files=() to exercise fallback reconstruction with a deleted .g04
    by_num["05"].input_files = (proj_dir / "Demo.p05", proj_dir / "Demo.g05", q05)
    by_num["06"].input_files = (proj_dir / "Demo.p06", proj_dir / "Demo.g06", q06)

    # Mutate inputs AFTER inventory: touch auxiliary DSS & .q06; delete restart & fallback .g04
    os.utime(dss_touched, (now + 30, now + 30))
    os.utime(q06, (now + 30, now + 30))
    rst_deleted.unlink()
    (proj_dir / "Demo.g04").unlink()

    runner = FakeRunner()
    sched, events = make_scheduler(
        make_config(prj, exe, plans, smart_skip=True), desc, runner=runner
    )
    result = sched.run()

    assert_all_finalized_once(events, result, plans)
    assert result.summary[PlanState.SKIPPED.value] == 2
    assert result.summary[PlanState.COMPLETED.value] == 4
    assert set(runner.started_order) == {"02", "03", "04", "06"}

    # Unreadable input (stat OSError) must also rule out skip
    orig_stat = Path.stat

    def _fail_stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == dss_ok:
            raise PermissionError("access denied")
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _fail_stat)
    is_current, reason = _existing_hdf_is_current(
        prj, by_num["01"], proj_dir / "Demo.p01.hdf"
    )
    assert is_current is False
    assert "unable to stat" in reason


# ---------------------------------------------------------------------------
# 3. Graceful Stop, Immediate Cancel, & Single-Plan Cancel
# ---------------------------------------------------------------------------


def observe_pause_wait(
    sched: BatchScheduler,
    monkeypatch: pytest.MonkeyPatch,
    *,
    thread_name: str = "ras-worker-01",
) -> threading.Event:
    """Signal when the chosen scheduler thread reaches a condition wait."""
    waiting = threading.Event()
    original_wait = sched._lock.wait

    def wait(timeout: float | None = None) -> bool:
        if threading.current_thread().name == thread_name:
            waiting.set()
        return original_wait(timeout)

    monkeypatch.setattr(sched._lock, "wait", wait)
    return waiting


@pytest.mark.parametrize("cancel_queued", [False, True])
def test_pause_before_run_holds_queued_assignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_queued: bool
) -> None:
    from ras_parallel_runner.engine import runner

    plans = ["01"]
    prj, exe, desc = make_project(tmp_path, plans)
    events = EventCollector()
    fake_runner = FakeRunner()
    signals: list[threading.Event] = []

    def local_runner(*, pause_event: threading.Event) -> FakeRunner:
        signals.append(pause_event)
        return fake_runner

    monkeypatch.setattr(runner, "PlanRunner", local_runner)
    sched = BatchScheduler(
        make_config(prj, exe, plans),
        desc,
        events,
        tcu_checker=ok_tcu,
        workspace_factory=FakeWorkspace,
        hdf_inspector=make_inspector(),
        qa_classifier=classify_qa,
        manifest_factory=FakeManifestWriter,
    )
    waiting = observe_pause_wait(sched, monkeypatch)
    assert sched.pause_all()
    assert not sched.pause_all()
    thread = threading.Thread(target=sched.run, daemon=True)
    thread.start()
    try:
        assert waiting.wait(5)
        assert sched.jobs[0].state is PlanState.QUEUED
        assert sched.jobs[0].worker_id is None
        assert signals == []
        if cancel_queued:
            assert sched.cancel_plan("01")
        else:
            assert sched.resume_all()
            assert not sched.resume_all()
        thread.join(5)
        assert not thread.is_alive()
    finally:
        if thread.is_alive():
            sched.cancel_all()
            thread.join(5)

    assert signals == ([] if cancel_queued else [sched._pause_event])
    state = PlanState.CANCELLED if cancel_queued else PlanState.COMPLETED
    assert_all_finalized_once(events, events.events[-1], plans, state)
    requests = [e.text for e in events.of_type(LogEvent) if "Batch " in e.text]
    assert requests == (
        ["Batch pause requested."]
        if cancel_queued
        else ["Batch pause requested.", "Batch resume requested."]
    )
    assert not sched.pause_all()
    assert not sched.resume_all()


@pytest.mark.parametrize("action", ["resume", "cancel_plan", "cancel_all", "stop"])
def test_pause_during_staging_holds_launch_until_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    plans = ["01", "02"]
    prj, exe, desc = make_project(tmp_path, plans)
    call_log: list[tuple[str, str]] = []
    runner = FakeRunner()

    class PauseAfterStage(FakeWorkspace):
        def stage(self, worker_id: int, plan: PlanDescriptor) -> Path:
            staged_prj = super().stage(worker_id, plan)
            if plan.plan_number == "01":
                assert sched.pause_all()
            return staged_prj

    sched, events = make_scheduler(
        make_config(prj, exe, plans, max_workers=1),
        desc,
        workspace_factory=lambda config: PauseAfterStage(config, call_log=call_log),
        runner=runner,
    )
    waiting = observe_pause_wait(sched, monkeypatch)
    thread = threading.Thread(target=sched.run, daemon=True)
    thread.start()
    try:
        assert waiting.wait(5)
        assert [job.state for job in sched.jobs] == [PlanState.STAGING, PlanState.QUEUED]
        assert runner.started_order == []
        if action == "cancel_plan":
            assert sched.cancel_plan("01")
            assert sched.cancel_plan("02")
        elif action == "cancel_all":
            sched.cancel_all()
        elif action == "stop":
            sched.stop_after_current()
        else:
            assert sched.resume_all()
        thread.join(5)
        assert not thread.is_alive()
    finally:
        if thread.is_alive():
            sched.cancel_all()
            thread.join(5)

    expected_launches = {"resume": plans, "stop": ["01"]}
    assert runner.started_order == expected_launches.get(action, [])
    assert ("cleanup", "w1") in call_log
    assert_all_finalized_once(events, events.events[-1], plans)
    assert [job.state for job in sched.jobs] == [
        PlanState.COMPLETED if number in runner.started_order else PlanState.CANCELLED
        for number in plans
    ]


def test_remote_batch_rejects_pause_requests(tmp_path: Path) -> None:
    prj, exe, desc = make_project(tmp_path, ["01"])
    config = make_config(prj, exe, ["01"], remote_profile=tmp_path / "remote.toml")
    sched, events = make_scheduler(config, desc)
    assert not sched.pause_all()
    assert not sched.resume_all()
    assert events.events == []


def test_stop_after_current_finishes_active_and_cancels_queued(tmp_path: Path) -> None:
    plans = ["01", "02", "03", "04"]
    prj, exe, desc = make_project(tmp_path, plans)
    two_running = threading.Barrier(3, timeout=10.0)
    release = threading.Event()
    saw_cancel: dict[str, bool] = {}

    def _run_hook(
        _c: Any, plan: PlanDescriptor, _s: Any, _w: int, _e: Any, cancel: threading.Event
    ) -> None:
        two_running.wait()
        assert release.wait(timeout=10.0)
        saw_cancel[plan.plan_number] = cancel.is_set()

    runner = FakeRunner(on_run=_run_hook)
    sched, events = make_scheduler(make_config(prj, exe, plans, max_workers=2), desc, runner=runner)
    box: list[BatchFinishedEvent] = []
    t = threading.Thread(target=lambda: box.append(sched.run()))
    t.start()

    two_running.wait()
    assert sched.pause_all()
    sched.stop_after_current()
    assert sched.is_stopping and not sched.is_cancelled
    assert not sched._pause_event.is_set()
    assert not sched.pause_all()
    assert not sched.resume_all()
    release.set()
    t.join(timeout=10.0)

    res = box[0]
    assert_all_finalized_once(events, res, plans)
    assert res.summary[PlanState.COMPLETED.value] == 2
    assert res.summary[PlanState.CANCELLED.value] == 2
    assert saw_cancel == {"01": False, "02": False}


def test_cancel_all_propagates_event_and_never_consolidates(tmp_path: Path) -> None:
    plans = ["01", "02", "03", "04"]
    prj, exe, desc = make_project(tmp_path, plans)
    two_running = threading.Barrier(3, timeout=10.0)
    ws_box: list[FakeWorkspace] = []

    def _run_hook(
        _c: Any, plan: PlanDescriptor, _s: Any, _w: int, _e: Any, cancel: threading.Event
    ) -> None:
        two_running.wait()
        assert cancel.wait(timeout=10.0)
        if plan.plan_number == "01":
            raise RuntimeError("Terminated by cancel")

    sched, events = make_scheduler(
        make_config(prj, exe, plans, max_workers=2),
        desc,
        runner=FakeRunner(on_run=_run_hook),
        workspace_factory=lambda c: (ws_box.append(FakeWorkspace(c)) or ws_box[-1]),
    )
    box: list[BatchFinishedEvent] = []
    t = threading.Thread(target=lambda: box.append(sched.run()))
    t.start()

    two_running.wait()
    assert sched.pause_all()
    sched.cancel_all()
    assert not sched._pause_event.is_set()
    assert not sched.pause_all()
    assert not sched.resume_all()
    t.join(timeout=10.0)

    assert_all_finalized_once(events, box[0], plans, PlanState.CANCELLED)
    assert ws_box[0].consolidated == []


def test_cancel_while_another_worker_is_publishing(tmp_path: Path) -> None:
    plans = ["01", "02"]
    prj, exe, desc = make_project(tmp_path, plans)
    cfg = make_config(prj, exe, plans)
    copying = threading.Event()
    waiting = threading.Event()
    release = threading.Event()
    events = EventCollector()

    class SlowCopy(FakeWorkspace):
        def consolidate(self, worker_id: int, plan: PlanDescriptor) -> Path:
            if plan.plan_number == "01":
                copying.set()
                assert release.wait(timeout=10)
            return super().consolidate(worker_id, plan)

    def emit(event: object) -> None:
        events(event)
        if isinstance(event, PlanStateEvent) and event.plan_number == "02":
            if event.state == PlanState.VERIFYING:
                assert copying.wait(timeout=10)
            if event.state == PlanState.CONSOLIDATING:
                waiting.set()

    workspace = SlowCopy(cfg)
    sched, _ = make_scheduler(cfg, desc, emit=emit, workspace_factory=lambda _: workspace)
    thread = threading.Thread(target=sched.run)
    thread.start()
    try:
        assert waiting.wait(timeout=10)
        assert sched.pause_all()
        assert not sched.cancel_plan("01")  # Already publishing.
        sched.cancel_all()
    finally:
        release.set()
        thread.join(timeout=10)
    assert not thread.is_alive()
    assert [num for _, num in workspace.consolidated] == ["01"]
    assert {e.plan_number: e.state for e in events.of_type(PlanFinishedEvent)} == {
        "01": PlanState.COMPLETED, "02": PlanState.CANCELLED
    }


def test_cancel_queued_plan_never_emits_queued_after_cancelled(tmp_path: Path) -> None:
    plans = ["01", "02"]
    prj, exe, desc = make_project(tmp_path, plans)
    states = []

    def emit(event: object) -> None:
        if isinstance(event, PlanStateEvent):
            if event.plan_number == "01" and event.state == PlanState.QUEUED:
                sched.cancel_plan("02")
            if event.plan_number == "02":
                states.append(event.state)

    sched, _ = make_scheduler(make_config(prj, exe, plans), desc, emit=emit)
    sched.run()
    assert states == [PlanState.CANCELLED]


def test_manifest_io_does_not_block_next_worker_or_queued_cancel(tmp_path: Path) -> None:
    plans = ["01", "02", "03"]
    prj, exe, desc = make_project(tmp_path, plans)
    writing, running, release = threading.Event(), threading.Event(), threading.Event()
    snapshots = []

    class SlowManifest(FakeManifestWriter):
        def write(self) -> None:
            if self.calls == 1:
                writing.set()
                assert release.wait(10)
            snapshots.append(tuple(job.state for job in self._jobs))
            super().write()

    def run(_cfg, plan, *_args):
        if plan.plan_number == "02":
            running.set()
            assert release.wait(10)

    scheduler, events = make_scheduler(
        make_config(prj, exe, plans, max_workers=1), desc,
        runner=FakeRunner(on_run=run), manifest_factory=SlowManifest,
    )
    thread = threading.Thread(target=scheduler.run)
    thread.start()
    try:
        assert writing.wait(5) and running.wait(5)
        assert scheduler.cancel_plan("03")
        assert not events.of_type(BatchFinishedEvent)
        assert scheduler.jobs[2].state == PlanState.CANCELLED
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive()
    assert snapshots[1] == (PlanState.COMPLETED, PlanState.QUEUED, PlanState.QUEUED)
    assert snapshots[2] == (PlanState.COMPLETED, PlanState.RUNNING, PlanState.CANCELLED)
    assert snapshots[-1] == (PlanState.COMPLETED, PlanState.COMPLETED, PlanState.CANCELLED)
    assert_all_finalized_once(events, events.events[-1], plans)


def test_cancel_single_plan_and_cancel_before_start(tmp_path: Path) -> None:
    plans = ["01", "02", "03", "04"]
    prj, exe, desc = make_project(tmp_path, plans)
    two_running = threading.Barrier(3, timeout=10.0)
    release_p02 = threading.Event()

    def _run_hook(
        _c: Any, plan: PlanDescriptor, _s: Any, _w: int, _e: Any, cancel: threading.Event
    ) -> None:
        if plan.plan_number in ("01", "02"):
            two_running.wait()
        if plan.plan_number == "01":
            assert cancel.wait(timeout=10.0)
        elif plan.plan_number == "02":
            assert release_p02.wait(timeout=10.0)

    sched, events = make_scheduler(
        make_config(prj, exe, plans, max_workers=2), desc, runner=FakeRunner(on_run=_run_hook)
    )
    box: list[BatchFinishedEvent] = []
    t = threading.Thread(target=lambda: box.append(sched.run()))
    t.start()

    two_running.wait()
    assert sched.cancel_plan("03") is True
    assert sched.cancel_plan("01") is True
    assert sched.cancel_plan("99") is False
    release_p02.set()
    t.join(timeout=10.0)

    assert_all_finalized_once(events, box[0], plans)
    assert {j.plan_number: j.state for j in sched.jobs} == {
        "01": PlanState.CANCELLED,
        "02": PlanState.COMPLETED,
        "03": PlanState.CANCELLED,
        "04": PlanState.COMPLETED,
    }

    # Cancel before run() starts finalizes all selected jobs as CANCELLED once
    sched_pre, events_pre = make_scheduler(make_config(prj, exe, ["01", "02"]), desc)
    sched_pre.cancel_all()
    res_pre = sched_pre.run()
    assert_all_finalized_once(events_pre, res_pre, ["01", "02"], PlanState.CANCELLED)


# ---------------------------------------------------------------------------
# 4. Retry Support & Fresh Retry Destination
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("trigger", "stop"),
    [("failed for plan", False), ("Retrying plan", False), ("Retrying plan", True)],
)
def test_cancellation_at_retry_handoff_prevents_second_attempt(
    tmp_path: Path, trigger: str, stop: bool
) -> None:
    prj, exe, desc = make_project(tmp_path, ["01"])
    accepted = []

    def emit(event: object) -> None:
        if isinstance(event, LogEvent) and trigger in event.text:
            if stop:
                sched.stop_after_current()
            else:
                accepted.append(sched.cancel_plan("01"))

    runner = FakeRunner(create_hdf=False)
    sched, _ = make_scheduler(
        make_config(prj, exe, ["01"]), desc, runner=runner, emit=emit, max_retries=1
    )
    result = sched.run()
    assert accepted == ([] if stop else [True])
    assert runner.attempts == {"01": 1}
    assert result.summary["cancelled"] == 1


def test_pause_allows_verification_but_holds_retry_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plans = ["01"]
    prj, exe, desc = make_project(tmp_path, plans)
    call_log: list[tuple[str, str]] = []
    inspect = make_inspector(call_log=call_log)

    def pause_first_run(*_args: Any) -> None:
        if runner.attempts["01"] == 1:
            assert sched.pause_all()

    def inspector(path: Path, **kwargs: Any) -> PlanQaMetrics:
        if runner.attempts["01"] == 1:
            call_log.append(("inspect", "01"))
            raise RuntimeError("Transient verification error")
        return inspect(path, **kwargs)

    runner = FakeRunner(on_run=pause_first_run)
    sched, events = make_scheduler(
        make_config(prj, exe, plans),
        desc,
        workspace_factory=lambda config: FakeWorkspace(config, call_log=call_log),
        runner=runner,
        hdf_inspector=inspector,
        max_retries=1,
    )
    waiting = observe_pause_wait(sched, monkeypatch)
    thread = threading.Thread(target=sched.run, daemon=True)
    thread.start()
    try:
        assert waiting.wait(5)
        assert call_log.count(("inspect", "01")) == 1
        assert call_log.count(("stage", "01")) == 1
        assert sched.resume_all()
        thread.join(5)
        assert not thread.is_alive()
    finally:
        if thread.is_alive():
            sched.cancel_all()
            thread.join(5)
    assert runner.attempts == {"01": 2}
    assert_all_finalized_once(events, events.events[-1], plans, PlanState.COMPLETED)


def test_automatic_retry_and_retry_config_uses_fresh_destination(tmp_path: Path) -> None:
    plans = ["01", "02", "03"]
    prj, exe, desc = make_project(tmp_path, plans)
    seen = {"01": 0, "02": 0, "03": 0}

    def _run_hook(_c: Any, plan: PlanDescriptor, *_rest: Any) -> None:
        seen[plan.plan_number] += 1
        if plan.plan_number == "01" and seen["01"] == 1:
            raise RuntimeError("Transient glitch")
        if plan.plan_number == "02":
            raise RuntimeError("Persistent divergence")

    cfg = make_config(
        prj, exe, plans, max_workers=1, smart_skip=True, dest_folder=tmp_path / "explicit_dest"
    )
    inspector = make_inspector(
        per_plan={
            "03": PlanQaMetrics(
                completion_verified=True, volume_error_pct=2.5, summary_message="High vol error"
            )
        }
    )
    runner = FakeRunner(on_run=_run_hook)
    sched, events = make_scheduler(
        cfg, desc, runner=runner, hdf_inspector=inspector, max_retries=1
    )
    res = sched.run()

    assert_all_finalized_once(events, res, plans)
    assert runner.attempts == {"01": 2, "02": 2, "03": 1}
    assert res.summary[PlanState.COMPLETED.value] == 1
    assert res.summary[PlanState.COMPLETED_WITH_WARNINGS.value] == 1
    assert res.summary[PlanState.FAILED.value] == 1

    assert sched.retryable_plans() == ["02"]
    assert select_retry_plans(sched.jobs, include_warnings=True) == ["02", "03"]

    retry_cfg = sched.build_retry_config()
    assert retry_cfg.selected_plans == ["02"]
    assert retry_cfg.smart_skip is False
    assert retry_cfg.dest_folder is None  # Always points to a fresh destination
    assert retry_cfg.output_mode is OutputMode.WORKING_COPY
    assert build_retry_config(cfg, sched.jobs, include_warnings=True).selected_plans == ["02", "03"]


# ---------------------------------------------------------------------------
# 5. Preflight, Prepare, Runner Factory, & Manifest Failure Finalization
# ---------------------------------------------------------------------------


def test_preflight_tcu_and_validation_failures_finalize_selected_jobs_as_failed(
    tmp_path: Path,
) -> None:
    prj, exe, desc = make_project(tmp_path, ["01", "02"])
    ws_called = False

    def _ws_factory(c: BatchConfig) -> FakeWorkspace:
        nonlocal ws_called
        ws_called = True
        return FakeWorkspace(c)

    # A) TCU returns False
    sched_a, events_a = make_scheduler(
        make_config(prj, exe, ["01", "02"]),
        desc,
        tcu_checker=lambda _e, _v: (False, "Terms not accepted"),
        workspace_factory=_ws_factory,
    )
    res_a = sched_a.run()
    assert ws_called is False
    assert res_a.manifest_path is None
    finished_a = assert_all_finalized_once(events_a, res_a, ["01", "02"], PlanState.FAILED)
    assert all("Terms not accepted" in ev.metrics.summary_message for ev in finished_a)

    # B) TCU raises exception
    sched_b, events_b = make_scheduler(
        make_config(prj, exe, ["01"]),
        desc,
        tcu_checker=lambda _e, _v: (_ for _ in ()).throw(RuntimeError("Registry unreadable")),
    )
    res_b = sched_b.run()
    assert res_b.manifest_path is None
    finished_b = assert_all_finalized_once(events_b, res_b, ["01"], PlanState.FAILED)
    assert "Registry unreadable" in finished_b[0].metrics.summary_message

    # C) Invalid mode + missing plan file + unknown plan
    prj2, exe2, desc2 = make_project(tmp_path / "bad", ["01"], create_plan_files=False)
    sched_c, events_c = make_scheduler(
        make_config(prj2, exe2, ["01", "99"], output_mode=OutputMode.IN_PLACE),
        desc2,
    )
    res_c = sched_c.run()
    assert res_c.manifest_path is None
    finished_c = assert_all_finalized_once(events_c, res_c, ["01", "99"], PlanState.FAILED)
    assert all("working_copy" in ev.metrics.summary_message for ev in finished_c)


def test_preflight_applies_disjoint_affinity_and_deduplicates_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ras_parallel_runner.engine import hardware

    masks = ((3, 7), (10, 12))
    monkeypatch.setattr(hardware, "disjoint_affinity_masks", lambda workers, cores: masks)
    prj, exe, desc = make_project(tmp_path, ["01"])
    cfg = make_config(
        prj,
        exe,
        ["01", "01"],
        dedup_geompre=True,
        affinity_mode=AffinityMode.DISJOINT_PINNED,
    )
    sched, events = make_scheduler(cfg, desc)
    res = sched.run()

    assert_all_finalized_once(events, res, ["01"], PlanState.COMPLETED)
    warnings = [ev.text.lower() for ev in events.of_type(LogEvent) if ev.level == "WARNING"]
    assert sched.config.affinity_masks == masks
    assert sched.config.disable_omp_affinity
    assert not any("not enabled" in w for w in warnings)
    assert any("duplicate" in w for w in warnings)

    def exhausted(*_args):
        raise ValueError("oversubscribed")

    monkeypatch.setattr(hardware, "disjoint_affinity_masks", exhausted)
    denied, events = make_scheduler(cfg, desc)
    result = denied.run()
    assert result.manifest_path is None
    failed = assert_all_finalized_once(events, result, ["01"], PlanState.FAILED)
    assert "oversubscribed" in failed[0].metrics.summary_message


def test_live_priority_and_reduction_retire_the_first_idle_worker(tmp_path: Path) -> None:
    numbers = ["01", "02", "03", "04", "05"]
    prj, exe, desc = make_project(tmp_path, numbers)
    both_running = threading.Barrier(3, timeout=5)
    release = {1: threading.Event(), 2: threading.Event()}
    retired = threading.Event()
    events = EventCollector()

    def emit(event):
        events(event)
        if isinstance(event, WorkerStatusEvent) and event.status_text == "Retired":
            retired.set()

    def control(_cfg, plan, _path, worker_id, _emit, _cancel):
        if plan.plan_number in {"01", "02"}:
            both_running.wait()
            assert release[worker_id].wait(5)

    runner = FakeRunner(on_run=control)
    scheduler, _ = make_scheduler(make_config(prj, exe, numbers), desc, runner=runner, emit=emit)
    thread = threading.Thread(target=scheduler.run)
    thread.start()
    try:
        both_running.wait()
        assert scheduler.pause_all()
        assert not scheduler.move_to_top("01")
        assert scheduler.move_to_top("05")
        assert scheduler.lower_worker_limit(1)
        assert not scheduler.lower_worker_limit(0)
        assert not scheduler.lower_worker_limit(2)
        assert scheduler.cancel_plan("04")
        release[1].set()
        assert retired.wait(5)
        assert len(runner.started_order) == 2
    finally:
        scheduler.resume_all()
        for event in release.values():
            event.set()
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert runner.started_order[2:] == ["05", "03"]
    assert runner.worker_assignments["05"] == 2
    assert len(events.of_type(PlanFinishedEvent)) == 5
    assert scheduler.retryable_plans() == ["04"]


@pytest.mark.parametrize("failure", ["", "prepare", "overlay"])
def test_phase_zero_cache_and_independent_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from ras_parallel_runner.engine import geom_dedup

    numbers = ["01", "02", "03"]
    prj, exe, desc = make_project(tmp_path, numbers)
    desc[1].geometry_number = "01"
    cfg = make_config(prj, exe, numbers, dedup_geompre=True, force_geompre=True)
    prepared = []
    applied = {}

    def prepare(_cfg, plan, path, root, _emit, _cancel):
        prepared.append(plan.plan_number)
        assert path.parent != prj.parent
        (root / "entry").write_bytes(b"fresh")
        if failure == "prepare":
            raise RuntimeError("could not verify")

    def seed(config, plan, path, root):
        assert (root / "entry").read_bytes() == b"fresh"
        if failure == "overlay" and plan.plan_number == "02":
            path.with_suffix(".partial").touch()
            raise OSError("cache unavailable")
        return replace(config, force_geompre=False)

    def run(config, plan, path, *_args):
        assert not path.with_suffix(".partial").exists()
        applied[plan.plan_number] = config.force_geompre

    monkeypatch.setattr(geom_dedup, "prepare_geometry", prepare)
    monkeypatch.setattr(geom_dedup, "seed_geometry", seed)
    scheduler, events = make_scheduler(cfg, desc, runner=FakeRunner(on_run=run))
    result = scheduler.run()
    assert_all_finalized_once(events, result, numbers, PlanState.COMPLETED)
    assert prepared == ["01"]
    assert applied == {"01": failure == "prepare", "02": bool(failure), "03": True}
    assert cfg.force_geompre
    assert not (cfg.scratch_root / "run_001" / "_geom_cache").exists()
    assert [
        ev.plan_number for ev in events.of_type(PlanStateEvent)
        if ev.state is PlanState.PREPROCESSING
    ] == ["01", "02"]


def test_phase_zero_cancellation_is_shared_only_until_last_member_leaves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ras_parallel_runner.engine import geom_dedup

    numbers = ["01", "02", "03"]
    prj, exe, desc = make_project(tmp_path, numbers)
    desc[1].geometry_number = "01"
    runner = FakeRunner()
    cfg = make_config(prj, exe, numbers, dedup_geompre=True)
    scheduler, events = make_scheduler(cfg, desc, runner=runner)
    observations = []

    def prepare(_cfg, _plan, _path, _root, _emit, cancel):
        for number in ("01", "02"):
            observations.append((scheduler.cancel_plan(number), cancel.is_set()))

    monkeypatch.setattr(geom_dedup, "prepare_geometry", prepare)
    result = scheduler.run()
    assert observations == [(True, False), (True, True)]
    assert runner.started_order == ["03"]
    assert result.summary["cancelled"] == 2
    assert len(events.of_type(PlanFinishedEvent)) == 3


def test_pause_allows_current_shared_geometry_to_finish_and_holds_next_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ras_parallel_runner.engine import geom_dedup

    plans = ["01", "02", "03", "04"]
    prj, exe, desc = make_project(tmp_path, plans)
    desc[1].geometry_number = "01"
    desc[3].geometry_number = "03"
    cfg = make_config(prj, exe, plans, dedup_geompre=True)
    prepared: list[str] = []

    def prepare(_cfg, plan, _path, _root, _emit, cancel):
        if not prepared:
            assert sched.pause_all()
        assert not cancel.is_set()
        prepared.append(plan.plan_number)

    monkeypatch.setattr(geom_dedup, "prepare_geometry", prepare)
    monkeypatch.setattr(geom_dedup, "seed_geometry", lambda config, *_args: config)
    sched, events = make_scheduler(cfg, desc)
    waiting = observe_pause_wait(sched, monkeypatch, thread_name="shared-geometry-test")
    thread = threading.Thread(target=sched.run, name="shared-geometry-test", daemon=True)
    thread.start()
    try:
        assert waiting.wait(5)
        assert prepared == ["01"]
        assert all(job.state is PlanState.QUEUED for job in sched.jobs)
        assert sched.resume_all()
        thread.join(5)
        assert not thread.is_alive()
    finally:
        if thread.is_alive():
            sched.cancel_all()
            thread.join(5)
    assert prepared == ["01", "03"]
    assert_all_finalized_once(events, events.events[-1], plans, PlanState.COMPLETED)


def test_queue_duration_falls_back_to_simulation_windows(tmp_path: Path) -> None:
    _, _, desc = make_project(tmp_path, ["01", "02", "03", "04"], runtimes={"04": 50})
    for plan, days in zip(desc[:2], (2, 4), strict=True):
        plan.plan_file.write_text(f"Simulation Date=01JAN2026,0000,0{days}JAN2026,0000\n")
    jobs = [PlanJob(p) for p in desc]
    assert [j.plan_number for j in order_jobs(jobs, QueueOrder.LONGEST_FIRST)] == [
        "04", "02", "01", "03"
    ]
    assert [j.plan_number for j in order_jobs(jobs, QueueOrder.SHORTEST_FIRST)] == [
        "04", "01", "02", "03"
    ]


def test_workspace_prepare_and_manifest_factory_failures_finalize_all_jobs(tmp_path: Path) -> None:
    prj, exe, desc = make_project(tmp_path, ["01", "02"])
    cfg = make_config(prj, exe, ["01", "02"], max_workers=1)

    # A) workspace.prepare() raises
    ws_a: list[FakeWorkspace] = []
    sched_a, events_a = make_scheduler(
        cfg,
        desc,
        workspace_factory=lambda c: (
            ws_a.append(FakeWorkspace(c, prepare_error=OSError("Scratch full"))) or ws_a[-1]
        ),
    )
    res_a = sched_a.run()
    assert res_a.manifest_path is None
    assert ws_a[0].closed is True
    finished_a = assert_all_finalized_once(events_a, res_a, ["01", "02"], PlanState.FAILED)
    assert all("Scratch full" in ev.metrics.summary_message for ev in finished_a)

    # B) manifest_factory() raises
    ws_b: list[FakeWorkspace] = []
    sched_b, events_b = make_scheduler(
        cfg,
        desc,
        workspace_factory=lambda c: (ws_b.append(FakeWorkspace(c)) or ws_b[-1]),
        manifest_factory=lambda _c, _d, _j: (_ for _ in ()).throw(
            PermissionError("Manifest path denied")
        ),
    )
    res_b = sched_b.run()
    assert res_b.manifest_path is None
    assert ws_b[0].closed is True
    finished_b = assert_all_finalized_once(events_b, res_b, ["01", "02"], PlanState.FAILED)
    assert all("Manifest path denied" in ev.metrics.summary_message for ev in finished_b)


def test_runner_factory_exception_finalizes_jobs_and_emits_terminal_batch(tmp_path: Path) -> None:
    """Focused regression test: runner_factory error must not leave rows pending/queued."""
    plans = ["01", "02"]
    prj, exe, desc = make_project(tmp_path, plans)
    cfg = make_config(prj, exe, plans, max_workers=1, keep_failed_workers=False)
    ws_box: list[FakeWorkspace] = []

    def _boom_runner_factory() -> FakeRunner:
        raise RuntimeError("Job object initialization failed")

    sched, events = make_scheduler(
        cfg,
        desc,
        runner_factory=_boom_runner_factory,
        workspace_factory=lambda c: (ws_box.append(FakeWorkspace(c)) or ws_box[-1]),
    )
    res = sched.run()

    finished = assert_all_finalized_once(events, res, plans, PlanState.FAILED)
    assert all("Job object initialization failed" in ev.metrics.summary_message for ev in finished)
    assert any(
        ev.level == "ERROR" and "Job object initialization failed" in ev.text
        for ev in events.of_type(LogEvent)
    )
    assert ws_box[0].closed is True


def test_final_manifest_write_failure_returns_none_not_partial_path(tmp_path: Path) -> None:
    prj, exe, desc = make_project(tmp_path, ["01"])
    cfg = make_config(prj, exe, ["01"], max_workers=1)
    mf_box: list[FakeManifestWriter] = []

    # Calls: #1 init (ok), #2 plan finished (ok), #3 final write (writes partial file + raises)
    def _mf_factory(c: BatchConfig, d: Path, j: list[PlanJob]) -> FakeManifestWriter:
        mw = FakeManifestWriter(c, d, j, fail_on_calls={3}, write_partial_on_fail=True)
        mf_box.append(mw)
        return mw

    events = EventCollector()
    reported_paths = []

    def emit(event: object) -> None:
        events(event)
        if isinstance(event, LogEvent) and "Failed to write run manifest" in event.text:
            reported_paths.append(sched.manifest_path)

    sched, _ = make_scheduler(cfg, desc, emit=emit, manifest_factory=_mf_factory)
    thread = threading.Thread(target=sched.run, daemon=True)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive(), "Manifest error callback deadlocked reading manifest_path"
    assert reported_paths == [None]
    res = events.of_type(BatchFinishedEvent)[0]

    assert_all_finalized_once(events, res, ["01"], PlanState.COMPLETED)
    # Even though a partial file exists on disk, final manifest_path MUST be None.
    assert mf_box[0].path.is_file()
    assert res.manifest_path is None
    assert sched.manifest_path is None
    assert "Simulated manifest failure" in res.manifest_error
    assert sched.retry_manifest() == mf_box[0].path
    assert sched.manifest_path == mf_box[0].path
    assert mf_box[0].calls == 4
    with pytest.raises(RuntimeError, match="No failed final"):
        sched.retry_manifest()
    assert any(
        ev.level == "ERROR" and "manifest" in ev.text.lower()
        for ev in events.of_type(LogEvent)
    )


# ---------------------------------------------------------------------------
# 6. HDF Verification Before Consolidation & Output Protection
# ---------------------------------------------------------------------------


def test_hdf_verified_strictly_before_consolidation(tmp_path: Path) -> None:
    plans = ["01", "02", "03"]
    prj, exe, desc = make_project(tmp_path, plans)
    call_log: list[tuple[str, str]] = []
    ws_box: list[FakeWorkspace] = []

    def _run_hook(_c: Any, plan: PlanDescriptor, staged_prj: Path, *_rest: Any) -> None:
        if plan.plan_number != "03":
            staged_prj.with_name(f"{staged_prj.stem}.p{plan.plan_number}.hdf").write_bytes(b"hdf")

    sched, events = make_scheduler(
        make_config(prj, exe, plans, max_workers=1),
        desc,
        workspace_factory=lambda c: (
            ws_box.append(FakeWorkspace(c, call_log=call_log)) or ws_box[-1]
        ),
        runner=FakeRunner(on_run=_run_hook, create_hdf=False, call_log=call_log),
        hdf_inspector=make_inspector(
            per_plan={
                "02": PlanQaMetrics(
                    completion_verified=False, error_count=1, summary_message="Diverged"
                )
            },
            call_log=call_log,
        ),
    )
    res = sched.run()

    assert_all_finalized_once(events, res, plans)
    assert res.summary[PlanState.COMPLETED.value] == 1
    assert res.summary[PlanState.FAILED.value] == 2
    assert [step for step, target in call_log if target == "01"] == [
        "stage",
        "run",
        "inspect",
        "consolidate",
    ]
    assert [p for _, p in ws_box[0].consolidated] == ["01"]
    assert {p for _, p, _ in ws_box[0].retained} == {"02", "03"}


def test_consolidation_error_always_retains_and_retain_error_retires_slot(tmp_path: Path) -> None:
    # A) Consolidation error preserves verified result even when keep_failed_workers=False
    prj, exe, desc = make_project(tmp_path / "a", ["01", "02"])
    ws_a: list[FakeWorkspace] = []
    sched_a, events_a = make_scheduler(
        make_config(prj, exe, ["01", "02"], max_workers=1, keep_failed_workers=False),
        desc,
        workspace_factory=lambda c: (
            ws_a.append(
                FakeWorkspace(c, consolidate_errors={"01": PermissionError("HDF locked")})
            )
            or ws_a[-1]
        ),
    )
    res_a = sched_a.run()
    assert_all_finalized_once(events_a, res_a, ["01", "02"])
    assert res_a.summary[PlanState.FAILED.value] == 1
    assert res_a.summary[PlanState.COMPLETED.value] == 1
    _, ret_plan, ret_dir = ws_a[0].retained[0]
    assert ret_plan == "01" and (ret_dir / "Demo.p01.hdf").is_file()

    # B) Retain error never calls cleanup, retires slot, and drains remaining as FAILED
    prj2, exe2, desc2 = make_project(tmp_path / "b", ["01", "02"])
    ws_b: list[FakeWorkspace] = []
    runner_b = FakeRunner()
    sched_b, events_b = make_scheduler(
        make_config(prj2, exe2, ["01", "02"], max_workers=1, keep_failed_workers=True),
        desc2,
        runner=runner_b,
        workspace_factory=lambda c: (
            ws_b.append(
                FakeWorkspace(
                    c,
                    consolidate_errors={"01": OSError("Disk full")},
                    retain_errors={"01": PermissionError("Move denied")},
                )
            )
            or ws_b[-1]
        ),
    )
    res_b = sched_b.run()
    assert_all_finalized_once(events_b, res_b, ["01", "02"], PlanState.FAILED)
    assert ws_b[0].cleaned == []
    assert runner_b.started_order == ["01"]
    assert (ws_b[0].run_dir / "w01" / "Demo.p01.hdf").is_file()
    assert any(ev.status_text.startswith("Retired") for ev in events_b.of_type(WorkerStatusEvent))


def test_staging_failure_cleanup_close_and_emit_errors_resilience(tmp_path: Path) -> None:
    prj, exe, desc = make_project(tmp_path, ["01", "02"])
    ws_box: list[FakeWorkspace] = []
    sched, events = make_scheduler(
        make_config(prj, exe, ["01", "02"], max_workers=1, keep_failed_workers=True),
        desc,
        workspace_factory=lambda c: (
            ws_box.append(
                FakeWorkspace(
                    c,
                    prepare_warnings=["OneDrive path detected"],
                    stage_errors={"01": OSError("Junction denied")},
                    cleanup_errors={1: PermissionError("Log locked")},
                    close_error=OSError("Close failed"),
                )
            )
            or ws_box[-1]
        ),
    )
    res = sched.run()
    assert_all_finalized_once(events, res, ["01", "02"])
    assert res.summary[PlanState.FAILED.value] == 1
    assert res.summary[PlanState.COMPLETED.value] == 1
    assert ws_box[0].retained == []  # Staging failed before slot populated
    logs = events.of_type(LogEvent)
    assert any(ev.level == "WARNING" and "OneDrive" in ev.text for ev in logs)
    assert any(ev.level == "ERROR" and "cleanup failed" in ev.text.lower() for ev in logs)
    assert any(ev.level == "ERROR" and "close failed" in ev.text.lower() for ev in logs)

    # Emit callback raising never aborts batch
    sched2, _ = make_scheduler(
        make_config(prj, exe, ["01"], max_workers=1),
        desc,
        emit=lambda _e: (_ for _ in ()).throw(RuntimeError("UI error")),
    )
    assert sched2.run().summary[PlanState.COMPLETED.value] == 1


# ---------------------------------------------------------------------------
# 7. Lifecycle & Validation Invariants
# ---------------------------------------------------------------------------


def test_state_sequence_single_use_and_constructor_validation(tmp_path: Path) -> None:
    prj, exe, desc = make_project(tmp_path, ["01"])
    cfg = make_config(prj, exe, ["01"], max_workers=1)

    with pytest.raises(ValueError, match="max_retries"):
        BatchScheduler(cfg, desc, lambda _e: None, max_retries=-1)
    with pytest.raises(ValueError, match="at most one"):
        BatchScheduler(
            cfg, desc, lambda _e: None, runner=FakeRunner(), runner_factory=FakeRunner
        )

    sched, events = make_scheduler(cfg, desc)
    res = sched.run()
    assert_all_finalized_once(events, res, ["01"], PlanState.COMPLETED)
    assert [ev.state for ev in events.of_type(PlanStateEvent) if ev.plan_number == "01"] == [
        PlanState.QUEUED,
        PlanState.STAGING,
        PlanState.RUNNING,
        PlanState.VERIFYING,
        PlanState.CONSOLIDATING,
        PlanState.COMPLETED,
    ]
    with pytest.raises(RuntimeError, match="only be called once"):
        sched.run()
