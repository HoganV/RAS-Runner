from __future__ import annotations

import os
import shutil
import types
import xml.etree.ElementTree as ET
from pathlib import Path, PureWindowsPath
from typing import Any

import h5py
import pytest

from ras_parallel_runner.engine.external_inputs import ExternalInputs, terrain_dependencies

from ..synthetic import write_modified_terrain
from .fs_helpers import create_directory_link


def _write(path: Path, content: bytes = b"input") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _resolve_staged(model: Path, value: str) -> Path:
    return model.parent.joinpath(*PureWindowsPath(value).parts).resolve()


def _mapper(section: str, value: str) -> bytes:
    return f'<RASMapper><{section}><Layer Filename="{value}"/></{section}></RASMapper>'.encode()


def test_empty_catalog_does_not_create_or_require_any_paths(tmp_path: Path) -> None:
    inputs = ExternalInputs(tmp_path / "missing-model")
    inputs.seed(tmp_path / "missing-destination")
    assert not list(tmp_path.iterdir())
    assert inputs.relative_path(tmp_path / "file.dss") is None
    assert inputs.total_bytes == 0
    assert not inputs.warnings


def test_seed_nested_dss_preserves_bytes_and_handles_duplicate_names(tmp_path: Path) -> None:
    root = tmp_path / "Model"
    # On Windows, either spelling would collide with the reserved name.
    _write(root / "_EXTERNAL_INPUTS" / "existing.txt")
    first = _write(tmp_path / "Boundary" / "flow.dss", b"first package")
    second = _write(tmp_path / "Rain" / "flow.dss", b"rain package")
    value_one = r"..\..\Boundary\flow.dss"
    value_two = r"..\..\Rain\flow.dss"
    data = (
        b"\xef\xbb\xbfFlow Title=Stal\xe9\r\n"
        b"BEGIN DESCRIPTION:\r\n"
        + f"DSS File={value_one}\r\n".encode()
        + b"END DESCRIPTION:\r\n"
        + f'  DSS File =  "{value_one}"  \r\n'.encode()
        + f"Met BC=Precipitation | Gridded DSS Filename= {value_two}\n".encode()
        + b"Observed DSS File=.\\local.dss"
    )
    model = _write(root / "Nested" / "Demo.u01", data)
    inputs = ExternalInputs(root)
    assert inputs.accept(model, "DSS File", f'"{value_one}"')
    assert inputs.accept(model, "precipitation|gridded dss filename", value_two)
    assert inputs.accept(model, "DSS File", value_one)
    first_relative = inputs.relative_path(first)
    second_relative = inputs.relative_path(second)
    assert first_relative is not None and second_relative is not None
    assert first_relative != second_relative
    assert first_relative.name == second_relative.name == "flow.dss"
    assert first_relative.parts[0].casefold() != "_external_inputs"

    dest = tmp_path / "Copy"
    shutil.copytree(root, dest)
    inputs.seed(dest)
    copied = dest / "Nested" / "Demo.u01"
    lines = copied.read_bytes().splitlines(keepends=True)
    assert lines[:4] == data.splitlines(keepends=True)[:4]
    assert lines[-1] == b"Observed DSS File=.\\local.dss"
    assert lines[4].endswith(b'"  \r\n')
    assert lines[5].endswith(b"\n")
    assert _resolve_staged(copied, lines[4].decode().strip().split('"')[1]) == dest / first_relative
    rain_ref = lines[5].decode().split("=")[2].strip()
    assert _resolve_staged(copied, rain_ref) == dest / second_relative
    assert (dest / first_relative).read_bytes() == first.read_bytes()
    assert (dest / second_relative).read_bytes() == second.read_bytes()
    assert model.read_bytes() == data
    assert inputs.total_bytes == first.stat().st_size + second.stat().st_size
    assert len(inputs.warnings) == 2


def test_seed_terrain_and_shapefile_preserves_xml_and_copies_companions(tmp_path: Path) -> None:
    terrain_dir = tmp_path / "Terrain & Maps"
    terrain = _write(terrain_dir / "DEM.hdf")
    tile = _write(terrain_dir / "DEM.tile.tif")
    world_file = _write(terrain_dir / "DEM.tile.tfw")
    shape = _write(terrain_dir / "Sites.shp")
    companions = [_write(shape.with_suffix(ext)) for ext in (".shx", ".dbf", ".prj", ".cpg")]
    _write(terrain_dir / "unrelated.tif")
    root = tmp_path / "Model"
    data = (
        b'<?xml version="1.0" encoding="utf-8"?>\r\n'
        b'<RASMapper><!-- <Layer Filename="..\\ignored.shp"/> -->\r\n'
        b"  <Terrains><Layer Filename='..\\Terrain &amp; Maps\\DEM.hdf'/></Terrains>\r\n"
        b'  <MapLayers><Layer Filename="..\\Terrain &amp; Maps\\Sites.shp"/></MapLayers>\r\n'
        b'  <Results><Layer Filename=".\\Plan.p01.hdf"/></Results>\r\n'
        b"</RASMapper>\r\n"
    )
    model = _write(root / "Sample.rasmap", data)
    inputs = ExternalInputs(root)
    assert inputs.accept(model, "Filename", r"..\Terrain & Maps\DEM.hdf")
    assert inputs.accept(model, "Filename", r"..\Terrain & Maps\Sites.shp")
    dest = tmp_path / "Copy"
    shutil.copytree(root, dest)
    inputs.seed(dest)

    copied = dest / model.name
    result = copied.read_bytes()
    assert result.count(b"\r\n") == data.count(b"\r\n")
    assert result.splitlines()[:2] == data.splitlines()[:2]
    assert result.splitlines()[-2:] == data.splitlines()[-2:]
    assert b"Filename='" in result
    tree = ET.fromstring(result)
    for original, selector in [(terrain, "./Terrains/Layer"), (shape, "./MapLayers/Layer")]:
        layer = tree.find(selector)
        assert layer is not None
        relative = inputs.relative_path(original)
        assert relative is not None
        assert _resolve_staged(copied, layer.attrib["Filename"]) == dest / relative
    imported = {p.name for p in (dest / inputs.folder_name).rglob("*") if p.is_file()}
    assert imported == {p.name for p in [terrain, tile, world_file, shape, *companions]}
    assert model.read_bytes() == data


@pytest.mark.parametrize(
    ("filename", "key", "value"),
    [
        ("Demo.u01", "DSS File", r"C:\Outside\flow.dss"),
        ("Demo.u01", "DSS File", r"C:flow.dss"),
        ("Demo.u01", "DSS File", r"\\server\share\flow.dss"),
        ("Demo.u01", "DSS File", "/Outside/flow.dss"),
        ("Demo.u01", "DSS File", "https://example.com/flow.dss"),
        ("Demo.u01", "DSS File", "file:../Outside/flow.dss"),
        ("Demo.u01", "DSS File", "../Outside/flow:dss.dss"),
        ("Demo.u01", "DSS File", "../Outside/flow.dss."),
        ("Demo.u01", "DSS File", "../Outside/flow.dss/"),
        ("Demo.u01", "DSS File", "../Model/flow.dss"),
        ("Demo.u01", "DSS File", "../Model/../Outside/flow.dss"),
        ("Demo.u01", "DSS File", "../Outside/missing.dss"),
        ("Demo.u01", "DSS File", "../Outside/folder.dss"),
        ("Demo.u01", "DSS Export Filename", "../Outside/flow.dss"),
        ("Demo.u01", "Observed DSS File", "../Outside/flow.dss"),
        ("Demo.u01", "Precipitation|Gridded DSS Filename", "../Outside/flow.dss"),
        ("Demo.u01", "Met BC=Precipitation|Gridded GDAL Folder", "../Outside"),
        ("Demo.p01", "DSS File", "../Outside/flow.dss"),
        ("Demo.g01", "DSS File", "../Outside/flow.dss"),
    ],
)
def test_external_text_input_refuses_unsupported_paths_and_fields(
    tmp_path: Path, filename: str, key: str, value: str
) -> None:
    root = tmp_path / "Model"
    _write(root / "flow.dss")
    _write(tmp_path / "Outside" / "flow.dss")
    (tmp_path / "Outside" / "folder.dss").mkdir()
    model = _write(root / filename, f"{key}={value}\n".encode())
    inputs = ExternalInputs(root)
    assert not inputs.accept(model, key, value)
    assert inputs.total_bytes == 0


@pytest.mark.parametrize(
    "markup",
    [
        '<Results><Layer Filename="{value}"/></Results>',
        '<MapLayers><Layer Type="Result" Filename="{value}"/></MapLayers>',
        '<MapLayers><Layer OutputFolder=".\\Output" Filename="{value}"/></MapLayers>',
        '<MapLayers><Layer Filename="{value}"/></MapLayers>'
        '<Results><Layer Filename="{value}"/></Results>',
        '<Layer Filename="{value}"/>',
    ],
)
def test_mapper_refuses_outputs_and_ambiguous_context(tmp_path: Path, markup: str) -> None:
    value = "../GIS/raster.tif"
    _write(tmp_path / "GIS" / "raster.tif")
    model = _write(
        tmp_path / "Model" / "Demo.rasmap",
        f"<RASMapper>{markup.format(value=value)}</RASMapper>".encode(),
    )
    assert not ExternalInputs(model.parent).accept(model, "Filename", value)


def test_rejects_linked_files_parents_and_cancelled_components(tmp_path: Path) -> None:
    data = _write(tmp_path / "Real" / "flow.dss")
    try:
        (tmp_path / "Linked").symlink_to(data.parent, target_is_directory=True)
        (tmp_path / "Real" / "alias.dss").symlink_to(data)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    for value in ("../Linked/flow.dss", "../Linked/../Real/flow.dss", "../Real/alias.dss"):
        model = _write(tmp_path / "Model" / "Demo.u01", f"DSS File={value}".encode())
        assert not ExternalInputs(model.parent).accept(model, "DSS File", value)


def test_vrt_copies_only_staged_relative_sources(tmp_path: Path) -> None:
    data = (
        b'<VRTDataset rasterXSize="1" rasterYSize="1"><VRTRasterBand dataType="Byte" band="1">'
        b'<SimpleSource><SourceFilename relativeToVRT="1">tiles/tile.tif</SourceFilename>'
        b"<SourceBand>1</SourceBand></SimpleSource></VRTRasterBand></VRTDataset>"
    )
    vrt = _write(tmp_path / "Terrain" / "combined.vrt", data)
    tile = _write(vrt.parent / "tiles" / "tile.tif")
    _write(vrt.parent / "tiles" / "unrelated.tif")
    value = "../Terrain/combined.vrt"
    model = _write(tmp_path / "Model" / "Demo.rasmap", _mapper("MapLayers", value))
    inputs = ExternalInputs(model.parent)
    assert inputs.accept(model, "Filename", value)
    dest = tmp_path / "Copy"
    shutil.copytree(model.parent, dest)
    inputs.seed(dest)
    relative = inputs.relative_path(vrt)
    assert relative is not None
    assert (dest / relative).read_bytes() == data
    assert (dest / relative.parent / "tiles" / tile.name).read_bytes() == tile.read_bytes()
    assert not (dest / relative.parent / "tiles" / "unrelated.tif").exists()


@pytest.mark.parametrize(
    ("value", "relative", "band_attrs"),
    [
        ("../tile.tif", "1", ""),
        ("/tile.tif", "1", ""),
        ("C:/tile.tif", "1", ""),
        ("/vsicurl/example.com/remote.tif", "1", ""),
        ("tile.tif", "0", ""),
        ("tile.tif", "1", 'subClass="VRTRawRasterBand"'),
        ("combined.vrt", "1", ""),
    ],
)
def test_vrt_rejects_unsafe_sources_and_cycles(
    tmp_path: Path, value: str, relative: str, band_attrs: str
) -> None:
    vrt = (
        f"<VRTDataset><VRTRasterBand {band_attrs}><SimpleSource>"
        f'<SourceFilename relativeToVRT="{relative}">{value}</SourceFilename>'
        "</SimpleSource></VRTRasterBand></VRTDataset>"
    )
    _write(tmp_path / "Terrain" / "combined.vrt", vrt.encode())
    _write(tmp_path / "Terrain" / "tile.tif")
    _write(tmp_path / "tile.tif")
    model_value = "../Terrain/combined.vrt"
    model = _write(tmp_path / "Model" / "Demo.rasmap", _mapper("Terrains", model_value))
    assert not ExternalInputs(model.parent).accept(model, "Filename", model_value)


def test_local_modified_terrain_discovers_base_tiles_without_vrt(tmp_path: Path) -> None:
    terrain = tmp_path / "Terrain"
    modified = write_modified_terrain(terrain)
    sidecar = _write(terrain / "elevation.tif.aux.xml")
    assert set(terrain_dependencies(modified, tmp_path)) == {
        modified, terrain / "Base.hdf", terrain / "elevation.tif", sidecar,
    }


def test_imported_terrain_cannot_link_to_a_sibling(tmp_path: Path) -> None:
    modified = write_modified_terrain(tmp_path / "Terrain")
    value = "../Terrain/Modified.hdf"
    mapper = _write(tmp_path / "Model" / "Demo.rasmap", _mapper("Terrains", value))
    with pytest.raises(ValueError, match="Unsupported link"):
        terrain_dependencies(modified, mapper.parent)
    assert not ExternalInputs(mapper.parent).accept(mapper, "Filename", value)


@pytest.mark.parametrize(
    "filename",
    [
        "../Base.hdf", r"..\Base.hdf", "./Base.hdf", "sub/Base.hdf", r"sub\Base.hdf",
        "/Base.hdf", r"C:\Base.hdf", "C:Base.hdf", r"\\server\share\Base.hdf",
        "NUL.hdf", "Base.hdf:stream.hdf", "Base.hdf.", "Base.h5", "Modified.hdf",
        "Demo.p01.hdf", "Demo.P01.tmp.HDF", "Demo.g02.hdf", "Demo.u03.hdf",
    ],
)
def test_modified_terrain_rejects_unsafe_names_before_opening(
    tmp_path: Path, filename: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    modified = tmp_path / "Modified.hdf"
    with h5py.File(modified, "w") as wrapper:
        wrapper["Terrain"] = h5py.ExternalLink(filename, "/Terrain")
    is_hdf5 = h5py.is_hdf5

    def check_path(path):
        assert path == modified
        return is_hdf5(path)

    monkeypatch.setattr(h5py, "is_hdf5", check_path)
    with pytest.raises(ValueError, match="Modified.hdf"):
        terrain_dependencies(modified, tmp_path)


@pytest.mark.parametrize(
    ("location", "target"),
    [
        ("Elsewhere", "/Terrain"), ("Modifications/Terrain", "/Terrain"),
        ("Terrain", "/Other"), ("Terrain", "/Terrain/tile"), ("Terrain", "Terrain"),
    ],
)
def test_modified_terrain_rejects_other_link_locations(tmp_path, location, target):
    modified = write_modified_terrain(tmp_path / "Terrain")
    with h5py.File(modified, "w") as wrapper:
        wrapper[location] = h5py.ExternalLink("Base.hdf", target)
    with pytest.raises(ValueError, match="Modified.hdf.*Base.hdf"):
        terrain_dependencies(modified, tmp_path)


@pytest.mark.parametrize(
    "kind",
    [
        "not_hdf", "missing_group", "dataset", "soft", "chain", "cycle", "root_alias",
        "results", "geometry", "nested_link", "external_storage", "virtual",
    ],
)
def test_modified_terrain_requires_a_self_contained_base(tmp_path: Path, kind: str) -> None:
    terrain = tmp_path / "Terrain"
    modified = write_modified_terrain(terrain)
    base = terrain / "Base.hdf"
    if kind == "not_hdf":
        base.write_bytes(b"not an HDF")
    else:
        with h5py.File(base, "w") as hdf:
            if kind == "dataset":
                hdf["Terrain"] = [1]
            elif kind == "soft":
                hdf.create_group("Original")
                hdf["Terrain"] = h5py.SoftLink("/Original")
            elif kind == "chain":
                with h5py.File(terrain / "Third.hdf", "w") as third:
                    third.create_group("Terrain")
                hdf["Terrain"] = h5py.ExternalLink("Third.hdf", "/Terrain")
            elif kind == "cycle":
                hdf["Terrain"] = h5py.ExternalLink(modified.name, "/Terrain")
            elif kind == "root_alias":
                hdf["Terrain"] = hdf["/"]
            elif kind == "results":
                hdf.create_group("Terrain")
                hdf.create_group("Results/Summary")
            elif kind == "geometry":
                hdf.create_group("Terrain")
                hdf.attrs["File Type"] = b"HEC-RAS Geometry"
            elif kind == "nested_link":
                hdf["Terrain/tile"] = h5py.ExternalLink("Other.hdf", "/Terrain")
            elif kind == "external_storage":
                hdf.create_dataset("Terrain/grid", (1,), "u1", external=[("grid.bin", 0, 1)])
            elif kind == "virtual":
                layout = h5py.VirtualLayout(shape=(1,), dtype="u1")
                layout[:] = h5py.VirtualSource("Other.hdf", "grid", shape=(1,))
                hdf.create_virtual_dataset("Terrain/grid", layout)
    with pytest.raises(ValueError, match="Base.hdf"):
        terrain_dependencies(modified, tmp_path)


def test_missing_terrain_base_does_not_use_hdf5_search_paths(tmp_path, monkeypatch):
    modified = write_modified_terrain(tmp_path / "Terrain")
    modified.with_name("Base.hdf").rename(tmp_path / "Base.hdf")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HDF5_EXT_PREFIX", str(tmp_path))
    with pytest.raises(FileNotFoundError) as exc:
        terrain_dependencies(modified, tmp_path)
    assert Path(exc.value.filename) == modified.with_name("Base.hdf")


def test_modified_terrain_rejects_linked_target_before_hdf_access(tmp_path, monkeypatch):
    modified = write_modified_terrain(tmp_path / "Terrain")
    base = modified.with_name("Base.hdf")
    base.unlink()
    real = tmp_path / "Real"
    real.mkdir()
    create_directory_link(real, base)
    monkeypatch.setattr(h5py, "is_hdf5", lambda path: path == modified or pytest.fail(str(path)))
    with pytest.raises(ValueError, match="linked.*Base.hdf"):
        terrain_dependencies(modified, tmp_path)


def test_terrain_hdf_rejects_links_and_external_datasets(tmp_path: Path) -> None:
    terrain = _write(tmp_path / "Terrain" / "Terrain.hdf")
    model_value = "../Terrain/Terrain.hdf"
    model = _write(tmp_path / "Model" / "Demo.rasmap", _mapper("Terrains", model_value))
    with h5py.File(terrain, "w") as hdf:
        hdf["link"] = h5py.ExternalLink("elsewhere.hdf", "/data")
    assert not ExternalInputs(model.parent).accept(model, "Filename", model_value)
    with h5py.File(terrain, "w") as hdf:
        hdf.create_dataset("data", shape=(1,), dtype="u1", external=[("raster.bin", 0, 1)])
    assert not ExternalInputs(model.parent).accept(model, "Filename", model_value)
    with h5py.File(terrain, "w") as hdf:
        hdf["embedded"] = [1]
    assert ExternalInputs(model.parent).accept(model, "Filename", model_value)


def test_vrt_cannot_import_a_dependency_back_inside_the_source(tmp_path: Path) -> None:
    root = tmp_path / "Model"
    _write(root / "internal.tif")
    _write(
        tmp_path / "combined.vrt",
        b"<VRTDataset><VRTRasterBand><SimpleSource>"
        b'<SourceFilename relativeToVRT="1">Model/internal.tif</SourceFilename>'
        b"</SimpleSource></VRTRasterBand></VRTDataset>",
    )
    model = _write(root / "Demo.rasmap", _mapper("Terrains", "../combined.vrt"))
    assert not ExternalInputs(root).accept(model, "Filename", "../combined.vrt")


@pytest.mark.parametrize("changed", ["external", "model", "copy", "collision", "linked_parent"])
def test_seed_validates_snapshots_and_destination_before_modifying_files(
    tmp_path: Path, changed: str
) -> None:
    data = _write(tmp_path / "Data" / "flow.dss")
    root = tmp_path / "Model"
    value = "../../Data/flow.dss"
    source = _write(root / "Nested" / "Demo.u01", f"DSS File={value}\n".encode())
    inputs = ExternalInputs(root)
    assert inputs.accept(source, "DSS File", value)
    dest = tmp_path / "Copy"
    shutil.copytree(root, dest)
    copied = dest / "Nested" / source.name
    reserved = dest / inputs.folder_name
    if changed == "external":
        data.write_bytes(b"edited externally")
    elif changed == "model":
        source.write_bytes(b"edited source")
    elif changed == "copy":
        copied.write_bytes(b"edited copy")
    elif changed == "collision":
        _write(reserved / "other.dat", b"user file")
    else:
        copied.unlink()
        copied.parent.rmdir()
        try:
            copied.parent.symlink_to(source.parent, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
    original_copy = copied.read_bytes()
    with pytest.raises((OSError, ValueError)):
        inputs.seed(dest)
    assert copied.read_bytes() == original_copy
    if changed == "collision":
        assert (reserved / "other.dat").read_bytes() == b"user file"
    else:
        assert not reserved.exists()


def test_seed_restores_already_rewritten_models_on_publish_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path / "Data" / "flow.dss")
    root = tmp_path / "Model"
    value = "../Data/flow.dss"
    content = f"DSS File={value}\n".encode()
    inputs = ExternalInputs(root)
    for filename in ("Demo.u01", "Demo.u02"):
        model = _write(root / filename, content)
        assert inputs.accept(model, "DSS File", value)
    dest = tmp_path / "Copy"
    shutil.copytree(root, dest)
    replace = os.replace

    def fail_on_second(
        path: os.PathLike[str] | str, target: os.PathLike[str] | str
    ) -> None:
        if Path(target).name == "Demo.u02":
            raise PermissionError("Simulated locked model file")
        replace(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_on_second)
        with pytest.raises(PermissionError):
            inputs.seed(dest)
    assert {path.name: path.read_bytes() for path in dest.iterdir()} == {
        "Demo.u01": content,
        "Demo.u02": content,
    }
    inputs.seed(dest)
    assert (dest / "Demo.u01").read_bytes() != content
    assert (dest / "Demo.u02").read_bytes() != content


def _stage_external_case(
    tmp_path: Path, payload: bytes = b"aaaaa", *, mtime_ns: int | None = None
) -> tuple[Path, Path, ExternalInputs, Path]:
    data = _write(tmp_path / "Data" / "flow.dss", payload)
    if mtime_ns is not None:
        os.utime(data, ns=(mtime_ns, mtime_ns))
    model = _write(tmp_path / "Model" / "Demo.u01", b"DSS File=../Data/flow.dss\n")
    inputs = ExternalInputs(model.parent)
    assert inputs.accept(model, "DSS File", "../Data/flow.dss")
    dest = tmp_path / "Copy"
    shutil.copytree(model.parent, dest)
    return data, model, inputs, dest


def _stat_with_ctime(info: os.stat_result, ctime_ns: int) -> Any:
    attrs = ("st_mode", "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_birthtime_ns")
    fields = {name: getattr(info, name) for name in attrs if hasattr(info, name)}
    return types.SimpleNamespace(**fields, st_ctime_ns=ctime_ns)


@pytest.mark.skipif(
    os.name != "nt" or not hasattr(os.stat_result, "st_birthtime_ns"),
    reason="Windows Python 3.12+ lstat/fstat st_ctime_ns divergence regression",
)
@pytest.mark.parametrize("inject_ctime_drift", [False, True])
def test_seed_allows_unchanged_windows_file_with_differing_ctime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inject_ctime_drift: bool
) -> None:
    payload = b"unchanged dss payload"
    data, model, inputs, dest = _stage_external_case(
        tmp_path, payload, mtime_ns=1_700_000_000_000_000_000
    )
    if inject_ctime_drift:
        real_fstat = os.fstat
        target_ctime = data.lstat().st_ctime_ns + 1_000_000_000
        monkeypatch.setattr(os, "fstat", lambda fd: _stat_with_ctime(real_fstat(fd), target_ctime))

    inputs.seed(dest)
    staged = inputs.relative_path(data)
    assert staged is not None
    assert (dest / staged).read_bytes() == payload
    rewritten = (dest / "Demo.u01").read_text(encoding="utf-8").split("=", 1)[1].strip()
    assert _resolve_staged(dest / "Demo.u01", rewritten) == dest / staged
    assert model.read_bytes() == b"DSS File=../Data/flow.dss\n"


@pytest.mark.parametrize(
    ("scenario", "expected_error"),
    [
        ("same_size_mtime", "changed"),
        ("toctou_swap", "External input changed before copying"),
        ("mid_copy_edit", "External input changed during copying"),
        ("mid_copy_ctime", "External input changed during copying"),
    ],
)
def test_seed_rejects_same_size_swap_and_mid_copy_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, expected_error: str
) -> None:
    data, model, inputs, dest = _stage_external_case(tmp_path)
    canonical = data.resolve(strict=True)
    orig = canonical.lstat()
    triggered = False

    if scenario == "same_size_mtime":
        data.write_bytes(b"bbbbb")
        os.utime(data, ns=(orig.st_atime_ns, orig.st_mtime_ns + 1_000_000_000))
        triggered = True
    elif scenario == "toctou_swap":
        replacement = _write(tmp_path / "Data" / "replacement.dss", b"bbbbb")
        os.utime(replacement, ns=(orig.st_atime_ns, orig.st_mtime_ns))
        real_open = Path.open

        def swap_before_open(self: Path, *args: Any, **kwargs: Any) -> Any:
            nonlocal triggered
            if not triggered and self == canonical:
                triggered = True
                replacement.replace(canonical)
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", swap_before_open)
    else:
        real_copy = shutil.copyfileobj
        real_fstat = os.fstat

        def mutate_during_copy(fsrc: Any, fdst: Any, *args: Any, **kwargs: Any) -> None:
            nonlocal triggered
            real_copy(fsrc, fdst, *args, **kwargs)
            if not triggered:
                triggered = True
                canonical.write_bytes(b"bbbbb")
                delta = 1_000_000_000 if scenario == "mid_copy_edit" else 0
                os.utime(canonical, ns=(orig.st_atime_ns, orig.st_mtime_ns + delta))

        monkeypatch.setattr(shutil, "copyfileobj", mutate_during_copy)
        if scenario == "mid_copy_ctime":

            def fstat_post_drift(fd: int) -> Any:
                info = real_fstat(fd)
                delta = 1_000_000_000 if triggered else 0
                return _stat_with_ctime(info, info.st_ctime_ns + delta)

            monkeypatch.setattr(os, "fstat", fstat_post_drift)

    with pytest.raises(ValueError, match=expected_error):
        inputs.seed(dest)
    assert triggered
    assert not (dest / inputs.folder_name).exists()
    assert (dest / "Demo.u01").read_bytes() == model.read_bytes()
