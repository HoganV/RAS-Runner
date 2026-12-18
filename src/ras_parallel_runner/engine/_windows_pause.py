"""Control the native Pause/Resume button of one owned HEC-RAS launcher."""

from __future__ import annotations

import ctypes
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import psutil

from ras_parallel_runner.engine import _windows_progress as win
from ras_parallel_runner.engine._pause_state import SolverState

_DIALOG_TITLE = "HEC-RAS Computations"
_BM_CLICK = 0x00F5
_CLICK_TIMEOUT_MS = 100
# Concurrent VB6 button activations across dialogs can silently drop clicks.
# Never block a supervisor (or its cancellation path) behind another window.
_CLICK_LOCK = threading.Lock()
_ACK_GRACE_SECONDS = 0.8
_MAX_SENDS = 4
_COMPUTE_IMAGES = {
    "rasprocess.exe",
    "rasgeompreprocess.exe",
    "rassteady.exe",
    "rasunsteady.exe",
    "rasquasirvsm.exe",
    "rasquasisediment.exe",
    "rasunsteadysediment.exe",
    "raswaterquality.exe",
}


@dataclass(frozen=True)
class _Target:
    dialog: int
    button: int
    pid: int
    created: float


@dataclass
class _Command:
    pause: bool
    retry_after: float
    unchanged_reads: int = 0


class _PauseBackend(win._Win32Backend):
    """Reuse the progress observer's bindings and add bounded button activation."""

    def is_window_enabled(self, hwnd: int) -> bool:
        return bool(self._u32.IsWindowEnabled(hwnd))

    def click(self, hwnd: int) -> bool:
        result = ctypes.c_size_t()
        sent = self._u32.SendMessageTimeoutW(
            hwnd, _BM_CLICK, 0, None, win._SMTO_FLAGS, _CLICK_TIMEOUT_MS, ctypes.byref(result)
        )
        return bool(sent)  # Delivery only; the button's return value is not an acknowledgment.


def _load_backend() -> _PauseBackend | None:
    read_only = win._DEFAULT_BACKEND
    if read_only is None:
        return None

    from ctypes import wintypes

    user32 = read_only._u32
    user32.IsWindowEnabled.argtypes = [wintypes.HWND]
    user32.IsWindowEnabled.restype = wintypes.BOOL
    return _PauseBackend(user32, read_only._wndenumproc)


_BACKEND = _load_backend()


class SolverPause:
    """Reconcile a pause request from the supervisor for a single solver launch."""

    def __init__(self, pid: int, create_time: float, owns_pid: Callable[[int], bool]) -> None:
        self._pid = pid
        self._create_time = create_time
        self._owns_pid = owns_pid
        self._child: psutil.Process | None = None
        self._target: _Target | None = None
        self._request = (False, 0)
        self._pending: _Command | None = None
        self._attempts = 0
        self._owned = False
        self._paused_on: tuple[bool, int] | None = None
        self._manual_resume = False
        self._cpu: float | None = None
        self._quiet_since = 0.0

    def _authorized(self) -> bool:
        return (
            self._pid > 0
            and win._verify_pid_identity(self._pid, self._create_time, tolerance=0.0)
            and self._owns_pid(self._pid)
        )

    def _is_dialog(self, backend: _PauseBackend, hwnd: int) -> bool:
        return (
            backend.get_window_pid(hwnd) == self._pid
            and backend.get_class_name(hwnd) == win._DIALOG_CLASS
            and backend.get_window_text(hwnd) == _DIALOG_TITLE
            and backend.is_window_visible(hwnd)
            and backend.is_window_enabled(hwnd)
        )

    def _is_button(self, backend: _PauseBackend, dialog: int, hwnd: int) -> bool:
        return (
            backend.get_window_pid(hwnd) == self._pid
            and backend.get_parent(hwnd) == dialog
            and backend.get_class_name(hwnd) == win._BUTTON_CLASS
            and backend.is_window_visible(hwnd)
            and backend.is_window_enabled(hwnd)
        )

    def _find_button(
        self, backend: _PauseBackend, deadline: float
    ) -> tuple[tuple[int, int], str] | None:
        match = None
        dialogs = backend.enum_top_windows()
        if len(dialogs) >= win._MAX_ENUM_TOP_WINDOWS:
            return None  # A truncated scan cannot establish uniqueness.
        for dialog in dialogs:
            if time.monotonic() >= deadline:
                return None
            if not self._is_dialog(backend, dialog):
                continue
            buttons = backend.enum_child_windows(dialog)
            if len(buttons) >= win._MAX_ENUM_CHILD_WINDOWS:
                return None
            for button in buttons:
                if time.monotonic() >= deadline:
                    return None
                if not self._is_button(backend, dialog, button):
                    continue
                caption = _read_caption(backend, button, deadline)
                if caption is None:
                    return None  # An unreadable button could be another match.
                if caption in ("Pause", "Resume"):
                    if match is not None:
                        return None
                    match = ((dialog, button), caption)
        return match

    def _compute_child(self, *, refresh: bool) -> psutil.Process | None:
        # Ras.exe stays responsive while it suspends the current computation
        # child. Plot drivers, console hosts, etc. keep running throughout.
        if refresh or self._child is None or not self._child.is_running():
            children = [
                p
                for p in psutil.Process(self._pid).children()
                if p.name().casefold() in _COMPUTE_IMAGES
            ]
            self._child = children[0] if len(children) == 1 else None
        return self._child

    def _revalidate(
        self, backend: _PauseBackend, target: _Target, caption: str, deadline: float
    ) -> bool:
        # The window, button or process can disappear or be replaced during WM_GETTEXT.
        return (
            self._is_dialog(backend, target.dialog)
            and self._is_button(backend, target.dialog, target.button)
            and _read_caption(backend, target.button, deadline) == caption
            and self._is_dialog(backend, target.dialog)
            and self._is_button(backend, target.dialog, target.button)
            and win._verify_pid_identity(target.pid, target.created, tolerance=0.0)
            and self._owns_pid(target.pid)
            and self._authorized()
            and time.monotonic() < deadline
        )

    def _matches_process(self, child: psutil.Process, paused: bool, now: float) -> bool:
        times = child.cpu_times()
        cpu = times.user + times.system
        advanced = self._cpu is not None and cpu > self._cpu
        if self._cpu != cpu or not paused:
            self._quiet_since = now
            self._cpu = cpu
        if (
            advanced
            and not paused
            and not self._request[0]
            and self._paused_on is None
            and self._pending is None
        ):
            return True  # Avoid a system-wide thread snapshot on the running hot path.
        status = child.status()
        if not paused:
            # A helper thread alone is not evidence of resumed work.
            if self._paused_on is not None and child.name().casefold() == "rasprocess.exe":
                return advanced and status == psutil.STATUS_RUNNING
            return status == psutil.STATUS_RUNNING
        if status == psutil.STATUS_STOPPED:
            return True
        # The managed geometry writer can retain unsuspended helper threads.
        # Require both Resume and sustained CPU quiescence in that case. Never
        # infer a pause from inactivity alone or from a stale hydraulic clock.
        return (
            status == psutil.STATUS_RUNNING
            and child.name().casefold() == "rasprocess.exe"
            and now - self._quiet_since >= _ACK_GRACE_SECONDS
        )

    def update(
        self,
        requested: bool,
        *,
        generation: int = 0,
        can_click: Callable[[], bool] = lambda: True,
    ) -> SolverState:
        """Observe every launch, including manual pauses when the queue is open."""
        if self._request != (requested, generation):
            self._request = (requested, generation)
            self._manual_resume = False
            self._attempts = 0

        try:
            state = self._observe(requested, can_click)
        except (psutil.Error, OSError):
            state = SolverState.UNAVAILABLE
        if state in (SolverState.UNAVAILABLE, SolverState.CONFLICT):
            if self._pending is not None:
                self._pending.unchanged_reads = 0
            # A release may race a just-sent pause while the dialog is
            # unreadable. That is not the same as an idle, absent dialog.
            if not requested and (self._pending is not None or self._owned):
                return SolverState.CONFLICT
        return state

    def _observe(self, requested: bool, can_click: Callable[[], bool]) -> SolverState:
        backend = _BACKEND
        if backend is None or not self._authorized():
            return SolverState.UNAVAILABLE

        deadline = time.monotonic() + win._GLOBAL_BUDGET_S
        found = self._find_button(backend, deadline)
        if found is None:
            return SolverState.UNAVAILABLE
        (dialog, button), caption = found
        paused = caption == "Resume"
        # A cached process may overlap the next stage during handoff. Refresh
        # on every transition and before a potential toggle, including retries.
        may_toggle = (
            paused != requested
            and (self._owned or not paused)
            and not self._manual_resume
            and self._attempts < _MAX_SENDS
        )
        was_paused = self._paused_on is not None
        child = self._compute_child(refresh=paused != was_paused or may_toggle)
        if child is None:
            # A visible Resume button with no unique computation is ambiguous,
            # unlike an absent dialog during startup. Do not report running.
            return SolverState.CONFLICT if paused else SolverState.UNAVAILABLE
        target = _Target(dialog, button, child.pid, child.create_time())
        if target != self._target:
            # Neither a replacement button nor a subsequent stage inherits
            # a pending toggle or permission to release a previous pause.
            self._target = target
            self._pending = None
            self._attempts = 0
            self._owned = False
            self._paused_on = None
            self._cpu = None
        agrees = self._matches_process(child, paused, time.monotonic())
        if not self._revalidate(backend, target, caption, deadline):
            return SolverState.UNAVAILABLE
        if not agrees:
            return SolverState.CONFLICT

        state = self._reconcile(paused, requested)
        if state is not None:
            return state
        return self._dispatch(backend, target, child, requested, deadline, can_click)

    def _reconcile(self, paused: bool, requested: bool) -> SolverState | None:
        """Return our observation, or None if a toggle is now warranted."""
        pending = self._pending
        if pending is not None:
            if paused == pending.pause:
                self._owned = paused
                self._attempts = 0
            else:
                # A timeout may still deliver. Require fresh, matching evidence
                # after a grace period before retrying or retiring a stale send.
                pending.unchanged_reads += 1
                if pending.unchanged_reads < 2 or time.monotonic() < pending.retry_after:
                    return SolverState.PENDING
            self._pending = None
        elif self._paused_on is not None and not paused:
            # Compare with the last actual pause, even if the first scan of a
            # new hold was inconclusive. Manual Resume wins only for that hold.
            self._owned = False
            self._manual_resume = requested and self._paused_on == self._request
        self._paused_on = self._request if paused else None

        if paused and not self._owned:
            return SolverState.MANUAL_PAUSE
        if not paused and self._manual_resume:
            return SolverState.MANUAL_RESUME
        if paused == requested or self._attempts >= _MAX_SENDS:
            return SolverState.PAUSED if paused else SolverState.RUNNING
        return None

    def _dispatch(
        self,
        backend: _PauseBackend,
        target: _Target,
        child: psutil.Process,
        requested: bool,
        deadline: float,
        can_click: Callable[[], bool],
    ) -> SolverState:
        if not _CLICK_LOCK.acquire(blocking=False):
            return SolverState.PENDING
        try:
            # BM_CLICK is a toggle, not an idempotent command. Check the
            # caption, target and latest batch intent again right at dispatch.
            caption = "Pause" if requested else "Resume"
            if not self._revalidate(backend, target, caption, deadline) or not can_click():
                return SolverState.UNAVAILABLE
            self._pending = _Command(requested, time.monotonic() + _ACK_GRACE_SECONDS)
            self._attempts += 1
            sent = backend.click(target.button)
        finally:
            _CLICK_LOCK.release()
        if not sent:
            self._pending.retry_after += _ACK_GRACE_SECONDS
        else:
            # Capture fast acknowledgments before a subsequent manual click
            # can reverse them. Still publish only on a fresh supervisor scan.
            expected = "Resume" if requested else "Pause"
            try:
                if self._revalidate(backend, target, expected, deadline) and self._matches_process(
                    child, requested, time.monotonic()
                ):
                    self._owned = requested
                    self._paused_on = self._request if requested else None
                    self._pending = None
                    self._attempts = 0
            except (psutil.Error, OSError):
                pass  # The next poll resolves a possible stage handoff.
        return SolverState.PENDING


def _read_caption(backend: _PauseBackend, hwnd: int, deadline: float) -> str | None:
    timeout_ms = win._remaining_timeout_ms(deadline, win._PER_CALL_TIMEOUT_MS, time.monotonic)
    if timeout_ms <= 0:
        return None
    return backend.send_wm_gettext_timeout(hwnd, timeout_ms)
