"""Manage only complete, launcher-owned runtimes, never projects or scratch."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)
_BUILD = re.compile(r"(\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?)-([0-9a-f]{16})")
_MARKER = "ready.json"
CLEANUP_SCRIPT = "Cleanup-RasParallelRunner.ps1"
# Append each shipped script's SHA-256 (LF line endings) so upgrades recognize it.
_SHIPPED_SCRIPTS = {
    "3589905fdd459d0ffee0b4522fc162435c1f7e9400e5e91059a095e01525faf7",  # 3ce0eb5
    "d9558138d4b62984d7ca496a026e76491c8b2d0cd9ed0a5a3f443b527972f7aa",  # a85d769
    "9611609448012f1934f198383edbcce9e05aa397927aa4fb29567029052f45b5",  # 0.1.6
}


def app_data_dir() -> Path:
    """Keep the pre-launcher per-user storage locations."""
    local = os.environ.get("LOCALAPPDATA")
    return Path(local) / "RasParallelRunner" if local else Path.home() / ".ras_parallel_runner"


def _is_link(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _inventory(folder: Path) -> dict[str, str] | None:
    """Match the launcher manifest and its content-derived directory name."""
    match = _BUILD.fullmatch(folder.name)
    if not match:
        return None
    try:
        marker = folder / _MARKER
        if _is_link(folder) or _is_link(marker) or not marker.is_file():
            return None
        data = marker.read_bytes()
        if hashlib.sha256(data).hexdigest()[:16] != match[2]:
            return None
        manifest = json.loads(data)
        if manifest["schema"] != 1 or manifest["version"] != match[1]:
            return None
        files = manifest["files"]
        if isinstance(files, dict) and "RasParallelRunner.exe" in files:
            return files
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        pass
    return None


def _runtime_root() -> Path | None:
    root = app_data_dir() / "runtime"
    if not root.is_dir() or _is_link(root.parent) or _is_link(root):
        return None
    return root


def current_runtime() -> Path | None:
    """Source runs and old extracted ZIPs do not own a runtime cache."""
    if not getattr(sys, "frozen", False):
        return None
    folder = Path(sys.executable).parent
    root = _runtime_root()
    if root is None or not folder.parent.samefile(root):
        return None
    # PyInstaller can expand a Windows 8.3 user path. Use the spelling from
    # cached_versions() so cleanup always excludes our own directory.
    current = root / folder.name
    return current if _inventory(current) else None


def install_cleanup_script() -> Path | None:
    """Leave a standalone copy outside the cache, even with an older launcher."""
    try:
        current = current_runtime()
        if current is None:
            return None
        destination = current.parent.parent / CLEANUP_SCRIPT
        data = Path(__file__).with_name(CLEANUP_SCRIPT).read_bytes()
        previous = None
        if os.path.lexists(destination):
            if _is_link(destination) or not destination.is_file():
                return None
            if destination.stat().st_size > 1024 * 1024:
                return None
            previous = destination.read_bytes()
            if previous == data:
                return destination
            digest = hashlib.sha256(previous.replace(b"\r\n", b"\n")).hexdigest()
            if digest not in _SHIPPED_SCRIPTS:
                return None

        # Publish a complete file, even when several launchers start together.
        fd, name = tempfile.mkstemp(dir=destination.parent)
        temp = Path(name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            if previous is None:
                if os.name == "nt":
                    temp.rename(destination)  # Windows refuses to replace an existing file.
                else:
                    os.link(temp, destination)
            elif not _is_link(destination) and destination.read_bytes() == previous:
                temp.replace(destination)
            else:
                return None
        except FileExistsError:
            if _is_link(destination) or destination.read_bytes() != data:
                return None
        finally:
            temp.unlink(missing_ok=True)
        return destination
    except OSError:
        logger.warning("Could not leave the Runner cleanup script", exc_info=True)
        return None


def cached_versions() -> list[Path]:
    """Return known builds by last launch, including release candidates and rebuilds."""
    root = _runtime_root()
    if root is None:
        return []
    builds = [path for path in root.iterdir() if _inventory(path)]
    return sorted(builds, key=lambda path: (path / _MARKER).stat().st_mtime_ns, reverse=True)


def _check_marker_idle(marker: Path) -> None:
    """The launcher holds a shared read handle for each running build."""
    if sys.platform != "win32":
        return
    import _winapi

    # Under the launcher's prepare lock, probe exclusive access before touching
    # the payload. No new launcher can acquire a shared lease during removal.
    handle = _winapi.CreateFile(
        str(marker), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0,
    )
    _winapi.CloseHandle(handle)


def _remove_build(folder: Path, files: dict[str, str]) -> bool:
    marker = folder / _MARKER
    _check_marker_idle(marker)
    # Walk real entries only. Missing files or empty *bundle* subfolders can
    # remain after an interrupted cleanup. Preserve all other changes.
    expected_dirs = {parent.as_posix() for name in files for parent in Path(name).parents}
    dirs = [folder]
    targets = []
    for directory in dirs:
        for path in directory.iterdir():
            if _is_link(path):
                return False
            name = path.relative_to(folder).as_posix()
            if path.is_dir():
                if name not in expected_dirs:
                    return False
                dirs.append(path)
            elif path != marker:
                if not path.is_file() or name not in files:
                    return False
                with path.open("rb") as handle:
                    if hashlib.file_digest(handle, "sha256").hexdigest() != files[name]:
                        return False
                targets.append(path)

    # Keep the ownership marker visible until every payload file is gone.
    for path in targets:
        path.unlink()
    for directory in reversed(dirs[1:]):
        directory.rmdir()
    data = marker.read_bytes()
    marker.unlink()
    try:
        folder.rmdir()
    except OSError:
        if folder.is_dir() and not _is_link(folder):
            with marker.open("xb") as handle:
                handle.write(data)
        raise
    return True


@contextmanager
def prepare_lock(root: Path) -> Iterator[None]:
    """Serialize cache cleanup, update publication and the launcher."""
    # The C# launcher opens this file with FileShare.None while preparing a build.
    # Closing our stream releases both the share and the inter-GUI byte lock.
    path = root / ".prepare.lock"
    if _is_link(path):
        raise OSError("Unexpected link in the runtime cache.")
    with path.open("r+b") as lock:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        yield


def remove_unused_versions(*, keep_previous: bool = False) -> int:
    """Remove idle builds. The launcher holds each live ready.json against deletion."""
    current = current_runtime()
    if current is None:
        return 0
    removed = 0
    with prepare_lock(current.parent):
        others = [path for path in cached_versions() if path != current]
        for folder in others[1:] if keep_previous else others:
            try:
                files = _inventory(folder)
                if files and _remove_build(folder, files):
                    removed += 1
            except OSError:
                logger.info("Leaving busy cached runtime at %s", folder, exc_info=True)
    return removed


def prune_runtime_cache() -> None:
    """Maintenance is best effort and never prevents a launch."""
    try:
        remove_unused_versions(keep_previous=True)
    except OSError:
        logger.info("Deferring runtime cache cleanup", exc_info=True)
