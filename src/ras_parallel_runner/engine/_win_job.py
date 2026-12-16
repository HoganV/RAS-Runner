"""Windows Job Object wrapper for deterministic worker process-tree isolation."""

from __future__ import annotations

import ctypes
import logging
import sys
from ctypes import wintypes
from types import TracebackType

logger = logging.getLogger(__name__)

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_ASSIGN_PROCESS_ACCESS = _PROCESS_SET_QUOTA | _PROCESS_TERMINATE | _SYNCHRONIZE


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _load_kernel32() -> ctypes.WinDLL | None:
    if sys.platform != "win32":
        return None

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k32.CreateJobObjectW.restype = wintypes.HANDLE

    k32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    k32.SetInformationJobObject.restype = wintypes.BOOL

    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE

    k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k32.AssignProcessToJobObject.restype = wintypes.BOOL

    k32.IsProcessInJob.argtypes = [
        wintypes.HANDLE,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.BOOL),
    ]
    k32.IsProcessInJob.restype = wintypes.BOOL

    k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k32.TerminateJobObject.restype = wintypes.BOOL

    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    return k32


_KERNEL32 = _load_kernel32()


class WindowsJobObject:
    """Owns an unnamed Windows Job Object configured with KILL_ON_JOB_CLOSE.

    Assigning a spawned worker process to this Job Object ensures that every
    descendant process it spawns (e.g. ``Ras.exe``, ``RasGeomPreprocess.exe``,
    ``RasUnsteady.exe``, ``RasSteady.exe``) inherits the job membership and is
    atomically terminated by :meth:`terminate` or when the job handle closes —
    without ever touching unrelated processes or other worker slots.
    """

    def __init__(self) -> None:
        self._handle: int | None = None
        self._assigned: bool = False

        if _KERNEL32 is None:
            return

        handle = _KERNEL32.CreateJobObjectW(None, None)
        if not handle:
            err = ctypes.get_last_error()
            raise OSError(err, f"CreateJobObjectW failed (WinError {err})")

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _KERNEL32.SetInformationJobObject(
            handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            err = ctypes.get_last_error()
            _KERNEL32.CloseHandle(handle)
            raise OSError(err, f"SetInformationJobObject failed (WinError {err})")

        self._handle = int(handle)

    @property
    def is_active(self) -> bool:
        """Return True if a live Windows Job Object handle is open."""
        return self._handle is not None

    @property
    def has_assigned_process(self) -> bool:
        """Return True once at least one process was successfully assigned."""
        return self._assigned

    def assign_pid(self, pid: int) -> bool:
        """Assign ``pid`` (and its future child processes) to this Job Object."""
        if _KERNEL32 is None or self._handle is None or pid <= 0:
            return False

        proc_handle = _KERNEL32.OpenProcess(_ASSIGN_PROCESS_ACCESS, False, pid)
        if not proc_handle:
            err = ctypes.get_last_error()
            logger.warning("OpenProcess failed for pid=%s (WinError %s)", pid, err)
            return False

        try:
            ok = _KERNEL32.AssignProcessToJobObject(self._handle, proc_handle)
            if not ok:
                err = ctypes.get_last_error()
                logger.warning(
                    "AssignProcessToJobObject failed for pid=%s (WinError %s)",
                    pid,
                    err,
                )
                return False
            self._assigned = True
            return True
        finally:
            _KERNEL32.CloseHandle(proc_handle)

    def contains_pid(self, pid: int) -> bool:
        """Check membership in this specific job with one process-handle query."""
        job_handle = self._handle
        if (
            _KERNEL32 is None
            or job_handle is None
            or isinstance(pid, bool)
            or not isinstance(pid, int)
            or not 0 < pid <= 0xFFFFFFFF
        ):
            return False

        proc_handle = _KERNEL32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not proc_handle:
            return False
        try:
            in_job = wintypes.BOOL()
            return bool(
                _KERNEL32.IsProcessInJob(proc_handle, job_handle, ctypes.byref(in_job))
                and in_job.value
            )
        finally:
            _KERNEL32.CloseHandle(proc_handle)

    def terminate(self, exit_code: int = 1) -> bool:
        """Terminate all processes currently belonging to this Job Object."""
        if _KERNEL32 is None or self._handle is None:
            return False

        ok = _KERNEL32.TerminateJobObject(self._handle, exit_code)
        if not ok:
            err = ctypes.get_last_error()
            logger.debug("TerminateJobObject returned False (WinError %s)", err)
            return False
        return True

    def close(self) -> None:
        """Close the Job Object handle (terminating remaining processes via KILL_ON_JOB_CLOSE)."""
        if _KERNEL32 is None or self._handle is None:
            return

        handle = self._handle
        self._handle = None
        _KERNEL32.CloseHandle(handle)

    def __enter__(self) -> WindowsJobObject:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.close()
