"""Low-level Windows filesystem safety helpers for workspace isolation.

This module isolates OS-specific primitives (NTFS junctions without shell
invocation, reparse-point detection across Python 3.11+, non-following tree
deletion, atomic file replacement, path overlap checks, and cloud-sync path
detection) so ``workspace.py`` remains focused on HEC-RAS staging logic.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import stat
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

try:
    import _winapi as _winapi_mod  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - non-Windows fallback
    _winapi_mod = None

_IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
_IO_REPARSE_TAG_SYMLINK = getattr(stat, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
_DEFAULT_RMTREE_RETRIES = 5
_DEFAULT_RMTREE_SHARING_LOCK_RETRIES = 19
_SHARING_LOCK_WINERRORS: frozenset[int] = frozenset({32, 33})
_RMTREE_LOCK_LOG_AFTER_ATTEMPTS = 5

_CLOUD_SYNC_MARKERS: tuple[str, ...] = (
    "onedrive",
    "sharepoint",
    "dropbox",
    "google drive",
    "googledrive",
    "iclouddrive",
    "box sync",
)


def is_junction(path: Path | str) -> bool:
    """Return True if *path* is an NTFS directory junction / mount point.

    Works on Python 3.11 (via ``st_reparse_tag``) as well as Python 3.12+
    (via ``os.path.isjunction``), including for broken junctions whose target
    no longer exists.
    """
    if hasattr(os.path, "isjunction"):
        try:
            return bool(os.path.isjunction(path))
        except OSError:
            return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    tag = getattr(st, "st_reparse_tag", 0)
    return bool(tag and tag == _IO_REPARSE_TAG_MOUNT_POINT)


def is_symlink(path: Path | str) -> bool:
    """Return True if *path* is a filesystem symlink (file or directory)."""
    try:
        if os.path.islink(path):
            return True
        st = os.lstat(path)
    except OSError:
        return False
    tag = getattr(st, "st_reparse_tag", 0)
    return bool(tag and tag == _IO_REPARSE_TAG_SYMLINK)


def is_link_or_junction(path: Path | str) -> bool:
    """Return True if *path* is a symlink or an NTFS directory junction.

    Distinguishes link reparse points from Windows cloud-placeholder reparse
    points (e.g. OneDrive Files-On-Demand) so normal cloud files are not
    misclassified as links.
    """
    return is_symlink(path) or is_junction(path)


def create_junction(target: Path, link_path: Path) -> None:
    """Create an NTFS directory junction *link_path* -> *target*.

    Uses CPython's native ``_winapi.CreateJunction`` directly without spawning
    ``cmd.exe``, avoiding shell metacharacter injection (``&``, ``%``, ``^``)
    and working without Administrator privileges on NTFS volumes.
    """
    if _winapi_mod is None or not hasattr(_winapi_mod, "CreateJunction"):
        raise OSError("NTFS directory junctions are not supported on this platform")
    if is_link_or_junction(target):
        raise OSError(f"Refusing to link a symlink or junction target: {target}")
    resolved_target = Path(os.path.realpath(target))
    if not resolved_target.is_dir():
        raise OSError(f"Junction target is not an existing directory: {resolved_target}")
    if os.path.lexists(link_path):
        raise FileExistsError(f"Junction path already exists: {link_path}")
    _winapi_mod.CreateJunction(str(resolved_target), str(link_path))


def _is_link_stat(st: os.stat_result) -> bool:
    """Return True if an ``os.lstat`` result is a symlink or NTFS junction."""
    if stat.S_ISLNK(st.st_mode):
        return True
    tag = getattr(st, "st_reparse_tag", 0)
    return tag in (_IO_REPARSE_TAG_MOUNT_POINT, _IO_REPARSE_TAG_SYMLINK)


def _remove_link_entry(path: Path) -> None:
    """Remove a junction or symlink without ever touching its target."""
    if is_junction(path):
        os.rmdir(path)
        return
    # On Windows, directory symlinks require os.rmdir whereas file symlinks
    # require os.unlink; broken directory symlinks also report via lstat/rmdir.
    try:
        os.unlink(path)
    except PermissionError as exc:
        try:
            os.rmdir(path)
        except NotADirectoryError:
            raise exc from None


def _remove_real_with_readonly_retry(
    path: Path,
    remove_fn: Callable[[Path], None],
    *,
    is_dir: bool,
) -> None:
    """Remove a verified non-link file or empty dir, clearing read-only bits once if needed."""
    try:
        remove_fn(path)
    except PermissionError:
        st = os.lstat(path)
        if _is_link_stat(st):
            _remove_link_entry(path)
            return
        if is_dir != stat.S_ISDIR(st.st_mode) or (st.st_mode & stat.S_IWRITE):
            raise
        mode = st.st_mode | stat.S_IWRITE | stat.S_IREAD | (stat.S_IEXEC if is_dir else 0)
        os.chmod(path, mode)
        remove_fn(path)


def _rmtree_pass(path: Path) -> OSError | None:
    """Perform one non-sleeping deletion pass over *path*, returning the first error."""
    try:
        st = os.lstat(path)
        if _is_link_stat(st):
            _remove_link_entry(path)
            return None
        if not stat.S_ISDIR(st.st_mode):
            _remove_real_with_readonly_retry(path, os.unlink, is_dir=False)
            return None
        with os.scandir(path) as it:
            children = [Path(entry.path) for entry in it]
        first_err: OSError | None = None
        for child in children:
            err = _rmtree_pass(child)
            if err is not None and first_err is None:
                first_err = err
        if first_err is not None:
            return first_err
        _remove_real_with_readonly_retry(path, os.rmdir, is_dir=True)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.filename or str(path) in str(exc):
            return exc
        return type(exc)(f"{exc}: {path}")
    return None


def rmdir_empty_with_retries(
    path: Path,
    *,
    retries: int = 5,
    retry_delay: float = 0.05,
) -> bool:
    """Remove an empty, non-link directory via ``os.rmdir`` with bounded backoff.

    Never deletes files, non-empty directories, symlinks, or junctions. Returns
    ``True`` if *path* is absent after the attempt, or ``False`` if it remains.
    """
    target = Path(path)
    attempts = max(1, retries)
    delay = max(0.0, retry_delay)

    for attempt in range(attempts):
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if _is_link_stat(st) or not stat.S_ISDIR(st.st_mode):
            return False
        try:
            os.rmdir(target)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt + 1 < attempts and delay > 0:
                time.sleep(delay * (attempt + 1))
    return False


def _is_sharing_lock_error(exc: OSError) -> bool:
    """Return True for Windows sharing/lock violations (WinError 32 or 33)."""
    return getattr(exc, "winerror", None) in _SHARING_LOCK_WINERRORS


def safe_rmtree(
    root: Path,
    *,
    retries: int | None = None,
    retry_delay: float = 0.05,
) -> None:
    """Safely delete *root* without ever descending into junctions or symlinks.

    Directory junctions and directory symlinks are unlinked via ``os.rmdir``
    so their target directories are never modified or deleted. Safe to call
    when *root* does not exist.

    When *retries* is ``None``, ordinary errors retry up to 5 attempts and
    Windows sharing/lock violations (WinError 32/33) extend up to 19 attempts
    (~8.55 s linear backoff at 0.05 s) only while the lock persists. Explicit
    integer *retries* values are always honored verbatim.
    """
    target = Path(root)
    explicit_attempts = None if retries is None else max(1, retries)
    delay = max(0.0, retry_delay)
    last_exc: OSError | None = None
    logged_lock_wait = False
    attempt = 0

    while True:
        last_exc = _rmtree_pass(target)
        if last_exc is None:
            return
        is_sharing_lock = _is_sharing_lock_error(last_exc)
        if explicit_attempts is not None:
            limit = explicit_attempts
        elif is_sharing_lock:
            limit = _DEFAULT_RMTREE_SHARING_LOCK_RETRIES
        else:
            limit = _DEFAULT_RMTREE_RETRIES
        if attempt + 1 >= limit:
            break
        if (
            not logged_lock_wait
            and is_sharing_lock
            and attempt + 1 >= _RMTREE_LOCK_LOG_AFTER_ATTEMPTS
        ):
            locked_path = getattr(last_exc, "filename", None) or target
            logger.info("Waiting for locked path before retrying removal: %s", locked_path)
            logged_lock_wait = True
        if delay > 0:
            time.sleep(delay * (attempt + 1))
        attempt += 1

    if last_exc is not None:
        raise last_exc


def normalized_real_path(path: Path | str) -> str:
    """Return a case-normalized canonical real path string for comparisons."""
    return os.path.normcase(os.path.realpath(os.path.abspath(str(path))))


def is_same_or_subpath(candidate: Path | str, parent: Path | str) -> bool:
    """Return True if *candidate* equals *parent* or resides inside *parent*.

    Uses ``os.path.commonpath`` on canonical case-normalized paths so sibling
    prefixes (e.g. ``C:\\Proj2`` vs ``C:\\Proj``) and mixed casing are handled
    accurately on Windows.
    """
    norm_cand = normalized_real_path(candidate)
    norm_parent = normalized_real_path(parent)
    try:
        common = os.path.commonpath([norm_cand, norm_parent])
    except ValueError:
        return False
    return common == norm_parent


def paths_overlap(path_a: Path | str, path_b: Path | str) -> bool:
    """Return True if *path_a* and *path_b* are equal or nested inside each other."""
    return is_same_or_subpath(path_a, path_b) or is_same_or_subpath(path_b, path_a)


def is_filesystem_root(path: Path | str) -> bool:
    """Return True if *path* resolves to a drive/filesystem root (e.g. ``C:\\``)."""
    resolved = Path(os.path.realpath(os.path.abspath(str(path))))
    return resolved == resolved.parent


def nearest_existing_ancestor(path: Path) -> Path:
    """Return *path* if it exists, otherwise its nearest existing parent directory."""
    current = Path(os.path.abspath(str(path)))
    while not current.exists():
        parent = current.parent
        if parent == current:
            break
        current = parent
    return current


def volume_key(path: Path) -> str:
    """Return a case-normalized drive/mount identifier for disk-space grouping."""
    existing = nearest_existing_ancestor(path)
    real = os.path.realpath(str(existing))
    drive, _ = os.path.splitdrive(real)
    if drive:
        return os.path.normcase(drive)
    return f"device:{existing.stat().st_dev}"


@dataclass(frozen=True)
class MapperTerrain:
    """Terrain registrations from one inventory or preflight pass, shared by all plans."""

    path: Path
    mtime_ns: int
    layers: tuple[tuple[str, Path], ...]

    def matches(self, hdf: Path) -> bool:
        """Check the geometry and any area-specific overrides stored in the result."""
        from ras_commander import RasMap

        try:
            geometry = RasMap.get_hdf_geometry_association(hdf)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
            logger.debug("Cannot verify terrain for %s: %s", hdf.name, exc)
            return False

        matched = False
        for record in (geometry, *geometry.get("two_d_area_terrain_associations", ())):
            name = record.get("terrain_layer_name")
            filename = record.get("terrain_hdf_path")
            if not name and not filename:
                continue  # An area can inherit the geometry's terrain.
            # A named layer can point to a different, older file even if both
            # files are still registered. Check the name/path pair together.
            candidates = [path for layer, path in self.layers if not name or name == layer]
            if not filename or Path(filename) not in candidates or (name and len(candidates) != 1):
                return False
            matched = True
        # An empty <Terrains/> section with no saved association is display-only.
        return matched or not self.layers


def stale_input_reason(
    hdf: Path,
    files: Iterable[Path],
    folders: Iterable[Path],
    *,
    mapper: MapperTerrain | None = None,
) -> str | None:
    """Apply the same freshness checks at inventory time and just before Smart Skip."""
    path = hdf
    try:
        result = path.stat()
        if not stat.S_ISREG(result.st_mode):
            return f"HDF file is missing: {path.name}"
        newer_mapper = None
        for path in files:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                return f"input is not a file: {path.name}"
            if info.st_mtime_ns > result.st_mtime_ns:
                if mapper and path == mapper.path and info.st_mtime_ns == mapper.mtime_ns:
                    # Mapper also saves result layers and view settings here.
                    # Check actual inputs first, including terrain tiles and sidecars.
                    newer_mapper = mapper
                    continue
                return f"{path.name} is newer than {hdf.name}"
        for path in folders:
            # GDAL time series can change through either directory membership
            # (add/delete) or in-place edits to an existing raster.
            if path.stat().st_mtime_ns > result.st_mtime_ns:
                return f"input folder {path.name} changed after {hdf.name}"
            has_files = False
            with os.scandir(path) as entries:
                for entry in entries:
                    if entry.is_file(follow_symlinks=False):
                        has_files = True
                        if entry.stat(follow_symlinks=False).st_mtime_ns > result.st_mtime_ns:
                            return f"{entry.name} is newer than {hdf.name}"
            if not has_files:
                return f"no input files in {path.name}"
        if newer_mapper and not newer_mapper.matches(hdf):
            name = newer_mapper.path.name
            return f"{name} is newer and its terrain cannot be matched to {hdf.name}"
    except FileNotFoundError:
        return f"missing file or folder: {path.name}"
    except OSError as exc:
        return f"unable to stat {path.name}: {exc}"
    return None


def detect_cloud_sync_marker(path: Path | str) -> str | None:
    """Return the matched cloud-sync directory marker if *path* appears synced."""
    parts = [p.casefold() for p in Path(os.path.abspath(str(path))).parts]
    for part in parts:
        for marker in _CLOUD_SYNC_MARKERS:
            if marker in part:
                return marker
    return None


def file_digest(path: Path, *, chunk_size: int = 1024 * 1024) -> str:
    """Return the SHA-256 hex digest of a regular file."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _replace_temp_file(
    src_tmp: Path,
    dst: Path,
    *,
    retries: int | None = None,
    default_retries: int = 1,
    retry_delay: float = 0.05,
    precheck: Callable[[], None] | None = None,
) -> None:
    """Atomically replace *dst* with owned temporary file *src_tmp* with bounded retry.

    When *retries* is ``None``, ordinary ``OSError`` failures retry up to
    *default_retries* attempts while Windows sharing/lock violations
    (WinError 32/33) extend up to ``_DEFAULT_RMTREE_SHARING_LOCK_RETRIES``
    (19 attempts, ~8.55 s linear backoff at 0.05 s). Explicit integer *retries*
    values are always honored verbatim.

    *precheck*, if supplied, runs before every ``os.replace`` attempt outside
    the retry ``try/except`` so safety/freshness errors propagate immediately.
    """
    explicit_attempts = None if retries is None else max(1, retries)
    ordinary_limit = max(1, default_retries)
    delay = max(0.0, retry_delay)
    attempt = 0

    while True:
        if precheck is not None:
            precheck()
        try:
            os.replace(src_tmp, dst)
            return
        except OSError as exc:
            if explicit_attempts is not None:
                limit = explicit_attempts
            elif _is_sharing_lock_error(exc):
                limit = _DEFAULT_RMTREE_SHARING_LOCK_RETRIES
            else:
                limit = ordinary_limit
            if attempt + 1 >= limit:
                raise
            if delay > 0:
                time.sleep(delay * (attempt + 1))
            attempt += 1


def _unlink_temp_file(
    path: Path,
    *,
    retries: int | None = None,
    default_retries: int = 1,
    retry_delay: float = 0.05,
) -> bool:
    """Remove a single owned regular temporary file with bounded sharing-lock retry.

    Never recurses, never removes directories, and never chmods or removes
    symlinks/junctions. Reuses ``_remove_real_with_readonly_retry`` so a
    read-only regular temp file (e.g. after ``shutil.copystat``) can still be
    cleaned up. Logs a path-specific warning and returns ``False`` if removal
    fails, without raising or masking a caller's exception.
    """
    target = Path(path)
    explicit_attempts = None if retries is None else max(1, retries)
    ordinary_limit = max(1, default_retries)
    delay = max(0.0, retry_delay)
    last_exc: OSError | None = None
    attempt = 0

    while True:
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            return True
        except OSError as exc:
            last_exc = exc
        else:
            if _is_link_stat(st) or not stat.S_ISREG(st.st_mode):
                logger.warning("Refusing to remove non-regular temporary path: %s", target)
                return False
            try:
                _remove_real_with_readonly_retry(target, os.unlink, is_dir=False)
                return True
            except FileNotFoundError:
                return True
            except OSError as exc:
                last_exc = exc

        if explicit_attempts is not None:
            limit = explicit_attempts
        elif _is_sharing_lock_error(last_exc):
            limit = _DEFAULT_RMTREE_SHARING_LOCK_RETRIES
        else:
            limit = ordinary_limit
        if attempt + 1 >= limit:
            break
        if delay > 0:
            time.sleep(delay * (attempt + 1))
        attempt += 1

    logger.warning("Could not remove temporary file %s: %s", target, last_exc)
    return False


def atomic_copy_file(
    src: Path,
    dst: Path,
    *,
    retries: int | None = None,
    retry_delay: float = 0.05,
    chunk_size: int = 1024 * 1024,
    expected_sha256: str | None = None,
) -> int:
    """Copy *src* to *dst* atomically via a sibling temporary file + ``os.replace``.

    Returns the verified byte count written. Guarantees that:
    - An existing *dst* is never partially overwritten on copy or replace failure.
    - Failed copies perform bounded cleanup of the sibling temporary file and
      log a path-specific warning if a lock persists.
    - Transient replace errors are retried with linear backoff (3 attempts by
      default, extending to 19 attempts for Windows sharing/lock violations
      unless an explicit integer *retries* override is supplied).
    """
    if is_link_or_junction(src) or not src.is_file():
        raise OSError(f"Source is not a regular file: {src}")
    if os.path.lexists(dst) and is_link_or_junction(dst):
        raise OSError(f"Refusing to overwrite symlink or junction destination: {dst}")

    src_size = src.stat().st_size
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{dst.name}.rasrunner.{uuid.uuid4().hex[:8]}.tmp"
    tmp_path = dst.parent / tmp_name
    created = False
    replaced = False

    try:
        written = 0
        with src.open("rb") as rfh, tmp_path.open("xb") as wfh:
            created = True
            while True:
                buf = rfh.read(chunk_size)
                if not buf:
                    break
                wfh.write(buf)
                written += len(buf)
            wfh.flush()
            os.fsync(wfh.fileno())

        if written != src_size or tmp_path.stat().st_size != src_size:
            raise OSError(
                f"Size mismatch after staging copy for {dst.name}: "
                f"expected {src_size} bytes, wrote {written} bytes"
            )
        if expected_sha256 is not None and file_digest(tmp_path) != expected_sha256:
            raise OSError(f"SHA-256 verification failed before publishing {dst.name}")

        try:
            shutil.copystat(src, tmp_path)
        except OSError:
            pass

        _replace_temp_file(
            tmp_path,
            dst,
            retries=retries,
            default_retries=3,
            retry_delay=retry_delay,
        )
        replaced = True

        if dst.stat().st_size != src_size:
            raise OSError(
                f"Post-replace verification failed for {dst}: "
                f"expected {src_size} bytes, found {dst.stat().st_size}"
            )
        return src_size
    except BaseException:
        if created and not replaced:
            _unlink_temp_file(tmp_path, retry_delay=retry_delay)
        raise


def safe_copy_dir_no_links(
    src_dir: Path,
    dst_dir: Path,
    *,
    skip_file_names_cf: Iterable[str] = (),
    skip_suffixes_cf: tuple[str, ...] = (".tmp", ".lock", ".lck"),
    skip_file_predicate: Callable[[str], bool] | None = None,
) -> int:
    """Copy a real directory tree *src_dir* -> *dst_dir* without following links.

    Returns total bytes copied. Raises ``OSError`` if *src_dir* or any nested
    entry is a symlink or junction.
    """
    if is_link_or_junction(src_dir):
        raise OSError(f"Refusing to follow symlink or junction directory: {src_dir}")

    skip_names = set(skip_file_names_cf)
    if is_link_or_junction(dst_dir):
        raise OSError(f"Refusing to copy into symlink or junction directory: {dst_dir}")
    dst_dir.mkdir(parents=True, exist_ok=True)
    if any(dst_dir.iterdir()):
        raise FileExistsError(f"Copy destination is not empty: {dst_dir}")
    total_bytes = 0

    with os.scandir(src_dir) as it:
        entries = list(it)

    for entry in entries:
        src_child = Path(entry.path)
        dst_child = dst_dir / entry.name
        if is_link_or_junction(src_child):
            raise OSError(f"Refusing to follow nested symlink or junction: {src_child}")
        if entry.is_dir(follow_symlinks=False):
            total_bytes += safe_copy_dir_no_links(
                src_child,
                dst_child,
                skip_file_names_cf=skip_names,
                skip_suffixes_cf=skip_suffixes_cf,
                skip_file_predicate=skip_file_predicate,
            )
        elif entry.is_file(follow_symlinks=False):
            name_cf = entry.name.casefold()
            if (
                name_cf in skip_names
                or any(name_cf.endswith(sfx) for sfx in skip_suffixes_cf)
                or (skip_file_predicate is not None and skip_file_predicate(entry.name))
            ):
                continue
            shutil.copy2(src_child, dst_child)
            total_bytes += src_child.stat().st_size

    return total_bytes
