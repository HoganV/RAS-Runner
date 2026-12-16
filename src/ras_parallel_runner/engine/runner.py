"""Windows process-isolated HEC-RAS plan execution engine."""

from __future__ import annotations

import multiprocessing
import os
import queue
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from ras_parallel_runner.engine._win_job import WindowsJobObject
from ras_parallel_runner.engine._worker_proc import WorkerRequest, worker_main
from ras_parallel_runner.engine.progress_parser import (
    DEFAULT_BCO_POLL_MAX_BYTES,
    ProgressParser,
    ProgressSnapshot,
    classify_bco_log_level,
    is_notable_bco_line,
)
from ras_parallel_runner.models.config import BatchConfig
from ras_parallel_runner.models.events import (
    LogEvent,
    PlanProgressEvent,
    WorkerStatusEvent,
)
from ras_parallel_runner.models.plan import PlanDescriptor


def _now_timestamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _format_worker_status(plan_tag: str, snap: ProgressSnapshot) -> str:
    if snap.percent is not None and snap.stage == "Unsteady Flow Simulation":
        return f"{plan_tag}: {snap.stage} ({int(snap.percent)}%)"
    return f"{plan_tag}: {snap.stage}"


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


class PlanRunner:
    """Executes a single HEC-RAS plan inside an isolated Windows worker process.

    Each call to :meth:`run` spawns a dedicated child process via
    ``multiprocessing`` (``spawn`` context) and assigns it to its own Windows
    Job Object (``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``) before launching
    ``RasCmdr.compute_plan``. This isolates ``ras-commander`` global state and
    working directories across concurrent workers, and guarantees that
    cancellation or timeout terminates *only* the owned process tree.

    Instances are safe to call concurrently from multiple scheduler threads or
    instantiate fresh per plan call.
    """

    def __init__(
        self,
        *,
        poll_interval_seconds: float = 0.2,
        bco_poll_interval_seconds: float = 1.0,
        bco_poll_max_bytes: int = DEFAULT_BCO_POLL_MAX_BYTES,
        teardown_grace_seconds: float = 5.0,
        worker_target: Callable[..., None] | None = None,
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
        self._teardown_grace = teardown_grace_seconds
        self._worker_target: Callable[..., None] = worker_target or worker_main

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

        if config.max_runtime_seconds is not None and config.max_runtime_seconds <= 0:
            msg = (
                f"Invalid max_runtime_seconds for {plan_tag}: "
                f"{config.max_runtime_seconds!r} (must be > 0)."
            )
            emit_log("ERROR", msg)
            raise RuntimeError(msg)

        # Derive staged plan & .bco paths strictly from staged_prj — never touch
        # plan.plan_file (which points to the protected source project).
        staged_plan_file = staged_prj.parent / f"{staged_prj.stem}.p{plan_number}"
        staged_bco_file = staged_prj.parent / f"{staged_prj.stem}.bco{plan_number}"

        parser = ProgressParser(
            is_steady=plan.is_steady,
            plan_file=staged_plan_file if staged_plan_file.is_file() else None,
            initial_stage="Preparing",
        )

        last_progress_key: tuple[str, int | None, str] | None = None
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
            nonlocal last_progress_key, last_status_text
            rounded_pct = None if snap.percent is None else int(round(snap.percent * 2.0))
            key = (snap.stage, rounded_pct, snap.sim_time)
            if force or key != last_progress_key:
                last_progress_key = key
                emit(
                    PlanProgressEvent(
                        plan_number=plan_number,
                        worker_id=worker_id,
                        stage=snap.stage,
                        percent=snap.percent,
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

        request = WorkerRequest(
            plan_number=plan_number,
            is_steady=plan.is_steady,
            staged_prj=staged_prj,
            ras_exe=config.ras_exe,
            ras_version=config.ras_version,
            num_cores=config.num_cores,
            clear_geompre=config.clear_geompre,
            force_geompre=config.force_geompre,
            max_runtime_seconds=config.max_runtime_seconds,
            disable_omp_affinity=config.disable_omp_affinity,
            worker_id=worker_id,
        )

        ctx = multiprocessing.get_context("spawn")
        msg_queue = ctx.Queue()
        start_gate = ctx.Event()
        proc = ctx.Process(
            target=self._worker_target,
            args=(request, msg_queue, start_gate),
            name=f"ras-worker-{worker_id}-{plan_tag}",
        )

        worker_result: dict[str, Any] | None = None
        worker_exception: dict[str, Any] | None = None

        def handle_worker_message(msg: dict[str, Any]) -> None:
            nonlocal worker_result, worker_exception
            kind = msg.get("kind")

            if kind == "stage":
                stage_name = str(msg.get("stage", "")).strip()
                if stage_name:
                    snap = parser.set_stage(stage_name)
                    maybe_emit_progress(snap)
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
            elif kind == "exception":
                worker_exception = msg

        def drain_queue(*, initial_wait: float = 0.0, max_items: int | None = 200) -> None:
            count = 0
            while max_items is None or count < max_items:
                try:
                    if count == 0 and initial_wait > 0.0:
                        item = msg_queue.get(timeout=initial_wait)
                    else:
                        item = msg_queue.get_nowait()
                except queue.Empty:
                    break
                count += 1
                if isinstance(item, dict):
                    handle_worker_message(item)

        def terminate_owned_tree(job: WindowsJobObject) -> None:
            """Forcefully stop ONLY this worker process and its descendants."""
            job.terminate(exit_code=1)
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

                if cancel.is_set():
                    terminate_owned_tree(job)
                    emit_worker_status(f"{plan_tag}: Cancelled")
                    emit_log("WARNING", f"Plan {plan_tag} cancelled before launch.")
                    raise RuntimeError(f"Plan {plan_tag} was cancelled before launch.")

                # Release the child only AFTER Job Object attachment succeeds and
                # cancellation is confirmed clear, so every HEC-RAS subprocess
                # inherits this Job Object.
                start_gate.set()

                run_started_at = time.monotonic()
                last_bco_poll = run_started_at
                bco_catchup = False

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
                    if config.max_runtime_seconds is not None:
                        remaining = config.max_runtime_seconds - (
                            time.monotonic() - run_started_at
                        )
                        wait_seconds = min(wait_seconds, max(0.02, remaining))
                    drain_queue(initial_wait=wait_seconds)

                    if cancel.is_set():
                        terminate_owned_tree(job)
                        emit_worker_status(f"{plan_tag}: Cancelled")
                        emit_log(
                            "WARNING",
                            f"Cancelled {plan_tag}; terminated worker {worker_id} process tree.",
                        )
                        raise RuntimeError(f"Plan {plan_tag} was cancelled.")

                    now = time.monotonic()
                    if bco_catchup or (now - last_bco_poll >= self._bco_poll_interval):
                        last_bco_poll = now
                        prev_bco_offset = parser.bco_offset
                        new_lines, snap = parser.poll_bco_file(
                            staged_bco_file,
                            max_bytes=self._bco_poll_max_bytes,
                            notable_only=True,
                        )
                        maybe_emit_progress(snap)
                        for line in new_lines:
                            if remember_log_line(line):
                                emit_log(classify_bco_log_level(line), line)
                        bco_catchup = (
                            parser.bco_offset != prev_bco_offset
                            and parser.has_unread_bco_bytes(staged_bco_file)
                        )

                    if cancel.is_set():
                        terminate_owned_tree(job)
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

                    if (
                        config.max_runtime_seconds is not None
                        and (now - run_started_at) >= config.max_runtime_seconds
                        and proc.is_alive()
                    ):
                        # Drain once more in case the child just finished right at the limit.
                        drain_queue(max_items=None)
                        if worker_result is not None or worker_exception is not None:
                            break
                        if proc.is_alive():
                            terminate_owned_tree(job)
                            emit_worker_status(f"{plan_tag}: Timed out")
                            msg = (
                                f"Plan {plan_tag} timed out after "
                                f"{config.max_runtime_seconds:.1f}s; "
                                f"terminated worker {worker_id} process tree."
                            )
                            emit_log("ERROR", msg)
                            raise RuntimeError(msg)

                    if not proc.is_alive():
                        break

                # Bounded wait for graceful worker exit so a hung teardown after
                # sending a terminal message can never hang the scheduler.
                teardown_deadline = time.monotonic() + self._teardown_grace
                forced_teardown_kill = False
                while proc.is_alive():
                    if cancel.is_set():
                        terminate_owned_tree(job)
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
                    proc.join(timeout=min(self._poll_interval, remaining_teardown))
                    drain_queue(max_items=None)

                if not proc.is_alive():
                    proc.join(timeout=0.5)

                # Final drain after child exit to guarantee we receive the terminal
                # result/exception message flushed by the child's queue feeder thread.
                if worker_result is None and worker_exception is None:
                    drain_queue(initial_wait=0.1, max_items=None)
                drain_queue(max_items=None)

                # Final `.bco##` flush in bounded chunks so cancellation stays
                # responsive and memory stays bounded on very large `.bco##` files.
                final_snap = parser.snapshot
                while not cancel.is_set() and parser.has_unread_bco_bytes(staged_bco_file):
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
                    maybe_emit_progress(final_snap)
                    for line in final_lines:
                        if remember_log_line(line):
                            emit_log(classify_bco_log_level(line), line)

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
                try:
                    msg_queue.close()
                    msg_queue.cancel_join_thread()
                except Exception:
                    pass
