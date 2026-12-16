"""Control the native Pause/Resume button of one owned HEC-RAS launcher."""

from __future__ import annotations

import ctypes
import time
from collections.abc import Callable

from ras_parallel_runner.engine import _windows_progress as win

_DIALOG_TITLE = "HEC-RAS Computations"
_BM_CLICK = 0x00F5
_CLICK_TIMEOUT_MS = 100


class _PauseBackend(win._Win32Backend):
    """Reuse the progress observer's bindings and add bounded button activation."""

    def is_window_enabled(self, hwnd: int) -> bool:
        return bool(self._u32.IsWindowEnabled(hwnd))

    def click(self, hwnd: int) -> None:
        result = ctypes.c_size_t()
        self._u32.SendMessageTimeoutW(
            hwnd, _BM_CLICK, 0, None, win._SMTO_FLAGS, _CLICK_TIMEOUT_MS, ctypes.byref(result)
        )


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
        self._target: tuple[int, int] | None = None
        self._awaiting: str | None = None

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

    def update(self, requested: bool) -> bool | None:
        """Return True for a confirmed pause, False when idle or resumed, or None while unsure."""
        if not requested and self._target is None:
            return False

        backend = _BACKEND
        if backend is None or not self._authorized():
            return None

        deadline = time.monotonic() + win._GLOBAL_BUDGET_S
        found = self._find_button(backend, deadline)
        if found is None:
            return None
        target, caption = found
        dialog, button = target
        if self._target is not None and target != self._target:
            return None  # A replacement dialog/control does not inherit our pause.

        # Re-read the selected caption after enumeration, then revalidate ownership
        # and control metadata before using it to confirm or send a command.
        if (
            not self._is_dialog(backend, dialog)
            or not self._is_button(backend, dialog, button)
            or _read_caption(backend, button, deadline) != caption
            or not self._is_dialog(backend, dialog)
            or not self._is_button(backend, dialog, button)
            or not self._authorized()
            or time.monotonic() >= deadline
        ):
            return None

        if self._awaiting is not None:
            if caption != self._awaiting:
                return None
            self._awaiting = None

        if caption == "Pause":
            self._target = None
            if not requested:
                return False
        elif self._target is None:
            return None  # Resume without an authorized pause may be a manual pause.
        elif requested:
            return True

        # A send can time out after delivery. Record it before sending and wait for
        # the opposite caption even if the request changes while it is in flight.
        self._target = target
        self._awaiting = "Resume" if caption == "Pause" else "Pause"
        backend.click(button)
        return None


def _read_caption(backend: _PauseBackend, hwnd: int, deadline: float) -> str | None:
    timeout_ms = win._remaining_timeout_ms(deadline, win._PER_CALL_TIMEOUT_MS, time.monotonic)
    if timeout_ms <= 0:
        return None
    return backend.send_wm_gettext_timeout(hwnd, timeout_ms)
