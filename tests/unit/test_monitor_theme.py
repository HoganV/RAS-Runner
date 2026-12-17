"""Live appearance changes preserve the run setup and monitor state."""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMainWindow

from ras_parallel_runner.models import PlanDescriptor, PlanProgressEvent, WorkerStatusEvent
from ras_parallel_runner.ui.design import apply_design, tokens
from ras_parallel_runner.ui.engine_adapter import PAUSED_STAGE
from ras_parallel_runner.ui.log_console import LogConsole
from ras_parallel_runner.ui.resource_panel import ResourcePanel
from ras_parallel_runner.ui.worker_strip import WorkerStrip

from .test_ui_main_window import _make_hardware

pytestmark = pytest.mark.gui


@pytest.fixture
def host(qapp):
    original_dark = tokens().dark
    window = QMainWindow()
    window.resize(900, 620)
    apply_design(window, dark=False)
    try:
        yield window
    finally:
        apply_design(window, dark=original_dark)
        window.close()


def test_restyling_keeps_log_document_filters_and_scroll(qapp, host):
    console = LogConsole()
    host.setCentralWidget(console)
    host.show()
    for index in range(90):
        console.append_info(
            f"Message {index}: " + "hydraulic diagnostics " * 12,
            level="WARNING",
            worker_id=2,
            plan_number="03",
        )
    console.append_info("A different worker's message", worker_id=1, plan_number="02")
    console.follow_checkbox.setChecked(False)
    console.level_combo.setCurrentText("WARNING")
    console.set_worker_filter(2)
    console.set_plan_filter("03")
    console.search_edit.setText("hydraulic")
    qapp.processEvents()

    edit = console.text_edit
    document = edit.document()
    start = document.findBlockByNumber(20).position()
    selection = QTextCursor(document)
    selection.setPosition(start + 37)
    selection.setPosition(start, QTextCursor.MoveMode.KeepAnchor)
    edit.setTextCursor(selection)
    edit.verticalScrollBar().setValue(18)
    edit.horizontalScrollBar().setValue(45)
    text = edit.toPlainText()

    for dark in (True, False):
        apply_design(host, dark=dark)
        console.refresh_theme()
        qapp.processEvents()

        assert edit.document() is document
        assert edit.toPlainText() == text
        assert (edit.textCursor().anchor(), edit.textCursor().position()) == (start + 37, start)
        assert edit.verticalScrollBar().value() == 18
        assert edit.horizontalScrollBar().value() == 45
        assert not console.follow_checkbox.isChecked()
        assert console.level_combo.currentText() == "WARNING"
        assert console.worker_combo.currentData() == 2
        assert console.plan_combo.currentData() == "03"
        assert console.search_edit.text() == "hydraulic"
        assert (console.visible_count, console.total_count) == (90, 91)
        warning_tag = document.find("[WARNING]")
        warning_tag.clearSelection()
        assert warning_tag.charFormat().foreground().color() == QColor(tokens().notice_fg)

    assert console._clear_search_action.isVisible()
    console._clear_search_action.trigger()
    assert not console.search_edit.text()
    assert not console._clear_search_action.isVisible()


def test_restyling_keeps_resource_controls_and_current_advisory(qapp, host):
    panel = ResourcePanel()
    host.setCentralWidget(panel)
    panel.set_hardware_info(_make_hardware())
    panel.workers_spin.setValue(9)
    panel.cores_spin.setValue(4)
    panel.ram_spin.setValue(6.5)
    panel.more_options_btn.setChecked(True)
    panel.output_mode_combo.setCurrentIndex(1)
    panel.set_budget_assessment("red", "High resource risk: Too many workers. (36 cores)")
    panel.set_selection([
        PlanDescriptor(f"{number:02d}", f"Plan {number}") for number in range(1, 23)
    ])
    panel.set_controls_enabled(False)
    host.show()
    qapp.processEvents()
    qapp.processEvents()
    scrollbar = panel._plan_list_scroll.verticalScrollBar()
    scrollbar.setValue(scrollbar.maximum() // 2)
    scroll_position = scrollbar.value()

    for dark in (True, False):
        apply_design(host, dark=dark)
        panel.refresh_theme()
        qapp.processEvents()

        assert panel.workers_spin.value() == 9
        assert panel.cores_spin.value() == 4
        assert panel.ram_spin.value() == 6.5
        assert panel.budget_level == "red"
        assert panel.budget_badge.text() == "Budget: Oversubscribed"
        assert panel.budget_bar.value() == 100
        assert panel._budget_notice.isVisible()
        assert panel._budget_notice_label.text() == (
            "High resource risk: Too many workers. Try fewer workers."
        )
        assert panel.more_options_btn.isChecked()
        assert panel._more_options_box.isVisible()
        assert panel.output_mode_combo.currentIndex() == 1
        assert not panel.dest_edit.isVisible()
        assert not panel.workers_spin.isEnabled()
        assert scrollbar.value() == scroll_position > 0


@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_worker_strip_focus_border_is_for_keyboard_navigation(qapp, host, dark):
    apply_design(host, dark=dark)
    strip = WorkerStrip()
    strip.set_worker_count(8)
    host.setCentralWidget(strip)
    host.show()
    qapp.processEvents()

    first, second = strip._cards[1], strip._cards[2]
    QTest.mouseClick(first.status_label, Qt.MouseButton.LeftButton)
    assert first.hasFocus()
    assert "Filtering W1" in strip.summary_label.text()

    gap = (first.geometry().topRight() + second.geometry().bottomLeft()) / 2
    QTest.mouseClick(strip._container, Qt.MouseButton.LeftButton, pos=gap)
    assert first.hasFocus()
    area = strip._scroll
    assert area.grab().toImage().pixelColor(5, 0) != QColor(tokens().accent)

    QTest.keyClick(first, Qt.Key.Key_Backtab)
    assert area.hasFocus()
    assert area.grab().toImage().pixelColor(5, 0) == QColor(tokens().accent)
    QTest.keyClick(area, Qt.Key.Key_Right)
    assert area.horizontalScrollBar().value() > 0


def test_restyling_keeps_paused_worker_selection_and_scroll(qapp, host):
    strip = WorkerStrip()
    host.setCentralWidget(strip)
    strip.set_worker_count(9)
    strip.apply_worker_event(WorkerStatusEvent(6, "06", "Running"))
    strip.apply_progress_event(PlanProgressEvent("06", 6, "Unsteady", 63))
    strip.apply_progress_event(PlanProgressEvent("06", 6, PAUSED_STAGE, None))
    card = strip._cards[6]
    card.clicked.emit(6)
    host.show()
    qapp.processEvents()
    qapp.processEvents()
    scrollbar = strip._scroll.horizontalScrollBar()
    scrollbar.setValue(scrollbar.maximum())
    position = scrollbar.value()
    changes = []
    strip.worker_selected.connect(changes.append)

    for dark in (True, False):
        apply_design(host, dark=dark)
        strip.refresh_theme()
        qapp.processEvents()

        assert strip._cards[6] is card
        assert card.paused
        assert card.progress_bar.value() == 63
        assert "Filtering W6" in strip.summary_label.text()
        assert tokens().notice_fg in card.progress_bar.styleSheet()
        assert scrollbar.value() == position > 0
        assert not changes
