"""Keep the UI responsive during a user-requested filesystem operation."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TypeVar

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QDialog, QLabel, QProgressBar, QVBoxLayout, QWidget

_T = TypeVar("_T")


class _FileProgress(QDialog):
    finished_io = Signal()

    def reject(self) -> None:
        # Escape and the window close button cannot safely interrupt a write.
        pass


def run_file_task(parent: QWidget, message: str, work: Callable[[], _T]) -> _T:
    """Serialize modal actions with navigation, with file I/O off the Qt thread."""
    dialog = _FileProgress(parent)
    dialog.setWindowTitle("RAS Parallel Runner")
    dialog.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
    dialog.setMinimumWidth(360)
    layout = QVBoxLayout(dialog)
    layout.addWidget(QLabel(message))
    progress = QProgressBar()
    progress.setRange(0, 0)
    layout.addWidget(progress)
    dialog.finished_io.connect(dialog.accept, Qt.ConnectionType.QueuedConnection)
    try:
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="ras-file") as pool:
            future = pool.submit(work)
            future.add_done_callback(lambda _: dialog.finished_io.emit())
            dialog.exec()
            return future.result()
    finally:
        dialog.deleteLater()
