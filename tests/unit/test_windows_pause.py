"""Exercise the native pause controller with a fake Win32 backend."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest

from ras_parallel_runner.engine import _windows_pause as pause

PID = 1024
CREATED = 1234.5
DIALOG = 10
PAUSE = 11
STOP = 12
SNAPSHOT = 13


@dataclass
class Window:
    class_name: str
    text: str | None
    parent: int = 0
    pid: int = PID
    visible: bool = True
    enabled: bool = True


class FakeBackend:
    def __init__(self) -> None:
        self.windows = {
            DIALOG: Window("ThunderRT6FormDC", "HEC-RAS Computations"),
            PAUSE: Window("ThunderRT6CommandButton", "Pause", DIALOG),
            STOP: Window("ThunderRT6CommandButton", "Stop", DIALOG),
            SNAPSHOT: Window("ThunderRT6CommandButton", "Make Snapshot of Results", DIALOG),
        }
        self.scans = 0
        self.reads: list[int] = []
        self.clicks: list[tuple[int, str | None]] = []
        self.after_read: Callable[[int], None] = lambda _hwnd: None
        self.create_time = CREATED
        self.owned = True

    def enum_top_windows(self) -> list[int]:
        self.scans += 1
        return [hwnd for hwnd, window in self.windows.items() if not window.parent]

    def enum_child_windows(self, parent: int) -> list[int]:
        # Like EnumChildWindows, include descendants, not just immediate children.
        def is_descendant(window: Window) -> bool:
            while window.parent:
                if window.parent == parent:
                    return True
                window = self.windows[window.parent]
            return False

        return [hwnd for hwnd, window in self.windows.items() if is_descendant(window)]

    def get_window_pid(self, hwnd: int) -> int | None:
        window = self.windows.get(hwnd)
        return window.pid if window is not None else None

    def get_class_name(self, hwnd: int) -> str:
        return self.windows[hwnd].class_name

    def get_window_text(self, hwnd: int) -> str:
        return self.windows[hwnd].text or ""

    def get_parent(self, hwnd: int) -> int:
        return self.windows[hwnd].parent

    def is_window_enabled(self, hwnd: int) -> bool:
        return self.windows[hwnd].enabled

    def is_window_visible(self, hwnd: int) -> bool:
        return self.windows[hwnd].visible

    def send_wm_gettext_timeout(self, hwnd: int, timeout_ms: int) -> str | None:
        assert 0 < timeout_ms <= 30
        self.reads.append(hwnd)
        text = self.windows[hwnd].text
        self.after_read(hwnd)
        return text

    def click(self, hwnd: int) -> None:
        # Do not change the caption here: a delivered message can acknowledge later.
        self.clicks.append((hwnd, self.windows[hwnd].text))


@pytest.fixture
def solver(monkeypatch: pytest.MonkeyPatch) -> tuple[pause.SolverPause, FakeBackend]:
    backend = FakeBackend()
    monkeypatch.setattr(pause, "_BACKEND", backend)
    monkeypatch.setattr(
        pause.win.psutil,
        "Process",
        lambda _pid: SimpleNamespace(create_time=lambda: backend.create_time),
    )
    controller = pause.SolverPause(PID, CREATED, lambda pid: backend.owned and pid == PID)
    return controller, backend


def test_only_exact_owned_direct_child_is_clicked(solver):
    controller, backend = solver
    backend.windows[20] = replace(backend.windows[DIALOG], pid=PID + 1)
    backend.windows[21] = replace(backend.windows[PAUSE], parent=20, pid=PID + 1)
    backend.windows[22] = replace(backend.windows[DIALOG], text="HEC-RAS Computations Preview")
    backend.windows[23] = replace(backend.windows[PAUSE], parent=22)
    backend.windows[24] = replace(backend.windows[DIALOG], class_name="OtherForm")
    backend.windows[25] = replace(backend.windows[PAUSE], parent=24)
    backend.windows[30] = Window("ThunderRT6Frame", "", DIALOG)
    backend.windows[31] = replace(backend.windows[PAUSE], parent=30)
    backend.windows[32] = replace(backend.windows[PAUSE], pid=PID + 1)

    assert controller.update(True) is None
    assert backend.clicks == [(PAUSE, "Pause")]
    assert set(backend.reads) == {PAUSE, STOP, SNAPSHOT}


@pytest.mark.parametrize(
    "unavailable", ["missing", "disabled", "hidden", "ambiguous", "unreadable"]
)
def test_waits_for_a_unique_available_button(solver, unavailable):
    controller, backend = solver
    original = replace(backend.windows[PAUSE])
    if unavailable == "missing":
        del backend.windows[PAUSE]
    elif unavailable == "disabled":
        backend.windows[PAUSE].enabled = False
    elif unavailable == "hidden":
        backend.windows[PAUSE].visible = False
    elif unavailable == "ambiguous":
        backend.windows[99] = replace(original, text="Resume")
    else:
        backend.windows[PAUSE].text = None

    assert controller.update(True) is None
    assert backend.clicks == []

    backend.windows[PAUSE] = original
    backend.windows.pop(99, None)
    assert controller.update(True) is None
    assert backend.clicks == [(PAUSE, "Pause")]


@pytest.mark.parametrize("invalid", ["reused", "unowned"])
def test_rejects_invalid_launcher_before_polling(solver, invalid):
    controller, backend = solver
    if invalid == "reused":
        backend.create_time += 0.001
    else:
        backend.owned = False

    assert controller.update(True) is None
    assert backend.scans == 0
    assert backend.clicks == []


@pytest.mark.parametrize("change", ["caption", "parent", "pid", "title", "enabled", "job", "time"])
def test_revalidates_before_clicking(solver, change):
    controller, backend = solver
    read_number = 1 if change == "caption" else 2

    def change_during_read(hwnd: int) -> None:
        if hwnd != PAUSE or backend.reads.count(PAUSE) != read_number:
            return
        if change == "caption":
            backend.windows[PAUSE].text = "Resume"
        elif change == "parent":
            backend.windows[PAUSE].parent = STOP
        elif change == "pid":
            backend.windows[PAUSE].pid = PID + 1
        elif change == "title":
            backend.windows[DIALOG].text = "Other window"
        elif change == "enabled":
            backend.windows[PAUSE].enabled = False
        elif change == "job":
            backend.owned = False
        else:
            backend.create_time += 1

    backend.after_read = change_during_read
    assert controller.update(True) is None
    assert backend.clicks == []


def test_confirms_each_action_once_and_skips_idle_polling(solver):
    controller, backend = solver
    assert controller.update(False) is False
    assert backend.scans == 0

    assert controller.update(True) is None
    assert controller.update(True) is None
    backend.windows[PAUSE].text = "Resume"
    assert controller.update(True) is True
    assert controller.update(True) is True
    assert backend.clicks == [(PAUSE, "Pause")]

    assert controller.update(False) is None
    assert controller.update(False) is None
    backend.windows[PAUSE].text = "Pause"
    assert controller.update(False) is False
    scans = backend.scans
    assert controller.update(False) is False
    assert backend.scans == scans
    assert backend.clicks == [(PAUSE, "Pause"), (PAUSE, "Resume")]


def test_never_resumes_manual_pause(solver):
    controller, backend = solver
    backend.windows[PAUSE].text = "Resume"
    assert controller.update(True) is None
    assert controller.update(False) is False
    assert backend.clicks == []


def test_cleared_request_reconciles_late_pause_acknowledgment(solver):
    controller, backend = solver
    assert controller.update(True) is None
    for _ in range(5):
        assert controller.update(False) is None
    assert backend.clicks == [(PAUSE, "Pause")]

    backend.windows[PAUSE].text = "Resume"
    assert controller.update(False) is None
    assert backend.clicks == [(PAUSE, "Pause"), (PAUSE, "Resume")]
    backend.windows[PAUSE].text = "Pause"
    assert controller.update(False) is False


def test_renewed_request_waits_for_late_resume_acknowledgment(solver):
    controller, backend = solver
    assert controller.update(True) is None
    backend.windows[PAUSE].text = "Resume"
    assert controller.update(False) is None

    assert controller.update(True) is None
    assert controller.update(True) is None
    assert backend.clicks == [(PAUSE, "Pause"), (PAUSE, "Resume")]
    backend.windows[PAUSE].text = "Pause"
    assert controller.update(True) is None
    assert backend.clicks == [(PAUSE, "Pause"), (PAUSE, "Resume"), (PAUSE, "Pause")]
    backend.windows[PAUSE].text = "Resume"
    assert controller.update(True) is True


def test_replacement_button_does_not_inherit_pause(solver):
    controller, backend = solver
    assert controller.update(True) is None
    backend.windows[PAUSE].text = "Resume"
    assert controller.update(True) is True
    backend.windows[99] = backend.windows.pop(PAUSE)

    assert controller.update(False) is None
    assert backend.clicks == [(PAUSE, "Pause")]
