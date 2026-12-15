"""Advanced run settings and unit-aware hydraulic QA threshold dialog."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.models import AffinityMode
from ras_parallel_runner.ui.formatting import (
    DEFAULT_VOL_ERROR_PCT_WARN,
    default_wsel_threshold,
    wsel_unit_label,
)
from ras_parallel_runner.ui.theme import callout_stylesheet, current_theme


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

        self.setWindowTitle("Run Settings & QA Thresholds")
        self.setMinimumWidth(460)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        # QA thresholds group
        theme = current_theme(self)
        qa_group = QGroupBox("Hydraulic QA Warning Thresholds", self)
        qa_form = QFormLayout(qa_group)
        qa_form.setSpacing(8)

        self.vol_spin = QDoubleSpinBox(qa_group)
        self.vol_spin.setRange(0.01, 100.0)
        self.vol_spin.setDecimals(2)
        self.vol_spin.setSingleStep(0.1)
        self.vol_spin.setSuffix(" %")
        self.vol_spin.setValue(settings.max_vol_error_pct_warn)
        self.vol_spin.setAccessibleName("Maximum volume accounting error warning threshold")
        qa_form.addRow("Max &Volume Error:", self.vol_spin)

        unit = wsel_unit_label(is_metric)
        self.wsel_spin = QDoubleSpinBox(qa_group)
        self.wsel_spin.setRange(0.001, 50.0)
        self.wsel_spin.setDecimals(3 if is_metric else 2)
        self.wsel_spin.setSingleStep(0.005 if is_metric else 0.01)
        self.wsel_spin.setSuffix(f" {unit}")
        self.wsel_spin.setValue(settings.max_wsel_error_warn)
        self.wsel_spin.setAccessibleName("Maximum WSEL error warning threshold")
        qa_form.addRow(f"Max &WSEL Error ({unit}):", self.wsel_spin)

        reset_row = QHBoxLayout()
        unit_name = "SI Metric (m)" if is_metric else "US Customary (ft)"
        default_wsel = default_wsel_threshold(is_metric)
        self.unit_hint_label = QLabel(
            f"Project units: {unit_name} — default: Vol {DEFAULT_VOL_ERROR_PCT_WARN:.1f}%, "
            f"WSEL {default_wsel:.2f} {unit}",
            qa_group,
        )
        self.unit_hint_label.setStyleSheet(f"color: {theme.text_muted}; font-size: 11px;")
        reset_row.addWidget(self.unit_hint_label, 1)

        self.reset_defaults_btn = QPushButton("Reset Defaults", qa_group)
        self.reset_defaults_btn.clicked.connect(self._reset_qa_defaults)
        reset_row.addWidget(self.reset_defaults_btn)
        qa_form.addRow("", reset_row)

        layout.addWidget(qa_group)

        # Execution & manifest group
        exec_group = QGroupBox("Execution & Manifest Options", self)
        exec_form = QFormLayout(exec_group)
        exec_form.setSpacing(8)

        self.affinity_combo = QComboBox(exec_group)
        self.affinity_combo.addItem(
            "Disable OMP Affinity (Recommended — OS-balanced)",
            AffinityMode.DISABLE_OMP,
        )
        self.affinity_combo.addItem(
            "HEC-RAS Default Affinity",
            AffinityMode.HECRAS_DEFAULT,
        )
        self.affinity_combo.setAccessibleName("CPU affinity mode")
        idx = self.affinity_combo.findData(settings.affinity_mode)
        self.affinity_combo.setCurrentIndex(idx if idx >= 0 else 0)
        exec_form.addRow("CPU &Affinity:", self.affinity_combo)

        self.timeout_spin = QSpinBox(exec_group)
        self.timeout_spin.setRange(0, 10080)
        self.timeout_spin.setSingleStep(15)
        self.timeout_spin.setSpecialValueText("No limit")
        self.timeout_spin.setSuffix(" min")
        self.timeout_spin.setValue(settings.max_runtime_minutes)
        self.timeout_spin.setAccessibleName("Maximum runtime per plan in minutes")
        exec_form.addRow("Max &Runtime / Plan:", self.timeout_spin)

        self.sha256_check = QCheckBox(
            "Compute SHA-256 checksums for output HDFs in run_manifest.json",
            exec_group,
        )
        self.sha256_check.setChecked(settings.compute_sha256)
        self.sha256_check.setToolTip(
            "Disabled by default for speed on multi-gigabyte HDF result files."
        )
        exec_form.addRow("", self.sha256_check)

        layout.addWidget(exec_group)

        # Core budgeting guidance note
        tip = QLabel(
            "Tip: Keep Workers × Cores ≤ Physical Cores − 1. For multi-plan batches, "
            "more workers with 2–4 cores per plan typically outperforms assigning many cores "
            "to a single plan.",
            self,
        )
        tip.setWordWrap(True)
        tip.setStyleSheet(callout_stylesheet(theme, padding="8px", font_size_px=11))
        layout.addWidget(tip)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            self,
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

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
