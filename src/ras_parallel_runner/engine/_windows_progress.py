"""Nonblocking, read-only Windows progress observer for HEC-RAS Computations dialogs.

When HEC-RAS runs a simulation without flushing its ``.bco##`` log file (leaving
``.bco##`` at 0 bytes mid-run), this module inspects the native Win32
``HEC-RAS Computations`` (``ThunderRT6FormDC``) dialog belonging to a specific
validated ``(pid, create_time)`` process and formats a single
:class:`~ras_parallel_runner.engine.progress_parser.ProgressParser`-compatible
progress line.

All Win32 operations are strictly read-only and time-bounded:

* Process identity is verified via ``psutil.Process(pid).create_time()`` before,
  during, and after inspection to prevent reading from reused PIDs.
* Cross-process control text reads use ``user32.SendMessageTimeoutW`` with
  ``WM_GETTEXT`` and ``SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT``, bounded by both a
  per-call timeout (30 ms) and a global wall-clock budget (150 ms).
* No window focus, activation, click, or mutating message is ever sent, and
  multiline computation logs are never read.
"""

from __future__ import annotations

import ctypes
import logging
import math
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import psutil

from ras_parallel_runner.engine.progress_parser import _SUBSTEP_STAGES, parse_hecras_datetime

logger = logging.getLogger(__name__)

# Win32 constants (read-only).
_WM_GETTEXT: int = 0x000D
_SMTO_ABORTIFHUNG: int = 0x0002
_SMTO_ERRORONEXIT: int = 0x0020
_SMTO_FLAGS: int = _SMTO_ABORTIFHUNG | _SMTO_ERRORONEXIT
_GWL_STYLE: int = -16
_ES_MULTILINE: int = 0x0004

# Bounded timeouts, buffer sizes, and enumeration caps.
_PER_CALL_TIMEOUT_MS: int = 30
_GLOBAL_BUDGET_S: float = 0.15
_CREATE_TIME_TOLERANCE_S: float = 0.05
_MAX_META_CHARS: int = 256
_MAX_WM_GETTEXT_CHARS: int = 128
_MAX_ENUM_TOP_WINDOWS: int = 4096
_MAX_ENUM_CHILD_WINDOWS: int = 512

# HEC-RAS native VB6 dialog classes & title.
_DIALOG_CLASS: str = "ThunderRT6FormDC"
_DIALOG_TITLE_PREFIX: str = "hec-ras computations"
_FRAME_CLASS: str = "ThunderRT6Frame"
_TEXTBOX_CLASS: str = "ThunderRT6TextBox"
_BUTTON_CLASS: str = "ThunderRT6CommandButton"

# Canonical stage pipeline order (for selecting active stage when multiple frames are visible).
_STAGE_ORDER: dict[str, int] = {
    "Geometry Preprocessor": 1,
    "Steady Flow Simulation": 2,
    "Unsteady Flow Simulation": 2,
    "Post-Processor": 3,
    "Floodplain Mapping": 4,
}

# Stage frame caption matchers (ordered so "unsteady" always precedes "steady").
_FRAME_STAGE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\b(?:floodplain\s+mapping|ras\s*mapper)\b", re.IGNORECASE),
        "Floodplain Mapping",
    ),
    (
        re.compile(r"\bpost[\s-]*(?:processor|processing)\b", re.IGNORECASE),
        "Post-Processor",
    ),
    (
        re.compile(r"\bunsteady\s+flow\b", re.IGNORECASE),
        "Unsteady Flow Simulation",
    ),
    (
        re.compile(r"\bsteady\s+flow\b", re.IGNORECASE),
        "Steady Flow Simulation",
    ),
    (
        re.compile(
            r"\b(?:write\s+geometry\s+information"
            r"|geometr(?:y|ic)\s+(?:pre)?processor"
            r"|2d\s+flow\s+area"
            r"|hydraulic\s+property\s+tables)\b",
            re.IGNORECASE,
        ),
        "Geometry Preprocessor",
    ),
)

# VB6 progress textbox initial GetWindowText identifiers (e.g. txtUnetProg, txtGeomProg,
# txtHtabProg, txtPostProcProg, txtMapProg).
_PROGRESS_IDENT_RE = re.compile(r"^txt[a-z0-9_]*prog$", re.IGNORECASE)

# Textbox initial GetWindowText identifiers that denote log/output dumps to skip.
_LOG_IDENT_KEYWORDS: tuple[str, ...] = (
    "log",
    "output",
    "message",
    "bco",
    "detail",
    "summary",
    "compmsg",
    "runtime",
)

# Strict fractional progress value [0.0, 1.0] (supports VB6 leading-dot and scientific notation).
_FRACTION_RE = re.compile(r"^\s*(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?\s*$")

# Strict snapshot button fallback caption: "Make Snapshot of Results (0-90%)".
_SNAPSHOT_BUTTON_PCT_RE = re.compile(
    r"make\s+snapshot\s+of\s+results\s*\(\s*0\s*%?\s*[-–]\s*(?P<pct>\d{1,3}(?:\.\d+)?)\s*%\s*\)",
    re.IGNORECASE,
)

# Strict simulation date & time matchers (for visible sibling textboxes).
_SIM_DATE_RE = re.compile(
    r"^(?P<day>\d{1,2})(?P<mon>JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)(?P<year>\d{4})$",
    re.IGNORECASE,
)
_SIM_TIME_RE = re.compile(r"^(?P<time>\d{2}:\d{2}(?::\d{2})?)$")
_COMBINED_SIM_DATETIME_RE = re.compile(
    r"^(?P<date>\d{1,2}(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\d{4})\s+"
    r"(?P<time>\d{2}:\d{2}(?::\d{2})?|\d{4})$",
    re.IGNORECASE,
)

_HAS_ALPHA_RE = re.compile(r"[A-Za-z]")
_COMPLETE_STATUS_RE = re.compile(
    r"\b(?:complete|completed|finished|done)\b",
    re.IGNORECASE,
)
_IDLE_STATUS_RE = re.compile(
    r"\b(?:waiting|not\s+started|pending|idle)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _ControlMeta:
    """Read-only metadata captured for a child control without cross-process messaging."""

    hwnd: int
    parent_hwnd: int
    class_name: str
    window_text: str
    visible: bool
    style: int


@dataclass(frozen=True)
class _StageEvidence:
    """Extracted progress evidence for a single visible stage frame.

    ``rank`` encodes selection priority: 3 = concrete active progress
    (in-progress fraction/snapshot or valid timestamp), 2 = active status text
    only, 1 = started or completed, 0 = no progress evidence.
    """

    stage: str
    frame_index: int
    progress_fraction: float | None = None
    snapshot_percent: float | None = None
    sim_date: str | None = None
    sim_time: str | None = None
    rank: int = 0


class _Win32BackendProtocol(Protocol):
    """Minimal read-only Win32 surface required by the progress observer."""

    def enum_top_windows(self) -> list[int]: ...

    def enum_child_windows(self, parent_hwnd: int) -> list[int]: ...

    def get_window_pid(self, hwnd: int) -> int | None: ...

    def get_class_name(self, hwnd: int) -> str: ...

    def get_window_text(self, hwnd: int) -> str: ...

    def is_window_visible(self, hwnd: int) -> bool: ...

    def get_parent(self, hwnd: int) -> int: ...

    def get_window_style(self, hwnd: int) -> int: ...

    def send_wm_gettext_timeout(
        self,
        hwnd: int,
        timeout_ms: int,
        max_chars: int = _MAX_WM_GETTEXT_CHARS,
    ) -> str | None: ...


class _Win32Backend:
    """Pure-ctypes read-only ``user32`` backend (Windows only)."""

    def __init__(self, user32: Any, wndenumproc_factory: Any) -> None:
        self._u32 = user32
        self._wndenumproc = wndenumproc_factory

    def enum_top_windows(self) -> list[int]:
        hwnds: list[int] = []

        def _callback(hwnd: int, _lparam: int) -> bool:
            try:
                hwnds.append(int(hwnd))
                return len(hwnds) < _MAX_ENUM_TOP_WINDOWS
            except Exception:
                return False

        proc = self._wndenumproc(_callback)
        self._u32.EnumWindows(proc, 0)
        return hwnds

    def enum_child_windows(self, parent_hwnd: int) -> list[int]:
        hwnds: list[int] = []

        def _callback(hwnd: int, _lparam: int) -> bool:
            try:
                hwnds.append(int(hwnd))
                return len(hwnds) < _MAX_ENUM_CHILD_WINDOWS
            except Exception:
                return False

        proc = self._wndenumproc(_callback)
        self._u32.EnumChildWindows(parent_hwnd, proc, 0)
        return hwnds

    def get_window_pid(self, hwnd: int) -> int | None:
        pid = ctypes.c_ulong(0)
        thread_id = self._u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not thread_id or pid.value == 0:
            return None
        return int(pid.value)

    def get_class_name(self, hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(_MAX_META_CHARS)
        copied = int(self._u32.GetClassNameW(hwnd, buf, _MAX_META_CHARS))
        if copied <= 0:
            return ""
        return buf.value[:copied]

    def get_window_text(self, hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(_MAX_META_CHARS)
        copied = int(self._u32.GetWindowTextW(hwnd, buf, _MAX_META_CHARS))
        if copied <= 0:
            return ""
        return buf.value[:copied]

    def is_window_visible(self, hwnd: int) -> bool:
        return bool(self._u32.IsWindowVisible(hwnd))

    def get_parent(self, hwnd: int) -> int:
        parent = self._u32.GetParent(hwnd)
        return int(parent) if parent else 0

    def get_window_style(self, hwnd: int) -> int:
        return int(self._u32.GetWindowLongW(hwnd, _GWL_STYLE))

    def send_wm_gettext_timeout(
        self,
        hwnd: int,
        timeout_ms: int,
        max_chars: int = _MAX_WM_GETTEXT_CHARS,
    ) -> str | None:
        if timeout_ms <= 0 or max_chars <= 1:
            return None

        buf = ctypes.create_unicode_buffer(max_chars)
        result = ctypes.c_size_t(0)
        ok = self._u32.SendMessageTimeoutW(
            hwnd,
            _WM_GETTEXT,
            max_chars,
            ctypes.cast(buf, ctypes.c_void_p),
            _SMTO_FLAGS,
            timeout_ms,
            ctypes.byref(result),
        )
        if not ok:
            return None

        copied = int(result.value)
        if copied <= 0:
            return ""
        return buf.value[: min(copied, max_chars - 1)]


def _load_default_backend() -> _Win32Backend | None:
    """Load and configure ``user32.dll`` function signatures on Windows."""
    if sys.platform != "win32":
        return None

    from ctypes import wintypes

    wndenumproc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    u32 = ctypes.WinDLL("user32", use_last_error=True)

    u32.EnumWindows.argtypes = [wndenumproc, wintypes.LPARAM]
    u32.EnumWindows.restype = wintypes.BOOL

    u32.EnumChildWindows.argtypes = [wintypes.HWND, wndenumproc, wintypes.LPARAM]
    u32.EnumChildWindows.restype = wintypes.BOOL

    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u32.GetWindowThreadProcessId.restype = wintypes.DWORD

    u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u32.GetClassNameW.restype = ctypes.c_int

    u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u32.GetWindowTextW.restype = ctypes.c_int

    u32.IsWindowVisible.argtypes = [wintypes.HWND]
    u32.IsWindowVisible.restype = wintypes.BOOL

    u32.GetParent.argtypes = [wintypes.HWND]
    u32.GetParent.restype = wintypes.HWND

    u32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    u32.GetWindowLongW.restype = wintypes.LONG

    u32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        ctypes.c_void_p,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    u32.SendMessageTimeoutW.restype = ctypes.c_ssize_t

    return _Win32Backend(u32, wndenumproc)


_DEFAULT_BACKEND: _Win32Backend | None = _load_default_backend()


def _verify_pid_identity(
    pid: int,
    expected_create_time: float,
    *,
    tolerance: float = _CREATE_TIME_TOLERANCE_S,
) -> bool:
    """Return True iff ``pid`` is alive and matches ``expected_create_time``."""
    try:
        actual = float(psutil.Process(pid).create_time())
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError, ValueError):
        return False
    return (
        math.isfinite(actual)
        and actual > 0.0
        and abs(actual - float(expected_create_time)) <= tolerance
    )


def _parse_fractional_progress(text: str | None) -> float | None:
    """Parse a VB6 fractional progress textbox value in ``[0.0, 1.0]``."""
    if text is None:
        return None
    stripped = text.strip()
    if not stripped or _FRACTION_RE.match(stripped) is None:
        return None
    try:
        value = float(stripped)
    except ValueError:
        return None
    return value if math.isfinite(value) and 0.0 <= value <= 1.0 else None


def _parse_snapshot_button_percent(caption: str) -> float | None:
    """Extract fallback percentage from ``Make Snapshot of Results (0-90%)``."""
    match = _SNAPSHOT_BUTTON_PCT_RE.search(caption.strip())
    if not match:
        return None
    try:
        value = float(match.group("pct"))
    except ValueError:
        return None
    return value if math.isfinite(value) and 0.0 <= value <= 100.0 else None


def _remaining_timeout_ms(
    deadline: float, per_call_timeout_ms: int, clock: Callable[[], float]
) -> int:
    remaining_ms = int((deadline - clock()) * 1000.0)
    return min(per_call_timeout_ms, remaining_ms) if remaining_ms > 0 else 0


def _find_computations_dialogs(
    backend: _Win32BackendProtocol,
    pid: int,
    *,
    deadline: float,
    clock: Callable[[], float],
) -> list[int]:
    """Return top-level ``HEC-RAS Computations`` dialog HWNDs belonging to ``pid``."""
    visible_matches: list[int] = []
    other_matches: list[int] = []

    for hwnd in backend.enum_top_windows():
        if clock() >= deadline:
            break
        if backend.get_window_pid(hwnd) != pid:
            continue
        if backend.get_class_name(hwnd) != _DIALOG_CLASS:
            continue
        if not backend.get_window_text(hwnd).strip().lower().startswith(_DIALOG_TITLE_PREFIX):
            continue
        if backend.is_window_visible(hwnd):
            visible_matches.append(hwnd)
        else:
            other_matches.append(hwnd)

    return visible_matches + other_matches


def _group_controls_by_visible_stage_frame(
    dialog_hwnd: int,
    controls: list[_ControlMeta],
) -> list[tuple[str, int, list[_ControlMeta]]]:
    """Group child controls under their enclosing visible recognized stage frame."""
    by_hwnd: dict[int, _ControlMeta] = {ctrl.hwnd: ctrl for ctrl in controls}

    stage_frames: dict[int, tuple[str, int, bool]] = {}
    visible_frame_order: list[int] = []
    for idx, ctrl in enumerate(controls):
        if ctrl.class_name != _FRAME_CLASS:
            continue
        caption = ctrl.window_text.strip()
        stage = next(
            (name for pat, name in _FRAME_STAGE_PATTERNS if caption and pat.search(caption)),
            None,
        )
        if stage is None:
            continue
        stage_frames[ctrl.hwnd] = (stage, idx, ctrl.visible)
        if ctrl.visible:
            visible_frame_order.append(ctrl.hwnd)

    if not visible_frame_order:
        return []

    grouped: dict[int, list[_ControlMeta]] = {hwnd: [] for hwnd in visible_frame_order}

    for ctrl in controls:
        if ctrl.hwnd in stage_frames:
            continue
        # Walk parent chain up to dialog_hwnd to find enclosing recognized stage frame.
        cur = ctrl.parent_hwnd
        visited: set[int] = {ctrl.hwnd}
        while cur and cur != dialog_hwnd and cur not in visited:
            visited.add(cur)
            if cur in stage_frames:
                _, _, frame_visible = stage_frames[cur]
                if frame_visible:
                    grouped[cur].append(ctrl)
                break
            parent_meta = by_hwnd.get(cur)
            if parent_meta is None:
                break
            cur = parent_meta.parent_hwnd

    return [
        (stage_frames[frame_hwnd][0], stage_frames[frame_hwnd][1], grouped[frame_hwnd])
        for frame_hwnd in visible_frame_order
    ]


def _resolve_progress_fraction(stage: str, progress_values: dict[str, float]) -> float | None:
    """Select the most representative progress fraction among a frame's ``txt*Prog`` controls."""
    if not progress_values:
        return None
    if stage == "Unsteady Flow Simulation" and "txtunetprog" in progress_values:
        return progress_values["txtunetprog"]

    if stage == "Post-Processor":
        return progress_values.get("txtpostprocprog", progress_values.get("txtpostprog"))
    if stage == "Geometry Preprocessor":
        # Only these geometry controls can describe its sub-steps. A completed
        # bar still helps rank the frame, but is not a live stage percentage.
        geometry_values = [
            progress_values[key] for key in ("txthtabprog", "txtgeomprog") if key in progress_values
        ]
        return next(
            (value for value in geometry_values if 0.0 < value < 1.0),
            max(geometry_values, default=None),
        )

    for val in progress_values.values():
        if 0.0 < val < 1.0:
            return val
    return next(iter(progress_values.values()))


def _inspect_stage_frame(
    backend: _Win32BackendProtocol,
    pid: int,
    stage: str,
    frame_index: int,
    children: list[_ControlMeta],
    *,
    deadline: float,
    per_call_timeout_ms: int,
    clock: Callable[[], float],
) -> _StageEvidence:
    """Inspect controls within one visible stage frame using bounded ``WM_GETTEXT``."""
    progress_values: dict[str, float] = {}
    snapshot_percent: float | None = None
    sim_date: str | None = None
    sim_time: str | None = None
    status_texts: list[str] = []

    # 1. Partition children in one pass: snapshot fallback button, progress boxes, sibling boxes.
    progress_controls: list[_ControlMeta] = []
    other_textboxes: list[_ControlMeta] = []
    for ctrl in children:
        if ctrl.class_name == _BUTTON_CLASS:
            if stage == "Unsteady Flow Simulation" and snapshot_percent is None and ctrl.visible:
                snapshot_percent = _parse_snapshot_button_percent(ctrl.window_text)
        elif ctrl.class_name == _TEXTBOX_CLASS:
            ident = ctrl.window_text.strip()
            if _PROGRESS_IDENT_RE.match(ident) is not None:
                progress_controls.append(ctrl)
            elif (
                ctrl.visible
                and not (ctrl.style & _ES_MULTILINE)
                and not any(kw in ident.lower() for kw in _LOG_IDENT_KEYWORDS)
            ):
                other_textboxes.append(ctrl)

    # 2. Read known progress textboxes (e.g. hidden txtUnetProg, txtGeomProg, txtHtabProg).
    for ctrl in progress_controls:
        timeout_ms = _remaining_timeout_ms(deadline, per_call_timeout_ms, clock)
        if timeout_ms <= 0:
            break
        if backend.get_window_pid(ctrl.hwnd) != pid:
            continue
        raw = backend.send_wm_gettext_timeout(ctrl.hwnd, timeout_ms, _MAX_WM_GETTEXT_CHARS)
        frac = _parse_fractional_progress(raw)
        if frac is not None:
            progress_values[ctrl.window_text.strip().lower()] = frac

    # 3. Read visible single-line sibling textboxes (date, time, short status).
    for ctrl in other_textboxes:
        timeout_ms = _remaining_timeout_ms(deadline, per_call_timeout_ms, clock)
        if timeout_ms <= 0:
            break
        if backend.get_window_pid(ctrl.hwnd) != pid:
            continue
        raw = backend.send_wm_gettext_timeout(ctrl.hwnd, timeout_ms, _MAX_WM_GETTEXT_CHARS)
        if raw is None:
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue

        if stage == "Unsteady Flow Simulation":
            if (match := _COMBINED_SIM_DATETIME_RE.match(cleaned)) is not None:
                date_part, time_part = match.group("date").upper(), match.group("time")
                if parse_hecras_datetime(date_part, time_part) is not None:
                    sim_date, sim_time = date_part, time_part
                    continue
            elif _SIM_DATE_RE.match(cleaned) is not None:
                if parse_hecras_datetime(cleaned, "00:00:00") is not None:
                    sim_date = cleaned.upper()
                    continue
            elif _SIM_TIME_RE.match(cleaned) is not None:
                if parse_hecras_datetime("01JAN2000", cleaned) is not None:
                    sim_time = cleaned
                    continue

        if _HAS_ALPHA_RE.search(cleaned) is not None:
            status_texts.append(cleaned)

    # Validate date+time pair together; discard partial/invalid pairs.
    if sim_date is None or sim_time is None or parse_hecras_datetime(sim_date, sim_time) is None:
        sim_date = None
        sim_time = None

    progress_fraction = _resolve_progress_fraction(stage, progress_values)
    has_timestamp = sim_date is not None and sim_time is not None
    status_complete = any(_COMPLETE_STATUS_RE.search(s) is not None for s in status_texts)
    status_active = any(
        _COMPLETE_STATUS_RE.search(s) is None and _IDLE_STATUS_RE.search(s) is None
        for s in status_texts
    )
    is_complete = (
        status_complete
        or (progress_fraction is not None and progress_fraction >= 1.0)
        or (
            progress_fraction is None and snapshot_percent is not None and snapshot_percent >= 100.0
        )
    )
    has_concrete_active = (
        has_timestamp
        or (progress_fraction is not None and 0.0 < progress_fraction < 1.0)
        or (
            progress_fraction is None
            and snapshot_percent is not None
            and 0.0 < snapshot_percent < 100.0
        )
    )
    if not is_complete and has_concrete_active:
        rank = 3
    elif not is_complete and status_active:
        rank = 2
    elif is_complete or (snapshot_percent is not None and snapshot_percent > 0.0):
        rank = 1
    else:
        rank = 0

    return _StageEvidence(
        stage=stage,
        frame_index=frame_index,
        progress_fraction=progress_fraction,
        snapshot_percent=snapshot_percent,
        sim_date=sim_date,
        sim_time=sim_time,
        rank=rank,
    )


def _select_active_stage(evidences: list[_StageEvidence]) -> _StageEvidence | None:
    """Choose the currently active stage from all visible recognized stage frames."""
    if not evidences:
        return None
    best = max(
        evidences,
        key=lambda ev: (ev.rank, _STAGE_ORDER.get(ev.stage, 0), ev.frame_index),
    )
    # Report a lone visible stage even with rank 0; with multiple frames and zero
    # evidence, return None instead of guessing.
    return best if best.rank > 0 or len(evidences) == 1 else None


def _format_stage_line(evidence: _StageEvidence) -> str:
    """Format a single ``ProgressParser``-compatible progress line."""
    stage = evidence.stage

    # Steady flow progress is always indeterminate.
    if stage == "Steady Flow Simulation":
        return stage
    if stage in _SUBSTEP_STAGES:
        fraction = evidence.progress_fraction
        if evidence.rank == 3 and fraction is not None:
            return f"{stage} {min(99.9, fraction * 100.0):.1f}%"
        return stage

    parts: list[str] = [stage]

    has_timestamp = evidence.sim_date is not None and evidence.sim_time is not None
    if stage == "Unsteady Flow Simulation" and has_timestamp:
        parts.append(f"{evidence.sim_date} {evidence.sim_time}")

    pct: float | None = None
    if evidence.progress_fraction is not None:
        if evidence.progress_fraction > 0.0 or has_timestamp:
            pct = evidence.progress_fraction * 100.0
    elif stage == "Unsteady Flow Simulation" and evidence.snapshot_percent is not None:
        if evidence.snapshot_percent > 0.0 or has_timestamp:
            pct = evidence.snapshot_percent

    if pct is not None:
        clamped = max(0.0, min(100.0, pct))
        parts.append(f"{clamped:.1f}%")

    return " ".join(parts)


def _read_solver_progress_impl(
    pid: int,
    create_time: float,
    *,
    backend: _Win32BackendProtocol,
    pid_verifier: Callable[[int, float], bool] = _verify_pid_identity,
    clock: Callable[[], float] = time.monotonic,
    per_call_timeout_ms: int = _PER_CALL_TIMEOUT_MS,
    global_budget_s: float = _GLOBAL_BUDGET_S,
) -> str | None:
    if (
        isinstance(pid, bool)
        or not isinstance(pid, int)
        or pid <= 0
        or isinstance(create_time, bool)
        or not isinstance(create_time, (int, float))
        or not math.isfinite(float(create_time))
        or float(create_time) <= 0.0
        or isinstance(per_call_timeout_ms, bool)
        or per_call_timeout_ms <= 0
        or isinstance(global_budget_s, bool)
        or not math.isfinite(global_budget_s)
        or global_budget_s <= 0.0
    ):
        return None

    expected_ct = float(create_time)
    deadline = clock() + global_budget_s

    # 1. Verify PID ownership before enumerating windows.
    if not pid_verifier(pid, expected_ct):
        return None

    dialogs = _find_computations_dialogs(backend, pid, deadline=deadline, clock=clock)
    if not dialogs:
        return None

    # 2. Revalidate PID ownership before inspecting child controls.
    if not pid_verifier(pid, expected_ct):
        return None

    for dialog_hwnd in dialogs:
        if clock() >= deadline:
            break
        if backend.get_window_pid(dialog_hwnd) != pid:
            continue

        child_hwnds = backend.enum_child_windows(dialog_hwnd)
        if not child_hwnds:
            continue

        controls: list[_ControlMeta] = []
        for child_hwnd in child_hwnds:
            if clock() >= deadline:
                break
            if backend.get_window_pid(child_hwnd) != pid:
                continue
            controls.append(
                _ControlMeta(
                    hwnd=child_hwnd,
                    parent_hwnd=backend.get_parent(child_hwnd),
                    class_name=backend.get_class_name(child_hwnd),
                    window_text=backend.get_window_text(child_hwnd),
                    visible=backend.is_window_visible(child_hwnd),
                    style=backend.get_window_style(child_hwnd),
                )
            )

        visible_frames = _group_controls_by_visible_stage_frame(dialog_hwnd, controls)
        if not visible_frames:
            continue

        evidences: list[_StageEvidence] = []
        for stage, frame_index, frame_children in visible_frames:
            if clock() >= deadline:
                break
            evidences.append(
                _inspect_stage_frame(
                    backend,
                    pid,
                    stage,
                    frame_index,
                    frame_children,
                    deadline=deadline,
                    per_call_timeout_ms=per_call_timeout_ms,
                    clock=clock,
                )
            )

        # 3. Revalidate PID identity after cross-process reads before returning data.
        if not pid_verifier(pid, expected_ct):
            return None

        selected = _select_active_stage(evidences)
        if selected is not None:
            return _format_stage_line(selected)

    return None


def read_solver_progress(pid: int, create_time: float) -> str | None:
    """Read a single ``ProgressParser``-compatible progress line from a HEC-RAS PID.

    Inspects the native ``HEC-RAS Computations`` (``ThunderRT6FormDC``) dialog
    owned by ``pid`` after validating ``psutil.Process(pid).create_time()``
    against ``create_time``. Returns ``None`` on non-Windows platforms, when
    the process identity does not match, when no dialog/progress evidence is
    available, or when Win32 calls time out.
    """
    if sys.platform != "win32" or _DEFAULT_BACKEND is None:
        return None
    try:
        return _read_solver_progress_impl(pid, create_time, backend=_DEFAULT_BACKEND)
    except Exception:
        logger.debug("Windows solver progress observation failed for pid=%s", pid, exc_info=True)
        return None
