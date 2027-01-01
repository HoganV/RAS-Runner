"""Dynamic multi-worker batch scheduler for parallel HEC-RAS plan execution."""

from __future__ import annotations

import importlib
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from ras_parallel_runner.engine._pause_state import PauseRequest
from ras_parallel_runner.engine._workspace_fs import MapperTerrain, safe_rmtree, stale_input_reason
from ras_parallel_runner.engine.progress_parser import _SUBSTEP_STAGES, parse_plan_simulation_window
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

logger = logging.getLogger(__name__)

_VERIFIED_STATES = frozenset({PlanState.COMPLETED, PlanState.COMPLETED_WITH_WARNINGS})


class WorkspaceManagerProtocol(Protocol):
    """Contract expected from ``engine.workspace.WorkspaceManager``."""

    destination: Path
    manifest_dir: Path
    run_dir: Path
    terrain_inputs: frozenset[Path]
    prior_inputs: dict[Path, frozenset[Path]]

    def inspect_source(self) -> None: ...
    def prepare(self, runnable: frozenset[str] | None = None) -> list[str]: ...
    def stage(self, worker_id: int, plan: PlanDescriptor) -> Path: ...
    def consolidate(self, worker_id: int, plan: PlanDescriptor) -> Path: ...
    def retain(self, worker_id: int, plan: PlanDescriptor) -> Path: ...
    def reset_slot(self, worker_id: int) -> None: ...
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
    def retry_write(self) -> None: ...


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
    project_prj: Path,
    plan: PlanDescriptor,
    hdf_path: Path,
    *,
    mapper: MapperTerrain | None = None,
) -> tuple[bool, str]:
    """Return ``(is_current, reason)`` comparing audited (or fallback) inputs to ``hdf_path``."""
    if plan.input_files:
        inputs = [Path(p) for p in plan.input_files]
    else:
        inputs = [_plan_file(project_prj, plan)]
        if plan.geometry_number:
            inputs.append(project_prj.with_name(f"{project_prj.stem}.g{plan.geometry_number}"))
        if plan.flow_number:
            prefix = "f" if plan.is_steady else "u"
            inputs.append(project_prj.with_name(f"{project_prj.stem}.{prefix}{plan.flow_number}"))

    reason = stale_input_reason(hdf_path, inputs, plan.input_dirs, mapper=mapper)
    return reason is None, reason or ""


def order_jobs(jobs: Sequence[PlanJob], queue_order: QueueOrder) -> list[PlanJob]:
    """Prioritize measured runtimes, then simulation windows, then unknown durations."""
    ordered = list(jobs)
    if queue_order is QueueOrder.TABLE_ORDER:
        return ordered
    direction = -1 if queue_order is QueueOrder.LONGEST_FIRST else 1

    def priority(job: PlanJob) -> tuple[int, float]:
        plan = job.descriptor
        if plan.prior_runtime_seconds is not None:
            return 0, direction * plan.prior_runtime_seconds
        if plan.plan_file and not plan.is_steady:
            window = parse_plan_simulation_window(plan.plan_file)
            if window is not None:
                return 1, direction * window.total_seconds
        return 2, 0.0

    ordered.sort(key=priority)
    return ordered


def select_retry_plans(
    jobs: Sequence[PlanJob], *, include_warnings: bool = False
) -> list[str]:
    """Return plan numbers from ``jobs`` that did not finish cleanly."""
    done = _VERIFIED_STATES | {PlanState.SKIPPED}
    return [
        job.plan_number for job in jobs
        if job.state not in done or (include_warnings and job.needs_review)
    ]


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
        in_place_confirmed=False,
        affinity_masks=(),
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

        self._lock = threading.Condition()
        self._pending_cancellations = 0
        self._consolidation_lock = threading.Lock()
        self._manifest_io = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ras-manifest")
        self._manifest_jobs: list[PlanJob] = []

        self._stop_event = threading.Event()
        self._cancel_event = threading.Event()
        self._pause_event = PauseRequest()
        self._stop_logged = False
        self._cancel_logged = False
        self._started = False
        self._batch_finished_emitted = False

        # The UI can issue queue commands as soon as it receives this scheduler,
        # including before run() starts and while the source tree is being read.
        self._jobs, self._selection_errors, self._duplicates = self._build_selected_jobs()
        self._finalized_plans: set[str] = set()
        self._queue: deque[PlanJob] = deque(self._jobs)
        self._promoted: set[str] = set()
        self._worker_limit = config.max_workers
        self._pool_size = 0
        self._geom_cache: Path | None = None
        self._cached_plans: set[str] = set()
        self._preprocessing: set[str] = set()
        self._geometry_display_job: PlanJob | None = None
        self._preprocess_cancel = threading.Event()
        self._active_cancels: dict[str, threading.Event] = {}
        self._workspace: WorkspaceManagerProtocol | None = None
        self._manifest_writer: ManifestWriterProtocol | None = None
        self._last_manifest_write_ok = False
        self._manifest_error: str | None = None
        self._retrying_manifest = False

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
        with self._lock:
            if self._manifest_writer is None or not self._last_manifest_write_ok:
                return None
            path = self._manifest_writer.path
        return path if path.is_file() else None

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

    def move_to_top(self, plan_number: str) -> bool:
        """Promote a queued plan without interrupting an assigned slot."""
        with self._lock:
            if self._stop_event.is_set():
                return False
            for idx, job in enumerate(self._queue):
                if job.plan_number == plan_number:
                    del self._queue[idx]
                    self._queue.appendleft(job)
                    if job.state is PlanState.PENDING:
                        self._promoted.add(plan_number)
                    break
            else:
                return False
        self._log("INFO", f"Moved p{plan_number} to the front of the queue.")
        return True

    def lower_worker_limit(self, limit: int) -> bool:
        """Retire excess slots after their current plan; never preempt an active run."""
        with self._lock:
            if self._stop_event.is_set() or not 1 <= limit < self._worker_limit:
                return False
            self._worker_limit = limit
            self._lock.notify_all()
        self._log("INFO", f"Worker limit reduced to {limit}. Active plans will finish.")
        return True

    def pause_all(self) -> bool:
        """Request a local batch pause; return whether the request changed."""
        return self._set_pause_requested(True)

    def resume_all(self) -> bool:
        """Clear a local batch pause request; return whether the request changed."""
        return self._set_pause_requested(False)

    def _set_pause_requested(self, paused: bool) -> bool:
        with self._lock:
            if (
                self._config.remote_profile is not None
                or self._stop_event.is_set()
                or self._batch_finished_emitted
                or self._pause_event.is_set() == paused
            ):
                return False
            if paused:
                self._pause_event.set()
            else:
                self._pause_event.clear()
            self._lock.notify_all()
        self._log("INFO", "Batch pause requested." if paused else "Batch resume requested.")
        return True

    def stop_after_current(self) -> None:
        """Stop dequeuing new plans while allowing active workers to finish cleanly."""
        with self._lock:
            self._stop_event.set()
            self._preprocess_cancel.set()
            self._pause_event.clear()
            self._lock.notify_all()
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
            self._preprocess_cancel.set()
            for cancel_ev in self._active_cancels.values():
                cancel_ev.set()
            self._pause_event.clear()
            self._lock.notify_all()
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
                self._lock.notify_all()
            else:
                for idx, job in enumerate(self._queue):
                    if job.plan_number == plan_number:
                        del self._queue[idx]
                        cancelled_job = job
                        self._pending_cancellations += 1
                        self._preprocessing.discard(plan_number)
                        if not self._preprocessing:
                            self._preprocess_cancel.set()
                        if job is self._geometry_display_job:
                            self._transfer_geometry_display(job)
                        self._lock.notify_all()
                        break

        if active_event is not None:
            self._log(
                "WARNING",
                f"Cancellation requested for active plan p{plan_number}.",
                plan_number=plan_number,
            )
            return True
        if cancelled_job is not None:
            try:
                self._finalize_job(cancelled_job, PlanState.CANCELLED, "Cancelled before start")
                self._log(
                    "WARNING", f"Cancelled queued plan p{plan_number}.", plan_number=plan_number
                )
            finally:
                with self._lock:
                    self._pending_cancellations -= 1
                    self._lock.notify_all()
            return True
        return False

    def _transfer_geometry_display(self, previous: PlanJob) -> None:
        """Move only the shared slot display while holding the queue lock."""
        replacement = next(
            (job for job in self._queue if job.plan_number in self._preprocessing), None
        )
        self._geometry_display_job = replacement
        if replacement is None or self._preprocess_cancel.is_set():
            return
        replacement.state = PlanState.PREPROCESSING
        replacement.worker_id = previous.worker_id
        replacement.stage = replacement.status_message = previous.stage
        # The next fresh worker sample can supply a percentage for the new row.
        replacement.progress_percent = None
        self._safe_emit(
            PlanStateEvent(
                replacement.plan_number, replacement.state, replacement.worker_id, replacement.stage
            )
        )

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
            # No output is announced as final until the last snapshot is durable.
            self._manifest_io.shutdown(wait=True)
            self._close_workspace_safely()

        return self._finish_batch()

    def _run_body(self, worker_threads: list[threading.Thread]) -> None:
        if self._duplicates:
            duplicates = ", ".join(self._duplicates)
            self._log("WARNING", f"Ignoring duplicate selected plans: {duplicates}")

        if self._cancel_event.is_set() or self._stop_event.is_set():
            msg = (
                "Cancelled before start"
                if self._cancel_event.is_set()
                else "Not started (batch stopped gracefully)"
            )
            self._finalize_non_terminal_jobs(PlanState.CANCELLED, msg)
            return

        preflight_error = self._preflight(self._selection_errors)
        if preflight_error is not None:
            self._finalize_non_terminal_jobs(PlanState.FAILED, preflight_error)
            return

        ws_factory = self._workspace_factory or _lazy("workspace", "WorkspaceManager")
        self._workspace = ws_factory(self._config)
        try:
            inspect_source = getattr(self._workspace, "inspect_source", None)
            if inspect_source is None:
                # Injected single-phase workspaces expose terrain only after prepare().
                warnings = self._workspace.prepare()
                skipped = self._check_existing_results()
            else:
                inspect_source()
                skipped = self._check_existing_results()
                with self._lock:
                    runnable = frozenset(
                        job.plan_number for job in self._queue
                        if job.plan_number not in skipped and not self._stop_event.is_set()
                    )
                warnings = self._workspace.prepare(runnable)
        except Exception as exc:
            from ras_parallel_runner.engine.workspace import CopybackConflict

            msg = f"Workspace preparation failed: {exc}"
            self._log("ERROR", msg)
            if isinstance(exc, CopybackConflict):
                self._safe_emit(CopybackBlockedEvent(str(exc)))
            self._finalize_non_terminal_jobs(PlanState.FAILED, msg)
            return

        for warning in warnings or ():
            self._log("WARNING", str(warning))

        mf_factory = self._manifest_factory or _lazy("manifest", "ManifestWriter")
        manifest_dir = getattr(self._workspace, "manifest_dir", self._workspace.destination)
        self._manifest_jobs = [replace(job) for job in self._jobs]
        self._manifest_writer = mf_factory(self._config, manifest_dir, self._manifest_jobs)

        if self._cancel_event.is_set() or self._stop_event.is_set():
            msg = (
                "Cancelled before start"
                if self._cancel_event.is_set()
                else "Not started (batch stopped gracefully)"
            )
            self._finalize_non_terminal_jobs(PlanState.CANCELLED, msg)
            self._write_manifest()
            return

        self._enqueue_jobs(skipped)
        self._write_manifest()
        if self._config.dedup_geompre and not self._stop_event.is_set():
            self._prepare_shared_geometry()

        if not (self._cancel_event.is_set() or self._stop_event.is_set()):
            with self._lock:
                queued_count = len(self._queue)
                worker_count = min(self._worker_limit, queued_count)
                self._pool_size = worker_count
            if queued_count > 0:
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

    def _build_selected_jobs(self) -> tuple[list[PlanJob], list[str], list[str]]:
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

        if unknown_selected:
            errors.append(
                f"Selected plan(s) not found in project inventory: {', '.join(unknown_selected)}"
            )
        return jobs, errors, dup_selected

    def _preflight(self, prior_errors: list[str]) -> str | None:
        errors = list(prior_errors)
        cfg = self._config
        if cfg.output_mode is OutputMode.IN_PLACE:
            if not cfg.in_place_confirmed:
                errors.append("Copy-back requires confirmation; use working_copy otherwise.")
        elif cfg.output_mode is not OutputMode.WORKING_COPY:
            errors.append(f"Unsupported output mode: {cfg.output_mode}")
        if cfg.remote_profile is not None:
            try:
                self._config = _lazy("remote", "prepare_remote_config")(cfg)
                backend = self._config.remote_backend
                self._log("INFO", f"Remote backend: {backend}. Geometry runs on each worker.")
            except Exception as exc:
                errors.append(f"Invalid remote profile: {exc}")
        elif cfg.affinity_mode is AffinityMode.DISJOINT_PINNED:
            try:
                masks = _lazy("hardware", "disjoint_affinity_masks")(cfg.max_workers, cfg.num_cores)
                self._config = replace(cfg, affinity_masks=masks)
                self._log("INFO", f"Disjoint CPU affinity masks: {masks}")
            except Exception as exc:
                errors.append(f"Cannot assign disjoint CPU affinity: {exc}")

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

    def _check_existing_results(self) -> dict[str, PlanQaMetrics]:
        """Defer announcing skips until the workspace confirms the snapshot is still valid."""
        if not self._config.smart_skip:
            return {}
        if self._config.clear_geompre or self._config.force_geompre:
            self._log(
                "INFO", "Smart skip bypassed because clear_geompre or force_geompre is enabled."
            )
            return {}

        skipped = {}
        for job in self.jobs:
            if self._stop_event.is_set():
                break
            if job.state is PlanState.PENDING:
                metrics = self._verified_current_result(job.descriptor)
                if metrics is not None:
                    skipped[job.plan_number] = metrics
        return skipped

    def _enqueue_jobs(self, skipped: dict[str, PlanQaMetrics]) -> None:
        # Compute runtime priorities outside the lock. Cancellation and promotion
        # may still change the queue while we read plan simulation windows.
        runnable = [job for job in self.jobs if job.plan_number not in skipped]
        ordered = order_jobs(runnable, self._config.queue_order)
        rank = {job.plan_number: i for i, job in enumerate(ordered)}
        with self._lock:
            pending = list(self._queue)
            to_skip = [job for job in pending if job.plan_number in skipped]
            queued = [job for job in pending if job.plan_number not in skipped]
            queued.sort(
                key=lambda j: -1 if j.plan_number in self._promoted else rank[j.plan_number]
            )
            self._queue = deque(queued)
            for job in queued:
                job.state = PlanState.QUEUED
                job.stage = "Queued"
                job.status_message = "Queued"

        for job in to_skip:
            metrics = skipped[job.plan_number]
            job.started_at = datetime.now(UTC)
            msg = "Skipped (existing HDF is current and verified)"
            if metrics.has_warnings:
                msg += f" — {metrics.summary_message or 'QA warnings need review'}"
            self._finalize_job(
                job, PlanState.SKIPPED, msg, metrics=metrics, progress=100.0, write_manifest=False
            )
            self._log(
                "WARNING" if metrics.has_warnings else "INFO",
                f"Plan p{job.plan_number}: {msg}.", plan_number=job.plan_number,
            )
        for job in queued:
            # An earlier event callback may already have cancelled this queued plan.
            with self._lock:
                if job.state is not PlanState.QUEUED:
                    continue
                self._safe_emit(
                    PlanStateEvent(
                        plan_number=job.plan_number,
                        state=PlanState.QUEUED,
                        worker_id=None,
                        message="Queued",
                    )
                )

    def _verified_current_result(self, plan: PlanDescriptor) -> PlanQaMetrics | None:
        if plan.existing_status is not ExistingResultStatus.COMPLETE:
            return None
        # The normal mtime check covers edits and removals from the original
        # inventory. A newly added file can still have an old timestamp.
        if not getattr(self._workspace, "terrain_inputs", frozenset()).issubset(plan.input_files):
            self._log(
                "INFO",
                f"Terrain inputs changed after loading; queuing p{plan.plan_number}.",
                plan_number=plan.plan_number,
            )
            return None
        prior_inputs = getattr(self._workspace, "prior_inputs", {})
        if any(
            flow in prior_inputs and not prior_inputs[flow].issubset(plan.input_files)
            for flow in plan.input_files
        ):
            self._log(
                "INFO",
                f"Prior solution inputs changed after loading; queuing p{plan.plan_number}.",
                plan_number=plan.plan_number,
            )
            return None

        project_prj = Path(self._config.project_prj)
        hdf_path = _existing_hdf(project_prj, plan)
        expected = project_prj.with_name(f"{project_prj.stem}.p{plan.plan_number}.hdf")
        if hdf_path.absolute() != expected.absolute():
            self._log("WARNING", f"Unexpected result path for p{plan.plan_number}: {hdf_path}")
            return None
        is_current, reason = _existing_hdf_is_current(
            project_prj, plan, hdf_path, mapper=getattr(self._workspace, "mapper_terrain", None)
        )
        if not is_current:
            self._log(
                "INFO",
                f"Plan p{plan.plan_number} not skipped ({reason}); queuing.",
                plan_number=plan.plan_number,
            )
            return None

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
            return None

        if not metrics.completion_verified or qa_state not in _VERIFIED_STATES:
            self._log(
                "INFO",
                f"Plan p{plan.plan_number} existing HDF is not verified complete; queuing.",
                plan_number=plan.plan_number,
            )
            return None

        return replace(
            metrics, output_hdf=hdf_path, has_warnings=qa_state is PlanState.COMPLETED_WITH_WARNINGS
        )

    # ------------------------------------------------------------------
    # Worker Loop & Single-Plan Execution
    # ------------------------------------------------------------------

    def _prepare_shared_geometry(self) -> None:
        """Preprocess shared geometry once, before opening the parallel worker pool.

        Members stay in the queue throughout, so they can still be promoted or
        individually cancelled. Only the last cancellation stops the shared work.
        """
        assert self._workspace is not None
        ws = self._workspace
        with self._lock:
            plans = [job.descriptor for job in self._queue]
        if len(plans) < 2:
            return
        try:
            groups = _lazy("geom_dedup", "geometry_groups")(self._config, plans)
            if not groups:
                return
            root = ws.run_dir / "_geom_cache"
            root.mkdir()
            self._geom_cache = root
        except Exception as exc:
            self._log("WARNING", f"Geometry cache unavailable; using independent runs: {exc}")
            return

        for label, group in groups.items():
            numbers = {p.plan_number for p in group}
            with self._lock:
                while True:
                    members = [job for job in self._queue if job.plan_number in numbers]
                    if len(members) < 2 or not self._pause_event.is_set():
                        break
                    self._lock.wait()
                if self._stop_event.is_set():
                    break
                if len(members) < 2:
                    continue
                self._preprocessing = {job.plan_number for job in members}
                self._preprocess_cancel.clear()
            self._prepare_geometry_group(ws, root, label, members)

    def _prepare_geometry_group(
        self, ws: WorkspaceManagerProtocol, root: Path, label: str, members: list[PlanJob]
    ) -> None:
        rep = members[0]
        worker_id = 1
        staging = f"Staging {label}"
        staging_attempted = False
        accepting_events = True

        def emit_geometry(event: object) -> None:
            # Serialize delivery with queue cancellation; a cancelled plan stays
            # terminal even when its staged slot is still serving other members.
            with self._lock:
                if self._preprocess_cancel.is_set():
                    return
                display = self._geometry_display_job
                if display is None:
                    return
                if isinstance(event, PlanProgressEvent):
                    display.stage = display.status_message = event.stage
                    display.progress_percent = event.percent
                if isinstance(event, (PlanProgressEvent, WorkerStatusEvent)):
                    if event.plan_number != display.plan_number:
                        event = replace(event, plan_number=display.plan_number)
                self._safe_emit(event)

        def forward_preparation(event: object) -> None:
            with self._lock:
                if accepting_events:
                    emit_geometry(event)

        def emit_phase(stage: str) -> None:
            emit_geometry(PlanProgressEvent(rep.plan_number, worker_id, stage))
            emit_geometry(WorkerStatusEvent(worker_id, rep.plan_number, stage))

        try:
            self._mark_geometry_group(members, label, staging, worker_id)
            emit_phase(staging)
            self._write_manifest()
            if self._preprocess_cancel.is_set():
                return
            staging_attempted = True
            staged = ws.stage(worker_id, rep.descriptor)
            if self._preprocess_cancel.is_set():
                return
            try:
                _lazy("geom_dedup", "prepare_geometry")(
                    self._config, rep.descriptor, staged, root,
                    forward_preparation, self._preprocess_cancel,
                )
            finally:
                with self._lock:
                    accepting_events = False
            with self._lock:
                if not self._preprocess_cancel.is_set():
                    self._cached_plans.update(self._preprocessing)
                    count = len(self._preprocessing)
                    self._log("INFO", f"Cached shared geometry {label} for {count} plan(s).")
        except Exception as exc:
            if not self._preprocess_cancel.is_set():
                self._log("WARNING", f"Cannot cache {label}; running independently: {exc}")
        finally:
            if staging_attempted:
                emit_phase("Cleaning up geometry")
                self._cleanup_slot_safely(ws, worker_id, rep.plan_number)
            with self._lock:
                self._preprocessing.clear()
                self._geometry_display_job = None
            self._emit_worker_status(worker_id, None, "Idle")
            self._mark_geometry_group(members, label)

    def _mark_geometry_group(
        self,
        members: list[PlanJob],
        label: str,
        stage: str = "Queued",
        worker_id: int | None = None,
    ) -> None:
        state = PlanState.PREPROCESSING if worker_id is not None else PlanState.QUEUED
        for job in members:
            with self._lock:
                if self._stop_event.is_set():
                    break
                if job not in self._queue:
                    continue
                if worker_id is not None and self._geometry_display_job is None:
                    self._geometry_display_job = job
                slot = worker_id if job is self._geometry_display_job else None
                if slot is not None and job.state is state:
                    continue  # A cancellation already transferred the display to this job.
                message = (
                    f"Waiting for {label}"
                    if state is PlanState.PREPROCESSING and slot is None
                    else stage
                )
                job.state = state
                job.worker_id = slot
                job.stage = job.status_message = message
                job.progress_percent = None
                job.sim_time = ""
                job.eta_seconds = None
                self._safe_emit(PlanStateEvent(job.plan_number, state, slot, message))

    def _worker_loop(self, worker_id: int) -> None:
        self._emit_worker_status(worker_id, None, "Idle")
        retired = False
        while True:
            with self._lock:
                self._lock.wait_for(
                    lambda: self._pool_size > self._worker_limit
                    or self._stop_event.is_set()
                    or not self._queue
                    or not self._pause_event.is_set()
                )
                # Retire the *next idle* slot, regardless of its ID. A fast slot
                # must not take more work while slower slots still exceed the cap.
                if self._pool_size > self._worker_limit:
                    self._pool_size -= 1
                    retired = True
                    break
                if self._stop_event.is_set() or self._cancel_event.is_set() or not self._queue:
                    break
                job = self._queue.popleft()
                # Ownership spans dequeue through the last retry, including cleanup.
                plan_cancel = threading.Event()
                self._active_cancels[job.plan_number] = plan_cancel

            try:
                slot_healthy = self._execute_job(worker_id, job, plan_cancel)
            except Exception as exc:
                logger.exception("Unhandled error in worker %s for p%s", worker_id, job.plan_number)
                msg = f"Unexpected worker error: {exc}"
                self._log("ERROR", msg, worker_id=worker_id, plan_number=job.plan_number)
                self._finalize_job(job, PlanState.FAILED, msg, worker_id=worker_id)
                slot_healthy = False

            if not slot_healthy:
                with self._lock:
                    self._pool_size -= 1
                self._emit_worker_status(worker_id, None, "Retired (slot preserved)")
                return
            self._emit_worker_status(worker_id, None, "Idle")

        status = "Stopped" if self._stop_event.is_set() else "Idle"
        if retired:
            status = "Retired"
        self._emit_worker_status(worker_id, None, status)

    def _execute_job(self, worker_id: int, job: PlanJob, plan_cancel: threading.Event) -> bool:
        """Run staging, execution, HDF QA, and consolidation with unified failure/retry handling."""
        assert self._workspace is not None
        workspace = self._workspace
        plan_number = job.plan_number

        for attempt in range(self._max_retries + 1):
            if attempt > 0:
                self._wait_for_resume(plan_cancel)
            t0 = time.monotonic()
            if plan_cancel.is_set() or (attempt > 0 and self._stop_event.is_set()):
                self._finalize_job(
                    job, PlanState.CANCELLED, "Cancelled before staging", worker_id=worker_id
                )
                return True
            self._begin_attempt(job, worker_id)

            staged_box: list[Path] = []
            try:
                self._run_attempt(workspace, worker_id, job, attempt, t0, plan_cancel, staged_box)
                return True
            except _AttemptFailure as failure:
                if not plan_cancel.is_set():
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

                # The error callback may have cancelled a retry. Stop accepting
                # requests before deciding whether to clean up or retain this slot.
                with self._lock:
                    self._active_cancels.pop(plan_number, None)
                if plan_cancel.is_set() and not failure.force_retain:
                    self._cancel_active_job(
                        job, workspace, worker_id, t0, f"Cancelled during {failure.stage.lower()}"
                    )
                    return True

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
            effective_config = self._config
            if plan_number in self._cached_plans and not plan_cancel.is_set():
                try:
                    effective_config = _lazy("geom_dedup", "seed_geometry")(
                        self._config, plan, staged_prj, self._geom_cache
                    )
                except Exception as exc:
                    # A failed overlay can leave a partial geometry or a changed
                    # plan flag. Discard the entire slot before falling back.
                    self._log(
                        "WARNING", f"Restaging p{plan_number} without geometry cache: {exc}",
                        worker_id=worker_id, plan_number=plan_number,
                    )
                    workspace.cleanup(worker_id)
                    staged_prj = Path(workspace.stage(worker_id, plan))
        except Exception as exc:
            raise _AttemptFailure(f"Staging failed: {exc}", stage="Staging") from exc
        staged_box.append(staged_prj)

        if not self._wait_for_resume(plan_cancel):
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
        except Exception as exc:
            raise _AttemptFailure(f"Execution failed: {exc}", stage="Execution") from exc
        # Status callbacks and runner creation can take time after the staging gate.
        if not self._wait_for_resume(plan_cancel):
            self._cancel_active_job(job, workspace, worker_id, t0, "Cancelled after staging")
            return
        try:
            runner.run(
                effective_config,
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
                # Cancellation is accepted until we commit to publishing under
                # the copy lock. Do not hold the scheduler lock across file I/O.
                with self._lock:
                    self._active_cancels.pop(plan_number, None)
                output_hdf = (
                    None if plan_cancel.is_set() else Path(workspace.consolidate(worker_id, plan))
                )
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

        if output_hdf is None:
            self._cancel_active_job(job, workspace, worker_id, t0, "Cancelled before consolidation")
            return

        # 5. SUCCESS + CLEANUP
        metrics.output_hdf = output_hdf
        summary_msg = metrics.summary_message or (
            "Completed with warnings"
            if qa_state is PlanState.COMPLETED_WITH_WARNINGS
            else "Completed"
        )
        with self._lock:
            job.stage = "Cleaning up"
            job.eta_seconds = None
            sim_time = job.sim_time
        self._emit_worker_status(worker_id, plan_number, "Cleaning up")
        self._safe_emit(
            PlanProgressEvent(
                plan_number=plan_number,
                worker_id=worker_id,
                stage="Cleaning up",
                percent=None,
                sim_time=sim_time,
                eta_seconds=None,
            )
        )
        self._cleanup_slot_safely(workspace, worker_id, plan_number, reuse=True)
        self._finalize_job(
            job, qa_state, summary_msg, worker_id=worker_id, metrics=metrics, progress=100.0
        )
        self._log(
            "WARNING" if qa_state is PlanState.COMPLETED_WITH_WARNINGS else "INFO",
            f"Plan p{plan_number} {qa_state.value}: {summary_msg} -> {output_hdf}",
            worker_id=worker_id,
            plan_number=plan_number,
        )

    def _begin_attempt(self, job: PlanJob, worker_id: int) -> None:
        with self._lock:
            job.worker_id = worker_id
            job.started_at = datetime.now(UTC)
            job.finished_at = None
            job.progress_percent = 0.0
            job.stage = ""
            job.sim_time = ""
            job.eta_seconds = None
            job.qa = PlanQaMetrics()

    def _verify_staged_hdf(
        self, staged_prj: Path, plan_number: str, t0: float
    ) -> tuple[PlanQaMetrics, PlanState]:
        staged_hdf = staged_prj.with_name(f"{staged_prj.stem}.p{plan_number}.hdf")
        if not staged_hdf.is_file():
            raise _AttemptFailure(
                f"Expected output HDF not found: {staged_hdf.name}", stage="Verification"
            )
        try:
            inspector = self._hdf_inspector
            if inspector is None:
                if self._config.disable_omp_affinity and self._config.remote_profile is None:
                    from functools import partial

                    inspector = partial(
                        _lazy("hdf_qa", "_inspect_hdf"),
                        ignore_expected_omp_affinity_warning=True,
                    )
                else:
                    inspector = _lazy("hdf_qa", "inspect_hdf")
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
        metrics.has_warnings = qa_state is PlanState.COMPLETED_WITH_WARNINGS
        return metrics, qa_state

    # ------------------------------------------------------------------
    # State Transitions, Output Protection, Manifest & Cleanup Helpers
    # ------------------------------------------------------------------

    def _get_runner(self) -> PlanRunnerProtocol:
        if self._runner is not None:
            return self._runner
        if self._runner_factory:
            return self._runner_factory()
        if self._config.remote_profile is not None:
            return _lazy("remote", "RemotePlanRunner")()
        factory = _lazy("runner", "PlanRunner")
        return factory(pause_event=self._pause_event)

    def _wait_for_resume(self, plan_cancel: threading.Event) -> bool:
        """Block assigned work at a pause boundary unless its own cancel is set."""
        with self._lock:
            self._lock.wait_for(lambda: plan_cancel.is_set() or not self._pause_event.is_set())
            return not plan_cancel.is_set()

    def _make_runner_emitter(self, job: PlanJob) -> Callable[[object], None]:
        def _forward(event: object) -> None:
            if isinstance(event, PlanProgressEvent) and event.plan_number == job.plan_number:
                with self._lock:
                    was_substep = job.stage in _SUBSTEP_STAGES
                    job.stage = event.stage
                    if (
                        event.percent is not None
                        or was_substep
                        or event.stage in _SUBSTEP_STAGES
                    ):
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
            self._active_cancels.pop(job.plan_number, None)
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
        if self._cancel_event.is_set():
            state, msg = PlanState.CANCELLED, "Cancelled before start"
        elif self._stop_event.is_set():
            state, msg = PlanState.CANCELLED, "Not started (batch stopped gracefully)"
        else:
            state, msg = PlanState.FAILED, "Not started (no healthy worker slots remaining)"
        if self._finalize_non_terminal_jobs(state, msg) and state is PlanState.FAILED:
            self._log("ERROR", msg)

    def _finalize_non_terminal_jobs(self, state: PlanState, message: str) -> int:
        with self._lock:
            self._queue.clear()
            # A concurrent GUI cancellation owns its removed job until it has
            # queued the snapshot and sent both terminal events.
            self._lock.wait_for(lambda: not self._pending_cancellations)
        return sum(
            1
            for job in self.jobs
            if self._finalize_job(job, state, message, write_manifest=False)
        )

    def _cleanup_slot_safely(
        self, workspace: WorkspaceManagerProtocol, worker_id: int, plan_number: str,
        *, reuse: bool = False,
    ) -> None:
        try:
            cleanup = workspace.cleanup
            if reuse:
                cleanup = getattr(workspace, "reset_slot", cleanup)
            cleanup(worker_id)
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
        self._log("INFO", "Cleaning up scratch workspace...")
        if self._geom_cache is not None:
            try:
                safe_rmtree(self._geom_cache)
            except OSError as exc:
                self._log("WARNING", f"Geometry cache cleanup failed: {exc}")
        try:
            self._workspace.close()
        except Exception as exc:
            self._log("ERROR", f"Workspace close failed: {exc}")
        for warning in getattr(self._workspace, "cleanup_warnings", ()):
            self._log("WARNING", warning)

    def _write_manifest(self) -> None:
        """Queue a consistent snapshot without making queue controls wait for HDF hashes."""
        if self._manifest_writer is None:
            return
        with self._lock:
            # Descriptors are static; attempts replace, rather than edit, job.qa.
            snapshot = [replace(job) for job in self._jobs]
            self._manifest_io.submit(self._persist_manifest, snapshot)

    def _persist_manifest(self, snapshot: list[PlanJob]) -> None:
        assert self._manifest_writer is not None
        self._manifest_jobs[:] = snapshot
        try:
            self._manifest_writer.write()
        except Exception as exc:
            with self._lock:
                self._last_manifest_write_ok = False
                self._manifest_error = str(exc) or type(exc).__name__
            self._log("ERROR", f"Failed to write run manifest: {exc}")
        else:
            with self._lock:
                self._last_manifest_write_ok = True
                self._manifest_error = None

    def retry_manifest(self) -> Path:
        """Retry only a failed final save, after all asynchronous writes have drained."""
        with self._lock:
            writer = self._manifest_writer
            if (
                writer is None or not self._batch_finished_emitted
                or self._manifest_error is None or self._retrying_manifest
            ):
                raise RuntimeError("No failed final manifest is available to retry.")
            self._retrying_manifest = True
        try:
            writer.retry_write()
            if not writer.path.is_file():
                raise OSError(f"Run manifest is missing: {writer.path}")
            with self._lock:
                self._last_manifest_write_ok = True
                self._manifest_error = None
            return writer.path
        finally:
            with self._lock:
                self._retrying_manifest = False

    def _finish_batch(self) -> BatchFinishedEvent:
        manifest_path = self.manifest_path
        with self._lock:
            if self._manifest_writer is not None and manifest_path is None:
                self._manifest_error = self._manifest_error or "Final manifest file is missing."
            event = BatchFinishedEvent(
                manifest_path=manifest_path, summary=_build_summary(self._jobs),
                manifest_error=self._manifest_error,
            )
            if self._batch_finished_emitted:
                return event
            self._batch_finished_emitted = True
            self._pause_event.clear()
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
