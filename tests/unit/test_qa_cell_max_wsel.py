"""Focused unit tests for 2D cell-level max WSEL error extraction and QA dialog display."""

from __future__ import annotations

from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event
from time import monotonic

import h5py
import numpy as np
import pytest
from PySide6.QtTest import QTest

from ras_parallel_runner.engine import qa_details as qa_details_mod
from ras_parallel_runner.engine.hdf_qa import classify_qa, inspect_hdf
from ras_parallel_runner.engine.qa_details import (
    _CELL_MAX_WSEL_ERROR_KEY,
    _CELL_MAX_WSEL_ERROR_LOCATION_KEY,
    load_qa_details,
)
from ras_parallel_runner.models import (
    BatchConfig,
    PlanDescriptor,
    PlanJob,
    PlanQaMetrics,
    PlanState,
)
from ras_parallel_runner.ui.qa_dialog import PlanQaDialog

_SUMMARY_2D_BASE = (
    "Results/Unsteady/Output/Output Blocks/Base Output/Summary Output/2D Flow Areas"
)
_CELL_MAX_VAR = "Cell Maximum Water Surface Error"


def _wait_for(predicate, *, timeout: float = 5.0) -> None:
    deadline = monotonic() + timeout
    while not predicate():
        assert monotonic() < deadline
        QTest.qWait(10)


def _create_base_hdf(
    path: Path,
    *,
    plan_max_wsel_error: float = 0.0,
    start_time: str | None = "01Jan2024 00:00:00",
    units_system: str | None = None,
) -> h5py.File:
    handle = h5py.File(path, "w")
    if units_system is not None:
        handle.attrs["Units System"] = np.bytes_(units_system)
    if start_time is not None:
        plan_info = handle.create_group("Plan Data/Plan Information")
        plan_info.attrs["Simulation Start Time"] = np.bytes_(start_time)
    summary = handle.create_group("Results/Summary")
    summary["Compute Messages (text)"] = "Complete Process\n"
    unsteady = handle.create_group("Results/Unsteady/Summary")
    unsteady.attrs["Maximum WSEL Error"] = plan_max_wsel_error
    return handle


def _write_2d_areas(
    handle: h5py.File,
    areas: list[tuple[str, int | None, np.ndarray, str | None, tuple[str, str] | None]],
) -> None:
    geom_rows = [
        (name.encode("utf-8"), cell_count)
        for name, cell_count, _, _, _ in areas
        if cell_count is not None
    ]
    if geom_rows:
        geom_group = handle.create_group("Geometry/2D Flow Areas")
        geom_group.create_dataset(
            "Attributes",
            data=np.array(geom_rows, dtype=[("Name", "S64"), ("Cell Count", "<i4")]),
        )
    for name, _, data, unit, units_per_row in areas:
        mesh_group = handle.create_group(f"{_SUMMARY_2D_BASE}/{name}")
        ds = mesh_group.create_dataset(_CELL_MAX_VAR, data=data)
        if unit is not None:
            ds.attrs["Units"] = np.bytes_(unit)
        if units_per_row is not None:
            ds.attrs["Units per row"] = np.array(
                [item.encode("utf-8") for item in units_per_row],
                dtype="S16",
            )


def _load(hdf_path: Path, *, cancel: Event | None = None):
    return load_qa_details(
        hdf_path,
        retained_worker_dir=None,
        plan_number="01",
        project_stem=hdf_path.stem,
        cancel=cancel or Event(),
    )


def test_load_qa_details_extracts_2d_cell_max_across_areas_excluding_ghosts_and_nans(
    tmp_path: Path,
) -> None:
    hdf = tmp_path / "Model.p01.hdf"
    with _create_base_hdf(hdf, plan_max_wsel_error=0.0) as handle:
        _write_2d_areas(
            handle,
            [
                (
                    "Area A",
                    2,
                    np.array([[0.001, 0.005, 99.0], [0.0, 0.25, 0.5]], dtype="f8"),
                    "ft",
                    ("ft", "days"),
                ),
                (
                    "Area B",
                    3,
                    np.array(
                        [[np.nan, 0.0099976500496, 0.002, 50.0], [0.0, 0.5, 0.75, 1.0]],
                        dtype="f8",
                    ),
                    "ft",
                    ("ft", "days"),
                ),
            ],
        )

    details = _load(hdf)
    diag = dict(details.diagnostics)
    assert diag["Maximum WSEL Error"] == "0.000000"
    assert diag[_CELL_MAX_WSEL_ERROR_KEY] == "0.009998 ft"
    assert diag[_CELL_MAX_WSEL_ERROR_LOCATION_KEY] == "Area B · cell 1 · 2024-01-01 12:00:00"
    assert details.notes == ()


@pytest.mark.parametrize(
    ("ds_unit", "units_system", "expected_value"),
    [
        ("m", None, "0.012346 m"),
        (None, "SI Units", "0.012346 m"),
        (None, "US Customary", "0.012346 ft"),
        (None, None, "0.012346"),
    ],
)
def test_load_qa_details_handles_units_and_six_decimal_places(
    tmp_path: Path,
    ds_unit: str | None,
    units_system: str | None,
    expected_value: str,
) -> None:
    hdf = tmp_path / "Units.p01.hdf"
    with _create_base_hdf(hdf, units_system=units_system) as handle:
        _write_2d_areas(
            handle,
            [
                (
                    "MainMesh",
                    2,
                    np.array([[0.004, 0.0123456789], [0.0, 0.125]], dtype="f8"),
                    ds_unit,
                    None,
                ),
            ],
        )

    details = _load(hdf)
    diag = dict(details.diagnostics)
    assert diag[_CELL_MAX_WSEL_ERROR_KEY] == expected_value
    assert diag[_CELL_MAX_WSEL_ERROR_LOCATION_KEY] == "MainMesh · cell 1 · 2024-01-01 03:00:00"


def test_load_qa_details_handles_1d_only_hdf_without_2d_summary(tmp_path: Path) -> None:
    hdf = tmp_path / "OneD.p01.hdf"
    with _create_base_hdf(hdf, plan_max_wsel_error=0.025):
        pass

    details = _load(hdf)
    diag = dict(details.diagnostics)
    assert diag["Maximum WSEL Error"] == "0.025000"
    assert _CELL_MAX_WSEL_ERROR_KEY not in diag
    assert _CELL_MAX_WSEL_ERROR_LOCATION_KEY not in diag
    assert details.notes == ()


def test_load_qa_details_handles_1d_summary_dataset_and_missing_start_time(
    tmp_path: Path,
) -> None:
    hdf_1d_ds = tmp_path / "NoTimeRow.p01.hdf"
    with _create_base_hdf(hdf_1d_ds) as handle:
        _write_2d_areas(
            handle,
            [
                (
                    "Mesh1",
                    3,
                    np.array([0.001, 0.002, 0.007654321, 88.0], dtype="f8"),
                    "ft",
                    None,
                ),
            ],
        )

    details_1d_ds = _load(hdf_1d_ds)
    diag_1d_ds = dict(details_1d_ds.diagnostics)
    assert diag_1d_ds[_CELL_MAX_WSEL_ERROR_KEY] == "0.007654 ft"
    assert diag_1d_ds[_CELL_MAX_WSEL_ERROR_LOCATION_KEY] == "Mesh1 · cell 2"
    assert details_1d_ds.notes == ()

    hdf_no_start = tmp_path / "NoStartTime.p01.hdf"
    with _create_base_hdf(hdf_no_start, start_time=None) as handle:
        _write_2d_areas(
            handle,
            [
                (
                    "MeshNoStart",
                    2,
                    np.array([[0.001, 0.0087654321, 77.0], [0.0, 0.5, 1.0]], dtype="f8"),
                    "m",
                    ("m", "days"),
                ),
            ],
        )

    details_no_start = _load(hdf_no_start)
    diag_no_start = dict(details_no_start.diagnostics)
    assert diag_no_start[_CELL_MAX_WSEL_ERROR_KEY] == "0.008765 m"
    assert diag_no_start[_CELL_MAX_WSEL_ERROR_LOCATION_KEY] == "MeshNoStart · cell 1"
    assert details_no_start.notes == ()


@pytest.mark.parametrize(
    ("cell_count", "data"),
    [
        (2, np.array([[np.nan, np.inf, 42.0], [0.0, 0.5, 1.0]], dtype="f8")),
        (0, np.array([[12.0, 34.0], [0.0, 0.5]], dtype="f8")),
        (0, np.empty((2, 0), dtype="f8")),
    ],
)
def test_load_qa_details_ignores_unavailable_empty_or_nonfinite_2d_cells(
    tmp_path: Path, cell_count: int, data: np.ndarray
) -> None:
    hdf = tmp_path / "Unavailable.p01.hdf"
    with _create_base_hdf(hdf) as handle:
        _write_2d_areas(handle, [("EmptyMesh", cell_count, data, "ft", ("ft", "days"))])

    details = _load(hdf)
    diag = dict(details.diagnostics)
    assert _CELL_MAX_WSEL_ERROR_KEY not in diag
    assert _CELL_MAX_WSEL_ERROR_LOCATION_KEY not in diag
    assert details.notes == ()


@pytest.mark.parametrize(
    "bad_data",
    [
        np.zeros((3, 4), dtype="f8"),
        np.array([b"bad", b"data"], dtype="S8"),
    ],
)
def test_load_qa_details_records_note_on_malformed_2d_dataset_without_breaking_other_sections(
    tmp_path: Path, bad_data: np.ndarray
) -> None:
    hdf = tmp_path / "Malformed.p01.hdf"
    with _create_base_hdf(hdf, plan_max_wsel_error=0.05) as handle:
        _write_2d_areas(handle, [("BrokenMesh", 2, bad_data, "ft", None)])

    details = _load(hdf)
    diag = dict(details.diagnostics)
    assert diag["Maximum WSEL Error"] == "0.050000"
    assert _CELL_MAX_WSEL_ERROR_KEY not in diag
    assert details.messages == "Complete Process\n"
    assert any("Could not read 2D cell max WSEL error" in note for note in details.notes)


def test_chunked_fallback_matches_ras_commander_and_respects_hours_and_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hdf = tmp_path / "Chunked.p01.hdf"
    with _create_base_hdf(hdf) as handle:
        _write_2d_areas(
            handle,
            [
                (
                    "LargeMesh",
                    6,
                    np.array(
                        [
                            [0.001, np.nan, 0.004, 0.0099976500496, 0.002, 0.003, 99.0],
                            [0.0, 1.0, 2.0, 6.0, 4.0, 5.0, 7.0],
                        ],
                        dtype="f8",
                    ),
                    "ft",
                    ("ft", "hours"),
                ),
            ],
        )

    monkeypatch.setattr(qa_details_mod, "_MAX_IN_MEMORY_SUMMARY_CELLS", 2)
    monkeypatch.setattr(qa_details_mod, "_SUMMARY_CHUNK_SIZE", 2)

    details = _load(hdf)
    diag = dict(details.diagnostics)
    assert diag[_CELL_MAX_WSEL_ERROR_KEY] == "0.009998 ft"
    assert diag[_CELL_MAX_WSEL_ERROR_LOCATION_KEY] == "LargeMesh · cell 3 · 2024-01-01 06:00:00"

    cancel = Event()
    cancel.set()
    with pytest.raises(CancelledError):
        _load(hdf, cancel=cancel)


@pytest.mark.gui
def test_qa_dialog_displays_2d_cell_max_distinct_from_plan_max_with_tooltip(
    qapp, tmp_path: Path
) -> None:
    hdf = tmp_path / "Model.p01.hdf"
    with _create_base_hdf(hdf, plan_max_wsel_error=0.0) as handle:
        _write_2d_areas(
            handle,
            [
                (
                    "Basin 2D",
                    3,
                    np.array(
                        [[0.001, 0.0099976500496, 0.002, 80.0], [0.0, 0.5, 0.75, 1.0]],
                        dtype="f8",
                    ),
                    "ft",
                    ("ft", "days"),
                ),
            ],
        )

    job = PlanJob(
        descriptor=PlanDescriptor(
            plan_number="01",
            plan_title="2D Rain-on-Grid",
            plan_file=tmp_path / "Model.p01",
            hdf_file=hdf,
        ),
        state=PlanState.COMPLETED,
        qa=PlanQaMetrics(
            completion_verified=True,
            max_wsel_error=0.0,
            output_hdf=hdf,
        ),
    )
    dlg = PlanQaDialog(job, is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.1)
    try:
        # Before on-demand load, 2D cell max line is hidden and plan summary is unchanged.
        assert dlg.cell_max_wsel_label.isHidden()
        assert "Verified 'Complete Process'" in dlg.summary_label.text()

        dlg.load_details_btn.click()
        _wait_for(dlg.load_details_btn.isEnabled)

        assert not dlg.cell_max_wsel_label.isHidden()
        assert dlg.cell_max_wsel_label.text() == "2D cell max: 0.009998 ft"
        tooltip = dlg.cell_max_wsel_label.toolTip()
        assert "0.009998 ft" in tooltip
        assert "Basin 2D" in tooltip
        assert "cell 1" in tooltip
        assert "2024-01-01 12:00:00" in tooltip
        assert dlg._wsel_metric_cell.toolTip() == tooltip

        runtime = {
            dlg.runtime_table.item(i, 0).text(): dlg.runtime_table.item(i, 1).text()
            for i in range(dlg.runtime_table.rowCount())
        }
        assert runtime["Maximum WSEL Error"] == "0.000000"
        assert runtime[_CELL_MAX_WSEL_ERROR_KEY] == "0.009998 ft"
        assert runtime[_CELL_MAX_WSEL_ERROR_LOCATION_KEY] == (
            "Basin 2D · cell 1 · 2024-01-01 12:00:00"
        )
    finally:
        dlg.close()


@pytest.mark.gui
def test_qa_dialog_keeps_2d_cell_max_hidden_for_1d_and_respects_metric_units(
    qapp, tmp_path: Path
) -> None:
    hdf_1d = tmp_path / "OneD.p01.hdf"
    with _create_base_hdf(hdf_1d, plan_max_wsel_error=0.02):
        pass

    job_1d = PlanJob(
        descriptor=PlanDescriptor(plan_number="01", hdf_file=hdf_1d),
        state=PlanState.COMPLETED,
        qa=PlanQaMetrics(completion_verified=True, max_wsel_error=0.02, output_hdf=hdf_1d),
    )
    dlg_1d = PlanQaDialog(job_1d, is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.1)
    try:
        dlg_1d.load_details_btn.click()
        _wait_for(dlg_1d.load_details_btn.isEnabled)
        assert dlg_1d.cell_max_wsel_label.isHidden()
        assert dlg_1d.cell_max_wsel_label.toolTip() == ""
    finally:
        dlg_1d.close()

    hdf_unitless = tmp_path / "MetricUnitless.p01.hdf"
    with _create_base_hdf(hdf_unitless, plan_max_wsel_error=0.0) as handle:
        _write_2d_areas(
            handle,
            [
                (
                    "MetricArea",
                    2,
                    np.array([[0.001, 0.00543211], [0.0, 0.25]], dtype="f8"),
                    None,
                    None,
                ),
            ],
        )

    job_m = PlanJob(
        descriptor=PlanDescriptor(plan_number="01", hdf_file=hdf_unitless),
        state=PlanState.COMPLETED,
        qa=PlanQaMetrics(completion_verified=True, max_wsel_error=0.0, output_hdf=hdf_unitless),
    )
    dlg_m = PlanQaDialog(job_m, is_metric=True, max_vol_warn=1.0, max_wsel_warn=0.03)
    try:
        dlg_m.load_details_btn.click()
        _wait_for(dlg_m.load_details_btn.isEnabled)
        assert not dlg_m.cell_max_wsel_label.isHidden()
        assert dlg_m.cell_max_wsel_label.text() == "2D cell max: 0.005432 m"
    finally:
        dlg_m.close()


@pytest.mark.gui
def test_2d_cell_max_preserves_plan_wsel_and_qa_classification_with_fixed_decimals(
    qapp, tmp_path: Path
) -> None:
    hdf = tmp_path / "NoQaChange.p01.hdf"
    with _create_base_hdf(hdf, plan_max_wsel_error=0.0) as handle:
        _write_2d_areas(
            handle,
            [
                (
                    "Basin 2D",
                    2,
                    np.array([[0.0, 0.5, 99.0], [0.0, 0.5, 1.0]], dtype="f8"),
                    "ft",
                    ("ft", "days"),
                ),
            ],
        )

    config = BatchConfig(
        project_prj=tmp_path / "NoQaChange.prj",
        ras_exe=tmp_path / "Ras.exe",
        ras_version="6.6",
        selected_plans=["01"],
        max_workers=1,
        num_cores=1,
        max_vol_error_pct_warn=1.0,
        max_wsel_error_warn=0.1,
    )
    metrics = inspect_hdf(hdf, max_vol_error_pct_warn=1.0, max_wsel_error_warn=0.1)
    assert metrics.max_wsel_error == 0.0
    assert classify_qa(metrics, config) is PlanState.COMPLETED

    metrics.output_hdf = hdf
    job = PlanJob(
        descriptor=PlanDescriptor(plan_number="01", hdf_file=hdf),
        state=PlanState.COMPLETED,
        qa=metrics,
    )
    dlg = PlanQaDialog(job, is_metric=False, max_vol_warn=1.0, max_wsel_warn=0.1)
    try:
        dlg.load_details_btn.click()
        _wait_for(dlg.load_details_btn.isEnabled)
        label_cls = type(dlg.cell_max_wsel_label)
        assert any(
            lbl.text() == "0.000000 ft" for lbl in dlg._wsel_metric_cell.findChildren(label_cls)
        )
        assert dlg.cell_max_wsel_label.text() == "2D cell max: 0.500000 ft"
        runtime = {
            dlg.runtime_table.item(i, 0).text(): dlg.runtime_table.item(i, 1).text()
            for i in range(dlg.runtime_table.rowCount())
        }
        assert runtime["Maximum WSEL Error"] == "0.000000"
        assert runtime[_CELL_MAX_WSEL_ERROR_KEY] == "0.500000 ft"
        assert runtime[_CELL_MAX_WSEL_ERROR_LOCATION_KEY] == (
            "Basin 2D · cell 1 · 2024-01-01 12:00:00"
        )
    finally:
        dlg.close()

    hdf_zero = tmp_path / "ZeroCellMax.p01.hdf"
    with _create_base_hdf(hdf_zero, plan_max_wsel_error=0.0) as handle:
        _write_2d_areas(
            handle,
            [("ZeroMesh", 2, np.array([[0.0, -0.0], [0.0, 0.25]], dtype="f8"), "m", ("m", "days"))],
        )
    zero_diag = dict(_load(hdf_zero).diagnostics)
    assert zero_diag[_CELL_MAX_WSEL_ERROR_KEY] == "0.000000 m"
