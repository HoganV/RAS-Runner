"""Focused unit tests for scheduler HDF verification of expected OMP #182 notices."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from ras_parallel_runner.engine.qa_details import load_qa_details
from ras_parallel_runner.engine.scheduler import BatchScheduler
from ras_parallel_runner.models import (
    AffinityMode,
    BatchConfig,
    ExistingResultStatus,
    PlanDescriptor,
    PlanQaMetrics,
    PlanState,
)

from .test_hdf_qa import _write_unsteady_hdf

_OMP_182 = "OMP: Warning #182: OMP_PLACES: ignored because KMP_AFFINITY has been defined"


def _make_scheduler(
    tmp_path: Path,
    *,
    affinity_mode: AffinityMode = AffinityMode.DISABLE_OMP,
    remote: bool = False,
    hdf_inspector: Any = None,
) -> tuple[Path, PlanDescriptor, BatchScheduler]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    prj, plan_file = tmp_path / "Demo.prj", tmp_path / "Demo.p01"
    prj.write_text("Proj Title=Demo\n", encoding="utf-8")
    plan_file.write_text("Plan Title=Plan 01\n", encoding="utf-8")
    profile = tmp_path / "remote.json" if remote else None
    if profile is not None:
        profile.write_text("{}", encoding="utf-8")
    desc = PlanDescriptor(
        plan_number="01",
        plan_file=plan_file,
        hdf_file=tmp_path / "Demo.p01.hdf",
        existing_status=ExistingResultStatus.COMPLETE,
        input_files=(prj.resolve(), plan_file.resolve()),
    )
    cfg = BatchConfig(
        project_prj=prj, ras_exe=tmp_path / "Ras.exe", ras_version="7.0", selected_plans=["01"],
        max_workers=1, num_cores=1, dest_folder=tmp_path / "dest",
        scratch_root=tmp_path / "scratch", affinity_mode=affinity_mode, remote_profile=profile,
    )
    return prj, desc, BatchScheduler(
        cfg, [desc], emit=lambda _e: None, hdf_inspector=hdf_inspector
    )


@pytest.mark.parametrize(
    ("affinity_mode", "remote", "extra_warn", "expected_state", "expected_warns"),
    [
        (AffinityMode.DISABLE_OMP, False, None, PlanState.COMPLETED, 0),
        (AffinityMode.DISJOINT_PINNED, False, None, PlanState.COMPLETED, 0),
        (AffinityMode.HECRAS_DEFAULT, False, None, PlanState.COMPLETED_WITH_WARNINGS, 1),
        (AffinityMode.DISABLE_OMP, True, None, PlanState.COMPLETED_WITH_WARNINGS, 1),
        (AffinityMode.DISABLE_OMP, False, "WARNING: XS 100", PlanState.COMPLETED_WITH_WARNINGS, 1),
    ],
)
def test_verify_staged_hdf_omp_182_scoping(
    tmp_path: Path,
    affinity_mode: AffinityMode,
    remote: bool,
    extra_warn: str | None,
    expected_state: PlanState,
    expected_warns: int,
) -> None:
    prj, _, sched = _make_scheduler(tmp_path, affinity_mode=affinity_mode, remote=remote)
    hdf = tmp_path / "Demo.p01.hdf"
    body = f"{_OMP_182}\n{extra_warn}\n" if extra_warn else f"{_OMP_182}\n"
    _write_unsteady_hdf(hdf, messages=f"Unsteady\n{body}Complete Process\n")

    metrics, qa_state = sched._verify_staged_hdf(prj, "01", time.monotonic() - 1.0)
    assert (qa_state, metrics.warning_count) == (expected_state, expected_warns)
    assert _OMP_182 in metrics.compute_messages_tail
    if extra_warn:
        assert extra_warn in metrics.summary_message and _OMP_182 not in metrics.summary_message
    elif expected_warns == 1:
        assert _OMP_182 in metrics.summary_message
    else:
        details = load_qa_details(
            hdf, retained_worker_dir=None, plan_number="01",
            project_stem="Demo", cancel=threading.Event(),
        )
        assert _OMP_182 in details.messages


def test_verify_staged_hdf_custom_inspector_and_smart_skip_unchanged(tmp_path: Path) -> None:
    calls: list[tuple[Path, float, float]] = []

    def _custom(
        path: Path, *, max_vol_error_pct_warn: float = 1.0, max_wsel_error_warn: float = 0.1
    ) -> PlanQaMetrics:
        calls.append((path, max_vol_error_pct_warn, max_wsel_error_warn))
        return PlanQaMetrics(completion_verified=True, summary_message="Custom OK")

    prj, _, custom_sched = _make_scheduler(tmp_path / "a", hdf_inspector=_custom)
    staged = prj.with_name("Demo.p01.hdf")
    staged.write_bytes(b"x")
    metrics, state = custom_sched._verify_staged_hdf(prj, "01", time.monotonic())
    assert state is PlanState.COMPLETED and metrics.summary_message == "Custom OK"
    assert calls == [(staged, 1.0, 0.1)]

    prj2, desc2, skip_sched = _make_scheduler(tmp_path / "b")
    existing = prj2.with_name("Demo.p01.hdf")
    _write_unsteady_hdf(existing, messages=f"Unsteady\n{_OMP_182}\nComplete Process\n")
    os.utime(existing, (time.time() + 10.0, time.time() + 10.0))
    skipped = skip_sched._check_existing_results()
    skip_sched._enqueue_jobs(skipped)
    job = skip_sched.jobs[0]
    assert job.descriptor is desc2 and job.needs_review
    assert job.state is PlanState.SKIPPED and job.qa.warning_count == 1
    assert _OMP_182 in job.qa.summary_message
