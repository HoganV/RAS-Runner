"""Unit tests for the Results 'Open in HEC-RAS' button and launcher helper."""

from __future__ import annotations

import functools
import json
import sys
from pathlib import Path

import pytest
from PySide6.QtWidgets import QHBoxLayout

from ras_parallel_runner.engine.ras_discovery import RasInstallation
from ras_parallel_runner.models import (
    BatchConfig,
    BatchFinishedEvent,
    OutputMode,
    PlanFinishedEvent,
    PlanQaMetrics,
    PlanState,
)
from ras_parallel_runner.ui import main_window as mw_mod
from ras_parallel_runner.ui.main_window import (
    _launch_hec_ras_project,
    _reset_frozen_dll_search_path,
)

from .test_ui_main_window import (
    _create_project_files,
    _FakeEngineServices,
    _FakeScheduler,
    _make_hardware,
    _make_snapshot,
    _TestableMainWindow,
    _wait_until,
)

pytestmark = pytest.mark.gui


def _set_output_mode(win: _TestableMainWindow, mode: OutputMode) -> None:
    combo = win.resource_panel.output_mode_combo
    idx = combo.findData(mode)
    assert idx >= 0
    combo.setCurrentIndex(idx)


def _setup_loaded_window(
    qapp,
    tmp_path: Path,
    study_name: str = "BaldEagle",
) -> tuple[_TestableMainWindow, _FakeEngineServices, Path, Path, Path]:
    prj, ras_exe, scratch = _create_project_files(tmp_path, study_name)
    inst = RasInstallation(exe=ras_exe, version="6.6", source="test")
    services = _FakeEngineServices(hardware=_make_hardware(), installations=[inst])
    services.snapshots_by_path[prj] = _make_snapshot(prj)

    win = _TestableMainWindow(services)
    win.resource_panel.scratch_edit.setText(str(scratch))
    win.show()
    qapp.processEvents()

    win.load_project_async(prj)
    _wait_until(qapp, lambda: not win._is_loading and win._snapshot is not None)
    qapp.processEvents()
    return win, services, prj, ras_exe, scratch


def _run_batch(
    qapp,
    win: _TestableMainWindow,
    services: _FakeEngineServices,
    *,
    plan_states: dict[str, PlanState],
    create_dest_prj: bool = True,
    emit_finished: bool = True,
    raise_error: str | None = None,
) -> Path | None:
    """Execute a synthetic batch through MainWindow and settle on the Results stage."""
    created_dest: dict[str, Path | None] = {"dest": None}

    def _on_run(sched: _FakeScheduler, emit) -> None:
        cfg = sched.config
        created_dest["dest"] = cfg.dest_folder
        if (
            create_dest_prj
            and cfg.output_mode is OutputMode.WORKING_COPY
            and cfg.dest_folder is not None
        ):
            cfg.dest_folder.mkdir(parents=True, exist_ok=True)
            (cfg.dest_folder / cfg.project_prj.name).write_text(
                "Proj Title=Copied Output\n", encoding="utf-8"
            )
        if raise_error is not None:
            raise RuntimeError(raise_error)
        summary: dict[str, int] = {}
        for plan in sched.plans:
            state = plan_states.get(plan.plan_number, PlanState.COMPLETED)
            summary[state.value] = summary.get(state.value, 0) + 1
            emit(
                PlanFinishedEvent(
                    plan_number=plan.plan_number,
                    state=state,
                    metrics=PlanQaMetrics(
                        completion_verified=state in {
                            PlanState.COMPLETED, PlanState.COMPLETED_WITH_WARNINGS,
                            PlanState.SKIPPED,
                        }
                    ),
                )
            )
        if emit_finished:
            emit(BatchFinishedEvent(summary=summary, manifest_path=None))

    services.scheduler_on_run = _on_run
    win.plan_model.select_plan_numbers(list(plan_states.keys()))
    win._set_stage("setup")
    qapp.processEvents()
    assert win.start_run() is True
    _wait_until(qapp, lambda: not win._is_running and win._stage == "results")
    qapp.processEvents()
    return created_dest["dest"]


class _RecordingProcess:
    """Stub Popen handle asserting non-blocking usage (wait/communicate never called)."""

    def __init__(self) -> None:
        self.wait_called = False
        self.communicate_called = False

    def wait(self, *args, **kwargs):  # pragma: no cover - must never be called
        self.wait_called = True
        raise AssertionError("Open in HEC-RAS launch must be non-blocking")

    def communicate(self, *args, **kwargs):  # pragma: no cover - must never be called
        self.communicate_called = True
        raise AssertionError("Open in HEC-RAS launch must be non-blocking")


def _expected_launch_command(ras_exe: Path, prj: Path) -> str | list[str]:
    if sys.platform == "win32":
        return f'"{ras_exe}" "{prj}"'
    return [str(ras_exe), str(prj)]


def test_working_copy_button_placement_layout_and_launch(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    win, services, prj, ras_exe, _scratch = _setup_loaded_window(qapp, tmp_path, "CustomStudy")
    try:
        # Placed immediately alongside Open Output Folder in run_header_controls.
        layout = win.table_page.run_header_controls.layout()
        assert isinstance(layout, QHBoxLayout)
        assert layout.indexOf(win.open_in_ras_btn) == layout.indexOf(win.open_dest_btn) + 1
        assert win.open_in_ras_btn.text() == "Open in HEC-RAS"
        assert not win.open_in_ras_btn.isVisible()
        assert not win.open_in_ras_btn.isEnabled()

        # Working copy with folder name differing from project filename.
        dest_folder = tmp_path / "run_out_2026"
        _set_output_mode(win, OutputMode.WORKING_COPY)
        win.resource_panel.dest_edit.setText(str(dest_folder))

        _run_batch(qapp, win, services, plan_states={"01": PlanState.COMPLETED})

        assert win.open_in_ras_btn.isVisible()
        assert win.open_in_ras_btn.isEnabled()

        # Verify compact fit at minimum window width (960x640).
        win.resize(960, 640)
        qapp.processEvents()
        dest_geo = win.open_dest_btn.geometry()
        ras_geo = win.open_in_ras_btn.geometry()
        assert ras_geo.width() > 0
        assert ras_geo.left() >= dest_geo.right()
        assert win.table_page.run_header_controls.geometry().right() <= win.table_page.width()

        # Even if another installation is selected later, launch uses last batch config ras_exe.
        other_exe = tmp_path / "hec_ras_67" / "Ras.exe"
        other_exe.parent.mkdir()
        other_exe.write_bytes(b"MZ-other")
        win._set_installations(
            [
                RasInstallation(exe=other_exe, version="6.7", source="test"),
                RasInstallation(exe=ras_exe, version="6.6", source="test"),
            ]
        )
        win.ras_combo.setCurrentIndex(0)
        assert win.selected_installation().exe == other_exe

        calls: list[tuple[str | list[str], dict]] = []
        proc = _RecordingProcess()

        def _fake_popen(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return proc

        monkeypatch.setattr(
            mw_mod,
            "_launch_hec_ras_project",
            functools.partial(_launch_hec_ras_project, popen=_fake_popen),
        )

        win.open_in_ras_btn.click()
        qapp.processEvents()

        expected_prj = dest_folder / prj.name
        assert len(calls) == 1
        cmd, kwargs = calls[0]
        assert cmd == _expected_launch_command(ras_exe, expected_prj)
        assert kwargs["shell"] is False
        assert kwargs["cwd"] == str(dest_folder)
        assert kwargs["close_fds"] is True
        assert not proc.wait_called
        assert not proc.communicate_called
        assert not win.warnings_shown
    finally:
        win.close()


def test_confirmed_in_place_and_all_smart_skipped_use_original_project(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    win, services, prj, ras_exe, _scratch = _setup_loaded_window(qapp, tmp_path, "InPlaceBasin")
    try:
        calls: list[tuple[str | list[str], dict]] = []
        monkeypatch.setattr(
            mw_mod,
            "_launch_hec_ras_project",
            functools.partial(
                _launch_hec_ras_project,
                popen=lambda cmd, **kwargs: (calls.append((cmd, kwargs)), _RecordingProcess())[1],
            ),
        )

        # 1. All Smart Skipped in Working Copy (no copied .prj in dest) -> original project.
        dest_folder = tmp_path / "skipped_dest"
        _set_output_mode(win, OutputMode.WORKING_COPY)
        win.resource_panel.dest_edit.setText(str(dest_folder))
        _run_batch(
            qapp,
            win,
            services,
            plan_states={"01": PlanState.SKIPPED, "02": PlanState.SKIPPED},
            create_dest_prj=False,
        )
        assert win.open_in_ras_btn.isEnabled()
        win.open_in_ras_btn.click()
        assert calls[-1][0] == _expected_launch_command(ras_exe, prj)

        # 2. Mixed Smart Skipped + Completed in Working Copy -> dest working copy project.
        dest_mixed = tmp_path / "mixed_dest"
        win.resource_panel.dest_edit.setText(str(dest_mixed))
        _run_batch(
            qapp,
            win,
            services,
            plan_states={"01": PlanState.SKIPPED, "02": PlanState.COMPLETED},
            create_dest_prj=True,
        )
        assert win.open_in_ras_btn.isEnabled()
        win.open_in_ras_btn.click()
        assert calls[-1][0] == _expected_launch_command(ras_exe, dest_mixed / prj.name)

        # 3. Confirmed In-Place -> original project.
        _set_output_mode(win, OutputMode.IN_PLACE)
        monkeypatch.setattr(win, "_confirm_copyback", lambda _cfg: True)
        _run_batch(
            qapp,
            win,
            services,
            plan_states={"01": PlanState.COMPLETED},
            create_dest_prj=False,
        )
        assert win._last_batch_config is not None
        assert win._last_batch_config.in_place_confirmed is True
        assert win.open_in_ras_btn.isEnabled()
        win.open_in_ras_btn.click()
        assert calls[-1][0] == _expected_launch_command(ras_exe, prj)

        # 4. Unconfirmed In-Place guard -> disabled and does not launch.
        win._last_batch_config.in_place_confirmed = False
        win._update_controls_state()
        assert not win.open_in_ras_btn.isEnabled()
        prev_count = len(calls)
        win._open_results_in_hec_ras()
        assert len(calls) == prev_count
        assert win.warnings_shown
    finally:
        win.close()


def test_guards_missing_files_stale_run_remote_and_no_imported_executable(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    win, services, prj, ras_exe, scratch = _setup_loaded_window(qapp, tmp_path, "GuardedStudy")
    try:
        calls: list[str | list[str]] = []
        monkeypatch.setattr(
            mw_mod,
            "_launch_hec_ras_project",
            functools.partial(
                _launch_hec_ras_project,
                popen=lambda cmd, **kwargs: (calls.append(cmd), _RecordingProcess())[1],
            ),
        )

        # 1. Imported manifest with foreign ras_exe must NEVER enable or supply executable.
        foreign_exe = tmp_path / "untrusted" / "evil.exe"
        foreign_exe.parent.mkdir()
        foreign_exe.write_bytes(b"MZ-evil")
        manifest_path = tmp_path / "imported_manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "project_prj": str(prj),
                    "ras_exe": str(foreign_exe),
                    "dest_folder": str(prj.parent),
                    "plans": [],
                }
            ),
            encoding="utf-8",
        )
        services.retry_plan_ids = []
        assert win.load_manifest_for_retry(manifest_path) is True
        win._set_stage("results")
        qapp.processEvents()
        assert not win.open_in_ras_btn.isEnabled()
        win._open_results_in_hec_ras()
        assert calls == []

        # 2. Working copy run where dest .prj was NOT created -> disabled.
        dest_missing = tmp_path / "missing_dest"
        _set_output_mode(win, OutputMode.WORKING_COPY)
        win.resource_panel.dest_edit.setText(str(dest_missing))
        _run_batch(
            qapp,
            win,
            services,
            plan_states={"01": PlanState.COMPLETED},
            create_dest_prj=False,
        )
        assert not win.open_in_ras_btn.isEnabled()

        # 3. Working copy where dest .prj exists then vanishes before click -> warns, no launch.
        dest_ok = tmp_path / "valid_dest"
        win.resource_panel.dest_edit.setText(str(dest_ok))
        _run_batch(
            qapp,
            win,
            services,
            plan_states={"01": PlanState.COMPLETED},
            create_dest_prj=True,
        )
        assert win.open_in_ras_btn.isEnabled()
        (dest_ok / prj.name).unlink()
        win.warnings_shown.clear()
        win._open_results_in_hec_ras()
        assert calls == []
        assert not win.open_in_ras_btn.isEnabled()
        assert win.warnings_shown

        # Recreate dest .prj, delete ras_exe -> disabled & warns.
        (dest_ok / prj.name).write_text("Proj Title=Restored\n", encoding="utf-8")
        win._update_controls_state()
        assert win.open_in_ras_btn.isEnabled()
        ras_exe.unlink()
        win.warnings_shown.clear()
        win._open_results_in_hec_ras()
        assert calls == []
        assert not win.open_in_ras_btn.isEnabled()
        assert win.warnings_shown
        ras_exe.write_bytes(b"MZ-stub")
        win._update_controls_state()
        assert win.open_in_ras_btn.isEnabled()

        # 4. Remote run config -> disabled (local Results only).
        win._last_batch_config = BatchConfig(
            project_prj=prj,
            ras_exe=ras_exe,
            ras_version="6.6",
            selected_plans=["01"],
            max_workers=1,
            num_cores=1,
            output_mode=OutputMode.WORKING_COPY,
            dest_folder=dest_ok,
            scratch_root=scratch,
            remote_profile=tmp_path / "worker.json",
            remote_backend="docker",
        )
        win._update_controls_state()
        assert not win.open_in_ras_btn.isEnabled()

        # Restore local config and verify stale-run guards.
        win._last_batch_config.remote_profile = None
        win._last_batch_config.remote_backend = None
        win._update_controls_state()
        assert win.open_in_ras_btn.isEnabled()

        # Dirty project path -> stale-run guard disables button.
        win._project_path_dirty = True
        win._update_controls_state()
        assert not win.open_in_ras_btn.isEnabled()
        win._project_path_dirty = False
        win._update_controls_state()
        assert win.open_in_ras_btn.isEnabled()

        # Reloading same project invalidates stale run.
        win.load_project_async(prj)
        _wait_until(qapp, lambda: not win._is_loading)
        win._set_stage("results")
        qapp.processEvents()
        assert not win.open_in_ras_btn.isEnabled()

        # Scheduler error run -> disabled.
        dest_err = tmp_path / "err_dest"
        win.resource_panel.dest_edit.setText(str(dest_err))
        _run_batch(
            qapp,
            win,
            services,
            plan_states={"01": PlanState.COMPLETED},
            create_dest_prj=True,
            raise_error="boom",
        )
        assert not win.open_in_ras_btn.isEnabled()

        # All cancelled run -> disabled even in confirmed in-place mode.
        _set_output_mode(win, OutputMode.IN_PLACE)
        monkeypatch.setattr(win, "_confirm_copyback", lambda _cfg: True)
        _run_batch(
            qapp,
            win,
            services,
            plan_states={"01": PlanState.CANCELLED},
            create_dest_prj=False,
        )
        assert not win.open_in_ras_btn.isEnabled()
        assert calls == []
    finally:
        win.close()


def test_popen_failure_reports_warning_without_crashing(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    win, services, prj, _ras_exe, _scratch = _setup_loaded_window(qapp, tmp_path, "LaunchFail")
    try:
        dest_folder = tmp_path / "fail_launch_dest"
        _set_output_mode(win, OutputMode.WORKING_COPY)
        win.resource_panel.dest_edit.setText(str(dest_folder))
        _run_batch(qapp, win, services, plan_states={"01": PlanState.COMPLETED})

        def _boom(*args, **kwargs):
            raise OSError("Access denied")

        monkeypatch.setattr(
            mw_mod,
            "_launch_hec_ras_project",
            functools.partial(_launch_hec_ras_project, popen=_boom),
        )
        win.warnings_shown.clear()
        win.open_in_ras_btn.click()
        qapp.processEvents()
        assert len(win.warnings_shown) == 1
        assert "Access denied" in win.warnings_shown[0][1]
    finally:
        win.close()


@pytest.mark.parametrize(
    ("platform", "exe_folder", "project_folder"),
    [
        ("win32", "HEC-RAS", "Models"),
        ("win32", "Program Files", "Models"),
        ("win32", "Program Files", "Model Results"),
        ("linux", "Program Files", "Model Results"),
    ],
)
def test_launch_command_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    exe_folder: str,
    project_folder: str,
) -> None:
    # Use relative paths so the temp directory name cannot add accidental spaces.
    monkeypatch.chdir(tmp_path)
    ras_exe = Path(exe_folder) / "Ras.exe"
    prj = Path(project_folder) / "Muncie.prj"
    for path in (ras_exe, prj):
        path.parent.mkdir()
        path.touch()
    monkeypatch.setattr(mw_mod.sys, "platform", platform)
    monkeypatch.setattr(mw_mod.subprocess, "CREATE_NEW_PROCESS_GROUP", 512, raising=False)

    def _fake_popen(cmd, **kwargs):
        expected_kwargs = {"cwd": str(prj.parent), "shell": False, "close_fds": True}
        if platform == "win32":
            assert cmd == f'"{ras_exe}" "{prj}"'
            expected_kwargs["creationflags"] = 512
        else:
            assert cmd == [str(ras_exe), str(prj)]
        assert kwargs == expected_kwargs
        return _RecordingProcess()

    assert isinstance(_launch_hec_ras_project(ras_exe, prj, popen=_fake_popen), _RecordingProcess)


@pytest.mark.parametrize(
    ("exe_name", "project_name"),
    [('Ras" broken.exe', "Muncie.prj"), ("Ras.exe", 'Muncie" broken.prj')],
)
def test_windows_launch_rejects_quotes_in_paths(
    monkeypatch: pytest.MonkeyPatch, exe_name: str, project_name: str
) -> None:
    monkeypatch.setattr(mw_mod.sys, "platform", "win32")

    def _unexpected_popen(*args, **kwargs):
        pytest.fail("Invalid Windows paths must be rejected before launch")

    with pytest.raises(ValueError, match="cannot contain double quotes"):
        _launch_hec_ras_project(Path(exe_name), Path(project_name), popen=_unexpected_popen)


@pytest.mark.parametrize("raise_in_popen", [False, True])
def test_pyinstaller_dll_search_path_temporary_reset_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raise_in_popen: bool
) -> None:
    prj, ras_exe, _scratch = _create_project_files(tmp_path, "FrozenDll")
    meipass = r"C:\Temp\_MEI12345"
    events: list[tuple[str, object]] = []

    class _CallableFn:
        def __init__(self, fn) -> None:
            self._fn = fn
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self._fn(*args)

    def _get_dll_dir(buf_len: int, buf) -> int:
        if buf_len == 0:
            return len(meipass) + 1
        buf.value = meipass
        return len(meipass)

    def _set_dll_dir(value: str | None) -> int:
        events.append(("SetDllDirectoryW", value))
        return 1

    fake_k32 = type(
        "_FakeKernel32",
        (),
        {
            "GetDllDirectoryW": _CallableFn(_get_dll_dir),
            "SetDllDirectoryW": _CallableFn(_set_dll_dir),
        },
    )()

    monkeypatch.setattr(mw_mod.sys, "platform", "win32")
    monkeypatch.setattr(mw_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(mw_mod.sys, "_MEIPASS", meipass, raising=False)
    monkeypatch.setattr(mw_mod.ctypes, "WinDLL", lambda name, **kw: fake_k32, raising=False)

    def _fake_popen(cmd, **kwargs):
        events.append(("Popen", (cmd, kwargs["shell"])))
        if raise_in_popen:
            raise OSError("spawn failed")
        return _RecordingProcess()

    if raise_in_popen:
        with pytest.raises(OSError, match="spawn failed"):
            _launch_hec_ras_project(ras_exe, prj, popen=_fake_popen)
    else:
        proc = _launch_hec_ras_project(ras_exe, prj, popen=_fake_popen)
        assert isinstance(proc, _RecordingProcess)

    assert events == [
        ("SetDllDirectoryW", None),
        ("Popen", (f'"{ras_exe}" "{prj}"', False)),
        ("SetDllDirectoryW", meipass),
    ]


def test_pyinstaller_dll_reset_noop_when_not_frozen_or_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Non-frozen: never touches ctypes.WinDLL.
    monkeypatch.setattr(mw_mod.sys, "frozen", False, raising=False)
    monkeypatch.setattr(
        mw_mod.ctypes,
        "WinDLL",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("WinDLL should not be called")),
        raising=False,
    )
    with _reset_frozen_dll_search_path():
        pass

    # Frozen, but GetDllDirectoryW reports 0 -> no SetDllDirectoryW call needed.
    set_calls: list[object] = []

    class _EmptyK32:
        class _Fn:
            def __init__(self, fn) -> None:
                self._fn = fn
                self.argtypes = None
                self.restype = None

            def __call__(self, *args):
                return self._fn(*args)

        def __init__(self) -> None:
            self.GetDllDirectoryW = self._Fn(lambda buf_len, buf: 0)
            self.SetDllDirectoryW = self._Fn(lambda value: (set_calls.append(value), 1)[1])

    monkeypatch.setattr(mw_mod.sys, "platform", "win32")
    monkeypatch.setattr(mw_mod.sys, "frozen", True, raising=False)
    monkeypatch.setattr(mw_mod.ctypes, "WinDLL", lambda name, **kw: _EmptyK32(), raising=False)
    with _reset_frozen_dll_search_path():
        pass
    assert set_calls == []


@pytest.mark.parametrize("mode", list(OutputMode))
def test_no_verified_output_cannot_open_old_results(qapp, tmp_path, monkeypatch, mode):
    win, services, *_ = _setup_loaded_window(qapp, tmp_path)
    try:
        _set_output_mode(win, mode)
        monkeypatch.setattr(win, "_confirm_copyback", lambda config: True)
        _run_batch(qapp, win, services, plan_states={"01": PlanState.FAILED})
        assert not win.open_in_ras_btn.isEnabled()
        assert "verified" in win.open_in_ras_btn.toolTip()
        job = win.plan_model.job_for_plan("01")
        job.state = PlanState.COMPLETED
        assert win._resolve_open_in_ras_target()[1] is None
        job.state = PlanState.SKIPPED
        assert win._resolve_open_in_ras_target()[1] is None
    finally:
        win.close()


@pytest.mark.parametrize(
    ("states", "expected"),
    [
        ({"01": PlanState.CANCELLED}, ["01"]),
        ({"01": PlanState.FAILED, "02": PlanState.COMPLETED_WITH_WARNINGS,
          "03": PlanState.CANCELLED, "04": PlanState.SKIPPED}, ["01", "03"]),
    ],
)
def test_resume_unfinished_uses_new_working_copy(qapp, tmp_path, states, expected):
    win, services, *_ = _setup_loaded_window(qapp, tmp_path)
    try:
        prev = _run_batch(qapp, win, services, plan_states=states)
        assert win.resume_unfinished_btn.isVisible()
        win.resume_unfinished_btn.click()
        assert win._stage == "setup"
        assert win.plan_model.selected_plan_numbers() == expected
        panel = win.resource_panel
        assert panel.dest_folder() != prev
        assert panel.output_mode == OutputMode.WORKING_COPY
        assert panel.preferred_smart_skip and not panel.smart_skip_check.isChecked()
        win.back_btn.click()
        assert panel.smart_skip_check.isChecked()
    finally:
        win.close()
