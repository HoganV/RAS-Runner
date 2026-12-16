"""Detailed hydraulic QA and failure inspector dialog for a single HEC-RAS plan."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSize, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QFontMetrics, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.models import PlanJob, PlanState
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

    if job.state is PlanState.COMPLETED_WITH_WARNINGS:
        reasons: list[str] = []
        if qa.volume_error_pct is not None and abs(qa.volume_error_pct) > max_vol_warn:
            vol_str = format_volume_error(qa.volume_error_pct)
            reasons.append(f"volume error {vol_str} exceeded {max_vol_warn:.2f}%")
        if qa.max_wsel_error is not None and qa.max_wsel_error > max_wsel_warn:
            unit = wsel_unit_label(is_metric)
            reasons.append(
                f"max WSEL error {format_wsel(qa.max_wsel_error, is_metric)} "
                f"exceeded {max_wsel_warn:.3g} {unit}"
            )
        if qa.warning_count > 0:
            warning_word = "warning" if qa.warning_count == 1 else "warnings"
            reasons.append(f"{qa.warning_count} compute {warning_word}")
        if explicit:
            return explicit
        if reasons:
            return "Finished with warnings: " + "; ".join(reasons) + "."
        return "Completed with hydraulic warnings. Review QA metrics and compute messages below."

    if explicit:
        return explicit
    if job.state is PlanState.FAILED:
        return "Plan did not verify 'Complete Process'. Review the compute messages below."
    if job.state is PlanState.COMPLETED:
        return "Verified 'Complete Process' within all hydraulic QA warning thresholds."
    if job.state is PlanState.SKIPPED:
        return "Existing source HDF was already current, so this plan was skipped."
    return f"Existing HDF status: {existing_status_label(desc.existing_status)}."


def _find_diagnostic_hdf(job: PlanJob) -> Path | None:
    """Locate an incomplete/diagnostic HDF from a failed run without falling back to source HDF."""
    if job.qa.output_hdf is not None:
        return job.qa.output_hdf
    retained = job.qa.retained_worker_dir
    if retained is None:
        return None
    desc = job.descriptor
    candidates: list[Path] = []
    if desc.plan_file is not None:
        candidates.append(retained / f"{desc.plan_file.stem}.p{desc.plan_number}.hdf")
    if desc.hdf_file is not None:
        candidates.append(retained / desc.hdf_file.name)
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    try:
        if retained.is_dir():
            for match in sorted(retained.glob(f"*.p{desc.plan_number}.hdf")):
                if match.is_file():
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

        # Prominent semantic summary callout (wraps and scrolls cleanly for long errors)
        detail_text = _human_summary_text(
            job,
            is_metric=is_metric,
            max_vol_warn=max_vol_warn,
            max_wsel_warn=max_wsel_warn,
        )
        callout = QFrame(self)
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

        summary_scroll = QScrollArea(callout)
        summary_scroll.setWidgetResizable(True)
        summary_scroll.setFrameShape(QFrame.Shape.NoFrame)
        summary_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        summary_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        self.summary_label = QLabel(detail_text, summary_scroll)
        self.summary_label.setTextFormat(Qt.TextFormat.PlainText)
        self.summary_label.setWordWrap(True)
        self.summary_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.summary_label.setStyleSheet(
            f"color: {st_fg}; font-size: 13px; font-weight: 500; background: transparent;"
        )
        summary_scroll.setWidget(self.summary_label)

        # Keep short summaries compact, show 2-4 line warnings cleanly, and scroll very long errors.
        estimated_lines = max(1, detail_text.count("\n") + (len(detail_text) // 84) + 1)
        scroll_height = min(92, max(24, estimated_lines * 19 + 6))
        summary_scroll.setFixedHeight(scroll_height)
        callout_layout.addWidget(summary_scroll, 1)
        layout.addWidget(callout)

        # Organized Hydraulic QA & Runtime metrics card
        metrics_card = QFrame(self)
        metrics_card.setObjectName("surface")
        metrics_vbox = QVBoxLayout(metrics_card)
        metrics_vbox.setContentsMargins(14, 12, 14, 12)
        metrics_vbox.setSpacing(10)

        qa_grid = QGridLayout()
        qa_grid.setContentsMargins(0, 0, 0, 0)
        qa_grid.setHorizontalSpacing(14)
        qa_grid.setVerticalSpacing(4)

        vol_warn = qa.volume_error_pct is not None and abs(qa.volume_error_pct) > max_vol_warn
        wsel_warn = qa.max_wsel_error is not None and qa.max_wsel_error > max_wsel_warn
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
                f"Limit ≤ {max_wsel_warn:.3g} {unit}",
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
            qa_grid.addWidget(self._build_metric_cell(label, value, hint, color), 0, col)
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

        layout.addWidget(metrics_card)

        # Diagnostic files & workspaces card
        files_card = QFrame(self)
        files_card.setObjectName("surface")
        files_layout = QVBoxLayout(files_card)
        files_layout.setContentsMargins(14, 10, 14, 10)
        files_layout.setSpacing(8)

        files_title = QLabel("Files & Workspaces", files_card)
        files_title.setObjectName("fieldLabel")
        files_layout.addWidget(files_title)

        hdf_role, hdf_path = _resolve_hdf_display(job)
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
        layout.addWidget(files_card)

        # Compute messages tail
        msg_header = QHBoxLayout()
        msg_header.setContentsMargins(2, 2, 0, 0)
        msg_header.setSpacing(8)

        msg_label = QLabel("Compute Messages", self)
        msg_label.setObjectName("fieldLabel")
        msg_header.addWidget(msg_label)

        line_count = len(qa.compute_messages_tail)
        line_word = "line" if line_count == 1 else "lines"
        count_hint = QLabel(
            f"{line_count} {line_word}" if line_count else "No messages recorded",
            self,
        )
        count_hint.setObjectName("small")
        msg_header.addWidget(count_hint)
        msg_header.addStretch(1)

        self.copy_msgs_btn = QPushButton("Copy Messages", self)
        self.copy_msgs_btn.setObjectName("secondary")
        copy_icon = icon("log", color=t.muted, size=15)
        if not copy_icon.isNull():
            self.copy_msgs_btn.setIcon(copy_icon)
            self.copy_msgs_btn.setIconSize(QSize(15, 15))
        self.copy_msgs_btn.clicked.connect(self._copy_messages)
        msg_header.addWidget(self.copy_msgs_btn)
        layout.addLayout(msg_header)

        self.messages_edit = QPlainTextEdit(self)
        self.messages_edit.setObjectName("qaMessages")
        self.messages_edit.setReadOnly(True)
        self.messages_edit.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self.messages_edit.setFont(make_font(pixel_size=12, monospace=True))
        self.messages_edit.setAccessibleName("Plan compute messages tail")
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
        layout.addWidget(self.messages_edit, 1)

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
