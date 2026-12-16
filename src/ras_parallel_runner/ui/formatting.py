"""Shared formatting, unit, and visual presentation helpers for the desktop UI."""

from __future__ import annotations

import math
import re
import shutil
from datetime import datetime
from pathlib import Path

from ras_parallel_runner.models import ExistingResultStatus, PlanDescriptor, PlanJob, PlanState
from ras_parallel_runner.models.plan import metric_needs_review

DEFAULT_VOL_ERROR_PCT_WARN = 1.0
DEFAULT_WSEL_ERROR_WARN_US = 0.10
DEFAULT_WSEL_ERROR_WARN_METRIC = 0.03

_FLOW_SUFFIX_RE = re.compile(r"^\.([fuq])(\d+)$", re.IGNORECASE)


def default_wsel_threshold(is_metric: bool) -> float:
    """Return the roadmap section 3.8 default WSEL warning threshold for project units."""
    return DEFAULT_WSEL_ERROR_WARN_METRIC if is_metric else DEFAULT_WSEL_ERROR_WARN_US


def wsel_unit_label(is_metric: bool) -> str:
    """Return length unit label for WSEL errors."""
    return "m" if is_metric else "ft"


def format_duration(seconds: float | None) -> str:
    """Format elapsed seconds as MM:SS or H:MM:SS."""
    if seconds is None or not math.isfinite(seconds) or seconds < 0:
        return "--:--"
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_component_tag(prefix: str, number: str) -> str:
    """Format a geometry or flow component number with its HEC-RAS prefix."""
    cleaned = number.strip()
    if not cleaned:
        return "--"
    if cleaned.lower().startswith(prefix.lower()):
        return cleaned
    return f"{prefix}{cleaned}"


def flow_component_tag(desc: PlanDescriptor) -> str:
    """Return the flow tag (e.g. ``u01``, ``f01``, ``q01``) using audited inputs when available."""
    cleaned = desc.flow_number.strip()
    if not cleaned:
        return "--"

    expected_num = cleaned
    if len(cleaned) > 1 and cleaned[0].lower() in {"f", "u", "q"} and cleaned[1:].isdigit():
        expected_num = cleaned[1:]

    plan_parent = desc.plan_file.parent if desc.plan_file is not None else None
    plan_stem = desc.plan_file.stem.casefold() if desc.plan_file is not None else None

    for raw_path in desc.input_files:
        path = Path(raw_path)
        if plan_parent is not None and (
            path.parent != plan_parent or path.stem.casefold() != plan_stem
        ):
            continue
        match = _FLOW_SUFFIX_RE.match(path.suffix)
        if match is None:
            continue
        prefix, number = match.group(1).lower(), match.group(2)
        if number == expected_num:
            return f"{prefix}{number}"

    fallback_prefix = "f" if desc.is_steady else "u"
    return format_component_tag(fallback_prefix, desc.flow_number)


def format_wsel(value: float | None, is_metric: bool) -> str:
    """Format a WSEL error value with native units."""
    if value is None or not math.isfinite(value):
        return "--"
    unit = wsel_unit_label(is_metric)
    return f"{value:.3f} {unit}" if is_metric else f"{value:.2f} {unit}"


def format_volume_error(value: float | None) -> str:
    """Format volume accounting error percentage without rounding small non-zero values to 0.00%."""
    if value is None or not math.isfinite(value):
        return "--"
    if value == 0.0:
        return "0.00%"
    if abs(value) < 0.01:
        return f"{value:.4g}%"
    return f"{value:.2f}%"


def suggest_sibling_dest(
    project_prj: Path,
    now: datetime | None = None,
    avoid: Path | None = None,
) -> Path:
    """Suggest a fresh non-existing sibling working-copy destination folder."""
    ts = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    try:
        source_dir = project_prj.resolve().parent
    except OSError:
        source_dir = project_prj.parent
    stem = project_prj.stem or source_dir.name or "RASProject"
    parent = source_dir.parent if source_dir.parent != source_dir else source_dir
    base = f"{stem}_Parallel_{ts}"

    avoid_resolved: Path | None = None
    if avoid is not None:
        try:
            avoid_resolved = avoid.resolve()
        except OSError:
            avoid_resolved = avoid

    candidate = parent / base
    suffix = 2
    while True:
        try:
            cand_resolved = candidate.resolve()
        except OSError:
            cand_resolved = candidate
        same_as_avoid = avoid_resolved is not None and cand_resolved == avoid_resolved
        if not candidate.exists() and not same_as_avoid:
            return candidate
        candidate = parent / f"{base}_{suffix:02d}"
        suffix += 1


def disk_free_gb(path: Path | None) -> float | None:
    """Return free disk space in GB for the nearest existing ancestor of path."""
    if path is None:
        return None
    candidate = path
    try:
        while not candidate.exists():
            parent = candidate.parent
            if parent == candidate:
                return None
            candidate = parent
        usage = shutil.disk_usage(candidate)
        return usage.free / (1024**3)
    except OSError:
        return None


def existing_status_label(status: ExistingResultStatus) -> str:
    """Human-readable label for existing HDF status."""
    mapping = {
        ExistingResultStatus.MISSING: "Missing",
        ExistingResultStatus.STALE: "Stale",
        ExistingResultStatus.COMPLETE: "Complete",
        ExistingResultStatus.INCOMPLETE: "Incomplete",
    }
    return mapping.get(status, str(status))


def state_display_label(state: PlanState) -> str:
    """Human-readable label for a PlanState."""
    mapping = {
        PlanState.PENDING: "Pending",
        PlanState.SKIPPED: "Skipped",
        PlanState.QUEUED: "Queued",
        PlanState.PREPROCESSING: "GeomPre",
        PlanState.STAGING: "Staging",
        PlanState.RUNNING: "Running",
        PlanState.VERIFYING: "Verifying",
        PlanState.CONSOLIDATING: "Copying",
        PlanState.COMPLETED: "Completed",
        PlanState.COMPLETED_WITH_WARNINGS: "Completed (Warn)",
        PlanState.FAILED: "Failed",
        PlanState.CANCELLED: "Cancelled",
    }
    return mapping.get(state, str(state))


def is_active_state(state: PlanState) -> bool:
    """Return True if a plan state represents active execution work."""
    return state in {
        PlanState.PREPROCESSING,
        PlanState.STAGING,
        PlanState.RUNNING,
        PlanState.VERIFYING,
        PlanState.CONSOLIDATING,
    }


def is_terminal_state(state: PlanState) -> bool:
    """Return True if a plan state is a finished batch outcome."""
    return state in {
        PlanState.SKIPPED,
        PlanState.COMPLETED,
        PlanState.COMPLETED_WITH_WARNINGS,
        PlanState.FAILED,
        PlanState.CANCELLED,
    }


def state_palette(state: PlanState, *, dark: bool | None = None) -> tuple[str, str]:
    """Return accessible (foreground_hex, background_hex) colors for a PlanState."""
    from ras_parallel_runner.ui.theme import current_theme

    theme = current_theme(dark=dark)
    if theme.dark:
        if state is PlanState.COMPLETED:
            return ("#bbf7d0", "#143622")
        if state is PlanState.COMPLETED_WITH_WARNINGS:
            return ("#fde68a", "#3b2809")
        if state is PlanState.FAILED:
            return ("#fecaca", "#451a1a")
        if state is PlanState.CANCELLED:
            return ("#cbd5e1", "#334155")
        if state is PlanState.SKIPPED:
            return ("#bfdbfe", "#1e3a5f")
        if is_active_state(state):
            return ("#bae6fd", "#0c3547")
        if state is PlanState.QUEUED:
            return ("#e2e8f0", "#2d3748")
        return ("#cbd5e1", "#252b36")

    if state is PlanState.COMPLETED:
        return ("#14532d", "#dcfce7")
    if state is PlanState.COMPLETED_WITH_WARNINGS:
        return ("#78350f", "#fef3c7")
    if state is PlanState.FAILED:
        return ("#7f1d1d", "#fee2e2")
    if state is PlanState.CANCELLED:
        return ("#475569", "#e2e8f0")
    if state is PlanState.SKIPPED:
        return ("#1e3a8a", "#dbeafe")
    if is_active_state(state):
        return ("#0c4a6e", "#e0f2fe")
    if state is PlanState.QUEUED:
        return ("#334155", "#f1f5f9")
    return ("#475569", "#ffffff")


def format_qa_cell(
    job: PlanJob,
    is_metric: bool,
    max_vol_warn: float = DEFAULT_VOL_ERROR_PCT_WARN,
    max_wsel_warn: float | None = None,
) -> str:
    """Build a concise single-line QA summary for the plan table."""
    wsel_limit = default_wsel_threshold(is_metric) if max_wsel_warn is None else max_wsel_warn
    qa = job.qa
    state = job.state

    if state is PlanState.SKIPPED:
        return "Current"
    if state is PlanState.CANCELLED:
        return "Cancelled"
    if state is PlanState.FAILED:
        if qa.error_count > 0:
            return f"Failed ({qa.error_count} err)"
        return "Failed"
    if state is PlanState.COMPLETED:
        return "OK"
    if state is PlanState.COMPLETED_WITH_WARNINGS:
        reasons: list[str] = []
        if metric_needs_review(qa.volume_error_pct, max_vol_warn):
            vol = format_volume_error(qa.volume_error_pct)
            reasons.append("Vol invalid" if vol == "--" else f"Vol {vol}")
        if metric_needs_review(qa.max_wsel_error, wsel_limit):
            wsel = format_wsel(qa.max_wsel_error, is_metric)
            reasons.append("WSEL invalid" if wsel == "--" else f"WSEL {wsel}")
        if qa.warning_count > 0:
            reasons.append(f"{qa.warning_count} warn")
        return ", ".join(reasons) if reasons else "Warn"
    return "--"
