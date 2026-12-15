"""Unit tests for isolated worker WorkspaceManager."""

from __future__ import annotations

import os
import shutil
import threading
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ras_parallel_runner.engine import workspace as ws_mod
from ras_parallel_runner.engine._workspace_fs import (
    create_junction,
    file_digest,
    is_junction,
    normalized_real_path,
)
from ras_parallel_runner.engine.workspace import (
    WorkspaceConsolidationError,
    WorkspaceError,
    WorkspaceManager,
    WorkspacePreflightError,
    WorkspaceSafetyError,
)
from ras_parallel_runner.models.config import BatchConfig, OutputMode
from ras_parallel_runner.models.plan import PlanDescriptor

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _build_sample_project(root: Path, stem: str = "Coastal") -> Path:
    """Create a realistic synthetic HEC-RAS project directory under *root*."""
    root.mkdir(parents=True, exist_ok=True)
    prj = root / f"{stem}.prj"
    prj.write_text(
        f"Proj Title={stem} Test\n"
        "Current Plan=p01\n"
        "Geom File=g01\n"
        "Geom File=g02\n"
        "Unsteady File=u01\n"
        "Plan File=p01\n"
        "Plan File=p02\n"
        "DSS File=Project.dss\n",
        encoding="utf-8",
    )
    (root / f"{stem}.p01").write_text(
        "Plan Title=100-Yr / 24-Hr Event\n"
        "Short Identifier=P01\n"
        "Geom File=g01\n"
        "Flow File=u01\n"
        "Write IC File= 0\n"
        "BEGIN DESCRIPTION:\n"
        r"Notes referencing C:\docs\memo.txt are descriptive only."
        "\n"
        "END DESCRIPTION:\n",
        encoding="utf-8",
    )
    (root / f"{stem}.p02").write_text(
        "Plan Title=500-Yr Event\nShort Identifier=P02\nGeom File=g02\nFlow File=u01\n",
        encoding="utf-8",
    )
    (root / f"{stem}.g01").write_text("Geom Title=Geom 1\n", encoding="utf-8")
    (root / f"{stem}.g02").write_text("Geom Title=Geom 2\n", encoding="utf-8")
    (root / f"{stem}.g01.hdf").write_bytes(b"GEOM01-HDF-BYTES")
    (root / f"{stem}.g02.hdf").write_bytes(b"GEOM02-HDF-BYTES")
    (root / f"{stem}.c01").write_bytes(b"PREPROC-C01")
    (root / f"{stem}.c02").write_bytes(b"PREPROC-C02")
    (root / f"{stem}.u01").write_text(
        "Flow Title=Unsteady Inflow\n"
        "Use DSS=True\n"
        "DSS File=Boundary.dss\n"
        "DSS Path=/RIVER/REACH/FLOW/01JAN2020/1HOUR/OBS/\n"
        "Observed DSS File=.\\DSS\\Observed.dss\n"
        "Observed DSS Pathname=//BASIN/STAGE/01JAN2020/1HOUR/GAGE/\n",
        encoding="utf-8",
    )
    (root / f"{stem}.rasmap").write_text(
        "<RASMapper>\n"
        '  <Terrains><Layer Name="DEM" Filename=".\\Terrain\\DEM.hdf" /></Terrains>\n'
        '  <MapLayers><Layer Name="LC" Filename="LandCover/nlcd.hdf" /></MapLayers>\n'
        '  <Basemaps><Layer Name="Web" Filename="https://example.com/tiles" /></Basemaps>\n'
        "</RASMapper>\n",
        encoding="utf-8",
    )
    (root / "Project.dss").write_bytes(b"PROJECT-DSS-SHARED-ORIGINAL")
    (root / "Boundary.dss").write_bytes(b"BOUNDARY-DSS-ORIGINAL")

    # Non-static subdirectory containing a DSS file.
    dss_dir = root / "DSS"
    dss_dir.mkdir()
    (dss_dir / "Observed.dss").write_bytes(b"OBS-DSS-ORIGINAL")

    # Pure static geospatial directories.
    terrain = root / "Terrain"
    terrain.mkdir()
    (terrain / "DEM.hdf").write_bytes(b"TERRAIN-HDF-STATIC")
    (terrain / "DEM.tif").write_bytes(b"TERRAIN-TIF-STATIC")

    landcover = root / "LandCover"
    landcover.mkdir()
    (landcover / "nlcd.hdf").write_bytes(b"LANDCOVER-HDF-STATIC")
    (landcover / "nlcd.tif").write_bytes(b"LANDCOVER-TIF-STATIC")

    # Stale prior plan outputs that MUST be skipped in working copy and workers.
    (root / f"{stem}.p01.hdf").write_bytes(b"STALE-P01-HDF")
    (root / f"{stem}.bco01").write_text("stale bco", encoding="utf-8")
    (root / f"{stem}.o01").write_bytes(b"stale o01")
    (root / f"{stem}.p01.log").write_text("stale log", encoding="utf-8")
    (root / "temp.tmp").write_text("stale tmp", encoding="utf-8")
    return prj


def _make_config(
    prj: Path,
    scratch: Path,
    dest: Path | None = None,
    *,
    output_mode: OutputMode = OutputMode.WORKING_COPY,
    max_workers: int = 2,
    selected_plans: list[str] | None = None,
    compute_sha256: bool = False,
) -> BatchConfig:
    return BatchConfig(
        project_prj=prj,
        ras_exe=Path(r"C:\FakeRas\Ras.exe"),
        ras_version="6.5",
        selected_plans=selected_plans or ["01", "02"],
        max_workers=max_workers,
        num_cores=2,
        output_mode=output_mode,
        dest_folder=dest,
        scratch_root=scratch,
        compute_sha256=compute_sha256,
    )


def _tree_digests(root: Path) -> dict[str, str]:
    digests: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            digests[p.relative_to(root).as_posix()] = file_digest(p)
    return digests


# ---------------------------------------------------------------------------
# Preflight validation tests
# ---------------------------------------------------------------------------


def test_prepare_refuses_in_place_mode(tmp_path: Path) -> None:
    prj = _build_sample_project(tmp_path / "src")
    cfg = _make_config(
        prj,
        tmp_path / "scratch",
        tmp_path / "dest",
        output_mode=OutputMode.IN_PLACE,
    )
    wm = WorkspaceManager(cfg)
    with pytest.raises(WorkspacePreflightError, match="IN_PLACE"):
        wm.prepare()


def test_prepare_refuses_nonempty_destination(tmp_path: Path) -> None:
    prj = _build_sample_project(tmp_path / "src")
    dest = tmp_path / "dest"
    dest.mkdir()
    existing = dest / "keep_me.txt"
    existing.write_text("important", encoding="utf-8")

    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    with pytest.raises(WorkspacePreflightError, match="not empty"):
        wm.prepare()
    assert existing.read_text(encoding="utf-8") == "important"


@pytest.mark.parametrize(
    "case",
    [
        "dest_eq_src",
        "dest_in_src",
        "src_in_dest",
        "scratch_eq_src",
        "scratch_in_src",
        "src_in_scratch",
        "dest_eq_scratch",
        "dest_in_scratch",
        "scratch_in_dest",
    ],
)
def test_prepare_refuses_source_dest_scratch_overlap(tmp_path: Path, case: str) -> None:
    src = tmp_path / "container" / "src"
    prj = _build_sample_project(src)
    dest = tmp_path / "dest"
    scratch = tmp_path / "scratch"

    if case == "dest_eq_src":
        dest = src
    elif case == "dest_in_src":
        dest = src / "sub_dest"
    elif case == "src_in_dest":
        dest = tmp_path / "container"
    elif case == "scratch_eq_src":
        scratch = src
    elif case == "scratch_in_src":
        scratch = src / "sub_scratch"
    elif case == "src_in_scratch":
        scratch = tmp_path / "container"
    elif case == "dest_eq_scratch":
        dest = scratch
    elif case == "dest_in_scratch":
        dest = scratch / "out"
    elif case == "scratch_in_dest":
        scratch = dest / "run_scratch"

    wm = WorkspaceManager(_make_config(prj, scratch, dest))
    with pytest.raises(WorkspacePreflightError):
        wm.prepare()


def test_prepare_creates_unique_sibling_destination_when_none(tmp_path: Path) -> None:
    src = tmp_path / "CoastalModel"
    prj = _build_sample_project(src)
    scratch = tmp_path / "scratch"

    wm1 = WorkspaceManager(_make_config(prj, scratch, dest=None))
    wm2 = WorkspaceManager(_make_config(prj, scratch, dest=None))
    wm1.prepare()
    wm2.prepare()

    assert wm1.destination.parent == src.parent
    assert wm2.destination.parent == src.parent
    assert wm1.destination != wm2.destination
    assert wm1.destination != src
    assert wm1.run_dir != wm2.run_dir
    assert wm1.run_dir.parent == scratch

    wm1.close()
    wm2.close()


def test_prepare_disk_space_blocks_below_headroom_and_warns_low_margin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    # Make a 100 KB file so estimated usage is clear and non-trivial.
    (tmp_path / "src" / "Terrain" / "big.tif").write_bytes(b"X" * 100_000)

    # 1. Tiny free space -> hard block.
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: _DiskUsage(10_000, 9_900, 100))
    wm_block = WorkspaceManager(_make_config(prj, tmp_path / "scratch1", tmp_path / "dest1"))
    with pytest.raises(WorkspacePreflightError, match="Insufficient disk space"):
        wm_block.prepare()
    assert not (tmp_path / "dest1").exists()

    # 2. Sufficient for 1.25x estimate but < 5 GiB margin -> succeeds with warning.
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        lambda _p: _DiskUsage(2 * 1024**3, 1 * 1024**3, 1 * 1024**3),
    )
    wm_warn = WorkspaceManager(_make_config(prj, tmp_path / "scratch2", tmp_path / "dest2"))
    warnings = wm_warn.prepare()
    assert any("Low disk margin" in w for w in warnings)
    wm_warn.close()


def test_prepare_warns_on_cloud_sync_path(tmp_path: Path) -> None:
    src = tmp_path / "OneDrive - Eng" / "src"
    prj = _build_sample_project(src)
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", tmp_path / "dest"))
    warnings = wm.prepare()
    assert any("cloud-synced" in w and "onedrive" in w for w in warnings)
    wm.close()


def test_prepare_rejects_recursive_junction_in_source(tmp_path: Path) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    create_junction(src, src / "LoopBack")

    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", tmp_path / "dest"))
    with pytest.raises(WorkspaceSafetyError, match="junction|symlink"):
        wm.prepare()
    assert not (tmp_path / "dest").exists()


@pytest.mark.parametrize(
    ("filename", "bad_content"),
    [
        (
            "Coastal.u01",
            "DSS File=C:\\External\\Shared.dss\nDSS Path=/A/B/C/D/E/F/\n",
        ),
        (
            "Coastal.u01",
            "DSS File=..\\Shared\\Inflow.dss\nDSS Path=/A/B/C/D/E/F/\n",
        ),
        (
            "Coastal.u01",
            "DSS File=\\\\fileserver\\share\\Inflow.dss\n",
        ),
        (
            "Coastal.p01",
            "Output Folder=..\\OutsideOutput\n",
        ),
        (
            "Coastal.rasmap",
            '<RASMapper><Layer Name="T" Filename="D:\\SharedTerrain\\dem.hdf" /></RASMapper>',
        ),
        (
            "Coastal.rasmap",
            '<RASMapper><Layer Name="T" Filename="..\\Outside\\dem.hdf" /></RASMapper>',
        ),
        (
            "Coastal.rasmap",
            '<RASMapper><Layer Name="T" Filename="file:///C:/Outside/dem.hdf" /></RASMapper>',
        ),
    ],
)
def test_prepare_rejects_unsafe_model_file_paths(
    tmp_path: Path,
    filename: str,
    bad_content: str,
) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    (src / filename).write_text(bad_content, encoding="utf-8")

    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", tmp_path / "dest"))
    with pytest.raises(WorkspaceSafetyError, match="Unsafe path reference"):
        wm.prepare()
    assert not (tmp_path / "dest").exists()


# ---------------------------------------------------------------------------
# Staging, junction isolation, fallback, and source-protection tests
# ---------------------------------------------------------------------------


def test_stage_uses_dest_junctions_private_dss_and_scoped_geom_cache(tmp_path: Path) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    src_before = _tree_digests(src)

    dest = tmp_path / "dest"
    scratch = tmp_path / "scratch"
    wm = WorkspaceManager(_make_config(prj, scratch, dest))
    warnings = wm.prepare()
    assert not any("falling back" in w for w in warnings)

    # Stale plan outputs were NOT copied to destination.
    assert not (dest / "Coastal.p01.hdf").exists()
    assert not (dest / "Coastal.bco01").exists()
    assert not (dest / "Coastal.o01").exists()
    assert not (dest / "temp.tmp").exists()

    # Pure static dirs copied once to destination.
    assert (dest / "Terrain" / "DEM.tif").is_file()
    assert (dest / "LandCover" / "nlcd.tif").is_file()

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    plan2 = PlanDescriptor(plan_number="02", geometry_number="02")
    prj1 = wm.stage(1, plan1)
    prj2 = wm.stage(2, plan2)
    slot1 = prj1.parent
    slot2 = prj2.parent

    assert prj1.is_file() and prj1.name == "Coastal.prj"
    assert slot1 != slot2

    # Worker junctions point to WORKING-COPY DESTINATION, NEVER directly to source.
    for slot in (slot1, slot2):
        assert is_junction(slot / "Terrain")
        assert is_junction(slot / "LandCover")
        assert normalized_real_path(slot / "Terrain") == normalized_real_path(dest / "Terrain")
        assert normalized_real_path(slot / "Terrain") != normalized_real_path(src / "Terrain")
        # Non-static DSS subdir is a private real directory, NOT a junction.
        assert not is_junction(slot / "DSS")
        assert (slot / "DSS" / "Observed.dss").is_file()

    # Geometry cache scoping: plan 01 gets g01/c01 only; plan 02 gets g02/c02 only.
    assert (slot1 / "Coastal.g01.hdf").is_file()
    assert (slot1 / "Coastal.c01").is_file()
    assert not (slot1 / "Coastal.g02.hdf").exists()
    assert not (slot1 / "Coastal.c02").exists()
    assert (slot2 / "Coastal.g02.hdf").is_file()
    assert (slot2 / "Coastal.c02").is_file()
    assert not (slot2 / "Coastal.g01.hdf").exists()

    # DSS files are private copies per worker.
    (slot1 / "Boundary.dss").write_bytes(b"WORKER1-LOCKED-DSS")
    assert (slot2 / "Boundary.dss").read_bytes() == b"BOUNDARY-DSS-ORIGINAL"
    assert (dest / "Boundary.dss").read_bytes() == b"BOUNDARY-DSS-ORIGINAL"
    assert (src / "Boundary.dss").read_bytes() == b"BOUNDARY-DSS-ORIGINAL"

    # Cleanup worker 1 only removes worker 1; dest/Terrain, src/Terrain, and worker 2 survive.
    wm.cleanup(1)
    assert not slot1.exists()
    assert slot2.exists()
    assert (dest / "Terrain" / "DEM.tif").read_bytes() == b"TERRAIN-TIF-STATIC"
    assert (src / "Terrain" / "DEM.tif").read_bytes() == b"TERRAIN-TIF-STATIC"

    wm.cleanup(2)
    wm.close()
    assert not wm.run_dir.exists()
    assert dest.is_dir()
    assert _tree_digests(src) == src_before


def test_terrain_dir_with_dss_is_not_junctioned(tmp_path: Path) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    # Putting a writable DSS inside Terrain disqualifies it from being a pure static junction.
    (src / "Terrain" / "precip.dss").write_bytes(b"DSS-INSIDE-TERRAIN")

    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", tmp_path / "dest"))
    wm.prepare()
    prj1 = wm.stage(1, PlanDescriptor(plan_number="01", geometry_number="01"))

    assert not is_junction(prj1.parent / "Terrain")
    assert (prj1.parent / "Terrain" / "precip.dss").is_file()
    assert is_junction(prj1.parent / "LandCover")

    wm.cleanup(1)
    wm.close()


def test_junction_fallback_copies_static_dirs_with_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)

    def _no_junction(_target: Path, _link: Path) -> None:
        raise OSError("junctions unsupported on volume")

    monkeypatch.setattr(ws_mod, "create_junction", _no_junction)

    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", tmp_path / "dest"))
    warnings = wm.prepare()
    assert any("falling back" in w for w in warnings)

    prj1 = wm.stage(1, PlanDescriptor(plan_number="01", geometry_number=""))
    slot1 = prj1.parent
    assert not is_junction(slot1 / "Terrain")
    assert (slot1 / "Terrain" / "DEM.tif").read_bytes() == b"TERRAIN-TIF-STATIC"
    # Empty geometry_number preserves all geometry HDFs.
    assert (slot1 / "Coastal.g01.hdf").is_file()
    assert (slot1 / "Coastal.g02.hdf").is_file()

    wm.cleanup(1)
    wm.close()


def test_source_deletion_after_prepare_does_not_affect_workers(tmp_path: Path) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", tmp_path / "dest"))
    wm.prepare()

    # Delete source completely after prepare(); staging uses working-copy destination only.
    shutil.rmtree(src)
    assert not src.exists()

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    prj1 = wm.stage(1, plan1)
    (prj1.parent / "Coastal.p01.hdf").write_bytes(b"PLAN01-RESULT")
    out_hdf = wm.consolidate(1, plan1)
    assert out_hdf.read_bytes() == b"PLAN01-RESULT"

    wm.cleanup(1)
    wm.close()


def test_source_mutation_during_prepare_fails_and_rolls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    dest = tmp_path / "dest"
    scratch = tmp_path / "scratch"
    wm = WorkspaceManager(_make_config(prj, scratch, dest))

    orig_seed = WorkspaceManager._seed_destination

    def _mutate_during_seed(self: WorkspaceManager, *args: object, **kwargs: object) -> None:
        orig_seed(self, *args, **kwargs)  # type: ignore[arg-type]
        (src / "Coastal.u01").write_text("MUTATED-MID-PREPARE\n", encoding="utf-8")

    monkeypatch.setattr(WorkspaceManager, "_seed_destination", _mutate_during_seed)

    with pytest.raises(WorkspaceError, match="modified during workspace preparation"):
        wm.prepare()

    assert not dest.exists()
    assert not scratch.exists() or list(scratch.iterdir()) == []


# ---------------------------------------------------------------------------
# Consolidation, retention, cleanup, close, and concurrency tests
# ---------------------------------------------------------------------------


def test_consolidate_copies_plan_outputs_without_overwriting_shared_dss(tmp_path: Path) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    dest = tmp_path / "dest"
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest, compute_sha256=True))
    wm.prepare()

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    prj1 = wm.stage(1, plan1)
    slot1 = prj1.parent

    # Worker produces plan-specific outputs AND mutates shared DSS / model files.
    (slot1 / "Coastal.p01.hdf").write_bytes(b"VERIFIED-HDF-P01")
    (slot1 / "Coastal.bco01").write_text("volume accounting ok", encoding="utf-8")
    (slot1 / "Coastal.o01").write_bytes(b"BINARY-O01")
    (slot1 / "Coastal.p01.log").write_text("compute log", encoding="utf-8")
    (slot1 / "Project.dss").write_bytes(b"MUTATED-PROJECT-DSS")
    (slot1 / "Boundary.dss").write_bytes(b"MUTATED-BOUNDARY-DSS")
    (slot1 / "Coastal.prj").write_text("MUTATED-PRJ", encoding="utf-8")

    out_hdf = wm.consolidate(1, plan1)
    assert out_hdf == dest / "Coastal.p01.hdf"
    assert out_hdf.read_bytes() == b"VERIFIED-HDF-P01"
    assert (dest / "Coastal.bco01").read_text(encoding="utf-8") == "volume accounting ok"
    assert (dest / "Coastal.o01").read_bytes() == b"BINARY-O01"
    assert (dest / "Coastal.p01.log").read_text(encoding="utf-8") == "compute log"

    # Shared DSS and model files in destination MUST NOT be overwritten.
    assert (dest / "Project.dss").read_bytes() == b"PROJECT-DSS-SHARED-ORIGINAL"
    assert (dest / "Boundary.dss").read_bytes() == b"BOUNDARY-DSS-ORIGINAL"
    assert "Coastal Test" in (dest / "Coastal.prj").read_text(encoding="utf-8")

    wm.cleanup(1)
    wm.close()


def test_consolidate_atomic_failure_preserves_prior_dest_and_worker_slot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    dest = tmp_path / "dest"
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    wm.prepare()

    prior_hdf = dest / "Coastal.p01.hdf"
    prior_hdf.write_bytes(b"PRIOR-DEST-HDF")

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    prj1 = wm.stage(1, plan1)
    slot1 = prj1.parent
    (slot1 / "Coastal.p01.hdf").write_bytes(b"NEW-WORKER-HDF")

    def _fail_replace(_a: object, _b: object) -> None:
        raise PermissionError("destination file locked")

    monkeypatch.setattr(os, "replace", _fail_replace)
    with pytest.raises(WorkspaceConsolidationError, match="Atomic consolidation failed"):
        wm.consolidate(1, plan1)

    assert prior_hdf.read_bytes() == b"PRIOR-DEST-HDF"
    assert not any(p.name.endswith(".tmp") for p in dest.iterdir())
    # Worker slot is still intact so caller can retain it.
    assert (slot1 / "Coastal.p01.hdf").read_bytes() == b"NEW-WORKER-HDF"

    monkeypatch.undo()
    retained = wm.retain(1, plan1)
    assert (retained / "Coastal.p01.hdf").read_bytes() == b"NEW-WORKER-HDF"
    wm.close()
    assert retained.is_dir()


def test_retain_moves_to_failed_workers_and_close_preserves_it(tmp_path: Path) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    dest = tmp_path / "dest"
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    wm.prepare()

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    prj1 = wm.stage(1, plan1)
    slot1 = prj1.parent
    (slot1 / "failure_clue.txt").write_text("solver diverged", encoding="utf-8")

    retained = wm.retain(1, plan1)
    assert retained.parent == wm.run_dir / "_failed_workers"
    assert not slot1.exists()
    assert (retained / "failure_clue.txt").read_text(encoding="utf-8") == "solver diverged"

    # close() must preserve _failed_workers and destination.
    wm.close()
    assert wm.run_dir.is_dir()
    assert (retained / "failure_clue.txt").is_file()
    assert (dest / "Terrain" / "DEM.tif").is_file()


def test_retain_failure_preserves_slot_on_disk_across_reuse_cleanup_and_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", tmp_path / "dest"))
    wm.prepare()

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    plan2 = PlanDescriptor(plan_number="02", geometry_number="02")
    prj1 = wm.stage(1, plan1)
    slot1 = prj1.parent
    (slot1 / "important.hdf").write_bytes(b"DO-NOT-LOSE")

    def _fail_rename(_src: Path, _dst: Path, **_kwargs: object) -> None:
        raise PermissionError("handle still open")

    monkeypatch.setattr(ws_mod, "_rename_with_retries", _fail_rename)
    with pytest.raises(WorkspaceError, match="original slot preserved on disk"):
        wm.retain(1, plan1)

    # Slot 1 must survive cleanup(1), re-staging worker 1 for plan 02, and close().
    assert (slot1 / "important.hdf").read_bytes() == b"DO-NOT-LOSE"
    wm.cleanup(1)
    assert (slot1 / "important.hdf").read_bytes() == b"DO-NOT-LOSE"

    prj2 = wm.stage(1, plan2)
    slot2 = prj2.parent
    assert slot2 != slot1
    assert (slot1 / "important.hdf").read_bytes() == b"DO-NOT-LOSE"

    wm.cleanup(1)
    assert not slot2.exists()
    assert (slot1 / "important.hdf").read_bytes() == b"DO-NOT-LOSE"

    wm.close()
    assert wm.run_dir.is_dir()
    assert (slot1 / "important.hdf").read_bytes() == b"DO-NOT-LOSE"


def test_close_leaves_orphan_worker_slot_intact(tmp_path: Path) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", tmp_path / "dest"))
    wm.prepare()

    prj1 = wm.stage(1, PlanDescriptor(plan_number="01", geometry_number="01"))
    # Deliberately do NOT call cleanup(1) -> orphan slot.
    wm.close()
    assert wm.run_dir.is_dir()
    assert prj1.is_file()


def test_concurrent_workers_stage_consolidate_and_cleanup(tmp_path: Path) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    src_before = _tree_digests(src)
    dest = tmp_path / "dest"

    plan_nums = [f"{i:02d}" for i in range(1, 7)]
    wm = WorkspaceManager(
        _make_config(
            prj,
            tmp_path / "scratch",
            dest,
            max_workers=4,
            selected_plans=plan_nums,
            compute_sha256=True,
        )
    )
    wm.prepare()

    barrier = threading.Barrier(4)

    def _run_worker(worker_id: int, assigned: list[str]) -> list[Path]:
        outputs: list[Path] = []
        for idx, pnum in enumerate(assigned):
            plan = PlanDescriptor(plan_number=pnum, geometry_number="01")
            staged_prj = wm.stage(worker_id, plan)
            if idx == 0:
                barrier.wait(timeout=5.0)
            payload = f"HDF-RESULT-PLAN-{pnum}-WORKER-{worker_id}".encode()
            (staged_prj.parent / f"Coastal.p{pnum}.hdf").write_bytes(payload)
            (staged_prj.parent / f"Coastal.bco{pnum}").write_text(f"bco {pnum}", encoding="utf-8")
            (staged_prj.parent / "Boundary.dss").write_bytes(f"W{worker_id}-DSS".encode())
            out = wm.consolidate(worker_id, plan)
            outputs.append(out)
            wm.cleanup(worker_id)
        return outputs

    assignments = {
        1: ["01", "05"],
        2: ["02", "06"],
        3: ["03"],
        4: ["04"],
    }
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_run_worker, wid, pnums) for wid, pnums in assignments.items()]
        for fut in futures:
            fut.result()

    wm.close()
    assert not wm.run_dir.exists()

    for wid, pnums in assignments.items():
        for pnum in pnums:
            expected = f"HDF-RESULT-PLAN-{pnum}-WORKER-{wid}".encode()
            assert (dest / f"Coastal.p{pnum}.hdf").read_bytes() == expected
            assert (dest / f"Coastal.bco{pnum}").read_text(encoding="utf-8") == f"bco {pnum}"

    assert (dest / "Boundary.dss").read_bytes() == b"BOUNDARY-DSS-ORIGINAL"
    assert _tree_digests(src) == src_before


def test_shapefile_prj_in_gis_dir_stays_pure_static_and_empty_dest_allowed(tmp_path: Path) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    gis = src / "GIS"
    gis.mkdir()
    (gis / "reach.shp").write_bytes(b"SHP")
    (gis / "reach.prj").write_text(
        'PROJCS["NAD83",GEOGCS["GCS_North_American_1983"]]',
        encoding="utf-8",
    )

    dest = tmp_path / "existing_empty_dest"
    dest.mkdir()
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    wm.prepare()

    staged_prj = wm.stage(1, PlanDescriptor(plan_number="01", geometry_number="01"))
    assert is_junction(staged_prj.parent / "GIS")
    wm.cleanup(1)
    wm.close()


def test_api_guards_and_consolidate_validation(tmp_path: Path) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", tmp_path / "dest"))

    with pytest.raises(WorkspaceError, match="prepare"):
        _ = wm.destination
    with pytest.raises(WorkspaceError, match="prepare"):
        _ = wm.run_dir

    wm.prepare()
    with pytest.raises(WorkspaceError, match="already been called"):
        wm.prepare()

    with pytest.raises(ValueError, match="plan_number"):
        wm.stage(1, PlanDescriptor(plan_number="../01"))

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    plan2 = PlanDescriptor(plan_number="02", geometry_number="02")
    staged_prj = wm.stage(1, plan1)

    with pytest.raises(WorkspaceConsolidationError, match="staged for plan p01"):
        wm.consolidate(1, plan2)
    with pytest.raises(WorkspaceConsolidationError, match="not found"):
        wm.consolidate(1, plan1)

    (staged_prj.parent / "Coastal.p01.hdf").write_bytes(b"")
    with pytest.raises(WorkspaceConsolidationError, match="empty"):
        wm.consolidate(1, plan1)

    wm.cleanup(1)
    wm.close()


# ---------------------------------------------------------------------------
# Inert GUI/GeoRAS metadata, working-copy quarantine, strict active blocks,
# and completed-destination re-run staging tests
# ---------------------------------------------------------------------------


def test_prepare_warns_on_inert_georas_metadata_in_geometry_only(tmp_path: Path) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    (src / "Coastal.g01").write_text(
        "Geom Title=Muncie Style Geom\n"
        "Geom Raster=.\\Terrain\\DEM.tif,True,image,, 0\n"
        "GIS Units=FEET\n"
        "GIS DTM Type=TIN\n"
        "GIS DTM=C:\\GIS_data\\Muncie\\Muncie_Clip\\\\muncie_clip\n"
        "GIS Stream Layer=C:\\GIS_data\\Muncie\\muncie.mdb\\River\n"
        "GIS Cross Section Layer=C:\\GIS_data\\Muncie\\muncie.mdb\\XSCutLines\n",
        encoding="utf-8",
    )
    src_before = _tree_digests(src)

    dest = tmp_path / "dest"
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    warnings = wm.prepare()

    gis_warnings = [w for w in warnings if "Ignored inert legacy GIS metadata path" in w]
    assert len(gis_warnings) == 3
    assert any("GIS DTM" in w for w in gis_warnings)
    assert any("GIS Stream Layer" in w for w in gis_warnings)
    assert any("GIS Cross Section Layer" in w for w in gis_warnings)

    staged = wm.stage(1, PlanDescriptor(plan_number="01", geometry_number="01"))
    assert staged.is_file()
    assert _tree_digests(src) == src_before
    wm.cleanup(1)
    wm.close()

    # The same GIS key in a non-geometry file (.p01) MUST still be rejected.
    src_bad = tmp_path / "src_bad"
    prj_bad = _build_sample_project(src_bad)
    (src_bad / "Coastal.p01").write_text(
        "Plan Title=Bad Plan\nGIS DTM=C:\\GIS_data\\Muncie\\dtm\n",
        encoding="utf-8",
    )
    wm_bad = WorkspaceManager(
        _make_config(prj_bad, tmp_path / "scratch_bad", tmp_path / "dest_bad")
    )
    with pytest.raises(WorkspaceSafetyError, match="Unsafe path reference"):
        wm_bad.prepare()
    assert not (tmp_path / "dest_bad").exists()


def test_prepare_quarantines_external_dxf_filename_in_working_copy_only(tmp_path: Path) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    orig_prj_bytes = (
        b"Proj Title=Junction Style\r\n"
        b"Current Plan=p01\r\n"
        b"Geom File=g01\r\n"
        b"Unsteady File=u01\r\n"
        b"Plan File=p01\r\n"
        b"DSS File=Project.dss\r\n"
        b"DSS Export Filename=\r\n"
        b"DXF Filename=..\\Unsteady Examples\\3ReachUnsteady.\r\n"
        b"DXF OffsetX= 0 \r\n"
    )
    prj.write_bytes(orig_prj_bytes)
    src_before = _tree_digests(src)

    dest = tmp_path / "dest"
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    warnings = wm.prepare()

    q_warnings = [w for w in warnings if "Quarantined external GUI-only export path" in w]
    assert len(q_warnings) == 1
    assert "DXF Filename" in q_warnings[0]
    assert "source untouched" in q_warnings[0]

    # Source .prj MUST remain byte-for-byte identical.
    assert prj.read_bytes() == orig_prj_bytes
    assert _tree_digests(src) == src_before

    # Working-copy dest and staged worker .prj must clear DXF Filename while preserving CRLF.
    expected_quarantined = orig_prj_bytes.replace(
        b"DXF Filename=..\\Unsteady Examples\\3ReachUnsteady.\r\n",
        b"DXF Filename=\r\n",
    )
    assert (dest / "Coastal.prj").read_bytes() == expected_quarantined

    staged_prj = wm.stage(1, PlanDescriptor(plan_number="01", geometry_number="01"))
    assert staged_prj.read_bytes() == expected_quarantined
    wm.cleanup(1)
    wm.close()

    # In-project DXF Filename stays untouched with no quarantine warning.
    src_local = tmp_path / "src_local"
    prj_local = _build_sample_project(src_local)
    with prj_local.open("a", encoding="utf-8") as handle:
        handle.write("DXF Filename=exports\\local.dxf\n")
    dest_local = tmp_path / "dest_local"
    wm_local = WorkspaceManager(_make_config(prj_local, tmp_path / "scratch_local", dest_local))
    local_warnings = wm_local.prepare()
    assert not any("Quarantined" in w for w in local_warnings)
    assert "DXF Filename=exports\\local.dxf" in (dest_local / "Coastal.prj").read_text(
        encoding="utf-8"
    )
    wm_local.close()

    # External DXF Filename inside a non-.prj file MUST still be blocked.
    src_nonprj = tmp_path / "src_nonprj"
    prj_nonprj = _build_sample_project(src_nonprj)
    (src_nonprj / "Coastal.p01").write_text(
        "Plan Title=Bad\nDXF Filename=..\\Outside\\export.dxf\n",
        encoding="utf-8",
    )
    wm_nonprj = WorkspaceManager(
        _make_config(prj_nonprj, tmp_path / "scratch_nonprj", tmp_path / "dest_nonprj")
    )
    with pytest.raises(WorkspaceSafetyError, match="Unsafe path reference"):
        wm_nonprj.prepare()


@pytest.mark.parametrize(
    ("filename", "bad_content"),
    [
        ("Coastal.prj", "Proj Title=X\nDSS Export Filename=C:\\Exports\\out.dss\n"),
        ("Coastal.prj", "Proj Title=X\nDSS Export Filename=..\\Outside\\out.dss\n"),
        ("Coastal.prj", "Proj Title=X\nGIS Export Filename=C:\\Exports\\out.sdf\n"),
        (
            "Coastal.u01",
            "Flow Title=Rain\nMet BC=Precipitation|DSS File=..\\External\\rain.dss\n",
        ),
        (
            "Coastal.u01",
            "Flow Title=Rain\nMet BC=Precipitation|Gridded Filename=C:\\Precip\\aorc.nc\n",
        ),
        ("Coastal.u01", "Flow Title=Rain\nRain File=..\\External\\storm.nc\n"),
        ("Coastal.u01", "Flow Title=IC\nRestart Filename=..\\OtherModel\\model.rst\n"),
        ("Coastal.u01", "Flow Title=IC\nRestart Filename=C:\\Restart\\model.rst\n"),
        ("Coastal.p01", "Plan Title=IC\nIC File=C:\\InitCond\\ic.hdf\n"),
        ("Coastal.g01", "Geom Title=G\nGeom Raster=..\\Outside\\bg.jpg,True,image,, 0\n"),
        ("Coastal.g01", "Geom Title=G\nGeom Raster=C:\\Outside\\bg.jpg,True,image,, 0\n"),
        (
            "Coastal.rasmap",
            '<RASMapper><Layer Name="R" OutputFolder="..\\OutsideResults" /></RASMapper>',
        ),
        (
            "Coastal.rasmap",
            '<RASMapper><Layer Name="D" DSSFile="D:\\Shared\\rain.dss" /></RASMapper>',
        ),
    ],
)
def test_prepare_still_rejects_active_external_paths(
    tmp_path: Path,
    filename: str,
    bad_content: str,
) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    (src / filename).write_text(bad_content, encoding="utf-8")

    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", tmp_path / "dest"))
    with pytest.raises(WorkspaceSafetyError, match="Unsafe path reference"):
        wm.prepare()
    assert not (tmp_path / "dest").exists()


def test_stage_rerun_from_completed_destination_excludes_prior_outputs(tmp_path: Path) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    # Add an ESRI-only GIS_Data folder like Muncie to verify static junctioning.
    gis_data = src / "GIS_Data"
    gis_data.mkdir()
    (gis_data / "Muncie_Clip.prj").write_text(
        'PROJCS["NAD_1983_StatePlane",GEOGCS["GCS_North_American_1983"]]',
        encoding="utf-8",
    )

    dest1 = tmp_path / "dest1"
    wm1 = WorkspaceManager(_make_config(prj, tmp_path / "scratch1", dest1))
    wm1.prepare()

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    plan2 = PlanDescriptor(plan_number="02", geometry_number="02")

    # Simulate completed plan 01 consolidated into dest1.
    prj1 = wm1.stage(1, plan1)
    slot1 = prj1.parent
    (slot1 / "Coastal.p01.hdf").write_bytes(b"COMPLETED-P01-HDF")
    (slot1 / "Coastal.bco01").write_text("bco01", encoding="utf-8")
    (slot1 / "Coastal.o01").write_bytes(b"o01")
    (slot1 / "Coastal.p01.log").write_text("log01", encoding="utf-8")
    wm1.consolidate(1, plan1)
    wm1.cleanup(1)

    # Same-session re-stage after dest1 has completed outputs MUST NOT stage prior .p01.hdf/aux.
    prj_rerun = wm1.stage(1, plan1)
    slot_rerun = prj_rerun.parent
    assert not (slot_rerun / "Coastal.p01.hdf").exists()
    assert not (slot_rerun / "Coastal.bco01").exists()
    assert not (slot_rerun / "Coastal.o01").exists()
    assert not (slot_rerun / "Coastal.p01.log").exists()
    assert is_junction(slot_rerun / "GIS_Data")
    assert normalized_real_path(slot_rerun / "GIS_Data") == normalized_real_path(dest1 / "GIS_Data")
    wm1.cleanup(1)
    wm1.close()

    # Add extra HEC-RAS output artifacts to completed dest1, then run a NEW WorkspaceManager
    # using completed dest1 as its source.
    for artifact in (
        "Coastal.p01.tmp.hdf",
        "Coastal.p01.hdf.bak",
        "Coastal.ic.o01",
        "Coastal.b01",
        "Coastal.r01",
        "Coastal.d01",
        "Coastal.p01.blf",
        "Coastal.p01.computeMsgs.txt",
        "Coastal.p02.hdf",
    ):
        (dest1 / artifact).write_bytes(b"PRIOR-OUTPUT")

    dest1_before = _tree_digests(dest1)
    dest2 = tmp_path / "dest2"
    wm2 = WorkspaceManager(_make_config(dest1 / "Coastal.prj", tmp_path / "scratch2", dest2))
    wm2.prepare()

    # None of the prior plan outputs may exist in dest2 or staged worker slots.
    for forbidden in (
        "Coastal.p01.hdf",
        "Coastal.p01.tmp.hdf",
        "Coastal.p01.hdf.bak",
        "Coastal.bco01",
        "Coastal.o01",
        "Coastal.ic.o01",
        "Coastal.b01",
        "Coastal.r01",
        "Coastal.d01",
        "Coastal.p01.log",
        "Coastal.p01.blf",
        "Coastal.p01.computeMsgs.txt",
        "Coastal.p02.hdf",
    ):
        assert not (dest2 / forbidden).exists()

    s1 = wm2.stage(1, plan1).parent
    s2 = wm2.stage(2, plan2).parent
    for slot in (s1, s2):
        assert not any(p.name.lower().endswith(".p01.hdf") for p in slot.iterdir())
        assert not any(p.name.lower().endswith(".p02.hdf") for p in slot.iterdir())
        assert is_junction(slot / "Terrain")
        assert is_junction(slot / "GIS_Data")
        assert normalized_real_path(slot / "Terrain") == normalized_real_path(dest2 / "Terrain")
        assert normalized_real_path(slot / "Terrain") != normalized_real_path(dest1 / "Terrain")
        assert normalized_real_path(slot / "Terrain") != normalized_real_path(src / "Terrain")
        assert normalized_real_path(slot / "GIS_Data") == normalized_real_path(dest2 / "GIS_Data")

    assert (s1 / "Coastal.g01.hdf").is_file() and not (s1 / "Coastal.g02.hdf").exists()
    assert (s2 / "Coastal.g02.hdf").is_file() and not (s2 / "Coastal.g01.hdf").exists()

    wm2.cleanup(1)
    wm2.cleanup(2)
    wm2.close()
    assert _tree_digests(dest1) == dest1_before


def test_close_retries_already_emptied_orphan_slot_and_removes_run_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    dest = tmp_path / "dest"
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    wm.prepare()

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    slot1 = wm.stage(1, plan1).parent
    run_dir = wm.run_dir

    # Simulate transient Windows directory-handle lock on slot1's final os.rmdir during cleanup().
    real_rmdir = os.rmdir
    lock_slot1 = True
    slot1_close_attempts = 0

    def _flaky_rmdir(target: os.PathLike[str] | str) -> None:
        nonlocal slot1_close_attempts
        if Path(target) == slot1:
            if lock_slot1:
                raise PermissionError("simulated transient directory handle lock")
            slot1_close_attempts += 1
            if slot1_close_attempts == 1:
                raise PermissionError("still releasing on first close attempt")
        real_rmdir(target)

    monkeypatch.setattr(os, "rmdir", _flaky_rmdir)
    monkeypatch.setattr(ws_mod, "_CLOSE_RMDIR_RETRY_DELAY", 0.001)

    with pytest.raises(PermissionError, match="transient directory handle lock"):
        wm.cleanup(1)

    # All children inside slot1 were removed, leaving an empty tracked orphan directory.
    assert slot1.is_dir()
    assert list(slot1.iterdir()) == []
    assert slot1 in wm._orphan_slots

    # Ensure close() uses only os.rmdir (no recursive delete, no unlink, no directory scan).
    def _forbid(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("close() must not scan directories or delete files")

    monkeypatch.setattr(ws_mod, "safe_rmtree", _forbid)
    monkeypatch.setattr(os, "scandir", _forbid)
    monkeypatch.setattr(os, "unlink", _forbid)

    lock_slot1 = False
    wm.close()

    assert slot1_close_attempts == 2
    assert not slot1.exists()
    assert not run_dir.exists()
    assert wm._orphan_slots == []
    assert (dest / "Terrain" / "DEM.tif").is_file()


def test_close_preserves_nonempty_orphan_slot_and_untracked_or_retained_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    dest = tmp_path / "dest"
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    wm.prepare()

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    plan2 = PlanDescriptor(plan_number="02", geometry_number="02")
    slot1 = wm.stage(1, plan1).parent
    slot2 = wm.stage(2, plan2).parent
    run_dir = wm.run_dir

    # Worker 2 fails and is retained under _failed_workers.
    (slot2 / "failure.log").write_text("diverged", encoding="utf-8")
    retained = wm.retain(2, plan2)

    # Untracked empty directory inside run_dir must NOT be scanned or removed by close().
    untracked_empty = run_dir / "untracked_empty_dir"
    untracked_empty.mkdir()

    # Worker 1 cleanup fails mid-way while a file still remains in slot1.
    keep_file = slot1 / "partial_output.txt"
    keep_file.write_text("keep-me", encoding="utf-8")

    def _partial_rmtree(_root: Path, **_kwargs: object) -> None:
        raise PermissionError("file locked before emptying slot")

    monkeypatch.setattr(ws_mod, "safe_rmtree", _partial_rmtree)
    monkeypatch.setattr(ws_mod, "_CLOSE_RMDIR_RETRY_DELAY", 0.001)

    with pytest.raises(PermissionError, match="file locked"):
        wm.cleanup(1)

    assert slot1 in wm._orphan_slots

    wm.close()

    # Non-empty orphan slot, retained slot, untracked directory, and run_dir are all preserved.
    assert run_dir.is_dir()
    assert slot1.is_dir()
    assert keep_file.read_text(encoding="utf-8") == "keep-me"
    assert slot1 in wm._orphan_slots
    assert (retained / "failure.log").read_text(encoding="utf-8") == "diverged"
    assert untracked_empty.is_dir()
