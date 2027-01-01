"""Desktop preferences round-trip, validation, and atomic replacement."""

from __future__ import annotations

import json

import pytest
from PySide6.QtCore import QSaveFile, QStandardPaths

from ras_parallel_runner.models import AffinityMode, OutputMode
from ras_parallel_runner.ui.formatting import default_wsel_threshold
from ras_parallel_runner.ui.preferences import (
    restore_preferences,
    restore_unit_threshold,
    save_preferences,
)
from ras_parallel_runner.ui.resource_panel import ResourcePanel

pytestmark = pytest.mark.gui


def test_restore_run_defaults_without_project_options(qapp, tmp_path, monkeypatch) -> None:
    config_dir = tmp_path / "config" / "RasParallelRunner"

    def writable_location(location):
        assert location == QStandardPaths.StandardLocation.AppConfigLocation
        return str(config_dir)

    monkeypatch.setattr(QStandardPaths, "writableLocation", writable_location)
    ras_exe = tmp_path / "RAS.EXE"
    ras_exe.touch()
    scratch = tmp_path / "new scratch folder"
    panel = ResourcePanel()
    panel.workers_spin.setValue(5)
    panel.cores_spin.setValue(3)
    panel.ram_spin.setValue(4.5)
    panel.scratch_edit.setText(str(scratch))
    panel.keep_failed_check.setChecked(False)
    panel.smart_skip_check.setChecked(False)
    panel.dedup_check.setChecked(False)
    panel.advanced_settings.affinity_mode = AffinityMode.HECRAS_DEFAULT
    panel.advanced_settings.max_runtime_minutes = 105
    panel.advanced_settings.max_vol_error_pct_warn = 2.5
    panel.advanced_settings.compute_sha256 = True
    panel.set_project_context(tmp_path / "project.prj", is_metric=False)
    panel.output_mode_combo.setCurrentIndex(1)
    panel.dest_edit.setText(str(tmp_path / "output"))
    panel.remote_edit.setText(str(tmp_path / "remote.json"))
    panel.force_geompre_check.setChecked(True)
    panel.clear_geompre_check.setChecked(True)
    panel.external_check.setChecked(True)

    save_preferences(panel, ras_exe)

    path = config_dir / "preferences.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert set(saved) == {
        "affinity_mode",
        "compute_sha256",
        "dedup_check",
        "keep_failed",
        "max_runtime_minutes",
        "max_vol_error_pct_warn",
        "max_workers",
        "num_cores",
        "preferred_ras_exe",
        "ram_per_worker_gb",
        "schema_version",
        "scratch_root",
        "smart_skip",
        "wsel_thresholds",
    }
    assert saved["schema_version"] == 1
    original = saved.copy()
    # Disallowed keys are ignored even if another writer adds them.
    saved.update(
        output_mode="in_place",
        in_place_consent=True,
        dest_folder=str(tmp_path / "output"),
        remote_profile=str(tmp_path / "remote.json"),
        force_geompre=True,
        clear_geompre=True,
        import_external_inputs=True,
    )
    path.write_text(json.dumps(saved), encoding="utf-8")

    restored = ResourcePanel()
    assert restore_preferences(restored) == ras_exe
    assert (restored.max_workers, restored.num_cores, restored.ram_per_worker_gb) == (5, 3, 4.5)
    assert restored.scratch_root() == scratch
    assert restored.advanced_settings == panel.advanced_settings
    assert "Vol > 2.5%" in restored.thresholds_label.text()
    assert "Max 105 min" in restored.thresholds_label.text()
    assert not restored.keep_failed_check.isChecked()
    assert not restored.smart_skip_check.isChecked()
    assert not restored.dedup_check.isChecked()
    assert restored.output_mode is OutputMode.WORKING_COPY
    assert restored.dest_folder() is None
    assert not restored.remote_edit.text()
    assert not restored.force_geompre_check.isChecked()
    assert not restored.clear_geompre_check.isChecked()
    assert not restored.external_check.isChecked()

    save_preferences(restored, ras_exe)
    assert json.loads(path.read_text(encoding="utf-8")) == original

    ras_exe.unlink()
    assert restore_preferences(restored) is None


def test_unversioned_preferences_are_adopted_on_save(qapp, tmp_path) -> None:
    path = tmp_path / "preferences.json"
    project = tmp_path / "project.prj"
    ras_exe = tmp_path / "Ras.exe"
    ras_exe.touch()
    legacy = {
        "preferred_ras_exe": str(ras_exe),
        "max_workers": 5,
        "keep_failed": False,
        "wsel_thresholds": {"ft": 0.75, "m": 0.125},
    }
    original = json.dumps(legacy).encode("utf-8")
    path.write_bytes(original)
    panel = ResourcePanel()

    preferred = restore_preferences(panel, path)
    assert preferred == ras_exe
    assert panel.max_workers == 5
    assert not panel.keep_failed_check.isChecked()
    panel.set_project_context(project, is_metric=False)
    restore_unit_threshold(panel, False, path)
    assert panel.advanced_settings.max_wsel_error_warn == 0.75
    assert path.read_bytes() == original

    save_preferences(panel, preferred, path)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["schema_version"] == 1
    assert {key: saved[key] for key in legacy} == legacy


def test_future_preferences_schema_is_ignored_and_never_overwritten(qapp, tmp_path, caplog) -> None:
    path = tmp_path / "preferences.json"
    original = b'{"schema_version": 2, "max_workers": 5, "wsel_thresholds": {"ft": 0.75}}\n'
    path.write_bytes(original)
    panel = ResourcePanel()

    assert restore_preferences(panel, path) is None
    assert panel.max_workers == 2
    restore_unit_threshold(panel, False, path)
    assert not panel.advanced_settings.wsel_customized
    assert panel.advanced_settings.max_wsel_error_warn == default_wsel_threshold(False)

    panel.workers_spin.setValue(7)
    save_preferences(panel, None, path)
    assert path.read_bytes() == original
    assert "Could not save desktop preferences" in caplog.text
    assert "Unsupported desktop preferences schema version" in caplog.text


def test_wsel_customizations_are_saved_and_restored_by_unit(qapp, tmp_path) -> None:
    path = tmp_path / "preferences.json"
    project = tmp_path / "project.prj"
    panel = ResourcePanel()
    panel.set_project_context(project, is_metric=False)
    panel.advanced_settings.max_wsel_error_warn = 0.75
    panel.advanced_settings.wsel_customized = True
    save_preferences(panel, None, path)

    restored = ResourcePanel()
    restore_preferences(restored, path)
    assert not restored.advanced_settings.wsel_customized
    assert restored.advanced_settings.max_wsel_error_warn == default_wsel_threshold(False)
    save_preferences(restored, None, path)  # No project loaded.

    restored.set_project_context(project, is_metric=False)
    changes = []
    restored.thresholds_changed.connect(lambda vol, wsel: changes.append((vol, wsel)))
    restore_unit_threshold(restored, False, path)
    assert restored.advanced_settings.wsel_customized
    assert restored.advanced_settings.max_wsel_error_warn == 0.75
    assert "0.75 ft" in restored.thresholds_label.text()
    assert changes == [(restored.advanced_settings.max_vol_error_pct_warn, 0.75)]

    restored.set_project_context(project, is_metric=True)
    restore_unit_threshold(restored, True, path)
    assert not restored.advanced_settings.wsel_customized
    assert restored.advanced_settings.max_wsel_error_warn == default_wsel_threshold(True)
    assert "0.03 m" in restored.thresholds_label.text()
    restored.advanced_settings.max_wsel_error_warn = 0.125
    restored.advanced_settings.wsel_customized = True
    save_preferences(restored, None, path)
    assert json.loads(path.read_text(encoding="utf-8"))["wsel_thresholds"] == {
        "ft": 0.75,
        "m": 0.125,
    }

    restored.advanced_settings.wsel_customized = False
    save_preferences(restored, None, path)
    restore_unit_threshold(restored, True, path)
    assert restored.advanced_settings.max_wsel_error_warn == default_wsel_threshold(True)
    assert json.loads(path.read_text(encoding="utf-8"))["wsel_thresholds"] == {"ft": 0.75}


@pytest.mark.parametrize("content", [b"{bad json}", b"[]", b"\xff"])
def test_invalid_json_is_ignored(qapp, tmp_path, caplog, content) -> None:
    path = tmp_path / "preferences.json"
    path.write_bytes(content)
    panel = ResourcePanel()

    assert restore_preferences(panel, path) is None
    assert panel.max_workers == 2
    assert "Ignoring invalid desktop preferences" in caplog.text


def test_invalid_fields_are_ignored_independently(qapp, tmp_path) -> None:
    path = tmp_path / "preferences.json"
    wrong_exe = tmp_path / "NotRas.exe"
    wrong_exe.touch()
    path.write_text(
        json.dumps(
            {
                "preferred_ras_exe": str(wrong_exe),
                "max_workers": True,
                "num_cores": 500,
                "ram_per_worker_gb": float("nan"),
                "scratch_root": f"{tmp_path}\0",
                "affinity_mode": {"invalid": True},
                "max_runtime_minutes": 10081,
                "max_vol_error_pct_warn": -1,
                "wsel_thresholds": {"ft": 0.4, "m": True},
                "keep_failed": 0,
                "smart_skip": False,
                "compute_sha256": "true",
                "dedup_check": [],
            }
        ),
        encoding="utf-8",
    )
    panel = ResourcePanel()
    scratch = panel.scratch_root()
    advanced = panel.advanced_settings

    assert restore_preferences(panel, path) is None
    assert (panel.max_workers, panel.num_cores, panel.ram_per_worker_gb) == (2, 2, 3.0)
    assert panel.scratch_root() == scratch
    assert advanced.affinity_mode is AffinityMode.DISABLE_OMP
    assert advanced.max_runtime_minutes == 0
    assert advanced.max_vol_error_pct_warn == 1.0
    assert panel.keep_failed_check.isChecked()
    assert not panel.smart_skip_check.isChecked()
    assert not advanced.compute_sha256
    assert panel.dedup_check.isChecked()
    panel.set_project_context(tmp_path / "metric.prj", is_metric=True)
    restore_unit_threshold(panel, True, path)
    assert not advanced.wsel_customized
    assert advanced.max_wsel_error_warn == default_wsel_threshold(True)


def test_failed_commit_keeps_previous_preferences(qapp, tmp_path, monkeypatch, caplog) -> None:
    path = tmp_path / "preferences.json"
    original = b'{"max_workers": 3}\n'
    path.write_bytes(original)
    panel = ResourcePanel()
    panel.workers_spin.setValue(7)

    def fail_commit(file):
        assert path.read_bytes() == original
        file.cancelWriting()
        return False

    monkeypatch.setattr(QSaveFile, "commit", fail_commit)
    save_preferences(panel, None, path)

    assert path.read_bytes() == original
    assert "Could not save desktop preferences" in caplog.text


@pytest.mark.parametrize("preferred", [True, False])
def test_one_run_smart_skip_override_never_changes_saved_default(qapp, tmp_path, preferred):
    panel = ResourcePanel()
    panel.smart_skip_check.setChecked(preferred)
    panel.disable_smart_skip_once()
    assert not panel.smart_skip_check.isChecked()
    path = tmp_path / "preferences.json"
    save_preferences(panel, None, path)
    assert json.loads(path.read_text("utf-8"))["smart_skip"] is preferred
    panel.restore_smart_skip()
    assert panel.smart_skip_check.isChecked() is preferred
