"""Offscreen unit tests for MainWindow workflows using real models and fake EngineServices."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent

from ras_parallel_runner.engine.hardware import HardwareInfo, assess_budget
from ras_parallel_runner.engine.project_loader import ProjectSnapshot
from ras_parallel_runner.engine.ras_discovery import RasInstallation
from ras_parallel_runner.models import (
    AffinityMode,
    BatchConfig,
    BatchFinishedEvent,
    ExistingResultStatus,
    LogEvent,
    OutputMode,
    PlanDescriptor,
    PlanFinishedEvent,
    PlanProgressEvent,
    PlanQaMetrics,
    PlanState,
    PlanStateEvent,
    QueueOrder,
    WorkerStatusEvent,
)
from ras_parallel_runner.ui.engine_adapter import EngineServices
from ras_parallel_runner.ui.main_window import MainWindow
from ras_parallel_runner.ui.plan_table_model import PlanTableModel
from ras_parallel_runner.ui.settings_dialog import AdvancedRunSettings

pytestmark = pytest.mark.gui


def _wait_until(qapp, predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    """Pump the Qt event loop until predicate() becomes truthy or timeout expires."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    qapp.processEvents()
    assert predicate(), f"Timed out after {timeout:.1f}s waiting for UI condition"


def _make_hardware(*, physical_cores: int = 16, total_ram_gb: float = 64.0) -> HardwareInfo:
    return HardwareInfo(
        physical_cores=physical_cores,
        logical_cores=physical_cores * 2,
        available_ram_gb=total_ram_gb * 0.75,
        total_ram_gb=total_ram_gb,
    )


def _make_plans() -> list[PlanDescriptor]:
    return [
        PlanDescriptor(
            plan_number="01",
            plan_title="10-yr Frequent Storm",
            short_id="10yr",
            geometry_number="01",
            flow_number="01",
            is_steady=False,
            configured_cores=4,
            existing_status=ExistingResultStatus.COMPLETE,
            prior_runtime_seconds=180.0,
        ),
        PlanDescriptor(
            plan_number="02",
            plan_title="100-yr Design Storm",
            short_id="100yr",
            geometry_number="01",
            flow_number="02",
            is_steady=False,
            configured_cores=4,
            existing_status=ExistingResultStatus.STALE,
            prior_runtime_seconds=420.0,
        ),
        PlanDescriptor(
            plan_number="03",
            plan_title="500-yr Extreme Event",
            short_id="500yr",
            geometry_number="02",
            flow_number="03",
            is_steady=False,
            configured_cores=2,
            existing_status=ExistingResultStatus.MISSING,
            prior_runtime_seconds=600.0,
        ),
        PlanDescriptor(
            plan_number="04",
            plan_title="Steady Base Profile",
            short_id="Base",
            geometry_number="02",
            flow_number="01",
            is_steady=True,
            configured_cores=2,
            existing_status=ExistingResultStatus.INCOMPLETE,
        ),
    ]


def _make_snapshot(
    prj_path: Path,
    *,
    is_metric: bool = False,
    plans: list[PlanDescriptor] | None = None,
    warnings: list[str] | None = None,
) -> ProjectSnapshot:
    return ProjectSnapshot(
        project_prj=prj_path,
        project_title=prj_path.stem,
        is_metric=is_metric,
        plans=list(plans if plans is not None else _make_plans()),
        warnings=list(warnings or []),
    )


class _FakeScheduler:
    """Thread-safe fake BatchScheduler driven from MainWindow's background thread."""

    def __init__(
        self,
        config: BatchConfig,
        plans: list[PlanDescriptor],
        emit: Callable[[object], None],
        on_run: Callable[[_FakeScheduler, Callable[[object], None]], None],
    ) -> None:
        self.config = config
        self.plans = plans
        self._emit = emit
        self._on_run = on_run
        self.stop_calls = 0
        self.cancel_calls = 0
        self.started_event = threading.Event()
        self.stop_event = threading.Event()
        self.cancel_event = threading.Event()

    def run(self) -> None:
        self.started_event.set()
        self._on_run(self, self._emit)

    def stop_after_current(self) -> None:
        self.stop_calls += 1
        self.stop_event.set()

    def cancel_all(self) -> None:
        self.cancel_calls += 1
        self.cancel_event.set()


class _FakeEngineServices(EngineServices):
    """Fake EngineServices returning real domain/engine dataclasses."""

    def __init__(
        self,
        *,
        hardware: HardwareInfo,
        installations: list[RasInstallation],
        tcu_accepted: bool = True,
        tcu_message: str = "Accepted in HKCU registry",
    ) -> None:
        self.hardware = hardware
        self.installations = list(installations)
        self.tcu_accepted = tcu_accepted
        self.tcu_message = tcu_message
        self.snapshots_by_path: dict[Path, ProjectSnapshot] = {}
        self.load_errors_by_path: dict[Path, Exception] = {}
        self.load_hooks: dict[Path, Callable[[], None]] = {}
        self.scheduler_on_run: Callable[[_FakeScheduler, Callable[[object], None]], None] = (
            lambda _sched, _emit: None
        )
        self.created_schedulers: list[_FakeScheduler] = []
        self.tcu_checks: list[tuple[Path, str]] = []
        self.retry_plan_ids: list[str] = []
        self.retry_calls: list[tuple[Path, Path]] = []
        self.csv_exports: list[tuple[Path, Path]] = []
        self.md_exports: list[tuple[Path, Path]] = []
        self.export_error: Exception | None = None

    def detect_hardware(self) -> HardwareInfo:
        return self.hardware

    def assess_budget(
        self,
        hw: HardwareInfo,
        *,
        workers: int,
        cores: int,
        ram_per_worker_gb: float = 4.0,
    ) -> tuple[str, str]:
        return assess_budget(hw, workers=workers, cores=cores, ram_per_worker_gb=ram_per_worker_gb)

    def discover_installations(self) -> list[RasInstallation]:
        return list(self.installations)

    def identify_installation(self, exe_path: Path) -> RasInstallation:
        return RasInstallation(exe=exe_path, version="6.6", source="custom")

    def check_tcu(self, ras_exe: Path, version: str) -> tuple[bool, str]:
        self.tcu_checks.append((ras_exe, version))
        return (self.tcu_accepted, self.tcu_message)

    def load_project(
        self,
        project_prj: Path,
        *,
        ras_exe: Path | None = None,
    ) -> ProjectSnapshot:
        hook = self.load_hooks.get(project_prj)
        if hook is not None:
            hook()
        err = self.load_errors_by_path.get(project_prj)
        if err is not None:
            raise err
        snap = self.snapshots_by_path.get(project_prj)
        if snap is None:
            raise RuntimeError(f"Unexpected project path: {project_prj}")
        return snap

    def create_scheduler(
        self,
        *,
        config: BatchConfig,
        plans: Sequence[PlanDescriptor],
        emit: Callable[[object], None],
    ) -> _FakeScheduler:
        sched = _FakeScheduler(
            config=config,
            plans=list(plans),
            emit=emit,
            on_run=self.scheduler_on_run,
        )
        self.created_schedulers.append(sched)
        return sched

    def retry_plans(self, manifest_path: Path, project_prj: Path) -> list[str]:
        self.retry_calls.append((manifest_path, project_prj))
        return list(self.retry_plan_ids)

    def export_csv(self, manifest_path: Path, output_path: Path) -> Path:
        if self.export_error is not None:
            raise self.export_error
        self.csv_exports.append((manifest_path, output_path))
        output_path.write_text("plan,state\n02,completed\n", encoding="utf-8")
        return output_path

    def export_markdown(self, manifest_path: Path, output_path: Path) -> Path:
        if self.export_error is not None:
            raise self.export_error
        self.md_exports.append((manifest_path, output_path))
        output_path.write_text("# Run QA Report\n\n- p02: completed\n", encoding="utf-8")
        return output_path


class _TestableMainWindow(MainWindow):
    """MainWindow subclass with non-blocking confirmation/warning hooks for offscreen tests."""

    def __init__(self, services: EngineServices) -> None:
        self.warnings_shown: list[tuple[str, str]] = []
        self.red_budget_prompts: list[str] = []
        self.red_budget_answer: bool = False
        self.close_confirm_calls: int = 0
        self.close_confirm_answer: bool = False
        super().__init__(services=services)

    def _show_warning(self, title: str, message: str) -> None:
        self.warnings_shown.append((title, message))

    def _confirm_red_budget(self, message: str) -> bool:
        self.red_budget_prompts.append(message)
        return self.red_budget_answer

    def _confirm_close_while_running(self) -> bool:
        self.close_confirm_calls += 1
        return self.close_confirm_answer


def _create_project_files(tmp_path: Path, name: str = "BaldEagle") -> tuple[Path, Path, Path]:
    ras_dir = tmp_path / "hec_ras_66"
    ras_dir.mkdir(exist_ok=True)
    ras_exe = ras_dir / "Ras.exe"
    if not ras_exe.exists():
        ras_exe.write_bytes(b"MZ-stub")

    proj_dir = tmp_path / name
    proj_dir.mkdir(exist_ok=True)
    prj = proj_dir / f"{name}.prj"
    prj.write_text("Proj Title=Synthetic Study\n", encoding="utf-8")

    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    return prj, ras_exe, scratch


def test_async_project_load_updates_units_warnings_selection_and_filtering(
    qapp, tmp_path: Path
) -> None:
    prj, ras_exe, scratch = _create_project_files(tmp_path, "MetricBasin")
    inst = RasInstallation(exe=ras_exe, version="6.6", source="test")
    services = _FakeEngineServices(hardware=_make_hardware(), installations=[inst])
    services.snapshots_by_path[prj] = _make_snapshot(
        prj,
        is_metric=True,
        warnings=["Plan p04 uses legacy steady solver", "OneDrive path check recommended"],
    )

    win = _TestableMainWindow(services)
    try:
        win.resource_panel.scratch_edit.setText(str(scratch))
        win.load_project_async(prj)
        _wait_until(qapp, lambda: not win._is_loading and win._snapshot is not None)

        assert win.plan_stack.currentIndex() == 1
        assert win.unit_badge.text() == "Units: SI Metric (m)"
        assert win.resource_panel.advanced_settings.max_wsel_error_warn == pytest.approx(0.03)
        assert not win.warnings_banner.isHidden()
        assert "legacy steady solver" in win.warnings_label.text()
        assert win.selection_count_label.text() == "Selected: 3 / 4"
        assert win.run_btn.text() == "Run selected (3)"
        assert win.run_btn.isEnabled()

        # Filter to a non-matching term -> shows empty filter banner, Clear restores all rows
        win.plan_filter_edit.setText("nonexistent-plan-xyz")
        assert win.plan_proxy.rowCount() == 0
        assert not win.empty_filter_bar.isHidden()

        win.clear_filter_btn.click()
        assert win.plan_proxy.rowCount() == 4
        assert win.empty_filter_bar.isHidden()

        # Filter by status ("stale_missing") and verify Space key toggles selection
        stale_idx = win.status_filter_combo.findData("stale_missing")
        win.status_filter_combo.setCurrentIndex(stale_idx)
        assert win.plan_proxy.rowCount() == 3

        first_proxy = win.plan_proxy.index(0, PlanTableModel.COL_PLAN)
        win.plan_table.setCurrentIndex(first_proxy)
        space_event = QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier
        )
        assert win.eventFilter(win.plan_table, space_event) is True
        assert win.selection_count_label.text() == "Selected: 2 / 4"
        assert win.run_btn.text() == "Run selected (2)"
    finally:
        win.close()


def test_async_load_missing_file_dirty_path_and_stale_generation_guard(
    qapp, tmp_path: Path
) -> None:
    prj_a, ras_exe, scratch = _create_project_files(tmp_path, "ProjectA")
    prj_b, _, _ = _create_project_files(tmp_path, "ProjectB")
    prj_bad, _, _ = _create_project_files(tmp_path, "ProjectBad")

    inst = RasInstallation(exe=ras_exe, version="6.6", source="test")
    services = _FakeEngineServices(hardware=_make_hardware(), installations=[inst])
    services.snapshots_by_path[prj_a] = _make_snapshot(
        prj_a,
        plans=_make_plans()[:2],
    )
    services.snapshots_by_path[prj_b] = _make_snapshot(
        prj_b,
        is_metric=True,
        plans=_make_plans()[2:],
    )
    services.load_errors_by_path[prj_bad] = ValueError("Corrupted .prj header")

    # Block ProjectA load so ProjectB finishes first, then release ProjectA (stale generation).
    proj_a_entered = threading.Event()
    release_proj_a = threading.Event()

    def _slow_hook() -> None:
        proj_a_entered.set()
        release_proj_a.wait(timeout=5.0)

    services.load_hooks[prj_a] = _slow_hook

    win = _TestableMainWindow(services)
    try:
        win.resource_panel.scratch_edit.setText(str(scratch))

        # 1. Out-of-order concurrent loads: stale generation #1 must not overwrite #2
        win.load_project_async(prj_a)
        assert proj_a_entered.wait(timeout=3.0)
        win.load_project_async(prj_b)
        _wait_until(qapp, lambda: not win._is_loading and win._loaded_prj_path == prj_b)

        release_proj_a.set()
        # Pump briefly to ensure stale signal from generation #1 has been delivered and ignored
        deadline = time.monotonic() + 0.2
        while time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)

        assert win._loaded_prj_path == prj_b
        assert win.plan_model.rowCount() == 2
        assert win.plan_model.job_at(0).plan_number == "03"
        assert win.unit_badge.text() == "Units: SI Metric (m)"

        # 2. Editing project_edit marks path dirty and blocks running until restored
        win.project_edit.textEdited.emit(str(tmp_path / "Other.prj"))
        assert win._project_path_dirty is True
        assert not win.run_btn.isEnabled()
        assert "reload" in win.run_btn.toolTip().lower()

        win.project_edit.textEdited.emit(str(prj_b))
        assert win._project_path_dirty is False
        assert win.run_btn.isEnabled()

        # 3. Loading a missing file sets dirty flag, shows banner, and disables Run
        missing_prj = tmp_path / "DoesNotExist" / "Missing.prj"
        win.load_project_async(missing_prj)
        assert win._project_path_dirty is True
        assert not win.run_btn.isEnabled()
        assert "does not exist" in win.warnings_label.text().lower()

        # 4. Async load failure logs error and surfaces warning banner
        win.load_project_async(prj_bad)
        _wait_until(
            qapp,
            lambda: not win._is_loading and "Corrupted .prj header" in win.warnings_label.text(),
        )
        assert (
            "Project load failed: Corrupted .prj header" in win.log_console.text_edit.toPlainText()
        )
        assert win.statusBar().currentMessage() == "Project load failed"
    finally:
        release_proj_a.set()
        win.close()


def test_empty_selection_invalid_dest_and_tcu_blocking_with_recheck(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prj, ras_exe, scratch = _create_project_files(tmp_path, "TcuStudy")
    inst = RasInstallation(exe=ras_exe, version="6.6", source="test")
    services = _FakeEngineServices(
        hardware=_make_hardware(),
        installations=[inst],
        tcu_accepted=False,
        tcu_message="TCU registry key missing for 6.6",
    )
    services.snapshots_by_path[prj] = _make_snapshot(prj)

    # Patch TcuStatusDialog.exec so calling start_run() never hangs offscreen.
    dialog_exec_count = 0
    accept_on_next_dialog = False

    def _fake_tcu_exec(self) -> int:
        nonlocal dialog_exec_count
        dialog_exec_count += 1
        if accept_on_next_dialog:
            services.tcu_accepted = True
            services.tcu_message = "Accepted in HKCU registry"
            self.recheck_btn.click()
        return 0

    monkeypatch.setattr("ras_parallel_runner.ui.main_window.TcuStatusDialog.exec", _fake_tcu_exec)

    win = _TestableMainWindow(services)
    try:
        win.resource_panel.scratch_edit.setText(str(scratch))
        win.load_project_async(prj)
        _wait_until(qapp, lambda: not win._is_loading and win._snapshot is not None)

        # Blocked by unaccepted TCU
        assert "TCU Required" in win.tcu_badge.text()
        assert not win.run_btn.isEnabled()
        assert "TCU must be accepted" in win.run_btn.toolTip()

        assert win.start_run() is False
        assert dialog_exec_count == 1
        assert len(services.created_schedulers) == 0
        assert any("TCU must be accepted" in msg for _, msg in win.warnings_shown)

        # User clicks TCU badge and accepts TCU -> Run enables
        accept_on_next_dialog = True
        win.tcu_badge.click()
        assert dialog_exec_count == 2
        assert "TCU OK" in win.tcu_badge.text()
        assert win.run_btn.isEnabled()

        # Empty selection blocks run
        win.select_none_btn.click()
        assert win.run_btn.text() == "Run selected (0)"
        assert not win.run_btn.isEnabled()
        assert win.start_run() is False
        assert "Select at least one plan" in win.warnings_shown[-1][1]

        # Destination inside source project folder blocks run
        win.select_stale_btn.click()
        assert win.run_btn.isEnabled()
        win.resource_panel.dest_edit.setText(str(prj.parent / "nested_out"))
        assert not win.run_btn.isEnabled()
        assert "non-overlapping with the source project" in win.run_btn.toolTip()
        assert win.start_run() is False
    finally:
        win.close()


def test_batch_config_generation_and_background_thread_worker_events(
    qapp, tmp_path: Path
) -> None:
    prj, ras_exe, scratch = _create_project_files(tmp_path, "RunStudy")
    inst = RasInstallation(exe=ras_exe, version="6.6", source="test")
    services = _FakeEngineServices(hardware=_make_hardware(), installations=[inst])
    services.snapshots_by_path[prj] = _make_snapshot(prj)

    manifest_file = tmp_path / "RunStudy_run_manifest.json"
    manifest_file.write_text('{"plans": []}', encoding="utf-8")

    mid_run_reached = threading.Event()
    allow_finish = threading.Event()

    def _on_run(sched: _FakeScheduler, emit: Callable[[object], None]) -> None:
        emit(WorkerStatusEvent(worker_id=1, plan_number="02", status_text="Staging"))
        emit(WorkerStatusEvent(worker_id=2, plan_number="03", status_text="Staging"))
        emit(PlanStateEvent(plan_number="02", state=PlanState.RUNNING, worker_id=1))
        emit(PlanStateEvent(plan_number="03", state=PlanState.RUNNING, worker_id=2))
        emit(
            PlanProgressEvent(
                plan_number="02",
                worker_id=1,
                stage="Unsteady",
                percent=55.0,
                sim_time="02JAN2024 0600",
                eta_seconds=75.0,
            )
        )
        emit(
            LogEvent(
                timestamp="10:15:00",
                level="INFO",
                text="Worker 1 started unsteady solver",
                worker_id=1,
                plan_number="02",
            )
        )
        mid_run_reached.set()
        allow_finish.wait(timeout=5.0)

        emit(
            PlanFinishedEvent(
                plan_number="02",
                state=PlanState.COMPLETED,
                metrics=PlanQaMetrics(
                    completion_verified=True,
                    wall_seconds=90.0,
                    volume_error_pct=0.12,
                    max_wsel_error=0.02,
                    warning_count=0,
                    error_count=0,
                    output_hdf=sched.config.dest_folder / "RunStudy.p02.hdf",
                ),
            )
        )
        emit(
            PlanFinishedEvent(
                plan_number="03",
                state=PlanState.COMPLETED_WITH_WARNINGS,
                metrics=PlanQaMetrics(
                    completion_verified=True,
                    wall_seconds=140.0,
                    volume_error_pct=1.85,
                    max_wsel_error=0.14,
                    warning_count=4,
                    error_count=0,
                    summary_message="Volume error > threshold",
                ),
            )
        )
        emit(
            PlanFinishedEvent(
                plan_number="04",
                state=PlanState.FAILED,
                metrics=PlanQaMetrics(
                    completion_verified=False,
                    wall_seconds=22.0,
                    error_count=2,
                    summary_message="Steady profile diverged",
                ),
            )
        )
        emit(
            BatchFinishedEvent(
                summary={"completed": 1, "completed_with_warnings": 1, "failed": 1},
                manifest_path=manifest_file,
            )
        )

    services.scheduler_on_run = _on_run

    win = _TestableMainWindow(services)
    try:
        dest = tmp_path / "RunStudy_batch_out"
        win.resource_panel.scratch_edit.setText(str(scratch))
        win.load_project_async(prj)
        _wait_until(qapp, lambda: not win._is_loading and win._snapshot is not None)

        # Configure run options & advanced settings
        win.resource_panel.dest_edit.setText(str(dest))
        win.resource_panel.workers_spin.setValue(2)
        win.resource_panel.cores_spin.setValue(3)
        win.resource_panel.smart_skip_check.setChecked(False)
        win.resource_panel.clear_geompre_check.setChecked(True)
        assert win.resource_panel.dedup_check.isChecked()
        win.resource_panel.dedup_check.setChecked(False)
        win.resource_panel.force_geompre_check.setChecked(True)
        win.resource_panel.keep_failed_check.setChecked(False)
        win.resource_panel._advanced = AdvancedRunSettings(
            max_vol_error_pct_warn=1.5,
            max_wsel_error_warn=0.12,
            affinity_mode=AffinityMode.HECRAS_DEFAULT,
            max_runtime_minutes=30,
            compute_sha256=True,
            wsel_customized=True,
        )

        assert win.start_run() is True
        assert mid_run_reached.wait(timeout=3.0)

        # Wait for queued signals from background thread to reach main thread widgets
        _wait_until(
            qapp,
            lambda: win.plan_model.job_for_plan("02").progress_percent == pytest.approx(55.0),
        )

        # Verify BatchConfig captured exact UI selections and v1 safety invariants
        assert len(services.created_schedulers) == 1
        cfg = services.created_schedulers[0].config
        assert cfg.project_prj == prj
        assert cfg.ras_exe == ras_exe
        assert cfg.ras_version == "6.6"
        assert cfg.selected_plans == ["02", "03", "04"]
        assert cfg.max_workers == 2
        assert cfg.num_cores == 3
        assert cfg.output_mode is OutputMode.WORKING_COPY
        assert cfg.dest_folder == dest
        assert cfg.scratch_root == scratch
        assert cfg.queue_order is QueueOrder.TABLE_ORDER
        assert cfg.smart_skip is False
        assert cfg.dedup_geompre is False
        assert cfg.clear_geompre is True
        assert cfg.force_geompre is True
        assert cfg.keep_failed_workers is False
        assert cfg.affinity_mode is AffinityMode.HECRAS_DEFAULT
        assert cfg.max_runtime_seconds == pytest.approx(1800.0)
        assert cfg.max_vol_error_pct_warn == pytest.approx(1.5)
        assert cfg.max_wsel_error_warn == pytest.approx(0.12)
        assert cfg.compute_sha256 is True

        # Verify mid-run UI state
        assert win._is_running is True
        assert not win.run_btn.isEnabled()
        assert win.stop_btn.isEnabled()
        assert win.cancel_btn.isEnabled()
        check_idx = win.plan_model.index(0, PlanTableModel.COL_PLAN)
        assert not (win.plan_model.flags(check_idx) & Qt.ItemFlag.ItemIsUserCheckable)
        assert "2 / 2 active" in win.worker_strip.summary_label.text()
        assert win.worker_strip._cards[1].progress_bar.value() == 55
        assert "Worker 1 started unsteady solver" in win.log_console.text_edit.toPlainText()

        # Release completion and verify post-run UI reconciliation
        allow_finish.set()
        _wait_until(qapp, lambda: not win._is_running)

        assert bool(win.plan_model.flags(check_idx) & Qt.ItemFlag.ItemIsUserCheckable)
        assert win.run_btn.isEnabled()
        assert not win.stop_btn.isEnabled()
        assert not win.cancel_btn.isEnabled()
        assert win.plan_model.job_for_plan("02").state is PlanState.COMPLETED
        assert win.plan_model.job_for_plan("03").state is PlanState.COMPLETED_WITH_WARNINGS
        assert win.plan_model.job_for_plan("04").state is PlanState.FAILED
        assert win.batch_progress_bar.value() == 3
        assert win.batch_progress_bar.format() == "3 / 3 done (1 failed)"
        assert win.export_report_btn.isEnabled()
        assert win.act_export_csv in win.export_report_menu.actions()
        assert win.act_export_md in win.export_report_menu.actions()
        assert win.act_export_csv.isEnabled()
        assert win.act_export_md.isEnabled()
        assert "2 slots ready" in win.worker_strip.summary_label.text()
    finally:
        allow_finish.set()
        win.close()


def test_red_budget_confirmation_blocks_when_declined_and_runs_when_accepted(
    qapp, tmp_path: Path
) -> None:
    prj, ras_exe, scratch = _create_project_files(tmp_path, "BudgetStudy")
    inst = RasInstallation(exe=ras_exe, version="6.6", source="test")
    # Small workstation so 4 workers x 4 cores triggers a red budget via real assess_budget()
    small_hw = _make_hardware(physical_cores=4, total_ram_gb=16.0)
    services = _FakeEngineServices(hardware=small_hw, installations=[inst])
    services.snapshots_by_path[prj] = _make_snapshot(prj)

    win = _TestableMainWindow(services)
    try:
        win.resource_panel.scratch_edit.setText(str(scratch))
        win.load_project_async(prj)
        _wait_until(qapp, lambda: not win._is_loading and win._snapshot is not None)

        win.resource_panel.workers_spin.setValue(4)
        win.resource_panel.cores_spin.setValue(4)
        assert win.resource_panel.budget_level == "red"

        # Declining confirmation aborts launch
        win.red_budget_answer = False
        assert win.start_run() is False
        assert len(win.red_budget_prompts) == 1
        assert len(services.created_schedulers) == 0

        # Accepting confirmation launches batch
        win.red_budget_answer = True
        assert win.start_run() is True
        _wait_until(qapp, lambda: not win._is_running)
        assert len(win.red_budget_prompts) == 2
        assert len(services.created_schedulers) == 1
    finally:
        win.close()


def test_stop_after_current_and_cancel_all_dispatch_and_button_states(
    qapp, tmp_path: Path
) -> None:
    prj, ras_exe, scratch = _create_project_files(tmp_path, "ControlStudy")
    inst = RasInstallation(exe=ras_exe, version="6.6", source="test")
    services = _FakeEngineServices(hardware=_make_hardware(), installations=[inst])
    services.snapshots_by_path[prj] = _make_snapshot(prj)

    def _on_run(sched: _FakeScheduler, emit: Callable[[object], None]) -> None:
        emit(PlanStateEvent(plan_number="02", state=PlanState.RUNNING, worker_id=1))
        sched.cancel_event.wait(timeout=5.0)
        emit(PlanStateEvent(plan_number="02", state=PlanState.CANCELLED, worker_id=1))
        emit(PlanStateEvent(plan_number="03", state=PlanState.CANCELLED))
        emit(PlanStateEvent(plan_number="04", state=PlanState.CANCELLED))
        emit(BatchFinishedEvent(summary={"cancelled": 3}, manifest_path=None))

    services.scheduler_on_run = _on_run

    win = _TestableMainWindow(services)
    try:
        win.resource_panel.scratch_edit.setText(str(scratch))
        win.load_project_async(prj)
        _wait_until(qapp, lambda: not win._is_loading and win._snapshot is not None)

        assert win.start_run() is True
        sched = services.created_schedulers[0]
        assert sched.started_event.wait(timeout=3.0)

        # Graceful stop disables Stop button while leaving Cancel All enabled
        win.stop_after_current()
        win.stop_after_current()  # idempotent guard
        assert sched.stop_calls == 1
        assert not win.stop_btn.isEnabled()
        assert win.cancel_btn.isEnabled()
        assert "Stopping after current" in win.statusBar().currentMessage()

        # Immediate cancel disables both Stop and Cancel and unblocks scheduler
        win.cancel_all()
        win.cancel_all()  # idempotent guard
        assert sched.cancel_calls == 1
        assert not win.cancel_btn.isEnabled()

        _wait_until(qapp, lambda: not win._is_running)
        assert win.plan_model.job_for_plan("02").state is PlanState.CANCELLED
        assert win.batch_progress_bar.value() == 3
    finally:
        win.close()


def test_close_while_running_guard_decline_then_confirm_and_deferred_exit(
    qapp, tmp_path: Path
) -> None:
    prj, ras_exe, scratch = _create_project_files(tmp_path, "CloseStudy")
    inst = RasInstallation(exe=ras_exe, version="6.6", source="test")
    services = _FakeEngineServices(hardware=_make_hardware(), installations=[inst])
    services.snapshots_by_path[prj] = _make_snapshot(prj)

    def _on_run(sched: _FakeScheduler, emit: Callable[[object], None]) -> None:
        emit(PlanStateEvent(plan_number="02", state=PlanState.RUNNING, worker_id=1))
        sched.cancel_event.wait(timeout=5.0)
        emit(PlanStateEvent(plan_number="02", state=PlanState.CANCELLED, worker_id=1))
        emit(BatchFinishedEvent(summary={"cancelled": 1}, manifest_path=None))

    services.scheduler_on_run = _on_run

    win = _TestableMainWindow(services)
    try:
        win.show()
        win.resource_panel.scratch_edit.setText(str(scratch))
        win.load_project_async(prj)
        _wait_until(qapp, lambda: not win._is_loading and win._snapshot is not None)

        assert win.start_run() is True
        sched = services.created_schedulers[0]
        assert sched.started_event.wait(timeout=3.0)

        # Declining close confirmation keeps batch running and cancels nothing
        win.close_confirm_answer = False
        assert win.close() is False
        assert win.close_confirm_calls == 1
        assert sched.cancel_calls == 0
        assert win._is_running is True
        assert win._pending_close is False

        # Confirming close defers exit, triggers cancel_all(), then closes once thread finishes
        win.close_confirm_answer = True
        assert win.close() is False
        assert win.close_confirm_calls == 2
        assert sched.cancel_calls == 1
        assert win._pending_close is True

        _wait_until(qapp, lambda: not win._is_running and not win.isVisible())
        assert win._pending_close is False
    finally:
        if win._is_running and services.created_schedulers:
            services.created_schedulers[0].cancel_event.set()
            _wait_until(qapp, lambda: not win._is_running)
        win.close()


def test_manifest_retry_and_csv_markdown_export(qapp, tmp_path: Path) -> None:
    prj, ras_exe, scratch = _create_project_files(tmp_path, "ManifestStudy")
    inst = RasInstallation(exe=ras_exe, version="6.6", source="test")
    services = _FakeEngineServices(hardware=_make_hardware(), installations=[inst])
    services.snapshots_by_path[prj] = _make_snapshot(prj)
    services.retry_plan_ids = ["01", "04", "99"]

    manifest_path = tmp_path / "prev_run_manifest.json"
    manifest_path.write_text('{"schema_version": 1}', encoding="utf-8")

    win = _TestableMainWindow(services)
    try:
        win.resource_panel.scratch_edit.setText(str(scratch))

        # Before project load, retry and export are blocked
        assert not hasattr(win, "retry_manifest_btn")
        assert not win.act_retry_manifest.isEnabled()
        assert not win.table_page.act_select_from_manifest.isEnabled()
        assert not win.export_report_btn.isEnabled()
        assert win.act_export_csv in win.export_report_menu.actions()
        assert win.act_export_md in win.export_report_menu.actions()
        assert not win.act_export_csv.isEnabled()
        assert not win.act_export_md.isEnabled()
        assert win.load_manifest_for_retry(manifest_path) is False
        assert win.export_manifest_csv(tmp_path / "out.csv") is False

        win.load_project_async(prj)
        _wait_until(qapp, lambda: not win._is_loading and win._snapshot is not None)
        assert win.act_retry_manifest.isEnabled()
        assert win.table_page.act_select_from_manifest.isEnabled()

        # Missing manifest warns cleanly
        assert win.load_manifest_for_retry(tmp_path / "missing.json") is False
        assert "Manifest Not Found" == win.warnings_shown[-1][0]

        # Valid manifest selects matching plans, logs unmatched IDs, and enables exports
        win.resource_panel.dest_edit.setText(str(tmp_path / "custom_old_dest"))
        assert win.load_manifest_for_retry(manifest_path) is True
        assert services.retry_calls == [(manifest_path, prj)]
        assert win.plan_model.selected_plan_numbers() == ["01", "04"]
        assert win.resource_panel.dest_edit.text() != str(tmp_path / "custom_old_dest")
        assert "Unmatched plan IDs: 99" in win.statusBar().currentMessage()
        assert win.export_report_btn.isEnabled()
        assert win.act_export_csv.isEnabled()
        assert win.act_export_md.isEnabled()

        # Successful CSV and Markdown exports
        csv_out = tmp_path / "summary.csv"
        md_out = tmp_path / "summary.md"
        assert win.export_manifest_csv(csv_out) is True
        assert win.export_manifest_markdown(md_out) is True
        assert csv_out.is_file()
        assert md_out.is_file()
        assert services.csv_exports == [(manifest_path, csv_out)]
        assert services.md_exports == [(manifest_path, md_out)]

        # Export failure surfaces warning without crashing
        services.export_error = OSError("Disk full")
        assert win.export_manifest_csv(tmp_path / "fail.csv") is False
        assert win.warnings_shown[-1][0] == "Export Failed"
        assert "Disk full" in win.warnings_shown[-1][1]
    finally:
        win.close()


def test_queue_order_combo_strenum_roundtrip(qapp, tmp_path: Path) -> None:
    _, ras_exe, _ = _create_project_files(tmp_path, "QueueOrderStudy")
    inst = RasInstallation(exe=ras_exe, version="6.6", source="test")
    services = _FakeEngineServices(hardware=_make_hardware(), installations=[inst])
    win = _TestableMainWindow(services)
    try:
        lf_idx = win.queue_order_combo.findData(QueueOrder.LONGEST_FIRST)
        assert lf_idx >= 0
        win.queue_order_combo.setCurrentIndex(lf_idx)
        assert win._selected_queue_order() is QueueOrder.LONGEST_FIRST
    finally:
        win.close()


def test_failed_async_load_marks_path_dirty_and_blocks_stale_project_run(
    qapp, tmp_path: Path
) -> None:
    prj_ok, ras_exe, scratch = _create_project_files(tmp_path, "GoodStudy")
    prj_bad, _, _ = _create_project_files(tmp_path, "BrokenStudy")
    inst = RasInstallation(exe=ras_exe, version="6.6", source="test")
    services = _FakeEngineServices(hardware=_make_hardware(), installations=[inst])
    services.snapshots_by_path[prj_ok] = _make_snapshot(prj_ok)
    services.load_errors_by_path[prj_bad] = ValueError("Invalid project file")

    win = _TestableMainWindow(services)
    try:
        win.resource_panel.scratch_edit.setText(str(scratch))
        win.load_project_async(prj_ok)
        _wait_until(qapp, lambda: not win._is_loading and win._loaded_prj_path == prj_ok)
        assert win.run_btn.isEnabled()

        win.load_project_async(prj_bad)
        _wait_until(
            qapp,
            lambda: not win._is_loading and "Invalid project file" in win.warnings_label.text(),
        )
        # project_edit shows BrokenStudy.prj, so Run must NOT stay enabled for GoodStudy.prj
        assert win.project_edit.text() == str(prj_bad)
        assert win._project_path_dirty is True
        assert not win.run_btn.isEnabled()
    finally:
        win.close()


def test_loading_new_project_clears_prior_manifest_path(qapp, tmp_path: Path) -> None:
    prj_a, ras_exe, scratch = _create_project_files(tmp_path, "ProjA")
    prj_b, _, _ = _create_project_files(tmp_path, "ProjB")
    inst = RasInstallation(exe=ras_exe, version="6.6", source="test")
    services = _FakeEngineServices(hardware=_make_hardware(), installations=[inst])
    services.snapshots_by_path[prj_a] = _make_snapshot(prj_a)
    services.snapshots_by_path[prj_b] = _make_snapshot(prj_b)
    services.retry_plan_ids = ["02"]

    manifest_a = tmp_path / "proj_a_manifest.json"
    manifest_a.write_text('{"schema_version": 1}', encoding="utf-8")

    win = _TestableMainWindow(services)
    try:
        win.resource_panel.scratch_edit.setText(str(scratch))
        win.load_project_async(prj_a)
        _wait_until(qapp, lambda: not win._is_loading and win._loaded_prj_path == prj_a)
        assert win.load_manifest_for_retry(manifest_a) is True
        assert win.export_report_btn.isEnabled()
        assert win.act_export_csv.isEnabled()
        assert win.act_export_md.isEnabled()

        win.load_project_async(prj_b)
        _wait_until(qapp, lambda: not win._is_loading and win._loaded_prj_path == prj_b)
        assert not win.export_report_btn.isEnabled()
        assert not win.act_export_csv.isEnabled()
        assert not win.act_export_md.isEnabled()
    finally:
        win.close()


def test_scheduler_crash_reconciles_non_terminal_plan_rows(qapp, tmp_path: Path) -> None:
    prj, ras_exe, scratch = _create_project_files(tmp_path, "CrashStudy")
    inst = RasInstallation(exe=ras_exe, version="6.6", source="test")
    services = _FakeEngineServices(hardware=_make_hardware(), installations=[inst])
    services.snapshots_by_path[prj] = _make_snapshot(prj)

    def _crashing_run(_sched: _FakeScheduler, emit: Callable[[object], None]) -> None:
        emit(PlanStateEvent(plan_number="02", state=PlanState.RUNNING, worker_id=1))
        raise RuntimeError("Unexpected scheduler crash")

    services.scheduler_on_run = _crashing_run

    win = _TestableMainWindow(services)
    try:
        win.resource_panel.scratch_edit.setText(str(scratch))
        win.load_project_async(prj)
        _wait_until(qapp, lambda: not win._is_loading and win._snapshot is not None)

        assert win.start_run() is True
        _wait_until(qapp, lambda: not win._is_running)

        assert win.plan_model.job_for_plan("02").state is PlanState.FAILED
        assert win.plan_model.job_for_plan("03").state is PlanState.FAILED
        assert win.plan_model.job_for_plan("04").state is PlanState.FAILED
        assert "Unexpected scheduler crash" in win.log_console.text_edit.toPlainText()
    finally:
        win.close()
