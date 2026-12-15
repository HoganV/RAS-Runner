"""Read-only post-run HDF verification and hydraulic QA extraction."""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any

import h5py
import numpy as np
import pandas as pd
from ras_commander.hdf import HdfResultsPlan
from ras_commander.results import ResultsParser

from ras_parallel_runner.models import BatchConfig, PlanQaMetrics, PlanState

logger = logging.getLogger(__name__)

__all__ = ["DEFAULT_TAIL_LINES", "inspect_hdf", "classify_qa"]

DEFAULT_TAIL_LINES = 40

_VOLUME_ERROR_PCT_COLUMNS = (
    "error percent",
    "error (%)",
    "error %",
    "percent error",
    "volume error (%)",
    "volume accounting error (%)",
    "overall volume accounting error in percentage",
)

_MAX_WSEL_ERROR_COLUMNS = (
    "maximum wsel error",
    "max wsel error",
    "maximum water surface error",
    "max water surface error",
    "maximum wsel error (ft)",
    "maximum wsel error (m)",
)


def _to_finite_float(value: Any) -> float | None:
    """Convert scalar/numpy/string value to a finite float, or return ``None``."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, np.ndarray):
        if value.size != 1:
            return None
        value = value.item()
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="ignore").strip()
    if isinstance(value, str):
        text = value.strip()
        if not text or text.lower() in {"n/a", "na", "nan", "none", "<na>", "--"}:
            return None
        if text.endswith("%"):
            text = text[:-1].strip()
        value = text
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _decode_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="ignore")
    if isinstance(value, np.bytes_):
        return bytes(value).decode("utf-8", errors="ignore")
    return str(value)


def _extract_column_float(
    df: pd.DataFrame | None,
    candidate_names: tuple[str, ...],
) -> float | None:
    """Extract the first finite float from ``df`` matching ``candidate_names``."""
    if df is None or df.empty:
        return None
    normalized_cols = {str(col).strip().lower(): col for col in df.columns}
    for name in candidate_names:
        actual = normalized_cols.get(name)
        if actual is None:
            continue
        for raw in df[actual]:
            parsed = _to_finite_float(raw)
            if parsed is not None:
                return parsed
    return None


def _extract_runtime_from_df(
    runtime_df: pd.DataFrame | None,
) -> tuple[float | None, float | None]:
    """Return ``(solver_seconds, geompre_seconds)`` from ``HdfResultsPlan.get_runtime_data``."""
    if runtime_df is None or runtime_df.empty:
        return None, None

    solver_seconds: float | None = None
    geompre_seconds: float | None = None

    hr_solver = _extract_column_float(
        runtime_df,
        ("complete process (hr)", "unsteady flow computations (hr)"),
    )
    if hr_solver is not None and hr_solver >= 0.0:
        solver_seconds = hr_solver * 3600.0
    else:
        sec_solver = _extract_column_float(
            runtime_df,
            (
                "complete process time (s)",
                "complete process (s)",
                "total runtime (s)",
                "unsteady flow time (s)",
                "unsteady flow computations (s)",
            ),
        )
        if sec_solver is not None and sec_solver >= 0.0:
            solver_seconds = sec_solver

    hr_geom = _extract_column_float(runtime_df, ("preprocessing geometry (hr)",))
    if hr_geom is not None and hr_geom >= 0.0:
        geompre_seconds = hr_geom * 3600.0
    else:
        sec_geom = _extract_column_float(
            runtime_df,
            ("preprocessing geometry time (s)", "preprocessing geometry (s)"),
        )
        if sec_geom is not None and sec_geom >= 0.0:
            geompre_seconds = sec_geom

    return solver_seconds, geompre_seconds


def _extract_runtime_from_compute_processes(
    hdf_path: Path,
) -> tuple[float | None, float | None]:
    """Read ``Results/Summary/Compute Processes`` directly via read-only ``h5py`` as fallback."""
    try:
        with h5py.File(hdf_path, "r") as handle:
            dataset_path = "Results/Summary/Compute Processes"
            if dataset_path not in handle:
                return None, None
            dataset = handle[dataset_path]
            names = dataset.dtype.names
            if not names or "Process" not in names:
                return None, None

            time_field = None
            divisor = 1000.0
            if "Compute Time (ms)" in names:
                time_field = "Compute Time (ms)"
                divisor = 1000.0
            elif "Compute Time (s)" in names:
                time_field = "Compute Time (s)"
                divisor = 1.0
            if time_field is None:
                return None, None

            rows = dataset[:]
    except Exception as exc:
        logger.debug("Direct Compute Processes fallback skipped for %s: %s", hdf_path.name, exc)
        return None, None

    total_seconds = 0.0
    has_any_time = False
    complete_row_seconds: float | None = None
    geompre_seconds: float | None = None

    for row in rows:
        proc_name = _decode_text(row["Process"]).strip()
        raw_val = _to_finite_float(row[time_field])
        if raw_val is None or raw_val < 0.0:
            continue
        secs = raw_val / divisor
        proc_lower = proc_name.lower()
        if proc_lower == "complete process":
            complete_row_seconds = secs
        else:
            total_seconds += secs
            has_any_time = True
        if proc_lower == "preprocessing geometry":
            geompre_seconds = secs

    solver_seconds = (
        complete_row_seconds
        if complete_row_seconds is not None
        else (total_seconds if has_any_time else None)
    )
    return solver_seconds, geompre_seconds


def _extract_runtime_and_vol_from_messages(
    messages: str,
) -> tuple[float | None, float | None, float | None]:
    """Fallback parser using ``ResultsParser.parse_compute_messages_runtime``."""
    if not messages:
        return None, None, None
    try:
        parsed = ResultsParser.parse_compute_messages_runtime(messages)
    except Exception as exc:
        logger.debug("parse_compute_messages_runtime failed: %s", exc)
        return None, None, None

    solver_seconds = _to_finite_float(parsed.get("runtime_complete_process_seconds"))
    if solver_seconds is None:
        solver_seconds = _to_finite_float(parsed.get("runtime_unsteady_compute_seconds"))
    if solver_seconds is not None and solver_seconds < 0.0:
        solver_seconds = None

    geompre_seconds = _to_finite_float(parsed.get("runtime_preprocessing_seconds"))
    if geompre_seconds is None:
        geompre_seconds = _to_finite_float(parsed.get("runtime_geometry_seconds"))
    if geompre_seconds is not None and geompre_seconds < 0.0:
        geompre_seconds = None

    vol_error_pct = _to_finite_float(parsed.get("vol_error_percent"))
    return solver_seconds, geompre_seconds, vol_error_pct


def _extract_tail(messages: str, limit: int = DEFAULT_TAIL_LINES) -> list[str]:
    if not messages:
        return []
    lines = [line.rstrip() for line in messages.splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    return lines[-limit:]


def _build_summary_message(
    *,
    has_messages: bool,
    has_complete_process: bool,
    completion_verified: bool,
    error_count: int,
    warning_count: int,
    first_error_line: str | None,
    volume_error_pct: float | None,
    max_wsel_error: float | None,
    max_vol_error_pct_warn: float,
    max_wsel_error_warn: float,
) -> str:
    if not completion_verified:
        if not has_messages:
            return "Compute messages missing from HDF; completion could not be verified."
        if not has_complete_process and error_count > 0:
            detail = f": {first_error_line}" if first_error_line else ""
            return (
                f"Incomplete run ('Complete Process' not found) with "
                f"{error_count} error(s){detail}"
            )
        if not has_complete_process:
            return "Incomplete run: 'Complete Process' marker not found in compute messages."
        detail = f": {first_error_line}" if first_error_line else ""
        return f"Compute messages reported {error_count} error(s){detail}"

    warning_reasons: list[str] = []
    if volume_error_pct is not None and abs(volume_error_pct) > max_vol_error_pct_warn:
        warning_reasons.append(
            f"volume error {volume_error_pct:.2f}% > {max_vol_error_pct_warn:.2f}%"
        )
    if max_wsel_error is not None and abs(max_wsel_error) > max_wsel_error_warn:
        warning_reasons.append(
            f"max WSEL error {max_wsel_error:.4g} > {max_wsel_error_warn:.4g}"
        )
    if warning_count > 0:
        warning_reasons.append(f"{warning_count} warning(s) in compute messages")

    if warning_reasons:
        return "Completed with warnings (" + "; ".join(warning_reasons) + ")"

    parts = ["Verified Complete Process"]
    if volume_error_pct is not None:
        parts.append(f"Vol Err: {volume_error_pct:.2f}%")
    if max_wsel_error is not None:
        parts.append(f"Max WSEL Err: {max_wsel_error:.4g}")
    return " | ".join(parts)


def inspect_hdf(
    path: Path,
    *,
    max_vol_error_pct_warn: float = 1.0,
    max_wsel_error_warn: float = 0.1,
) -> PlanQaMetrics:
    """Inspect a HEC-RAS plan HDF file read-only and return hydraulic QA metrics.

    Never raises for missing, unreadable, corrupt, or incomplete HDF files; instead
    returns a ``PlanQaMetrics`` with ``completion_verified=False`` and an informative
    ``summary_message``.
    """
    hdf_path = Path(path)

    if not hdf_path.exists():
        return PlanQaMetrics(
            completion_verified=False,
            error_count=1,
            summary_message=f"HDF file not found: {hdf_path.name}",
        )
    if not hdf_path.is_file():
        return PlanQaMetrics(
            completion_verified=False,
            error_count=1,
            summary_message=f"HDF path is not a regular file: {hdf_path.name}",
        )

    # Verify the file is a readable HDF5 container and check whether compute messages
    # live inside the HDF itself (preventing stale sidecar .txt files from spoofing QA).
    try:
        with h5py.File(hdf_path, "r") as handle:
            has_hdf_messages = "Results/Summary/Compute Messages (text)" in handle
    except Exception as exc:
        return PlanQaMetrics(
            completion_verified=False,
            error_count=1,
            summary_message=f"Unreadable HDF file ({hdf_path.name}): {exc}",
        )

    # 1. Read and parse compute messages from the HDF via ras-commander (no COM/txt spoof).
    if has_hdf_messages:
        try:
            messages = HdfResultsPlan.get_compute_messages_hdf_only(hdf_path) or ""
        except Exception as exc:
            logger.debug("Failed to read compute messages for %s: %s", hdf_path.name, exc)
            return PlanQaMetrics(
                completion_verified=False,
                error_count=1,
                summary_message=f"Failed to read compute messages from {hdf_path.name}: {exc}",
            )
    else:
        messages = ""

    parsed_msgs = ResultsParser.parse_compute_messages(messages)
    has_complete_process = bool(parsed_msgs.get("completed", False))
    error_count = int(parsed_msgs.get("error_count", 0))
    warning_count = int(parsed_msgs.get("warning_count", 0))
    first_error_line = parsed_msgs.get("first_error_line")
    if first_error_line is not None:
        first_error_line = str(first_error_line).strip() or None

    completion_verified = bool(has_complete_process and error_count == 0)
    tail = _extract_tail(messages, limit=DEFAULT_TAIL_LINES)

    # 2. Extract solver and geometry preprocessor runtimes (HDF API -> direct h5py -> text).
    solver_seconds: float | None = None
    geompre_seconds: float | None = None
    try:
        runtime_df = HdfResultsPlan.get_runtime_data(hdf_path)
    except Exception as exc:
        logger.debug("HdfResultsPlan.get_runtime_data failed for %s: %s", hdf_path.name, exc)
        runtime_df = None

    solver_seconds, geompre_seconds = _extract_runtime_from_df(runtime_df)
    if solver_seconds is None or geompre_seconds is None:
        fb_solver, fb_geom = _extract_runtime_from_compute_processes(hdf_path)
        if solver_seconds is None:
            solver_seconds = fb_solver
        if geompre_seconds is None:
            geompre_seconds = fb_geom

    msg_solver, msg_geom, msg_vol_pct = _extract_runtime_and_vol_from_messages(messages)
    if solver_seconds is None:
        solver_seconds = msg_solver
    if geompre_seconds is None:
        geompre_seconds = msg_geom

    # 3. Extract unsteady volume accounting error % and max WSEL error when available.
    is_steady = False
    try:
        is_steady = bool(HdfResultsPlan.is_steady_plan(hdf_path))
    except Exception as exc:
        logger.debug("HdfResultsPlan.is_steady_plan failed for %s: %s", hdf_path.name, exc)

    volume_error_pct: float | None = None
    max_wsel_error: float | None = None

    if not is_steady:
        try:
            vol_df = HdfResultsPlan.get_volume_accounting(hdf_path)
        except Exception as exc:
            logger.debug(
                "HdfResultsPlan.get_volume_accounting failed for %s: %s", hdf_path.name, exc
            )
            vol_df = None
        volume_error_pct = _extract_column_float(vol_df, _VOLUME_ERROR_PCT_COLUMNS)
        if volume_error_pct is None:
            volume_error_pct = msg_vol_pct

        try:
            unsteady_df = HdfResultsPlan.get_unsteady_summary(hdf_path)
        except Exception as exc:
            logger.debug(
                "HdfResultsPlan.get_unsteady_summary unavailable for %s: %s", hdf_path.name, exc
            )
            unsteady_df = None
        max_wsel_error = _extract_column_float(unsteady_df, _MAX_WSEL_ERROR_COLUMNS)

    summary_message = _build_summary_message(
        has_messages=bool(messages.strip()),
        has_complete_process=has_complete_process,
        completion_verified=completion_verified,
        error_count=error_count,
        warning_count=warning_count,
        first_error_line=first_error_line,
        volume_error_pct=volume_error_pct,
        max_wsel_error=max_wsel_error,
        max_vol_error_pct_warn=max_vol_error_pct_warn,
        max_wsel_error_warn=max_wsel_error_warn,
    )

    return PlanQaMetrics(
        completion_verified=completion_verified,
        wall_seconds=0.0,
        solver_seconds=solver_seconds,
        geompre_seconds=geompre_seconds,
        volume_error_pct=volume_error_pct,
        max_wsel_error=max_wsel_error,
        warning_count=warning_count,
        error_count=error_count,
        summary_message=summary_message,
        compute_messages_tail=tail,
    )


def classify_qa(metrics: PlanQaMetrics, config: BatchConfig) -> PlanState:
    """Classify verified HDF QA metrics into COMPLETED, COMPLETED_WITH_WARNINGS, or FAILED.

    Thresholds are evaluated in the project-native units configured on ``config``
    (``max_vol_error_pct_warn`` in percent, ``max_wsel_error_warn`` in project length units).
    """
    if not metrics.completion_verified or metrics.error_count > 0:
        return PlanState.FAILED

    vol_warn = metrics.volume_error_pct is not None and (
        not math.isfinite(metrics.volume_error_pct)
        or abs(metrics.volume_error_pct) > config.max_vol_error_pct_warn
    )
    wsel_warn = metrics.max_wsel_error is not None and (
        not math.isfinite(metrics.max_wsel_error)
        or abs(metrics.max_wsel_error) > config.max_wsel_error_warn
    )
    msg_warn = metrics.warning_count > 0

    if vol_warn or wsel_warn or msg_warn:
        return PlanState.COMPLETED_WITH_WARNINGS

    return PlanState.COMPLETED
