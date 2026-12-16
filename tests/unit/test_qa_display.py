"""Focused regression tests for QA dialog display, HDF labeling, and volume error formatting."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton

from ras_parallel_runner.models import (
    ExistingResultStatus,
    PlanDescriptor,
    PlanJob,
    PlanQaMetrics,
    PlanState,
)
from ras_parallel_runner.ui.formatting import (
    flow_component_tag,
    format_qa_cell,
    format_volume_error,
)
from ras_parallel_runner.ui.plan_table_model import PlanTableModel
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
        (0.0, "0.00%"),
        (-0.0, "0.00%"),
        (0.0010475, "0.001048%"),
        (-0.0010475, "-0.001048%"),
        (0.000404, "0.000404%"),
        (1e-5, "1e-05%"),
        (-5e-6, "-5e-06%"),
        (0.01, "0.01%"),
        (-0.01, "-0.01%"),
        (0.05, "0.05%"),
        (1.75, "1.75%"),
        (-2.345, "-2.35%"),
        (12.3, "12.30%"),
    ],
)
def test_format_volume_error_preserves_small_nonzero_values(
    value: float | None, expected: str
) -> None:
    formatted = format_volume_error(value)
    assert formatted == expected
    if value is not None and value != 0.0 and expected != "--":
        assert formatted not in {"0.00%", "-0.00%"}


def test_format_qa_cell_uses_small_volume_error_formatting() -> None:
    job = PlanJob(
        descriptor=PlanDescriptor(plan_number="01", plan_title="Tiny Threshold"),
        state=PlanState.COMPLETED_WITH_WARNINGS,
        qa=PlanQaMetrics(completion_verified=True, volume_error_pct=0.0010475),
    )
    assert format_qa_cell(job, is_metric=False, max_vol_warn=0.0005) == "Vol 0.001048%"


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
