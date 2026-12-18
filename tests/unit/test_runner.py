"""Unit tests for PlanRunner, isolated worker execution, and Windows Job Objects."""

from __future__ import annotations

import multiprocessing
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psutil
import pytest

from ras_parallel_runner.engine import hardware
from ras_parallel_runner.engine import runner as runner_module
from ras_parallel_runner.engine._win_job import WindowsJobObject
from ras_parallel_runner.engine._worker_proc import (
    WorkerRequest,
    _QueueExecutionCallback,
    _sanitize_frozen_dll_search_path,
    execute_ras_plan,
    worker_main,
)
from ras_parallel_runner.engine.runner import PlanRunner
from ras_parallel_runner.models.config import AffinityMode, BatchConfig
from ras_parallel_runner.models.events import (
    LogEvent,
    PlanProgressEvent,
    WorkerStatusEvent,
)
from ras_parallel_runner.models.plan import PlanDescriptor

_ALLOWED_EVENT_TYPES = (PlanProgressEvent, LogEvent, WorkerStatusEvent)


# ---------------------------------------------------------------------------
# Helpers & top-level picklable fake worker functions for `spawn` tests
# ---------------------------------------------------------------------------


def _pid_is_alive(pid: int) -> bool:
    """Return True if a Windows/POSIX process with ``pid`` is currently running."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD(0)
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        # A container's PID 1 may leave exited descendants unreaped. Their PIDs
        # still exist, but zombies can no longer run or write solver output.
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _wait_until(predicate: Any, timeout: float = 5.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _make_staged_project(
    root: Path,
    *,
    name: str = "Demo",
    plan_number: str = "01",
    sim_date: str = "01JAN2024,0000,02JAN2024,0000",
) -> tuple[Path, Path, Path]:
    """Create a synthetic staged `.prj`, `.p##`, and fake `Ras.exe`."""
    root.mkdir(parents=True, exist_ok=True)
    staged_prj = root / f"{name}.prj"
    staged_prj.write_text(f"Proj Title={name}\nPlan File=p{plan_number}\n", encoding="utf-8")

    staged_plan = root / f"{name}.p{plan_number}"
    staged_plan.write_text(
        f"Plan Title=Synthetic Plan {plan_number}\n"
        f"Simulation Date={sim_date}\n"
        "Write Detailed= 0\n",
        encoding="utf-8",
    )

    fake_exe = root / "Ras.exe"
    if not fake_exe.exists():
        fake_exe.write_bytes(b"MZ-fake-ras-exe")

    return staged_prj, staged_plan, fake_exe


def _make_config(
    staged_prj: Path,
    fake_exe: Path,
    *,
    source_prj: Path | None = None,
    plan_number: str = "01",
    num_cores: int = 2,
    affinity_mode: AffinityMode = AffinityMode.DISABLE_OMP,
    max_runtime_seconds: float | None = None,
    clear_geompre: bool = False,
    force_geompre: bool = False,
) -> BatchConfig:
    if source_prj is None:
        source_dir = staged_prj.parent.parent / "source_project"
        source_dir.mkdir(parents=True, exist_ok=True)
        source_prj = source_dir / staged_prj.name
        if not source_prj.exists():
            source_prj.write_text("Proj Title=Source\n", encoding="utf-8")
    return BatchConfig(
        project_prj=source_prj,
        ras_exe=fake_exe,
        ras_version="6.6",
        selected_plans=[plan_number],
        max_workers=2,
        num_cores=num_cores,
        affinity_mode=affinity_mode,
        max_runtime_seconds=max_runtime_seconds,
        clear_geompre=clear_geompre,
        force_geompre=force_geompre,
    )


def _fake_worker_unsteady_success(
    request: WorkerRequest, msg_queue: Any, start_gate: Any
) -> None:
    """Spawned worker that simulates callbacks + incremental `.bco##` writes."""
    assert start_gate.wait(timeout=15.0)
    bco = request.staged_prj.parent / f"{request.staged_prj.stem}.bco{request.plan_number}"

    msg_queue.put({"kind": "stage", "stage": "Preparing"})
    msg_queue.put({"kind": "log", "level": "INFO", "text": f"Prep p{request.plan_number}"})
    msg_queue.put({"kind": "stage", "stage": "Starting HEC-RAS"})
    msg_queue.put({"kind": "stage", "stage": "Running HEC-RAS"})
    msg_queue.put({"kind": "bco_msg", "text": "Starting Geometry Preprocessor"})
    msg_queue.put({"kind": "bco_msg", "text": "Unsteady Flow Simulation 01JAN2024 00:00:00 60.0%"})
    time.sleep(0.15)

    bco.write_text("01JAN2024 06:00:00\n01JAN2024 12:00:00\n", encoding="utf-8")
    time.sleep(0.2)

    with bco.open("a", encoding="utf-8") as handle:
        handle.write("01JAN2024 18:00:00\nStarting Post Processor\nComplete Process\n")
    time.sleep(0.15)

    msg_queue.put({"kind": "stage", "stage": "Verifying"})
    msg_queue.put(
        {
            "kind": "result",
            "ok": True,
            "success": True,
            "verified": True,
            "error": "",
            "details": {"engine": "fake"},
        }
    )


def _fake_worker_steady_success(
    request: WorkerRequest, msg_queue: Any, start_gate: Any
) -> None:
    assert start_gate.wait(timeout=15.0)
    bco = request.staged_prj.parent / f"{request.staged_prj.stem}.bco{request.plan_number}"
    bco.write_text(
        "Starting Geometry Preprocessor\nStarting Steady Flow Computations\nComplete Process\n",
        encoding="utf-8",
    )
    time.sleep(0.15)
    msg_queue.put(
        {
            "kind": "result",
            "ok": True,
            "success": True,
            "verified": True,
            "error": "",
            "details": {},
        }
    )


def _fake_worker_unverified_result(
    request: WorkerRequest, msg_queue: Any, start_gate: Any
) -> None:
    assert start_gate.wait(timeout=15.0)
    msg_queue.put(
        {
            "kind": "result",
            "ok": False,
            "success": True,
            "verified": False,
            "error": (
                "HEC-RAS compute did not pass completion verification: "
                "Complete Process absent"
            ),
            "details": {},
        }
    )


def _fake_worker_known_failure(
    request: WorkerRequest, msg_queue: Any, start_gate: Any
) -> None:
    assert start_gate.wait(timeout=15.0)
    msg_queue.put({"kind": "bco_msg", "text": "ERROR: Solution diverged at cell 42"})
    msg_queue.put(
        {
            "kind": "result",
            "ok": False,
            "success": False,
            "verified": False,
            "error": "HEC-RAS compute failed for plan p01: Solution diverged at cell 42",
            "details": {},
        }
    )


def _fake_worker_raises_exception(
    request: WorkerRequest, msg_queue: Any, start_gate: Any
) -> None:
    assert start_gate.wait(timeout=15.0)
    msg_queue.put(
        {
            "kind": "exception",
            "error": "Simulated ras-commander failure",
            "traceback": "",
        }
    )


def _fake_worker_hard_crash(
    request: WorkerRequest, msg_queue: Any, start_gate: Any
) -> None:
    assert start_gate.wait(timeout=15.0)
    os._exit(42)


def _fake_worker_ok_then_nonzero_exit(
    request: WorkerRequest, msg_queue: Any, start_gate: Any
) -> None:
    """Send verified ok result, flush queue, then crash with nonzero exit code."""
    assert start_gate.wait(timeout=15.0)
    msg_queue.put(
        {
            "kind": "result",
            "ok": True,
            "success": True,
            "verified": True,
            "error": "",
            "details": {},
        }
    )
    msg_queue.close()
    msg_queue.join_thread()
    os._exit(7)


def _fake_worker_ok_then_hang(
    request: WorkerRequest, msg_queue: Any, start_gate: Any
) -> None:
    """Send verified ok result, spawn grandchild, then hang during teardown."""
    assert start_gate.wait(timeout=15.0)
    grandchild = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pid_file = request.staged_prj.parent / "hang_pids.txt"
    pid_file.write_text(f"{os.getpid()},{grandchild.pid}", encoding="utf-8")
    msg_queue.put(
        {
            "kind": "result",
            "ok": True,
            "success": True,
            "verified": True,
            "error": "",
            "details": {},
        }
    )
    try:
        time.sleep(60)
    finally:
        if grandchild.poll() is None:
            grandchild.kill()


def _fake_worker_exception_then_hang(
    request: WorkerRequest, msg_queue: Any, start_gate: Any
) -> None:
    """Send exception message then hang during teardown."""
    assert start_gate.wait(timeout=15.0)
    msg_queue.put(
        {
            "kind": "exception",
            "error": "Solver crashed before hang",
            "traceback": "",
        }
    )
    time.sleep(60)


def _fake_worker_writes_marker_after_gate(
    request: WorkerRequest, msg_queue: Any, start_gate: Any
) -> None:
    """Write a marker file ONLY if start_gate is opened."""
    if start_gate.wait(timeout=15.0):
        marker = request.staged_prj.parent / "gate_opened.marker"
        marker.write_text("launched", encoding="utf-8")
        msg_queue.put(
            {
                "kind": "result",
                "ok": True,
                "success": True,
                "verified": True,
                "error": "",
                "details": {},
            }
        )


def _fake_worker_checks_solver_affinity(
    request: WorkerRequest, msg_queue: Any, start_gate: Any
) -> None:
    assert start_gate.wait(timeout=15.0)
    assert multiprocessing.get_start_method() == "spawn"
    assert request.disable_omp_affinity
    worker_mask = sorted(psutil.Process().cpu_affinity())
    solver_mask = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import psutil; print(sorted(psutil.Process().cpu_affinity()))",
        ],
        text=True,
        timeout=10,
    ).strip()
    assert solver_mask == str(worker_mask)
    (request.staged_prj.parent / "inherited_affinity.txt").write_text(solver_mask, encoding="ascii")
    msg_queue.put({"kind": "result", "ok": True, "verified": True})


def _fake_worker_bursts_progress(
    request: WorkerRequest, msg_queue: Any, start_gate: Any
) -> None:
    assert start_gate.wait(timeout=15.0)
    msg_queue.put({"kind": "stage", "stage": "Unsteady Flow Simulation"})
    for percent in range(10, 41):
        msg_queue.put({"kind": "bco_msg", "text": f"{percent}% complete"})
    msg_queue.put({"kind": "bco_msg", "text": "WARNING: keep notable diagnostics"})
    msg_queue.put({"kind": "log", "text": "Advance progress clock"})
    # Wait for the supervisor to publish buffered progress without any new data.
    marker = request.staged_prj.parent / "progress_released.marker"
    assert _wait_until(marker.is_file)
    msg_queue.put({"kind": "bco_msg", "text": "50% complete"})
    msg_queue.put({"kind": "stage", "stage": "Post-Processor"})
    msg_queue.put({"kind": "bco_msg", "text": "60% complete"})
    msg_queue.put({"kind": "bco_msg", "text": "Post-Processor 68.3%"})
    msg_queue.put({"kind": "result", "ok": True, "verified": True})


def _fake_worker_spawns_grandchild_and_sleeps(
    request: WorkerRequest, msg_queue: Any, start_gate: Any
) -> None:
    """Spawn a sleeping grandchild Python process, publish both PIDs, then wait."""
    assert start_gate.wait(timeout=15.0)
    grandchild = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pid_file = request.staged_prj.parent / "pids.txt"
    pid_file.write_text(f"{os.getpid()},{grandchild.pid}", encoding="utf-8")
    msg_queue.put({"kind": "stage", "stage": "Unsteady Flow Simulation"})
    try:
        time.sleep(60)
    finally:
        if grandchild.poll() is None:
            grandchild.kill()


def _fake_worker_leaves_child(request: WorkerRequest, msg_queue: Any, start_gate: Any) -> None:
    assert start_gate.wait(timeout=15.0)
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    (request.staged_prj.parent / "solver.pid").write_text(str(child.pid), encoding="ascii")
    if request.plan_number == "02":
        os._exit(42)
    msg_queue.put({"kind": "result", "ok": True, "verified": True})


def _fake_worker_large_numeric_bco(
    request: WorkerRequest, msg_queue: Any, start_gate: Any
) -> None:
    """Write a multi-chunk synthetic `.bco##` packed with numeric rows and key signals."""
    assert start_gate.wait(timeout=15.0)
    bco = request.staged_prj.parent / f"{request.staged_prj.stem}.bco{request.plan_number}"

    numeric_rows = "".join(
        f"  {i:5d}  15370.43   945.21   0.0001   2345.67   -0.002\n"
        for i in range(400)
    )
    iter_rows = "".join(
        f"10 White {i:4d}.00 945.21 2D Interior Area 0.001\n"
        for i in range(200)
    )

    bco.write_text(
        "Starting Geometry Preprocessor\n"
        "Starting Unsteady Flow Computations\n"
        + numeric_rows
        + "01JAN2024 06:00:00\n",
        encoding="utf-8",
    )
    time.sleep(0.15)

    with bco.open("a", encoding="utf-8") as handle:
        handle.write(
            iter_rows
            + "!WARNING, USED COMPUTED CHANGES IN FLOW AND STAGE AT MINIMUM ERROR.\n"
            + numeric_rows
            + "01JAN2024 18:00:00\n"
            + "Complete Process"  # Deliberately omit trailing newline to test final flush
        )
    time.sleep(0.15)

    msg_queue.put(
        {
            "kind": "result",
            "ok": True,
            "success": True,
            "verified": True,
            "error": "",
            "details": {},
        }
    )


# ---------------------------------------------------------------------------
# 1. In-process `execute_ras_plan` contract tests (faked ras_commander)
# ---------------------------------------------------------------------------


@dataclass
class _FakeRasPrj:
    ras_exe_path: str = ""
    project_folder: Path | None = None


@dataclass
class _FakeComputeResult:
    success: bool
    completion_verified: bool | None = None
    execution_details: dict[str, Any] = field(default_factory=dict)

    @property
    def failure_reason(self) -> str | None:
        if self.success:
            return None
        detail = self.execution_details.get("failure_detail")
        return str(detail) if detail else None


def test_cooperative_cancel_targets_only_the_staged_project(tmp_path: Path, monkeypatch) -> None:
    from ras_commander import RasCmdr

    staged, _, exe = _make_staged_project(tmp_path / "private", plan_number="03")
    reader, writer = multiprocessing.Pipe(duplex=False)
    req = WorkerRequest("03", False, staged, exe, "6.6", 2, False, False, None, True, 2, reader)
    stopped = threading.Event()
    project = _FakeRasPrj()
    cancelled = []

    def cancel_plan(number, *, ras_object, timeout_seconds):
        cancelled.append((number, ras_object, timeout_seconds))
        stopped.set()

    def compute(**kwargs):
        assert kwargs["ras_object"] is project
        writer.send_bytes(b"cancel")
        assert stopped.wait(3)
        return _FakeComputeResult(success=False, completion_verified=False)

    monkeypatch.setattr(RasCmdr, "cancel_plan", cancel_plan)
    with reader, writer:
        result = execute_ras_plan(
            req, lambda _: None, init_project_fn=lambda *_a, **_kw: project,
            compute_plan_fn=compute, ras_prj_cls=_FakeRasPrj,
        )
    assert not result["ok"]
    assert cancelled == [("03", project, 0.2)]


def test_execute_ras_plan_forwards_all_options_and_isolates_ras_prj(tmp_path: Path) -> None:
    staged_prj, _, fake_exe = _make_staged_project(tmp_path / "worker1", plan_number="03")
    req = WorkerRequest(
        plan_number="03",
        is_steady=False,
        staged_prj=staged_prj,
        ras_exe=fake_exe,
        ras_version="6.6",
        num_cores=4,
        clear_geompre=True,
        force_geompre=True,
        max_runtime_seconds=900.0,
        disable_omp_affinity=True,
        worker_id=2,
    )

    init_calls: list[dict[str, Any]] = []
    compute_calls: list[dict[str, Any]] = []
    sent: list[dict[str, Any]] = []

    def fake_init(
        project_path: Path,
        *,
        ras_version: str,
        ras_object: _FakeRasPrj,
        load_results_summary: bool,
        hide_intro: bool,
        accept_tcu: bool,
        load_hdf_metadata: bool,
    ) -> _FakeRasPrj:
        init_calls.append(
            {
                "project_path": project_path,
                "ras_version": ras_version,
                "ras_object": ras_object,
                "load_results_summary": load_results_summary,
                "hide_intro": hide_intro,
                "accept_tcu": accept_tcu,
                "load_hdf_metadata": load_hdf_metadata,
            }
        )
        ras_object.ras_exe_path = ras_version
        ras_object.project_folder = project_path.parent
        return ras_object

    def fake_compute(**kwargs: Any) -> _FakeComputeResult:
        compute_calls.append(kwargs)
        cb = kwargs["stream_callback"]
        cb.on_prep_start("03")
        cb.on_prep_complete("03")
        cb.on_exec_start("03", [str(fake_exe), "-c", str(staged_prj)])
        cb.on_exec_launched("03", {"pid": 4242, "command": [str(fake_exe), "-c"]})
        cb.on_exec_message(
            "03", "Starting Geometry Preprocessor\nStarting Unsteady Flow Computations"
        )
        cb.on_exec_complete("03", True, 12.5)
        # Actual RasCmdr.py:5505 calls on_verify_result with TWO positional args.
        cb.on_verify_result("03", True)
        return _FakeComputeResult(
            success=True,
            completion_verified=True,
            execution_details={"engine": "native"},
        )

    outcome = execute_ras_plan(
        req,
        sent.append,
        init_project_fn=fake_init,
        compute_plan_fn=fake_compute,
        ras_prj_cls=_FakeRasPrj,
    )

    assert outcome["ok"] is True
    assert outcome["verified"] is True
    assert outcome["error"] == ""

    assert len(init_calls) == 1
    init_kw = init_calls[0]
    assert init_kw["project_path"] == staged_prj
    assert init_kw["ras_version"] == str(fake_exe)
    assert isinstance(init_kw["ras_object"], _FakeRasPrj)
    assert init_kw["load_results_summary"] is False
    assert init_kw["hide_intro"] is True
    assert init_kw["accept_tcu"] is False  # Never auto-accept TCU!
    assert init_kw["load_hdf_metadata"] is False

    assert len(compute_calls) == 1
    comp_kw = compute_calls[0]
    assert comp_kw["plan_number"] == "03"
    assert comp_kw["ras_object"] is init_kw["ras_object"]
    assert comp_kw["clear_geompre"] is True
    assert comp_kw["force_geompre"] is True
    assert comp_kw["force_rerun"] is True
    assert comp_kw["num_cores"] == 4
    assert comp_kw["verify"] is True
    assert comp_kw["dialog_watchdog"] is True
    assert comp_kw["max_runtime"] == 900.0
    assert comp_kw["disable_omp_affinity"] is True

    # Callback messages bridged cleanly
    kinds = [msg["kind"] for msg in sent]
    assert "stage" in kinds
    assert "bco_msg" in kinds
    assert "verify" in kinds
    bco_texts = [msg["text"] for msg in sent if msg["kind"] == "bco_msg"]
    assert bco_texts == [
        "Starting Geometry Preprocessor",
        "Starting Unsteady Flow Computations",
    ]


@pytest.mark.parametrize(
    ("result_obj", "expected_substring"),
    [
        (
            _FakeComputeResult(success=True, completion_verified=False),
            "did not pass completion verification",
        ),
        (
            _FakeComputeResult(success=True, completion_verified=None),
            "without verified completion",
        ),
        (
            _FakeComputeResult(
                success=False,
                completion_verified=False,
                execution_details={"failure_detail": "Solver exited with code 103"},
            ),
            "Solver exited with code 103",
        ),
    ],
)
def test_execute_ras_plan_rejects_failed_or_unverified_results(
    tmp_path: Path,
    result_obj: _FakeComputeResult,
    expected_substring: str,
) -> None:
    staged_prj, _, fake_exe = _make_staged_project(tmp_path / "w1")
    req = WorkerRequest(
        plan_number="01",
        is_steady=False,
        staged_prj=staged_prj,
        ras_exe=fake_exe,
        ras_version="6.6",
        num_cores=2,
        clear_geompre=False,
        force_geompre=False,
        max_runtime_seconds=None,
        disable_omp_affinity=False,
        worker_id=1,
    )

    def fake_init(project_path: Path, **kwargs: Any) -> _FakeRasPrj:
        obj = kwargs["ras_object"]
        obj.ras_exe_path = kwargs["ras_version"]
        return obj

    outcome = execute_ras_plan(
        req,
        lambda _msg: None,
        init_project_fn=fake_init,
        compute_plan_fn=lambda **_kw: result_obj,
        ras_prj_cls=_FakeRasPrj,
    )

    assert outcome["ok"] is False
    assert expected_substring in outcome["error"]


def test_execute_ras_plan_fails_fast_on_missing_ras_exe(tmp_path: Path) -> None:
    staged_prj, _, _ = _make_staged_project(tmp_path / "w1")
    req = WorkerRequest(
        plan_number="01",
        is_steady=False,
        staged_prj=staged_prj,
        ras_exe=tmp_path / "nonexistent" / "Ras.exe",
        ras_version="6.6",
        num_cores=2,
        clear_geompre=False,
        force_geompre=False,
        max_runtime_seconds=None,
        disable_omp_affinity=True,
        worker_id=1,
    )
    with pytest.raises(RuntimeError, match="does not exist"):
        execute_ras_plan(req, lambda _msg: None)


def test_worker_main_restores_none_standard_streams(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify PyInstaller `--windowed` safety when sys.stdout/sys.stderr are None."""
    staged_prj, _, fake_exe = _make_staged_project(tmp_path / "w1")
    req = WorkerRequest(
        plan_number="01",
        is_steady=False,
        staged_prj=staged_prj,
        ras_exe=fake_exe,
        ras_version="6.6",
        num_cores=1,
        clear_geompre=False,
        force_geompre=False,
        max_runtime_seconds=None,
        disable_omp_affinity=True,
        worker_id=1,
    )

    class _ImmediateGate:
        def wait(self, timeout: float | None = None) -> bool:
            return True

    messages: list[dict[str, Any]] = []

    class _ListQueue:
        def put(self, item: dict[str, Any]) -> None:
            messages.append(item)

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr(
        "ras_parallel_runner.engine._worker_proc.execute_ras_plan",
        lambda _req, _send: {
            "kind": "result",
            "ok": True,
            "success": True,
            "verified": True,
            "error": "",
            "details": {},
        },
    )

    worker_main(req, _ListQueue(), _ImmediateGate())

    assert sys.stdout is not None
    assert sys.stderr is not None
    assert messages and messages[-1]["kind"] == "result" and messages[-1]["ok"] is True


def test_queue_execution_callback_matches_rascmdr_call_signatures() -> None:
    """Regression: RasCmdr.py invokes 2-arg on_verify_result, list cmd, and on_exec_launched."""
    sent: list[dict[str, Any]] = []
    cb = _QueueExecutionCallback(sent.append)

    cb.on_prep_start("01")
    cb.on_prep_complete("01")
    cb.on_exec_start("01", ["C:\\HEC-RAS\\Ras.exe", "-c", "Demo.prj", "Demo.p01"])
    cb.on_exec_launched("01", {"pid": 9876})
    cb.on_exec_message("01", "Starting Unsteady Flow Computations")
    cb.on_exec_complete("01", True, 4.2)
    # 2-arg calls matching RasCmdr.py lines 5437, 5465, 5505, 5517, 5550, 5667
    cb.on_verify_result("01", True)
    cb.on_verify_result("01", False)
    # Optional 3-arg call still supported
    cb.on_verify_result("01", True, "Complete Process confirmed")

    verify_msgs = [m for m in sent if m["kind"] == "verify"]
    assert verify_msgs == [
        {"kind": "verify", "verified": True, "message": "verified"},
        {"kind": "verify", "verified": False, "message": "failed verification"},
        {"kind": "verify", "verified": True, "message": "Complete Process confirmed"},
    ]
    log_texts = [m["text"] for m in sent if m["kind"] == "log"]
    assert any("C:\\HEC-RAS\\Ras.exe -c Demo.prj Demo.p01" in t for t in log_texts)
    assert any("PID 9876" in t for t in log_texts)


def test_queue_execution_callback_filters_numeric_and_iteration_flood() -> None:
    """High-volume numeric/hydraulic rows must not flood IPC while all signals pass through."""
    sent: list[dict[str, Any]] = []
    cb = _QueueExecutionCallback(sent.append)

    chunk = "\n".join(
        [
            "Starting Geometry Preprocessor",
            "Computing 2D Hydraulic Property Tables ... 50%",
            "Starting Unsteady Flow Computations",
            *[f"  {i:5d}  15370.43   945.21   0.0001   2345.67" for i in range(1000)],
            "*** Start of New Time Step ***",
            "Solving for Time Window",
            "10 White 15370.43 945.21 2D Interior Area 0.001",
            "01JAN2024 12:00:00",
            "!WARNING, USED COMPUTED CHANGES IN FLOW AND STAGE AT MINIMUM ERROR.",
            "ERROR: Solution diverged at cell 9",
            "Complete Process",
        ]
    )
    cb.on_exec_message("01", chunk)

    bco_texts = [m["text"] for m in sent if m["kind"] == "bco_msg"]
    assert bco_texts == [
        "Starting Geometry Preprocessor",
        "Computing 2D Hydraulic Property Tables ... 50%",
        "Starting Unsteady Flow Computations",
        "01JAN2024 12:00:00",
        "!WARNING, USED COMPUTED CHANGES IN FLOW AND STAGE AT MINIMUM ERROR.",
        "ERROR: Solution diverged at cell 9",
        "Complete Process",
    ]


def test_sanitize_frozen_dll_search_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Non-frozen process: strict no-op.
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert _sanitize_frozen_dll_search_path() is False

    if sys.platform != "win32":
        return

    meipass_dir = tmp_path / "meipass"
    meipass_dir.mkdir()
    call_log: list[tuple[str, Any]] = []

    class _FakeSetDllFn:
        argtypes: list[Any] = []
        restype: Any = None

        def __call__(self, arg: Any) -> int:
            call_log.append(("SetDllDirectoryW", arg))
            return 1

    class _FakeKernel32:
        SetDllDirectoryW = _FakeSetDllFn()

    import ras_parallel_runner.engine._worker_proc as worker_proc_mod

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass_dir), raising=False)
    monkeypatch.setattr(
        worker_proc_mod.os,
        "add_dll_directory",
        lambda path: call_log.append(("add_dll_directory", path)) or object(),
    )
    monkeypatch.setattr(
        worker_proc_mod.ctypes,
        "WinDLL",
        lambda name, use_last_error=True: _FakeKernel32(),
    )
    monkeypatch.setattr(
        worker_proc_mod.importlib,
        "import_module",
        lambda name: call_log.append(("preload", name)) or object(),
    )

    assert _sanitize_frozen_dll_search_path() is True
    assert call_log == [
        ("preload", "numpy"),
        ("preload", "h5py"),
        ("preload", "psutil"),
        ("add_dll_directory", str(meipass_dir)),
        ("SetDllDirectoryW", None),
    ]


# ---------------------------------------------------------------------------
# 2. Windows Job Object process-tree isolation test
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object test")
def test_windows_job_object_terminates_owned_tree_only(tmp_path: Path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    child_script = (
        "import pathlib, subprocess, sys, time\n"
        "if sys.stdin.readline().strip() != 'start': sys.exit(1)\n"
        "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(gc.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )

    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        with WindowsJobObject() as job:
            assert job.is_active is True
            child = subprocess.Popen(
                [sys.executable, "-c", child_script],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            assert job.assign_pid(child.pid) is True
            assert job.has_assigned_process is True
            assert child.stdin is not None
            child.stdin.write(b"start\n")
            child.stdin.close()

            assert _wait_until(pid_file.is_file, timeout=5.0)
            grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
            assert _pid_is_alive(child.pid)
            assert _pid_is_alive(grandchild_pid)

            assert job.terminate(exit_code=1) is True
            child.wait(timeout=5.0)

            assert _wait_until(lambda: not _pid_is_alive(grandchild_pid), timeout=5.0)
            assert not _pid_is_alive(child.pid)
            # Unrelated process outside the Job Object must remain untouched.
            assert _pid_is_alive(unrelated.pid)
    finally:
        if unrelated.poll() is None:
            unrelated.kill()
            unrelated.wait(timeout=5.0)


# ---------------------------------------------------------------------------
# 3. PlanRunner end-to-end tests with real spawned worker processes
# ---------------------------------------------------------------------------


def test_plan_runner_unsteady_success_events_and_source_protection(tmp_path: Path) -> None:
    # Create separate source model directory to prove plan.plan_file is never touched.
    source_dir = tmp_path / "source_model"
    source_dir.mkdir()
    source_plan = source_dir / "Demo.p01"
    original_content = "Plan Title=Source Plan\nWrite Detailed= 0\n"
    source_plan.write_text(original_content, encoding="utf-8")
    original_mtime_ns = source_plan.stat().st_mtime_ns

    staged_prj, _, fake_exe = _make_staged_project(tmp_path / "staged_w1", plan_number="01")
    config = _make_config(staged_prj, fake_exe, plan_number="01")
    plan = PlanDescriptor(plan_number="01", is_steady=False, plan_file=source_plan)

    events: list[object] = []
    cancel = threading.Event()
    runner = PlanRunner(
        poll_interval_seconds=0.05,
        bco_poll_interval_seconds=0.08,
        worker_target=_fake_worker_unsteady_success,
    )

    ret = runner.run(config, plan, staged_prj, worker_id=1, emit=events.append, cancel=cancel)
    assert ret is None

    # Only allowed event types emitted.
    assert events
    assert all(isinstance(ev, _ALLOWED_EVENT_TYPES) for ev in events)

    progress_events = [ev for ev in events if isinstance(ev, PlanProgressEvent)]
    worker_events = [ev for ev in events if isinstance(ev, WorkerStatusEvent)]
    log_events = [ev for ev in events if isinstance(ev, LogEvent)]

    assert progress_events
    assert worker_events
    assert log_events

    stages = [ev.stage for ev in progress_events]
    assert stages[:5] == [
        "Preparing",
        "Starting HEC-RAS",
        "Running HEC-RAS",
        "Geometry Preprocessor",
        "Unsteady Flow Simulation",
    ]
    assert all(ev.percent is None and ev.eta_seconds is None for ev in progress_events[:4])
    assert progress_events[4].sim_time == "01JAN2024 00:00:00"
    assert progress_events[4].percent == 0.0
    assert progress_events[-1].stage == "Completed"
    assert progress_events[-1].percent == 100.0
    assert any(
        ev.stage == "Unsteady Flow Simulation" and ev.percent == 50.0 for ev in progress_events
    )
    post = next(ev for ev in progress_events if ev.stage == "Post-Processor")
    assert post.percent is None and post.eta_seconds is None

    # Source plan file remained completely untouched.
    assert source_plan.read_text(encoding="utf-8") == original_content
    assert source_plan.stat().st_mtime_ns == original_mtime_ns


def test_plan_runner_steady_success_emits_indeterminate_progress(tmp_path: Path) -> None:
    staged_prj, _, fake_exe = _make_staged_project(
        tmp_path / "staged_steady", plan_number="02", sim_date=",,,"
    )
    config = _make_config(staged_prj, fake_exe, plan_number="02")
    plan = PlanDescriptor(plan_number="02", is_steady=True)

    events: list[object] = []
    runner = PlanRunner(
        poll_interval_seconds=0.05,
        bco_poll_interval_seconds=0.05,
        worker_target=_fake_worker_steady_success,
    )

    assert runner.run(config, plan, staged_prj, 2, events.append, threading.Event()) is None
    progress_events = [ev for ev in events if isinstance(ev, PlanProgressEvent)]
    assert progress_events
    assert all(ev.percent is None and ev.eta_seconds is None for ev in progress_events)
    assert progress_events[-1].stage == "Completed"


@pytest.mark.parametrize(
    ("worker_fn", "expected_match"),
    [
        (_fake_worker_unverified_result, "completion verification"),
        (_fake_worker_known_failure, "Solution diverged at cell 42"),
        (_fake_worker_raises_exception, "Simulated ras-commander failure"),
        (_fake_worker_hard_crash, "exit code 42"),
    ],
)
def test_plan_runner_raises_runtime_error_on_failure_modes(
    tmp_path: Path,
    worker_fn: Any,
    expected_match: str,
) -> None:
    staged_prj, _, fake_exe = _make_staged_project(tmp_path / "staged_fail")
    config = _make_config(staged_prj, fake_exe)
    plan = PlanDescriptor(plan_number="01", is_steady=False)

    events: list[object] = []
    runner = PlanRunner(
        poll_interval_seconds=0.05,
        bco_poll_interval_seconds=0.05,
        worker_target=worker_fn,
    )

    with pytest.raises(RuntimeError, match=expected_match):
        runner.run(config, plan, staged_prj, 1, events.append, threading.Event())

    assert all(isinstance(ev, _ALLOWED_EVENT_TYPES) for ev in events)
    assert any(isinstance(ev, LogEvent) and ev.level == "ERROR" for ev in events)


def test_plan_runner_pre_cancelled_does_not_spawn(tmp_path: Path) -> None:
    staged_prj, _, fake_exe = _make_staged_project(tmp_path / "staged_cancel")
    config = _make_config(staged_prj, fake_exe)
    plan = PlanDescriptor(plan_number="01", is_steady=False)

    cancel = threading.Event()
    cancel.set()
    events: list[object] = []

    runner = PlanRunner(worker_target=_fake_worker_hard_crash)
    with pytest.raises(RuntimeError, match="cancelled before launch"):
        runner.run(config, plan, staged_prj, 1, events.append, cancel)

    assert all(isinstance(ev, _ALLOWED_EVENT_TYPES) for ev in events)


def test_plan_runner_cancels_only_owned_process_tree(tmp_path: Path) -> None:
    """Cancelling worker 1 terminates worker 1 + its grandchild without affecting worker 2."""
    staged1, _, exe1 = _make_staged_project(tmp_path / "w1", plan_number="01")
    staged2, _, exe2 = _make_staged_project(tmp_path / "w2", plan_number="02")
    cfg1 = _make_config(staged1, exe1, plan_number="01")
    cfg2 = _make_config(staged2, exe2, plan_number="02")
    plan1 = PlanDescriptor(plan_number="01", is_steady=False)
    plan2 = PlanDescriptor(plan_number="02", is_steady=False)

    cancel1 = threading.Event()
    cancel2 = threading.Event()
    events1: list[object] = []
    events2: list[object] = []

    runner1 = PlanRunner(
        poll_interval_seconds=0.05,
        bco_poll_interval_seconds=0.1,
        worker_target=_fake_worker_spawns_grandchild_and_sleeps,
    )
    runner2 = PlanRunner(
        poll_interval_seconds=0.05,
        bco_poll_interval_seconds=0.08,
        worker_target=_fake_worker_unsteady_success,
    )

    pid_file = staged1.parent / "pids.txt"

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut1 = pool.submit(runner1.run, cfg1, plan1, staged1, 1, events1.append, cancel1)
        assert _wait_until(pid_file.is_file, timeout=10.0)
        child_pid, grandchild_pid = (
            int(part) for part in pid_file.read_text(encoding="utf-8").strip().split(",")
        )
        assert _pid_is_alive(child_pid)
        assert _pid_is_alive(grandchild_pid)

        # Start worker 2 concurrently and cancel ONLY worker 1.
        fut2 = pool.submit(runner2.run, cfg2, plan2, staged2, 2, events2.append, cancel2)
        cancel1.set()

        with pytest.raises(RuntimeError, match="cancelled"):
            fut1.result(timeout=10.0)

        # Worker 2 completes normally, completely unaffected by worker 1's cancellation.
        assert fut2.result(timeout=15.0) is None

    # Both worker 1 and its grandchild must be dead.
    assert _wait_until(lambda: not _pid_is_alive(child_pid), timeout=5.0)
    assert _wait_until(lambda: not _pid_is_alive(grandchild_pid), timeout=5.0)


@pytest.mark.parametrize("number", ["01", "02"])
def test_plan_runner_reaps_descendants_after_worker_exit(tmp_path: Path, number: str) -> None:
    """A solver left by a returning or crashing worker cannot keep writing output."""
    staged, _, exe = _make_staged_project(tmp_path / "exit", plan_number=number)
    cfg = _make_config(staged, exe, plan_number=number)
    runner = PlanRunner(worker_target=_fake_worker_leaves_child)
    args = (cfg, PlanDescriptor(number), staged, 1, lambda _: None, threading.Event())
    if number == "02":
        with pytest.raises(RuntimeError, match="exit code 42"):
            runner.run(*args)
    else:
        runner.run(*args)
    child_pid = int((staged.parent / "solver.pid").read_text(encoding="ascii"))
    assert _wait_until(lambda: not _pid_is_alive(child_pid))


def test_plan_runner_enforces_max_runtime_timeout(tmp_path: Path) -> None:
    staged_prj, _, fake_exe = _make_staged_project(tmp_path / "w_timeout")
    config = _make_config(staged_prj, fake_exe, max_runtime_seconds=0.6)
    plan = PlanDescriptor(plan_number="01", is_steady=False)

    events: list[object] = []
    runner = PlanRunner(
        poll_interval_seconds=0.05,
        bco_poll_interval_seconds=0.2,
        worker_target=_fake_worker_spawns_grandchild_and_sleeps,
    )

    with pytest.raises(RuntimeError, match="timed out"):
        runner.run(config, plan, staged_prj, 1, events.append, threading.Event())

    pid_file = staged_prj.parent / "pids.txt"
    if pid_file.is_file():
        child_pid, grandchild_pid = (
            int(part) for part in pid_file.read_text(encoding="utf-8").strip().split(",")
        )
        assert _wait_until(lambda: not _pid_is_alive(child_pid), timeout=5.0)
        assert _wait_until(lambda: not _pid_is_alive(grandchild_pid), timeout=5.0)


def test_verified_success_received_after_deadline_is_not_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged, _, exe = _make_staged_project(tmp_path / "late")
    cfg = _make_config(staged, exe, max_runtime_seconds=1.0)
    marker = staged.parent / "gate_opened.marker"

    class Clock:
        @staticmethod
        def monotonic() -> float:
            return 2.0 if marker.exists() else 0.0

    monkeypatch.setattr(runner_module, "time", Clock)
    runner = PlanRunner(worker_target=_fake_worker_writes_marker_after_gate)
    with pytest.raises(RuntimeError, match="timed out"):
        runner.run(cfg, PlanDescriptor("01"), staged, 1, lambda _: None, threading.Event())


def test_plan_runner_concurrent_threads_stateless(tmp_path: Path) -> None:
    """Multiple scheduler threads can invoke PlanRunner.run concurrently."""
    staged1, _, exe1 = _make_staged_project(tmp_path / "c1", plan_number="01")
    staged2, _, exe2 = _make_staged_project(tmp_path / "c2", plan_number="02")
    cfg1 = _make_config(staged1, exe1, plan_number="01")
    cfg2 = _make_config(staged2, exe2, plan_number="02")
    plan1 = PlanDescriptor(plan_number="01", is_steady=False)
    plan2 = PlanDescriptor(plan_number="02", is_steady=True)

    events1: list[object] = []
    events2: list[object] = []

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(
            PlanRunner(
                poll_interval_seconds=0.05,
                bco_poll_interval_seconds=0.08,
                worker_target=_fake_worker_unsteady_success,
            ).run,
            cfg1,
            plan1,
            staged1,
            1,
            events1.append,
            threading.Event(),
        )
        f2 = pool.submit(
            PlanRunner(
                poll_interval_seconds=0.05,
                bco_poll_interval_seconds=0.08,
                worker_target=_fake_worker_steady_success,
            ).run,
            cfg2,
            plan2,
            staged2,
            2,
            events2.append,
            threading.Event(),
        )
        assert f1.result(timeout=15.0) is None
        assert f2.result(timeout=15.0) is None

    assert all(
        getattr(ev, "worker_id", 1) == 1 and getattr(ev, "plan_number", "01") == "01"
        for ev in events1
    )
    assert all(
        getattr(ev, "worker_id", 2) == 2 and getattr(ev, "plan_number", "02") == "02"
        for ev in events2
    )


def test_plan_runner_rejects_staged_prj_same_as_source(tmp_path: Path) -> None:
    """Direct API protection: refuse to execute on source project or source plan directory."""
    source_prj, source_plan, fake_exe = _make_staged_project(tmp_path / "source_model")
    other_prj_in_source = source_prj.parent / "Alias.prj"
    other_prj_in_source.write_text("Proj Title=Alias\n", encoding="utf-8")

    plan = PlanDescriptor(plan_number="01", is_steady=False, plan_file=source_plan)
    runner = PlanRunner(worker_target=_fake_worker_hard_crash)

    # 1. Exact same file as config.project_prj
    cfg_same = _make_config(source_prj, fake_exe, source_prj=source_prj)
    with pytest.raises(RuntimeError, match="Refusing to run plan p01 directly on source project"):
        runner.run(cfg_same, plan, source_prj, 1, lambda _e: None, threading.Event())

    # 2. Different .prj filename inside config.project_prj's directory
    with pytest.raises(RuntimeError, match="Refusing to run plan p01 directly on source project"):
        runner.run(cfg_same, plan, other_prj_in_source, 1, lambda _e: None, threading.Event())

    # 3. Distinct config.project_prj, but staged_prj is in plan.plan_file's source directory
    unrelated_src_prj, _, _ = _make_staged_project(tmp_path / "other_source")
    cfg_other = _make_config(source_prj, fake_exe, source_prj=unrelated_src_prj)
    with pytest.raises(RuntimeError, match="Refusing to run plan p01 in source plan directory"):
        runner.run(cfg_other, plan, source_prj, 1, lambda _e: None, threading.Event())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object fail-closed test")
def test_plan_runner_fails_closed_when_job_assign_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """If assign_pid fails on Windows, abort before opening start_gate so worker never launches."""
    staged_prj, _, fake_exe = _make_staged_project(tmp_path / "w_failclosed")
    config = _make_config(staged_prj, fake_exe)
    plan = PlanDescriptor(plan_number="01", is_steady=False)

    monkeypatch.setattr(WindowsJobObject, "assign_pid", lambda self, pid: False)

    events: list[object] = []
    runner = PlanRunner(
        poll_interval_seconds=0.05,
        worker_target=_fake_worker_writes_marker_after_gate,
    )

    with pytest.raises(RuntimeError, match="Failed to assign worker 1 .* Windows Job Object"):
        runner.run(config, plan, staged_prj, 1, events.append, threading.Event())

    assert not (staged_prj.parent / "gate_opened.marker").exists()
    assert any(isinstance(ev, LogEvent) and ev.level == "ERROR" for ev in events)


def test_plan_runner_does_not_open_start_gate_when_cancelled_during_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cancel after process creation, before the parent releases the launch gate."""
    staged_prj, _, fake_exe = _make_staged_project(tmp_path / "w_cancel_gate")
    config = _make_config(staged_prj, fake_exe)
    plan = PlanDescriptor(plan_number="01", is_steady=False)

    cancel = threading.Event()
    orig_assign = WindowsJobObject.assign_pid

    def assign_then_cancel(self: WindowsJobObject, pid: int) -> bool:
        ok = orig_assign(self, pid)
        cancel.set()
        return ok

    if sys.platform == "win32":
        monkeypatch.setattr(WindowsJobObject, "assign_pid", assign_then_cancel)
    else:
        process = multiprocessing.get_context("spawn").Process
        original_start = process.start

        def start_then_cancel(self: Any) -> None:
            original_start(self)
            cancel.set()

        monkeypatch.setattr(process, "start", start_then_cancel)

    runner = PlanRunner(
        poll_interval_seconds=0.05,
        worker_target=_fake_worker_writes_marker_after_gate,
    )
    with pytest.raises(RuntimeError, match="cancelled before launch"):
        runner.run(config, plan, staged_prj, 1, lambda _e: None, cancel)

    assert not (staged_prj.parent / "gate_opened.marker").exists()


def test_plan_runner_rejects_nonzero_exit_even_after_ok_result(tmp_path: Path) -> None:
    staged_prj, _, fake_exe = _make_staged_project(tmp_path / "w_nonzero")
    config = _make_config(staged_prj, fake_exe)
    plan = PlanDescriptor(plan_number="01", is_steady=False)

    events: list[object] = []
    runner = PlanRunner(
        poll_interval_seconds=0.05,
        worker_target=_fake_worker_ok_then_nonzero_exit,
    )
    with pytest.raises(RuntimeError, match="unexpected nonzero exit code 7"):
        runner.run(config, plan, staged_prj, 1, events.append, threading.Event())

    assert any(isinstance(ev, LogEvent) and ev.level == "ERROR" for ev in events)


def test_plan_runner_bounds_hung_teardown_after_terminal_result(tmp_path: Path) -> None:
    """A worker that hangs after sending terminal result must not wait for max_runtime_seconds."""
    # Case 1: ok=True then hang -> killed after teardown_grace_seconds, raises RuntimeError.
    staged1, _, exe1 = _make_staged_project(tmp_path / "w_hang_ok")
    cfg1 = _make_config(staged1, exe1, max_runtime_seconds=30.0)
    plan1 = PlanDescriptor(plan_number="01", is_steady=False)

    runner1 = PlanRunner(
        poll_interval_seconds=0.05,
        teardown_grace_seconds=0.3,
        worker_target=_fake_worker_ok_then_hang,
    )
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="hung during teardown"):
        runner1.run(cfg1, plan1, staged1, 1, lambda _e: None, threading.Event())
    elapsed = time.monotonic() - t0
    assert elapsed < 10.0  # Did NOT wait for max_runtime_seconds=30.0

    pid_file = staged1.parent / "hang_pids.txt"
    if pid_file.is_file():
        child_pid, grandchild_pid = (
            int(p) for p in pid_file.read_text(encoding="utf-8").strip().split(",")
        )
        assert _wait_until(lambda: not _pid_is_alive(child_pid), timeout=5.0)
        assert _wait_until(lambda: not _pid_is_alive(grandchild_pid), timeout=5.0)

    # Case 2: exception then hang (with no max_runtime_seconds) -> raises worker error promptly.
    staged2, _, exe2 = _make_staged_project(tmp_path / "w_hang_exc")
    cfg2 = _make_config(staged2, exe2, max_runtime_seconds=None)
    runner2 = PlanRunner(
        poll_interval_seconds=0.05,
        teardown_grace_seconds=0.3,
        worker_target=_fake_worker_exception_then_hang,
    )
    t1 = time.monotonic()
    with pytest.raises(RuntimeError, match="Solver crashed before hang"):
        runner2.run(cfg2, plan1, staged2, 2, lambda _e: None, threading.Event())
    assert (time.monotonic() - t1) < 10.0


def test_plan_runner_bounded_bco_polling_handles_large_numeric_bco(tmp_path: Path) -> None:
    """Bounded per-tick BCO polling preserves timestamps, warnings, and final flush."""
    with pytest.raises(ValueError, match="bco_poll_max_bytes"):
        PlanRunner(bco_poll_max_bytes=0)

    staged_prj, _, fake_exe = _make_staged_project(tmp_path / "w_large_bco", plan_number="01")
    config = _make_config(staged_prj, fake_exe, plan_number="01")
    plan = PlanDescriptor(plan_number="01", is_steady=False)

    events: list[object] = []
    runner = PlanRunner(
        poll_interval_seconds=0.04,
        bco_poll_interval_seconds=0.05,
        bco_poll_max_bytes=2048,  # Forces many bounded chunks + catchup + final flush
        worker_target=_fake_worker_large_numeric_bco,
    )

    assert runner.run(config, plan, staged_prj, 1, events.append, threading.Event()) is None

    progress_events = [ev for ev in events if isinstance(ev, PlanProgressEvent)]
    log_events = [ev for ev in events if isinstance(ev, LogEvent)]

    assert progress_events[-1].stage == "Completed"
    assert progress_events[-1].percent == 100.0
    assert progress_events[-1].sim_time == "01JAN2024 18:00:00"
    assert any(ev.sim_time == "01JAN2024 06:00:00" for ev in progress_events)

    warning_logs = [ev.text for ev in log_events if ev.level == "WARNING"]
    assert any("MINIMUM ERROR" in text for text in warning_logs)
    # Numeric table rows and routine hydraulic rows must never leak into logs.
    assert not any("15370.43" in ev.text for ev in log_events)
    assert not any("2D Interior Area" in ev.text for ev in log_events)


@pytest.mark.parametrize("preflight", [False, True])
def test_plan_runner_affinity_is_inherited_by_solver(tmp_path: Path, preflight: bool) -> None:
    try:
        masks = hardware.disjoint_affinity_masks(1, 1)
    except ValueError as exc:
        pytest.skip(str(exc))
    staged, _, exe = _make_staged_project(tmp_path / "pinned")
    config = replace(
        _make_config(staged, exe, num_cores=1, affinity_mode=AffinityMode.DISJOINT_PINNED),
        max_workers=1,
        affinity_masks=masks if preflight else (),
    )
    runner = PlanRunner(worker_target=_fake_worker_checks_solver_affinity)
    plan = PlanDescriptor(plan_number="01", is_steady=False)
    runner.run(config, plan, staged, 1, lambda _: None, threading.Event())
    assert (staged.parent / "inherited_affinity.txt").read_text() == str(list(masks[0]))


@pytest.mark.parametrize(
    ("worker_id", "masks", "match"),
    [
        (0, ((3,), (8,)), "worker slot 0"),
        (1, ((3,),), "one mask per configured worker slot"),
        (1, ((3,), (4,)), "overlap on a physical core"),
    ],
)
def test_plan_runner_rejects_invalid_masks_before_spawn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    worker_id: int,
    masks: tuple[tuple[int, ...], ...],
    match: str,
) -> None:
    staged, _, exe = _make_staged_project(tmp_path / "pinned")
    config = replace(
        _make_config(staged, exe, num_cores=1, affinity_mode=AffinityMode.DISJOINT_PINNED),
        affinity_masks=masks,
    )
    monkeypatch.setattr(hardware, "_available_physical_cpus", lambda: {3: (0, 1), 4: (0, 1)})

    def unexpected_spawn(_method: str) -> None:
        pytest.fail("Invalid masks must be rejected before spawning a worker")

    monkeypatch.setattr(runner_module.multiprocessing, "get_context", unexpected_spawn)
    plan = PlanDescriptor(plan_number="01", is_steady=False)
    with pytest.raises(ValueError, match=match):
        PlanRunner().run(config, plan, staged, worker_id, lambda _: None, threading.Event())


@pytest.mark.parametrize("setter_denied", [False, True])
def test_plan_runner_affinity_failure_leaves_start_gate_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, setter_denied: bool
) -> None:
    staged, _, exe = _make_staged_project(tmp_path / "pinned")
    config = replace(
        _make_config(staged, exe, num_cores=1, affinity_mode=AffinityMode.DISJOINT_PINNED),
        affinity_masks=((3,), (7,)),
    )
    monkeypatch.setattr(hardware, "_available_physical_cpus", lambda: {3: (0, 0), 7: (1, 0)})
    attempted_pids: list[int] = []

    def fake_process(pid: int) -> Any:
        attempted_pids.append(pid)

        def cpu_affinity(cpus: list[int] | None = None) -> list[int]:
            if cpus is not None:
                assert cpus == [7]  # Slot IDs are one-based.
                if setter_denied:
                    raise psutil.AccessDenied(pid)
            return [3, 7]  # Simulate a successful setter whose readback did not match.

        return SimpleNamespace(cpu_affinity=cpu_affinity)

    runner = PlanRunner(worker_target=_fake_worker_writes_marker_after_gate)
    plan = PlanDescriptor(plan_number="01", is_steady=False)
    detail = "AccessDenied" if setter_denied else "the OS applied"
    with monkeypatch.context() as patch:
        patch.setattr(runner_module.psutil, "Process", fake_process)
        with pytest.raises(RuntimeError, match=f"aborted before launch: .*{detail}"):
            runner.run(config, plan, staged, 2, lambda _: None, threading.Event())
    assert len(attempted_pids) == 1
    assert not (staged.parent / "gate_opened.marker").exists()
    assert not _pid_is_alive(attempted_pids[0])


def test_plan_runner_throttles_progress_bursts_and_flushes_latest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    staged, _, exe = _make_staged_project(tmp_path / "throttled")
    runner = PlanRunner(worker_target=_fake_worker_bursts_progress)
    plan = PlanDescriptor(plan_number="01", is_steady=False)
    events: list[object] = []
    now = 0.0
    monkeypatch.setattr(runner_module, "time", SimpleNamespace(monotonic=lambda: now))

    def emit(event: object) -> None:
        nonlocal now
        events.append(event)
        if isinstance(event, LogEvent) and event.text == "Advance progress clock":
            now = 0.5
        if isinstance(event, PlanProgressEvent) and event.percent == 40.0:
            (staged.parent / "progress_released.marker").touch()

    runner.run(_make_config(staged, exe), plan, staged, 1, emit, threading.Event())
    assert [(ev.stage, ev.percent) for ev in events if isinstance(ev, PlanProgressEvent)] == [
        ("Preparing", None),
        ("Unsteady Flow Simulation", 0.0),
        ("Unsteady Flow Simulation", 10.0),
        ("Unsteady Flow Simulation", 40.0),
        ("Post-Processor", None),
        ("Post-Processor", 60.0),
        ("Post-Processor", 68.3),
        ("Completed", 100.0),
    ]
    assert any(
        isinstance(ev, LogEvent) and ev.text == "WARNING: keep notable diagnostics" for ev in events
    )


def test_format_worker_status_rounds_percent() -> None:
    snap = SimpleNamespace(stage="Unsteady Flow Simulation", percent=45.6)
    assert runner_module._format_worker_status("p01", snap) == (
        "p01: Unsteady Flow Simulation (46%)"
    )
    snap_other = SimpleNamespace(stage="Geometry Preprocessor", percent=50.0)
    assert runner_module._format_worker_status("p01", snap_other) == "p01: Geometry Preprocessor"
