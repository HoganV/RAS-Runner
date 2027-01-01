"""Application folders, cached versions, and build information for the desktop menu."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QListWidget,
    QMenu,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner import __version__, logging_config, runtime_cache
from ras_parallel_runner.ui.updates import UpdateDialog
from ras_parallel_runner.updates import managed_launch


def add_application_menu(menu: QMenu, parent: QWidget, updates: UpdateDialog) -> None:
    application = menu.addMenu("Application")
    for label, folder in (
        ("Open application data folder", lambda: runtime_cache.app_data_dir()),
        ("Open logs folder", lambda: logging_config.default_log_file().parent),
        ("Open offline guides", lambda: _application_dir() / "docs"),
    ):
        action = application.addAction(label)
        action.triggered.connect(
            lambda _checked=False, title=label, get_folder=folder: _open_folder(
                parent, title, get_folder
            )
        )
    application.addSeparator()
    application.addAction(updates.check_action)
    application.addAction(updates.auto_action)
    application.addSeparator()
    application.addAction("Manage cached versions…", lambda: _show_cached_versions(parent))
    if managed_launch():
        application.addAction("Uninstall instructions…", lambda: _show_uninstall(parent))
    application.addAction("About RAS Parallel Runner", lambda: _show_about(parent))


def _application_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parents[3]


def _show_message(parent: QWidget, icon: QMessageBox.Icon, title: str, text: str) -> None:
    message = QMessageBox(icon, title, "", QMessageBox.StandardButton.Ok, parent)
    message.setTextFormat(Qt.TextFormat.PlainText)
    message.setText(text)
    message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    message.exec()
    message.deleteLater()


def _open_folder(parent: QWidget, title: str, get_folder: Callable[[], Path]) -> None:
    try:
        folder = get_folder().absolute()
        if not folder.is_dir():
            raise FileNotFoundError(f"Folder is not available:\n{folder}")
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            raise OSError(f"The desktop could not open this folder:\n{folder}")
    except OSError as exc:
        _show_message(parent, QMessageBox.Icon.Warning, title, str(exc))


def _show_uninstall(parent: QWidget) -> None:
    title = "Uninstall RAS Parallel Runner"
    script = runtime_cache.install_cleanup_script()
    if script is None:
        _show_message(
            parent,
            QMessageBox.Icon.Warning,
            title,
            f"Could not verify {runtime_cache.CLEANUP_SCRIPT} in the application data folder. "
            "Check folder permissions and move any existing file with that name aside, "
            "then try again.",
        )
        return
    _show_message(
        parent,
        QMessageBox.Icon.Information,
        title,
        "Copy this command, close all copies of Runner, then run it in PowerShell "
        "to preview the cached builds, updates and logs to remove.\n\n"
        f'& "$env:LOCALAPPDATA\\RasParallelRunner\\{script.name}"\n\n'
        "Add -Apply to remove them. Add -IncludeSettings to also clear preferences "
        "and recent project paths. Projects, results and scratch are kept.\n\n"
        "Then delete the downloaded EXE, any shortcuts and the cleanup script.",
    )


def _show_about(parent: QWidget) -> None:
    application_dir = _application_dir()
    try:
        runtime = runtime_cache.current_runtime() or application_dir
        runtime_text = f"Current runtime folder:\n{runtime}"
    except OSError as exc:
        runtime_text = (
            f"Current runtime folder:\n{application_dir}\n\n"
            f"Could not identify the managed cache build: {exc}"
        )
    if getattr(sys, "frozen", False):
        notices = "Find LICENSE and THIRD_PARTY_NOTICES.txt in this runtime folder."
    else:
        notices = (
            "Find LICENSE at the repository root. The Windows build generates "
            "build/THIRD_PARTY_NOTICES.txt."
        )
    _show_message(
        parent,
        QMessageBox.Icon.Information,
        "About RAS Parallel Runner",
        f"RAS Parallel Runner {__version__}\n\n{runtime_text}\n\n{notices}",
    )


def _show_cached_versions(parent: QWidget) -> None:
    dialog = CachedVersionsDialog(parent)
    dialog.exec()
    dialog.deleteLater()


class CachedVersionsDialog(QDialog):
    """Display the runtime cache and delegate removal to the runtime cache API."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("Manage cached versions")
        self.resize(480, 300)
        self._current: Path | None = None

        layout = QVBoxLayout(self)
        description = QLabel("The current build and builds in use are kept.", self)
        description.setWordWrap(True)
        layout.addWidget(description)

        self._builds = QListWidget(self)
        self._builds.setAccessibleName("Cached builds")
        layout.addWidget(self._builds)

        self._status = QLabel(self)
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)
        layout.addWidget(self._status)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        buttons.rejected.connect(self.reject)
        self._remove_button = buttons.addButton(
            "Remove unused builds", QDialogButtonBox.ButtonRole.ActionRole
        )
        self._remove_button.setAutoDefault(False)
        self._remove_button.setEnabled(False)
        self._remove_button.clicked.connect(self._remove_unused)
        buttons.button(QDialogButtonBox.StandardButton.Close).setDefault(True)
        layout.addWidget(buttons)

        try:
            self._current = runtime_cache.current_runtime()
            if self._current is None:
                self._status.setText(
                    "Cache management is available when started from the launcher."
                )
            elif not self._refresh_versions():
                self._status.setText("There are no cached builds.")
        except OSError as exc:
            self._status.setText(f"Could not read cached versions: {exc}")

    def _refresh_versions(self) -> int:
        self._builds.clear()
        self._remove_button.setEnabled(False)
        versions = runtime_cache.cached_versions()
        for path in versions:
            text = f"{path.name} (current)" if path == self._current else path.name
            self._builds.addItem(text)
        self._remove_button.setEnabled(any(path != self._current for path in versions))
        return len(versions)

    def _remove_unused(self) -> None:
        try:
            removed = runtime_cache.remove_unused_versions()
        except OSError as exc:
            message = f"Could not finish removing unused builds: {exc}"
        else:
            message = f"Builds removed: {removed}."
        try:
            retained = self._refresh_versions()
        except OSError as exc:
            self._status.setText(f"{message}\nCould not refresh cached versions: {exc}")
        else:
            self._status.setText(f"{message}\nBuilds retained: {retained}.")
