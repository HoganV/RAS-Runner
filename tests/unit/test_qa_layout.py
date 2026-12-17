"""Behavioral coverage for the QA & Compute Details dialog at supported sizes."""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtGui import QRegion
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QPushButton, QScrollArea, QTabWidget, QWidget

from ras_parallel_runner.engine.qa_details import QaDetails
from ras_parallel_runner.models import PlanDescriptor, PlanJob, PlanQaMetrics, PlanState
from ras_parallel_runner.ui.design import apply_design
from ras_parallel_runner.ui.qa_dialog import PlanQaDialog


@pytest.fixture
def failed_dialog(qapp, tmp_path, monkeypatch):
    hdf = tmp_path / "Model.p01.hdf"
    hdf.touch()
    messages = ["Computation iteration finished for West Overbank Flow Area."] * 1000
    details = QaDetails(
        messages="\n".join(messages),
        log_path=hdf,
        volume=(
            ("Initial volume", "1.234"),
            ("Final volume", "1.234"),
            ("Inflow", "1.234"),
            ("Outflow", "1.234"),
            ("Volume error", "1.234"),
        ),
        diagnostics=(("Maximum iterations", "40"),),
        runtime=(20.0, 3.0, 16.0, 1.0),
        notes=(
            "The HDF has no embedded compute messages.",
            "Could not read HDF unsteady summary: an attribute could not be decoded.",
            "Could not read retained log 'computeMsgs.txt': Permission denied.",
        ),
    )
    monkeypatch.setattr(
        "ras_parallel_runner.ui.qa_dialog.load_qa_details", lambda *args, **kwargs: details
    )
    job = PlanJob(
        PlanDescriptor(
            plan_number="01",
            plan_title=(
                "100-year Existing Conditions – Main River and West Overbank Floodplain, "
                "Base Conditions"
            ),
            short_id="Existing 100yr",
        ),
        state=PlanState.FAILED,
        qa=PlanQaMetrics(
            output_hdf=hdf,
            retained_worker_dir=tmp_path,
            error_count=1,
            max_wsel_error=0.3456,
            summary_message=(
                "Plan did not verify 'Complete Process'. ERROR: Solution went unstable in "
                "West Overbank 2D Flow Area at cell 283 after reaching the maximum number of "
                "iterations at 13:25:00."
            ),
            compute_messages_tail=messages[:40],
        ),
    )
    parent = QWidget()
    apply_design(parent)
    dialog = PlanQaDialog(job, is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.1, parent=parent)
    dialog.show()
    qapp.processEvents()
    try:
        yield dialog
    finally:
        dialog.close()
        parent.deleteLater()


def _assert_reachable(qapp, widget):
    """An item may require scrolling, but it must fit in the visible area."""
    ancestor = widget.parentWidget()
    while ancestor is not None:
        if isinstance(ancestor, QScrollArea):
            ancestor.ensureWidgetVisible(widget)
        ancestor = ancestor.parentWidget()
    qapp.processEvents()
    assert (
        not widget.rect().isEmpty()
        and QRegion(widget.rect()).subtracted(widget.visibleRegion()).isEmpty()
    ), f"{widget.text()} is clipped"


def _select_tab(tabs, title):
    index = next(i for i in range(tabs.count()) if tabs.tabText(i).replace("&&", "&") == title)
    bar = tabs.tabBar()
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=bar.tabRect(index).center())
    assert tabs.currentIndex() == index


@pytest.mark.gui
def test_qa_summary_actions_and_metrics_are_reachable_at_default_size(qapp, failed_dialog):
    for caption in ("Open Workspace", "Open Folder", "Copy Messages", "Close"):
        button = next(b for b in failed_dialog.findChildren(QPushButton) if b.text() == caption)
        assert button.isEnabled()
        _assert_reachable(qapp, button)
    for caption in ("MAX WSEL ERROR", "0.345600 ft"):
        metric = next(lbl for lbl in failed_dialog.findChildren(QLabel) if lbl.text() == caption)
        _assert_reachable(qapp, metric)


@pytest.mark.gui
@pytest.mark.parametrize("title", ["Compute Log", "Volume Accounting", "Runtime & Diagnostics"])
def test_full_qa_details_remain_usable_at_compact_size(qapp, failed_dialog, title):
    dialog = failed_dialog
    dialog.resize(620, 520)
    qapp.processEvents()
    assert dialog.size().toTuple() == (620, 520)
    _select_tab(dialog.tabs, "Full Details")
    _assert_reachable(qapp, dialog.load_details_btn)
    QTest.mouseClick(dialog.load_details_btn, Qt.MouseButton.LeftButton)
    assert QThreadPool.globalInstance().waitForDone(5000)
    qapp.processEvents()
    assert dialog.load_details_btn.text() == "Reload Details"

    views = dialog.tabs.currentWidget().findChild(QTabWidget)
    _select_tab(views, title)
    qapp.processEvents()
    if title == "Compute Log":
        log = dialog.full_messages_edit
        visible_height = log.viewport().visibleRegion().boundingRect().height()
        assert visible_height >= 3 * log.fontMetrics().lineSpacing()
        for button in (dialog.copy_full_log_btn, dialog.next_log_btn):
            assert button.isEnabled()
            _assert_reachable(qapp, button)
        QTest.mouseClick(dialog.next_log_btn, Qt.MouseButton.LeftButton)
        assert dialog.prev_log_btn.isEnabled()
        _assert_reachable(qapp, dialog.prev_log_btn)
    else:
        table = views.currentWidget()
        visible = table.viewport().visibleRegion().boundingRect()
        full_rows = [
            row
            for row in range(table.rowCount())
            if visible.top() <= table.rowViewportPosition(row)
            and table.rowViewportPosition(row) + table.rowHeight(row) <= visible.bottom() + 1
        ]
        assert len(full_rows) >= 3, f"Only {len(full_rows)} readable rows in {title}"
