"""Inspect and recover scratch artifacts and unfinished batches."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import QLocale, QSettings, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.engine._copyback import check_unlinked
from ras_parallel_runner.engine.manifest import MANIFEST_FILENAME
from ras_parallel_runner.engine.recovery import (
    RecoveryItem,
    RecoveryScan,
    copy_recovery,
    discover_recovery,
)
from ras_parallel_runner.models import BatchConfig, OutputMode
from ras_parallel_runner.ui.file_task import run_file_task

_HISTORY = "recovery/locations"
_LIMIT = 16


def recent_locations() -> list[Path]:
    raw = QSettings().value(_HISTORY, [])
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [
        Path(entry)
        for entry in raw[:_LIMIT]
        if isinstance(entry, str)
        and Path(entry).is_absolute()
        and not entry.startswith(("//", "\\\\"))
        and "\x00" not in entry
    ]


def remember_run(config: BatchConfig) -> None:
    """Record local destinations before starting, so an interrupted run can be found."""
    paths = [config.scratch_root]
    if config.output_mode is OutputMode.WORKING_COPY and config.dest_folder:
        paths.append(config.dest_folder / MANIFEST_FILENAME)
    locations = [
        str(p)
        for p in dict.fromkeys([*paths, *recent_locations()])
        if p.is_absolute() and not str(p).startswith(("//", "\\\\"))
    ]
    settings = QSettings()
    settings.setValue(_HISTORY, locations[:_LIMIT])
    settings.sync()


class RecoveryDialog(QDialog):
    def __init__(
        self,
        parent: QWidget,
        locations: list[Path],
        project: Path | None,
        *,
        use_history: bool,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Recovery manager")
        self.resize(850, 510)
        self._project = project
        self._locations = locations
        self._history = recent_locations() if use_history else []
        self._items: list[RecoveryItem] = []
        self.manifest: Path | None = None
        layout = QVBoxLayout(self)
        heading = QLabel("Recovery manager")
        heading.setObjectName("sectionTitle")
        layout.addWidget(heading)
        note = QLabel(
            "Check that other Runner sessions have stopped. Scratch files may be incomplete. "
            "Copying creates a separate folder and leaves the originals in place."
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        tools = QHBoxLayout()
        self.browse_btn = QPushButton("Scan folder…")
        self.browse_btn.setToolTip("Choose a scratch root, run folder or working copy")
        self.browse_btn.clicked.connect(self._browse)
        self.refresh_btn = QPushButton("Refresh")
        self.refresh_btn.clicked.connect(self.refresh)
        self.forget_btn = QPushButton("Forget recent locations")
        self.forget_btn.clicked.connect(self._forget)
        self.forget_btn.setVisible(bool(self._history))
        tools.addWidget(self.browse_btn)
        tools.addWidget(self.refresh_btn)
        tools.addStretch()
        tools.addWidget(self.forget_btn)
        layout.addLayout(tools)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Item", "Plans", "Size", "Location"])
        self.table.verticalHeader().hide()
        self.table.setColumnWidth(1, 136)
        self.table.horizontalHeader().setSectionResizeMode(
            0, QHeaderView.ResizeMode.ResizeToContents
        )
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        layout.addWidget(self.table, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setMaximumHeight(105)
        self.details.setAccessibleName("Recovery details")
        layout.addWidget(self.details)
        actions = QHBoxLayout()
        self.open_btn = QPushButton("Open folder")
        self.open_btn.clicked.connect(self._open)
        self.copy_btn = QPushButton("Copy to new folder…")
        self.copy_btn.clicked.connect(self._copy)
        self.resume_btn = QPushButton("Resume unfinished")
        self.resume_btn.clicked.connect(self._resume)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        close.setDefault(True)
        for button in (self.open_btn, self.copy_btn, self.resume_btn):
            actions.addWidget(button)
        actions.addStretch()
        actions.addWidget(close)
        layout.addLayout(actions)

        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ras-recovery")
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll_scan)
        self._scan: Future[RecoveryScan]
        self.finished.connect(self._stop)
        self.refresh()

    def _stop(self) -> None:
        self._timer.stop()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _browse(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self, "Choose a scratch root, run folder or working copy"
        )
        if directory:
            self._locations.append(Path(directory))
            self.refresh()

    def _forget(self) -> None:
        QSettings().remove(_HISTORY)
        self._history.clear()
        self.forget_btn.hide()
        self.refresh()

    def refresh(self) -> None:
        self.table.setRowCount(0)
        self._items = []
        self._selection_changed()
        self.status.setText("Looking for unfinished runs and retained folders…")
        locations = list(dict.fromkeys([*self._locations, *self._history]))
        self.details.setPlainText("\n".join(map(str, locations)))
        for button in (self.refresh_btn, self.browse_btn, self.forget_btn):
            button.setEnabled(False)
        self._scan = self._pool.submit(discover_recovery, locations)
        self._timer.start(50)

    def _poll_scan(self) -> None:
        if not self._scan.done():
            return
        self._timer.stop()
        for button in (self.refresh_btn, self.browse_btn, self.forget_btn):
            button.setEnabled(True)
        try:
            scan = self._scan.result()
        except Exception as exc:
            self.status.setText("Could not scan recovery locations.")
            self.details.setPlainText(str(exc))
            return
        self._items = scan.items
        self.table.setRowCount(len(scan.items))
        for row, item in enumerate(scan.items):
            plans = ", ".join(f"p{p}" for p in item.plans)
            size = QLocale().formattedDataSize(item.size_bytes)
            # Show the run first, even when the absolute path is very long.
            if item.project is not None:
                location = f"{item.folder.name} / {item.project.name}"
            else:
                folder = item.path.parent
                if folder.name in {"_failed_workers", "_pending_copyback"}:
                    folder = folder.parent
                location = f"{folder.name} / {item.path.name}"
            for col, value in enumerate((item.kind, plans, size, location)):
                cell = QTableWidgetItem(value)
                cell.setToolTip(str(item.path) if col == 3 else value)
                self.table.setItem(row, col, cell)
        if scan.items:
            text = f"{len(scan.items)} found. Sizes exclude links. Run rows show manifest size."
            self.table.selectRow(0)
        else:
            text = (
                "No unfinished runs or retained folders found. Scan another folder to look there."
            )
        if scan.issues:
            text += f" Skipped {len(scan.issues)} unreadable or unsafe paths. See tooltip."
        self.status.setText(text)
        self.status.setToolTip("\n".join(scan.issues))

    def _selected(self) -> RecoveryItem | None:
        rows = self.table.selectionModel().selectedRows()
        return self._items[rows[0].row()] if rows else None

    def _selection_changed(self) -> None:
        item = self._selected()
        self.open_btn.setEnabled(item is not None)
        self.copy_btn.setEnabled(item is not None and item.project is None)
        can_resume = item is not None and item.project is not None and item.project == self._project
        self.resume_btn.setEnabled(can_resume)
        if item is None:
            return
        lines = [str(item.path)]
        if item.project is not None:
            lines.append(f"Project: {item.project}")
            lines.append("Unfinished plans: " + ", ".join(f"p{p}" for p in item.plans))
            lines.append(
                "Review unfinished plans in Setup with a fresh working copy."
                if can_resume
                else "Load this project before resuming its plans."
            )
        else:
            lines.append("Inspect and verify these files before using them in a project.")
            if item.skipped_links:
                lines.append(f"Links and junctions excluded from the copy: {item.skipped_links}")
        self.details.setPlainText("\n".join(lines))

    def _open(self) -> None:
        item = self._selected()
        if not item:
            return
        try:
            check_unlinked(item.folder)
            if not item.folder.is_dir() or not QDesktopServices.openUrl(
                QUrl.fromLocalFile(str(item.folder))
            ):
                raise OSError(f"Could not open {item.folder}")
        except OSError as exc:
            self.details.setPlainText(str(exc))

    def _copy(self) -> None:
        item = self._selected()
        if not item or item.project is not None:
            return
        directory = QFileDialog.getExistingDirectory(self, "Choose where to create the new copy")
        if not directory:
            return
        try:
            target, skipped = run_file_task(
                self,
                "Copying and verifying recovery files…",
                lambda: copy_recovery(item, Path(directory)),
            )
        except (OSError, ValueError) as exc:
            self.details.setPlainText(f"Recovery copy failed. {exc}")
            return
        self.details.setPlainText(
            f"Copied and checked files in {target}\nSkipped {skipped} links or junctions. "
            "Check the recovered outputs before using them."
        )

    def _resume(self) -> None:
        item = self._selected()
        if not item or not item.project or item.project != self._project:
            return
        try:
            check_unlinked(item.path)
        except OSError as exc:
            self.details.setPlainText(str(exc))
            return
        self.manifest = item.path
        self.accept()
