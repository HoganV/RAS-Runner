"""Plan table model, filtering proxy, and native progress bar delegate."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QRect,
    QSortFilterProxyModel,
    Qt,
    Signal,
)
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionProgressBar,
    QStyleOptionViewItem,
)

from ras_parallel_runner.models import (
    ExistingResultStatus,
    PlanDescriptor,
    PlanFinishedEvent,
    PlanJob,
    PlanProgressEvent,
    PlanState,
    PlanStateEvent,
)
from ras_parallel_runner.ui.design import tokens
from ras_parallel_runner.ui.engine_adapter import PAUSE_STAGES, PAUSED_STAGE, RESUMING_STAGE
from ras_parallel_runner.ui.formatting import (
    DEFAULT_VOL_ERROR_PCT_WARN,
    default_wsel_threshold,
    existing_result_color,
    existing_status_label,
    flow_component_tag,
    format_component_tag,
    format_duration,
    format_qa_cell,
    format_volume_error,
    format_wsel,
    is_active_state,
    is_terminal_state,
    state_display_label,
    state_palette,
)

SORT_ROLE = Qt.ItemDataRole.UserRole + 1
PROGRESS_DATA_ROLE = Qt.ItemDataRole.UserRole + 2
PLAN_NUMBER_ROLE = Qt.ItemDataRole.UserRole + 3

_EXISTING_STATUS_SEARCH_TERMS: dict[ExistingResultStatus, tuple[str, ...]] = {
    ExistingResultStatus.MISSING: ("Missing", "No results"),
    ExistingResultStatus.COMPLETE: ("Complete", "Current"),
    ExistingResultStatus.STALE: ("Stale", "Outdated"),
    ExistingResultStatus.INCOMPLETE: ("Incomplete",),
}


class PlanTableModel(QAbstractTableModel):
    """Qt table model tracking loaded HEC-RAS plans, selection, and live run state."""

    COL_PLAN = 0
    COL_TITLE = 1
    COL_GEOM = 2
    COL_FLOW = 3
    COL_TYPE = 4
    COL_EXISTING = 5
    COL_STATUS = 6
    COL_PROGRESS = 7
    COL_ELAPSED = 8
    COL_QA = 9

    HEADERS = (
        "Plan",
        "Title",
        "Geom",
        "Flow",
        "Type",
        "Existing HDF",
        "Status",
        "Progress",
        "Elapsed",
        "QA",
    )

    selection_changed = Signal(int, int)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._jobs: list[PlanJob] = []
        self._row_by_plan: dict[str, int] = {}
        self._selection_locked: bool = False
        self._is_metric: bool = False
        self._max_vol_warn: float = DEFAULT_VOL_ERROR_PCT_WARN
        self._max_wsel_warn: float = default_wsel_threshold(False)
        self._run_thresholds: dict[str, tuple[float, float]] = {}

    # ------------------------------------------------------------------
    # Qt model interface
    # ------------------------------------------------------------------
    def rowCount(
        self, parent: QModelIndex | QPersistentModelIndex | None = None
    ) -> int:
        if parent is not None and parent.isValid():
            return 0
        return len(self._jobs)

    def columnCount(
        self, parent: QModelIndex | QPersistentModelIndex | None = None
    ) -> int:
        if parent is not None and parent.isValid():
            return 0
        return len(self.HEADERS)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> object:
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            if 0 <= section < len(self.HEADERS):
                return self.HEADERS[section]
        return None

    def flags(self, index: QModelIndex | QPersistentModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        base = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if not self._selection_locked:
            base |= Qt.ItemFlag.ItemIsDragEnabled
        if index.column() == self.COL_PLAN and not self._selection_locked:
            base |= Qt.ItemFlag.ItemIsUserCheckable
        return base

    def data(
        self,
        index: QModelIndex | QPersistentModelIndex,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> object:
        if not index.isValid() or not (0 <= index.row() < len(self._jobs)):
            return None

        job = self._jobs[index.row()]
        desc = job.descriptor
        col = index.column()

        if role == PLAN_NUMBER_ROLE:
            return desc.plan_number

        if role == Qt.ItemDataRole.CheckStateRole and col == self.COL_PLAN:
            return Qt.CheckState.Checked if job.selected else Qt.CheckState.Unchecked

        if role == Qt.ItemDataRole.DisplayRole:
            return self._display_text(job, col)

        if role == SORT_ROLE:
            return self._sort_value(job, col)

        if role == PROGRESS_DATA_ROLE and col == self.COL_PROGRESS:
            return {
                "state": job.state,
                "worker_id": job.worker_id,
                "percent": job.progress_percent,
                "stage": job.stage,
                "eta_seconds": job.eta_seconds,
                "sim_time": job.sim_time,
                "is_steady": desc.is_steady,
            }

        if role == Qt.ItemDataRole.TextAlignmentRole:
            if col in {self.COL_GEOM, self.COL_FLOW, self.COL_TYPE, self.COL_EXISTING}:
                return int(Qt.AlignmentFlag.AlignCenter)
            if col == self.COL_ELAPSED:
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        if role == Qt.ItemDataRole.ForegroundRole:
            if col in {self.COL_STATUS, self.COL_QA}:
                fg, _ = self._state_colors(job, col)
                return QBrush(QColor(fg))
            if col == self.COL_EXISTING:
                return QBrush(QColor(existing_result_color(desc.existing_status, tokens())))

        if role == Qt.ItemDataRole.BackgroundRole:
            if col == self.COL_STATUS and job.state is not PlanState.PENDING:
                _, bg = self._state_colors(job, col)
                return QBrush(QColor(bg))
            if col == self.COL_QA and (
                job.needs_review or job.state in {PlanState.COMPLETED, PlanState.FAILED}
            ):
                _, bg = self._state_colors(job, col)
                return QBrush(QColor(bg))

        if role == Qt.ItemDataRole.FontRole:
            if col == self.COL_PLAN or (
                col == self.COL_STATUS and job.state is not PlanState.PENDING
            ):
                font = QFont()
                font.setBold(True)
                return font

        if role == Qt.ItemDataRole.ToolTipRole:
            return self._tooltip_text(job, col)

        return None

    def setData(
        self,
        index: QModelIndex | QPersistentModelIndex,
        value: object,
        role: int = Qt.ItemDataRole.EditRole,
    ) -> bool:
        if (
            not index.isValid()
            or index.column() != self.COL_PLAN
            or role != Qt.ItemDataRole.CheckStateRole
            or self._selection_locked
        ):
            return False

        job = self._jobs[index.row()]
        checked = value == Qt.CheckState.Checked or value == Qt.CheckState.Checked.value
        if job.selected != checked:
            job.selected = checked
            self.dataChanged.emit(index, index, [Qt.ItemDataRole.CheckStateRole])
            self._emit_selection_changed()
        return True

    # ------------------------------------------------------------------
    # Data population & configuration
    # ------------------------------------------------------------------
    def set_plans(
        self,
        descriptors: Sequence[PlanDescriptor],
        *,
        is_metric: bool = False,
        max_vol_warn: float = DEFAULT_VOL_ERROR_PCT_WARN,
        max_wsel_warn: float | None = None,
    ) -> None:
        """Replace all plans in the model."""
        self.beginResetModel()
        self._run_thresholds.clear()
        self._is_metric = is_metric
        self._max_vol_warn = max_vol_warn
        self._max_wsel_warn = (
            default_wsel_threshold(is_metric) if max_wsel_warn is None else max_wsel_warn
        )
        self._jobs = [
            PlanJob(
                descriptor=desc,
                selected=(desc.existing_status is not ExistingResultStatus.COMPLETE),
            )
            for desc in descriptors
        ]
        self._row_by_plan = {job.plan_number: idx for idx, job in enumerate(self._jobs)}
        self.endResetModel()
        self._emit_selection_changed()

    def clear(self) -> None:
        """Remove all rows from the model."""
        self.beginResetModel()
        self._jobs.clear()
        self._row_by_plan.clear()
        self._run_thresholds.clear()
        self.endResetModel()
        self._emit_selection_changed()

    def set_thresholds(
        self,
        *,
        is_metric: bool,
        max_vol_warn: float,
        max_wsel_warn: float,
    ) -> None:
        """Update QA display thresholds and refresh the QA column."""
        self._is_metric = is_metric
        self._max_vol_warn = max_vol_warn
        self._max_wsel_warn = max_wsel_warn
        if self._jobs:
            top = self.index(0, self.COL_QA)
            bottom = self.index(len(self._jobs) - 1, self.COL_QA)
            self.dataChanged.emit(top, bottom)

    def qa_thresholds_for(self, plan_number: str) -> tuple[float, float]:
        """Use the limits that produced each row, including across partial retries."""
        return self._run_thresholds.get(plan_number, (self._max_vol_warn, self._max_wsel_warn))

    def set_selection_locked(self, locked: bool) -> None:
        """Lock or unlock checkbox editing (e.g. while a batch is active)."""
        if self._selection_locked == locked:
            return
        self._selection_locked = locked
        if self._jobs:
            top = self.index(0, self.COL_PLAN)
            bottom = self.index(len(self._jobs) - 1, self.COL_PLAN)
            self.dataChanged.emit(top, bottom)

    # ------------------------------------------------------------------
    # Selection helpers
    # ------------------------------------------------------------------
    def select_all(self) -> None:
        if self._selection_locked:
            return
        for job in self._jobs:
            job.selected = True
        self._notify_all_checkboxes()

    def select_none(self) -> None:
        if self._selection_locked:
            return
        for job in self._jobs:
            job.selected = False
        self._notify_all_checkboxes()

    def select_stale_or_missing(self) -> None:
        if self._selection_locked:
            return
        for job in self._jobs:
            job.selected = job.descriptor.existing_status in {
                ExistingResultStatus.MISSING,
                ExistingResultStatus.STALE,
                ExistingResultStatus.INCOMPLETE,
            }
        self._notify_all_checkboxes()

    def select_failed(self) -> None:
        if self._selection_locked:
            return
        for job in self._jobs:
            job.selected = job.state in {PlanState.FAILED, PlanState.CANCELLED} or (
                job.state is PlanState.PENDING
                and job.descriptor.existing_status is ExistingResultStatus.INCOMPLETE
            )
        self._notify_all_checkboxes()

    def select_plan_numbers(
        self, plan_numbers: Sequence[str]
    ) -> tuple[list[str], list[str]]:
        """Select exactly the specified plan numbers, returning (matched, missing)."""
        if self._selection_locked:
            return ([], list(plan_numbers))
        normalized = [p.strip().removeprefix("p").removeprefix("P") for p in plan_numbers]
        wanted = set(normalized)
        matched: list[str] = []
        for job in self._jobs:
            if job.plan_number in wanted:
                job.selected = True
                matched.append(job.plan_number)
            else:
                job.selected = False
        missing = list(dict.fromkeys(p for p in normalized if p not in self._row_by_plan))
        self._notify_all_checkboxes()
        return (matched, missing)

    def toggle_row(self, row: int) -> None:
        if self._selection_locked or not (0 <= row < len(self._jobs)):
            return
        idx = self.index(row, self.COL_PLAN)
        new_state = (
            Qt.CheckState.Unchecked
            if self._jobs[row].selected
            else Qt.CheckState.Checked
        )
        self.setData(idx, new_state, Qt.ItemDataRole.CheckStateRole)

    def selected_jobs(self) -> list[PlanJob]:
        return [job for job in self._jobs if job.selected]

    def selected_plan_numbers(self) -> list[str]:
        return [job.plan_number for job in self._jobs if job.selected]

    def selected_descriptors(self) -> list[PlanDescriptor]:
        return [job.descriptor for job in self._jobs if job.selected]

    def counts_summary(self) -> tuple[int, int]:
        selected = sum(1 for job in self._jobs if job.selected)
        return (selected, len(self._jobs))

    def job_at(self, row: int) -> PlanJob | None:
        if 0 <= row < len(self._jobs):
            return self._jobs[row]
        return None

    def job_for_plan(self, plan_number: str) -> PlanJob | None:
        row = self._row_by_plan.get(plan_number)
        return self._jobs[row] if row is not None else None

    def all_jobs(self) -> list[PlanJob]:
        return list(self._jobs)

    def set_row_order(self, numbers: list[str]) -> None:
        """Reorder existing jobs without discarding selection, results or QA settings."""
        if self._selection_locked:
            return
        if len(numbers) != len(self._jobs) or set(numbers) != self._row_by_plan.keys():
            raise ValueError("The new order must include every plan exactly once.")
        self.beginResetModel()
        self._jobs = [self._jobs[self._row_by_plan[n]] for n in numbers]
        self._row_by_plan = {n: idx for idx, n in enumerate(numbers)}
        self.endResetModel()

    # ------------------------------------------------------------------
    # Live run event updates
    # ------------------------------------------------------------------
    def prepare_for_run(self, plan_numbers: Sequence[str]) -> None:
        """Reset selected plans to QUEUED before starting a new batch."""
        target = set(plan_numbers)
        for row, job in enumerate(self._jobs):
            if job.plan_number in target:
                self._run_thresholds[job.plan_number] = (self._max_vol_warn, self._max_wsel_warn)
                job.state = PlanState.QUEUED
                job.worker_id = None
                job.stage = "Queued"
                job.progress_percent = 0.0
                job.sim_time = ""
                job.eta_seconds = None
                job.started_at = None
                job.finished_at = None
                job.status_message = ""
                job.qa = type(job.qa)()
                self._emit_row_changed(row)

    def mark_unfinished_plans(
        self,
        plan_numbers: Sequence[str],
        state: PlanState,
        message: str = "",
    ) -> list[str]:
        """Transition any non-terminal plans from a batch to a terminal fallback state."""
        target = set(plan_numbers)
        updated: list[str] = []
        now = datetime.now()
        for row, job in enumerate(self._jobs):
            if job.plan_number not in target or is_terminal_state(job.state):
                continue
            self._set_job_state(job, state)
            job.eta_seconds = None
            if job.finished_at is None:
                job.finished_at = now
            if message:
                job.status_message = message
            self._emit_row_changed(row)
            updated.append(job.plan_number)
        return updated

    def apply_state_event(self, event: PlanStateEvent) -> None:
        row = self._row_by_plan.get(event.plan_number)
        if row is None:
            return
        job = self._jobs[row]
        if is_terminal_state(job.state) and (
            not is_terminal_state(event.state)
            or (job.state is PlanState.CANCELLED and event.state is not PlanState.CANCELLED)
        ):
            return
        state_changed = job.state is not event.state
        self._set_job_state(job, event.state, event.worker_id)
        if event.message or (state_changed and is_terminal_state(event.state)):
            job.status_message = event.message
        if is_active_state(event.state) and job.started_at is None:
            job.started_at = datetime.now()
        if is_terminal_state(event.state):
            if job.finished_at is None:
                job.finished_at = datetime.now()
            job.eta_seconds = None
        if event.state is PlanState.QUEUED:
            job.started_at = None
        elif event.state is PlanState.SKIPPED:
            job.progress_percent = 100.0
            job.stage = "Current"
        elif event.state is PlanState.STAGING:
            job.stage = "Staging"
        elif event.state is PlanState.PREPROCESSING:
            job.worker_id = event.worker_id
            job.stage = event.message or "Geometry Preprocessor"
            job.status_message = event.message
            job.progress_percent = job.eta_seconds = None
            job.sim_time = ""
        elif event.state is PlanState.VERIFYING:
            job.stage = "Verifying HDF"
        elif event.state is PlanState.CONSOLIDATING:
            job.stage = "Copying results"
        self._emit_row_changed(row)

    def apply_progress_event(self, event: PlanProgressEvent) -> None:
        row = self._row_by_plan.get(event.plan_number)
        if row is None:
            return
        job = self._jobs[row]
        if not is_active_state(job.state):
            return
        # Shared progress belongs to the representative's assigned worker.
        if job.state is PlanState.PREPROCESSING and event.worker_id != job.worker_id:
            return
        if job.started_at is None:
            job.started_at = datetime.now()
        job.worker_id = event.worker_id
        pause_status = job.state is PlanState.RUNNING and event.stage in PAUSE_STAGES
        if not pause_status or event.percent is not None:
            job.progress_percent = event.percent
        if job.state is PlanState.PREPROCESSING:
            job.stage = event.stage or job.stage
            job.status_message = job.stage
        else:
            job.stage = event.stage
            if not pause_status or event.sim_time:
                job.sim_time = event.sim_time
            job.eta_seconds = None if pause_status else event.eta_seconds
        self._emit_row_changed(row, first_col=self.COL_STATUS, last_col=self.COL_ELAPSED)

    def apply_finished_event(self, event: PlanFinishedEvent) -> PlanJob | None:
        row = self._row_by_plan.get(event.plan_number)
        if row is None:
            return None
        job = self._jobs[row]
        if not is_terminal_state(event.state) or (
            job.state is PlanState.CANCELLED and event.state is not PlanState.CANCELLED
        ):
            return None
        state_changed = job.state is not event.state
        self._set_job_state(job, event.state)
        job.qa = event.metrics
        job.finished_at = datetime.now()
        if state_changed or event.metrics.summary_message:
            job.status_message = event.metrics.summary_message
        if event.state in {
            PlanState.COMPLETED,
            PlanState.COMPLETED_WITH_WARNINGS,
            PlanState.SKIPPED,
        }:
            job.progress_percent = 100.0
        job.eta_seconds = None
        self._emit_row_changed(row)
        return job

    @staticmethod
    def _set_job_state(job: PlanJob, state: PlanState, worker_id: int | None = None) -> None:
        if (
            state is PlanState.QUEUED
            or (job.state is PlanState.PREPROCESSING and state is not PlanState.PREPROCESSING)
            or (state is PlanState.CANCELLED and job.stage == "Geometry Preprocessor")
        ):
            job.worker_id = worker_id if is_active_state(state) else None
            job.stage = state_display_label(state)
            if job.state is not state:
                job.status_message = ""
            job.sim_time = ""
            job.progress_percent = job.eta_seconds = None
        elif worker_id is not None and job.state is not PlanState.CANCELLED:
            job.worker_id = worker_id
        if state is not PlanState.RUNNING and job.stage in PAUSE_STAGES:
            job.stage = state_display_label(state)
        job.state = state

    def tick_elapsed(self) -> None:
        """Refresh elapsed column for all currently active jobs."""
        for row, job in enumerate(self._jobs):
            if is_active_state(job.state) and job.started_at is not None:
                idx = self.index(row, self.COL_ELAPSED)
                self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DisplayRole])

    # ------------------------------------------------------------------
    # Internal formatting helpers
    # ------------------------------------------------------------------
    def _display_text(self, job: PlanJob, col: int) -> str:
        desc = job.descriptor
        if col == self.COL_PLAN:
            return desc.plan_tag
        if col == self.COL_TITLE:
            return desc.plan_title or desc.short_id or desc.plan_tag
        if col == self.COL_GEOM:
            return format_component_tag("g", desc.geometry_number)
        if col == self.COL_FLOW:
            return flow_component_tag(desc)
        if col == self.COL_TYPE:
            return desc.flow_type_label
        if col == self.COL_EXISTING:
            return existing_status_label(desc.existing_status)
        if col == self.COL_STATUS:
            label = (
                job.stage
                if job.state is PlanState.RUNNING and job.stage in {PAUSED_STAGE, RESUMING_STAGE}
                else state_display_label(job.state, needs_review=job.needs_review)
            )
            if job.worker_id is not None and is_active_state(job.state):
                return f"{label} (W{job.worker_id})"
            return label
        if col == self.COL_PROGRESS:
            return self._progress_text(job)
        if col == self.COL_ELAPSED:
            return format_duration(self._elapsed_seconds(job))
        if col == self.COL_QA:
            max_vol, max_wsel = self.qa_thresholds_for(job.plan_number)
            return format_qa_cell(
                job,
                is_metric=self._is_metric,
                max_vol_warn=max_vol,
                max_wsel_warn=max_wsel,
            )
        return ""

    def _progress_text(self, job: PlanJob) -> str:
        if job.state is PlanState.PENDING:
            return "--"
        if job.state is PlanState.QUEUED:
            return "Queued"
        if job.state is PlanState.SKIPPED:
            return "100% (Current)"
        if job.state in {PlanState.COMPLETED, PlanState.COMPLETED_WITH_WARNINGS}:
            return "100%"
        if job.state in {PlanState.FAILED, PlanState.CANCELLED}:
            if job.progress_percent is not None:
                return f"{int(round(job.progress_percent))}%"
            return state_display_label(job.state)
        if job.state is PlanState.PREPROCESSING:
            if job.progress_percent is None:
                return job.stage
            return f"{job.stage} · {int(round(job.progress_percent))}%"
        parts: list[str] = []
        if job.stage:
            parts.append(job.stage)
        if job.progress_percent is not None:
            parts.append(f"{int(round(job.progress_percent))}%")
        elif is_active_state(job.state) and job.stage not in PAUSE_STAGES:
            parts.append("Running...")
        if job.eta_seconds is not None and job.eta_seconds > 0:
            parts.append(f"ETA {format_duration(job.eta_seconds)}")
        return " · ".join(parts) if parts else "Running..."

    def _elapsed_seconds(self, job: PlanJob) -> float | None:
        if job.qa.wall_seconds > 0:
            return job.qa.wall_seconds
        if job.started_at is not None:
            end = job.finished_at or datetime.now()
            return max(0.0, (end - job.started_at).total_seconds())
        return None

    def _sort_value(self, job: PlanJob, col: int) -> object:
        desc = job.descriptor
        if col == self.COL_PLAN:
            try:
                return (0, int(desc.plan_number), desc.plan_number)
            except ValueError:
                return (1, 0, desc.plan_number)
        if col == self.COL_PROGRESS:
            return -1.0 if job.progress_percent is None else job.progress_percent
        if col == self.COL_ELAPSED:
            elapsed = self._elapsed_seconds(job)
            return -1.0 if elapsed is None else elapsed
        return self._display_text(job, col).lower()

    def _tooltip_text(self, job: PlanJob, col: int) -> str:
        desc = job.descriptor
        lines = [f"Plan {desc.plan_tag}: {desc.plan_title or '(untitled)'}"]
        if desc.short_id:
            lines.append(f"Short ID: {desc.short_id}")
        cores_text = (
            f"{desc.configured_cores}" if desc.configured_cores is not None else "All Available"
        )
        lines.append(f"Configured .p## cores: {cores_text}")
        if desc.prior_runtime_seconds is not None:
            lines.append(f"Prior runtime: {format_duration(desc.prior_runtime_seconds)}")
        if (
            col == self.COL_EXISTING
            and desc.existing_status is ExistingResultStatus.STALE
            and desc.stale_reason
        ):
            lines.append(f"Outdated: {desc.stale_reason}")
        if job.sim_time:
            lines.append(f"Simulation time: {job.sim_time}")
        if job.state is PlanState.RUNNING and job.stage in PAUSE_STAGES:
            lines.append(f"Detail: {job.stage}")
        elif job.status_message:
            lines.append(f"Detail: {job.status_message}")
        if job.qa.volume_error_pct is not None or job.qa.max_wsel_error is not None:
            max_vol, _ = self.qa_thresholds_for(job.plan_number)
            volume = format_volume_error(job.qa.volume_error_pct, limit=max_vol)
            lines.append(
                f"QA: Vol Err {volume} | "
                f"Max WSEL Err {format_wsel(job.qa.max_wsel_error, self._is_metric)} | "
                f"Warnings: {job.qa.warning_count} | Errors: {job.qa.error_count}"
            )
        if col in {self.COL_STATUS, self.COL_QA} or job.state in {
            PlanState.FAILED,
            PlanState.COMPLETED_WITH_WARNINGS,
            PlanState.COMPLETED,
        }:
            lines.append("Double-click row for full QA & compute messages.")
        return "\n".join(lines)

    @staticmethod
    def _state_colors(job: PlanJob, column: int) -> tuple[str, str]:
        if job.needs_review or (
            column == PlanTableModel.COL_STATUS
            and job.state is PlanState.RUNNING
            and job.stage == PAUSED_STAGE
        ):
            t = tokens()
            return (t.notice_fg, t.notice_bg)
        return state_palette(job.state)

    def _emit_row_changed(
        self, row: int, first_col: int = 0, last_col: int | None = None
    ) -> None:
        end_col = self.columnCount() - 1 if last_col is None else last_col
        self.dataChanged.emit(self.index(row, first_col), self.index(row, end_col))

    def _notify_all_checkboxes(self) -> None:
        if self._jobs:
            self.dataChanged.emit(
                self.index(0, self.COL_PLAN),
                self.index(len(self._jobs) - 1, self.COL_PLAN),
                [Qt.ItemDataRole.CheckStateRole],
            )
        self._emit_selection_changed()

    def _emit_selection_changed(self) -> None:
        selected, total = self.counts_summary()
        self.selection_changed.emit(selected, total)


class PlanFilterProxyModel(QSortFilterProxyModel):
    """Text, status and worker filters over PlanTableModel."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._text_filter: str = ""
        self._status_filter: str = "all"
        self._worker_filter: int | None = None
        self.setSortRole(SORT_ROLE)
        self.setDynamicSortFilter(True)

    def _apply_filter_change(self, updater: Callable[[], None]) -> None:
        """Apply a filter mutation using Qt 6.10+ begin/endFilterChange with Qt 6.7-6.9 fallback."""
        begin = getattr(self, "beginFilterChange", None)
        end = getattr(self, "endFilterChange", None)
        if callable(begin) and callable(end):
            begin()
            try:
                updater()
            finally:
                end()
        else:
            updater()
            self.invalidateFilter()

    def set_text_filter(self, text: str) -> None:
        cleaned = text.strip().lower()
        if cleaned == self._text_filter:
            return

        def _update() -> None:
            self._text_filter = cleaned

        self._apply_filter_change(_update)

    def set_status_filter(self, mode: str) -> None:
        if mode == self._status_filter:
            return

        def _update() -> None:
            self._status_filter = mode

        self._apply_filter_change(_update)

    def set_worker_filter(self, worker_id: int | None) -> None:
        if worker_id == self._worker_filter:
            return

        def _update() -> None:
            self._worker_filter = worker_id

        self._apply_filter_change(_update)

    def filterAcceptsRow(
        self, source_row: int, source_parent: QModelIndex | QPersistentModelIndex
    ) -> bool:
        model = self.sourceModel()
        if not isinstance(model, PlanTableModel):
            return True
        job = model.job_at(source_row)
        if job is None:
            return False

        if self._worker_filter is not None and job.worker_id != self._worker_filter:
            return False

        if not self._matches_status(job):
            return False

        if not self._text_filter:
            return True

        desc = job.descriptor
        haystack = " ".join(
            [
                desc.plan_number,
                desc.plan_tag,
                desc.plan_title,
                desc.short_id,
                format_component_tag("g", desc.geometry_number),
                flow_component_tag(desc),
                desc.flow_type_label,
                existing_status_label(desc.existing_status),
                *_EXISTING_STATUS_SEARCH_TERMS.get(desc.existing_status, ()),
                state_display_label(job.state, needs_review=job.needs_review),
                job.status_message,
            ]
        ).lower()
        return self._text_filter in haystack

    def _matches_status(self, job: PlanJob) -> bool:
        mode = self._status_filter
        if mode == "all":
            return True
        if mode == "selected":
            return job.selected
        if mode == "active":
            return is_active_state(job.state) or job.state is PlanState.QUEUED
        if mode == "completed":
            return job.state in {
                PlanState.COMPLETED,
                PlanState.COMPLETED_WITH_WARNINGS,
                PlanState.SKIPPED,
            }
        if mode == "issues":
            return job.needs_review or job.state in {PlanState.FAILED, PlanState.CANCELLED}
        if mode == "stale_missing":
            return job.descriptor.existing_status in {
                ExistingResultStatus.MISSING,
                ExistingResultStatus.STALE,
                ExistingResultStatus.INCOMPLETE,
            }
        return True


class ProgressBarDelegate(QStyledItemDelegate):
    """Paints a native-style progress bar inside the Progress column."""

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        payload = index.data(PROGRESS_DATA_ROLE)
        if not isinstance(payload, dict):
            super().paint(painter, option, index)
            return

        state = PlanState(payload["state"])
        percent: float | None = payload["percent"]
        display_text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")

        if state is PlanState.PENDING:
            super().paint(painter, option, index)
            return

        painter.save()
        style = option.widget.style() if option.widget is not None else QApplication.style()
        style.drawPrimitive(QStyle.PrimitiveElement.PE_PanelItemViewItem, option, painter)

        bar_rect = QRect(option.rect).adjusted(4, 4, -4, -4)
        bar_option = QStyleOptionProgressBar()
        bar_option.palette = option.palette
        t = tokens()
        bar_option.palette.setColor(QPalette.ColorRole.Base, QColor(t.track))
        bar_option.palette.setColor(QPalette.ColorRole.Text, QColor(t.ink))
        bar_option.palette.setColor(QPalette.ColorRole.Highlight, QColor(t.accent_hover))
        bar_option.palette.setColor(QPalette.ColorRole.HighlightedText, QColor(t.on_accent))
        bar_option.rect = bar_rect
        bar_option.textVisible = True
        bar_option.textAlignment = Qt.AlignmentFlag.AlignCenter

        stage = str(payload.get("stage") or "").strip()
        avail_width = max(24, bar_rect.width() - 10)
        fm = option.fontMetrics
        if percent is not None:
            clamped = max(0, min(100, int(round(percent))))
            pct_text = f"{clamped}%"
            if fm.horizontalAdvance(display_text) <= avail_width:
                bar_text = display_text
            elif stage and fm.horizontalAdvance(f"{stage} {pct_text}") <= avail_width:
                bar_text = f"{stage} {pct_text}"
            elif state is PlanState.PREPROCESSING or stage in PAUSE_STAGES:
                bar_text = fm.elidedText(display_text, Qt.TextElideMode.ElideRight, avail_width)
            else:
                bar_text = pct_text
        else:
            clamped = 0
            bar_text = fm.elidedText(display_text, Qt.TextElideMode.ElideRight, avail_width)
        bar_option.text = bar_text

        if is_active_state(state) and percent is None and stage not in PAUSE_STAGES:
            # Fusion draws Text, not HighlightedText, over the full busy stripe.
            bar_option.palette.setColor(QPalette.ColorRole.Text, QColor(t.on_accent))
            bar_option.minimum = 0
            bar_option.maximum = 0
            bar_option.progress = 0
        else:
            bar_option.minimum = 0
            bar_option.maximum = 100
            bar_option.progress = clamped

        style.drawControl(QStyle.ControlElement.CE_ProgressBar, bar_option, painter)
        painter.restore()
