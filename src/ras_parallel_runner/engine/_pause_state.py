"""Shared, platform-independent pause request and solver observations."""

from __future__ import annotations

import threading
from enum import Enum, auto


class PauseRequest(threading.Event):
    """Distinguish new holds even if a release and re-hold fall between two polls."""

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._generation = 0

    def set(self) -> None:
        with self._lock:
            if not self.is_set():
                self._generation += 1
                super().set()

    def clear(self) -> None:
        with self._lock:
            super().clear()

    def snapshot(self) -> tuple[bool, int]:
        with self._lock:
            return self.is_set(), self._generation


class SolverState(Enum):
    RUNNING = auto()
    PAUSED = auto()
    MANUAL_PAUSE = auto()
    MANUAL_RESUME = auto()
    PENDING = auto()
    UNAVAILABLE = auto()
    CONFLICT = auto()


# PlanProgressEvent stage names shared by the supervisor and Monitor.
PAUSED_STAGE = "Paused"
MANUAL_PAUSE_STAGE = "Paused (manual)"
RESUME_FAILED_STAGE = "Paused (resume failed)"
PAUSE_FAILED_STAGE = "Running (pause failed)"
PAUSING_STAGE = "Pausing"
RESUMING_STAGE = "Resuming"
PAUSE_UNCONFIRMED = "Pause unconfirmed"
RESUME_UNCONFIRMED = "Resume unconfirmed"
UNKNOWN_PAUSE_STAGE = "Pause state unknown"
PAUSED_STAGES = frozenset({PAUSED_STAGE, MANUAL_PAUSE_STAGE, RESUME_FAILED_STAGE})
PAUSE_STAGES = PAUSED_STAGES | {
    PAUSING_STAGE,
    RESUMING_STAGE,
    PAUSE_FAILED_STAGE,
    PAUSE_UNCONFIRMED,
    RESUME_UNCONFIRMED,
    UNKNOWN_PAUSE_STAGE,
}
