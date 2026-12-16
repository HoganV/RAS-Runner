"""Unit tests for low-level Windows filesystem safety primitives."""

from __future__ import annotations

import errno
import logging
import os
import stat
import threading
import time
from pathlib import Path

import pytest

from ras_parallel_runner.engine import _workspace_fs
from ras_parallel_runner.engine import workspace as ws_mod
from ras_parallel_runner.engine._workspace_fs import (
    atomic_copy_file,
    detect_cloud_sync_marker,
    file_digest,
    is_filesystem_root,
    is_link_or_junction,
    is_same_or_subpath,
    paths_overlap,
    rmdir_empty_with_retries,
    safe_copy_dir_no_links,
    safe_rmtree,
    volume_key,
)
from ras_parallel_runner.engine.workspace import WorkspaceManager
from ras_parallel_runner.models.plan import PlanDescriptor

from .fs_helpers import create_directory_link
from .test_workspace import _build_sample_project, _make_config


def test_junction_create_detect_and_safe_rmtree_preserves_target(tmp_path: Path) -> None:
    target = tmp_path / "target_terrain"
    target.mkdir()
    sentinel = target / "dem.tif"
    sentinel.write_bytes(b"DEM-DATA-12345")

    worker = tmp_path / "worker_01"
    worker.mkdir()
    (worker / "readonly.txt").write_text("locked", encoding="utf-8")
    os.chmod(worker / "readonly.txt", stat.S_IREAD)

    link_path = worker / "Terrain"
    create_directory_link(target, link_path)
    assert is_link_or_junction(link_path)
    assert (link_path / "dem.tif").read_bytes() == b"DEM-DATA-12345"

    safe_rmtree(worker)

    assert not worker.exists()
    assert target.is_dir()
    assert sentinel.is_file()
    assert sentinel.read_bytes() == b"DEM-DATA-12345"


def test_safe_rmtree_handles_broken_junction(tmp_path: Path) -> None:
    target = tmp_path / "ephemeral_target"
    target.mkdir()
    holder = tmp_path / "holder"
    holder.mkdir()
    link_path = holder / "BrokenLink"
    create_directory_link(target, link_path)

    target.rmdir()
    assert is_link_or_junction(link_path)

    safe_rmtree(holder)
    assert not os.path.lexists(holder)


def test_paths_overlap_and_sibling_prefixes(tmp_path: Path) -> None:
    proj = tmp_path / "Proj"
    proj_sibling = tmp_path / "Proj2"
    proj_child = proj / "sub"
    proj.mkdir()
    proj_sibling.mkdir()
    proj_child.mkdir()

    assert is_same_or_subpath(proj, proj)
    assert is_same_or_subpath(proj_child, proj)
    assert not is_same_or_subpath(proj_sibling, proj)
    assert not paths_overlap(proj, proj_sibling)
    assert paths_overlap(proj, proj_child)
    assert paths_overlap(proj_child, proj)

    # Case-insensitive check on Windows.
    upper_child = Path(str(proj_child).upper())
    assert is_same_or_subpath(upper_child, proj) == (os.name == "nt")


def test_is_filesystem_root_and_volume_key(tmp_path: Path) -> None:
    anchor = Path(tmp_path.anchor)
    assert is_filesystem_root(anchor)
    assert not is_filesystem_root(tmp_path)
    assert volume_key(tmp_path) == volume_key(tmp_path / "nonexistent" / "nested")


def test_detect_cloud_sync_marker() -> None:
    assert detect_cloud_sync_marker(Path(r"C:\Users\alice\OneDrive - Corp\Model")) == "onedrive"
    assert detect_cloud_sync_marker(Path(r"C:\Users\alice\Dropbox\Model")) == "dropbox"
    assert detect_cloud_sync_marker(Path(r"C:\LocalModels\Coastal")) is None


def test_atomic_copy_file_success_and_failure_preserves_existing_dest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "src.hdf"
    dst = tmp_path / "dst.hdf"
    src.write_bytes(b"NEW-HDF-PAYLOAD")
    dst.write_bytes(b"OLD-VALID-HDF")

    # Simulate os.replace failing persistently: existing dst must stay untouched, no .tmp left.
    def _fail_replace(_a: object, _b: object) -> None:
        raise PermissionError("simulated lock")

    monkeypatch.setattr(os, "replace", _fail_replace)
    with pytest.raises(PermissionError):
        atomic_copy_file(src, dst, retries=2, retry_delay=0.001)

    assert dst.read_bytes() == b"OLD-VALID-HDF"
    leftover_tmps = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftover_tmps == []

    monkeypatch.undo()
    written = atomic_copy_file(src, dst)
    assert written == len(b"NEW-HDF-PAYLOAD")
    assert dst.read_bytes() == b"NEW-HDF-PAYLOAD"
    assert file_digest(dst) == file_digest(src)


def test_safe_copy_dir_no_links_refuses_nested_junction(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("do not copy", encoding="utf-8")

    src = tmp_path / "src_dir"
    src.mkdir()
    (src / "ok.txt").write_text("hello", encoding="utf-8")
    create_directory_link(outside, src / "escape")

    with pytest.raises(OSError, match="junction|symlink"):
        safe_copy_dir_no_links(src, tmp_path / "dst_dir")


def test_copy_refuses_linked_destination(tmp_path: Path) -> None:
    src = tmp_path / "source"
    src.mkdir()
    (src / "data").write_bytes(b"new")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data").write_bytes(b"original")
    link = tmp_path / "destination"
    create_directory_link(outside, link)
    with pytest.raises(OSError, match="junction|symlink"):
        safe_copy_dir_no_links(src, link)
    assert (outside / "data").read_bytes() == b"original"


def test_rmdir_empty_with_retries_transient_lock_and_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Transient PermissionError on final os.rmdir clears on a subsequent retry.
    empty_dir = tmp_path / "empty_locked"
    empty_dir.mkdir()
    real_rmdir = os.rmdir
    attempts = 0

    def _flaky_rmdir(target: os.PathLike[str] | str) -> None:
        nonlocal attempts
        if Path(target) == empty_dir:
            attempts += 1
            if attempts < 3:
                raise PermissionError("simulated transient handle lock")
        real_rmdir(target)

    monkeypatch.setattr(os, "rmdir", _flaky_rmdir)
    assert rmdir_empty_with_retries(empty_dir, retries=4, retry_delay=0.001) is True
    assert attempts == 3
    assert not empty_dir.exists()
    monkeypatch.undo()

    # 2. Non-empty directory is NEVER emptied or removed.
    nonempty = tmp_path / "nonempty"
    nonempty.mkdir()
    keep = nonempty / "keep.txt"
    keep.write_text("preserve", encoding="utf-8")
    assert rmdir_empty_with_retries(nonempty, retries=2, retry_delay=0.001) is False
    assert keep.read_text(encoding="utf-8") == "preserve"

    # 3. Junctions are NEVER removed by rmdir_empty_with_retries.
    target = tmp_path / "junc_target"
    target.mkdir()
    (target / "dem.tif").write_bytes(b"DEM")
    link = tmp_path / "junc_link"
    create_directory_link(target, link)
    assert rmdir_empty_with_retries(link, retries=2, retry_delay=0.001) is False
    assert is_link_or_junction(link)
    assert (target / "dem.tif").read_bytes() == b"DEM"
    safe_rmtree(link)

    # 4. Missing path returns True immediately.
    assert rmdir_empty_with_retries(tmp_path / "already_gone", retries=2, retry_delay=0.001) is True


@pytest.mark.skipif(os.name != "nt", reason="Windows mandatory sharing-violation lock test")
def test_safe_rmtree_real_windows_transient_lock_readonly_and_plain_file(tmp_path: Path) -> None:
    worker = tmp_path / "worker"
    ro_sub = worker / "Terrain" / "ro_sub"
    ro_sub.mkdir(parents=True)
    locked = worker / "00_plan.p01.hdf"
    locked.write_bytes(b"HDF5-TEMP")
    ro_file = ro_sub / "dem.tif"
    ro_file.write_bytes(b"DEM-DATA")
    os.chmod(ro_file, stat.S_IREAD)
    os.chmod(ro_sub, stat.S_IREAD)

    top_ro = tmp_path / "top_ro.txt"
    top_ro.write_text("ro", encoding="utf-8")
    os.chmod(top_ro, stat.S_IREAD)
    top_locked = tmp_path / "top_locked.hdf"
    top_locked.write_bytes(b"TOP-HDF")

    safe_rmtree(top_ro, retries=3, retry_delay=0.001)
    for held_path, delete_root in ((locked, worker), (top_locked, top_locked)):
        ready = threading.Event()

        def _hold(p: Path = held_path, ev: threading.Event = ready) -> None:
            with p.open("rb"):
                ev.set()
                time.sleep(0.08)

        holder = threading.Thread(target=_hold, daemon=True)
        holder.start()
        assert ready.wait(timeout=5.0)
        try:
            safe_rmtree(delete_root, retries=5, retry_delay=0.05)
        finally:
            holder.join(timeout=5.0)

    assert not top_ro.exists() and not worker.exists() and not top_locked.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows mandatory sharing-violation lock test")
def test_safe_rmtree_real_permanent_lock_removes_sibling_terrain_and_protects_source(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "source_terrain"
    source_dir.mkdir()
    source_dem = source_dir / "source_dem.tif"
    source_dem.write_bytes(b"SOURCE-DEM")

    worker = tmp_path / "worker_perm"
    terrain = worker / "Terrain"
    terrain.mkdir(parents=True)
    (terrain / "dem.tif").write_bytes(b"COPIED-DEM")
    locked = worker / "00_locked.p01.hdf"
    locked.write_bytes(b"HELD-OPEN")
    linked = worker / "LinkedTerrain"
    create_directory_link(source_dir, linked)

    with locked.open("rb"):
        with pytest.raises(PermissionError) as exc_info:
            safe_rmtree(worker, retries=2, retry_delay=0.005)
        assert getattr(exc_info.value, "winerror", None) == 32
        assert Path(str(exc_info.value.filename)) == locked
        assert not terrain.exists() and not os.path.lexists(linked) and locked.exists()
        assert source_dem.read_bytes() == b"SOURCE-DEM"

    safe_rmtree(worker, retries=2, retry_delay=0.005)
    assert not worker.exists() and source_dem.read_bytes() == b"SOURCE-DEM"


def test_safe_rmtree_nested_tree_bounded_backoff_and_pass0_sibling_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = tmp_path / "worker_deep"
    deep = worker / "d1" / "d2" / "d3" / "d4" / "d5"
    deep.mkdir(parents=True)
    locked = deep / "locked.hdf"
    locked.write_bytes(b"LOCKED")
    (deep / "ok.txt").write_text("ok", encoding="utf-8")
    terrain = worker / "Terrain"
    terrain.mkdir()
    (terrain / "dem.tif").write_bytes(b"DEM")

    real_unlink = os.unlink
    attempts = 0
    sleeps: list[float] = []
    terrain_at_sleep: list[bool] = []

    def _fail_locked(target: os.PathLike[str] | str) -> None:
        nonlocal attempts
        if Path(target) == locked:
            attempts += 1
            raise PermissionError(errno.EACCES, "locked", str(locked))
        real_unlink(target)

    monkeypatch.setattr(os, "unlink", _fail_locked)
    monkeypatch.setattr(
        _workspace_fs.time,
        "sleep",
        lambda d: (sleeps.append(d), terrain_at_sleep.append(terrain.exists())),
    )

    with pytest.raises(PermissionError) as exc_info:
        safe_rmtree(worker, retries=4, retry_delay=0.05)

    assert Path(str(exc_info.value.filename)) == locked
    assert not terrain.exists() and not (deep / "ok.txt").exists()
    assert terrain_at_sleep == [False, False, False]
    assert sleeps == pytest.approx([0.05, 0.10, 0.15])
    assert attempts == 4


@pytest.mark.parametrize("swap_root", [False, True])
def test_safe_rmtree_does_not_follow_or_chmod_junction_swapped_between_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap_root: bool
) -> None:
    source_dir = tmp_path / "source_protected"
    source_dir.mkdir()
    source_dem = source_dir / "dem.tif"
    source_dem.write_bytes(b"SACRED-SOURCE-DEM")
    os.chmod(source_dem, stat.S_IREAD)

    worker = tmp_path / "worker_swap"
    target_dir = worker if swap_root else worker / "Terrain"
    target_dir.mkdir(parents=True)
    locked = target_dir / "temp.hdf"
    locked.write_bytes(b"TEMP")

    real_unlink = os.unlink
    failed_once = False

    def _fail_once(target: os.PathLike[str] | str) -> None:
        nonlocal failed_once
        if Path(target) == locked and not failed_once:
            failed_once = True
            raise PermissionError(errno.EACCES, "busy", str(locked))
        real_unlink(target)

    def _swap(_delay: float) -> None:
        if target_dir.exists() and not is_link_or_junction(target_dir):
            real_unlink(locked)
            os.rmdir(target_dir)
            create_directory_link(source_dir, target_dir)

    monkeypatch.setattr(os, "unlink", _fail_once)
    monkeypatch.setattr(_workspace_fs.time, "sleep", _swap)
    try:
        safe_rmtree(worker, retries=3, retry_delay=0.001)
        assert not os.path.lexists(worker)
        assert source_dem.read_bytes() == b"SACRED-SOURCE-DEM"
        assert not (os.lstat(source_dem).st_mode & stat.S_IWRITE)
    finally:
        monkeypatch.undo()
        if source_dem.exists():
            os.chmod(source_dem, stat.S_IWRITE | stat.S_IREAD)


def _make_win_lock_error(path: Path, winerror: int) -> PermissionError:
    exc = PermissionError(errno.EACCES, "sharing violation", str(path))
    exc.winerror = winerror
    return exc


@pytest.mark.parametrize("winerror", [32, 33])
def test_safe_rmtree_default_grace_clears_transient_sharing_lock_and_logs_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    winerror: int,
) -> None:
    worker = tmp_path / f"worker_lock_{winerror}"
    worker.mkdir()
    locked = worker / "Model.p01.hdf"
    locked.write_bytes(b"HDF")
    sibling = worker / "other.txt"
    sibling.write_text("ok", encoding="utf-8")

    real_unlink = os.unlink
    sleeps: list[float] = []
    elapsed = 0.0

    def _sleep(delay: float) -> None:
        nonlocal elapsed
        sleeps.append(delay)
        elapsed += delay

    def _transient_lock(target: os.PathLike[str] | str) -> None:
        if Path(target) == locked and elapsed < 4.2:
            raise _make_win_lock_error(locked, winerror)
        real_unlink(target)

    monkeypatch.setattr(os, "unlink", _transient_lock)
    monkeypatch.setattr(_workspace_fs.time, "sleep", _sleep)

    with caplog.at_level(logging.INFO, logger=_workspace_fs.__name__):
        safe_rmtree(worker)

    assert not worker.exists()
    assert not sibling.exists()
    assert elapsed >= 4.2
    assert elapsed < 8.55
    info_records = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(info_records) == 1
    msg = info_records[0].getMessage()
    assert str(locked) in msg
    lowered = msg.lower()
    assert "antivirus" not in lowered
    assert "defender" not in lowered
    assert " av " not in f" {lowered} "


def test_safe_rmtree_default_grace_bounds_and_preserves_explicit_and_ordinary_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 1) First-pass success: no delay and no info log.
    clean = tmp_path / "clean"
    clean.mkdir()
    (clean / "ok.txt").write_text("ok", encoding="utf-8")
    sleeps: list[float] = []
    monkeypatch.setattr(_workspace_fs.time, "sleep", sleeps.append)
    with caplog.at_level(logging.INFO, logger=_workspace_fs.__name__):
        safe_rmtree(clean)
    assert not clean.exists()
    assert sleeps == []
    assert caplog.records == []

    # 2) Persistent WinError 32 under default retries=None: bounded to 19 attempts (8.55s) + 1 log.
    real_unlink = os.unlink
    perm_dir = tmp_path / "perm_32"
    perm_dir.mkdir()
    perm_file = perm_dir / "Model.p01.hdf"
    perm_file.write_bytes(b"HDF")
    attempts = 0
    sleeps.clear()
    caplog.clear()

    def _always_32(target: os.PathLike[str] | str) -> None:
        nonlocal attempts
        if Path(target) == perm_file:
            attempts += 1
            raise _make_win_lock_error(perm_file, 32)
        real_unlink(target)

    monkeypatch.setattr(os, "unlink", _always_32)
    with caplog.at_level(logging.INFO, logger=_workspace_fs.__name__):
        with pytest.raises(PermissionError) as exc_info:
            safe_rmtree(perm_dir)
    assert getattr(exc_info.value, "winerror", None) == 32
    assert attempts == 19
    assert len(sleeps) == 18
    assert sum(sleeps) == pytest.approx(8.55)
    close_rmdir_budget = sum(
        ws_mod._CLOSE_RMDIR_RETRY_DELAY * (i + 1)
        for i in range(ws_mod._CLOSE_RMDIR_RETRIES - 1)
    )
    assert sum(sleeps) + close_rmdir_budget < 12.0
    assert len([r for r in caplog.records if r.levelno == logging.INFO]) == 1

    # 3) Explicit retries=5 is honored verbatim even for WinError 32.
    attempts = 0
    sleeps.clear()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=_workspace_fs.__name__):
        with pytest.raises(PermissionError):
            safe_rmtree(perm_dir, retries=5)
    assert attempts == 5
    assert sleeps == pytest.approx([0.05, 0.10, 0.15, 0.20])
    assert caplog.records == []

    # 4) Ordinary non-sharing PermissionError stays at 5 attempts under default retries=None.
    ord_dir = tmp_path / "ord_err"
    ord_dir.mkdir()
    ord_file = ord_dir / "denied.txt"
    ord_file.write_text("x", encoding="utf-8")
    ord_attempts = 0
    sleeps.clear()
    caplog.clear()

    def _always_ordinary(target: os.PathLike[str] | str) -> None:
        nonlocal ord_attempts
        if Path(target) == ord_file:
            ord_attempts += 1
            raise _make_win_lock_error(ord_file, 5)
        real_unlink(target)

    monkeypatch.setattr(os, "unlink", _always_ordinary)
    with caplog.at_level(logging.INFO, logger=_workspace_fs.__name__):
        with pytest.raises(PermissionError):
            safe_rmtree(ord_dir)
    assert ord_attempts == 5
    assert sleeps == pytest.approx([0.05, 0.10, 0.15, 0.20])
    assert caplog.records == []


def test_reset_slot_single_pass_scrub_and_releases_state_lock_during_fallback_rmtree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    dest = tmp_path / "dest"
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    wm.prepare()

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    staged = wm.stage(1, plan1)
    slot_dir = staged.parent
    locked1 = slot_dir / "Demo.p01.hdf"
    locked2 = slot_dir / "Demo.p01.tmp.hdf"
    locked1.write_bytes(b"HDF1")
    locked2.write_bytes(b"HDF2")

    real_unlink = os.unlink
    sleeps: list[float] = []
    lock_free_during_sleep: list[bool] = []
    elapsed = 0.0

    def _sleep(delay: float) -> None:
        nonlocal elapsed
        acquired = wm._state_lock.acquire(blocking=False)
        lock_free_during_sleep.append(acquired)
        if acquired:
            wm._state_lock.release()
        sleeps.append(delay)
        elapsed += delay

    def _transient_pair(target: os.PathLike[str] | str) -> None:
        p = Path(target)
        if p in (locked1, locked2) and elapsed < 4.2:
            raise _make_win_lock_error(p, 32)
        real_unlink(target)

    monkeypatch.setattr(os, "unlink", _transient_pair)
    monkeypatch.setattr(_workspace_fs.time, "sleep", _sleep)

    wm.reset_slot(1)

    # Single whole-slot grace wait cleared both locked files without holding _state_lock
    # and without per-child multiplied sleeps inside _scrub_slot.
    assert not slot_dir.exists()
    assert 1 not in wm._active_slots
    assert 1 not in wm._parked_slots
    assert slot_dir not in wm._orphan_slots
    assert sleeps
    assert all(lock_free_during_sleep)
    assert elapsed >= 4.2
    assert elapsed < 8.55

    # Persistent lock across two children: single bounded grace budget (18 sleeps, 8.55s),
    # _state_lock never held during sleeps, and slot recorded as orphan.
    staged2 = wm.stage(1, plan1)
    slot_dir2 = staged2.parent
    perm_locked1 = slot_dir2 / "Demo.p01.hdf"
    perm_locked2 = slot_dir2 / "Demo.p01.tmp.hdf"
    perm_locked1.write_bytes(b"HDF-PERM-1")
    perm_locked2.write_bytes(b"HDF-PERM-2")
    sleeps.clear()
    lock_free_during_sleep.clear()

    def _always_locked(target: os.PathLike[str] | str) -> None:
        p = Path(target)
        if p in (perm_locked1, perm_locked2):
            raise _make_win_lock_error(p, 32)
        real_unlink(target)

    monkeypatch.setattr(os, "unlink", _always_locked)

    with pytest.raises(PermissionError) as exc_info:
        wm.reset_slot(1)

    assert getattr(exc_info.value, "winerror", None) == 32
    assert 1 not in wm._active_slots
    assert 1 not in wm._parked_slots
    assert slot_dir2 in wm._orphan_slots
    assert len(sleeps) == 18
    assert sum(sleeps) == pytest.approx(8.55)
    assert all(lock_free_during_sleep)

    monkeypatch.undo()
    wm.close()
