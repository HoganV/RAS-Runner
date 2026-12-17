"""Advanced run settings and unit-aware hydraulic QA threshold dialog."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.models import AffinityMode
from ras_parallel_runner.ui.design import apply_design, tokens
from ras_parallel_runner.ui.formatting import (
    DEFAULT_VOL_ERROR_PCT_WARN,
    default_wsel_threshold,
    wsel_unit_label,
)
from ras_parallel_runner.ui.icons import icon


@dataclass
class AdvancedRunSettings:
    """Editable advanced run options and QA thresholds."""

    max_vol_error_pct_warn: float = DEFAULT_VOL_ERROR_PCT_WARN
    max_wsel_error_warn: float = 0.10
    affinity_mode: AffinityMode = AffinityMode.DISABLE_OMP
    max_runtime_minutes: int = 0
    compute_sha256: bool = False
    wsel_customized: bool = False

    @property
    def max_runtime_seconds(self) -> float | None:
        return float(self.max_runtime_minutes * 60) if self.max_runtime_minutes > 0 else None


class AdvancedSettingsDialog(QDialog):
    """Modal dialog for QA warning thresholds, affinity mode, and timeouts."""

    def __init__(
        self,
        settings: AdvancedRunSettings,
        *,
        is_metric: bool,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._is_metric = is_metric
        self._initial_wsel = settings.max_wsel_error_warn
        self._wsel_customized = settings.wsel_customized

        apply_design(self)
        t = tokens()
        self.setWindowTitle("Run Settings & QA Thresholds")
        self.setMinimumWidth(540)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(12)

        # Subtitle
        intro = QLabel(
            "Configure hydraulic QA warning thresholds, per-plan timeout limits, "
            "CPU affinity, and output verification.",
            self,
        )
        intro.setObjectName("muted")
        intro.setWordWrap(True)
        root.addWidget(intro)

        # Card 1: Hydraulic QA Warning Thresholds
        qa_card = QFrame(self)
        qa_card.setObjectName("surface")
        qa_layout = QVBoxLayout(qa_card)
        qa_layout.setContentsMargins(16, 14, 16, 14)
        qa_layout.setSpacing(10)

        qa_header = QHBoxLayout()
        qa_header.setSpacing(8)
        qa_icon = QLabel(qa_card)
        qa_icon.setPixmap(icon("shield", color=t.accent, size=17).pixmap(QSize(17, 17)))
        qa_icon.setFixedSize(18, 18)
        qa_header.addWidget(qa_icon)

        qa_title = QLabel("Hydraulic QA warning thresholds", qa_card)
        qa_title.setObjectName("sectionTitle")
        qa_header.addWidget(qa_title)
        qa_header.addStretch(1)

        self.reset_defaults_btn = QPushButton("Reset defaults", qa_card)
        self.reset_defaults_btn.setObjectName("quiet")
        self.reset_defaults_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reset_defaults_btn.clicked.connect(self._reset_qa_defaults)
        qa_header.addWidget(self.reset_defaults_btn)
        qa_layout.addLayout(qa_header)

        qa_grid = QGridLayout()
        qa_grid.setHorizontalSpacing(16)
        qa_grid.setVerticalSpacing(10)
        qa_grid.setColumnStretch(1, 1)

        vol_lbl = QLabel("Max &volume error", qa_card)
        vol_lbl.setObjectName("fieldLabel")
        self.vol_spin = QDoubleSpinBox(qa_card)
        self.vol_spin.setRange(0.01, 100.0)
        self.vol_spin.setDecimals(2)
        self.vol_spin.setSingleStep(0.1)
        self.vol_spin.setSuffix(" %")
        self.vol_spin.setValue(settings.max_vol_error_pct_warn)
        self.vol_spin.setMinimumWidth(140)
        self.vol_spin.setAccessibleName("Maximum volume accounting error warning threshold")
        vol_lbl.setBuddy(self.vol_spin)

        vol_help = QLabel("Flag plans exceeding this volume accounting error", qa_card)
        vol_help.setObjectName("small")
        vol_help.setWordWrap(True)

        qa_grid.addWidget(vol_lbl, 0, 0, Qt.AlignmentFlag.AlignVCenter)
        qa_grid.addWidget(self.vol_spin, 0, 1, Qt.AlignmentFlag.AlignLeft)
        qa_grid.addWidget(vol_help, 0, 2, Qt.AlignmentFlag.AlignVCenter)

        unit = wsel_unit_label(is_metric)
        wsel_lbl = QLabel(f"Max &WSEL error ({unit})", qa_card)
        wsel_lbl.setObjectName("fieldLabel")
        self.wsel_spin = QDoubleSpinBox(qa_card)
        self.wsel_spin.setDecimals(4)
        self.wsel_spin.setRange(0.001 if is_metric else 0.0, 50.0)
        self.wsel_spin.setSingleStep(0.005 if is_metric else 0.01)
        self.wsel_spin.setSuffix(f" {unit}")
        self.wsel_spin.setValue(settings.max_wsel_error_warn)
        self.wsel_spin.setMinimumWidth(140)
        self.wsel_spin.setAccessibleName("Maximum WSEL error warning threshold")
        wsel_lbl.setBuddy(self.wsel_spin)

        wsel_help = QLabel("Flag plans exceeding this water surface error", qa_card)
        wsel_help.setObjectName("small")
        wsel_help.setWordWrap(True)

        qa_grid.addWidget(wsel_lbl, 1, 0, Qt.AlignmentFlag.AlignVCenter)
        qa_grid.addWidget(self.wsel_spin, 1, 1, Qt.AlignmentFlag.AlignLeft)
        qa_grid.addWidget(wsel_help, 1, 2, Qt.AlignmentFlag.AlignVCenter)
        qa_grid.setColumnStretch(1, 0)
        qa_grid.setColumnStretch(2, 1)
        qa_layout.addLayout(qa_grid)

        unit_name = "SI Metric (m)" if is_metric else "US Customary (ft)"
        default_wsel = default_wsel_threshold(is_metric)
        self.unit_hint_label = QLabel(
            f"Project units: {unit_name} — default thresholds: "
            f"Vol {DEFAULT_VOL_ERROR_PCT_WARN:.1f}%, WSEL {default_wsel:.2f} {unit}",
            qa_card,
        )
        self.unit_hint_label.setObjectName("small")
        self.unit_hint_label.setWordWrap(True)
        qa_layout.addWidget(self.unit_hint_label)

        root.addWidget(qa_card)

        # Card 2: Execution & Manifest Options
        exec_card = QFrame(self)
        exec_card.setObjectName("surface")
        exec_layout = QVBoxLayout(exec_card)
        exec_layout.setContentsMargins(16, 14, 16, 14)
        exec_layout.setSpacing(10)

        exec_header = QHBoxLayout()
        exec_header.setSpacing(8)
        exec_icon = QLabel(exec_card)
        exec_icon.setPixmap(icon("settings", color=t.muted, size=17).pixmap(QSize(17, 17)))
        exec_icon.setFixedSize(18, 18)
        exec_header.addWidget(exec_icon)

        exec_title = QLabel("Execution and verification", exec_card)
        exec_title.setObjectName("sectionTitle")
        exec_header.addWidget(exec_title)
        exec_header.addStretch(1)
        exec_layout.addLayout(exec_header)

        exec_grid = QGridLayout()
        exec_grid.setHorizontalSpacing(16)
        exec_grid.setVerticalSpacing(10)

        affinity_lbl = QLabel("CPU &affinity", exec_card)
        affinity_lbl.setObjectName("fieldLabel")
        self.affinity_combo = QComboBox(exec_card)
        self.affinity_combo.addItem(
            "OS-balanced (recommended)",
            AffinityMode.DISABLE_OMP,
        )
        self.affinity_combo.addItem(
            "HEC-RAS Default Affinity",
            AffinityMode.HECRAS_DEFAULT,
        )
        self.affinity_combo.addItem(
            "Disjoint physical cores (prefer P-cores)",
            AffinityMode.DISJOINT_PINNED,
        )
        self.affinity_combo.setAccessibleName("CPU affinity mode")
        self.affinity_combo.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        idx = self.affinity_combo.findData(settings.affinity_mode)
        self.affinity_combo.setCurrentIndex(idx if idx >= 0 else 0)
        affinity_lbl.setBuddy(self.affinity_combo)

        exec_grid.addWidget(affinity_lbl, 0, 0, Qt.AlignmentFlag.AlignVCenter)
        exec_grid.addWidget(self.affinity_combo, 0, 1)

        timeout_lbl = QLabel("Max &runtime / plan", exec_card)
        timeout_lbl.setObjectName("fieldLabel")
        timeout_row = QHBoxLayout()
        timeout_row.setSpacing(10)

        self.timeout_spin = QSpinBox(exec_card)
        self.timeout_spin.setRange(0, 10080)
        self.timeout_spin.setSingleStep(15)
        self.timeout_spin.setSpecialValueText("No limit")
        self.timeout_spin.setSuffix(" min")
        self.timeout_spin.setValue(settings.max_runtime_minutes)
        self.timeout_spin.setMinimumWidth(140)
        self.timeout_spin.setAccessibleName("Maximum runtime per plan in minutes")
        timeout_lbl.setBuddy(self.timeout_spin)

        timeout_help = QLabel("Stop a stalled plan after this duration (0 = no limit)", exec_card)
        timeout_help.setObjectName("small")
        timeout_help.setWordWrap(True)

        timeout_row.addWidget(self.timeout_spin)
        timeout_row.addWidget(timeout_help, 1)

        exec_grid.addWidget(timeout_lbl, 1, 0, Qt.AlignmentFlag.AlignVCenter)
        exec_grid.addLayout(timeout_row, 1, 1)
        exec_grid.setColumnStretch(1, 1)
        exec_layout.addLayout(exec_grid)

        divider = QFrame(exec_card)
        divider.setFrameShape(QFrame.Shape.HLine)
        divider.setFixedHeight(1)
        exec_layout.addWidget(divider)

        self.sha256_check = QCheckBox(
            "Compute SHA-256 checksums for output HDFs in run_manifest.json",
            exec_card,
        )
        self.sha256_check.setChecked(settings.compute_sha256)
        self.sha256_check.setToolTip(
            "Disabled by default for speed on multi-gigabyte HDF result files."
        )
        exec_layout.addWidget(self.sha256_check)

        sha_hint = QLabel(
            "Adds cryptographic hashes for auditability; may add a few seconds on large HDF files.",
            exec_card,
        )
        sha_hint.setObjectName("small")
        sha_hint.setWordWrap(True)
        sha_hint.setContentsMargins(24, 0, 0, 0)
        exec_layout.addWidget(sha_hint)

        root.addWidget(exec_card)

        # Dialog action buttons
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok,
            self,
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText("Save settings")
            ok_btn.setObjectName("primary")
            ok_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            style = ok_btn.style()
            if style is not None:
                style.unpolish(ok_btn)
                style.polish(ok_btn)
        cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_btn is not None:
            cancel_btn.setObjectName("secondary")
            cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            style = cancel_btn.style()
            if style is not None:
                style.unpolish(cancel_btn)
                style.polish(cancel_btn)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        # A minimum based on the narrow layout keeps wrapped help text visible.
        self.setMinimumHeight(root.totalHeightForWidth(self.minimumWidth()))

    def _reset_qa_defaults(self) -> None:
        self.vol_spin.setValue(DEFAULT_VOL_ERROR_PCT_WARN)
        self.wsel_spin.setValue(default_wsel_threshold(self._is_metric))
        self._wsel_customized = False

    def result_settings(self) -> AdvancedRunSettings:
        wsel_val = round(self.wsel_spin.value(), 4)
        default_wsel = default_wsel_threshold(self._is_metric)
        customized = self._wsel_customized or abs(wsel_val - self._initial_wsel) > 1e-6
        if abs(wsel_val - default_wsel) < 1e-6 and not self._wsel_customized:
            customized = False
        raw_affinity = self.affinity_combo.currentData()
        if isinstance(raw_affinity, AffinityMode):
            affinity = raw_affinity
        elif isinstance(raw_affinity, str):
            try:
                affinity = AffinityMode(raw_affinity)
            except ValueError:
                affinity = AffinityMode.DISABLE_OMP
        else:
            affinity = AffinityMode.DISABLE_OMP
        return AdvancedRunSettings(
            max_vol_error_pct_warn=round(self.vol_spin.value(), 3),
            max_wsel_error_warn=wsel_val,
            affinity_mode=affinity,
            max_runtime_minutes=self.timeout_spin.value(),
            compute_sha256=self.sha256_check.isChecked(),
            wsel_customized=customized,
        )
