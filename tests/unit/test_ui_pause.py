"""Offscreen Monitor pause controls with a fake scheduler and solver events."""

from __future__ import annotations

import threading
from unittest.mock import Mock

import pytest

from ras_parallel_runner.models import (
    BatchFinishedEvent,
    PlanProgressEvent,
    PlanState,
    PlanStateEvent,
    WorkerStatusEvent,
)
from ras_parallel_runner.ui.worker_strip import WorkerCard

from .test_ui_workflow import _load_project, _select_only_plans, _setup_window, _wait_until

pytestmark = pytest.mark.gui


@pytest.fixture
def monitor(qapp, tmp_path, request):
    win, services, prj, _ = _setup_window(qapp, tmp_path, "PauseStudy")
    finish = threading.Event()
    mode = getattr(request, "param", None)
    create_scheduler = services.create_scheduler

    def create_pause_scheduler(**kwargs):
        scheduler = create_scheduler(**kwargs)
        scheduler.pause_all = Mock(return_value=True)
        scheduler.resume_all = Mock(return_value=True)
        return scheduler

    def run(_scheduler, emit):
        for worker, plan in ((1, "01"), (2, "02")):
            emit(PlanStateEvent(plan, PlanState.RUNNING, worker_id=worker))
            emit(PlanProgressEvent(plan, worker, "Unsteady", percent=25.0))
        emit(PlanStateEvent("03", PlanState.QUEUED))
        finish.wait(timeout=15)
        emit(BatchFinishedEvent(manifest_path=None, summary={}))

    services.scheduler_on_run = run
    if mode != "unsupported":
        services.create_scheduler = create_pause_scheduler
    try:
        _load_project(qapp, win, prj)
        _select_only_plans(win, {"01", "02", "03"})
        win.setup_btn.click()
        win.resource_panel.workers_spin.setValue(2)
        if mode == "remote":
            profile = tmp_path / "remote.json"
            profile.write_text("{}", encoding="utf-8")
            win.resource_panel.remote_edit.setText(str(profile))
        assert win.start_run()
        scheduler = services.created_schedulers[0]
        _wait_until(qapp, lambda: win.plan_model.job_for_plan("02").stage == "Unsteady")
        yield win, scheduler, finish
    finally:
        finish.set()
        _wait_until(qapp, lambda: not win._is_running)
        win.close()


def _worker_status(win, worker_id):
    card = next(
        card for card in win.worker_strip.findChildren(WorkerCard) if card.worker_id == worker_id
    )
    return card.status_label.text().lower()


def test_pause_holds_queue_and_waits_for_each_solver_confirmation(qapp, monitor):
    win, scheduler, _ = monitor
    pause = win.pause_btn
    assert pause.isVisible() and pause.isEnabled()
    assert pause.text() == "Pause all"
    pause.click()
    scheduler.pause_all.assert_called_once_with()
    assert pause.text() == "Resume all"
    assert win.plan_model.job_for_plan("03").state is PlanState.QUEUED
    footer = win._monitor_footer_status.text().lower()
    assert "held" in footer and "2 unconfirmed" in footer
    assert "paused" not in _worker_status(win, 1)
    assert "paused" not in _worker_status(win, 2)

    scheduler._emit(WorkerStatusEvent(1, "01", "Pause pending"))
    scheduler._emit(WorkerStatusEvent(2, "02", "Pause unsupported"))
    _wait_until(qapp, lambda: "unsupported" in _worker_status(win, 2))
    assert "pending" in _worker_status(win, 1)

    scheduler._emit(PlanProgressEvent("01", 1, "Paused", percent=25.0))
    _wait_until(qapp, lambda: _worker_status(win, 1).startswith("paused"))
    assert "unsupported" in _worker_status(win, 2)
    footer = win._monitor_footer_status.text().lower()
    assert "held" in footer and "1 unconfirmed" in footer

    scheduler._emit(PlanProgressEvent("02", 2, "Paused", percent=25.0))
    _wait_until(qapp, lambda: _worker_status(win, 2).startswith("paused"))
    assert "0 unconfirmed" in win._monitor_footer_status.text().lower()
    assert win.stop_btn.isEnabled()
    assert win.cancel_btn.isEnabled()

    pause.click()
    scheduler.resume_all.assert_called_once_with()
    assert pause.text() == "Pause all"
    assert "held" not in win._monitor_footer_status.text().lower()


@pytest.mark.parametrize(
    ("button", "calls"), [("stop_btn", "stop_calls"), ("cancel_btn", "cancel_calls"), (None, None)]
)
def test_paused_controls_reset_after_run(qapp, monitor, button, calls):
    win, scheduler, finish = monitor
    win.pause_btn.click()
    scheduler._emit(PlanProgressEvent("01", 1, "Paused", percent=25.0))
    _wait_until(qapp, lambda: _worker_status(win, 1).startswith("paused"))
    if button is not None:
        control = getattr(win, button)
        assert control.isEnabled()
        control.click()
        assert getattr(scheduler, calls) == 1
        assert not win.pause_btn.isEnabled()
        if button == "stop_btn":
            assert win.cancel_btn.isEnabled()

    finish.set()
    _wait_until(qapp, lambda: win._stage == "results")
    assert not win.pause_btn.isVisible()
    assert win.pause_btn.text() == "Pause all"


def test_rejected_pause_keeps_pause_button_available(monitor):
    win, scheduler, _ = monitor
    scheduler.pause_all.return_value = False
    win.pause_btn.click()
    scheduler.pause_all.assert_called_once_with()
    scheduler.resume_all.assert_not_called()
    assert win.pause_btn.text() == "Pause all"
    assert "held" not in win._monitor_footer_status.text().lower()
    assert win.stop_btn.isEnabled()
    assert win.cancel_btn.isEnabled()


@pytest.mark.parametrize("monitor", ["remote"], indirect=True)
def test_pause_is_disabled_for_remote_runs(monitor):
    win, scheduler, _ = monitor
    assert not win.pause_btn.isEnabled()
    win.pause_btn.click()
    scheduler.pause_all.assert_not_called()
    assert win.stop_btn.isEnabled()
    assert win.cancel_btn.isEnabled()


@pytest.mark.parametrize("monitor", ["unsupported"], indirect=True)
def test_pause_is_disabled_without_scheduler_support(monitor):
    win, _, _ = monitor
    assert not win.pause_btn.isEnabled()
    assert win.stop_btn.isEnabled()
    assert win.cancel_btn.isEnabled()
