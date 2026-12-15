"""Main desktop window shell for RAS Parallel Runner."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QLabel,
    QMainWindow,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner import __version__


class MainWindow(QMainWindow):
    """Primary application window (Phase 0 shell; expanded in Phase 1+)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"RAS Parallel Runner v{__version__}")
        self.resize(1100, 720)

        central = QWidget(self)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(24, 24, 24, 24)

        self.placeholder_label = QLabel(
            "RAS Parallel Runner — Ready to load a HEC-RAS project (.prj).",
            central,
        )
        self.placeholder_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.placeholder_label)

        self.setCentralWidget(central)

        status_bar = QStatusBar(self)
        status_bar.showMessage("Ready")
        self.setStatusBar(status_bar)
