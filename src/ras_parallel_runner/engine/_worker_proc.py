"""Isolated spawned-process worker entrypoint for executing a single HEC-RAS plan."""

from __future__ import annotations

import ctypes
import importlib
import logging
import math
import os
import re
import sys
import threading
import traceback
from collections.abc import Callable, Sequence
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ras_parallel_runner.engine.progress_parser import is_relevant_bco_line
from ras_parallel_runner.logging_config import ensure_standard_streams

logger = logging.getLogger(__name__)

# Native-extension packages that ``RasCmdr.compute_plan`` may lazily import
# after ``execute_ras_plan`` begins. In a frozen Windows PyInstaller worker, we
# pre-import these before resetting ``SetDllDirectoryW(None)`` so their bundled
# DLLs resolve cleanly from ``sys._MEIPASS`` while external HEC-RAS child
# processes do not inherit PyInstaller's DLL search path.
_FROZEN_PRELOAD_MODULES: tuple[str, ...] = ("numpy", "h5py", "psutil")
_DLL_DIR_HANDLES: list[Any] = []

_WINDOWS_PROGRESS_POLL_INTERVAL_SECONDS: float = 0.75
_FINISHING_SAMPLE = re.compile(r"Unsteady Flow Simulation (?:.* )?(?:9[5-9]|100)\.\d+%$")
_SAMPLER_JOIN_TIMEOUT_SECONDS: float = 0.05
_DEFAULT_PROGRESS_READER: Any = object()

ProgressReader = Callable[[int, float], str | None]


def _extract_trusted_launch_identity(
    launch_details: dict[str, Any] | None,
) -> tuple[int, float] | None:
    """Validate the launcher-specific fields used for scoped sampling and control."""
    if not isinstance(launch_details, dict):
        return None
    raw_pid = launch_details.get("launcher_pid")
    raw_create_time = launch_details.get("launcher_create_time")
    if (
        isinstance(raw_pid, bool)
        or not isinstance(raw_pid, int)
        or not 0 < raw_pid <= 0xFFFFFFFF
    ):
        return None
    if isinstance(raw_create_time, bool) or not isinstance(raw_create_time, (int, float)):
        return None
    try:
        create_time = float(raw_create_time)
    except OverflowError:
        return None
    if not math.isfinite(create_time) or create_time <= 0.0:
        return None
    return raw_pid, create_time


def _load_windows_progress_reader() -> ProgressReader | None:
    """Lazily import the Windows solver progress reader when supported."""
    if sys.platform != "win32":
        return None
    try:
        from ras_parallel_runner.engine._windows_progress import read_solver_progress
    except Exception:
        logger.debug("Windows solver progress reader unavailable", exc_info=True)
        return None
    return read_solver_progress if callable(read_solver_progress) else None


@dataclass(frozen=True)
class WorkerRequest:
    """Picklable execution request transferred to a spawned worker process.

    Note that only ``staged_prj`` (the isolated worker project copy) is passed —
    the source model path is intentionally excluded so a worker can never write
    to the source project.
    """

    plan_number: str
    is_steady: bool
    staged_prj: Path
    ras_exe: Path
    ras_version: str
    num_cores: int
    clear_geompre: bool
    force_geompre: bool
    max_runtime_seconds: float | None
    disable_omp_affinity: bool
    worker_id: int
    cancel_reader: Any | None = None


class _QueueExecutionCallback:
    """Adapter implementing ``ras_commander.ExecutionCallback`` over a message sink."""

    def __init__(
        self,
        send: Callable[[dict[str, Any]], None],
        *,
        progress_reader: ProgressReader | None = _DEFAULT_PROGRESS_READER,
        poll_interval_seconds: float | None = None,
    ) -> None:
        self._send = send
        self._progress_reader = progress_reader
        interval = (
            _WINDOWS_PROGRESS_POLL_INTERVAL_SECONDS
            if poll_interval_seconds is None
            else poll_interval_seconds
        )
        self._poll_interval_seconds = max(0.01, float(interval))
        self._lock = threading.Lock()
        self._closed = False
        self._saw_exec_message = False
        self._launched_stage_sent = False
        self._last_sampled_line: str | None = None
        self._sampler_stop: threading.Event | None = None
        self._sampler_thread: threading.Thread | None = None

    def _safe_send(self, payload: dict[str, Any]) -> None:
        try:
            self._send(payload)
        except Exception:
            pass

    def _resolve_progress_reader(self) -> ProgressReader | None:
        if self._progress_reader is _DEFAULT_PROGRESS_READER:
            return _load_windows_progress_reader()
        return self._progress_reader if callable(self._progress_reader) else None

    def _stop_sampler(self, *, mark_closed: bool) -> None:
        with self._lock:
            if mark_closed:
                self._closed = True
            stop_event = self._sampler_stop
            thread = self._sampler_thread
            self._sampler_stop = None
            self._sampler_thread = None
        if stop_event is not None:
            stop_event.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=_SAMPLER_JOIN_TIMEOUT_SECONDS)

    def close(self) -> None:
        """Stop scoped progress sampling and prevent further progress emissions."""
        self._stop_sampler(mark_closed=True)

    def _emit_bco_text_locked(self, message: str) -> None:
        for raw_line in str(message).splitlines():
            cleaned = raw_line.strip()
            if cleaned and is_relevant_bco_line(cleaned):
                self._saw_exec_message = True
                self._safe_send({"kind": "bco_msg", "text": cleaned})

    def _poll_solver_progress(
        self,
        reader: ProgressReader,
        pid: int,
        create_time: float,
        stop_event: threading.Event,
    ) -> None:
        while not stop_event.is_set():
            try:
                sample = reader(pid, create_time)
            except Exception:
                logger.debug("Scoped solver progress sample failed", exc_info=True)
                sample = None
            if stop_event.is_set():
                break
            if isinstance(sample, str):
                cleaned = " ".join(sample.split())
                if cleaned:
                    with self._lock:
                        if self._closed or stop_event.is_set():
                            break
                        if cleaned != self._last_sampled_line:
                            self._last_sampled_line = cleaned
                            self._emit_bco_text_locked(cleaned)
            # The handoff to post-processing can be shorter than a normal
            # sampling interval; sample the transition more closely.
            interval = self._poll_interval_seconds
            if isinstance(sample, str) and (
                _FINISHING_SAMPLE.match(sample) or sample.startswith("Post-Processor")
            ):
                interval = min(interval, 0.2)
            if stop_event.wait(interval):
                break

    def _start_sampler(
        self,
        plan_number: str,
        pid: int,
        create_time: float,
    ) -> None:
        reader = self._resolve_progress_reader()
        if reader is None:
            return
        self._stop_sampler(mark_closed=False)
        stop_event = threading.Event()
        thread = threading.Thread(
            target=self._poll_solver_progress,
            args=(reader, pid, create_time, stop_event),
            name=f"ras-progress-p{plan_number}",
            daemon=True,
        )
        with self._lock:
            if self._closed:
                return
            self._sampler_stop = stop_event
            self._sampler_thread = thread
            self._last_sampled_line = None
        try:
            thread.start()
        except Exception:
            logger.debug("Failed to start scoped solver progress sampler", exc_info=True)
            with self._lock:
                if self._sampler_thread is thread:
                    self._sampler_stop = None
                    self._sampler_thread = None

    def on_prep_start(self, plan_number: str) -> None:
        self._safe_send(
            {
                "kind": "stage",
                "stage": "Preparing",
                "status_text": f"p{plan_number}: Preparing",
            }
        )
        self._safe_send(
            {
                "kind": "log",
                "level": "INFO",
                "text": f"Preparing staged plan p{plan_number}...",
            }
        )

    def on_prep_complete(self, plan_number: str) -> None:
        self._safe_send(
            {
                "kind": "stage",
                "stage": "Starting HEC-RAS",
                "status_text": f"p{plan_number}: Starting HEC-RAS",
            }
        )

    def on_exec_start(self, plan_number: str, command: str | Sequence[str] = "") -> None:
        self._safe_send(
            {
                "kind": "stage",
                "stage": "Starting HEC-RAS",
                "status_text": f"p{plan_number}: Running HEC-RAS",
            }
        )
        if isinstance(command, str):
            cmd_text = command.strip()
        elif isinstance(command, Sequence):
            cmd_text = " ".join(str(part) for part in command).strip()
        else:
            cmd_text = str(command).strip() if command else ""
        summary = f"Launching HEC-RAS for p{plan_number}"
        if cmd_text:
            summary = f"{summary}: {cmd_text}"
        self._safe_send({"kind": "log", "level": "INFO", "text": summary})

    def on_exec_launched(
        self,
        plan_number: str,
        launch_details: dict[str, Any] | None = None,
    ) -> None:
        identity = _extract_trusted_launch_identity(launch_details)
        with self._lock:
            if self._closed:
                return
            text = f"HEC-RAS subprocess launched for p{plan_number}"
            if isinstance(launch_details, dict):
                pid = launch_details.get("launcher_pid") or launch_details.get("pid")
                if pid is not None:
                    text = f"{text} (PID {pid})"
            self._safe_send({"kind": "log", "level": "INFO", "text": text})
            if identity is not None:
                self._safe_send(
                    {
                        "kind": "launcher",
                        "launcher_pid": identity[0],
                        "launcher_create_time": identity[1],
                    }
                )
            if not self._saw_exec_message and not self._launched_stage_sent:
                self._launched_stage_sent = True
                self._safe_send(
                    {
                        "kind": "stage",
                        "stage": "Running HEC-RAS",
                        "status_text": f"p{plan_number}: Running HEC-RAS",
                    }
                )

        if identity is not None:
            launcher_pid, launcher_create_time = identity
            self._start_sampler(plan_number, launcher_pid, launcher_create_time)

    def on_exec_message(self, plan_number: str, message: str) -> None:
        if not message:
            return
        with self._lock:
            if self._closed:
                return
            self._emit_bco_text_locked(message)

    def on_exec_complete(
        self, plan_number: str, success: bool, duration: float = 0.0
    ) -> None:
        self.close()
        self._safe_send(
            {
                "kind": "stage",
                "stage": "Verifying",
                "status_text": f"p{plan_number}: Verifying",
            }
        )
        level = "INFO" if success else "WARNING"
        try:
            duration_s = float(duration)
        except (TypeError, ValueError):
            duration_s = 0.0
        self._safe_send(
            {
                "kind": "log",
                "level": level,
                "text": (
                    f"HEC-RAS exited for p{plan_number} "
                    f"(success={bool(success)}, duration={duration_s:.1f}s)"
                ),
            }
        )

    def on_verify_result(
        self, plan_number: str, verified: bool, message: str = ""
    ) -> None:
        verified_flag = bool(verified)
        level = "INFO" if verified_flag else "ERROR"
        detail = str(message).strip() if message else (
            "verified" if verified_flag else "failed verification"
        )
        self._safe_send(
            {
                "kind": "verify",
                "verified": verified_flag,
                "message": detail,
            }
        )
        self._safe_send(
            {
                "kind": "log",
                "level": level,
                "text": f"Compute verification for p{plan_number}: {detail}",
            }
        )


def _format_failure_message(
    plan_number: str,
    *,
    success: bool,
    completion_verified: bool | None,
    failure_reason: str | None,
    execution_details: dict[str, Any],
) -> str:
    """Build an actionable error message from a failed or unverified ComputeResult."""
    tag = f"p{plan_number}"
    detail = (failure_reason or "").strip()

    if not detail and isinstance(execution_details, dict):
        raw_detail = execution_details.get("failure_detail")
        if raw_detail:
            detail = str(raw_detail).strip()
        else:
            evidence = execution_details.get("completion_evidence")
            if isinstance(evidence, dict) and evidence.get("failure_detail"):
                detail = str(evidence["failure_detail"]).strip()

    if not success:
        if detail:
            return f"HEC-RAS compute failed for plan {tag}: {detail}"
        return (
            f"HEC-RAS compute failed for plan {tag} "
            f"(success=False, completion_verified={completion_verified})."
        )

    if completion_verified is False:
        if detail:
            return (
                f"HEC-RAS compute for plan {tag} did not pass completion verification "
                f"(completion_verified=False): {detail}"
            )
        return (
            f"HEC-RAS compute for plan {tag} did not pass completion verification "
            f"(completion_verified=False)."
        )

    if completion_verified is not True:
        if detail:
            return (
                f"HEC-RAS compute for plan {tag} returned without verified completion "
                f"(completion_verified={completion_verified}): {detail}"
            )
        return (
            f"HEC-RAS compute for plan {tag} returned without verified completion "
            f"(completion_verified={completion_verified})."
        )

    return ""


def _extract_safe_details(execution_details: Any) -> dict[str, Any]:
    """Return a plain dict copy of execution_details safe for IPC pickling."""
    if not isinstance(execution_details, dict):
        return {}
    safe: dict[str, Any] = {}
    for key, value in execution_details.items():
        if key in ("launcher_pid", "launcher_create_time"):
            continue  # Launcher identity belongs only in the dedicated control message.
        if isinstance(value, (str, int, float, bool, type(None))):
            safe[str(key)] = value
        elif isinstance(value, dict):
            safe[str(key)] = _extract_safe_details(value)
        elif isinstance(value, (list, tuple)):
            safe[str(key)] = [
                item if isinstance(item, (str, int, float, bool, type(None))) else str(item)
                for item in value
            ]
        else:
            safe[str(key)] = str(value)
    return safe


def _sanitize_frozen_dll_search_path() -> bool:
    """Clear PyInstaller's inherited Windows ``SetDllDirectory`` before launching HEC-RAS.

    In a PyInstaller-frozen Windows executable, the bootloader sets the process
    DLL directory to ``sys._MEIPASS``. Because ``SetDllDirectoryW`` is inherited
    by child processes created via ``CreateProcess``, external native binaries
    such as ``Ras.exe`` / ``RasUnsteady.exe`` can mistakenly resolve bundled
    Python/HDF5/OpenMP/VC++ DLLs from ``_MEIPASS`` instead of HEC-RAS's own
    installation folder.

    This helper MUST run *after* ``ras_commander`` and its bundled native Python
    dependencies are imported in the isolated worker process. It first registers
    ``_MEIPASS`` with ``os.add_dll_directory`` (which is NOT inherited by child
    processes, keeping any lazy Python ``.pyd`` imports working), then calls
    ``kernel32.SetDllDirectoryW(None)`` to restore default DLL resolution for
    spawned HEC-RAS subprocesses.

    Returns ``True`` when ``SetDllDirectoryW(None)`` was invoked and succeeded.
    """
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return False

    for mod_name in _FROZEN_PRELOAD_MODULES:
        try:
            importlib.import_module(mod_name)
        except Exception:
            logger.debug("Optional frozen preload skipped for %s", mod_name)

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass and hasattr(os, "add_dll_directory"):
        try:
            meipass_path = Path(str(meipass))
            if meipass_path.is_dir():
                _DLL_DIR_HANDLES.append(os.add_dll_directory(str(meipass_path)))
        except OSError:
            logger.debug("os.add_dll_directory failed for _MEIPASS=%s", meipass)

    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.SetDllDirectoryW.argtypes = [wintypes.LPCWSTR]
        k32.SetDllDirectoryW.restype = wintypes.BOOL
        ok = bool(k32.SetDllDirectoryW(None))
        if not ok:
            logger.warning(
                "SetDllDirectoryW(None) failed in frozen worker (WinError %s)",
                ctypes.get_last_error(),
            )
        return ok
    except Exception:
        logger.debug("SetDllDirectoryW(None) unavailable", exc_info=True)
        return False


def _watch_cancel(request: WorkerRequest, project: Any, finished: threading.Event) -> None:
    """Request an exact staged-plan cancellation while the parent owns a hard deadline."""
    from ras_commander import RasCmdr

    reader = request.cancel_reader
    try:
        while not finished.is_set():
            if reader.poll(0.1):
                if reader.recv_bytes() == b"cancel" and not finished.is_set():
                    RasCmdr.cancel_plan(
                        request.plan_number, ras_object=project, timeout_seconds=0.2
                    )
                break
    except Exception:
        # The supervisor always enforces Job Object termination, including when
        # exact matching is unavailable or the worker is already exiting.
        logger.debug("Exact cancellation unavailable", exc_info=True)


def execute_ras_plan(
    request: WorkerRequest,
    send: Callable[[dict[str, Any]], None],
    *,
    init_project_fn: Callable[..., Any] | None = None,
    compute_plan_fn: Callable[..., Any] | None = None,
    ras_prj_cls: type[Any] | None = None,
) -> dict[str, Any]:
    """Initialize a fresh ``RasPrj`` on ``request.staged_prj`` and run ``compute_plan``.

    This function runs inside the isolated spawned worker process (and is also
    directly unit-testable with fake ``init_project_fn`` / ``compute_plan_fn``).
    """
    staged_prj = Path(request.staged_prj)
    if not staged_prj.is_file() or staged_prj.suffix.lower() != ".prj":
        raise RuntimeError(f"Staged HEC-RAS project file not found or invalid: {staged_prj}")

    ras_exe_str = str(request.ras_exe).strip() if request.ras_exe is not None else ""
    if ras_exe_str and ras_exe_str != ".":
        if not Path(request.ras_exe).is_file():
            raise RuntimeError(f"Configured HEC-RAS executable does not exist: {request.ras_exe}")
        ras_version_arg = str(request.ras_exe)
        explicit_exe = True
    elif request.ras_version and request.ras_version.strip():
        ras_version_arg = request.ras_version.strip()
        explicit_exe = False
    else:
        raise RuntimeError("No HEC-RAS executable path or version was configured.")

    if init_project_fn is None or compute_plan_fn is None or ras_prj_cls is None:
        from ras_commander import RasCmdr, RasPrj, init_ras_project

        init_project_fn = init_project_fn or init_ras_project
        compute_plan_fn = compute_plan_fn or RasCmdr.compute_plan
        ras_prj_cls = ras_prj_cls or RasPrj

    # Always initialize an isolated RasPrj bound directly to the staged .prj file
    # and NEVER auto-accept HEC-RAS Terms & Conditions for Use (accept_tcu=False).
    worker_prj = init_project_fn(
        staged_prj,
        ras_version=ras_version_arg,
        ras_object=ras_prj_cls(),
        load_results_summary=False,
        hide_intro=True,
        accept_tcu=False,
        load_hdf_metadata=False,
    )

    resolved_exe = getattr(worker_prj, "ras_exe_path", None)
    if explicit_exe and resolved_exe == "Ras.exe":
        raise RuntimeError(
            f"HEC-RAS executable could not be resolved by ras-commander: {request.ras_exe}"
        )

    # Clear PyInstaller's inherited DLL search path right before launching
    # external HEC-RAS binaries (only active inside frozen Windows workers).
    _sanitize_frozen_dll_search_path()

    callback = _QueueExecutionCallback(send)

    finished = threading.Event()
    if request.cancel_reader is not None:
        if request.cancel_reader.poll():
            raise RuntimeError("Cancelled before HEC-RAS launch.")
        threading.Thread(
            target=_watch_cancel,
            args=(request, worker_prj, finished),
            name="ras-plan-cancel",
            daemon=True,
        ).start()
    try:
        result = compute_plan_fn(
            plan_number=request.plan_number,
            ras_object=worker_prj,
            clear_geompre=request.clear_geompre,
            force_geompre=request.force_geompre,
            force_rerun=True,
            num_cores=request.num_cores,
            verify=True,
            stream_callback=callback,
            dialog_watchdog=True,
            max_runtime=request.max_runtime_seconds,
            disable_omp_affinity=request.disable_omp_affinity,
        )
    finally:
        callback.close()
        finished.set()

    success = bool(getattr(result, "success", result))
    completion_verified = getattr(result, "completion_verified", None)
    failure_reason = getattr(result, "failure_reason", None)
    raw_details = getattr(result, "execution_details", None)
    safe_details = _extract_safe_details(raw_details)

    ok = success is True and completion_verified is True
    error_msg = _format_failure_message(
        request.plan_number,
        success=success,
        completion_verified=completion_verified,
        failure_reason=failure_reason,
        execution_details=safe_details,
    )

    return {
        "kind": "result",
        "ok": ok,
        "success": success,
        "verified": completion_verified,
        "error": error_msg,
        "details": safe_details,
    }


def worker_main(
    request: WorkerRequest,
    msg_queue: Any,
    start_gate: Any,
) -> None:
    """Top-level ``multiprocessing`` ``spawn`` entrypoint for a single plan run.

    Waits on ``start_gate`` for the parent to set up containment and any CPU
    affinity mask before spawning HEC-RAS.
    """
    ensure_standard_streams()
    # Keep root logging silent/safe in windowed child processes so third-party
    # loggers never crash on missing console handles.
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        root_logger.addHandler(logging.NullHandler())

    def send(payload: dict[str, Any]) -> None:
        msg_queue.put(payload)

    try:
        if not start_gate.wait(timeout=30.0):
            send(
                {
                    "kind": "exception",
                    "error": (
                        f"Worker {request.worker_id} for p{request.plan_number} "
                        "timed out waiting for the parent start gate."
                    ),
                    "traceback": "",
                }
            )
            return

        outcome = execute_ras_plan(request, send)
        send(outcome)
    except BaseException as exc:
        send(
            {
                "kind": "exception",
                "error": str(exc) or exc.__class__.__name__,
                "traceback": traceback.format_exc(),
            }
        )
