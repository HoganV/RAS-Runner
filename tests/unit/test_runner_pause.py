"""Exercise pause IPC and supervision without a solver, child process, or Win32 calls."""

from __future__ import annotations

import os
import queue
import sys
import threading
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, Mock

import pytest

from ras_parallel_runner.engine import runner as runner_module
from ras_parallel_runner.engine._pause_state import PauseRequest
from ras_parallel_runner.engine._pause_state import SolverState as State
from ras_parallel_runner.engine._worker_proc import _QueueExecutionCallback
from ras_parallel_runner.engine.runner import PlanRunner
from ras_parallel_runner.models.events import LogEvent, PlanProgressEvent, WorkerStatusEvent
from ras_parallel_runner.models.plan import PlanDescriptor

from .test_runner import _make_config, _make_staged_project

_IDENTITY = {
    "launcher_pid": 4321,
    "launcher_create_time": 1700000000.25,
}
_LAUNCHER = {"kind": "launcher", **_IDENTITY}


def test_worker_forwards_only_trusted_launcher_identity_without_progress_reader():
    messages = []
    callback = _QueueExecutionCallback(messages.append, progress_reader=None)
    callback.on_exec_launched("01", {"pid": 9999})
    callback.on_exec_launched("01", {"launcher_pid": 4321, "launcher_create_time": float("nan")})
    callback.on_exec_launched("01", {"pid": 9999, **_IDENTITY})
    callback.close()

    assert [msg for msg in messages if msg["kind"] == "launcher"] == [_LAUNCHER]


def test_worker_launch_log_includes_pid_but_keeps_creation_time_in_control_ipc():
    messages = []
    callback = _QueueExecutionCallback(messages.append, progress_reader=None)
    callback.on_exec_launched("01", _IDENTITY)
    callback.close()

    control = [msg for msg in messages if msg["kind"] == "launcher"]
    logs = [msg for msg in messages if msg["kind"] == "log"]
    assert control == [_LAUNCHER]
    assert len(logs) == 1
    assert f"(PID {_IDENTITY['launcher_pid']})" in logs[0]["text"]
    assert all(
        "launcher_create_time" not in repr(msg)
        and str(_IDENTITY["launcher_create_time"]) not in repr(msg)
        for msg in messages
        if msg["kind"] != "launcher"
    )


@pytest.fixture
def supervisor(monkeypatch, tmp_path):
    """Drive the real supervisor loop with a scripted queue and virtual time."""
    staged, _, exe = _make_staged_project(tmp_path / "worker")
    proc = Mock(pid=1234, exitcode=0)
    proc.is_alive.return_value = True
    job = MagicMock(is_active=True)
    job.__enter__.return_value = job
    job.assign_pid.return_value = True
    job.contains_pid.side_effect = lambda pid: pid == _IDENTITY["launcher_pid"]
    controller = Mock()
    solver_factory = Mock(return_value=controller)
    context = Mock()
    context.Process.return_value = proc
    context.Pipe.return_value = (Mock(), Mock())
    context.Event.return_value = threading.Event()
    messages = queue.Queue()
    context.Queue.return_value.get_nowait = messages.get_nowait
    events = []
    pause = PauseRequest()
    cancel = threading.Event()
    now = 0.0

    def clock():
        return now

    def complete_process(**_):
        proc.is_alive.return_value = False

    job.terminate.side_effect = complete_process

    def run(on_poll, *, pause_enabled=True, platform="win32", runtime_limit=6.0):
        def get(timeout):
            nonlocal now
            assert context.Event.return_value.is_set()
            now += timeout
            assert context.Queue.return_value.get.call_count < 20, "Supervisor did not finish"
            on_poll(now)
            return messages.get_nowait()

        context.Queue.return_value.get.side_effect = get
        monkeypatch.setattr(runner_module, "sys", SimpleNamespace(platform=platform))
        monkeypatch.setattr(
            runner_module,
            "os",
            SimpleNamespace(
                name="nt" if platform == "win32" else "posix", path=os.path, getpgid=lambda _: 0
            ),
        )
        config = _make_config(staged, exe, max_runtime_seconds=runtime_limit)
        runner = PlanRunner(
            poll_interval_seconds=1.0,
            poll_bco=False,
            pause_event=pause if pause_enabled else None,
        )
        runner.run(config, PlanDescriptor("01", is_steady=False), staged, 1, events.append, cancel)

    def finish():
        messages.put({"kind": "result", "ok": True, "verified": True})
        complete_process()

    def progress(hour):
        text = f"Unsteady Flow Simulation 01JAN2024 {hour}:00:00"
        messages.put({"kind": "bco_msg", "text": text})

    monkeypatch.setattr(runner_module, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(
        runner_module, "multiprocessing", SimpleNamespace(get_context=lambda _: context)
    )
    monkeypatch.setattr(
        runner_module, "wait", lambda handles, timeout: [] if proc.is_alive() else handles
    )
    monkeypatch.setattr(runner_module, "WindowsJobObject", lambda: job)
    monkeypatch.setattr(runner_module, "_PAUSE_POLL_INTERVAL_SECONDS", 1.0)
    monkeypatch.setitem(
        sys.modules,
        "ras_parallel_runner.engine._windows_pause",
        SimpleNamespace(SolverPause=solver_factory),
    )
    return SimpleNamespace(
        run=run,
        finish=finish,
        progress=progress,
        send=messages.put,
        request=lambda: context.Process.call_args.kwargs["args"][1],
        clock=clock,
        events=events,
        pause=pause,
        cancel=cancel,
        job=job,
        controller=controller,
        solver_factory=solver_factory,
    )


@pytest.mark.parametrize("completes", [True, False], ids=["completes", "times-out-after-resume"])
def test_confirmed_pause_freezes_progress_and_runtime(supervisor, completes):
    supervisor_thread = threading.get_ident()

    def update(requested, **_):
        assert threading.get_ident() == supervisor_thread
        if requested:
            return State.PAUSED if supervisor.clock() >= 4 else State.PENDING
        return State.RUNNING

    def on_poll(now):
        if now == 1:
            supervisor.send(_LAUNCHER)
            supervisor.progress("06")
        elif now == 2:
            supervisor.progress("12")
        elif now == 3:
            supervisor.pause.set()
        elif now == 12:
            supervisor.pause.clear()
        elif now == 13:
            supervisor.progress("18")
            if completes:
                supervisor.finish()

    supervisor.controller.update.side_effect = update
    if completes:
        supervisor.run(on_poll)
        supervisor.job.terminate.assert_not_called()
    else:
        with pytest.raises(RuntimeError, match="timed out"):
            supervisor.run(on_poll)
        assert supervisor.clock() == 14
        supervisor.job.terminate.assert_called_once()

    supervisor.solver_factory.assert_called_once_with(
        _IDENTITY["launcher_pid"],
        _IDENTITY["launcher_create_time"],
        supervisor.job.contains_pid,
    )
    assert supervisor.request().max_runtime_seconds is None
    progress = [ev for ev in supervisor.events if isinstance(ev, PlanProgressEvent)]
    assert [(ev.stage, ev.percent, ev.sim_time) for ev in progress if ev.stage == "Paused"] == [
        ("Paused", 50.0, "01JAN2024 12:00:00"),
    ]
    paused = next(i for i, ev in enumerate(progress) if ev.stage == "Paused")
    assert progress[paused - 2].eta_seconds is not None
    assert progress[paused - 1].stage == "Pausing"
    assert progress[paused - 1].eta_seconds is None
    assert progress[paused].eta_seconds is None
    assert progress[paused + 1].stage == "Unsteady Flow Simulation"
    assert any(ev.stage == "Unsteady Flow Simulation" and ev.percent == 75.0 for ev in progress)
    assert (progress[-1].stage == "Completed") is completes
    statuses = [ev.status_text for ev in supervisor.events if isinstance(ev, WorkerStatusEvent)]
    pause_index = statuses.index("p01: Paused")
    assert statuses[pause_index + 1].startswith("p01: Unsteady Flow Simulation")


def test_confirmed_pause_reports_brief_observation_loss_and_recovers(supervisor):
    supervisor.pause.set()

    def update(requested, **_):
        if supervisor.clock() == 2:
            return State.UNAVAILABLE
        return State.PAUSED if requested else State.RUNNING

    def on_poll(now):
        if now == 1:
            supervisor.send(_LAUNCHER)
            supervisor.progress("06")
        elif now in (2, 3, 4):
            # Check the status from the immediately preceding scan.
            expected = "Pause unconfirmed" if now == 3 else "Paused"
            progress = [ev for ev in supervisor.events if isinstance(ev, PlanProgressEvent)]
            statuses = [ev for ev in supervisor.events if isinstance(ev, WorkerStatusEvent)]
            assert progress[-1].stage == expected
            assert statuses[-1].status_text == f"p01: {expected}"
        elif now == 8:
            supervisor.pause.clear()

    supervisor.controller.update.side_effect = update
    with pytest.raises(RuntimeError, match="timed out"):
        supervisor.run(on_poll)

    # One active second before pause, one during the missed scan, four after resume.
    assert supervisor.clock() == 12
    logs = [ev for ev in supervisor.events if isinstance(ev, LogEvent)]
    assert sum(ev.level == "INFO" and ev.text.startswith("p01: Paused") for ev in logs) == 1
    assert not any(ev.level == "WARNING" for ev in logs)


@pytest.mark.parametrize("acknowledges", [True, False], ids=["acknowledged", "times-out"])
def test_pending_resume_counts_runtime_and_stops_reporting_paused(supervisor, acknowledges):
    supervisor.pause.set()

    def update(requested, **_):
        if requested:
            return State.PAUSED
        return State.RUNNING if acknowledges and supervisor.clock() >= 14 else State.PENDING

    def progress_events():
        return [ev for ev in supervisor.events if isinstance(ev, PlanProgressEvent)]

    def worker_statuses():
        return [ev.status_text for ev in supervisor.events if isinstance(ev, WorkerStatusEvent)]

    def on_poll(now):
        if now == 1:
            supervisor.send(_LAUNCHER)
            supervisor.progress("06")
        elif now == 8:
            assert progress_events()[-1].stage == "Paused"
            assert worker_statuses()[-1] == "p01: Paused"
            supervisor.pause.clear()
        elif now == 9:
            assert progress_events()[-1].stage != "Paused"
            assert worker_statuses()[-1] != "p01: Paused"
            supervisor.progress("12")
        elif now == 15:
            supervisor.finish()

    supervisor.controller.update.side_effect = update
    if acknowledges:
        supervisor.run(on_poll, runtime_limit=9.0)
        supervisor.job.terminate.assert_not_called()
    else:
        with pytest.raises(RuntimeError, match="timed out"):
            supervisor.run(on_poll)
        # One active second before pause, then five after the resume request at t=8.
        assert supervisor.clock() == 13
        supervisor.job.terminate.assert_called_once()

    statuses = worker_statuses()
    unconfirmed_status = statuses.index("p01: Resume unconfirmed")
    assert statuses.count("p01: Paused") == 1
    progress = progress_events()
    assert sum(ev.stage == "Paused" for ev in progress) == 1
    unconfirmed_progress = next(
        i for i, ev in enumerate(progress) if ev.stage == "Resume unconfirmed"
    )
    if acknowledges:
        live = progress[unconfirmed_progress + 1]
        assert (live.stage, live.percent, live.sim_time) == (
            "Unsteady Flow Simulation",
            50.0,
            "01JAN2024 12:00:00",
        )
        assert statuses[unconfirmed_status + 1].startswith("p01: Unsteady Flow Simulation")
        assert progress[-1].stage == "Completed"
    else:
        assert statuses[-1] == "p01: Timed out"


@pytest.mark.parametrize("launch", ["pending", "unowned", "missing"])
def test_unconfirmed_pause_cannot_extend_deadline(supervisor, launch):
    supervisor.pause.set()
    supervisor.controller.update.return_value = State.PENDING

    def on_poll(now):
        if now == 1 and launch != "missing":
            supervisor.send(_LAUNCHER)
        if now == 6:
            supervisor.finish()

    if launch == "unowned":
        supervisor.job.contains_pid.side_effect = None
        supervisor.job.contains_pid.return_value = False

        def update(requested, **_):
            _, _, owns_pid = supervisor.solver_factory.call_args.args
            if requested and owns_pid(_IDENTITY["launcher_pid"]):
                return State.PAUSED
            return State.UNAVAILABLE

        supervisor.controller.update.side_effect = update

    with pytest.raises(RuntimeError, match="timed out"):
        supervisor.run(on_poll)

    assert supervisor.clock() == 6
    if launch == "missing":
        supervisor.solver_factory.assert_not_called()
    elif launch == "unowned":
        supervisor.job.contains_pid.assert_any_call(_IDENTITY["launcher_pid"])
    else:
        supervisor.controller.update.assert_any_call(True, generation=1, can_click=ANY)
    assert not any(
        isinstance(ev, PlanProgressEvent) and ev.stage == "Paused" for ev in supervisor.events
    )
    supervisor.job.terminate.assert_called_once()


def test_cancel_terminates_owned_job_while_confirmed_paused(supervisor):
    supervisor.pause.set()
    supervisor.controller.update.return_value = State.PAUSED

    def on_poll(now):
        if now == 1:
            supervisor.send(_LAUNCHER)
        elif now == 8:
            supervisor.cancel.set()

    with pytest.raises(RuntimeError, match="cancelled"):
        supervisor.run(on_poll)

    statuses = [ev.status_text for ev in supervisor.events if isinstance(ev, WorkerStatusEvent)]
    assert "p01: Paused" in statuses
    assert statuses[-1] == "p01: Cancelled"
    supervisor.job.terminate.assert_called_once()


def test_manual_pause_before_any_request_stops_clock_and_accepts_last_sample(supervisor):
    def update(requested, **_):
        assert not requested
        return State.MANUAL_PAUSE if 2 <= supervisor.clock() < 10 else State.RUNNING

    def on_poll(now):
        if now == 1:
            supervisor.send(_LAUNCHER)
            supervisor.progress("06")
        elif now == 3:
            supervisor.progress("07")  # Buffered native reading at suspension.
        elif now == 11:
            supervisor.progress("12")
        elif now == 12:
            supervisor.finish()

    supervisor.controller.update.side_effect = update
    supervisor.run(on_poll)
    progress = [ev for ev in supervisor.events if isinstance(ev, PlanProgressEvent)]
    manual = [ev for ev in progress if ev.stage == "Paused (manual)"]
    assert [ev.sim_time for ev in manual] == ["01JAN2024 06:00:00", "01JAN2024 07:00:00"]
    assert all(ev.eta_seconds is None for ev in manual)
    assert all("Resuming" not in ev.stage for ev in progress)
    assert progress[-1].stage == "Completed"
    logs = [ev.text for ev in supervisor.events if isinstance(ev, LogEvent)]
    assert sum("Paused manually" in text for text in logs) == 1
    assert sum("Resumed" in text for text in logs) == 1
    supervisor.job.terminate.assert_not_called()


def test_failed_resume_stays_paused_until_native_recovery(supervisor):
    supervisor.pause.set()

    def update(requested, **_):
        if requested or 6 <= supervisor.clock() < 10:
            return State.PAUSED
        return State.PENDING if supervisor.clock() < 6 else State.RUNNING

    def on_poll(now):
        if now == 1:
            supervisor.send(_LAUNCHER)
        elif now == 2:
            supervisor.pause.clear()
        elif now == 9:
            logs = [ev.text for ev in supervisor.events if isinstance(ev, LogEvent)]
            assert not any("Resumed" in line for line in logs)
            assert sum("resume failed" in line for line in logs) == 1
        elif now == 11:
            supervisor.finish()

    supervisor.controller.update.side_effect = update
    supervisor.run(on_poll, runtime_limit=8.0)
    stages = [ev.stage for ev in supervisor.events if isinstance(ev, PlanProgressEvent)]
    assert "Paused (resume failed)" in stages
    assert stages[-1] == "Completed"


def test_manual_observation_loss_does_not_invent_a_resume_request(supervisor):
    supervisor.controller.update.side_effect = [
        State.MANUAL_PAUSE, State.UNAVAILABLE, State.CONFLICT, State.MANUAL_PAUSE, State.RUNNING
    ]

    def on_poll(now):
        if now == 1:
            supervisor.send(_LAUNCHER)
        elif now == 6:
            supervisor.finish()

    supervisor.run(on_poll)
    stages = [ev.stage for ev in supervisor.events if isinstance(ev, PlanProgressEvent)]
    assert stages[1:4] == ["Paused (manual)", "Pause state unknown", "Paused (manual)"]
    assert all("Resum" not in stage for stage in stages)


def test_dispatch_rechecks_hold_generation_and_cancellation(supervisor):
    supervisor.pause.set()

    def update(requested, *, generation, can_click):
        assert requested and can_click()
        if generation == 1:
            supervisor.pause.clear()
            supervisor.pause.set()
        else:
            supervisor.cancel.set()
        assert not can_click()
        return State.UNAVAILABLE

    supervisor.controller.update.side_effect = update
    with pytest.raises(RuntimeError, match="cancelled"):
        supervisor.run(lambda now: supervisor.send(_LAUNCHER) if now == 1 else None)
    assert supervisor.controller.update.call_count == 2


@pytest.mark.parametrize(
    ("platform", "pause_enabled"),
    [("win32", False), ("linux", True)],
    ids=["without-pause-event", "non-windows-with-pause-event"],
)
def test_unsupported_pause_keeps_worker_timeout(supervisor, platform, pause_enabled):
    supervisor.pause.set()

    def on_poll(now):
        if now == 1:
            supervisor.send(_LAUNCHER)
        elif now == 2:
            supervisor.finish()

    supervisor.run(on_poll, pause_enabled=pause_enabled, platform=platform)

    assert supervisor.request().max_runtime_seconds == 6.0
    supervisor.solver_factory.assert_not_called()
