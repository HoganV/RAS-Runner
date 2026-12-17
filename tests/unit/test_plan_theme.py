"""Regression coverage for appearance switching in the staged plan table."""

import pytest
from PySide6.QtCore import QItemSelectionModel, QPoint, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QTableView, QWidget

from ras_parallel_runner.models import ExistingResultStatus, PlanDescriptor, PlanState
from ras_parallel_runner.ui.design import apply_design, tokens
from ras_parallel_runner.ui.formatting import existing_result_color
from ras_parallel_runner.ui.plan_table_model import (
    PLAN_NUMBER_ROLE,
    PROGRESS_DATA_ROLE,
    PlanFilterProxyModel,
    PlanTableModel,
)
from ras_parallel_runner.ui.plan_view import configure_plan_table, refresh_plan_table_theme

pytestmark = pytest.mark.gui


def test_refresh_repaints_without_reconfiguring_live_table(qapp) -> None:
    previous_dark = tokens().dark
    window = QWidget()
    table = QTableView(window)
    source = PlanTableModel(table)
    source.set_plans([
        PlanDescriptor(
            f"{i:02}", plan_title=f"Basin {i}", existing_status=ExistingResultStatus.STALE
        )
        for i in range(18)
    ])
    proxy = PlanFilterProxyModel(table)
    proxy.setSourceModel(source)
    proxy.set_text_filter("Basin")
    table.setModel(proxy)
    table.setSortingEnabled(True)
    configure_plan_table(table, "monitor")
    table.sortByColumn(source.COL_TITLE, Qt.SortOrder.AscendingOrder)
    table.resize(620, 235)
    window.resize(table.size())
    table.setColumnWidth(source.COL_PROGRESS, 247)
    selection = table.selectionModel()
    selection.setCurrentIndex(
        proxy.index(3, source.COL_PLAN),
        QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
    )
    table.scrollTo(selection.currentIndex(), QTableView.ScrollHint.PositionAtTop)
    delegate = table.itemDelegateForColumn(source.COL_PROGRESS)
    header = table.horizontalHeader()
    number = selection.currentIndex().data(PLAN_NUMBER_ROLE)
    job = source.job_for_plan(number)
    assert job is not None
    job.state = PlanState.RUNNING
    job.progress_percent = 46.0
    progress_index = source.index(source.all_jobs().index(job), source.COL_PROGRESS)
    payload = progress_index.data(PROGRESS_DATA_ROLE)
    existing_cell = source.index(progress_index.row(), source.COL_EXISTING)
    changed = []
    source.dataChanged.connect(lambda *_: changed.append("data"))
    source.modelReset.connect(lambda: changed.append("reset"))
    selection.selectionChanged.connect(lambda *_: changed.append("selection"))

    try:
        apply_design(window, dark=False)
        refresh_plan_table_theme(table)
        window.show()
        qapp.processEvents()
        # Sample inside the selected row, away from text, focus ring, and accent bar.
        cell = table.visualRect(selection.currentIndex())
        sample = (cell.topLeft() + QPoint(8, cell.height() // 2)) * table.devicePixelRatioF()
        light_pixel = table.viewport().grab().toImage().pixelColor(sample)
        assert light_pixel in (QColor(tokens().accent_soft), QColor(tokens().inactive_selection))
        scroll = table.verticalScrollBar().value()

        apply_design(window, dark=True)
        refresh_plan_table_theme(table)
        qapp.processEvents()
        dark_pixel = table.viewport().grab().toImage().pixelColor(sample)
        assert dark_pixel in (QColor(tokens().accent_soft), QColor(tokens().inactive_selection))
        assert dark_pixel != light_pixel
        assert existing_cell.data(Qt.ItemDataRole.ForegroundRole).color() == QColor(
            existing_result_color(ExistingResultStatus.STALE, tokens())
        )
        assert table.selectionModel() is selection
        assert selection.currentIndex().data(PLAN_NUMBER_ROLE) == number
        assert [index.data(PLAN_NUMBER_ROLE) for index in selection.selectedRows()] == [number]
        assert table.itemDelegateForColumn(source.COL_PROGRESS) is delegate
        assert table.horizontalHeader() is header
        assert header.sortIndicatorSection() == source.COL_TITLE
        assert header.sortIndicatorOrder() is Qt.SortOrder.AscendingOrder
        assert table.columnWidth(source.COL_PROGRESS) == 247
        assert table.isColumnHidden(source.COL_EXISTING)
        assert table.verticalScrollBar().value() == scroll
        assert progress_index.data(PROGRESS_DATA_ROLE) == payload
        assert not changed
    finally:
        apply_design(window, dark=previous_dark)
        window.close()
