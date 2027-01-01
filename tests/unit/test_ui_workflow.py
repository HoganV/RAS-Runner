"""Offscreen behavioral regression tests for the staged MainWindow workflow."""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from PySide6.QtCore import QModelIndex, Qt, QThreadPool, QTimer
from PySide6.QtGui import QDesktopServices
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QInputDialog, QLabel, QMessageBox, QPushButton

from ras_parallel_runner.engine.hdf_qa import _Runtime
from ras_parallel_runner.engine.qa_details import QaDetails
from ras_parallel_runner.engine.ras_discovery import RasInstallation
from ras_parallel_runner.models import (
    AffinityMode,
    BatchFinishedEvent,
    CopybackBlockedEvent,
    LogEvent,
    OutputMode,
    PlanFinishedEvent,
    PlanProgressEvent,
    PlanQaMetrics,
    PlanState,
    PlanStateEvent,
    WorkerStatusEvent,
)
from ras_parallel_runner.ui.plan_table_model import PLAN_NUMBER_ROLE, PlanTableModel
from ras_parallel_runner.ui.qa_dialog import PlanQaDialog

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


def _setup_window(
    qapp,
    tmp_path: Path,
    study_name: str,
) -> tuple[_TestableMainWindow, _FakeEngineServices, Path, Path]:
    """Create and show an isolated offscreen MainWindow with fake services and temp paths."""
    prj, ras_exe, scratch = _create_project_files(tmp_path, study_name)
    inst = RasInstallation(exe=ras_exe, version="6.6", source="test")
    services = _FakeEngineServices(hardware=_make_hardware(), installations=[inst])
    services.snapshots_by_path[prj] = _make_snapshot(prj)

    win = _TestableMainWindow(services)
    win.resource_panel.scratch_edit.setText(str(scratch))
    win.show()
    qapp.processEvents()
    return win, services, prj, scratch


def _load_project(qapp, win: _TestableMainWindow, prj: Path) -> None:
    win.load_project_async(prj)
    _wait_until(qapp, lambda: not win._is_loading and win._snapshot is not None)
    qapp.processEvents()


def _select_only_plans(win: _TestableMainWindow, plan_numbers: set[str]) -> None:
    win.select_none_btn.click()
    for row in range(win.plan_model.rowCount()):
        job = win.plan_model.job_at(row)
        if job is not None and job.plan_number in plan_numbers:
            win.plan_model.toggle_row(row)
    assert set(win.plan_model.selected_plan_numbers()) == plan_numbers


def _visible_plan_numbers(win: _TestableMainWindow) -> set[str]:
    model = win.plan_table.model()
    assert model is not None
    visible: set[str] = set()
    for row in range(model.rowCount()):
        plan_num = model.data(model.index(row, PlanTableModel.COL_PLAN), PLAN_NUMBER_ROLE)
        if plan_num is not None:
            visible.add(str(plan_num))
    return visible


def _find_step_button(win: _TestableMainWindow, step_id: str) -> QPushButton | None:
    for btn in win.shell.findChildren(QPushButton):
        if getattr(btn, "step_id", None) == step_id:
            return btn
    return None


def _attempt_run_shortcut(qapp, win: _TestableMainWindow) -> None:
    QTest.keyClick(win, Qt.Key.Key_R, Qt.KeyboardModifier.ControlModifier)
    qapp.processEvents()
    win.act_run.trigger()
    qapp.processEvents()


def test_failed_reload_blocks_old_snapshot_until_success(qapp, tmp_path: Path) -> None:
    win, services, prj, _ = _setup_window(qapp, tmp_path, "ChangedProject")
    try:
        _load_project(qapp, win, prj)
        win.setup_btn.click()
        services.load_errors_by_path[prj] = ValueError("Changed while open")
        win.act_reload.trigger()
        _wait_until(qapp, lambda: not win._is_loading)
        assert win._stage == "plans"
        assert "Changed while open" in win.warnings_label.text()
        win.project_edit.textEdited.emit(str(prj))
        assert not win.setup_btn.isEnabled()
        assert not win.run_btn.isEnabled()
        assert not win.act_retry_manifest.isEnabled()
        _attempt_run_shortcut(qapp, win)
        assert not services.created_schedulers

        services.load_errors_by_path.clear()
        win.plans_reload_btn.click()
        _wait_until(qapp, lambda: not win._is_loading)
        assert win.setup_btn.isEnabled()
        assert win.act_retry_manifest.isEnabled()
    finally:
        win.close()


def test_copyback_requires_per_launch_confirmation_and_resets(qapp, tmp_path, monkeypatch):
    win, services, prj, _ = _setup_window(qapp, tmp_path, "OptIn")
    try:
        _load_project(qapp, win, prj)
        win._run_only("01")
        assert win._stage == "setup"
        panel = win.resource_panel
        assert not panel.smart_skip_check.isChecked()
        panel.output_mode_combo.setCurrentIndex(panel.output_mode_combo.findData(OutputMode.IN_PLACE))
        assert panel.dest_folder() == prj.parent
        assert not panel.dest_edit.isVisible()
        assert "replace" in panel.dest_safe_note.text()
        assert win.run_btn.isEnabled()
        monkeypatch.setattr(win, "_confirm_copyback", lambda cfg: False)
        assert not win.start_run()
        assert not services.created_schedulers
        panel.advanced_settings.affinity_mode = AffinityMode.DISJOINT_PINNED
        monkeypatch.setattr(win, "_confirm_copyback", lambda cfg: True)
        assert win.start_run()
        _wait_until(qapp, lambda: not win._is_running)
        cfg = services.created_schedulers[0].config
        assert cfg.in_place_confirmed and cfg.output_mode is OutputMode.IN_PLACE
        assert cfg.selected_plans == ["01"] and cfg.dest_folder == prj.parent
        assert cfg.affinity_mode is AffinityMode.DISJOINT_PINNED
        assert panel.output_mode is OutputMode.WORKING_COPY
        assert panel.dest_folder().parent == prj.parent.parent
    finally:
        win.close()


@pytest.mark.parametrize("action", ["Retry", "Use Working Copy", "Cancel"])
def test_copyback_conflict_choices_after_preflight(qapp, tmp_path, monkeypatch, action):
    win, services, prj, _ = _setup_window(qapp, tmp_path, "InUse")
    prompts = []
    confirmations = []

    def run(scheduler, emit):
        if len(services.created_schedulers) == 1:
            emit(CopybackBlockedEvent("InUse.p01.hdf — RasMapper.exe (PID 123)"))
            emit(BatchFinishedEvent(None, {"failed": 1}))
        else:
            emit(BatchFinishedEvent(None, {"completed": 1}))

    def choose(box):
        prompts.append((win._is_running, box.informativeText()))
        button = next(btn for btn in box.buttons() if btn.text().replace("&", "") == action)
        button.click()

    services.scheduler_on_run = run
    monkeypatch.setattr(QMessageBox, "exec", choose)
    monkeypatch.setattr(win, "_confirm_copyback", lambda cfg: confirmations.append(cfg) or True)
    try:
        _load_project(qapp, win, prj)
        win._run_only("01")
        win.resource_panel.output_mode_combo.setCurrentIndex(1)
        assert win.start_run()
        _wait_until(qapp, lambda: not win._is_running)
        (running, text), = prompts
        assert not running and "InUse.p01.hdf" in text and "RasMapper.exe" in text
        if action == "Cancel":
            assert len(services.created_schedulers) == 1 and win._stage == "setup"
            return
        assert len(services.created_schedulers) == 2
        cfg = services.created_schedulers[-1].config
        assert cfg.selected_plans == ["01"]
        if action == "Retry":
            assert cfg.in_place_confirmed and cfg.dest_folder == prj.parent
            assert len(confirmations) == 2
        else:
            assert not cfg.in_place_confirmed and cfg.output_mode is OutputMode.WORKING_COPY
            assert cfg.dest_folder != prj.parent and cfg.dest_folder.parent == prj.parent.parent
            assert len(confirmations) == 1
    finally:
        win.close()


def test_manual_fifo_order_survives_filtering_and_reaches_scheduler(qapp, tmp_path):
    win, services, prj, _ = _setup_window(qapp, tmp_path, "ManualQueue")
    try:
        _load_project(qapp, win, prj)
        win.plan_table.sortByColumn(PlanTableModel.COL_PLAN, Qt.SortOrder.DescendingOrder)
        win.plan_filter_edit.setText("yr")
        proxy = win.plan_proxy
        assert win.plan_table.dragEnabled()
        assert win.plan_table.acceptDrops()
        assert _visible_plan_numbers(win) == {"01", "02", "03"}
        payload = proxy.mimeData([proxy.index(1, 1)])
        assert proxy.dropMimeData(payload, Qt.DropAction.CopyAction, 0, 0, QModelIndex())
        win._clear_plan_filters()
        assert [proxy.index(i, 0).data(PLAN_NUMBER_ROLE) for i in range(4)] == [
            "04", "02", "03", "01"
        ]
        win.setup_btn.click()
        assert win.start_run()
        _wait_until(qapp, lambda: not win._is_running)
        assert services.created_schedulers[0].config.selected_plans == ["04", "02", "03"]
        assert not win.plan_table.dragEnabled()
    finally:
        win.close()


def test_monitor_live_controls_and_remote_guards(qapp, tmp_path, monkeypatch):
    win, services, prj, _ = _setup_window(qapp, tmp_path, "Dispatch")
    release = threading.Event()
    calls = []
    services.scheduler_on_run = lambda *_: release.wait(5)
    try:
        _load_project(qapp, win, prj)
        win.setup_btn.click()
        panel = win.resource_panel
        panel.workers_spin.setValue(2)
        panel.remote_edit.setText(str(tmp_path / "missing.json"))
        assert not win.run_btn.isEnabled()
        profile = tmp_path / "worker.json"
        profile.write_text("{}")
        panel.remote_edit.setText(str(profile))
        panel.output_mode_combo.setCurrentIndex(1)
        assert not win.run_btn.isEnabled()
        panel.output_mode_combo.setCurrentIndex(0)
        assert not panel.dedup_check.isEnabled()
        assert win.start_run()
        scheduler = services.created_schedulers[0]
        assert scheduler.config.remote_profile == profile
        assert not scheduler.config.dedup_geompre
        scheduler.move_to_top = lambda n: calls.append(("move", n)) or True
        scheduler.cancel_plan = lambda n: calls.append(("cancel", n)) or True
        scheduler.lower_worker_limit = lambda n: calls.append(("limit", n)) or True
        win._queue_action("03", move=True)
        win._queue_action("04")
        monkeypatch.setattr(QInputDialog, "getInt", lambda *_: (1, True))
        win.lower_workers_btn.click()
        assert not win.lower_workers_btn.isEnabled()
        assert calls == [("move", "03"), ("cancel", "04"), ("limit", 1)]
    finally:
        release.set()
        _wait_until(qapp, lambda: not win._is_running)
        win.close()


def test_selected_filter_empty_notice_follows_selection(qapp, tmp_path: Path) -> None:
    win, _, prj, _ = _setup_window(qapp, tmp_path, "SelectedFilter")
    try:
        _load_project(qapp, win, prj)
        win.status_filter_combo.setCurrentIndex(win.status_filter_combo.findData("selected"))
        win.select_none_btn.click()
        qapp.processEvents()
        assert win.plan_proxy.rowCount() == 0
        assert win.empty_filter_bar.isVisible()
        win.select_all_btn.click()
        qapp.processEvents()
        assert win.plan_proxy.rowCount() == 4
        assert not win.empty_filter_bar.isVisible()
    finally:
        win.close()


def test_completed_manifest_loads_for_export_without_changing_setup(qapp, tmp_path: Path) -> None:
    win, services, prj, _ = _setup_window(qapp, tmp_path, "ExportStudy")
    manifest = tmp_path / "run_manifest.json"
    manifest.write_text('{"plans": [{"plan_number":"01","state":"completed"}]}')
    try:
        _load_project(qapp, win, prj)
        selected = win.plan_model.selected_plan_numbers()
        destination = win.resource_panel.dest_edit.text()
        assert win.load_manifest_for_retry(manifest)
        assert win.plan_model.selected_plan_numbers() == selected
        assert win.resource_panel.dest_edit.text() == destination
        assert win.resource_panel.smart_skip_check.isChecked()
        assert win.act_export_csv.isEnabled() and win.act_export_md.isEnabled()
        assert win.export_manifest_csv(tmp_path / "summary.csv")
        assert win.export_manifest_markdown(tmp_path / "report.md")
        assert services.csv_exports == [(manifest, tmp_path / "summary.csv")]
        assert services.md_exports == [(manifest, tmp_path / "report.md")]
    finally:
        win.close()


def test_results_keep_run_thresholds_after_settings_change(qapp, tmp_path: Path) -> None:
    win, services, prj, _ = _setup_window(qapp, tmp_path, "Limits")

    def run(_scheduler, emit):
        qa = PlanQaMetrics(completion_verified=True, volume_error_pct=1.2, max_wsel_error=-0.25)
        emit(PlanFinishedEvent("02", PlanState.COMPLETED_WITH_WARNINGS, qa))
        emit(BatchFinishedEvent(None, {"completed_with_warnings": 1}))

    services.scheduler_on_run = run
    try:
        _load_project(qapp, win, prj)
        _select_only_plans(win, {"02"})
        win.setup_btn.click()
        win.run_btn.click()
        _wait_until(qapp, lambda: win._stage == "results")
        settings = win.resource_panel.advanced_settings
        settings.max_vol_error_pct_warn = 2.0
        settings.max_wsel_error_warn = 0.5
        win.resource_panel.thresholds_changed.emit(2.0, 0.5)
        text = win.plan_proxy.index(0, PlanTableModel.COL_QA).data()
        assert "Vol 1.200000%" in text and "WSEL -0.250000 ft" in text
        dialog = win.open_qa_dialog(win.plan_model.job_for_plan("02"))
        labels = [label.text() for label in dialog.findChildren(QLabel)]
        assert "Limit ≤ 1.00%" in labels
        assert "Limit ≤ 0.1 ft" in labels
        dialog.close()
    finally:
        win.close()


def test_qa_plan_switch_uses_visible_table_order_and_updates_summary(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    win, _, prj, _ = _setup_window(qapp, tmp_path, "QaSummary")
    opened_folders = []
    monkeypatch.setattr(QDesktopServices, "openUrl", opened_folders.append)
    try:
        _load_project(qapp, win, prj)
        model = win.plan_model
        output, failed = tmp_path / "output", tmp_path / "failed"
        output.mkdir()
        failed.mkdir()
        diagnostic_hdf = failed / "QaSummary.p03.hdf"
        diagnostic_hdf.touch()
        model.set_thresholds(is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.1)
        model.prepare_for_run(["02"])
        model.apply_finished_event(PlanFinishedEvent(
            "02", PlanState.COMPLETED, PlanQaMetrics(
                completion_verified=True, volume_error_pct=0.25,
                output_hdf=output / "QaSummary.p02.hdf", compute_messages_tail=["Design log"],
            ),
        ))
        model.set_thresholds(is_metric=False, max_vol_warn=2.0, max_wsel_warn=0.5)
        model.prepare_for_run(["03"])
        model.apply_finished_event(PlanFinishedEvent(
            "03", PlanState.FAILED, PlanQaMetrics(
                volume_error_pct=3.5, retained_worker_dir=failed,
                output_hdf=diagnostic_hdf, compute_messages_tail=["Extreme log"],
            ),
        ))
        win.plan_table.sortByColumn(PlanTableModel.COL_PLAN, Qt.SortOrder.DescendingOrder)
        win.plan_filter_edit.setText("yr")
        job = model.job_for_plan("02")
        assert job is not None
        dialog = win.open_qa_dialog(job)
        combo = dialog.plan_combo
        assert combo.count() == 3
        assert all(tag in combo.itemText(i) for i, tag in enumerate(("p03", "p02", "p01")))
        assert combo.currentIndex() == 1
        assert "p02" in dialog.windowTitle()
        assert dialog.messages_edit.toPlainText() == "Design log"
        labels = {label.text() for label in dialog.findChildren(QLabel)}
        assert {"Completed cleanly", "0.250000%", "Limit ≤ 1.00%", "Limit ≤ 0.1 ft"} <= labels

        dialog.tabs.setCurrentIndex(1)
        dialog.resize(900, 700)
        combo.setCurrentIndex(0)
        qapp.processEvents()
        assert dialog.isVisible()
        assert combo.isVisible()
        assert dialog.size().toTuple() == (900, 700)
        assert dialog.tabs.tabText(dialog.tabs.currentIndex()) == "Full Details"
        assert "p03" in dialog.windowTitle()
        dialog.tabs.setCurrentIndex(0)
        assert dialog.messages_edit.toPlainText() == "Extreme log"
        labels = {label.text() for label in dialog.findChildren(QLabel) if label.isVisible()}
        assert {
            "Failed", "3.500000%", "Limit ≤ 2.00%", "Limit ≤ 0.5 ft",
            f"Diagnostic HDF: {diagnostic_hdf.name}",
        } <= labels
        folder_button = next(
            button for button in dialog.findChildren(QPushButton)
            if button.isVisible() and button.text() == "Open Folder"
        )
        folder_button.click()
        assert [Path(url.toLocalFile()) for url in opened_folders] == [failed]
        dialog.close()
    finally:
        win.close()


def test_qa_plan_switch_discards_late_and_previously_loaded_details(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    win, _, prj, _ = _setup_window(qapp, tmp_path, "QaDetails")
    started = threading.Event()
    release = threading.Event()
    loads = []

    def load_details(hdf_path, *, plan_number, **_kwargs):
        loads.append(plan_number)
        if plan_number == "01":
            started.set()
            assert release.wait(5)
        # Simulate a read that returns a result even after cancellation is requested.
        return QaDetails(
            f"Full log for p{plan_number}", hdf_path,
            (("Error Percent", plan_number),), (), _Runtime(), (),
        )

    monkeypatch.setattr("ras_parallel_runner.ui.qa_dialog.load_qa_details", load_details)
    try:
        _load_project(qapp, win, prj)
        for number in ("01", "02"):
            hdf = tmp_path / f"QaDetails.p{number}.hdf"
            hdf.touch()
            win.plan_model.apply_finished_event(PlanFinishedEvent(
                number, PlanState.COMPLETED, PlanQaMetrics(output_hdf=hdf),
            ))
        job = win.plan_model.job_for_plan("01")
        assert job is not None
        dialog = win.open_qa_dialog(job)
        combo = dialog.plan_combo
        first = combo.currentIndex()
        second = next(i for i in range(combo.count()) if "p02" in combo.itemText(i))
        dialog.tabs.setCurrentIndex(1)
        assert not loads
        dialog.load_details_btn.click()
        _wait_until(qapp, started.is_set)
        combo.setCurrentIndex(second)
        assert dialog.load_details_btn.isEnabled()
        assert not dialog.cancel_details_btn.isEnabled()
        ready_text = dialog.details_status.text()
        release.set()
        assert QThreadPool.globalInstance().waitForDone(5000)
        qapp.processEvents()
        assert dialog.details_status.text() == ready_text
        assert dialog.full_messages_edit.toPlainText() == ""
        assert loads == ["01"]

        dialog.load_details_btn.click()
        _wait_until(qapp, lambda: dialog.full_messages_edit.toPlainText() == "Full log for p02")
        assert "QaDetails.p02.hdf" in dialog.log_source.text()
        assert dialog.volume_table.item(0, 1).text() == "02"
        combo.setCurrentIndex(first)
        assert dialog.full_messages_edit.toPlainText() == ""
        assert "QaDetails.p02.hdf" not in dialog.log_source.text()
        assert dialog.volume_table.item(0, 1).text() == "Not loaded"
        assert not dialog.copy_full_log_btn.isEnabled()
        assert dialog.load_details_btn.text() == "Load Details"
        assert loads == ["01", "02"]
        dialog.close()
    finally:
        release.set()
        win.close()


def test_qa_dialog_rebinds_current_result_and_discards_obsolete_read(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    win, _, prj, _ = _setup_window(qapp, tmp_path, "LiveQa")
    source_hdf = tmp_path / "source.p02.hdf"
    output_hdf = tmp_path / "results" / "LiveQa.p02.hdf"
    started, release = threading.Event(), threading.Event()
    cancelled = []

    def load_details(hdf_path, *, cancel, **_kwargs):
        if hdf_path == source_hdf:
            started.set()
            assert release.wait(5)
            cancelled.append(cancel.is_set())
        return QaDetails(
            f"Log from {hdf_path.name}", hdf_path, (), (), _Runtime(), (),
        )

    monkeypatch.setattr("ras_parallel_runner.ui.qa_dialog.load_qa_details", load_details)
    try:
        _load_project(qapp, win, prj)
        model = win.plan_model
        job = model.job_for_plan("02")
        assert job is not None
        job.descriptor.hdf_file = source_hdf
        model.prepare_for_run(["02"])
        queued = PlanStateEvent("02", PlanState.QUEUED, message="Waiting for worker")
        model.apply_state_event(queued)
        dialog = win.open_qa_dialog(job)
        assert "Queued" in [label.text() for label in dialog.findChildren(QLabel)]
        dialog.tabs.setCurrentIndex(1)
        dialog._detail_views.setCurrentIndex(1)
        dialog.load_details_btn.click()
        _wait_until(qapp, started.is_set)

        event = PlanFinishedEvent(
            "02", PlanState.COMPLETED,
            PlanQaMetrics(
                completion_verified=True, output_hdf=output_hdf, compute_messages_tail=["Final QA"],
            ),
        )
        win._on_scheduler_event(win._run_generation - 1, event)
        assert dialog._hdf_path == source_hdf
        win._on_scheduler_event(win._run_generation, event)
        assert dialog._hdf_path == output_hdf
        assert dialog.messages_edit.toPlainText() == "Final QA"
        assert "Verified 'Complete Process'" in dialog.summary_label.text()
        assert "Completed cleanly" in [label.text() for label in dialog.findChildren(QLabel)]
        assert dialog.tabs.currentIndex() == dialog._detail_views.currentIndex() == 1

        dialog.load_details_btn.click()
        _wait_until(
            qapp, lambda: dialog.full_messages_edit.toPlainText() == "Log from LiveQa.p02.hdf",
        )
        release.set()
        assert QThreadPool.globalInstance().waitForDone(5000)
        qapp.processEvents()
        assert cancelled == [True]
        assert dialog.full_messages_edit.toPlainText() == "Log from LiveQa.p02.hdf"

        destroyed = threading.Event()
        dialog.destroyed.connect(destroyed.set)
        dialog.close()
        assert win._qa_dialog is None
        _wait_until(qapp, destroyed.is_set)
        assert not win.findChildren(PlanQaDialog)
    finally:
        release.set()
        if win._qa_dialog is not None:
            win._qa_dialog.close()
        win.close()


def test_results_count_skipped_warnings_as_subset_of_skipped(qapp, tmp_path: Path) -> None:
    win, services, prj, _ = _setup_window(qapp, tmp_path, "SkipWarnings")

    def run(_scheduler, emit):
        emit(PlanStateEvent("01", PlanState.SKIPPED))
        emit(PlanFinishedEvent("01", PlanState.SKIPPED, PlanQaMetrics(has_warnings=True)))
        emit(PlanFinishedEvent("02", PlanState.COMPLETED_WITH_WARNINGS, PlanQaMetrics()))
        emit(BatchFinishedEvent(None, {"skipped": 1, "completed_with_warnings": 1}))

    services.scheduler_on_run = run
    try:
        _load_project(qapp, win, prj)
        _select_only_plans(win, {"01", "02"})
        win.setup_btn.click()
        win.run_btn.click()
        _wait_until(qapp, lambda: win._stage == "results")
        assert win.batch_progress_bar.format() == "2 / 2 done"
        assert win.table_page.pill_skipped.text() == "1 skipped (1 with warnings)"
        assert win.table_page.pill_warnings.text() == "1 with warnings"
        assert win.table_page.results_headline.text() == "2 plans need QA review"
    finally:
        win.close()


def test_workflow_stage_visibility_and_plan_selection_gate(qapp, tmp_path: Path) -> None:
    win, _services, prj, _scratch = _setup_window(qapp, tmp_path, "StageGateStudy")
    try:
        # Welcome: only start view is shown; project switcher, footer, and later steps stay hidden
        assert win._stage == "welcome"
        assert win.welcome_page.isVisible()
        assert win.shell.body.currentWidget() is win.welcome_page
        assert not win.shell.project_btn.isVisible()
        assert not win.shell.footer.isVisible()
        assert not win.plan_table.isVisible()
        assert not win.resource_panel.isVisible()
        assert not win.run_btn.isVisible()
        assert not win.worker_strip.isVisible()

        # Plans: loading a project reveals only plan selection controls and setup continuation
        _load_project(qapp, win, prj)
        assert win._stage == "plans"
        assert not win.welcome_page.isVisible()
        assert win.shell.project_btn.isVisible()
        assert win.shell.footer.isVisible()
        assert win.plan_table.isVisible()
        assert win.select_all_btn.isVisible()
        assert win.select_none_btn.isVisible()
        assert win.setup_btn.isVisible()
        assert win.setup_btn.accessibleName() == "Continue to run setup"
        assert not win.resource_panel.isVisible()
        assert not win.run_btn.isVisible()
        assert not win.worker_strip.isVisible()

        # Cannot progress to setup with zero plans selected
        win.select_none_btn.click()
        qapp.processEvents()
        assert win.plan_model.selected_plan_numbers() == []
        assert not win.setup_btn.isEnabled()

        win.setup_btn.click()
        win.shell.step_requested.emit("setup")
        qapp.processEvents()
        assert win._stage == "plans"

        # Selecting plans enables progression to setup
        win.select_all_btn.click()
        qapp.processEvents()
        assert len(win.plan_model.selected_plan_numbers()) == 4
        assert win.setup_btn.isEnabled()

        win.setup_btn.click()
        qapp.processEvents()
        assert win._stage == "setup"
        assert win.resource_panel.isVisible()
        assert win.back_btn.isVisible()
        assert win.run_btn.isVisible()
        assert not win.plan_table.isVisible()
        assert not win.setup_btn.isVisible()
        assert not win.worker_strip.isVisible()
        assert not win.welcome_page.isVisible()
    finally:
        win.close()


def test_setup_back_retains_plan_selection_and_resource_choices(qapp, tmp_path: Path) -> None:
    win, _services, prj, scratch = _setup_window(qapp, tmp_path, "RetainChoicesStudy")
    try:
        _load_project(qapp, win, prj)
        _select_only_plans(win, {"01", "03"})

        win.setup_btn.click()
        qapp.processEvents()
        assert win._stage == "setup"

        custom_dest = tmp_path / "RetainChoices_custom_out"
        win.resource_panel.workers_spin.setValue(2)
        win.resource_panel.cores_spin.setValue(3)
        win.resource_panel.dest_edit.setText(str(custom_dest))
        win.resource_panel.scratch_edit.setText(str(scratch))
        win.resource_panel.smart_skip_check.setChecked(False)

        # Returning via Back preserves chosen plans and hides Run button
        win.back_btn.click()
        qapp.processEvents()
        assert win._stage == "plans"
        assert win.plan_model.selected_plan_numbers() == ["01", "03"]
        assert not win.run_btn.isVisible()

        # Re-entering setup preserves all resource choices
        win.setup_btn.click()
        qapp.processEvents()
        assert win._stage == "setup"
        assert win.resource_panel.max_workers == 2
        assert win.resource_panel.num_cores == 3
        assert win.resource_panel.dest_folder() == custom_dest
        assert win.resource_panel.scratch_root() == scratch
        assert win.resource_panel.smart_skip_check.isChecked() is False

        # Stepper navigation back to plans also retains choices
        win.shell.step_requested.emit("plans")
        qapp.processEvents()
        assert win._stage == "plans"
        assert win.plan_model.selected_plan_numbers() == ["01", "03"]
    finally:
        win.close()


def test_live_monitor_locks_to_selected_subset_ignoring_plans_filters(
    qapp, tmp_path: Path
) -> None:
    win, services, prj, _scratch = _setup_window(qapp, tmp_path, "MonitorSubsetStudy")
    mid_run_reached = threading.Event()
    allow_finish = threading.Event()

    def _on_run(_sched: _FakeScheduler, emit: Callable[[object], None]) -> None:
        emit(WorkerStatusEvent(worker_id=1, plan_number="02", status_text="Running"))
        emit(PlanStateEvent(plan_number="02", state=PlanState.RUNNING, worker_id=1))
        emit(
            PlanProgressEvent(
                plan_number="02",
                worker_id=1,
                stage="Unsteady",
                percent=45.0,
                sim_time="01JAN2024 1200",
                eta_seconds=60.0,
            )
        )
        emit(PlanStateEvent(plan_number="04", state=PlanState.QUEUED))
        mid_run_reached.set()
        allow_finish.wait(timeout=5.0)
        emit(
            PlanFinishedEvent(
                plan_number="02",
                state=PlanState.COMPLETED,
                metrics=PlanQaMetrics(completion_verified=True, wall_seconds=30.0),
            )
        )
        emit(
            PlanFinishedEvent(
                plan_number="04",
                state=PlanState.COMPLETED,
                metrics=PlanQaMetrics(completion_verified=True, wall_seconds=12.0),
            )
        )
        emit(BatchFinishedEvent(summary={"completed": 2}, manifest_path=None))

    services.scheduler_on_run = _on_run

    try:
        _load_project(qapp, win, prj)
        _select_only_plans(win, {"02", "04"})

        # Sort descending by Plan number, then hide one selected plan ("04") via plans-stage filters
        win.plan_table.sortByColumn(PlanTableModel.COL_PLAN, Qt.SortOrder.DescendingOrder)
        assert win.plan_filter_edit.isVisible()
        assert win.status_filter_combo.isVisible()
        win.plan_filter_edit.setText("100-yr")
        stale_idx = win.status_filter_combo.findData("stale_missing")
        assert stale_idx >= 0
        win.status_filter_combo.setCurrentIndex(stale_idx)
        qapp.processEvents()
        assert _visible_plan_numbers(win) == {"02"}
        assert win.plan_model.selected_plan_numbers() == ["02", "04"]

        win.setup_btn.click()
        qapp.processEvents()
        win.resource_panel.dest_edit.setText(str(tmp_path / "MonitorSubset_out"))

        win.run_btn.click()
        _wait_until(qapp, mid_run_reached.is_set)
        _wait_until(
            qapp,
            lambda: (
                win._stage == "monitor"
                and win.plan_model.job_for_plan("02").progress_percent == pytest.approx(45.0)
            ),
        )
        qapp.processEvents()

        # Scheduler receives all selected plans across filters in the table's descending sort order
        assert len(services.created_schedulers) == 1
        assert services.created_schedulers[0].config.selected_plans == ["04", "02"]

        # Monitor shows only live execution controls (no search filters) and locks shell + selection
        assert win._stage == "monitor"
        assert win.worker_strip.isVisible()
        assert win.plan_table.isVisible()
        assert win.log_btn.isVisible()
        assert win.cancel_btn.isVisible()
        assert win.cancel_btn.isEnabled()
        assert not win.plan_filter_edit.isVisible()
        assert not win.status_filter_combo.isVisible()
        assert not win.run_btn.isVisible()
        assert not win.resource_panel.isVisible()
        assert not win.setup_btn.isVisible()
        assert not win.back_btn.isVisible()
        assert not win.shell.project_btn.isEnabled()
        assert not win.shell.engine_btn.isEnabled()

        win.shell.step_requested.emit("plans")
        qapp.processEvents()
        assert win._stage == "monitor"

        check_idx = win.plan_model.index(0, PlanTableModel.COL_PLAN)
        assert not (win.plan_model.flags(check_idx) & Qt.ItemFlag.ItemIsUserCheckable)

        # Both and only the chosen plans appear in monitor, unaffected by leftover plans filters
        assert _visible_plan_numbers(win) == {"02", "04"}

        allow_finish.set()
        _wait_until(qapp, lambda: not win._is_running)
    finally:
        allow_finish.set()
        if win._is_running:
            _wait_until(qapp, lambda: not win._is_running)
        win.close()


def test_monitor_worker_card_filters_table_and_log_until_results(qapp, tmp_path: Path) -> None:
    win, services, prj, _ = _setup_window(qapp, tmp_path, "WorkerFilterStudy")
    allow_assignment = threading.Event()
    allow_finish = threading.Event()
    batch_plans = {"02", "03", "04"}
    first_log = "First worker started"
    second_log = "Second worker started"
    later_log = "First worker received the next plan"
    metrics = PlanQaMetrics(completion_verified=True)

    def run(_scheduler: _FakeScheduler, emit: Callable[[object], None]) -> None:
        emit(WorkerStatusEvent(1, "02", "Running"))
        emit(PlanStateEvent("02", PlanState.RUNNING, worker_id=1))
        emit(LogEvent("10:15:00", "INFO", first_log, worker_id=1, plan_number="02"))
        emit(WorkerStatusEvent(2, "03", "Running"))
        emit(PlanStateEvent("03", PlanState.RUNNING, worker_id=2))
        emit(PlanStateEvent("04", PlanState.QUEUED))
        emit(LogEvent("10:15:01", "INFO", second_log, worker_id=2, plan_number="03"))

        allow_assignment.wait(timeout=5.0)
        emit(PlanFinishedEvent("02", PlanState.COMPLETED, metrics))
        emit(WorkerStatusEvent(1, "04", "Running"))
        emit(PlanStateEvent("04", PlanState.RUNNING, worker_id=1))
        emit(LogEvent("10:15:02", "INFO", later_log, worker_id=1, plan_number="04"))

        allow_finish.wait(timeout=5.0)
        for plan_number in ("03", "04"):
            emit(PlanFinishedEvent(plan_number, PlanState.COMPLETED, metrics))
        emit(BatchFinishedEvent(summary={"completed": 3}, manifest_path=None))

    def log_text() -> str:
        return win.log_console.text_edit.toPlainText()

    def assert_view(plans: set[str], logs: set[str], done: int) -> None:
        assert _visible_plan_numbers(win) == plans
        assert {line for line in (first_log, second_log, later_log) if line in log_text()} == logs
        assert set(win.plan_model.selected_plan_numbers()) == batch_plans
        assert win.batch_progress_bar.maximum() == len(batch_plans)
        assert win.batch_progress_bar.value() == done

    services.scheduler_on_run = run
    try:
        _load_project(qapp, win, prj)
        _select_only_plans(win, batch_plans)
        win.setup_btn.click()
        win.resource_panel.workers_spin.setValue(2)
        win.run_btn.click()
        _wait_until(qapp, lambda: win._stage == "monitor" and second_log in log_text())

        w1 = win.worker_strip._cards[1]
        w2 = win.worker_strip._cards[2]
        assert w1.isVisible() and w2.isVisible()
        assert_view(batch_plans, {first_log, second_log}, done=0)

        QTest.mouseClick(w1, Qt.MouseButton.LeftButton)
        assert_view({"02"}, {first_log}, done=0)

        allow_assignment.set()
        _wait_until(qapp, lambda: later_log in log_text())
        assert_view({"02", "04"}, {first_log, later_log}, done=1)

        QTest.mouseClick(w2, Qt.MouseButton.LeftButton)
        assert_view({"03"}, {second_log}, done=1)

        QTest.mouseClick(w2, Qt.MouseButton.LeftButton)
        assert_view(batch_plans, {first_log, second_log, later_log}, done=1)

        # Leave a worker selected so the transition itself must clear the filter.
        QTest.mouseClick(w2, Qt.MouseButton.LeftButton)
        assert_view({"03"}, {second_log}, done=1)
        allow_finish.set()
        _wait_until(qapp, lambda: not win._is_running and win._stage == "results")
        assert_view(batch_plans, {first_log, second_log, later_log}, done=3)
    finally:
        allow_assignment.set()
        allow_finish.set()
        if win._is_running:
            _wait_until(qapp, lambda: not win._is_running)
        win.close()


def test_results_stage_exports_and_return_to_plans(qapp, tmp_path: Path) -> None:
    win, services, prj, _scratch = _setup_window(qapp, tmp_path, "ResultsStudy")
    manifest_file = tmp_path / "ResultsStudy_manifest.json"
    manifest_file.write_text('{"schema_version": 1, "plans": []}', encoding="utf-8")

    def _on_run(sched: _FakeScheduler, emit: Callable[[object], None]) -> None:
        emit(
            PlanFinishedEvent(
                plan_number="02",
                state=PlanState.COMPLETED,
                metrics=PlanQaMetrics(
                    completion_verified=True,
                    wall_seconds=42.0,
                    volume_error_pct=0.1,
                    max_wsel_error=0.02,
                    output_hdf=sched.config.dest_folder / "ResultsStudy.p02.hdf",
                ),
            )
        )
        emit(
            PlanFinishedEvent(
                plan_number="03",
                state=PlanState.COMPLETED_WITH_WARNINGS,
                metrics=PlanQaMetrics(
                    completion_verified=True,
                    wall_seconds=65.0,
                    volume_error_pct=1.7,
                    warning_count=2,
                    summary_message="Volume error above threshold",
                ),
            )
        )
        emit(
            BatchFinishedEvent(
                summary={"completed": 1, "completed_with_warnings": 1},
                manifest_path=manifest_file,
            )
        )

    services.scheduler_on_run = _on_run

    try:
        _load_project(qapp, win, prj)
        _select_only_plans(win, {"02", "03"})

        win.setup_btn.click()
        qapp.processEvents()
        win.resource_panel.dest_edit.setText(str(tmp_path / "ResultsStudy_out"))

        win.run_btn.click()
        _wait_until(qapp, lambda: not win._is_running and win._stage == "results")
        qapp.processEvents()

        # Results stage hides Run/setup controls, unlocks shell controls, and exposes exports
        assert win._stage == "results"
        assert not win.run_btn.isVisible()
        assert not win.resource_panel.isVisible()
        assert win.shell.project_btn.isEnabled()
        assert win.shell.engine_btn.isEnabled()
        assert win.plan_model.job_for_plan("02").state is PlanState.COMPLETED
        assert win.plan_model.job_for_plan("03").state is PlanState.COMPLETED_WITH_WARNINGS

        assert win.export_report_btn.isVisible()
        assert win.export_report_btn.isEnabled()
        assert win.export_report_btn.text() == "Export report"
        assert win.act_export_csv in win.export_report_menu.actions()
        assert win.act_export_md in win.export_report_menu.actions()
        assert win.act_export_csv.isEnabled()
        assert win.act_export_md.isEnabled()
        assert not hasattr(win, "retry_manifest_btn")
        assert not hasattr(win.table_page, "retry_manifest_btn")
        assert not hasattr(win, "export_csv_btn")
        assert not hasattr(win, "export_md_btn")

        csv_out = tmp_path / "results_summary.csv"
        md_out = tmp_path / "results_summary.md"
        assert win.export_manifest_csv(csv_out) is True
        assert win.export_manifest_markdown(md_out) is True
        assert csv_out.is_file()
        assert md_out.is_file()
        assert services.csv_exports == [(manifest_file, csv_out)]
        assert services.md_exports == [(manifest_file, md_out)]

        # Return to Plans via the workflow stepper restores full unlocked plan table
        plans_step_btn = _find_step_button(win, "plans")
        assert plans_step_btn is not None
        assert plans_step_btn.isEnabled()
        plans_step_btn.click()
        qapp.processEvents()

        assert win._stage == "plans"
        assert win.plan_table.isVisible()
        assert win.setup_btn.isVisible()
        assert not win.run_btn.isVisible()
        assert _visible_plan_numbers(win) == {"01", "02", "03", "04"}
        check_idx = win.plan_model.index(0, PlanTableModel.COL_PLAN)
        assert bool(win.plan_model.flags(check_idx) & Qt.ItemFlag.ItemIsUserCheckable)
    finally:
        win.close()


def test_run_button_and_shortcut_are_restricted_to_setup_stage(qapp, tmp_path: Path) -> None:
    win, services, prj, _scratch = _setup_window(qapp, tmp_path, "ShortcutGuardStudy")
    mid_run_reached = threading.Event()
    allow_finish = threading.Event()
    manifest_file = tmp_path / "ShortcutGuard_manifest.json"
    manifest_file.write_text('{"schema_version": 1, "plans": []}', encoding="utf-8")

    def _on_run(_sched: _FakeScheduler, emit: Callable[[object], None]) -> None:
        emit(PlanStateEvent(plan_number="02", state=PlanState.RUNNING, worker_id=1))
        mid_run_reached.set()
        allow_finish.wait(timeout=5.0)
        emit(
            PlanFinishedEvent(
                plan_number="02",
                state=PlanState.COMPLETED,
                metrics=PlanQaMetrics(completion_verified=True, wall_seconds=10.0),
            )
        )
        emit(BatchFinishedEvent(summary={"completed": 1}, manifest_path=manifest_file))

    services.scheduler_on_run = _on_run

    try:
        # 1. Welcome: shortcut blocked, Run button hidden
        assert win._stage == "welcome"
        assert not win.run_btn.isVisible()
        _attempt_run_shortcut(qapp, win)
        assert len(services.created_schedulers) == 0
        assert win._stage == "welcome"

        # 2. Plans (even with valid selection and paths): shortcut blocked, Run button hidden
        _load_project(qapp, win, prj)
        _select_only_plans(win, {"02"})
        win.resource_panel.dest_edit.setText(str(tmp_path / "ShortcutGuard_out"))
        assert win._stage == "plans"
        assert not win.run_btn.isVisible()
        _attempt_run_shortcut(qapp, win)
        assert len(services.created_schedulers) == 0
        assert win._stage == "plans"

        # 3. Setup: Run button visible and Ctrl+R shortcut launches the batch
        win.setup_btn.click()
        qapp.processEvents()
        assert win._stage == "setup"
        assert win.run_btn.isVisible()
        assert win.run_btn.isEnabled()

        QTest.keyClick(win, Qt.Key.Key_R, Qt.KeyboardModifier.ControlModifier)
        _wait_until(qapp, mid_run_reached.is_set)
        _wait_until(qapp, lambda: win._stage == "monitor")
        assert len(services.created_schedulers) == 1

        # 4. Monitor: Run button hidden, shortcut cannot launch a second run
        assert not win.run_btn.isVisible()
        _attempt_run_shortcut(qapp, win)
        assert len(services.created_schedulers) == 1
        assert win._stage == "monitor"

        # 5. Results: Run button hidden, shortcut blocked outside setup
        allow_finish.set()
        _wait_until(qapp, lambda: not win._is_running and win._stage == "results")
        qapp.processEvents()
        assert not win.run_btn.isVisible()
        _attempt_run_shortcut(qapp, win)
        assert len(services.created_schedulers) == 1
        assert win._stage == "results"
    finally:
        allow_finish.set()
        if win._is_running:
            _wait_until(qapp, lambda: not win._is_running)
        win.close()


def test_cancelled_project_switch_dialog_on_setup_preserves_project_and_run_state(
    qapp, tmp_path: Path
) -> None:
    win, _services, prj, _scratch = _setup_window(qapp, tmp_path, "SwitchCancelStudy")
    try:
        _load_project(qapp, win, prj)
        _select_only_plans(win, {"01", "03"})

        win.setup_btn.click()
        qapp.processEvents()
        win.resource_panel.dest_edit.setText(str(tmp_path / "SwitchCancel_out"))
        qapp.processEvents()

        assert win._stage == "setup"
        assert win._loaded_prj_path == prj
        assert win._project_path_dirty is False
        assert win.run_btn.isVisible()
        assert win.run_btn.isEnabled()

        def _edit_and_reject() -> None:
            try:
                win.project_edit.selectAll()
                QTest.keyClicks(win.project_edit, "OtherStudy.prj")
            finally:
                win.project_dialog.reject()

        QTimer.singleShot(0, _edit_and_reject)
        win.shell.project_btn.click()
        qapp.processEvents()

        # Rejecting the switcher leaves the original project, clean path, selection, and Run intact
        assert win._stage == "setup"
        assert win._loaded_prj_path == prj
        assert win._snapshot is not None
        assert win._snapshot.project_prj == prj
        assert win._project_path_dirty is False
        assert win.project_edit.text() == str(prj)
        assert win.run_btn.isVisible()
        assert win.run_btn.isEnabled()
        assert win.plan_model.selected_plan_numbers() == ["01", "03"]
    finally:
        win.project_dialog.close()
        win.close()


def test_failed_switch_to_missing_project_recovers_via_plans_reload(
    qapp, tmp_path: Path
) -> None:
    win, services, prj, _scratch = _setup_window(qapp, tmp_path, "ReloadRecoveryStudy")
    missing_prj = tmp_path / "DoesNotExist" / "Missing.prj"
    load_count = 0

    def _count_load() -> None:
        nonlocal load_count
        load_count += 1

    services.load_hooks[prj] = _count_load
    try:
        _load_project(qapp, win, prj)
        assert win._stage == "plans"
        assert win._loaded_prj_path == prj
        assert win._project_path_dirty is False
        assert win.setup_btn.isEnabled()
        assert win.run_btn.isEnabled()
        assert load_count == 1

        # Attempt to switch to a missing project file -> dirty path, error notice, Run/Setup blocked
        win.load_project_async(missing_prj)
        qapp.processEvents()
        assert win._stage == "plans"
        assert win._loaded_prj_path == prj
        assert win._project_path_dirty is True
        assert win.project_edit.text() == str(missing_prj)
        assert not win.setup_btn.isEnabled()
        assert not win.run_btn.isEnabled()
        assert win.table_page.warnings_notice.isVisible()
        assert "does not exist" in win.warnings_label.text().lower()
        assert win.plans_reload_btn.isVisible()
        assert win.plans_reload_btn.isEnabled()
        assert win.act_reload.isEnabled()

        # Clicking Plans Reload recovers the loaded project instead of retrying the missing path
        win.plans_reload_btn.click()
        _wait_until(
            qapp,
            lambda: not win._is_loading and load_count == 2 and not win._project_path_dirty,
        )
        qapp.processEvents()

        assert win._stage == "plans"
        assert win._loaded_prj_path == prj
        assert win._project_path_dirty is False
        assert win.project_edit.text() == str(prj)
        assert not win.table_page.warnings_notice.isVisible()
        assert win.setup_btn.isEnabled()
        assert win.run_btn.isEnabled()
        assert win.plan_model.rowCount() == 4
    finally:
        win.close()


def test_results_empty_retry_manifest_preserves_state_and_export_target(
    qapp, tmp_path: Path
) -> None:
    win, services, prj, _scratch = _setup_window(qapp, tmp_path, "EmptyRetryStudy")
    orig_manifest = tmp_path / "EmptyRetry_orig_manifest.json"
    orig_manifest.write_text('{"schema_version": 1, "plans": []}', encoding="utf-8")
    empty_retry_manifest = tmp_path / "EmptyRetry_no_matches_manifest.json"
    empty_retry_manifest.write_text('{"schema_version": 1, "plans": []}', encoding="utf-8")

    def _on_run(_sched: _FakeScheduler, emit: Callable[[object], None]) -> None:
        emit(
            PlanFinishedEvent(
                plan_number="02",
                state=PlanState.COMPLETED,
                metrics=PlanQaMetrics(completion_verified=True, wall_seconds=18.0),
            )
        )
        emit(
            PlanFinishedEvent(
                plan_number="03",
                state=PlanState.COMPLETED,
                metrics=PlanQaMetrics(completion_verified=True, wall_seconds=22.0),
            )
        )
        emit(BatchFinishedEvent(summary={"completed": 2}, manifest_path=orig_manifest))

    services.scheduler_on_run = _on_run

    try:
        _load_project(qapp, win, prj)
        _select_only_plans(win, {"02", "03"})

        win.setup_btn.click()
        qapp.processEvents()
        win.resource_panel.dest_edit.setText(str(tmp_path / "EmptyRetry_out"))

        win.run_btn.click()
        _wait_until(qapp, lambda: not win._is_running and win._stage == "results")
        qapp.processEvents()

        assert _visible_plan_numbers(win) == {"02", "03"}
        assert win.plan_model.selected_plan_numbers() == ["02", "03"]
        assert win._last_manifest_path == orig_manifest

        # Loading a same-project manifest with 0 retry matches keeps current rows, selection,
        # and active export manifest while surfacing visible feedback.
        services.retry_plan_ids = []
        win.warnings_shown.clear()
        win.load_manifest_for_retry(empty_retry_manifest)
        qapp.processEvents()

        assert win._stage == "results"
        assert _visible_plan_numbers(win) == {"02", "03"}
        assert win.plan_model.selected_plan_numbers() == ["02", "03"]
        assert win._last_manifest_path == orig_manifest

        csv_out = tmp_path / "preserved_results.csv"
        assert win.export_manifest_csv(csv_out) is True
        assert services.csv_exports == [(orig_manifest, csv_out)]

        has_visible_feedback = (
            bool(win.warnings_shown)
            or (
                win.table_page.warnings_notice.isVisible()
                and bool(win.table_page.warnings_label.text().strip())
            )
            or (
                win.statusBar().isVisible()
                and bool(win.statusBar().currentMessage().strip())
            )
        )
        assert has_visible_feedback
    finally:
        win.close()


def test_smart_skip_override_only_applies_to_one_selection(qapp, tmp_path):
    win, services, prj, _ = _setup_window(qapp, tmp_path, "SkipOnce")
    try:
        _load_project(qapp, win, prj)
        panel = win.resource_panel
        win._run_only("01")
        assert panel.preferred_smart_skip and not panel.smart_skip_check.isChecked()
        win.back_btn.click()
        assert panel.smart_skip_check.isChecked()
        win._run_only("01")
        panel.smart_skip_check.click()
        panel.smart_skip_check.click()
        win.back_btn.click()
        assert not panel.preferred_smart_skip
        panel.smart_skip_check.setChecked(True)
        win._run_only("01")
        assert win.start_run()
        _wait_until(qapp, lambda: win._stage == "results")
        assert not win._last_batch_config.smart_skip
        assert panel.smart_skip_check.isChecked()
    finally:
        win.close()


def test_results_offer_retry_only_for_unsaved_final_manifest(qapp, tmp_path):
    win, services, prj, _ = _setup_window(qapp, tmp_path, "MissingManifest")
    target = tmp_path / "run_manifest.json"
    attempts = []

    def retry():
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("disk full")
        target.write_text('{"plans": []}', encoding="utf-8")
        return target

    def run(sched, emit):
        sched.retry_manifest = retry
        emit(PlanFinishedEvent("02", PlanState.COMPLETED, PlanQaMetrics(completion_verified=True)))
        emit(BatchFinishedEvent(None, {"completed": 1}, manifest_error="file locked"))

    services.scheduler_on_run = run
    try:
        _load_project(qapp, win, prj)
        win._run_only("02")
        assert win.start_run()
        _wait_until(qapp, lambda: win._stage == "results")
        page = win.table_page
        assert page.manifest_notice.isVisible()
        assert "file locked" in page.manifest_label.text()
        assert not win.export_report_btn.isEnabled()
        page.retry_save_btn.click()
        assert "disk full" in page.manifest_label.text()
        assert not win.export_report_btn.isEnabled()
        page.retry_save_btn.click()
        assert win._last_manifest_path == target
        assert win.export_report_btn.isEnabled()
        assert not page.manifest_notice.isVisible()
        assert len(services.created_schedulers) == 1
    finally:
        win.close()
