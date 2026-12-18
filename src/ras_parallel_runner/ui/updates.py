"""Quiet startup check and user-initiated updates for the desktop launcher."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from PySide6.QtCore import QSettings, Qt, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner import __version__, updates
from ras_parallel_runner.ui.icons import icon
from ras_parallel_runner.update_download import UpdateError

logger = logging.getLogger(__name__)
RESTART_EXIT_CODE = 75  # packaging/Launcher.cs
_AUTO_KEY = "updates/checkOnStartup"


class UpdateDialog(QDialog):
    """One check or transfer at a time. Only explicit user actions open this dialog."""

    restart_requested = Signal()
    _checked = Signal(object, str)
    _progress = Signal(int)
    _staged = Signal(str)

    def __init__(self, parent: QWidget, header: QPushButton) -> None:
        super().__init__(parent)
        self.header = header
        self.header.clicked.connect(self.open)
        self.check_action = QAction("Check for updates…", self)
        self.check_action.triggered.connect(self._manual)
        self.auto_action = QAction("Check for updates on startup", self)
        self.auto_action.setCheckable(True)
        self.auto_action.setVisible(updates.managed_launch())
        enabled = os.environ.get("RPR_DISABLE_UPDATE_CHECK") != "1"
        self.auto_action.setEnabled(enabled)
        self.auto_action.setChecked(enabled and QSettings().value(_AUTO_KEY, True, type=bool))
        self.auto_action.triggered.connect(lambda value: QSettings().setValue(_AUTO_KEY, value))
        self.release: updates.Release | None = None
        self.checking = self.installing = self.ready = False
        self._cancel = threading.Event()
        self._fallback = os.environ.get("RPR_UPDATE_FAILED") == "1"
        self._checked.connect(self._show_check_result, Qt.ConnectionType.QueuedConnection)
        self._progress.connect(self._show_progress, Qt.ConnectionType.QueuedConnection)
        self._staged.connect(self._show_install_result, Qt.ConnectionType.QueuedConnection)

        self.setWindowTitle("Runner updates")
        self.setFixedWidth(480)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)
        heading = QHBoxLayout()
        self.title = QLabel(self)
        self.title.setObjectName("sectionTitle")
        heading.addWidget(self.title, 1)
        self.notes = QPushButton("Release notes", self)
        self.notes.setObjectName("quiet")
        self.notes.clicked.connect(self._open_release)
        heading.addWidget(self.notes)
        layout.addLayout(heading)
        self.message = QLabel(self)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.bar = QProgressBar(self)
        self.bar.setTextVisible(False)
        self.bar.setAccessibleName("Update progress")
        layout.addWidget(self.message)
        layout.addWidget(self.bar)
        footer = QHBoxLayout()
        layout.addSpacing(4)
        layout.addLayout(footer)
        self.choose = QPushButton("Choose ZIP…", self)
        self.choose.setObjectName("quiet")
        self.choose.setToolTip("Use a copy of the update ZIP approved by your IT team.")
        self.choose.clicked.connect(self._choose_zip)
        self.dismiss = QPushButton("Later", self)
        self.dismiss.clicked.connect(self.reject)
        self.primary = QPushButton(self)
        self.primary.setObjectName("primary")
        self.primary.clicked.connect(lambda: self._action() if self._action else None)
        for button in (self.notes, self.choose, self.dismiss, self.primary):
            button.setAutoDefault(False)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
        footer.addWidget(self.choose)
        footer.addStretch()
        footer.addWidget(self.dismiss)
        footer.addWidget(self.primary)

    def _display(
        self,
        title: str,
        message: str,
        label: str = "",
        action: Callable[[], None] | None = None,
        *,
        dismiss: str = "Close",
        choose: bool = False,
    ) -> None:
        self.title.setText(title)
        self.message.setText(message)
        self.bar.setVisible(self.checking or self.installing)
        self.bar.setRange(0, 0)
        self.notes.setVisible(not self.installing and not self.ready)
        self.notes.setIcon(icon("external", size=14))
        self.choose.setIcon(icon("folder-open", size=15))
        self.choose.setVisible(choose)
        self.dismiss.setEnabled(True)
        self.dismiss.setText(dismiss)
        self._action = action
        self.primary.setText(label)
        self.primary.setVisible(action is not None)
        self.adjustSize()

    def startup(self) -> None:
        if not updates.managed_launch():
            return
        if self._fallback:
            self.header.setText("Update issue")
            self.header.show()
            self._display(
                "The update could not start",
                f"Runner opened the bundled v{__version__}. Check for a fresh download.",
                "Check again", self._check,
            )
        if self.auto_action.isChecked():
            self._check()

    def _manual(self) -> None:
        if not self.ready:
            self._check()
        self.open()

    def _check(self) -> None:
        if self.checking or self.installing:
            return
        self.checking = True
        self._display("Checking for updates…", f"Installed version: v{__version__}")
        threading.Thread(target=self._check_worker, name="Release check", daemon=True).start()

    def _check_worker(self) -> None:
        release, error = None, ""
        try:
            release = updates.check_for_update()
        except Exception as exc:
            error = str(exc) if isinstance(exc, UpdateError) else "Could not connect to GitHub."
            logger.info("Update check unavailable (%s): %s", type(exc).__name__, error)
        # Closing the main window need not wait for a background network timeout.
        with suppress(RuntimeError):
            self._checked.emit(release, error)

    def _show_check_result(self, release: updates.Release | None, error: str) -> None:
        self.checking = False
        if error:
            self._display(
                "Couldn’t check for updates",
                f"{error} You can keep using v{__version__} and try again later.",
                "Try again", self._check,
            )
            return
        self.release = release
        self.header.setVisible(release is not None)
        if release is None:
            self._display("You’re up to date", f"RAS Parallel Runner v{__version__} is installed.")
            return
        self.header.setText("Update available")
        self.header.setToolTip(f"Update RAS Parallel Runner to v{release.version}")
        if not release.sha256 or not updates.managed_launch():
            self._display(
                f"Version {release.version} is available",
                "This version needs a new launcher. Open the release notes to get "
                "RasParallelRunner.exe or ask your IT team for the approved download.",
            )
            return
        self._offer()

    def _offer(self, error: str = "") -> None:
        release = self.release
        size = release.size / 1024**2
        message = (
            f"Installed: v{__version__}   ·   Download: {size:.1f} MiB\n\n"
            "Keep the same EXE and shortcuts. Restart when ready."
        )
        if self._fallback:
            message = "Runner opened the bundled version after an update failed.\n" + message
        self._display(
            "Couldn’t install the update" if error else f"Version {release.version} is available",
            f"{error}\n\nRetry or choose the v{release.version} update ZIP from your IT team "
            "or the release notes." if error else message,
            "Retry" if error else "Download update", self._install,
            dismiss="Later", choose=True,
        )

    def _open_release(self) -> None:
        suffix = f"tag/v{self.release.version}" if self.release else "latest"
        url = f"{updates.RELEASES}/{suffix}"
        if not QDesktopServices.openUrl(QUrl(url)):
            self.message.setText(f"Open this page in a browser:\n{url}")
            self.message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

    def _choose_zip(self) -> None:
        name, _ = QFileDialog.getOpenFileName(self, "Select the Runner update", "", "ZIP (*.zip)")
        if name:
            self._install(Path(name))

    def _install(self, local: Path | None = None) -> None:
        if self.installing:
            return
        self.installing = True
        self._cancel.clear()
        self._display(
            f"Updating to v{self.release.version}",
            "Reading the ZIP…" if local else "Connecting to GitHub…",
            dismiss="Cancel",
        )
        threading.Thread(
            target=self._install_worker, args=(local,), name="Update download", daemon=True
        ).start()

    def _install_worker(self, local: Path | None) -> None:
        error = ""
        try:
            updates.stage_update(self.release, self._progress.emit, self._cancel, local)
        except updates.Cancelled:
            error = "cancelled"
        except UpdateError as exc:
            error = str(exc)
            logger.info("Update install unavailable: %s", error)
        except OSError as exc:
            logger.info("Update I/O error: %s", exc)
            error = "Check your connection, available disk space and access to Local AppData."
        except Exception:
            logger.exception("Could not stage the update")
            error = "Runner could not verify or save the update."
        self._staged.emit(error)

    def _show_progress(self, count: int) -> None:
        if self._cancel.is_set():
            return
        total = self.release.size
        if count == total:
            self.message.setText("Verifying the download and runtime files…")
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, total)
            self.bar.setValue(count)
            self.message.setText(
                f"{count / 1024**2:.1f} of {total / 1024**2:.1f} MiB   ·   {100 * count // total}%"
            )

    def _show_install_result(self, error: str) -> None:
        self.installing = False
        if error:
            self._offer("" if error == "cancelled" else error)
            return
        self.ready = True
        self.header.setText("Restart to update")
        self.header.setToolTip(f"Version {self.release.version} is ready")
        self._display(
            f"Version {self.release.version} is ready",
            "Restarting closes the current project. Choose Later to keep working "
            "and use the update next time you open Runner.",
            "Restart now", self._restart, dismiss="Later",
        )

    def _restart(self) -> None:
        self.accept()
        self.restart_requested.emit()

    def reject(self) -> None:
        if self.installing:
            self._cancel.set()
            self.message.setText("Cancelling…")
            self.dismiss.setEnabled(False)
            return
        super().reject()
