"""Unit tests for worker-local scoped Windows solver progress sampling."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from ras_parallel_runner.engine import _worker_proc as worker_proc
from ras_parallel_runner.engine._worker_proc import (
    WorkerRequest,
    _extract_trusted_launch_identity,
    _load_windows_progress_reader,
    _QueueExecutionCallback,
    execute_ras_plan,
)


def _wait_until(predicate: Any, timeout: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


def test_trusted_launch_samples_deduped_bco_msg_and_stops_at_verifying() -> None:
    """Trusted launcher identity emits Running HEC-RAS, dedupes samples, and stops cleanly."""
    sent: list[dict[str, Any]] = []
    calls: list[tuple[int, float]] = []
    samples = iter(
        [
            None,
            "Geometry Preprocessor",
            "Geometry Preprocessor",
            "Unsteady Flow Simulation 11FEB2099 02:57:00 90.4%",
            "Unsteady Flow Simulation 11FEB2099 02:57:00 90.4%",
        ]
    )
    done_samples = threading.Event()

    def fake_reader(pid: int, create_time: float) -> str | None:
        calls.append((pid, create_time))
        try:
            return next(samples)
        except StopIteration:
            done_samples.set()
            return "Unsteady Flow Simulation 11FEB2099 02:57:00 90.4%"

    cb = _QueueExecutionCallback(
        sent.append,
        progress_reader=fake_reader,
        poll_interval_seconds=0.01,
    )
    cb.on_exec_start("01", ["Ras.exe", "-c"])
    cb.on_exec_launched(
        "01",
        {"launcher_pid": 4321, "launcher_create_time": 1700000000.25},
    )
    sampler_thread = cb._sampler_thread
    assert sampler_thread is not None

    assert _wait_until(done_samples.is_set)
    cb.on_exec_complete("01", True, 5.0)
    assert not sampler_thread.is_alive()

    stages = [m["stage"] for m in sent if m["kind"] == "stage"]
    assert stages == ["Starting HEC-RAS", "Running HEC-RAS", "Verifying"]

    bco_msgs = [m["text"] for m in sent if m["kind"] == "bco_msg"]
    assert bco_msgs == [
        "Geometry Preprocessor",
        "Unsteady Flow Simulation 11FEB2099 02:57:00 90.4%",
    ]
    assert calls and all(c == (4321, 1700000000.25) for c in calls)

    verifying_idx = next(
        i for i, m in enumerate(sent) if m["kind"] == "stage" and m["stage"] == "Verifying"
    )
    assert not any(m["kind"] == "bco_msg" for m in sent[verifying_idx + 1 :])


@pytest.mark.parametrize(
    "launch_details",
    [
        None,
        {},
        {"pid": 9876},
        {"launcher_pid": 9876},
        {"launcher_create_time": 1700000000.0},
        {"launcher_pid": True, "launcher_create_time": 1700000000.0},
        {"launcher_pid": 0, "launcher_create_time": 1700000000.0},
        {"launcher_pid": 9876, "launcher_create_time": float("nan")},
        {"launcher_pid": 9876, "launcher_create_time": -1.0},
    ],
)
def test_untrusted_or_pid_only_callbacks_never_start_sampler(
    launch_details: dict[str, Any] | None,
) -> None:
    """Fake pid-only or malformed launch_details must not trigger scoped sampling."""
    assert _extract_trusted_launch_identity(launch_details) is None

    sent: list[dict[str, Any]] = []
    called = False

    def fake_reader(pid: int, create_time: float) -> str | None:
        nonlocal called
        called = True
        return "Geometry Preprocessor"

    cb = _QueueExecutionCallback(
        sent.append,
        progress_reader=fake_reader,
        poll_interval_seconds=0.01,
    )
    cb.on_exec_launched("01", launch_details)
    assert cb._sampler_thread is None
    assert not called
    cb.close()


def test_launch_does_not_regress_after_progress_or_verifying() -> None:
    """Running HEC-RAS stage must not regress richer messages or run after Verifying."""
    sent: list[dict[str, Any]] = []
    cb = _QueueExecutionCallback(sent.append, progress_reader=None)

    cb.on_exec_message("01", "Starting Geometry Preprocessor")
    cb.on_exec_launched(
        "01",
        {"launcher_pid": 1234, "launcher_create_time": 1700000001.0},
    )
    assert [m["stage"] for m in sent if m["kind"] == "stage"] == []

    cb.on_exec_complete("01", True, 1.0)
    called = False

    def late_reader(pid: int, create_time: float) -> str | None:
        nonlocal called
        called = True
        return "Unsteady Flow Simulation 11FEB2099 02:57:00 90.4%"

    cb._progress_reader = late_reader
    cb.on_exec_launched(
        "01",
        {"launcher_pid": 1234, "launcher_create_time": 1700000001.0},
    )
    assert cb._sampler_thread is None
    assert not called
    assert [m["stage"] for m in sent if m["kind"] == "stage"] == ["Verifying"]


def test_reader_errors_and_non_windows_are_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reader failures and non-Windows hosts must degrade gracefully."""
    sent: list[dict[str, Any]] = []
    attempts = threading.Event()
    count = 0

    def failing_reader(pid: int, create_time: float) -> str | None:
        nonlocal count
        count += 1
        if count >= 2:
            attempts.set()
        raise RuntimeError("win32 failure")

    cb = _QueueExecutionCallback(
        sent.append,
        progress_reader=failing_reader,
        poll_interval_seconds=0.01,
    )
    cb.on_exec_launched(
        "01",
        {"launcher_pid": 5555, "launcher_create_time": 1700000002.0},
    )
    assert _wait_until(attempts.is_set)
    cb.on_exec_complete("01", True, 1.0)
    assert [m["stage"] for m in sent if m["kind"] == "stage"] == [
        "Running HEC-RAS",
        "Verifying",
    ]

    monkeypatch.setattr(sys, "platform", "linux")
    assert _load_windows_progress_reader() is None


def test_blocked_reader_close_is_non_blocking_and_suppresses_late_sample() -> None:
    """A stuck reader must not block close() and must not emit once unblocked."""
    sent: list[dict[str, Any]] = []
    entered = threading.Event()
    release = threading.Event()

    def blocked_reader(pid: int, create_time: float) -> str | None:
        entered.set()
        release.wait(timeout=2.0)
        return "Unsteady Flow Simulation 11FEB2099 02:57:00 95.0%"

    cb = _QueueExecutionCallback(
        sent.append,
        progress_reader=blocked_reader,
        poll_interval_seconds=0.01,
    )
    cb.on_exec_launched(
        "01",
        {"launcher_pid": 7777, "launcher_create_time": 1700000003.0},
    )
    sampler_thread = cb._sampler_thread
    assert sampler_thread is not None
    assert _wait_until(entered.is_set)

    t0 = time.monotonic()
    cb.on_exec_complete("01", False, 2.0)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5

    release.set()
    sampler_thread.join(timeout=1.0)
    assert not sampler_thread.is_alive()
    assert not any(m["kind"] == "bco_msg" for m in sent)


def test_execute_ras_plan_closes_sampler_on_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """execute_ras_plan finally block must stop the sampler if compute_plan raises."""
    staged_prj = tmp_path / "Demo.prj"
    staged_prj.write_text("Proj Title=Demo\n", encoding="utf-8")
    fake_exe = tmp_path / "Ras.exe"
    fake_exe.write_bytes(b"MZ")

    sampled = threading.Event()
    captured_threads: list[threading.Thread] = []

    def fake_reader(pid: int, create_time: float) -> str | None:
        sampled.set()
        return "Geometry Preprocessor"

    monkeypatch.setattr(worker_proc, "_load_windows_progress_reader", lambda: fake_reader)
    monkeypatch.setattr(worker_proc, "_WINDOWS_PROGRESS_POLL_INTERVAL_SECONDS", 0.01)

    class _FakeRasPrj:
        def __init__(self) -> None:
            self.ras_exe_path = str(fake_exe)

    def fake_init(project_path: Path, **kwargs: Any) -> _FakeRasPrj:
        return kwargs["ras_object"]

    def failing_compute(**kwargs: Any) -> Any:
        cb = kwargs["stream_callback"]
        cb.on_exec_launched(
            "01",
            {"launcher_pid": 8888, "launcher_create_time": 1700000004.0},
        )
        assert cb._sampler_thread is not None
        captured_threads.append(cb._sampler_thread)
        assert _wait_until(sampled.is_set)
        raise RuntimeError("simulated compute failure")

    req = WorkerRequest(
        plan_number="01",
        is_steady=False,
        staged_prj=staged_prj,
        ras_exe=fake_exe,
        ras_version="7.0",
        num_cores=2,
        clear_geompre=False,
        force_geompre=False,
        max_runtime_seconds=None,
        disable_omp_affinity=False,
        worker_id=0,
    )

    with pytest.raises(RuntimeError, match="simulated compute failure"):
        execute_ras_plan(
            req,
            lambda _msg: None,
            init_project_fn=fake_init,
            compute_plan_fn=failing_compute,
            ras_prj_cls=_FakeRasPrj,
        )

    assert captured_threads and not captured_threads[0].is_alive()
