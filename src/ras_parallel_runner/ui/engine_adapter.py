"""Adapter layer over ras_parallel_runner.engine contracts.

Provides an injectable ``EngineServices`` gateway for ``MainWindow`` so production
calls delegate directly to the engine modules while GUI tests can substitute
deterministic fake services.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Protocol, runtime_checkable

from ras_parallel_runner.engine import (
    hardware,
    project_loader,
    ras_discovery,
    scheduler,
)
from ras_parallel_runner.engine._pause_state import PAUSE_STAGES as PAUSE_STAGES
from ras_parallel_runner.engine._pause_state import PAUSED_STAGE as PAUSED_STAGE
from ras_parallel_runner.engine._pause_state import PAUSED_STAGES as PAUSED_STAGES
from ras_parallel_runner.engine._pause_state import RESUMING_STAGE as RESUMING_STAGE
from ras_parallel_runner.models import BatchConfig, PlanDescriptor


@runtime_checkable
class ProjectSnapshotLike(Protocol):
    plans: list[PlanDescriptor]
    warnings: list[str]
    is_metric: bool
    project_prj: Path


@runtime_checkable
class RasInstallationLike(Protocol):
    exe: Path
    version: str


@runtime_checkable
class HardwareInfoLike(Protocol):
    physical_cores: int
    logical_cores: int
    available_ram_gb: float
    total_ram_gb: float


@runtime_checkable
class SchedulerLike(Protocol):
    def run(self) -> None: ...
    def retry_manifest(self) -> Path: ...
    def pause_all(self) -> bool: ...
    def resume_all(self) -> bool: ...
    def stop_after_current(self) -> None: ...
    def cancel_all(self) -> None: ...
    def cancel_plan(self, plan_number: str) -> bool: ...
    def move_to_top(self, plan_number: str) -> bool: ...
    def lower_worker_limit(self, limit: int) -> bool: ...


class EngineServices:
    """Default production gateway delegating to ras_parallel_runner.engine."""

    def load_project(
        self, project_prj: Path, ras_exe: Path | None = None
    ) -> ProjectSnapshotLike:
        return project_loader.load_project(project_prj, ras_exe=ras_exe)

    def discover_installations(self) -> list[RasInstallationLike]:
        return list(ras_discovery.discover_installations())

    def identify_installation(self, exe: Path) -> RasInstallationLike:
        return ras_discovery.identify_installation(exe)

    def check_tcu(self, exe: Path, version: str) -> tuple[bool, str]:
        return ras_discovery.check_tcu(exe, version)

    def detect_hardware(self) -> HardwareInfoLike:
        return hardware.detect_hardware()

    def assess_budget(
        self,
        info: HardwareInfoLike,
        workers: int,
        cores: int,
        ram_per_worker_gb: float = 3.0,
    ) -> tuple[str, str]:
        return hardware.assess_budget(
            info,  # type: ignore[arg-type]
            workers=workers,
            cores=cores,
            ram_per_worker_gb=ram_per_worker_gb,
        )

    def create_scheduler(
        self,
        config: BatchConfig,
        plans: list[PlanDescriptor],
        emit: Callable[[object], None],
    ) -> SchedulerLike:
        return scheduler.BatchScheduler(config=config, plans=plans, emit=emit)

    def export_csv(self, manifest_path: Path, output_path: Path) -> None:
        from ras_parallel_runner.engine import manifest

        manifest.export_csv(manifest_path, output_path)

    def export_json(self, manifest_path: Path, output_path: Path) -> None:
        from ras_parallel_runner.engine import manifest

        manifest.export_json(manifest_path, output_path)

    def export_markdown(self, manifest_path: Path, output_path: Path) -> None:
        from ras_parallel_runner.engine import manifest

        manifest.export_markdown(manifest_path, output_path)

    def retry_plans(self, manifest_path: Path, project_prj: Path) -> list[str]:
        from ras_parallel_runner.engine import manifest

        return list(manifest.retry_plans(manifest_path, project_prj))
