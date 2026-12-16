"""Core configuration dataclasses and enums."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path


class OutputMode(StrEnum):
    WORKING_COPY = "working_copy"
    IN_PLACE = "in_place"


class AffinityMode(StrEnum):
    DISABLE_OMP = "disable_omp"
    DISJOINT_PINNED = "disjoint_pinned"
    HECRAS_DEFAULT = "hecras_default"


class QueueOrder(StrEnum):
    TABLE_ORDER = "table_order"
    LONGEST_FIRST = "longest_first"
    SHORTEST_FIRST = "shortest_first"


def default_scratch_root() -> Path:
    """Return a short local non-synced scratch path on Windows."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "RasParallelRunner" / "scratch"
    return Path.home() / ".ras_parallel_runner" / "scratch"


@dataclass
class AppSettings:
    """Persisted desktop user preferences."""

    recent_projects: list[str] = field(default_factory=list)
    default_scratch_root: Path = field(default_factory=default_scratch_root)
    preferred_ras_exe: Path | None = None
    default_max_workers: int = 2
    default_num_cores: int = 2
    default_output_mode: OutputMode = OutputMode.WORKING_COPY
    default_affinity_mode: AffinityMode = AffinityMode.DISABLE_OMP
    keep_failed_workers: bool = True
    max_vol_error_pct_warn: float = 1.0
    max_wsel_error_warn: float = 0.1


@dataclass
class BatchConfig:
    """Immutable-style configuration snapshot for a single parallel batch run."""

    project_prj: Path
    ras_exe: Path
    ras_version: str
    selected_plans: list[str]
    max_workers: int
    num_cores: int
    output_mode: OutputMode = OutputMode.WORKING_COPY
    dest_folder: Path | None = None
    scratch_root: Path = field(default_factory=default_scratch_root)
    queue_order: QueueOrder = QueueOrder.TABLE_ORDER
    smart_skip: bool = True
    dedup_geompre: bool = True
    clear_geompre: bool = False
    force_geompre: bool = False
    keep_failed_workers: bool = True
    affinity_mode: AffinityMode = AffinityMode.DISABLE_OMP
    max_runtime_seconds: float | None = None
    max_vol_error_pct_warn: float = 1.0
    max_wsel_error_warn: float = 0.1
    compute_sha256: bool = False
    # Per-run consent and execution choices. Never restore write consent from preferences.
    in_place_confirmed: bool = False
    import_external_inputs: bool = False
    remote_profile: Path | None = None
    remote_backend: str | None = None
    remote_profile_digest: str | None = None
    affinity_masks: tuple[tuple[int, ...], ...] = ()
    ram_per_worker_gb: float = 3.0
    # Experiments execute a disposable snapshot; retain the baseline for provenance.
    experiment_source_prj: Path | None = None

    def __post_init__(self) -> None:
        if self.max_workers < 1:
            raise ValueError("max_workers must be >= 1")
        if self.num_cores < 1:
            raise ValueError("num_cores must be >= 1")

    @property
    def total_solver_cores(self) -> int:
        return self.max_workers * self.num_cores

    @property
    def disable_omp_affinity(self) -> bool:
        return self.affinity_mode in {AffinityMode.DISABLE_OMP, AffinityMode.DISJOINT_PINNED}
