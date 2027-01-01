"""Exercise the standalone cleanup script against a disposable Local AppData tree."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

import pytest

from ras_parallel_runner import app, runtime_cache
from tests.unit.fs_helpers import create_directory_link


@pytest.fixture
def data(tmp_path, monkeypatch):
    local = tmp_path / "Local [Data]"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    folder = runtime_cache.app_data_dir()
    (folder / "runtime").mkdir(parents=True)
    (folder / "runtime" / ".prepare.lock").touch()
    return folder


def _build(data: Path, version: str) -> Path:
    files = {"RasParallelRunner.exe": b"exe", "docs/a [guide].md": b"guide"}
    hashes = {name: hashlib.sha256(content).hexdigest() for name, content in files.items()}
    marker = json.dumps({"schema": 1, "version": version, "files": hashes}).encode()
    folder = data / "runtime" / f"{version}-{hashlib.sha256(marker).hexdigest()[:16]}"
    (folder / "docs").mkdir(parents=True)
    (folder / "ready.json").write_bytes(marker)
    for name, content in files.items():
        (folder / name).write_bytes(content)
    return folder


def test_only_managed_launches_leave_script_without_overwriting(data, monkeypatch):
    folder = _build(data, "0.1.5")
    script = data / runtime_cache.CLEANUP_SCRIPT
    monkeypatch.setattr(sys, "executable", str(folder / "RasParallelRunner.exe"))
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert app.main(["--version"]) == 0
    assert not script.exists()

    monkeypatch.setattr(sys, "frozen", True)
    assert app.main(["--version"]) == 0
    assert script.read_bytes() == Path(runtime_cache.__file__).with_name(script.name).read_bytes()
    assert runtime_cache.install_cleanup_script() == script
    script.write_bytes(b"user file")
    assert runtime_cache.install_cleanup_script() is None
    assert script.read_bytes() == b"user file"

    script.unlink()
    monkeypatch.setattr(sys, "executable", str(data / "portable" / "RasParallelRunner.exe"))
    assert app.main(["--version"]) == 0
    assert not script.exists()


@pytest.fixture
def cleanup(data, monkeypatch):
    shell = shutil.which("powershell.exe" if os.name == "nt" else "pwsh")
    if not shell:
        pytest.skip("PowerShell is unavailable")
    folder = _build(data, "0.1.5")
    monkeypatch.setattr(sys, "executable", str(folder / "RasParallelRunner.exe"))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    runtime_cache.install_cleanup_script()
    script = data / runtime_cache.CLEANUP_SCRIPT

    def run(*args, success=True):
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-File", script, *args],
            cwd=data.parent, capture_output=True, text=True, errors="replace", timeout=30,
        )
        assert (result.returncode == 0) == success, result.stdout + result.stderr
        return result.stdout + result.stderr

    return run


def test_preview_and_cleanup_are_scoped_and_repeatable(data, cleanup):
    root = data / "runtime"
    _build(data, "0.1.4rc1")
    (root / ".update").write_bytes(b"receipt")
    package = root / f"update-{hashlib.sha256(b'archive').hexdigest()}.zip"
    package.write_bytes(b"archive")
    logs = data / "logs"
    logs.mkdir()
    for suffix in ("", ".1", ".2", ".3"):
        (logs / f"ras_parallel_runner.log{suffix}").write_bytes(b"log")
    keep = [
        data / "RAS Parallel Runner" / "preferences.json",
        data / "scratch" / "run" / "_pending_copyback" / "result.hdf",
        data / "scratch" / "run" / "_failed_workers" / "worker.prj",
        data / "scratch" / "run" / "run_manifest.json",
        data / "user.prj",
        data.parent / "RasParallelRunner.exe",
    ]
    for path in keep:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"keep")

    preview = cleanup()
    assert "Preview only" in preview and "0.1.4rc1-" in preview and "0.1.5-" in preview
    assert package.name in preview and "ras_parallel_runner.log.3" in preview
    assert "preferences.json" not in preview
    assert package.is_file() and (root / ".update").exists() and len(list(logs.iterdir())) == 4
    assert len(runtime_cache.cached_versions()) == 2

    cleanup("-Apply")
    assert not root.exists() and not logs.exists()
    cleanup("-Apply")
    assert all(path.read_bytes() == b"keep" for path in keep)


def test_settings_are_opt_in_and_only_runner_values_are_removed(data, cleanup):
    settings = data / "RAS Parallel Runner"
    settings.mkdir()
    preferences = settings / "preferences.json"
    preferences.write_bytes(b"{}")
    user_file = settings / "notes.txt"
    user_file.write_bytes(b"keep")
    with ExitStack() as stack:
        if os.name == "nt":
            import winreg

            # LOCALAPPDATA does not isolate HKCU. Give the test copy a private key.
            script = data / runtime_cache.CLEANUP_SCRIPT
            production = r"Software\RASParallelRunner\RAS Parallel Runner"
            isolated = rf"Software\RPR-test-{uuid4().hex}"
            source = script.read_text(encoding="utf-8")
            assert source.count(production) == 1
            script.write_text(source.replace(production, isolated), encoding="utf-8")
            user = winreg.HKEY_CURRENT_USER
            winreg.CreateKey(user, isolated).Close()
            stack.callback(winreg.DeleteKey, user, isolated)
            group = isolated + r"\welcome"
            with winreg.CreateKey(user, group) as key:
                stack.callback(winreg.DeleteKey, user, group)
                winreg.SetValueEx(key, "recent_projects", 0, winreg.REG_SZ, "project.prj")
                winreg.SetValueEx(key, "other", 0, winreg.REG_SZ, "keep")

        cleanup("-Apply")
        assert "preferences.json" in cleanup("-IncludeSettings")
        assert preferences.is_file()
        if os.name == "nt":
            with winreg.OpenKey(user, group) as key:
                assert winreg.QueryValueEx(key, "recent_projects")[0] == "project.prj"
        cleanup("-Apply", "-IncludeSettings")
        assert not preferences.exists() and user_file.read_bytes() == b"keep"
        if os.name == "nt":
            with winreg.OpenKey(user, group) as key:
                assert winreg.QueryValueEx(key, "other")[0] == "keep"
                with pytest.raises(FileNotFoundError):
                    winreg.QueryValueEx(key, "recent_projects")


def test_cleanup_keeps_changes_links_unknown_files_and_other_logs(data, cleanup):
    root = data / "runtime"
    safe = _build(data, "0.1.2")
    linked = _build(data, "0.1.3")
    changed = _build(data, "0.1.4")
    extra = _build(data, "1.0.0")
    bad = _build(data, "2.0.0")
    empty = _build(data, "3.0.0") / "my folder"
    empty.mkdir()
    keep = [
        data.parent / "source" / "terrain.tif",
        data / "logs" / "custom.log",
        data / "logs" / "ras_parallel_runner.log.4",
        changed / "docs" / "a [guide].md",
        extra / "docs" / "model.prj",
        bad / "ready.json",
        root / "manual.zip",
        root / f"update-{'0' * 64}.zip",
        root / "0.1.5-abcdef.saved" / "model.hdf",
    ]
    for path in keep:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"keep")
    create_directory_link(data.parent / "source", linked / "Terrain")

    cleanup("-Apply")
    assert not safe.exists()
    assert empty.is_dir()
    assert all(path.read_bytes() == b"keep" for path in keep)
    assert all((p / "RasParallelRunner.exe").exists() for p in (linked, changed, extra, bad))


@pytest.mark.parametrize("lock_name", [".prepare.lock", "ready.json"])
def test_busy_launcher_prevents_any_cleanup(data, cleanup, lock_name):
    root = data / "runtime"
    (root / ".update").write_bytes(b"receipt")
    _build(data, "0.1.6")
    lock = next(root.rglob(lock_name))
    with lock.open("rb") as lease:
        if os.name != "nt":
            import fcntl

            fcntl.flock(lease, fcntl.LOCK_SH)
        assert "Close all copies" in cleanup("-Apply", success=False)
    assert len(runtime_cache.cached_versions()) == 2
    assert (root / ".update").read_bytes() == b"receipt"


def test_redirected_logs_stop_cleanup_before_deletion(data, cleanup):
    other = data.parent / "outside"
    other.mkdir()
    log = other / "ras_parallel_runner.log"
    log.write_bytes(b"keep")
    create_directory_link(other, data / "logs")
    assert "link or junction" in cleanup("-Apply", success=False)
    assert log.read_bytes() == b"keep"
    assert len(runtime_cache.cached_versions()) == 1


def test_upgrade_known_cleanup_script_keeps_edits_and_survives_write_failure(data, monkeypatch):
    folder = _build(data, "0.1.6")
    monkeypatch.setattr(sys, "executable", str(folder / "RasParallelRunner.exe"))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    script = data / runtime_cache.CLEANUP_SCRIPT
    old = b"# previous release\r\n"
    digest = hashlib.sha256(old.replace(b"\r\n", b"\n")).hexdigest()
    monkeypatch.setattr(runtime_cache, "_SHIPPED_SCRIPTS", {digest})
    script.write_bytes(old)
    with monkeypatch.context() as patch:
        def locked(*args):
            raise PermissionError("busy")

        patch.setattr(Path, "replace", locked)
        assert runtime_cache.install_cleanup_script() is None
        assert script.read_bytes() == old
    assert runtime_cache.install_cleanup_script() == script
    assert script.read_bytes() == Path(runtime_cache.__file__).with_name(script.name).read_bytes()
    script.write_bytes(old + b"# my edit")
    assert runtime_cache.install_cleanup_script() is None
    assert script.read_bytes() == old + b"# my edit"


def test_locked_bundle_stays_discoverable_and_removable(data, monkeypatch):
    active = _build(data, "0.1.6")
    monkeypatch.setattr(sys, "executable", str(active / "RasParallelRunner.exe"))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    old = _build(data, "0.1.4")
    changed = _build(data, "0.1.3")
    (changed / "RasParallelRunner.exe").write_bytes(b"user edit")
    original = Path.rmdir

    def busy(path):
        if path == old / "docs":
            raise PermissionError("in use")
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rmdir", busy)
        assert runtime_cache.remove_unused_versions() == 0
    assert old in runtime_cache.cached_versions()
    assert not list((old / "docs").iterdir())
    assert runtime_cache.remove_unused_versions() == 1
    assert not old.exists()
    assert (changed / "RasParallelRunner.exe").read_bytes() == b"user edit"


def test_script_finishes_partial_bundle_cleanup(data, cleanup):
    old = _build(data, "0.1.3")
    (old / "docs" / "a [guide].md").unlink()
    cleanup("-Apply")
    assert not old.exists()


def test_bundled_script_is_recognized_for_future_upgrades():
    source = Path(runtime_cache.__file__).with_name(runtime_cache.CLEANUP_SCRIPT)
    digest = hashlib.sha256(source.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    assert digest in runtime_cache._SHIPPED_SCRIPTS
