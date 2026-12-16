"""Detailed hydraulic QA and failure inspector dialog for a single HEC-RAS plan."""

from __future__ import annotations

from concurrent.futures import CancelledError
from html import escape
from pathlib import Path
from threading import Event

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QFontMetrics, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.engine.qa_details import (
    _CELL_MAX_WSEL_ERROR_KEY,
    _CELL_MAX_WSEL_ERROR_LOCATION_KEY,
    QaDetails,
    load_qa_details,
)
from ras_parallel_runner.models import PlanJob, PlanState
from ras_parallel_runner.models.plan import metric_needs_review
from ras_parallel_runner.ui.design import TOKENS, make_font
from ras_parallel_runner.ui.formatting import (
    existing_status_label,
    flow_component_tag,
    format_component_tag,
    format_duration,
    format_volume_error,
    format_wsel,
    is_active_state,
    state_display_label,
    wsel_unit_label,
)
from ras_parallel_runner.ui.icons import icon, pixmap

_LOG_PAGE_CHARS = 48_000


class _DetailsSignals(QObject):
    finished = Signal(object, object, str)


class _DetailsTask(QRunnable):
    """A pool job owns its cancellation flag and communicates only via a queued signal."""

    def __init__(
        self,
        hdf_path: Path | None,
        retained_worker_dir: Path | None,
        plan_number: str,
        project_stem: str | None,
    ) -> None:
        super().__init__()
        self.hdf_path = hdf_path
        self.retained_worker_dir = retained_worker_dir
        self.plan_number = plan_number
        self.project_stem = project_stem
        self.signals = _DetailsSignals()
        self.cancel = Event()

    def run(self) -> None:
        details, error = None, ""
        try:
            details = load_qa_details(
                self.hdf_path,
                retained_worker_dir=self.retained_worker_dir,
                plan_number=self.plan_number,
                project_stem=self.project_stem,
                cancel=self.cancel,
            )
        except CancelledError:
            pass
        except Exception as exc:
            error = f"Could not load plan details: {exc}"
        self.signals.finished.emit(self.cancel, details, error)


class _MiddleElidingLabel(QLabel):
    """Single-line label that elides in the middle so filename/folder context stays clear."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(False)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(0, hint.height())

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: ARG002
        painter = QPainter(self)
        rect = self.contentsRect()
        if rect.width() <= 0 or rect.height() <= 0:
            return
        metrics = QFontMetrics(self.font())
        elided = metrics.elidedText(self.text(), Qt.TextElideMode.ElideMiddle, rect.width())
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.setFont(self.font())
        painter.drawText(rect, int(self.alignment()) | Qt.TextFlag.TextSingleLine, elided)


def _status_visuals(state: PlanState) -> tuple[str, str, str, str, str]:
    """Return ``(human_label, icon_name, fg, bg, border)`` for a plan state."""
    t = TOKENS
    if state is PlanState.COMPLETED:
        return ("Completed cleanly", "circle-check", t.success_fg, t.success_bg, t.success_border)
    if state is PlanState.COMPLETED_WITH_WARNINGS:
        return ("Completed with warnings", "warning", t.notice_fg, t.notice_bg, t.notice_border)
    if state is PlanState.FAILED:
        return ("Failed", "warning", t.danger_fg, t.danger_bg, t.danger_border)
    if state is PlanState.SKIPPED:
        return (
            "Up to date (skipped)",
            "circle-check",
            t.accent_ink,
            t.accent_soft,
            t.accent_soft_border,
        )
    if state is PlanState.CANCELLED:
        return ("Cancelled", "info", t.muted, t.soft_surface, t.border)
    if is_active_state(state):
        return (
            state_display_label(state),
            "info",
            t.accent_ink,
            t.accent_soft,
            t.accent_soft_border,
        )
    return (state_display_label(state), "info", t.muted, t.soft_surface, t.border)


def _human_summary_text(
    job: PlanJob,
    *,
    is_metric: bool,
    max_vol_warn: float,
    max_wsel_warn: float,
) -> str:
    """Produce a concise, human-friendly headline diagnostic for the plan."""
    desc = job.descriptor
    qa = job.qa
    explicit = (qa.summary_message or job.status_message or "").strip()
    if explicit:
        return explicit

    if job.state is PlanState.COMPLETED_WITH_WARNINGS:
        reasons: list[str] = []
        if metric_needs_review(qa.volume_error_pct, max_vol_warn):
            vol_str = format_volume_error(qa.volume_error_pct)
            reasons.append(
                "non-finite volume error" if vol_str == "--"
                else f"volume error {vol_str} exceeded {max_vol_warn:.2f}%"
            )
        if metric_needs_review(qa.max_wsel_error, max_wsel_warn):
            unit = wsel_unit_label(is_metric)
            wsel_str = format_wsel(qa.max_wsel_error, is_metric)
            reasons.append(
                "non-finite max WSEL error" if wsel_str == "--"
                else f"max WSEL error {wsel_str} exceeded {max_wsel_warn:.6g} {unit}"
            )
        if qa.warning_count > 0:
            warning_word = "warning" if qa.warning_count == 1 else "warnings"
            reasons.append(f"{qa.warning_count} compute {warning_word}")
        if reasons:
            return "Finished with warnings: " + "; ".join(reasons) + "."
        return "Completed with hydraulic warnings. Review QA metrics and compute messages below."

    if job.state is PlanState.FAILED:
        return "Plan did not verify 'Complete Process'. Review the compute messages below."
    if job.state is PlanState.COMPLETED:
        return "Verified 'Complete Process' within all hydraulic QA warning thresholds."
    if job.state is PlanState.SKIPPED:
        return "Existing source HDF was already current, so this plan was skipped."
    return f"Existing HDF status: {existing_status_label(desc.existing_status)}."


def _find_diagnostic_hdf(job: PlanJob) -> Path | None:
    """Locate an incomplete/diagnostic HDF from a failed run without falling back to source HDF."""
    if job.qa.output_hdf is not None and job.qa.output_hdf.is_file():
        return job.qa.output_hdf
    retained = job.qa.retained_worker_dir
    if retained is None:
        return None
    desc = job.descriptor
    candidates: list[Path] = []
    if desc.plan_file is not None:
        candidates.append(retained / f"{desc.plan_file.name}.hdf")
    if desc.hdf_file is not None:
        candidates.append(retained / desc.hdf_file.name)
    for candidate in candidates:
        try:
            if candidate.is_file() and not candidate.is_symlink():
                return candidate
        except OSError:
            continue
    try:
        if retained.is_dir():
            for match in sorted(retained.glob(f"*.p{desc.plan_number}.hdf")):
                if match.is_file() and not match.is_symlink():
                    return match
    except OSError:
        return None
    return None


def _resolve_hdf_display(job: PlanJob) -> tuple[str, Path | None]:
    """Return ``(role_label, hdf_path)`` appropriate for the plan's execution state."""
    desc = job.descriptor
    qa = job.qa
    state = job.state

    if state in {PlanState.COMPLETED, PlanState.COMPLETED_WITH_WARNINGS}:
        return ("Output HDF", qa.output_hdf)

    if state is PlanState.SKIPPED:
        return ("Source HDF", qa.output_hdf or desc.hdf_file)

    if state in {PlanState.PENDING, PlanState.QUEUED}:
        if desc.hdf_file is not None:
            return ("Source HDF", desc.hdf_file)
        return ("Output HDF", None)

    if state is PlanState.FAILED:
        diagnostic_hdf = _find_diagnostic_hdf(job)
        if diagnostic_hdf is not None:
            return ("Diagnostic HDF", diagnostic_hdf)
        return ("Output HDF", None)

    # Cancelled or active (preprocessing, staging, running, verifying, consolidating):
    # never imply an old source HDF is output from the current or cancelled run.
    return ("Output HDF", None)


class PlanQaDialog(QDialog):
    """Shows full QA metrics, failure diagnostics, artifact links, and compute messages."""

    def __init__(
        self,
        job: PlanJob,
        *,
        is_metric: bool,
        max_vol_warn: float,
        max_wsel_warn: float,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._job = job
        self._qa = job.qa
        self._is_metric = is_metric
        self._details_cancel: Event | None = None
        self._full_log = ""
        self._log_page = 0
        desc = job.descriptor
        qa = job.qa
        t = TOKENS

        self.setWindowTitle(f"Plan {desc.plan_tag} — QA & Compute Details")
        self.resize(780, 660)
        self.setMinimumSize(620, 520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(10)

        # Header row: plan title + compact metadata + status pill
        status_label, status_icon_name, st_fg, st_bg, st_border = _status_visuals(job.state)

        header_row = QHBoxLayout()
        header_row.setSpacing(12)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)

        self.title_label = QLabel(f"{desc.plan_tag} — {desc.plan_title or 'Untitled plan'}", self)
        self.title_label.setObjectName("sectionTitle")
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setWordWrap(True)
        title_col.addWidget(self.title_label)

        # Reserve wrapped title space for Summary, where the content can scroll.
        compact_title = _MiddleElidingLabel(self.title_label.text(), self)
        compact_title.setObjectName("sectionTitle")
        compact_title.setToolTip(f"<p>{escape(self.title_label.text())}</p>")
        compact_title.hide()
        title_col.addWidget(compact_title)

        geom_tag = format_component_tag("g", desc.geometry_number)
        flow_tag = flow_component_tag(desc)
        cores_lbl = (
            f"Source plan cores: {desc.configured_cores}"
            if desc.configured_cores is not None
            else "Source plan cores: All available"
        )
        meta_parts = [f"{geom_tag} / {flow_tag}", desc.flow_type_label, cores_lbl]
        if desc.short_id:
            meta_parts.insert(0, desc.short_id)
        self.meta_label = QLabel(" · ".join(meta_parts), self)
        self.meta_label.setObjectName("muted")
        self.meta_label.setTextFormat(Qt.TextFormat.PlainText)
        self.meta_label.setWordWrap(True)
        title_col.addWidget(self.meta_label)

        header_row.addLayout(title_col, 1)

        pill = QFrame(self)
        pill.setObjectName("qaStatusPill")
        pill.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        pill.setStyleSheet(
            f"QFrame#qaStatusPill {{"
            f" background-color: {st_bg};"
            f" border: 1px solid {st_border};"
            f" border-radius: 14px;"
            f"}}"
        )
        pill_layout = QHBoxLayout(pill)
        pill_layout.setContentsMargins(10, 4, 12, 4)
        pill_layout.setSpacing(6)

        pill_pm = pixmap(status_icon_name, color=st_fg, size=15)
        if not pill_pm.isNull():
            icon_lbl = QLabel(pill)
            icon_lbl.setPixmap(pill_pm)
            pill_layout.addWidget(icon_lbl)

        pill_text = QLabel(status_label, pill)
        pill_text.setTextFormat(Qt.TextFormat.PlainText)
        pill_text.setStyleSheet(f"color: {st_fg}; font-size: 12px; font-weight: 600;")
        pill_layout.addWidget(pill_text)
        header_row.addWidget(pill, 0, Qt.AlignmentFlag.AlignTop)

        layout.addLayout(header_row)

        self.tabs = QTabWidget(self)
        summary_scroll = QScrollArea(self.tabs)
        summary_scroll.setWidgetResizable(True)
        summary_scroll.setFrameShape(QFrame.Shape.NoFrame)
        summary_scroll.setAccessibleName("QA summary")
        summary_tab = QWidget(summary_scroll)
        summary_layout = QVBoxLayout(summary_tab)
        summary_layout.setContentsMargins(0, 8, 0, 0)
        summary_layout.setSpacing(10)
        summary_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        summary_scroll.setWidget(summary_tab)
        self.tabs.addTab(summary_scroll, "Summary")
        layout.addWidget(self.tabs, 1)

        def update_heading(index: int) -> None:
            is_summary = self.tabs.widget(index) is summary_scroll
            self.title_label.setVisible(is_summary)
            compact_title.setVisible(not is_summary)

        self.tabs.currentChanged.connect(update_heading)

        # Keep the complete diagnostic with the scrollable summary.
        detail_text = _human_summary_text(
            job,
            is_metric=is_metric,
            max_vol_warn=max_vol_warn,
            max_wsel_warn=max_wsel_warn,
        )
        callout = QFrame(summary_tab)
        callout.setObjectName("qaCallout")
        callout.setStyleSheet(
            f"QFrame#qaCallout {{"
            f" background-color: {st_bg};"
            f" border: 1px solid {st_border};"
            f" border-radius: 8px;"
            f"}}"
        )
        callout_layout = QHBoxLayout(callout)
        callout_layout.setContentsMargins(12, 10, 12, 10)
        callout_layout.setSpacing(10)

        callout_pm = pixmap(status_icon_name, color=st_fg, size=18)
        if not callout_pm.isNull():
            callout_icon = QLabel(callout)
            callout_icon.setPixmap(callout_pm)
            callout_layout.addWidget(callout_icon, 0, Qt.AlignmentFlag.AlignTop)

        self.summary_label = QLabel(detail_text, callout)
        self.summary_label.setTextFormat(Qt.TextFormat.PlainText)
        self.summary_label.setWordWrap(True)
        self.summary_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        self.summary_label.setStyleSheet(
            f"color: {st_fg}; font-size: 13px; font-weight: 500; background: transparent;"
        )
        callout_layout.addWidget(self.summary_label, 1)
        summary_layout.addWidget(callout)

        # Organized Hydraulic QA & Runtime metrics card
        metrics_card = QFrame(summary_tab)
        metrics_card.setObjectName("surface")
        metrics_vbox = QVBoxLayout(metrics_card)
        metrics_vbox.setContentsMargins(14, 12, 14, 12)
        metrics_vbox.setSpacing(10)

        qa_grid = QGridLayout()
        qa_grid.setContentsMargins(0, 0, 0, 0)
        qa_grid.setHorizontalSpacing(14)
        qa_grid.setVerticalSpacing(4)

        vol_warn = metric_needs_review(qa.volume_error_pct, max_vol_warn)
        wsel_warn = metric_needs_review(qa.max_wsel_error, max_wsel_warn)
        unit = wsel_unit_label(is_metric)

        verified_val = "Verified" if qa.completion_verified else "Not verified"
        verified_color = (
            t.success_fg
            if qa.completion_verified
            else (t.danger_fg if job.state is PlanState.FAILED else t.muted)
        )
        msg_color = (
            t.danger_fg
            if qa.error_count > 0
            else (t.notice_fg if qa.warning_count > 0 else t.ink)
        )

        qa_items = [
            (
                "COMPLETION",
                verified_val,
                "Complete Process" if qa.completion_verified else "Incomplete",
                verified_color,
            ),
            (
                "VOLUME ERROR",
                format_volume_error(qa.volume_error_pct),
                f"Limit ≤ {max_vol_warn:.2f}%",
                t.notice_fg if vol_warn else t.ink,
            ),
            (
                "MAX WSEL ERROR",
                format_wsel(qa.max_wsel_error, is_metric),
                f"Limit ≤ {max_wsel_warn:.6g} {unit}",
                t.notice_fg if wsel_warn else t.ink,
            ),
            (
                "DIAGNOSTICS",
                f"{qa.warning_count} warn · {qa.error_count} err",
                "HDF compute log",
                msg_color,
            ),
        ]
        for col, (label, value, hint, color) in enumerate(qa_items):
            cell = self._build_metric_cell(label, value, hint, color)
            if label == "MAX WSEL ERROR":
                self._wsel_metric_cell = cell
                self.cell_max_wsel_label = QLabel("", cell)
                self.cell_max_wsel_label.setObjectName("cellMaxWsel")
                self.cell_max_wsel_label.setTextFormat(Qt.TextFormat.PlainText)
                self.cell_max_wsel_label.setWordWrap(True)
                self.cell_max_wsel_label.setStyleSheet(
                    f"color: {t.ink_secondary}; font-size: 11px; font-weight: 600;"
                )
                self.cell_max_wsel_label.setVisible(False)
                cell_layout = cell.layout()
                if cell_layout is not None:
                    cell_layout.addWidget(self.cell_max_wsel_label)
            qa_grid.addWidget(cell, 0, col, Qt.AlignmentFlag.AlignTop)
            qa_grid.setColumnStretch(col, 1)
        metrics_vbox.addLayout(qa_grid)

        divider = QFrame(metrics_card)
        divider.setFrameShape(QFrame.Shape.HLine)
        divider.setFixedHeight(1)
        divider.setStyleSheet(f"background-color: {t.divider}; border: none;")
        metrics_vbox.addWidget(divider)

        timing_row = QHBoxLayout()
        timing_row.setContentsMargins(0, 0, 0, 0)
        timing_row.setSpacing(16)
        timing_pairs = [
            ("Wall", format_duration(qa.wall_seconds if qa.wall_seconds > 0 else None)),
            ("Solver", format_duration(qa.solver_seconds)),
            ("GeomPre", format_duration(qa.geompre_seconds)),
            ("Prior", format_duration(desc.prior_runtime_seconds)),
        ]
        for label, value in timing_pairs:
            pair = QLabel(
                f"<span style='color:{t.muted};'>{label}:</span> "
                f"<span style='color:{t.ink}; font-weight:600;'>{value}</span>",
                metrics_card,
            )
            pair.setStyleSheet("font-size: 12px; background: transparent;")
            timing_row.addWidget(pair)
        timing_row.addStretch(1)
        metrics_vbox.addLayout(timing_row)

        summary_layout.addWidget(metrics_card)

        # Diagnostic files & workspaces card
        files_card = QFrame(summary_tab)
        files_card.setObjectName("surface")
        files_layout = QVBoxLayout(files_card)
        files_layout.setContentsMargins(14, 10, 14, 10)
        files_layout.setSpacing(8)
        files_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)

        files_title = QLabel("Files & Workspaces", files_card)
        files_title.setObjectName("fieldLabel")
        files_layout.addWidget(files_title)

        hdf_role, hdf_path = _resolve_hdf_display(job)
        self._hdf_path = hdf_path
        files_layout.addWidget(
            self._build_path_row(hdf_role, hdf_path, "Open Folder", is_file_hint=True)
        )
        files_layout.addWidget(
            self._build_path_row(
                "Retained Worker",
                qa.retained_worker_dir,
                "Open Workspace",
                is_file_hint=False,
            )
        )
        summary_layout.addWidget(files_card)

        # Compute messages tail
        msg_header = QHBoxLayout()
        msg_header.setContentsMargins(2, 2, 0, 0)
        msg_header.setSpacing(8)

        msg_label = QLabel("Compute Messages", summary_tab)
        msg_label.setObjectName("fieldLabel")
        msg_header.addWidget(msg_label)

        line_count = len(qa.compute_messages_tail)
        line_word = "line" if line_count == 1 else "lines"
        count_hint = QLabel(
            f"{line_count} {line_word}" if line_count else "No messages recorded",
            summary_tab,
        )
        count_hint.setObjectName("small")
        msg_header.addWidget(count_hint)
        msg_header.addStretch(1)

        self.copy_msgs_btn = QPushButton("Copy Messages", summary_tab)
        self.copy_msgs_btn.setObjectName("secondary")
        copy_icon = icon("log", color=t.muted, size=15)
        if not copy_icon.isNull():
            self.copy_msgs_btn.setIcon(copy_icon)
            self.copy_msgs_btn.setIconSize(QSize(15, 15))
        self.copy_msgs_btn.clicked.connect(self._copy_messages)
        msg_header.addWidget(self.copy_msgs_btn)
        summary_layout.addLayout(msg_header)

        self.messages_edit = QPlainTextEdit(summary_tab)
        self.messages_edit.setObjectName("qaMessages")
        self.messages_edit.setReadOnly(True)
        self.messages_edit.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.messages_edit.setFont(make_font(pixel_size=12, monospace=True))
        self.messages_edit.setAccessibleName("Plan compute messages tail")
        self.messages_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.messages_edit.setMinimumHeight(110)
        self.messages_edit.setStyleSheet(
            f"QPlainTextEdit#qaMessages {{"
            f" background-color: {t.surface};"
            f" color: {t.ink_secondary};"
            f" border: 1px solid {t.border};"
            f" border-radius: 8px;"
            f" padding: 8px 10px;"
            f" font-family: '{t.mono_family}', 'Consolas', monospace;"
            f" font-size: 12px;"
            f"}}"
        )
        if qa.compute_messages_tail:
            self.messages_edit.setPlainText("\n".join(qa.compute_messages_tail))
        else:
            self.messages_edit.setPlainText("(No compute messages recorded for this plan yet.)")
        summary_layout.addWidget(self.messages_edit, 1)
        self._build_details_tab()

        # Footer action row
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 2, 0, 0)
        footer.addStretch(1)

        close_btn = QPushButton("Close", self)
        close_btn.setObjectName("secondary")
        close_btn.setDefault(True)
        close_btn.clicked.connect(self.accept)
        footer.addWidget(close_btn)
        layout.addLayout(footer)

    def _build_details_tab(self) -> None:
        page = QWidget(self.tabs)
        self.tabs.addTab(page, "Full Details")
        layout = QVBoxLayout(page)
        row = QHBoxLayout()
        self.load_details_btn = QPushButton("Load Details", page)
        self.load_details_btn.clicked.connect(self._load_details)
        self.load_details_btn.setAutoDefault(False)
        self.cancel_details_btn = QPushButton("Cancel Load", page)
        self.cancel_details_btn.clicked.connect(self._cancel_details)
        self.cancel_details_btn.setAutoDefault(False)
        self.cancel_details_btn.setEnabled(False)
        row.addWidget(self.load_details_btn)
        row.addWidget(self.cancel_details_btn)
        row.addStretch(1)
        layout.addLayout(row)

        qa = self._job.qa
        self._retained_log_dir = (
            qa.retained_worker_dir if self._job.state is PlanState.FAILED else None
        )
        available = self._hdf_path is not None or self._retained_log_dir is not None
        self.load_details_btn.setEnabled(available)
        status_scroll = self._details_status_scroll = QScrollArea(page)
        status_scroll.setFrameShape(QFrame.Shape.NoFrame)
        status_scroll.setWidgetResizable(True)
        status_scroll.setAccessibleName("Plan details status and notes")
        self.details_status = QLabel(
            "Load the full log and hydraulic details from disk."
            if available else "No HDF or retained failed worker is available for this plan.",
            status_scroll,
        )
        self.details_status.setTextFormat(Qt.TextFormat.PlainText)
        self.details_status.setWordWrap(True)
        self.details_status.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.details_status.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard
        )
        # Notes have their own viewport so longer diagnostics cannot squeeze the results.
        status_scroll.setFixedHeight(2 * self.details_status.fontMetrics().lineSpacing())
        status_scroll.setWidget(self.details_status)
        layout.addWidget(status_scroll)

        detail_views = QTabWidget(page)
        layout.addWidget(detail_views, 1)
        log_page = QWidget(detail_views)
        detail_views.addTab(log_page, "Compute Log")
        log_layout = QVBoxLayout(log_page)
        self.log_source = _MiddleElidingLabel("No full log loaded.", log_page)
        log_layout.addWidget(self.log_source)
        self.full_messages_edit = QPlainTextEdit(log_page)
        self.full_messages_edit.setReadOnly(True)
        self.full_messages_edit.setFont(make_font(pixel_size=12, monospace=True))
        self.full_messages_edit.setAccessibleName("Full plan compute log")
        log_layout.addWidget(self.full_messages_edit, 1)
        log_controls = QHBoxLayout()
        self.prev_log_btn = QPushButton("Previous Page", log_page)
        self.prev_log_btn.clicked.connect(lambda: self._show_log_page(self._log_page - 1))
        self.next_log_btn = QPushButton("Next Page", log_page)
        self.next_log_btn.clicked.connect(lambda: self._show_log_page(self._log_page + 1))
        self.log_page_label = QLabel(log_page)
        self.copy_full_log_btn = QPushButton("Copy Full Log", log_page)
        self.copy_full_log_btn.clicked.connect(self._copy_full_log)
        for widget in (
            self.prev_log_btn, self.next_log_btn, self.log_page_label, self.copy_full_log_btn
        ):
            log_controls.addWidget(widget)
        log_controls.addStretch(1)
        log_layout.addLayout(log_controls)
        self._show_log_page(0)

        self.volume_table = self._new_details_table(detail_views, "Volume Accounting")
        self._fill_details_table(self.volume_table, (("Volume accounting", "Not loaded"),))
        self.runtime_table = self._new_details_table(detail_views, "Runtime & Diagnostics")
        self._show_runtime()

    @staticmethod
    def _new_details_table(tabs: QTabWidget, title: str) -> QTableWidget:
        table = QTableWidget(0, 2, tabs)
        table.setHorizontalHeaderLabels(("Metric", "Value"))
        table.setColumnWidth(0, 245)
        table.horizontalHeader().setStretchLastSection(True)
        table.verticalHeader().hide()
        table.setWordWrap(False)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setAccessibleName(title)
        tabs.addTab(table, title.replace("&", "&&"))
        return table

    @staticmethod
    def _fill_details_table(table: QTableWidget, rows: tuple[tuple[str, str], ...]) -> None:
        table.setRowCount(len(rows))
        for row, (label, value) in enumerate(rows):
            table.setItem(row, 0, QTableWidgetItem(label))
            item = QTableWidgetItem(value)
            item.setToolTip(value)
            table.setItem(row, 1, item)

    def _show_runtime(self, details: QaDetails | None = None) -> None:
        qa = self._qa
        stages = (
            qa.solver_seconds,
            qa.geompre_seconds,
            qa.unsteady_seconds,
            qa.postprocess_seconds,
        )
        if details is not None:
            stages = tuple(
                loaded if loaded is not None else stored
                for loaded, stored in zip(details.runtime, stages, strict=True)
            )
        timing = (
            qa.wall_seconds if qa.wall_seconds > 0 else None,
            *stages,
            self._job.descriptor.prior_runtime_seconds,
        )
        labels = (
            "Wall", "Solver", "Geometry preprocessor", "Unsteady flow",
            "Post-processing", "Prior runtime",
        )
        rows = tuple(
            (label, f"{seconds:,.6g} s" if seconds is not None else "Unavailable")
            for label, seconds in zip(labels, timing, strict=True)
        )
        if qa.max_iterations is not None:
            rows += (("Maximum iterations (run summary)", str(qa.max_iterations)),)
        if details is not None:
            rows += details.diagnostics
        self._fill_details_table(self.runtime_table, rows)

    @Slot()
    def _load_details(self) -> None:
        desc = self._job.descriptor
        project_stem = desc.plan_file.stem if desc.plan_file else None
        if project_stem is None and desc.hdf_file is not None:
            project_stem = Path(desc.hdf_file.stem).stem
        task = _DetailsTask(self._hdf_path, self._retained_log_dir, desc.plan_number, project_stem)
        self._details_cancel = task.cancel
        self.destroyed.connect(task.cancel.set)
        task.signals.finished.connect(self._details_loaded, Qt.ConnectionType.QueuedConnection)
        self._set_details_status("Loading plan details…")
        self.load_details_btn.setEnabled(False)
        self.cancel_details_btn.setEnabled(True)
        QThreadPool.globalInstance().start(task)

    @Slot()
    def _cancel_details(self) -> None:
        if self._details_cancel is not None:
            self._details_cancel.set()
            self._set_details_status("Cancelling details load…")
            self.cancel_details_btn.setEnabled(False)

    def done(self, result: int) -> None:
        self._cancel_details()
        super().done(result)

    @Slot(object, object, str)
    def _details_loaded(self, cancel: Event, details: QaDetails | None, error: str) -> None:
        if cancel is not self._details_cancel:
            return
        self.destroyed.disconnect(cancel.set)
        self._details_cancel = None
        self.load_details_btn.setEnabled(True)
        self.cancel_details_btn.setEnabled(False)
        if cancel.is_set():
            self._set_details_status("Details load cancelled.")
            return
        if details is None:
            self._set_details_status(error or "No plan details could be loaded.")
            return

        self.load_details_btn.setText("Reload Details")
        self._set_details_status("\n".join(details.notes) or "Plan details loaded.")
        self._full_log = details.messages if details.log_path is not None else ""
        self.log_source.setText(
            f"Log source: {details.log_path}" if details.log_path else "No compute log available."
        )
        self._show_log_page(0)
        self._fill_details_table(
            self.volume_table, details.volume or (("Volume accounting", "Unavailable"),)
        )
        self._show_runtime(details)
        self._update_cell_max_wsel(details)

    def _update_cell_max_wsel(self, details: QaDetails) -> None:
        diag = dict(details.diagnostics)
        value = diag.get(_CELL_MAX_WSEL_ERROR_KEY)
        if not value:
            self.cell_max_wsel_label.clear()
            self.cell_max_wsel_label.setToolTip("")
            self.cell_max_wsel_label.setVisible(False)
            self._wsel_metric_cell.setToolTip("")
            return
        display_value = value if " " in value else f"{value} {wsel_unit_label(self._is_metric)}"
        location = diag.get(_CELL_MAX_WSEL_ERROR_LOCATION_KEY)
        tooltip_lines = [f"2D cell max WSEL error: {display_value}"]
        if location:
            tooltip_lines.append(f"Location: {location}")
        tooltip = "\n".join(tooltip_lines)
        self.cell_max_wsel_label.setText(f"2D cell max: {display_value}")
        self.cell_max_wsel_label.setToolTip(tooltip)
        self.cell_max_wsel_label.setVisible(True)
        self._wsel_metric_cell.setToolTip(tooltip)

    def _set_details_status(self, text: str) -> None:
        self.details_status.setText(text)
        tooltip = escape(text).replace("\n", "<br>")
        self.details_status.setToolTip(f"<p>{tooltip}</p>")
        self._details_status_scroll.verticalScrollBar().setValue(0)

    def _show_log_page(self, page: int) -> None:
        pages = max(1, (len(self._full_log) + _LOG_PAGE_CHARS - 1) // _LOG_PAGE_CHARS)
        if not 0 <= page < pages:
            return
        self._log_page = page
        start = page * _LOG_PAGE_CHARS
        self.full_messages_edit.setPlainText(self._full_log[start : start + _LOG_PAGE_CHARS])
        self.log_page_label.setText(f"Page {page + 1} of {pages}" if self._full_log else "")
        self.prev_log_btn.setEnabled(page > 0)
        self.next_log_btn.setEnabled(page + 1 < pages)
        self.copy_full_log_btn.setEnabled(bool(self._full_log))

    def _copy_full_log(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._full_log)

    def _build_metric_cell(
        self,
        eyebrow: str,
        value: str,
        hint: str,
        value_color: str,
    ) -> QWidget:
        cell = QWidget(self)
        vbox = QVBoxLayout(cell)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(2)

        top = QLabel(eyebrow, cell)
        top.setObjectName("eyebrow")
        top.setTextFormat(Qt.TextFormat.PlainText)
        top.setStyleSheet(f"color: {TOKENS.muted}; font-size: 11px; font-weight: 600;")
        vbox.addWidget(top)

        val = QLabel(value, cell)
        val.setTextFormat(Qt.TextFormat.PlainText)
        val.setStyleSheet(f"color: {value_color}; font-size: 16px; font-weight: 600;")
        vbox.addWidget(val)

        sub = QLabel(hint, cell)
        sub.setObjectName("small")
        sub.setTextFormat(Qt.TextFormat.PlainText)
        sub.setStyleSheet(f"color: {TOKENS.subtle}; font-size: 11px;")
        vbox.addWidget(sub)
        return cell

    def _build_path_row(
        self,
        role_label: str,
        path: Path | None,
        button_label: str,
        *,
        is_file_hint: bool,
    ) -> QWidget:
        t = TOKENS
        row_widget = QWidget(self)
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        row.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)

        icon_name = "file" if is_file_hint else "folder"
        pm = pixmap(icon_name, color=t.muted if path is not None else t.disabled_fg, size=16)
        if not pm.isNull():
            ic_lbl = QLabel(row_widget)
            ic_lbl.setPixmap(pm)
            row.addWidget(ic_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(1)

        if path is not None:
            name_text = path.name or str(path)
            parent_text = str(path.parent) if path.parent != path else str(path)
            primary = _MiddleElidingLabel(f"{role_label}: {name_text}", row_widget)
            primary.setStyleSheet(f"color: {t.ink}; font-size: 13px; font-weight: 600;")
            primary.setToolTip(str(path))
            text_col.addWidget(primary)

            secondary = _MiddleElidingLabel(parent_text, row_widget)
            secondary.setStyleSheet(f"color: {t.muted}; font-size: 11px;")
            secondary.setToolTip(str(path))
            text_col.addWidget(secondary)
        else:
            primary = QLabel(f"{role_label}: None", row_widget)
            primary.setTextFormat(Qt.TextFormat.PlainText)
            primary.setStyleSheet(f"color: {t.muted}; font-size: 13px;")
            text_col.addWidget(primary)

        row.addLayout(text_col, 1)

        open_btn = QPushButton(button_label, row_widget)
        open_btn.setObjectName("secondary")
        folder_icon = icon("folder-open", color=t.muted, size=15)
        if not folder_icon.isNull():
            open_btn.setIcon(folder_icon)
            open_btn.setIconSize(QSize(15, 15))
        target_dir = path.parent if path is not None and (path.is_file() or is_file_hint) else path
        if (
            target_dir is not None
            and not target_dir.exists()
            and path is not None
            and path.exists()
        ):
            target_dir = path if path.is_dir() else path.parent
        open_btn.setEnabled(target_dir is not None and target_dir.exists())
        if target_dir is not None:
            open_btn.setToolTip(f"Open {target_dir}")
            open_btn.clicked.connect(
                lambda _checked=False, p=target_dir: QDesktopServices.openUrl(
                    QUrl.fromLocalFile(str(p))
                )
            )
        row.addWidget(open_btn)
        return row_widget

    def _copy_messages(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.messages_edit.toPlainText())
            self.copy_msgs_btn.setText("Copied")
