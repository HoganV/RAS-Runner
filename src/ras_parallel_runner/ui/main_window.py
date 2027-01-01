"""Main desktop window for RAS Parallel Runner."""

from __future__ import annotations

import ctypes
import logging
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QMimeData,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QPoint,
    QSettings,
    QSignalBlocker,
    QSize,
    Qt,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices, QKeyEvent, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStatusBar,
    QTableView,
    QWidget,
)

from ras_parallel_runner import __version__
from ras_parallel_runner.engine import _pause_state as pause
from ras_parallel_runner.engine.manifest import MANIFEST_FILENAME
from ras_parallel_runner.engine.ras_discovery import (
    ProjectVersionChoice,
    choose_installation_for_project,
)
from ras_parallel_runner.models import (
    AffinityMode,
    BatchConfig,
    BatchFinishedEvent,
    CopybackBlockedEvent,
    ExistingResultStatus,
    LogEvent,
    OutputMode,
    PlanDescriptor,
    PlanFinishedEvent,
    PlanJob,
    PlanProgressEvent,
    PlanState,
    PlanStateEvent,
    QueueOrder,
    WorkerStatusEvent,
)
from ras_parallel_runner.models.config import default_scratch_root
from ras_parallel_runner.ui.app_storage import add_application_menu
from ras_parallel_runner.ui.design import apply_design, tokens
from ras_parallel_runner.ui.engine_adapter import (
    EngineServices,
    HardwareInfoLike,
    ProjectSnapshotLike,
    RasInstallationLike,
    SchedulerLike,
)
from ras_parallel_runner.ui.file_task import run_file_task
from ras_parallel_runner.ui.formatting import (
    format_component_tag,
    format_duration,
    is_active_state,
    is_terminal_state,
    wsel_unit_label,
)
from ras_parallel_runner.ui.icons import icon
from ras_parallel_runner.ui.log_console import LogConsole
from ras_parallel_runner.ui.plan_table_model import (
    PLAN_NUMBER_ROLE,
    SORT_ROLE,
    PlanFilterProxyModel,
    PlanTableModel,
)
from ras_parallel_runner.ui.plan_view import configure_plan_table, refresh_plan_table_theme
from ras_parallel_runner.ui.qa_dialog import PlanQaDialog, _resolve_hdf_display
from ras_parallel_runner.ui.recovery import RecoveryDialog, remember_run
from ras_parallel_runner.ui.resource_panel import ResourcePanel
from ras_parallel_runner.ui.tcu_dialog import TcuStatusDialog
from ras_parallel_runner.ui.updates import RESTART_EXIT_CODE, UpdateDialog
from ras_parallel_runner.ui.welcome import WelcomePage
from ras_parallel_runner.ui.worker_strip import WorkerStrip
from ras_parallel_runner.ui.workflow_layout import (
    EngineSettingsDialog,
    ProjectDialog,
    RunLogDialog,
    SetupStagePage,
    TableStagePage,
    WarningsDialog,
    build_footer_divider,
)
from ras_parallel_runner.ui.workflow_shell import WorkflowShell

logger = logging.getLogger(__name__)

_THEME_KEY = "appearance/theme"

_GEOMETRY_STAGE = "Geometry Preprocessor"
_POST_LABELS = {"Post-Processor": "Post-processing", "Floodplain Mapping": "Floodplain mapping"}
_PAUSE_TOOLTIP = (
    "Pause all holds the queue and requests native pause on supported local "
    "computations. Pre- and post-processing may finish. The maximum runtime "
    "excludes confirmed pause time. Resume all releases the queue and resumes "
    "Runner pauses. Resume manual pauses in HEC-RAS."
)

_STAGE_TO_FOOTER_INDEX: dict[str, int] = {
    "plans": 0,
    "setup": 1,
    "monitor": 2,
    "results": 3,
}


def _is_filesystem_root(path: Path) -> bool:
    return path.parent == path


def _paths_overlap(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def _safe_resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {word}"


_DLL_DIR_LOCK = threading.Lock()


@contextmanager
def _reset_frozen_dll_search_path() -> Iterator[None]:
    """Temporarily clear PyInstaller's inherited SetDllDirectoryW around GUI spawn."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        yield
        return
    with _DLL_DIR_LOCK:
        k32 = None
        previous_dir: str | None = None
        reset_ok = False
        try:
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetDllDirectoryW.argtypes = [wintypes.DWORD, wintypes.LPWSTR]
            k32.GetDllDirectoryW.restype = wintypes.DWORD
            k32.SetDllDirectoryW.argtypes = [wintypes.LPCWSTR]
            k32.SetDllDirectoryW.restype = wintypes.BOOL

            needed = int(k32.GetDllDirectoryW(0, None))
            if needed > 0:
                buf = ctypes.create_unicode_buffer(needed)
                copied = int(k32.GetDllDirectoryW(needed, buf))
                if copied > 0 and buf.value:
                    previous_dir = buf.value

            if previous_dir is not None:
                reset_ok = bool(k32.SetDllDirectoryW(None))
                if not reset_ok:
                    logger.warning(
                        "SetDllDirectoryW(None) failed before launching HEC-RAS (WinError %s)",
                        ctypes.get_last_error(),
                    )
        except Exception:
            logger.debug("Temporary SetDllDirectoryW reset unavailable", exc_info=True)
        try:
            yield
        finally:
            if reset_ok and k32 is not None and previous_dir is not None:
                try:
                    if not k32.SetDllDirectoryW(previous_dir):
                        logger.warning(
                            "SetDllDirectoryW restore failed after launching HEC-RAS (WinError %s)",
                            ctypes.get_last_error(),
                        )
                except Exception:
                    logger.debug("SetDllDirectoryW restore failed", exc_info=True)


def _launch_hec_ras_project(
    ras_exe: Path,
    project_prj: Path,
    *,
    popen: Callable[..., Any] = subprocess.Popen,
) -> Any:
    """Launch HEC-RAS GUI non-blockingly for *project_prj* without triggering computation."""
    exe_path = Path(ras_exe)
    prj_path = Path(project_prj)
    exe_arg, prj_arg = str(exe_path), str(prj_path)
    is_windows = sys.platform == "win32"
    if is_windows and ('"' in exe_arg or '"' in prj_arg):
        raise ValueError("Windows launch paths cannot contain double quotes")
    if not exe_path.is_file():
        raise FileNotFoundError(f"HEC-RAS executable not found: {exe_path}")
    if not prj_path.is_file():
        raise FileNotFoundError(f"HEC-RAS project file not found: {prj_path}")
    if prj_path.suffix.lower() != ".prj":
        raise ValueError(f"Expected a .prj project file, got: {prj_path}")

    cmd: str | list[str] = [exe_arg, prj_arg]
    kwargs: dict[str, Any] = {
        "cwd": str(prj_path.parent),
        "shell": False,
        "close_fds": True,
    }
    if is_windows:
        # HEC-RAS requires literal quotes around the project path even without spaces.
        cmd = f'"{exe_arg}" "{prj_arg}"'
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if creationflags:
            kwargs["creationflags"] = creationflags
    with _reset_frozen_dll_search_path():
        return popen(cmd, **kwargs)


class _SortablePlanFilterProxyModel(PlanFilterProxyModel):
    """PlanFilterProxyModel with Python-aware SORT_ROLE comparison for tuple keys."""

    order_requested = Signal(str, str, bool)
    _drag_format = "application/x-ras-runner-plan"

    def mimeTypes(self) -> list[str]:  # noqa: N802
        return [self._drag_format]

    def mimeData(self, indexes: list[QModelIndex]) -> QMimeData:  # noqa: N802
        data = QMimeData()
        if indexes:
            data.setData(self._drag_format, indexes[0].data(PLAN_NUMBER_ROLE).encode("ascii"))
        return data

    def supportedDropActions(self) -> Qt.DropAction:  # noqa: N802
        # The handler reorders the whole model; Qt must not delete the source row.
        return Qt.DropAction.CopyAction

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.ItemIsDropEnabled
        return super().flags(index)

    def canDropMimeData(self, data, action, row, column, parent) -> bool:  # noqa: N802
        return data.hasFormat(self._drag_format) and not parent.isValid() and self.rowCount() > 0

    def dropMimeData(self, data, action, row, column, parent) -> bool:  # noqa: N802
        if not self.canDropMimeData(data, action, row, column, parent):
            return False
        source = bytes(data.data(self._drag_format)).decode("ascii", errors="replace")
        after = row < 0 or row >= self.rowCount()
        target = self.index(self.rowCount() - 1 if after else row, 0).data(PLAN_NUMBER_ROLE)
        self.order_requested.emit(source, target, after)
        return True

    def lessThan(  # noqa: N802
        self,
        source_left: QModelIndex | QPersistentModelIndex,
        source_right: QModelIndex | QPersistentModelIndex,
    ) -> bool:
        model = self.sourceModel()
        if model is None:
            return super().lessThan(source_left, source_right)
        left_val = model.data(source_left, SORT_ROLE)
        right_val = model.data(source_right, SORT_ROLE)
        if left_val is None and right_val is None:
            return False
        if left_val is None:
            return True
        if right_val is None:
            return False
        try:
            return bool(left_val < right_val)
        except TypeError:
            return str(left_val) < str(right_val)


class _EngineEventBridge(QObject):
    """Thread-safe signal bridge marshaling background engine callbacks to the Qt main thread."""

    project_loaded = Signal(int, object, object)
    project_load_failed = Signal(int, str)
    scheduler_event = Signal(int, object)
    run_error = Signal(int, str)
    run_thread_finished = Signal(int)


class MainWindow(QMainWindow):
    """Primary desktop window for configuring, executing, and auditing parallel HEC-RAS runs."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        services: EngineServices | None = None,
    ) -> None:
        super().__init__(parent)
        self._services: EngineServices = services if services is not None else EngineServices()
        self._persist_settings = services is None

        self._stage: str = "welcome"
        self._hardware_info: HardwareInfoLike | None = None
        self._installations: list[RasInstallationLike] = []
        self._tcu_accepted: bool = False
        self._tcu_message: str = "No HEC-RAS installation selected."
        self._user_preferred_exe: Path | None = None
        self._project_version_choice: ProjectVersionChoice[RasInstallationLike] | None = None
        self._engine_choice_reason: str = ""
        self._applying_auto_installation: bool = False

        self._snapshot: ProjectSnapshotLike | None = None
        self._loaded_prj_path: Path | None = None
        self._project_path_dirty: bool = False
        self._reload_required = False
        self._load_generation: int = 0
        self._is_loading: bool = False
        self._current_warnings: list[str] = []
        self._current_warnings_is_error: bool = False

        self._run_generation: int = 0
        self._is_running: bool = False
        self._queue_held: bool = False
        self._stop_requested: bool = False
        self._cancel_requested: bool = False
        self._pending_close: bool = False
        self._active_scheduler: SchedulerLike | None = None
        self._run_thread: threading.Thread | None = None
        self._batch_started_at: datetime | None = None
        self._batch_total_plans: int = 0
        self._batch_plan_numbers: list[str] = []
        self._batch_completed_plans: set[str] = set()
        self._batch_failed_plans: set[str] = set()
        self._qa_dialog: PlanQaDialog | None = None
        self._batch_finished_received: bool = False
        self._batch_had_error: bool = False
        self._copyback_blocked: str = ""
        self._last_manifest_path: Path | None = None
        self._unsaved_run: SchedulerLike | None = None
        self._manifest_error: str | None = None
        self._last_batch_config: BatchConfig | None = None
        self._live_workers = 0

        self.setWindowTitle(f"RAS Parallel Runner v{__version__}")
        self.setMinimumSize(960, 640)
        self.resize(1220, 820)

        # Apply the desktop design system before creating child widgets.
        dark = self._persist_settings and QSettings().value(_THEME_KEY) == "dark"
        apply_design(self, dark=dark)

        self._bridge = _EngineEventBridge(self)
        self._bridge.project_loaded.connect(
            self._on_project_loaded, Qt.ConnectionType.QueuedConnection
        )
        self._bridge.project_load_failed.connect(
            self._on_project_load_failed, Qt.ConnectionType.QueuedConnection
        )
        self._bridge.scheduler_event.connect(
            self._on_scheduler_event, Qt.ConnectionType.QueuedConnection
        )
        self._bridge.run_error.connect(
            self._on_run_error, Qt.ConnectionType.QueuedConnection
        )
        self._bridge.run_thread_finished.connect(
            self._on_run_thread_finished, Qt.ConnectionType.QueuedConnection
        )

        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._on_elapsed_tick)
        self._budget_timer = QTimer(self)
        self._budget_timer.setInterval(5000)
        self._budget_timer.timeout.connect(self._sample_hardware)

        self._build_ui()
        self._build_actions_and_menu()

        # Keep statusBar() contract intact while hiding the legacy bottom chrome visually.
        status_bar = QStatusBar(self)
        status_bar.showMessage("Ready")
        status_bar.hide()
        self.setStatusBar(status_bar)

        self._init_hardware_and_installations()
        if self._persist_settings:
            from ras_parallel_runner.ui.preferences import restore_preferences

            preferred = restore_preferences(self.resource_panel)
            if preferred is not None:
                self.add_custom_installation(preferred)
        self._set_stage("welcome")
        self.statusBar().showMessage("Ready")

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        self.shell = WorkflowShell(self)
        self.setCentralWidget(self.shell)

        self.shell.project_btn.clicked.connect(self._open_project_dialog)
        self.shell.engine_btn.clicked.connect(self._open_engine_dialog)
        self.shell.step_requested.connect(self._on_step_requested)

        # 1. Welcome stage
        self.welcome_page = WelcomePage(self.shell.body)
        self.welcome_page.browse_requested.connect(self._browse_project)
        self.welcome_page.project_requested.connect(self.load_project_async)
        self.shell.body.addWidget(self.welcome_page)

        # 2. Shared Plan Table / Worker Strip / Monitor / Results stage page
        self.plan_model = PlanTableModel(self)
        self.plan_proxy = _SortablePlanFilterProxyModel(self)
        self.plan_proxy.setSourceModel(self.plan_model)

        self.plan_table = QTableView(self.shell.body)
        self.plan_table.setModel(self.plan_proxy)
        self.plan_proxy.order_requested.connect(self._move_plan)
        self.plan_table.setDragDropOverwriteMode(False)
        self.plan_table.setDefaultDropAction(Qt.DropAction.CopyAction)
        self.plan_table.setDropIndicatorShown(True)
        self.plan_table.setToolTip("Drag a plan to change the FIFO queue order.")
        self.plan_table.setAccessibleName("HEC-RAS plans table")
        self.plan_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.plan_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.plan_table.doubleClicked.connect(self._on_table_double_clicked)
        self.plan_table.customContextMenuRequested.connect(self._on_table_context_menu)
        self.plan_table.installEventFilter(self)
        configure_plan_table(self.plan_table, "plans")
        self.plan_table.setSortingEnabled(True)
        self.plan_table.sortByColumn(PlanTableModel.COL_PLAN, Qt.SortOrder.AscendingOrder)
        self.plan_table.horizontalHeader().sortIndicatorChanged.connect(
            self._on_plan_sort_changed
        )

        self.worker_strip = WorkerStrip(self.shell.body)
        self.worker_strip.worker_selected.connect(self._on_worker_card_selected)

        self.table_page = TableStagePage(self.plan_table, self.worker_strip, self.shell.body)
        self.shell.body.addWidget(self.table_page)

        # Expose key sub-widgets directly on MainWindow for clear contracts.
        self.plan_stack = self.table_page.plan_stack
        self.empty_title_label = self.table_page.empty_title_label
        self.empty_subtitle_label = self.table_page.empty_subtitle_label
        self.empty_filter_bar = self.table_page.empty_filter_bar
        self.clear_filter_btn = self.table_page.clear_filter_btn
        self.unit_badge = self.table_page.unit_badge
        self.plans_reload_btn = self.table_page.plans_reload_btn
        self.select_all_btn = self.table_page.select_all_btn
        self.select_none_btn = self.table_page.select_none_btn
        self.select_more_btn = self.table_page.select_more_btn
        self.plan_filter_edit = self.table_page.plan_filter_edit
        self.status_filter_combo = self.table_page.status_filter_combo
        self.warnings_banner = self.table_page.warnings_notice
        self.warnings_label = self.table_page.warnings_label
        self.batch_progress_bar = self.table_page.batch_progress_bar
        self.batch_elapsed_label = self.table_page.elapsed_label
        self.log_btn = self.table_page.log_btn
        self.open_dest_btn = self.table_page.open_dest_btn
        self.open_in_ras_btn = QPushButton("Open in HEC-RAS", self.table_page.run_header_controls)
        self.open_in_ras_btn.setObjectName("secondary")
        self.open_in_ras_btn.setIconSize(QSize(15, 15))
        self.open_in_ras_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_in_ras_btn.setAccessibleName("Open finished project in HEC-RAS")
        self.open_in_ras_btn.setToolTip(
            "Open the finished project in HEC-RAS without starting a run"
        )
        self.open_in_ras_btn.setVisible(False)
        run_header_layout = self.table_page.run_header_controls.layout()
        if isinstance(run_header_layout, QHBoxLayout):
            dest_idx = run_header_layout.indexOf(self.open_dest_btn)
            if dest_idx >= 0:
                run_header_layout.insertWidget(dest_idx + 1, self.open_in_ras_btn)
            else:
                run_header_layout.addWidget(self.open_in_ras_btn)
        self.qa_details_btn = self.table_page.qa_details_btn
        self.export_report_btn = self.table_page.export_report_btn
        self.export_report_menu = self.table_page.export_report_menu
        self.resume_unfinished_btn = self.table_page.resume_unfinished_btn

        # Programmatic helper buttons matching More-menu shortcuts without toolbar clutter.
        self.select_stale_btn = QPushButton("Stale / Missing", self.table_page)
        self.select_stale_btn.setVisible(False)
        self.select_stale_btn.clicked.connect(lambda: self.plan_model.select_stale_or_missing())

        self.select_failed_btn = QPushButton("Failed", self.table_page)
        self.select_failed_btn.setVisible(False)
        self.select_failed_btn.clicked.connect(lambda: self.plan_model.select_failed())

        # Wire Plans / Monitor / Results page controls.
        self.plans_reload_btn.clicked.connect(self.reload_project)
        self.select_all_btn.clicked.connect(lambda: self.plan_model.select_all())
        self.select_none_btn.clicked.connect(lambda: self.plan_model.select_none())
        self.table_page.act_select_stale.triggered.connect(
            lambda: self.plan_model.select_stale_or_missing()
        )
        self.table_page.act_select_failed.triggered.connect(
            lambda: self.plan_model.select_failed()
        )
        self.table_page.act_select_unsteady.triggered.connect(self._select_unsteady_plans)
        self.table_page.act_select_steady.triggered.connect(self._select_steady_plans)
        self.table_page.act_select_from_manifest.triggered.connect(
            self._browse_manifest_for_retry
        )
        self.table_page.warnings_details_btn.clicked.connect(self._open_warnings_dialog)
        self.clear_filter_btn.clicked.connect(self._clear_plan_filters)
        self.log_btn.clicked.connect(self.open_log_dialog)
        self.open_dest_btn.clicked.connect(self._open_results_dest_folder)
        self.open_in_ras_btn.clicked.connect(self._open_results_in_hec_ras)
        self.qa_details_btn.clicked.connect(self._open_selected_qa_dialog)
        self.table_page.retry_save_btn.clicked.connect(self._retry_manifest_save)
        self.resume_unfinished_btn.clicked.connect(self._resume_unfinished)

        self.plan_model.selection_changed.connect(self._on_selection_changed)
        self.plan_filter_edit.textChanged.connect(self._on_plan_filter_changed)
        self.status_filter_combo.currentIndexChanged.connect(self._on_plan_filter_changed)

        # 3. Setup stage
        self.resource_panel = ResourcePanel(self.shell.body)
        self.resource_panel.settings_changed.connect(self._on_resource_settings_changed)
        self.resource_panel.workers_changed.connect(self._on_workers_count_changed)
        self.resource_panel.thresholds_changed.connect(self._on_thresholds_changed)
        self.queue_order_combo = self.resource_panel.queue_order_combo

        self.setup_page = SetupStagePage(self.resource_panel, self.shell.body)
        self.setup_page.fix_tcu_btn.clicked.connect(self._open_engine_dialog)
        self.shell.body.addWidget(self.setup_page)

        # 4. Stage-managed footer bar
        self._build_footer()
        self._refresh_action_icons()

        # 5. Secondary modal & nonmodal dialogs (HEC-RAS settings, project switcher, run log)
        self.engine_dialog = EngineSettingsDialog(self)
        self.ras_combo = self.engine_dialog.ras_combo
        self.ras_browse_btn = self.engine_dialog.ras_browse_btn
        self.tcu_badge = self.engine_dialog.tcu_badge
        self.ras_combo.currentIndexChanged.connect(self._on_installation_changed)
        self.ras_browse_btn.clicked.connect(self._browse_ras_exe)
        self.tcu_badge.clicked.connect(self._open_tcu_dialog)

        self.project_dialog = ProjectDialog(self)
        self.project_edit = self.project_dialog.project_edit
        self.project_browse_btn = self.project_dialog.project_browse_btn
        self.project_reload_btn = self.project_dialog.reload_btn
        self.project_edit.textEdited.connect(self._on_project_path_edited)
        self.project_edit.returnPressed.connect(self._accept_project_dialog)
        self.project_browse_btn.clicked.connect(self._browse_project_in_dialog)
        self.project_reload_btn.clicked.connect(self._reload_from_project_dialog)
        self.project_dialog.load_btn.clicked.connect(self._accept_project_dialog)
        self.project_dialog.recent_project_selected.connect(self._open_recent_from_project_dialog)
        self.project_dialog.clear_recent_projects_requested.connect(
            self.welcome_page.clear_recent_projects
        )
        self.welcome_page.recent_projects_changed.connect(self.project_dialog.set_recent_projects)
        self.project_dialog.set_recent_projects(self.welcome_page.recent_projects())

        self.log_console = LogConsole(parent=self)
        self.log_dialog = RunLogDialog(self.log_console, parent=self)

    def _build_footer(self) -> None:
        self._footer_stack = QStackedWidget(self.shell.footer)
        self.shell.footer_layout.addWidget(self._footer_stack, 1)

        # Footer page 0: Plans
        plans_footer = QWidget(self._footer_stack)
        pf_layout = QHBoxLayout(plans_footer)
        pf_layout.setContentsMargins(0, 0, 0, 0)
        pf_layout.setSpacing(12)

        self.selection_count_label = QLabel("Selected: 0 / 0", plans_footer)
        self.selection_count_label.setObjectName("fieldLabel")
        pf_layout.addWidget(self.selection_count_label)

        self._plans_footer_hint = QLabel("Select at least one plan to continue", plans_footer)
        self._plans_footer_hint.setObjectName("muted")
        self._plans_footer_hint.setVisible(False)
        pf_layout.addWidget(self._plans_footer_hint)

        pf_layout.addStretch(1)

        self.setup_btn = QPushButton("Continue to run setup", plans_footer)
        self.setup_btn.setObjectName("primary")
        self.setup_btn.setAccessibleName("Continue to run setup")
        self.setup_btn.setIconSize(QSize(15, 15))
        self.setup_btn.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.setup_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setup_btn.clicked.connect(self._go_to_setup)
        pf_layout.addWidget(self.setup_btn)
        self._footer_stack.addWidget(plans_footer)

        # Footer page 1: Setup
        setup_footer = QWidget(self._footer_stack)
        sf_layout = QHBoxLayout(setup_footer)
        sf_layout.setContentsMargins(0, 0, 0, 0)
        sf_layout.setSpacing(12)

        self.back_btn = QPushButton("Back to plans", setup_footer)
        self.back_btn.setObjectName("secondary")
        self.back_btn.setAccessibleName("Back to plan selection")
        self.back_btn.setIconSize(QSize(15, 15))
        self.back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_btn.clicked.connect(self._back_to_plans)
        sf_layout.addWidget(self.back_btn)

        sf_layout.addStretch(1)

        self.run_btn = QPushButton("Run selected (0)", setup_footer)
        self.run_btn.setObjectName("primary")
        self.run_btn.setAccessibleName("Run selected HEC-RAS plans")
        self.run_btn.setIconSize(QSize(15, 15))
        self.run_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.run_btn.clicked.connect(self.start_run)
        sf_layout.addWidget(self.run_btn)
        self._footer_stack.addWidget(setup_footer)

        # Footer page 2: Monitor
        monitor_footer = QWidget(self._footer_stack)
        mf_layout = QHBoxLayout(monitor_footer)
        mf_layout.setContentsMargins(0, 0, 0, 0)
        mf_layout.setSpacing(12)

        self._monitor_footer_status = QLabel("Batch running...", monitor_footer)
        self._monitor_footer_status.setObjectName("muted")
        self._monitor_footer_status.setWordWrap(True)
        status_size_policy = self._monitor_footer_status.sizePolicy()
        status_size_policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
        self._monitor_footer_status.setSizePolicy(status_size_policy)
        mf_layout.addWidget(self._monitor_footer_status, 1)

        self.lower_workers_btn = QPushButton("Reduce workers…", monitor_footer)
        self.lower_workers_btn.setObjectName("secondary")
        self.lower_workers_btn.setToolTip("Extra workers retire after their current plan.")
        self.lower_workers_btn.clicked.connect(self._reduce_workers)
        mf_layout.addWidget(self.lower_workers_btn)

        self.pause_btn = QPushButton("Pause all", monitor_footer)
        self.pause_btn.setObjectName("secondary")
        self.pause_btn.setIconSize(QSize(15, 15))
        self.pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pause_btn.clicked.connect(self._toggle_pause)
        mf_layout.addWidget(self.pause_btn)

        self.stop_btn = QPushButton("Stop after current", monitor_footer)
        self.stop_btn.setObjectName("secondary")
        self.stop_btn.setAccessibleName("Stop batch after currently running plans finish")
        self.stop_btn.setToolTip(
            "Release active pauses and let workers finish their current plans without "
            "starting more."
        )
        self.stop_btn.setIconSize(QSize(15, 15))
        self.stop_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_btn.clicked.connect(self.stop_after_current)
        mf_layout.addWidget(self.stop_btn)

        mf_layout.addWidget(build_footer_divider(monitor_footer))

        self.cancel_btn = QPushButton("Cancel all now", monitor_footer)
        self.cancel_btn.setObjectName("danger")
        self.cancel_btn.setAccessibleName("Cancel all active HEC-RAS runs immediately")
        self.cancel_btn.setToolTip("Terminate all active HEC-RAS processes immediately.")
        self.cancel_btn.setIconSize(QSize(15, 15))
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.clicked.connect(self.cancel_all)
        mf_layout.addWidget(self.cancel_btn)
        self._footer_stack.addWidget(monitor_footer)

        # Footer page 3: Results
        results_footer = QWidget(self._footer_stack)
        rf_layout = QHBoxLayout(results_footer)
        rf_layout.setContentsMargins(0, 0, 0, 0)
        rf_layout.setSpacing(12)

        self._results_footer_status = QLabel("", results_footer)
        self._results_footer_status.setObjectName("muted")
        rf_layout.addWidget(self._results_footer_status)

        rf_layout.addStretch(1)
        self.recovery_btn = QPushButton("Recovery manager…", results_footer)
        self.recovery_btn.setObjectName("secondary")
        self.recovery_btn.clicked.connect(self._show_recovery)
        rf_layout.addWidget(self.recovery_btn)

        self.next_batch_btn = QPushButton("Select plans for next batch", results_footer)
        self.next_batch_btn.setObjectName("primary")
        self.next_batch_btn.setAccessibleName("Return to plan selection for next batch")
        self.next_batch_btn.setIconSize(QSize(15, 15))
        self.next_batch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.next_batch_btn.clicked.connect(self._return_to_plans_from_results)
        rf_layout.addWidget(self.next_batch_btn)
        self._footer_stack.addWidget(results_footer)

    def _build_actions_and_menu(self) -> None:
        menu = QMenu(self)

        self.act_open = QAction("Open Project (.prj)...", self)
        self.act_open.setShortcut(QKeySequence.StandardKey.Open)
        self.act_open.triggered.connect(self._browse_project)
        menu.addAction(self.act_open)

        self.act_reload = QAction("Reload Project", self)
        self.act_reload.setShortcut(QKeySequence("F5"))
        self.act_reload.triggered.connect(self.reload_project)
        menu.addAction(self.act_reload)

        self.act_engine_settings = QAction("HEC-RAS Installation Settings...", self)
        self.act_engine_settings.triggered.connect(self._open_engine_dialog)
        menu.addAction(self.act_engine_settings)

        menu.addSeparator()

        self.act_recovery = menu.addAction("Recovery manager…", self._show_recovery)
        self.act_retry_manifest = QAction("Load Previous Manifest (Retry / Export)...", self)
        self.act_retry_manifest.setShortcut(QKeySequence("Ctrl+Shift+M"))
        self.act_retry_manifest.triggered.connect(self._browse_manifest_for_retry)
        menu.addAction(self.act_retry_manifest)

        self.act_export_csv = QAction("Export Manifest as CSV...", self)
        self.act_export_csv.triggered.connect(self._prompt_export_csv)
        menu.addAction(self.act_export_csv)

        self.act_export_md = QAction("Export Manifest as Markdown...", self)
        self.act_export_md.triggered.connect(self._prompt_export_markdown)
        menu.addAction(self.act_export_md)
        self.act_export_json = menu.addAction("Save Manifest as JSON...")
        self.act_export_json.triggered.connect(self._prompt_export_json)

        self.export_report_menu.addAction(self.act_export_csv)
        self.export_report_menu.addAction(self.act_export_md)
        self.export_report_menu.addAction(self.act_export_json)

        menu.addSeparator()

        self.act_run = QAction("Run Selected Plans", self)
        self.act_run.setShortcut(QKeySequence("Ctrl+R"))
        self.act_run.triggered.connect(self._on_run_action_triggered)
        menu.addAction(self.act_run)

        self.act_stop = QAction("Stop After Current", self)
        self.act_stop.setShortcut(QKeySequence("Ctrl+."))
        self.act_stop.triggered.connect(self.stop_after_current)
        menu.addAction(self.act_stop)

        self.act_cancel = QAction("Cancel All Now", self)
        self.act_cancel.setShortcut(QKeySequence("Ctrl+Shift+C"))
        self.act_cancel.triggered.connect(self.cancel_all)
        menu.addAction(self.act_cancel)

        menu.addSeparator()

        self.act_settings = QAction("QA Thresholds && Advanced Settings...", self)
        self.act_settings.triggered.connect(self._open_advanced_settings)
        menu.addAction(self.act_settings)
        self.act_dark_mode = menu.addAction("Dark mode")
        self.act_dark_mode.setCheckable(True)
        self.act_dark_mode.setChecked(tokens().dark)
        self.act_dark_mode.triggered.connect(self.set_dark_mode)
        self.shell.theme_btn.clicked.connect(self.act_dark_mode.trigger)
        tools = menu.addMenu("Batch tools")
        self.experiment_actions = {}
        for key, label in (
            ("queue", "Multi-project queue…"),
            ("benchmark", "Benchmark workers and cores…"),
            ("sweep", "Monte Carlo parameter sweep…"),
        ):
            action = tools.addAction(label)
            action.triggered.connect(lambda _checked=False, mode=key: self._open_experiment(mode))
            self.experiment_actions[key] = action
        menu.addAction("Core budgeting guide…", self._show_core_guide)

        self.act_focus_plan_filter = QAction("Filter Plans", self)
        self.act_focus_plan_filter.setShortcut(QKeySequence("Ctrl+F"))
        self.act_focus_plan_filter.triggered.connect(self._focus_plan_filter)
        menu.addAction(self.act_focus_plan_filter)

        self.act_focus_log_search = QAction("View Run Log / Search Logs", self)
        self.act_focus_log_search.setShortcut(QKeySequence("Ctrl+L"))
        self.act_focus_log_search.triggered.connect(self._focus_log_search)
        menu.addAction(self.act_focus_log_search)

        menu.addSeparator()

        self.updates = UpdateDialog(self, self.shell.update_btn)
        self.updates.restart_requested.connect(self._restart_for_update)
        add_application_menu(menu, self, self.updates)

        self.act_exit = QAction("Exit", self)
        self.act_exit.setShortcut(QKeySequence("Ctrl+Q"))
        self.act_exit.triggered.connect(self.close)
        menu.addAction(self.act_exit)

        self._app_menu = menu
        self.shell.menu_btn.setMenu(menu)

        # Register shortcuts on the window so they fire without a menu bar.
        for action in (
            self.act_open,
            self.act_reload,
            self.act_retry_manifest,
            self.act_run,
            self.act_stop,
            self.act_cancel,
            self.act_focus_plan_filter,
            self.act_focus_log_search,
            self.act_exit,
        ):
            self.addAction(action)

    def _refresh_action_icons(self) -> None:
        t = tokens()
        self.open_in_ras_btn.setIcon(icon("external", color=t.ink_secondary, size=15))
        self.setup_btn.setIcon(icon("arrow-right", color=t.on_accent, size=15))
        self.back_btn.setIcon(icon("arrow-left", size=15))
        self.run_btn.setIcon(icon("play", color=t.on_accent, size=15))
        self.pause_btn.setIcon(icon("play" if self._queue_held else "pause", size=15))
        self.stop_btn.setIcon(icon("stop", size=15))
        self.cancel_btn.setIcon(icon("close", color=t.danger_fg, size=15))
        self.next_batch_btn.setIcon(icon("arrow-left", color=t.on_accent, size=15))

    def set_dark_mode(self, dark: bool) -> None:
        """Change appearance in place, including the modeless log and live run."""
        self.act_dark_mode.setChecked(dark)
        if dark == tokens().dark:
            return
        apply_design(self, dark=dark)
        self._refresh_action_icons()
        self._style_tcu_badge()
        self.shell.refresh_theme()
        self.welcome_page.refresh_theme()
        self.table_page.refresh_theme()
        self.setup_page.refresh_theme()
        self.project_dialog.refresh_theme()
        self.engine_dialog.refresh_theme()
        self.resource_panel.refresh_theme()
        self.worker_strip.refresh_theme()
        self.log_console.refresh_theme()
        refresh_plan_table_theme(self.plan_table)
        if self._persist_settings:
            QSettings().setValue(_THEME_KEY, "dark" if dark else "light")

    # ------------------------------------------------------------------
    # Stage Transitions & Navigation
    # ------------------------------------------------------------------
    def _set_stage(self, stage: str) -> None:
        if stage not in {"welcome", "plans", "setup", "monitor", "results"}:
            return
        prev_stage = self._stage
        self._stage = stage
        if stage in {"plans", "results"}:
            self.resource_panel.restore_smart_skip()
        if stage != "monitor":
            self.worker_strip.clear_selection()
            self.plan_proxy.set_worker_filter(None)
        self.shell.set_stage(stage)
        self.shell.footer.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Preferred if stage == "monitor" else QSizePolicy.Policy.Fixed,
        )
        if stage == "setup":
            self._budget_timer.start()
        else:
            self._budget_timer.stop()

        if stage == "welcome":
            self.shell.body.setCurrentWidget(self.welcome_page)
            self.welcome_page.setFocus()
        elif stage == "setup":
            self.shell.body.setCurrentWidget(self.setup_page)
            selected = self._ordered_selected_descriptors()
            self.resource_panel.set_selection(selected)
            proj_name = (
                self._loaded_prj_path.name if self._loaded_prj_path is not None else "project"
            )
            self.setup_page.page_subtitle.setText(
                f"Choose how to run {_plural(len(selected), 'plan')} from {proj_name}."
            )
            self._sample_hardware()
        else:
            self.shell.body.setCurrentWidget(self.table_page)
            self.table_page.set_stage(stage)
            self.open_in_ras_btn.setVisible(stage == "results")
            configure_plan_table(self.plan_table, stage)
            self._refresh_table_page_subtitle(stage)

        footer_idx = _STAGE_TO_FOOTER_INDEX.get(stage)
        if footer_idx is not None:
            self._footer_stack.setCurrentIndex(footer_idx)

        if stage in {"monitor", "results"}:
            # Show strictly the executed/selected subset regardless of leftover Plans filters.
            self.plan_proxy.set_text_filter("")
            self.plan_proxy.set_status_filter("selected")
            self.empty_filter_bar.setVisible(False)
            if stage == "results":
                self._refresh_results_summary()
        elif stage == "plans":
            if prev_stage == "results":
                self._clear_plan_filters()
            else:
                self._on_plan_filter_changed()
            self._refresh_warnings_banner(
                self._current_warnings, is_error=self._current_warnings_is_error
            )

        self._update_controls_state()

    def _refresh_table_page_subtitle(self, stage: str) -> None:
        if stage == "plans" and self._loaded_prj_path is not None:
            self.table_page.page_subtitle.setText(str(self._loaded_prj_path))
        elif stage == "monitor" and self._last_batch_config is not None:
            cfg = self._last_batch_config
            self.table_page.page_subtitle.setText(
                f"{_plural(self._live_workers or cfg.max_workers, 'worker')} × "
                f"{_plural(cfg.num_cores, 'core')} per plan → {cfg.dest_folder}"
            )
        elif stage == "results" and self._last_batch_config is not None:
            self.table_page.page_subtitle.setText(
                f"Output folder: {self._last_batch_config.dest_folder}"
            )
        else:
            self.table_page.page_subtitle.setText("")

    def _select_unsteady_plans(self) -> None:
        if self._snapshot is None:
            return
        ids = [p.plan_number for p in self._snapshot.plans if not p.is_steady]
        self.plan_model.select_plan_numbers(ids)

    def _select_steady_plans(self) -> None:
        if self._snapshot is None:
            return
        ids = [p.plan_number for p in self._snapshot.plans if p.is_steady]
        self.plan_model.select_plan_numbers(ids)

    def _on_step_requested(self, step_id: str) -> None:
        if self._is_running or self._is_loading:
            return
        if step_id == "plans":
            if self._stage == "results":
                self._return_to_plans_from_results()
            elif self._snapshot is not None and self._stage == "setup":
                self._set_stage("plans")
        elif step_id == "setup":
            if self._can_enter_setup() and self._stage in {"plans", "results"}:
                self._set_stage("setup")

    def _can_enter_setup(self) -> bool:
        return (
            not self._is_running
            and not self._is_loading
            and self._snapshot is not None
            and not self._project_path_dirty
            and bool(self.plan_model.selected_plan_numbers())
        )

    def _go_to_setup(self) -> None:
        if self._can_enter_setup():
            self._set_stage("setup")

    def _back_to_plans(self) -> None:
        if not self._is_running and not self._is_loading and self._snapshot is not None:
            self._set_stage("plans")

    def _return_to_plans_from_results(self) -> None:
        if self._is_running or self._is_loading or self._snapshot is None:
            return
        dest = self.resource_panel.dest_folder()
        if dest is not None and dest.exists():
            self.resource_panel.regenerate_sibling_dest()
        self._set_stage("plans")

    def _on_run_action_triggered(self) -> None:
        """Keyboard shortcut / menu guard: launch only from the Setup stage."""
        if self._stage != "setup":
            return
        self.start_run()

    # ------------------------------------------------------------------
    # Event Filter (Keyboard Accessibility on Plan Table)
    # ------------------------------------------------------------------
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if watched is self.plan_table and event.type() == QEvent.Type.KeyPress:
            if isinstance(event, QKeyEvent):
                if event.key() in {Qt.Key.Key_Space, Qt.Key.Key_Select}:
                    if self._stage == "plans" and not self._is_running:
                        idx = self.plan_table.currentIndex()
                        if idx.isValid():
                            source_idx = self.plan_proxy.mapToSource(idx)
                            self.plan_model.toggle_row(source_idx.row())
                    return True
                if event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
                    idx = self.plan_table.currentIndex()
                    if idx.isValid():
                        self._on_table_double_clicked(idx)
                        return True
        return super().eventFilter(watched, event)

    # ------------------------------------------------------------------
    # Hardware & HEC-RAS Discovery / Dialogs
    # ------------------------------------------------------------------
    def _init_hardware_and_installations(self) -> None:
        try:
            self._hardware_info = self._services.detect_hardware()
            self.resource_panel.set_hardware_info(self._hardware_info, apply_defaults=True)
            self.welcome_page.set_hardware(
                self._hardware_info.physical_cores, self._hardware_info.total_ram_gb
            )
        except Exception as exc:
            logger.warning("Hardware detection failed: %s", exc)
            self._hardware_info = None

        self._refresh_budget()
        self.worker_strip.set_worker_count(self.resource_panel.max_workers)

        try:
            installs = list(self._services.discover_installations())
        except Exception as exc:
            logger.warning("HEC-RAS discovery failed: %s", exc)
            installs = []

        self._set_installations(installs)

    def _set_installations(self, installs: list[RasInstallationLike]) -> None:
        self._installations = list(installs)
        self.ras_combo.blockSignals(True)
        self.ras_combo.clear()
        if not self._installations:
            self.ras_combo.addItem("(No HEC-RAS detected — Browse Ras.exe...)", None)
        else:
            for inst in self._installations:
                self.ras_combo.addItem(f"HEC-RAS {inst.version} — {inst.exe}", inst)
        self.ras_combo.blockSignals(False)
        self._refresh_tcu_status()

    def selected_installation(self) -> RasInstallationLike | None:
        data = self.ras_combo.currentData()
        if data is not None and hasattr(data, "exe") and hasattr(data, "version"):
            return data
        return None

    def _find_installation_by_exe(self, exe: Path | None) -> RasInstallationLike | None:
        if exe is None:
            return None
        target = _safe_resolve(exe)
        for inst in self._installations:
            if _safe_resolve(inst.exe) == target:
                return inst
        return None

    def _select_installation_programmatically(self, inst: RasInstallationLike) -> bool:
        target = _safe_resolve(inst.exe)
        for idx, existing in enumerate(self._installations):
            if _safe_resolve(existing.exe) == target:
                self._applying_auto_installation = True
                try:
                    self.ras_combo.blockSignals(True)
                    self.ras_combo.setCurrentIndex(idx)
                    self.ras_combo.blockSignals(False)
                finally:
                    self._applying_auto_installation = False
                return True
        return False

    def _record_manual_installation_choice(self, inst: RasInstallationLike) -> None:
        self._user_preferred_exe = _safe_resolve(inst.exe)
        if self._loaded_prj_path is None:
            self._engine_choice_reason = ""
            return
        saved_ver = (
            self._project_version_choice.saved_version.version
            if self._project_version_choice is not None
            else None
        )
        if saved_ver is not None:
            self._engine_choice_reason = (
                f"Manually selected HEC-RAS {inst.version} "
                f"(project saved with HEC-RAS {saved_ver})."
            )
        else:
            self._engine_choice_reason = f"Manually selected HEC-RAS {inst.version}."

    def _apply_project_version_choice(
        self, choice: ProjectVersionChoice[RasInstallationLike]
    ) -> None:
        self._project_version_choice = choice
        self._engine_choice_reason = choice.reason
        if choice.installation is not None:
            self._select_installation_programmatically(choice.installation)
        self._refresh_tcu_status()

    def _on_installation_changed(self) -> None:
        if not self._applying_auto_installation:
            inst = self.selected_installation()
            if inst is not None:
                self._record_manual_installation_choice(inst)
        self._refresh_tcu_status()
        self._update_controls_state()

    def _refresh_tcu_status(self) -> None:
        inst = self.selected_installation()
        if inst is None:
            self._tcu_accepted = False
            self._tcu_message = "No HEC-RAS installation selected."
            detail = (
                f"{self._tcu_message}\n{self._engine_choice_reason}"
                if self._engine_choice_reason
                else self._tcu_message
            )
            self.tcu_badge.setText("No HEC-RAS")
            self.tcu_badge.setToolTip(detail)
            self.tcu_badge.setStyleSheet("")
            self.engine_dialog.tcu_detail_label.setText(detail)
            self.shell.set_engine("", False, detail)
            return

        try:
            accepted, msg = self._services.check_tcu(inst.exe, inst.version)
        except Exception as exc:
            accepted, msg = False, f"TCU check failed: {exc}"

        self._tcu_accepted = bool(accepted)
        self._tcu_message = msg or ("Accepted" if accepted else "Not accepted")
        self.tcu_badge.setText("● TCU OK" if self._tcu_accepted else "▲ TCU Required")
        self._style_tcu_badge()
        tcu_detail = (
            f"{self._tcu_message}\n{self._engine_choice_reason}"
            if self._engine_choice_reason
            else self._tcu_message
        )
        engine_tooltip = f"HEC-RAS {inst.version} ({inst.exe}) — {self._tcu_message}"
        if self._engine_choice_reason:
            engine_tooltip = f"{engine_tooltip}\n{self._engine_choice_reason}"
        self.tcu_badge.setToolTip(tcu_detail)
        self.engine_dialog.tcu_detail_label.setText(tcu_detail)
        self.shell.set_engine(
            inst.version,
            self._tcu_accepted,
            engine_tooltip,
        )

    def _style_tcu_badge(self) -> None:
        if self.selected_installation() is None:
            self.tcu_badge.setStyleSheet("")
            return
        t = tokens()
        if self._tcu_accepted:
            bg, fg, border = t.success_bg, t.success_fg, t.control_border
        else:
            bg, fg, border = t.danger_bg, t.danger_fg, t.danger_border
        self.tcu_badge.setStyleSheet(
            f"QPushButton {{ background-color: {bg}; color: {fg}; "
            f"border: 1px solid {border}; border-radius: 6px; "
            f"padding: 4px 10px; font-weight: 600; }}"
            f"QPushButton:hover, QPushButton:focus {{ border-color: {fg}; }}"
        )

    def _open_engine_dialog(self) -> None:
        if self._is_running or self._is_loading:
            return
        self._refresh_tcu_status()
        self.engine_dialog.exec()
        self._refresh_tcu_status()
        self._update_controls_state()

    def _default_project_browse_dir(self) -> str:
        if self._loaded_prj_path is not None:
            return str(self._loaded_prj_path.parent)
        return self.welcome_page.most_recent_local_dir()

    def _open_project_dialog(self) -> None:
        if self._is_running or self._is_loading:
            return
        prev_text = self.project_edit.text()
        prev_dirty = self._project_path_dirty
        prev_warnings = list(self._current_warnings)
        prev_warnings_is_error = self._current_warnings_is_error

        self.project_dialog.set_recent_projects(self.welcome_page.recent_projects())
        if self._loaded_prj_path is not None and not self._project_path_dirty:
            self.project_edit.setText(str(self._loaded_prj_path))
        result = self.project_dialog.exec()
        if result != QDialog.DialogCode.Accepted:
            self.project_edit.setText(prev_text)
            self._project_path_dirty = prev_dirty
            self._refresh_warnings_banner(prev_warnings, is_error=prev_warnings_is_error)
            self._update_controls_state()

    def _browse_project_in_dialog(self) -> None:
        if self._is_running:
            return
        start_dir = self._default_project_browse_dir()
        path_str, _ = QFileDialog.getOpenFileName(
            self.project_dialog,
            "Open HEC-RAS Project",
            start_dir,
            "HEC-RAS Project (*.prj);;All Files (*)",
        )
        if path_str:
            self.project_edit.setText(path_str)
            self.project_dialog.accept()
            self.load_project_async(Path(path_str))

    def _open_recent_from_project_dialog(self, path: object) -> None:
        if self._is_running or self._is_loading or not isinstance(path, Path):
            return
        self.project_edit.setText(str(path))
        self.project_dialog.accept()
        self.load_project_async(path)

    def _accept_project_dialog(self) -> None:
        raw = self.project_edit.text().strip()
        if not raw:
            return
        self.project_dialog.accept()
        self.load_project_async(Path(raw))

    def _reload_from_project_dialog(self) -> None:
        if self._loaded_prj_path is None:
            return
        self.project_dialog.accept()
        self.load_project_async(self._loaded_prj_path)

    def _browse_ras_exe(self) -> None:
        if self._is_running:
            return
        parent = self.engine_dialog if self.engine_dialog.isVisible() else self
        path_str, _ = QFileDialog.getOpenFileName(
            parent,
            "Select HEC-RAS Executable (Ras.exe)",
            "",
            "HEC-RAS Executable (Ras.exe);;Executables (*.exe);;All Files (*)",
        )
        if not path_str:
            return
        self.add_custom_installation(Path(path_str))

    def add_custom_installation(self, exe_path: Path) -> bool:
        """Identify and select a user-supplied Ras.exe path."""
        try:
            inst = self._services.identify_installation(exe_path)
        except Exception as exc:
            self._show_warning(
                "Invalid HEC-RAS Executable",
                f"Could not identify {exe_path}:\n{exc}",
            )
            return False

        inst_resolved = _safe_resolve(inst.exe)
        for idx, existing in enumerate(self._installations):
            if _safe_resolve(existing.exe) == inst_resolved:
                self._record_manual_installation_choice(existing)
                self.ras_combo.blockSignals(True)
                self.ras_combo.setCurrentIndex(idx)
                self.ras_combo.blockSignals(False)
                self._refresh_tcu_status()
                self._update_controls_state()
                return True

        self._installations.append(inst)
        self._set_installations(self._installations)
        self._record_manual_installation_choice(inst)
        self.ras_combo.blockSignals(True)
        self.ras_combo.setCurrentIndex(len(self._installations) - 1)
        self.ras_combo.blockSignals(False)
        self._refresh_tcu_status()
        self._update_controls_state()
        return True

    def _open_tcu_dialog(self) -> None:
        inst = self.selected_installation()
        if inst is None:
            self._show_warning(
                "No HEC-RAS Installation",
                "Select or browse to a HEC-RAS Ras.exe installation first.",
            )
            return
        dialog = TcuStatusDialog(
            ras_exe=inst.exe,
            ras_version=inst.version,
            accepted=self._tcu_accepted,
            message=self._tcu_message,
            recheck_fn=self._services.check_tcu,
            parent=self,
        )
        dialog.exec()
        self._tcu_accepted = dialog.accepted_status
        self._tcu_message = dialog.status_message
        self._refresh_tcu_status()
        self._update_controls_state()

    def _open_warnings_dialog(self) -> None:
        if not self._current_warnings:
            return
        title = (
            "Project Load Error"
            if self._current_warnings_is_error
            else "Project Preflight Warnings"
        )
        dialog = WarningsDialog(title, self._current_warnings, parent=self)
        dialog.exec()

    def open_log_dialog(self, *, focus_search: bool = False) -> None:
        """Show and raise the nonmodal run log dialog."""
        self.log_dialog.show()
        self.log_dialog.raise_()
        self.log_dialog.activateWindow()
        if focus_search:
            self.log_console.focus_search()

    # ------------------------------------------------------------------
    # Async Project Loading & Stale Path Guard
    # ------------------------------------------------------------------
    def _browse_project(self) -> None:
        if self._is_running:
            return
        start_dir = self._default_project_browse_dir()
        path_str, _ = QFileDialog.getOpenFileName(
            self,
            "Open HEC-RAS Project",
            start_dir,
            "HEC-RAS Project (*.prj);;All Files (*)",
        )
        if path_str:
            self.load_project_async(Path(path_str))

    def reload_project(self) -> None:
        if self._is_running:
            return
        if self._loaded_prj_path is not None:
            self.load_project_async(self._loaded_prj_path)
            return
        raw = self.project_edit.text().strip()
        if not raw:
            return
        self.load_project_async(Path(raw))

    def load_project_async(self, project_prj: Path) -> None:
        """Load a HEC-RAS project off the UI thread with stale-result protection."""
        if self._is_running:
            self._show_warning(
                "Batch Running",
                "Cannot load or reload a project while a batch run is active.",
            )
            return

        self.project_edit.setText(str(project_prj))
        if not project_prj.is_file():
            self._load_generation += 1
            self._is_loading = False
            self._project_path_dirty = True
            self._reload_required = True
            err_msg = f"Project file does not exist: {project_prj}"
            self._refresh_warnings_banner([err_msg], is_error=True)
            if self._stage == "welcome":
                self.welcome_page.set_loading(False)
                self.welcome_page.show_error(err_msg)
            elif self._stage in {"setup", "results"}:
                self._set_stage("plans")
            self.statusBar().showMessage(f"Project file not found: {project_prj}")
            self._update_controls_state()
            return

        self._load_generation += 1
        generation = self._load_generation
        self._is_loading = True
        is_different_project = (
            self._loaded_prj_path is None
            or _safe_resolve(project_prj) != _safe_resolve(self._loaded_prj_path)
        )
        self._project_path_dirty = is_different_project
        installations_snapshot = list(self._installations)
        current_inst = self.selected_installation()
        preferred_inst = self._find_installation_by_exe(self._user_preferred_exe)

        if self._stage == "welcome":
            self.welcome_page.set_loading(True)
        self.statusBar().showMessage(f"Loading project {project_prj.name}...")
        self._update_controls_state()

        def _worker() -> None:
            choice: ProjectVersionChoice[RasInstallationLike] | None = None
            try:
                if is_different_project:
                    try:
                        choice = choose_installation_for_project(
                            project_prj,
                            installations_snapshot,
                            preferred=preferred_inst,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Failed to detect saved HEC-RAS version metadata for %s: %s",
                            project_prj,
                            exc,
                        )
                        from ras_parallel_runner.engine.ras_discovery import (
                            ProjectSavedVersion,
                        )

                        fallback_inst = (
                            preferred_inst if preferred_inst is not None else current_inst
                        )
                        if fallback_inst is not None:
                            fallback_label = (
                                "using preferred"
                                if preferred_inst is not None
                                else "keeping current"
                            )
                            reason = (
                                f"Could not detect saved HEC-RAS version metadata ({exc}); "
                                f"{fallback_label} HEC-RAS {fallback_inst.version}."
                            )
                        else:
                            reason = (
                                f"Could not detect saved HEC-RAS version metadata ({exc}); "
                                "no HEC-RAS installation is available."
                            )
                        choice = ProjectVersionChoice(
                            installation=fallback_inst,
                            saved_version=ProjectSavedVersion(
                                version=None, source="unavailable"
                            ),
                            matched=False,
                            reason=reason,
                        )
                    chosen_inst = (
                        choice.installation if choice.installation is not None else current_inst
                    )
                    ras_exe = chosen_inst.exe if chosen_inst is not None else None
                else:
                    ras_exe = current_inst.exe if current_inst is not None else None
                snapshot = self._services.load_project(project_prj, ras_exe=ras_exe)
            except Exception as exc:
                self._bridge.project_load_failed.emit(generation, str(exc))
                return
            self._bridge.project_loaded.emit(generation, snapshot, choice)

        thread = threading.Thread(
            target=_worker, name=f"ras-project-load-{generation}", daemon=True
        )
        thread.start()

    def _on_project_loaded(
        self,
        generation: int,
        snapshot: ProjectSnapshotLike,
        choice: ProjectVersionChoice[RasInstallationLike] | None = None,
    ) -> None:
        if generation != self._load_generation:
            return
        prev_prj = self._loaded_prj_path
        previous_units = self._snapshot.is_metric if self._snapshot else None
        if self._persist_settings and previous_units is not None:
            from ras_parallel_runner.ui.preferences import save_preferences

            save_preferences(self.resource_panel, self._user_preferred_exe)
        self._is_loading = False
        self._snapshot = snapshot
        self._unsaved_run = None
        self._manifest_error = None
        self._loaded_prj_path = snapshot.project_prj
        self._project_path_dirty = False
        self._reload_required = False
        if prev_prj is not None and _safe_resolve(prev_prj) != _safe_resolve(snapshot.project_prj):
            self._last_manifest_path = None
            self._last_batch_config = None
        if choice is not None:
            self._apply_project_version_choice(choice)

        self.welcome_page.set_loading(False)
        if self._persist_settings:
            self.welcome_page.remember_project(snapshot.project_prj)

        self._batch_started_at = None
        self._batch_total_plans = 0
        self._batch_plan_numbers = []
        self._batch_completed_plans.clear()
        self._batch_failed_plans.clear()
        self._batch_finished_received = False
        self._batch_had_error = False
        self.worker_strip.reset_all()
        self.batch_progress_bar.setRange(0, 100)
        self.batch_progress_bar.setValue(0)
        self.batch_progress_bar.setFormat("Idle")
        self.batch_progress_bar.setAccessibleDescription("Idle")
        self.table_page.monitor_progress_meta.setText("Idle")
        self.batch_elapsed_label.setText("Elapsed: --:--")

        self.project_edit.setText(str(snapshot.project_prj))
        self.shell.set_project(snapshot.project_prj)
        unit_text = "SI Metric (m)" if snapshot.is_metric else "US Customary (ft)"
        self.unit_badge.setText(f"Units: {unit_text}")

        self.resource_panel.set_project_context(
            snapshot.project_prj, is_metric=snapshot.is_metric
        )
        if self._persist_settings and previous_units != snapshot.is_metric:
            from ras_parallel_runner.ui.preferences import restore_unit_threshold

            restore_unit_threshold(self.resource_panel, snapshot.is_metric)
        adv = self.resource_panel.advanced_settings
        self.plan_model.set_plans(
            snapshot.plans,
            is_metric=snapshot.is_metric,
            max_vol_warn=adv.max_vol_error_pct_warn,
            max_wsel_warn=adv.max_wsel_error_warn,
        )
        self.resource_panel.set_selection(self._ordered_selected_descriptors())

        if snapshot.plans:
            self.plan_stack.setCurrentIndex(1)
        else:
            self.empty_title_label.setText(f"No plans found in {snapshot.project_prj.name}")
            self.empty_subtitle_label.setText(
                "This HEC-RAS project file does not list any plans (.p##)."
            )
            self.plan_stack.setCurrentIndex(0)

        self._clear_plan_filters()
        self._refresh_warnings_banner(list(snapshot.warnings), is_error=False)
        self._set_stage("plans")
        self._update_empty_filter_banner()

        self.log_console.append_info(
            f"Loaded {snapshot.project_prj.name}: "
            f"{_plural(len(snapshot.plans), 'plan')} ({unit_text})."
        )
        for warning in snapshot.warnings:
            self.log_console.append_info(f"Preflight warning: {warning}", level="WARNING")
        if choice is not None and choice.reason:
            choice_level = (
                "WARNING"
                if choice.saved_version.version is not None and not choice.matched
                else "INFO"
            )
            self.log_console.append_info(choice.reason, level=choice_level)

        status_msg = f"Loaded {snapshot.project_prj.name} ({_plural(len(snapshot.plans), 'plan')})"
        if choice is not None and choice.reason:
            status_msg = f"{status_msg} — {choice.reason}"
        self.statusBar().showMessage(status_msg)

    def _on_project_load_failed(self, generation: int, error_msg: str) -> None:
        if generation != self._load_generation:
            return
        self._is_loading = False
        # Matching path text is not evidence that the previous snapshot is valid.
        self._reload_required = True
        self._project_path_dirty = True
        self.welcome_page.set_loading(False)
        if self._stage == "welcome":
            self.welcome_page.show_error(f"Failed to load project: {error_msg}")
        self.log_console.append_info(f"Project load failed: {error_msg}", level="ERROR")
        self.statusBar().showMessage("Project load failed")
        self._refresh_warnings_banner([f"Failed to load project: {error_msg}"], is_error=True)
        if self._stage in {"setup", "results"}:
            self._set_stage("plans")
        else:
            self._update_controls_state()

    def _on_project_path_edited(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned and self._loaded_prj_path is None:
            self._project_path_dirty = False
            self._refresh_warnings_banner([], is_error=False)
        elif (
            not self._reload_required
            and self._loaded_prj_path is not None
            and cleaned == str(self._loaded_prj_path)
        ):
            self._project_path_dirty = False
            warnings = list(self._snapshot.warnings) if self._snapshot is not None else []
            self._refresh_warnings_banner(warnings, is_error=False)
        else:
            self._project_path_dirty = True
            self._refresh_warnings_banner(
                ["Project path changed — click Reload (F5) before running."],
                is_error=False,
            )
        self._update_controls_state()

    def _refresh_warnings_banner(self, warnings: list[str], *, is_error: bool = False) -> None:
        self._current_warnings = [w for w in warnings if w.strip()]
        self._current_warnings_is_error = is_error
        if not self._current_warnings:
            self.table_page.set_warning_notice("", is_error=False, visible=False)
            return
        joined = " • ".join(self._current_warnings)
        self.table_page.set_warning_notice(
            joined,
            is_error=is_error,
            visible=(self._stage == "plans"),
        )

    # ------------------------------------------------------------------
    # Plan Filtering, Selection & QA Inspection
    # ------------------------------------------------------------------
    def _ordered_selected_descriptors(self) -> list[PlanDescriptor]:
        """Return all selected plans in the active plan-table sort order (ignoring filters)."""
        selected = set(self.plan_model.selected_plan_numbers())
        return [p for p in self._ordered_descriptors() if p.plan_number in selected]

    def _ordered_descriptors(self) -> list[PlanDescriptor]:
        sort_col = self.plan_proxy.sortColumn()
        sort_order = self.plan_proxy.sortOrder()
        if sort_col < 0:
            header = self.plan_table.horizontalHeader()
            sort_col = header.sortIndicatorSection()
            sort_order = header.sortIndicatorOrder()
        if sort_col < 0:
            return [j.descriptor for j in self.plan_model.all_jobs()]

        selected_rows: list[tuple[object, int, PlanDescriptor]] = []
        for src_row in range(self.plan_model.rowCount()):
            job = self.plan_model.job_at(src_row)
            if job is None:
                continue
            key = self.plan_model.data(self.plan_model.index(src_row, sort_col), SORT_ROLE)
            selected_rows.append((key, src_row, job.descriptor))

        descending = sort_order == Qt.SortOrder.DescendingOrder
        try:
            selected_rows.sort(key=lambda item: item[0], reverse=descending)
        except TypeError:
            selected_rows.sort(key=lambda item: str(item[0]), reverse=descending)
        return [desc for _, _, desc in selected_rows]

    def _move_plan(self, source: str, target: str, after: bool = False) -> None:
        if self._stage != "plans" or self._is_running or self._is_loading or source == target:
            return
        numbers = [p.plan_number for p in self._ordered_descriptors()]
        if source not in numbers or target not in numbers:
            return
        numbers.remove(source)
        numbers.insert(numbers.index(target) + int(after), source)
        self.plan_model.set_row_order(numbers)
        self.plan_table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)
        self.queue_order_combo.setCurrentIndex(0)
        self.resource_panel.set_selection(self._ordered_selected_descriptors())
        idx = self.plan_proxy.mapFromSource(self.plan_model.index(numbers.index(source), 0))
        if idx.isValid():
            self.plan_table.setCurrentIndex(idx)

    def _on_plan_sort_changed(self, _col: int, _order: Qt.SortOrder) -> None:
        self.resource_panel.set_selection(self._ordered_selected_descriptors())

    def _on_selection_changed(self, selected: int, total: int) -> None:
        if self._stage == "plans":
            self.resource_panel.restore_smart_skip()
        self.selection_count_label.setText(f"Selected: {selected} / {total}")
        self._plans_footer_hint.setVisible(selected == 0 and total > 0)
        self.run_btn.setText(f"Run selected ({selected})")
        self.resource_panel.set_selection(self._ordered_selected_descriptors())
        self._update_empty_filter_banner()
        self._update_controls_state()

    def _on_plan_filter_changed(self) -> None:
        if self._stage in {"monitor", "results"}:
            return
        self.plan_proxy.set_text_filter(self.plan_filter_edit.text())
        status_mode = str(self.status_filter_combo.currentData() or "all")
        self.plan_proxy.set_status_filter(status_mode)
        self._update_empty_filter_banner()

    def _update_empty_filter_banner(self) -> None:
        if self._stage != "plans":
            self.empty_filter_bar.setVisible(False)
            return
        has_plans = self.plan_model.rowCount() > 0
        no_matches = has_plans and self.plan_proxy.rowCount() == 0
        self.empty_filter_bar.setVisible(no_matches)

    def _clear_plan_filters(self) -> None:
        with QSignalBlocker(self.status_filter_combo):
            self.status_filter_combo.setCurrentIndex(0)
        if self.plan_filter_edit.text():
            self.plan_filter_edit.clear()
        else:
            self._on_plan_filter_changed()

    def _focus_plan_filter(self) -> None:
        if self._stage != "plans":
            return
        self.plan_filter_edit.setFocus()
        self.plan_filter_edit.selectAll()

    def _focus_log_search(self) -> None:
        self.open_log_dialog(focus_search=True)

    def _on_table_double_clicked(self, proxy_index: QModelIndex) -> None:
        if not proxy_index.isValid():
            return
        source_index = self.plan_proxy.mapToSource(proxy_index)
        job = self.plan_model.job_at(source_index.row())
        if job is not None:
            self.open_qa_dialog(job)

    def _open_selected_qa_dialog(self) -> None:
        proxy_idx = self.plan_table.currentIndex()
        if not proxy_idx.isValid() and self.plan_proxy.rowCount() > 0:
            proxy_idx = self.plan_proxy.index(0, 0)
        if not proxy_idx.isValid():
            return
        source_idx = self.plan_proxy.mapToSource(proxy_idx)
        job = self.plan_model.job_at(source_idx.row())
        if job is not None:
            self.open_qa_dialog(job)

    def open_qa_dialog(self, job: PlanJob) -> PlanQaDialog:
        """Open the modal QA & failure details dialog for a plan."""
        if self._qa_dialog is not None:
            return self._qa_dialog
        visible_plans: list[tuple[PlanJob, float, float]] = []
        for row in range(self.plan_proxy.rowCount()):
            source = self.plan_proxy.mapToSource(self.plan_proxy.index(row, 0))
            visible_job = self.plan_model.job_at(source.row())
            if visible_job is not None:
                visible_plans.append(
                    (visible_job, *self.plan_model.qa_thresholds_for(visible_job.plan_number))
                )
        max_vol, max_wsel = self.plan_model.qa_thresholds_for(job.plan_number)
        is_metric = self._snapshot.is_metric if self._snapshot is not None else False
        dialog = PlanQaDialog(
            job,
            is_metric=is_metric,
            max_vol_warn=max_vol,
            max_wsel_warn=max_wsel,
            parent=self,
            visible_plans=visible_plans,
        )
        self._qa_dialog = dialog
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.finished.connect(self._on_qa_dialog_finished)
        dialog.open()
        return dialog

    def _on_qa_dialog_finished(self) -> None:
        self._qa_dialog = None

    def _on_table_context_menu(self, pos: QPoint) -> None:
        proxy_index = self.plan_table.indexAt(pos)
        if not proxy_index.isValid():
            return
        source_index = self.plan_proxy.mapToSource(proxy_index)
        job = self.plan_model.job_at(source_index.row())
        if job is None:
            return

        menu = QMenu(self)
        if self._stage == "plans" and not self._is_loading:
            menu.addAction("Run Only This Plan…", lambda: self._run_only(job.plan_number))
            first = self._ordered_descriptors()[0].plan_number
            menu.addAction("Move to Top of Queue", lambda: self._move_plan(job.plan_number, first))
        elif self._is_running:
            if job.state in {PlanState.QUEUED, PlanState.PREPROCESSING}:
                menu.addAction(
                    "Move to Top of Queue", lambda: self._queue_action(job.plan_number, move=True)
                )
            if not is_terminal_state(job.state):
                menu.addAction("Cancel This Plan", lambda: self._queue_action(job.plan_number))
        act_qa = menu.addAction("View Compute Log / QA Details...")
        act_qa.triggered.connect(lambda: self.open_qa_dialog(job))

        act_toggle = menu.addAction(
            "Deselect Plan" if job.selected else "Select Plan"
        )
        act_toggle.setEnabled(self._stage == "plans" and not self._is_running)
        act_toggle.triggered.connect(
            lambda: self.plan_model.toggle_row(source_index.row())
        )

        act_log = menu.addAction(f"Filter Logs to {job.descriptor.plan_tag}")
        act_log.triggered.connect(lambda: self._open_log_for_plan(job.plan_number))

        menu.addSeparator()

        hdf_role, hdf_path = _resolve_hdf_display(job)
        hdf_dir = hdf_path.parent if hdf_path is not None else None
        act_open_hdf = menu.addAction(f"Open {hdf_role} Folder")
        act_open_hdf.setEnabled(hdf_dir is not None and hdf_dir.exists())
        if hdf_dir is not None:
            act_open_hdf.triggered.connect(
                lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(hdf_dir)))
            )

        failed_dir = job.qa.retained_worker_dir
        act_open_failed = menu.addAction("Open Failed Worker Folder")
        act_open_failed.setEnabled(failed_dir is not None and failed_dir.exists())
        if failed_dir is not None:
            act_open_failed.triggered.connect(
                lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(failed_dir)))
            )

        menu.exec(self.plan_table.viewport().mapToGlobal(pos))

    def _run_only(self, number: str) -> None:
        if self._is_running or self._is_loading or self._stage != "plans":
            return
        self.plan_model.select_plan_numbers([number])
        self.resource_panel.disable_smart_skip_once()
        self._go_to_setup()

    def _queue_action(self, number: str, *, move: bool = False) -> None:
        scheduler = self._active_scheduler
        if scheduler is None:
            return
        action = scheduler.move_to_top if move else scheduler.cancel_plan
        if not action(number):
            self.log_console.append_info(f"p{number} is no longer eligible for this action.")

    def _reduce_workers(self) -> None:
        scheduler = self._active_scheduler
        if scheduler is None or self._live_workers < 2:
            return
        limit, accepted = QInputDialog.getInt(
            self, "Reduce concurrency", "Workers to keep after active plans finish:",
            self._live_workers - 1, 1, self._live_workers - 1,
        )
        if accepted and scheduler is self._active_scheduler and scheduler.lower_worker_limit(limit):
            self._live_workers = limit
            self._refresh_table_page_subtitle("monitor")
            self._update_controls_state()

    def _show_core_guide(self) -> None:
        QMessageBox.information(
            self, "Choosing workers and cores",
            "<p>Start with workers × cores per plan ≤ physical cores minus one. "
            "For independent plans, try more workers with fewer cores per plan.</p>"
            "<table cellpadding='5'><tr><th>Workstation</th><th>Small</th><th>Medium</th>"
            "<th>Large</th></tr><tr><td>8 cores / 32 GB</td><td>3–4 × 2</td>"
            "<td>2 × 4</td><td>1–2 × 4–6</td></tr><tr><td>16 cores / 64 GB</td>"
            "<td>6–7 × 2</td><td>4 × 4</td><td>2 × 6–8</td></tr>"
            "<tr><td>32 cores / 128 GB</td><td>12–15 × 2</td><td>7–8 × 4</td>"
            "<td>4 × 8</td></tr></table><p>Small: under 25k cells. Medium: 25k–150k. "
            "Large: over 150k. Check available RAM and benchmark your own model.</p>",
        )

    def _open_log_for_plan(self, plan_number: str) -> None:
        self.log_console.set_plan_filter(plan_number)
        self.open_log_dialog()

    # ------------------------------------------------------------------
    # Resource Settings & Hardware Budget
    # ------------------------------------------------------------------
    def _on_resource_settings_changed(self) -> None:
        self._refresh_budget()
        self._update_controls_state()

    def _on_workers_count_changed(self, workers: int) -> None:
        if not self._is_running:
            self.worker_strip.set_worker_count(workers)

    def _on_thresholds_changed(self, max_vol: float, max_wsel: float) -> None:
        is_metric = self._snapshot.is_metric if self._snapshot is not None else False
        self.plan_model.set_thresholds(
            is_metric=is_metric,
            max_vol_warn=max_vol,
            max_wsel_warn=max_wsel,
        )

    def _open_advanced_settings(self) -> None:
        if not self._is_running:
            self.resource_panel.open_advanced_dialog()

    def _sample_hardware(self) -> None:
        """Refresh available memory without replacing the user's concurrency choices."""
        try:
            self._hardware_info = self._services.detect_hardware()
            self.resource_panel.set_hardware_info(self._hardware_info, apply_defaults=False)
        except Exception as exc:
            logger.warning("Could not update hardware budget: %s", exc)
        self._refresh_budget()

    def _refresh_budget(self) -> None:
        if self._hardware_info is None:
            self.resource_panel.set_budget_assessment(
                "amber", "Hardware info unavailable — verify core count manually."
            )
            return
        try:
            level, msg = self._services.assess_budget(
                self._hardware_info,
                workers=self.resource_panel.max_workers,
                cores=self.resource_panel.num_cores,
                ram_per_worker_gb=self.resource_panel.ram_per_worker_gb,
            )
        except Exception as exc:
            level, msg = "amber", f"Budget check unavailable: {exc}"
        self.resource_panel.set_budget_assessment(level, msg)

    def _on_worker_card_selected(self, worker_id: object) -> None:
        selected_worker = worker_id if isinstance(worker_id, int) else None
        self.plan_proxy.set_worker_filter(selected_worker if self._stage == "monitor" else None)
        self.log_console.set_worker_filter(selected_worker)
        if selected_worker is not None and self.log_dialog.isVisible():
            self.log_dialog.raise_()

    # ------------------------------------------------------------------
    # Batch Execution, Stop & Cancel
    # ------------------------------------------------------------------
    def _selected_queue_order(self) -> QueueOrder:
        data = self.queue_order_combo.currentData()
        if isinstance(data, QueueOrder):
            return data
        if isinstance(data, str):
            try:
                return QueueOrder(data)
            except ValueError:
                return QueueOrder.TABLE_ORDER
        return QueueOrder.TABLE_ORDER

    def _validate_run_prerequisites(self) -> tuple[bool, str]:
        if self._is_running:
            return (False, "A batch run is already in progress.")
        if self._is_loading:
            return (False, "Wait for project loading to complete.")
        if self._snapshot is None or self._loaded_prj_path is None:
            return (False, "Load a HEC-RAS project (.prj) first.")
        if self._project_path_dirty:
            return (False, "Project path was edited — reload the project before running.")
        if not self._loaded_prj_path.is_file():
            return (False, f"Project file no longer exists: {self._loaded_prj_path}")

        inst = self.selected_installation()
        if inst is None:
            return (False, "Select a HEC-RAS installation first.")
        if not inst.exe.is_file():
            return (False, f"Selected HEC-RAS executable does not exist: {inst.exe}")
        if not self._tcu_accepted:
            return (
                False,
                f"HEC-RAS TCU must be accepted before running ({self._tcu_message}). "
                "Open HEC-RAS installation settings to review and re-check.",
            )

        selected_plans = self.plan_model.selected_plan_numbers()
        if not selected_plans:
            return (False, "Select at least one plan to run.")

        panel = self.resource_panel
        in_place = panel.output_mode is OutputMode.IN_PLACE
        if panel.remote_profile is not None:
            if in_place:
                return False, "Choose Working Copy output for remote execution."
            if panel.advanced_settings.affinity_mode is AffinityMode.DISJOINT_PINNED:
                return False, "Disjoint CPU pinning is local only. Change Advanced settings."
            if not panel.remote_profile.is_file():
                return False, "Choose a worker profile JSON file or clear it for local execution."
        dest = panel.dest_folder()
        if dest is None:
            return (False, "Specify a Working Copy destination folder.")
        try:
            src_dir = self._loaded_prj_path.parent.resolve()
            dest_dir = dest.resolve()
        except OSError:
            return (False, "Destination folder path is invalid.")

        if _is_filesystem_root(dest_dir):
            return (False, "Destination folder cannot be a filesystem root.")
        if not in_place and _paths_overlap(src_dir, dest_dir):
            return (
                False,
                "Destination folder must be outside and non-overlapping with the source project.",
            )
        if not in_place and dest_dir.exists():
            if not dest_dir.is_dir():
                return (False, f"Destination path exists and is not a folder: {dest_dir}")
            try:
                if any(dest_dir.iterdir()):
                    return (
                        False,
                        "Destination folder already exists and is not empty — "
                        "choose a new folder or click Auto.",
                    )
            except OSError as exc:
                return (False, f"Cannot inspect destination folder: {exc}")

        scratch = self.resource_panel.scratch_root()
        if scratch is None:
            return (False, "Specify a local scratch folder.")
        try:
            scratch_dir = scratch.resolve()
        except OSError:
            return (False, "Scratch folder path is invalid.")

        if _is_filesystem_root(scratch_dir):
            return (False, "Scratch folder cannot be a filesystem root.")
        if scratch_dir.exists() and not scratch_dir.is_dir():
            return (False, f"Scratch path exists and is not a folder: {scratch_dir}")
        if _paths_overlap(src_dir, scratch_dir):
            return (
                False,
                "Scratch folder must be outside and non-overlapping with the source project.",
            )
        if _paths_overlap(dest_dir, scratch_dir):
            return (
                False,
                "Scratch folder and Working Copy destination folder cannot overlap.",
            )

        return (True, "")

    def _batch_config(self, selected_descriptors: list[PlanDescriptor]) -> BatchConfig:
        """Create a new snapshot after validation. Copy-back consent is per launch."""
        assert self._snapshot is not None
        inst = self.selected_installation()
        assert inst is not None
        panel = self.resource_panel
        scratch = panel.scratch_root()
        assert scratch is not None
        adv = panel.advanced_settings
        return BatchConfig(
            project_prj=self._snapshot.project_prj,
            project_units=wsel_unit_label(self._snapshot.is_metric),
            ras_exe=inst.exe,
            ras_version=inst.version,
            selected_plans=[desc.plan_number for desc in selected_descriptors],
            max_workers=panel.max_workers,
            num_cores=panel.num_cores,
            ram_per_worker_gb=panel.ram_per_worker_gb,
            output_mode=panel.output_mode,
            dest_folder=panel.dest_folder(),
            scratch_root=scratch,
            queue_order=self._selected_queue_order(),
            smart_skip=panel.smart_skip_check.isChecked(),
            dedup_geompre=panel.dedup_check.isChecked() and panel.remote_profile is None,
            clear_geompre=panel.clear_geompre_check.isChecked(),
            force_geompre=panel.force_geompre_check.isChecked(),
            keep_failed_workers=panel.keep_failed_check.isChecked(),
            affinity_mode=adv.affinity_mode,
            max_runtime_seconds=adv.max_runtime_seconds,
            max_vol_error_pct_warn=adv.max_vol_error_pct_warn,
            max_wsel_error_warn=adv.max_wsel_error_warn,
            compute_sha256=adv.compute_sha256,
            import_external_inputs=panel.external_check.isChecked(),
            remote_profile=panel.remote_profile,
        )

    def _open_experiment(self, mode: str) -> None:
        from ras_parallel_runner.ui.experiments import ExperimentsDialog

        valid, reason = self._validate_run_prerequisites()
        if not valid:
            self._show_warning("Review run setup", reason)
            return
        if self.resource_panel.output_mode is OutputMode.IN_PLACE:
            self._show_warning("Working copy required", "Select Working Copy in Run setup.")
            return
        config = self._batch_config(self._ordered_selected_descriptors())
        dialog = ExperimentsDialog(config, services=self._services, mode=mode, parent=self)
        dialog.exec()
        dialog.deleteLater()
        if config.dest_folder and config.dest_folder.exists():
            self.resource_panel.regenerate_sibling_dest()

    def start_run(self) -> bool:
        """Validate prerequisites, build a fresh BatchConfig, and start BatchScheduler off-UI."""
        ok, reason = self._validate_run_prerequisites()
        if not ok:
            if (
                reason.startswith("HEC-RAS TCU")
                and self.selected_installation() is not None
                and not self._tcu_accepted
                and self._snapshot is not None
                and not self._project_path_dirty
                and not self._is_running
                and not self._is_loading
            ):
                self._open_tcu_dialog()
                ok, reason = self._validate_run_prerequisites()
            if not ok:
                self.statusBar().showMessage(reason)
                self._show_warning("Cannot Start Batch Run", reason)
                return False

        # Re-check budget and require explicit user confirmation if red.
        self._sample_hardware()
        if self.resource_panel.budget_level == "red":
            if not self._confirm_red_budget(self.resource_panel.budget_message):
                self.statusBar().showMessage("Batch launch cancelled due to oversubscribed budget.")
                return False
            ok, reason = self._validate_run_prerequisites()
            if not ok:
                self.statusBar().showMessage(reason)
                self._show_warning("Cannot Start Batch Run", reason)
                return False

        selected_descriptors = self._ordered_selected_descriptors()
        config = self._batch_config(selected_descriptors)
        selected_numbers = config.selected_plans
        if config.output_mode is OutputMode.IN_PLACE:
            if not self._confirm_copyback(config):
                return False
            if not self._validate_run_prerequisites()[0] or config != self._batch_config(
                self._ordered_selected_descriptors()
            ):
                self._show_warning("Run setup changed", "Review the updated batch and try again.")
                return False
            config.in_place_confirmed = True

        self._run_generation += 1
        run_gen = self._run_generation

        def _emit(event: object) -> None:
            self._bridge.scheduler_event.emit(run_gen, event)

        # Instantiate scheduler before mutating UI run state so init failures stay clean.
        try:
            scheduler = self._services.create_scheduler(
                config=config,
                plans=list(selected_descriptors),
                emit=_emit,
            )
        except Exception as exc:
            self.log_console.append_info(f"Failed to initialize scheduler: {exc}", level="ERROR")
            self.statusBar().showMessage(f"Failed to start batch: {exc}")
            self._show_warning("Scheduler Error", f"Could not start batch scheduler:\n{exc}")
            self._update_controls_state()
            return False

        if self._persist_settings:
            remember_run(config)
        self._last_batch_config = config
        self._live_workers = config.max_workers
        self._last_manifest_path = None
        self._unsaved_run = None
        self._manifest_error = None
        self._is_running = True
        self._queue_held = False
        self._stop_requested = False
        self._cancel_requested = False
        self._batch_started_at = datetime.now()
        self._batch_total_plans = len(selected_numbers)
        self._batch_plan_numbers = list(selected_numbers)
        self._batch_completed_plans.clear()
        self._batch_failed_plans.clear()
        self._batch_finished_received = False
        self._batch_had_error = False
        self._copyback_blocked = ""

        self.plan_model.set_selection_locked(True)
        self._on_thresholds_changed(config.max_vol_error_pct_warn, config.max_wsel_error_warn)
        self.plan_model.prepare_for_run(selected_numbers)
        self.worker_strip.set_worker_count(config.max_workers)
        self.worker_strip.reset_all()

        self._update_batch_progress_bar()
        self.batch_elapsed_label.setText("Elapsed: 00:00")

        self.log_console.append_info(
            f"Starting batch: {_plural(len(selected_numbers), 'plan')}, "
            f"{_plural(config.max_workers, 'worker')} × "
            f"{_plural(config.num_cores, 'core')} -> {config.dest_folder}"
        )
        self.statusBar().showMessage(
            f"Running {_plural(len(selected_numbers), 'plan')} "
            f"on {_plural(config.max_workers, 'worker')}..."
        )

        self._active_scheduler = scheduler
        self._elapsed_timer.start()
        self._set_stage("monitor")

        def _run_worker() -> None:
            try:
                scheduler.run()
            except Exception as exc:
                self._bridge.run_error.emit(run_gen, str(exc))
            finally:
                self._bridge.run_thread_finished.emit(run_gen)

        self._run_thread = threading.Thread(
            target=_run_worker, name=f"ras-batch-run-{run_gen}", daemon=True
        )
        self._run_thread.start()
        return True

    def _toggle_pause(self) -> None:
        scheduler = self._active_scheduler
        if scheduler is None or not self.pause_btn.isEnabled():
            return
        try:
            accepted = scheduler.resume_all() if self._queue_held else scheduler.pause_all()
        except Exception as exc:
            self.log_console.append_info(f"Pause/resume request error: {exc}", level="ERROR")
            return
        if accepted:
            self._queue_held = not self._queue_held
            self._update_pause_control()
            self._update_monitor_footer()

    def _update_pause_control(self) -> None:
        config = self._last_batch_config
        scheduler = self._active_scheduler
        is_remote = config is not None and config.remote_profile is not None
        self.pause_btn.setEnabled(
            self._show_live_progress()
            and not self._stop_requested
            and config is not None
            and not is_remote
            and callable(getattr(scheduler, "pause_all", None))
            and callable(getattr(scheduler, "resume_all", None))
        )
        tooltip = "Pause all is unavailable for remote runs." if is_remote else _PAUSE_TOOLTIP
        if self.pause_btn.toolTip() != tooltip:
            self.pause_btn.setToolTip(tooltip)
            self.pause_btn.setAccessibleDescription(tooltip)
        text = "Resume all" if self._queue_held else "Pause all"
        if self.pause_btn.accessibleName() != text:
            self.pause_btn.setText(text)
            self.pause_btn.setAccessibleName(text)
            self.pause_btn.setIcon(icon("play" if self._queue_held else "pause", size=15))

    def _update_monitor_footer(self) -> None:
        config = self._last_batch_config
        pause_text = self._pause_summary() if self._show_live_progress() else ""
        if self._batch_had_error:
            text = "Batch failed"
        elif self._batch_finished_received:
            text = "Batch finished"
        elif self._cancel_requested:
            text = "Cancelling all active plans..."
        elif self._stop_requested:
            text = (
                f"Stopping{pause_text}" if pause_text else "Stopping after active plans finish..."
            )
        elif self._queue_held or pause_text:
            text = ("Queue held" if self._queue_held else "Queue open") + pause_text
        elif not self._is_running or config is None:
            text = ""
        elif self._live_workers < config.max_workers:
            text = f"Worker limit: {self._live_workers} after active plans finish"
        else:
            text = (
                f"{_plural(self._batch_total_plans, 'plan')} in batch · "
                f"{_plural(self._live_workers, 'worker slot')}"
            )
        if self._monitor_footer_status.text() != text:
            self._monitor_footer_status.setText(text)

    def _pause_summary(self) -> str:
        stages = [
            job.stage for number in self._batch_plan_numbers
            if (job := self.plan_model.job_for_plan(number)) is not None
            and job.state is PlanState.RUNNING
        ]
        manual = stages.count(pause.MANUAL_PAUSE_STAGE)
        if self._queue_held:
            if not stages:
                return " · No active solvers"
            confirmed = sum(stage in pause.PAUSED_STAGES for stage in stages)
            failed = stages.count(pause.PAUSE_FAILED_STAGE)
            detail = f" ({manual} manual)" if manual else ""
            summary = f" · {confirmed} confirmed paused{detail}"
            if failed:
                summary += f" · {failed} still running"
            return f"{summary} · {len(stages) - confirmed - failed} unconfirmed"

        parts = []
        for stage, label in (
            (pause.MANUAL_PAUSE_STAGE, "manually paused"),
            (pause.RESUME_FAILED_STAGE, "still paused after retry"),
            (pause.PAUSED_STAGE, "still paused"),
            (pause.RESUMING_STAGE, "resuming"),
            (pause.PAUSING_STAGE, "pause pending"),
            (pause.PAUSE_UNCONFIRMED, "pause unconfirmed"),
            (pause.RESUME_UNCONFIRMED, "resume unconfirmed"),
            (pause.UNKNOWN_PAUSE_STAGE, "pause state unknown"),
        ):
            if count := stages.count(stage):
                parts.append(f"{count} {label}")
        if manual or pause.RESUME_FAILED_STAGE in stages:
            parts.append("Resume in HEC-RAS")
        return "".join(f" · {part}" for part in parts)

    def stop_after_current(self) -> None:
        if not self._is_running or self._stop_requested or self._active_scheduler is None:
            return
        self._stop_requested = True
        self._queue_held = False
        try:
            self._active_scheduler.stop_after_current()
        except Exception as exc:
            self.log_console.append_info(f"Stop request error: {exc}", level="ERROR")
        self.log_console.append_info(
            "Graceful stop requested: active workers will finish; queued plans will not start.",
            level="WARNING",
        )
        self.statusBar().showMessage("Stopping after current active plans finish...")
        self._update_controls_state()

    def cancel_all(self) -> None:
        if not self._is_running or self._cancel_requested or self._active_scheduler is None:
            return
        self._cancel_requested = True
        self._stop_requested = True
        self._queue_held = False
        self.worker_strip.reset_all()
        self._update_batch_progress_bar()
        try:
            self._active_scheduler.cancel_all()
        except Exception as exc:
            self.log_console.append_info(f"Cancel request error: {exc}", level="ERROR")
        self.log_console.append_info(
            "Immediate cancellation requested for all active workers.", level="WARNING"
        )
        self.statusBar().showMessage("Cancelling all active plans...")
        self._update_controls_state()

    # ------------------------------------------------------------------
    # Scheduler Event Dispatch (Main Thread via QueuedConnection)
    # ------------------------------------------------------------------
    def _on_scheduler_event(self, run_gen: int, event: object) -> None:
        if run_gen != self._run_generation:
            return

        if isinstance(event, PlanStateEvent):
            job = self.plan_model.job_for_plan(event.plan_number)
            if job and is_terminal_state(job.state) and not is_terminal_state(event.state):
                return
            previous_worker = job.worker_id if job else None
            was_preprocessing = job is not None and job.state is PlanState.PREPROCESSING
            self.plan_model.apply_state_event(event)
            if is_terminal_state(event.state):
                self.worker_strip.clear_plan(event.plan_number, event.worker_id or previous_worker)
                self._record_terminal_plan(event.plan_number, event.state)
            else:
                if event.state is PlanState.PREPROCESSING and event.worker_id is not None:
                    stage = job.stage if job else event.message
                    self._update_worker_status(
                        WorkerStatusEvent(event.worker_id, event.plan_number, stage)
                    )
                elif was_preprocessing and event.state is PlanState.QUEUED:
                    self.worker_strip.clear_plan(event.plan_number, previous_worker)
                self._update_batch_progress_bar()
            return

        if isinstance(event, PlanProgressEvent):
            job = self.plan_model.job_for_plan(event.plan_number)
            if job is None or not is_active_state(job.state):
                return
            if job.state is PlanState.PREPROCESSING and event.worker_id != job.worker_id:
                return
            previous_stage = job.stage
            self.plan_model.apply_progress_event(event)
            if self._show_live_progress():
                self.worker_strip.apply_progress_event(event)
            if job.stage in _POST_LABELS or (
                previous_stage != job.stage
                and (
                    job.state is PlanState.PREPROCESSING
                    or _GEOMETRY_STAGE in (previous_stage, job.stage)
                    or previous_stage in _POST_LABELS
                )
            ):
                self._update_batch_progress_bar()
            elif previous_stage != job.stage and (
                previous_stage in pause.PAUSE_STAGES or job.stage in pause.PAUSE_STAGES
            ):
                self._update_monitor_footer()
            return

        if isinstance(event, PlanFinishedEvent):
            job = self.plan_model.job_for_plan(event.plan_number)
            previous_worker = job.worker_id if job else None
            job = self.plan_model.apply_finished_event(event)
            if job is None:
                return
            self.worker_strip.clear_plan(event.plan_number, previous_worker)
            if self._qa_dialog is not None:
                self._qa_dialog.refresh_result(
                    job, *self.plan_model.qa_thresholds_for(job.plan_number),
                )
            self._record_terminal_plan(event.plan_number, event.state)
            return

        if isinstance(event, WorkerStatusEvent):
            self._update_worker_status(event)
            return

        if isinstance(event, LogEvent):
            self.log_console.append_event(event)
            return

        if isinstance(event, CopybackBlockedEvent):
            # Show the choices only after the scheduler has finished cleanup.
            self._copyback_blocked = event.message
            return

        if isinstance(event, BatchFinishedEvent):
            self._batch_finished_received = True
            self._queue_held = False
            self.worker_strip.reset_all()
            if event.manifest_error:
                self._unsaved_run = self._active_scheduler
                self._manifest_error = event.manifest_error
            elif event.manifest_path is not None:
                self._last_manifest_path = event.manifest_path
            summary_parts = [f"{k}: {v}" for k, v in sorted(event.summary.items()) if v]
            summary_str = ", ".join(summary_parts) if summary_parts else "no summary counts"
            self.log_console.append_info(
                f"Batch finished ({summary_str})."
                + (f" Manifest: {event.manifest_path}" if event.manifest_path else "")
            )
            if self._manifest_error:
                self.statusBar().showMessage("Final manifest not saved. Retry saving in Results.")
            else:
                self.statusBar().showMessage(f"Batch complete — {summary_str}")
            self._update_batch_progress_bar()
            self._update_controls_state()

    def _show_live_progress(self) -> bool:
        return self._is_running and not (
            self._cancel_requested or self._batch_had_error or self._batch_finished_received
        )

    def _update_worker_status(self, event: WorkerStatusEvent) -> None:
        if not self._show_live_progress():
            return
        if event.plan_number is not None:
            job = self.plan_model.job_for_plan(event.plan_number)
            if job is None or is_terminal_state(job.state):
                return
        self.worker_strip.apply_worker_event(event)

    def _record_terminal_plan(self, plan_number: str, state: PlanState) -> None:
        self._batch_completed_plans.add(plan_number)
        if state is PlanState.FAILED:
            self._batch_failed_plans.add(plan_number)
        self._update_batch_progress_bar()

    def _update_batch_progress_bar(self) -> None:
        done = len(self._batch_completed_plans)
        total = max(1, self._batch_total_plans)
        failed = len(self._batch_failed_plans)
        suffix = f" ({failed} failed)" if failed else ""
        text = f"{done} / {self._batch_total_plans} done{suffix}"
        context = self._batch_processing_context() if self._show_live_progress() else ""
        maximum = 0 if context else total
        if self.batch_progress_bar.maximum() != maximum:
            self.batch_progress_bar.setRange(0, maximum)
        if not context:
            self.batch_progress_bar.setValue(min(done, total))
        self.batch_progress_bar.setFormat(text)
        meta = f"{context} · {text}" if context else text
        self.table_page.monitor_progress_meta.setText(meta)
        self.batch_progress_bar.setAccessibleDescription(meta)
        self._update_monitor_footer()

    def _batch_processing_context(self) -> str:
        tags: dict[str, None] = {}
        active: list[PlanJob] = []
        post: list[PlanJob] = []
        shared = False
        waiting = 0
        for number in self._batch_plan_numbers:
            job = self.plan_model.job_for_plan(number)
            if job is not None and job.state is PlanState.RUNNING and job.stage in _POST_LABELS:
                post.append(job)
                continue
            if job is None or not (
                job.state is PlanState.PREPROCESSING
                or (job.state is PlanState.RUNNING and job.stage == _GEOMETRY_STAGE)
            ):
                continue
            tag = format_component_tag("g", job.descriptor.geometry_number)
            if tag != "--":
                tags[tag] = None
            is_shared = job.state is PlanState.PREPROCESSING
            shared = shared or is_shared
            if is_shared and job.worker_id is None:
                waiting += 1
            else:
                active.append(job)
        post_label = ""
        if len(post) == 1:
            pct = post[0].progress_percent
            value = "" if pct is None else f" {round(pct)}%"
            post_label = f"{_POST_LABELS[post[0].stage]}{value} (W{post[0].worker_id})"
        elif post:
            post_label = f"{len(post)} post-processing"
        if not active and not waiting:
            return post_label
        geometries = list(tags)
        shown = ", ".join(geometries[:2])
        if len(geometries) > 2:
            shown += f" +{len(geometries) - 2}"
        label = "Shared geometry" if shared else "Geometry"
        context = [f"{label} {shown}" if shown else label]
        if len(active) == 1:
            job = active[0]
            phase = job.stage or "Preparing geometry"
            context.append(f"{phase} (W{job.worker_id})" if job.worker_id is not None else phase)
        elif active:
            context.append(f"{len(active)} active")
        if waiting:
            context.append(f"{waiting} waiting")
        if post_label:
            context.append(post_label)
        return " · ".join(context)

    def _on_run_error(self, run_gen: int, error_msg: str) -> None:
        if run_gen != self._run_generation:
            return
        self._batch_had_error = True
        self._queue_held = False
        self.worker_strip.reset_all()
        fallback_state = PlanState.CANCELLED if self._cancel_requested else PlanState.FAILED
        updated = self.plan_model.mark_unfinished_plans(
            self._batch_plan_numbers, fallback_state, message=error_msg
        )
        for plan_num in updated:
            self._record_terminal_plan(plan_num, fallback_state)
        self._update_batch_progress_bar()
        self._update_pause_control()
        self.log_console.append_info(f"Batch scheduler error: {error_msg}", level="ERROR")
        self.statusBar().showMessage(f"Batch failed: {error_msg}")

    def _on_run_thread_finished(self, run_gen: int) -> None:
        if run_gen != self._run_generation:
            return
        self._elapsed_timer.stop()
        self._on_elapsed_tick()
        was_cancelled = self._cancel_requested
        was_stopped = self._stop_requested
        self._is_running = False
        self._queue_held = False
        self._stop_requested = False
        self._cancel_requested = False
        self._active_scheduler = None
        self._run_thread = None

        self.plan_model.set_selection_locked(False)
        self.worker_strip.reset_all()
        if not self._batch_finished_received:
            fallback_state = (
                PlanState.CANCELLED if (was_cancelled or was_stopped) else PlanState.FAILED
            )
            fallback_msg = (
                "Cancelled before completion"
                if fallback_state is PlanState.CANCELLED
                else "Batch ended before plan finished"
            )
            updated = self.plan_model.mark_unfinished_plans(
                self._batch_plan_numbers, fallback_state, message=fallback_msg
            )
            for plan_num in updated:
                self._record_terminal_plan(plan_num, fallback_state)
            if not self._batch_had_error:
                if was_cancelled:
                    self.statusBar().showMessage("Batch cancelled")
                elif was_stopped:
                    self.statusBar().showMessage("Batch stopped")
                else:
                    self.statusBar().showMessage("Batch ended")
        self._update_batch_progress_bar()

        if not self._pending_close:
            if (
                self._copyback_blocked and not was_cancelled and not was_stopped
                and not any(
                    job.state is PlanState.CANCELLED for job in self.plan_model.selected_jobs()
                )
            ):
                self._last_batch_config = None
                self._set_stage("setup")
                self.statusBar().showMessage("Batch did not start — in-place copy-back is blocked.")
                choice = self._resolve_copyback_conflict(self._copyback_blocked)
                if choice is OutputMode.WORKING_COPY:
                    self.resource_panel.regenerate_sibling_dest()
                if choice is not None:
                    self.start_run()  # Fresh validation, consent, inventory and Smart Skip.
                return
            self.resource_panel.regenerate_sibling_dest()
            cfg = self._last_batch_config
            if cfg and cfg.output_mode is OutputMode.IN_PLACE:
                for number in self._batch_plan_numbers:
                    job = self.plan_model.job_for_plan(number)
                    if (
                        job and job.qa.output_hdf and job.qa.completion_verified
                        and job.state in {PlanState.COMPLETED, PlanState.COMPLETED_WITH_WARNINGS}
                    ):
                        job.descriptor.hdf_file = job.qa.output_hdf
                        job.descriptor.existing_status = ExistingResultStatus.COMPLETE
                        job.descriptor.stale_reason = ""
                        job.descriptor.prior_runtime_seconds = job.qa.wall_seconds
            self._set_stage("results")
        else:
            self._update_controls_state()
            self._pending_close = False
            self.close()

    def _on_elapsed_tick(self) -> None:
        if self._batch_started_at is not None:
            secs = (datetime.now() - self._batch_started_at).total_seconds()
            self.batch_elapsed_label.setText(f"Elapsed: {format_duration(secs)}")
        self.plan_model.tick_elapsed()
        self.worker_strip.tick()

    def _retry_manifest_save(self) -> None:
        if not self._unsaved_run or self._stage != "results" or self._is_running:
            return
        try:
            path = run_file_task(
                self, "Saving the final run manifest…", self._unsaved_run.retry_manifest
            )
        except Exception as exc:
            self._manifest_error = str(exc) or type(exc).__name__
            self.log_console.append_info(f"Manifest retry failed: {exc}", level="ERROR")
            self.statusBar().showMessage(f"Manifest still unsaved — {exc}")
        else:
            self._last_manifest_path = path
            self._unsaved_run = None
            self._manifest_error = None
            self.log_console.append_info(f"Final run manifest saved to {path}")
            self.statusBar().showMessage(f"Manifest saved — {path}")
        self._refresh_results_summary()
        self._update_controls_state()

    def _refresh_results_summary(self) -> None:
        completed = warnings = failed = cancelled = skipped = skipped_with_warnings = 0
        for plan_num in self._batch_plan_numbers:
            job = self.plan_model.job_for_plan(plan_num)
            if job is None:
                continue
            if job.state is PlanState.COMPLETED:
                completed += 1
            elif job.state is PlanState.COMPLETED_WITH_WARNINGS:
                warnings += 1
            elif job.state is PlanState.FAILED:
                failed += 1
            elif job.state is PlanState.CANCELLED:
                cancelled += 1
            elif job.state is PlanState.SKIPPED:
                skipped += 1
                if job.needs_review:
                    skipped_with_warnings += 1
        self.table_page.set_results_summary(
            completed=completed,
            warnings=warnings,
            failed=failed,
            cancelled=cancelled,
            skipped=skipped,
            skipped_with_warnings=skipped_with_warnings,
        )
        self.table_page.manifest_notice.setVisible(bool(self._manifest_error))
        if self._manifest_error:
            message = f"Final manifest not saved. Reports unavailable. {self._manifest_error}"
            self.table_page.manifest_label.setText(message)
            self.table_page.manifest_label.setToolTip(message)
            self._results_footer_status.setText("Manifest unsaved")
            self._results_footer_status.setToolTip(self._manifest_error)
        elif self._last_manifest_path is not None and self._last_manifest_path.is_file():
            self._results_footer_status.setText(f"Manifest: {self._last_manifest_path.name}")
            self._results_footer_status.setToolTip(str(self._last_manifest_path))
        elif self._last_batch_config is not None and self._last_batch_config.dest_folder:
            name = self._last_batch_config.dest_folder.name
            self._results_footer_status.setText(f"Output: {name}")
            self._results_footer_status.setToolTip("")
        else:
            self._results_footer_status.setText("")

    def _open_results_dest_folder(self) -> None:
        if self._last_batch_config is None:
            return
        dest = self._last_batch_config.dest_folder
        if dest is not None and dest.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(dest)))
        else:
            self._show_warning(
                "Output Folder Unavailable",
                f"The output folder does not exist yet:\n{dest}",
            )

    def _resolve_open_in_ras_target(self) -> tuple[Path | None, Path | None, str]:
        """Resolve ``(ras_exe, project_prj, reason)`` for the Results 'Open in HEC-RAS' button."""
        if self._is_running or self._is_loading:
            return (None, None, "Wait for the current operation to finish.")
        if self._stage != "results":
            return (
                None,
                None,
                "Open in HEC-RAS is available on the Results page after a local run completes.",
            )
        cfg = self._last_batch_config
        if cfg is None:
            return (None, None, "No completed local run is available to open in HEC-RAS.")
        if cfg.remote_profile is not None or cfg.remote_backend is not None:
            return (None, None, "Open in HEC-RAS is only available for local runs.")
        if not self._batch_finished_received or self._batch_had_error:
            return (None, None, "The last batch run did not finish cleanly.")
        if not self._batch_plan_numbers:
            return (None, None, "Run results are no longer current for the loaded project.")
        if (
            self._loaded_prj_path is None
            or self._project_path_dirty
            or self._reload_required
            or _safe_resolve(self._loaded_prj_path) != _safe_resolve(cfg.project_prj)
        ):
            return (None, None, "The loaded project has changed since the last run.")

        jobs = [
            job
            for num in self._batch_plan_numbers
            if (job := self.plan_model.job_for_plan(num)) is not None
        ]
        if len(jobs) != len(self._batch_plan_numbers):
            return (None, None, "Run results are no longer current for the loaded project.")
        if not all(is_terminal_state(job.state) for job in jobs):
            return (None, None, "Wait for all plans in the batch to finish.")
        if all(job.state is PlanState.CANCELLED for job in jobs):
            return (None, None, "The last batch run was cancelled before producing results.")
        if cfg.output_mode is OutputMode.IN_PLACE and not cfg.in_place_confirmed:
            return (None, None, "In-place output was not confirmed for the last run.")

        project_prj = Path(cfg.project_prj)
        all_smart_skipped = all(job.state is PlanState.SKIPPED for job in jobs)
        if all_smart_skipped:
            verified = all(job.qa.completion_verified for job in jobs)
        else:
            verified = any(
                job.state in {PlanState.COMPLETED, PlanState.COMPLETED_WITH_WARNINGS}
                and job.qa.completion_verified
                for job in jobs
            )
        if not verified:
            return (None, None, "No verified results are available from this batch.")
        if all_smart_skipped or cfg.output_mode is OutputMode.IN_PLACE:
            target_prj = project_prj
        elif cfg.output_mode is OutputMode.WORKING_COPY:
            if cfg.dest_folder is None:
                return (None, None, "No destination folder was recorded for the last run.")
            target_prj = Path(cfg.dest_folder) / project_prj.name
        else:
            return (None, None, f"Unsupported output mode: {cfg.output_mode}")

        ras_exe = Path(cfg.ras_exe) if cfg.ras_exe is not None else None
        if ras_exe is None or not ras_exe.is_file():
            return (None, None, f"HEC-RAS executable not found:\n{ras_exe}")
        if not target_prj.is_file():
            return (None, None, f"Project file not found:\n{target_prj}")
        if target_prj.suffix.lower() != ".prj":
            return (None, None, f"Target is not a HEC-RAS project file:\n{target_prj}")
        return (ras_exe, target_prj, "")

    def _open_results_in_hec_ras(self) -> None:
        ras_exe, target_prj, reason = self._resolve_open_in_ras_target()
        if ras_exe is None or target_prj is None:
            self._update_controls_state()
            self._show_warning(
                "HEC-RAS Unavailable",
                reason or "Unable to open the finished project in HEC-RAS.",
            )
            return
        try:
            _launch_hec_ras_project(ras_exe, target_prj)
        except Exception as exc:
            self.log_console.append_info(
                f"Failed to launch HEC-RAS ({ras_exe} {target_prj}): {exc}",
                level="ERROR",
            )
            self.statusBar().showMessage(f"Failed to open in HEC-RAS: {exc}")
            self._show_warning(
                "Could Not Open in HEC-RAS",
                f"Failed to launch HEC-RAS:\n{exc}",
            )
            return
        self.log_console.append_info(f"Opened project in HEC-RAS: {target_prj}")
        self.statusBar().showMessage(f"Opening {target_prj.name} in HEC-RAS...")

    def _unfinished_plans(self) -> list[str]:
        return [
            number
            for number in self._batch_plan_numbers
            if (job := self.plan_model.job_for_plan(number)) is not None
            and job.state in {PlanState.FAILED, PlanState.CANCELLED}
        ]

    def _resume_unfinished(self) -> None:
        if (
            self._stage != "results" or self._is_running or self._is_loading
            or self._snapshot is None or self._project_path_dirty or self._reload_required
        ):
            return
        retry_ids = self._unfinished_plans()
        if not retry_ids:
            return
        self.plan_model.select_plan_numbers(retry_ids)
        self.resource_panel.regenerate_sibling_dest()
        self.resource_panel.disable_smart_skip_once()
        self._set_stage("setup")
        self.statusBar().showMessage(
            f"Prepared {_plural(len(retry_ids), 'unfinished plan')} for a fresh run."
        )

    # ------------------------------------------------------------------
    # Previous Manifest Retry & CSV / Markdown Export
    # ------------------------------------------------------------------
    def _show_recovery(self) -> None:
        if self._is_running or self._is_loading:
            return
        locations = [default_scratch_root()]
        if scratch := self.resource_panel.scratch_root():
            locations.append(scratch)
        if self._last_manifest_path and self._last_manifest_path.name == MANIFEST_FILENAME:
            locations.append(self._last_manifest_path)
        project = self._loaded_prj_path
        if self._project_path_dirty or self._reload_required:
            project = None
        dialog = RecoveryDialog(self, locations, project, use_history=self._persist_settings)
        try:
            if dialog.exec() and dialog.manifest:
                self.load_manifest_for_retry(dialog.manifest, resume=True)
        finally:
            dialog.deleteLater()

    def _browse_manifest_for_retry(self) -> None:
        if self._is_running or self._is_loading:
            return
        start_dir = (
            str(self._last_manifest_path.parent)
            if self._last_manifest_path is not None
            else (str(self._loaded_prj_path.parent) if self._loaded_prj_path else "")
        )
        path_str, _ = QFileDialog.getOpenFileName(
            self,
            "Select Previous Run Manifest (run_manifest.json)",
            start_dir,
            "JSON Manifest (*.json);;All Files (*)",
        )
        if path_str:
            self.load_manifest_for_retry(Path(path_str))

    def load_manifest_for_retry(self, manifest_path: Path, *, resume: bool = False) -> bool:
        """Load a previous run manifest to select retryable plans and enable exports."""
        if self._is_running or self._is_loading:
            self._show_warning(
                "Busy",
                "Wait for the current project load or batch run to finish before retrying.",
            )
            return False
        if self._snapshot is None or self._loaded_prj_path is None or self._project_path_dirty:
            self._show_warning(
                "Project Required",
                "Load (or reload) the target HEC-RAS project before loading a retry manifest.",
            )
            return False
        if not manifest_path.is_file():
            self._show_warning("Manifest Not Found", f"Manifest file not found:\n{manifest_path}")
            return False

        try:
            plan_numbers = self._services.retry_plans(manifest_path, self._loaded_prj_path)
        except Exception as exc:
            self.log_console.append_info(f"Manifest retry failed: {exc}", level="ERROR")
            self._show_warning("Manifest Error", f"Could not load retry plans:\n{exc}")
            return False

        candidate_matched = [
            num for num in plan_numbers if self.plan_model.job_for_plan(num) is not None
        ]
        candidate_missing = [
            num for num in plan_numbers if self.plan_model.job_for_plan(num) is None
        ]
        if not candidate_matched:
            if not plan_numbers and self._stage != "results" and not resume:
                self._last_manifest_path = manifest_path
                self._update_controls_state()
                msg = f"No plans need retry. Ready to export {manifest_path.name} from the menu."
                self.log_console.append_info(msg)
                self.statusBar().showMessage(msg)
                return True
            msg = "No incomplete or failed plans from that manifest match the current project."
            if candidate_missing:
                msg += f" Unmatched plan IDs: {', '.join(candidate_missing)}."
            self.log_console.append_info(msg, level="WARNING")
            self.statusBar().showMessage(msg)
            self._show_warning("No Plans to Retry", msg)
            return False

        self._last_manifest_path = manifest_path
        matched, missing = self.plan_model.select_plan_numbers(plan_numbers)
        self.resource_panel.regenerate_sibling_dest()

        matched_tags = ", ".join(f"p{p}" for p in matched)
        msg = f"Manifest retry: selected {_plural(len(matched), 'plan')} ({matched_tags})."
        if missing:
            msg += f" Unmatched plan IDs: {', '.join(missing)}."

        self.log_console.append_info(msg, level="WARNING" if missing else "INFO")
        self.statusBar().showMessage(msg)
        if self._stage in {"setup", "results"}:
            self._clear_plan_filters()
            self._set_stage("plans")
        else:
            self._update_controls_state()
        self.resource_panel.disable_smart_skip_once()
        if resume:
            self._go_to_setup()
        return True

    def _prompt_export_csv(self) -> None:
        if not self._has_valid_manifest():
            return
        assert self._last_manifest_path is not None
        default_out = self._last_manifest_path.with_suffix(".csv")
        path_str, _ = QFileDialog.getSaveFileName(
            self,
            "Export Run Summary to CSV",
            str(default_out),
            "CSV Files (*.csv);;All Files (*)",
        )
        if path_str:
            self.export_manifest_csv(Path(path_str))

    def _prompt_export_json(self) -> None:
        if not self._has_valid_manifest():
            return
        assert self._last_manifest_path is not None
        out = self._last_manifest_path.with_name("run_snapshot.json")
        path, _ = QFileDialog.getSaveFileName(
            self, "Save JSON Run Manifest", str(out), "JSON Manifest (*.json)"
        )
        if path:
            try:
                self._services.export_json(self._last_manifest_path, Path(path))
            except Exception as exc:
                self._show_warning("Export Failed", f"Could not export JSON:\n{exc}")
            else:
                self.log_console.append_info(f"Saved manifest snapshot to {path}")

    def _prompt_export_markdown(self) -> None:
        if not self._has_valid_manifest():
            return
        assert self._last_manifest_path is not None
        default_out = self._last_manifest_path.with_suffix(".md")
        path_str, _ = QFileDialog.getSaveFileName(
            self,
            "Export QA Report to Markdown",
            str(default_out),
            "Markdown Files (*.md);;All Files (*)",
        )
        if path_str:
            self.export_manifest_markdown(Path(path_str))

    def export_manifest_csv(self, output_path: Path) -> bool:
        if not self._has_valid_manifest():
            self._show_warning("No Manifest", "No run manifest is available to export.")
            return False
        assert self._last_manifest_path is not None
        try:
            self._services.export_csv(self._last_manifest_path, output_path)
        except Exception as exc:
            self.log_console.append_info(f"CSV export failed: {exc}", level="ERROR")
            self._show_warning("Export Failed", f"Could not export CSV:\n{exc}")
            return False
        self.log_console.append_info(f"Exported CSV summary to {output_path}")
        self.statusBar().showMessage(f"Exported CSV summary: {output_path.name}")
        return True

    def export_manifest_markdown(self, output_path: Path) -> bool:
        if not self._has_valid_manifest():
            self._show_warning("No Manifest", "No run manifest is available to export.")
            return False
        assert self._last_manifest_path is not None
        try:
            self._services.export_markdown(self._last_manifest_path, output_path)
        except Exception as exc:
            self.log_console.append_info(f"Markdown export failed: {exc}", level="ERROR")
            self._show_warning("Export Failed", f"Could not export Markdown:\n{exc}")
            return False
        self.log_console.append_info(f"Exported Markdown QA report to {output_path}")
        self.statusBar().showMessage(f"Exported Markdown QA report: {output_path.name}")
        return True

    def _has_valid_manifest(self) -> bool:
        return self._last_manifest_path is not None and self._last_manifest_path.is_file()

    # ------------------------------------------------------------------
    # Controls Enablement & Close Guard
    # ------------------------------------------------------------------
    def _update_controls_state(self) -> None:
        idle = not self._is_running and not self._is_loading
        has_plans = self.plan_model.rowCount() > 0
        has_project = self._snapshot is not None and not self._project_path_dirty
        has_manifest = self._has_valid_manifest()

        # Shell masthead switcher controls lock during execution/loading and unlock on Results.
        self.shell.project_btn.setEnabled(idle)
        self.shell.engine_btn.setEnabled(idle)
        self.shell.update_btn.setEnabled(idle)
        self.updates.check_action.setEnabled(idle)

        # Dialog & menu controls
        self.project_edit.setEnabled(idle)
        self.project_browse_btn.setEnabled(idle)
        self.project_reload_btn.setEnabled(idle and self._loaded_prj_path is not None)
        self.project_dialog.load_btn.setEnabled(idle and bool(self.project_edit.text().strip()))
        self.ras_combo.setEnabled(idle)
        self.ras_browse_btn.setEnabled(idle)
        self.act_open.setEnabled(idle)
        self.act_recovery.setEnabled(idle)
        self.recovery_btn.setEnabled(idle)
        can_reload = idle and (
            self._loaded_prj_path is not None or bool(self.project_edit.text().strip())
        )
        self.act_reload.setEnabled(can_reload)
        self.act_engine_settings.setEnabled(idle)
        self.act_settings.setEnabled(idle)
        for action in self.experiment_actions.values():
            action.setEnabled(idle and has_project and has_plans)
        draggable = idle and self._stage == "plans"
        self.plan_table.setDragEnabled(draggable)
        self.plan_table.setAcceptDrops(draggable)
        self.act_focus_plan_filter.setEnabled(self._stage == "plans")

        for btn in (
            self.select_all_btn,
            self.select_none_btn,
            self.select_more_btn,
            self.select_stale_btn,
            self.select_failed_btn,
        ):
            btn.setEnabled(idle and has_plans)

        self.plans_reload_btn.setEnabled(can_reload)
        self.table_page.act_select_stale.setEnabled(idle and has_plans)
        self.table_page.act_select_failed.setEnabled(idle and has_plans)
        self.table_page.act_select_unsteady.setEnabled(idle and has_plans)
        self.table_page.act_select_steady.setEnabled(idle and has_plans)
        self.table_page.act_select_from_manifest.setEnabled(idle and has_project)
        self.act_retry_manifest.setEnabled(idle and has_project)

        self.setup_btn.setEnabled(self._can_enter_setup())
        self.back_btn.setEnabled(idle and self._snapshot is not None)
        self.next_batch_btn.setEnabled(idle and self._snapshot is not None)
        self.qa_details_btn.setEnabled(self.plan_proxy.rowCount() > 0)

        dest_exists = (
            self._last_batch_config is not None
            and self._last_batch_config.dest_folder is not None
            and self._last_batch_config.dest_folder.exists()
        )
        self.open_dest_btn.setEnabled(dest_exists)

        ras_exe, target_prj, ras_reason = self._resolve_open_in_ras_target()
        can_open_ras = ras_exe is not None and target_prj is not None
        self.open_in_ras_btn.setEnabled(can_open_ras)
        self.open_in_ras_btn.setToolTip(
            f"Open {target_prj.name} in HEC-RAS (no computation)"
            if can_open_ras and target_prj is not None
            else ras_reason.replace("\n", " ")
        )

        self.resume_unfinished_btn.setEnabled(
            idle and not self._project_path_dirty and not self._reload_required
            and bool(self._unfinished_plans())
        )

        self.queue_order_combo.setEnabled(idle)
        self.resource_panel.set_controls_enabled(idle)

        can_run, run_reason = self._validate_run_prerequisites()
        self.run_btn.setEnabled(can_run)
        self.act_run.setEnabled(can_run and self._stage == "setup")
        self.run_btn.setToolTip(
            "Launch selected plans with the configured output mode"
            if can_run
            else run_reason
        )

        # Inline setup validation guidance
        if self._stage == "setup" and not can_run:
            show_engine_action = (
                run_reason.startswith("Select a HEC-RAS")
                or run_reason.startswith("Selected HEC-RAS")
                or run_reason.startswith("HEC-RAS TCU")
            )
            self.setup_page.set_validation_message(
                run_reason, show_engine_action=show_engine_action
            )
        else:
            self.setup_page.set_validation_message("")

        self.stop_btn.setEnabled(self._is_running and not self._stop_requested)
        self._update_pause_control()
        self._update_monitor_footer()
        self.lower_workers_btn.setEnabled(
            self._is_running and not self._stop_requested and self._live_workers > 1
        )
        self.act_stop.setEnabled(self._is_running and not self._stop_requested)
        self.cancel_btn.setEnabled(self._is_running and not self._cancel_requested)
        self.act_cancel.setEnabled(self._is_running and not self._cancel_requested)

        can_export = not self._is_running and has_manifest
        self.export_report_btn.setEnabled(can_export)
        self.act_export_csv.setEnabled(can_export)
        self.act_export_md.setEnabled(can_export)
        self.act_export_json.setEnabled(can_export)

    def _restart_for_update(self) -> None:
        if not self._is_running and not self._is_loading and self.close():
            # The waiting launcher starts the new runtime with a fresh environment.
            QCoreApplication.exit(RESTART_EXIT_CODE)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self.updates.installing:
            event.ignore()
            return
        if self._is_running:
            if self._pending_close:
                event.ignore()
                return
            if not self._confirm_close_while_running():
                event.ignore()
                return
            # Re-check in case the batch finished while the modal confirmation dialog was open.
            if self._is_running:
                self._pending_close = True
                self.cancel_all()
                self.statusBar().showMessage("Cancelling active runs before exit...")
                event.ignore()
                return

        self._load_generation += 1
        self._elapsed_timer.stop()
        self._budget_timer.stop()
        if self._persist_settings:
            from ras_parallel_runner.ui.preferences import save_preferences

            save_preferences(self.resource_panel, self._user_preferred_exe)
        if self.log_dialog.isVisible():
            self.log_dialog.close()
        event.accept()

    # ------------------------------------------------------------------
    # Confirmation / Message Hooks (cleanly overridable in GUI tests)
    # ------------------------------------------------------------------
    def _resolve_copyback_conflict(self, message: str) -> OutputMode | None:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Project files unavailable")
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText("In-place copy-back is blocked. No plans have started.")
        lines = message.splitlines()
        if len(lines) > 6:
            box.setDetailedText(message)
            lines = [*lines[:4], "… See details for the full list.", lines[-1]]
        box.setInformativeText(
            "\n".join(lines) + "\n\nClose this project in RAS Mapper or HEC-RAS and check "
            "file permissions, then retry. Use Working Copy to run in a separate folder."
        )
        retry = box.addButton(QMessageBox.StandardButton.Retry)
        working = box.addButton("Use Working Copy", QMessageBox.ButtonRole.ActionRole)
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        if box.clickedButton() is retry:
            return OutputMode.IN_PLACE
        if box.clickedButton() is working:
            return OutputMode.WORKING_COPY
        return None

    def _confirm_copyback(self, config: BatchConfig) -> bool:
        plans = ", ".join(f"p{n}" for n in config.selected_plans)
        reply = QMessageBox.warning(
            self, "Replace source project results?",
            f"Write verified results for {plans} back to:\n{config.project_prj.parent}\n\n"
            "This can replace existing plan outputs and outdated geometry products. "
            "The .prj and model definitions will not be edited. Keep this project closed "
            "in HEC-RAS and RAS Mapper until the batch finishes.\n\n"
            "Use in-place copy-back for this batch?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _confirm_red_budget(self, message: str) -> bool:
        reply = QMessageBox.warning(
            self,
            "Resource Budget Oversubscribed",
            f"The selected concurrency exceeds safe workstation thresholds:\n\n"
            f"{message}\n\n"
            "Proceed anyway?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _confirm_close_while_running(self) -> bool:
        remaining = max(0, self._batch_total_plans - len(self._batch_completed_plans))
        reply = QMessageBox.warning(
            self,
            "HEC-RAS Batch Still Running",
            f"A parallel batch is still active ({_plural(remaining, 'plan')} remaining).\n\n"
            "Cancel all active runs and exit once workers stop cleanly?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _show_warning(self, title: str, message: str) -> None:
        QMessageBox.warning(self, title, message)
