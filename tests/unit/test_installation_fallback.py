"""Regression tests for installation preference persistence and metadata detection fallback."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from PySide6.QtCore import QStandardPaths

from ras_parallel_runner.ui.main_window import MainWindow
from ras_parallel_runner.ui.preferences import save_preferences
from ras_parallel_runner.ui.resource_panel import ResourcePanel

from .test_project_version_choice import _FakeServices, _make_installations, _wait_until


def _redirect_app_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    config_dir = tmp_path / "config" / "RasParallelRunner"

    def _writable_location(location: QStandardPaths.StandardLocation) -> str:
        assert location == QStandardPaths.StandardLocation.AppConfigLocation
        return str(config_dir)

    monkeypatch.setattr(QStandardPaths, "writableLocation", _writable_location)
    return config_dir / "preferences.json"


def _write_project(tmp_path: Path, stem: str, program_version: str) -> Path:
    prj = tmp_path / f"{stem}.prj"
    prj.write_text(f"Proj Title={stem}\nCurrent Plan=p01\nPlan File=p01\n", encoding="utf-8")
    (tmp_path / f"{stem}.p01").write_text(
        f"Program Version={program_version}\n", encoding="utf-8"
    )
    return prj


@pytest.mark.gui
def test_explicit_preference_survives_auto_match_and_close(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installs = _make_installations(tmp_path)
    prefs_path = _redirect_app_config(monkeypatch, tmp_path)

    panel = ResourcePanel()
    save_preferences(panel, installs["6.6"].exe)
    panel.close()

    services = _FakeServices([installs["7.0"], installs["6.6"], installs["6.4.1"]])
    monkeypatch.setattr("ras_parallel_runner.ui.main_window.EngineServices", lambda: services)
    win = MainWindow()
    try:
        assert win.selected_installation() == installs["6.6"]

        prj_a = _write_project(tmp_path, "proj_70_a", "7.00")
        win.load_project_async(prj_a)
        _wait_until(qapp, lambda: win._loaded_prj_path == prj_a and not win._is_loading)
        assert win.selected_installation() == installs["7.0"]

        # Loading another project exercises _on_project_loaded preference persistence too.
        prj_b = _write_project(tmp_path, "proj_70_b", "7.00")
        win.load_project_async(prj_b)
        _wait_until(qapp, lambda: win._loaded_prj_path == prj_b and not win._is_loading)
        assert win.selected_installation() == installs["7.0"]
        saved_mid = json.loads(prefs_path.read_text(encoding="utf-8"))
        assert saved_mid["preferred_ras_exe"] == str(installs["6.6"].exe.absolute())
    finally:
        win.close()

    saved_after = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert saved_after["preferred_ras_exe"] == str(installs["6.6"].exe.absolute())


@pytest.mark.gui
def test_no_explicit_preference_saves_none_after_auto_match(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installs = _make_installations(tmp_path)
    prefs_path = _redirect_app_config(monkeypatch, tmp_path)

    services = _FakeServices([installs["7.0"], installs["6.6"]])
    monkeypatch.setattr("ras_parallel_runner.ui.main_window.EngineServices", lambda: services)
    win = MainWindow()
    try:
        prj_a = _write_project(tmp_path, "auto_70", "7.00")
        win.load_project_async(prj_a)
        _wait_until(qapp, lambda: win._loaded_prj_path == prj_a and not win._is_loading)
        assert win.selected_installation() == installs["7.0"]

        prj_b = _write_project(tmp_path, "auto_66", "6.60")
        win.load_project_async(prj_b)
        _wait_until(qapp, lambda: win._loaded_prj_path == prj_b and not win._is_loading)
        assert win.selected_installation() == installs["6.6"]
        saved_mid = json.loads(prefs_path.read_text(encoding="utf-8"))
        assert saved_mid["preferred_ras_exe"] is None
    finally:
        win.close()

    saved_after = json.loads(prefs_path.read_text(encoding="utf-8"))
    assert saved_after["preferred_ras_exe"] is None


@pytest.mark.gui
def test_metadata_detection_error_falls_back_to_preferred_and_clears_loading(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    installs = _make_installations(tmp_path)
    services = _FakeServices([installs["7.0"], installs["6.6"]])
    win = MainWindow(services=services)
    try:
        assert win.add_custom_installation(installs["6.6"].exe)
        assert win.selected_installation() == installs["6.6"]

        def _boom(*_args, **_kwargs):
            raise ValueError("malformed metadata")

        monkeypatch.setattr(
            "ras_parallel_runner.ui.main_window.choose_installation_for_project",
            _boom,
        )

        prj = _write_project(tmp_path, "bad_meta", "7.00")
        with caplog.at_level(logging.WARNING, logger="ras_parallel_runner.ui.main_window"):
            win.load_project_async(prj)
            _wait_until(qapp, lambda: win._loaded_prj_path == prj and not win._is_loading)

        assert not win._is_loading
        assert services.load_calls[-1] == (prj, installs["6.6"].exe)
        assert win.selected_installation() == installs["6.6"]
        assert "malformed metadata" in win.shell.engine_btn.toolTip()
        assert "using preferred HEC-RAS 6.6" in win.shell.engine_btn.toolTip()
        assert "malformed metadata" in win.statusBar().currentMessage()
        assert any("malformed metadata" in rec.message for rec in caplog.records)
    finally:
        win.close()
