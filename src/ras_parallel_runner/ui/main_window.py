"""Main desktop window for RAS Parallel Runner."""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QModelIndex, QObject, QPoint, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices, QKeyEvent, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QStatusBar,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner import __version__
from ras_parallel_runner.models import (
    AffinityMode,
    BatchConfig,
    BatchFinishedEvent,
    LogEvent,
    OutputMode,
    PlanFinishedEvent,
    PlanJob,
    PlanProgressEvent,
    PlanState,
    PlanStateEvent,
    QueueOrder,
    WorkerStatusEvent,
)
from ras_parallel_runner.ui.engine_adapter import (
    EngineServices,
    HardwareInfoLike,
    ProjectSnapshotLike,
    RasInstallationLike,
    SchedulerLike,
)
from ras_parallel_runner.ui.formatting import (
    format_duration,
    is_terminal_state,
)
from ras_parallel_runner.ui.log_console import LogConsole
from ras_parallel_runner.ui.plan_table_model import (
    PlanFilterProxyModel,
    PlanTableModel,
    ProgressBarDelegate,
)
from ras_parallel_runner.ui.qa_dialog import PlanQaDialog
from ras_parallel_runner.ui.resource_panel import ResourcePanel
from ras_parallel_runner.ui.tcu_dialog import TcuStatusDialog
from ras_parallel_runner.ui.theme import badge_stylesheet, current_theme
from ras_parallel_runner.ui.worker_strip import WorkerStrip

logger = logging.getLogger(__name__)


def _is_filesystem_root(path: Path) -> bool:
    return path.parent == path


def _paths_overlap(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def _safe_resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path


class _EngineEventBridge(QObject):
    """Thread-safe signal bridge marshaling background engine callbacks to the Qt main thread."""

    project_loaded = Signal(int, object)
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
        self._hardware_info: HardwareInfoLike | None = None
        self._installations: list[RasInstallationLike] = []
        self._tcu_accepted: bool = False
        self._tcu_message: str = "No HEC-RAS installation selected."

        self._snapshot: ProjectSnapshotLike | None = None
        self._loaded_prj_path: Path | None = None
        self._project_path_dirty: bool = False
        self._load_generation: int = 0
        self._is_loading: bool = False

        self._run_generation: int = 0
        self._is_running: bool = False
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
        self._batch_finished_received: bool = False
        self._batch_had_error: bool = False
        self._last_manifest_path: Path | None = None
        self._last_batch_config: BatchConfig | None = None

        self.setWindowTitle(f"RAS Parallel Runner v{__version__}")
        self.resize(1220, 820)
        self.setMinimumSize(960, 640)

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

        self._build_menus()
        self._build_ui()

        status_bar = QStatusBar(self)
        status_bar.showMessage("Ready")
        self.setStatusBar(status_bar)

        self._init_hardware_and_installations()
        self._update_controls_state()
        # Preserve exact initial status message contract expected by smoke tests.
        self.statusBar().showMessage("Ready")

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------
    def _build_menus(self) -> None:
        menu_bar = self.menuBar()

        file_menu = menu_bar.addMenu("&File")
        self.act_open = QAction("&Open Project (.prj)...", self)
        self.act_open.setShortcut(QKeySequence.StandardKey.Open)
        self.act_open.triggered.connect(self._browse_project)
        file_menu.addAction(self.act_open)

        self.act_reload = QAction("&Reload Project", self)
        self.act_reload.setShortcut(QKeySequence("F5"))
        self.act_reload.triggered.connect(self.reload_project)
        file_menu.addAction(self.act_reload)

        file_menu.addSeparator()

        self.act_retry_manifest = QAction("Load Previous &Manifest (Retry / Export)...", self)
        self.act_retry_manifest.setShortcut(QKeySequence("Ctrl+Shift+M"))
        self.act_retry_manifest.triggered.connect(self._browse_manifest_for_retry)
        file_menu.addAction(self.act_retry_manifest)

        self.act_export_csv = QAction("Export Manifest as &CSV...", self)
        self.act_export_csv.triggered.connect(self._prompt_export_csv)
        file_menu.addAction(self.act_export_csv)

        self.act_export_md = QAction("Export Manifest as &Markdown...", self)
        self.act_export_md.triggered.connect(self._prompt_export_markdown)
        file_menu.addAction(self.act_export_md)

        file_menu.addSeparator()

        self.act_exit = QAction("E&xit", self)
        self.act_exit.setShortcut(QKeySequence("Ctrl+Q"))
        self.act_exit.triggered.connect(self.close)
        file_menu.addAction(self.act_exit)

        run_menu = menu_bar.addMenu("&Run")
        self.act_run = QAction("&Run Selected Plans", self)
        self.act_run.setShortcut(QKeySequence("Ctrl+R"))
        self.act_run.triggered.connect(self.start_run)
        run_menu.addAction(self.act_run)

        self.act_stop = QAction("&Stop After Current", self)
        self.act_stop.setShortcut(QKeySequence("Ctrl+."))
        self.act_stop.triggered.connect(self.stop_after_current)
        run_menu.addAction(self.act_stop)

        self.act_cancel = QAction("&Cancel All Now", self)
        self.act_cancel.setShortcut(QKeySequence("Ctrl+Shift+C"))
        self.act_cancel.triggered.connect(self.cancel_all)
        run_menu.addAction(self.act_cancel)

        run_menu.addSeparator()

        self.act_settings = QAction("QA &Thresholds && Advanced Settings...", self)
        self.act_settings.triggered.connect(self._open_advanced_settings)
        run_menu.addAction(self.act_settings)

        view_menu = menu_bar.addMenu("&View")
        self.act_focus_plan_filter = QAction("Filter &Plans", self)
        self.act_focus_plan_filter.setShortcut(QKeySequence("Ctrl+F"))
        self.act_focus_plan_filter.triggered.connect(self._focus_plan_filter)
        view_menu.addAction(self.act_focus_plan_filter)

        self.act_focus_log_search = QAction("Search &Logs", self)
        self.act_focus_log_search.setShortcut(QKeySequence("Ctrl+L"))
        self.act_focus_log_search.triggered.connect(self._focus_log_search)
        view_menu.addAction(self.act_focus_log_search)

    def _build_ui(self) -> None:
        central = QWidget(self)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(10, 8, 10, 8)
        main_layout.setSpacing(8)

        # 1. Project & Engine Header Frame
        main_layout.addWidget(self._build_header_frame(central))

        # 2. Project / Path Warnings Banner (hidden until warnings exist)
        theme = current_theme(self)
        self.warnings_banner = QFrame(central)
        self.warnings_banner.setFrameShape(QFrame.Shape.StyledPanel)
        self.warnings_banner.setStyleSheet(
            f"QFrame {{ background-color: {theme.badge_warn_bg}; "
            f"border: 1px solid {theme.badge_warn_border}; border-radius: 4px; }}"
        )
        warn_layout = QHBoxLayout(self.warnings_banner)
        warn_layout.setContentsMargins(10, 5, 10, 5)
        self.warnings_label = QLabel(self.warnings_banner)
        self.warnings_label.setWordWrap(True)
        self.warnings_label.setStyleSheet(
            f"color: {theme.badge_warn_fg}; border: none; font-size: 12px;"
        )
        self.warnings_label.setAccessibleName("Project preflight warnings")
        warn_layout.addWidget(self.warnings_label, 1)
        self.warnings_banner.setVisible(False)
        main_layout.addWidget(self.warnings_banner)

        # 3. Main Vertical Splitter: Upper (Plans) vs Lower (Workers + Logs)
        #    with Resource/Action bar cleanly positioned in the upper/lower structure.
        self.main_splitter = QSplitter(Qt.Orientation.Vertical, central)
        self.main_splitter.setChildrenCollapsible(False)

        # Upper pane: Plan Selection Toolbar + Plan Table + Resource Panel + Action Bar
        upper_pane = QWidget(self.main_splitter)
        upper_layout = QVBoxLayout(upper_pane)
        upper_layout.setContentsMargins(0, 0, 0, 0)
        upper_layout.setSpacing(6)

        upper_layout.addLayout(self._build_selection_toolbar(upper_pane))
        upper_layout.addWidget(self._build_plan_area(upper_pane), 1)

        self.resource_panel = ResourcePanel(upper_pane)
        self.resource_panel.settings_changed.connect(self._on_resource_settings_changed)
        self.resource_panel.workers_changed.connect(self._on_workers_count_changed)
        self.resource_panel.thresholds_changed.connect(self._on_thresholds_changed)
        upper_layout.addWidget(self.resource_panel)

        upper_layout.addWidget(self._build_action_bar(upper_pane))
        self.main_splitter.addWidget(upper_pane)

        # Lower pane: Worker Status Strip + Bounded Searchable Log Console
        lower_pane = QWidget(self.main_splitter)
        lower_layout = QVBoxLayout(lower_pane)
        lower_layout.setContentsMargins(0, 2, 0, 0)
        lower_layout.setSpacing(6)

        self.worker_strip = WorkerStrip(lower_pane)
        self.worker_strip.worker_selected.connect(self._on_worker_card_selected)
        lower_layout.addWidget(self.worker_strip)

        self.log_console = LogConsole(parent=lower_pane)
        lower_layout.addWidget(self.log_console, 1)

        self.main_splitter.addWidget(lower_pane)
        self.main_splitter.setStretchFactor(0, 3)
        self.main_splitter.setStretchFactor(1, 2)
        self.main_splitter.setSizes([470, 240])

        main_layout.addWidget(self.main_splitter, 1)
        self.setCentralWidget(central)

    def _build_header_frame(self, parent: QWidget) -> QFrame:
        frame = QFrame(parent)
        frame.setFrameShape(QFrame.Shape.StyledPanel)
        grid = QGridLayout(frame)
        grid.setContentsMargins(10, 7, 10, 7)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(5)

        # Row 0: Project .prj picker
        prj_lbl = QLabel("&Project (.prj):", frame)
        self.project_edit = QLineEdit(frame)
        self.project_edit.setPlaceholderText("Select a HEC-RAS project (.prj) file...")
        self.project_edit.setAccessibleName("HEC-RAS project file path")
        self.project_edit.textEdited.connect(self._on_project_path_edited)
        self.project_edit.returnPressed.connect(self.reload_project)
        prj_lbl.setBuddy(self.project_edit)

        self.project_browse_btn = QPushButton("Browse...", frame)
        self.project_browse_btn.setAccessibleName("Browse for HEC-RAS project file")
        self.project_browse_btn.clicked.connect(self._browse_project)

        self.project_reload_btn = QPushButton("Reload", frame)
        self.project_reload_btn.setAccessibleName("Reload HEC-RAS project")
        self.project_reload_btn.clicked.connect(self.reload_project)

        theme = current_theme(self)
        self.unit_badge = QLabel("Units: --", frame)
        self.unit_badge.setStyleSheet(
            badge_stylesheet(
                fg=theme.badge_neutral_fg,
                bg=theme.badge_neutral_bg,
                border=theme.badge_neutral_border,
            )
        )
        self.unit_badge.setAccessibleName("Project unit system")

        grid.addWidget(prj_lbl, 0, 0)
        grid.addWidget(self.project_edit, 0, 1, 1, 3)
        grid.addWidget(self.project_browse_btn, 0, 4)
        grid.addWidget(self.project_reload_btn, 0, 5)
        grid.addWidget(self.unit_badge, 0, 6)

        # Row 1: HEC-RAS installation + TCU status + Working Copy mode badge
        ras_lbl = QLabel("&HEC-RAS:", frame)
        self.ras_combo = QComboBox(frame)
        self.ras_combo.setMinimumWidth(260)
        self.ras_combo.setAccessibleName("HEC-RAS installation selector")
        self.ras_combo.currentIndexChanged.connect(self._on_installation_changed)
        ras_lbl.setBuddy(self.ras_combo)

        self.ras_browse_btn = QPushButton("Browse Ras.exe...", frame)
        self.ras_browse_btn.setAccessibleName("Browse for custom Ras.exe installation")
        self.ras_browse_btn.clicked.connect(self._browse_ras_exe)

        self.tcu_badge = QPushButton("TCU: --", frame)
        self.tcu_badge.setAccessibleName("HEC-RAS Terms and Conditions status")
        self.tcu_badge.setToolTip("Click to view TCU preflight details or re-check status")
        self.tcu_badge.clicked.connect(self._open_tcu_dialog)

        self.output_mode_badge = QLabel("Output: Working Copy (Source Protected)", frame)
        self.output_mode_badge.setToolTip(
            "First release writes consolidated outputs to a sibling working copy only; "
            "the source project folder is never modified."
        )
        self.output_mode_badge.setStyleSheet(
            badge_stylesheet(
                fg=theme.badge_info_fg,
                bg=theme.badge_info_bg,
                border=theme.badge_info_border,
            )
        )

        grid.addWidget(ras_lbl, 1, 0)
        grid.addWidget(self.ras_combo, 1, 1)
        grid.addWidget(self.ras_browse_btn, 1, 2)
        grid.addWidget(self.tcu_badge, 1, 3)
        grid.addWidget(self.output_mode_badge, 1, 4, 1, 3)
        grid.setColumnStretch(1, 1)

        return frame

    def _build_selection_toolbar(self, parent: QWidget) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(6)

        row.addWidget(QLabel("Select:", parent))

        self.select_all_btn = QPushButton("All", parent)
        self.select_all_btn.clicked.connect(lambda: self.plan_model.select_all())
        row.addWidget(self.select_all_btn)

        self.select_none_btn = QPushButton("None", parent)
        self.select_none_btn.clicked.connect(lambda: self.plan_model.select_none())
        row.addWidget(self.select_none_btn)

        self.select_stale_btn = QPushButton("Stale / Missing", parent)
        self.select_stale_btn.clicked.connect(
            lambda: self.plan_model.select_stale_or_missing()
        )
        row.addWidget(self.select_stale_btn)

        self.select_failed_btn = QPushButton("Failed", parent)
        self.select_failed_btn.clicked.connect(lambda: self.plan_model.select_failed())
        row.addWidget(self.select_failed_btn)

        self.retry_manifest_btn = QPushButton("Retry Manifest...", parent)
        self.retry_manifest_btn.setToolTip(
            "Load a previous run_manifest.json to select incomplete/failed plans for retry"
        )
        self.retry_manifest_btn.clicked.connect(self._browse_manifest_for_retry)
        row.addWidget(self.retry_manifest_btn)

        theme = current_theme(self)
        self.selection_count_label = QLabel("Selected: 0 / 0", parent)
        self.selection_count_label.setStyleSheet(
            f"font-weight: 600; color: {theme.text_primary}; padding: 0 6px;"
        )
        self.selection_count_label.setAccessibleName("Selected plan count")
        row.addWidget(self.selection_count_label)

        row.addStretch(1)

        filter_lbl = QLabel("&Filter:", parent)
        self.plan_filter_edit = QLineEdit(parent)
        self.plan_filter_edit.setPlaceholderText("Plan, title, geom, flow... (Ctrl+F)")
        self.plan_filter_edit.setClearButtonEnabled(True)
        self.plan_filter_edit.setMinimumWidth(180)
        self.plan_filter_edit.setAccessibleName("Filter plans by text")
        filter_lbl.setBuddy(self.plan_filter_edit)
        row.addWidget(filter_lbl)
        row.addWidget(self.plan_filter_edit)

        self.status_filter_combo = QComboBox(parent)
        self.status_filter_combo.addItem("All Statuses", "all")
        self.status_filter_combo.addItem("Selected Only", "selected")
        self.status_filter_combo.addItem("Active / Queued", "active")
        self.status_filter_combo.addItem("Completed", "completed")
        self.status_filter_combo.addItem("Warnings / Failed", "issues")
        self.status_filter_combo.addItem("Stale / Missing", "stale_missing")
        self.status_filter_combo.setAccessibleName("Filter plans by status")
        row.addWidget(self.status_filter_combo)

        order_lbl = QLabel("O&rder:", parent)
        self.queue_order_combo = QComboBox(parent)
        self.queue_order_combo.addItem("Table Order (FIFO)", QueueOrder.TABLE_ORDER)
        self.queue_order_combo.addItem("Longest First (LPT)", QueueOrder.LONGEST_FIRST)
        self.queue_order_combo.addItem("Shortest First", QueueOrder.SHORTEST_FIRST)
        self.queue_order_combo.setAccessibleName("Plan execution queue order")
        order_lbl.setBuddy(self.queue_order_combo)
        row.addWidget(order_lbl)
        row.addWidget(self.queue_order_combo)

        return row

    def _build_plan_area(self, parent: QWidget) -> QStackedWidget:
        self.plan_stack = QStackedWidget(parent)

        # Page 0: Empty state before a project is loaded
        empty_frame = QFrame(self.plan_stack)
        empty_frame.setFrameShape(QFrame.Shape.StyledPanel)
        empty_layout = QVBoxLayout(empty_frame)
        empty_layout.setContentsMargins(24, 24, 24, 24)
        empty_layout.addStretch(1)

        theme = current_theme(self)
        self.empty_title_label = QLabel("No HEC-RAS project loaded", empty_frame)
        self.empty_title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_title_label.setStyleSheet(
            f"font-size: 15px; font-weight: 600; color: {theme.text_primary};"
        )
        empty_layout.addWidget(self.empty_title_label)

        self.empty_subtitle_label = QLabel(
            "Open a HEC-RAS .prj file (Ctrl+O) to inspect plans, check existing HDF status, "
            "and run selected plans concurrently in an isolated Working Copy.",
            empty_frame,
        )
        self.empty_subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_subtitle_label.setWordWrap(True)
        self.empty_subtitle_label.setStyleSheet(f"color: {theme.text_muted};")
        empty_layout.addWidget(self.empty_subtitle_label)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.empty_open_btn = QPushButton("Open HEC-RAS Project (.prj)...", empty_frame)
        self.empty_open_btn.clicked.connect(self._browse_project)
        btn_row.addWidget(self.empty_open_btn)
        btn_row.addStretch(1)
        empty_layout.addLayout(btn_row)
        empty_layout.addStretch(1)

        self.plan_stack.addWidget(empty_frame)

        # Page 1: Plan table + empty-filter notification bar
        table_container = QWidget(self.plan_stack)
        table_layout = QVBoxLayout(table_container)
        table_layout.setContentsMargins(0, 0, 0, 0)
        table_layout.setSpacing(4)

        self.plan_model = PlanTableModel(self)
        self.plan_proxy = PlanFilterProxyModel(self)
        self.plan_proxy.setSourceModel(self.plan_model)

        self.plan_table = QTableView(table_container)
        self.plan_table.setModel(self.plan_proxy)
        self.plan_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.plan_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.plan_table.setAlternatingRowColors(True)
        self.plan_table.setSortingEnabled(True)
        self.plan_table.verticalHeader().setVisible(False)
        self.plan_table.verticalHeader().setDefaultSectionSize(26)
        self.plan_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.plan_table.setAccessibleName("HEC-RAS plan execution table")
        self.plan_table.setAccessibleDescription(
            "Press Space to toggle plan selection; double-click or press Enter for QA details."
        )
        self.plan_table.setItemDelegateForColumn(
            PlanTableModel.COL_PROGRESS, ProgressBarDelegate(self.plan_table)
        )
        self.plan_table.installEventFilter(self)

        header = self.plan_table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(
            PlanTableModel.COL_PLAN, QHeaderView.ResizeMode.ResizeToContents
        )
        header.setSectionResizeMode(PlanTableModel.COL_TITLE, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(
            PlanTableModel.COL_GEOM, QHeaderView.ResizeMode.ResizeToContents
        )
        header.setSectionResizeMode(
            PlanTableModel.COL_FLOW, QHeaderView.ResizeMode.ResizeToContents
        )
        header.setSectionResizeMode(
            PlanTableModel.COL_TYPE, QHeaderView.ResizeMode.ResizeToContents
        )
        header.setSectionResizeMode(
            PlanTableModel.COL_EXISTING, QHeaderView.ResizeMode.ResizeToContents
        )
        header.setSectionResizeMode(
            PlanTableModel.COL_STATUS, QHeaderView.ResizeMode.ResizeToContents
        )
        header.setSectionResizeMode(PlanTableModel.COL_PROGRESS, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(
            PlanTableModel.COL_ELAPSED, QHeaderView.ResizeMode.ResizeToContents
        )
        header.setSectionResizeMode(PlanTableModel.COL_QA, QHeaderView.ResizeMode.Interactive)
        self.plan_table.setColumnWidth(PlanTableModel.COL_PROGRESS, 155)
        self.plan_table.setColumnWidth(PlanTableModel.COL_QA, 115)

        table_layout.addWidget(self.plan_table, 1)

        self.empty_filter_bar = QFrame(table_container)
        self.empty_filter_bar.setFrameShape(QFrame.Shape.StyledPanel)
        self.empty_filter_bar.setStyleSheet(
            f"QFrame {{ background-color: {theme.surface_bg}; "
            f"border: 1px solid {theme.surface_border}; border-radius: 4px; }}"
        )
        ef_layout = QHBoxLayout(self.empty_filter_bar)
        ef_layout.setContentsMargins(10, 4, 10, 4)
        self.empty_filter_label = QLabel(
            "No plans match the current filter.", self.empty_filter_bar
        )
        self.empty_filter_label.setStyleSheet(f"color: {theme.text_secondary}; border: none;")
        ef_layout.addWidget(self.empty_filter_label, 1)
        self.clear_filter_btn = QPushButton("Clear Filter", self.empty_filter_bar)
        self.clear_filter_btn.clicked.connect(self._clear_plan_filters)
        ef_layout.addWidget(self.clear_filter_btn)
        self.empty_filter_bar.setVisible(False)
        table_layout.addWidget(self.empty_filter_bar)

        self.plan_stack.addWidget(table_container)
        self.plan_stack.setCurrentIndex(0)

        # Wire table & filter signals
        self.plan_model.selection_changed.connect(self._on_selection_changed)
        self.plan_filter_edit.textChanged.connect(self._on_plan_filter_changed)
        self.status_filter_combo.currentIndexChanged.connect(self._on_plan_filter_changed)
        self.plan_table.doubleClicked.connect(self._on_table_double_clicked)
        self.plan_table.customContextMenuRequested.connect(self._on_table_context_menu)

        return self.plan_stack

    def _build_action_bar(self, parent: QWidget) -> QFrame:
        frame = QFrame(parent)
        frame.setFrameShape(QFrame.Shape.StyledPanel)
        row = QHBoxLayout(frame)
        row.setContentsMargins(10, 6, 10, 6)
        row.setSpacing(8)

        theme = current_theme(self)
        self.run_btn = QPushButton("Run Selected (0)", frame)
        self.run_btn.setAccessibleName("Run selected HEC-RAS plans")
        self.run_btn.setStyleSheet(
            "QPushButton { font-weight: 700; padding: 5px 14px; }"
            f"QPushButton:enabled {{ background-color: {theme.primary_btn_bg}; "
            f"color: {theme.primary_btn_fg}; border-radius: 4px; }}"
            f"QPushButton:enabled:hover {{ background-color: {theme.primary_btn_hover}; }}"
        )
        self.run_btn.clicked.connect(self.start_run)
        row.addWidget(self.run_btn)

        self.stop_btn = QPushButton("Stop After Current", frame)
        self.stop_btn.setAccessibleName("Stop queue after currently running plans finish")
        self.stop_btn.setToolTip(
            "Stop dispatching new queued plans while letting active workers finish cleanly"
        )
        self.stop_btn.clicked.connect(self.stop_after_current)
        row.addWidget(self.stop_btn)

        self.cancel_btn = QPushButton("Cancel All", frame)
        self.cancel_btn.setAccessibleName("Cancel all active HEC-RAS plans immediately")
        self.cancel_btn.setToolTip("Immediately cancel all running plans and stop the batch")
        self.cancel_btn.clicked.connect(self.cancel_all)
        row.addWidget(self.cancel_btn)

        self.batch_progress_bar = QProgressBar(frame)
        self.batch_progress_bar.setRange(0, 100)
        self.batch_progress_bar.setValue(0)
        self.batch_progress_bar.setMinimumWidth(120)
        self.batch_progress_bar.setMaximumHeight(18)
        self.batch_progress_bar.setFormat("Idle")
        self.batch_progress_bar.setAccessibleName("Overall batch progress")
        row.addWidget(self.batch_progress_bar, 1)

        self.batch_elapsed_label = QLabel("Elapsed: --:--", frame)
        self.batch_elapsed_label.setStyleSheet(f"font-weight: 600; color: {theme.text_secondary};")
        self.batch_elapsed_label.setAccessibleName("Batch elapsed time")
        row.addWidget(self.batch_elapsed_label)

        self.export_csv_btn = QPushButton("Export CSV...", frame)
        self.export_csv_btn.setAccessibleName("Export run manifest summary to CSV")
        self.export_csv_btn.clicked.connect(self._prompt_export_csv)
        row.addWidget(self.export_csv_btn)

        self.export_md_btn = QPushButton("Export Markdown...", frame)
        self.export_md_btn.setAccessibleName("Export run manifest QA report to Markdown")
        self.export_md_btn.clicked.connect(self._prompt_export_markdown)
        row.addWidget(self.export_md_btn)

        return frame

    # ------------------------------------------------------------------
    # Keyboard / Accessibility Event Filter
    # ------------------------------------------------------------------
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self.plan_table and event.type() == QEvent.Type.KeyPress:
            key_event = event
            if isinstance(key_event, QKeyEvent):
                if key_event.key() == Qt.Key.Key_Space:
                    idx = self.plan_table.currentIndex()
                    if idx.isValid():
                        src = self.plan_proxy.mapToSource(idx)
                        self.plan_model.toggle_row(src.row())
                        return True
                if key_event.key() in {Qt.Key.Key_Return, Qt.Key.Key_Enter}:
                    idx = self.plan_table.currentIndex()
                    if idx.isValid():
                        self._on_table_double_clicked(idx)
                        return True
        return super().eventFilter(watched, event)

    # ------------------------------------------------------------------
    # Hardware & HEC-RAS Discovery
    # ------------------------------------------------------------------
    def _init_hardware_and_installations(self) -> None:
        try:
            self._hardware_info = self._services.detect_hardware()
            self.resource_panel.set_hardware_info(self._hardware_info, apply_defaults=True)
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

    def _on_installation_changed(self) -> None:
        self._refresh_tcu_status()
        self._update_controls_state()

    def _refresh_tcu_status(self) -> None:
        theme = current_theme(self)
        inst = self.selected_installation()
        if inst is None:
            self._tcu_accepted = False
            self._tcu_message = "No HEC-RAS installation selected."
            self.tcu_badge.setText("No HEC-RAS")
            self.tcu_badge.setToolTip(self._tcu_message)
            self.tcu_badge.setStyleSheet(
                badge_stylesheet(
                    fg=theme.badge_neutral_fg,
                    bg=theme.badge_neutral_bg,
                    border=theme.badge_neutral_border,
                    padding="3px 8px",
                )
            )
            return

        try:
            accepted, msg = self._services.check_tcu(inst.exe, inst.version)
        except Exception as exc:
            accepted, msg = False, f"TCU check failed: {exc}"

        self._tcu_accepted = bool(accepted)
        self._tcu_message = msg or ("Accepted" if accepted else "Not accepted")
        if self._tcu_accepted:
            self.tcu_badge.setText("● TCU OK")
            self.tcu_badge.setStyleSheet(
                badge_stylesheet(
                    fg=theme.badge_ok_fg,
                    bg=theme.badge_ok_bg,
                    border=theme.badge_ok_border,
                    padding="3px 8px",
                )
            )
        else:
            self.tcu_badge.setText("▲ TCU Required")
            self.tcu_badge.setStyleSheet(
                badge_stylesheet(
                    fg=theme.badge_err_fg,
                    bg=theme.badge_err_bg,
                    border=theme.badge_err_border,
                    padding="3px 8px",
                )
            )
        self.tcu_badge.setToolTip(self._tcu_message)

    def _browse_ras_exe(self) -> None:
        if self._is_running:
            return
        path_str, _ = QFileDialog.getOpenFileName(
            self,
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
                self.ras_combo.setCurrentIndex(idx)
                self._refresh_tcu_status()
                self._update_controls_state()
                return True

        self._installations.append(inst)
        self._set_installations(self._installations)
        self.ras_combo.setCurrentIndex(len(self._installations) - 1)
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

    # ------------------------------------------------------------------
    # Async Project Loading & Stale Path Guard
    # ------------------------------------------------------------------
    def _browse_project(self) -> None:
        if self._is_running:
            return
        start_dir = str(self._loaded_prj_path.parent) if self._loaded_prj_path else ""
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
            self._refresh_warnings_banner(
                [f"Project file does not exist: {project_prj}"]
            )
            self.statusBar().showMessage(f"Project file not found: {project_prj}")
            self._update_controls_state()
            return

        self._load_generation += 1
        generation = self._load_generation
        self._is_loading = True
        self._project_path_dirty = (
            self._loaded_prj_path is None
            or _safe_resolve(project_prj) != _safe_resolve(self._loaded_prj_path)
        )
        inst = self.selected_installation()
        ras_exe = inst.exe if inst is not None else None

        self.statusBar().showMessage(f"Loading project {project_prj.name}...")
        self._update_controls_state()

        def _worker() -> None:
            try:
                snapshot = self._services.load_project(project_prj, ras_exe=ras_exe)
            except Exception as exc:
                self._bridge.project_load_failed.emit(generation, str(exc))
                return
            self._bridge.project_loaded.emit(generation, snapshot)

        thread = threading.Thread(
            target=_worker, name=f"ras-project-load-{generation}", daemon=True
        )
        thread.start()

    def _on_project_loaded(self, generation: int, snapshot: ProjectSnapshotLike) -> None:
        if generation != self._load_generation:
            return  # Stale load completed after a newer load was requested.
        prev_prj = self._loaded_prj_path
        self._is_loading = False
        self._snapshot = snapshot
        self._loaded_prj_path = snapshot.project_prj
        self._project_path_dirty = False
        if prev_prj is not None and _safe_resolve(prev_prj) != _safe_resolve(snapshot.project_prj):
            self._last_manifest_path = None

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
        self.batch_elapsed_label.setText("Elapsed: --:--")

        self.project_edit.setText(str(snapshot.project_prj))
        unit_text = "SI Metric (m)" if snapshot.is_metric else "US Customary (ft)"
        self.unit_badge.setText(f"Units: {unit_text}")

        self.resource_panel.set_project_context(
            snapshot.project_prj, is_metric=snapshot.is_metric
        )
        adv = self.resource_panel.advanced_settings
        self.plan_model.set_plans(
            snapshot.plans,
            is_metric=snapshot.is_metric,
            max_vol_warn=adv.max_vol_error_pct_warn,
            max_wsel_warn=adv.max_wsel_error_warn,
        )

        if snapshot.plans:
            self.plan_stack.setCurrentIndex(1)
        else:
            self.empty_title_label.setText(f"No plans found in {snapshot.project_prj.name}")
            self.empty_subtitle_label.setText(
                "This HEC-RAS project file does not list any plans (.p##)."
            )
            self.plan_stack.setCurrentIndex(0)

        self._refresh_warnings_banner(list(snapshot.warnings))
        self._update_empty_filter_banner()
        self.log_console.append_info(
            f"Loaded {snapshot.project_prj.name}: {len(snapshot.plans)} plan(s) ({unit_text})."
        )
        for warning in snapshot.warnings:
            self.log_console.append_info(f"Preflight warning: {warning}", level="WARNING")

        self.statusBar().showMessage(
            f"Loaded {snapshot.project_prj.name} ({len(snapshot.plans)} plans)"
        )
        self._update_controls_state()

    def _on_project_load_failed(self, generation: int, error_msg: str) -> None:
        if generation != self._load_generation:
            return
        self._is_loading = False
        current_text = self.project_edit.text().strip()
        self._project_path_dirty = (
            self._loaded_prj_path is None or current_text != str(self._loaded_prj_path)
        )
        self.log_console.append_info(f"Project load failed: {error_msg}", level="ERROR")
        self.statusBar().showMessage("Project load failed")
        self._refresh_warnings_banner([f"Failed to load project: {error_msg}"])
        self._update_controls_state()

    def _on_project_path_edited(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned and self._loaded_prj_path is None:
            self._project_path_dirty = False
            self._refresh_warnings_banner([])
        elif self._loaded_prj_path is not None and cleaned == str(self._loaded_prj_path):
            self._project_path_dirty = False
            warnings = list(self._snapshot.warnings) if self._snapshot is not None else []
            self._refresh_warnings_banner(warnings)
        else:
            self._project_path_dirty = True
            self._refresh_warnings_banner(
                ["Project path changed — click Reload (F5) before running."]
            )
        self._update_controls_state()

    def _refresh_warnings_banner(self, warnings: list[str]) -> None:
        if not warnings:
            self.warnings_banner.setVisible(False)
            self.warnings_label.setText("")
            return
        self.warnings_label.setText(" • ".join(warnings))
        self.warnings_banner.setVisible(True)

    # ------------------------------------------------------------------
    # Plan Filtering, Selection & QA Inspection
    # ------------------------------------------------------------------
    def _on_selection_changed(self, selected: int, total: int) -> None:
        self.selection_count_label.setText(f"Selected: {selected} / {total}")
        self.run_btn.setText(f"Run Selected ({selected})")
        self._update_controls_state()

    def _on_plan_filter_changed(self) -> None:
        self.plan_proxy.set_text_filter(self.plan_filter_edit.text())
        status_mode = str(self.status_filter_combo.currentData() or "all")
        self.plan_proxy.set_status_filter(status_mode)
        self._update_empty_filter_banner()

    def _update_empty_filter_banner(self) -> None:
        has_plans = self.plan_model.rowCount() > 0
        no_matches = has_plans and self.plan_proxy.rowCount() == 0
        self.empty_filter_bar.setVisible(no_matches)

    def _clear_plan_filters(self) -> None:
        self.plan_filter_edit.clear()
        self.status_filter_combo.setCurrentIndex(0)

    def _focus_plan_filter(self) -> None:
        self.plan_filter_edit.setFocus()
        self.plan_filter_edit.selectAll()

    def _focus_log_search(self) -> None:
        self.log_console.focus_search()

    def _on_table_double_clicked(self, proxy_index: QModelIndex) -> None:
        if not proxy_index.isValid():
            return
        source_index = self.plan_proxy.mapToSource(proxy_index)
        job = self.plan_model.job_at(source_index.row())
        if job is not None:
            self.open_qa_dialog(job)

    def open_qa_dialog(self, job: PlanJob) -> PlanQaDialog:
        """Open the modal QA & failure details dialog for a plan."""
        adv = self.resource_panel.advanced_settings
        is_metric = self._snapshot.is_metric if self._snapshot is not None else False
        dialog = PlanQaDialog(
            job,
            is_metric=is_metric,
            max_vol_warn=adv.max_vol_error_pct_warn,
            max_wsel_warn=adv.max_wsel_error_warn,
            parent=self,
        )
        dialog.exec()
        return dialog

    def _on_table_context_menu(self, pos: QPoint) -> None:
        proxy_index = self.plan_table.indexAt(pos)
        if not proxy_index.isValid():
            return
        source_index = self.plan_proxy.mapToSource(proxy_index)
        job = self.plan_model.job_at(source_index.row())
        if job is None:
            return

        menu = QMenu(self)
        act_qa = menu.addAction("View QA & Failure Details...")
        act_qa.triggered.connect(lambda: self.open_qa_dialog(job))

        act_toggle = menu.addAction(
            "Deselect Plan" if job.selected else "Select Plan"
        )
        act_toggle.setEnabled(not self._is_running)
        act_toggle.triggered.connect(
            lambda: self.plan_model.toggle_row(source_index.row())
        )

        act_log = menu.addAction(f"Filter Logs to {job.descriptor.plan_tag}")
        act_log.triggered.connect(
            lambda: self.log_console.set_plan_filter(job.plan_number)
        )

        menu.addSeparator()

        hdf_path = job.qa.output_hdf or job.descriptor.hdf_file
        hdf_dir = hdf_path.parent if hdf_path is not None else None
        act_open_hdf = menu.addAction("Open Output HDF Folder")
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
        self.log_console.set_worker_filter(worker_id if isinstance(worker_id, int) else None)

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
                "Click the '▲ TCU Required' badge above to review and re-check.",
            )

        selected_plans = self.plan_model.selected_plan_numbers()
        if not selected_plans:
            return (False, "Select at least one plan to run.")

        dest = self.resource_panel.dest_folder()
        if dest is None:
            return (False, "Specify a Working Copy destination folder.")
        try:
            src_dir = self._loaded_prj_path.parent.resolve()
            dest_dir = dest.resolve()
        except OSError:
            return (False, "Destination folder path is invalid.")

        if _is_filesystem_root(dest_dir):
            return (False, "Destination folder cannot be a filesystem root.")
        if _paths_overlap(src_dir, dest_dir):
            return (
                False,
                "Destination folder must be outside and non-overlapping with the source project.",
            )
        if dest_dir.exists():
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
        self._refresh_budget()
        if self.resource_panel.budget_level == "red":
            if not self._confirm_red_budget(self.resource_panel.budget_message):
                self.statusBar().showMessage("Batch launch cancelled due to oversubscribed budget.")
                return False
            # Re-verify prerequisites after modal confirmation dialog.
            ok, reason = self._validate_run_prerequisites()
            if not ok:
                self.statusBar().showMessage(reason)
                self._show_warning("Cannot Start Batch Run", reason)
                return False

        assert self._snapshot is not None
        inst = self.selected_installation()
        assert inst is not None
        dest_folder = self.resource_panel.dest_folder()
        scratch_root = self.resource_panel.scratch_root()
        assert dest_folder is not None and scratch_root is not None

        selected_descriptors = self.plan_model.selected_descriptors()
        selected_numbers = [desc.plan_number for desc in selected_descriptors]
        adv = self.resource_panel.advanced_settings
        affinity_mode = (
            adv.affinity_mode
            if adv.affinity_mode in {AffinityMode.DISABLE_OMP, AffinityMode.HECRAS_DEFAULT}
            else AffinityMode.DISABLE_OMP
        )

        # Build a brand-new BatchConfig per run; first release enforces Working Copy and
        # dedup_geompre=False (no in-place copy-back, no geom dedup, no disjoint pinning).
        config = BatchConfig(
            project_prj=self._snapshot.project_prj,
            ras_exe=inst.exe,
            ras_version=inst.version,
            selected_plans=list(selected_numbers),
            max_workers=self.resource_panel.max_workers,
            num_cores=self.resource_panel.num_cores,
            output_mode=OutputMode.WORKING_COPY,
            dest_folder=dest_folder,
            scratch_root=scratch_root,
            queue_order=self._selected_queue_order(),
            smart_skip=self.resource_panel.smart_skip_check.isChecked(),
            dedup_geompre=False,
            clear_geompre=self.resource_panel.clear_geompre_check.isChecked(),
            force_geompre=self.resource_panel.force_geompre_check.isChecked(),
            keep_failed_workers=self.resource_panel.keep_failed_check.isChecked(),
            affinity_mode=affinity_mode,
            max_runtime_seconds=adv.max_runtime_seconds,
            max_vol_error_pct_warn=adv.max_vol_error_pct_warn,
            max_wsel_error_warn=adv.max_wsel_error_warn,
            compute_sha256=adv.compute_sha256,
        )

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

        self._last_batch_config = config
        self._last_manifest_path = None
        self._is_running = True
        self._stop_requested = False
        self._cancel_requested = False
        self._batch_started_at = datetime.now()
        self._batch_total_plans = len(selected_numbers)
        self._batch_plan_numbers = list(selected_numbers)
        self._batch_completed_plans.clear()
        self._batch_failed_plans.clear()
        self._batch_finished_received = False
        self._batch_had_error = False

        self.plan_model.set_selection_locked(True)
        self.plan_model.prepare_for_run(selected_numbers)
        self.worker_strip.set_worker_count(config.max_workers)
        self.worker_strip.reset_all()

        self.batch_progress_bar.setRange(0, max(1, self._batch_total_plans))
        self.batch_progress_bar.setValue(0)
        self.batch_progress_bar.setFormat(f"0 / {self._batch_total_plans} done")
        self.batch_elapsed_label.setText("Elapsed: 00:00")

        self.log_console.append_info(
            f"Starting batch: {len(selected_numbers)} plan(s), "
            f"{config.max_workers} worker(s) × {config.num_cores} core(s) -> {dest_folder}"
        )
        self.statusBar().showMessage(
            f"Running {len(selected_numbers)} plan(s) on {config.max_workers} worker(s)..."
        )

        self._active_scheduler = scheduler
        self._elapsed_timer.start()
        self._update_controls_state()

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

    def stop_after_current(self) -> None:
        if not self._is_running or self._stop_requested or self._active_scheduler is None:
            return
        self._stop_requested = True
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
            self.plan_model.apply_state_event(event)
            if is_terminal_state(event.state):
                self._record_terminal_plan(event.plan_number, event.state)
            return

        if isinstance(event, PlanProgressEvent):
            self.plan_model.apply_progress_event(event)
            self.worker_strip.apply_progress_event(event)
            return

        if isinstance(event, PlanFinishedEvent):
            self.plan_model.apply_finished_event(event)
            self._record_terminal_plan(event.plan_number, event.state)
            return

        if isinstance(event, WorkerStatusEvent):
            self.worker_strip.apply_worker_event(event)
            return

        if isinstance(event, LogEvent):
            self.log_console.append_event(event)
            return

        if isinstance(event, BatchFinishedEvent):
            self._batch_finished_received = True
            if event.manifest_path is not None:
                self._last_manifest_path = event.manifest_path
            summary_parts = [f"{k}: {v}" for k, v in sorted(event.summary.items()) if v]
            summary_str = ", ".join(summary_parts) if summary_parts else "no summary counts"
            self.log_console.append_info(
                f"Batch finished ({summary_str})."
                + (f" Manifest: {event.manifest_path}" if event.manifest_path else "")
            )
            self.statusBar().showMessage(f"Batch complete — {summary_str}")
            self._update_batch_progress_bar()
            self._update_controls_state()

    def _record_terminal_plan(self, plan_number: str, state: PlanState) -> None:
        self._batch_completed_plans.add(plan_number)
        if state is PlanState.FAILED:
            self._batch_failed_plans.add(plan_number)
        self._update_batch_progress_bar()

    def _update_batch_progress_bar(self) -> None:
        done = len(self._batch_completed_plans)
        total = max(1, self._batch_total_plans)
        self.batch_progress_bar.setRange(0, total)
        self.batch_progress_bar.setValue(min(done, total))
        failed = len(self._batch_failed_plans)
        suffix = f" ({failed} failed)" if failed else ""
        self.batch_progress_bar.setFormat(f"{done} / {self._batch_total_plans} done{suffix}")

    def _on_run_error(self, run_gen: int, error_msg: str) -> None:
        if run_gen != self._run_generation:
            return
        self._batch_had_error = True
        fallback_state = PlanState.CANCELLED if self._cancel_requested else PlanState.FAILED
        updated = self.plan_model.mark_unfinished_plans(
            self._batch_plan_numbers, fallback_state, message=error_msg
        )
        for plan_num in updated:
            self._record_terminal_plan(plan_num, fallback_state)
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

        if not self._pending_close:
            self.resource_panel.regenerate_sibling_dest()

        self._update_controls_state()

        if self._pending_close:
            self._pending_close = False
            self.close()

    def _on_elapsed_tick(self) -> None:
        if self._batch_started_at is not None:
            secs = (datetime.now() - self._batch_started_at).total_seconds()
            self.batch_elapsed_label.setText(f"Elapsed: {format_duration(secs)}")
        self.plan_model.tick_elapsed()
        self.worker_strip.tick()

    # ------------------------------------------------------------------
    # Previous Manifest Retry & CSV / Markdown Export
    # ------------------------------------------------------------------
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

    def load_manifest_for_retry(self, manifest_path: Path) -> bool:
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

        self._last_manifest_path = manifest_path
        matched, missing = self.plan_model.select_plan_numbers(plan_numbers)
        if matched:
            self.resource_panel.regenerate_sibling_dest()
            self.resource_panel.smart_skip_check.setChecked(False)

        matched_tags = ", ".join(f"p{p}" for p in matched)
        if matched:
            msg = f"Manifest retry: selected {len(matched)} plan(s) ({matched_tags})."
        else:
            msg = "Manifest loaded: 0 incomplete/failed plans to retry in current project."
        if missing:
            msg += f" Unmatched plan IDs: {', '.join(missing)}."

        self.log_console.append_info(msg, level="WARNING" if missing else "INFO")
        self.statusBar().showMessage(msg)
        self._update_controls_state()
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

        self.project_edit.setEnabled(idle)
        self.project_browse_btn.setEnabled(idle)
        self.project_reload_btn.setEnabled(idle and bool(self.project_edit.text().strip()))
        self.ras_combo.setEnabled(idle)
        self.ras_browse_btn.setEnabled(idle)
        self.act_open.setEnabled(idle)
        self.act_reload.setEnabled(idle and bool(self.project_edit.text().strip()))
        self.act_settings.setEnabled(idle)

        for btn in (
            self.select_all_btn,
            self.select_none_btn,
            self.select_stale_btn,
            self.select_failed_btn,
        ):
            btn.setEnabled(idle and has_plans)

        self.retry_manifest_btn.setEnabled(idle and has_project)
        self.act_retry_manifest.setEnabled(idle and has_project)
        self.queue_order_combo.setEnabled(idle)
        self.resource_panel.set_controls_enabled(idle)

        can_run, run_reason = self._validate_run_prerequisites()
        self.run_btn.setEnabled(can_run)
        self.act_run.setEnabled(can_run)
        self.run_btn.setToolTip(
            "Launch selected plans concurrently into the Working Copy folder"
            if can_run
            else run_reason
        )

        self.stop_btn.setEnabled(self._is_running and not self._stop_requested)
        self.act_stop.setEnabled(self._is_running and not self._stop_requested)
        self.cancel_btn.setEnabled(self._is_running and not self._cancel_requested)
        self.act_cancel.setEnabled(self._is_running and not self._cancel_requested)

        can_export = not self._is_running and has_manifest
        self.export_csv_btn.setEnabled(can_export)
        self.export_md_btn.setEnabled(can_export)
        self.act_export_csv.setEnabled(can_export)
        self.act_export_md.setEnabled(can_export)

    def closeEvent(self, event: QCloseEvent) -> None:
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
        event.accept()

    # ------------------------------------------------------------------
    # Confirmation / Message Hooks (cleanly overridable in GUI tests)
    # ------------------------------------------------------------------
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
            f"A parallel batch is still active ({remaining} plan(s) remaining).\n\n"
            "Cancel all active runs and exit once workers stop cleanly?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return reply == QMessageBox.StandardButton.Yes

    def _show_warning(self, title: str, message: str) -> None:
        QMessageBox.warning(self, title, message)
