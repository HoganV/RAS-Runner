"""Exercise the Monitor's real progress widgets with fake scheduler events."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QEvent, QObject
from PySide6.QtTest import QTest

from ras_parallel_runner.engine.ras_discovery import RasInstallation
from ras_parallel_runner.models import (
    PlanProgressEvent,
    PlanState,
    PlanStateEvent,
    WorkerStatusEvent,
)

from .test_ui_main_window import (
    _create_project_files,
    _FakeEngineServices,
    _make_hardware,
    _make_snapshot,
    _TestableMainWindow,
    _wait_until,
)

pytestmark = pytest.mark.gui


@pytest.fixture
def monitor(qapp, tmp_path):
    prj, ras_exe, scratch = _create_project_files(tmp_path)
    services = _FakeEngineServices(
        hardware=_make_hardware(),
        installations=[RasInstallation(exe=ras_exe, version="6.6", source="test")],
    )
    services.snapshots_by_path[prj] = _make_snapshot(prj)
    services.scheduler_on_run = lambda scheduler, _emit: scheduler.stop_event.wait(10)
    win = _TestableMainWindow(services)
    try:
        win.resource_panel.scratch_edit.setText(str(scratch))
        win.load_project_async(prj)
        _wait_until(qapp, lambda: win._snapshot is not None)
        win.resource_panel.dest_edit.setText(str(tmp_path / "output"))
        win.resource_panel.workers_spin.setValue(2)
        win.resource_panel.smart_skip_check.setChecked(False)
        win.plan_model.select_all()
        assert win.start_run()
        win._elapsed_timer.stop()
        win._budget_timer.stop()
        win.show()
        yield win, services
    finally:
        for scheduler in services.created_schedulers:
            scheduler.stop_event.set()
        _wait_until(qapp, lambda: not win._is_running)
        win.close()


class _PaintCounter(QObject):
    paints = 0
    style_changes = 0

    def eventFilter(self, watched, event):  # noqa: ARG002
        self.paints += event.type() == QEvent.Type.Paint
        self.style_changes += event.type() == QEvent.Type.StyleChange
        return False


def _assert_animating(*bars):
    QTest.qWait(50)
    counters = [_PaintCounter() for _ in bars]
    first_frames = []
    for bar, counter in zip(bars, counters, strict=True):
        assert bar.isVisible() and (bar.minimum(), bar.maximum()) == (0, 0)
        first_frames.append(bar.grab().toImage())
        bar.installEventFilter(counter)
    QTest.qWait(180)
    assert all(counter.paints > 0 for counter in counters)
    for bar, first, counter in zip(bars, first_frames, counters, strict=True):
        assert bar.grab().toImage() != first
        bar.removeEventFilter(counter)


def test_shared_groups_animate_and_resume_with_promoted_representative(monitor):
    win, _ = monitor
    bar = win.batch_progress_bar
    meta = win.table_page.monitor_progress_meta
    first, second = win.worker_strip._cards.values()

    def emit(event):
        win._on_scheduler_event(win._run_generation, event)

    emit(PlanStateEvent("01", PlanState.PREPROCESSING, 1, "Staging g01"))
    emit(PlanStateEvent("02", PlanState.PREPROCESSING, message="Waiting for g01"))
    assert meta.text() == "Shared geometry g01 · Staging g01 (W1) · 1 waiting · 0 / 4 done"
    emit(PlanProgressEvent("01", 1, "Running Geometry Preprocessor"))
    emit(WorkerStatusEvent(1, "01", "Running Geometry Preprocessor"))
    emit(PlanProgressEvent("02", 2, "Geometry Preprocessor"))
    assert meta.text() == (
        "Shared geometry g01 · Running Geometry Preprocessor (W1) · 1 waiting · 0 / 4 done"
    )
    assert bar.accessibleDescription() == meta.text()
    assert first.progress_bar.accessibleDescription() == "Running Geometry Preprocessor"
    assert second.progress_bar.value() == 0 and second.progress_bar.maximum() == 100
    _assert_animating(bar, first.progress_bar)

    emit(PlanProgressEvent("01", 1, "Running Geometry Preprocessor", 36.4))
    for status in ("Running Geometry Preprocessor (36%)", "Running Geometry Preprocessor"):
        emit(WorkerStatusEvent(1, "01", status))
        assert first.progress_bar.value() == 36
        assert first.status_label.text() == "Running Geometry Preprocessor (36%)"
    assert bar.maximum() == 0

    emit(PlanStateEvent("01", PlanState.CANCELLED))
    emit(PlanProgressEvent("01", 1, "Verifying geometry"))
    emit(WorkerStatusEvent(1, "01", "p01: Verifying geometry"))
    assert win.plan_model.job_for_plan("01").state is PlanState.CANCELLED
    assert first.status_label.text() == "Idle"
    assert meta.text() == "Shared geometry g01 · 1 waiting · 1 / 4 done"
    assert bar.maximum() == 0

    emit(PlanStateEvent("02", PlanState.PREPROCESSING, 1, "Running Geometry Preprocessor"))
    emit(WorkerStatusEvent(1, "01", "Verifying geometry"))
    assert first.title_label.text() == "W1: p02"
    assert meta.text() == "Shared geometry g01 · Running Geometry Preprocessor (W1) · 1 / 4 done"
    _assert_animating(bar, first.progress_bar)
    emit(PlanProgressEvent("02", 1, "Cleaning up geometry"))
    assert first.status_label.text() == "Cleaning up geometry"
    assert meta.text() == "Shared geometry g01 · Cleaning up geometry (W1) · 1 / 4 done"
    emit(PlanStateEvent("02", PlanState.QUEUED))
    assert (bar.maximum(), bar.value()) == (4, 1)

    emit(PlanStateEvent("03", PlanState.PREPROCESSING, 1, "Preparing g02"))
    emit(PlanStateEvent("04", PlanState.PREPROCESSING))
    emit(PlanProgressEvent("03", 1, "Caching geometry"))
    assert meta.text() == "Shared geometry g02 · Caching geometry (W1) · 1 waiting · 1 / 4 done"
    assert bar.maximum() == 0
    emit(WorkerStatusEvent(1, None, "Idle"))
    emit(PlanStateEvent("03", PlanState.QUEUED))
    emit(PlanStateEvent("04", PlanState.QUEUED))
    assert (bar.maximum(), bar.value()) == (4, 1)


def test_independent_geometry_keeps_completion_count_and_real_worker_percent(monitor):
    win, _ = monitor
    bar = win.batch_progress_bar
    meta = win.table_page.monitor_progress_meta
    first, second = win.worker_strip._cards.values()

    def emit(event):
        win._on_scheduler_event(win._run_generation, event)

    emit(PlanStateEvent("01", PlanState.RUNNING, 1))
    emit(PlanProgressEvent("01", 1, "Cleaning up geometry"))
    assert (bar.maximum(), bar.value()) == (4, 0)
    emit(PlanProgressEvent("01", 1, "Geometry Preprocessor"))
    emit(PlanStateEvent("03", PlanState.RUNNING, 2))
    emit(PlanProgressEvent("03", 2, "Geometry Preprocessor"))
    assert meta.text() == "Geometry g01, g02 · 2 active · 0 / 4 done"

    counter = _PaintCounter()
    first.progress_bar.installEventFilter(counter)
    for _ in range(3):
        emit(WorkerStatusEvent(1, "01", "p01: Geometry Preprocessor"))
    assert counter.style_changes == 0
    _assert_animating(bar, first.progress_bar, second.progress_bar)
    first.progress_bar.removeEventFilter(counter)

    emit(PlanStateEvent("02", PlanState.FAILED))
    assert bar.maximum() == 0
    assert meta.text().endswith("1 / 4 done (1 failed)")
    emit(PlanProgressEvent("01", 1, "Unsteady Flow Simulation", 42))
    emit(WorkerStatusEvent(1, "01", "p01: Unsteady Flow Simulation"))
    assert first.progress_bar.value() == 42
    assert first.status_label.text() == "Unsteady Flow Simulation (42%)"
    assert meta.text() == "Geometry g02 · Geometry Preprocessor (W2) · 1 / 4 done (1 failed)"

    emit(PlanStateEvent("03", PlanState.VERIFYING, 2))
    assert (bar.maximum(), bar.value()) == (4, 1)
    assert meta.text() == "1 / 4 done (1 failed)"


def test_post_processing_animates_between_readings_and_tracks_mixed_workers(monitor):
    win, _ = monitor
    batch = win.batch_progress_bar
    meta = win.table_page.monitor_progress_meta
    first, second = win.worker_strip._cards.values()

    def emit(event):
        win._on_scheduler_event(win._run_generation, event)

    emit(PlanStateEvent("01", PlanState.RUNNING, 1))
    emit(PlanStateEvent("03", PlanState.RUNNING, 2))
    emit(PlanProgressEvent("01", 1, "Post-Processor", 68.3))
    emit(PlanProgressEvent("03", 2, "Geometry Preprocessor"))
    assert first.progress_bar.value() == 68
    assert "Geometry g02" in meta.text() and "Post-processing 68% (W1)" in meta.text()
    emit(PlanProgressEvent("03", 2, "Post-Processor"))
    emit(PlanProgressEvent("01", 1, "Post-Processor"))
    assert meta.text() == "2 post-processing · 0 / 4 done"
    _assert_animating(batch, first.progress_bar, second.progress_bar)
    emit(PlanProgressEvent("03", 2, "Paused (manual)", 14.5))
    assert second.paused and second.progress_bar.maximum() == 100
    assert "1 manually paused" in win._monitor_footer_status.text()
    assert meta.text() == "Post-processing (W1) · 0 / 4 done"
    emit(PlanStateEvent("01", PlanState.VERIFYING, 1))
    assert batch.maximum() == 4
    emit(PlanProgressEvent("03", 2, "Post-Processor", 22.8))
    assert not second.paused and second.progress_bar.value() == 23
    assert "paused" not in win._monitor_footer_status.text()
    assert meta.text() == "Post-processing 23% (W2) · 0 / 4 done"


def test_cancel_error_and_new_batch_reset_and_reject_stale_events(qapp, monitor):
    win, services = monitor
    bar = win.batch_progress_bar
    first = win.worker_strip._cards[1]
    generation = win._run_generation
    shared = PlanStateEvent("01", PlanState.PREPROCESSING, 1, "Preparing g01")
    progress = PlanProgressEvent("01", 1, "Starting geometry")
    win._on_scheduler_event(generation, shared)
    assert bar.maximum() == 0

    win.cancel_all()
    win._on_scheduler_event(generation, progress)
    assert (bar.maximum(), bar.value()) == (4, 0)
    assert first.status_label.text() == "Idle"
    services.created_schedulers[-1].stop_event.set()
    _wait_until(qapp, lambda: not win._is_running)
    assert (bar.maximum(), bar.value()) == (4, 4)

    assert win.start_run()
    win._on_scheduler_event(generation, shared)
    win._on_scheduler_event(generation, progress)
    assert (bar.maximum(), bar.value()) == (4, 0)
    assert first.status_label.text() == "Idle"

    win._on_scheduler_event(win._run_generation, shared)
    assert bar.maximum() == 0
    win._on_run_error(win._run_generation, "scheduler failed")
    assert (bar.maximum(), bar.value()) == (4, 4)
    assert win.table_page.monitor_progress_meta.text() == "4 / 4 done (4 failed)"
    assert first.status_label.text() == "Idle"
