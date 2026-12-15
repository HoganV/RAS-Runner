"""Detailed hydraulic QA and failure inspector dialog for a single HEC-RAS plan."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.models import PlanJob, PlanState
from ras_parallel_runner.ui.formatting import (
    existing_status_label,
    format_component_tag,
    format_duration,
    format_volume_error,
    format_wsel,
    state_display_label,
    state_palette,
    wsel_unit_label,
)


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

        self.setWindowTitle(f"Plan {desc.plan_tag} — QA & Compute Details")
        self.resize(760, 600)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        # Header banner
        from ras_parallel_runner.ui.theme import is_dark_palette

        fg, bg = state_palette(job.state, dark=is_dark_palette(self))
        banner = QFrame(self)
        banner.setFrameShape(QFrame.Shape.StyledPanel)
        banner.setStyleSheet(
            f"QFrame {{ background-color: {bg}; border: 1px solid {fg}; border-radius: 5px; }}"
        )
        banner_layout = QVBoxLayout(banner)
        banner_layout.setContentsMargins(12, 8, 12, 8)
        banner_layout.setSpacing(4)

        title_lbl = QLabel(
            f"{desc.plan_tag} — {desc.plan_title or '(untitled plan)'}  "
            f"[{state_display_label(job.state)}]",
            banner,
        )
        title_lbl.setStyleSheet(f"font-weight: 700; font-size: 13px; color: {fg}; border: none;")
        banner_layout.addWidget(title_lbl)

        detail_text = qa.summary_message or job.status_message
        if not detail_text:
            if job.state is PlanState.FAILED:
                detail_text = (
                    "Plan did not verify 'Complete Process'. Inspect compute messages below."
                )
            elif job.state is PlanState.COMPLETED:
                detail_text = "Verified Complete Process with clean hydraulic QA thresholds."
            else:
                detail_text = (
                    f"Existing HDF status: {existing_status_label(desc.existing_status)}"
                )

        self.summary_label = QLabel(detail_text, banner)
        self.summary_label.setWordWrap(True)
        self.summary_label.setStyleSheet(f"color: {fg}; border: none;")
        banner_layout.addWidget(self.summary_label)
        layout.addWidget(banner)

        # Side-by-side plan metadata & hydraulic QA metrics
        metrics_row = QHBoxLayout()
        metrics_row.setSpacing(10)

        meta_group = QGroupBox("Plan Metadata", self)
        meta_form = QFormLayout(meta_group)
        meta_form.setSpacing(6)
        meta_form.addRow("Plan:", QLabel(desc.plan_tag, meta_group))
        meta_form.addRow("Short ID:", QLabel(desc.short_id or "--", meta_group))
        meta_form.addRow(
            "Geometry / Flow:",
            QLabel(
                f"{format_component_tag('g', desc.geometry_number)} / "
                f"{format_component_tag('f' if desc.is_steady else 'u', desc.flow_number)} "
                f"({desc.flow_type_label})",
                meta_group,
            ),
        )
        cores_lbl = (
            str(desc.configured_cores) if desc.configured_cores is not None else "All Available"
        )
        meta_form.addRow("File Core Setting:", QLabel(cores_lbl, meta_group))
        meta_form.addRow(
            "Prior Runtime:", QLabel(format_duration(desc.prior_runtime_seconds), meta_group)
        )
        metrics_row.addWidget(meta_group, 1)

        qa_group = QGroupBox("Hydraulic QA & Runtime", self)
        qa_form = QFormLayout(qa_group)
        qa_form.setSpacing(6)

        verified_text = "Yes (Complete Process)" if qa.completion_verified else "No"
        qa_form.addRow("Completion Verified:", QLabel(verified_text, qa_group))
        qa_form.addRow(
            "Wall / Solver / GeomPre:",
            QLabel(
                f"{format_duration(qa.wall_seconds if qa.wall_seconds > 0 else None)} / "
                f"{format_duration(qa.solver_seconds)} / {format_duration(qa.geompre_seconds)}",
                qa_group,
            ),
        )
        qa_form.addRow(
            f"Volume Error (≤ {max_vol_warn:.2f}%):",
            QLabel(format_volume_error(qa.volume_error_pct), qa_group),
        )
        unit = wsel_unit_label(is_metric)
        qa_form.addRow(
            f"Max WSEL Error (≤ {max_wsel_warn:.3g} {unit}):",
            QLabel(format_wsel(qa.max_wsel_error, is_metric), qa_group),
        )
        qa_form.addRow(
            "Warnings / Errors:",
            QLabel(f"{qa.warning_count} warning(s), {qa.error_count} error(s)", qa_group),
        )
        metrics_row.addWidget(qa_group, 1)

        layout.addLayout(metrics_row)

        # Artifacts group
        artifacts_group = QGroupBox("Artifacts & Workspaces", self)
        art_layout = QFormLayout(artifacts_group)
        art_layout.setSpacing(6)

        hdf_path = qa.output_hdf or desc.hdf_file
        art_layout.addRow(
            "Output HDF:",
            self._build_path_row(hdf_path, "Open HDF Folder"),
        )
        art_layout.addRow(
            "Retained Worker:",
            self._build_path_row(qa.retained_worker_dir, "Open Failed Workspace"),
        )
        layout.addWidget(artifacts_group)

        # Compute messages tail
        msg_header = QHBoxLayout()
        msg_label = QLabel("HDF Compute Messages Tail", self)
        msg_label.setStyleSheet("font-weight: 600;")
        msg_header.addWidget(msg_label)
        msg_header.addStretch(1)

        self.copy_msgs_btn = QPushButton("Copy Messages", self)
        self.copy_msgs_btn.clicked.connect(self._copy_messages)
        msg_header.addWidget(self.copy_msgs_btn)
        layout.addLayout(msg_header)

        self.messages_edit = QPlainTextEdit(self)
        self.messages_edit.setReadOnly(True)
        mono = QFont("Consolas", 9)
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self.messages_edit.setFont(mono)
        self.messages_edit.setAccessibleName("Plan compute messages tail")
        if qa.compute_messages_tail:
            self.messages_edit.setPlainText("\n".join(qa.compute_messages_tail))
        else:
            self.messages_edit.setPlainText("(No compute messages recorded for this plan yet.)")
        layout.addWidget(self.messages_edit, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        layout.addWidget(buttons)

    def _build_path_row(self, path: Path | None, button_label: str) -> QWidget:
        row_widget = QWidget(self)
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)

        text = str(path) if path is not None else "(none)"
        lbl = QLabel(text, row_widget)
        lbl.setTextInteractionFlags(
            lbl.textInteractionFlags() | lbl.textInteractionFlags().TextSelectableByMouse
        )
        row.addWidget(lbl, 1)

        open_btn = QPushButton(button_label, row_widget)
        target_dir = path.parent if path is not None and path.is_file() else path
        open_btn.setEnabled(target_dir is not None and target_dir.exists())
        if target_dir is not None:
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
