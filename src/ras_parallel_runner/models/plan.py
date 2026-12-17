"""Plan inventory, runtime state, and hydraulic QA data models."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path


class PlanState(StrEnum):
    PENDING = "pending"
    SKIPPED = "skipped"
    QUEUED = "queued"
    PREPROCESSING = "preprocessing"
    STAGING = "staging"
    RUNNING = "running"
    VERIFYING = "verifying"
    CONSOLIDATING = "consolidating"
    COMPLETED = "completed"
    COMPLETED_WITH_WARNINGS = "completed_with_warnings"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ExistingResultStatus(StrEnum):
    MISSING = "missing"
    STALE = "stale"
    COMPLETE = "complete"
    INCOMPLETE = "incomplete"


def metric_needs_review(value: float | None, limit: float) -> bool:
    """Missing metrics are optional; non-finite and out-of-range values warrant review."""
    return value is not None and (not math.isfinite(value) or abs(value) > limit)


def format_error_number(value: float | None, *, suffix: str = "") -> str:
    """Display hydraulic errors to six decimal places, suppressing sub-resolution noise."""
    if value is None or not math.isfinite(value):
        return "--"
    if abs(value) < 0.000001:
        value = 0.0
    return f"{value:.6f}{suffix}"


def format_volume_error(value: float | None, *, limit: float | None = None) -> str:
    """Format the signed percentage independently of the caller's warning limit."""
    return format_error_number(value, suffix="%")


def format_wsel_number(value: float | None) -> str:
    """Format a WSEL error without its project-specific length unit."""
    return format_error_number(value)


def format_limit(limit: float) -> str:
    """Keep configured thresholds exact, including ones smaller than display precision."""
    return f"{Decimal(str(limit)):f}"


def format_volume_limit(limit: float) -> str:
    """Show the exact warning limit, with two decimal places when possible."""
    text = f"{limit:.2f}"
    return f"{text if float(text) == limit else format_limit(limit)}%"


def format_error_warning(
    label: str, value: float | None, limit: float, *, unit: str = ""
) -> str:
    """Describe a flagged magnitude without claiming that two equal numbers differ."""
    if value is None or not math.isfinite(value):
        return f"non-finite {label}"
    suffix = f" {unit}" if unit and unit != "%" else unit
    threshold = format_volume_limit(limit) if unit == "%" else format_limit(limit) + suffix
    magnitude = format_error_number(abs(value))
    if float(magnitude) <= limit:
        return f"{label} exceeded {threshold} before rounding"
    return f"{label} {magnitude}{suffix} exceeded {threshold}"


@dataclass
class PlanQaMetrics:
    """Post-run HDF verification and hydraulic QA metrics for a plan."""

    completion_verified: bool = False
    wall_seconds: float = 0.0
    solver_seconds: float | None = None
    geompre_seconds: float | None = None
    volume_error_pct: float | None = None
    max_wsel_error: float | None = None
    warning_count: int = 0
    error_count: int = 0
    summary_message: str = ""
    compute_messages_tail: list[str] = field(default_factory=list)
    output_hdf: Path | None = None
    retained_worker_dir: Path | None = None
    unsteady_seconds: float | None = None
    postprocess_seconds: float | None = None
    max_iterations: int | None = None
    # Captures the batch classifier's verdict even when execution was skipped.
    has_warnings: bool = False


@dataclass
class PlanDescriptor:
    """Static + existing-result metadata discovered for a single HEC-RAS plan."""

    plan_number: str
    plan_title: str = ""
    short_id: str = ""
    geometry_number: str = ""
    flow_number: str = ""
    is_steady: bool = False
    configured_cores: int | None = None
    existing_status: ExistingResultStatus = ExistingResultStatus.MISSING
    prior_runtime_seconds: float | None = None
    plan_file: Path | None = None
    hdf_file: Path | None = None
    input_files: tuple[Path, ...] = ()
    input_dirs: tuple[Path, ...] = ()
    stale_reason: str = field(default="", init=False, compare=False)

    @property
    def flow_type_label(self) -> str:
        return "Steady" if self.is_steady else "Unsteady"

    @property
    def plan_tag(self) -> str:
        return f"p{self.plan_number}"


@dataclass
class PlanJob:
    """Mutable execution state for a queued/active/completed plan in a batch."""

    descriptor: PlanDescriptor
    selected: bool = False
    state: PlanState = PlanState.PENDING
    worker_id: int | None = None
    stage: str = ""
    progress_percent: float | None = None
    sim_time: str = ""
    eta_seconds: float | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    status_message: str = ""
    qa: PlanQaMetrics = field(default_factory=PlanQaMetrics)

    @property
    def plan_number(self) -> str:
        return self.descriptor.plan_number

    @property
    def needs_review(self) -> bool:
        return self.state is PlanState.COMPLETED_WITH_WARNINGS or (
            self.state is PlanState.SKIPPED and self.qa.has_warnings
        )
