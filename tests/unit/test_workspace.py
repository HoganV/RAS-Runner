"""Unit tests for isolated worker WorkspaceManager."""

from __future__ import annotations

import os
import shutil
import threading
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import h5py
import pytest

from ras_parallel_runner.engine import _file_use
from ras_parallel_runner.engine import workspace as ws_mod
from ras_parallel_runner.engine._workspace_fs import (
    is_junction,
    is_link_or_junction,
    normalized_real_path,
)
from ras_parallel_runner.engine.workspace import (
    CopybackConflict,
    WorkspaceConsolidationError,
    WorkspaceError,
    WorkspaceManager,
    WorkspacePreflightError,
    WorkspaceSafetyError,
)
from ras_parallel_runner.models.config import BatchConfig, OutputMode
from ras_parallel_runner.models.plan import PlanDescriptor

from ..source_integrity import snapshot_tree
from ..synthetic import write_modified_terrain
from .fs_helpers import create_directory_link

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
    in_place_confirmed: bool = False,
    import_external_inputs: bool = False,
    remote_profile: Path | None = None,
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
        in_place_confirmed=in_place_confirmed,
        import_external_inputs=import_external_inputs,
        remote_profile=remote_profile,
    )


def _assert_static_asset(slot: Path, destination: Path) -> None:
    if os.name == "nt":
        assert is_junction(slot)
        assert normalized_real_path(slot) == normalized_real_path(destination)
    else:
        assert slot.is_dir() and not is_link_or_junction(slot)
        assert not slot.samefile(destination)
        assert snapshot_tree(slot) == snapshot_tree(destination)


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
    create_directory_link(src, src / "LoopBack")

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
        ("Coastal.u01", "DSS File=/data/a/b/c/d/e/file.dss\n"),
        ("Coastal.u01", "DSS File=C: relative.dss\n"),
        ("Coastal.u01", "DSS File=../src/Boundary.dss\n"),
        ("Coastal.p01", "Output Folder=..\\src/Results\n"),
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
    src_before = snapshot_tree(src)

    dest = tmp_path / "dest"
    scratch = tmp_path / "scratch"
    wm = WorkspaceManager(_make_config(prj, scratch, dest))
    warnings = wm.prepare()
    assert any("falling back" in w for w in warnings) == (os.name != "nt")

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
        _assert_static_asset(slot / "Terrain", dest / "Terrain")
        _assert_static_asset(slot / "LandCover", dest / "LandCover")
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
    assert snapshot_tree(src) == src_before


def test_local_terrain_cannot_read_raster_outside_private_workspace(tmp_path: Path) -> None:
    prj = _build_sample_project(tmp_path / "src")
    (tmp_path / "sibling.tif").write_bytes(b"unshared")
    (prj.parent / "Terrain" / "DEM.vrt").write_text(
        '<VRTDataset><SourceFilename relativeToVRT="1">../../sibling.tif</SourceFilename>'
        '</VRTDataset>'
    )
    config = _make_config(prj, tmp_path / "scratch", tmp_path / "dest")
    config.smart_skip = False
    config.import_external_inputs = True
    with pytest.raises(WorkspaceSafetyError, match="Terrain preflight.*sibling.tif"):
        WorkspaceManager(config).prepare()
    assert not (tmp_path / "dest").exists()


def test_broken_modified_terrain_blocks_forced_preparation(tmp_path, watch_source):
    prj = _build_sample_project(tmp_path / "src")
    modified = write_modified_terrain(prj.parent / "Terrain")
    modified.with_name("Base.hdf").unlink()
    prj.with_suffix(".rasmap").write_text(
        '<RASMapper><Terrains><Layer Filename="Terrain/Modified.hdf"/></Terrains></RASMapper>'
    )
    watch_source(prj.parent)
    config = _make_config(prj, tmp_path / "scratch", tmp_path / "dest", import_external_inputs=True)
    config.smart_skip = False
    config.force_geompre = True
    with pytest.raises(WorkspaceSafetyError, match="Terrain preflight.*Modified.hdf.*Base.hdf"):
        WorkspaceManager(config).prepare()
    assert not config.dest_folder.exists()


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
    _assert_static_asset(prj1.parent / "LandCover", wm.destination / "LandCover")

    wm.cleanup(1)
    wm.close()


def test_future_dss_output_prevents_sharing_a_static_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    with prj.open("a", encoding="utf-8") as f:
        f.write("DSS Export Filename=.\\Terrain\\future.dss\n")
    linked = []
    original = ws_mod.create_junction

    def record(target: Path, link: Path) -> None:
        linked.append(target.name)
        original(target, link)

    monkeypatch.setattr(ws_mod, "create_junction", record)
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", tmp_path / "dest"))
    wm.prepare()
    try:
        a = wm.stage(1, PlanDescriptor("01")).parent / "Terrain"
        b = wm.stage(2, PlanDescriptor("02")).parent / "Terrain"
        assert "Terrain" not in linked
        (a / "future.dss").write_bytes(b"only worker 1")
        assert not (b / "future.dss").exists()
        assert not (wm.destination / "Terrain" / "future.dss").exists()
    finally:
        wm.close()


def test_staging_rejects_a_required_input_filtered_as_prior_output(tmp_path: Path) -> None:
    prj = _build_sample_project(tmp_path / "src")
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", tmp_path / "dest"))
    wm.prepare()
    plan = PlanDescriptor("02", input_files=(prj.parent / "Coastal.p01.hdf",))
    with pytest.raises(ws_mod.WorkspaceError, match="Required model input"):
        wm.stage(1, plan)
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

    # Once seeded, there is room for two private copies plus headroom, not a third.
    (src / "Terrain" / "big.tif").write_bytes(b"X" * 1_000_000)
    monkeypatch.setattr(
        shutil, "disk_usage", lambda _p: _DiskUsage(4_000_000, 1_000_000, 3_000_000)
    )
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


@pytest.mark.parametrize("collision", ["Coastal.prj", "Terrain"])
def test_seed_rollback_does_not_remove_another_writers_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collision: str
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    dest = tmp_path / "dest"
    dest.mkdir()
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    seed = wm._seed_destination

    def seed_after_write(*args: Any) -> None:
        (dest / collision).write_bytes(b"user data")
        seed(*args)

    monkeypatch.setattr(wm, "_seed_destination", seed_after_write)
    with pytest.raises(FileExistsError):
        wm.prepare()
    assert list(dest.iterdir()) == [dest / collision]
    assert (dest / collision).read_bytes() == b"user data"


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


@pytest.mark.parametrize("failure", ["hdf", "auxiliary", "checksum"])
def test_consolidate_atomic_failure_preserves_prior_dest_and_worker_slot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    watch_source,
) -> None:
    src = tmp_path / "src"
    prj = _build_sample_project(src)
    watch_source(src)
    dest = tmp_path / "dest"
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest, compute_sha256=True))
    wm.prepare()

    prior_hdf = dest / "Coastal.p01.hdf"
    prior_hdf.write_bytes(b"PRIOR-DEST-HDF")

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    prj1 = wm.stage(1, plan1)
    slot1 = prj1.parent
    (slot1 / "Coastal.p01.hdf").write_bytes(b"NEW-WORKER-HDF")

    original_replace = os.replace

    def _fail_replace(src: Path, dst: Path) -> None:
        if dst.suffix == (".bco01" if failure == "auxiliary" else ".hdf"):
            raise PermissionError("destination file locked")
        original_replace(src, dst)

    if failure == "checksum":
        monkeypatch.setattr(ws_mod, "file_digest", lambda path: "wrong-digest")
    else:
        if failure == "auxiliary":
            (slot1 / "Coastal.bco01").write_bytes(b"aux")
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
    src_before = snapshot_tree(src)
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
    assert snapshot_tree(src) == src_before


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
    _assert_static_asset(staged_prj.parent / "GIS", dest / "GIS")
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
    src_before = snapshot_tree(src)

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
    assert snapshot_tree(src) == src_before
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
    src_before = snapshot_tree(src)

    dest = tmp_path / "dest"
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    warnings = wm.prepare()

    q_warnings = [w for w in warnings if "Quarantined external GUI-only export path" in w]
    assert len(q_warnings) == 1
    assert "DXF Filename" in q_warnings[0]
    assert "source untouched" in q_warnings[0]

    # Source .prj MUST remain byte-for-byte identical.
    assert prj.read_bytes() == orig_prj_bytes
    assert snapshot_tree(src) == src_before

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
    _assert_static_asset(slot_rerun / "GIS_Data", dest1 / "GIS_Data")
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

    (dest1 / "run_manifest.json").write_text("{}", encoding="utf-8")
    dest1_before = snapshot_tree(dest1)
    dest2 = tmp_path / "dest2"
    wm2 = WorkspaceManager(_make_config(dest1 / "Coastal.prj", tmp_path / "scratch2", dest2))
    wm2.prepare()

    # None of the prior plan outputs may exist in dest2 or staged worker slots.
    for forbidden in (
        "run_manifest.json",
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
        _assert_static_asset(slot / "Terrain", dest2 / "Terrain")
        _assert_static_asset(slot / "GIS_Data", dest2 / "GIS_Data")
        assert normalized_real_path(slot / "Terrain") != normalized_real_path(dest1 / "Terrain")
        assert normalized_real_path(slot / "Terrain") != normalized_real_path(src / "Terrain")

    assert (s1 / "Coastal.g01.hdf").is_file() and not (s1 / "Coastal.g02.hdf").exists()
    assert (s2 / "Coastal.g02.hdf").is_file() and not (s2 / "Coastal.g01.hdf").exists()

    wm2.cleanup(1)
    wm2.cleanup(2)
    wm2.close()
    assert snapshot_tree(dest1) == dest1_before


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

    # Allow close to remove its private seed; orphan retry must use os.rmdir alone.
    real_rmtree = ws_mod.safe_rmtree

    def _seed_only(path: Path) -> None:
        assert path == run_dir / "_model_seed"
        real_rmtree(path)

    monkeypatch.setattr(ws_mod, "safe_rmtree", _seed_only)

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


def test_in_place_publishes_selected_results_and_preserves_the_model(tmp_path: Path) -> None:
    prj = _build_sample_project(tmp_path / "src")
    (prj.parent / "Coastal.g01.hdf").unlink()
    model = snapshot_tree(prj.parent)
    wm = WorkspaceManager(
        _make_config(
            prj,
            tmp_path / "scratch",
            prj.parent,
            output_mode=OutputMode.IN_PLACE,
            in_place_confirmed=True,
            selected_plans=["01"],
        )
    )
    wm.prepare()
    assert wm.destination == prj.parent
    assert wm.manifest_dir == wm.run_dir
    with pytest.raises(WorkspaceSafetyError, match="not selected"):
        wm.stage(8, PlanDescriptor("02"))
    plan = PlanDescriptor("01", geometry_number="01")
    staged = wm.stage(1, plan)
    slot = staged.parent
    assert normalized_real_path(slot / "Terrain") != normalized_real_path(prj.parent / "Terrain")
    assert not (slot / "Coastal.p01.hdf").exists()
    staged.write_bytes(b"worker metadata")
    (slot / "Boundary.dss").write_bytes(b"worker input")
    outputs = (
        "Coastal.p01.hdf",
        "Coastal.p01.rst",
        "Coastal.c01",
        "Coastal.x01",
        "Coastal.g01.hdf",
    )
    for name in (*outputs, "Coastal.p02.hdf"):
        (slot / name).write_bytes(b"newly generated")
    with h5py.File(slot / "Coastal.g01.hdf", "w") as geo:
        geo.create_dataset("Geometry/Cross Sections/Attributes", data=[1])
    assert wm.consolidate(1, plan) == prj.parent / "Coastal.p01.hdf"
    for name in outputs:
        assert (prj.parent / name).read_bytes() == (slot / name).read_bytes()
    assert not (prj.parent / "Coastal.p02.hdf").exists()
    assert {
        name: digest for name, digest in snapshot_tree(prj.parent).items() if name not in outputs
    } == {name: digest for name, digest in model.items() if name not in outputs}

    wm.reset_slot(1)
    again = wm.stage(1, plan)
    assert again.parent == slot
    assert again.read_bytes() == prj.read_bytes()
    assert (slot / "Coastal.c01").read_bytes() == b"PREPROC-C01"
    assert not (slot / "Coastal.g01.hdf").exists()
    assert not (slot / "Coastal.p01.rst").exists()
    wm.reset_slot(1)
    (wm.manifest_dir / "run_manifest.json").write_text("{}")
    wm.close()
    assert list(wm.manifest_dir.iterdir()) == [wm.manifest_dir / "run_manifest.json"]


def test_in_place_rejects_wrong_destination_and_selected_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    options = {"output_mode": OutputMode.IN_PLACE, "in_place_confirmed": True}
    scratch = tmp_path / "scratch"
    with pytest.raises(WorkspacePreflightError, match="parent folder"):
        WorkspaceManager(_make_config(prj, scratch, tmp_path / "elsewhere", **options)).prepare()
    monkeypatch.setattr(
        ws_mod.project_loader, "_is_file_write_locked", lambda path: path.name == "Coastal.p01.hdf"
    )
    with pytest.raises(WorkspacePreflightError, match="write-locked"):
        WorkspaceManager(_make_config(prj, scratch, **options)).prepare()
    wm = WorkspaceManager(_make_config(prj, scratch, selected_plans=["02"], **options))
    wm.prepare()
    wm.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows file access")
def test_in_place_reports_all_denied_outputs_without_changing_permissions(tmp_path: Path) -> None:
    prj = _build_sample_project(tmp_path / "src")
    cfg = _make_config(
        prj, tmp_path / "scratch", output_mode=OutputMode.IN_PLACE, in_place_confirmed=True
    )
    hdf, bco = prj.with_suffix(".p01.hdf"), prj.with_suffix(".bco01")
    before = snapshot_tree(prj.parent)
    hdf.chmod(0o444)
    try:
        with bco.open("rb"), pytest.raises(CopybackConflict) as failure:
            WorkspaceManager(cfg).prepare()
        assert hdf.name in str(failure.value) and bco.name in str(failure.value)
        assert not os.access(hdf, os.W_OK)
        assert not cfg.scratch_root.exists()
        assert snapshot_tree(prj.parent) == before
    finally:
        hdf.chmod(0o666)


@pytest.mark.skipif(os.name != "nt", reason="Windows RAS process handles")
def test_in_place_matches_live_ras_handles_by_project_and_runnable_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    other = _build_sample_project(tmp_path / "other")
    mapper = prj.with_suffix(".rasmap")
    files = [other.with_suffix(".rasmap"), prj.with_suffix(".p01.hdf")]
    proc = SimpleNamespace(
        info={"name": "RasMapper.exe"}, pid=123,
        open_files=lambda: [SimpleNamespace(path=str(path)) for path in files],
    )
    monkeypatch.setattr(_file_use.psutil, "process_iter", lambda _: [proc])
    cfg = _make_config(
        prj, tmp_path / "scratch", output_mode=OutputMode.IN_PLACE, in_place_confirmed=True
    )
    wm = WorkspaceManager(cfg)
    wm.prepare(frozenset({"02"}))  # p01 was skipped; the other Coastal.rasmap is unrelated.
    try:
        plan = PlanDescriptor("02")
        staged = wm.stage(1, plan)
        staged.with_suffix(".p02.hdf").write_bytes(b"new result")
        files.append(mapper)
        with pytest.raises(WorkspaceConsolidationError, match="RasMapper.exe"):
            wm.consolidate(1, plan)
        assert not prj.with_suffix(".p02.hdf").exists()
    finally:
        wm.cleanup(1)
        wm.close()

    with pytest.raises(CopybackConflict) as failure:
        WorkspaceManager(cfg).prepare(frozenset({"02"}))
    assert str(mapper) in str(failure.value) and "PID 123" in str(failure.value)
    assert str(other.parent) not in str(failure.value)
    assert "p01.hdf" not in str(failure.value)
    working = WorkspaceManager(_make_config(prj, tmp_path / "scratch"))
    working.prepare()
    working.close()


@pytest.mark.parametrize("failure", ["source edit", "edit during copy", "locked output"])
def test_in_place_preserves_prior_result_and_saves_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    wm = WorkspaceManager(
        _make_config(
            prj,
            tmp_path / "scratch",
            output_mode=OutputMode.IN_PLACE,
            in_place_confirmed=True,
        )
    )
    wm.prepare()
    plan = PlanDescriptor("01")
    slot = wm.stage(1, plan).parent
    filename = "Coastal.p01.hdf"
    (slot / filename).write_bytes(b"new result")
    if failure == "source edit":
        prj.write_bytes(b"source edited during execution")
    elif failure == "edit during copy":
        original_copy = ws_mod.atomic_copy_file

        def edit_source_after_copy(src: Path, dst: Path, **kwargs: Any) -> int:
            written = original_copy(src, dst, **kwargs)
            prj.write_bytes(b"source edited while writing copy")
            return written

        monkeypatch.setattr(ws_mod, "atomic_copy_file", edit_source_after_copy)
    else:
        original_replace = os.replace

        def locked_replace(src: Path, dst: Path) -> None:
            if dst == prj.parent / filename:
                raise PermissionError("locked")
            original_replace(src, dst)

        monkeypatch.setattr(os, "replace", locked_replace)
    with pytest.raises(WorkspaceConsolidationError, match="Recovery folder") as err:
        wm.consolidate(1, plan)
    (recovered,) = (wm.run_dir / "_pending_copyback").glob(f"*/{filename}")
    assert str(recovered.parent) in str(err.value)
    assert recovered.read_bytes() == b"new result"
    assert (prj.parent / filename).read_bytes() == b"STALE-P01-HDF"
    wm.cleanup(1)
    wm.close()
    assert recovered.is_file()


@pytest.mark.parametrize("mode", [OutputMode.IN_PLACE, OutputMode.WORKING_COPY])
def test_observed_series_metadata_allows_staging_and_copyback(
    tmp_path: Path, mode: OutputMode
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    unrelated_flow = prj.with_suffix(".u02")
    observed_series = (
        b"Flow Title=Unrelated Flow\n"
        b"Observed Time Series=Flow|TS Name=XS: Cedar, Test (0.00)\n"
        b"Observed Time Series=Flow|TS Source=Table\n"
        b"Observed Time Series=Flow|TS Table StartDateTime=01JAN2020 00:15\n"
        b"Observed Time Series=Stage|TS DSS Pathname=//CEDAR/STAGE/01JAN2020/1HOUR/OBS/\n"
        b"Observed Time Series=0\n"
    )
    unrelated_flow.write_bytes(observed_series)
    wm = WorkspaceManager(
        _make_config(prj, tmp_path / "scratch", output_mode=mode, in_place_confirmed=True),
    )
    wm.prepare()
    plan = PlanDescriptor("01")
    try:
        slot = wm.stage(1, plan).parent
        assert (slot / unrelated_flow.name).read_bytes() == observed_series
        (slot / "Coastal.p01.hdf").write_bytes(b"verified")
        published = wm.consolidate(1, plan)
        assert published == wm.destination / "Coastal.p01.hdf"
        assert published.read_bytes() == b"verified"
        assert (wm.destination / unrelated_flow.name).read_bytes() == observed_series
        assert unrelated_flow.read_bytes() == observed_series
    finally:
        wm.cleanup(1)
        wm.close()


@pytest.mark.parametrize("mode", [OutputMode.IN_PLACE, OutputMode.WORKING_COPY])
@pytest.mark.parametrize(
    ("key", "suffix"),
    [("TS DSS Filename", ".u02"), ("tS dSs FiLe", ".u02"), ("DSS File", ".p01")],
)
def test_nested_observed_series_input_is_staged_and_protected_on_copyback(
    tmp_path: Path, mode: OutputMode, key: str, suffix: str
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    relative = Path("DSS/Cedar Flow=Observed.dss")
    (prj.parent / relative).write_bytes(b"original observations")
    with prj.with_suffix(suffix).open("a", encoding="utf-8") as model_file:
        model_file.write(f'Observed Time Series=Flow|{key}=".\\dss\\cedar flow=observed.dss"\n')
    with prj.with_suffix(".p01").open("a", encoding="utf-8") as plan_file:
        plan_file.write(f'DSS File="{relative.as_posix()}"\n')

    wm = WorkspaceManager(
        _make_config(prj, tmp_path / "scratch", output_mode=mode, in_place_confirmed=True),
    )
    wm.prepare()
    plan = PlanDescriptor("01")
    try:
        slot = wm.stage(1, plan).parent
        assert (slot / relative).read_bytes() == b"original observations"
        (slot / relative).write_bytes(b"new DSS results")
        assert (wm.destination / relative).read_bytes() == b"original observations"
        (slot / "Coastal.p01.hdf").write_bytes(b"verified")
        assert wm.consolidate(1, plan).read_bytes() == b"verified"
        assert (wm.destination / relative).read_bytes() == b"original observations"
        assert (prj.parent / relative).read_bytes() == b"original observations"
        assert (wm.destination / "_dss_outputs/p01" / relative).read_bytes() == b"new DSS results"
    finally:
        wm.cleanup(1)
        wm.close()


@pytest.mark.parametrize(
    ("key", "value", "import_external"),
    [
        ("TS DSS Filename", r"C:\External\Observed.dss", False),
        ("TS DSS File", r"\\fileserver\share\Observed.dss", False),
        ("TS DSS Filename", r"\External\Observed.dss", False),
        ("TS DSS File", "../Observed.dss", False),
        ("TS DSS Filename", "file:///C:/External/Observed.dss", True),
        ("TS DSS File", "https://example.com/Observed.dss", True),
        ("TS DSS File", "../Observed.dss", True),
        ("DSS File", "../Observed.dss", True),
    ],
)
def test_prepare_rejects_unsafe_nested_observed_series_input(
    tmp_path: Path, key: str, value: str, import_external: bool
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    (tmp_path / "Observed.dss").write_bytes(b"external observations")
    # The importer can match the plain declaration but must reject the wrapped one.
    plain = f"DSS File={value}\n" if key == "DSS File" else ""
    prj.with_suffix(".u02").write_text(
        f'{plain}Observed Time Series=Flow|{key}="{value}"\n',
        encoding="utf-8",
    )
    dest = tmp_path / "dest"
    wm = WorkspaceManager(
        _make_config(prj, tmp_path / "scratch", dest, import_external_inputs=import_external)
    )
    observed_line = 2 if plain else 1
    diagnostic = rf"Unsafe path reference in Coastal\.u02:{observed_line} .*{key}"
    with pytest.raises(WorkspaceSafetyError, match=diagnostic):
        wm.prepare()
    assert not dest.exists()


def test_prepare_rejects_malformed_observed_series_record(tmp_path: Path) -> None:
    prj = _build_sample_project(tmp_path / "src")
    prj.with_suffix(".u02").write_text(
        "Observed Time Series=Flow|TS DSS File\n", encoding="utf-8"
    )
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch"))
    with pytest.raises(WorkspaceSafetyError, match=r"Coastal\.u02:1 .*Observed Time Series"):
        wm.prepare()


@pytest.mark.parametrize("mode", [OutputMode.IN_PLACE, OutputMode.WORKING_COPY])
@pytest.mark.parametrize(
    ("output", "second_plan", "routed"),
    [
        ("dss", "", False),
        ("Result.dss", "DSS File=RESULT.dss\n", True),
        ("Boundary.dss", "", True),
        ("DSS/Observed.dss", "", True),
    ],
)
def test_dss_copyback_uses_plan_declarations_and_protects_inputs(
    tmp_path: Path, mode: OutputMode, output: str, second_plan: str, routed: bool
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    with (prj.parent / "Coastal.p01").open("a", encoding="utf-8") as plan:
        plan.write(f"DSS File={output}\n")
    with (prj.parent / "Coastal.p02").open("a", encoding="utf-8") as plan:
        plan.write(second_plan)
    wm = WorkspaceManager(
        _make_config(prj, tmp_path / "scratch", output_mode=mode, in_place_confirmed=True),
    )
    warnings = wm.prepare()
    assert any("DSS output" in warning for warning in warnings) == routed
    plan = PlanDescriptor("01")
    slot = wm.stage(1, plan).parent
    relative = Path("Coastal.dss" if output == "dss" else output)
    input_path = prj.parent / relative
    expected_input = input_path.read_bytes() if input_path.is_file() else None
    (slot / relative).write_bytes(b"new DSS results")
    (slot / "Project.dss").write_bytes(b"do not publish")
    (slot / "Coastal.p01.hdf").write_bytes(b"verified")
    wm.consolidate(1, plan)
    target = wm.destination / ("_dss_outputs/p01" if routed else "") / relative
    assert target.read_bytes() == b"new DSS results"
    assert (wm.destination / "Project.dss").read_bytes() == b"PROJECT-DSS-SHARED-ORIGINAL"
    if expected_input is not None:
        assert (wm.destination / relative).read_bytes() == expected_input
    wm.reset_slot(1)
    slot = wm.stage(1, plan).parent
    assert not (slot / "_dss_outputs").exists()
    if expected_input is None:
        assert not (slot / relative).exists()
    wm.cleanup(1)
    wm.close()


def test_external_dss_input_is_rewritten_only_in_private_model(tmp_path: Path) -> None:
    prj = _build_sample_project(tmp_path / "src")
    external = tmp_path / "external.dss"
    external.write_bytes(b"boundary records")
    flow = prj.parent / "Coastal.u01"
    original = b"Use DSS=True\nDSS File=..\\external.dss\n"
    flow.write_bytes(original)
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", import_external_inputs=True))
    wm.prepare()
    slot = wm.stage(1, PlanDescriptor("01", input_files=(external,))).parent
    assert b"..\\external.dss" not in (slot / flow.name).read_bytes()
    (imported,) = slot.glob("_external_inputs/*/external.dss")
    assert imported.read_bytes() == external.read_bytes()
    assert flow.read_bytes() == original
    wm.cleanup(1)
    wm.close()


def test_in_place_rejects_changed_external_boundary_and_keeps_results(tmp_path: Path) -> None:
    prj = _build_sample_project(tmp_path / "src")
    external = tmp_path / "boundary.dss"
    external.write_bytes(b"original")
    prj.with_suffix(".u01").write_bytes(b"Use DSS=True\nDSS File=..\\boundary.dss\n")
    original = snapshot_tree(prj.parent)
    wm = WorkspaceManager(
        _make_config(
            prj, tmp_path / "scratch", output_mode=OutputMode.IN_PLACE,
            in_place_confirmed=True, import_external_inputs=True,
        )
    )
    wm.prepare()
    plan = PlanDescriptor("01", input_files=(external,))
    result = wm.stage(1, plan).with_suffix(".p01.hdf")
    result.write_bytes(b"verified")
    external.write_bytes(b"new boundary conditions")
    with pytest.raises(WorkspaceConsolidationError, match="External input changed"):
        wm.consolidate(1, plan)
    wm.cleanup(1)
    wm.close()
    assert snapshot_tree(prj.parent) == original
    (pending,) = (wm.run_dir / "_pending_copyback").glob(f"*/{result.name}")
    assert pending.read_bytes() == b"verified"


def test_remote_profile_budgets_and_stages_private_static_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    (prj.parent / "Terrain" / "big.tif").write_bytes(b"X" * 1_000_000)
    cfg = _make_config(
        prj,
        tmp_path / "scratch",
        remote_profile=tmp_path / "remote.json",
    )

    def reject_junction(target: Path, link: Path) -> None:
        pytest.fail(f"Remote staging tried to create a link: {link} -> {target}")

    monkeypatch.setattr(ws_mod, "create_junction", reject_junction)
    monkeypatch.setattr(shutil, "disk_usage", lambda _: _DiskUsage(4_000_000, 2_000_000, 2_000_000))
    with pytest.raises(WorkspacePreflightError, match="Insufficient disk space"):
        WorkspaceManager(cfg).prepare()
    monkeypatch.setattr(shutil, "disk_usage", lambda _: _DiskUsage(10_000_000, 0, 10_000_000))
    wm = WorkspaceManager(cfg)
    wm.prepare()
    slot = wm.stage(1, PlanDescriptor("01")).parent
    assert not is_link_or_junction(slot / "Terrain")
    assert snapshot_tree(slot / "Terrain") == snapshot_tree(wm.destination / "Terrain")
    wm.cleanup(1)
    wm.close()


def test_in_place_rerun_excludes_old_dss_exports_but_keeps_restart_inputs(tmp_path: Path) -> None:
    prj = _build_sample_project(tmp_path / "src")
    with (prj.parent / "Coastal.p01").open("a", encoding="utf-8") as plan:
        plan.write("DSS Export Filename=Export.dss\n")
    with (prj.parent / "Coastal.u01").open("a", encoding="utf-8") as flow:
        flow.write("Use Restart=True\nRestart Filename=Coastal.p01.rst\n")
    export = prj.parent / "Export.dss"
    export.write_bytes(b"previous export")
    restart = prj.parent / "Coastal.p01.rst"
    restart.write_bytes(b"input restart")
    for folder in ("_dss_outputs/p02", "_pending_copyback/p02", "_failed_workers/p02"):
        artifact = prj.parent / folder / "old.dss"
        artifact.parent.mkdir(parents=True)
        artifact.write_bytes(b"old runner artifact")
    wm = WorkspaceManager(
        _make_config(
            prj, tmp_path / "scratch", output_mode=OutputMode.IN_PLACE, in_place_confirmed=True
        )
    )
    wm.prepare()
    plan = PlanDescriptor("01", input_files=(export, restart))
    slot = wm.stage(1, plan).parent
    assert not any(path.name.startswith("_") for path in slot.iterdir())
    assert not (slot / export.name).exists()
    assert (slot / restart.name).read_bytes() == b"input restart"
    (slot / restart.name).write_bytes(b"new restart")
    (slot / export.name).write_bytes(b"updated export")
    (slot / "Coastal.p01.hdf").write_bytes(b"updated plan HDF")
    wm.consolidate(1, plan)
    assert export.read_bytes() == b"updated export"
    assert restart.read_bytes() == b"input restart"
    wm.cleanup(1)
    wm.close()


@pytest.mark.parametrize("mode", list(OutputMode))
def test_timestamped_restarts_are_scoped_to_the_producing_plan(
    tmp_path: Path, mode: OutputMode, watch_source,
) -> None:
    from ras_commander import RasPlan

    prj = _build_sample_project(tmp_path / "src")
    output = RasPlan._expected_restart_filename(prj.with_suffix(".p01"), "02JAN1900", "1200")
    assert output == "Coastal.p01.02JAN1900 1200.rst"
    protected = "Coastal.p01.01JAN1900 2400.rst"
    with prj.with_suffix(".u01").open("a") as flow:
        flow.write(f"Use Restart=-1\nRestart Filename={protected}\n")
    (prj.parent / protected).write_bytes(b"initial condition")
    (prj.parent / output).write_bytes(b"stale")
    if mode is OutputMode.WORKING_COPY:
        watch_source(prj.parent)
    wm = WorkspaceManager(_make_config(
        prj, tmp_path / "scratch", output_mode=mode, in_place_confirmed=True,
    ))
    wm.prepare()
    plan = PlanDescriptor("01", geometry_number="01", input_files=(prj.parent / protected,))
    slot = wm.stage(1, plan).parent
    assert not (slot / output).exists()
    assert (slot / protected).read_bytes() == b"initial condition"
    (slot / protected).write_bytes(b"worker change")
    (slot / output).write_bytes(b"replacement")
    second = "Coastal.p01.03jan1900 0000.RST"
    (slot / second).write_bytes(b"second output")
    unrelated = ["Coastal.p02.02JAN1900 1200.rst", "Other.p01.02JAN1900 1200.rst",
                 "Coastal.p01.user notes.rst"]
    for filename in unrelated:
        (slot / filename).write_bytes(b"unrelated")
    (slot / "Coastal.p01.hdf").write_bytes(b"verified")
    wm.consolidate(1, plan)
    wm.reset_slot(1)
    wm.close()
    assert (wm.destination / output).read_bytes() == b"replacement"
    assert (wm.destination / second).read_bytes() == b"second output"
    assert (wm.destination / protected).read_bytes() == b"initial condition"
    assert not any((wm.destination / name).exists() for name in unrelated)


@pytest.mark.parametrize("mode", list(OutputMode))
def test_prior_solution_results_are_available_in_private_slots(
    tmp_path: Path, mode: OutputMode, watch_source,
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    prj.with_suffix(".u01").write_text(
        "Use Restart= 0\nPrior WS Filename=Coastal.p02\nPrior WS Profile=PF 1\n"
    )
    upstream = [prj.with_suffix(".p02.hdf"), prj.with_suffix(".o02")]
    for path in upstream:
        path.write_bytes(b"upstream")
    if mode is OutputMode.WORKING_COPY:
        watch_source(prj.parent)
    wm = WorkspaceManager(_make_config(
        prj, tmp_path / "scratch", selected_plans=["01"], output_mode=mode, in_place_confirmed=True,
    ))
    wm.prepare()
    plan = PlanDescriptor("01", input_files=tuple(upstream))
    slot = wm.stage(1, plan).parent
    for path in upstream:
        assert (slot / path.name).read_bytes() == b"upstream"
        (slot / path.name).write_bytes(b"private")
    assert not (slot / "Coastal.p01.hdf").exists()
    (slot / "Coastal.p01.hdf").write_bytes(b"verified")
    wm.consolidate(1, plan)
    wm.cleanup(1)
    wm.close()
    for path in upstream:
        assert (wm.destination / path.name).read_bytes() == b"upstream"


@pytest.mark.parametrize("reference", ["Coastal.p02", "Coastal.p02.hdf"])
def test_in_place_protects_prior_solution_even_if_producer_is_selected(
    tmp_path: Path, reference: str, watch_source,
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    prj.with_suffix(".u01").write_text(f"Use Restart=0\nPrior WS Filename={reference}\n")
    prj.with_suffix(".p02.hdf").write_bytes(b"input")
    watch_source(prj.parent)
    wm = WorkspaceManager(_make_config(
        prj, tmp_path / "scratch", output_mode=OutputMode.IN_PLACE, in_place_confirmed=True,
    ))
    with pytest.raises(WorkspaceSafetyError, match="referenced as a model input"):
        wm.prepare()
    assert not (tmp_path / "scratch").exists()


@pytest.mark.parametrize("mode", list(OutputMode))
def test_publish_verified_embedded_geometry_as_a_pair(
    tmp_path: Path, mode: OutputMode, watch_source,
) -> None:
    from ras_parallel_runner.engine import geom_dedup

    from .test_geom_dedup import _write_compiled_7x_hdf

    prj = _build_sample_project(tmp_path / "src")
    prj.with_suffix(".c01").unlink()
    old = prj.with_suffix(".g01.hdf")
    _write_compiled_7x_hdf(old, include_xsec_tables=False)
    prj.with_suffix(".x01").write_bytes(b"old")
    if mode is OutputMode.WORKING_COPY:
        watch_source(prj.parent)
    wm = WorkspaceManager(_make_config(
        prj, tmp_path / "scratch", output_mode=mode, in_place_confirmed=True,
    ))
    wm.prepare()
    plan = PlanDescriptor("01", geometry_number="01")
    staged = wm.stage(1, plan)
    _write_compiled_7x_hdf(staged.with_suffix(".g01.hdf"))
    staged.with_suffix(".x01").write_bytes(b"matched")
    staged.with_suffix(".p01.hdf").write_bytes(b"verified")
    wm.consolidate(1, plan)
    products = geom_dedup._geometry_files(wm.destination / prj.name, "g01")
    assert not geom_dedup._needs_preprocessing(*products)
    assert products[1].read_bytes() == staged.with_suffix(".g01.hdf").read_bytes()
    assert products[3].read_bytes() == b"matched"
    wm.cleanup(1)
    wm.close()


@pytest.mark.parametrize("failure", ["tables", "association", "xfile", "unchanged_xfile"])
def test_incomplete_geometry_update_cannot_split_existing_pair(
    tmp_path: Path, failure: str,
) -> None:
    from .test_geom_dedup import _write_compiled_7x_hdf

    prj = _build_sample_project(tmp_path / "src")
    prj.with_suffix(".c01").unlink()
    old = prj.with_suffix(".g01.hdf")
    _write_compiled_7x_hdf(old, include_xsec_tables=False)
    with h5py.File(old, "a") as geo:
        geo["Geometry"].attrs["Terrain Filename"] = r".\Terrain\DEM.hdf"
    if failure == "unchanged_xfile":
        prj.with_suffix(".x01").write_bytes(b"previous run geometry")
    before = snapshot_tree(prj.parent)
    wm = WorkspaceManager(_make_config(
        prj, tmp_path / "scratch", output_mode=OutputMode.IN_PLACE, in_place_confirmed=True,
    ))
    wm.prepare()
    plan = PlanDescriptor("01", geometry_number="01")
    staged = wm.stage(1, plan)
    candidate = staged.with_suffix(".g01.hdf")
    _write_compiled_7x_hdf(candidate, include_xsec_tables=failure != "tables")
    if failure != "association":
        with h5py.File(candidate, "a") as geo:
            geo["Geometry"].attrs["Terrain Filename"] = r".\Terrain\DEM.hdf"
    if failure not in {"xfile", "unchanged_xfile"}:
        staged.with_suffix(".x01").write_bytes(b"new x")
    staged.with_suffix(".p01.hdf").write_bytes(b"verified")
    with pytest.raises(WorkspaceConsolidationError, match="geometry"):
        wm.consolidate(1, plan)
    assert snapshot_tree(prj.parent) == before
    wm.cleanup(1)
    wm.close()


@pytest.mark.parametrize("mode", list(OutputMode))
@pytest.mark.parametrize("original_xfile", [True, False])
def test_blocked_geometry_pair_publication_restores_previous_products(
    tmp_path: Path, mode: OutputMode, original_xfile: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from .test_geom_dedup import _write_compiled_7x_hdf

    prj = _build_sample_project(tmp_path / "src")
    prj.with_suffix(".c01").unlink()
    _write_compiled_7x_hdf(prj.with_suffix(".g01.hdf"), include_xsec_tables=False)
    if original_xfile:
        prj.with_suffix(".x01").write_bytes(b"previous run geometry")
    wm = WorkspaceManager(_make_config(
        prj, tmp_path / "scratch", output_mode=mode, in_place_confirmed=True,
    ))
    wm.prepare()
    plan = PlanDescriptor("01", geometry_number="01")
    staged = wm.stage(1, plan)
    _write_compiled_7x_hdf(staged.with_suffix(".g01.hdf"))
    staged.with_suffix(".x01").write_bytes(b"compiled run geometry")
    staged.with_suffix(".p01.hdf").write_bytes(b"verified")
    before = snapshot_tree(wm.destination)
    rename = os.replace
    geometry = {wm.destination / f"Coastal.{suffix}" for suffix in ("g01.hdf", "x01")}
    first = None

    def block_second_product(src, dst):
        nonlocal first
        if dst in geometry:
            if first and first != dst:
                raise PermissionError("blocked geometry product")
            first = dst
        rename(src, dst)

    monkeypatch.setattr(os, "replace", block_second_product)
    with pytest.raises(WorkspaceConsolidationError, match="blocked geometry product"):
        wm.consolidate(1, plan)
    assert snapshot_tree(wm.destination) == before
    wm.cleanup(1)
    wm.close()
    (recovery,) = (wm.run_dir / "_pending_copyback").iterdir()
    assert (recovery / "Coastal.x01").read_bytes() == b"compiled run geometry"
    assert (recovery / "Coastal.g01.hdf").is_file()
    assert (recovery / "Coastal.p01.hdf").read_bytes() == b"verified"
