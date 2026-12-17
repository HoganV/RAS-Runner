"""Focused regression tests for QA dialog display, HDF labeling, and volume error formatting."""

from __future__ import annotations

from pathlib import Path
from threading import Event
from time import monotonic

import h5py
import numpy as np
import pytest
from PySide6.QtCore import Qt, QThreadPool
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QPushButton

from ras_parallel_runner.engine.qa_details import load_qa_details
from ras_parallel_runner.models import (
    ExistingResultStatus,
    PlanDescriptor,
    PlanFinishedEvent,
    PlanJob,
    PlanQaMetrics,
    PlanState,
)
from ras_parallel_runner.ui.design import tokens
from ras_parallel_runner.ui.formatting import (
    flow_component_tag,
    format_qa_cell,
    format_volume_error,
)
from ras_parallel_runner.ui.plan_table_model import PlanFilterProxyModel, PlanTableModel
from ras_parallel_runner.ui.qa_dialog import PlanQaDialog


def _all_label_texts(dialog: PlanQaDialog) -> list[str]:
    return [lbl.text() for lbl in dialog.findChildren(QLabel)]


def _open_folder_button(dialog: PlanQaDialog) -> QPushButton:
    for btn in dialog.findChildren(QPushButton):
        if btn.text() == "Open Folder":
            return btn
    raise AssertionError("Open Folder button not found")


# ---------------------------------------------------------------------------
# Volume error formatting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "--"),
        (float("nan"), "--"),
        (float("inf"), "--"),
        (float("-inf"), "--"),
        (0.0, "0.000000%"),
        (-0.0, "0.000000%"),
        (-9.9e-7, "0.000000%"),
        (1e-6, "0.000001%"),
        (2.59e-6, "0.000003%"),
        (0.0010475, "0.001048%"),
        (-0.0010475, "-0.001048%"),
        (0.000404, "0.000404%"),
        (1e-5, "0.000010%"),
        (-5e-6, "-0.000005%"),
        (0.01, "0.010000%"),
        (-0.01, "-0.010000%"),
        (0.05, "0.050000%"),
        (1.75, "1.750000%"),
        (-2.345, "-2.345000%"),
        (12.3, "12.300000%"),
    ],
)
def test_format_volume_error_uses_fixed_decimals(
    value: float | None, expected: str
) -> None:
    assert format_volume_error(value) == expected


def test_format_qa_cell_uses_small_volume_error_formatting() -> None:
    job = PlanJob(
        descriptor=PlanDescriptor(plan_number="01", plan_title="Tiny Threshold"),
        state=PlanState.COMPLETED_WITH_WARNINGS,
        qa=PlanQaMetrics(completion_verified=True, volume_error_pct=0.0010475),
    )
    assert format_qa_cell(job, is_metric=False, max_vol_warn=0.0005) == "Vol 0.001048%"


def test_volume_precision_is_independent_of_warning_limit() -> None:
    assert format_volume_error(1.0000001, limit=1.0) == "1.000000%"
    assert format_volume_error(-1e-8, limit=0.0) == "0.000000%"


@pytest.mark.gui
def test_skipped_warning_uses_review_tone_and_keeps_skipped_status(qapp, tmp_path: Path) -> None:
    source = tmp_path / "Study.p01.hdf"
    model = PlanTableModel()
    model.set_plans([PlanDescriptor("01", hdf_file=source), PlanDescriptor("02")])
    proxy = PlanFilterProxyModel()
    proxy.setSourceModel(model)
    proxy.set_status_filter("issues")
    assert proxy.rowCount() == 0

    qa = PlanQaMetrics(completion_verified=True, volume_error_pct=1.001, has_warnings=True)
    job = model.apply_finished_event(PlanFinishedEvent("01", PlanState.SKIPPED, qa))
    model.apply_finished_event(PlanFinishedEvent("02", PlanState.SKIPPED, PlanQaMetrics()))
    assert job is not None and job.state is PlanState.SKIPPED
    assert proxy.rowCount() == 1
    status = proxy.index(0, PlanTableModel.COL_STATUS)
    details = proxy.index(0, PlanTableModel.COL_QA)
    assert status.data() == "Skipped (Warn)"
    assert details.data() == "Current · Vol 1.001000%"
    assert "Vol Err 1.001000%" in details.data(Qt.ItemDataRole.ToolTipRole)
    for index in (status, details):
        assert index.data(Qt.ItemDataRole.ForegroundRole).color() == QColor(tokens().notice_fg)
        assert index.data(Qt.ItemDataRole.BackgroundRole).color() == QColor(tokens().notice_bg)

    dlg = PlanQaDialog(job, is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.1)
    try:
        labels = set(_all_label_texts(dlg))
        assert {"Skipped with warnings", "1.001000%", "Limit ≤ 1.00%"} <= labels
        assert f"Source HDF: {source.name}" in labels
        assert "1.001000% exceeded 1.00%" in dlg.summary_label.text()
        assert tokens().notice_fg in dlg.summary_label.styleSheet()
    finally:
        dlg.close()


# ---------------------------------------------------------------------------
# Shared audited flow tag and source-plan core labeling
# ---------------------------------------------------------------------------


@pytest.mark.gui
def test_qa_dialog_uses_shared_audited_flow_tag_and_source_core_label(qapp) -> None:
    proj = Path("C:/models/sediment")
    desc = PlanDescriptor(
        plan_number="01",
        plan_title="Sediment Quasi-Unsteady",
        short_id="Sed1",
        geometry_number="02",
        flow_number="01",
        is_steady=False,
        configured_cores=None,
        plan_file=proj / "River.p01",
        input_files=(proj / "River.p01", proj / "River.g02", proj / "River.q01"),
    )
    assert flow_component_tag(desc) == "q01"

    model = PlanTableModel()
    model.set_plans([desc])
    assert model.data(model.index(0, PlanTableModel.COL_FLOW)) == "q01"

    job = PlanJob(
        descriptor=desc,
        state=PlanState.COMPLETED,
        qa=PlanQaMetrics(completion_verified=True, volume_error_pct=0.0010475),
    )
    dlg = PlanQaDialog(job, is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.10)
    try:
        meta = dlg.meta_label.text()
        assert "g02 / q01" in meta
        assert "u01" not in meta
        assert "Source plan cores: All available" in meta
        assert "All cores" not in meta
        assert "0.001048%" in _all_label_texts(dlg)
    finally:
        dlg.close()

    desc_fixed = PlanDescriptor(
        plan_number="02",
        plan_title="Fixed Cores Plan",
        geometry_number="01",
        flow_number="03",
        is_steady=True,
        configured_cores=4,
    )
    dlg_fixed = PlanQaDialog(
        PlanJob(descriptor=desc_fixed, state=PlanState.PENDING),
        is_metric=False,
        max_vol_warn=1.0,
        max_wsel_warn=0.10,
    )
    try:
        meta = dlg_fixed.meta_label.text()
        assert "g01 / f03" in meta
        assert "Source plan cores: 4" in meta
    finally:
        dlg_fixed.close()


# ---------------------------------------------------------------------------
# HDF row labeling across execution states
# ---------------------------------------------------------------------------


@pytest.mark.gui
def test_qa_dialog_hdf_labeling_completed_uses_only_qa_output_hdf(
    qapp, tmp_path: Path
) -> None:
    src_dir = tmp_path / "source"
    out_dir = tmp_path / "dest"
    src_dir.mkdir()
    out_dir.mkdir()
    src_hdf = src_dir / "Model.p01.hdf"
    out_hdf = out_dir / "Model.p01.hdf"
    src_hdf.write_bytes(b"old")
    out_hdf.write_bytes(b"new")

    desc = PlanDescriptor(plan_number="01", plan_title="Completed", hdf_file=src_hdf)

    # Actual run output HDF -> labeled "Output HDF" pointing to out_dir
    job_ok = PlanJob(
        descriptor=desc,
        state=PlanState.COMPLETED,
        qa=PlanQaMetrics(completion_verified=True, output_hdf=out_hdf),
    )
    dlg_ok = PlanQaDialog(job_ok, is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.10)
    try:
        texts = _all_label_texts(dlg_ok)
        assert f"Output HDF: {out_hdf.name}" in texts
        assert str(out_dir) in texts
        assert str(src_dir) not in texts
        assert _open_folder_button(dlg_ok).isEnabled() is True
    finally:
        dlg_ok.close()

    # Completed without qa.output_hdf must NOT fall back to old desc.hdf_file
    job_no_out = PlanJob(
        descriptor=desc,
        state=PlanState.COMPLETED_WITH_WARNINGS,
        qa=PlanQaMetrics(completion_verified=True, output_hdf=None),
    )
    dlg_no_out = PlanQaDialog(job_no_out, is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.10)
    try:
        texts = _all_label_texts(dlg_no_out)
        assert "Output HDF: None" in texts
        assert str(src_dir) not in texts
        assert _open_folder_button(dlg_no_out).isEnabled() is False
    finally:
        dlg_no_out.close()


@pytest.mark.gui
@pytest.mark.parametrize("state", [PlanState.PENDING, PlanState.QUEUED, PlanState.SKIPPED])
def test_qa_dialog_hdf_labeling_pending_and_smart_skip_use_source_hdf(
    qapp, tmp_path: Path, state: PlanState
) -> None:
    src_dir = tmp_path / "source"
    src_dir.mkdir()
    src_hdf = src_dir / "Model.p01.hdf"
    src_hdf.write_bytes(b"existing")

    desc = PlanDescriptor(
        plan_number="01",
        plan_title="Existing Source",
        hdf_file=src_hdf,
        existing_status=ExistingResultStatus.COMPLETE,
    )
    qa = PlanQaMetrics(
        completion_verified=(state is PlanState.SKIPPED),
        output_hdf=src_hdf if state is PlanState.SKIPPED else None,
    )
    dlg = PlanQaDialog(
        PlanJob(descriptor=desc, state=state, qa=qa),
        is_metric=False,
        max_vol_warn=1.0,
        max_wsel_warn=0.10,
    )
    try:
        texts = _all_label_texts(dlg)
        assert f"Source HDF: {src_hdf.name}" in texts
        assert str(src_dir) in texts
        assert not any(text.startswith("Output HDF:") for text in texts)
        assert _open_folder_button(dlg).isEnabled() is True
    finally:
        dlg.close()


@pytest.mark.gui
def test_qa_dialog_pending_without_hdf_shows_none(qapp) -> None:
    desc = PlanDescriptor(plan_number="01", plan_title="Fresh Plan", hdf_file=None)
    dlg = PlanQaDialog(
        PlanJob(descriptor=desc, state=PlanState.PENDING),
        is_metric=False,
        max_vol_warn=1.0,
        max_wsel_warn=0.10,
    )
    try:
        assert "Output HDF: None" in _all_label_texts(dlg)
        assert _open_folder_button(dlg).isEnabled() is False
    finally:
        dlg.close()


@pytest.mark.gui
@pytest.mark.parametrize(
    "state",
    [
        PlanState.FAILED,
        PlanState.CANCELLED,
        PlanState.PREPROCESSING,
        PlanState.STAGING,
        PlanState.RUNNING,
        PlanState.VERIFYING,
        PlanState.CONSOLIDATING,
    ],
)
def test_qa_dialog_never_shows_old_source_hdf_for_failed_cancelled_or_running(
    qapp, tmp_path: Path, state: PlanState
) -> None:
    src_dir = tmp_path / "old_source"
    src_dir.mkdir()
    old_hdf = src_dir / "Model.p01.hdf"
    old_hdf.write_bytes(b"stale-source")

    desc = PlanDescriptor(
        plan_number="01",
        plan_title="In-Flight Or Failed",
        hdf_file=old_hdf,
        existing_status=ExistingResultStatus.STALE,
    )
    dlg = PlanQaDialog(
        PlanJob(descriptor=desc, state=state, qa=PlanQaMetrics(completion_verified=False)),
        is_metric=False,
        max_vol_warn=1.0,
        max_wsel_warn=0.10,
    )
    try:
        texts = _all_label_texts(dlg)
        assert "Output HDF: None" in texts
        assert str(src_dir) not in texts
        assert f"Output HDF: {old_hdf.name}" not in texts
        assert f"Source HDF: {old_hdf.name}" not in texts
        assert _open_folder_button(dlg).isEnabled() is False
    finally:
        dlg.close()


@pytest.mark.gui
def test_qa_dialog_failed_with_incomplete_hdf_labels_diagnostic_hdf(
    qapp, tmp_path: Path
) -> None:
    src_dir = tmp_path / "source"
    worker_dir = tmp_path / "failed_worker_p01"
    src_dir.mkdir()
    worker_dir.mkdir()
    old_src_hdf = src_dir / "Model.p01.hdf"
    old_src_hdf.write_bytes(b"old-source")
    diag_hdf = worker_dir / "Model.p01.hdf"
    diag_hdf.write_bytes(b"incomplete-run")

    desc = PlanDescriptor(
        plan_number="01",
        plan_title="Unstable Run",
        plan_file=src_dir / "Model.p01",
        hdf_file=old_src_hdf,
    )

    # Case 1: Incomplete HDF discovered inside retained_worker_dir
    job_retained = PlanJob(
        descriptor=desc,
        state=PlanState.FAILED,
        qa=PlanQaMetrics(
            completion_verified=False,
            output_hdf=None,
            retained_worker_dir=worker_dir,
            error_count=1,
            summary_message="Solver diverged",
        ),
    )
    dlg_retained = PlanQaDialog(job_retained, is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.10)
    try:
        texts = _all_label_texts(dlg_retained)
        assert f"Diagnostic HDF: {diag_hdf.name}" in texts
        assert str(worker_dir) in texts
        assert str(src_dir) not in texts
        assert not any(text.startswith("Output HDF:") for text in texts)
        assert _open_folder_button(dlg_retained).isEnabled() is True
    finally:
        dlg_retained.close()

    # Case 2: Incomplete HDF explicitly attached to qa.output_hdf on FAILED
    job_explicit = PlanJob(
        descriptor=desc,
        state=PlanState.FAILED,
        qa=PlanQaMetrics(completion_verified=False, output_hdf=diag_hdf, error_count=1),
    )
    dlg_explicit = PlanQaDialog(job_explicit, is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.10)
    try:
        texts = _all_label_texts(dlg_explicit)
        assert f"Diagnostic HDF: {diag_hdf.name}" in texts
        assert str(src_dir) not in texts
    finally:
        dlg_explicit.close()


# ---------------------------------------------------------------------------
# PlainText rendering on external-text labels
# ---------------------------------------------------------------------------


@pytest.mark.gui
def test_qa_dialog_uses_plain_text_for_external_labels(qapp) -> None:
    out_dir = Path("C:/models/dir_with_<b>tag</b> & more")
    out_hdf = out_dir / "Model.p01.hdf"

    desc = PlanDescriptor(
        plan_number="01",
        plan_title="<b>100-yr</b> & <script>alert(1)</script>",
        short_id="<i>S01</i>",
        geometry_number="01",
        flow_number="01",
    )
    diag_msg = "Failed: WSEL < 0.0 at <a href='x'>cell 42</a> & halted"
    job = PlanJob(
        descriptor=desc,
        state=PlanState.COMPLETED_WITH_WARNINGS,
        qa=PlanQaMetrics(
            completion_verified=True,
            output_hdf=out_hdf,
            summary_message=diag_msg,
            compute_messages_tail=["Line 1: <tag> literal"],
        ),
    )
    dlg = PlanQaDialog(job, is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.10)
    try:
        assert "p01" in dlg.windowTitle()
        assert dlg.title_label.textFormat() is Qt.TextFormat.PlainText
        assert "<b>100-yr</b> & <script>alert(1)</script>" in dlg.title_label.text()

        assert dlg.meta_label.textFormat() is Qt.TextFormat.PlainText
        assert "<i>S01</i>" in dlg.meta_label.text()

        assert dlg.summary_label.textFormat() is Qt.TextFormat.PlainText
        assert dlg.summary_label.text() == diag_msg

        path_labels = [
            lbl
            for lbl in dlg.findChildren(QLabel)
            if out_hdf.name in lbl.text() or str(out_dir) in lbl.text()
        ]
        assert len(path_labels) >= 2
        assert all(lbl.textFormat() is Qt.TextFormat.PlainText for lbl in path_labels)

        assert dlg.copy_msgs_btn.text() == "Copy Messages"
        assert "Line 1: <tag> literal" in dlg.messages_edit.toPlainText()
    finally:
        dlg.close()


def _wait_for(predicate) -> None:
    deadline = monotonic() + 5
    while not predicate():
        assert monotonic() < deadline, "Timed out waiting for Qt details worker"
        QTest.qWait(10)


@pytest.mark.gui
@pytest.mark.parametrize("state", [PlanState.PENDING, PlanState.COMPLETED, PlanState.FAILED])
def test_load_details_shows_selected_hdf_log_volume_and_runtime(
    qapp, tmp_path: Path, state: PlanState
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    selected = source if state is PlanState.PENDING else tmp_path
    hdf = selected / "Model.p01.hdf"
    log = "First <tag> line\n" + ("some computation output\n" * 3000) + "Final line\n"
    with h5py.File(hdf, "w") as handle:
        summary = handle.create_group("Results/Summary")
        summary["Compute Messages (text)"] = log
        summary["Compute Processes"] = np.array(
            [(b"Preprocessing Geometry", 1.5), (b"Unsteady Flow Computations", 70.0),
             (b"Post Processor", 0.25)],
            dtype=[("Process", "S32"), ("Compute Time (s)", "f8")],
        )
        unsteady = handle.create_group("Results/Unsteady/Summary")
        unsteady.attrs.update({"Maximum WSEL Error": 0.01855291, "Maximum Iterations": 13})
        volume = unsteady.create_group("Volume Accounting")
        volume.attrs.update({"Error Percent": 2.59e-6, "Vol Accounting in": "Acre Feet"})

    source_hdf = source / hdf.name
    if selected != source:
        source_hdf.write_bytes(b"stale source")
    qa = PlanQaMetrics(compute_messages_tail=["Saved tail"])
    if state is PlanState.COMPLETED:
        qa.output_hdf = hdf
    if state is PlanState.FAILED:
        qa.retained_worker_dir = selected
    job = PlanJob(
        PlanDescriptor(plan_number="01", plan_file=source / "Model.p01", hdf_file=source_hdf),
        state=state, qa=qa,
    )
    dlg = PlanQaDialog(job, is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.1)
    try:
        assert dlg.messages_edit.toPlainText() == "Saved tail"
        assert dlg.full_messages_edit.toPlainText() == ""
        dlg.tabs.setCurrentIndex(1)
        dlg.load_details_btn.click()
        _wait_for(dlg.load_details_btn.isEnabled)
        assert str(hdf) in dlg.log_source.text()
        assert dlg.full_messages_edit.toPlainText().startswith("First <tag> line")
        assert dlg.next_log_btn.isEnabled()
        dlg.next_log_btn.click()
        assert dlg.full_messages_edit.toPlainText().endswith("Final line\n")
        dlg.copy_full_log_btn.click()
        assert qapp.clipboard().text() == log
        assert dlg.messages_edit.toPlainText() == "Saved tail"
        assert dlg.volume_table.item(0, 1).text() == "0.000003"
        runtime = {
            dlg.runtime_table.item(i, 0).text(): dlg.runtime_table.item(i, 1).text()
            for i in range(dlg.runtime_table.rowCount())
        }
        assert runtime["Geometry preprocessor"] == "1.5 s"
        assert runtime["Unsteady flow"] == "70 s"
        assert runtime["Post-processing"] == "0.25 s"
        assert runtime["Maximum WSEL Error"] == "0.018553"
        assert runtime["Maximum Iterations"] == "13"
    finally:
        dlg.close()


@pytest.mark.gui
@pytest.mark.parametrize("corrupt_hdf", [False, True])
def test_failed_details_fall_back_to_only_this_plans_retained_text_log(
    qapp, tmp_path: Path, corrupt_hdf: bool
) -> None:
    if corrupt_hdf:
        (tmp_path / "Model.p01.hdf").write_bytes(b"broken HDF")
    (tmp_path / "Model.p02.computeMsgs.txt").write_text("Wrong plan\n", encoding="utf-8")
    (tmp_path / "Other.p01.computeMsgs.txt").write_text("Wrong project\n", encoding="utf-8")
    (tmp_path / "Model.p01.computeMsgs.txt").write_bytes(b"Bad binary\0\0")
    (tmp_path / "Model.bco01").write_text("Solver failed: WSEL < 0\n", encoding="utf-16")
    dlg = PlanQaDialog(
        PlanJob(
            PlanDescriptor(plan_number="01", plan_file=Path("Model.p01")),
            state=PlanState.FAILED,
            qa=PlanQaMetrics(retained_worker_dir=tmp_path, summary_message="Run failed"),
        ),
        is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.1,
    )
    try:
        dlg.load_details_btn.click()
        _wait_for(dlg.load_details_btn.isEnabled)
        assert dlg.full_messages_edit.toPlainText() == "Solver failed: WSEL < 0\n"
        assert "Model.bco01" in dlg.log_source.text()
        assert "binary data" in dlg.details_status.text()
        if corrupt_hdf:
            assert "Could not read HDF" in dlg.details_status.text()
        assert dlg.summary_label.text() == "Run failed"
    finally:
        dlg.close()


@pytest.mark.gui
@pytest.mark.parametrize("action", ["cancel", "close", "destroy"])
def test_details_cancel_or_close_while_worker_is_busy(
    qapp, tmp_path: Path, monkeypatch, action: str
) -> None:
    started = Event()
    finish = Event()
    observed_cancel = Event()

    def delayed_load(hdf_path, *, cancel, **kwargs):
        started.set()
        if finish.wait(5) and cancel.is_set():
            observed_cancel.set()
        return load_qa_details(hdf_path, cancel=cancel, **kwargs)

    monkeypatch.setattr("ras_parallel_runner.ui.qa_dialog.load_qa_details", delayed_load)
    dlg = PlanQaDialog(
        PlanJob(PlanDescriptor(plan_number="01", hdf_file=tmp_path / "Model.p01.hdf")),
        is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.1,
    )
    dlg.show()
    try:
        dlg.load_details_btn.click()
        _wait_for(started.is_set)
        assert not dlg.load_details_btn.isEnabled()
        if action == "close":
            dlg.close()
            assert not dlg.isVisible()
        elif action == "destroy":
            dlg.deleteLater()
        else:
            dlg.cancel_details_btn.click()
            assert "Cancelling" in dlg.details_status.text()
        if action == "destroy":
            _wait_for(dlg._details_cancel.is_set)
        finish.set()
        _wait_for(observed_cancel.is_set)
        if action == "cancel":
            _wait_for(dlg.load_details_btn.isEnabled)
            assert dlg.details_status.text() == "Details load cancelled."
            assert dlg.full_messages_edit.toPlainText() == ""
    finally:
        finish.set()
        assert QThreadPool.globalInstance().waitForDone(5000)
        if action == "cancel":
            dlg.close()


@pytest.mark.gui
@pytest.mark.parametrize(
    ("value", "is_metric", "expected"),
    [
        (0.0, False, "0.000000 ft"),
        (-0.0, True, "0.000000 m"),
        (0.00999765, False, "0.009998 ft"),
        (-0.055, True, "-0.055000 m"),
        (1e-5, False, "0.000010 ft"),
        (-1e-8, True, "0.000000 m"),
    ],
)
def test_wsel_precision_consistent_across_qa_cell_tooltip_and_dialog(
    qapp, value: float, is_metric: bool, expected: str
) -> None:
    desc = PlanDescriptor(plan_number="01", plan_title="WSEL Precision")
    qa = PlanQaMetrics(completion_verified=True, volume_error_pct=0.0, max_wsel_error=value)
    job = PlanJob(descriptor=desc, state=PlanState.COMPLETED_WITH_WARNINGS, qa=qa)

    # Table cell formatting when value exceeds threshold
    if value != 0.0:
        cell = format_qa_cell(job, is_metric=is_metric, max_vol_warn=1.0, max_wsel_warn=0.0)
        assert cell == f"WSEL {expected}"

    # Table tooltip formatting
    model = PlanTableModel()
    model.set_plans([desc], is_metric=is_metric, max_vol_warn=1.0, max_wsel_warn=0.0)
    model_job = model.job_for_plan("01")
    assert model_job is not None
    model_job.state = PlanState.COMPLETED_WITH_WARNINGS
    model_job.qa = qa
    tooltip = model.data(
        model.index(0, PlanTableModel.COL_QA), Qt.ItemDataRole.ToolTipRole
    )
    assert f"Max WSEL Err {expected}" in tooltip

    # QA dialog metric card formatting
    dlg = PlanQaDialog(job, is_metric=is_metric, max_vol_warn=1.0, max_wsel_warn=0.0)
    try:
        assert expected in _all_label_texts(dlg)
    finally:
        dlg.close()
