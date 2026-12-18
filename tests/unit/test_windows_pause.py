"""Exercise the native pause controller with a fake Win32 backend."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest

from ras_parallel_runner.engine import _windows_pause as pause
from ras_parallel_runner.engine._pause_state import SolverState as State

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
        self.now = 0.0
        self.cpu = 0.0
        self.stopped = False
        self.child = SimpleNamespace(
            pid=PID + 2,
            name=lambda: "RasUnsteady.exe",
            create_time=lambda: CREATED + 1,
            is_running=lambda: True,
            cpu_times=lambda: SimpleNamespace(user=self.cpu, system=0),
            status=lambda: (
                pause.psutil.STATUS_STOPPED if self.stopped else pause.psutil.STATUS_RUNNING
            ),
        )
        self.children = [self.child]

    def set_paused(self, paused: bool) -> None:
        self.windows[PAUSE].text = "Resume" if paused else "Pause"
        self.stopped = paused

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

    def click(self, hwnd: int) -> bool:
        # Do not change the caption here: a delivered message can acknowledge later.
        self.clicks.append((hwnd, self.windows[hwnd].text))
        return True


@pytest.fixture
def solver(monkeypatch: pytest.MonkeyPatch) -> tuple[pause.SolverPause, FakeBackend]:
    backend = FakeBackend()
    monkeypatch.setattr(pause, "_BACKEND", backend)
    monkeypatch.setattr(pause, "time", SimpleNamespace(monotonic=lambda: backend.now))
    launcher = SimpleNamespace(
        create_time=lambda: backend.create_time, children=lambda: backend.children
    )
    monkeypatch.setattr(
        pause.win.psutil,
        "Process",
        lambda pid: launcher if pid == PID else backend.child,
    )
    controller = pause.SolverPause(
        PID, CREATED, lambda pid: backend.owned and pid in (PID, backend.child.pid)
    )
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

    assert controller.update(True) is State.PENDING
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

    assert controller.update(True) is State.UNAVAILABLE
    assert backend.clicks == []

    backend.windows[PAUSE] = original
    backend.windows.pop(99, None)
    assert controller.update(True) is State.PENDING
    assert backend.clicks == [(PAUSE, "Pause")]


@pytest.mark.parametrize("invalid", ["reused", "unowned"])
def test_rejects_invalid_launcher_before_polling(solver, invalid):
    controller, backend = solver
    if invalid == "reused":
        backend.create_time += 0.001
    else:
        backend.owned = False

    assert controller.update(True) is State.UNAVAILABLE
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
    assert controller.update(True) is State.UNAVAILABLE
    assert backend.clicks == []


def test_confirms_each_action_once_and_keeps_observing(solver):
    controller, backend = solver
    assert controller.update(False) is State.RUNNING
    assert backend.scans == 1

    assert controller.update(True) is State.PENDING
    assert controller.update(True) is State.PENDING
    backend.set_paused(True)
    assert controller.update(True) is State.PAUSED
    assert controller.update(True) is State.PAUSED
    assert backend.clicks == [(PAUSE, "Pause")]

    assert controller.update(False) is State.PENDING
    assert controller.update(False) is State.PENDING
    backend.set_paused(False)
    assert controller.update(False) is State.RUNNING
    backend.set_paused(True)
    assert controller.update(False) is State.MANUAL_PAUSE
    assert backend.clicks == [(PAUSE, "Pause"), (PAUSE, "Resume")]


def test_never_resumes_manual_pause(solver):
    controller, backend = solver
    backend.set_paused(True)
    assert controller.update(False) is State.MANUAL_PAUSE
    assert controller.update(True) is State.MANUAL_PAUSE
    assert controller.update(False) is State.MANUAL_PAUSE
    backend.set_paused(False)
    assert controller.update(False) is State.RUNNING
    assert backend.clicks == []


def test_cleared_request_reconciles_late_pause_acknowledgment(solver):
    controller, backend = solver
    assert controller.update(True) is State.PENDING
    for _ in range(5):
        assert controller.update(False) is State.PENDING
    assert backend.clicks == [(PAUSE, "Pause")]

    backend.set_paused(True)
    assert controller.update(False) is State.PENDING
    assert backend.clicks == [(PAUSE, "Pause"), (PAUSE, "Resume")]
    backend.set_paused(False)
    assert controller.update(False) is State.RUNNING


def test_renewed_request_waits_for_late_resume_acknowledgment(solver):
    controller, backend = solver
    assert controller.update(True) is State.PENDING
    backend.set_paused(True)
    assert controller.update(False) is State.PENDING

    assert controller.update(True) is State.PENDING
    assert controller.update(True) is State.PENDING
    assert backend.clicks == [(PAUSE, "Pause"), (PAUSE, "Resume")]
    backend.set_paused(False)
    assert controller.update(True) is State.PENDING
    assert backend.clicks == [(PAUSE, "Pause"), (PAUSE, "Resume"), (PAUSE, "Pause")]
    backend.set_paused(True)
    assert controller.update(True) is State.PAUSED


def test_replacement_button_does_not_inherit_pause(solver):
    controller, backend = solver
    assert controller.update(True) is State.PENDING
    backend.set_paused(True)
    assert controller.update(True) is State.PAUSED
    backend.windows[99] = backend.windows.pop(PAUSE)

    assert controller.update(False) is State.MANUAL_PAUSE
    assert backend.clicks == [(PAUSE, "Pause")]
    backend.windows[99].text = "Pause"
    backend.stopped = False
    assert controller.update(False) is State.RUNNING
    assert controller.update(True) is State.PENDING
    assert backend.clicks[-1] == (99, "Pause")


@pytest.mark.parametrize("requested", [True, False])
def test_dropped_click_waits_then_retries_only_with_fresh_evidence(solver, requested):
    controller, backend = solver
    if not requested:
        controller.update(True)
        backend.set_paused(True)
        assert controller.update(True) is State.PAUSED
    backend.clicks.clear()
    assert controller.update(requested) is State.PENDING
    backend.now += 0.25
    for _ in range(3):
        assert controller.update(requested) is State.PENDING
    assert len(backend.clicks) == 1
    backend.now += 1.0
    assert controller.update(requested) is State.PENDING
    assert backend.clicks == [(PAUSE, "Pause" if requested else "Resume")] * 2
    backend.set_paused(requested)
    assert controller.update(requested) is (State.PAUSED if requested else State.RUNNING)


def test_retry_limit_and_manual_recovery(solver):
    controller, backend = solver
    controller.update(True)
    backend.set_paused(True)
    assert controller.update(True) is State.PAUSED
    for _ in range(40):
        backend.now += 0.5
        state = controller.update(False)
    assert state is State.PAUSED
    assert backend.clicks.count((PAUSE, "Resume")) == pause._MAX_SENDS
    backend.set_paused(False)
    assert controller.update(False) is State.RUNNING


def test_dropped_pause_cleared_before_retry_does_not_claim_future_manual_pause(solver):
    controller, backend = solver
    assert controller.update(True) is State.PENDING
    backend.now += 1
    assert controller.update(False) is State.PENDING
    assert controller.update(False) is State.RUNNING
    backend.set_paused(True)
    assert controller.update(False) is State.MANUAL_PAUSE
    assert backend.clicks == [(PAUSE, "Pause")]


def test_unreadable_pending_release_needs_new_consistent_reads(solver):
    controller, backend = solver
    assert controller.update(True) is State.PENDING
    assert controller.update(False) is State.PENDING
    backend.windows[PAUSE].enabled = False
    backend.now += 2
    assert controller.update(False) is State.CONFLICT
    backend.windows[PAUSE].enabled = True
    assert controller.update(False) is State.PENDING
    backend.set_paused(True)
    assert controller.update(False) is State.PENDING
    assert backend.clicks == [(PAUSE, "Pause"), (PAUSE, "Resume")]


def test_manual_resume_overrides_current_hold_but_a_new_hold_can_pause_again(solver):
    controller, backend = solver
    controller.update(True, generation=1)
    backend.set_paused(True)
    assert controller.update(True, generation=1) is State.PAUSED
    backend.set_paused(False)
    for _ in range(3):
        assert controller.update(True, generation=1) is State.MANUAL_RESUME
    assert len(backend.clicks) == 1
    assert controller.update(True, generation=2) is State.PENDING
    assert len(backend.clicks) == 2


def test_new_hold_wins_after_manual_resume_and_missed_scan(solver):
    controller, backend = solver
    assert controller.update(True, generation=1) is State.PENDING
    backend.set_paused(True)
    assert controller.update(True, generation=1) is State.PAUSED
    # A native Resume, release and new hold all happened between polls.
    backend.set_paused(False)
    backend.windows[PAUSE].enabled = False
    assert controller.update(True, generation=2) is State.UNAVAILABLE
    backend.windows[PAUSE].enabled = True
    assert controller.update(True, generation=2) is State.PENDING
    assert backend.clicks == [(PAUSE, "Pause"), (PAUSE, "Pause")]


def test_caption_and_solver_must_agree_even_after_a_send(solver):
    controller, backend = solver
    backend.stopped = True
    assert controller.update(True) is State.CONFLICT
    backend.stopped = False
    assert controller.update(True) is State.PENDING
    backend.windows[PAUSE].text = "Resume"
    for _ in range(3):
        backend.cpu += 1
        backend.now += 1
        assert controller.update(False) is State.CONFLICT
    assert backend.clicks == [(PAUSE, "Pause")]
    backend.stopped = True
    assert controller.update(False) is State.PENDING
    backend.windows[PAUSE].text = "Pause"
    assert controller.update(False) is State.CONFLICT
    backend.stopped = False
    assert controller.update(False) is State.RUNNING


def test_geometry_helper_threads_require_sustained_quiescence(solver):
    controller, backend = solver
    backend.child.name = lambda: "RasProcess.exe"
    backend.windows[PAUSE].text = "Resume"
    for _ in range(3):
        backend.now += 1
        backend.cpu += 0.5
        assert controller.update(False) is State.CONFLICT
    backend.now += 1
    assert controller.update(False) is State.MANUAL_PAUSE
    backend.cpu += 0.5
    assert controller.update(False) is State.CONFLICT
    assert not backend.clicks


def test_stage_handoff_cannot_transfer_permission_to_release(solver):
    controller, backend = solver
    backend.children.clear()
    assert controller.update(True) is State.UNAVAILABLE
    backend.children.append(backend.child)
    assert controller.update(True) is State.PENDING
    backend.set_paused(True)
    assert controller.update(True) is State.PAUSED
    old = backend.child
    old.is_running = lambda: False
    backend.child = SimpleNamespace(**vars(old))
    backend.child.create_time = lambda: CREATED + 2  # Even with a reused PID and button.
    backend.child.is_running = lambda: True
    backend.children[:] = [backend.child]
    assert controller.update(False) is State.MANUAL_PAUSE
    assert backend.clicks == [(PAUSE, "Pause")]


def test_skip_dispatch_if_request_cancelled_or_another_worker_is_clicking(solver):
    controller, backend = solver
    assert controller.update(True, can_click=lambda: False) is State.UNAVAILABLE
    with pause._CLICK_LOCK:
        assert controller.update(True) is State.PENDING
    assert not backend.clicks
    assert controller.update(True) is State.PENDING
    assert backend.clicks == [(PAUSE, "Pause")]


def test_timeout_is_not_a_negative_acknowledgment(solver):
    controller, backend = solver
    backend.click = lambda _hwnd: backend.clicks.append((PAUSE, "Pause")) or False
    assert controller.update(True) is State.PENDING
    for _ in range(3):
        backend.now += 0.35
        assert controller.update(True) is State.PENDING
    backend.set_paused(True)
    assert controller.update(True) is State.PAUSED
    assert backend.clicks == [(PAUSE, "Pause")]


def test_native_reversal_between_click_and_next_poll_is_not_retried(solver):
    controller, backend = solver

    def click(hwnd):
        backend.clicks.append((hwnd, backend.windows[hwnd].text))
        backend.set_paused(not backend.stopped)
        return True

    backend.click = click
    assert controller.update(True) is State.PENDING
    backend.set_paused(False)
    assert controller.update(True) is State.MANUAL_RESUME
    assert controller.update(False) is State.RUNNING
    assert controller.update(True) is State.PENDING
    assert controller.update(True) is State.PAUSED
    assert controller.update(False) is State.PENDING
    backend.set_paused(True)
    for _ in range(3):
        backend.now += 1
        assert controller.update(False) is State.MANUAL_PAUSE
    assert backend.clicks == [(PAUSE, "Pause"), (PAUSE, "Pause"), (PAUSE, "Resume")]


def test_rejects_unowned_and_overlapping_children_before_dispatch(solver):
    controller, backend = solver
    assert controller.update(False) is State.RUNNING
    other = SimpleNamespace(**vars(backend.child))
    other.pid += 1
    backend.children.append(other)
    assert controller.update(True) is State.UNAVAILABLE
    backend.children.remove(backend.child)
    assert controller.update(True) is State.UNAVAILABLE
    assert not backend.clicks


def test_resume_caption_during_handoff_is_not_treated_as_a_running_solver(solver):
    controller, backend = solver
    assert controller.update(False) is State.RUNNING
    backend.set_paused(True)
    backend.children.clear()
    assert controller.update(False) is State.CONFLICT
    backend.children.append(backend.child)
    assert controller.update(False) is State.MANUAL_PAUSE
    assert not backend.clicks
