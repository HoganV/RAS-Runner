"""Modal desktop tools for isolated HEC-RAS experiments."""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt, QThread, QUrl, Signal, Slot
from PySide6.QtGui import QCloseEvent, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.engine._workspace_fs import is_same_or_subpath
from ras_parallel_runner.engine.experiments import (
    SWEEP_PARAMETERS,
    BenchmarkTrial,
    ExperimentMode,
    ExperimentProgress,
    ExperimentReport,
    ExperimentRunner,
    QueueEntry,
    SweepRange,
    SweepTemplate,
    TrialResult,
)
from ras_parallel_runner.models.config import BatchConfig
from ras_parallel_runner.models.plan import format_volume_error, format_wsel_number
from ras_parallel_runner.ui.engine_adapter import EngineServices

_TITLES = {
    "queue": "Multi-project batch queue",
    "benchmark": "Core-count benchmark",
    "sweep": "Monte Carlo parameter sweep",
}
_DESCRIPTIONS = {
    "queue": "Projects run top to bottom with the current worker and core settings. "
    "Enter plan numbers such as 01, 03; use * for all plans in a project.",
    "benchmark": "Run the same selected plans with each worker/core pair. "
    "The first verified, comparable setting is the speedup baseline.",
    "sweep": "Draw independent uniform samples and apply the same sample to each selected "
    "unsteady plan. Supported options must already exist as unique numeric plan fields.",
}


class _ExperimentThread(QThread):
    progress = Signal(object)

    def __init__(self, runner: ExperimentRunner, parent: QWidget) -> None:
        super().__init__(parent)
        self.runner = runner
        self.report: ExperimentReport | None = None
        self.error = ""

    def run(self) -> None:
        try:
            self.report = self.runner.run()
        except Exception as exc:
            self.error = str(exc)


class ExperimentsDialog(QDialog):
    """Edit and run one experiment without blocking the Qt event loop."""

    def __init__(
        self,
        config: BatchConfig,
        *,
        services: EngineServices,
        mode: ExperimentMode,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        if mode not in _TITLES:
            raise ValueError(f"Unknown experiment mode: {mode}")
        self._config = replace(config, selected_plans=list(config.selected_plans))
        self._services = services
        self._mode = mode
        self._thread: _ExperimentThread | None = None
        self._report: ExperimentReport | None = None
        self._completed = 0
        self._cancel_requested = False
        self.setWindowTitle(_TITLES[mode])
        self.setModal(True)

        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.editor_group = QWidget()
        self.tabs.addTab(self.editor_group, "Setup")
        editor_layout = QVBoxLayout(self.editor_group)
        editor_layout.setContentsMargins(0, 8, 0, 0)

        explanation = QLabel(
            _DESCRIPTIONS[mode]
            + " Each batch writes to its own working copy. Red CPU/RAM budgets block runs."
        )
        explanation.setWordWrap(True)
        editor_layout.addWidget(explanation)
        if mode != "queue":
            context = QLabel(
                f"{config.project_prj.name}  |  Plans: {', '.join(config.selected_plans)}"
            )
            context.setTextFormat(Qt.TextFormat.PlainText)
            context.setWordWrap(True)
            editor_layout.addWidget(context)

        if mode == "queue":
            self._setup_queue(editor_layout)
        elif mode == "benchmark":
            self._setup_benchmark(editor_layout)
        else:
            self._setup_sweep(editor_layout)
        self.editor.setAccessibleName(f"{_TITLES[mode]} setup")
        # The theme's form-field padding is too tall for an inline table editor.
        self.editor.setStyleSheet(
            "QTableWidget::item { padding: 0 6px; }"
            "QLineEdit { min-height: 0; padding: 0 5px; }"
        )
        self.output = QLineEdit(
            str(
                config.dest_folder
                or config.project_prj.parent.with_name(
                    f"{config.project_prj.parent.name}_experiments"
                )
            )
        )
        self.output.setAccessibleName("Output parent folder")
        output_row = QHBoxLayout()
        output_row.addWidget(QLabel("Output parent folder:"))
        output_row.addWidget(self.output, 1)
        output_row.addWidget(self._button("Browse…", self._choose_output))
        editor_layout.addLayout(output_row)

        self.outcome = QWidget()
        self.tabs.addTab(self.outcome, "Progress and results")
        self.tabs.setTabEnabled(self.tabs.indexOf(self.outcome), False)
        outcome_layout = QVBoxLayout(self.outcome)
        outcome_layout.setContentsMargins(0, 0, 0, 0)
        progress_row = QHBoxLayout()
        self.progress_bar = QProgressBar()
        self.progress_bar.setAccessibleName("Experiment progress")
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setRange(0, 1)
        self.progress_bar.setValue(0)
        progress_row.addWidget(self.progress_bar, 1)
        self.progress_label = QLabel(self.outcome)
        self.progress_label.ensurePolished()
        self.progress_label.setMinimumHeight(self.progress_label.fontMetrics().height())
        progress_row.addWidget(self.progress_label)
        outcome_layout.addLayout(progress_row)
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        self.summary.hide()
        outcome_layout.addWidget(self.summary)
        headers = ["Trial", "Result", "Verified plans", "Wall time", "Units"]
        if mode == "benchmark":
            headers.append("Speedup")
        self.results = self._table(headers)
        self.results.setAccessibleName("Trial results")
        self.results.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.results.itemSelectionChanged.connect(self._show_details)
        self.results.cellDoubleClicked.connect(self._open_trial)
        outcome_layout.addWidget(self.results, 2)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setAccessibleName("Selected trial details")
        self.details.setPlaceholderText("Select a completed trial to see details.")
        outcome_layout.addWidget(self.details, 1)

        self.status = QLabel("Ready.")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        self.open_output_button = self._button("Open output folder", self._open_output)
        self.open_output_button.setEnabled(False)
        actions.addWidget(self.open_output_button)
        self.open_trial_button = self._button("Open trial folder", self._open_trial)
        self.open_trial_button.setEnabled(False)
        actions.addWidget(self.open_trial_button)
        actions.addStretch()
        self.start_button = self._button("Start", self._start)
        self.start_button.setObjectName("primary")
        actions.addWidget(self.start_button)
        self.cancel_button = self._button("Cancel run", self._cancel)
        self.cancel_button.setEnabled(False)
        actions.addWidget(self.cancel_button)
        self.close_button = self._button("Close", self.reject)
        actions.addWidget(self.close_button)
        if config.remote_profile is not None:
            self.status.setText("Select local execution in the main window to use experiments.")
            self.start_button.setEnabled(False)
        self.tabs.currentChanged.connect(self._show_page_actions)
        self._show_page_actions()

        screen = parent.screen() if parent is not None else self.screen()
        # Leave room for the native window frame within the usable desktop.
        available = screen.availableGeometry().adjusted(16, 24, -16, -24)
        self.resize(min(940, available.width()), min(730, available.height()))

    def _show_page_actions(self) -> None:
        in_setup = self.tabs.currentWidget() is self.editor_group
        self.start_button.setVisible(in_setup)
        self.cancel_button.setVisible(not in_setup)
        self.open_output_button.setVisible(not in_setup)
        self.open_trial_button.setVisible(not in_setup)

    @staticmethod
    def _button(text: str, callback) -> QPushButton:
        button = QPushButton(text)
        button.setAutoDefault(False)
        button.clicked.connect(callback)
        return button

    @staticmethod
    def _table(headers: list[str]) -> QTableWidget:
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.verticalHeader().setVisible(False)
        return table

    @staticmethod
    def _append(table: QTableWidget, values: list[str]) -> int:
        row = table.rowCount()
        table.insertRow(row)
        for column, value in enumerate(values):
            table.setItem(row, column, QTableWidgetItem(value))
        return row

    def _setup_queue(self, layout: QVBoxLayout) -> None:
        self.editor = self._table(["Project (.prj)", "Plan numbers"])
        layout.addWidget(self.editor, 1)
        self._append(
            self.editor,
            [
                str(self._config.project_prj),
                ", ".join(self._config.selected_plans),
            ],
        )
        self.editor.selectRow(0)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        buttons.addWidget(self._button("Add projects…", self._add_projects))
        buttons.addWidget(self._button("Replace project…", self._replace_project))
        buttons.addWidget(self._button("Move up", lambda: self._move_row(-1)))
        buttons.addWidget(self._button("Move down", lambda: self._move_row(1)))
        buttons.addWidget(self._button("Remove", self._remove_row))
        buttons.addStretch()

    def _setup_benchmark(self, layout: QVBoxLayout) -> None:
        self.editor = self._table(["Workers", "Cores per worker"])
        layout.addWidget(self.editor, 1)
        self._suggest_trials()
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        buttons.addWidget(self._button("Add trial", self._add_trial))
        buttons.addWidget(self._button("Move up", lambda: self._move_row(-1)))
        buttons.addWidget(self._button("Move down", lambda: self._move_row(1)))
        buttons.addWidget(self._button("Remove", self._remove_row))
        buttons.addStretch()

    def _add_trial(self) -> None:
        self._select_editor_row(self._append(self.editor, ["1", "1"]))

    def _suggest_trials(self) -> None:
        config = self._config
        info = self._services.detect_hardware()
        cap = max(1, info.physical_cores - 1)
        candidates = [(1, 1), (1, 2), (config.max_workers, config.num_cores)]
        candidates.extend((workers, cap // workers) for workers in (1, 2, 4) if cap >= workers)
        for workers, cores in dict.fromkeys(candidates):
            if workers > len(config.selected_plans):
                continue
            level, _ = self._services.assess_budget(
                info, workers, cores, ram_per_worker_gb=config.ram_per_worker_gb
            )
            if level in {"green", "amber"}:
                self._append(self.editor, [str(workers), str(cores)])

    def _setup_sweep(self, layout: QVBoxLayout) -> None:
        form = QGridLayout()
        layout.addLayout(form)
        self.seed = QLineEdit("42")
        self.samples = QSpinBox()
        self.samples.setRange(1, 1000)
        self.samples.setValue(10)
        self.units = QComboBox()
        self.units.addItem("Not needed (no length parameters)", None)
        self.units.addItem("Meters (m)", "m")
        self.units.addItem("Feet (ft)", "ft")
        fields = (
            ("Random seed:", self.seed),
            ("Samples:", self.samples),
            ("Tolerance units:", self.units),
        )
        for column, (text, field) in enumerate(fields):
            label = QLabel(text)
            label.setBuddy(field)
            form.addWidget(label, 0, column)
            form.addWidget(field, 1, column)
        form.setColumnStretch(0, 1)
        form.setColumnStretch(2, 1)
        self.editor = self._table(["Exact plan option", "Minimum", "Maximum"])
        layout.addWidget(self.editor, 1)
        self._append_parameter("UNET D2 Theta", "0.6", "1.0")
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        buttons.addWidget(self._button("Add parameter", lambda: self._append_parameter()))
        buttons.addWidget(self._button("Remove", self._remove_row))
        buttons.addStretch()
        buttons.addWidget(self._button("Load template…", self._load_template))
        buttons.addWidget(self._button("Save template…", self._save_template))

    def _append_parameter(
        self, key: str = SWEEP_PARAMETERS[0], low: str = "", high: str = ""
    ) -> None:
        row = self._append(self.editor, ["", low, high])
        key_picker = QComboBox()
        key_picker.setAccessibleName("Exact plan option")
        key_picker.addItems(SWEEP_PARAMETERS)
        key_picker.setCurrentText(key)
        self.editor.setCellWidget(row, 0, key_picker)
        # Leave room for the full themed combo box and the table's grid line.
        self.editor.setRowHeight(
            row, max(self.editor.rowHeight(row), key_picker.sizeHint().height() + 1)
        )
        key_picker.installEventFilter(self)
        self._select_editor_row(row)

    def _select_editor_row(self, row: int) -> None:
        self.editor.selectRow(row)
        self.editor.scrollToItem(self.editor.item(row, 0))

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.FocusIn and isinstance(watched, QComboBox):
            for row in range(self.editor.rowCount()):
                if self.editor.cellWidget(row, 0) is watched:
                    self.editor.selectRow(row)
                    break
        return super().eventFilter(watched, event)

    def _remove_row(self) -> None:
        row = self.editor.currentRow()
        if row >= 0:
            self.editor.removeRow(row)

    def _move_row(self, direction: int) -> None:
        source = self.editor.currentRow()
        target = source + direction
        if source < 0 or not 0 <= target < self.editor.rowCount():
            return
        for column in range(self.editor.columnCount()):
            first = self.editor.takeItem(source, column)
            second = self.editor.takeItem(target, column)
            self.editor.setItem(source, column, second)
            self.editor.setItem(target, column, first)
        self._select_editor_row(target)

    def _add_projects(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self, "Add HEC-RAS projects", str(self._config.project_prj.parent), "HEC-RAS (*.prj)"
        )
        for name in files:
            self._append(self.editor, [name, "*"])
        if files:
            self._select_editor_row(self.editor.rowCount() - 1)

    def _replace_project(self) -> None:
        row = self.editor.currentRow()
        if row < 0:
            return
        name, _ = QFileDialog.getOpenFileName(
            self, "Replace HEC-RAS project", str(self._config.project_prj.parent), "HEC-RAS (*.prj)"
        )
        if name:
            self.editor.item(row, 0).setText(name)
            self.editor.item(row, 1).setText("*")

    def _choose_output(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self, "Output parent folder", self.output.text()
        )
        if directory:
            self.output.setText(directory)

    def _template(self) -> SweepTemplate:
        ranges = []
        for row in range(self.editor.rowCount()):
            key = self.editor.cellWidget(row, 0).currentText()
            try:
                low, high = (float(self.editor.item(row, col).text()) for col in (1, 2))
            except ValueError as exc:
                raise ValueError(f"{key}: enter numeric minimum and maximum values.") from exc
            ranges.append(SweepRange(key, low, high))
        try:
            seed = int(self.seed.text())
        except ValueError as exc:
            raise ValueError("Enter an integer random seed.") from exc
        return SweepTemplate(seed, self.samples.value(), tuple(ranges), self.units.currentData())

    def _load_template(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Load sweep template", "", "JSON (*.json)")
        if not path:
            return
        try:
            template = SweepTemplate.load(Path(path))
        except (ValueError, OSError) as exc:
            self.status.setText(f"Template could not be loaded: {exc}")
            return
        self.seed.setText(str(template.seed))
        self.samples.setValue(template.trials)
        self.units.setCurrentIndex(self.units.findData(template.length_units))
        self.editor.setRowCount(0)
        for parameter in template.parameters:
            self._append_parameter(parameter.key, str(parameter.low), str(parameter.high))
        self.status.setText(f"Loaded {Path(path).name}.")

    def _save_template(self) -> None:
        try:
            template = self._template()
            path, _ = QFileDialog.getSaveFileName(
                self, "Save sweep template", "sweep.json", "JSON (*.json)"
            )
            if not path:
                return
            target = Path(path)
            if not target.suffix:
                target = target.with_suffix(".json")
            if is_same_or_subpath(target, self._config.project_prj.parent):
                raise ValueError("Save the template outside the source project folder.")
            template.save(target)
        except (ValueError, OSError) as exc:
            self.status.setText(f"Template could not be saved: {exc}")
            return
        self.status.setText(f"Saved {target.name}.")

    def _queue(self) -> tuple[QueueEntry, ...]:
        entries = []
        for row in range(self.editor.rowCount()):
            path = self.editor.item(row, 0).text().strip()
            if not path:
                raise ValueError(f"Queue row {row + 1} needs a project path.")
            plans = self.editor.item(row, 1).text().strip()
            selected = (
                None
                if plans == "*"
                else tuple(
                    match.removeprefix("p").zfill(2)
                    if re.fullmatch(r"p?[0-9]{1,2}", match)
                    else match
                    for match in re.split(r"[\s,;]+", plans.casefold())
                    if match
                )
            )
            entries.append(QueueEntry(Path(path), selected))
        return tuple(entries)

    def _benchmark(self) -> tuple[BenchmarkTrial, ...]:
        trials = []
        for row in range(self.editor.rowCount()):
            try:
                workers, cores = (int(self.editor.item(row, col).text()) for col in (0, 1))
            except ValueError as exc:
                raise ValueError(
                    f"Trial {row + 1}: enter whole numbers for workers and cores."
                ) from exc
            trials.append(BenchmarkTrial(workers, cores))
        return tuple(trials)

    @Slot()
    def _start(self) -> None:
        if (
            self._thread is not None
            or self.tabs.currentWidget() is not self.editor_group
            or not self.start_button.isEnabled()
        ):
            return
        try:
            output = self.output.text().strip()
            if not output:
                raise ValueError("Choose an output parent folder.")
            queue = self._queue() if self._mode == "queue" else ()
            benchmark = self._benchmark() if self._mode == "benchmark" else ()
            sweep = self._template() if self._mode == "sweep" else None
            runner = ExperimentRunner(
                self._config,
                services=self._services,
                mode=self._mode,
                output_parent=Path(output),
                queue=queue,
                benchmark=benchmark,
                sweep=sweep,
                emit=lambda update: thread.progress.emit(update),
            )
        except (OSError, ValueError) as exc:
            self.status.setText(str(exc))
            return
        thread = _ExperimentThread(runner, self)
        thread.progress.connect(self._on_progress)
        thread.finished.connect(self._finished)
        self._thread = thread
        self._report = None
        self._completed = 0
        self._cancel_requested = False
        self.results.setRowCount(0)
        self.details.clear()
        self.summary.clear()
        self.summary.hide()
        self.progress_label.clear()
        self.progress_bar.setRange(0, 0)
        self.status.setText("Checking paths and hardware budget…")
        self.start_button.setEnabled(False)
        self.cancel_button.setEnabled(True)
        self.close_button.setEnabled(False)
        self.open_output_button.setEnabled(False)
        self.open_trial_button.setEnabled(False)
        self.tabs.setTabEnabled(self.tabs.indexOf(self.outcome), True)
        self.tabs.setCurrentWidget(self.outcome)
        self.tabs.setTabEnabled(self.tabs.indexOf(self.editor_group), False)
        thread.start()

    @Slot()
    def _cancel(self) -> None:
        if self._thread is not None and not self._cancel_requested:
            self._cancel_requested = True
            self.status.setText("Cancelling; waiting for the current batch to stop and clean up…")
            self.cancel_button.setEnabled(False)
            self._thread.runner.cancel()

    @Slot(object)
    def _on_progress(self, update: ExperimentProgress) -> None:
        if self._thread is None:
            return
        if update.result is not None:
            self._completed += 1
            self._show_completed_progress(self._completed, update.total)
            self._add_result(update.result)
        if not self._cancel_requested and update.index >= self._completed:
            self.status.setText(update.message)

    @Slot()
    def _finished(self) -> None:
        thread = self._thread
        if thread is None:
            return
        self._thread = None
        self._report = thread.report
        self.tabs.setTabEnabled(self.tabs.indexOf(self.editor_group), True)
        self.start_button.setEnabled(True)
        self.cancel_button.setEnabled(False)
        self.close_button.setEnabled(True)
        report = self._report
        if report is None:
            self.progress_bar.setRange(0, 1)
            self.progress_bar.setValue(0)
            self.progress_label.clear()
            self.status.setText(thread.error or "Experiment stopped before a report was written.")
        else:
            self._present_report(report)
        thread.deleteLater()

    def _present_report(self, report: ExperimentReport) -> None:
        self.results.setRowCount(0)
        completed = sum(row.state != "not_run" for row in report.trials)
        self._show_completed_progress(completed, len(report.trials))
        for trial in report.trials:
            self._add_result(trial)
        self.open_output_button.setEnabled(True)
        verified = sum(row.state == "verified" for row in report.trials)
        state = "Cancelled" if report.cancelled else "Finished"
        self.status.setText(
            f"{state} — {verified} of {len(report.trials)} batches verified. Report: {report.path}"
        )
        if benchmark := report.benchmark:
            fastest = report.trials[benchmark.recommended_trial - 1]
            self.summary.setText(
                f"Fastest comparable setting: {fastest.layout.label} workers × cores "
                f"({benchmark.speedups[fastest.index]:.2f}× vs trial {benchmark.baseline_trial})."
            )
        elif self._mode == "benchmark":
            self.summary.setText(
                "No recommendation: at least two verified comparable trials are needed."
            )
        self.summary.setVisible(bool(self.summary.text()))
        first_issue = next((row.index - 1 for row in report.trials if row.state == "failed"), 0)
        self.results.selectRow(first_issue)
        if item := self.results.item(first_issue, 0):
            self.results.scrollToItem(item)

    def _show_completed_progress(self, completed: int, total: int) -> None:
        self.progress_bar.setRange(0, max(1, total))
        self.progress_bar.setValue(completed)
        self.progress_label.setText(f"{completed} / {total} completed" if total else "")

    def _add_result(self, trial: TrialResult) -> None:
        wall = "—" if trial.elapsed_seconds is None else f"{trial.elapsed_seconds:.2f} s"
        row_values = [
            f"{trial.index}. {trial.label}",
            trial.state.replace("_", " "),
            f"{trial.verified_plans}/{len(trial.plans)}",
            wall,
            trial.project_units or "—",
        ]
        if self._mode == "benchmark":
            summary = self._report.benchmark if self._report else None
            speedup = summary.speedups.get(trial.index) if summary else None
            row_values.append("—" if speedup is None else f"{speedup:.2f}×")
        row = self._append(self.results, row_values)
        self.results.item(row, 0).setData(Qt.ItemDataRole.UserRole, trial)

    def _selected_result(self) -> TrialResult | None:
        item = self.results.item(self.results.currentRow(), 0)
        return item.data(Qt.ItemDataRole.UserRole) if item is not None else None

    @Slot()
    def _show_details(self) -> None:
        trial = self._selected_result()
        self.open_trial_button.setEnabled(trial is not None and trial.output_dir is not None)
        if trial is None:
            self.details.clear()
            return
        lines = [str(trial.project_prj), f"Plans: {', '.join(trial.plans) or '—'}"]
        if trial.output_dir:
            lines.append(f"Output: {trial.output_dir}")
        if trial.parameters:
            lines.extend(f"{key} = {value}" for key, value in trial.parameters.items())
        for plan in trial.plan_results:
            line = f"p{plan['plan']}: {plan['state'].replace('_', ' ')}"
            if "max_wsel_error" in plan:
                wsel = format_wsel_number(plan["max_wsel_error"])
                line += f" · WSEL error {wsel} {trial.project_units}"
            if "volume_error_pct" in plan:
                line += f" · Volume error {format_volume_error(plan['volume_error_pct'])}"
            if plan["message"]:
                line += f" · {plan['message']}"
            lines.append(line)
        lines.extend(trial.notes)
        self.details.setPlainText("\n".join(lines))

    @Slot()
    def _open_output(self) -> None:
        if self._report:
            self._open_folder(self._report.directory)

    @Slot()
    def _open_trial(self, *_args) -> None:
        trial = self._selected_result()
        if trial and trial.output_dir:
            self._open_folder(trial.output_dir)

    def _open_folder(self, path: Path) -> None:
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            self.status.setText(f"Could not open {path}.")

    def done(self, result: int) -> None:
        if self._thread is None:
            super().done(result)
        elif not self._cancel_requested:
            self.status.setText("Cancel the run or let it finish before closing this window.")

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._thread is not None:
            self.done(QDialog.DialogCode.Rejected)
            event.ignore()
        else:
            super().closeEvent(event)
