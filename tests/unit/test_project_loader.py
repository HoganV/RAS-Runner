"""Unit tests for read-only HEC-RAS project loader, staleness detection, and path audits."""

from __future__ import annotations

import logging
import os
import sys
import tempfile
import types
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from unittest.mock import Mock

import h5py
import pytest
from ras_commander import RasUnsteady
from ras_commander import ras as global_ras

import ras_parallel_runner.engine as engine_pkg
from ras_parallel_runner.engine import project_loader
from ras_parallel_runner.engine._workspace_fs import stale_input_reason
from ras_parallel_runner.engine.project_loader import ProjectSnapshot, load_project
from ras_parallel_runner.models.plan import ExistingResultStatus, PlanDescriptor, PlanQaMetrics

from ..synthetic import write_modified_terrain


def _set_mtime(path: Path, epoch_seconds: float) -> None:
    os.utime(path, (epoch_seconds, epoch_seconds))


def _install_fake_hdf_qa(
    monkeypatch: pytest.MonkeyPatch,
    inspect_fn: Callable[..., PlanQaMetrics],
) -> None:
    """Register a fake ``ras_parallel_runner.engine.hdf_qa`` module for unit tests."""
    fake_mod = types.ModuleType("ras_parallel_runner.engine.hdf_qa")
    fake_mod.inspect_hdf = inspect_fn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ras_parallel_runner.engine.hdf_qa", fake_mod)
    monkeypatch.setattr(engine_pkg, "hdf_qa", fake_mod, raising=False)


def _write_synthetic_project(
    project_dir: Path,
    *,
    stem: str = "DemoModel",
    metric: bool = False,
    include_rasmap: bool = True,
    terrain_rel: str = r".\Terrain\Terrain.hdf",
    create_terrain: bool = True,
    dss_rel: str = r".\Boundary\inflow.dss",
    create_dss: bool = True,
    restart_rel: str | None = None,
    create_restart: bool = False,
) -> Path:
    """Create a realistic synthetic HEC-RAS project with unsteady p01 and steady p02."""
    project_dir.mkdir(parents=True, exist_ok=True)
    units_line = "SI Units" if metric else "English Units"

    prj = project_dir / f"{stem}.prj"
    prj.write_text(
        "\n".join(
            [
                f"Proj Title={stem} Synthetic Study",
                "Current Plan=p01",
                units_line,
                "Geom File=g01",
                "Flow File=f01",
                "Unsteady File=u01",
                "Plan File=p01",
                "Plan File=p02",
                "",
            ]
        ),
        encoding="utf-8",
    )

    # Geometry g01
    (project_dir / f"{stem}.g01").write_text(
        "Geom Title=Base Geometry\nProgram Version=6.60\n",
        encoding="utf-8",
    )

    # Unsteady flow u01 with DSS reference
    u01_lines = [
        "Flow Title=100yr Unsteady",
        "Program Version=6.60",
        "Boundary Location=River,Reach,1000",
        "Flow Hydrograph= 2",
        "     100     200",
        f"DSS File={dss_rel}",
    ]
    if restart_rel:
        u01_lines.append(f"Restart Filename={restart_rel}")
    (project_dir / f"{stem}.u01").write_text("\n".join(u01_lines) + "\n", encoding="utf-8")

    # Steady flow f01
    (project_dir / f"{stem}.f01").write_text(
        "Flow Title=Steady Profiles\nProgram Version=6.60\nNumber of Profiles= 1\n",
        encoding="utf-8",
    )

    # Plan p01 (unsteady, 4 cores configured)
    (project_dir / f"{stem}.p01").write_text(
        "\n".join(
            [
                "Plan Title=100yr 2D Unsteady",
                "Program Version=6.60",
                "Short Identifier=100yr_2D",
                "Geom File=g01",
                "Flow File=u01",
                "DSS File=dss",
                "UNET D1 Cores= 4",
                "UNET D2 Cores= 4",
                "",
            ]
        ),
        encoding="utf-8",
    )

    # Plan p02 (steady, All Available cores -> None)
    (project_dir / f"{stem}.p02").write_text(
        "\n".join(
            [
                "Plan Title=Steady Base",
                "Program Version=6.60",
                "Short Identifier=Steady_Base",
                "Geom File=g01",
                "Flow File=f01",
                "DSS File=dss",
                "UNET D1 Cores= 0",
                "UNET D2 Cores= 0",
                "",
            ]
        ),
        encoding="utf-8",
    )

    if create_dss and not dss_rel.startswith(("Z:", "\\\\")):
        dss_path = project_dir.joinpath(*PureWindowsPath(dss_rel).parts)
        dss_path.parent.mkdir(parents=True, exist_ok=True)
        dss_path.write_bytes(b"DSS_SYNTHETIC")

    if restart_rel and create_restart and not restart_rel.startswith(("Z:", "\\\\")):
        rst_path = project_dir.joinpath(*PureWindowsPath(restart_rel).parts)
        rst_path.parent.mkdir(parents=True, exist_ok=True)
        rst_path.write_bytes(b"RST_SYNTHETIC")

    if include_rasmap:
        geom_layer = (
            f'    <Layer Name="Base Geometry" Type="RASGeometry" Filename=".\\{stem}.g01.hdf" />'
        )
        (project_dir / f"{stem}.rasmap").write_text(
            "\n".join(
                [
                    "<RASMapper>",
                    "  <Geometries>",
                    geom_layer,
                    "  </Geometries>",
                    "  <Terrains>",
                    f'    <Layer Name="Terrain" Type="TerrainLayer" Filename="{terrain_rel}" />',
                    "  </Terrains>",
                    "</RASMapper>",
                ]
            ),
            encoding="utf-8",
        )
        if create_terrain and not terrain_rel.startswith(("Z:", "\\\\")):
            t_path = project_dir.joinpath(*PureWindowsPath(terrain_rel).parts)
            t_path.parent.mkdir(parents=True, exist_ok=True)
            t_path.write_bytes(b"TERRAIN_HDF_SYNTHETIC")

    return prj


def test_load_project_real_ras_commander_preserves_source_and_global_singleton(
    tmp_path: Path,
) -> None:
    proj_dir = tmp_path / "Study"
    prj = _write_synthetic_project(proj_dir, metric=False)

    # Record global ras singleton state and source directory state before load.
    prev_global_prj = getattr(global_ras, "prj_file", None)
    before_files = {p.name: p.stat().st_mtime_ns for p in proj_dir.rglob("*")}

    snap = load_project(prj, ras_exe=None)

    assert isinstance(snap, ProjectSnapshot)
    assert snap.project_prj == prj.resolve()
    assert snap.project_title == "DemoModel Synthetic Study"
    assert snap.project_name == "DemoModel"
    assert snap.is_metric is False
    assert snap.is_cloud_synced is False
    assert snap.missing_files == []
    assert snap.external_paths == []
    assert snap.warnings == []

    # Plans parsed via real ras_commander with normalized 2-digit numbers
    assert len(snap.plans) == 2
    p01, p02 = snap.plans

    assert p01.plan_number == "01"
    assert p01.plan_title == "100yr 2D Unsteady"
    assert p01.short_id == "100yr_2D"
    assert p01.geometry_number == "01"
    assert p01.flow_number == "01"
    assert p01.is_steady is False
    assert p01.configured_cores == 4
    assert p01.existing_status is ExistingResultStatus.MISSING
    assert p01.plan_file == (proj_dir / "DemoModel.p01").resolve()
    assert p01.hdf_file is None

    assert p02.plan_number == "02"
    assert p02.geometry_number == "01"
    assert p02.flow_number == "01"
    assert p02.is_steady is True
    assert p02.configured_cores is None
    assert p02.existing_status is ExistingResultStatus.MISSING

    # Source folder untouched (no backups, no logs, no mtime drift)
    after_files = {p.name: p.stat().st_mtime_ns for p in proj_dir.rglob("*")}
    assert after_files == before_files

    # Global ras singleton untouched
    assert getattr(global_ras, "prj_file", None) == prev_global_prj


def test_load_project_metric_units_and_multiple_prj_warning(tmp_path: Path) -> None:
    proj_dir = tmp_path / "MetricStudy"
    prj = _write_synthetic_project(proj_dir, stem="ModelA", metric=True)
    # Add a second valid HEC-RAS .prj and a non-RAS GIS .prj in the same folder
    (proj_dir / "ModelB.prj").write_text("Proj Title=Secondary Model\nSI Units\n", encoding="utf-8")
    (proj_dir / "Terrain.prj").write_text('PROJCS["WGS_84_UTM"]', encoding="utf-8")

    snap = load_project(prj)
    assert snap.is_metric is True
    assert snap.project_prj == prj.resolve()
    assert any("ModelB.prj" in w and "Multiple HEC-RAS .prj" in w for w in snap.warnings)
    # GIS .prj should not be confused with a HEC-RAS .prj
    assert not any("Terrain.prj" in w for w in snap.warnings)


def test_load_project_rejects_missing_or_gis_prj(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_project(tmp_path / "DoesNotExist.prj")

    gis_prj = tmp_path / "projection.prj"
    gis_prj.write_text('GEOGCS["GCS_WGS_1984"]', encoding="utf-8")
    with pytest.raises(ValueError, match="Proj Title"):
        load_project(gis_prj)

    not_prj = tmp_path / "notes.txt"
    not_prj.write_text("Proj Title=Fake", encoding="utf-8")
    with pytest.raises(ValueError, match=r"\.prj"):
        load_project(not_prj)


def test_load_project_hdf_qa_contract_complete_incomplete_and_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj_dir = tmp_path / "QaStudy"
    prj = _write_synthetic_project(proj_dir)

    # Set all input files to t=1000
    for f in proj_dir.rglob("*"):
        if f.is_file():
            _set_mtime(f, 1000.0)

    hdf_p01 = proj_dir / "DemoModel.p01.hdf"
    hdf_p02 = proj_dir / "DemoModel.p02.hdf"
    hdf_p01.write_bytes(b"FAKE_HDF_01")
    hdf_p02.write_bytes(b"FAKE_HDF_02")
    _set_mtime(hdf_p01, 2000.0)
    _set_mtime(hdf_p02, 2000.0)

    called_paths: list[Path] = []

    def _fake_inspect_hdf(
        path: Path,
        *,
        max_vol_error_pct_warn: float = 1.0,
        max_wsel_error_warn: float = 0.1,
    ) -> PlanQaMetrics:
        called_paths.append(path)
        if path.name.endswith(".p01.hdf"):
            return PlanQaMetrics(completion_verified=True, solver_seconds=123.4, output_hdf=path)
        return PlanQaMetrics(completion_verified=False, solver_seconds=None, output_hdf=path)

    _install_fake_hdf_qa(monkeypatch, _fake_inspect_hdf)

    snap = load_project(prj)
    assert set(called_paths) == {hdf_p01.resolve(), hdf_p02.resolve()}

    p01, p02 = snap.plans
    assert p01.existing_status is ExistingResultStatus.COMPLETE
    assert p01.prior_runtime_seconds == pytest.approx(123.4)
    assert p01.hdf_file == hdf_p01.resolve()

    assert p02.existing_status is ExistingResultStatus.INCOMPLETE
    assert p02.prior_runtime_seconds is None
    assert p02.hdf_file == hdf_p02.resolve()


def test_load_project_hdf_qa_exception_marks_incomplete_and_no_silent_import_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj_dir = tmp_path / "QaErrors"
    prj = _write_synthetic_project(proj_dir)

    for f in proj_dir.rglob("*"):
        if f.is_file():
            _set_mtime(f, 1000.0)

    hdf_p01 = proj_dir / "DemoModel.p01.hdf"
    hdf_p02 = proj_dir / "DemoModel.p02.hdf"
    hdf_p01.write_bytes(b"VALID_HDF")
    hdf_p02.write_bytes(b"CORRUPT_HDF")
    _set_mtime(hdf_p01, 2000.0)
    _set_mtime(hdf_p02, 2000.0)

    def _inspect_with_error(path: Path) -> PlanQaMetrics:
        if path.name.endswith(".p02.hdf"):
            raise OSError("Unable to open corrupt HDF5 file")
        return PlanQaMetrics(completion_verified=True, solver_seconds=42.0, output_hdf=path)

    _install_fake_hdf_qa(monkeypatch, _inspect_with_error)

    snap = load_project(prj)
    p01, p02 = snap.plans
    assert p01.existing_status is ExistingResultStatus.COMPLETE
    assert p01.prior_runtime_seconds == pytest.approx(42.0)
    assert p02.existing_status is ExistingResultStatus.INCOMPLETE
    assert p02.prior_runtime_seconds is None

    # Removing hdf_qa must surface ImportError rather than silently falling back.
    monkeypatch.setitem(sys.modules, "ras_parallel_runner.engine.hdf_qa", None)
    monkeypatch.delattr(engine_pkg, "hdf_qa", raising=False)
    with pytest.raises(ImportError):
        load_project(prj)


@pytest.mark.parametrize(
    "touched_rel_path",
    [
        "DemoModel.p01",
        "DemoModel.g01",
        "DemoModel.g01.hdf",
        "DemoModel.u01",
        "DemoModel.u01.hdf",
        "Boundary/inflow.dss",
        "Restart/init.rst",
        "DemoModel.rasmap",
        "Terrain/Terrain.hdf",
        "Terrain/Terrain.tile.tif",
        "Terrain/Terrain.tile.TFW",
        "Terrain/Terrain.vrt",
        "Tiles/north.tif",
        "Tiles/north.tif.aux.xml",
        "Boundary/rain.dss",
        "DemoModel.dss",
    ],
)
def test_load_project_stale_detection_covers_all_relevant_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    touched_rel_path: str,
) -> None:
    proj_dir = tmp_path / "StaleStudy"
    prj = _write_synthetic_project(
        proj_dir,
        restart_rel=r".\Restart\init.rst",
        create_restart=True,
    )
    (proj_dir / "DemoModel.g01.hdf").write_bytes(b"GEOM_HDF")
    (proj_dir / "DemoModel.u01.hdf").write_bytes(b"FLOW_HDF")
    (proj_dir / "DemoModel.dss").write_bytes(b"GATE SERIES")
    (proj_dir / "Boundary" / "rain.dss").write_bytes(b"RAIN")
    terrain = proj_dir / "Terrain"
    (terrain / "Terrain.tile.tif").write_bytes(b"elevation")
    (terrain / "Terrain.tile.TFW").write_bytes(b"world file")
    (terrain / "Terrain.vrt").write_text(
        '<VRTDataset><VRTRasterBand><ComplexSource>'
        '<SourceFilename relativeToVRT="1">../Tiles/north.tif</SourceFilename>'
        '</ComplexSource></VRTRasterBand></VRTDataset>'
    )
    (proj_dir / "Tiles").mkdir()
    (proj_dir / "Tiles" / "north.tif").write_bytes(b"northern tile")
    (proj_dir / "Tiles" / "north.tif.aux.xml").write_text("<PAMDataset/>")
    with (proj_dir / "DemoModel.u01").open("a", encoding="utf-8") as flow:
        flow.write(
            "BEGIN DESCRIPTION:\nDSS File=old-study.dss\nEND DESCRIPTION:\n"
            "Boundary Location=River,Reach,800\n"
            "Use DSS=False\nDSS File=unused.dss\n"
            "Gate Use DSS=True\nGate DSS File=\n"
            "Precipitation Mode=Enable\n"
            "Met BC=Precipitation|Mode=Gridded\n"
            "Met BC=Precipitation|Gridded Source=DSS\n"
            "Met BC=Precipitation|Gridded DSS Filename=.\\Boundary\\rain.dss\n"
            "Met BC=Precipitation|Gridded GDAL Filename=unused.nc\n"
        )

    # All inputs at t=1000
    for f in proj_dir.rglob("*"):
        if f.is_file():
            _set_mtime(f, 1000.0)

    # Plan HDF at t=2000 (initially fresh)
    hdf_p01 = proj_dir / "DemoModel.p01.hdf"
    hdf_p01.write_bytes(b"PLAN_HDF")
    _set_mtime(hdf_p01, 2000.0)

    _install_fake_hdf_qa(
        monkeypatch,
        lambda p: PlanQaMetrics(completion_verified=True, solver_seconds=30.0, output_hdf=p),
    )

    # First verify COMPLETE before touching any input
    snap_fresh = load_project(prj)
    assert snap_fresh.plans[0].existing_status is ExistingResultStatus.COMPLETE

    # Touch one specific input to t=3000 -> must become STALE
    touched = proj_dir / Path(touched_rel_path)
    assert touched.is_file()
    _set_mtime(touched, 3000.0)

    snap_stale = load_project(prj)
    assert snap_stale.plans[0].existing_status is ExistingResultStatus.STALE
    assert touched.name in snap_stale.plans[0].stale_reason


def test_newer_mapper_does_not_mask_changed_inputs(tmp_path: Path) -> None:
    prj = _write_synthetic_project(tmp_path / "Mapper")
    hdf = prj.with_suffix(".p01.hdf")
    with h5py.File(hdf, "w") as handle:
        handle.create_dataset("Results/Summary/Compute Messages (text)", data=b"Complete Process\n")
        area = handle.create_group("Geometry/2D Flow Areas/Basin")
        area.attrs["Terrain Filename"] = rb".\Terrain\Terrain.hdf"

    newer = hdf.stat().st_mtime + 10
    mapper = prj.with_suffix(".rasmap")
    _set_mtime(mapper, newer)
    plan = load_project(prj).plans[0]
    assert plan.existing_status is ExistingResultStatus.COMPLETE
    assert not plan.stale_reason

    original = mapper.read_bytes()
    mapper.write_text("<RASMapper><Terrains/></RASMapper>")
    _set_mtime(mapper, newer)
    assert load_project(prj).plans[0].existing_status is ExistingResultStatus.STALE

    mapper.write_bytes(original)
    _set_mtime(mapper, newer)
    _set_mtime(prj.parent / "Terrain" / "Terrain.hdf", newer)
    plan = load_project(prj).plans[0]
    assert plan.existing_status is ExistingResultStatus.STALE
    assert plan.stale_reason == "Terrain.hdf is newer than DemoModel.p01.hdf"


def test_newer_mapper_without_saved_terrain_requires_empty_registrations(tmp_path: Path) -> None:
    prj = _write_synthetic_project(tmp_path / "EmptyTerrain")
    hdf = prj.with_suffix(".p01.hdf")
    with h5py.File(hdf, "w") as handle:
        handle.create_group("Geometry")
        handle.create_dataset("Results/Summary/Compute Messages (text)", data=b"Complete Process\n")
    mapper = prj.with_suffix(".rasmap")
    _set_mtime(mapper, hdf.stat().st_mtime + 10)
    assert load_project(prj).plans[0].existing_status is ExistingResultStatus.STALE

    mapper.write_text("<RASMapper><Terrains/><Results/></RASMapper>")
    _set_mtime(mapper, hdf.stat().st_mtime + 10)
    assert load_project(prj).plans[0].existing_status is ExistingResultStatus.COMPLETE


def test_modified_terrain_scanned_once_per_audit_even_on_failure(tmp_path, monkeypatch):
    prj = _write_synthetic_project(tmp_path / "model", create_terrain=False)
    terrain = prj.parent / "Terrain"
    modified = write_modified_terrain(terrain)
    base = terrain / "Base.hdf"
    mapper = prj.with_suffix(".rasmap")
    edits = (
        '<Layer Name="Edit" Filename="./Terrain/Modified.hdf">'
        r'<Layer Name="Points" Filename=".\Terrain\Modified.hdf"/></Layer>'
    ) * 6
    mapper.write_text(
        '<RASMapper><Terrains><Layer Name="Adjusted" Filename="Terrain/Modified.hdf">'
        f'<Layer Name="Modifications" Filename="Terrain/Modified.hdf">{edits}</Layer>'
        '</Layer></Terrains></RASMapper>'
    )
    scan = Mock(wraps=project_loader.terrain_dependencies)
    monkeypatch.setattr(project_loader, "terrain_dependencies", scan)

    inputs, registration = project_loader._current_terrain_inventory(prj)
    scan.assert_called_once_with(modified, prj.parent)
    assert registration.layers == (("Adjusted", modified),)
    assert inputs == {mapper, modified, base, terrain / "elevation.tif"}

    scan.reset_mock()
    with h5py.File(base, "r+") as hdf:
        hdf.move("Terrain", "Old")
    with pytest.raises(ValueError) as error:
        project_loader.current_terrain_inputs(prj)
    scan.assert_called_once_with(modified, prj.parent)
    message = str(error.value)
    assert message.count("Cannot verify terrain inputs") == 1
    assert "Modified.hdf" in message and "Base.hdf" in message
    assert "hard-linked /Terrain group" in message

    with h5py.File(base, "r+") as hdf:
        hdf.move("Old", "Terrain")
    assert project_loader.current_terrain_inputs(prj) == inputs

    base.write_bytes(base.read_bytes()[:64])
    with pytest.raises(ValueError, match="Modified.hdf.*Base.hdf"):
        project_loader.current_terrain_inputs(prj)


def test_terrain_scan_dedup_preserves_layer_names_and_other_errors(tmp_path):
    prj = _write_synthetic_project(tmp_path / "model")
    mapper = prj.with_suffix(".rasmap")
    mapper.write_text(
        '<RASMapper><Terrains><Layer Name="First" Filename="Terrain/Terrain.hdf"/>'
        '<Layer Name="Second" Filename="./Terrain/Terrain.hdf"/>'
        '<Layer Name="Other" Filename="Terrain/Missing.hdf">'
        '<Layer Filename="./Terrain/Missing.hdf"/></Layer></Terrains>'
        '<MapLayers><Layer Filename="Missing.tif"/></MapLayers></RASMapper>'
    )
    audit = project_loader._AuditCollector(prj.parent)
    project_loader._audit_rasmap(mapper, audit)
    terrain = prj.parent / "Terrain" / "Terrain.hdf"
    assert audit.mapper.layers == (("First", terrain), ("Second", terrain))
    assert len(audit.warnings) == 2
    assert "Missing.hdf" in audit.warnings[0]
    assert "Missing.tif" in audit.warnings[1]


@pytest.mark.parametrize("source", ["missing.tif", "Terrain.vrt", "../../escape.tif"])
def test_unverifiable_terrain_never_marked_current(tmp_path, monkeypatch, source):
    prj = _write_synthetic_project(tmp_path / "model")
    (tmp_path / "escape.tif").write_bytes(b"outside model")
    (prj.parent / "Terrain" / "Terrain.vrt").write_text(
        f'<VRTDataset><SourceFilename relativeToVRT="1">{source}</SourceFilename></VRTDataset>'
    )
    prj.with_suffix(".p01.hdf").write_bytes(b"result")
    _install_fake_hdf_qa(monkeypatch, lambda p: PlanQaMetrics(completion_verified=True))
    snap = load_project(prj)
    assert snap.plans[0].existing_status is ExistingResultStatus.STALE
    assert any("Cannot verify terrain inputs" in warning for warning in snap.warnings)
    if source == "missing.tif":
        assert any("missing.tif" in file for file in snap.missing_files)


def test_load_project_missing_files_external_paths_cloud_sync_and_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Place project inside a simulated OneDrive folder
    proj_dir = tmp_path / "OneDrive - TestCorp" / "FloodModel"
    shared_terrain = tmp_path / "SharedTerrain" / "Regional.hdf"
    shared_terrain.parent.mkdir(parents=True, exist_ok=True)
    shared_terrain.write_bytes(b"TERRAIN")

    prj = _write_synthetic_project(
        proj_dir,
        terrain_rel=r"..\..\SharedTerrain\Regional.hdf",
        create_terrain=False,
        dss_rel=r"Z:\ExternalShare\missing_inflow.dss",
        create_dss=False,
    )
    # Remove p02's flow file f01 to test missing-file detection
    (proj_dir / "DemoModel.f01").unlink()

    for f in proj_dir.rglob("*"):
        if f.is_file():
            _set_mtime(f, 1000.0)

    # Add a newer verified HDF for p01 and simulate write-lock
    hdf_p01 = proj_dir / "DemoModel.p01.hdf"
    hdf_p01.write_bytes(b"FAKE_HDF_LOCKED")
    _set_mtime(hdf_p01, 2000.0)

    _install_fake_hdf_qa(
        monkeypatch,
        lambda p: PlanQaMetrics(completion_verified=True, solver_seconds=50.0, output_hdf=p),
    )
    monkeypatch.setattr(project_loader, "_is_file_write_locked", lambda p: p == hdf_p01.resolve())

    snap = load_project(prj)

    assert snap.is_cloud_synced is True
    assert any("cloud-synced" in w.lower() for w in snap.warnings)

    # External relative terrain and external absolute DSS both captured
    assert r"..\..\SharedTerrain\Regional.hdf" in snap.external_paths
    assert r"Z:\ExternalShare\missing_inflow.dss" in snap.external_paths

    # Missing f01 and missing external DSS both captured
    assert any("DemoModel.f01" in m for m in snap.missing_files)
    assert any("missing_inflow.dss" in m for m in snap.missing_files)

    # Verified HDF with a missing active DSS boundary must NOT be marked COMPLETE
    assert snap.plans[0].existing_status is ExistingResultStatus.STALE

    # Write-locked HDF captured and warned
    assert snap.locked_hdf_files == [hdf_p01.resolve()]
    assert any("write-locked" in w.lower() for w in snap.warnings)


def test_extract_dss_and_restart_refs_ignores_empty_lines_and_dormant_flags(
    tmp_path: Path,
) -> None:
    u_file = tmp_path / "Sample.u01"
    u_file.write_text(
        "\n".join(
            [
                "Flow Title=Boundary Test",
                "Use Restart= 0 ",
                "Restart Filename=Muncie.p05.02JAN1900 1200.rst",
                "Initial Flow Loc=White,Muncie,15696.24,1000",
                "Boundary Location=White,Muncie,15696.24",
                "DSS File=",
                "DSS Path=",
                "Use DSS=False",
                "Boundary Location=White,Muncie,12000",
                "DSS File=.\\Boundary\\dormant.dss",
                "Use DSS=False",
                "Boundary Location=White,Muncie,9000",
                "DSS File=.\\Boundary\\active.dss",
                "Use DSS=True",
                "Met BC=Precipitation|Mode=Gridded",
                "DSS File=.\\Boundary\\precip.dss",
                "",
            ]
        ),
        encoding="utf-8",
    )

    refs = project_loader._extract_dss_and_restart_refs(u_file, is_plan_file=False)
    assert refs.active_dss == [r".\Boundary\active.dss", r".\Boundary\precip.dss"]
    assert refs.dormant_dss == [r".\Boundary\dormant.dss"]
    assert refs.active_restart == []
    assert refs.dormant_restart == ["Muncie.p05.02JAN1900 1200.rst"]

    # Empty Restart Filename= must never bleed into the next line.
    u_empty_rst = tmp_path / "EmptyRst.u01"
    u_empty_rst.write_text(
        "Use Restart= -1 \nRestart Filename=\nInitial Flow Loc=River,Reach,100\n",
        encoding="utf-8",
    )
    refs_empty = project_loader._extract_dss_and_restart_refs(u_empty_rst, is_plan_file=False)
    assert refs_empty.active_restart == []
    assert refs_empty.dormant_restart == []

    # Active Use Restart=-1 captures the restart filename as active.
    u_active_rst = tmp_path / "ActiveRst.u01"
    u_active_rst.write_text(
        "Use Restart= -1 \nRestart Filename=.\\Restart\\hotstart.rst\n",
        encoding="utf-8",
    )
    refs_active = project_loader._extract_dss_and_restart_refs(u_active_rst, is_plan_file=False)
    assert refs_active.active_restart == [r".\Restart\hotstart.rst"]
    assert refs_active.dormant_restart == []


def test_load_project_dormant_restart_and_dss_do_not_invalidate_complete_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj_dir = tmp_path / "DormantRefs"
    prj = _write_synthetic_project(proj_dir, create_dss=False)
    (proj_dir / "DemoModel.u01").write_text(
        "\n".join(
            [
                "Flow Title=Dormant Refs Only",
                "Program Version=6.60",
                "Use Restart= 0 ",
                "Restart Filename=DemoModel.p99.missing.rst",
                "Boundary Location=River,Reach,1000",
                "Flow Hydrograph= 2",
                "     100     200",
                "DSS File=",
                "DSS Path=",
                "Use DSS=False",
                "Boundary Location=River,Reach,500",
                "DSS File=.\\Boundary\\disabled.dss",
                "Use DSS=False",
                "",
            ]
        ),
        encoding="utf-8",
    )

    for f in proj_dir.rglob("*"):
        if f.is_file():
            _set_mtime(f, 1000.0)

    hdf_p01 = proj_dir / "DemoModel.p01.hdf"
    hdf_p01.write_bytes(b"FRESH_HDF")
    _set_mtime(hdf_p01, 2000.0)

    _install_fake_hdf_qa(
        monkeypatch,
        lambda p: PlanQaMetrics(completion_verified=True, solver_seconds=18.0, output_hdf=p),
    )

    snap = load_project(prj)
    assert snap.missing_files == []
    assert snap.plans[0].existing_status is ExistingResultStatus.COMPLETE


@pytest.mark.parametrize(
    ("flags", "prior_filename", "restart_filename", "active_prior", "active_restart", "unset"),
    [
        ("Use Restart=0\n", "Study.p02", "old.rst", "Study.p02", [], []),
        ("Use Restart=-1\n", "Study.p02", "active.rst", "", ["active.rst"], []),
        ("Use Restart=1\nUse Prior WS=-1\n", "Study.p02", "", "", [], ["Restart Filename"]),
        ("Use Prior WS=-1\n", "prior.ws", "old.rst", "prior.ws", [], []),
        ("Use Prior WS=-1\n", "None", "", "", [], ["Prior WS Filename"]),
        ("Use Prior WS=0\n", "Study.p02", "", "", [], []),
        ("Use Restart=0\n", "", "old.rst", "", [], []),
        ("", "", "legacy.rst", "", ["legacy.rst"], []),
    ],
)
def test_initial_condition_references_follow_mode_precedence(
    tmp_path: Path,
    flags: str,
    prior_filename: str,
    restart_filename: str,
    active_prior: str,
    active_restart: list[str],
    unset: list[str],
) -> None:
    flow = tmp_path / "Study.u01"
    flow.write_text(
        f"{flags}Restart Filename={restart_filename}\n"
        f"Prior WS Filename={prior_filename}\n"
        "Prior WS Profile=PF 1\n"
        "Initial Flow Loc=River,Reach,1000,200\n",
        encoding="utf-8",
    )

    refs = project_loader._extract_dss_and_restart_refs(flow)
    assert refs.prior_ws == active_prior
    assert refs.active_restart == active_restart
    assert refs.dormant_restart == (
        [restart_filename] if restart_filename and not active_restart else []
    )
    assert refs.unset_inputs == unset


def test_prior_water_surface_plan_and_existing_results_are_freshness_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prj = _write_synthetic_project(tmp_path / "study", stem="Study", include_rasmap=False)
    flow = prj.with_suffix(".u01")
    flow.write_text(
        "Flow Title=Prior water surface\nProgram Version=6.60\n"
        "Use Restart= 0\nRestart Filename=dormant.rst\n"
        "Prior WS Filename=Study.p02\nPrior WS Profile=PF 1\n"
        "Initial Flow Loc=River,Reach,1000,200\n",
        encoding="utf-8",
    )
    assert RasUnsteady.get_initial_flow_method(flow)["method"] == "prior_ws"

    prior_plan = prj.with_suffix(".p02")
    prior_hdf = prj.with_suffix(".p02.hdf")
    prior_binary = prj.with_suffix(".o02")
    prior_hdf.write_bytes(b"PRIOR_HDF")
    prior_binary.write_bytes(b"PRIOR_BINARY")
    for path in prj.parent.rglob("*"):
        if path.is_file():
            _set_mtime(path, 1000)
    hdf = prj.with_suffix(".p01.hdf")
    hdf.write_bytes(b"VERIFIED_HDF")
    _set_mtime(hdf, 2000)
    _install_fake_hdf_qa(monkeypatch, lambda p: PlanQaMetrics(completion_verified=True))

    snap = load_project(prj)
    plan = snap.plans[0]
    dependencies = {prior_plan, prior_hdf, prior_binary}
    assert dependencies.issubset(plan.input_files)
    assert hdf not in plan.input_files
    assert snap.missing_files == []
    assert plan.existing_status is ExistingResultStatus.COMPLETE

    for path in dependencies:
        _set_mtime(path, 3000)
        reason = f"{path.name} is newer than {hdf.name}"
        assert stale_input_reason(hdf, plan.input_files, plan.input_dirs) == reason
        reloaded = load_project(prj).plans[0]
        assert reloaded.existing_status is ExistingResultStatus.STALE
        assert reloaded.stale_reason == reason
        _set_mtime(path, 1000)

    prior_hdf.unlink()
    assert stale_input_reason(hdf, plan.input_files, plan.input_dirs) == (
        "missing file or folder: Study.p02.hdf"
    )

    prior_plan.unlink()
    missing = load_project(prj)
    assert "Study.u01: Study.p02" in missing.missing_files
    assert missing.plans[0].existing_status is ExistingResultStatus.STALE


@pytest.mark.parametrize(
    "missing_kind",
    [
        "geometry", "flow", "dss", "restart", "sediment", "terrain", "directory", "rain",
        "raster_folder", "gate", "unset_restart", "prior_result", "unset_prior_ws",
    ],
)
def test_load_project_missing_required_inputs_prevent_complete_smart_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_kind: str,
) -> None:
    proj_dir = tmp_path / f"Missing_{missing_kind}"
    prj = _write_synthetic_project(
        proj_dir,
        restart_rel=r".\Restart\init.rst" if missing_kind == "restart" else None,
        create_restart=False,
        create_dss=(missing_kind != "dss"),
        create_terrain=(missing_kind != "terrain"),
    )

    if missing_kind == "geometry":
        (proj_dir / "DemoModel.g01").unlink()
    elif missing_kind == "flow":
        (proj_dir / "DemoModel.u01").unlink()
    elif missing_kind == "directory":
        boundary = proj_dir / "Boundary" / "inflow.dss"
        boundary.unlink()
        boundary.mkdir()
    elif missing_kind in {
        "rain", "raster_folder", "gate", "unset_restart", "prior_result", "unset_prior_ws",
    }:
        extra = {
            "rain": "Met BC=Precipitation|Gridded GDAL Filename=.\\missing.nc\n",
            "raster_folder": "Met BC=Precipitation|Gridded GDAL Folder=.\\missing\n",
            "gate": "Gate Use DSS=True\nGate DSS File=missing.dss\n",
            "unset_restart": "Use Restart=-1\nRestart Filename=\n",
            "prior_result": "Use Restart=0\nPrior WS Filename=DemoModel.p02.hdf\n",
            "unset_prior_ws": "Use Prior WS=-1\nPrior WS Filename=\n",
        }
        with (proj_dir / "DemoModel.u01").open("a", encoding="utf-8") as flow:
            if missing_kind in {"rain", "raster_folder"}:
                flow.write(
                    "Precipitation Mode=Enable\n"
                    "Met BC=Precipitation|Mode=Gridded\n"
                    "Met BC=Precipitation|Gridded Source=GDAL Raster File(s)\n"
                )
            flow.write(extra[missing_kind])
    elif missing_kind == "sediment":
        prj.write_text(prj.read_text(encoding="utf-8") + "Sediment File=s01\n", encoding="utf-8")
        p01_path = proj_dir / "DemoModel.p01"
        p01_path.write_text(
            p01_path.read_text(encoding="utf-8") + "Sediment File=s01\n",
            encoding="utf-8",
        )

    for f in proj_dir.rglob("*"):
        if f.is_file():
            _set_mtime(f, 1000.0)

    hdf_p01 = proj_dir / "DemoModel.p01.hdf"
    hdf_p01.write_bytes(b"VERIFIED_HDF")
    _set_mtime(hdf_p01, 2000.0)

    _install_fake_hdf_qa(
        monkeypatch,
        lambda p: PlanQaMetrics(completion_verified=True, solver_seconds=25.0, output_hdf=p),
    )

    snap = load_project(prj)
    p01 = next(p for p in snap.plans if p.plan_number == "01")
    assert snap.missing_files, f"Expected missing_files entry for {missing_kind}"
    assert p01.existing_status is ExistingResultStatus.STALE


def test_load_project_preserves_declared_flow_family_without_cross_family_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj_dir = tmp_path / "FlowFamily"
    prj = _write_synthetic_project(proj_dir)

    # Delete unsteady u01 while steady f01 (same number 01) still exists on disk.
    (proj_dir / "DemoModel.u01").unlink()
    assert (proj_dir / "DemoModel.f01").is_file()

    for f in proj_dir.rglob("*"):
        if f.is_file():
            _set_mtime(f, 1000.0)

    hdf_p01 = proj_dir / "DemoModel.p01.hdf"
    hdf_p02 = proj_dir / "DemoModel.p02.hdf"
    hdf_p01.write_bytes(b"HDF_P01")
    hdf_p02.write_bytes(b"HDF_P02")
    _set_mtime(hdf_p01, 2000.0)
    _set_mtime(hdf_p02, 2000.0)

    _install_fake_hdf_qa(
        monkeypatch,
        lambda p: PlanQaMetrics(completion_verified=True, solver_seconds=12.0, output_hdf=p),
    )

    snap = load_project(prj)
    by_num = {p.plan_number: p for p in snap.plans}

    # p01 must report missing DemoModel.u01 (no fallback to DemoModel.f01) and stay non-COMPLETE.
    assert any("DemoModel.u01" in m for m in snap.missing_files)
    assert by_num["01"].existing_status is ExistingResultStatus.STALE
    # p02 declares f01 (present), so p02 remains COMPLETE.
    assert by_num["02"].existing_status is ExistingResultStatus.COMPLETE

    # Direct check: quasi-unsteady q01 never falls back to existing u01/f01.
    q_path = project_loader._resolve_flow_file_path(
        proj_dir, "DemoModel", "01", "q", is_steady=False, flow_type="Quasi-Unsteady"
    )
    assert q_path == proj_dir / "DemoModel.q01"


def test_load_project_missing_plan_and_geometry_files(tmp_path: Path) -> None:
    proj_dir = tmp_path / "MissingParts"
    prj = _write_synthetic_project(proj_dir)

    # Append a missing plan p03 to .prj and remove g01 on disk
    prj.write_text(prj.read_text(encoding="utf-8") + "Plan File=p03\n", encoding="utf-8")
    (proj_dir / "DemoModel.g01").unlink()

    snap = load_project(prj)
    by_num = {p.plan_number: p for p in snap.plans}
    assert "03" in by_num
    assert by_num["03"].plan_file is None
    assert any("DemoModel.p03" in m for m in snap.missing_files)
    assert any("DemoModel.g01" in m for m in snap.missing_files)


def test_is_file_write_locked_detects_real_windows_exclusive_lock(tmp_path: Path) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows-only sharing-lock probe test")

    import ctypes
    from ctypes import wintypes

    target = tmp_path / "locked.p01.hdf"
    target.write_bytes(b"HDF_DATA")
    assert project_loader._is_file_write_locked(target) is False

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    # Open with GENERIC_READ | GENERIC_WRITE and FILE_SHARE_READ only (no write sharing).
    handle = create_file(str(target), 0xC0000000, 0x00000001, None, 3, 0x80, None)
    invalid_handle = ctypes.c_void_p(-1).value
    assert handle != invalid_handle
    try:
        assert project_loader._is_file_write_locked(target) is True
    finally:
        close_handle(handle)

    assert project_loader._is_file_write_locked(target) is False


def test_load_project_populates_audited_input_files_and_preserves_flow_declaration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert PlanDescriptor(plan_number="99").input_files == ()

    proj_dir = tmp_path / "AuditedInputs"
    prj = _write_synthetic_project(
        proj_dir,
        restart_rel=r".\Restart\init.rst",
        create_restart=True,
    )
    # Add quasi-unsteady flow q01 and plan p03 declaring Flow File=q01
    (proj_dir / "DemoModel.q01").write_text(
        "Flow Title=Quasi Unsteady\nProgram Version=6.60\n",
        encoding="utf-8",
    )
    (proj_dir / "DemoModel.p03").write_text(
        "\n".join(
            [
                "Plan Title=Quasi Unsteady Plan",
                "Program Version=6.60",
                "Short Identifier=Quasi_03",
                "Geom File=g01",
                "Flow File=q01",
                "",
            ]
        ),
        encoding="utf-8",
    )
    prj.write_text(
        prj.read_text(encoding="utf-8") + "QuasiUnsteady File=q01\nPlan File=p03\n",
        encoding="utf-8",
    )

    for f in proj_dir.rglob("*"):
        if f.is_file():
            _set_mtime(f, 1000.0)
    for num in ("01", "02", "03"):
        hdf = proj_dir / f"DemoModel.p{num}.hdf"
        hdf.write_bytes(b"HDF")
        _set_mtime(hdf, 2000.0)

    _install_fake_hdf_qa(
        monkeypatch,
        lambda p: PlanQaMetrics(completion_verified=True, solver_seconds=10.0, output_hdf=p),
    )

    snap = load_project(prj)
    by_num = {p.plan_number: p for p in snap.plans}

    p01_inputs = by_num["01"].input_files
    assert isinstance(p01_inputs, tuple)
    assert len(p01_inputs) == len(set(p01_inputs))
    assert {
        (proj_dir / "DemoModel.p01").resolve(),
        (proj_dir / "DemoModel.g01").resolve(),
        (proj_dir / "DemoModel.u01").resolve(),
        (proj_dir / "Terrain" / "Terrain.hdf").resolve(),
        (proj_dir / "Boundary" / "inflow.dss").resolve(),
        (proj_dir / "Restart" / "init.rst").resolve(),
    }.issubset({p.resolve() for p in p01_inputs})

    p02_names = {p.name for p in by_num["02"].input_files}
    assert {"DemoModel.p02", "DemoModel.g01", "DemoModel.f01", "Terrain.hdf"}.issubset(p02_names)
    assert "DemoModel.u01" not in p02_names

    p03_names = {p.name for p in by_num["03"].input_files}
    assert {"DemoModel.p03", "DemoModel.g01", "DemoModel.q01", "Terrain.hdf"}.issubset(p03_names)
    assert "DemoModel.u01" not in p03_names
    assert by_num["03"].existing_status is ExistingResultStatus.COMPLETE


@pytest.mark.parametrize("init_fails", [False, True])
def test_load_project_cleanup_oserror_preserves_outcome_and_warns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    init_fails: bool,
) -> None:
    prj = _write_synthetic_project(tmp_path / "CleanupStudy")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def _failing_safe_rmtree(root: Path, **kwargs: object) -> None:
        raise PermissionError(13, "Sharing violation", str(root / prj.name))

    monkeypatch.setattr(project_loader, "safe_rmtree", _failing_safe_rmtree)
    if init_fails:
        monkeypatch.setattr(
            project_loader,
            "init_ras_project",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("original loader failure")),
        )

    with caplog.at_level(logging.WARNING, logger=project_loader.logger.name):
        if init_fails:
            with pytest.raises(RuntimeError, match="original loader failure"):
                load_project(prj)
        else:
            snap = load_project(prj)

    (stage_dir,) = tmp_path.glob("ras_pr_load_*")
    assert any(str(stage_dir) in rec.getMessage() for rec in caplog.records)
    if not init_fails:
        assert len(snap.plans) == 2
        assert any(str(stage_dir) in w for w in snap.warnings)


@pytest.mark.parametrize(
    "locked_names",
    [
        ("DemoModel.prj",),
        ("DemoModel.p01",),
        ("DemoModel.prj", "DemoModel.p01", "DemoModel.g01", "DemoModel.u01"),
    ],
)
def test_load_project_checks_staged_files_with_shared_retry_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    locked_names: tuple[str, ...],
) -> None:
    prj = _write_synthetic_project(tmp_path / "LockedStage")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    sleeps: list[float] = []
    monkeypatch.setattr(project_loader.time, "sleep", sleeps.append)

    load_project(prj)
    assert sleeps == []

    real_open = Path.open
    remaining = {name: 2 for name in locked_names}

    def _locking_open(self: Path, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        if self.parent.name.startswith("ras_pr_load_") and remaining.get(self.name, 0) > 0:
            remaining[self.name] -= 1
            raise PermissionError(13, "Deny-read lock")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _locking_open)
    snap = load_project(prj)
    p01 = next(p for p in snap.plans if p.plan_number == "01")
    assert (p01.plan_title, p01.geometry_number, p01.flow_number) == (
        "100yr 2D Unsteady",
        "01",
        "01",
    )
    assert len(sleeps) == 2

    sleeps.clear()
    remaining = {name: 19 for name in locked_names}

    def _unexpected_init(*args: object, **kwargs: object) -> None:
        pytest.fail("init_ras_project called with locked staged files")

    monkeypatch.setattr(
        project_loader,
        "init_ras_project",
        _unexpected_init,
    )
    with pytest.raises(PermissionError, match="Deny-read lock") as exc_info:
        load_project(prj)
    locked_path = Path(exc_info.value.filename)
    assert locked_path.name in locked_names
    assert locked_path.parent.parent == tmp_path
    assert sleeps == pytest.approx([0.05 * attempt for attempt in range(1, 19)])
