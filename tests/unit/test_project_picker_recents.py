"""Recent-project shortcuts in ProjectDialog synced with WelcomePage and QSettings."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QSettings, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog

from ras_parallel_runner.ui import welcome as welcome_mod
from ras_parallel_runner.ui.main_window import MainWindow
from ras_parallel_runner.ui.workflow_layout import ElidingLabel

pytestmark = pytest.mark.gui


def _make_prj(tmp_path: Path, folder: str, name: str = "Study.prj") -> Path:
    directory = tmp_path / folder
    directory.mkdir(parents=True, exist_ok=True)
    prj = directory / name
    prj.write_text("Proj Title=Test\n", encoding="utf-8")
    return prj


def test_project_dialog_recents_display_tooltips_one_click_open_and_sync_clear(
    qapp, tmp_path: Path, monkeypatch
) -> None:
    prj_a = _make_prj(tmp_path, "watershed_a", "Model.prj")
    prj_b = _make_prj(tmp_path, "watershed_b", "Model.prj")

    win = MainWindow()
    try:
        assert not win.project_dialog._recent_section.isVisible()
        assert win.project_dialog.recent_project_rows() == []

        win.welcome_page.remember_project(prj_a)
        win.welcome_page.remember_project(prj_b)
        qapp.processEvents()

        rows = win.project_dialog.recent_project_rows()
        assert [row.project_path for row in rows] == [prj_b, prj_a]
        # Full-path tooltips differentiate duplicate filenames and labels elide cleanly
        assert rows[0].toolTip() == str(prj_b)
        assert rows[1].toolTip() == str(prj_a)
        assert len(rows[0].findChildren(ElidingLabel)) == 2

        loaded: list[Path] = []
        monkeypatch.setattr(win, "load_project_async", lambda p: loaded.append(Path(p)))

        def _click_second_recent() -> None:
            assert win.project_dialog._recent_section.isVisible()
            win.project_dialog.recent_project_rows()[1].click()

        QTimer.singleShot(0, _click_second_recent)
        win._open_project_dialog()
        qapp.processEvents()

        assert loaded == [prj_a]
        assert win.project_edit.text() == str(prj_a)

        # Clear list inside ProjectDialog syncs immediately with WelcomePage
        def _clear_and_close() -> None:
            try:
                win.project_dialog.clear_recents_btn.click()
                assert not win.project_dialog._recent_section.isVisible()
                assert win.welcome_page.recent_projects() == []
            finally:
                win.project_dialog.reject()

        QTimer.singleShot(0, _clear_and_close)
        win._open_project_dialog()
        qapp.processEvents()

        assert win.project_dialog.recent_project_rows() == []
        assert win.welcome_page.recent_projects() == []
    finally:
        win.project_dialog.close()
        win.close()


def test_project_dialog_stale_recent_and_reject_guard(qapp, tmp_path: Path) -> None:
    missing_prj = tmp_path / "gone" / "Missing.prj"
    win = MainWindow()
    try:
        win.welcome_page.remember_project(missing_prj)
        qapp.processEvents()

        # Clicking a stale recent path uses the normal async load error path
        def _click_missing() -> None:
            win.project_dialog.recent_project_rows()[0].click()

        QTimer.singleShot(0, _click_missing)
        win._open_project_dialog()
        qapp.processEvents()

        assert win._current_warnings_is_error is True
        assert any("does not exist" in msg for msg in win._current_warnings)

        # Rejecting after editing restores prior path, dirty flag, and warnings
        prev_text = win.project_edit.text()
        prev_warnings = list(win._current_warnings)

        def _edit_and_reject() -> None:
            try:
                win.project_edit.selectAll()
                QTest.keyClicks(win.project_edit, "UnsavedEdit.prj")
            finally:
                win.project_dialog.reject()

        QTimer.singleShot(0, _edit_and_reject)
        win._open_project_dialog()
        qapp.processEvents()

        assert win.project_edit.text() == prev_text
        assert win._current_warnings == prev_warnings
    finally:
        win.project_dialog.close()
        win.close()


def test_browse_starts_at_most_recent_local_parent_skipping_unc(
    qapp, tmp_path: Path, monkeypatch
) -> None:
    local_prj = _make_prj(tmp_path, "local_basin", "Basin.prj")
    unc_prj = Path(r"\\fileserver\share\remote_basin\Remote.prj")

    win = MainWindow()
    try:
        # Simulate persisted recents with a UNC path at the top (no network probe)
        win.welcome_page._recent_projects = [unc_prj, local_prj]

        orig_is_file = Path.is_file
        orig_exists = Path.exists

        def _no_unc_is_file(self: Path) -> bool:
            assert not str(self).startswith("\\\\"), f"Unexpected UNC probe: {self}"
            return orig_is_file(self)

        def _no_unc_exists(self: Path) -> bool:
            assert not str(self).startswith("\\\\"), f"Unexpected UNC probe: {self}"
            return orig_exists(self)

        monkeypatch.setattr(Path, "is_file", _no_unc_is_file)
        monkeypatch.setattr(Path, "exists", _no_unc_exists)

        captured_dirs: list[str] = []

        def _fake_open_file(parent, caption, directory, file_filter):
            captured_dirs.append(directory)
            return "", ""

        monkeypatch.setattr(QFileDialog, "getOpenFileName", _fake_open_file)
        win._browse_project()
        win._browse_project_in_dialog()

        assert captured_dirs == [str(local_prj.parent), str(local_prj.parent)]
    finally:
        win.project_dialog.close()
        win.close()


def test_recent_projects_persist_and_reopen_without_startup_fs_probes(
    qapp, tmp_path: Path, monkeypatch
) -> None:
    ini_path = tmp_path / "settings.ini"
    prj = _make_prj(tmp_path, "cedar", "CedarCreek.prj")

    def _temp_settings(_org: str, _app: str) -> QSettings:
        return QSettings(str(ini_path), QSettings.Format.IniFormat)

    monkeypatch.setattr(welcome_mod, "QSettings", _temp_settings)
    monkeypatch.setattr(welcome_mod, "_is_test_runtime", lambda: False)
    monkeypatch.setattr(welcome_mod, "_is_temp_path_lexical", lambda _p: False)

    first = MainWindow()
    try:
        first.welcome_page.remember_project(prj)
    finally:
        first.project_dialog.close()
        first.close()

    # Re-opening in a fresh MainWindow must restore recents without probing project path on disk
    probed: list[Path] = []
    orig_is_file = Path.is_file
    orig_exists = Path.exists

    def _guarded_is_file(self: Path) -> bool:
        if self == prj:
            probed.append(self)
        return orig_is_file(self)

    def _guarded_exists(self: Path) -> bool:
        if self == prj:
            probed.append(self)
        return orig_exists(self)

    monkeypatch.setattr(Path, "is_file", _guarded_is_file)
    monkeypatch.setattr(Path, "exists", _guarded_exists)

    second = MainWindow()
    try:
        assert probed == []
        assert second.welcome_page.recent_projects() == [prj]
        assert [r.project_path for r in second.project_dialog.recent_project_rows()] == [prj]

        # Clearing removes persisted QSettings entry so a third window starts empty
        second.project_dialog.clear_recents_btn.click()
        assert second.welcome_page.recent_projects() == []
    finally:
        second.project_dialog.close()
        second.close()

    third = MainWindow()
    try:
        assert third.welcome_page.recent_projects() == []
        assert third.project_dialog.recent_project_rows() == []
    finally:
        third.project_dialog.close()
        third.close()
