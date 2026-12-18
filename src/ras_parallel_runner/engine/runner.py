"""Windows process-isolated HEC-RAS plan execution engine."""

from __future__ import annotations

import math
import multiprocessing
import os
import queue
import signal
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from multiprocessing.connection import wait
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil

from ras_parallel_runner.engine import _pause_state as stages
from ras_parallel_runner.engine import hardware
from ras_parallel_runner.engine._pause_state import PauseRequest, SolverState
from ras_parallel_runner.engine._win_job import WindowsJobObject
from ras_parallel_runner.engine._worker_proc import (
    WorkerRequest,
    _extract_trusted_launch_identity,
    worker_main,
)
from ras_parallel_runner.engine.progress_parser import (
    _GENERIC_INITIAL_STAGES,
    _POST_STAGES,
    DEFAULT_BCO_POLL_MAX_BYTES,
    ProgressParser,
    ProgressSnapshot,
    classify_bco_log_level,
    is_notable_bco_line,
)
from ras_parallel_runner.models.config import AffinityMode, BatchConfig
from ras_parallel_runner.models.events import (
    LogEvent,
    PlanProgressEvent,
    WorkerStatusEvent,
)
from ras_parallel_runner.models.plan import PlanDescriptor

if TYPE_CHECKING:
    from ras_parallel_runner.engine._windows_pause import SolverPause

_PROGRESS_INTERVAL_SECONDS = 0.5
_PAUSE_POLL_INTERVAL_SECONDS = 0.2
_PAUSE_CONFIRMATION_TIMEOUT_SECONDS = 4.0


def _now_timestamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _isolated_worker(target: Callable[..., None], *args: Any) -> None:
    # POSIX development workers need their own process group before they can
    # launch descendants. Windows workers are contained by the parent's Job Object.
    if os.name == "posix":
        os.setsid()
    target(*args)


def _format_worker_status(plan_tag: str, snap: ProgressSnapshot) -> str:
    if snap.percent is not None and (
        snap.stage == "Unsteady Flow Simulation" or snap.stage in _POST_STAGES
    ):
        return f"{plan_tag}: {snap.stage} ({round(snap.percent)}%)"
    return f"{plan_tag}: {snap.stage}"


def _worker_affinity_mask(config: BatchConfig, worker_id: int) -> tuple[int, ...]:
    if config.affinity_mode != AffinityMode.DISJOINT_PINNED:
        return ()
    if not 1 <= worker_id <= config.max_workers:
        raise ValueError(f"No disjoint CPU affinity mask for worker slot {worker_id}.")
    masks = config.affinity_masks
    if masks:
        if len(masks) != config.max_workers:
            raise ValueError("Disjoint CPU affinity requires one mask per configured worker slot.")
        hardware.validate_disjoint_affinity_masks(masks, config.num_cores)
    else:
        masks = hardware.disjoint_affinity_masks(config.max_workers, config.num_cores)
    return masks[worker_id - 1]


def _pin_worker(pid: int | None, mask: tuple[int, ...]) -> None:
    if pid is None:
        raise RuntimeError("The spawned worker has no PID.")
    process = psutil.Process(pid)
    process.cpu_affinity(list(mask))
    actual = process.cpu_affinity()
    if set(actual) != set(mask):
        raise RuntimeError(f"Requested CPU IDs {mask}, but the OS applied {actual}.")


def _norm_resolved_path(path: Path) -> str:
    """Return a canonical, case-normalized absolute path for Windows-safe comparison."""
    return os.path.normcase(os.path.realpath(os.path.abspath(str(path))))


def _validate_staged_not_source(
    staged_prj: Path,
    config: BatchConfig,
    plan: PlanDescriptor,
) -> None:
    """Reject execution if ``staged_prj`` points to the source project or source folder."""
    staged_file_norm = _norm_resolved_path(staged_prj)
    staged_dir_norm = _norm_resolved_path(staged_prj.parent)

    src_prj_raw = str(config.project_prj).strip() if config.project_prj is not None else ""
    if src_prj_raw and src_prj_raw != ".":
        src_prj = Path(config.project_prj)
        if staged_file_norm == _norm_resolved_path(src_prj) or (
            staged_dir_norm == _norm_resolved_path(src_prj.parent)
        ):
            raise RuntimeError(
                f"Refusing to run plan {plan.plan_tag} directly on source project "
                f"'{src_prj}'; staged_prj must be in an isolated worker directory "
                f"(got '{staged_prj}')."
            )

    if plan.plan_file is not None:
        src_plan = Path(plan.plan_file)
        if staged_dir_norm == _norm_resolved_path(src_plan.parent):
            raise RuntimeError(
                f"Refusing to run plan {plan.plan_tag} in source plan directory "
                f"'{src_plan.parent}'; staged_prj must be in an isolated worker directory "
                f"(got '{staged_prj}')."
            )


class _PlanPause:
    """Track one worker's native pause request, display state, and active clock."""

    def __init__(
        self,
        event: threading.Event | None,
        plan_tag: str,
        emit_log: Callable[[str, str], None],
        cancel: threading.Event,
    ) -> None:
        self.stage: str | None = None
        self._event = event
        self._cancel = cancel
        self._plan_tag = plan_tag
        self._emit_log = emit_log
        self._launcher: tuple[int, float] | None = None
        self._controller: SolverPause | None = None
        self._control_available = True
        self._next_poll = 0.0
        self._request = (False, 0)
        self._unconfirmed_since: float | None = None
        self._warned = False
        self._last_confirmed: SolverState | None = None
        self._pause_started: float | None = None
        self._paused_seconds = 0.0

    def start(self, now: float) -> None:
        self._next_poll = now + _PAUSE_POLL_INTERVAL_SECONDS

    def accept_launcher(self, msg: dict[str, Any], worker_pid: int | None) -> None:
        if self._event is not None and self._launcher is None:
            identity = _extract_trusted_launch_identity(msg)
            if identity is not None and identity[0] != worker_pid:
                self._launcher = identity

    def limit_wait(self, wait_seconds: float, now: float) -> float:
        if self._event is None:
            return wait_seconds
        return min(wait_seconds, max(0.0, self._next_poll - now))

    def poll_due(self, now: float) -> bool:
        return self._event is not None and now >= self._next_poll

    @property
    def clock_running(self) -> bool:
        return self._pause_started is None

    def active_now(self) -> float:
        now = time.monotonic() if self._pause_started is None else self._pause_started
        return now - self._paused_seconds

    def _set_clock_paused(self, paused: bool, now: float) -> None:
        if paused:
            if self._pause_started is None:
                self._pause_started = now
        elif self._pause_started is not None:
            self._paused_seconds += now - self._pause_started
            self._pause_started = None

    def finish(self) -> None:
        self._event = None
        self.stage = None
        self._set_clock_paused(False, time.monotonic())

    def _current_request(self) -> tuple[bool, int]:
        if isinstance(self._event, PauseRequest):
            return self._event.snapshot()
        return self._event is not None and self._event.is_set(), 0

    def _native_state(self, job: WindowsJobObject) -> SolverState:
        if self._launcher is not None and self._controller is None:
            if self._control_available:
                try:
                    # Load native bindings only on the supervisor thread.
                    from ras_parallel_runner.engine._windows_pause import SolverPause

                    self._controller = SolverPause(*self._launcher, job.contains_pid)
                except (ImportError, OSError):
                    self._control_available = False
        if self._controller is None:
            return SolverState.UNAVAILABLE

        def still_current() -> bool:
            return (
                self._event is not None
                and not self._cancel.is_set()
                and self._request == self._current_request()
            )

        try:
            requested, generation = self._request
            return self._controller.update(
                requested, generation=generation, can_click=still_current
            )
        except OSError:
            return SolverState.UNAVAILABLE

    def poll(self, job: WindowsJobObject, now: float) -> None:
        if self._event is None:
            return
        self._next_poll = now + _PAUSE_POLL_INTERVAL_SECONDS
        request = self._current_request()
        requested, _ = request
        request_changed = request != self._request
        if request_changed:
            self._request = request
            self._unconfirmed_since = None
            self._warned = False

        state = self._native_state(job)
        now = time.monotonic()
        if request != self._current_request():
            # A slow native call can span multiple UI clicks. Reconcile again
            # immediately instead of publishing a superseded request.
            self._next_poll = now
            return
        if request_changed:
            self.stage = None
        paused = state in (SolverState.PAUSED, SolverState.MANUAL_PAUSE)
        running = state in (SolverState.RUNNING, SolverState.MANUAL_RESUME)
        was_paused = self._last_confirmed in (SolverState.PAUSED, SolverState.MANUAL_PAUSE)
        self._set_clock_paused(paused, now)
        if (paused and self._last_confirmed != state) or (running and was_paused):
            transition = "Paused" if paused else "Resumed"
            if state is SolverState.MANUAL_PAUSE:
                transition = "Paused manually; resume in HEC-RAS"
            elif state is SolverState.MANUAL_RESUME:
                transition = "Resumed manually; queue still held"
            self._emit_log("INFO", f"{self._plan_tag}: {transition} (native solver confirmed).")
        if paused or running:
            self._last_confirmed = state

        # Manual changes are observations, not outstanding batch commands.
        # No dialog is normal during startup, stage handoff and finalization.
        if (
            state in (SolverState.MANUAL_PAUSE, SolverState.MANUAL_RESUME)
            or (paused and requested)
            or (running and not requested)
            or (
                state is SolverState.UNAVAILABLE
                and not requested
                and not was_paused
                and self.stage is None
            )
        ):
            self._unconfirmed_since = None
            self._warned = False
            if state is SolverState.MANUAL_PAUSE:
                self.stage = stages.MANUAL_PAUSE_STAGE
            else:
                self.stage = stages.PAUSED_STAGE if paused else None
            return

        if self._unconfirmed_since is None:
            self._unconfirmed_since = now
        expired = now - self._unconfirmed_since >= _PAUSE_CONFIRMATION_TIMEOUT_SECONDS
        if paused:
            self.stage = stages.RESUME_FAILED_STAGE
        elif running:
            self.stage = stages.PAUSE_FAILED_STAGE
        elif not requested and (
            self._last_confirmed is SolverState.MANUAL_PAUSE
            or (not was_paused and state is SolverState.CONFLICT)
            or self.stage == stages.UNKNOWN_PAUSE_STAGE
        ):
            self.stage = stages.UNKNOWN_PAUSE_STAGE
        elif expired or state is SolverState.CONFLICT or (
            was_paused and state is SolverState.UNAVAILABLE
        ):
            self.stage = stages.PAUSE_UNCONFIRMED if requested else stages.RESUME_UNCONFIRMED
        else:
            self.stage = stages.PAUSING_STAGE if requested else stages.RESUMING_STAGE
        if expired and not self._warned:
            self._warned = True
            reason = (
                "trusted launcher identity unavailable"
                if self._launcher is None
                else "check the HEC-RAS Computations dialog"
            )
            self._emit_log("WARNING", f"{self._plan_tag}: {self.stage}; {reason}.")


class PlanRunner:
    """Executes a single HEC-RAS plan inside an isolated Windows worker process.

    Each call to :meth:`run` spawns a dedicated child process via
    ``multiprocessing`` (``spawn`` context) and assigns it to its own Windows
    Job Object (``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``) before launching
    ``RasCmdr.compute_plan``. This isolates ``ras-commander`` global state and
    working directories across concurrent workers, and guarantees that
    cancellation or timeout terminates *only* the owned process tree.

    Instances are safe to call concurrently from multiple scheduler threads or
    instantiate fresh per plan call. When supplied, ``pause_event`` is a shared
    batch request; each supervisor independently confirms its own solver state.
    """

    def __init__(
        self,
        *,
        poll_interval_seconds: float = 0.2,
        bco_poll_interval_seconds: float = 1.0,
        bco_poll_max_bytes: int = DEFAULT_BCO_POLL_MAX_BYTES,
        poll_bco: bool = True,
        teardown_grace_seconds: float = 5.0,
        worker_target: Callable[..., None] | None = None,
        pause_event: threading.Event | None = None,
    ) -> None:
        if poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be > 0")
        if bco_poll_interval_seconds <= 0:
            raise ValueError("bco_poll_interval_seconds must be > 0")
        if bco_poll_max_bytes <= 0:
            raise ValueError("bco_poll_max_bytes must be > 0")
        if teardown_grace_seconds <= 0:
            raise ValueError("teardown_grace_seconds must be > 0")
        self._poll_interval = poll_interval_seconds
        self._bco_poll_interval = bco_poll_interval_seconds
        self._bco_poll_max_bytes = bco_poll_max_bytes
        self._poll_bco = poll_bco
        self._teardown_grace = teardown_grace_seconds
        self._worker_target: Callable[..., None] = worker_target or worker_main
        self._pause_event = pause_event

    def run(
        self,
        config: BatchConfig,
        plan: PlanDescriptor,
        staged_prj: Path,
        worker_id: int,
        emit: Callable[[object], None],
        cancel: threading.Event,
    ) -> None:
        """Run ``plan`` against ``staged_prj`` and return ``None`` on verified success.

        Raises:
            RuntimeError: On cancellation, timeout, worker crash, execution
                failure, unverified compute completion, or invalid inputs.
            ValueError: If disjoint CPU pinning is requested with invalid masks
                or cannot safely be configured on this host.
        """
        plan_number = plan.plan_number
        plan_tag = plan.plan_tag

        def emit_log(level: str, text: str) -> None:
            emit(
                LogEvent(
                    timestamp=_now_timestamp(),
                    level=level,
                    text=text,
                    worker_id=worker_id,
                    plan_number=plan_number,
                )
            )

        def emit_worker_status(status_text: str) -> None:
            emit(
                WorkerStatusEvent(
                    worker_id=worker_id,
                    plan_number=plan_number,
                    status_text=status_text,
                )
            )

        if cancel.is_set():
            emit_worker_status(f"{plan_tag}: Cancelled")
            emit_log("WARNING", f"Plan {plan_tag} cancelled before launch.")
            raise RuntimeError(f"Plan {plan_tag} was cancelled before launch.")

        staged_prj = Path(staged_prj)
        if not staged_prj.is_file() or staged_prj.suffix.lower() != ".prj":
            msg = f"Staged project file is missing or invalid: {staged_prj}"
            emit_log("ERROR", msg)
            raise RuntimeError(msg)

        try:
            _validate_staged_not_source(staged_prj, config, plan)
        except RuntimeError as exc:
            emit_log("ERROR", str(exc))
            raise

        if config.max_runtime_seconds is not None and (
            not math.isfinite(config.max_runtime_seconds) or config.max_runtime_seconds <= 0
        ):
            msg = (
                f"Invalid max_runtime_seconds for {plan_tag}: "
                f"{config.max_runtime_seconds!r} (must be > 0)."
            )
            emit_log("ERROR", msg)
            raise RuntimeError(msg)

        try:
            affinity_mask = _worker_affinity_mask(config, worker_id)
        except ValueError as exc:
            emit_worker_status(f"{plan_tag}: Failed")
            emit_log("ERROR", str(exc))
            raise

        # Derive staged plan & .bco paths strictly from staged_prj — never touch
        # plan.plan_file (which points to the protected source project).
        staged_plan_file = staged_prj.parent / f"{staged_prj.stem}.p{plan_number}"
        staged_bco_file = (
            staged_prj.parent / f"{staged_prj.stem}.bco{plan_number}" if self._poll_bco else None
        )

        native_local_worker = sys.platform == "win32" and self._worker_target is worker_main
        pause_event = self._pause_event if native_local_worker else None
        pause = _PlanPause(pause_event, plan_tag, emit_log, cancel)

        parser = ProgressParser(
            is_steady=plan.is_steady,
            plan_file=staged_plan_file if staged_plan_file.is_file() else None,
            initial_stage="Preparing",
            clock=pause.active_now,
        )

        last_progress_key: tuple[str, int | None, str] | None = None
        last_progress_at = 0.0
        has_emitted_sim_progress = False
        last_status_text: str = ""
        seen_log_lines: deque[str] = deque(maxlen=256)
        seen_log_set: set[str] = set()

        def remember_log_line(line: str) -> bool:
            """Return True if ``line`` was not recently logged."""
            if line in seen_log_set:
                return False
            if len(seen_log_lines) == seen_log_lines.maxlen:
                evicted = seen_log_lines.popleft()
                seen_log_set.discard(evicted)
            seen_log_lines.append(line)
            seen_log_set.add(line)
            return True

        def maybe_emit_progress(snap: ProgressSnapshot, *, force: bool = False) -> None:
            nonlocal last_progress_key, last_progress_at, has_emitted_sim_progress, last_status_text
            percent = snap.percent
            # The parser's startup zero is a default, before any work can be measured.
            if percent == 0.0 and snap.stage in _GENERIC_INITIAL_STAGES:
                percent = None
            if pause.stage is not None:
                snap = replace(snap, stage=pause.stage, eta_seconds=None)
            rounded_pct = None if percent is None else int(round(percent * 2.0))
            # A final pre-pause sample may still be in the worker's IPC queue.
            key = (snap.stage, rounded_pct, snap.sim_time)
            if key == last_progress_key:
                return
            now = time.monotonic()
            stage_changed = last_progress_key is None or snap.stage != last_progress_key[0]
            # An initial clock at 0% must not throttle the first measured step.
            has_sim_progress = snap.stage == "Unsteady Flow Simulation" and (percent or 0) > 0
            first_sim_progress = has_sim_progress and not has_emitted_sim_progress
            # Switch between a busy bar and a measured one immediately, even
            # when a post-processing task lasts less than the throttle window.
            reading_changed = last_progress_key is not None and (
                (last_progress_key[1] is None) != (percent is None)
            )
            if not (force or stage_changed or first_sim_progress or reading_changed) and (
                now - last_progress_at < _PROGRESS_INTERVAL_SECONDS
            ):
                return
            last_progress_key = key
            last_progress_at = now
            has_emitted_sim_progress |= has_sim_progress
            emit(
                PlanProgressEvent(
                    plan_number=plan_number,
                    worker_id=worker_id,
                    stage=snap.stage,
                    percent=percent,
                    sim_time=snap.sim_time,
                    eta_seconds=snap.eta_seconds,
                )
            )
            status_text = _format_worker_status(plan_tag, snap)
            if force or status_text != last_status_text:
                last_status_text = status_text
                emit_worker_status(status_text)

        maybe_emit_progress(parser.snapshot, force=True)
        emit_log(
            "INFO",
            (
                f"Launching isolated worker {worker_id} for {plan_tag} "
                f"({plan.flow_type_label}, {config.num_cores} core(s))"
            ),
        )

        ctx = multiprocessing.get_context("spawn")
        cancel_reader = cancel_writer = None
        if native_local_worker:
            cancel_reader, cancel_writer = ctx.Pipe(duplex=False)
        request = WorkerRequest(
            plan_number=plan_number,
            is_steady=plan.is_steady,
            staged_prj=staged_prj,
            ras_exe=config.ras_exe,
            ras_version=config.ras_version,
            num_cores=config.num_cores,
            clear_geompre=config.clear_geompre,
            force_geompre=config.force_geompre,
            # Only this supervised pause-enabled path uses active runtime.
            max_runtime_seconds=None if pause_event is not None else config.max_runtime_seconds,
            disable_omp_affinity=config.disable_omp_affinity,
            worker_id=worker_id,
            cancel_reader=cancel_reader,
        )

        msg_queue = ctx.Queue()
        start_gate = ctx.Event()
        proc = ctx.Process(
            target=_isolated_worker,
            args=(self._worker_target, request, msg_queue, start_gate),
            name=f"ras-worker-{worker_id}-{plan_tag}",
        )

        worker_result: dict[str, Any] | None = None
        worker_exception: dict[str, Any] | None = None

        def handle_worker_message(msg: dict[str, Any]) -> None:
            nonlocal worker_result, worker_exception
            kind = msg.get("kind")

            if kind == "stage":
                stage_name = str(msg.get("stage", "")).strip()
                if stage_name == "Verifying":
                    pause.finish()
                if stage_name:
                    snap = parser.set_stage(stage_name)
                    maybe_emit_progress(snap)
            elif kind == "launcher":
                pause.accept_launcher(msg, proc.pid)
            elif kind == "bco_msg":
                line = str(msg.get("text", "")).strip()
                if line:
                    snap = parser.feed_line(line)
                    maybe_emit_progress(snap)
                    if is_notable_bco_line(line) and remember_log_line(line):
                        emit_log(classify_bco_log_level(line), line)
            elif kind == "log":
                text = str(msg.get("text", "")).strip()
                level = str(msg.get("level", "INFO")).upper()
                if text and remember_log_line(text):
                    emit_log(level, text)
            elif kind == "verify":
                # Logging for verification is already emitted via the accompanying log
                # message; nothing extra required here.
                pass
            elif kind == "result":
                worker_result = msg
                pause.finish()
            elif kind == "exception":
                worker_exception = msg
                pause.finish()

        def drain_queue(*, initial_wait: float = 0.0) -> bool:
            """Drain one bounded burst, returning True if there may be more."""
            for count in range(200):
                try:
                    if count == 0 and initial_wait > 0.0:
                        item = msg_queue.get(timeout=initial_wait)
                    else:
                        item = msg_queue.get_nowait()
                except queue.Empty:
                    return False
                if isinstance(item, dict):
                    handle_worker_message(item)
            return True

        def stop_posix_group() -> None:
            if os.name != "posix" or proc.pid is None:
                return
            try:
                # Check before reaping the leader. Startup cancellation can
                # precede setsid(), in which case the group is not ours.
                if os.getpgid(proc.pid) == proc.pid:
                    os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        def terminate_owned_tree(job: WindowsJobObject) -> None:
            """Forcefully stop ONLY this worker process and its descendants."""
            job.terminate(exit_code=1)
            stop_posix_group()
            if proc.is_alive():
                try:
                    proc.terminate()
                except Exception:
                    pass
                proc.join(timeout=2.0)
            if proc.is_alive():
                try:
                    proc.kill()
                except Exception:
                    pass
                proc.join(timeout=2.0)

        with WindowsJobObject() as job:
            try:
                proc.start()

                if sys.platform == "win32":
                    assigned = (
                        job.is_active
                        and proc.pid is not None
                        and job.assign_pid(proc.pid)
                    )
                    if not assigned:
                        # Fail closed BEFORE releasing start_gate so the worker
                        # can never spawn an unmanaged HEC-RAS solver tree.
                        terminate_owned_tree(job)
                        msg = (
                            f"Failed to assign worker {worker_id} (PID {proc.pid}) for "
                            f"{plan_tag} to a Windows Job Object; aborted before launch "
                            "to prevent orphaned HEC-RAS processes."
                        )
                        emit_worker_status(f"{plan_tag}: Failed")
                        emit_log("ERROR", msg)
                        raise RuntimeError(msg)

                if affinity_mask and not cancel.is_set():
                    try:
                        _pin_worker(proc.pid, affinity_mask)
                    except (AttributeError, OSError, psutil.Error, RuntimeError, ValueError) as exc:
                        terminate_owned_tree(job)
                        msg = (
                            f"Failed to apply disjoint CPU affinity to worker {worker_id} "
                            f"(PID {proc.pid}) for {plan_tag}; aborted before launch: "
                            f"{type(exc).__name__}: {exc}"
                        )
                        emit_worker_status(f"{plan_tag}: Failed")
                        emit_log("ERROR", msg)
                        raise RuntimeError(msg) from exc
                if cancel.is_set():
                    terminate_owned_tree(job)
                    emit_worker_status(f"{plan_tag}: Cancelled")
                    emit_log("WARNING", f"Plan {plan_tag} cancelled before launch.")
                    raise RuntimeError(f"Plan {plan_tag} was cancelled before launch.")

                # Any solver launched after this point inherits the worker's
                # containment and, when requested, its verified affinity mask.
                run_started_at = time.monotonic()
                start_gate.set()
                last_bco_poll = run_started_at
                bco_catchup = False
                pause.start(run_started_at)

                while True:
                    # Drain IPC messages; block briefly on the first get so we stay
                    # responsive without busy-spinning. When a large `.bco##` file has
                    # unread bytes beyond the per-tick cap, keep the wait short so live
                    # polling catches up in bounded chunks while checking cancellation
                    # and timeout on every iteration.
                    wait_seconds = (
                        min(self._poll_interval, 0.02)
                        if bco_catchup
                        else self._poll_interval
                    )
                    wait_seconds = pause.limit_wait(wait_seconds, time.monotonic())
                    if config.max_runtime_seconds is not None and pause.clock_running:
                        active_elapsed = pause.active_now() - run_started_at
                        remaining = config.max_runtime_seconds - active_elapsed
                        wait_seconds = min(wait_seconds, max(0.0, remaining))
                    # Wait on the sentinel instead of reaping the group leader.
                    # If it has exited, the feeder has finished flushing the queue.
                    exited = bool(wait([proc.sentinel], timeout=0))
                    more = drain_queue(initial_wait=0.0 if exited else wait_seconds)

                    if cancel.is_set():
                        if cancel_writer is not None and not exited:
                            try:
                                cancel_writer.send_bytes(b"cancel")
                                wait([proc.sentinel], timeout=0.45)
                            except OSError:
                                pass
                        terminate_owned_tree(job)
                        maybe_emit_progress(parser.snapshot, force=True)
                        emit_worker_status(f"{plan_tag}: Cancelled")
                        emit_log(
                            "WARNING",
                            f"Cancelled {plan_tag}; terminated worker {worker_id} process tree.",
                        )
                        raise RuntimeError(f"Plan {plan_tag} was cancelled.")

                    now = time.monotonic()
                    # The supervisor must receive a terminal result by the deadline.
                    # A late result in the same IPC burst cannot undo a timeout.
                    if (
                        config.max_runtime_seconds is not None
                        and pause.active_now() - run_started_at >= config.max_runtime_seconds
                    ):
                        terminate_owned_tree(job)
                        maybe_emit_progress(parser.snapshot, force=True)
                        emit_worker_status(f"{plan_tag}: Timed out")
                        msg = (
                            f"Plan {plan_tag} timed out after "
                            f"{config.max_runtime_seconds:.1f}s; "
                            f"terminated worker {worker_id} process tree."
                        )
                        emit_log("ERROR", msg)
                        raise RuntimeError(msg)
                    if (
                        pause.poll_due(now)
                        and not cancel.is_set()
                        and not wait([proc.sentinel], timeout=0)
                    ):
                        pause.poll(job, now)
                    if staged_bco_file is not None and (
                        bco_catchup or now - last_bco_poll >= self._bco_poll_interval
                    ):
                        last_bco_poll = now
                        prev_bco_offset = parser.bco_offset
                        new_lines, _ = parser.poll_bco_file(
                            staged_bco_file,
                            max_bytes=self._bco_poll_max_bytes,
                            notable_only=True,
                        )
                        for line in new_lines:
                            if remember_log_line(line):
                                emit_log(classify_bco_log_level(line), line)
                        bco_catchup = (
                            parser.bco_offset != prev_bco_offset
                            and parser.has_unread_bco_bytes(staged_bco_file)
                        )

                    # Publish the newest deferred snapshot when the interval
                    # elapses, even if no new callback or file bytes arrive.
                    maybe_emit_progress(parser.snapshot)

                    if cancel.is_set():
                        terminate_owned_tree(job)
                        maybe_emit_progress(parser.snapshot, force=True)
                        emit_worker_status(f"{plan_tag}: Cancelled")
                        emit_log(
                            "WARNING",
                            f"Cancelled {plan_tag}; terminated worker {worker_id} process tree.",
                        )
                        raise RuntimeError(f"Plan {plan_tag} was cancelled.")

                    if worker_result is not None or worker_exception is not None:
                        # Terminal message received; move immediately to bounded
                        # teardown wait instead of waiting for max_runtime_seconds.
                        break

                    if exited and not more:
                        break

                pause.finish()

                # Bounded wait for graceful worker exit so a hung teardown after
                # sending a terminal message can never hang the scheduler.
                teardown_deadline = time.monotonic() + self._teardown_grace
                forced_teardown_kill = False
                while not wait([proc.sentinel], timeout=0):
                    if cancel.is_set():
                        terminate_owned_tree(job)
                        maybe_emit_progress(parser.snapshot, force=True)
                        emit_worker_status(f"{plan_tag}: Cancelled")
                        emit_log(
                            "WARNING",
                            f"Cancelled {plan_tag}; terminated worker {worker_id} process tree.",
                        )
                        raise RuntimeError(f"Plan {plan_tag} was cancelled.")
                    remaining_teardown = teardown_deadline - time.monotonic()
                    if remaining_teardown <= 0.0:
                        forced_teardown_kill = True
                        terminate_owned_tree(job)
                        break
                    if wait([proc.sentinel], timeout=min(self._poll_interval, remaining_teardown)):
                        break
                    drain_queue()

                if not forced_teardown_kill:
                    stop_posix_group()
                proc.join(timeout=0.5)
                if proc.is_alive():
                    raise RuntimeError(f"Plan {plan_tag} worker did not exit after termination")
                # KILL_ON_JOB_CLOSE also covers a descendant left by a normally
                # exited worker. Close before reading the final telemetry or HDF.
                job.close()
                if not forced_teardown_kill:
                    while not cancel.is_set() and drain_queue():
                        pass

                # Final `.bco##` flush in bounded chunks so cancellation stays
                # responsive and memory stays bounded on very large `.bco##` files.
                final_snap = parser.snapshot
                if staged_bco_file is not None:
                    try:
                        final_size = staged_bco_file.stat().st_size
                    except OSError:
                        final_size = 0
                    while not cancel.is_set() and parser.bco_offset < final_size:
                        prev_bco_offset = parser.bco_offset
                        chunk_lines, final_snap = parser.poll_bco_file(
                            staged_bco_file,
                            max_bytes=self._bco_poll_max_bytes,
                            notable_only=True,
                        )
                        maybe_emit_progress(final_snap)
                        for line in chunk_lines:
                            if remember_log_line(line):
                                emit_log(classify_bco_log_level(line), line)
                        if parser.bco_offset == prev_bco_offset:
                            break

                    if not cancel.is_set():
                        final_lines, final_snap = parser.poll_bco_file(
                            staged_bco_file,
                            flush=True,
                            notable_only=True,
                        )
                        for line in final_lines:
                            if remember_log_line(line):
                                emit_log(classify_bco_log_level(line), line)

                maybe_emit_progress(final_snap, force=True)
                if cancel.is_set():
                    emit_worker_status(f"{plan_tag}: Cancelled")
                    emit_log("WARNING", f"Plan {plan_tag} was cancelled.")
                    raise RuntimeError(f"Plan {plan_tag} was cancelled.")

                if worker_exception is not None:
                    err = str(worker_exception.get("error", "Unknown worker error")).strip()
                    msg = f"Plan {plan_tag} failed in worker {worker_id}: {err}"
                    emit_worker_status(f"{plan_tag}: Failed")
                    emit_log("ERROR", msg)
                    raise RuntimeError(msg)

                if worker_result is None:
                    msg = (
                        f"Plan {plan_tag} worker process exited unexpectedly "
                        f"(exit code {proc.exitcode}) without returning a compute result."
                    )
                    emit_worker_status(f"{plan_tag}: Failed")
                    emit_log("ERROR", msg)
                    raise RuntimeError(msg)

                if not worker_result.get("ok") or worker_result.get("verified") is not True:
                    err = str(worker_result.get("error", "")).strip()
                    if not err:
                        err = (
                            f"HEC-RAS compute for {plan_tag} did not complete with "
                            f"verified success (ok={worker_result.get('ok')}, "
                            f"verified={worker_result.get('verified')})."
                        )
                    emit_worker_status(f"{plan_tag}: Failed")
                    emit_log("ERROR", err)
                    raise RuntimeError(err)

                if forced_teardown_kill:
                    msg = (
                        f"Plan {plan_tag} worker {worker_id} hung during teardown after "
                        f"reporting completion and was forcefully terminated "
                        f"(exit code {proc.exitcode})."
                    )
                    emit_worker_status(f"{plan_tag}: Failed")
                    emit_log("ERROR", msg)
                    raise RuntimeError(msg)

                if proc.exitcode != 0:
                    msg = (
                        f"Plan {plan_tag} worker {worker_id} exited with unexpected "
                        f"nonzero exit code {proc.exitcode} after reporting compute completion."
                    )
                    emit_worker_status(f"{plan_tag}: Failed")
                    emit_log("ERROR", msg)
                    raise RuntimeError(msg)

                # Verified compute success with clean worker exit!
                completed_snap = ProgressSnapshot(
                    stage="Completed",
                    percent=None if plan.is_steady else 100.0,
                    sim_time=final_snap.sim_time,
                    eta_seconds=None if plan.is_steady else 0.0,
                    complete_process_seen=True,
                )
                maybe_emit_progress(completed_snap, force=True)
                emit_log("INFO", f"Plan {plan_tag} compute completed and verified.")
                return None

            finally:
                # Always ensure no child/grandchild survives and queue resources do not hang.
                if proc.is_alive():
                    terminate_owned_tree(job)
                for pipe in (cancel_reader, cancel_writer):
                    if pipe is not None:
                        pipe.close()
                try:
                    msg_queue.close()
                    msg_queue.cancel_join_thread()
                except Exception:
                    pass
