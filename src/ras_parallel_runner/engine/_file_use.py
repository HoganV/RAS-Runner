"""Non-destructive Windows probes for in-place publication."""

from __future__ import annotations

import ctypes
import logging
import sys
from ctypes import wintypes
from pathlib import Path

import psutil

from ras_parallel_runner.engine._workspace_fs import _is_sharing_lock_error

logger = logging.getLogger(__name__)

_DELETE = 0x00010000
_FILE_SHARE_READ = 0x00000001
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000


def is_file_write_locked(path: Path) -> bool:
    """Test write AND replacement sharing. Propagate access/ACL failures separately."""
    if sys.platform != "win32":
        return False

    import _winapi

    # A viewer can share read/write but omit FILE_SHARE_DELETE, blocking os.replace.
    # Request DELETE access, never DELETE_ON_CLOSE. No file is created or modified.
    try:
        handle = _winapi.CreateFile(
            str(path), _winapi.GENERIC_WRITE | _DELETE, _FILE_SHARE_READ, 0,
            _winapi.OPEN_EXISTING, _FILE_FLAG_OPEN_REPARSE_POINT, 0,
        )
    except FileNotFoundError:
        return False
    except OSError as exc:
        if _is_sharing_lock_error(exc):
            return True
        raise
    _winapi.CloseHandle(handle)
    return False


def ras_file_users(paths: set[Path]) -> dict[Path, set[str]]:
    """Find live RAS handles, even when shared. Titles and launch arguments can be stale."""
    users: dict[Path, set[str]] = {}
    if sys.platform != "win32":
        return users
    try:
        for proc in psutil.process_iter(["name"]):
            name = proc.info["name"] or ""
            if name.casefold() not in {"ras.exe", "rasmapper.exe"}:
                continue
            try:
                for entry in proc.open_files():
                    path = Path(entry.path)
                    if path in paths:
                        users.setdefault(path, set()).add(f"{name} (PID {proc.pid})")
            except (OSError, psutil.Error) as exc:
                logger.debug("Cannot inspect %s handles: %s", name, exc)
    except (OSError, psutil.Error) as exc:
        logger.debug("Cannot enumerate RAS processes: %s", exc)
    return users


class _RmUniqueProcess(ctypes.Structure):
    _fields_ = [("pid", wintypes.DWORD), ("started", wintypes.FILETIME)]


class _RmProcessInfo(ctypes.Structure):
    _fields_ = [
        ("process", _RmUniqueProcess),
        ("app", wintypes.WCHAR * 256),
        ("service", wintypes.WCHAR * 64),
        ("type", wintypes.UINT),
        ("status", wintypes.ULONG),
        ("session", wintypes.DWORD),
        ("restartable", wintypes.BOOL),
    ]


def locking_applications(paths: list[Path]) -> list[str]:
    """Ask Restart Manager for users of the blocked files only. Never request shutdown."""
    if sys.platform != "win32" or not paths:
        return []
    try:
        rm = ctypes.WinDLL("rstrtmgr.dll")
        rm.RmStartSession.argtypes = [wintypes.LPDWORD, wintypes.DWORD, wintypes.LPWSTR]
        rm.RmRegisterResources.argtypes = [
            wintypes.DWORD, wintypes.UINT, ctypes.POINTER(wintypes.LPCWSTR),
            wintypes.UINT, ctypes.POINTER(_RmUniqueProcess),
            wintypes.UINT, ctypes.POINTER(wintypes.LPCWSTR),
        ]
        rm.RmGetList.argtypes = [
            wintypes.DWORD, wintypes.PUINT, wintypes.PUINT,
            ctypes.POINTER(_RmProcessInfo), wintypes.LPDWORD,
        ]
        rm.RmEndSession.argtypes = [wintypes.DWORD]
        session = wintypes.DWORD()
        key = ctypes.create_unicode_buffer(33)
        if error := rm.RmStartSession(ctypes.byref(session), 0, key):
            raise ctypes.WinError(error)
        try:
            files = (wintypes.LPCWSTR * len(paths))(*(str(path) for path in paths))
            if error := rm.RmRegisterResources(session, len(files), files, 0, None, 0, None):
                raise ctypes.WinError(error)
            needed, count, reason = wintypes.UINT(), wintypes.UINT(8), wintypes.DWORD()
            for _ in range(3):
                entries = (_RmProcessInfo * count.value)()
                error = rm.RmGetList(
                    session, ctypes.byref(needed), ctypes.byref(count),
                    entries, ctypes.byref(reason),
                )
                if error == 234:  # ERROR_MORE_DATA: the process list can grow between calls.
                    count.value = needed.value
                    continue
                if error:
                    raise ctypes.WinError(error)
                return sorted(
                    f"{item.app or 'Process'} (PID {item.process.pid})"
                    for item in entries[:count.value]
                )
        finally:
            rm.RmEndSession(session)
    except (AttributeError, OSError) as exc:
        # The sharing probe is authoritative even if the owner cannot be identified.
        logger.debug("Cannot identify applications using locked outputs: %s", exc)
    return []
