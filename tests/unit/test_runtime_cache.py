"""Exercise upgrades, rollback and the boundaries around removable runtime data."""

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

from ras_parallel_runner import runtime_cache as cache
from ras_parallel_runner.logging_config import default_log_file
from ras_parallel_runner.models.config import default_scratch_root


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    path = tmp_path / "RasParallelRunner" / "runtime"
    path.mkdir(parents=True)
    (path / ".prepare.lock").touch()
    return path


def _build(root: Path, version: str, timestamp: int) -> Path:
    payload = f"bundle {timestamp}".encode()
    exe = "RasParallelRunner.exe"
    marker = json.dumps(
        {"schema": 1, "version": version, "files": {exe: hashlib.sha256(payload).hexdigest()}}
    ).encode()
    path = root / f"{version}-{hashlib.sha256(marker).hexdigest()[:16]}"
    path.mkdir()
    (path / exe).write_bytes(payload)
    (path / "ready.json").write_bytes(marker)
    os.utime(path / "ready.json", (timestamp, timestamp))
    return path


def _launch(monkeypatch, folder: Path) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(folder / "RasParallelRunner.exe"))


def test_upgrade_and_rollback_keep_last_used_build_not_highest_version(root, monkeypatch):
    old_rc = _build(root, "1.0.0rc2", 100)
    previous = _build(root, "0.1.3", 200)
    rebuilt = _build(root, "0.1.3", 300)
    _launch(monkeypatch, rebuilt)
    cache.prune_runtime_cache()
    assert cache.cached_versions() == [rebuilt, previous]
    assert not old_rc.exists()

    _launch(monkeypatch, previous)
    assert cache.remove_unused_versions() == 1
    assert cache.cached_versions() == [previous]
    assert (previous / "RasParallelRunner.exe").read_bytes() == b"bundle 200"


def test_cleanup_protects_scratch_unknown_layouts_and_user_files(root, monkeypatch):
    active = _build(root, "0.1.3", 400)
    _launch(monkeypatch, active)
    assert default_log_file().parent == root.parent / "logs"
    assert default_scratch_root() == root.parent / "scratch"
    extra = _build(root, "0.1.2", 300)
    invalid = _build(root, "0.1.1", 200)
    (invalid / "ready.json").write_text("{}")
    files = [
        extra / "model" / "project.prj",
        default_scratch_root() / "run" / "_pending_copyback" / "results.hdf",
        default_log_file(),
        root.parent / "RAS Parallel Runner" / "preferences.json",
        root / "0.1.0-not-a-build" / "ready.json",
    ]
    for item in files:
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_bytes(b"keep")

    assert cache.remove_unused_versions() == 0
    assert invalid.is_dir()
    assert all(item.read_bytes() == b"keep" for item in files)


def test_old_portable_and_source_runs_have_no_cleanup_authority(root, monkeypatch):
    managed = _build(root, "0.1.3", 400)
    _launch(monkeypatch, root.parent / "Downloads")
    assert cache.current_runtime() is None
    assert cache.remove_unused_versions() == 0
    _launch(monkeypatch, managed)
    monkeypatch.setattr(sys, "frozen", False)
    assert cache.current_runtime() is None
    assert managed.is_dir()


def test_runtime_identity_survives_different_executable_path_spelling(root, monkeypatch):
    active = _build(root, "0.1.3", 200)
    alias = root.parent.parent / "alternate"
    try:
        alias.symlink_to(root, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")
    _launch(monkeypatch, alias / active.name)
    assert cache.current_runtime() == active
    assert cache.remove_unused_versions() == 0
    assert active.is_dir()


def test_links_inside_an_old_runtime_prevent_removal(root, monkeypatch):
    active = _build(root, "0.1.3", 300)
    _launch(monkeypatch, active)
    other = _build(root, "0.1.2", 200)
    try:
        (other / "link").symlink_to(active, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")
    assert cache.remove_unused_versions() == 0
    assert other.is_dir() and active.is_dir()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows delete sharing")
def test_windows_live_marker_lease_guards_entire_build(root, monkeypatch):
    busy = _build(root, "0.1.3", 200)
    _launch(monkeypatch, _build(root, "0.1.4", 300))
    with (busy / "ready.json").open("rb"):
        assert cache.remove_unused_versions() == 0
        assert (busy / "RasParallelRunner.exe").is_file()
    assert cache.remove_unused_versions() == 1
    assert not busy.exists()
