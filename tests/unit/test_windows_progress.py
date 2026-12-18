"""Unit tests for nonblocking Windows HEC-RAS Computations dialog progress observation."""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psutil
import pytest

from ras_parallel_runner.engine import _windows_progress as wp
from ras_parallel_runner.engine.progress_parser import (
    ProgressParser,
    SimulationWindow,
    is_relevant_bco_line,
)


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class _FakeWindow:
    hwnd: int
    pid: int
    class_name: str
    window_text: str = ""
    visible: bool = True
    parent_hwnd: int = 0
    style: int = 0
    wm_gettext: str | None = None
    wm_delay_s: float = 0.0


@dataclass
class _FakeWin32Backend:
    windows: dict[int, _FakeWindow] = field(default_factory=dict)
    top_order: list[int] = field(default_factory=list)
    children_by_parent: dict[int, list[int]] = field(default_factory=dict)
    clock: _FakeClock | None = None
    wm_gettext_calls: list[tuple[int, int, int]] = field(default_factory=list)
    enum_top_calls: int = 0
    enum_child_calls: int = 0

    def add_top(self, win: _FakeWindow) -> None:
        self.windows[win.hwnd] = win
        self.top_order.append(win.hwnd)

    def add_child(self, dialog_hwnd: int, win: _FakeWindow) -> None:
        self.windows[win.hwnd] = win
        self.children_by_parent.setdefault(dialog_hwnd, []).append(win.hwnd)

    def enum_top_windows(self) -> list[int]:
        self.enum_top_calls += 1
        return list(self.top_order)

    def enum_child_windows(self, parent_hwnd: int) -> list[int]:
        self.enum_child_calls += 1
        return list(self.children_by_parent.get(parent_hwnd, []))

    def get_window_pid(self, hwnd: int) -> int | None:
        win = self.windows.get(hwnd)
        return win.pid if win is not None else None

    def get_class_name(self, hwnd: int) -> str:
        win = self.windows.get(hwnd)
        return win.class_name if win is not None else ""

    def get_window_text(self, hwnd: int) -> str:
        win = self.windows.get(hwnd)
        return win.window_text if win is not None else ""

    def is_window_visible(self, hwnd: int) -> bool:
        win = self.windows.get(hwnd)
        return win.visible if win is not None else False

    def get_parent(self, hwnd: int) -> int:
        win = self.windows.get(hwnd)
        return win.parent_hwnd if win is not None else 0

    def get_window_style(self, hwnd: int) -> int:
        win = self.windows.get(hwnd)
        return win.style if win is not None else 0

    def send_wm_gettext_timeout(
        self,
        hwnd: int,
        timeout_ms: int,
        max_chars: int = wp._MAX_WM_GETTEXT_CHARS,
    ) -> str | None:
        self.wm_gettext_calls.append((hwnd, timeout_ms, max_chars))
        win = self.windows.get(hwnd)
        if win is None:
            return None
        if self.clock is not None and win.wm_delay_s > 0.0:
            self.clock.advance(win.wm_delay_s)
        if win.wm_gettext is None:
            return None
        return win.wm_gettext[: max_chars - 1]


def _make_unsteady_dialog(
    *,
    pid: int = 4242,
    unet_prog: str | None = "    .9039583",
    sim_time: str | None = " 02:57:00",
    sim_date: str | None = " 11FEB2099",
    status_text: str | None = " Unsteady Flow Computations",
    snapshot_caption: str = "Make Snapshot of Results (0-90%)",
    date_before_time: bool = False,
    frame_visible: bool = True,
    clock: _FakeClock | None = None,
) -> tuple[_FakeWin32Backend, dict[str, int]]:
    backend = _FakeWin32Backend(clock=clock)
    dialog_hwnd = 100
    frame_hwnd = 200
    backend.add_top(
        _FakeWindow(
            hwnd=dialog_hwnd,
            pid=pid,
            class_name="ThunderRT6FormDC",
            window_text="HEC-RAS Computations",
            visible=True,
        )
    )
    # Multiline computation log outside the stage frame (must never be read).
    log_hwnd = 150
    backend.add_child(
        dialog_hwnd,
        _FakeWindow(
            hwnd=log_hwnd,
            pid=pid,
            class_name="ThunderRT6TextBox",
            window_text="txtCompMsg",
            visible=True,
            parent_hwnd=dialog_hwnd,
            style=wp._ES_MULTILINE,
            wm_gettext="HUGE COMPUTATION LOG " * 1000,
        ),
    )
    backend.add_child(
        dialog_hwnd,
        _FakeWindow(
            hwnd=frame_hwnd,
            pid=pid,
            class_name="ThunderRT6Frame",
            window_text="Unsteady Flow Simulation",
            visible=frame_visible,
            parent_hwnd=dialog_hwnd,
        ),
    )
    prog_hwnd = 201
    backend.add_child(
        dialog_hwnd,
        _FakeWindow(
            hwnd=prog_hwnd,
            pid=pid,
            class_name="ThunderRT6TextBox",
            window_text="txtUnetProg",
            visible=False,  # Hidden in native HEC-RAS UI!
            parent_hwnd=frame_hwnd,
            wm_gettext=unet_prog,
        ),
    )
    time_win = _FakeWindow(
        hwnd=202,
        pid=pid,
        class_name="ThunderRT6TextBox",
        window_text="txtTime",
        visible=True,
        parent_hwnd=frame_hwnd,
        wm_gettext=sim_time,
    )
    date_win = _FakeWindow(
        hwnd=203,
        pid=pid,
        class_name="ThunderRT6TextBox",
        window_text="txtDate",
        visible=True,
        parent_hwnd=frame_hwnd,
        wm_gettext=sim_date,
    )
    if date_before_time:
        backend.add_child(dialog_hwnd, date_win)
        backend.add_child(dialog_hwnd, time_win)
    else:
        backend.add_child(dialog_hwnd, time_win)
        backend.add_child(dialog_hwnd, date_win)

    status_hwnd = 204
    backend.add_child(
        dialog_hwnd,
        _FakeWindow(
            hwnd=status_hwnd,
            pid=pid,
            class_name="ThunderRT6TextBox",
            window_text="txtUnetStatus",
            visible=True,
            parent_hwnd=frame_hwnd,
            wm_gettext=status_text,
        ),
    )
    snap_hwnd = 205
    backend.add_child(
        dialog_hwnd,
        _FakeWindow(
            hwnd=snap_hwnd,
            pid=pid,
            class_name="ThunderRT6CommandButton",
            window_text=snapshot_caption,
            visible=True,
            parent_hwnd=frame_hwnd,
        ),
    )
    return backend, {
        "dialog": dialog_hwnd,
        "log": log_hwnd,
        "frame": frame_hwnd,
        "prog": prog_hwnd,
        "time": 202,
        "date": 203,
        "status": status_hwnd,
        "snap": snap_hwnd,
    }


def _patch_psutil_process(
    monkeypatch: pytest.MonkeyPatch,
    *,
    create_times: list[float | Exception],
) -> list[int]:
    """Patch ``psutil.Process`` to yield sequential create_times or raise exceptions."""
    requested_pids: list[int] = []
    idx = 0

    class _StubProcess:
        def __init__(self, pid: int) -> None:
            requested_pids.append(pid)
            self._pid = pid

        def create_time(self) -> float:
            nonlocal idx
            item = create_times[min(idx, len(create_times) - 1)]
            idx += 1
            if isinstance(item, Exception):
                raise item
            return item

    monkeypatch.setattr(psutil, "Process", _StubProcess)
    return requested_pids


# ---------------------------------------------------------------------------
# Platform, public API, and input validation
# ---------------------------------------------------------------------------


def test_non_windows_returns_none_without_touching_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, _ = _make_unsteady_dialog()
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(wp, "_DEFAULT_BACKEND", backend)

    def _fail_process(_pid: int) -> Any:
        raise AssertionError("psutil.Process should not be called on non-Windows")

    monkeypatch.setattr(psutil, "Process", _fail_process)
    assert wp.read_solver_progress(4242, 1700000000.0) is None
    assert backend.enum_top_calls == 0


@pytest.mark.parametrize(
    ("pid", "create_time"),
    [
        (0, 1700000000.0),
        (-10, 1700000000.0),
        (True, 1700000000.0),
        ("4242", 1700000000.0),
        (4242, 0.0),
        (4242, -5.0),
        (4242, float("nan")),
        (4242, float("inf")),
        (4242, False),
    ],
)
def test_invalid_inputs_return_none(
    monkeypatch: pytest.MonkeyPatch,
    pid: Any,
    create_time: Any,
) -> None:
    backend, _ = _make_unsteady_dialog()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(wp, "_DEFAULT_BACKEND", backend)
    assert wp.read_solver_progress(pid, create_time) is None
    assert backend.enum_top_calls == 0


def test_public_read_solver_progress_happy_path_and_exception_safety(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, _ = _make_unsteady_dialog(pid=4242)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(wp, "_DEFAULT_BACKEND", backend)
    _patch_psutil_process(monkeypatch, create_times=[1700000123.5])

    line = wp.read_solver_progress(4242, 1700000123.5)
    assert line == "Unsteady Flow Simulation 11FEB2099 02:57:00 90.4%"

    # Backend failure must degrade gracefully to None rather than raising.
    class _BrokenBackend(_FakeWin32Backend):
        def enum_top_windows(self) -> list[int]:
            raise RuntimeError("synthetic win32 failure")

    monkeypatch.setattr(wp, "_DEFAULT_BACKEND", _BrokenBackend())
    assert wp.read_solver_progress(4242, 1700000123.5) is None


# ---------------------------------------------------------------------------
# PID identity validation & revalidation
# ---------------------------------------------------------------------------


def test_pid_create_time_mismatch_rejects_reused_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, _ = _make_unsteady_dialog(pid=4242)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(wp, "_DEFAULT_BACKEND", backend)
    _patch_psutil_process(monkeypatch, create_times=[1700000200.0])

    assert wp.read_solver_progress(4242, 1700000100.0) is None
    assert backend.enum_top_calls == 0
    assert backend.wm_gettext_calls == []


@pytest.mark.parametrize(
    "exc",
    [
        psutil.NoSuchProcess(4242),
        psutil.AccessDenied(4242),
        psutil.ZombieProcess(4242),
    ],
)
def test_pid_lookup_errors_return_none(
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
) -> None:
    backend, _ = _make_unsteady_dialog(pid=4242)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(wp, "_DEFAULT_BACKEND", backend)
    _patch_psutil_process(monkeypatch, create_times=[exc])

    assert wp.read_solver_progress(4242, 1700000100.0) is None
    assert backend.enum_top_calls == 0


def test_pid_create_time_small_float_tolerance_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, _ = _make_unsteady_dialog(pid=4242)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(wp, "_DEFAULT_BACKEND", backend)
    _patch_psutil_process(monkeypatch, create_times=[1700000100.00001])

    assert (
        wp.read_solver_progress(4242, 1700000100.0)
        == "Unsteady Flow Simulation 11FEB2099 02:57:00 90.4%"
    )


def test_pid_revalidation_before_child_reads_aborts_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, _ = _make_unsteady_dialog(pid=4242)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(wp, "_DEFAULT_BACKEND", backend)
    # Check #1 passes; check #2 sees a reused PID with a newer create_time.
    _patch_psutil_process(monkeypatch, create_times=[1700000100.0, 1700000999.0])

    assert wp.read_solver_progress(4242, 1700000100.0) is None
    assert backend.enum_top_calls == 1
    assert backend.enum_child_calls == 0
    assert backend.wm_gettext_calls == []


def test_pid_revalidation_after_reads_discards_stale_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend, _ = _make_unsteady_dialog(pid=4242)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(wp, "_DEFAULT_BACKEND", backend)
    # Checks #1 and #2 pass; check #3 sees process exit before returning.
    _patch_psutil_process(
        monkeypatch,
        create_times=[1700000100.0, 1700000100.0, psutil.NoSuchProcess(4242)],
    )

    assert wp.read_solver_progress(4242, 1700000100.0) is None
    assert len(backend.wm_gettext_calls) > 0


def test_wrong_owner_pid_and_wrong_window_class_are_ignored() -> None:
    backend = _FakeWin32Backend()
    # Different PID with exact HEC-RAS dialog title & class.
    backend.add_top(
        _FakeWindow(
            hwnd=10,
            pid=9999,
            class_name="ThunderRT6FormDC",
            window_text="HEC-RAS Computations",
        )
    )
    # Target PID with non-computations window title.
    backend.add_top(
        _FakeWindow(
            hwnd=11,
            pid=4242,
            class_name="ThunderRT6FormDC",
            window_text="HEC-RAS 6.6",
        )
    )
    # Target PID with wrong Win32 class.
    backend.add_top(
        _FakeWindow(
            hwnd=12,
            pid=4242,
            class_name="#32770",
            window_text="HEC-RAS Computations",
        )
    )

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line is None
    assert backend.enum_child_calls == 0
    assert backend.wm_gettext_calls == []


def test_foreign_pid_child_controls_are_skipped_without_wm_gettext() -> None:
    backend, hwnds = _make_unsteady_dialog(
        pid=4242,
        unet_prog=".50",
        sim_date="11FEB2099",
        sim_time="02:57:00",
    )
    # Reassign ownership of a child textbox inside the dialog to a different PID.
    foreign_hwnd = 299
    backend.add_child(
        hwnds["dialog"],
        _FakeWindow(
            hwnd=foreign_hwnd,
            pid=9999,
            class_name="ThunderRT6TextBox",
            window_text="txtForeignProg",
            visible=False,
            parent_hwnd=hwnds["frame"],
            wm_gettext=".99",
        ),
    )

    # Also simulate ownership changing on an existing child before WM_GETTEXT.
    class _MutatingPidBackend(_FakeWin32Backend):
        def __init__(self, base: _FakeWin32Backend, target_hwnd: int) -> None:
            super().__init__(
                windows=base.windows,
                top_order=base.top_order,
                children_by_parent=base.children_by_parent,
            )
            self._target_hwnd = target_hwnd
            self._seen = 0

        def get_window_pid(self, hwnd: int) -> int | None:
            if hwnd == self._target_hwnd:
                self._seen += 1
                if self._seen >= 2:
                    return 9999
            return super().get_window_pid(hwnd)

    mutating = _MutatingPidBackend(backend, target_hwnd=hwnds["status"])
    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=mutating,
        pid_verifier=lambda _p, _c: True,
    )
    assert line == "Unsteady Flow Simulation 11FEB2099 02:57:00 50.0%"
    queried_hwnds = [call[0] for call in mutating.wm_gettext_calls]
    assert foreign_hwnd not in queried_hwnds
    assert hwnds["status"] not in queried_hwnds


def test_select_active_stage_rank_and_tiebreak_order() -> None:
    geom_done = wp._StageEvidence(
        "Geometry Preprocessor", frame_index=0, progress_fraction=1.0, rank=1
    )
    unsteady_done = wp._StageEvidence(
        "Unsteady Flow Simulation", frame_index=1, progress_fraction=1.0, rank=1
    )
    post_status = wp._StageEvidence("Post-Processor", frame_index=2, rank=2)
    geom_active = wp._StageEvidence(
        "Geometry Preprocessor", frame_index=0, progress_fraction=0.4, rank=3
    )
    unsteady_idle = wp._StageEvidence("Unsteady Flow Simulation", frame_index=1, rank=0)
    post_idle = wp._StageEvidence("Post-Processor", frame_index=2, rank=0)

    # Rank 3 beats rank 2 and rank 1.
    assert wp._select_active_stage([geom_active, post_status, unsteady_done]) is geom_active
    # Rank 2 beats rank 1.
    assert wp._select_active_stage([geom_done, unsteady_done, post_status]) is post_status
    # Equal rank breaks ties by stage order, then frame index.
    assert wp._select_active_stage([geom_done, unsteady_done]) is unsteady_done
    earlier_frame = wp._StageEvidence(
        "Geometry Preprocessor", frame_index=1, progress_fraction=0.2, rank=3
    )
    later_frame = wp._StageEvidence(
        "Geometry Preprocessor", frame_index=4, progress_fraction=0.6, rank=3
    )
    assert wp._select_active_stage([earlier_frame, later_frame]) is later_frame
    # Rank 0: lone stage still selected; multiple frames return None.
    assert wp._select_active_stage([unsteady_idle]) is unsteady_idle
    assert wp._select_active_stage([unsteady_idle, post_idle]) is None


@pytest.mark.parametrize(
    ("per_call_timeout_ms", "global_budget_s"),
    [(0, 0.15), (-5, 0.15), (True, 0.15), (30, 0.0), (30, -0.1), (30, float("nan")), (30, False)],
)
def test_invalid_timeouts_return_none_without_touching_backend(
    per_call_timeout_ms: Any,
    global_budget_s: Any,
) -> None:
    backend, _ = _make_unsteady_dialog()
    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
        per_call_timeout_ms=per_call_timeout_ms,
        global_budget_s=global_budget_s,
    )
    assert line is None
    assert backend.enum_top_calls == 0


# ---------------------------------------------------------------------------
# Unsteady Flow Simulation extraction & fallback rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("date_before_time", [False, True])
def test_unsteady_extracts_timestamp_and_prefers_txtunetprog_over_snapshot(
    date_before_time: bool,
) -> None:
    backend, hwnds = _make_unsteady_dialog(
        unet_prog="    .9039583",
        sim_time=" 02:57:00",
        sim_date=" 11FEB2099",
        snapshot_caption="Make Snapshot of Results (0-90%)",
        date_before_time=date_before_time,
    )

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line == "Unsteady Flow Simulation 11FEB2099 02:57:00 90.4%"
    # Multiline log control must NEVER be sent WM_GETTEXT.
    queried_hwnds = [call[0] for call in backend.wm_gettext_calls]
    assert hwnds["log"] not in queried_hwnds
    assert hwnds["prog"] in queried_hwnds
    assert all(call[2] == wp._MAX_WM_GETTEXT_CHARS for call in backend.wm_gettext_calls)
    assert all(20 <= call[1] <= 40 for call in backend.wm_gettext_calls)


def test_unsteady_falls_back_to_snapshot_button_when_txtunetprog_missing() -> None:
    backend, _ = _make_unsteady_dialog(
        unet_prog=None,  # Timed out / unreadable
        sim_time=" 02:57:00",
        sim_date=" 11FEB2099",
        snapshot_caption="Make Snapshot of Results (0-90%)",
    )

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line == "Unsteady Flow Simulation 11FEB2099 02:57:00 90.0%"


def test_unsteady_timestamp_only_when_no_percent_sources() -> None:
    backend, _ = _make_unsteady_dialog(
        unet_prog="",
        sim_time=" 02:57:00",
        sim_date=" 11FEB2099",
        snapshot_caption="Make Snapshot of Results",
    )

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line == "Unsteady Flow Simulation 11FEB2099 02:57:00"


def test_unsteady_percent_only_drops_incomplete_timestamp_and_handles_sci_notation() -> None:
    backend, _ = _make_unsteady_dialog(
        unet_prog=" 5.208333E-02",
        sim_time="",  # Missing time -> must NOT emit bare date
        sim_date=" 11FEB2099",
        snapshot_caption="Make Snapshot of Results (0-5%)",
    )

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line == "Unsteady Flow Simulation 5.2%"


def test_unsteady_status_only_does_not_fabricate_zero_percent() -> None:
    backend, _ = _make_unsteady_dialog(
        unet_prog="0",
        sim_time="",
        sim_date="",
        status_text=" Unsteady Flow Computations",
        snapshot_caption="Make Snapshot of Results (0-0%)",
    )

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line == "Unsteady Flow Simulation"


def test_nested_container_descendant_inside_stage_frame_is_found() -> None:
    backend = _FakeWin32Backend()
    backend.add_top(
        _FakeWindow(
            hwnd=100,
            pid=4242,
            class_name="ThunderRT6FormDC",
            window_text="HEC-RAS Computations",
        )
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=200,
            pid=4242,
            class_name="ThunderRT6Frame",
            window_text="Unsteady Flow Simulation",
            parent_hwnd=100,
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=250,
            pid=4242,
            class_name="ThunderRT6PictureBox",
            window_text="",
            parent_hwnd=200,
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=251,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtUnetProg",
            visible=False,
            parent_hwnd=250,
            wm_gettext=".375",
        ),
    )

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line == "Unsteady Flow Simulation 37.5%"


# ---------------------------------------------------------------------------
# Hidden stage skipping, multi-stage selection, geometry / post / steady
# ---------------------------------------------------------------------------


def test_hidden_stage_frame_is_skipped_without_wm_gettext() -> None:
    backend, _ = _make_unsteady_dialog(frame_visible=False)

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line is None
    assert backend.wm_gettext_calls == []


@pytest.mark.parametrize(
    ("geom", "htab_ident", "htab", "expected"),
    [
        ("1.0", "txtHtabProg", ".678", "Geometry Preprocessor 67.8%"),
        ("0.0", "txtHtabProg", "0.0", "Geometry Preprocessor"),
        ("1.0", "txtHtabProg", "1.0", "Geometry Preprocessor"),
        ("1.0", "txtUnetProg", ".678", "Geometry Preprocessor"),
        (".9999", "txtHtabProg", "0.0", "Geometry Preprocessor 99.9%"),
    ],
)
def test_geometry_preprocessor_supports_txtgeomprog_and_txthtabprog(
    geom: str, htab_ident: str, htab: str, expected: str
) -> None:
    backend = _FakeWin32Backend()
    backend.add_top(
        _FakeWindow(
            hwnd=100,
            pid=4242,
            class_name="ThunderRT6FormDC",
            window_text="HEC-RAS Computations",
        )
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=200,
            pid=4242,
            class_name="ThunderRT6Frame",
            window_text="Write Geometry Information",
            parent_hwnd=100,
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=201,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtGeomProg",
            visible=False,
            parent_hwnd=200,
            wm_gettext=geom,
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=202,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text=htab_ident,
            visible=False,
            parent_hwnd=200,
            wm_gettext=htab,
        ),
    )

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line == expected


def test_multi_frame_dialog_prefers_concrete_active_stage_over_downstream_static_status() -> None:
    backend = _FakeWin32Backend()
    backend.add_top(
        _FakeWindow(
            hwnd=100,
            pid=4242,
            class_name="ThunderRT6FormDC",
            window_text="HEC-RAS Computations",
        )
    )
    # Geometry Processor actively advancing at 35%.
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=200,
            pid=4242,
            class_name="ThunderRT6Frame",
            window_text="Geometry Processor",
            parent_hwnd=100,
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=201,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtGeomProg",
            visible=False,
            parent_hwnd=200,
            wm_gettext=".35",
        ),
    )
    # Unsteady visible below it with static status text but not started yet.
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=300,
            pid=4242,
            class_name="ThunderRT6Frame",
            window_text="Unsteady Flow Simulation",
            parent_hwnd=100,
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=301,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtUnetProg",
            visible=False,
            parent_hwnd=300,
            wm_gettext="",
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=302,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtUnetStatus",
            visible=True,
            parent_hwnd=300,
            wm_gettext=" Unsteady Flow Computations",
        ),
    )

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line == "Geometry Preprocessor 35.0%"


def test_multi_frame_dialog_advances_to_post_processor_once_earlier_stages_complete() -> None:
    backend = _FakeWin32Backend()
    backend.add_top(
        _FakeWindow(
            hwnd=100,
            pid=4242,
            class_name="ThunderRT6FormDC",
            window_text="HEC-RAS Computations",
        )
    )
    # Geometry complete.
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=200,
            pid=4242,
            class_name="ThunderRT6Frame",
            window_text="Write Geometry Information",
            parent_hwnd=100,
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=201,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtGeomProg",
            visible=False,
            parent_hwnd=200,
            wm_gettext="1.0",
        ),
    )
    # Unsteady complete.
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=300,
            pid=4242,
            class_name="ThunderRT6Frame",
            window_text="Unsteady Flow Simulation",
            parent_hwnd=100,
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=301,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtUnetProg",
            visible=False,
            parent_hwnd=300,
            wm_gettext="1.0",
        ),
    )
    # Post-Processor active (no percentage textbox, status active).
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=400,
            pid=4242,
            class_name="ThunderRT6Frame",
            window_text="Post-Processor",
            parent_hwnd=100,
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=401,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtPostStatus",
            visible=True,
            parent_hwnd=400,
            wm_gettext="Computing Post-Processor",
        ),
    )

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line == "Post-Processor"

    backend.add_child(
        100,
        _FakeWindow(
            hwnd=404,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtPostProcProg",
            parent_hwnd=400,
            visible=False,
            wm_gettext="0.078",
        ),
    )
    line = wp._read_solver_progress_impl(
        4242, 1700000100.0, backend=backend, pid_verifier=lambda _p, _c: True
    )
    assert line == "Post-Processor 7.8%"


def test_multi_frame_dialog_with_zero_started_evidence_returns_none() -> None:
    backend = _FakeWin32Backend()
    backend.add_top(
        _FakeWindow(
            hwnd=100,
            pid=4242,
            class_name="ThunderRT6FormDC",
            window_text="HEC-RAS Computations",
        )
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=200,
            pid=4242,
            class_name="ThunderRT6Frame",
            window_text="Write Geometry Information",
            parent_hwnd=100,
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=300,
            pid=4242,
            class_name="ThunderRT6Frame",
            window_text="Unsteady Flow Simulation",
            parent_hwnd=100,
        ),
    )

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line is None


def test_steady_flow_frame_remains_indeterminate_without_percent() -> None:
    backend = _FakeWin32Backend()
    backend.add_top(
        _FakeWindow(
            hwnd=100,
            pid=4242,
            class_name="ThunderRT6FormDC",
            window_text="HEC-RAS Computations",
        )
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=200,
            pid=4242,
            class_name="ThunderRT6Frame",
            window_text="Steady Flow Computations",
            parent_hwnd=100,
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=201,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtSteadyProg",
            visible=False,
            parent_hwnd=200,
            wm_gettext=".50",
        ),
    )

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line == "Steady Flow Simulation"


def test_floodplain_mapping_stage_frame_extraction() -> None:
    backend = _FakeWin32Backend()
    backend.add_top(
        _FakeWindow(
            hwnd=100,
            pid=4242,
            class_name="ThunderRT6FormDC",
            window_text="HEC-RAS Computations",
        )
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=200,
            pid=4242,
            class_name="ThunderRT6Frame",
            window_text="Floodplain Mapping",
            parent_hwnd=100,
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=201,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtMapProg",
            visible=False,
            parent_hwnd=200,
            wm_gettext=".25",
        ),
    )

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line == "Floodplain Mapping 25.0%"


# ---------------------------------------------------------------------------
# Drive-by percentage rejection, multiline log skip, and garbage handling
# ---------------------------------------------------------------------------


def test_no_drive_by_percentages_or_fake_times_or_log_reads() -> None:
    backend = _FakeWin32Backend()
    backend.add_top(
        _FakeWindow(
            hwnd=100,
            pid=4242,
            class_name="ThunderRT6FormDC",
            window_text="HEC-RAS Computations",
        )
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=200,
            pid=4242,
            class_name="ThunderRT6Frame",
            window_text="Unsteady Flow Simulation",
            parent_hwnd=100,
        ),
    )
    # Corrupt progress value out of [0, 1].
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=201,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtUnetProg",
            visible=False,
            parent_hwnd=200,
            wm_gettext="1.50",
        ),
    )
    # Invalid calendar date + bare 4-digit integer + drive-by percent text.
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=202,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtA",
            visible=True,
            parent_hwnd=200,
            wm_gettext="31FEB2099",
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=203,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtB",
            visible=True,
            parent_hwnd=200,
            wm_gettext="1200",
        ),
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=204,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtC",
            visible=True,
            parent_hwnd=200,
            wm_gettext="Volume Accounting Error 75%",
        ),
    )
    # Multiline log textbox placed inside the frame (must STILL be skipped!).
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=205,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtDetails",
            visible=True,
            parent_hwnd=200,
            style=wp._ES_MULTILINE,
            wm_gettext="11FEB2099 02:57:00 99%",
        ),
    )
    # Unrelated button caption containing a percentage (must NOT match snapshot fallback!).
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=206,
            pid=4242,
            class_name="ThunderRT6CommandButton",
            window_text="Cancel Run (50%)",
            visible=True,
            parent_hwnd=200,
        ),
    )

    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
    )
    assert line == "Unsteady Flow Simulation"
    assert 205 not in [c[0] for c in backend.wm_gettext_calls]


# ---------------------------------------------------------------------------
# Timeout clamping and global budget enforcement
# ---------------------------------------------------------------------------


def test_global_budget_stops_further_wm_gettext_calls_when_dialog_hangs() -> None:
    clock = _FakeClock(start=500.0)
    backend = _FakeWin32Backend(clock=clock)
    backend.add_top(
        _FakeWindow(
            hwnd=100,
            pid=4242,
            class_name="ThunderRT6FormDC",
            window_text="HEC-RAS Computations",
        )
    )
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=200,
            pid=4242,
            class_name="ThunderRT6Frame",
            window_text="Unsteady Flow Simulation",
            parent_hwnd=100,
        ),
    )
    # 10 slow/hanging textboxes each taking 30ms.
    backend.add_child(
        100,
        _FakeWindow(
            hwnd=201,
            pid=4242,
            class_name="ThunderRT6TextBox",
            window_text="txtUnetProg",
            visible=False,
            parent_hwnd=200,
            wm_gettext=None,
            wm_delay_s=0.030,
        ),
    )
    for idx in range(2, 11):
        backend.add_child(
            100,
            _FakeWindow(
                hwnd=200 + idx,
                pid=4242,
                class_name="ThunderRT6TextBox",
                window_text=f"txtBox{idx}",
                visible=True,
                parent_hwnd=200,
                wm_gettext=None,
                wm_delay_s=0.030,
            ),
        )

    # Global budget 100ms, per-call 30ms -> at most 4 calls (30, 30, 30, 10ms) then stop!
    line = wp._read_solver_progress_impl(
        4242,
        1700000100.0,
        backend=backend,
        pid_verifier=lambda _p, _c: True,
        clock=clock,
        per_call_timeout_ms=30,
        global_budget_s=0.10,
    )
    # Sole visible frame still reports stage safely even if all WM_GETTEXT timed out.
    assert line == "Unsteady Flow Simulation"
    timeouts = [call[1] for call in backend.wm_gettext_calls]
    assert timeouts == [30, 30, 30, 10]


# ---------------------------------------------------------------------------
# Low-level ctypes _Win32Backend.send_wm_gettext_timeout verification
# ---------------------------------------------------------------------------


def test_win32_backend_send_wm_gettext_timeout_uses_bounded_ctypes_buffer() -> None:
    recorded: list[tuple[int, int, int, int, int]] = []

    class _FakeUser32:
        def SendMessageTimeoutW(
            self,
            hwnd: int,
            msg: int,
            wparam: int,
            lparam: ctypes.c_void_p,
            flags: int,
            timeout_ms: int,
            result_ptr: Any,
        ) -> int:
            recorded.append((hwnd, msg, wparam, flags, timeout_ms))
            if hwnd == 999:
                # Simulate timeout / hung window.
                return 0
            # Match create_unicode_buffer's native wchar_t width on each host.
            text = "    .9039583"[: wparam - 1] if hwnd == 1 else ""
            ctypes.cast(lparam, ctypes.POINTER(ctypes.c_wchar * wparam)).contents.value = text
            result_ptr._obj.value = len(text)
            return 1

    backend = wp._Win32Backend(_FakeUser32(), lambda fn: fn)

    assert backend.send_wm_gettext_timeout(1, timeout_ms=30, max_chars=128) == "    .9039583"
    assert backend.send_wm_gettext_timeout(1, timeout_ms=30, max_chars=7) == "    .9"
    assert backend.send_wm_gettext_timeout(2, timeout_ms=25, max_chars=64) == ""
    assert backend.send_wm_gettext_timeout(999, timeout_ms=30, max_chars=128) is None
    assert backend.send_wm_gettext_timeout(1, timeout_ms=0, max_chars=128) is None

    assert recorded == [
        (1, wp._WM_GETTEXT, 128, wp._SMTO_FLAGS, 30),
        (1, wp._WM_GETTEXT, 7, wp._SMTO_FLAGS, 30),
        (2, wp._WM_GETTEXT, 64, wp._SMTO_FLAGS, 25),
        (999, wp._WM_GETTEXT, 128, wp._SMTO_FLAGS, 30),
    ]


# ---------------------------------------------------------------------------
# End-to-end ProgressParser compatibility
# ---------------------------------------------------------------------------


def test_emitted_lines_integrate_cleanly_with_progress_parser() -> None:
    window = SimulationWindow(
        start=datetime(2099, 2, 1, 0, 0, 0),
        end=datetime(2099, 2, 12, 0, 0, 0),
    )

    # 1. With SimulationWindow: timestamp drives exact progress and sim_time.
    clock = _FakeClock(start=10.0)
    parser_with_window = ProgressParser(sim_window=window, clock=clock)

    geom_line = "Geometry Preprocessor 45.2%"
    assert is_relevant_bco_line(geom_line)
    snap_geom = parser_with_window.feed_line(geom_line)
    assert snap_geom.stage == "Geometry Preprocessor"
    assert snap_geom.percent == pytest.approx(45.2)

    clock.advance(20.0)
    unsteady_line = "Unsteady Flow Simulation 11FEB2099 02:57:00 90.4%"
    assert is_relevant_bco_line(unsteady_line)
    snap_unsteady = parser_with_window.feed_line(unsteady_line)
    assert snap_unsteady.stage == "Unsteady Flow Simulation"
    assert snap_unsteady.sim_time == "11FEB2099 02:57:00"
    expected_window_pct = (
        (datetime(2099, 2, 11, 2, 57, 0) - window.start).total_seconds()
        / window.total_seconds
        * 100.0
    )
    assert snap_unsteady.percent == pytest.approx(expected_window_pct, rel=1e-4)

    post_line = "Post-Processor"
    assert is_relevant_bco_line(post_line)
    snap_post = parser_with_window.feed_line(post_line)
    assert snap_post.stage == "Post-Processor"
    assert snap_post.percent is None and snap_post.eta_seconds is None

    # 2. Without SimulationWindow: explicit percent from txtUnetProg / snapshot drives progress.
    parser_no_window = ProgressParser(sim_window=None, clock=_FakeClock())
    snap_fallback = parser_no_window.feed_line(unsteady_line)
    assert snap_fallback.stage == "Unsteady Flow Simulation"
    assert snap_fallback.sim_time == "11FEB2099 02:57:00"
    assert snap_fallback.percent == pytest.approx(90.4)

    # 3. Steady flow remains indeterminate.
    parser_steady = ProgressParser(is_steady=True, clock=_FakeClock())
    steady_line = "Steady Flow Simulation"
    assert is_relevant_bco_line(steady_line)
    snap_steady = parser_steady.feed_line(steady_line)
    assert snap_steady.stage == "Steady Flow Simulation"
    assert snap_steady.percent is None
