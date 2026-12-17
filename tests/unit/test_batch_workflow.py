"""Cross-component workflow tests for RAS Parallel Runner using synthetic projects.

These tests exercise the real ``project_loader``, ``BatchScheduler``,
``WorkspaceManager``, ``hdf_qa``, and ``manifest`` components end-to-end against
synthetic ``tmp_path`` HEC-RAS projects and ``h5py`` HDF5 outputs.

Only external compute (a synthetic worker or ``PlanRunner.run``) and HEC-RAS Terms & Conditions
checking (``ras_discovery.check_tcu``) are mocked. No real HEC-RAS process is
ever launched.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import h5py
import numpy as np
import pytest

from ras_parallel_runner.models import (
    BatchConfig,
    BatchFinishedEvent,
    ExistingResultStatus,
    LogEvent,
    OutputMode,
    PlanDescriptor,
    PlanFinishedEvent,
    PlanProgressEvent,
    PlanState,
    PlanStateEvent,
)

from ..source_integrity import snapshot_tree

# ---------------------------------------------------------------------------
# Synthetic HEC-RAS Project & HDF5 Fixture Helpers
# ---------------------------------------------------------------------------


def _write_synthetic_plan_hdf(
    hdf_path: Path,
    *,
    project_stem: str,
    plan_number: str,
    plan_title: str,
    complete: bool = True,
    volume_error_pct: float = 0.05,
    max_wsel_error: float = 0.02,
    extra_messages: list[str] | None = None,
    geom_ms: float = 1200.0,
    unsteady_ms: float = 4500.0,
) -> None:
    """Create a synthetic HEC-RAS 6.6-compatible plan HDF5 file via ``h5py``."""
    messages = [
        "Computation Task",
        "Preprocessing Geometry",
        "Unsteady Flow Computations",
    ]
    if extra_messages:
        messages.extend(extra_messages)
    if complete:
        messages.append("Complete Process")
    messages_text = "\n".join(messages) + "\n"

    with h5py.File(hdf_path, "w") as handle:
        plan_info = handle.create_group("Plan Data/Plan Information")
        plan_info.attrs["Plan Filename"] = np.bytes_(f"{project_stem}.p{plan_number}")
        plan_info.attrs["Plan Name"] = np.bytes_(plan_title)
        plan_info.attrs["Simulation Start Time"] = np.bytes_("01Jan2025 00:00:00")
        plan_info.attrs["Simulation End Time"] = np.bytes_("01Jan2025 06:00:00")

        summary = handle.create_group("Results/Summary")
        summary.create_dataset(
            "Compute Messages (text)",
            data=np.bytes_(messages_text),
        )
        process_dtype = np.dtype(
            [
                ("Process", "S48"),
                ("Filename", "S48"),
                ("Compute Time (ms)", "<f8"),
            ]
        )
        process_rows = np.array(
            [
                (
                    b"Preprocessing Geometry",
                    f"{project_stem}.g01.hdf".encode("ascii"),
                    geom_ms,
                ),
                (
                    b"Unsteady Flow Computations",
                    f"{project_stem}.p{plan_number}.hdf".encode("ascii"),
                    unsteady_ms,
                ),
            ],
            dtype=process_dtype,
        )
        summary.create_dataset("Compute Processes", data=process_rows)

        unsteady_summary = handle.create_group("Results/Unsteady/Summary")
        unsteady_summary.attrs["Maximum WSEL Error"] = float(max_wsel_error)

        vol_acct = unsteady_summary.create_group("Volume Accounting")
        vol_acct.attrs["Error Percent"] = float(volume_error_pct)
        vol_acct.attrs["Error"] = float(abs(volume_error_pct) * 2.0)
        vol_acct.attrs["Vol Accounting in"] = np.bytes_("Acre Feet")


def _create_synthetic_project(
    tmp_path: Path,
    plan_numbers: list[str],
    *,
    stem: str = "SyntheticModel",
) -> tuple[Path, Path]:
    """Create a realistic synthetic HEC-RAS project tree and fake ``Ras.exe``."""
    project_dir = tmp_path / "source_project"
    project_dir.mkdir(parents=True, exist_ok=True)

    prj_lines = [
        f"Proj Title={stem} Workflow Test",
        f"Current Plan=p{plan_numbers[0]}",
        "English Units",
        "Geom File=g01",
    ]
    for num in plan_numbers:
        prj_lines.append(f"Unsteady File=u{num}")
    for num in plan_numbers:
        prj_lines.append(f"Plan File=p{num}")

    project_prj = project_dir / f"{stem}.prj"
    project_prj.write_text("\n".join(prj_lines) + "\n", encoding="utf-8")

    (project_dir / f"{stem}.g01").write_text(
        "Geom Title=Base Geometry\nProgram Version=6.60\n",
        encoding="utf-8",
    )
    with h5py.File(project_dir / f"{stem}.g01.hdf", "w") as geom_hdf:
        geom_hdf.create_group("Geometry")

    (project_dir / "Boundary.dss").write_bytes(b"SYNTHETIC-DSS-INPUT-DATA")
    (project_dir / f"{stem}.rasmap").write_text(
        "<RASMapper><Version>2.0.0</Version></RASMapper>\n",
        encoding="utf-8",
    )

    terrain_dir = project_dir / "Terrain"
    terrain_dir.mkdir(exist_ok=True)
    (terrain_dir / "dem.tif").write_bytes(b"SYNTHETIC-TERRAIN-RASTER")

    for num in plan_numbers:
        (project_dir / f"{stem}.u{num}").write_text(
            f"Flow Title=Event {num}\nProgram Version=6.60\nDSS File=Boundary.dss\n",
            encoding="utf-8",
        )
        (project_dir / f"{stem}.p{num}").write_text(
            "\n".join(
                [
                    f"Plan Title=Synthetic Plan {num}",
                    "Program Version=6.60",
                    f"Short Identifier=P{num}",
                    "Simulation Date=01JAN2025,0000,01JAN2025,0600",
                    "Geom File=g01",
                    f"Flow File=u{num}",
                    "Run HTab=-1",
                    "Run UNet=-1",
                    "Run PostProcess=-1",
                    "UNET D2 Cores=2",
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    fake_ras_exe = tmp_path / "hecras" / "6.6" / "Ras.exe"
    fake_ras_exe.parent.mkdir(parents=True, exist_ok=True)
    fake_ras_exe.write_bytes(b"FAKE-RAS-EXECUTABLE")

    return project_prj, fake_ras_exe


def _import_engine_components() -> tuple[Any, Any, Any, Any, Any, Any]:
    """Import all real engine components exercised by the cross-component suite."""
    from ras_parallel_runner.engine import (
        hdf_qa,
        manifest,
        project_loader,
        ras_discovery,
        runner,
        scheduler,
    )

    return hdf_qa, manifest, project_loader, ras_discovery, runner, scheduler


def _extract_manifest_records(manifest_data: dict[str, Any]) -> list[dict[str, Any]]:
    records = manifest_data.get("plans")
    if records is None:
        records = manifest_data.get("jobs")
    assert isinstance(records, list), "Manifest JSON must contain a 'plans' or 'jobs' list"
    return [row for row in records if isinstance(row, dict)]


# ---------------------------------------------------------------------------
# Cross-Component Workflow Tests
# ---------------------------------------------------------------------------


def _synthetic_worker(request: Any, messages: Any, start_gate: Any) -> None:
    """Run inside the real PlanRunner subprocess with a multi-burst telemetry stream."""
    assert start_gate.wait(timeout=15)
    prj = request.staged_prj
    assert (prj.parent / "Rain" / "01.tif").read_bytes() == b"revised"
    for n in range(450):
        messages.put({"kind": "log", "text": f"Synthetic timestep {n}"})
    _write_synthetic_plan_hdf(
        prj.with_suffix(f".p{request.plan_number}.hdf"),
        project_stem=prj.stem,
        plan_number=request.plan_number,
        plan_title="Rainfall",
        max_wsel_error=float("nan"),
    )
    messages.put({"kind": "result", "ok": True, "verified": True})


@pytest.mark.parametrize("mode", [OutputMode.WORKING_COPY, OutputMode.IN_PLACE])
def test_mapper_results_geometry_reuse_and_selective_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: OutputMode,
    watch_source,
) -> None:
    """Use real staging, cache validation, HDF QA, DSS routing and reporting across slots."""
    from ras_parallel_runner.engine import geom_dedup

    _, manifest, loader, _, runner, scheduler = _import_engine_components()
    prj, exe = _create_synthetic_project(tmp_path, ["01", "02", "03"])
    prj.with_suffix(".rasmap").write_text(
        '<RASMapper><Geometries><Layer Filename=".\\SyntheticModel.g01.hdf"/></Geometries>'
        '<Results><Layer Filename=".\\SyntheticModel.p01.hdf"/>'
        '<Layer Filename=".\\SyntheticModel.p02.hdf"/></Results></RASMapper>'
    )
    for number in ("01", "02"):
        with prj.with_suffix(f".p{number}").open("a") as file:
            file.write("DSS File=Shared.dss\n")
    prj.with_suffix(".p03.hdf").write_bytes(b"unselected result")
    is_in_place = mode is OutputMode.IN_PLACE
    if is_in_place:
        before = snapshot_tree(prj.parent)
    else:
        watch_source(prj.parent)
    snapshot = loader.load_project(prj)
    out = prj.parent if is_in_place else tmp_path / "out"
    cfg = BatchConfig(
        prj, exe, "6.6", ["01", "02"], max_workers=1, num_cores=1, smart_skip=False,
        output_mode=mode, dest_folder=out, in_place_confirmed=is_in_place,
        force_geompre=True, compute_sha256=True, scratch_root=tmp_path / "scratch",
    )
    prepared = []
    slots = []

    def fake_compute(self, config, plan, staged_prj, worker_id, emit, cancel):
        staged = staged_prj
        assert staged.parent != prj.parent and staged.parent.is_relative_to(cfg.scratch_root)
        if self._worker_target is geom_dedup._geometry_worker:
            prepared.append(plan.plan_number)
            with h5py.File(staged.with_suffix(".g01.hdf"), "w") as handle:
                handle.attrs["File Type"] = "HEC-RAS Geometry"
                handle.create_dataset("Geometry/Cross Sections/Attributes", data=[1])
            staged.with_suffix(".c01").write_bytes(b"reusable")
            return
        slots.append(staged.parent)
        assert not config.force_geompre
        assert staged.with_suffix(".c01").read_bytes() == b"reusable"
        assert "Run HTab=0" in staged.with_suffix(f".p{plan.plan_number}").read_text()
        assert not (staged.parent / "Shared.dss").exists()
        (staged.parent / "Shared.dss").write_bytes(plan.plan_number.encode())
        (staged.parent / "Boundary.dss").write_bytes(b"temporary modification")
        _write_synthetic_plan_hdf(
            staged.with_suffix(f".p{plan.plan_number}.hdf"), project_stem=prj.stem,
            plan_number=plan.plan_number, plan_title="Test plan",
        )

    monkeypatch.setattr(runner.PlanRunner, "run", fake_compute)
    batch = scheduler.BatchScheduler(
        cfg, snapshot.plans, emit=lambda _: None, tcu_checker=lambda *_: (True, "test")
    )
    result = batch.run()
    assert result.summary["completed"] == 2, [job.qa.summary_message for job in batch.jobs]
    assert prepared == ["01"]
    assert len(slots) == 2 and slots[0] == slots[1] and not slots[0].exists()
    assert result.manifest_path is not None
    assert result.manifest_path.is_relative_to(cfg.scratch_root if is_in_place else out)
    report = json.loads(result.manifest_path.read_bytes())
    assert report["project"]["destination"] == str(out)
    assert manifest.retry_plans(result.manifest_path, prj) == []
    assert not batch.build_retry_config().in_place_confirmed
    for number in ("01", "02"):
        assert (out / f"_dss_outputs/p{number}/Shared.dss").read_bytes() == number.encode()
        assert (out / f"SyntheticModel.p{number}.hdf").is_file()
    assert not (prj.parent / "run_manifest.json").exists()
    if is_in_place:
        after = snapshot_tree(prj.parent)
        assert {name: after[name] for name in before} == before
        assert after.keys() - before.keys() == {
            "SyntheticModel.p01.hdf", "SyntheticModel.p02.hdf", "SyntheticModel.c01",
            "_dss_outputs/", "_dss_outputs/p01/", "_dss_outputs/p02/",
            "_dss_outputs/p01/Shared.dss", "_dss_outputs/p02/Shared.dss",
        }


def _interrupted_worker(request, messages, start_gate):
    """Simulate a solver changing inputs and leaving an incomplete result."""
    assert start_gate.wait(timeout=15)
    project = request.staged_prj
    (project.parent / "Boundary.dss").write_bytes(b"worker edits")
    project.with_suffix(f".p{request.plan_number}.hdf").write_bytes(b"partial")
    if request.plan_number == "01":
        os._exit(42)
    messages.put({"kind": "log", "text": "Partial result written"})
    time.sleep(30)  # The scheduler should cancel this worker on receipt of the message.


def test_crash_and_active_cancellation_leave_source_intact(tmp_path: Path, watch_source) -> None:
    _, _, loader, _, runner, scheduler = _import_engine_components()
    prj, exe = _create_synthetic_project(tmp_path, ["01", "02"])
    watch_source(prj.parent)
    out = tmp_path / "output"
    cfg = BatchConfig(
        prj, exe, "6.6", ["01", "02"], max_workers=2, num_cores=1,
        dest_folder=out, scratch_root=tmp_path / "scratch", dedup_geompre=False,
        max_runtime_seconds=20,
    )

    def cancel_after_write(event):
        if isinstance(event, LogEvent) and event.text == "Partial result written":
            batch.cancel_plan("02")

    batch = scheduler.BatchScheduler(
        cfg, loader.load_project(prj).plans, emit=cancel_after_write,
        tcu_checker=lambda *_: (True, "test"),
        runner=runner.PlanRunner(worker_target=_interrupted_worker),
    )
    result = batch.run()
    assert result.summary["failed"] == result.summary["cancelled"] == 1
    crashed, cancelled = batch.jobs
    assert "exit code 42" in crashed.qa.summary_message
    assert cancelled.state is PlanState.CANCELLED
    assert not list(out.glob("*.p??.hdf"))
    assert (out / "Boundary.dss").read_bytes() == b"SYNTHETIC-DSS-INPUT-DATA"


def _synthetic_remote_worker(dispatch, cleanup, request, messages, start_gate):
    from ras_parallel_runner.engine._workspace_fs import is_link_or_junction

    assert start_gate.wait(timeout=15)
    assert not cleanup and dispatch.profile["backend"] == "docker"
    prj = request.staged_prj
    assert dispatch.directory.parent == prj.parent.parent
    assert not is_link_or_junction(prj.parent / "Terrain")
    assert (prj.parent / "Terrain" / "dem.tif").is_file()
    _write_synthetic_plan_hdf(
        prj.with_suffix(f".p{request.plan_number}.hdf"),
        project_stem=prj.stem,
        plan_number=request.plan_number,
        plan_title="Remote test",
        complete=request.plan_number == "01",
    )
    # Transport succeeded even for the plan missing its local QA evidence.
    messages.put({"kind": "result", "ok": True, "verified": True})


def test_remote_dispatch_requires_local_completion_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, watch_source,
) -> None:
    from ras_parallel_runner.engine import remote

    _, manifest, loader, _, _, scheduler = _import_engine_components()
    numbers = ["01", "02"]
    prj, exe = _create_synthetic_project(tmp_path, numbers)
    watch_source(prj.parent)
    out = tmp_path / "outputs"
    profile = tmp_path / "remote.json"
    profile.write_text(json.dumps({
        "version": 1, "backend": "docker", "ras_executable": "/opt/hecras/6.6/Ras.exe",
        "image": "registry.example.org/ras@sha256:" + "f" * 64,
    }))
    config = BatchConfig(
        prj, exe, "6.6", numbers, max_workers=1, num_cores=1,
        dest_folder=out, scratch_root=tmp_path / "scratch", remote_profile=profile,
    )
    monkeypatch.setattr(remote, "_remote_worker", _synthetic_remote_worker)
    batch = scheduler.BatchScheduler(
        config, loader.load_project(prj).plans, emit=lambda _: None,
        tcu_checker=lambda *_: (True, "test"),
    )
    result = batch.run()
    assert result.manifest_path is not None
    report = json.loads(result.manifest_path.read_bytes())
    assert report["settings"]["execution_backend"] == "docker"
    assert not report["settings"]["dedup_geompre"]
    good, bad = report["plans"]
    assert good["state"] == "completed", good["summary_message"]
    assert bad["state"] == "failed" and not bad["completion_verified"]
    assert (out / "SyntheticModel.p01.hdf").is_file()
    assert not (out / "SyntheticModel.p02.hdf").exists()
    assert (Path(bad["retained_worker_dir"]) / "SyntheticModel.p02.hdf").is_file()
    assert manifest.retry_plans(result.manifest_path, prj) == ["02"]


def test_mismatched_hdf_cannot_be_reused_or_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, watch_source,
) -> None:
    """Both the pre-launch recheck and the final publication gate must bind a result to p01."""
    _, _, loader, _, runner, scheduler = _import_engine_components()
    prj, exe = _create_synthetic_project(tmp_path, ["01", "02"])
    source_result = prj.with_suffix(".p01.hdf")
    _write_synthetic_plan_hdf(
        source_result, project_stem=prj.stem, plan_number="01", plan_title="Original"
    )
    plans = loader.load_project(prj).plans
    assert plans[0].existing_status is ExistingResultStatus.COMPLETE
    _write_synthetic_plan_hdf(
        source_result, project_stem=prj.stem, plan_number="02", plan_title="Wrong plan"
    )
    assert loader.load_project(prj).plans[0].existing_status is ExistingResultStatus.INCOMPLETE
    watch_source(prj.parent)
    executed = []

    def compute(self, config, plan, staged_prj, worker_id, emit, cancel):
        executed.append(plan.plan_number)
        _write_synthetic_plan_hdf(
            staged_prj.with_suffix(".p01.hdf"), project_stem=prj.stem,
            plan_number="01", plan_title="Contradictory header",
            extra_messages=[f"Plan: 'Design' ({prj.stem}.p02)"],
        )

    monkeypatch.setattr(runner.PlanRunner, "run", compute)
    cfg = BatchConfig(
        prj, exe, "7.0", ["01"], 1, 1, dest_folder=tmp_path / "out",
        scratch_root=tmp_path / "scratch", smart_skip=True,
    )
    batch = scheduler.BatchScheduler(
        cfg, plans, emit=lambda _: None, tcu_checker=lambda *_: (True, "test"),
    )
    result = batch.run()
    assert executed == ["01"]
    assert result.summary["failed"] == 1
    assert "plan filename mismatch" in batch.jobs[0].qa.summary_message
    assert not (cfg.dest_folder / source_result.name).exists()
    assert batch.jobs[0].qa.output_hdf is None


def test_smart_skip_checks_terrain_links_after_mapper_saves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, watch_source,
) -> None:
    """Saving result layers is harmless; rebinding a terrain to an older file isn't."""
    _, _, loader, _, runner, scheduler = _import_engine_components()
    prj, exe = _create_synthetic_project(tmp_path, ["01", "02"])
    terrain = prj.parent / "Terrain"
    for filename in ("Base.hdf", "East.hdf", "West.hdf"):
        with h5py.File(terrain / filename, "w") as handle:
            handle.create_group("Terrain")

    mapper = prj.with_suffix(".rasmap")

    def save_mapper(east: str, west: str) -> None:
        mapper.write_text(
            '<RASMapper><Terrains><Layer Name="Base" Filename="./Terrain/Base.hdf"/>'
            f'<Layer Name="East" Filename="./Terrain/{east}"/>'
            f'<Layer Name="West" Filename="./Terrain/{west}"/></Terrains>'
            '<Results><Layer Filename="./SyntheticModel.p01.hdf"/></Results></RASMapper>'
        )

    for number in ("01", "02"):
        hdf = prj.with_suffix(f".p{number}.hdf")
        _write_synthetic_plan_hdf(
            hdf, project_stem=prj.stem, plan_number=number, plan_title="Existing",
        )
        with h5py.File(hdf, "a") as handle:
            geometry = handle.create_group("Geometry")
            geometry.attrs["Terrain Layername"] = b"Base"
            geometry.attrs["Terrain Filename"] = rb".\Terrain\Base.hdf"
            if number == "02":
                area = geometry.create_group("2D Flow Areas/Floodplain")
                area.attrs["Terrain Layername"] = b"East"
                area.attrs["Terrain Filename"] = rb".\Terrain\East.hdf"

    # Mapper registers the results after the last HDF was written.
    save_mapper("East.hdf", "West.hdf")
    newer = hdf.stat().st_mtime + 10
    os.utime(mapper, (newer, newer))
    plans = loader.load_project(prj).plans
    assert len(plans) == 2
    assert all(p.existing_status is ExistingResultStatus.COMPLETE for p in plans)

    # The set of files and their mtimes stay the same. Only p02's 2D area
    # refers to a layer that is now mapped to a different terrain.
    save_mapper("West.hdf", "East.hdf")
    os.utime(mapper, (newer + 10, newer + 10))
    watch_source(prj.parent)
    reloaded = loader.load_project(prj).plans
    assert reloaded[0].existing_status is ExistingResultStatus.COMPLETE
    assert reloaded[1].existing_status is ExistingResultStatus.STALE
    assert "SyntheticModel.rasmap" in reloaded[1].stale_reason

    executed = []

    def compute(self, config, plan, staged_prj, worker_id, emit, cancel):
        executed.append(plan.plan_number)
        _write_synthetic_plan_hdf(
            staged_prj.with_suffix(f".p{plan.plan_number}.hdf"),
            project_stem=prj.stem, plan_number=plan.plan_number, plan_title="Updated",
        )

    monkeypatch.setattr(runner.PlanRunner, "run", compute)
    cfg = BatchConfig(
        prj, exe, "6.6", ["01", "02"], max_workers=1, num_cores=1, smart_skip=True,
        dest_folder=tmp_path / "out", scratch_root=tmp_path / "scratch",
    )
    result = scheduler.BatchScheduler(
        cfg, plans, emit=lambda _: None, tcu_checker=lambda *_: (True, "test"),
    ).run()
    assert result.summary["skipped"] == 1
    assert executed == ["02"]


@pytest.mark.parametrize("external", [False, True])
def test_smart_skip_rechecks_terrain_assets_and_stages_changed_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, external: bool, watch_source,
) -> None:
    _, _, loader, _, runner, scheduler = _import_engine_components()
    prj, exe = _create_synthetic_project(tmp_path, ["01"])
    terrain = (tmp_path if external else prj.parent) / "Surface"
    terrain.mkdir()
    link = "../Surface" if external else "./Surface"
    prj.with_suffix(".rasmap").write_text(
        f'<RASMapper><Terrains><Layer Filename="{link}/Terrain.hdf"/></Terrains></RASMapper>'
    )
    with h5py.File(terrain / "Terrain.hdf", "w") as hdf:
        hdf.create_group("Terrain/base").attrs["File"] = b"elevations.tif"
    (terrain / "elevations.tif").write_bytes(b"base")
    (terrain / "Terrain.vrt").write_text(
        '<VRTDataset><VRTRasterBand><Histograms><HistItem><HistMin>0</HistMin></HistItem>'
        '</Histograms><ComplexSource><SourceFilename relativeToVRT="1">tiles/index.vrt'
        '</SourceFilename></ComplexSource></VRTRasterBand></VRTDataset>'
    )
    (terrain / "tiles").mkdir()
    (terrain / "tiles" / "index.vrt").write_text(
        '<VRTDataset><SourceFilename relativeToVRT="1">north.tif</SourceFilename></VRTDataset>'
    )
    tile = terrain / "tiles" / "north.tif"
    tile.write_bytes(b"north")
    hdf = prj.with_suffix(".p01.hdf")
    _write_synthetic_plan_hdf(hdf, project_stem=prj.stem, plan_number="01", plan_title="Existing")
    (terrain / "unrelated.tif").write_bytes(b"not a dependency")
    snapshot = loader.load_project(prj)
    plan = snapshot.plans[0]
    assert plan.existing_status is ExistingResultStatus.COMPLETE
    assert tile in plan.input_files and terrain / "elevations.tif" in plan.input_files
    if external:
        tile.write_bytes(b"revised north")
        newer = hdf.stat().st_mtime + 10
        os.utime(tile, (newer, newer))
    else:
        # A newly supplied world file can have an older timestamp than the HDF.
        sidecar = tile.with_suffix(".tfw")
        sidecar.write_bytes(b"world file")
        os.utime(sidecar, (1000, 1000))
    watch_source(prj.parent)
    if external:
        watch_source(terrain)

    def compute(self, config, plan, staged_prj, worker_id, emit, cancel):
        base = staged_prj.parent
        folder = next((base / "_external_inputs").iterdir()) if external else base / "Surface"
        assert (folder / "elevations.tif").read_bytes() == b"base"
        assert (folder / "tiles" / "north.tif").read_bytes() == tile.read_bytes()
        if not external:
            assert (folder / "tiles" / "north.tfw").read_bytes() == b"world file"
        _write_synthetic_plan_hdf(
            staged_prj.with_suffix(".p01.hdf"),
            project_stem=prj.stem, plan_number="01", plan_title="Updated",
        )

    monkeypatch.setattr(runner.PlanRunner, "run", compute)
    cfg = BatchConfig(
        prj, exe, "6.6", ["01"], 1, 1, dest_folder=tmp_path / "copy",
        scratch_root=tmp_path / "scratch", import_external_inputs=external,
    )
    batch = scheduler.BatchScheduler(
        cfg, snapshot.plans, emit=lambda _: None, tcu_checker=lambda *_: (True, "test")
    )
    result = batch.run()
    assert result.manifest_path is not None
    record = json.loads(result.manifest_path.read_bytes())["plans"][0]
    assert record["state"] == "completed", record["summary_message"]


def test_changed_raster_after_load_runs_worker_and_publishes_qa_warning(
    tmp_path: Path,
    watch_source,
) -> None:
    """Only the active rainfall plan should run after an in-place raster change."""
    _, manifest, project_loader, _, runner, scheduler = _import_engine_components()
    plans = ["01", "02"]
    prj, exe = _create_synthetic_project(tmp_path, plans)
    rain = prj.parent / "Rain"
    rain.mkdir()
    raster = rain / "01.tif"
    raster.write_bytes(b"original")
    for num, mode, folder in (("01", "Enable", "Rain"), ("02", "Disable", "Missing")):
        with prj.with_suffix(f".u{num}").open("a", encoding="utf-8") as flow:
            flow.write(
                f"Precipitation Mode={mode}\n"
                "Met BC=Precipitation|Mode=Gridded\n"
                "Met BC=Precipitation|Gridded Source=GDAL Raster File(s)\n"
                f"Met BC=Precipitation|Gridded GDAL Folder=.\\{folder}\n"
            )
        _write_synthetic_plan_hdf(
            prj.with_suffix(f".p{num}.hdf"),
            project_stem=prj.stem,
            plan_number=num,
            plan_title="Existing",
        )
    snapshot = project_loader.load_project(prj)
    assert not snapshot.missing_files
    assert all(p.existing_status is ExistingResultStatus.COMPLETE for p in snapshot.plans)
    raster.write_bytes(b"revised")
    after = prj.with_suffix(".p01.hdf").stat().st_mtime + 10
    os.utime(raster, (after, after))
    watch_source(prj.parent)
    dest = tmp_path / "out"
    config = BatchConfig(
        project_prj=prj, ras_exe=exe, ras_version="6.6", selected_plans=plans,
        max_workers=2, num_cores=1, dest_folder=dest, scratch_root=tmp_path / "scratch",
        compute_sha256=True, max_runtime_seconds=30,
    )
    batch = scheduler.BatchScheduler(
        config, snapshot.plans, emit=lambda _: None,
        tcu_checker=lambda *_: (True, "test"),
        runner=runner.PlanRunner(worker_target=_synthetic_worker),
    )
    result = batch.run()
    assert result.manifest_path is not None
    data = json.loads(result.manifest_path.read_text(encoding="utf-8"))
    first, second = data["plans"]
    assert first["state"] == "completed_with_warnings", first["summary_message"]
    assert first["max_wsel_error"] is None and "non-finite" in first["summary_message"]
    output = dest / "SyntheticModel.p01.hdf"
    assert first["output_hdf_sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert second["state"] == "skipped"
    assert not (dest / "SyntheticModel.p02.hdf").exists()
    assert manifest.retry_plans(result.manifest_path, prj, include_warnings=True) == ["01"]


def test_parallel_batch_workflow_qa_retention_retry_and_exports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    watch_source,
) -> None:
    """Exercise full scheduler + workspace + HDF QA + manifest + retry + CSV/MD export flow.

    Plans:
        - ``01``: Clean completion -> consolidated to destination, QA ``COMPLETED``.
        - ``02``: High volume/WSEL error + warning -> consolidated, QA ``COMPLETED_WITH_WARNINGS``.
        - ``03``: Simulated compute crash (raises) -> NOT consolidated, failed worker retained.
        - ``04``: Exits cleanly but writes incomplete HDF -> fails QA before consolidation,
          NOT consolidated, failed worker retained.
    """
    hdf_qa, manifest, project_loader, ras_discovery, runner, scheduler = _import_engine_components()

    plan_numbers = ["01", "02", "03", "04"]
    project_prj, fake_ras_exe = _create_synthetic_project(tmp_path, plan_numbers)
    source_dir = project_prj.parent
    watch_source(source_dir)

    # Mock ONLY TCU preflight and external compute (PlanRunner.run).
    tcu_calls: list[tuple[Path, str]] = []

    def _mock_check_tcu(exe: Path, version: str) -> tuple[bool, str]:
        tcu_calls.append((Path(exe), version))
        return True, f"Mocked TCU OK for {version}"

    monkeypatch.setattr(ras_discovery, "check_tcu", _mock_check_tcu)

    invoked_plans: list[str] = []
    invoked_lock = threading.Lock()

    def _mock_plan_runner_run(
        self: Any,
        config: BatchConfig,
        plan: PlanDescriptor,
        staged_prj: Path,
        worker_id: int,
        emit: Callable[[object], None],
        cancel: threading.Event,
    ) -> None:
        assert staged_prj.is_file(), f"Staged .prj missing for p{plan.plan_number}: {staged_prj}"
        assert staged_prj.parent.resolve() != source_dir.resolve(), (
            "Worker staged_prj must never point inside the source project directory"
        )
        assert not cancel.is_set()

        with invoked_lock:
            invoked_plans.append(plan.plan_number)

        emit(
            PlanProgressEvent(
                plan_number=plan.plan_number,
                worker_id=worker_id,
                stage="Unsteady Flow Computations",
                percent=50.0,
                sim_time="01Jan2025 03:00:00",
                eta_seconds=1.5,
            )
        )

        staged_dir = staged_prj.parent
        stem = staged_prj.stem
        staged_hdf = staged_dir / f"{stem}.p{plan.plan_number}.hdf"
        (staged_dir / f"{stem}.bco{plan.plan_number}").write_text(
            f"Synthetic BCO log for p{plan.plan_number}\n",
            encoding="utf-8",
        )

        if plan.plan_number == "01":
            _write_synthetic_plan_hdf(
                staged_hdf,
                project_stem=stem,
                plan_number="01",
                plan_title=plan.plan_title,
                complete=True,
                volume_error_pct=0.05,
                max_wsel_error=0.02,
            )
            return

        if plan.plan_number == "02":
            _write_synthetic_plan_hdf(
                staged_hdf,
                project_stem=stem,
                plan_number="02",
                plan_title=plan.plan_title,
                complete=True,
                volume_error_pct=2.45,
                max_wsel_error=0.25,
                extra_messages=[
                    "WARNING: 2D cell volume accounting exceeded threshold",
                ],
            )
            return

        if plan.plan_number == "03":
            (staged_dir / f"{stem}.p03.computeMsgs.txt").write_text(
                "ERROR: Simulated solver instability in p03\n",
                encoding="utf-8",
            )
            _write_synthetic_plan_hdf(
                staged_hdf,
                project_stem=stem,
                plan_number="03",
                plan_title=plan.plan_title,
                complete=False,
                volume_error_pct=15.0,
                max_wsel_error=4.5,
                extra_messages=["ERROR: Solver crashed at iteration 12"],
            )
            raise RuntimeError("Simulated HEC-RAS solver crash for plan p03")

        if plan.plan_number == "04":
            _write_synthetic_plan_hdf(
                staged_hdf,
                project_stem=stem,
                plan_number="04",
                plan_title=plan.plan_title,
                complete=False,
                volume_error_pct=9.8,
                max_wsel_error=1.7,
                extra_messages=["ERROR: Unsteady flow failed before Complete Process"],
            )
            return

        raise AssertionError(f"Unexpected plan number {plan.plan_number!r}")

    monkeypatch.setattr(runner.PlanRunner, "run", _mock_plan_runner_run)

    # 1. Load project using the real read-only project_loader.
    snapshot = project_loader.load_project(project_prj, ras_exe=fake_ras_exe)
    assert snapshot.is_metric is False
    assert [p.plan_number for p in snapshot.plans] == plan_numbers

    dest_folder = tmp_path / "working_copy_dest"
    scratch_root = tmp_path / "scratch"
    config = BatchConfig(
        project_prj=project_prj,
        ras_exe=fake_ras_exe,
        ras_version="6.6",
        selected_plans=list(plan_numbers),
        max_workers=2,
        num_cores=2,
        output_mode=OutputMode.WORKING_COPY,
        dest_folder=dest_folder,
        scratch_root=scratch_root,
        smart_skip=False,
        dedup_geompre=False,
        keep_failed_workers=True,
        max_vol_error_pct_warn=1.0,
        max_wsel_error_warn=0.1,
    )

    events: list[object] = []
    events_lock = threading.Lock()

    def _emit(event: object) -> None:
        with events_lock:
            events.append(event)

    batch_scheduler = scheduler.BatchScheduler(
        config=config,
        plans=snapshot.plans,
        emit=_emit,
    )
    batch_event = batch_scheduler.run()

    # 2. Check the preflight call. The source tree is verified at teardown.
    assert len(tcu_calls) == 1
    assert set(invoked_plans) == set(plan_numbers)

    # 3. Verify BatchFinishedEvent summary and PlanFinishedEvent states/metrics.
    assert isinstance(batch_event, BatchFinishedEvent)
    assert batch_event.summary["total"] == 4
    assert batch_event.summary[PlanState.COMPLETED.value] == 1
    assert batch_event.summary[PlanState.COMPLETED_WITH_WARNINGS.value] == 1
    assert batch_event.summary[PlanState.FAILED.value] == 2

    finished_by_plan = {ev.plan_number: ev for ev in events if isinstance(ev, PlanFinishedEvent)}
    assert set(finished_by_plan) == set(plan_numbers)
    assert finished_by_plan["01"].state is PlanState.COMPLETED
    assert finished_by_plan["02"].state is PlanState.COMPLETED_WITH_WARNINGS
    assert finished_by_plan["03"].state is PlanState.FAILED
    assert finished_by_plan["04"].state is PlanState.FAILED

    assert finished_by_plan["01"].metrics.completion_verified is True
    assert finished_by_plan["02"].metrics.completion_verified is True
    assert finished_by_plan["02"].metrics.volume_error_pct == pytest.approx(2.45, abs=0.01)
    assert finished_by_plan["02"].metrics.max_wsel_error == pytest.approx(0.25, abs=0.01)
    assert finished_by_plan["03"].metrics.completion_verified is False
    assert finished_by_plan["04"].metrics.completion_verified is False

    # Confirm progress events were forwarded through BatchScheduler.
    progress_plans = {ev.plan_number for ev in events if isinstance(ev, PlanProgressEvent)}
    assert progress_plans == set(plan_numbers)

    # Confirm QA-failed p04 never entered CONSOLIDATING.
    p04_states = [
        ev.state for ev in events if isinstance(ev, PlanStateEvent) and ev.plan_number == "04"
    ]
    assert PlanState.VERIFYING in p04_states
    assert PlanState.CONSOLIDATING not in p04_states

    # 4. Verify consolidated working-copy outputs vs excluded failed outputs.
    p01_out = dest_folder / "SyntheticModel.p01.hdf"
    p02_out = dest_folder / "SyntheticModel.p02.hdf"
    p03_out = dest_folder / "SyntheticModel.p03.hdf"
    p04_out = dest_folder / "SyntheticModel.p04.hdf"

    assert p01_out.is_file()
    assert p02_out.is_file()
    assert not p03_out.exists(), "Failed plan p03 must not be consolidated into destination"
    assert not p04_out.exists(), "QA-failed plan p04 must not be consolidated into destination"

    # Freshly inspect consolidated HDFs through real hdf_qa.inspect_hdf.
    fresh_p01 = hdf_qa.inspect_hdf(p01_out)
    fresh_p02 = hdf_qa.inspect_hdf(p02_out)
    assert fresh_p01.completion_verified is True
    assert fresh_p01.volume_error_pct == pytest.approx(0.05, abs=0.01)
    assert fresh_p02.completion_verified is True
    assert fresh_p02.volume_error_pct == pytest.approx(2.45, abs=0.01)

    # 5. Verify retained failed worker directories exist and preserve diagnostic artifacts.
    p03_retained = finished_by_plan["03"].metrics.retained_worker_dir
    p04_retained = finished_by_plan["04"].metrics.retained_worker_dir
    assert p03_retained is not None and p03_retained.is_dir()
    assert p04_retained is not None and p04_retained.is_dir()
    assert p03_retained.resolve() != source_dir.resolve()
    assert p04_retained.resolve() != source_dir.resolve()
    assert (p03_retained / "SyntheticModel.p03.computeMsgs.txt").is_file()
    assert (p04_retained / "SyntheticModel.p04.hdf").is_file()

    # 6. Verify manifest JSON, manifest.retry_plans, and CSV / Markdown exports.
    assert batch_event.manifest_path is not None
    manifest_path = Path(batch_event.manifest_path)
    assert manifest_path.is_file()

    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_records = _extract_manifest_records(manifest_data)
    recorded_plans = {str(rec.get("plan_number", "")).strip() for rec in manifest_records}
    assert recorded_plans == set(plan_numbers)

    retryable = manifest.retry_plans(manifest_path, project_prj)
    assert "01" not in retryable
    assert "03" in retryable
    assert "04" in retryable
    assert set(retryable).issubset({"02", "03", "04"})

    csv_path = tmp_path / "exports" / "batch_summary.csv"
    md_path = tmp_path / "exports" / "batch_summary.md"
    csv_path.parent.mkdir(parents=True, exist_ok=True)

    manifest.export_csv(manifest_path, csv_path)
    manifest.export_markdown(manifest_path, md_path)

    assert csv_path.is_file()
    csv_text = csv_path.read_text(encoding="utf-8")
    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        csv_rows = list(csv.DictReader(handle))
    assert len(csv_rows) == 4
    for plan_num in plan_numbers:
        assert plan_num in csv_text
    assert "2.45" in csv_text

    assert md_path.is_file()
    md_text = md_path.read_text(encoding="utf-8")
    assert "|" in md_text
    for plan_num in plan_numbers:
        assert plan_num in md_text
    assert "completed" in md_text.lower()
    assert "failed" in md_text.lower()


def test_retry_workflow_recovers_failed_plan_from_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    watch_source,
) -> None:
    """Verify ``manifest.retry_plans`` drives a follow-up batch that recovers only failed plans."""
    _hdf_qa, manifest, project_loader, ras_discovery, runner, scheduler = (
        _import_engine_components()
    )

    project_prj, fake_ras_exe = _create_synthetic_project(tmp_path, ["01", "02"])
    watch_source(project_prj.parent)

    monkeypatch.setattr(
        ras_discovery,
        "check_tcu",
        lambda exe, version: (True, f"Mocked TCU OK for {version}"),
    )

    fail_p02 = {"should_fail": True}
    executed_by_run: list[str] = []

    def _mock_runner(
        self: Any,
        config: BatchConfig,
        plan: PlanDescriptor,
        staged_prj: Path,
        worker_id: int,
        emit: Callable[[object], None],
        cancel: threading.Event,
    ) -> None:
        executed_by_run.append(plan.plan_number)
        if plan.plan_number == "02" and fail_p02["should_fail"]:
            raise RuntimeError("Transient solver failure on first attempt")
        _write_synthetic_plan_hdf(
            staged_prj.parent / f"{staged_prj.stem}.p{plan.plan_number}.hdf",
            project_stem=staged_prj.stem,
            plan_number=plan.plan_number,
            plan_title=plan.plan_title,
            complete=True,
            volume_error_pct=0.04,
            max_wsel_error=0.01,
        )

    monkeypatch.setattr(runner.PlanRunner, "run", _mock_runner)

    snapshot = project_loader.load_project(project_prj, ras_exe=fake_ras_exe)

    # First run: p01 succeeds, p02 fails.
    first_config = BatchConfig(
        project_prj=project_prj,
        ras_exe=fake_ras_exe,
        ras_version="6.6",
        selected_plans=["01", "02"],
        max_workers=2,
        num_cores=2,
        output_mode=OutputMode.WORKING_COPY,
        dest_folder=tmp_path / "dest_run1",
        scratch_root=tmp_path / "scratch_run1",
        smart_skip=False,
        dedup_geompre=False,
        keep_failed_workers=True,
    )
    first_event = scheduler.BatchScheduler(first_config, snapshot.plans, lambda _ev: None).run()
    assert first_event.manifest_path is not None
    assert first_event.summary[PlanState.COMPLETED.value] == 1
    assert first_event.summary[PlanState.FAILED.value] == 1

    retry_list = manifest.retry_plans(first_event.manifest_path, project_prj)
    assert retry_list == ["02"]

    # Second run: retry only the plan returned by manifest.retry_plans.
    fail_p02["should_fail"] = False
    executed_by_run.clear()

    retry_dest = tmp_path / "dest_retry"
    retry_config = BatchConfig(
        project_prj=project_prj,
        ras_exe=fake_ras_exe,
        ras_version="6.6",
        selected_plans=retry_list,
        max_workers=2,
        num_cores=2,
        output_mode=OutputMode.WORKING_COPY,
        dest_folder=retry_dest,
        scratch_root=tmp_path / "scratch_retry",
        smart_skip=False,
        dedup_geompre=False,
        keep_failed_workers=True,
    )
    retry_event = scheduler.BatchScheduler(retry_config, snapshot.plans, lambda _ev: None).run()
    assert executed_by_run == ["02"]
    assert retry_event.manifest_path is not None
    assert retry_event.summary[PlanState.COMPLETED.value] == 1
    assert retry_event.summary[PlanState.FAILED.value] == 0
    assert (retry_dest / "SyntheticModel.p02.hdf").is_file()
    assert manifest.retry_plans(retry_event.manifest_path, project_prj) == []


def test_smart_skip_combines_real_loader_staleness_and_hdf_qa(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    watch_source,
) -> None:
    """Verify real ``project_loader`` + ``hdf_qa`` skip current plans and run stale ones."""
    from types import SimpleNamespace

    from ras_parallel_runner.engine import workspace

    _hdf_qa, manifest, project_loader, ras_discovery, runner, scheduler = (
        _import_engine_components()
    )

    project_prj, fake_ras_exe = _create_synthetic_project(tmp_path, ["01", "02"])
    source_dir = project_prj.parent

    # Write verified pre-existing HDFs for both plans, then set deterministic mtimes:
    # - p01.hdf newer than all inputs (current -> COMPLETE -> smart-skipped)
    # - p02.hdf older than SyntheticModel.p02 (stale -> STALE -> re-executed)
    base_time = time.time() - 120.0
    for item in source_dir.rglob("*"):
        if item.is_file():
            os.utime(item, (base_time, base_time))

    p01_hdf = source_dir / "SyntheticModel.p01.hdf"
    p02_hdf = source_dir / "SyntheticModel.p02.hdf"
    _write_synthetic_plan_hdf(
        p01_hdf,
        project_stem="SyntheticModel",
        plan_number="01",
        plan_title="Synthetic Plan 01",
        complete=True,
        volume_error_pct=1.0000001,
        max_wsel_error=0.01,
    )
    _write_synthetic_plan_hdf(
        p02_hdf,
        project_stem="SyntheticModel",
        plan_number="02",
        plan_title="Synthetic Plan 02",
        complete=True,
        volume_error_pct=0.03,
        max_wsel_error=0.01,
    )
    os.utime(p01_hdf, (base_time + 60.0, base_time + 60.0))
    os.utime(p02_hdf, (base_time + 10.0, base_time + 10.0))
    os.utime(source_dir / "SyntheticModel.p02", (base_time + 90.0, base_time + 90.0))

    watch_source(source_dir)

    monkeypatch.setattr(
        ras_discovery,
        "check_tcu",
        lambda exe, version: (True, f"Mocked TCU OK for {version}"),
    )

    executed: list[str] = []

    def _mock_runner(
        self: Any,
        config: BatchConfig,
        plan: PlanDescriptor,
        staged_prj: Path,
        worker_id: int,
        emit: Callable[[object], None],
        cancel: threading.Event,
    ) -> None:
        executed.append(plan.plan_number)
        _write_synthetic_plan_hdf(
            staged_prj.parent / f"{staged_prj.stem}.p{plan.plan_number}.hdf",
            project_stem=staged_prj.stem,
            plan_number=plan.plan_number,
            plan_title=plan.plan_title,
            complete=True,
            volume_error_pct=0.02,
            max_wsel_error=0.01,
        )

    monkeypatch.setattr(runner.PlanRunner, "run", _mock_runner)

    snapshot = project_loader.load_project(project_prj, ras_exe=fake_ras_exe)
    status_by_plan = {p.plan_number: p.existing_status for p in snapshot.plans}
    assert status_by_plan["01"] is ExistingResultStatus.COMPLETE
    assert status_by_plan["02"] is ExistingResultStatus.STALE

    # One volume with enough room for a single worker and its output, but not two.
    free = 7 * max(p01_hdf.stat().st_size, p02_hdf.stat().st_size)
    monkeypatch.setattr(workspace.shutil, "disk_usage", lambda _: SimpleNamespace(free=free))
    dest_folder = tmp_path / "dest_smart_skip"
    config = BatchConfig(
        project_prj=project_prj,
        ras_exe=fake_ras_exe,
        ras_version="6.6",
        selected_plans=["01", "02"],
        max_workers=2,
        num_cores=2,
        output_mode=OutputMode.WORKING_COPY,
        dest_folder=dest_folder,
        scratch_root=tmp_path / "scratch_smart_skip",
        smart_skip=True,
        dedup_geompre=False,
    )

    events: list[object] = []
    batch_event = scheduler.BatchScheduler(config, snapshot.plans, events.append).run()

    assert executed == ["02"]
    assert batch_event.summary[PlanState.SKIPPED.value] == 1
    assert batch_event.summary[PlanState.COMPLETED.value] == 1
    assert (dest_folder / "SyntheticModel.p02.hdf").is_file()
    assert not (dest_folder / p01_hdf.name).exists()
    path = batch_event.manifest_path
    assert path is not None
    skipped, completed = json.loads(path.read_bytes())["plans"]
    assert skipped["has_warnings"] and skipped["output_hdf"] == str(p01_hdf)
    assert not completed["has_warnings"]
    manifest.export_csv(path, tmp_path / "qa.csv")
    with (tmp_path / "qa.csv").open(encoding="utf-8-sig") as csvfile:
        row = next(csv.DictReader(csvfile))
        assert row["has_warnings"] == "true"
        assert row["volume_error_pct"] == "1.0000001"
    manifest.export_markdown(path, tmp_path / "qa.md")
    report = (tmp_path / "qa.md").read_text(encoding="utf-8")
    assert "skipped (warnings)" in report and "1.000000%" in report
    assert "exceeded 1.00% before rounding" in report


@pytest.mark.parametrize("prior_name", ["SyntheticModel.p02", "SyntheticModel.p02.hdf"])
def test_prior_result_isolated_from_an_upstream_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prior_name: str, watch_source,
) -> None:
    """A producing worker starts clean; later consumers still read the original input."""
    _, _, loader, _, runner, scheduler = _import_engine_components()
    prj, exe = _create_synthetic_project(tmp_path, ["01", "02"])
    with prj.with_suffix(".u01").open("a") as flow:
        flow.write(f"Use Restart=0\nPrior WS Filename={prior_name}\n")
    upstream = prj.with_suffix(".p02.hdf")
    _write_synthetic_plan_hdf(
        upstream, project_stem=prj.stem, plan_number="02", plan_title="Original"
    )
    os.utime(upstream, (1000, 1000))
    _write_synthetic_plan_hdf(
        prj.with_suffix(".p01.hdf"), project_stem=prj.stem, plan_number="01", plan_title="Old"
    )
    plans = loader.load_project(prj).plans
    assert plans[0].existing_status is ExistingResultStatus.COMPLETE
    assert plans[1].existing_status is ExistingResultStatus.STALE
    indirect = prior_name.endswith(".p02")
    if indirect:
        # Even a restored file with an older timestamp changes the input set.
        binary = prj.with_suffix(".o02")
        binary.write_bytes(b"prior binary")
        os.utime(binary, (1000, 1000))
    watch_source(prj.parent)
    executed = []

    def compute(self, config, plan, staged_prj, worker_id, emit, cancel):
        executed.append(plan.plan_number)
        previous = staged_prj.with_suffix(".p02.hdf")
        if plan.plan_number == "02":
            assert not previous.exists()
            assert not staged_prj.with_suffix(".o02").exists()
            staged_prj.with_suffix(".o02").write_bytes(b"new binary")
        else:
            assert previous.read_bytes() == upstream.read_bytes()
            if indirect:
                assert staged_prj.with_suffix(".o02").read_bytes() == b"prior binary"
        _write_synthetic_plan_hdf(
            staged_prj.with_suffix(f".p{plan.plan_number}.hdf"), project_stem=prj.stem,
            plan_number=plan.plan_number, plan_title="Fresh",
        )

    monkeypatch.setattr(runner.PlanRunner, "run", compute)
    cfg = BatchConfig(
        prj, exe, "6.6", ["02", "01"], 1, 1, dest_folder=tmp_path / "out",
        scratch_root=tmp_path / "scratch", smart_skip=indirect, dedup_geompre=False,
    )
    batch = scheduler.BatchScheduler(
        cfg, plans, emit=lambda _: None, tcu_checker=lambda *_: (True, "test"),
    )
    result = batch.run()
    assert executed == ["02", "01"]
    assert result.summary["completed"] == 2, [job.qa.summary_message for job in batch.jobs]
    assert (cfg.dest_folder / upstream.name).read_bytes() != upstream.read_bytes()
