"""Regression tests for bounded temporary-file publication and cleanup."""

from __future__ import annotations

import errno
import os
import shutil
import stat
import uuid
from pathlib import Path

import pytest

from ras_parallel_runner.engine import _workspace_fs
from ras_parallel_runner.engine._workspace_fs import (
    _replace_temp_file,
    _unlink_temp_file,
    atomic_copy_file,
)
from ras_parallel_runner.engine.external_inputs import ExternalInputs
from ras_parallel_runner.engine.manifest import _atomic_write_text, export_csv
from ras_parallel_runner.engine.workspace import WorkspaceConsolidationError, WorkspaceManager
from ras_parallel_runner.models.config import OutputMode
from ras_parallel_runner.models.plan import PlanDescriptor

from .fs_helpers import create_directory_link
from .test_workspace import _build_sample_project, _make_config


def _win_error(path: Path, code: int = 32) -> PermissionError:
    exc = PermissionError(errno.EACCES, f"simulated WinError {code}", str(path))
    exc.winerror = code
    return exc


@pytest.fixture
def delays(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(_workspace_fs.time, "sleep", sleeps.append)
    return sleeps


@pytest.mark.parametrize(
    ("code", "retries", "default_retries", "duration", "waits"),
    [
        (32, None, 1, 0, 0),
        (33, None, 1, 1.2, 7),
        (32, None, 1, None, 18),
        (32, 3, 1, None, 2),
        (5, None, 1, None, 0),
        (5, None, 3, None, 2),
    ],
)
def test_replace_retry_policy(
    tmp_path, monkeypatch, delays, code, retries, default_retries, duration, waits
):
    staged, target = tmp_path / "staged.tmp", tmp_path / "result"
    staged.write_bytes(b"new")
    replace = os.replace
    error = _win_error(staged, code)

    def replace_when_unlocked(src, dst):
        if duration is None or sum(delays) < duration:
            raise error
        replace(src, dst)

    monkeypatch.setattr(os, "replace", replace_when_unlocked)
    if duration is None:
        with pytest.raises(PermissionError) as failure:
            _replace_temp_file(staged, target, retries=retries, default_retries=default_retries)
        assert failure.value is error
    else:
        _replace_temp_file(staged, target)
        assert target.read_bytes() == b"new"
    assert delays == pytest.approx([0.05 * step for step in range(1, waits + 1)])


@pytest.mark.parametrize("publisher", ["copy", "json", "csv", "external"])
def test_publication_waits_out_sharing_lock(tmp_path, monkeypatch, delays, publisher):
    replace = os.replace

    def replace_when_unlocked(src, dst):
        if sum(delays) < 1.2:
            raise _win_error(Path(src))
        replace(src, dst)

    monkeypatch.setattr(os, "replace", replace_when_unlocked)
    if publisher == "copy":
        src, target = tmp_path / "source", tmp_path / "target"
        src.write_bytes(b"new")
        atomic_copy_file(src, target)
        assert target.read_bytes() == b"new"
    elif publisher == "external":
        inputs, dest = _external_copy(tmp_path, "Demo.u01")
        inputs.seed(dest)
        assert inputs.folder_name.encode() in (dest / "Demo.u01").read_bytes()
        assert {path.name for path in dest.iterdir()} == {"Demo.u01", inputs.folder_name}
    else:
        manifest = tmp_path / "manifest.json"
        payload = '{"plans": []}\n'
        if publisher == "json":
            _atomic_write_text(manifest, payload)
            assert manifest.read_text(encoding="utf-8") == payload
        else:
            manifest.write_text(payload, encoding="utf-8")
            csv = tmp_path / "summary.csv"
            export_csv(manifest, csv)
            assert csv.read_text(encoding="utf-8")
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("persistent", [False, True], ids=["transient", "persistent"])
def test_manifest_replacement_access_denied(tmp_path, monkeypatch, delays, persistent):
    target = tmp_path / "run_manifest.json"
    previous = '{"plans": []}\n'
    updated = '{"plans": [{"state": "completed"}]}\n'
    target.write_text(previous, encoding="utf-8")
    replace = os.replace

    def replace_when_available(src, dst):
        assert target.read_text(encoding="utf-8") == previous
        if persistent or not delays:
            raise _win_error(target, 5)
        replace(src, dst)

    monkeypatch.setattr(os, "replace", replace_when_available)
    if persistent:
        with pytest.raises(PermissionError):
            _atomic_write_text(target, updated)
        assert target.read_text(encoding="utf-8") == previous
    else:
        _atomic_write_text(target, updated)
        assert target.read_text(encoding="utf-8") == updated
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("locked", [False, True], ids=["read-only", "locked"])
def test_failed_copy_cleans_owned_temp_or_warns(tmp_path, monkeypatch, delays, caplog, locked):
    src, target = tmp_path / "source", tmp_path / "target"
    src.write_bytes(b"new")
    target.write_bytes(b"old")
    error = _win_error(target, 5)
    os.chmod(src, stat.S_IREAD)

    def deny_replace(staged, dst):
        raise error

    def locked_unlink(path):
        raise _win_error(Path(path), 33)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", deny_replace)
            if locked:
                patch.setattr(os, "unlink", locked_unlink)
            with pytest.raises(PermissionError) as failure:
                atomic_copy_file(src, target, retries=1)
        assert failure.value is error
        assert target.read_bytes() == b"old"
        if locked:
            (staged,) = tmp_path.glob("*.tmp")
            assert str(staged) in caplog.text
            assert sum(delays) == pytest.approx(8.55)
            os.chmod(staged, stat.S_IWRITE | stat.S_IREAD)
        else:
            assert not list(tmp_path.glob("*.tmp"))
    finally:
        os.chmod(src, stat.S_IWRITE | stat.S_IREAD)


@pytest.mark.parametrize("link", [False, True], ids=["directory", "junction-or-symlink"])
def test_temp_cleanup_refuses_nonfiles(tmp_path, monkeypatch, link):
    directory = tmp_path / "directory"
    directory.mkdir()
    target = directory
    if link:
        target = tmp_path / "link"
        create_directory_link(directory, target)

    def unexpected_change(*args, **kwargs):
        pytest.fail("Cleanup tried to modify a non-file temporary path")

    with monkeypatch.context() as patch:
        patch.setattr(os, "chmod", unexpected_change)
        patch.setattr(os, "unlink", unexpected_change)
        assert not _unlink_temp_file(target)
    assert target.exists()


@pytest.fixture
def collide(monkeypatch):
    fixed = uuid.UUID("11111111-1111-1111-1111-111111111111")

    def create_collision(target):
        monkeypatch.setattr(uuid, "uuid4", lambda: fixed)
        staged = target.with_name(f".{target.name}.rasrunner.{fixed.hex[:8]}.tmp")
        staged.write_bytes(b"unowned")
        return staged

    return create_collision


def test_copy_temp_collision_preserves_existing_file(tmp_path, collide):
    src, target = tmp_path / "source", tmp_path / "target"
    src.write_bytes(b"new")
    target.write_bytes(b"old")
    collision = collide(target)

    with pytest.raises(FileExistsError):
        atomic_copy_file(src, target)

    assert collision.read_bytes() == b"unowned"
    assert target.read_bytes() == b"old"


def test_in_place_temp_collision_preserves_existing_file(tmp_path, collide):
    project = _build_sample_project(tmp_path / "src")
    manager = WorkspaceManager(
        _make_config(
            project, tmp_path / "scratch", output_mode=OutputMode.IN_PLACE, in_place_confirmed=True
        )
    )
    target = project.parent / "Coastal.p01.hdf"
    collision = collide(target)

    with pytest.raises(FileExistsError):
        manager._publish_in_place(project, target)

    assert collision.read_bytes() == b"unowned"
    assert target.read_bytes() == b"STALE-P01-HDF"


def test_in_place_recovers_after_edit_during_lock(tmp_path, monkeypatch, delays):
    project = _build_sample_project(tmp_path / "src")
    manager = WorkspaceManager(
        _make_config(
            project, tmp_path / "scratch", output_mode=OutputMode.IN_PLACE, in_place_confirmed=True
        )
    )
    manager.prepare()
    try:
        plan = PlanDescriptor("01")
        target = project.parent / "Coastal.p01.hdf"
        (manager.stage(1, plan).parent / target.name).write_bytes(b"new result")
        replace = os.replace

        def lock_then_edit(src, dst):
            if Path(dst) == target and not delays:
                project.write_bytes(b"edited during lock")
                raise _win_error(target)
            replace(src, dst)

        monkeypatch.setattr(os, "replace", lock_then_edit)

        with pytest.raises(WorkspaceConsolidationError, match="Recovery folder"):
            manager.consolidate(1, plan)

        assert target.read_bytes() == b"STALE-P01-HDF"
        assert delays
        assert not list(project.parent.glob(".*.rasrunner.*.tmp"))
        (recovered,) = (manager.run_dir / "_pending_copyback").glob(f"*/{target.name}")
        assert recovered.read_bytes() == b"new result"
    finally:
        manager.cleanup(1)
        manager.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing")
def test_late_hdf_lock_blocks_whole_plan_before_first_publication(tmp_path, delays):
    project = _build_sample_project(tmp_path / "src")
    manager = WorkspaceManager(
        _make_config(
            project, tmp_path / "scratch", output_mode=OutputMode.IN_PLACE, in_place_confirmed=True
        )
    )
    manager.prepare()
    try:
        plan = PlanDescriptor("01")
        staged = manager.stage(1, plan)
        staged.with_suffix(".bco01").write_bytes(b"new auxiliary")
        staged.with_suffix(".p01.hdf").write_bytes(b"new result")
        target = project.with_suffix(".p01.hdf")
        with target.open("rb"):  # Windows CRT shares read/write but denies delete.
            with pytest.raises(WorkspaceConsolidationError, match="Recovery folder") as failure:
                manager.consolidate(1, plan)
        assert target.name in str(failure.value)
        assert delays
        assert project.with_suffix(".bco01").read_bytes() == b"stale bco"
        assert target.read_bytes() == b"STALE-P01-HDF"
        (saved,) = (manager.run_dir / "_pending_copyback").iterdir()
        assert (saved / "Coastal.bco01").read_bytes() == b"new auxiliary"
        assert (saved / target.name).read_bytes() == b"new result"
    finally:
        manager.cleanup(1)
        manager.close()


_EXTERNAL_REFERENCE = b"DSS File=../Data/flow.dss\n"


def _external_copy(tmp_path, *names):
    data = tmp_path / "Data" / "flow.dss"
    data.parent.mkdir()
    data.write_bytes(b"DSS-DATA")
    root = tmp_path / "Model"
    root.mkdir()
    inputs = ExternalInputs(root)
    for name in names:
        (root / name).write_bytes(_EXTERNAL_REFERENCE)
        assert inputs.accept(root / name, "DSS File", "../Data/flow.dss")
    return inputs, shutil.copytree(root, tmp_path / "Copy")


def test_external_import_survives_transient_rename_access_denied(tmp_path, monkeypatch, delays):
    inputs, dest = _external_copy(tmp_path, "Demo.u01")
    target = dest / "Demo.u01"
    replace = os.replace

    def transient_denial(src, dst):
        if dst == target and not delays:
            raise _win_error(target, 5)
        replace(src, dst)

    monkeypatch.setattr(os, "replace", transient_denial)
    inputs.seed(dest)
    assert delays and inputs.folder_name.encode() in target.read_bytes()


def test_external_rollback_keeps_assets_if_target_changes_after_lock(tmp_path, monkeypatch, delays):
    inputs, dest = _external_copy(tmp_path, "Demo.u01", "Demo.u02")
    first, second = dest / "Demo.u01", dest / "Demo.u02"
    replace = os.replace

    def fail_publish_and_lock_rollback(src, dst):
        if dst == second:
            raise _win_error(second, 5)
        # Inject the edit on the first rollback attempt, independent of how
        # many times publishing the second file was retried.
        if dst == first and inputs.folder_name.encode() in first.read_bytes():
            first.write_bytes(b"edited during rollback")
            raise _win_error(first)
        replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_publish_and_lock_rollback)
    with pytest.raises(ValueError, match="Working-copy file changed"):
        inputs.seed(dest)
    assert first.read_bytes() == b"edited during rollback"
    assert (dest / inputs.folder_name).is_dir()
    assert {path.name for path in dest.iterdir()} == {"Demo.u01", "Demo.u02", inputs.folder_name}
