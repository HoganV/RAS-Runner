"""Stage page layouts and compact dialogs for the staged MainWindow workflow.

Keeps ``main_window.py`` focused on orchestration, state transitions, engine
wiring, validation, and event handling while housing the visual composition
for:

- ``TableStagePage`` (shared Plans / Monitor / Results canvas hosting ``plan_table``)
- ``SetupStagePage`` (scrollable Run Setup canvas hosting ``resource_panel`` + inline validation)
- ``EngineSettingsDialog`` (``"HEC-RAS installation settings"`` modal dialog)
- ``ProjectDialog`` (compact project path switcher / reload dialog)
- ``WarningsDialog`` (full preflight warning / load error details viewer)
- ``RunLogDialog`` (sizable nonmodal dialog hosting ``LogConsole``)
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, Signal
from PySide6.QtGui import QAction, QFontMetrics, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.ui.design import tokens
from ras_parallel_runner.ui.icons import add_clear_action, icon, pixmap
from ras_parallel_runner.ui.log_console import LogConsole
from ras_parallel_runner.ui.resource_panel import ResourcePanel
from ras_parallel_runner.ui.worker_strip import WorkerStrip


class ElidingLabel(QLabel):
    """Single-line QLabel that elides visually without mutating ``text()``.

    Ensures long Windows/UNC paths or multi-warning messages never widen the
    main window while preserving exact ``text()`` for tooltips and tests.
    """

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        *,
        elide_mode: Qt.TextElideMode = Qt.TextElideMode.ElideRight,
    ) -> None:
        super().__init__(text, parent)
        self._elide_mode = elide_mode
        self.setWordWrap(False)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        hint = super().minimumSizeHint()
        return QSize(0, hint.height())

    def sizeHint(self) -> QSize:  # noqa: N802
        hint = super().sizeHint()
        return QSize(min(hint.width(), 420), hint.height())

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        rect = self.contentsRect()
        fm = QFontMetrics(self.font())
        single_line = " ".join(self.text().split())
        elided = fm.elidedText(single_line, self._elide_mode, max(0, rect.width()))
        painter.setFont(self.font())
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.drawText(rect, int(self.alignment() | Qt.AlignmentFlag.AlignVCenter), elided)
        painter.end()


def _make_metric_pill(parent: QWidget) -> QLabel:
    lbl = QLabel("", parent)
    lbl.setTextFormat(Qt.TextFormat.PlainText)
    lbl.setVisible(False)
    return lbl


def _style_metric_pill(pill: QLabel, bg: str, border: str, fg: str) -> None:
    pill.setStyleSheet(
        f"QLabel {{ background-color: {bg}; border: 1px solid {border}; "
        f"border-radius: 11px; color: {fg}; font-size: 12px; font-weight: 600; "
        f"padding: 3px 8px; }}"
    )


def _style_notice(frame: QFrame, label: QLabel, glyph: QLabel, *, is_error: bool) -> None:
    t = tokens()
    bg, border, fg = (
        (t.danger_bg, t.danger_border, t.danger_fg)
        if is_error
        else (t.notice_bg, t.notice_border, t.notice_fg)
    )
    frame.setStyleSheet(
        f"QFrame#notice {{ background-color: {bg}; "
        f"border: 1px solid {border}; border-radius: 8px; }}"
    )
    label.setStyleSheet(f"QLabel {{ color: {fg}; font-weight: 500; background: transparent; }}")
    glyph.setPixmap(pixmap("warning", color=fg, size=16))


class TableStagePage(QWidget):
    """Shared canvas for ``plans``, ``monitor``, and ``results`` stages.

    Hosts the single ``plan_table`` without reparenting while swapping compact
    stage-specific headers, notices, worker strip, results summary, and toolbar.
    """

    def __init__(
        self,
        plan_table: QTableView,
        worker_strip: WorkerStrip,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.plan_table = plan_table
        self.worker_strip = worker_strip
        self._warning_is_error = False
        self._results_icon: tuple[str, str] | None = None
        self._has_completed_plans = False
        self._has_skipped_warnings = False

        root = QVBoxLayout(self)
        root.setContentsMargins(28, 20, 28, 16)
        root.setSpacing(14)

        # ---- Stage header ----
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(12)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)

        self.page_title = QLabel("Select plans", self)
        self.page_title.setObjectName("pageTitle")
        title_col.addWidget(self.page_title)

        self.page_subtitle = ElidingLabel("", self, elide_mode=Qt.TextElideMode.ElideMiddle)
        self.page_subtitle.setObjectName("muted")
        title_col.addWidget(self.page_subtitle)

        header_row.addLayout(title_col, 1)

        # Plans-only header right controls
        self.plans_header_controls = QWidget(self)
        ph_layout = QHBoxLayout(self.plans_header_controls)
        ph_layout.setContentsMargins(0, 0, 0, 0)
        ph_layout.setSpacing(8)

        self.unit_badge = QLabel("Units: —", self.plans_header_controls)
        self.unit_badge.setObjectName("softSurface")
        self.unit_badge.setToolTip(
            "Project unit system detected from the HEC-RAS .prj file"
        )
        ph_layout.addWidget(self.unit_badge)

        self.plans_reload_btn = QPushButton("Reload", self.plans_header_controls)
        self.plans_reload_btn.setObjectName("quiet")
        self.plans_reload_btn.setIconSize(QSize(15, 15))
        self.plans_reload_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.plans_reload_btn.setAccessibleName("Reload HEC-RAS project")
        self.plans_reload_btn.setToolTip("Re-read project plans and existing result status (F5)")
        ph_layout.addWidget(self.plans_reload_btn)
        header_row.addWidget(self.plans_header_controls, 0, Qt.AlignmentFlag.AlignVCenter)

        # Monitor/Results header right controls
        self.run_header_controls = QWidget(self)
        rh_layout = QHBoxLayout(self.run_header_controls)
        rh_layout.setContentsMargins(0, 0, 0, 0)
        rh_layout.setSpacing(8)

        self.elapsed_chip = QFrame(self.run_header_controls)
        self.elapsed_chip.setObjectName("elapsedChip")
        ec_layout = QHBoxLayout(self.elapsed_chip)
        ec_layout.setContentsMargins(10, 5, 10, 5)
        ec_layout.setSpacing(6)
        self._clock_icon = QLabel(self.elapsed_chip)
        ec_layout.addWidget(self._clock_icon)
        self.elapsed_label = QLabel("00:00", self.elapsed_chip)
        ec_layout.addWidget(self.elapsed_label)
        rh_layout.addWidget(self.elapsed_chip)

        self.log_btn = QPushButton("Run log", self.run_header_controls)
        self.log_btn.setObjectName("secondary")
        self.log_btn.setIconSize(QSize(15, 15))
        self.log_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.log_btn.setAccessibleName("Open run log")
        self.log_btn.setToolTip("Open the live run log window (Ctrl+L)")
        rh_layout.addWidget(self.log_btn)

        self.open_dest_btn = QPushButton("Open output folder", self.run_header_controls)
        self.open_dest_btn.setObjectName("secondary")
        self.open_dest_btn.setIconSize(QSize(15, 15))
        self.open_dest_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_dest_btn.setAccessibleName("Open finished output folder")
        self.open_dest_btn.setToolTip("Open the destination folder containing finished run outputs")
        rh_layout.addWidget(self.open_dest_btn)

        header_row.addWidget(self.run_header_controls, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header_row)

        # ---- Plans-only compact preflight warning / error notice ----
        self.warnings_notice = QFrame(self)
        self.warnings_notice.setObjectName("notice")
        wn_layout = QHBoxLayout(self.warnings_notice)
        wn_layout.setContentsMargins(14, 9, 10, 9)
        wn_layout.setSpacing(10)

        self.warnings_icon = QLabel(self.warnings_notice)
        wn_layout.addWidget(self.warnings_icon, 0, Qt.AlignmentFlag.AlignVCenter)

        self.warnings_label = ElidingLabel("", self.warnings_notice)
        self.warnings_label.setObjectName("noticeText")
        wn_layout.addWidget(self.warnings_label, 1, Qt.AlignmentFlag.AlignVCenter)

        self.warnings_details_btn = QPushButton("View details", self.warnings_notice)
        self.warnings_details_btn.setObjectName("quiet")
        self.warnings_details_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.warnings_details_btn.setStyleSheet(
            "QPushButton#quiet { font-size: 12px; min-height: 26px; padding: 0px 10px; }"
        )
        self.warnings_details_btn.setAccessibleName("View preflight warning details")
        wn_layout.addWidget(self.warnings_details_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.warnings_notice.setVisible(False)
        root.addWidget(self.warnings_notice)

        # ---- Monitor-only overview progress + live worker strip ----
        self.monitor_section = QWidget(self)
        mon_layout = QVBoxLayout(self.monitor_section)
        mon_layout.setContentsMargins(0, 0, 0, 0)
        mon_layout.setSpacing(10)

        progress_card = QFrame(self.monitor_section)
        progress_card.setObjectName("surface")
        pc_layout = QVBoxLayout(progress_card)
        pc_layout.setContentsMargins(16, 12, 16, 12)
        pc_layout.setSpacing(8)

        pc_top = QHBoxLayout()
        pc_top.setContentsMargins(0, 0, 0, 0)
        pc_top.setSpacing(10)

        self.monitor_progress_title = QLabel("Batch progress", progress_card)
        self.monitor_progress_title.setObjectName("fieldLabel")
        pc_top.addWidget(self.monitor_progress_title)
        pc_top.addStretch(1)

        self.monitor_progress_meta = QLabel("0 / 0 done", progress_card)
        self.monitor_progress_meta.setObjectName("small")
        pc_top.addWidget(self.monitor_progress_meta)
        pc_layout.addLayout(pc_top)

        self.batch_progress_bar = QProgressBar(progress_card)
        self.batch_progress_bar.setRange(0, 1)
        self.batch_progress_bar.setValue(0)
        self.batch_progress_bar.setFormat("0 / 0 done")
        self.batch_progress_bar.setTextVisible(False)
        self.batch_progress_bar.setAccessibleName("Batch progress")
        self.batch_progress_bar.setAccessibleDescription(self.monitor_progress_meta.text())
        pc_layout.addWidget(self.batch_progress_bar)

        mon_layout.addWidget(progress_card)
        self.worker_strip.setParent(self.monitor_section)
        mon_layout.addWidget(self.worker_strip)
        self.monitor_section.setVisible(False)
        root.addWidget(self.monitor_section)

        # ---- Results-only summary banner ----
        self.results_card = QFrame(self)
        self.results_card.setObjectName("surface")
        rc_layout = QVBoxLayout(self.results_card)
        rc_layout.setContentsMargins(16, 12, 16, 12)
        rc_layout.setSpacing(10)

        rc_top = QHBoxLayout()
        rc_top.setContentsMargins(0, 0, 0, 0)
        rc_top.setSpacing(6)

        self.results_status_icon = QLabel(self.results_card)
        self.results_status_icon.setFixedSize(20, 20)
        rc_top.addWidget(self.results_status_icon, 0, Qt.AlignmentFlag.AlignVCenter)

        self.results_headline = QLabel("Batch finished", self.results_card)
        self.results_headline.setObjectName("sectionTitle")
        rc_top.addWidget(self.results_headline, 0, Qt.AlignmentFlag.AlignVCenter)

        rc_top.addStretch(1)

        self.pill_completed = _make_metric_pill(self.results_card)
        self.pill_warnings = _make_metric_pill(self.results_card)
        self.pill_failed = _make_metric_pill(self.results_card)
        self.pill_cancelled = _make_metric_pill(self.results_card)
        self.pill_skipped = _make_metric_pill(self.results_card)
        for pill in (
            self.pill_completed,
            self.pill_warnings,
            self.pill_failed,
            self.pill_cancelled,
            self.pill_skipped,
        ):
            rc_top.addWidget(pill, 0, Qt.AlignmentFlag.AlignVCenter)
        rc_layout.addLayout(rc_top)

        self.manifest_notice = QFrame(self.results_card)
        self.manifest_notice.setObjectName("notice")
        notice = QHBoxLayout(self.manifest_notice)
        notice.setContentsMargins(12, 6, 8, 6)
        self.manifest_icon = QLabel(self.manifest_notice)
        self.manifest_label = ElidingLabel("", self.manifest_notice)
        self.retry_save_btn = QPushButton("Retry saving", self.manifest_notice)
        self.retry_save_btn.setObjectName("secondary")
        self.retry_save_btn.setAccessibleName("Retry saving the final run manifest")
        notice.addWidget(self.manifest_icon)
        notice.addWidget(self.manifest_label, 1)
        notice.addWidget(self.retry_save_btn)
        self.manifest_notice.hide()
        rc_layout.addWidget(self.manifest_notice)

        rc_actions = QHBoxLayout()
        rc_actions.setContentsMargins(0, 0, 0, 0)
        rc_actions.setSpacing(6)

        self.qa_details_btn = QPushButton("View QA details", self.results_card)
        self.qa_details_btn.setObjectName("secondary")
        self.qa_details_btn.setIconSize(QSize(15, 15))
        self.qa_details_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.qa_details_btn.setEnabled(False)
        self.qa_details_btn.setAccessibleName("View QA details for selected plan")
        self.qa_details_btn.setToolTip(
            "Inspect detailed QA metrics for the highlighted plan (or double-click any row)"
        )
        rc_actions.addWidget(self.qa_details_btn)

        rc_actions.addStretch(1)

        self.export_report_btn = QPushButton("Export report", self.results_card)
        self.export_report_btn.setObjectName("secondary")
        self.export_report_btn.setIconSize(QSize(14, 14))
        self.export_report_btn.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.export_report_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.export_report_btn.setEnabled(False)
        self.export_report_btn.setAccessibleName("Export run report")
        self.export_report_btn.setToolTip("Export QA report as CSV or Markdown")
        self.export_report_menu = QMenu(self.export_report_btn)
        self.export_report_btn.clicked.connect(self._popup_export_report_menu)
        rc_actions.addWidget(self.export_report_btn)

        self.resume_unfinished_btn = QPushButton("Resume unfinished", self.results_card)
        self.resume_unfinished_btn.setObjectName("secondary")
        self.resume_unfinished_btn.setIconSize(QSize(15, 15))
        self.resume_unfinished_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.resume_unfinished_btn.setVisible(False)
        self.resume_unfinished_btn.setAccessibleName("Resume unfinished plans from this run")
        self.resume_unfinished_btn.setToolTip(
            "Review failed and cancelled plans in Setup with a fresh working copy"
        )
        rc_actions.addWidget(self.resume_unfinished_btn)

        rc_layout.addLayout(rc_actions)
        self.results_card.setVisible(False)
        root.addWidget(self.results_card)

        # ---- Plans-only selection & filter toolbar ----
        self.plans_toolbar = QWidget(self)
        tb_layout = QHBoxLayout(self.plans_toolbar)
        tb_layout.setContentsMargins(0, 0, 0, 0)
        tb_layout.setSpacing(8)

        self.select_all_btn = QPushButton("All", self.plans_toolbar)
        self.select_all_btn.setObjectName("secondary")
        self.select_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.select_all_btn.setAccessibleName("Select all plans")
        self.select_all_btn.setToolTip("Select every plan in this project")
        tb_layout.addWidget(self.select_all_btn)

        self.select_none_btn = QPushButton("None", self.plans_toolbar)
        self.select_none_btn.setObjectName("quiet")
        self.select_none_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.select_none_btn.setAccessibleName("Clear plan selection")
        self.select_none_btn.setToolTip("Deselect all plans")
        tb_layout.addWidget(self.select_none_btn)

        self.select_more_btn = QPushButton("More", self.plans_toolbar)
        self.select_more_btn.setObjectName("quiet")
        self.select_more_btn.setIconSize(QSize(14, 14))
        self.select_more_btn.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.select_more_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.select_more_btn.setAccessibleName("More plan selection shortcuts")
        self.select_more_menu = QMenu(self.select_more_btn)
        self.act_select_stale = QAction("Stale && Missing", self.select_more_menu)
        self.act_select_failed = QAction("Failed / Incomplete", self.select_more_menu)
        self.act_select_unsteady = QAction("Unsteady only", self.select_more_menu)
        self.act_select_steady = QAction("Steady only", self.select_more_menu)
        self.act_select_from_manifest = QAction("Select from manifest...", self.select_more_menu)
        self.select_more_menu.addAction(self.act_select_stale)
        self.select_more_menu.addAction(self.act_select_failed)
        self.select_more_menu.addAction(self.act_select_unsteady)
        self.select_more_menu.addAction(self.act_select_steady)
        self.select_more_menu.addSeparator()
        self.select_more_menu.addAction(self.act_select_from_manifest)
        self.select_more_btn.clicked.connect(self._popup_select_more_menu)
        tb_layout.addWidget(self.select_more_btn)

        tb_layout.addStretch(1)

        self.plan_filter_edit = QLineEdit(self.plans_toolbar)
        self.plan_filter_edit.setObjectName("search")
        self.plan_filter_edit.setPlaceholderText("Search plans...")
        self._clear_filter_action = add_clear_action(self.plan_filter_edit, "Clear plan search")
        self.plan_filter_edit.setFixedWidth(230)
        self.plan_filter_edit.setAccessibleName("Search plans")
        self._filter_icon = QAction(self.plan_filter_edit)
        self.plan_filter_edit.addAction(self._filter_icon, QLineEdit.ActionPosition.LeadingPosition)
        tb_layout.addWidget(self.plan_filter_edit)

        self.status_filter_combo = QComboBox(self.plans_toolbar)
        self.status_filter_combo.setMinimumWidth(148)
        self.status_filter_combo.setAccessibleName("Filter plans by status")
        self.status_filter_combo.addItem("All plans", "all")
        self.status_filter_combo.addItem("Selected only", "selected")
        self.status_filter_combo.addItem("Stale / Missing", "stale_missing")
        self.status_filter_combo.addItem("Issues", "issues")
        tb_layout.addWidget(self.status_filter_combo)

        root.addWidget(self.plans_toolbar)

        # ---- Plans-only empty filter notice ----
        self.empty_filter_bar = QFrame(self)
        self.empty_filter_bar.setObjectName("softSurface")
        ef_layout = QHBoxLayout(self.empty_filter_bar)
        ef_layout.setContentsMargins(14, 8, 12, 8)
        ef_layout.setSpacing(10)
        ef_label = QLabel("No plans match the current filter.", self.empty_filter_bar)
        ef_label.setObjectName("muted")
        ef_layout.addWidget(ef_label, 1)
        self.clear_filter_btn = QPushButton("Clear filters", self.empty_filter_bar)
        self.clear_filter_btn.setObjectName("secondary")
        self.clear_filter_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_filter_btn.setAccessibleName("Clear plan filters")
        ef_layout.addWidget(self.clear_filter_btn)
        self.empty_filter_bar.setVisible(False)
        root.addWidget(self.empty_filter_bar)

        # ---- Plan table stack (0 = empty state, 1 = live plan table) ----
        self.plan_stack = QStackedWidget(self)
        self.plan_stack.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )

        empty_card = QFrame(self.plan_stack)
        empty_card.setObjectName("surface")
        ec_v = QVBoxLayout(empty_card)
        ec_v.setContentsMargins(32, 32, 32, 32)
        ec_v.addStretch(1)
        self.empty_title_label = QLabel("No plans found in this project", empty_card)
        self.empty_title_label.setObjectName("sectionTitle")
        self.empty_title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ec_v.addWidget(self.empty_title_label)
        self.empty_subtitle_label = QLabel(
            "Verify that the selected .prj file references at least one HEC-RAS plan (.p##).",
            empty_card,
        )
        self.empty_subtitle_label.setObjectName("muted")
        self.empty_subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_subtitle_label.setWordWrap(True)
        ec_v.addWidget(self.empty_subtitle_label)
        ec_v.addStretch(1)
        self.plan_stack.addWidget(empty_card)

        self.plan_table.setParent(self.plan_stack)
        self.plan_table.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self.plan_stack.addWidget(self.plan_table)
        self.plan_stack.setCurrentIndex(0)
        root.addWidget(self.plan_stack, 1)

        self.refresh_theme()

    def refresh_theme(self) -> None:
        """Update stage styles and icons without modifying any stage data."""
        t = tokens()
        self.unit_badge.setStyleSheet(
            f"QLabel {{ background-color: {t.soft_surface}; "
            f"border: 1px solid {t.border}; border-radius: 8px; "
            f"color: {t.ink_secondary}; font-size: 12px; font-weight: 600; "
            f"padding: 5px 10px; }}"
        )
        self.elapsed_chip.setStyleSheet(
            f"QFrame#elapsedChip {{ background-color: {t.soft_surface}; "
            f"border: 1px solid {t.border}; border-radius: 8px; }}"
        )
        self.elapsed_label.setStyleSheet(
            f"QLabel {{ color: {t.ink_secondary}; font-size: 13px; font-weight: 600; }}"
        )
        self._clock_icon.setPixmap(pixmap("clock", color=t.muted, size=14))
        self._filter_icon.setIcon(icon("search", color=t.muted, size=14))
        self._clear_filter_action.setIcon(icon("close", size=15))
        for button, name, color, size in (
            (self.plans_reload_btn, "refresh", t.muted, 15),
            (self.log_btn, "log", t.ink_secondary, 15),
            (self.open_dest_btn, "folder-open", t.ink_secondary, 15),
            (self.qa_details_btn, "info", t.ink_secondary, 15),
            (self.export_report_btn, "chevron-down", t.ink_secondary, 14),
            (self.resume_unfinished_btn, "refresh", t.ink_secondary, 15),
            (self.select_more_btn, "chevron-down", t.muted, 14),
        ):
            button.setIcon(icon(name, color=color, size=size))
        _style_notice(
            self.warnings_notice,
            self.warnings_label,
            self.warnings_icon,
            is_error=self._warning_is_error,
        )
        _style_notice(
            self.manifest_notice, self.manifest_label, self.manifest_icon, is_error=True
        )
        _style_metric_pill(self.pill_warnings, t.notice_bg, t.notice_border, t.notice_fg)
        _style_metric_pill(self.pill_failed, t.danger_bg, t.danger_border, t.danger_fg)
        _style_metric_pill(self.pill_cancelled, t.soft_surface, t.border, t.ink_secondary)
        self._refresh_result_status()

    def _popup_export_report_menu(self) -> None:
        pos = self.export_report_btn.mapToGlobal(
            QPoint(0, self.export_report_btn.height() + 4)
        )
        self.export_report_menu.exec(pos)

    def _popup_select_more_menu(self) -> None:
        pos = self.select_more_btn.mapToGlobal(QPoint(0, self.select_more_btn.height() + 4))
        self.select_more_menu.exec(pos)

    def set_stage(self, stage: str) -> None:
        """Toggle stage-appropriate header, summary, and toolbar controls."""
        in_plans = stage == "plans"
        in_monitor = stage == "monitor"
        in_results = stage == "results"

        if in_plans:
            self.page_title.setText("Select plans")
        elif in_monitor:
            self.page_title.setText("Monitoring run")
        elif in_results:
            self.page_title.setText("Run results")

        self.plans_header_controls.setVisible(in_plans)
        self.run_header_controls.setVisible(in_monitor or in_results)
        self.open_dest_btn.setVisible(in_results)
        self.monitor_section.setVisible(in_monitor)
        self.results_card.setVisible(in_results)
        self.plans_toolbar.setVisible(in_plans)
        if not in_plans:
            self.warnings_notice.setVisible(False)
            self.empty_filter_bar.setVisible(False)

    def set_warning_notice(
        self, text: str, *, is_error: bool = False, visible: bool = True
    ) -> None:
        """Update the compact preflight notice text and semantic tone."""
        self.warnings_label.setText(text)
        self.warnings_label.setToolTip(text)
        if self._warning_is_error != is_error:
            self._warning_is_error = is_error
            _style_notice(
                self.warnings_notice, self.warnings_label, self.warnings_icon, is_error=is_error
            )
        self.warnings_notice.setVisible(visible and bool(text.strip()))

    def set_results_summary(
        self,
        *,
        completed: int,
        warnings: int,
        failed: int,
        cancelled: int,
        skipped: int,
        skipped_with_warnings: int = 0,
    ) -> None:
        """Populate truthful outcome counts and headline on the Results banner."""
        total = completed + warnings + failed + cancelled + skipped
        if total == 0:
            headline = "No plans were executed"
            status_icon = ("info", "muted")
        elif skipped == total and not skipped_with_warnings:
            headline = "1 plan skipped" if total == 1 else f"All {total} plans skipped"
            status_icon = ("info", "muted")
        elif failed > 0 and (completed + warnings) == 0:
            headline = f"Batch failed ({failed} failed)"
            status_icon = ("warning", "danger_fg")
        elif cancelled > 0 and failed == 0 and (completed + warnings) == 0:
            headline = f"Batch cancelled ({cancelled} cancelled)"
            status_icon = ("stop", "muted")
        elif failed > 0:
            noun = "plan" if failed == 1 else "plans"
            headline = f"Finished with {failed} failed {noun}"
            status_icon = ("warning", "danger_fg")
        elif cancelled > 0:
            headline = f"Stopped early ({cancelled} cancelled)"
            status_icon = ("warning", "notice_fg")
        elif skipped_with_warnings:
            count = skipped_with_warnings + warnings
            headline = f"{count} {'plan needs' if count == 1 else 'plans need'} QA review"
            status_icon = ("warning", "notice_fg")
        elif warnings > 0:
            noun = "warning" if warnings == 1 else "warnings"
            headline = f"Completed with {warnings} {noun}"
            status_icon = ("warning", "notice_fg")
        else:
            if skipped:
                headline = f"{completed} completed, {skipped} skipped"
            else:
                headline = "1 plan completed" if total == 1 else f"All {total} plans completed"
            status_icon = ("circle-check", "success_fg")

        self.results_headline.setText(headline)
        self._results_icon = status_icon
        self._has_completed_plans = completed > 0
        self._has_skipped_warnings = skipped_with_warnings > 0
        self._refresh_result_status()

        def _update_pill(pill: QLabel, count: int, label: str, *, always: bool = False) -> None:
            if count > 0 or always:
                pill.setText(f"{count} {label}")
                pill.setVisible(True)
            else:
                pill.setVisible(False)

        _update_pill(self.pill_completed, completed, "completed", always=total > 0)
        _update_pill(self.pill_warnings, warnings, "with warnings")
        _update_pill(self.pill_failed, failed, "failed")
        _update_pill(self.pill_cancelled, cancelled, "cancelled")
        skipped_label = (
            f"skipped ({skipped_with_warnings} with warnings)"
            if skipped_with_warnings else "skipped"
        )
        _update_pill(self.pill_skipped, skipped, skipped_label)
        self.resume_unfinished_btn.setVisible(failed + cancelled > 0)

    def _refresh_result_status(self) -> None:
        t = tokens()
        if self._has_skipped_warnings:
            _style_metric_pill(self.pill_skipped, t.notice_bg, t.notice_border, t.notice_fg)
        else:
            _style_metric_pill(self.pill_skipped, t.soft_surface, t.border, t.ink_secondary)
        if self._has_completed_plans:
            _style_metric_pill(self.pill_completed, t.success_bg, t.success_border, t.success_fg)
        else:
            _style_metric_pill(self.pill_completed, t.soft_surface, t.border, t.ink_secondary)
        if self._results_icon is not None:
            name, color_role = self._results_icon
            self.results_status_icon.setPixmap(
                pixmap(name, color=getattr(t, color_role), size=18)
            )


class SetupStagePage(QWidget):
    """Run Setup canvas hosting inline validation and ``ResourcePanel``."""

    def __init__(
        self,
        resource_panel: ResourcePanel,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("canvas")
        self.resource_panel = resource_panel

        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 20, 28, 16)
        layout.setSpacing(12)

        # Header
        header_col = QVBoxLayout()
        header_col.setContentsMargins(0, 0, 0, 0)
        header_col.setSpacing(2)

        self.page_title = QLabel("Run setup", self)
        self.page_title.setObjectName("pageTitle")
        header_col.addWidget(self.page_title)

        self.page_subtitle = ElidingLabel("", self, elide_mode=Qt.TextElideMode.ElideRight)
        self.page_subtitle.setObjectName("muted")
        header_col.addWidget(self.page_subtitle)
        layout.addLayout(header_col)

        # Inline prerequisite validation banner pinned above ResourcePanel so it is
        # always visible without scrolling whenever Run is disabled.
        self.validation_banner = QFrame(self)
        self.validation_banner.setObjectName("notice")
        vb_layout = QHBoxLayout(self.validation_banner)
        vb_layout.setContentsMargins(14, 10, 12, 10)
        vb_layout.setSpacing(10)

        self._validation_icon = QLabel(self.validation_banner)
        vb_layout.addWidget(self._validation_icon, 0, Qt.AlignmentFlag.AlignTop)

        self.validation_label = QLabel("", self.validation_banner)
        self.validation_label.setObjectName("dangerText")
        self.validation_label.setWordWrap(True)
        vb_layout.addWidget(self.validation_label, 1)

        self.fix_tcu_btn = QPushButton("Open installation settings", self.validation_banner)
        self.fix_tcu_btn.setObjectName("secondary")
        self.fix_tcu_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.fix_tcu_btn.setVisible(False)
        vb_layout.addWidget(self.fix_tcu_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.validation_banner.setVisible(False)
        layout.addWidget(self.validation_banner)

        # ResourcePanel owns its own single internal scroll area.
        self.resource_panel.setParent(self)
        layout.addWidget(self.resource_panel, 1)

        self.refresh_theme()

    def refresh_theme(self) -> None:
        _style_notice(
            self.validation_banner, self.validation_label, self._validation_icon, is_error=True
        )

    def set_validation_message(self, message: str, *, show_engine_action: bool = False) -> None:
        cleaned = message.strip()
        self.validation_label.setText(cleaned)
        self.fix_tcu_btn.setVisible(bool(cleaned) and show_engine_action)
        self.validation_banner.setVisible(bool(cleaned))


class EngineSettingsDialog(QDialog):
    """Modal dialog titled ``"HEC-RAS installation settings"``."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("HEC-RAS installation settings")
        self.setMinimumWidth(520)
        self.setModal(True)

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(16)

        title = QLabel("HEC-RAS installation", self)
        title.setObjectName("sectionTitle")
        root.addWidget(title)

        desc = QLabel(
            "Choose the HEC-RAS executable used to compute plans in parallel. "
            "Terms & Conditions of Use (TCU) must be accepted for the selected version.",
            self,
        )
        desc.setObjectName("muted")
        desc.setWordWrap(True)
        root.addWidget(desc)

        # Installation selector card
        inst_card = QFrame(self)
        inst_card.setObjectName("surface")
        ic_layout = QVBoxLayout(inst_card)
        ic_layout.setContentsMargins(16, 14, 16, 14)
        ic_layout.setSpacing(8)

        lbl = QLabel("Installation", inst_card)
        lbl.setObjectName("fieldLabel")
        ic_layout.addWidget(lbl)

        combo_row = QHBoxLayout()
        combo_row.setSpacing(8)

        self.ras_combo = QComboBox(inst_card)
        self.ras_combo.setMinimumWidth(300)
        self.ras_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.ras_combo.setAccessibleName("HEC-RAS installation selector")
        lbl.setBuddy(self.ras_combo)
        combo_row.addWidget(self.ras_combo, 1)

        self.ras_browse_btn = QPushButton("Browse...", inst_card)
        self.ras_browse_btn.setObjectName("secondary")
        self.ras_browse_btn.setIconSize(QSize(15, 15))
        self.ras_browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.ras_browse_btn.setAccessibleName("Browse for Ras.exe")
        combo_row.addWidget(self.ras_browse_btn)
        ic_layout.addLayout(combo_row)

        root.addWidget(inst_card)

        # TCU status card
        tcu_card = QFrame(self)
        tcu_card.setObjectName("softSurface")
        tc_layout = QHBoxLayout(tcu_card)
        tc_layout.setContentsMargins(16, 12, 16, 12)
        tc_layout.setSpacing(12)

        tcu_text_col = QVBoxLayout()
        tcu_text_col.setSpacing(2)
        tcu_heading = QLabel("Terms & Conditions (TCU)", tcu_card)
        tcu_heading.setObjectName("fieldLabel")
        tcu_text_col.addWidget(tcu_heading)

        self.tcu_detail_label = QLabel("Not checked", tcu_card)
        self.tcu_detail_label.setObjectName("small")
        self.tcu_detail_label.setWordWrap(True)
        tcu_text_col.addWidget(self.tcu_detail_label)
        tc_layout.addLayout(tcu_text_col, 1)

        self.tcu_badge = QPushButton("TCU: Not checked", tcu_card)
        self.tcu_badge.setObjectName("secondary")
        self.tcu_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.tcu_badge.setAccessibleName("HEC-RAS Terms and Conditions status")
        tc_layout.addWidget(self.tcu_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        root.addWidget(tcu_card)

        # Bottom actions
        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.done_btn = QPushButton("Done", self)
        self.done_btn.setObjectName("primary")
        self.done_btn.setDefault(True)
        self.done_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.done_btn.clicked.connect(self.accept)
        btn_row.addWidget(self.done_btn)
        root.addLayout(btn_row)

        self.refresh_theme()

    def refresh_theme(self) -> None:
        self.ras_browse_btn.setIcon(icon("folder-open", color=tokens().muted, size=15))

    def event(self, event: QEvent) -> bool:
        handled = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest:
            # The default minimum height can clip wrapped TCU details when they change.
            layout = self.layout()
            if layout is not None:
                width = max(self.minimumWidth(), layout.totalMinimumSize().width())
                height = layout.totalHeightForWidth(width)
                if height > 0 and height != self.minimumHeight():
                    self.setMinimumHeight(height)
        return handled


def recent_projects_stylesheet() -> str:
    t = tokens()
    return f"""
QPushButton#quiet[welcomeRole="clearRecents"] {{
    font-size: 12px;
    min-height: 26px;
    padding: 0px 8px;
}}

QFrame#surface[welcomeRole="recentList"] {{
    background-color: {t.surface};
    border: 1px solid {t.border};
    border-radius: 10px;
}}

QPushButton#recentProjectRow {{
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: 0px;
    text-align: left;
    padding: 0px;
    min-height: 36px;
}}

QPushButton#recentProjectRow:hover {{
    background-color: {t.quiet_hover};
}}

QPushButton#recentProjectRow:focus {{
    background-color: {t.accent_soft};
    border-color: {t.accent};
    outline: none;
}}

QPushButton#recentProjectRow:pressed {{
    background-color: {t.quiet_pressed};
}}

QPushButton#recentProjectRow:disabled {{
    background-color: transparent;
    border-color: transparent;
}}

QPushButton#recentProjectRow[rowPos="first"] {{
    border-top-left-radius: 9px;
    border-top-right-radius: 9px;
}}

QPushButton#recentProjectRow[rowPos="last"] {{
    border-bottom-left-radius: 9px;
    border-bottom-right-radius: 9px;
}}

QPushButton#recentProjectRow[rowPos="only"] {{
    border-radius: 9px;
}}

QFrame#recentRowDivider {{
    background-color: {t.divider};
    border: none;
    max-height: 1px;
    min-height: 1px;
}}

QLabel#recentProjectName {{
    color: {t.ink};
    font-size: 13px;
    font-weight: 600;
    background: transparent;
}}

QPushButton#recentProjectRow:disabled QLabel#recentProjectName,
QPushButton#recentProjectRow:disabled QLabel#muted {{
    color: {t.disabled_fg};
}}
"""


class RecentProjectRow(QPushButton):
    """Single-click recent project item with file icon, elided path, and chevron."""

    project_selected = Signal(object)

    def __init__(self, path: Path, *, row_position: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._path = path
        self.setObjectName("recentProjectRow")
        self.setProperty("rowPos", row_position)
        self.setAutoDefault(False)
        self.setDefault(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setToolTip(str(path))
        self.setAccessibleName(f"Open recent project {path}")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 4, 14, 4)
        layout.setSpacing(12)

        self._file_icon = QLabel(self)
        self._file_icon.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(self._file_icon, 0, Qt.AlignmentFlag.AlignVCenter)

        for text, role, stretch in (
            (path.name, "recentProjectName", 2),
            (str(path.parent), "muted", 3),
        ):
            label = ElidingLabel(text, self, elide_mode=Qt.TextElideMode.ElideMiddle)
            label.setObjectName(role)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            layout.addWidget(label, stretch)

        self._chevron_icon = QLabel(self)
        self._chevron_icon.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(self._chevron_icon, 0, Qt.AlignmentFlag.AlignVCenter)

        self.clicked.connect(self._emit_selected)
        self.refresh_theme()

    def refresh_theme(self) -> None:
        t = tokens()
        self._file_icon.setPixmap(pixmap("file", color=t.accent, size=16))
        self._chevron_icon.setPixmap(pixmap("chevron-right", color=t.muted, size=16))

    @property
    def project_path(self) -> Path:
        return self._path

    def _emit_selected(self) -> None:
        self.project_selected.emit(self._path)


class ProjectDialog(QDialog):
    """Compact project file switcher holding ``project_edit``, recents, and reload action."""

    recent_project_selected = Signal(object)
    clear_recent_projects_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("HEC-RAS project")
        self.setMinimumWidth(540)
        self.setModal(True)

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(14)

        title = QLabel("Switch or reload project", self)
        title.setObjectName("sectionTitle")
        root.addWidget(title)

        desc = QLabel(
            "Enter or browse to a HEC-RAS project (.prj) file. "
            "Working copy mode preserves the source project.",
            self,
        )
        desc.setObjectName("muted")
        desc.setWordWrap(True)
        root.addWidget(desc)

        field_row = QHBoxLayout()
        field_row.setSpacing(8)

        self.project_edit = QLineEdit(self)
        self.project_edit.setPlaceholderText("Select a HEC-RAS .prj project file...")
        self.project_edit.setAccessibleName("HEC-RAS project file path")
        field_row.addWidget(self.project_edit, 1)

        self.project_browse_btn = QPushButton("Browse...", self)
        self.project_browse_btn.setObjectName("secondary")
        self.project_browse_btn.setIconSize(QSize(15, 15))
        self.project_browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.project_browse_btn.setAccessibleName("Browse for HEC-RAS project file")
        field_row.addWidget(self.project_browse_btn)
        root.addLayout(field_row)

        self._recent_rows: list[RecentProjectRow] = []
        self._recent_section = QWidget(self)
        recent_layout = QVBoxLayout(self._recent_section)
        recent_layout.setContentsMargins(0, 2, 0, 0)
        recent_layout.setSpacing(4)

        recent_header = QHBoxLayout()
        recent_header.setContentsMargins(2, 0, 2, 0)
        recent_header.setSpacing(6)

        recent_heading = QLabel("Recent projects", self._recent_section)
        recent_heading.setObjectName("fieldLabel")
        recent_header.addWidget(recent_heading, 0, Qt.AlignmentFlag.AlignVCenter)
        recent_header.addStretch(1)

        self.clear_recents_btn = QPushButton("Clear list", self._recent_section)
        self.clear_recents_btn.setObjectName("quiet")
        self.clear_recents_btn.setProperty("welcomeRole", "clearRecents")
        self.clear_recents_btn.setAutoDefault(False)
        self.clear_recents_btn.setDefault(False)
        self.clear_recents_btn.setAccessibleName("Clear recent projects")
        self.clear_recents_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_recents_btn.clicked.connect(self.clear_recent_projects_requested.emit)
        recent_header.addWidget(self.clear_recents_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        recent_layout.addLayout(recent_header)

        self._recent_list_frame = QFrame(self._recent_section)
        self._recent_list_frame.setObjectName("surface")
        self._recent_list_frame.setProperty("welcomeRole", "recentList")
        self._recent_list_layout = QVBoxLayout(self._recent_list_frame)
        self._recent_list_layout.setContentsMargins(0, 0, 0, 0)
        self._recent_list_layout.setSpacing(0)
        recent_layout.addWidget(self._recent_list_frame)

        self._recent_section.setVisible(False)
        root.addWidget(self._recent_section)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.reload_btn = QPushButton("Reload current", self)
        self.reload_btn.setObjectName("secondary")
        self.reload_btn.setIconSize(QSize(15, 15))
        self.reload_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reload_btn.setAccessibleName("Reload HEC-RAS project")
        btn_row.addWidget(self.reload_btn)

        btn_row.addStretch(1)

        self.close_btn = QPushButton("Close", self)
        self.close_btn.setObjectName("quiet")
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.close_btn)

        self.load_btn = QPushButton("Open project", self)
        self.load_btn.setObjectName("primary")
        self.load_btn.setDefault(True)
        self.load_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_row.addWidget(self.load_btn)

        root.addLayout(btn_row)

        self.refresh_theme()

    def refresh_theme(self) -> None:
        t = tokens()
        self.project_browse_btn.setIcon(icon("folder-open", color=t.muted, size=15))
        self.reload_btn.setIcon(icon("refresh", color=t.muted, size=15))
        self._recent_section.setStyleSheet(recent_projects_stylesheet())
        for row in self._recent_rows:
            row.refresh_theme()

    def recent_project_rows(self) -> list[RecentProjectRow]:
        return list(self._recent_rows)

    def set_recent_projects(self, paths: Sequence[Path]) -> None:
        while self._recent_list_layout.count():
            item = self._recent_list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        self._recent_rows.clear()

        entries = list(paths)
        self._recent_section.setVisible(bool(entries))

        total = len(entries)
        for index, path in enumerate(entries):
            if total == 1:
                row_pos = "only"
            elif index == 0:
                row_pos = "first"
            elif index == total - 1:
                row_pos = "last"
            else:
                row_pos = "middle"

            row = RecentProjectRow(path, row_position=row_pos, parent=self._recent_list_frame)
            row.project_selected.connect(self.recent_project_selected.emit)
            self._recent_list_layout.addWidget(row)
            self._recent_rows.append(row)

            if index < total - 1:
                divider = QFrame(self._recent_list_frame)
                divider.setObjectName("recentRowDivider")
                self._recent_list_layout.addWidget(divider)


class WarningsDialog(QDialog):
    """Modal details viewer for preflight project warnings or load errors."""

    def __init__(
        self,
        title: str,
        messages: Sequence[str],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumSize(520, 280)
        self.resize(580, 340)

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 18)
        root.setSpacing(12)

        heading = QLabel(title, self)
        heading.setObjectName("sectionTitle")
        root.addWidget(heading)

        viewer = QPlainTextEdit(self)
        viewer.setReadOnly(True)
        viewer.setPlainText("\n\n".join(f"• {msg}" for msg in messages if msg.strip()))
        root.addWidget(viewer, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = QPushButton("Close", self)
        close_btn.setObjectName("primary")
        close_btn.setDefault(True)
        close_btn.clicked.connect(self.accept)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)


class RunLogDialog(QDialog):
    """Sizable nonmodal dialog hosting the live ``LogConsole``."""

    def __init__(self, log_console: LogConsole, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Run log — RAS Parallel Runner")
        self.setModal(False)
        self.setMinimumSize(640, 360)
        self.resize(900, 540)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)

        log_console.setParent(self)
        root.addWidget(log_console, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        close_btn = QPushButton("Close", self)
        close_btn.setObjectName("secondary")
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.hide)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)


def build_footer_divider(parent: QWidget) -> QFrame:
    """Create a subtle vertical divider separating distinct footer action groups."""
    div = QFrame(parent)
    div.setObjectName("footerDivider")
    div.setFixedSize(1, 22)
    return div
