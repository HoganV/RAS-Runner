"""Run settings, hardware resource budget, and Working Copy output controls panel."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.models import default_scratch_root
from ras_parallel_runner.ui.engine_adapter import HardwareInfoLike
from ras_parallel_runner.ui.formatting import (
    default_wsel_threshold,
    disk_free_gb,
    suggest_sibling_dest,
    wsel_unit_label,
)
from ras_parallel_runner.ui.settings_dialog import AdvancedRunSettings, AdvancedSettingsDialog
from ras_parallel_runner.ui.theme import badge_stylesheet, current_theme


class ResourcePanel(QFrame):
    """Groups concurrency settings, live CPU/RAM budget, Working Copy paths, and options."""

    settings_changed = Signal()
    workers_changed = Signal(int)
    thresholds_changed = Signal(float, float)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self._hardware_info: HardwareInfoLike | None = None
        self._project_prj: Path | None = None
        self._is_metric: bool = False
        self._budget_level: str = "green"
        self._budget_message: str = "Hardware not detected yet."
        self._advanced = AdvancedRunSettings()

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)

        # Row 1: Concurrency spinboxes + Live Hardware Budget
        row1 = QHBoxLayout()
        row1.setSpacing(10)

        workers_lbl = QLabel("&Workers:", self)
        self.workers_spin = QSpinBox(self)
        self.workers_spin.setRange(1, 64)
        self.workers_spin.setValue(2)
        self.workers_spin.setAccessibleName("Simultaneous plan workers")
        self.workers_spin.setToolTip("Number of HEC-RAS plans running concurrently")
        workers_lbl.setBuddy(self.workers_spin)
        row1.addWidget(workers_lbl)
        row1.addWidget(self.workers_spin)

        cores_lbl = QLabel("&Cores/Plan:", self)
        self.cores_spin = QSpinBox(self)
        self.cores_spin.setRange(1, 64)
        self.cores_spin.setValue(2)
        self.cores_spin.setAccessibleName("Solver cores per plan")
        self.cores_spin.setToolTip("Number of solver cores patched into each worker's .p## file")
        cores_lbl.setBuddy(self.cores_spin)
        row1.addWidget(cores_lbl)
        row1.addWidget(self.cores_spin)

        ram_lbl = QLabel("Est. &RAM/Worker:", self)
        self.ram_spin = QDoubleSpinBox(self)
        self.ram_spin.setRange(0.5, 128.0)
        self.ram_spin.setDecimals(1)
        self.ram_spin.setSingleStep(0.5)
        self.ram_spin.setSuffix(" GB")
        self.ram_spin.setValue(3.0)
        self.ram_spin.setAccessibleName("Estimated RAM per worker in gigabytes")
        ram_lbl.setBuddy(self.ram_spin)
        row1.addWidget(ram_lbl)
        row1.addWidget(self.ram_spin)

        self.budget_bar = QProgressBar(self)
        self.budget_bar.setRange(0, 100)
        self.budget_bar.setFixedWidth(96)
        self.budget_bar.setMaximumHeight(16)
        self.budget_bar.setTextVisible(True)
        self.budget_bar.setAccessibleName("CPU core budget utilization")
        row1.addWidget(self.budget_bar)

        theme = current_theme(self)

        self.budget_badge = QLabel("Budget: --", self)
        self.budget_badge.setAccessibleName("Hardware resource budget status")
        self.budget_badge.setStyleSheet(
            badge_stylesheet(
                fg=theme.badge_neutral_fg,
                bg=theme.badge_neutral_bg,
                border=theme.badge_neutral_border,
            )
        )
        row1.addWidget(self.budget_badge)

        row1.addStretch(1)

        self.hw_label = QLabel("", self)
        self.hw_label.setStyleSheet(f"color: {theme.text_muted}; font-size: 11px;")
        row1.addWidget(self.hw_label)

        root.addLayout(row1)

        # Row 2: Working Copy Output & Scratch Folder Controls
        paths_grid = QGridLayout()
        paths_grid.setHorizontalSpacing(6)
        paths_grid.setVerticalSpacing(4)

        dest_lbl = QLabel("&Output Copy:", self)
        self.dest_edit = QLineEdit(self)
        self.dest_edit.setPlaceholderText(
            "Sibling working-copy output folder (source project is never modified)"
        )
        self.dest_edit.setAccessibleName("Working copy destination folder")
        dest_lbl.setBuddy(self.dest_edit)

        self.dest_browse_btn = QPushButton("Browse...", self)
        self.dest_browse_btn.setAccessibleName("Browse working copy destination folder")
        self.dest_new_btn = QPushButton("New Sibling", self)
        self.dest_new_btn.setToolTip(
            "Generate a fresh timestamped sibling working-copy folder next to the source project"
        )
        self.dest_free_label = QLabel("Free: --", self)
        self.dest_free_label.setStyleSheet(
            f"color: {theme.text_muted}; font-size: 11px; min-width: 78px;"
        )

        paths_grid.addWidget(dest_lbl, 0, 0)
        paths_grid.addWidget(self.dest_edit, 0, 1)
        paths_grid.addWidget(self.dest_browse_btn, 0, 2)
        paths_grid.addWidget(self.dest_new_btn, 0, 3)
        paths_grid.addWidget(self.dest_free_label, 0, 4)

        scratch_lbl = QLabel("&Scratch Dir:", self)
        self.scratch_edit = QLineEdit(str(default_scratch_root()), self)
        self.scratch_edit.setPlaceholderText("Local non-synced folder for temporary worker slots")
        self.scratch_edit.setAccessibleName("Worker scratch folder")
        scratch_lbl.setBuddy(self.scratch_edit)

        self.scratch_browse_btn = QPushButton("Browse...", self)
        self.scratch_browse_btn.setAccessibleName("Browse worker scratch folder")
        self.scratch_free_label = QLabel("Free: --", self)
        self.scratch_free_label.setStyleSheet(
            f"color: {theme.text_muted}; font-size: 11px; min-width: 78px;"
        )

        paths_grid.addWidget(scratch_lbl, 1, 0)
        paths_grid.addWidget(self.scratch_edit, 1, 1)
        paths_grid.addWidget(self.scratch_browse_btn, 1, 2)
        paths_grid.addWidget(self.scratch_free_label, 1, 4)
        paths_grid.setColumnStretch(1, 1)

        root.addLayout(paths_grid)

        # Row 3: Run Options & Visible QA Thresholds Summary
        row3 = QHBoxLayout()
        row3.setSpacing(10)

        self.smart_skip_check = QCheckBox("Smart Skip Current", self)
        self.smart_skip_check.setChecked(True)
        self.smart_skip_check.setToolTip(
            "Skip plans whose existing HDF is already verified and newer than inputs"
        )
        row3.addWidget(self.smart_skip_check)

        self.keep_failed_check = QCheckBox("Keep Failed Workers", self)
        self.keep_failed_check.setChecked(True)
        self.keep_failed_check.setToolTip(
            "Retain isolated worker folders under _failed_workers when a plan fails"
        )
        row3.addWidget(self.keep_failed_check)

        self.force_geompre_check = QCheckBox("Force GeomPre", self)
        self.force_geompre_check.setChecked(False)
        row3.addWidget(self.force_geompre_check)

        self.clear_geompre_check = QCheckBox("Clear GeomPre", self)
        self.clear_geompre_check.setChecked(False)
        row3.addWidget(self.clear_geompre_check)

        row3.addStretch(1)

        self.thresholds_label = QLabel(self)
        self.thresholds_label.setStyleSheet(
            badge_stylesheet(
                fg=theme.badge_neutral_fg,
                bg=theme.badge_neutral_bg,
                border=theme.badge_neutral_border,
                bold=False,
            )
        )
        self.thresholds_label.setAccessibleName("Active QA thresholds summary")
        row3.addWidget(self.thresholds_label)

        self.advanced_btn = QPushButton("Thresholds && Advanced...", self)
        self.advanced_btn.setAccessibleName("Open QA thresholds and advanced run settings")
        row3.addWidget(self.advanced_btn)

        root.addLayout(row3)

        # Signals
        self.workers_spin.valueChanged.connect(self._on_workers_changed)
        self.cores_spin.valueChanged.connect(self._emit_settings_changed)
        self.ram_spin.valueChanged.connect(self._emit_settings_changed)
        self.dest_edit.textChanged.connect(self._on_paths_changed)
        self.scratch_edit.textChanged.connect(self._on_paths_changed)
        self.dest_browse_btn.clicked.connect(self._browse_dest)
        self.dest_new_btn.clicked.connect(self.regenerate_sibling_dest)
        self.scratch_browse_btn.clicked.connect(self._browse_scratch)
        self.advanced_btn.clicked.connect(self.open_advanced_dialog)

        self._refresh_thresholds_label()
        self._refresh_disk_labels()

    # ------------------------------------------------------------------
    # Public accessors & state mutators
    # ------------------------------------------------------------------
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

    def dest_folder(self) -> Path | None:
        raw = self.dest_edit.text().strip()
        return Path(raw) if raw else None

    def scratch_root(self) -> Path | None:
        raw = self.scratch_edit.text().strip()
        return Path(raw) if raw else None

    def set_hardware_info(self, info: HardwareInfoLike, *, apply_defaults: bool = True) -> None:
        self._hardware_info = info
        phys = max(1, int(info.physical_cores))
        logical = max(phys, int(info.logical_cores))
        self.hw_label.setText(
            f"Host: {phys}P / {logical}L cores · "
            f"{info.available_ram_gb:.1f}/{info.total_ram_gb:.1f} GB RAM"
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

    def set_budget_assessment(self, level: str, message: str) -> None:
        """Render the hardware.assess_budget result."""
        norm = level.strip().lower()
        if norm not in {"green", "amber", "red"}:
            norm = "amber"
        self._budget_level = norm
        self._budget_message = message

        theme = current_theme(self)
        palette = {
            "green": (theme.badge_ok_fg, theme.badge_ok_bg, theme.badge_ok_border, "OK"),
            "amber": (theme.badge_warn_fg, theme.badge_warn_bg, theme.badge_warn_border, "Tight"),
            "red": (
                theme.badge_err_fg,
                theme.badge_err_bg,
                theme.badge_err_border,
                "Oversubscribed",
            ),
        }
        fg, bg, border, label = palette[norm]
        self.budget_badge.setText(f"Budget: {label}")
        self.budget_badge.setToolTip(message)
        self.budget_badge.setStyleSheet(badge_stylesheet(fg=fg, bg=bg, border=border))

        if self._hardware_info is not None:
            total = self.max_workers * self.num_cores
            denom = max(1, int(self._hardware_info.physical_cores))
            pct = min(100, int(round((total / denom) * 100)))
            self.budget_bar.setValue(pct)
            self.budget_bar.setFormat(f"{total}/{denom}C")
        else:
            self.budget_bar.setValue(0)
            self.budget_bar.setFormat("--")

    def set_project_context(self, project_prj: Path, *, is_metric: bool) -> None:
        """Update suggested sibling destination and unit-aware WSEL default on project load."""
        self._project_prj = project_prj
        self._is_metric = is_metric
        self.dest_edit.setText(
            str(suggest_sibling_dest(project_prj, avoid=self.dest_folder()))
        )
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
        fresh = suggest_sibling_dest(self._project_prj, avoid=self.dest_folder())
        self.dest_edit.setText(str(fresh))
        return fresh

    def set_controls_enabled(self, enabled: bool) -> None:
        for widget in (
            self.workers_spin,
            self.cores_spin,
            self.ram_spin,
            self.dest_edit,
            self.dest_browse_btn,
            self.scratch_edit,
            self.scratch_browse_btn,
            self.smart_skip_check,
            self.keep_failed_check,
            self.force_geompre_check,
            self.clear_geompre_check,
            self.advanced_btn,
        ):
            widget.setEnabled(enabled)
        self.dest_new_btn.setEnabled(enabled and self._project_prj is not None)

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
    # Internal slots
    # ------------------------------------------------------------------
    def _on_workers_changed(self, value: int) -> None:
        self.workers_changed.emit(value)
        self.settings_changed.emit()

    def _emit_settings_changed(self) -> None:
        self.settings_changed.emit()

    def _on_paths_changed(self) -> None:
        self._refresh_disk_labels()
        self.settings_changed.emit()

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
            f" · Max {self._advanced.max_runtime_minutes}m"
            if self._advanced.max_runtime_minutes > 0
            else ""
        )
        self.thresholds_label.setText(
            f"QA Warn: Vol > {vol:.1f}% · WSEL > {wsel:.3g} {unit}{timeout}"
        )
