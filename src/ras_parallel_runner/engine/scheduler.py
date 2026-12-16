"""Dynamic multi-worker batch scheduler for parallel HEC-RAS plan execution."""

from __future__ import annotations

import importlib
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from ras_parallel_runner.models import (
    AffinityMode,
    BatchConfig,
    BatchFinishedEvent,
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

logger = logging.getLogger(__name__)

_VERIFIED_STATES = frozenset({PlanState.COMPLETED, PlanState.COMPLETED_WITH_WARNINGS})


class WorkspaceManagerProtocol(Protocol):
    """Contract expected from ``engine.workspace.WorkspaceManager``."""

    destination: Path
    run_dir: Path

    def prepare(self) -> list[str]: ...
    def stage(self, worker_id: int, plan: PlanDescriptor) -> Path: ...
    def consolidate(self, worker_id: int, plan: PlanDescriptor) -> Path: ...
    def retain(self, worker_id: int, plan: PlanDescriptor) -> Path: ...
    def cleanup(self, worker_id: int) -> None: ...
    def close(self) -> None: ...


class PlanRunnerProtocol(Protocol):
    """Contract expected from ``engine.runner.PlanRunner``."""

    def run(
        self,
        config: BatchConfig,
        plan: PlanDescriptor,
        staged_prj: Path,
        worker_id: int,
        emit: Callable[[object], None],
        cancel: threading.Event,
    ) -> None: ...


class ManifestWriterProtocol(Protocol):
    """Contract expected from ``engine.manifest.ManifestWriter``."""

    path: Path

    def write(self) -> None: ...


TcuChecker = Callable[[Path, str], tuple[bool, str]]
WorkspaceFactory = Callable[[BatchConfig], WorkspaceManagerProtocol]
RunnerFactory = Callable[[], PlanRunnerProtocol]
HdfInspector = Callable[..., PlanQaMetrics]
QaClassifier = Callable[[PlanQaMetrics, BatchConfig], PlanState]
ManifestFactory = Callable[[BatchConfig, Path, list[PlanJob]], ManifestWriterProtocol]


class _AttemptFailure(Exception):
    """Unified internal failure for staging, execution, QA, and consolidation."""

    def __init__(
        self,
        message: str,
        *,
        stage: str,
        metrics: PlanQaMetrics | None = None,
        retryable: bool = True,
        force_retain: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.stage = stage
        self.metrics = metrics
        self.retryable = retryable
        self.force_retain = force_retain


def _lazy(module_name: str, attr: str) -> Any:
    return getattr(importlib.import_module(f"ras_parallel_runner.engine.{module_name}"), attr)


def _plan_file(project_prj: Path, plan: PlanDescriptor) -> Path:
    return (
        Path(plan.plan_file)
        if plan.plan_file is not None
        else project_prj.with_name(f"{project_prj.stem}.p{plan.plan_number}")
    )


def _existing_hdf(project_prj: Path, plan: PlanDescriptor) -> Path:
    return (
        Path(plan.hdf_file)
        if plan.hdf_file is not None
        else project_prj.with_name(f"{project_prj.stem}.p{plan.plan_number}.hdf")
    )


def _existing_hdf_is_current(
    project_prj: Path, plan: PlanDescriptor, hdf_path: Path
) -> tuple[bool, str]:
    """Return ``(is_current, reason)`` comparing audited (or fallback) inputs to ``hdf_path``."""
    try:
        if not hdf_path.is_file():
            return False, f"HDF file does not exist: {hdf_path.name}"
        hdf_mtime_ns = hdf_path.stat().st_mtime_ns
    except OSError as exc:
        return False, f"unable to stat {hdf_path.name}: {exc}"

    if plan.input_files:
        inputs = [Path(p) for p in plan.input_files]
    else:
        inputs = [_plan_file(project_prj, plan)]
        if plan.geometry_number:
            inputs.append(project_prj.with_name(f"{project_prj.stem}.g{plan.geometry_number}"))
        if plan.flow_number:
            prefix = "f" if plan.is_steady else "u"
            inputs.append(project_prj.with_name(f"{project_prj.stem}.{prefix}{plan.flow_number}"))

    for input_path in inputs:
        try:
            if not input_path.is_file():
                return False, f"input file is missing: {input_path.name}"
            if input_path.stat().st_mtime_ns > hdf_mtime_ns:
                return False, f"{input_path.name} is newer than {hdf_path.name}"
        except OSError as exc:
            return False, f"unable to stat {input_path.name}: {exc}"
    return True, ""


def order_jobs(jobs: Sequence[PlanJob], queue_order: QueueOrder) -> list[PlanJob]:
    """Return ``jobs`` ordered by ``queue_order`` (stable on ties, unknown runtimes last)."""
    ordered = list(jobs)
    if queue_order is QueueOrder.LONGEST_FIRST:
        ordered.sort(
            key=lambda j: (
                j.descriptor.prior_runtime_seconds is None,
                -(j.descriptor.prior_runtime_seconds or 0.0),
            )
        )
    elif queue_order is QueueOrder.SHORTEST_FIRST:
        ordered.sort(
            key=lambda j: (
                j.descriptor.prior_runtime_seconds is None,
                (
                    j.descriptor.prior_runtime_seconds
                    if j.descriptor.prior_runtime_seconds is not None
                    else float("inf")
                ),
            )
        )
    return ordered


def select_retry_plans(
    jobs: Sequence[PlanJob], *, include_warnings: bool = False
) -> list[str]:
    """Return plan numbers from ``jobs`` that did not finish cleanly."""
    done = {PlanState.COMPLETED, PlanState.SKIPPED}
    if not include_warnings:
        done.add(PlanState.COMPLETED_WITH_WARNINGS)
    return [job.plan_number for job in jobs if job.state not in done]


def build_retry_config(
    config: BatchConfig, jobs: Sequence[PlanJob], *, include_warnings: bool = False
) -> BatchConfig:
    """Create a retry ``BatchConfig`` targeting incomplete plans in a fresh destination."""
    retry_plans = select_retry_plans(jobs, include_warnings=include_warnings)
    return replace(
        config,
        selected_plans=retry_plans,
        smart_skip=False,
        dest_folder=None,
        output_mode=OutputMode.WORKING_COPY,
    )


def _build_summary(jobs: Sequence[PlanJob]) -> dict[str, int]:
    summary: dict[str, int] = {
        "total": len(jobs),
        PlanState.COMPLETED.value: 0,
        PlanState.COMPLETED_WITH_WARNINGS.value: 0,
        PlanState.SKIPPED.value: 0,
        PlanState.FAILED.value: 0,
        PlanState.CANCELLED.value: 0,
        PlanState.PENDING.value: 0,
    }
    for job in jobs:
        key = job.state.value
        summary[key] = summary.get(key, 0) + 1
    return summary


class BatchScheduler:
    """Coordinate preflight, dynamic queuing, bounded workers, QA, consolidation, and manifest."""

    def __init__(
        self,
        config: BatchConfig,
        plans: Sequence[PlanDescriptor],
        emit: Callable[[object], None],
        *,
        tcu_checker: TcuChecker | None = None,
        workspace_factory: WorkspaceFactory | None = None,
        runner_factory: RunnerFactory | None = None,
        runner: PlanRunnerProtocol | None = None,
        hdf_inspector: HdfInspector | None = None,
        qa_classifier: QaClassifier | None = None,
        manifest_factory: ManifestFactory | None = None,
        max_retries: int = 0,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if runner is not None and runner_factory is not None:
            raise ValueError("Specify at most one of 'runner' or 'runner_factory'")

        self._config = config
        self._plans = list(plans)
        self._emit = emit
        self._tcu_checker = tcu_checker
        self._workspace_factory = workspace_factory
        self._runner_factory = runner_factory
        self._runner = runner
        self._hdf_inspector = hdf_inspector
        self._qa_classifier = qa_classifier
        self._manifest_factory = manifest_factory
        self._max_retries = max_retries

        self._lock = threading.Lock()
        self._consolidation_lock = threading.Lock()
        self._manifest_lock = threading.Lock()

        self._stop_event = threading.Event()
        self._cancel_event = threading.Event()
        self._stop_logged = False
        self._cancel_logged = False
        self._started = False
        self._batch_finished_emitted = False

        self._jobs: list[PlanJob] = []
        self._finalized_plans: set[str] = set()
        self._queue: deque[PlanJob] = deque()
        self._active_cancels: dict[str, threading.Event] = {}
        self._workspace: WorkspaceManagerProtocol | None = None
        self._manifest_writer: ManifestWriterProtocol | None = None
        self._last_manifest_write_ok = False

    @property
    def config(self) -> BatchConfig:
        return self._config

    @property
    def jobs(self) -> list[PlanJob]:
        with self._lock:
            return list(self._jobs)

    @property
    def destination(self) -> Path | None:
        return self._workspace.destination if self._workspace is not None else None

    @property
    def manifest_path(self) -> Path | None:
        with self._manifest_lock:
            if (
                self._manifest_writer is not None
                and self._last_manifest_write_ok
                and self._manifest_writer.path.is_file()
            ):
                return self._manifest_writer.path
            return None

    @property
    def is_stopping(self) -> bool:
        return self._stop_event.is_set()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def retryable_plans(self, *, include_warnings: bool = False) -> list[str]:
        return select_retry_plans(self.jobs, include_warnings=include_warnings)

    def build_retry_config(self, *, include_warnings: bool = False) -> BatchConfig:
        return build_retry_config(self._config, self.jobs, include_warnings=include_warnings)

    def stop_after_current(self) -> None:
        """Stop dequeuing new plans while allowing active workers to finish cleanly."""
        with self._lock:
            self._stop_event.set()
            should_log = not self._stop_logged
            self._stop_logged = True
        if should_log:
            self._log(
                "INFO",
                "Graceful stop requested; active plans will finish and queued plans will stop.",
            )

    def cancel_all(self) -> None:
        """Immediately cancel all active runners and stop dequeuing remaining plans."""
        with self._lock:
            self._stop_event.set()
            self._cancel_event.set()
            for cancel_ev in self._active_cancels.values():
                cancel_ev.set()
            should_log = not self._cancel_logged
            self._cancel_logged = True
        if should_log:
            self._log("WARNING", "Immediate cancellation requested for all active/queued plans.")

    def cancel_plan(self, plan_number: str) -> bool:
        """Cancel a single active or queued plan without stopping other workers."""
        cancelled_job: PlanJob | None = None
        with self._lock:
            active_event = self._active_cancels.get(plan_number)
            if active_event is not None:
                active_event.set()
            else:
                for idx, job in enumerate(self._queue):
                    if job.plan_number == plan_number:
                        del self._queue[idx]
                        cancelled_job = job
                        break

        if active_event is not None:
            self._log(
                "WARNING",
                f"Cancellation requested for active plan p{plan_number}.",
                plan_number=plan_number,
            )
            return True
        if cancelled_job is not None:
            self._finalize_job(
                cancelled_job, PlanState.CANCELLED, "Cancelled before start", write_manifest=True
            )
            self._log("WARNING", f"Cancelled queued plan p{plan_number}.", plan_number=plan_number)
            return True
        return False

    def run(self) -> BatchFinishedEvent:
        """Execute the batch synchronously and emit exactly one final ``BatchFinishedEvent``."""
        with self._lock:
            if self._started:
                raise RuntimeError("BatchScheduler.run() can only be called once per instance")
            self._started = True

        worker_threads: list[threading.Thread] = []
        try:
            self._run_body(worker_threads)
        except Exception as exc:
            logger.exception("Fatal unhandled error in BatchScheduler.run()")
            self._log("ERROR", f"Fatal scheduler error: {exc}")
            self.cancel_all()
            for thread in worker_threads:
                if thread.is_alive():
                    thread.join()
            self._finalize_non_terminal_jobs(PlanState.FAILED, f"Fatal scheduler error: {exc}")
            self._write_manifest()
        finally:
            self._close_workspace_safely()

        return self._finish_batch()

    def _run_body(self, worker_threads: list[threading.Thread]) -> None:
        jobs, selection_errors = self._build_selected_jobs()
        with self._lock:
            self._jobs = jobs

        if self._cancel_event.is_set() or self._stop_event.is_set():
            msg = (
                "Cancelled before start"
                if self._cancel_event.is_set()
                else "Not started (batch stopped gracefully)"
            )
            self._finalize_non_terminal_jobs(PlanState.CANCELLED, msg)
            return

        preflight_error = self._preflight(selection_errors)
        if preflight_error is not None:
            self._finalize_non_terminal_jobs(PlanState.FAILED, preflight_error)
            return

        ws_factory = self._workspace_factory or _lazy("workspace", "WorkspaceManager")
        self._workspace = ws_factory(self._config)
        try:
            warnings = self._workspace.prepare()
        except Exception as exc:
            msg = f"Workspace preparation failed: {exc}"
            self._log("ERROR", msg)
            self._finalize_non_terminal_jobs(PlanState.FAILED, msg)
            return

        for warning in warnings or ():
            self._log("WARNING", str(warning))

        mf_factory = self._manifest_factory or _lazy("manifest", "ManifestWriter")
        self._manifest_writer = mf_factory(self._config, self._workspace.destination, self._jobs)

        if self._cancel_event.is_set() or self._stop_event.is_set():
            msg = (
                "Cancelled before start"
                if self._cancel_event.is_set()
                else "Not started (batch stopped gracefully)"
            )
            self._finalize_non_terminal_jobs(PlanState.CANCELLED, msg)
            self._write_manifest()
            return

        self._classify_and_enqueue_jobs()
        self._write_manifest()

        if not (self._cancel_event.is_set() or self._stop_event.is_set()):
            with self._lock:
                queued_count = len(self._queue)
            if queued_count > 0:
                worker_count = min(self._config.max_workers, queued_count)
                self._log(
                    "INFO",
                    f"Starting {worker_count} worker(s) for {queued_count} queued plan(s) "
                    f"({self._config.num_cores} cores/plan).",
                )
                for worker_id in range(1, worker_count + 1):
                    thread = threading.Thread(
                        target=self._worker_loop,
                        args=(worker_id,),
                        name=f"ras-worker-{worker_id:02d}",
                        daemon=True,
                    )
                    worker_threads.append(thread)
                    thread.start()
                for thread in worker_threads:
                    thread.join()

        self._drain_and_finalize_remaining()
        self._write_manifest()

    # ------------------------------------------------------------------
    # Preflight & Queue Initialization
    # ------------------------------------------------------------------

    def _build_selected_jobs(self) -> tuple[list[PlanJob], list[str]]:
        descriptor_map: dict[str, PlanDescriptor] = {}
        dup_desc: list[str] = []
        errors: list[str] = []

        for desc in self._plans:
            plan_num = desc.plan_number.strip()
            if not plan_num:
                errors.append("Encountered plan descriptor with empty plan_number.")
            elif plan_num in descriptor_map:
                dup_desc.append(plan_num)
            else:
                descriptor_map[plan_num] = desc
        if dup_desc:
            dup_list = ", ".join(sorted(set(dup_desc)))
            errors.append(f"Duplicate plan descriptors provided: {dup_list}")

        if not self._config.selected_plans:
            errors.append("No plans selected for execution.")

        jobs: list[PlanJob] = []
        seen: set[str] = set()
        dup_selected: list[str] = []
        unknown_selected: list[str] = []

        for raw_num in self._config.selected_plans:
            plan_num = raw_num.strip()
            if not plan_num:
                errors.append("Selected plan list contains an empty plan number.")
                continue
            if plan_num in seen:
                dup_selected.append(plan_num)
                continue
            seen.add(plan_num)
            desc = descriptor_map.get(plan_num)
            if desc is None:
                unknown_selected.append(plan_num)
                desc = PlanDescriptor(plan_number=plan_num)
            jobs.append(PlanJob(descriptor=desc, selected=True, state=PlanState.PENDING))

        if dup_selected:
            self._log("WARNING", f"Ignoring duplicate selected plans: {', '.join(dup_selected)}")
        if unknown_selected:
            errors.append(
                f"Selected plan(s) not found in project inventory: {', '.join(unknown_selected)}"
            )
        return jobs, errors

    def _preflight(self, prior_errors: list[str]) -> str | None:
        errors = list(prior_errors)
        if self._config.output_mode is not OutputMode.WORKING_COPY:
            errors.append(
                f"Unsupported output mode '{self._config.output_mode.value}': "
                "only 'working_copy' output mode is supported in this release."
            )
        if self._config.dedup_geompre:
            self._log(
                "WARNING",
                "Geometry preprocessor deduplication is not enabled in this release; "
                "plans will run independently.",
            )
        if self._config.affinity_mode is AffinityMode.DISJOINT_PINNED:
            self._log(
                "WARNING",
                "Disjoint CPU affinity pinning is not enabled in this release; "
                "using standard worker scheduling.",
            )

        project_prj = Path(self._config.project_prj)
        if not project_prj.is_file():
            errors.append(f"HEC-RAS project file not found: {project_prj}")

        ras_exe = Path(self._config.ras_exe)
        if not ras_exe.is_file():
            errors.append(f"HEC-RAS executable not found: {ras_exe}")

        if project_prj.is_file():
            for job in self._jobs:
                plan_file = _plan_file(project_prj, job.descriptor)
                if not plan_file.is_file():
                    errors.append(f"Plan file missing for plan p{job.plan_number}: {plan_file}")

        if errors:
            for msg in errors:
                self._log("ERROR", f"Preflight failed: {msg}")
            return f"Preflight failed: {'; '.join(errors)}"

        tcu_checker = self._tcu_checker or _lazy("ras_discovery", "check_tcu")
        try:
            tcu_ok, tcu_message = tcu_checker(ras_exe, self._config.ras_version)
        except Exception as exc:
            msg = f"Preflight TCU check raised an error: {exc}"
            self._log("ERROR", msg)
            return msg

        if not tcu_ok:
            msg = f"Preflight TCU check failed: {tcu_message or 'Terms & Conditions not accepted'}"
            self._log("ERROR", msg)
            return msg

        self._log(
            "INFO",
            f"TCU preflight passed: {tcu_message}" if tcu_message else "TCU preflight passed.",
        )
        return None

    def _classify_and_enqueue_jobs(self) -> None:
        smart_skip = self._config.smart_skip
        if smart_skip and (self._config.clear_geompre or self._config.force_geompre):
            self._log(
                "INFO", "Smart skip bypassed because clear_geompre or force_geompre is enabled."
            )
            smart_skip = False

        to_queue = [
            job for job in self._jobs if not (smart_skip and self._try_smart_skip(job))
        ]
        ordered = order_jobs(to_queue, self._config.queue_order)
        with self._lock:
            self._queue.clear()
            for job in ordered:
                job.state = PlanState.QUEUED
                job.stage = "Queued"
                job.status_message = "Queued"
                self._queue.append(job)

        for job in ordered:
            self._safe_emit(
                PlanStateEvent(
                    plan_number=job.plan_number,
                    state=PlanState.QUEUED,
                    worker_id=None,
                    message="Queued",
                )
            )

    def _try_smart_skip(self, job: PlanJob) -> bool:
        plan = job.descriptor
        if plan.existing_status is not ExistingResultStatus.COMPLETE:
            return False

        project_prj = Path(self._config.project_prj)
        hdf_path = _existing_hdf(project_prj, plan)
        is_current, reason = _existing_hdf_is_current(project_prj, plan, hdf_path)
        if not is_current:
            self._log(
                "INFO",
                f"Plan p{plan.plan_number} not skipped ({reason}); queuing.",
                plan_number=plan.plan_number,
            )
            return False

        try:
            inspector = self._hdf_inspector or _lazy("hdf_qa", "inspect_hdf")
            classifier = self._qa_classifier or _lazy("hdf_qa", "classify_qa")
            metrics = inspector(
                hdf_path,
                max_vol_error_pct_warn=self._config.max_vol_error_pct_warn,
                max_wsel_error_warn=self._config.max_wsel_error_warn,
            )
            qa_state = classifier(metrics, self._config)
        except Exception as exc:
            self._log(
                "WARNING",
                f"Plan p{plan.plan_number} existing HDF verification failed ({exc}); queuing.",
                plan_number=plan.plan_number,
            )
            return False

        if not metrics.completion_verified or qa_state not in _VERIFIED_STATES:
            self._log(
                "INFO",
                f"Plan p{plan.plan_number} existing HDF is not verified complete; queuing.",
                plan_number=plan.plan_number,
            )
            return False

        if metrics.output_hdf is None:
            metrics.output_hdf = hdf_path
        with self._lock:
            job.started_at = datetime.now(UTC)
        msg = "Skipped (existing HDF is current and verified)"
        self._finalize_job(
            job, PlanState.SKIPPED, msg, metrics=metrics, progress=100.0, write_manifest=False
        )
        self._log("INFO", f"Plan p{plan.plan_number}: {msg}.", plan_number=plan.plan_number)
        return True

    # ------------------------------------------------------------------
    # Worker Loop & Single-Plan Execution
    # ------------------------------------------------------------------

    def _worker_loop(self, worker_id: int) -> None:
        self._emit_worker_status(worker_id, None, "Idle")
        while True:
            with self._lock:
                if self._stop_event.is_set() or self._cancel_event.is_set() or not self._queue:
                    break
                job = self._queue.popleft()

            try:
                slot_healthy = self._execute_job(worker_id, job)
            except Exception as exc:
                logger.exception("Unhandled error in worker %s for p%s", worker_id, job.plan_number)
                msg = f"Unexpected worker error: {exc}"
                self._log("ERROR", msg, worker_id=worker_id, plan_number=job.plan_number)
                self._finalize_job(job, PlanState.FAILED, msg, worker_id=worker_id)
                slot_healthy = False

            if not slot_healthy:
                self._emit_worker_status(worker_id, None, "Retired (slot preserved)")
                return
            self._emit_worker_status(worker_id, None, "Idle")

        status = "Stopped" if (self._stop_event.is_set() or self._cancel_event.is_set()) else "Idle"
        self._emit_worker_status(worker_id, None, status)

    def _execute_job(self, worker_id: int, job: PlanJob) -> bool:
        """Run staging, execution, HDF QA, and consolidation with unified failure/retry handling."""
        assert self._workspace is not None
        workspace = self._workspace
        plan_number = job.plan_number

        for attempt in range(self._max_retries + 1):
            t0 = time.monotonic()
            plan_cancel = self._begin_attempt(job, worker_id)
            if plan_cancel is None:
                self._finalize_job(
                    job, PlanState.CANCELLED, "Cancelled before staging", worker_id=worker_id
                )
                return True

            staged_box: list[Path] = []
            try:
                self._run_attempt(workspace, worker_id, job, attempt, t0, plan_cancel, staged_box)
                return True
            except _AttemptFailure as failure:
                if plan_cancel.is_set() and not failure.force_retain:
                    self._cancel_active_job(
                        job,
                        workspace,
                        worker_id,
                        t0,
                        f"Cancelled during {failure.stage.lower()}",
                    )
                    return True

                self._log(
                    "ERROR",
                    f"{failure.stage} failed for plan p{plan_number}: {failure.message}",
                    worker_id=worker_id,
                    plan_number=plan_number,
                )
                if failure.retryable and self._can_retry(attempt, plan_cancel):
                    self._cleanup_slot_safely(workspace, worker_id, plan_number)
                    self._log(
                        "WARNING",
                        f"Retrying plan p{plan_number} "
                        f"(attempt {attempt + 2}/{self._max_retries + 1}).",
                        worker_id=worker_id,
                        plan_number=plan_number,
                    )
                    continue

                metrics = failure.metrics or PlanQaMetrics(
                    completion_verified=False,
                    wall_seconds=time.monotonic() - t0,
                    error_count=1,
                    summary_message=failure.message,
                )
                if not metrics.summary_message:
                    metrics.summary_message = failure.message
                return self._fail_job(
                    job,
                    workspace,
                    worker_id,
                    metrics,
                    staged_prj=staged_box[0] if staged_box else None,
                    force_retain=failure.force_retain,
                )
            finally:
                with self._lock:
                    self._active_cancels.pop(plan_number, None)

        return True

    def _run_attempt(
        self,
        workspace: WorkspaceManagerProtocol,
        worker_id: int,
        job: PlanJob,
        attempt: int,
        t0: float,
        plan_cancel: threading.Event,
        staged_box: list[Path],
    ) -> None:
        plan = job.descriptor
        plan_number = job.plan_number

        # 1. STAGING
        self._set_active_state(
            job, PlanState.STAGING, worker_id, "Staging", f"Staging workspace (Worker {worker_id})"
        )
        try:
            staged_prj = Path(workspace.stage(worker_id, plan))
        except Exception as exc:
            raise _AttemptFailure(f"Staging failed: {exc}", stage="Staging") from exc
        staged_box.append(staged_prj)

        if plan_cancel.is_set():
            self._cancel_active_job(job, workspace, worker_id, t0, "Cancelled after staging")
            return

        # 2. RUNNING
        self._set_active_state(
            job, PlanState.RUNNING, worker_id, "Running", f"Running on Worker {worker_id}"
        )
        retry_note = f" (retry {attempt}/{self._max_retries})" if attempt > 0 else ""
        self._log(
            "INFO",
            f"Starting plan p{plan_number} on worker {worker_id}{retry_note}",
            worker_id=worker_id,
            plan_number=plan_number,
        )
        try:
            runner = self._get_runner()
            runner.run(
                self._config,
                plan,
                staged_prj,
                worker_id,
                self._make_runner_emitter(job),
                plan_cancel,
            )
        except Exception as exc:
            raise _AttemptFailure(f"Execution failed: {exc}", stage="Execution") from exc

        if plan_cancel.is_set():
            self._cancel_active_job(job, workspace, worker_id, t0, "Cancelled during execution")
            return

        # 3. VERIFYING (strictly before consolidation)
        self._set_active_state(
            job, PlanState.VERIFYING, worker_id, "Verifying", "Verifying HDF results"
        )
        metrics, qa_state = self._verify_staged_hdf(staged_prj, plan_number, t0)

        if plan_cancel.is_set():
            self._cancel_active_job(job, workspace, worker_id, t0, "Cancelled before consolidation")
            return

        # 4. CONSOLIDATING (only verified results reach here)
        self._set_active_state(
            job, PlanState.CONSOLIDATING, worker_id, "Consolidating", "Consolidating results"
        )
        try:
            with self._consolidation_lock:
                output_hdf = Path(workspace.consolidate(worker_id, plan))
        except Exception as exc:
            metrics.output_hdf = None
            base = f"Consolidation failed for verified results: {exc}"
            metrics.summary_message = (
                f"{base} ({metrics.summary_message})" if metrics.summary_message else base
            )
            raise _AttemptFailure(
                f"Plan p{plan_number} passed QA verification but consolidation failed: {exc}. "
                "Preserving worker workspace so verified results are not lost.",
                stage="Consolidation",
                metrics=metrics,
                retryable=False,
                force_retain=True,
            ) from exc

        # 5. SUCCESS + CLEANUP
        metrics.output_hdf = output_hdf
        summary_msg = metrics.summary_message or (
            "Completed with warnings"
            if qa_state is PlanState.COMPLETED_WITH_WARNINGS
            else "Completed"
        )
        self._cleanup_slot_safely(workspace, worker_id, plan_number)
        self._finalize_job(
            job, qa_state, summary_msg, worker_id=worker_id, metrics=metrics, progress=100.0
        )
        self._log(
            "WARNING" if qa_state is PlanState.COMPLETED_WITH_WARNINGS else "INFO",
            f"Plan p{plan_number} {qa_state.value}: {summary_msg} -> {output_hdf}",
            worker_id=worker_id,
            plan_number=plan_number,
        )

    def _begin_attempt(self, job: PlanJob, worker_id: int) -> threading.Event | None:
        with self._lock:
            if self._cancel_event.is_set():
                return None
            cancel_ev = threading.Event()
            self._active_cancels[job.plan_number] = cancel_ev
            job.worker_id = worker_id
            job.started_at = datetime.now(UTC)
            job.finished_at = None
            job.progress_percent = 0.0
            job.stage = ""
            job.sim_time = ""
            job.eta_seconds = None
            job.qa = PlanQaMetrics()
            return cancel_ev

    def _verify_staged_hdf(
        self, staged_prj: Path, plan_number: str, t0: float
    ) -> tuple[PlanQaMetrics, PlanState]:
        staged_hdf = staged_prj.with_name(f"{staged_prj.stem}.p{plan_number}.hdf")
        if not staged_hdf.is_file():
            raise _AttemptFailure(
                f"Expected output HDF not found: {staged_hdf.name}", stage="Verification"
            )
        try:
            inspector = self._hdf_inspector or _lazy("hdf_qa", "inspect_hdf")
            classifier = self._qa_classifier or _lazy("hdf_qa", "classify_qa")
            metrics = inspector(
                staged_hdf,
                max_vol_error_pct_warn=self._config.max_vol_error_pct_warn,
                max_wsel_error_warn=self._config.max_wsel_error_warn,
            )
            if metrics.wall_seconds <= 0.0:
                metrics.wall_seconds = time.monotonic() - t0
            qa_state = classifier(metrics, self._config)
        except Exception as exc:
            raise _AttemptFailure(
                f"HDF verification error: {exc}", stage="Verification"
            ) from exc

        if not metrics.completion_verified or qa_state not in _VERIFIED_STATES:
            detail = metrics.summary_message or "HDF completion was not verified"
            metrics.summary_message = detail
            raise _AttemptFailure(detail, stage="Verification", metrics=metrics)
        return metrics, qa_state

    # ------------------------------------------------------------------
    # State Transitions, Output Protection, Manifest & Cleanup Helpers
    # ------------------------------------------------------------------

    def _get_runner(self) -> PlanRunnerProtocol:
        if self._runner is not None:
            return self._runner
        factory = self._runner_factory or _lazy("runner", "PlanRunner")
        return factory()

    def _make_runner_emitter(self, job: PlanJob) -> Callable[[object], None]:
        def _forward(event: object) -> None:
            if isinstance(event, PlanProgressEvent) and event.plan_number == job.plan_number:
                with self._lock:
                    job.stage = event.stage
                    if event.percent is not None:
                        job.progress_percent = event.percent
                    if event.sim_time:
                        job.sim_time = event.sim_time
                    job.eta_seconds = event.eta_seconds
            self._safe_emit(event)

        return _forward

    def _can_retry(self, attempt: int, plan_cancel: threading.Event) -> bool:
        return (
            attempt < self._max_retries
            and not plan_cancel.is_set()
            and not self._cancel_event.is_set()
            and not self._stop_event.is_set()
        )

    def _set_active_state(
        self, job: PlanJob, state: PlanState, worker_id: int, stage: str, message: str
    ) -> None:
        with self._lock:
            job.state = state
            job.worker_id = worker_id
            job.stage = stage
            job.status_message = message
        self._safe_emit(
            PlanStateEvent(
                plan_number=job.plan_number, state=state, worker_id=worker_id, message=message
            )
        )
        self._emit_worker_status(worker_id, job.plan_number, f"{stage} p{job.plan_number}")

    def _cancel_active_job(
        self,
        job: PlanJob,
        workspace: WorkspaceManagerProtocol,
        worker_id: int,
        t0: float,
        message: str,
    ) -> None:
        self._cleanup_slot_safely(workspace, worker_id, job.plan_number)
        metrics = PlanQaMetrics(
            completion_verified=False, wall_seconds=time.monotonic() - t0, summary_message=message
        )
        self._finalize_job(
            job, PlanState.CANCELLED, message, worker_id=worker_id, metrics=metrics
        )
        self._log(
            "WARNING",
            f"Plan p{job.plan_number}: {message}.",
            worker_id=worker_id,
            plan_number=job.plan_number,
        )

    def _fail_job(
        self,
        job: PlanJob,
        workspace: WorkspaceManagerProtocol,
        worker_id: int,
        metrics: PlanQaMetrics,
        *,
        staged_prj: Path | None,
        force_retain: bool,
    ) -> bool:
        """Finalize failed job while protecting outputs; return whether slot is reusable."""
        plan_number = job.plan_number
        should_retain = staged_prj is not None and (
            force_retain or self._config.keep_failed_workers
        )
        slot_healthy = True

        if should_retain:
            try:
                retained_dir = Path(workspace.retain(worker_id, job.descriptor))
                metrics.retained_worker_dir = retained_dir
                self._log(
                    "INFO",
                    f"Preserved worker workspace for plan p{plan_number} at: {retained_dir}",
                    worker_id=worker_id,
                    plan_number=plan_number,
                )
            except Exception as retain_exc:
                # Never clean a slot whose retain failed; retire slot to prevent overwriting.
                if staged_prj is not None:
                    metrics.retained_worker_dir = staged_prj.parent
                slot_healthy = False
                self._log(
                    "ERROR",
                    f"Failed to retain worker {worker_id} workspace for plan p{plan_number}: "
                    f"{retain_exc}. Worker slot retired without cleanup to protect outputs.",
                    worker_id=worker_id,
                    plan_number=plan_number,
                )
        else:
            self._cleanup_slot_safely(workspace, worker_id, plan_number)

        summary_msg = metrics.summary_message or "Failed"
        self._finalize_job(
            job, PlanState.FAILED, summary_msg, worker_id=worker_id, metrics=metrics
        )
        return slot_healthy

    def _finalize_job(
        self,
        job: PlanJob,
        state: PlanState,
        message: str,
        *,
        worker_id: int | None = None,
        metrics: PlanQaMetrics | None = None,
        progress: float | None = None,
        write_manifest: bool = True,
    ) -> bool:
        """Idempotently transition ``job`` to a terminal state, update manifest, and emit."""
        final_metrics = metrics or PlanQaMetrics(
            completion_verified=False,
            wall_seconds=0.0,
            error_count=1 if state is PlanState.FAILED else 0,
            summary_message=message,
        )
        with self._lock:
            if job.plan_number in self._finalized_plans:
                return False
            self._finalized_plans.add(job.plan_number)
            job.state = state
            job.worker_id = worker_id
            job.stage = state.value.replace("_", " ").title()
            if progress is not None:
                job.progress_percent = progress
            job.finished_at = datetime.now(UTC)
            job.status_message = message
            job.qa = final_metrics

        if write_manifest:
            self._write_manifest()
        self._safe_emit(
            PlanStateEvent(
                plan_number=job.plan_number, state=state, worker_id=worker_id, message=message
            )
        )
        self._safe_emit(
            PlanFinishedEvent(plan_number=job.plan_number, state=state, metrics=final_metrics)
        )
        return True

    def _drain_and_finalize_remaining(self) -> None:
        with self._lock:
            self._queue.clear()
        if self._cancel_event.is_set():
            state, msg = PlanState.CANCELLED, "Cancelled before start"
        elif self._stop_event.is_set():
            state, msg = PlanState.CANCELLED, "Not started (batch stopped gracefully)"
        else:
            state, msg = PlanState.FAILED, "Not started (no healthy worker slots remaining)"
        if self._finalize_non_terminal_jobs(state, msg) and state is PlanState.FAILED:
            self._log("ERROR", msg)

    def _finalize_non_terminal_jobs(self, state: PlanState, message: str) -> int:
        return sum(
            1
            for job in self.jobs
            if self._finalize_job(job, state, message, write_manifest=False)
        )

    def _cleanup_slot_safely(
        self, workspace: WorkspaceManagerProtocol, worker_id: int, plan_number: str
    ) -> None:
        try:
            workspace.cleanup(worker_id)
        except Exception as exc:
            self._log(
                "ERROR",
                f"Worker {worker_id} cleanup failed after plan p{plan_number}: {exc}",
                worker_id=worker_id,
                plan_number=plan_number,
            )

    def _close_workspace_safely(self) -> None:
        if self._workspace is None:
            return
        try:
            self._workspace.close()
        except Exception as exc:
            self._log("ERROR", f"Workspace close failed: {exc}")

    def _write_manifest(self) -> None:
        if self._manifest_writer is None:
            return
        with self._manifest_lock:
            try:
                self._manifest_writer.write()
                self._last_manifest_write_ok = True
            except Exception as exc:
                self._last_manifest_write_ok = False
                self._log("ERROR", f"Failed to write run manifest: {exc}")

    def _finish_batch(self) -> BatchFinishedEvent:
        manifest_path = self.manifest_path
        with self._lock:
            event = BatchFinishedEvent(
                manifest_path=manifest_path, summary=_build_summary(self._jobs)
            )
            if self._batch_finished_emitted:
                return event
            self._batch_finished_emitted = True
        self._safe_emit(event)
        return event

    def _emit_worker_status(
        self, worker_id: int, plan_number: str | None, status_text: str
    ) -> None:
        self._safe_emit(
            WorkerStatusEvent(
                worker_id=worker_id, plan_number=plan_number, status_text=status_text
            )
        )

    def _log(
        self,
        level: str,
        text: str,
        *,
        worker_id: int | None = None,
        plan_number: str | None = None,
    ) -> None:
        self._safe_emit(
            LogEvent(
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                level=level,
                text=text,
                worker_id=worker_id,
                plan_number=plan_number,
            )
        )

    def _safe_emit(self, event: object) -> None:
        try:
            self._emit(event)
        except Exception:
            logger.exception("Unhandled exception inside BatchScheduler emit callback")
