"""Unit tests for core data models."""

from __future__ import annotations

from pathlib import Path

import pytest

from ras_parallel_runner.models import (
    AffinityMode,
    BatchConfig,
    ExistingResultStatus,
    OutputMode,
    PlanDescriptor,
    PlanJob,
    PlanState,
    QueueOrder,
)


def test_batch_config_defaults_and_properties(tmp_path: Path) -> None:
    cfg = BatchConfig(
        project_prj=tmp_path / "Model.prj",
        ras_exe=Path(r"C:\Program Files (x86)\HEC\HEC-RAS\6.6\Ras.exe"),
        ras_version="6.6",
        selected_plans=["01", "02", "03"],
        max_workers=2,
        num_cores=4,
    )

    assert cfg.total_solver_cores == 8
    assert cfg.output_mode is OutputMode.WORKING_COPY
    assert cfg.queue_order is QueueOrder.TABLE_ORDER
    assert cfg.affinity_mode is AffinityMode.DISABLE_OMP
    assert cfg.disable_omp_affinity is True
    assert cfg.smart_skip is True
    assert cfg.dedup_geompre is True


@pytest.mark.parametrize(
    ("max_workers", "num_cores"),
    [(0, 2), (-1, 2), (2, 0), (2, -4)],
)
def test_batch_config_rejects_non_positive_resources(
    tmp_path: Path, max_workers: int, num_cores: int
) -> None:
    with pytest.raises(ValueError):
        BatchConfig(
            project_prj=tmp_path / "Model.prj",
            ras_exe=Path("Ras.exe"),
            ras_version="6.6",
            selected_plans=["01"],
            max_workers=max_workers,
            num_cores=num_cores,
        )


def test_plan_descriptor_and_job_defaults() -> None:
    desc = PlanDescriptor(
        plan_number="01",
        plan_title="100yr Existing",
        geometry_number="01",
        flow_number="01",
        is_steady=False,
    )
    job = PlanJob(descriptor=desc, selected=True)

    assert desc.plan_tag == "p01"
    assert desc.flow_type_label == "Unsteady"
    assert desc.existing_status is ExistingResultStatus.MISSING
    assert job.plan_number == "01"
    assert job.state is PlanState.PENDING
    assert job.qa.completion_verified is False
