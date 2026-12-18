"""Offline update workflow through the real masthead, dialog and restart guard."""

import threading
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QFileDialog

from ras_parallel_runner import updates
from ras_parallel_runner.ui import main_window
from ras_parallel_runner.update_download import UpdateError

from .test_ui_main_window import (
    _FakeEngineServices,
    _make_hardware,
    _TestableMainWindow,
    _wait_until,
)

pytestmark = pytest.mark.gui
_NEW = updates.Release("1.0.0", 1024**2, "e" * 64)


@pytest.fixture
def window(monkeypatch, qapp):
    monkeypatch.setattr(updates, "managed_launch", lambda: True)
    monkeypatch.setattr(updates, "check_for_update", Mock(return_value=_NEW))
    monkeypatch.delenv("RPR_UPDATE_FAILED", raising=False)
    win = _TestableMainWindow(_FakeEngineServices(hardware=_make_hardware(), installations=[]))
    win.updates.auto_action.setChecked(True)
    win.resize(960, 640)
    win.show()
    qapp.processEvents()
    yield win
    win.close()


def test_silent_startup_check_and_explicit_install_restart(window, monkeypatch, qapp):
    dialog = window.updates
    button = window.shell.update_btn
    transfer = Mock()
    monkeypatch.setattr(updates, "stage_update", transfer)
    exit_app = Mock()
    monkeypatch.setattr(main_window, "QCoreApplication", exit_app)
    assert button.isHidden()
    dialog.startup()
    _wait_until(qapp, lambda: button.isVisible())
    qapp.processEvents()
    assert not dialog.isVisible()
    assert button.text() == "Update available"
    assert button.geometry().right() < window.shell.engine_btn.geometry().left()
    transfer.assert_not_called()
    button.click()
    assert dialog.isVisible() and _NEW.version in dialog.title.text()
    assert dialog.choose.isVisible()  # An approved copy can be used before any download.
    dialog.primary.click()
    _wait_until(qapp, lambda: dialog.ready)
    transfer.assert_called_once()
    assert button.text() == "Restart to update"
    dialog.dismiss.click()
    assert not dialog.isVisible()
    assert window.isVisible()
    for field in ("_is_running", "_is_loading"):
        setattr(window, field, True)
        window._update_controls_state()
        assert not button.isEnabled() and not dialog.check_action.isEnabled()
        window._restart_for_update()
        exit_app.exit.assert_not_called()
        setattr(window, field, False)
    window._update_controls_state()
    button.click()
    dialog.primary.click()
    exit_app.exit.assert_called_once_with(75)  # Fixed restart signal for the v0.1.5 launcher.
    assert not window.isVisible()


def test_disable_startup_and_retry_offline_check_without_duplicate_workers(
    window, monkeypatch, qapp
):
    dialog = window.updates
    dialog.auto_action.setChecked(False)
    dialog.startup()
    updates.check_for_update.assert_not_called()
    dialog.auto_action.setChecked(True)
    allow_reply = threading.Event()

    def offline():
        assert threading.current_thread() is not threading.main_thread()
        allow_reply.wait(3)
        raise UpdateError("Offline")

    check = Mock(side_effect=offline)
    monkeypatch.setattr(updates, "check_for_update", check)
    dialog.startup()
    assert not dialog.isVisible() and dialog.checking
    dialog.check_action.trigger()
    assert dialog.isVisible()
    allow_reply.set()
    _wait_until(qapp, lambda: not dialog.checking)
    check.assert_called_once()
    assert "Offline" in dialog.message.text()
    assert dialog.header.isHidden()
    monkeypatch.setattr(updates, "check_for_update", lambda: None)
    dialog.primary.click()
    _wait_until(qapp, lambda: not dialog.checking)
    assert "up to date" in dialog.title.text()
    assert dialog.header.isHidden() and dialog.primary.isHidden()
    dialog.dismiss.click()


def test_cancel_retry_and_approved_file_fallback(window, monkeypatch, qapp, tmp_path):
    dialog = window.updates
    dialog.startup()
    _wait_until(qapp, lambda: not dialog.checking)
    dialog.header.click()

    def transfer(release, progress, cancel, local):
        progress(release.size // 2)
        if cancel.wait(3):
            raise updates.Cancelled
        raise AssertionError("Did not receive cancellation")

    monkeypatch.setattr(updates, "stage_update", transfer)
    dialog.primary.click()
    _wait_until(qapp, lambda: "50%" in dialog.message.text())
    assert not window.close()
    dialog.dismiss.click()
    _wait_until(qapp, lambda: not dialog.installing)
    assert not dialog.ready and dialog.primary.isVisible()
    stage = Mock(side_effect=[UpdateError("Download failed"), None])
    monkeypatch.setattr(updates, "stage_update", stage)
    dialog.primary.click()
    _wait_until(qapp, lambda: dialog.choose.isVisible())
    assert "Download failed" in dialog.message.text()
    approved = tmp_path / "approved.zip"
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(approved), ""))
    dialog.choose.click()
    _wait_until(qapp, lambda: dialog.ready)
    assert stage.call_args.args[-1] == approved
    dialog.dismiss.click()
