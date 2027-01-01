"""Recovery must not modify projects or follow paths from untrusted manifests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings

from ras_parallel_runner.engine import recovery
from ras_parallel_runner.engine.manifest import MANIFEST_FILENAME
from ras_parallel_runner.engine.recovery import copy_recovery, discover_recovery
from ras_parallel_runner.models import BatchConfig, OutputMode
from ras_parallel_runner.ui import recovery as ui
from ras_parallel_runner.ui.recovery import RecoveryDialog

from .fs_helpers import create_directory_link
from .test_ui_main_window import _wait_until
from .test_ui_workflow import _load_project, _setup_window

_STAMP = "20260301_143232_aa9876"


def _manifest(parent: Path, prj: Path) -> Path:
    parent.mkdir(exist_ok=True, parents=True)
    path = parent / MANIFEST_FILENAME
    states = ["completed", "failed", "cancelled", "queued", "skipped", "completed_with_warnings"]
    path.write_text(
        json.dumps(
            {
                "project": {"project_prj": str(prj)},
                "plans": [
                    {"plan_number": f"{i:02}", "state": state} for i, state in enumerate(states, 1)
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


def _retained(root):
    run = root / f"Valley_run_{_STAMP}"
    worker = run / "_failed_workers" / "p02_worker_01_20260301_143235_012"
    pending = run / "_pending_copyback" / f"p03_{_STAMP}"
    slot = run / "worker_04_p01_005"
    for path in (worker, pending, slot, run / "_model_seed"):
        path.mkdir(parents=True)
        (path / "valley.hdf").write_bytes(b"1234")
    return run, worker, pending, slot


def test_discovery_bounds_deduplication_and_corrupt_manifests(tmp_path):
    run, worker, pending, slot = _retained(tmp_path)
    project = tmp_path / "original" / "valley.prj"
    manifest = _manifest(run, project)
    unrelated = _manifest(tmp_path / "unrelated", project)
    (tmp_path / MANIFEST_FILENAME).write_text("{")
    scan = discover_recovery([tmp_path, run, manifest])
    assert len(scan.issues) == 1 and "Malformed manifest" in scan.issues[0]
    by_path = {item.path: item for item in scan.items}
    assert set(by_path) == {worker, pending, slot, run / "_model_seed", manifest}
    assert len(scan.items) == 5
    assert by_path[pending].kind == "Pending copy-back"
    assert by_path[worker].plans == ("02",)
    assert by_path[slot].plans == ("01",)
    assert by_path[manifest].project == project
    assert by_path[manifest].plans == ("02", "03", "04")
    assert by_path[manifest].folder == run
    with pytest.raises(ValueError, match="retained folder"):
        copy_recovery(by_path[manifest], tmp_path)
    assert discover_recovery([unrelated.parent]).items[0].path == unrelated
    unrelated.write_text('{"project_prj": "X.prj", "plans": []}')
    assert not discover_recovery([unrelated]).items


def test_copy_out_ignores_junctions_and_preserves_existing_files(tmp_path):
    run, worker, pending, slot = _retained(tmp_path)
    terrain = tmp_path / "terrain"
    terrain.mkdir()
    (terrain / "file.tif").write_bytes(b"keep")
    create_directory_link(terrain, worker / "Terrain")
    create_directory_link(terrain, run / "worker_01_p03_002")
    (worker / "extra").mkdir()
    (worker / "extra" / "model.prj").write_bytes(b"test")
    scan = discover_recovery([run])
    assert scan.issues
    item = next(row for row in scan.items if row.path == worker)
    assert item.size_bytes == 8 and item.skipped_links == 1
    with pytest.raises(ValueError, match="outside"):
        copy_recovery(item, pending)
    with pytest.raises(OSError, match="symlink or junction"):
        copy_recovery(item, worker / "Terrain")
    out, skipped = copy_recovery(item, tmp_path)
    assert skipped == 1
    assert not (out / "Terrain").exists()
    assert (out / "valley.hdf").read_bytes() == (worker / "valley.hdf").read_bytes()
    assert (out / "extra" / "model.prj").read_bytes() == b"test"
    assert (terrain / "file.tif").read_bytes() == b"keep"
    assert (pending / "valley.hdf").read_bytes() == b"1234"
    assert copy_recovery(item, tmp_path)[0] != out


def test_bad_recovery_copy_stays_partial(tmp_path, monkeypatch):
    run, _, pending, _ = _retained(tmp_path)
    item = next(row for row in discover_recovery([run]).items if row.path == pending)
    monkeypatch.setattr(recovery.shutil, "copyfileobj", lambda *a, **kw: a[1].write(b"0000"))
    with pytest.raises(OSError, match="Copy incomplete.*could not be verified"):
        copy_recovery(item, tmp_path)
    assert next(tmp_path.glob("Recovered-*")).suffix == ".partial"
    assert (pending / "valley.hdf").read_bytes() == b"1234"


@pytest.mark.gui
def test_recovery_dialog_with_history_and_wrong_project(qapp, tmp_path, monkeypatch):
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    monkeypatch.setattr(ui, "QSettings", lambda: settings)
    scratch = tmp_path / "scratch"
    prj = tmp_path / "valley.prj"
    dest = tmp_path / "output"
    manifest = _manifest(dest, prj)
    config = BatchConfig(
        prj, tmp_path / "ras.exe", "6.6", ["02"], 1, 1, scratch_root=scratch, dest_folder=dest
    )
    ui.remember_run(config)
    ui.remember_run(config)
    assert ui.recent_locations() == [scratch, manifest]
    dialog = RecoveryDialog(None, [], tmp_path / "wrong.prj", use_history=True)
    dialog.show()
    try:
        _wait_until(qapp, dialog.refresh_btn.isEnabled)
        assert dialog.table.rowCount() == 1
        assert not dialog.resume_btn.isEnabled()
        assert not dialog.copy_btn.isEnabled()
        assert "Load this project" in dialog.details.toPlainText()
        dialog.forget_btn.click()
        _wait_until(qapp, dialog.refresh_btn.isEnabled)
        assert dialog.table.rowCount() == 0
        assert not ui.recent_locations()
        assert manifest.is_file()
    finally:
        dialog.reject()


@pytest.mark.gui
def test_recovery_manager_routes_valid_manifest_through_retry_setup(qapp, tmp_path, monkeypatch):
    win, services, prj, scratch = _setup_window(qapp, tmp_path, "Recover")
    run, _, _, _ = _retained(scratch)
    manifest = _manifest(run, prj)
    services.retry_plan_ids = ["02", "03", "04"]

    def choose(dialog):
        dialog.show()
        _wait_until(qapp, dialog.refresh_btn.isEnabled)
        assert dialog.table.rowCount() == 5
        assert dialog.resume_btn.isEnabled()
        dialog.resume_btn.click()
        return dialog.result()

    monkeypatch.setattr(RecoveryDialog, "exec", choose)
    try:
        assert win.act_recovery.isEnabled()
        _load_project(qapp, win, prj)
        win.act_recovery.trigger()
        assert services.retry_calls == [(manifest, prj)]
        assert win._stage == "setup"
        assert win.plan_model.selected_plan_numbers() == ["02", "03", "04"]
        assert win.resource_panel.output_mode is OutputMode.WORKING_COPY
        assert not win.resource_panel.smart_skip_check.isChecked()
        assert not services.created_schedulers
        win.back_btn.click()
        assert win.resource_panel.smart_skip_check.isChecked()
    finally:
        win.close()
