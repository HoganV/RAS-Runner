"""Unit tests for read-only post-run HDF QA inspection and classification."""

from __future__ import annotations

import hashlib
import logging
import math
from pathlib import Path

import h5py
import numpy as np
import pytest

from ras_parallel_runner.engine.hdf_qa import (
    DEFAULT_TAIL_LINES,
    _inspect_hdf,
    classify_qa,
    inspect_hdf,
)
from ras_parallel_runner.models import BatchConfig, PlanQaMetrics, PlanState


def _make_config(
    tmp_path: Path,
    *,
    max_vol_error_pct_warn: float = 1.0,
    max_wsel_error_warn: float = 0.1,
) -> BatchConfig:
    return BatchConfig(
        project_prj=tmp_path / "Sample.prj",
        ras_exe=tmp_path / "Ras.exe",
        ras_version="6.6",
        selected_plans=["01"],
        max_workers=2,
        num_cores=2,
        max_vol_error_pct_warn=max_vol_error_pct_warn,
        max_wsel_error_warn=max_wsel_error_warn,
    )


def _write_unsteady_hdf(
    hdf_path: Path,
    *,
    messages: str,
    plan_title: str = "100yr Existing",
    geom_ms: float | None = 1500.0,
    unsteady_ms: float | None = 6200.0,
    postprocess_ms: float | None = None,
    complete_ms: float | None = None,
    volume_error_pct: float | None = 0.05,
    max_wsel_error: float | None = 0.02,
    max_iterations: int | None = None,
    include_plan_info: bool = True,
    include_compute_processes: bool = True,
    include_unsteady_summary: bool = True,
    include_volume_accounting: bool = True,
) -> None:
    with h5py.File(hdf_path, "w") as handle:
        if include_plan_info:
            plan_info = handle.create_group("Plan Data/Plan Information")
            plan_info.attrs["Plan Name"] = np.bytes_(plan_title)
            plan_info.attrs["Simulation Start Time"] = np.bytes_("01Jan2025 00:00:00")
            plan_info.attrs["Simulation End Time"] = np.bytes_("01Jan2025 06:00:00")

        summary = handle.create_group("Results/Summary")
        summary.create_dataset("Compute Messages (text)", data=np.bytes_(messages))

        if include_compute_processes:
            rows: list[tuple[bytes, bytes, float]] = []
            if geom_ms is not None:
                rows.append((b"Preprocessing Geometry", b"Sample.g01.hdf", geom_ms))
            if unsteady_ms is not None:
                rows.append((b"Unsteady Flow Computations", b"Sample.p01.hdf", unsteady_ms))
            if postprocess_ms is not None:
                rows.append((b"Post-Processing", b"Sample.p01.hdf", postprocess_ms))
            if complete_ms is not None:
                rows.append((b"Complete Process", b"Sample.p01.hdf", complete_ms))
            if rows:
                dtype = np.dtype(
                    [
                        ("Process", "S48"),
                        ("Filename", "S48"),
                        ("Compute Time (ms)", "<f8"),
                    ]
                )
                summary.create_dataset("Compute Processes", data=np.array(rows, dtype=dtype))

        if include_unsteady_summary:
            unsteady = handle.create_group("Results/Unsteady/Summary")
            if max_wsel_error is not None:
                unsteady.attrs["Maximum WSEL Error"] = float(max_wsel_error)
            if max_iterations is not None:
                unsteady.attrs["Maximum Iterations"] = max_iterations
            if include_volume_accounting:
                vol = unsteady.create_group("Volume Accounting")
                if volume_error_pct is not None:
                    vol.attrs["Error Percent"] = float(volume_error_pct)
                vol.attrs["Vol Accounting in"] = np.bytes_("Acre Feet")


def _write_steady_hdf(
    hdf_path: Path,
    *,
    messages: str = "Steady Flow Computations\nComplete Process\n",
    steady_ms: float = 2400.0,
) -> None:
    with h5py.File(hdf_path, "w") as handle:
        plan_info = handle.create_group("Plan Data/Plan Information")
        plan_info.attrs["Plan Name"] = np.bytes_("Steady Profile")
        plan_info.attrs["Simulation Start Time"] = np.bytes_("01Jan2025 00:00:00")
        plan_info.attrs["Simulation End Time"] = np.bytes_("01Jan2025 00:00:00")

        summary = handle.create_group("Results/Summary")
        summary.create_dataset("Compute Messages (text)", data=np.bytes_(messages))
        dtype = np.dtype(
            [
                ("Process", "S48"),
                ("Filename", "S48"),
                ("Compute Time (ms)", "<f8"),
            ]
        )
        rows = np.array([(b"Steady Flow Computations", b"Sample.p02.hdf", steady_ms)], dtype=dtype)
        summary.create_dataset("Compute Processes", data=rows)

        steady_group = handle.create_group("Results/Steady/Output/Output Blocks/Base Output")
        steady_group.attrs["Flow Type"] = np.bytes_("Steady")


def test_inspect_hdf_complete_unsteady_clean_and_readonly(tmp_path: Path) -> None:
    hdf_path = tmp_path / "Sample.p01.hdf"
    _write_unsteady_hdf(
        hdf_path,
        messages=(
            "Plan: 'Calibration - Squared Error' (Sample.p01)\n"
            "Preprocessing Geometry\n"
            "Unsteady Flow Computations\n"
            "Overall Volume Accounting Error as percentage: 0.05\n"
            "Complete Process\n"
        ),
        geom_ms=1250.0,
        unsteady_ms=4750.0,
        volume_error_pct=0.05,
        max_wsel_error=0.015,
    )
    digest_before = hashlib.sha256(hdf_path.read_bytes()).hexdigest()

    metrics = inspect_hdf(hdf_path)

    assert hashlib.sha256(hdf_path.read_bytes()).hexdigest() == digest_before
    assert metrics.completion_verified is True
    assert metrics.error_count == 0
    assert metrics.warning_count == 0
    assert metrics.volume_error_pct == pytest.approx(0.05)
    assert metrics.max_wsel_error == pytest.approx(0.015)
    assert metrics.geompre_seconds == pytest.approx(1.25)
    assert metrics.solver_seconds == pytest.approx(6.0)
    assert metrics.unsteady_seconds == pytest.approx(4.75)
    assert metrics.postprocess_seconds is None
    assert metrics.max_iterations is None
    assert "Verified Complete Process" in metrics.summary_message
    assert metrics.compute_messages_tail[-1] == "Complete Process"

    assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.COMPLETED


@pytest.mark.parametrize(
    ("plan_filename", "headers", "mismatched_sources"),
    [
        (None, (), ()),
        (b"", (), ()),
        (rb"C:\Staging\STUDY.P01.HDF", (r"d:\Run\study.P01",), ()),
        (b"Study.p02", (), ("@Plan Filename",)),
        (b"AnotherProject.p01", (), ("@Plan Filename",)),
        (None, ("Study.p02",), ("compute header",)),
        (None, ("Study (Updated).p01",), ("compute header",)),
        (b"Study.p01", ("Study.p01", "Study.p02"), ("compute header",)),
        (b"Study.p02", ("Study.p01",), ("@Plan Filename",)),
        (b"Study.p02", ("Study.p03",), ("@Plan Filename", "compute header")),
    ],
)
def test_verify_embedded_plan_identity(
    tmp_path: Path,
    plan_filename: bytes | None,
    headers: tuple[str, ...],
    mismatched_sources: tuple[str, ...],
) -> None:
    path = tmp_path / "Study.p01.hdf"
    messages = "".join(f"Plan: 'Design' ({name})\n" for name in headers)
    _write_unsteady_hdf(path, messages=messages + "Complete Process\n")
    if plan_filename is not None:
        with h5py.File(path, "r+") as handle:
            handle["Plan Data/Plan Information"].attrs["Plan Filename"] = np.bytes_(plan_filename)

    # Inventory and Smart Skip use inspect_hdf; staged verification can also use
    # the variant that suppresses the expected OpenMP warning.
    for metrics in (
        inspect_hdf(path),
        _inspect_hdf(path, ignore_expected_omp_affinity_warning=True),
    ):
        assert metrics.completion_verified is (not mismatched_sources)
        if mismatched_sources:
            assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.FAILED
            assert "plan filename mismatch" in metrics.summary_message
            assert "expected 'Study.p01'" in metrics.summary_message
            assert all(source in metrics.summary_message for source in mismatched_sources)


@pytest.mark.parametrize(
    "diagnostic",
    [
        "",
        "ERROR: Unsteady flow simulation failed to converge\n",
        "ERROR: Plan: 'Design' (Sample (Updated).p01)\n",
        "Plan: 'Design' (Sample (Updated).p01) ERROR: failed (Sample.p01)\n",
        "Plan: 'Design' (Sample (Updated).p01) ERROR: cannot open 'plan' (Sample (Updated).p01)\n",
    ],
)
def test_parenthesized_plan_header_does_not_mask_real_errors(
    tmp_path: Path, diagnostic: str
) -> None:
    path = tmp_path / "Sample (Updated).p01.hdf"
    header = "Plan: 'Calibration - Squared Error' (Sample (Updated).p01)"
    _write_unsteady_hdf(path, messages=f"{header}\n{diagnostic}Complete Process\n")

    metrics = inspect_hdf(path)

    assert metrics.compute_messages_tail[0] == header
    assert metrics.completion_verified is (not diagnostic)
    assert metrics.error_count == bool(diagnostic)
    if diagnostic:
        assert diagnostic.strip() in metrics.summary_message


def test_inspect_hdf_exact_stage_durations_and_iterations(tmp_path: Path) -> None:
    path = tmp_path / "Stages.p01.hdf"
    _write_unsteady_hdf(
        path, messages="Complete Process\n", geom_ms=1500, unsteady_ms=6100,
        postprocess_ms=250, complete_ms=9000, max_iterations=12,
    )
    metrics = inspect_hdf(path)
    assert metrics.solver_seconds == 9.0
    assert metrics.geompre_seconds == 1.5
    assert metrics.unsteady_seconds == 6.1
    assert metrics.postprocess_seconds == 0.25
    assert metrics.max_iterations == 12


def test_inspect_hdf_reads_second_based_process_table_without_plan_metadata(tmp_path: Path) -> None:
    path = tmp_path / "Partial.p01.hdf"
    with h5py.File(path, "w") as handle:
        summary = handle.create_group("Results/Summary")
        summary["Compute Messages (text)"] = [b"First record", b"Complete Process"]
        summary["Compute Processes"] = np.array(
            [(b"Unsteady Flow Computations", 2.5), (b"Post Processor", 0)],
            dtype=[("Process", "S32"), ("Compute Time (s)", "f8")],
        )
        unsteady = handle.create_group("Results/Unsteady/Summary")
        unsteady.attrs["Maximum Iterations"] = 4.5
    metrics = inspect_hdf(path)
    assert metrics.completion_verified
    assert metrics.compute_messages_tail == ["First record", "Complete Process"]
    assert metrics.geompre_seconds is None
    assert metrics.solver_seconds == metrics.unsteady_seconds == 2.5
    assert metrics.postprocess_seconds == 0.0
    assert metrics.max_iterations is None


@pytest.mark.parametrize(
    "bad_line",
    [
        "incomplete process",
        "Incomplete Process",
        "Did not Complete Process",
        "Complete Process failed",
        "Almost Complete Process",
        "Process completed with issues",
    ],
)
def test_inspect_hdf_rejects_misleading_incomplete_phrases(tmp_path: Path, bad_line: str) -> None:
    hdf_path = tmp_path / "Sample.p01.hdf"
    _write_unsteady_hdf(
        hdf_path,
        messages=f"Preprocessing Geometry\nUnsteady Flow Computations\n{bad_line}\n",
    )

    metrics = inspect_hdf(hdf_path)

    assert metrics.completion_verified is False
    assert "Complete Process" in metrics.summary_message
    assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.FAILED


def test_inspect_hdf_complete_marker_with_errors_fails(tmp_path: Path) -> None:
    hdf_path = tmp_path / "Sample.p01.hdf"
    _write_unsteady_hdf(
        hdf_path,
        messages=(
            "Unsteady Flow Computations\n"
            "ERROR: Unsteady flow simulation failed to converge\n"
            "Complete Process\n"
        ),
    )

    metrics = inspect_hdf(hdf_path)

    assert metrics.completion_verified is False
    assert metrics.error_count >= 1
    assert "error" in metrics.summary_message.lower()
    assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.FAILED


def test_inspect_hdf_warnings_and_threshold_breaches(tmp_path: Path) -> None:
    hdf_path = tmp_path / "Sample.p02.hdf"
    _write_unsteady_hdf(
        hdf_path,
        messages=(
            "Unsteady Flow Computations\n"
            "WARNING: Maximum iterations exceeded at cell 42\n"
            "Complete Process\n"
        ),
        volume_error_pct=-2.35,
        max_wsel_error=0.22,
    )

    metrics = inspect_hdf(hdf_path, max_vol_error_pct_warn=1.0, max_wsel_error_warn=0.1)

    assert metrics.completion_verified is True
    assert metrics.error_count == 0
    assert metrics.warning_count >= 1
    assert metrics.volume_error_pct == pytest.approx(-2.35)
    assert metrics.max_wsel_error == pytest.approx(0.22)
    assert "warnings" in metrics.summary_message.lower()
    assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.COMPLETED_WITH_WARNINGS


def test_inspect_hdf_missing_directory_and_corrupt_files(tmp_path: Path) -> None:
    missing = inspect_hdf(tmp_path / "Missing.p01.hdf")
    assert missing.completion_verified is False
    assert missing.error_count == 1
    assert "not found" in missing.summary_message.lower()

    as_dir = tmp_path / "Folder.p01.hdf"
    as_dir.mkdir()
    dir_metrics = inspect_hdf(as_dir)
    assert dir_metrics.completion_verified is False
    assert "not a regular file" in dir_metrics.summary_message.lower()

    corrupt = tmp_path / "Corrupt.p01.hdf"
    corrupt.write_bytes(b"not an hdf5 container at all")
    # Even with a valid sidecar .computeMsgs.txt, corrupt HDF must fail.
    (tmp_path / "Corrupt.p01.computeMsgs.txt").write_text("Complete Process\n", encoding="utf-8")
    corrupt_metrics = inspect_hdf(corrupt)
    assert corrupt_metrics.completion_verified is False
    assert "unreadable" in corrupt_metrics.summary_message.lower()


def test_inspect_hdf_missing_messages_dataset_does_not_spoof_from_sidecar_txt(
    tmp_path: Path,
) -> None:
    hdf_path = tmp_path / "Truncated.p01.hdf"
    with h5py.File(hdf_path, "w") as handle:
        handle.create_group("Results/Summary")

    # Stale sidecar file from an earlier run must not spoof HDF completion.
    (tmp_path / "Truncated.p01.computeMsgs.txt").write_text(
        "Unsteady Flow Computations\nComplete Process\n",
        encoding="utf-8",
    )

    metrics = inspect_hdf(hdf_path)

    assert metrics.completion_verified is False
    assert "missing from hdf" in metrics.summary_message.lower()
    assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.FAILED


def test_inspect_hdf_steady_plan_skips_unsteady_metrics(tmp_path: Path) -> None:
    hdf_path = tmp_path / "Sample.p02.hdf"
    _write_steady_hdf(hdf_path, steady_ms=2400.0)

    metrics = inspect_hdf(hdf_path)

    assert metrics.completion_verified is True
    assert metrics.volume_error_pct is None
    assert metrics.max_wsel_error is None
    assert metrics.solver_seconds == pytest.approx(2.4)
    assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.COMPLETED


def test_inspect_hdf_falls_back_to_compute_messages_runtime_and_vol_error(tmp_path: Path) -> None:
    hdf_path = tmp_path / "Legacy.p03.hdf"
    legacy_messages = (
        "Computations Summary\n"
        "Computation Task\tTime(hh:mm:ss)\n"
        "Preprocessing Geometry\t0:05\n"
        "Unsteady Flow Computations\t0:42\n"
        "Complete Process\t0:47\n"
        "Overall Volume Accounting Error as percentage:           0.42\n"
        "Complete Process\n"
    )
    _write_unsteady_hdf(
        hdf_path,
        messages=legacy_messages,
        include_plan_info=False,
        include_compute_processes=False,
        include_unsteady_summary=False,
        include_volume_accounting=False,
    )

    metrics = inspect_hdf(hdf_path)

    assert metrics.completion_verified is True
    assert metrics.geompre_seconds == pytest.approx(5.0)
    assert metrics.solver_seconds == pytest.approx(47.0)
    assert metrics.unsteady_seconds == pytest.approx(42.0)
    assert metrics.volume_error_pct == pytest.approx(0.42)
    assert metrics.max_wsel_error is None
    assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.COMPLETED


@pytest.mark.parametrize(
    ("token", "expected_value", "expected_state"),
    [
        ("-5.2", -5.2, PlanState.COMPLETED_WITH_WARNINGS),
        ("0.52E+01", 5.2, PlanState.COMPLETED_WITH_WARNINGS),
        ("5.2E-02", 0.052, PlanState.COMPLETED),
        ("+.52d+1 %", 5.2, PlanState.COMPLETED_WITH_WARNINGS),
    ],
)
def test_legacy_volume_error_parses_full_signed_token(
    tmp_path: Path, token: str, expected_value: float, expected_state: PlanState
) -> None:
    path = tmp_path / "Legacy.p01.hdf"
    _write_unsteady_hdf(
        path,
        messages=f"Overall Volume Accounting Error as percentage: {token}\nComplete Process\n",
        include_volume_accounting=False,
    )

    metrics = inspect_hdf(path)

    assert metrics.volume_error_pct == pytest.approx(expected_value)
    assert classify_qa(metrics, _make_config(tmp_path)) is expected_state


@pytest.mark.parametrize("token", ["", "1.2E-", "0.52E+01junk", "not available"])
@pytest.mark.parametrize("structured_value", [None, 0.25])
def test_malformed_legacy_volume_error_requires_review_only_when_used(
    tmp_path: Path, token: str, structured_value: float | None
) -> None:
    path = tmp_path / "Legacy.p01.hdf"
    _write_unsteady_hdf(
        path,
        messages=f"Overall Volume Accounting Error as percentage: {token}\nComplete Process\n",
        volume_error_pct=structured_value,
    )

    metrics = inspect_hdf(path)

    if structured_value is None:
        assert math.isnan(metrics.volume_error_pct)
        assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.COMPLETED_WITH_WARNINGS
        assert "malformed volume error" in metrics.summary_message
    else:
        assert metrics.volume_error_pct == structured_value
        assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.COMPLETED


@pytest.mark.parametrize("structured_value", [0.25, math.nan])
def test_structured_volume_error_takes_precedence_over_legacy_value(
    tmp_path: Path, structured_value: float
) -> None:
    path = tmp_path / "Sample.p01.hdf"
    _write_unsteady_hdf(
        path,
        messages="Overall Volume Accounting Error as percentage: -5.2\nComplete Process\n",
        volume_error_pct=structured_value,
    )

    metrics = inspect_hdf(path)

    if math.isnan(structured_value):
        assert math.isnan(metrics.volume_error_pct)
    else:
        assert metrics.volume_error_pct == structured_value


def test_summary_formats_scientific_input_without_changing_raw_metrics(tmp_path: Path) -> None:
    path = tmp_path / "Sample.p01.hdf"
    line = "Overall Volume Accounting Error as percentage: 2.59E-06"
    _write_unsteady_hdf(
        path, messages=f"{line}\nComplete Process\n", include_volume_accounting=False,
        max_wsel_error=0.01855291,
    )
    metrics = inspect_hdf(path)

    assert metrics.volume_error_pct == 2.59e-6
    assert metrics.max_wsel_error == 0.01855291
    assert "Vol Err: 0.000003% | Max WSEL Err: 0.018553" in metrics.summary_message
    assert line in metrics.compute_messages_tail


def test_volume_error_summary_shows_absolute_error_above_threshold(tmp_path: Path) -> None:
    path = tmp_path / "Sample.p01.hdf"
    _write_unsteady_hdf(path, messages="Complete Process\n", volume_error_pct=-1.00001)

    metrics = inspect_hdf(path)

    assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.COMPLETED_WITH_WARNINGS
    assert "absolute volume error 1.000010% exceeded 1.00%" in metrics.summary_message


def test_warnings_explain_when_rounding_hides_a_threshold_crossing(tmp_path: Path) -> None:
    path = tmp_path / "Sample.p01.hdf"
    _write_unsteady_hdf(
        path, messages="Complete Process\n", volume_error_pct=-1.0000001,
        max_wsel_error=0.10000001,
    )
    metrics = inspect_hdf(path)

    assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.COMPLETED_WITH_WARNINGS
    assert "absolute volume error exceeded 1.00% before rounding" in metrics.summary_message
    assert "max WSEL error exceeded 0.1 before rounding" in metrics.summary_message


def test_inspect_hdf_tail_truncation_and_trailing_blank_stripping(tmp_path: Path) -> None:
    hdf_path = tmp_path / "LongLog.p01.hdf"
    lines = [f"Step line {idx}" for idx in range(1, 80)]
    lines.append("Complete Process")
    lines.extend(["", "   "])
    _write_unsteady_hdf(hdf_path, messages="\n".join(lines) + "\n")

    metrics = inspect_hdf(hdf_path)

    assert metrics.completion_verified is True
    assert len(metrics.compute_messages_tail) == DEFAULT_TAIL_LINES
    assert metrics.compute_messages_tail[-1] == "Complete Process"
    assert metrics.compute_messages_tail[0] == f"Step line {80 - DEFAULT_TAIL_LINES + 1}"


@pytest.mark.parametrize("field", ["volume_error_pct", "max_wsel_error"])
@pytest.mark.parametrize("invalid", [float("nan"), float("inf")])
def test_explicit_nonfinite_hdf_metric_is_not_clean(
    tmp_path: Path, field: str, invalid: float
) -> None:
    path = tmp_path / "Sample.p01.hdf"
    _write_unsteady_hdf(path, messages="Complete Process\n", **{field: invalid})
    metrics = inspect_hdf(path)
    assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.COMPLETED_WITH_WARNINGS
    assert "non-finite" in metrics.summary_message


@pytest.mark.parametrize(("value", "warning"), [("NaN", True), ("-Inf", True), ("N/A", False)])
def test_hdf_text_metric_distinguishes_nonfinite_from_unavailable(
    tmp_path: Path, value: str, warning: bool
) -> None:
    path = tmp_path / "Sample.p01.hdf"
    _write_unsteady_hdf(path, messages="Complete Process\n", volume_error_pct=None)
    with h5py.File(path, "a") as handle:
        handle["Results/Unsteady/Summary"].attrs["Maximum WSEL Error"] = np.bytes_(value)
    metrics = inspect_hdf(path)
    expected = PlanState.COMPLETED_WITH_WARNINGS if warning else PlanState.COMPLETED
    assert classify_qa(metrics, _make_config(tmp_path)) is expected


@pytest.mark.parametrize(
    ("solution", "verified"),
    [
        ("Unsteady Not Successful", False),
        ("Unsteady did not converge", False),
        ("Unsteady Completed without Errors", True),
        ("Unsteady Finished with 10 Errors", False),
    ],
)
def test_solution_text_distinguishes_failure_from_no_errors(
    tmp_path: Path, solution: str, verified: bool
) -> None:
    path = tmp_path / "Sample.p01.hdf"
    _write_unsteady_hdf(path, messages="Complete Process\n")
    with h5py.File(path, "a") as handle:
        handle["Results/Unsteady/Summary"].attrs["Solution"] = solution
    assert inspect_hdf(path).completion_verified is verified


def test_classify_qa_thresholds_boundaries_and_non_finite(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, max_vol_error_pct_warn=1.0, max_wsel_error_warn=0.1)

    # Exact threshold equality is not a warning.
    exact = PlanQaMetrics(
        completion_verified=True,
        volume_error_pct=1.0,
        max_wsel_error=0.1,
        warning_count=0,
        error_count=0,
    )
    assert classify_qa(exact, cfg) is PlanState.COMPLETED

    # Strictly above volume threshold (including negative sign) triggers warning.
    vol_over = PlanQaMetrics(completion_verified=True, volume_error_pct=-1.01, max_wsel_error=0.05)
    assert classify_qa(vol_over, cfg) is PlanState.COMPLETED_WITH_WARNINGS

    # Strictly above WSEL threshold triggers warning.
    wsel_over = PlanQaMetrics(completion_verified=True, volume_error_pct=0.1, max_wsel_error=0.11)
    assert classify_qa(wsel_over, cfg) is PlanState.COMPLETED_WITH_WARNINGS

    # Relaxed config thresholds reclassify the same metrics as COMPLETED.
    relaxed = _make_config(tmp_path, max_vol_error_pct_warn=5.0, max_wsel_error_warn=0.5)
    assert classify_qa(vol_over, relaxed) is PlanState.COMPLETED
    assert classify_qa(wsel_over, relaxed) is PlanState.COMPLETED

    # Non-finite metrics trigger warnings rather than silently passing.
    nan_vol = PlanQaMetrics(completion_verified=True, volume_error_pct=float("nan"))
    inf_wsel = PlanQaMetrics(completion_verified=True, max_wsel_error=float("inf"))
    assert classify_qa(nan_vol, cfg) is PlanState.COMPLETED_WITH_WARNINGS
    assert classify_qa(inf_wsel, cfg) is PlanState.COMPLETED_WITH_WARNINGS

    # Unverified or non-zero error_count always yields FAILED.
    unverified = PlanQaMetrics(completion_verified=False, error_count=0)
    with_err = PlanQaMetrics(completion_verified=True, error_count=1)
    assert classify_qa(unverified, cfg) is PlanState.FAILED
    assert classify_qa(with_err, cfg) is PlanState.FAILED


def test_inspect_hdf_early_warning_before_tail_included_in_summary_and_bounded(
    tmp_path: Path,
) -> None:
    early_warning = "OMP: Warning #182: OMP_PLACES: ignored because KMP_AFFINITY has been defined"
    lines = (
        [early_warning]
        + [f"Progress line {idx}" for idx in range(1, 75)]
        + ["Complete Process"]
    )
    hdf_path = tmp_path / "EarlyWarn.p01.hdf"
    _write_unsteady_hdf(hdf_path, messages="\n".join(lines) + "\n")

    metrics = inspect_hdf(hdf_path)

    assert metrics.completion_verified is True
    assert metrics.warning_count == 1
    assert len(metrics.compute_messages_tail) == DEFAULT_TAIL_LINES
    assert metrics.compute_messages_tail[-1] == "Complete Process"
    assert early_warning not in metrics.compute_messages_tail
    assert early_warning in metrics.summary_message
    assert "\n" not in metrics.summary_message
    assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.COMPLETED_WITH_WARNINGS

    # Excessively long warning line must be bounded and single-line in summary_message.
    long_warning = "WARNING: " + ("excessive_detail_" * 20)
    long_hdf = tmp_path / "LongWarn.p01.hdf"
    _write_unsteady_hdf(
        long_hdf,
        messages=f"{long_warning}\nUnsteady Flow Computations\nComplete Process\n",
    )
    long_metrics = inspect_hdf(long_hdf)
    assert long_metrics.completion_verified is True
    assert long_metrics.warning_count == 1
    assert "..." in long_metrics.summary_message
    assert "\n" not in long_metrics.summary_message
    assert len(long_metrics.summary_message) < 260


def test_inspect_hdf_compute_messages_group_and_unreadable_dataset_block_sidecar_fallback(
    tmp_path: Path,
) -> None:
    # 1. Compute Messages (text) is an HDF5 Group, not a Dataset.
    group_hdf = tmp_path / "GroupMsgs.p01.hdf"
    with h5py.File(group_hdf, "w") as handle:
        handle.create_group("Results/Summary/Compute Messages (text)")
    (tmp_path / "GroupMsgs.p01.computeMsgs.txt").write_text(
        "Unsteady Flow Computations\nComplete Process\n",
        encoding="utf-8",
    )
    (tmp_path / "GroupMsgs.p01.comp_msgs.txt").write_text(
        "Unsteady Flow Computations\nComplete Process\n",
        encoding="utf-8",
    )

    group_metrics = inspect_hdf(group_hdf)
    assert group_metrics.completion_verified is False
    assert group_metrics.error_count >= 1
    assert "not an hdf5 dataset" in group_metrics.summary_message.lower()
    assert classify_qa(group_metrics, _make_config(tmp_path)) is PlanState.FAILED

    # 2. Compute Messages (text) is an HDF5 Dataset whose storage is unreadable.
    broken_hdf = tmp_path / "BrokenMsgs.p01.hdf"
    with h5py.File(broken_hdf, "w") as handle:
        summary = handle.create_group("Results/Summary")
        summary.create_dataset(
            "Compute Messages (text)",
            shape=(1,),
            dtype="S64",
            external=[("nonexistent_external_chunk.bin", 0, 64)],
        )
    (tmp_path / "BrokenMsgs.p01.computeMsgs.txt").write_text(
        "Unsteady Flow Computations\nComplete Process\n",
        encoding="utf-8",
    )

    broken_metrics = inspect_hdf(broken_hdf)
    assert broken_metrics.completion_verified is False
    assert broken_metrics.error_count >= 1
    assert "unreadable compute messages dataset" in broken_metrics.summary_message.lower()
    assert classify_qa(broken_metrics, _make_config(tmp_path)) is PlanState.FAILED


@pytest.mark.parametrize(
    "bad_solution",
    [
        "Unsteady Went Unstable",
        "Unsteady Failed",
        "Unsteady Finished Unsuccessfully",
        "Unsteady did not complete",
    ],
)
def test_inspect_hdf_unsuccessful_unsteady_solution_overrides_complete_process(
    tmp_path: Path,
    bad_solution: str,
) -> None:
    hdf_path = tmp_path / "BadSolution.p01.hdf"
    _write_unsteady_hdf(hdf_path, messages="Unsteady Flow Computations\nComplete Process\n")
    with h5py.File(hdf_path, "r+") as handle:
        ec = handle.create_group("Event Conditions")
        ec.attrs["Completed Successfully"] = np.bytes_("True")
        handle["Results/Unsteady/Summary"].attrs["Solution"] = np.bytes_(bad_solution)

    metrics = inspect_hdf(hdf_path)

    assert metrics.completion_verified is False
    assert bad_solution in metrics.summary_message
    assert classify_qa(metrics, _make_config(tmp_path)) is PlanState.FAILED


def test_inspect_hdf_negative_completion_flag_and_positive_flags_with_post_steady_attr(
    tmp_path: Path,
) -> None:
    # Negative Event Conditions/@Completed Successfully overrides Complete Process.
    neg_hdf = tmp_path / "NegFlag.p01.hdf"
    _write_unsteady_hdf(neg_hdf, messages="Unsteady Flow Computations\nComplete Process\n")
    with h5py.File(neg_hdf, "r+") as handle:
        ec = handle.create_group("Event Conditions")
        ec.attrs["Completed Successfully"] = np.bytes_("False")
        handle["Results/Unsteady/Summary"].attrs["Solution"] = np.bytes_(
            "Unsteady Finished Successfully"
        )

    neg_metrics = inspect_hdf(neg_hdf)
    assert neg_metrics.completion_verified is False
    assert "Completed Successfully" in neg_metrics.summary_message
    assert classify_qa(neg_metrics, _make_config(tmp_path)) is PlanState.FAILED

    # Positive unsteady flags pass even if unrelated Post Process Steady summary failed.
    pos_hdf = tmp_path / "PosFlag.p01.hdf"
    _write_unsteady_hdf(pos_hdf, messages="Unsteady Flow Computations\nComplete Process\n")
    with h5py.File(pos_hdf, "r+") as handle:
        ec = handle.create_group("Event Conditions")
        ec.attrs["Completed Successfully"] = np.bytes_("True")
        handle["Results/Unsteady/Summary"].attrs["Solution"] = np.bytes_(
            "Unsteady Finished Successfully"
        )
        post_steady = handle.create_group("Results/Post Process/Steady/Summary")
        post_steady.attrs["Solution"] = np.bytes_("Steady failed to run")

    pos_metrics = inspect_hdf(pos_hdf)
    assert pos_metrics.completion_verified is True
    assert classify_qa(pos_metrics, _make_config(tmp_path)) is PlanState.COMPLETED


_OMP_182 = "OMP: Warning #182: OMP_PLACES: ignored because KMP_AFFINITY has been defined"


@pytest.mark.parametrize(
    "omp_line",
    [
        _OMP_182,
        f"  {_OMP_182}  \r",
        "\tOMP:  Warning\t#182: OMP_PLACES:  ignored because KMP_AFFINITY has been defined\t",
    ],
)
def test_omp_182_filtered_only_when_scoped_and_tail_preserved(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, omp_line: str
) -> None:
    hdf_path = tmp_path / "OmpNotice.p01.hdf"
    _write_unsteady_hdf(hdf_path, messages=f"Unsteady\n{omp_line}\nComplete Process\n")
    digest = hashlib.sha256(hdf_path.read_bytes()).hexdigest()

    standalone = inspect_hdf(hdf_path)
    assert standalone.warning_count == 1
    assert classify_qa(standalone, _make_config(tmp_path)) is PlanState.COMPLETED_WITH_WARNINGS

    with caplog.at_level(logging.INFO, logger="ras_parallel_runner.engine.hdf_qa"):
        scoped = _inspect_hdf(hdf_path, ignore_expected_omp_affinity_warning=True)

    assert hashlib.sha256(hdf_path.read_bytes()).hexdigest() == digest
    assert (scoped.completion_verified, scoped.warning_count, scoped.error_count) == (True, 0, 0)
    assert classify_qa(scoped, _make_config(tmp_path)) is PlanState.COMPLETED
    assert omp_line.rstrip() in scoped.compute_messages_tail
    assert any("OMP #182" in rec.message for rec in caplog.records)


@pytest.mark.parametrize(
    ("messages", "vol_err", "expected_state", "expected_warns", "snippet", "check_mixed_omp"),
    [
        (
            f"{_OMP_182}\nWARNING: Max iterations at cell 42\nComplete Process\n",
            0.01, PlanState.COMPLETED_WITH_WARNINGS, 1, "WARNING: Max iterations at cell 42", True,
        ),
        (
            f"{_OMP_182}\nERROR: Unsteady flow simulation failed to converge\nComplete Process\n",
            0.01, PlanState.FAILED, 0, "error", False,
        ),
        (f"{_OMP_182}\n", 0.01, PlanState.FAILED, 0, "Complete Process", False),
        (
            f"{_OMP_182}\nComplete Process\n",
            2.5, PlanState.COMPLETED_WITH_WARNINGS, 0, "volume error", False,
        ),
        (
            f"{_OMP_182.replace('#182', '#181')}\nComplete Process\n",
            0.01, PlanState.COMPLETED_WITH_WARNINGS, 1, "Warning #181", False,
        ),
        (
            f"{_OMP_182.replace('OMP_PLACES', 'OMP_PROC_BIND')}\nComplete Process\n",
            0.01, PlanState.COMPLETED_WITH_WARNINGS, 1, "OMP_PROC_BIND", False,
        ),
        (
            f"Note: {_OMP_182}\nComplete Process\n",
            0.01, PlanState.COMPLETED_WITH_WARNINGS, 1, f"Note: {_OMP_182}", False,
        ),
        (
            f"{_OMP_182}.\nComplete Process\n",
            0.01, PlanState.COMPLETED_WITH_WARNINGS, 1, f"{_OMP_182}.", False,
        ),
        (
            f"{_OMP_182.replace('Warning', 'Error')}\nComplete Process\n",
            0.01, PlanState.FAILED, 0, "OMP: Error #182", False,
        ),
    ],
)
def test_omp_182_filter_preserves_other_warnings_errors_completion_thresholds_and_near_misses(
    tmp_path: Path,
    messages: str,
    vol_err: float,
    expected_state: PlanState,
    expected_warns: int,
    snippet: str,
    check_mixed_omp: bool,
) -> None:
    hdf_path = tmp_path / "Case.p01.hdf"
    _write_unsteady_hdf(hdf_path, messages=messages, volume_error_pct=vol_err)
    metrics = _inspect_hdf(
        hdf_path, max_vol_error_pct_warn=1.0, ignore_expected_omp_affinity_warning=True
    )
    assert metrics.warning_count == expected_warns
    assert classify_qa(metrics, _make_config(tmp_path)) is expected_state
    assert snippet.lower() in metrics.summary_message.lower()
    if check_mixed_omp:
        assert _OMP_182 not in metrics.summary_message
        assert _OMP_182 in metrics.compute_messages_tail


def test_completing_geometry_does_not_populate_geompre_on_reused_geometry(tmp_path: Path) -> None:
    reused_hdf, processed_hdf = tmp_path / "Muncie.p02.hdf", tmp_path / "Muncie.p01.hdf"
    header = "Computations Summary\nComputation Task\tTime(hh:mm:ss)\n"
    _write_unsteady_hdf(
        reused_hdf,
        messages=f"{header}Completing Geometry, Flow and Plan\t       1\nComplete Process\n",
        geom_ms=None, unsteady_ms=12000.0, postprocess_ms=1062.0, complete_ms=15546.0,
    )
    reused = inspect_hdf(reused_hdf)
    assert reused.completion_verified and reused.geompre_seconds is None
    assert reused.solver_seconds == pytest.approx(15.546)

    _write_unsteady_hdf(
        processed_hdf,
        messages=(
            f"{header}Completing Geometry, Flow and Plan\t       1\n"
            "Preprocessing Geometry\t<1\nComplete Process\n"
        ),
        geom_ms=859.0, unsteady_ms=11812.0, postprocess_ms=969.0, complete_ms=16078.0,
    )
    assert inspect_hdf(processed_hdf).geompre_seconds == pytest.approx(0.859)
