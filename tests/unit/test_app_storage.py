"""Offscreen GUI tests for the Application menu and cache dialog."""

from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QListWidget, QMessageBox, QPushButton

from ras_parallel_runner import __version__
from ras_parallel_runner.ui import app_storage
from ras_parallel_runner.ui.main_window import MainWindow

from .test_ui_main_window import _FakeEngineServices, _make_hardware

pytestmark = pytest.mark.gui


@pytest.fixture
def window(qapp):
    services = _FakeEngineServices(hardware=_make_hardware(), installations=[])
    win = MainWindow(services=services)
    yield win
    win.close()


@pytest.fixture
def application_actions(window):
    more_actions = window.shell.menu_btn.menu().actions()
    assert [action.text() for action in more_actions[-2:]] == ["Application", "Exit"]
    submenu = more_actions[-2].menu()
    return {action.text(): action for action in submenu.actions() if not action.isSeparator()}


@pytest.fixture
def messages(monkeypatch):
    shown = []

    def record(box):
        shown.append((box.icon(), box.windowTitle(), box.text(), box.textFormat()))
        return int(QMessageBox.StandardButton.Ok)

    monkeypatch.setattr(QMessageBox, "exec", record)
    return shown


@pytest.mark.parametrize("frozen", [False, True], ids=["source", "frozen"])
def test_application_menu_opens_local_folders(application_actions, monkeypatch, tmp_path, frozen):
    data = tmp_path / "Application Data #1"
    logs = data / "logs"
    logs.mkdir(parents=True)
    monkeypatch.setattr(app_storage.runtime_cache, "app_data_dir", lambda: data)
    monkeypatch.setattr(app_storage.logging_config, "default_log_file", lambda: logs / "app.log")
    monkeypatch.setattr(app_storage.sys, "frozen", frozen, raising=False)
    if frozen:
        runtime = data / "cache" / "0.1.3-active"
        guides = runtime / "docs"
        guides.mkdir(parents=True)
        monkeypatch.setattr(app_storage.sys, "executable", str(runtime / "RasParallelRunner.exe"))
    else:
        guides = Path(__file__).resolve().parents[2] / "docs"
    open_url = Mock(return_value=True)
    monkeypatch.setattr(app_storage.QDesktopServices, "openUrl", open_url)

    assert list(application_actions) == [
        "Open application data folder",
        "Open logs folder",
        "Open offline guides",
        "Check for updates…",
        "Check for updates on startup",
        "Manage cached versions…",
        "About RAS Parallel Runner",
    ]
    folder_actions = list(application_actions.values())[:3]
    for action, path in zip(folder_actions, (data, logs, guides), strict=True):
        action.trigger()
        url = open_url.call_args.args[0]
        assert url.isLocalFile()
        assert Path(url.toLocalFile()) == path
    assert open_url.call_count == 3


def test_open_folder_reports_missing_folder_and_desktop_failure(
    application_actions, messages, monkeypatch, tmp_path
):
    app_data = Mock(side_effect=[tmp_path / "missing", tmp_path, OSError("Access denied")])
    open_url = Mock(return_value=False)
    monkeypatch.setattr(app_storage.runtime_cache, "app_data_dir", app_data)
    monkeypatch.setattr(app_storage.QDesktopServices, "openUrl", open_url)

    action = application_actions["Open application data folder"]
    for _ in range(3):
        action.trigger()

    open_url.assert_called_once()
    assert [message[2] for message in messages] == [
        f"Folder is not available:\n{tmp_path / 'missing'}",
        f"The desktop could not open this folder:\n{tmp_path}",
        "Access denied",
    ]
    assert all(message[0] == QMessageBox.Icon.Warning for message in messages)
    assert all(message[3] == Qt.TextFormat.PlainText for message in messages)


def test_uninstall_instructions_only_recommend_verified_script(
    window, messages, monkeypatch, tmp_path
):
    monkeypatch.setattr(app_storage, "managed_launch", lambda: True)
    script = tmp_path / app_storage.runtime_cache.CLEANUP_SCRIPT
    install = Mock(side_effect=[script, None])
    monkeypatch.setattr(app_storage.runtime_cache, "install_cleanup_script", install)
    menu = app_storage.QMenu(window)
    app_storage.add_application_menu(menu, window, window.updates)
    submenu = menu.actions()[0].menu()
    action = next(a for a in submenu.actions() if a.text() == "Uninstall instructions…")
    action.trigger()
    action.trigger()
    info, warning = messages
    command = f'& "$env:LOCALAPPDATA\\RasParallelRunner\\{script.name}"'
    assert info[0] == QMessageBox.Icon.Information
    assert command in info[2] and "-Apply" in info[2] and "-IncludeSettings" in info[2]
    assert warning[0] == QMessageBox.Icon.Warning
    assert command not in warning[2]


@pytest.mark.parametrize("managed", [False, True], ids=["source", "managed"])
def test_about_reports_runtime_version_and_notices(
    application_actions, messages, monkeypatch, tmp_path, managed
):
    runtime = tmp_path / "cache" / "0.1.3-active"
    monkeypatch.setattr(app_storage.sys, "frozen", managed, raising=False)
    monkeypatch.setattr(
        app_storage.runtime_cache, "current_runtime", lambda: runtime if managed else None
    )
    application_actions["About RAS Parallel Runner"].trigger()

    [(icon, title, text, text_format)] = messages
    expected_path = runtime if managed else Path(__file__).resolve().parents[2]
    assert icon == QMessageBox.Icon.Information
    assert title == "About RAS Parallel Runner"
    assert __version__ in text
    assert str(expected_path) in text
    assert "LICENSE" in text
    assert "THIRD_PARTY_NOTICES.txt" in text
    assert text_format == Qt.TextFormat.PlainText


def _remove_button(dialog):
    return next(
        button
        for button in dialog.findChildren(QPushButton)
        if button.text() == "Remove unused builds"
    )


def test_manage_cached_versions_marks_current_and_reports_cleanup(
    application_actions, monkeypatch, tmp_path
):
    newest = tmp_path / "0.1.3-newest"
    current = tmp_path / "0.1.3-current"
    busy = tmp_path / "0.1.2-busy"
    cached = Mock(side_effect=[[newest, current, busy], [current, busy]])
    cleanup = Mock(return_value=1)
    monkeypatch.setattr(app_storage.runtime_cache, "current_runtime", lambda: current)
    monkeypatch.setattr(app_storage.runtime_cache, "cached_versions", cached)
    monkeypatch.setattr(app_storage.runtime_cache, "remove_unused_versions", cleanup)
    displayed = []

    def inspect_dialog(dialog):
        builds = dialog.findChild(QListWidget)
        assert [builds.item(row).text() for row in range(builds.count())] == [
            newest.name,
            f"{current.name} (current)",
            busy.name,
        ]
        cleanup.assert_not_called()
        button = _remove_button(dialog)
        assert not button.isDefault()
        button.click()
        assert [builds.item(row).text() for row in range(builds.count())] == [
            f"{current.name} (current)",
            busy.name,
        ]
        displayed.extend(label.text() for label in dialog.findChildren(QLabel))
        return 0

    monkeypatch.setattr(app_storage.CachedVersionsDialog, "exec", inspect_dialog)
    application_actions["Manage cached versions…"].trigger()
    cleanup.assert_called_once_with()
    assert cached.call_count == 2
    assert "Builds removed: 1.\nBuilds retained: 2." in displayed


def test_source_cache_dialog_disables_removal(window, monkeypatch):
    cached = Mock()
    cleanup = Mock()
    monkeypatch.setattr(app_storage.runtime_cache, "current_runtime", lambda: None)
    monkeypatch.setattr(app_storage.runtime_cache, "cached_versions", cached)
    monkeypatch.setattr(app_storage.runtime_cache, "remove_unused_versions", cleanup)

    dialog = app_storage.CachedVersionsDialog(window)
    button = _remove_button(dialog)
    assert not button.isEnabled()
    button.click()
    assert dialog.findChild(QListWidget).count() == 0
    assert any("started from the launcher" in label.text() for label in dialog.findChildren(QLabel))
    cached.assert_not_called()
    cleanup.assert_not_called()


def test_manage_cached_versions_reports_io_errors(window, monkeypatch, tmp_path):
    current = tmp_path / "0.1.3-current"
    other = tmp_path / "0.1.2-other"
    cached = Mock(side_effect=[[current, other], [current], OSError("Cache is unavailable")])
    cleanup = Mock(side_effect=OSError("Access denied"))
    monkeypatch.setattr(app_storage.runtime_cache, "current_runtime", lambda: current)
    monkeypatch.setattr(app_storage.runtime_cache, "cached_versions", cached)
    monkeypatch.setattr(app_storage.runtime_cache, "remove_unused_versions", cleanup)

    dialog = app_storage.CachedVersionsDialog(window)
    _remove_button(dialog).click()
    assert "Could not finish removing unused builds: Access denied\nBuilds retained: 1." in [
        label.text() for label in dialog.findChildren(QLabel)
    ]
    assert not _remove_button(dialog).isEnabled()

    unavailable = app_storage.CachedVersionsDialog(window)
    assert "Could not read cached versions: Cache is unavailable" in [
        label.text() for label in unavailable.findChildren(QLabel)
    ]
    assert not _remove_button(unavailable).isEnabled()
