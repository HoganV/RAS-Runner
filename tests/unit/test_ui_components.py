"""Offscreen unit tests for PySide6 UI components, models, and dialogs."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from ras_parallel_runner.models import (
    AffinityMode,
    ExistingResultStatus,
    LogEvent,
    PlanDescriptor,
    PlanFinishedEvent,
    PlanJob,
    PlanProgressEvent,
    PlanQaMetrics,
    PlanState,
    PlanStateEvent,
    WorkerStatusEvent,
)
from ras_parallel_runner.ui.log_console import LogConsole
from ras_parallel_runner.ui.plan_table_model import (
    PLAN_NUMBER_ROLE,
    PROGRESS_DATA_ROLE,
    PlanFilterProxyModel,
    PlanTableModel,
)
from ras_parallel_runner.ui.qa_dialog import PlanQaDialog
from ras_parallel_runner.ui.settings_dialog import AdvancedRunSettings, AdvancedSettingsDialog
from ras_parallel_runner.ui.tcu_dialog import TcuStatusDialog
from ras_parallel_runner.ui.worker_strip import WorkerCard, WorkerStrip

pytestmark = pytest.mark.gui


def _sample_descriptors() -> list[PlanDescriptor]:
    return [
        PlanDescriptor(
            plan_number="01",
            plan_title="100-yr Design Storm",
            short_id="100yr",
            geometry_number="01",
            flow_number="01",
            is_steady=False,
            configured_cores=4,
            existing_status=ExistingResultStatus.COMPLETE,
            prior_runtime_seconds=245.0,
        ),
        PlanDescriptor(
            plan_number="02",
            plan_title="500-yr Extreme Event",
            short_id="500yr",
            geometry_number="01",
            flow_number="02",
            is_steady=False,
            configured_cores=None,
            existing_status=ExistingResultStatus.STALE,
            prior_runtime_seconds=510.0,
        ),
        PlanDescriptor(
            plan_number="10",
            plan_title="Steady Base Profile",
            short_id="Base",
            geometry_number="02",
            flow_number="01",
            is_steady=True,
            configured_cores=2,
            existing_status=ExistingResultStatus.MISSING,
        ),
        PlanDescriptor(
            plan_number="03",
            plan_title="Dam Breach Sensitivity",
            short_id="Breach",
            geometry_number="03",
            flow_number="03",
            is_steady=False,
            configured_cores=2,
            existing_status=ExistingResultStatus.INCOMPLETE,
        ),
    ]


def test_plan_table_model_selection_helpers_and_lock(qapp) -> None:
    model = PlanTableModel()
    seen_counts: list[tuple[int, int]] = []
    model.selection_changed.connect(lambda sel, tot: seen_counts.append((sel, tot)))

    model.set_plans(_sample_descriptors(), is_metric=False)
    # Default selection selects everything except ExistingResultStatus.COMPLETE
    assert model.selected_plan_numbers() == ["02", "10", "03"]
    assert seen_counts[-1] == (3, 4)

    model.select_none()
    assert model.selected_plan_numbers() == []
    assert seen_counts[-1] == (0, 4)

    model.select_all()
    assert model.selected_plan_numbers() == ["01", "02", "10", "03"]

    model.select_stale_or_missing()
    assert model.selected_plan_numbers() == ["02", "10", "03"]

    model.select_failed()
    # Before a run, INCOMPLETE existing HDFs are treated as failed/incomplete
    assert model.selected_plan_numbers() == ["03"]

    matched, missing = model.select_plan_numbers(["p01", "10", "99"])
    assert matched == ["01", "10"]
    assert missing == ["99"]
    assert model.selected_plan_numbers() == ["01", "10"]

    # Checkbox toggle via setData and toggle_row
    idx0 = model.index(0, PlanTableModel.COL_PLAN)
    assert model.setData(idx0, Qt.CheckState.Unchecked, Qt.ItemDataRole.CheckStateRole)
    assert model.selected_plan_numbers() == ["10"]
    model.toggle_row(0)
    assert model.selected_plan_numbers() == ["01", "10"]

    # Locking prevents all selection mutations
    model.set_selection_locked(True)
    assert not (model.flags(idx0) & Qt.ItemFlag.ItemIsUserCheckable)
    assert not model.setData(idx0, Qt.CheckState.Unchecked, Qt.ItemDataRole.CheckStateRole)
    model.select_none()
    model.toggle_row(0)
    assert model.selected_plan_numbers() == ["01", "10"]

    model.set_selection_locked(False)
    assert bool(model.flags(idx0) & Qt.ItemFlag.ItemIsUserCheckable)


def test_existing_results_tooltip_explains_outdated_selection(qapp) -> None:
    model = PlanTableModel()
    plan = _sample_descriptors()[1]
    plan.stale_reason = "Study.u02 is newer than Study.p02.hdf"
    model.set_plans([plan], is_metric=False)
    cell = model.index(0, PlanTableModel.COL_EXISTING)
    tooltip = cell.data(Qt.ItemDataRole.ToolTipRole)
    assert "Outdated: Study.u02 is newer than Study.p02.hdf" in tooltip
    plan.existing_status = ExistingResultStatus.COMPLETE
    assert "Outdated" not in cell.data(Qt.ItemDataRole.ToolTipRole)


def test_plan_table_model_event_to_grid_updates_and_qa_units(qapp, tmp_path: Path) -> None:
    model = PlanTableModel()
    model.set_plans(_sample_descriptors(), is_metric=True, max_vol_warn=1.0, max_wsel_warn=0.03)

    # Check steady vs unsteady flow tags
    assert model.data(model.index(0, PlanTableModel.COL_FLOW)) == "u01"
    assert model.data(model.index(2, PlanTableModel.COL_FLOW)) == "f01"
    assert model.data(model.index(2, PlanTableModel.COL_TYPE)) == "Steady"

    model.prepare_for_run(["02", "03", "10"])
    assert model.job_for_plan("02").state is PlanState.QUEUED
    assert model.job_for_plan("01").state is PlanState.PENDING

    # Live state & progress events
    model.apply_state_event(PlanStateEvent(plan_number="02", state=PlanState.STAGING, worker_id=1))
    assert model.data(model.index(1, PlanTableModel.COL_STATUS)) == "Staging (W1)"
    assert model.data(model.index(1, PlanTableModel.COL_PROGRESS)) == "Staging · 0%"

    model.apply_state_event(PlanStateEvent(plan_number="02", state=PlanState.RUNNING, worker_id=1))
    model.apply_progress_event(
        PlanProgressEvent(
            plan_number="02",
            worker_id=1,
            stage="Unsteady",
            percent=62.4,
            sim_time="03JAN2024 1200",
            eta_seconds=90.0,
        )
    )
    assert model.data(model.index(1, PlanTableModel.COL_STATUS)) == "Running (W1)"
    assert model.data(model.index(1, PlanTableModel.COL_PROGRESS)) == "Unsteady · 62% · ETA 01:30"
    payload = model.data(model.index(1, PlanTableModel.COL_PROGRESS), PROGRESS_DATA_ROLE)
    assert payload["percent"] == pytest.approx(62.4)
    assert payload["sim_time"] == "03JAN2024 1200"

    # Finished event with QA warning metrics
    hdf_out = tmp_path / "model.p02.hdf"
    model.apply_finished_event(
        PlanFinishedEvent(
            plan_number="02",
            state=PlanState.COMPLETED_WITH_WARNINGS,
            metrics=PlanQaMetrics(
                completion_verified=True,
                wall_seconds=125.0,
                volume_error_pct=1.42,
                max_wsel_error=0.055,
                warning_count=3,
                error_count=0,
                summary_message="Volume error exceeded 1.0%",
                output_hdf=hdf_out,
            ),
        )
    )
    assert model.data(model.index(1, PlanTableModel.COL_STATUS)) == "Completed (Warn)"
    assert model.data(model.index(1, PlanTableModel.COL_PROGRESS)) == "100%"
    assert model.data(model.index(1, PlanTableModel.COL_ELAPSED)) == "02:05"
    qa_cell = str(model.data(model.index(1, PlanTableModel.COL_QA)))
    assert "Vol 1.420000%" in qa_cell
    assert "0.055000 m" in qa_cell
    assert "3 warn" in qa_cell

    # Skipped and failed transitions
    model.apply_state_event(PlanStateEvent(plan_number="10", state=PlanState.SKIPPED))
    assert model.data(model.index(2, PlanTableModel.COL_PROGRESS)) == "100% (Current)"

    model.apply_finished_event(
        PlanFinishedEvent(
            plan_number="03",
            state=PlanState.FAILED,
            metrics=PlanQaMetrics(
                completion_verified=False,
                wall_seconds=18.0,
                error_count=2,
                summary_message="Instability at XS 4200",
            ),
        )
    )
    assert model.data(model.index(3, PlanTableModel.COL_STATUS)) == "Failed"
    assert model.data(model.index(3, PlanTableModel.COL_QA)) == "Failed (2 err)"
    assert "Instability at XS 4200" in str(
        model.data(model.index(3, PlanTableModel.COL_QA), Qt.ItemDataRole.ToolTipRole)
    )

    # select_failed picks up runtime FAILED state
    model.select_failed()
    assert model.selected_plan_numbers() == ["03"]


def test_plan_filter_proxy_text_status_and_sorting(qapp) -> None:
    model = PlanTableModel()
    model.set_plans(_sample_descriptors())

    proxy = PlanFilterProxyModel()
    proxy.setSourceModel(model)

    # Title column sorts alphabetically ascending
    proxy.sort(PlanTableModel.COL_TITLE, Qt.SortOrder.AscendingOrder)
    sorted_nums = [
        proxy.data(proxy.index(r, PlanTableModel.COL_PLAN), PLAN_NUMBER_ROLE)
        for r in range(proxy.rowCount())
    ]
    assert sorted_nums == ["01", "02", "03", "10"]

    # Text filter matches title / component tag / flow type
    proxy.set_text_filter("breach")
    assert proxy.rowCount() == 1
    assert proxy.data(proxy.index(0, PlanTableModel.COL_PLAN)) == "p03"

    proxy.set_text_filter("f01")
    assert proxy.rowCount() == 1
    assert proxy.data(proxy.index(0, PlanTableModel.COL_PLAN)) == "p10"

    # Status filters react dynamically to state events
    proxy.set_text_filter("")
    model.apply_state_event(PlanStateEvent(plan_number="02", state=PlanState.RUNNING, worker_id=1))
    model.apply_finished_event(
        PlanFinishedEvent(
            plan_number="03",
            state=PlanState.FAILED,
            metrics=PlanQaMetrics(summary_message="Diverged"),
        )
    )
    model.apply_finished_event(
        PlanFinishedEvent(
            plan_number="10",
            state=PlanState.COMPLETED,
            metrics=PlanQaMetrics(completion_verified=True, wall_seconds=12.0),
        )
    )

    proxy.set_status_filter("active")
    assert [
        proxy.data(proxy.index(r, PlanTableModel.COL_PLAN), PLAN_NUMBER_ROLE)
        for r in range(proxy.rowCount())
    ] == ["02"]

    proxy.set_status_filter("issues")
    assert [
        proxy.data(proxy.index(r, PlanTableModel.COL_PLAN), PLAN_NUMBER_ROLE)
        for r in range(proxy.rowCount())
    ] == ["03"]

    proxy.set_status_filter("completed")
    assert [
        proxy.data(proxy.index(r, PlanTableModel.COL_PLAN), PLAN_NUMBER_ROLE)
        for r in range(proxy.rowCount())
    ] == ["10"]

    proxy.set_status_filter("stale_missing")
    assert [
        proxy.data(proxy.index(r, PlanTableModel.COL_PLAN), PLAN_NUMBER_ROLE)
        for r in range(proxy.rowCount())
    ] == ["02", "03", "10"]

    proxy.set_status_filter("selected")
    assert [
        proxy.data(proxy.index(r, PlanTableModel.COL_PLAN), PLAN_NUMBER_ROLE)
        for r in range(proxy.rowCount())
    ] == ["02", "03", "10"]


def test_worker_strip_events_and_card_selection_toggle(qapp) -> None:
    strip = WorkerStrip()
    try:
        selected_events: list[object] = []
        strip.worker_selected.connect(selected_events.append)

        strip.set_worker_count(3)
        assert strip.worker_ids() == [1, 2, 3]
        assert "3 slots ready" in strip.summary_label.text()
        assert strip._cards[1].elapsed_label.text() == "--:--"

        strip.apply_worker_event(
            WorkerStatusEvent(worker_id=1, plan_number="02", status_text="Staging")
        )
        assert "1 / 3 active" in strip.summary_label.text()
        card1 = strip._cards[1]
        assert card1.title_label.text() == "W1: p02"
        assert card1.status_label.text() == "Staging"
        assert card1.elapsed_label.text() == "00:00"

        # Indeterminate progress (percent=None) sets range (0, 0)
        strip.apply_progress_event(
            PlanProgressEvent(plan_number="02", worker_id=1, stage="GeomPre", percent=None)
        )
        assert card1.progress_bar.minimum() == 0
        assert card1.progress_bar.maximum() == 0

        # Determinate progress sets 0..100 and percentage label
        strip.apply_progress_event(
            PlanProgressEvent(plan_number="02", worker_id=1, stage="Unsteady", percent=45.6)
        )
        assert card1.progress_bar.maximum() == 100
        assert card1.progress_bar.value() == 46
        assert card1.status_label.text() == "Unsteady (46%)"

        # Redundant plan tag prefix is stripped visually and elision keeps trailing "(N%)"
        strip.apply_worker_event(
            WorkerStatusEvent(
                worker_id=1,
                plan_number="02",
                status_text="p02: Unsteady Flow Simulation (46%)",
            )
        )
        assert card1.status_label.text() == "Unsteady Flow Simulation (46%)"
        elided = card1.status_label.elided_text(100)
        assert elided.endswith(" (46%)")
        assert elided != card1.status_label.text()

        # Left-clicking a card selects and then deselects it
        QTest.mouseClick(card1, Qt.MouseButton.LeftButton)
        assert selected_events[-1] == 1
        QTest.mouseClick(card1, Qt.MouseButton.LeftButton)
        assert selected_events[-1] is None

        # Shrinking worker count below selected worker clears selection and detaches removed card
        card3 = strip._cards[3]
        QTest.mouseClick(card3, Qt.MouseButton.LeftButton)
        assert selected_events[-1] == 3
        strip.set_worker_count(2)
        assert strip.worker_ids() == [1, 2]
        assert selected_events[-1] is None
        assert card3.isHidden()
        assert card3.parent() is None

        # Hidden-to-visible shrink 4 -> 2 and 2 -> 1 leaves no obsolete or overlapping cards
        # even without waiting for DeferredDelete.
        staged = WorkerStrip()
        try:
            staged.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
            staged.resize(640, 96)
            staged.set_worker_count(4)
            removed_w3 = staged._cards[3]
            removed_w4 = staged._cards[4]

            staged.set_worker_count(2)
            staged.apply_worker_event(
                WorkerStatusEvent(worker_id=1, plan_number="01", status_text="Running")
            )
            staged.apply_worker_event(
                WorkerStatusEvent(worker_id=2, plan_number="02", status_text="Running")
            )
            assert staged._cards[1].elapsed_label.text() == "00:00"
            assert staged._cards[2].elapsed_label.text() == "00:00"
            assert removed_w3.isHidden() and removed_w3.parent() is None
            assert removed_w4.isHidden() and removed_w4.parent() is None

            staged.show()
            qapp.processEvents()
            live_cards = staged._container.findChildren(WorkerCard)
            assert sorted(c.worker_id for c in live_cards) == [1, 2]
            assert not removed_w3.isVisible()
            assert not removed_w4.isVisible()
            g1 = staged._cards[1].geometry()
            g2 = staged._cards[2].geometry()
            assert g1.width() > 0 and g2.width() > 0
            assert not g1.intersects(g2)
            assert g1.right() < g2.left()

            staged.hide()
            removed_w2 = staged._cards[2]
            staged.set_worker_count(1)
            assert removed_w2.isHidden() and removed_w2.parent() is None
            staged.show()
            qapp.processEvents()
            live_cards_after = staged._container.findChildren(WorkerCard)
            assert [c.worker_id for c in live_cards_after] == [1]
            assert not removed_w2.isVisible()
            assert staged._cards[1].isVisible()

            staged.reset_all()
            assert staged._cards[1].elapsed_label.text() == "--:--"
        finally:
            staged.close()
    finally:
        strip.close()


def test_log_console_filtering_ring_buffer_and_export(qapp, tmp_path: Path) -> None:
    console = LogConsole(max_entries=100)
    try:
        assert console.max_entries == 100
        for idx in range(105):
            console.append_event(
                LogEvent(
                    timestamp=f"10:{idx // 60:02d}:{idx % 60:02d}",
                    level="ERROR" if idx == 104 else ("WARNING" if idx == 103 else "INFO"),
                    text=f"Message #{idx:03d}",
                    worker_id=1 if idx % 2 == 0 else 2,
                    plan_number="01" if idx < 103 else "02",
                )
            )

        # Bounded ring buffer evicts oldest 5 entries (#000..#004) and keeps #005..#104
        assert console.total_count == 100
        assert console.visible_count == 100
        assert "Message #004" not in console.text_edit.toPlainText()
        assert "Message #005" in console.text_edit.toPlainText()
        assert "Message #104" in console.text_edit.toPlainText()

        # Filter by worker
        console.set_worker_filter(1)
        assert console.visible_count == 50  # even indices in 5..104 -> 6..104 (50 items)
        assert "Message #103" not in console.text_edit.toPlainText()

        # Filter by plan + level + text search
        console.set_worker_filter(None)
        console.set_plan_filter("02")
        assert console.visible_count == 2  # #103, #104
        console.level_combo.setCurrentText("ERROR")
        assert console.visible_count == 1
        console.search_edit.setText("message #104")
        assert console.visible_count == 1

        out_log = tmp_path / "filtered.log"
        console.export_to_file(out_log)
        written = out_log.read_text(encoding="utf-8")
        assert "Message #104" in written
        assert "Message #103" not in written
    finally:
        console.close()


def test_log_console_evicts_entire_multiline_records_under_active_filters(
    qapp, tmp_path: Path
) -> None:
    console = LogConsole(max_entries=100)
    output = tmp_path / "filtered.log"

    def assert_render_matches_export() -> str:
        rendered = console.text_edit.toPlainText()
        console.export_to_file(output)
        assert output.read_text(encoding="utf-8") == (f"{rendered}\n" if rendered else "")
        return rendered

    try:
        console.level_combo.setCurrentText("WARNING")
        console.append_event(LogEvent("10:00:00", "WARNING", "evict 😀\ncontinued\n"))
        console.append_event(LogEvent("10:00:01", "WARNING", "keep\nanother line"))
        for _ in range(98):
            console.append_event(LogEvent("10:00:02", "INFO", "hidden"))
        assert console.visible_count == 2
        assert "continued" in assert_render_matches_export()

        console.append_event(LogEvent("10:00:03", "INFO", "hidden"))
        assert console.visible_count == 1
        assert assert_render_matches_export() == "10:00:01 [WARNING] keep\nanother line"
        console.level_combo.setCurrentIndex(0)
        assert console.visible_count == 100
        assert assert_render_matches_export().startswith("10:00:01 [WARNING] keep\nanother line\n")
        console.search_edit.setText("another line")
        assert console.visible_count == 1

        console.append_event(LogEvent("10:00:04", "INFO", "hidden"))
        assert console.visible_count == 0
        assert assert_render_matches_export() == ""
        console.append_event(LogEvent("10:00:05", "INFO", "new\nanother line\n"))
        assert console.visible_count == 1
        assert assert_render_matches_export() == "10:00:05 [INFO] new\nanother line\n"
        console.clear()
        assert console.visible_count == console.total_count == 0
        assert assert_render_matches_export() == ""
    finally:
        console.close()


def test_log_console_orders_filter_choices_and_keeps_selection(qapp) -> None:
    console = LogConsole()
    try:
        # Worker and plan shortcuts can select IDs before their first messages.
        console.set_worker_filter(10)
        console.set_plan_filter("A10")
        assert console.worker_combo.currentData() == 10
        assert console.plan_combo.currentData() == "A10"

        events = [
            (10, "A10", "Started"),
            (8, "p10", "Queued"),
            (2, "A10", "Preparing"),
            (10, "A2", "Reading"),
            (1, "02", "Checking"),
            (2, "p01", "Waiting"),
            (10, "A10", "Finished"),
        ]
        for worker, plan, text in events:
            console.append_info(text, worker_id=worker, plan_number=plan)

        workers = console.worker_combo
        plans = console.plan_combo
        assert workers.itemText(0) == "All Workers"
        assert plans.itemText(0) == "All Plans"
        assert [workers.itemData(i) for i in range(workers.count())] == [None, 1, 2, 8, 10]
        expected_plans = [None, "p01", "02", "p10", "A2", "A10"]
        assert [plans.itemData(i) for i in range(plans.count())] == expected_plans
        assert workers.currentData() == 10
        assert plans.currentData() == "A10"
        assert console.visible_count == 2
        lines = console.text_edit.toPlainText().splitlines()
        assert [line.rsplit(" ", 1)[-1] for line in lines] == ["Started", "Finished"]

        workers.setCurrentIndex(0)
        plans.setCurrentIndex(0)
        lines = console.text_edit.toPlainText().splitlines()
        assert [line.rsplit(" ", 1)[-1] for line in lines] == [text for _, _, text in events]
    finally:
        console.close()


def test_tcu_qa_and_settings_dialogs_contracts(qapp, tmp_path: Path) -> None:
    ras_exe = tmp_path / "Ras.exe"
    ras_exe.write_bytes(b"stub")

    # TcuStatusDialog recheck updates status badge and properties
    recheck_calls: list[tuple[Path, str]] = []

    def _recheck(exe: Path, ver: str) -> tuple[bool, str]:
        recheck_calls.append((exe, ver))
        return (True, "Accepted in HKCU registry")

    tcu_dlg = TcuStatusDialog(
        ras_exe=ras_exe,
        ras_version="6.6",
        accepted=False,
        message="TCU not accepted",
        recheck_fn=_recheck,
    )
    try:
        assert not tcu_dlg.accepted_status
        assert "NOT ACCEPTED" in tcu_dlg.status_label.text()
        tcu_dlg.recheck_btn.click()
        assert recheck_calls == [(ras_exe, "6.6")]
        assert tcu_dlg.accepted_status is True
        assert "ACCEPTED" in tcu_dlg.status_label.text()
    finally:
        tcu_dlg.close()

    # PlanQaDialog renders metrics and compute messages tail
    desc = PlanDescriptor(
        plan_number="02", plan_title="500-yr Event", geometry_number="01", flow_number="02"
    )
    job = PlanJob(
        descriptor=desc,
        selected=True,
        state=PlanState.COMPLETED_WITH_WARNINGS,
        status_message="Volume error above threshold",
        qa=PlanQaMetrics(
            completion_verified=True,
            wall_seconds=95.0,
            solver_seconds=80.0,
            geompre_seconds=10.0,
            volume_error_pct=1.75,
            max_wsel_error=0.04,
            warning_count=2,
            error_count=0,
            compute_messages_tail=["Line 1: geom pre ok", "Line 2: warning at cell 114"],
        ),
    )
    qa_dlg = PlanQaDialog(job, is_metric=True, max_vol_warn=1.0, max_wsel_warn=0.03)
    try:
        assert "p02" in qa_dlg.windowTitle()
        tail_text = qa_dlg.messages_edit.toPlainText()
        assert "Line 1: geom pre ok" in tail_text
        assert "warning at cell 114" in tail_text
    finally:
        qa_dlg.close()

    # AdvancedSettingsDialog returns updated settings and supports Reset Defaults
    initial = AdvancedRunSettings(
        max_vol_error_pct_warn=1.0,
        max_wsel_error_warn=0.03,
        affinity_mode=AffinityMode.DISABLE_OMP,
        max_runtime_minutes=0,
        compute_sha256=False,
    )
    settings_dlg = AdvancedSettingsDialog(initial, is_metric=True)
    try:
        settings_dlg.vol_spin.setValue(2.5)
        settings_dlg.wsel_spin.setValue(0.08)
        settings_dlg.timeout_spin.setValue(45)
        settings_dlg.sha256_check.setChecked(True)

        updated = settings_dlg.result_settings()
        assert updated.max_vol_error_pct_warn == pytest.approx(2.5)
        assert updated.max_wsel_error_warn == pytest.approx(0.08)
        assert updated.wsel_customized is True
        assert updated.max_runtime_minutes == 45
        assert updated.max_runtime_seconds == pytest.approx(2700.0)
        assert updated.compute_sha256 is True

        settings_dlg.reset_defaults_btn.click()
        reset = settings_dlg.result_settings()
        assert reset.max_vol_error_pct_warn == pytest.approx(1.0)
        assert reset.max_wsel_error_warn == pytest.approx(0.03)
        assert reset.wsel_customized is False
    finally:
        settings_dlg.close()


def test_affinity_combo_strenum_roundtrip(qapp) -> None:
    initial = AdvancedRunSettings(affinity_mode=AffinityMode.DISABLE_OMP)
    dlg = AdvancedSettingsDialog(initial, is_metric=False)
    try:
        hec_idx = dlg.affinity_combo.findData(AffinityMode.HECRAS_DEFAULT)
        assert hec_idx >= 0
        dlg.affinity_combo.setCurrentIndex(hec_idx)
        assert dlg.result_settings().affinity_mode is AffinityMode.HECRAS_DEFAULT
    finally:
        dlg.close()
