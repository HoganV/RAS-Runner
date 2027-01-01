"""Run setup panel: parallel execution, hardware budget, output copy, and selection summary."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QFont, QFontMetrics, QResizeEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.models import (
    ExistingResultStatus,
    OutputMode,
    PlanDescriptor,
    QueueOrder,
    default_scratch_root,
)
from ras_parallel_runner.models.plan import format_limit
from ras_parallel_runner.ui.design import build_palette, make_font, tokens
from ras_parallel_runner.ui.engine_adapter import HardwareInfoLike
from ras_parallel_runner.ui.formatting import (
    default_wsel_threshold,
    disk_free_gb,
    format_duration,
    suggest_sibling_dest,
    wsel_unit_label,
)
from ras_parallel_runner.ui.icons import add_clear_action, icon
from ras_parallel_runner.ui.settings_dialog import AdvancedRunSettings, AdvancedSettingsDialog


def _local_qss() -> str:
    t = tokens()
    return f"""
ResourcePanel {{
    background: transparent;
    border: none;
}}

QFrame#setupBudgetInset {{
    background-color: {t.surface_subtle};
    border: 1px solid {t.divider};
    border-radius: 8px;
}}

QFrame#setupMoreBox {{
    background-color: {t.surface_subtle};
    border: 1px solid {t.divider};
    border-radius: 8px;
}}

QFrame#setupBudgetNotice {{
    border-radius: 7px;
}}

QFrame#setupBudgetNotice[tone="amber"] {{
    background-color: {t.notice_bg};
    border: 1px solid {t.notice_border};
}}

QFrame#setupBudgetNotice[tone="red"] {{
    background-color: {t.danger_bg};
    border: 1px solid {t.danger_border};
}}

QLabel#setupBudgetNoticeText[tone="amber"] {{
    color: {t.notice_fg};
    font-size: 12px;
    font-weight: 500;
}}

QLabel#setupBudgetNoticeText[tone="red"] {{
    color: {t.danger_fg};
    font-size: 12px;
    font-weight: 500;
}}

QLabel#setupMeterValue {{
    color: {t.ink};
    font-size: 12px;
    font-weight: 600;
}}

QLabel#setupPlanId {{
    background-color: {t.surface};
    color: {t.accent_ink};
    border: 1px solid {t.border};
    border-radius: 5px;
    padding: 1px 6px;
    font-size: 11px;
    font-weight: 600;
}}

QLabel#setupPlanTitle {{
    color: {t.ink};
    font-size: 13px;
    font-weight: 400;
}}

QWidget#setupPlanListContainer {{
    background: transparent;
}}

QLabel#setupDestinationNote {{
    color: {t.muted};
    font-size: 12px;
    font-weight: 400;
}}

QLabel#setupDestinationNote[inPlace="true"] {{
    color: {t.notice_fg};
    font-weight: 600;
}}

QLabel#setupBudgetBadge {{
    background-color: {t.soft_surface};
    color: {t.muted};
    border: 1px solid {t.border};
    border-radius: 10px;
    padding: 2px 9px;
    font-size: 12px;
    font-weight: 600;
}}

QLabel#setupBudgetBadge[tone="green"] {{
    background-color: {t.success_bg};
    color: {t.success_fg};
    border-color: {t.success_border};
}}

QLabel#setupBudgetBadge[tone="amber"] {{
    background-color: {t.notice_bg};
    color: {t.notice_fg};
    border-color: {t.notice_border};
}}

QLabel#setupBudgetBadge[tone="red"] {{
    background-color: {t.danger_bg};
    color: {t.danger_fg};
    border-color: {t.danger_border};
}}

QProgressBar#setupBudgetMeter {{
    background-color: {t.track};
    border: 1px solid {t.control_border};
    border-radius: 3px;
    min-height: 7px;
    max-height: 7px;
}}

QProgressBar#setupBudgetMeter::chunk {{
    background-color: {t.accent};
    border-radius: 2px;
}}

QProgressBar#setupBudgetMeter[tone="amber"]::chunk {{
    background-color: {t.notice_fg};
}}

QProgressBar#setupBudgetMeter[tone="red"]::chunk {{
    background-color: {t.danger_fg};
}}
"""


def _repolish(widget: QWidget) -> None:
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)


def _format_inline_budget_advisory(message: str) -> str:
    """Condense engine budget messages for inline display while leaving custom messages intact."""
    text = message.strip()
    if not text:
        return ""
    if text.startswith(("High resource risk:", "Resource warning:")) and ". (" in text:
        lead, _, _ = text.partition(". (")
        lead = lead.rstrip().rstrip(".")
        return f"{lead}. Try fewer workers."
    return text


class _ElidedLabel(QLabel):
    """Single-line label that elides text cleanly without causing horizontal overflow."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = text
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(40)
        self._apply_elision()

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        self._apply_elision()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._apply_elision()

    def _apply_elision(self) -> None:
        avail = max(24, self.contentsRect().width())
        fm = QFontMetrics(self.font())
        elided = fm.elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail)
        super().setText(elided)


class ResourcePanel(QFrame):
    """Run setup stage: parallel execution, live resource budget, output folder, and summary."""

    settings_changed = Signal()
    workers_changed = Signal(int)
    thresholds_changed = Signal(float, float)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)

        self._hardware_info: HardwareInfoLike | None = None
        self._project_prj: Path | None = None
        self._is_metric: bool = False
        self._budget_level: str = "green"
        self._budget_message: str = "Hardware not detected yet."
        self._advanced = AdvancedRunSettings()
        self._selected_plans: list[PlanDescriptor] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._scroll = QScrollArea(self)
        self._scroll.setAccessibleName("Run setup")
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        outer.addWidget(self._scroll)

        content = QWidget(self._scroll)
        content.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._scroll.setWidget(content)

        columns = QHBoxLayout(content)
        columns.setContentsMargins(0, 0, 4, 4)
        columns.setSpacing(16)

        # --------------------------------------------------------------
        # Left column: Primary configuration card
        # --------------------------------------------------------------
        left_card = QFrame(content)
        left_card.setObjectName("surface")
        left_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        left_card.setMinimumWidth(460)
        left_layout = QVBoxLayout(left_card)
        left_layout.setContentsMargins(20, 18, 20, 18)
        left_layout.setSpacing(16)

        # Section 1: Parallel execution
        exec_header = QHBoxLayout()
        exec_header.setContentsMargins(0, 0, 0, 0)
        exec_header.setSpacing(10)

        exec_title = QLabel("Parallel execution", left_card)
        exec_title.setObjectName("sectionTitle")
        exec_title.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        exec_header.addWidget(exec_title)
        exec_header.addStretch(1)

        self.hw_label = QLabel("", left_card)
        self.hw_label.setObjectName("small")
        self.hw_label.setTextFormat(Qt.TextFormat.PlainText)
        self.hw_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.hw_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        exec_header.addWidget(self.hw_label)
        left_layout.addLayout(exec_header)

        # Side-by-side Workers & Cores per plan (aligned with the two budget meters below)
        controls_row = QHBoxLayout()
        controls_row.setContentsMargins(0, 0, 0, 0)
        controls_row.setSpacing(20)

        workers_col = QVBoxLayout()
        workers_col.setSpacing(4)
        workers_lbl = QLabel("&Workers", left_card)
        workers_lbl.setObjectName("fieldLabel")
        self.workers_spin = QSpinBox(left_card)
        self.workers_spin.setRange(1, 64)
        self.workers_spin.setValue(2)
        self.workers_spin.setMinimumWidth(120)
        self.workers_spin.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.workers_spin.setAccessibleName("Simultaneous plan workers")
        self.workers_spin.setToolTip("Number of HEC-RAS plans running concurrently")
        workers_lbl.setBuddy(self.workers_spin)

        workers_hint = QLabel("Plans running at the same time", left_card)
        workers_hint.setObjectName("small")
        workers_hint.setWordWrap(True)

        workers_col.addWidget(workers_lbl)
        workers_col.addWidget(self.workers_spin)
        workers_col.addWidget(workers_hint)
        controls_row.addLayout(workers_col, 1)

        cores_col = QVBoxLayout()
        cores_col.setSpacing(4)
        cores_lbl = QLabel("&Cores per plan", left_card)
        cores_lbl.setObjectName("fieldLabel")
        self.cores_spin = QSpinBox(left_card)
        self.cores_spin.setRange(1, 64)
        self.cores_spin.setValue(2)
        self.cores_spin.setMinimumWidth(120)
        self.cores_spin.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.cores_spin.setAccessibleName("Solver cores per plan")
        self.cores_spin.setToolTip("Number of solver cores patched into each worker's .p## file")
        cores_lbl.setBuddy(self.cores_spin)

        cores_hint = QLabel("Requested for each plan", left_card)
        cores_hint.setObjectName("small")
        cores_hint.setWordWrap(True)

        cores_col.addWidget(cores_lbl)
        cores_col.addWidget(self.cores_spin)
        cores_col.addWidget(cores_hint)
        controls_row.addLayout(cores_col, 1)
        left_layout.addLayout(controls_row)

        # Compact CPU + estimated RAM budget strip
        budget_inset = QFrame(left_card)
        budget_inset.setObjectName("setupBudgetInset")
        budget_layout = QVBoxLayout(budget_inset)
        budget_layout.setContentsMargins(14, 10, 14, 12)
        budget_layout.setSpacing(8)

        budget_top = QHBoxLayout()
        budget_top.setSpacing(8)

        budget_lbl = QLabel("Resource budget", budget_inset)
        budget_lbl.setObjectName("fieldLabel")
        budget_top.addWidget(budget_lbl)
        budget_top.addStretch(1)

        self.budget_badge = QLabel("Budget: --", budget_inset)
        self.budget_badge.setObjectName("setupBudgetBadge")
        self.budget_badge.setAccessibleName("Hardware resource budget status")
        budget_top.addWidget(self.budget_badge)
        budget_layout.addLayout(budget_top)

        meters_row = QHBoxLayout()
        meters_row.setSpacing(20)

        # CPU meter
        cpu_col = QVBoxLayout()
        cpu_col.setSpacing(4)
        cpu_lbl_row = QHBoxLayout()
        cpu_lbl_row.setSpacing(6)
        cpu_title = QLabel("CPU cores", budget_inset)
        cpu_title.setObjectName("small")
        self._cpu_usage_label = QLabel("--", budget_inset)
        self._cpu_usage_label.setObjectName("setupMeterValue")
        self._cpu_usage_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        cpu_lbl_row.addWidget(cpu_title)
        cpu_lbl_row.addStretch(1)
        cpu_lbl_row.addWidget(self._cpu_usage_label)
        cpu_col.addLayout(cpu_lbl_row)

        self.budget_bar = QProgressBar(budget_inset)
        self.budget_bar.setObjectName("setupBudgetMeter")
        self.budget_bar.setRange(0, 100)
        self.budget_bar.setValue(0)
        self.budget_bar.setTextVisible(False)
        self.budget_bar.setFixedHeight(7)
        self.budget_bar.setAccessibleName("CPU core budget utilization")
        cpu_col.addWidget(self.budget_bar)
        meters_row.addLayout(cpu_col, 1)

        # Estimated RAM meter
        ram_col = QVBoxLayout()
        ram_col.setSpacing(4)
        ram_lbl_row = QHBoxLayout()
        ram_lbl_row.setSpacing(6)
        ram_title = QLabel("Estimated RAM", budget_inset)
        ram_title.setObjectName("small")
        self._ram_usage_label = QLabel("--", budget_inset)
        self._ram_usage_label.setObjectName("setupMeterValue")
        self._ram_usage_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        ram_lbl_row.addWidget(ram_title)
        ram_lbl_row.addStretch(1)
        ram_lbl_row.addWidget(self._ram_usage_label)
        ram_col.addLayout(ram_lbl_row)

        self._ram_bar = QProgressBar(budget_inset)
        self._ram_bar.setObjectName("setupBudgetMeter")
        self._ram_bar.setRange(0, 100)
        self._ram_bar.setValue(0)
        self._ram_bar.setTextVisible(False)
        self._ram_bar.setFixedHeight(7)
        self._ram_bar.setAccessibleName("Estimated RAM budget utilization")
        ram_col.addWidget(self._ram_bar)
        meters_row.addLayout(ram_col, 1)

        budget_layout.addLayout(meters_row)

        # Dynamic caution / high-risk advisory banner (only visible on amber/red)
        self._budget_notice = QFrame(budget_inset)
        self._budget_notice.setObjectName("setupBudgetNotice")
        self._budget_notice.setProperty("tone", "amber")
        notice_layout = QHBoxLayout(self._budget_notice)
        notice_layout.setContentsMargins(10, 8, 10, 8)
        notice_layout.setSpacing(8)

        self._budget_notice_icon = QLabel(self._budget_notice)
        self._budget_notice_icon.setFixedSize(16, 16)
        notice_layout.addWidget(self._budget_notice_icon, 0, Qt.AlignmentFlag.AlignTop)

        self._budget_notice_label = QLabel("", self._budget_notice)
        self._budget_notice_label.setObjectName("setupBudgetNoticeText")
        self._budget_notice_label.setProperty("tone", "amber")
        self._budget_notice_label.setWordWrap(True)
        self._budget_notice_label.setAccessibleName("Hardware resource budget advisory")
        notice_layout.addWidget(self._budget_notice_label, 1)

        self._budget_notice.setVisible(False)
        budget_layout.addWidget(self._budget_notice)
        left_layout.addWidget(budget_inset)

        left_layout.addWidget(self._make_divider(left_card))

        # Section 2: Output folder
        dest_section = QVBoxLayout()
        dest_section.setSpacing(8)

        dest_lbl = QLabel("&Output folder", left_card)
        dest_lbl.setObjectName("sectionTitle")
        dest_header = QHBoxLayout()
        dest_header.addWidget(dest_lbl)
        dest_header.addStretch(1)
        self.output_mode_combo = QComboBox(left_card)
        self.output_mode_combo.setAccessibleName("Result publication mode")
        self.output_mode_combo.addItem("Working copy (recommended)", OutputMode.WORKING_COPY)
        self.output_mode_combo.addItem("In-place copy-back", OutputMode.IN_PLACE)
        dest_header.addWidget(self.output_mode_combo)
        dest_section.addLayout(dest_header)

        dest_row = QHBoxLayout()
        dest_row.setSpacing(8)

        self.dest_edit = QLineEdit(left_card)
        self.dest_edit.setPlaceholderText("Sibling working-copy output folder")
        self.dest_edit.setAccessibleName("Working copy destination folder")
        dest_lbl.setBuddy(self.dest_edit)
        dest_row.addWidget(self.dest_edit, 1)

        self.dest_browse_btn = QPushButton("Browse...", left_card)
        self.dest_browse_btn.setObjectName("secondary")
        self.dest_browse_btn.setIconSize(QSize(16, 16))
        self.dest_browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dest_browse_btn.setAccessibleName("Browse working copy destination folder")
        dest_row.addWidget(self.dest_browse_btn)

        self.dest_new_btn = QPushButton(left_card)
        self.dest_new_btn.setObjectName("iconButton")
        self.dest_new_btn.setIconSize(QSize(16, 16))
        self.dest_new_btn.setFixedSize(34, 34)
        self.dest_new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dest_new_btn.setAccessibleName("Generate new sibling output folder")
        self.dest_new_btn.setToolTip(
            "Generate a fresh timestamped sibling working-copy folder next to the source project"
        )
        dest_row.addWidget(self.dest_new_btn)
        dest_section.addLayout(dest_row)

        dest_meta = QHBoxLayout()
        dest_meta.setSpacing(8)
        self.dest_safe_note = QLabel("Your original project stays untouched.", left_card)
        self.dest_safe_note.setObjectName("setupDestinationNote")
        self.dest_safe_note.setWordWrap(True)
        dest_meta.addWidget(self.dest_safe_note, 1)

        self.dest_free_label = QLabel("Free: --", left_card)
        self.dest_free_label.setObjectName("small")
        self.dest_free_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        dest_meta.addWidget(self.dest_free_label)
        dest_section.addLayout(dest_meta)

        left_layout.addLayout(dest_section)

        left_layout.addWidget(self._make_divider(left_card))

        # Section 3: Smart skip + More options toggle
        options_bar = QHBoxLayout()
        options_bar.setSpacing(12)

        self.smart_skip_check = QCheckBox("Skip plans with up-to-date results", left_card)
        self.smart_skip_check.setChecked(True)
        self._smart_skip_overridden = False
        self.smart_skip_check.toggled.connect(self._smart_skip_changed)
        self.smart_skip_check.setToolTip(
            "Skip plans whose existing HDF is already verified and newer than inputs"
        )
        options_bar.addWidget(self.smart_skip_check)
        options_bar.addStretch(1)

        self.more_options_btn = QPushButton("More options", left_card)
        self.more_options_btn.setObjectName("quiet")
        self.more_options_btn.setCheckable(True)
        self.more_options_btn.setChecked(False)
        self.more_options_btn.setIconSize(QSize(15, 15))
        self.more_options_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.more_options_btn.setAccessibleName("Show workspace options")
        self.more_options_btn.toggled.connect(self._on_more_options_toggled)
        options_bar.addWidget(self.more_options_btn)

        left_layout.addLayout(options_bar)

        # Collapsible secondary workspace options
        self._more_options_box = QFrame(left_card)
        self._more_options_box.setObjectName("setupMoreBox")
        more_layout = QVBoxLayout(self._more_options_box)
        more_layout.setContentsMargins(14, 12, 14, 12)
        more_layout.setSpacing(10)

        scratch_lbl = QLabel("&Scratch folder", self._more_options_box)
        scratch_lbl.setObjectName("fieldLabel")
        more_layout.addWidget(scratch_lbl)

        scratch_row = QHBoxLayout()
        scratch_row.setSpacing(8)
        self.scratch_edit = QLineEdit(str(default_scratch_root()), self._more_options_box)
        self.scratch_edit.setPlaceholderText("Local non-synced folder for temporary worker slots")
        self.scratch_edit.setAccessibleName("Worker scratch folder")
        scratch_lbl.setBuddy(self.scratch_edit)
        scratch_row.addWidget(self.scratch_edit, 1)

        self.scratch_browse_btn = QPushButton("Browse...", self._more_options_box)
        self.scratch_browse_btn.setObjectName("secondary")
        self.scratch_browse_btn.setIconSize(QSize(16, 16))
        self.scratch_browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.scratch_browse_btn.setAccessibleName("Browse worker scratch folder")
        scratch_row.addWidget(self.scratch_browse_btn)
        more_layout.addLayout(scratch_row)

        scratch_meta = QHBoxLayout()
        scratch_meta.setSpacing(8)
        scratch_hint = QLabel(
            "Local disk location for isolated worker copies during computation.",
            self._more_options_box,
        )
        scratch_hint.setObjectName("small")
        scratch_hint.setWordWrap(True)
        scratch_meta.addWidget(scratch_hint, 1)

        self.scratch_free_label = QLabel("Free: --", self._more_options_box)
        self.scratch_free_label.setObjectName("small")
        scratch_meta.addWidget(self.scratch_free_label)
        more_layout.addLayout(scratch_meta)

        more_layout.addWidget(self._make_divider(self._more_options_box))

        ram_row = QHBoxLayout()
        ram_row.setSpacing(12)
        ram_lbl = QLabel("Est. &RAM per worker", self._more_options_box)
        ram_lbl.setObjectName("fieldLabel")
        self.ram_spin = QDoubleSpinBox(self._more_options_box)
        self.ram_spin.setRange(0.5, 128.0)
        self.ram_spin.setDecimals(1)
        self.ram_spin.setSingleStep(0.5)
        self.ram_spin.setSuffix(" GB")
        self.ram_spin.setValue(3.0)
        self.ram_spin.setMinimumWidth(120)
        self.ram_spin.setAccessibleName("Estimated RAM per worker in gigabytes")
        ram_lbl.setBuddy(self.ram_spin)

        ram_hint = QLabel("Used to estimate memory headroom above", self._more_options_box)
        ram_hint.setObjectName("small")
        ram_hint.setWordWrap(True)

        ram_row.addWidget(ram_lbl)
        ram_row.addWidget(self.ram_spin)
        ram_row.addWidget(ram_hint, 1)
        more_layout.addLayout(ram_row)

        more_layout.addWidget(self._make_divider(self._more_options_box))

        checks_grid = QGridLayout()
        checks_grid.setContentsMargins(0, 0, 0, 0)
        checks_grid.setHorizontalSpacing(16)
        checks_grid.setVerticalSpacing(8)

        self.keep_failed_check = QCheckBox("Keep failed worker folders", self._more_options_box)
        self.keep_failed_check.setChecked(True)
        self.keep_failed_check.setToolTip(
            "Retain isolated worker folders under _failed_workers when a plan fails"
        )

        self.force_geompre_check = QCheckBox(
            "Force geometry preprocessor", self._more_options_box
        )
        self.force_geompre_check.setChecked(False)

        self.clear_geompre_check = QCheckBox(
            "Clear cached preprocessor files", self._more_options_box
        )
        self.clear_geompre_check.setChecked(False)
        self.dedup_check = QCheckBox("Reuse shared geometry", self._more_options_box)
        self.dedup_check.setChecked(True)
        self.dedup_check.setToolTip(
            "Preprocess shared geometry once when needed, then seed its verified files "
            "into each local worker. Turn off for independent preprocessing."
        )
        self.external_check = QCheckBox(
            "Import supported parent-relative inputs into the copy", self._more_options_box
        )
        self.external_check.setToolTip(
            "Copy supported external DSS and geospatial inputs and rewrite references "
            "inside the staged model. Absolute paths and unsafe targets remain blocked."
        )

        checks_grid.addWidget(self.keep_failed_check, 0, 0)
        checks_grid.addWidget(self.force_geompre_check, 0, 1)
        checks_grid.addWidget(self.clear_geompre_check, 1, 0)
        checks_grid.addWidget(self.dedup_check, 1, 1)
        checks_grid.addWidget(self.external_check, 2, 0, 1, 2)
        checks_grid.setColumnStretch(0, 1)
        checks_grid.setColumnStretch(1, 1)
        more_layout.addLayout(checks_grid)
        remote_row = QHBoxLayout()
        self.remote_edit = QLineEdit(self._more_options_box)
        self.remote_edit.setPlaceholderText("Local execution (no remote profile)")
        self.remote_edit.setAccessibleName("Remote HEC-RAS worker profile")
        self._clear_remote_action = add_clear_action(self.remote_edit, "Clear remote profile")
        remote_row.addWidget(self.remote_edit, 1)
        self.remote_btn = QPushButton("Remote profile…", self._more_options_box)
        self.remote_btn.setObjectName("secondary")
        self.remote_btn.setToolTip("Select a Docker, Slurm or PsExec worker JSON profile.")
        remote_row.addWidget(self.remote_btn)
        more_layout.addLayout(remote_row)

        self._more_options_box.setVisible(False)
        left_layout.addWidget(self._more_options_box)
        left_layout.addStretch(1)

        columns.addWidget(left_card, 7)

        # --------------------------------------------------------------
        # Right column: Quiet run summary pane
        # --------------------------------------------------------------
        right_card = QFrame(content)
        right_card.setObjectName("softSurface")
        right_card.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        right_card.setMinimumWidth(265)
        right_card.setMaximumWidth(390)
        right_layout = QVBoxLayout(right_card)
        right_layout.setContentsMargins(18, 16, 18, 16)
        right_layout.setSpacing(12)

        summary_header = QVBoxLayout()
        summary_header.setContentsMargins(0, 0, 0, 0)
        summary_header.setSpacing(2)
        summary_eyebrow = QLabel("Run summary", right_card)
        summary_eyebrow.setObjectName("eyebrow")
        summary_eyebrow.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        summary_header.addWidget(summary_eyebrow)

        self._selection_count_label = QLabel("No plans selected", right_card)
        self._selection_count_label.setObjectName("sectionTitle")
        self._selection_count_label.setTextFormat(Qt.TextFormat.PlainText)
        self._selection_count_label.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed
        )
        summary_header.addWidget(self._selection_count_label)
        self.estimate_label = QLabel(right_card)
        self.estimate_label.setObjectName("small")
        summary_header.addWidget(self.estimate_label)
        self.remote_label = _ElidedLabel("", right_card)
        self.remote_label.setObjectName("fieldLabel")
        self.remote_label.setTextFormat(Qt.TextFormat.PlainText)
        self.remote_label.hide()
        summary_header.addWidget(self.remote_label)
        right_layout.addLayout(summary_header)

        # Mini scrollable list of selected plans
        self._plan_list_scroll = QScrollArea(right_card)
        self._plan_list_scroll.setAccessibleName("Selected plans")
        self._plan_list_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._plan_list_scroll.setWidgetResizable(True)
        self._plan_list_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._plan_list_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self._plan_list_scroll.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self._plan_list_scroll.setMinimumHeight(168)
        self._plan_list_scroll.setMaximumHeight(252)

        self._plan_list_container = QWidget(self._plan_list_scroll)
        self._plan_list_container.setObjectName("setupPlanListContainer")
        self._plan_list_layout = QVBoxLayout(self._plan_list_container)
        self._plan_list_layout.setContentsMargins(0, 2, 2, 2)
        self._plan_list_layout.setSpacing(4)
        self._plan_list_scroll.setWidget(self._plan_list_container)
        right_layout.addWidget(self._plan_list_scroll, 1)

        right_layout.addWidget(self._make_divider(right_card))

        # Queue order
        queue_block = QVBoxLayout()
        queue_block.setSpacing(6)
        queue_lbl = QLabel("&Queue order", right_card)
        queue_lbl.setObjectName("fieldLabel")
        self.queue_order_combo = QComboBox(right_card)
        self.queue_order_combo.addItem("Table Order (FIFO)", QueueOrder.TABLE_ORDER)
        self.queue_order_combo.addItem("Longest First (LPT)", QueueOrder.LONGEST_FIRST)
        self.queue_order_combo.addItem("Shortest First", QueueOrder.SHORTEST_FIRST)
        self.queue_order_combo.setAccessibleName("Plan execution queue order")
        self.queue_order_combo.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        queue_lbl.setBuddy(self.queue_order_combo)
        queue_block.addWidget(queue_lbl)
        queue_block.addWidget(self.queue_order_combo)
        right_layout.addLayout(queue_block)

        right_layout.addWidget(self._make_divider(right_card))

        # QA thresholds summary + Advanced settings trigger
        qa_block = QVBoxLayout()
        qa_block.setSpacing(8)

        qa_eyebrow = QLabel("QA & run limits", right_card)
        qa_eyebrow.setObjectName("eyebrow")
        qa_block.addWidget(qa_eyebrow)

        self.thresholds_label = QLabel(right_card)
        self.thresholds_label.setObjectName("small")
        self.thresholds_label.setWordWrap(True)
        self.thresholds_label.setAccessibleName("Active QA thresholds summary")
        qa_block.addWidget(self.thresholds_label)

        self.advanced_btn = QPushButton("Advanced settings", right_card)
        self.advanced_btn.setObjectName("secondary")
        self.advanced_btn.setIconSize(QSize(16, 16))
        self.advanced_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.advanced_btn.setAccessibleName("Open QA thresholds and advanced run settings")
        qa_block.addWidget(self.advanced_btn)

        right_layout.addLayout(qa_block)
        right_layout.addStretch(0)

        columns.addWidget(right_card, 4)

        # Signals
        self.workers_spin.valueChanged.connect(self._on_workers_changed)
        self.cores_spin.valueChanged.connect(self._on_resource_spin_changed)
        self.ram_spin.valueChanged.connect(self._on_resource_spin_changed)
        self.dest_edit.textChanged.connect(self._on_paths_changed)
        self.output_mode_combo.currentIndexChanged.connect(self._on_output_changed)
        self.remote_btn.clicked.connect(self._browse_remote)
        self.remote_edit.textChanged.connect(self._on_remote_changed)
        self.scratch_edit.textChanged.connect(self._on_paths_changed)
        self.dest_browse_btn.clicked.connect(self._browse_dest)
        self.dest_new_btn.clicked.connect(self.regenerate_sibling_dest)
        self.scratch_browse_btn.clicked.connect(self._browse_scratch)
        self.queue_order_combo.currentIndexChanged.connect(self._emit_settings_changed)
        self.queue_order_combo.currentIndexChanged.connect(self._refresh_estimate)
        self.workers_spin.valueChanged.connect(self._refresh_estimate)
        for checkbox in (self.clear_geompre_check, self.force_geompre_check, self.smart_skip_check):
            checkbox.toggled.connect(self._refresh_estimate)
        self.advanced_btn.clicked.connect(self.open_advanced_dialog)

        self.set_selection([])
        self._refresh_thresholds_label()
        self._refresh_disk_labels()
        self._refresh_resource_bars()
        self.refresh_theme()

    @staticmethod
    def _make_divider(parent: QWidget) -> QFrame:
        line = QFrame(parent)
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFixedHeight(1)
        return line

    # ------------------------------------------------------------------
    # Public accessors & state mutators
    # ------------------------------------------------------------------
    def refresh_theme(self) -> None:
        """Restyle the current setup, leaving all controls and selections in place."""
        t = tokens()
        self.setPalette(build_palette(t))
        self.setStyleSheet(_local_qss())
        folder_icon = icon("folder-open", color=t.muted, size=16)
        self.dest_browse_btn.setIcon(folder_icon)
        self.scratch_browse_btn.setIcon(folder_icon)
        self.dest_new_btn.setIcon(icon("refresh", color=t.muted, size=16))
        self.advanced_btn.setIcon(icon("settings", color=t.muted, size=16))
        self._clear_remote_action.setIcon(icon("close", color=t.muted, size=15))
        self._refresh_more_options_icon()
        self._refresh_budget_icon()

    @property
    def max_workers(self) -> int:
        return self.workers_spin.value()

    @property
    def num_cores(self) -> int:
        return self.cores_spin.value()

    @property
    def ram_per_worker_gb(self) -> float:
        return float(self.ram_spin.value())

    @property
    def budget_level(self) -> str:
        return self._budget_level

    @property
    def budget_message(self) -> str:
        return self._budget_message

    @property
    def advanced_settings(self) -> AdvancedRunSettings:
        return self._advanced

    @property
    def output_mode(self) -> OutputMode:
        return OutputMode(self.output_mode_combo.currentData())

    @property
    def remote_profile(self) -> Path | None:
        raw = self.remote_edit.text().strip()
        return Path(raw) if raw else None

    def dest_folder(self) -> Path | None:
        if self.output_mode is OutputMode.IN_PLACE and self._project_prj is not None:
            return self._project_prj.parent
        raw = self.dest_edit.text().strip()
        return Path(raw) if raw else None

    def scratch_root(self) -> Path | None:
        raw = self.scratch_edit.text().strip()
        return Path(raw) if raw else None

    def set_selection(self, plans: list[PlanDescriptor]) -> None:
        """Update the right-hand summary pane with the currently selected plans."""
        self._selected_plans = list(plans)
        self._refresh_estimate()
        count = len(self._selected_plans)
        if count == 0:
            self._selection_count_label.setText("No plans selected")
        elif count == 1:
            self._selection_count_label.setText("1 plan selected")
        else:
            self._selection_count_label.setText(f"{count} plans selected")

        # Clear existing rows immediately (hide + detach before deferred delete)
        while self._plan_list_layout.count() > 0:
            item = self._plan_list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

        if count == 0:
            empty = QLabel(
                "Choose plans in the previous step to review them here.",
                self._plan_list_container,
            )
            empty.setObjectName("small")
            empty.setWordWrap(True)
            self._plan_list_layout.addWidget(empty)
            self._plan_list_layout.addStretch(1)
            return

        mono = make_font(pixel_size=11, weight=QFont.Weight.DemiBold, monospace=True)
        for plan in self._selected_plans:
            row_widget = QWidget(self._plan_list_container)
            row_widget.setFixedHeight(24)
            row_layout = QHBoxLayout(row_widget)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(8)

            id_lbl = QLabel(plan.plan_tag, row_widget)
            id_lbl.setObjectName("setupPlanId")
            id_lbl.setTextFormat(Qt.TextFormat.PlainText)
            id_lbl.setFont(mono)
            id_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            id_lbl.setFixedWidth(40)
            row_layout.addWidget(id_lbl, 0)

            title_text = plan.plan_title.strip() or plan.short_id.strip() or plan.plan_tag
            title_lbl = _ElidedLabel(title_text, row_widget)
            title_lbl.setObjectName("setupPlanTitle")
            title_lbl.setTextFormat(Qt.TextFormat.PlainText)

            tooltip_parts = [f"{plan.plan_tag} — {title_text}"]
            if plan.short_id.strip() and plan.short_id.strip() != title_text:
                tooltip_parts.append(f"Short ID: {plan.short_id.strip()}")
            tooltip_parts.append(plan.flow_type_label)
            full_tip = "\n".join(tooltip_parts)
            row_widget.setToolTip(full_tip)
            title_lbl.setToolTip(full_tip)
            id_lbl.setToolTip(full_tip)

            row_layout.addWidget(title_lbl, 1)
            self._plan_list_layout.addWidget(row_widget)

        self._plan_list_layout.addStretch(1)

    def set_hardware_info(self, info: HardwareInfoLike, *, apply_defaults: bool = True) -> None:
        self._hardware_info = info
        phys = max(1, int(info.physical_cores))
        logical = max(phys, int(info.logical_cores))
        p_cores = getattr(info, "p_cores", None)
        e_cores = getattr(info, "e_cores", None)
        layout = f" ({p_cores}P + {e_cores}E)" if p_cores and e_cores else ""
        self.hw_label.setText(f"{phys} physical{layout} · {logical} logical")
        self.hw_label.setToolTip(
            f"Detected host hardware: {phys} physical cores, {logical} logical processors · "
            f"{info.available_ram_gb:.1f} / {info.total_ram_gb:.1f} GB available RAM"
        )
        if apply_defaults:
            usable = max(1, phys - 1)
            default_cores = 2 if usable >= 4 else 1
            default_workers = max(1, min(4, usable // default_cores))
            self.workers_spin.blockSignals(True)
            self.cores_spin.blockSignals(True)
            self.workers_spin.setValue(default_workers)
            self.cores_spin.setValue(default_cores)
            self.workers_spin.blockSignals(False)
            self.cores_spin.blockSignals(False)
            self.workers_changed.emit(default_workers)
        self._refresh_resource_bars()

    def set_budget_assessment(self, level: str, message: str) -> None:
        """Render the hardware.assess_budget result."""
        norm = level.strip().lower()
        if norm not in {"green", "amber", "red"}:
            norm = "amber"
        self._budget_level = norm
        self._budget_message = message

        label = {"green": "OK", "amber": "Tight", "red": "Oversubscribed"}[norm]
        self.budget_badge.setText(f"Budget: {label}")
        self.budget_badge.setToolTip(message)
        self.budget_badge.setProperty("tone", norm)
        _repolish(self.budget_badge)

        if norm in {"amber", "red"} and message.strip():
            inline_text = _format_inline_budget_advisory(message)
            self._budget_notice.setProperty("tone", norm)
            self._budget_notice_label.setProperty("tone", norm)
            self._refresh_budget_icon()
            self._budget_notice_label.setTextFormat(Qt.TextFormat.PlainText)
            self._budget_notice_label.setText(inline_text)
            self._budget_notice.setToolTip(message)
            self._budget_notice_label.setToolTip(message)
            _repolish(self._budget_notice)
            _repolish(self._budget_notice_label)
            self._budget_notice.setVisible(True)
        else:
            self._budget_notice.setToolTip("")
            self._budget_notice_label.setToolTip("")
            self._budget_notice.setVisible(False)

        self._refresh_resource_bars()

    @property
    def preferred_smart_skip(self) -> bool:
        """A one-run override must never be saved as a user preference."""
        return self._smart_skip_overridden or self.smart_skip_check.isChecked()

    def _smart_skip_changed(self) -> None:
        self._smart_skip_overridden = False

    def disable_smart_skip_once(self) -> None:
        if self.smart_skip_check.isChecked():
            self.smart_skip_check.setChecked(False)
            self._smart_skip_overridden = True

    def restore_smart_skip(self) -> None:
        if self._smart_skip_overridden:
            self.smart_skip_check.setChecked(True)

    def set_project_context(self, project_prj: Path, *, is_metric: bool) -> None:
        """Update suggested sibling destination and unit-aware WSEL default on project load."""
        self._project_prj = project_prj
        self.output_mode_combo.setCurrentIndex(0)
        self.remote_edit.clear()
        self.external_check.setChecked(False)
        self._is_metric = is_metric
        self.dest_edit.setText(
            str(suggest_sibling_dest(project_prj, avoid=self.dest_folder()))
        )
        self.dest_new_btn.setEnabled(self.dest_edit.isEnabled())
        if not self._advanced.wsel_customized:
            self._advanced.max_wsel_error_warn = default_wsel_threshold(is_metric)
        self._refresh_thresholds_label()
        self._refresh_disk_labels()
        self.thresholds_changed.emit(
            self._advanced.max_vol_error_pct_warn,
            self._advanced.max_wsel_error_warn,
        )

    def regenerate_sibling_dest(self) -> Path | None:
        if self._project_prj is None:
            return None
        self.output_mode_combo.setCurrentIndex(0)
        fresh = suggest_sibling_dest(self._project_prj, avoid=self.dest_folder())
        self.dest_edit.setText(str(fresh))
        return fresh

    def set_controls_enabled(self, enabled: bool) -> None:
        for widget in (
            self.workers_spin,
            self.cores_spin,
            self.ram_spin,
            self.output_mode_combo,
            self.remote_edit,
            self.remote_btn,
            self.external_check,
            self.scratch_edit,
            self.scratch_browse_btn,
            self.smart_skip_check,
            self.keep_failed_check,
            self.force_geompre_check,
            self.clear_geompre_check,
            self.queue_order_combo,
            self.advanced_btn,
            self.more_options_btn,
        ):
            widget.setEnabled(enabled)
        self.dedup_check.setEnabled(enabled and self.remote_profile is None)
        working = enabled and self.output_mode is OutputMode.WORKING_COPY
        self.dest_edit.setEnabled(working)
        self.dest_browse_btn.setEnabled(working)
        self.dest_new_btn.setEnabled(working and self._project_prj is not None)

    def open_advanced_dialog(self) -> None:
        dialog = AdvancedSettingsDialog(
            self._advanced,
            is_metric=self._is_metric,
            parent=self,
        )
        if dialog.exec() == AdvancedSettingsDialog.DialogCode.Accepted:
            self._advanced = dialog.result_settings()
            self._refresh_thresholds_label()
            self.thresholds_changed.emit(
                self._advanced.max_vol_error_pct_warn,
                self._advanced.max_wsel_error_warn,
            )
            self.settings_changed.emit()

    # ------------------------------------------------------------------
    # Internal slots & view updates
    # ------------------------------------------------------------------
    def _on_workers_changed(self, value: int) -> None:
        self._refresh_resource_bars()
        self.workers_changed.emit(value)
        self.settings_changed.emit()

    def _on_resource_spin_changed(self) -> None:
        self._refresh_resource_bars()
        self.settings_changed.emit()

    def _emit_settings_changed(self) -> None:
        self.settings_changed.emit()

    def _on_paths_changed(self) -> None:
        dest_txt = self.dest_edit.text().strip()
        self.dest_edit.setToolTip(dest_txt or "Sibling working-copy output folder")
        scratch_txt = self.scratch_edit.text().strip()
        self.scratch_edit.setToolTip(
            scratch_txt or "Local non-synced folder for temporary worker slots"
        )
        self._refresh_disk_labels()
        self.settings_changed.emit()

    def _on_output_changed(self) -> None:
        in_place = self.output_mode is OutputMode.IN_PLACE
        for widget in (self.dest_edit, self.dest_browse_btn, self.dest_new_btn):
            widget.setVisible(not in_place)
        self.dest_safe_note.setTextFormat(Qt.TextFormat.PlainText)
        self.dest_safe_note.setText(
            f"Verified results will replace selected outputs in {self.dest_folder()}. "
            "The project file and model definitions will not be edited."
            if in_place else "Your original project stays untouched."
        )
        self.dest_safe_note.setProperty("inPlace", in_place)
        _repolish(self.dest_safe_note)
        self._on_paths_changed()

    def _browse_remote(self) -> None:
        name, _ = QFileDialog.getOpenFileName(
            self, "Choose HEC-RAS worker profile", "", "Worker profiles (*.json)"
        )
        if name:
            self.remote_edit.setText(name)

    def _on_remote_changed(self) -> None:
        profile = self.remote_profile
        self.remote_label.setVisible(profile is not None)
        self.remote_label.set_full_text(f"Remote: {profile.name}" if profile else "")
        self.remote_label.setToolTip(str(profile) if profile else "")
        self.dedup_check.setEnabled(profile is None and self.remote_edit.isEnabled())
        self.settings_changed.emit()

    def _refresh_estimate(self) -> None:
        """Estimate the queue makespan only when every pending plan has a prior runtime."""
        skip = (
            self.smart_skip_check.isChecked()
            and not self.force_geompre_check.isChecked()
            and not self.clear_geompre_check.isChecked()
        )
        times = [
            p.prior_runtime_seconds for p in self._selected_plans
            if not (skip and p.existing_status is ExistingResultStatus.COMPLETE)
        ]
        if not times or any(t is None or t <= 0 for t in times):
            self.estimate_label.hide()
            return
        order = self.queue_order_combo.currentData()
        if order != QueueOrder.TABLE_ORDER:
            times.sort(reverse=order == QueueOrder.LONGEST_FIRST)
        slots = [0.0] * self.max_workers
        for duration in times:
            slots[slots.index(min(slots))] += duration
        self.estimate_label.setText(f"Prior runtimes suggest ~{format_duration(max(slots))}")
        self.estimate_label.setToolTip(
            "Based on prior plan runtimes, queue order, workers and expected skips. "
            "Hardware, I/O, core counts and model changes can affect actual time."
        )
        self.estimate_label.show()

    def _on_more_options_toggled(self, expanded: bool) -> None:
        self._more_options_box.setVisible(expanded)
        self._refresh_more_options_icon()

    def _refresh_more_options_icon(self) -> None:
        t = tokens()
        expanded = self.more_options_btn.isChecked()
        chevron = "chevron-down" if expanded else "chevron-right"
        color = t.accent if expanded else t.muted
        self.more_options_btn.setIcon(icon(chevron, color=color, size=15))

    def _refresh_budget_icon(self) -> None:
        t = tokens()
        if self._budget_level in {"amber", "red"}:
            color = t.danger_fg if self._budget_level == "red" else t.notice_fg
            self._budget_notice_icon.setPixmap(
                icon("warning", color=color, size=15).pixmap(QSize(15, 15))
            )

    def _browse_dest(self) -> None:
        start = self.dest_edit.text().strip() or (
            str(self._project_prj.parent.parent) if self._project_prj is not None else ""
        )
        chosen = QFileDialog.getExistingDirectory(
            self, "Select Working Copy Destination Folder", start
        )
        if chosen:
            self.dest_edit.setText(chosen)

    def _browse_scratch(self) -> None:
        start = self.scratch_edit.text().strip()
        chosen = QFileDialog.getExistingDirectory(
            self, "Select Worker Scratch Directory", start
        )
        if chosen:
            self.scratch_edit.setText(chosen)

    def _refresh_resource_bars(self) -> None:
        if self._hardware_info is None:
            self.budget_bar.setValue(0)
            self._cpu_usage_label.setText("--")
            self._ram_bar.setValue(0)
            self._ram_usage_label.setText("--")
            return

        total_cores = self.max_workers * self.num_cores
        phys_cores = max(1, int(self._hardware_info.physical_cores))
        cpu_ratio = total_cores / phys_cores
        cpu_pct = min(100, int(round(cpu_ratio * 100)))
        if total_cores > self._hardware_info.logical_cores:
            cpu_tone = "red"
        elif total_cores > phys_cores:
            cpu_tone = "amber"
        else:
            cpu_tone = "green"

        self._set_meter(self.budget_bar, cpu_pct, cpu_tone)
        self._cpu_usage_label.setText(f"{total_cores} / {phys_cores} physical")

        est_ram = self.max_workers * self.ram_per_worker_gb
        avail_ram = max(0.0, float(self._hardware_info.available_ram_gb))
        if avail_ram <= 0.0:
            ram_pct = 100
            ram_tone = "red"
        else:
            ram_ratio = est_ram / avail_ram
            ram_pct = min(100, int(round(ram_ratio * 100)))
            if ram_ratio > 0.95:
                ram_tone = "red"
            elif ram_ratio > 0.80:
                ram_tone = "amber"
            else:
                ram_tone = "green"

        self._set_meter(self._ram_bar, ram_pct, ram_tone)
        self._ram_usage_label.setText(f"{est_ram:.1f} / {avail_ram:.1f} GB")

    @staticmethod
    def _set_meter(bar: QProgressBar, percent: int, tone: str) -> None:
        if bar.property("tone") != tone:
            bar.setProperty("tone", tone)
            _repolish(bar)
        bar.setValue(percent)

    def _refresh_disk_labels(self) -> None:
        dest_free = disk_free_gb(self.dest_folder())
        self.dest_free_label.setText(
            f"Free: {dest_free:.0f} GB" if dest_free is not None else "Free: --"
        )
        scratch_free = disk_free_gb(self.scratch_root())
        self.scratch_free_label.setText(
            f"Free: {scratch_free:.0f} GB" if scratch_free is not None else "Free: --"
        )

    def _refresh_thresholds_label(self) -> None:
        unit = wsel_unit_label(self._is_metric)
        wsel = self._advanced.max_wsel_error_warn
        vol = self._advanced.max_vol_error_pct_warn
        timeout = (
            f" · Max {self._advanced.max_runtime_minutes} min"
            if self._advanced.max_runtime_minutes > 0
            else ""
        )
        self.thresholds_label.setText(
            f"Warn when Vol > {vol:.1f}% or WSEL > {format_limit(wsel)} {unit}{timeout}"
        )
