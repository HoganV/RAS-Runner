"""Offscreen coverage for Monitor progress cells between engine events."""

from time import monotonic

import pytest
from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QColor, QRegion
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QTableView

from ras_parallel_runner.models import PlanDescriptor, PlanProgressEvent, PlanState, PlanStateEvent
from ras_parallel_runner.ui import plan_view
from ras_parallel_runner.ui.plan_table_model import (
    PlanFilterProxyModel,
    PlanTableModel,
)

pytestmark = pytest.mark.gui
_PROGRESS = PlanTableModel.COL_PROGRESS


class _PaintRecorder(QObject):
    def __init__(self, viewport):
        super().__init__(viewport)
        self.regions = []
        viewport.installEventFilter(self)

    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() == QEvent.Type.Paint:
            self.regions.append(QRegion(event.region()))
        return False


def _wait_until(predicate):
    deadline = monotonic() + 2
    while not predicate():
        assert monotonic() < deadline, "Timed out waiting for a Qt event"
        QTest.qWait(10)


def _teal_pixels(table, row):
    viewport = table.viewport()
    rect = table.visualRect(table.model().index(row, _PROGRESS))
    image = viewport.grab().toImage()
    dpr = image.devicePixelRatio()
    y = round((rect.bottom() - 9) * dpr)
    teal = QColor("#00766F").rgb()
    return [
        x for x in range(rect.left(), rect.right() + 1) if image.pixel(round(x * dpr), y) == teal
    ]


@pytest.fixture
def monitor_table(qapp):
    table = QTableView()
    model = PlanTableModel(table)
    proxy = PlanFilterProxyModel(table)
    proxy.setSourceModel(model)
    table.setModel(proxy)
    table.resize(860, 220)
    plan_view.configure_plan_table(table, "monitor")
    yield table, model, proxy
    table.close()
    table.deleteLater()
    qapp.processEvents()


@pytest.mark.parametrize(
    ("state", "stage", "expected_label"),
    [
        (PlanState.PREPROCESSING, "", "Geometry Preprocessor"),
        (PlanState.PREPROCESSING, "Waiting for g01", "Waiting for g01"),
        (PlanState.RUNNING, "Geometry Preprocessor", "Geometry Preprocessor"),
        (PlanState.STAGING, "Staging", "Staging"),
    ],
)
def test_animation_moves_only_visible_indeterminate_progress(
    monitor_table, monkeypatch, state, stage, expected_label
):
    table, model, proxy = monitor_table
    model.set_plans([PlanDescriptor(plan_number=number) for number in ("01", "02")])
    fixed = model.job_at(0)
    fixed.state = PlanState.PREPROCESSING
    fixed.stage = "Preparing g01"
    fixed.progress_percent = 40.0
    busy = model.job_at(1)
    busy.state = state
    busy.stage = stage
    proxy.sort(_PROGRESS, Qt.SortOrder.AscendingOrder)
    delegate = table.itemDelegateForColumn(_PROGRESS)
    labels = set()
    paint_bar = delegate._paint_bar_layout

    def record_label(*args, **kwargs):
        labels.add(kwargs["left_text"])
        return paint_bar(*args, **kwargs)

    monkeypatch.setattr(delegate, "_paint_bar_layout", record_label)
    now = 0.24
    monkeypatch.setattr(plan_view, "monotonic", lambda: now)
    changes = QSignalSpy(proxy.dataChanged)
    resets = QSignalSpy(proxy.modelReset)
    table.show()
    _wait_until(delegate._animation_timer.isActive)
    busy_index = proxy.mapFromSource(model.index(1, _PROGRESS))
    fixed_index = proxy.mapFromSource(model.index(0, _PROGRESS))
    assert busy_index.row() == 0
    before = _teal_pixels(table, busy_index.row())
    fixed_before = _teal_pixels(table, fixed_index.row())

    recorder = _PaintRecorder(table.viewport())
    now = 0.96
    busy_rect = table.visualRect(busy_index)
    _wait_until(lambda: any(region == QRegion(busy_rect) for region in recorder.regions))

    after = _teal_pixels(table, busy_index.row())
    assert before and after and min(after) > min(before)
    expected_fill_width = (table.columnWidth(_PROGRESS) - 24) * 0.4
    assert len(fixed_before) == pytest.approx(expected_fill_width, abs=4)
    assert _teal_pixels(table, fixed_index.row()) == fixed_before
    assert {expected_label, "Geometry 40%"} <= labels
    assert changes.count() == resets.count() == 0


@pytest.mark.parametrize(
    "transition", ["hide", "close", "complete", "determinate", "results", "scroll"]
)
def test_animation_stops_and_restarts_with_visible_activity(monitor_table, transition):
    table, model, _ = monitor_table
    model.set_plans([PlanDescriptor(plan_number=f"{row:02}") for row in range(1, 101)])
    model.apply_state_event(
        PlanStateEvent(plan_number="01", state=PlanState.PREPROCESSING, worker_id=1)
    )
    table.show()
    delegate = table.itemDelegateForColumn(_PROGRESS)
    timer = delegate._animation_timer
    _wait_until(timer.isActive)

    plan_view.configure_plan_table(table, "monitor")
    assert table.itemDelegateForColumn(_PROGRESS) is delegate
    assert delegate._animation_timer is timer
    assert timer.isActive()

    if transition == "hide":
        table.hide()
        assert not timer.isActive()
    elif transition == "close":
        table.close()
        assert not timer.isActive()
    elif transition == "complete":
        model.apply_state_event(PlanStateEvent(plan_number="01", state=PlanState.COMPLETED))
    elif transition == "determinate":
        model.apply_progress_event(PlanProgressEvent("01", 1, "Geometry Preprocessor", 60))
    elif transition == "results":
        plan_view.configure_plan_table(table, "results")
        assert not timer.isActive()
    elif transition == "scroll":
        table.scrollToBottom()
        assert table.rowAt(0) > 0
    _wait_until(lambda: not timer.isActive())

    ticks = QSignalSpy(timer.timeout)
    QTest.qWait(timer.interval() * 2)
    assert ticks.count() == 0

    if transition == "complete":
        model.apply_state_event(PlanStateEvent(plan_number="02", state=PlanState.VERIFYING))
    elif transition == "determinate":
        model.apply_progress_event(PlanProgressEvent("01", 1, "Geometry Preprocessor"))
    elif transition == "results":
        plan_view.configure_plan_table(table, "monitor")
    elif transition == "scroll":
        table.scrollToTop()
        assert table.rowAt(0) == 0
    else:
        table.show()
    _wait_until(timer.isActive)
