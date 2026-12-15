"""Read-only post-run HDF verification and hydraulic QA extraction."""

from __future__ import annotations

import logging
import math
import re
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
_COMPUTE_MESSAGES_PATH = "Results/Summary/Compute Messages (text)"
_MAX_WARNING_SNIPPET_CHARS = 160
_WARNING_LABEL_RE = re.compile(r"^warning\s*:", re.IGNORECASE)

_COMPLETION_FLAG_TARGETS: tuple[tuple[str, str], ...] = (
    ("Event Conditions", "Completed Successfully"),
    ("Results/Summary", "Completed Successfully"),
    ("Results/Unsteady/Summary", "Completed Successfully"),
)

_UNSUCCESSFUL_SOLUTION_TOKENS: tuple[str, ...] = (
    "unsuccessful",
    "unstable",
    "fail",
    "error",
    "abort",
    "cancel",
    "incomplete",
    "did not",
    "not finish",
    "not complete",
    "terminat",
    "stopped",
    "crashed",
    "diverg",
    "timed out",
    "timeout",
)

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


def _sanitize_single_line(text: str, *, max_chars: int = _MAX_WARNING_SNIPPET_CHARS) -> str:
    """Collapse internal newlines/whitespace to a single line and bound length."""
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 3].rstrip() + "..."


def _format_pct(value: float) -> str:
    """Format a percentage without rounding small non-zero values to ``0.00%``."""
    if value == 0.0:
        return "0.00%"
    if abs(value) < 0.01:
        return f"{value:.4g}%"
    return f"{value:.2f}%"


def _parse_optional_bool(value: Any) -> bool | None:
    """Parse explicit HDF boolean metadata, returning ``None`` when absent/unknown."""
    if value is None:
        return None
    if isinstance(value, np.ndarray):
        if value.size != 1:
            return None
        value = value.item()
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)) and int(value) in {0, 1}:
        return bool(value)
    text = _decode_text(value).strip().casefold()
    if text in {"true", "1", "yes"}:
        return True
    if text in {"false", "0", "no"}:
        return False
    return None


def _unsuccessful_unsteady_solution(value: Any) -> str | None:
    """Return a cleaned label if unsteady ``Solution`` explicitly indicates failure."""
    if value is None:
        return None
    if isinstance(value, np.ndarray):
        if value.size != 1:
            return None
        value = value.item()
    text = _sanitize_single_line(_decode_text(value), max_chars=120)
    lowered = text.casefold()
    if not lowered or lowered in {"n/a", "na", "none", "not applicable", "--", "nan"}:
        return None
    if any(token in lowered for token in _UNSUCCESSFUL_SOLUTION_TOKENS):
        return text
    return None


def _extract_first_warning_line(
    messages: str,
    diagnostics: list[dict[str, Any]] | None = None,
    *,
    max_chars: int = _MAX_WARNING_SNIPPET_CHARS,
) -> str | None:
    """Extract the first warning line matching ``ResultsParser.parse_compute_messages``."""
    if messages:
        classified_errors = [
            re.compile(pattern, re.IGNORECASE)
            for pattern in ResultsParser.CLASSIFIED_ERROR_PATTERNS.values()
        ]
        classified_warnings = [
            re.compile(pattern, re.IGNORECASE)
            for pattern in ResultsParser.CLASSIFIED_WARNING_PATTERNS.values()
        ]
        error_patterns = [
            re.compile(pattern, re.IGNORECASE) for pattern in ResultsParser.ERROR_PATTERNS
        ]
        exclusion_patterns = [
            re.compile(pattern, re.IGNORECASE) for pattern in ResultsParser.ERROR_EXCLUSIONS
        ]
        warning_pattern = re.compile(
            "|".join(re.escape(kw) for kw in ResultsParser.WARNING_KEYWORDS),
            re.IGNORECASE,
        )

        for raw_line in messages.splitlines():
            line_stripped = raw_line.expandtabs().strip()
            if not line_stripped:
                continue
            if ResultsParser._is_plan_header_line(line_stripped):
                continue
            if any(pat.fullmatch(line_stripped) for pat in classified_errors):
                continue
            if any(pat.fullmatch(line_stripped) for pat in classified_warnings):
                return _sanitize_single_line(line_stripped, max_chars=max_chars)
            if _WARNING_LABEL_RE.match(line_stripped):
                return _sanitize_single_line(line_stripped, max_chars=max_chars)

            is_error = False
            for error_pat in error_patterns:
                if error_pat.search(line_stripped):
                    if not any(excl.search(line_stripped) for excl in exclusion_patterns):
                        is_error = True
                        break
            if is_error:
                continue

            if warning_pattern.search(line_stripped):
                return _sanitize_single_line(line_stripped, max_chars=max_chars)

    if diagnostics:
        for entry in diagnostics:
            if isinstance(entry, dict) and entry.get("severity") == "warning":
                msg = entry.get("message")
                if isinstance(msg, str) and msg.strip():
                    return _sanitize_single_line(msg, max_chars=max_chars)
    return None


def _build_summary_message(
    *,
    has_messages: bool,
    has_complete_process: bool,
    completion_verified: bool,
    completion_failure_reasons: list[str],
    error_count: int,
    warning_count: int,
    first_error_line: str | None,
    first_warning_line: str | None,
    volume_error_pct: float | None,
    max_wsel_error: float | None,
    max_vol_error_pct_warn: float,
    max_wsel_error_warn: float,
) -> str:
    if not completion_verified:
        if not has_messages:
            if completion_failure_reasons:
                reason_text = "; ".join(completion_failure_reasons)
                return (
                    "Compute messages missing from HDF and completion flag rejected "
                    f"({reason_text})."
                )
            return "Compute messages missing from HDF; completion could not be verified."
        if completion_failure_reasons:
            reason_text = "; ".join(completion_failure_reasons)
            if error_count > 0:
                detail = f": {first_error_line}" if first_error_line else ""
                return (
                    f"Completion verification failed ({reason_text}) with "
                    f"{error_count} error(s){detail}"
                )
            return f"Completion verification failed: {reason_text}."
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
            f"volume error {_format_pct(volume_error_pct)} > "
            f"{_format_pct(max_vol_error_pct_warn)}"
        )
    if max_wsel_error is not None and abs(max_wsel_error) > max_wsel_error_warn:
        warning_reasons.append(
            f"max WSEL error {max_wsel_error:.4g} > {max_wsel_error_warn:.4g}"
        )
    if warning_count > 0:
        if first_warning_line:
            warning_reasons.append(
                f"{warning_count} warning(s) in compute messages: {first_warning_line}"
            )
        else:
            warning_reasons.append(f"{warning_count} warning(s) in compute messages")

    if warning_reasons:
        return "Completed with warnings (" + "; ".join(warning_reasons) + ")"

    parts = ["Verified Complete Process"]
    if volume_error_pct is not None:
        parts.append(f"Vol Err: {_format_pct(volume_error_pct)}")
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

    # Verify the file is a readable HDF5 container, guard Compute Messages (text)
    # as a real readable HDF5 dataset (preventing sidecar .txt fallback spoofing),
    # and read explicit HEC-RAS completion flags / unsteady Solution attributes.
    has_readable_hdf_messages = False
    completion_failure_reasons: list[str] = []
    raw_unsteady_solution: Any = None
    try:
        with h5py.File(hdf_path, "r") as handle:
            msg_obj = handle.get(_COMPUTE_MESSAGES_PATH)
            if msg_obj is not None:
                if not isinstance(msg_obj, h5py.Dataset):
                    return PlanQaMetrics(
                        completion_verified=False,
                        error_count=1,
                        summary_message=(
                            f"Compute messages path '{_COMPUTE_MESSAGES_PATH}' in "
                            f"{hdf_path.name} is not an HDF5 dataset."
                        ),
                    )
                try:
                    raw_msg_data = msg_obj[()]
                except Exception as exc:
                    return PlanQaMetrics(
                        completion_verified=False,
                        error_count=1,
                        summary_message=(
                            f"Unreadable compute messages dataset in {hdf_path.name}: {exc}"
                        ),
                    )
                has_readable_hdf_messages = not isinstance(raw_msg_data, h5py.Empty)

            for group_path, attr_name in _COMPLETION_FLAG_TARGETS:
                target = handle.get(group_path)
                if target is None or attr_name not in target.attrs:
                    continue
                flag_value = _parse_optional_bool(target.attrs[attr_name])
                if flag_value is False:
                    completion_failure_reasons.append(f"HDF '{group_path}/@{attr_name}' is False")

            unsteady_summary = handle.get("Results/Unsteady/Summary")
            if unsteady_summary is not None and "Solution" in unsteady_summary.attrs:
                raw_unsteady_solution = unsteady_summary.attrs["Solution"]
    except Exception as exc:
        return PlanQaMetrics(
            completion_verified=False,
            error_count=1,
            summary_message=f"Unreadable HDF file ({hdf_path.name}): {exc}",
        )

    # 1. Read and parse compute messages from the HDF via ras-commander (no COM/txt spoof).
    if has_readable_hdf_messages:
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
        first_error_line = _sanitize_single_line(str(first_error_line), max_chars=200) or None

    first_warning_line: str | None = None
    if warning_count > 0:
        first_warning_line = _extract_first_warning_line(
            messages,
            diagnostics=parsed_msgs.get("diagnostics"),
        )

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
        bad_solution = _unsuccessful_unsteady_solution(raw_unsteady_solution)
        if bad_solution is not None:
            completion_failure_reasons.append(f"unsteady Solution reported '{bad_solution}'")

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

    completion_verified = bool(
        has_complete_process and error_count == 0 and not completion_failure_reasons
    )

    summary_message = _build_summary_message(
        has_messages=bool(messages.strip()),
        has_complete_process=has_complete_process,
        completion_verified=completion_verified,
        completion_failure_reasons=completion_failure_reasons,
        error_count=error_count,
        warning_count=warning_count,
        first_error_line=first_error_line,
        first_warning_line=first_warning_line,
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
