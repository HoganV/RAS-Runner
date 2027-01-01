"""Typed event payloads emitted by the scheduler/engine layer."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ras_parallel_runner.models.plan import PlanQaMetrics, PlanState


@dataclass(frozen=True)
class PlanStateEvent:
    plan_number: str
    state: PlanState
    worker_id: int | None = None
    message: str = ""


@dataclass(frozen=True)
class PlanProgressEvent:
    plan_number: str
    worker_id: int
    stage: str
    percent: float | None = None
    sim_time: str = ""
    eta_seconds: float | None = None


@dataclass(frozen=True)
class PlanFinishedEvent:
    plan_number: str
    state: PlanState
    metrics: PlanQaMetrics


@dataclass(frozen=True)
class WorkerStatusEvent:
    worker_id: int
    plan_number: str | None
    status_text: str


@dataclass(frozen=True)
class LogEvent:
    timestamp: str
    level: str
    text: str
    worker_id: int | None = None
    plan_number: str | None = None


@dataclass(frozen=True)
class CopybackBlockedEvent:
    """In-place preflight stopped before any worker started."""

    message: str


@dataclass(frozen=True)
class BatchFinishedEvent:
    manifest_path: Path | None
    summary: dict[str, int]
    manifest_error: str | None = None
