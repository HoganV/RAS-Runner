"""Read-only post-run HDF verification and hydraulic QA extraction."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from typing import Any, NamedTuple

import h5py
import numpy as np
import pandas as pd
from ras_commander.hdf import HdfResultsPlan
from ras_commander.results import ResultsParser

from ras_parallel_runner.models import BatchConfig, PlanQaMetrics, PlanState
from ras_parallel_runner.models.plan import (
    format_volume_error,
    format_volume_limit,
    format_wsel_number,
    metric_needs_review,
)

logger = logging.getLogger(__name__)

__all__ = ["DEFAULT_TAIL_LINES", "inspect_hdf", "classify_qa"]

DEFAULT_TAIL_LINES = 40
_COMPUTE_MESSAGES_PATH = "Results/Summary/Compute Messages (text)"
_PLAN_INFORMATION_PATH = "Plan Data/Plan Information"
_PLAN_FILENAME_RE = re.compile(r".+\.p[0-9]{2}", re.IGNORECASE)
_PLAN_HEADER_START_RE = re.compile(r"Plan:\s*'.*?'\s*\(", re.IGNORECASE)
_VOLUME_ERROR_LABEL_RE = re.compile(
    r"Overall\s+Volume\s+Accounting\s+Error\s+as\s+percentage\s*:\s*", re.IGNORECASE
)
_VOLUME_ERROR_NUMBER_RE = re.compile(
    r"[+-]?(?:(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[ed][+-]?[0-9]+)?|nan|inf(?:inity)?)",
    re.IGNORECASE,
)
# Classify malformed text as non-finite while distinguishing it from a reported NaN.
_MALFORMED_VOLUME_ERROR = float("nan")
_MAX_WARNING_SNIPPET_CHARS = 160
_WARNING_LABEL_RE = re.compile(r"^warning\s*:", re.IGNORECASE)
_EXPECTED_OMP_AFFINITY_NOTICE = (
    "OMP: Warning #182: OMP_PLACES: ignored because KMP_AFFINITY has been defined"
)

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
    "not successful",
    "not converg",
    "not solved",
    "not stable",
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

_MAX_ITERATIONS_COLUMNS = (
    "maximum iterations",
    "max iterations",
    "maximum number of iterations",
    "maximum iteration",
    "maximum iteration count",
    "max iteration count",
    "maximum iterations used",
    "max iterations used",
)

_GEOMPRE_PROCESSES = ("preprocessing geometry",)
_UNSTEADY_PROCESSES = ("unsteady flow computations", "unsteady flow")
_POSTPROCESS_PROCESSES = (
    "post processing",
    "post process",
    "post processor",
    "postprocessing",
    "postprocess",
    "postprocessor",
    "post processing computations",
    "post processing time",
    "post process computations",
)


class _Runtime(NamedTuple):
    solver: float | None = None
    geompre: float | None = None
    unsteady: float | None = None
    postprocess: float | None = None


def _parse_float(value: Any, *, preserve_nonfinite: bool = False) -> float | None:
    """Parse HDF scalars, retaining explicit NaN/Inf only for hydraulic QA."""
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
        if text.endswith("%"):
            text = text[:-1].strip()
        value = text
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if preserve_nonfinite or math.isfinite(result) else None


def _decode_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="ignore")
    if isinstance(value, np.bytes_):
        return bytes(value).decode("utf-8", errors="ignore")
    return str(value)


def _plan_basename(value: Any) -> str | None:
    """Return the plan filename from a scalar Windows or POSIX path, if present."""
    if isinstance(value, np.ndarray):
        if value.size != 1:
            return None
        value = value.item()
    if not isinstance(value, (str, bytes)):
        return None
    name = PureWindowsPath(_decode_text(value).strip(" \t\r\n\0\"")).name
    if name.casefold().endswith(".hdf"):
        name = name[:-4]
    return name if _PLAN_FILENAME_RE.fullmatch(name) else None


def _echoed_plan_basename(line: str) -> str | None:
    """Parse an exact echoed plan header, including nested filename parentheses."""
    line = line.strip()
    if not line.endswith(")"):
        return None
    header = _PLAN_HEADER_START_RE.match(line)
    if header is None:
        return None
    depth = 1
    for index in range(header.end(), len(line)):
        if line[index] == "(":
            depth += 1
        elif line[index] == ")":
            depth -= 1
            if depth == 0:
                if index == len(line) - 1:
                    return _plan_basename(line[header.end() : index])
                return None
    return None


def _record_plan_mismatch(
    expected: str | None,
    actual: str | None,
    source: str,
    failure_reasons: list[str],
) -> None:
    if expected is None or actual is None or actual.casefold() == expected.casefold():
        return
    reason = _sanitize_single_line(
        f"plan filename mismatch: {source} identifies {actual!r}, expected {expected!r}",
        max_chars=240,
    )
    if reason not in failure_reasons:
        failure_reasons.append(reason)


def _check_compute_plan_headers(
    messages: str, expected: str | None, failure_reasons: list[str]
) -> str:
    """Verify echoed filenames and keep valid headers out of the diagnostic parser."""
    lines: list[str] = []
    for line in messages.splitlines(keepends=True):
        actual = _echoed_plan_basename(line)
        if actual is None:
            lines.append(line)
            continue
        _record_plan_mismatch(expected, actual, "compute header", failure_reasons)
        # ras-commander 0.127 treats an echoed title as a diagnostic when its
        # filename contains parentheses. Keep the original line in the QA tail.
        lines.append("\n" if line.endswith(("\r", "\n")) else "")
    return "".join(lines)


def _read_compute_messages(
    handle: h5py.File, check_cancelled: Callable[[], None] | None = None
) -> str:
    """Read only the embedded HDF log, preserving every record of string arrays."""
    dataset = handle.get(_COMPUTE_MESSAGES_PATH)
    if dataset is None:
        return ""
    if not isinstance(dataset, h5py.Dataset):
        raise TypeError(f"'{_COMPUTE_MESSAGES_PATH}' is not an HDF5 dataset.")
    if dataset.shape is None or dataset.size == 0:
        return ""
    if h5py.check_string_dtype(dataset.dtype) is None:
        raise ValueError("Compute messages dataset is not text.")

    def decode(value: Any) -> str:
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace").rstrip("\0")
        return str(value).rstrip("\0")

    if dataset.ndim == 0:
        return decode(dataset[()])

    lines: list[str] = []
    for start in range(0, dataset.shape[0], 1024):
        if check_cancelled is not None:
            check_cancelled()
        for record in dataset[start : start + 1024].flat:
            text = decode(record)
            lines.append(text if text.endswith(("\r", "\n")) else text + "\n")
    return "".join(lines)


def _extract_column_float(
    df: pd.DataFrame | None,
    candidate_names: tuple[str, ...],
    *,
    preserve_nonfinite: bool = False,
) -> float | None:
    """Keep explicit NaN/Inf in QA fields distinct from absent optional metrics."""
    if df is None or df.empty:
        return None
    normalized_cols = {str(col).strip().lower(): col for col in df.columns}
    for name in candidate_names:
        actual = normalized_cols.get(name)
        if actual is None:
            continue
        for raw in df[actual]:
            parsed = _parse_float(raw, preserve_nonfinite=preserve_nonfinite)
            if parsed is not None:
                return parsed
    return None


def _nonnegative_float(value: Any) -> float | None:
    parsed = _parse_float(value)
    return parsed if parsed is not None and parsed >= 0.0 else None


def _extract_max_iterations(summary: pd.DataFrame | None) -> int | None:
    value = _extract_column_float(summary, _MAX_ITERATIONS_COLUMNS)
    return int(value) if value is not None and value >= 0.0 and value.is_integer() else None


def _extract_runtime_from_df(runtime_df: pd.DataFrame | None) -> _Runtime:
    """Extract named stage durations from the ras-commander runtime summary."""

    def seconds(process_names: tuple[str, ...]) -> float | None:
        for unit, multiplier in (("s", 1.0), ("ms", 0.001), ("hr", 3600.0)):
            cols = tuple(
                f"{name} ({unit})"
                for proc in process_names
                for name in (proc, f"{proc} time")
            )
            value = _extract_column_float(runtime_df, cols)
            if value is not None and value >= 0.0 and math.isfinite(value * multiplier):
                return value * multiplier
        return None

    return _Runtime(
        seconds(("complete process", "total runtime")),
        seconds(_GEOMPRE_PROCESSES),
        seconds(_UNSTEADY_PROCESSES),
        seconds(_POSTPROCESS_PROCESSES + ("post-processing", "post-processor")),
    )


def _extract_runtime_from_compute_processes(hdf_path: Path) -> _Runtime:
    """Read the process table, including stages absent from ras-commander's summary."""
    try:
        with h5py.File(hdf_path, "r") as handle:
            dataset_path = "Results/Summary/Compute Processes"
            if dataset_path not in handle:
                return _Runtime()
            dataset = handle[dataset_path]
            names = dataset.dtype.names
            if not names or "Process" not in names:
                return _Runtime()

            time_field = None
            divisor = 1000.0
            if "Compute Time (ms)" in names:
                time_field = "Compute Time (ms)"
                divisor = 1000.0
            elif "Compute Time (s)" in names:
                time_field = "Compute Time (s)"
                divisor = 1.0
            if time_field is None:
                return _Runtime()

            rows = np.asarray(dataset[()]).reshape(-1)
    except Exception as exc:
        logger.debug("Direct Compute Processes fallback skipped for %s: %s", hdf_path.name, exc)
        return _Runtime()

    durations: dict[str, float] = {}
    total = 0.0
    for row in rows:
        proc_name = _decode_text(row["Process"]).strip("\0 ").casefold()
        proc_name = " ".join(proc_name.replace("-", " ").split())
        raw_val = _nonnegative_float(row[time_field])
        if raw_val is None:
            continue
        duration = raw_val / divisor
        durations[proc_name] = duration
        total += duration

    def stage(process_names: tuple[str, ...]) -> float | None:
        return next((durations[name] for name in process_names if name in durations), None)

    complete = durations.get("complete process")
    if complete is None and durations:
        complete = _nonnegative_float(total)
    return _Runtime(
        complete,
        stage(_GEOMPRE_PROCESSES),
        stage(_UNSTEADY_PROCESSES),
        stage(_POSTPROCESS_PROCESSES),
    )


def _extract_runtime_and_vol_from_messages(messages: str) -> tuple[_Runtime, float | None]:
    """Parse legacy runtime and volume metrics from the compute log."""
    if not messages:
        return _Runtime(), None
    volume_error_pct = _extract_volume_error_from_messages(messages)
    try:
        parsed = ResultsParser.parse_compute_messages_runtime(messages)
    except Exception as exc:
        logger.debug("parse_compute_messages_runtime failed: %s", exc)
        return _Runtime(), volume_error_pct

    unsteady_seconds = _nonnegative_float(parsed.get("runtime_unsteady_compute_seconds"))
    solver_seconds = _nonnegative_float(parsed.get("runtime_complete_process_seconds"))
    if solver_seconds is None:
        solver_seconds = unsteady_seconds

    # Only actual 'Preprocessing Geometry' rows represent geometric preprocessing;
    # 'Completing Geometry, Flow and Plan' (runtime_geometry_seconds) runs even when
    # preprocessed geometry is reused.
    geompre_seconds = _nonnegative_float(parsed.get("runtime_preprocessing_seconds"))

    return _Runtime(solver_seconds, geompre_seconds, unsteady_seconds), volume_error_pct


def _extract_volume_error_from_messages(messages: str) -> float | None:
    """Read the complete signed legacy value; reject partially numeric values."""
    result = None
    for line in messages.splitlines():
        line = line.lstrip()
        label = _VOLUME_ERROR_LABEL_RE.match(line)
        if label is None:
            continue
        token = line[label.end() :].strip().removesuffix("%").rstrip()
        if not _VOLUME_ERROR_NUMBER_RE.fullmatch(token):
            return _MALFORMED_VOLUME_ERROR
        result = float(token.lower().replace("d", "e"))
    return result


def _read_runtime(hdf_path: Path, messages: str) -> tuple[_Runtime, float | None]:
    """Prefer the actual process table, then the library summary, then log timings."""
    direct = _extract_runtime_from_compute_processes(hdf_path)
    summary = _Runtime()
    if None in direct:
        try:
            summary = _extract_runtime_from_df(HdfResultsPlan.get_runtime_data(hdf_path))
        except Exception as exc:
            logger.debug("HdfResultsPlan.get_runtime_data failed for %s: %s", hdf_path.name, exc)
    text, volume_error_pct = _extract_runtime_and_vol_from_messages(messages)
    merged = (
        next((value for value in choices if value is not None), None)
        for choices in zip(direct, summary, text, strict=True)
    )
    return _Runtime(*merged), volume_error_pct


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
    if isinstance(value, (int, float, np.integer, np.floating)) and value in {0, 1}:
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
    lowered = re.sub(r"\b(?:(?:without|no|0) errors?|error[- ]free)\b", "", lowered)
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
    if volume_error_pct is _MALFORMED_VOLUME_ERROR:
        warning_reasons.append("malformed volume error in compute messages")
    elif volume_error_pct is not None and not math.isfinite(volume_error_pct):
        warning_reasons.append("non-finite volume error")
    elif volume_error_pct is not None and abs(volume_error_pct) > max_vol_error_pct_warn:
        actual_text = format_volume_error(abs(volume_error_pct), limit=max_vol_error_pct_warn)
        limit_text = format_volume_limit(max_vol_error_pct_warn)
        warning_reasons.append(f"absolute volume error {actual_text} > {limit_text}")
    if max_wsel_error is not None and not math.isfinite(max_wsel_error):
        warning_reasons.append("non-finite max WSEL error")
    elif max_wsel_error is not None and abs(max_wsel_error) > max_wsel_error_warn:
        actual = abs(max_wsel_error)
        limit = 0.0 if max_wsel_error_warn == 0.0 else max_wsel_error_warn
        actual_text = f"{actual:.6g}"
        limit_text = f"{limit:.6g}"
        if actual_text == limit_text:
            for digits in range(7, 18):
                actual_text = f"{actual:.{digits}g}"
                limit_text = f"{limit:.{digits}g}"
                if actual_text != limit_text:
                    break
        warning_reasons.append(f"max WSEL error {actual_text} > {limit_text}")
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
        volume = format_volume_error(volume_error_pct, limit=max_vol_error_pct_warn)
        parts.append(f"Vol Err: {volume}")
    if max_wsel_error is not None:
        parts.append(f"Max WSEL Err: {format_wsel_number(max_wsel_error)}")
    return " | ".join(parts)


def _is_expected_omp_affinity_notice(line: str) -> bool:
    """Return True only for the exact expected Intel OpenMP affinity override notice."""
    return " ".join(line.split()) == _EXPECTED_OMP_AFFINITY_NOTICE


def _filter_expected_omp_affinity_notices(messages: str) -> tuple[str, int]:
    """Filter exact expected OMP #182 affinity notices before actionable warning parsing."""
    if not messages:
        return messages, 0
    filtered_lines: list[str] = []
    filtered_count = 0
    for raw_line in messages.splitlines(keepends=True):
        if _is_expected_omp_affinity_notice(raw_line):
            filtered_count += 1
            filtered_lines.append("\n" if raw_line.endswith(("\r", "\n")) else "")
            continue
        filtered_lines.append(raw_line)
    if filtered_count == 0:
        return messages, 0
    return "".join(filtered_lines), filtered_count


def _inspect_hdf(
    path: Path,
    *,
    max_vol_error_pct_warn: float = 1.0,
    max_wsel_error_warn: float = 0.1,
    ignore_expected_omp_affinity_warning: bool = False,
) -> PlanQaMetrics:
    """Internal HDF QA inspector with scoped expected OMP affinity notice handling."""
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

    # Read embedded messages (completion never depends on a sidecar text log)
    # and explicit HEC-RAS completion flags / unsteady Solution attributes.
    completion_failure_reasons: list[str] = []
    expected_plan = _plan_basename(hdf_path.name) if hdf_path.suffix.lower() == ".hdf" else None
    raw_unsteady_solution: Any = None
    try:
        with h5py.File(hdf_path, "r") as handle:
            try:
                messages = _read_compute_messages(handle)
            except Exception as exc:
                return PlanQaMetrics(
                    completion_verified=False,
                    error_count=1,
                    summary_message=(
                        f"Unreadable compute messages dataset in {hdf_path.name}: {exc}"
                    ),
                )

            plan_info = handle.get(_PLAN_INFORMATION_PATH)
            if plan_info is not None:
                _record_plan_mismatch(
                    expected_plan,
                    _plan_basename(plan_info.attrs.get("Plan Filename")),
                    f"HDF '/{_PLAN_INFORMATION_PATH}/@Plan Filename'",
                    completion_failure_reasons,
                )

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

    parse_messages = _check_compute_plan_headers(
        messages, expected_plan, completion_failure_reasons
    )
    if ignore_expected_omp_affinity_warning:
        parse_messages, filtered_omp_count = _filter_expected_omp_affinity_notices(parse_messages)
        if filtered_omp_count:
            logger.info(
                "Ignored %d expected OpenMP affinity override notice(s) in %s (OMP #182).",
                filtered_omp_count,
                hdf_path.name,
            )

    # 1. Parse compute messages via ras-commander.
    parsed_msgs = ResultsParser.parse_compute_messages(parse_messages)
    has_complete_process = bool(parsed_msgs.get("completed", False))
    error_count = int(parsed_msgs.get("error_count", 0))
    warning_count = int(parsed_msgs.get("warning_count", 0))
    first_error_line = parsed_msgs.get("first_error_line")
    if first_error_line is not None:
        first_error_line = _sanitize_single_line(str(first_error_line), max_chars=200) or None

    first_warning_line: str | None = None
    if warning_count > 0:
        first_warning_line = _extract_first_warning_line(
            parse_messages,
            diagnostics=parsed_msgs.get("diagnostics"),
        )

    tail = _extract_tail(messages, limit=DEFAULT_TAIL_LINES)

    # 2. Extract solver and stage runtimes and the legacy volume-error fallback.
    runtime, msg_vol_pct = _read_runtime(hdf_path, messages)

    # 3. Extract unsteady volume accounting error % and max WSEL error when available.
    is_steady = False
    try:
        is_steady = bool(HdfResultsPlan.is_steady_plan(hdf_path))
    except Exception as exc:
        logger.debug("HdfResultsPlan.is_steady_plan failed for %s: %s", hdf_path.name, exc)

    volume_error_pct: float | None = None
    max_wsel_error: float | None = None
    max_iterations: int | None = None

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
        volume_error_pct = _extract_column_float(
            vol_df, _VOLUME_ERROR_PCT_COLUMNS, preserve_nonfinite=True
        )
        if volume_error_pct is None:
            volume_error_pct = msg_vol_pct

        try:
            unsteady_df = HdfResultsPlan.get_unsteady_summary(hdf_path)
        except Exception as exc:
            logger.debug(
                "HdfResultsPlan.get_unsteady_summary unavailable for %s: %s", hdf_path.name, exc
            )
            unsteady_df = None
        max_wsel_error = _extract_column_float(
            unsteady_df, _MAX_WSEL_ERROR_COLUMNS, preserve_nonfinite=True
        )
        max_iterations = _extract_max_iterations(unsteady_df)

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
        solver_seconds=runtime.solver,
        geompre_seconds=runtime.geompre,
        volume_error_pct=volume_error_pct,
        max_wsel_error=max_wsel_error,
        warning_count=warning_count,
        error_count=error_count,
        summary_message=summary_message,
        compute_messages_tail=tail,
        unsteady_seconds=runtime.unsteady,
        postprocess_seconds=runtime.postprocess,
        max_iterations=max_iterations,
    )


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
    return _inspect_hdf(
        path,
        max_vol_error_pct_warn=max_vol_error_pct_warn,
        max_wsel_error_warn=max_wsel_error_warn,
        ignore_expected_omp_affinity_warning=False,
    )


def classify_qa(metrics: PlanQaMetrics, config: BatchConfig) -> PlanState:
    """Classify verified HDF QA metrics into COMPLETED, COMPLETED_WITH_WARNINGS, or FAILED.

    Thresholds are evaluated in the project-native units configured on ``config``
    (``max_vol_error_pct_warn`` in percent, ``max_wsel_error_warn`` in project length units).
    """
    if not metrics.completion_verified or metrics.error_count > 0:
        return PlanState.FAILED

    vol_warn = metric_needs_review(metrics.volume_error_pct, config.max_vol_error_pct_warn)
    wsel_warn = metric_needs_review(metrics.max_wsel_error, config.max_wsel_error_warn)
    msg_warn = metrics.warning_count > 0

    if vol_warn or wsel_warn or msg_warn:
        return PlanState.COMPLETED_WITH_WARNINGS

    return PlanState.COMPLETED
