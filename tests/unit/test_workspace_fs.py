"""Unit tests for low-level Windows filesystem safety primitives."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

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

from .fs_helpers import create_directory_link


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
