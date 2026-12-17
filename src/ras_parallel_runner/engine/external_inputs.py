"""Discover terrain dependencies and stage supported parent-relative HEC-RAS inputs."""

from __future__ import annotations

import os
import re
import shutil
import stat
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from xml.parsers import expat
from xml.sax.saxutils import escape

import h5py

from ras_parallel_runner.engine._workspace_fs import (
    _replace_temp_file,
    _unlink_temp_file,
    is_link_or_junction,
    is_same_or_subpath,
    paths_overlap,
    safe_rmtree,
)

_DSS_KEYS = frozenset(
    {
        "dss file",
        "dss filename",
        "gate dss file",
        "precipitation|dss file",
        "precipitation|gridded dss filename",
    }
)
_RASTERS = frozenset({".tif", ".tiff", ".vrt", ".asc", ".flt"})
_SHAPE_REQUIRED = (".shx", ".dbf")
_SHAPE_OPTIONAL = (".prj", ".cpg", ".qix", ".sbn", ".sbx")
_RASTER_SIDECARS = (".ovr", ".msk", ".tfw", ".tifw", ".tiffw", ".wld", ".prj", ".hdr")
_MAX_VRT_BYTES = 4 * 1024**2
_MAX_BUNDLE_FILES = 1024
_MAX_VRT_DEPTH = 16
_AMBIGUOUS_LAYER = re.compile(r"result|output|export|computed|inundation", re.IGNORECASE)
_MODEL_HDF = re.compile(r"\.[pgu]\d{2}(?:\.tmp)?\.hdf$", re.IGNORECASE)
_WINDOWS_DEVICE = re.compile(r"con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³]", re.I)
_XML_ATTR = re.compile(rb"""\s+([^\s=]+)\s*=\s*(['"])(.*?)\2""", re.DOTALL)
_VRT_ELEMENTS = frozenset(
    """
    VRTDataset SRS GeoTransform Metadata MDI VRTRasterBand NoDataValue HideNoDataValue
    ColorInterp Description UnitType Offset Scale CategoryNames Category ColorTable Entry
    SimpleSource ComplexSource AveragedSource SourceFilename SourceBand SourceProperties
    SrcRect DstRect NODATA ScaleOffset ScaleRatio Exponent SrcMin SrcMax DstMin DstMax
    ColorTableComponent UseMaskBand MaskBand
    Histograms HistItem HistMin HistMax BucketCount IncludeOutOfRange Approximate HistCounts
    """.split()
)


def _key(value: str) -> str:
    return "|".join(" ".join(part.casefold().split()) for part in value.split("|"))


def _clean(value: str) -> str:
    value = value.strip()
    if value[:1] in {"'", '"'} and value.endswith(value[0]):
        return value[1:-1].strip()
    return value


def _safe_component(name: str) -> bool:
    return (
        bool(name)
        and not name.endswith((" ", "."))
        and not _WINDOWS_DEVICE.fullmatch(name.partition(".")[0].rstrip())
        and not any(character in '<>:"/\\|?*' or ord(character) < 32 for character in name)
    )


def _absolute(path: Path) -> Path:
    path = path.absolute()
    if ".." in path.parts:
        raise ValueError(f"Unexpected parent traversal in filesystem path: {path}")
    return path


def _unlinked_stat(path: Path) -> os.stat_result:
    for component in (*reversed(path.parents), path):
        if is_link_or_junction(component):
            raise ValueError(f"Refusing linked external import path: {component}")
    return path.lstat()


def _snapshot_ctime_ns(info: os.stat_result) -> int:
    # On Windows (Python 3.12+), Path.lstat().st_ctime_ns reports creation/birth
    # time while os.fstat(fd).st_ctime_ns reports NTFS ChangeTime, causing false
    # mismatches on unchanged files; st_birthtime_ns matches across both calls.
    # Keep Unix st_ctime_ns on POSIX and fall back to st_ctime_ns on Windows
    # Python 3.11 where st_birthtime_ns is absent.
    if os.name == "nt":
        birthtime_ns = getattr(info, "st_birthtime_ns", None)
        if birthtime_ns is not None:
            return int(birthtime_ns)
    return info.st_ctime_ns


@dataclass(frozen=True)
class _Snapshot:
    device: int
    inode: int
    size: int
    mtime: int
    ctime: int

    @classmethod
    def from_stat(cls, info: os.stat_result, path: Path) -> _Snapshot:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected a regular file for external import: {path}")
        return cls(
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            _snapshot_ctime_ns(info),
        )

    @classmethod
    def capture(cls, path: Path) -> _Snapshot:
        return cls.from_stat(_unlinked_stat(path), path)

    def verify(self, path: Path) -> None:
        if self != self.capture(path):
            raise ValueError(f"File changed during external input staging: {path}")


@dataclass(frozen=True)
class _Reference:
    key: str
    value: str
    start: int
    end: int
    kind: str


def _text_references(data: bytes) -> list[_Reference]:
    references: list[_Reference] = []
    in_description = False
    start = 0
    for line in data.splitlines(keepends=True):
        offset = start
        start += len(line)
        line = line.removeprefix(b"\xef\xbb\xbf") if offset == 0 else line
        offset = start - len(line)
        body = line.strip().lower()
        if body.startswith(b"begin description"):
            in_description = True
        elif body.startswith(b"end description"):
            in_description = False
        elif not in_description:
            raw_key, sep, raw_value = line.partition(b"=")
            if not sep:
                continue
            offset += len(raw_key) + 1
            key = _key(raw_key.decode("utf-8", errors="surrogateescape"))
            if key == "met bc":
                raw_key, sep, raw_value = raw_value.partition(b"=")
                if not sep or b"|" not in raw_key:
                    continue
                offset += len(raw_key) + 1
                key = _key(raw_key.decode("utf-8", errors="surrogateescape"))
            elif "|" in key:
                continue
            if key in _DSS_KEYS:
                value = raw_value.strip()
                offset += len(raw_value) - len(raw_value.lstrip())
                if value[:1] in {b'"', b"'"} and value.endswith(value[:1]):
                    offset += 1
                    value = value[1:-1]
                references.append(
                    _Reference(
                        key,
                        value.decode("utf-8", errors="surrogateescape").strip(),
                        offset,
                        offset + len(value),
                        "dss",
                    )
                )
    return references


def _reject_doctype(*_args: object) -> None:
    raise ValueError("XML document types are unsupported for external imports")


def _xml_references(data: bytes) -> list[_Reference]:
    """Read XML context, while preserving the attribute byte ranges for precise edits."""
    references: list[_Reference] = []
    elements: list[tuple[str, bool]] = []
    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = _reject_doctype

    def start(name: str, attrs: dict[str, str]) -> None:
        name = name.casefold()
        ambiguous = bool(
            _AMBIGUOUS_LAYER.search(name)
            or any(
                _AMBIGUOUS_LAYER.search(key)
                or (key.casefold() in {"type", "layertype"} and _AMBIGUOUS_LAYER.search(value))
                for key, value in attrs.items()
            )
        )
        elements.append((name, ambiguous))
        tree = [tag for tag, _ in elements]
        kind = ""
        if len(tree) >= 3 and tree[0] == "rasmapper" and not any(flag for _, flag in elements):
            if tree[1] == "terrains" and name in {"layer", "terrain"}:
                kind = "terrain"
            elif tree[1] == "maplayers" and name == "layer":
                kind = "gis"

        offset = parser.CurrentByteIndex + 1
        while offset < len(data) and data[offset] not in b" \r\n\t/>":
            offset += 1
        for _ in attrs:
            match = _XML_ATTR.match(data, offset)
            if match is None:
                raise ValueError("Unsupported RASMapper XML attribute encoding")
            attr = match[1].decode("ascii")
            key = attr.casefold()
            references.append(
                _Reference(
                    key,
                    attrs[attr],
                    match.start(3),
                    match.end(3),
                    kind if key in {"filename", "terrainfile"} else "",
                )
            )
            offset = match.end()

    parser.StartElementHandler = start
    parser.EndElementHandler = lambda _name: elements.pop()
    parser.Parse(data, True)
    return references


def _terrain_rasters(path: Path, *, is_base: bool) -> tuple[list[str], str | None]:
    """Read tile names and the optional base filename, never dereferencing an external link."""
    if not h5py.is_hdf5(path):
        if is_base:
            raise ValueError(f"Linked terrain {path.name} is not an HDF5 file")
        return [], None

    rasters: list[str] = []
    base_name = None
    visited: set[int] = set()
    with h5py.File(path, "r") as terrain:
        root_link = terrain.get("Terrain", getlink=True)
        if is_base:
            root = terrain["Terrain"] if isinstance(root_link, h5py.HardLink) else None
            if not isinstance(root, h5py.Group) or root == terrain:
                raise ValueError(f"{path.name} must contain a hard-linked /Terrain group")
        if is_base or isinstance(root_link, h5py.ExternalLink):
            # A renamed geometry or result can have an innocuous filename.
            model_groups = {"Plan Data", "Geometry", "Results", "Event Conditions"}
            file_type = str(terrain.attrs.get("File Type", ""))
            if not model_groups.isdisjoint(terrain) or re.search(
                r"HEC-RAS (?:Geometry|Plan|Unsteady|Results)", file_type, re.I
            ):
                raise ValueError(f"Linked terrain {path.name} is a model or result HDF")

        groups = [terrain]
        while groups:
            group = groups.pop()
            address = h5py.h5o.get_info(group.id).addr
            if address in visited:
                continue
            visited.add(address)
            if group.name.startswith("/Terrain/") and "File" in group.attrs:
                filename = group.attrs["File"]
                if isinstance(filename, bytes):
                    filename = filename.decode("utf-8")
                if not isinstance(filename, str):
                    raise ValueError(f"Invalid terrain tile filename in {path}: {group.name}")
                rasters.append(filename.strip())
            for name in group:
                link = group.get(name, getlink=True)
                if isinstance(link, h5py.ExternalLink):
                    if group is not terrain or name != "Terrain" or link.path != "/Terrain":
                        raise ValueError(
                            f"Unsupported terrain link in {path.name} to {link.filename}:"
                            f"{link.path}; only /Terrain to /Terrain is allowed"
                        )
                    base_name = link.filename
                    continue
                if not isinstance(link, h5py.HardLink):
                    raise ValueError(f"Unsupported link in external terrain HDF: {path}")
                entry = group[name]
                if isinstance(entry, h5py.Group):
                    groups.append(entry)
                elif isinstance(entry, h5py.Dataset) and (entry.is_virtual or entry.external):
                    raise ValueError(f"Unsupported external dataset in terrain HDF: {path}")
    return rasters, base_name


@dataclass
class _Model:
    data: bytes
    snapshot: _Snapshot
    references: list[_Reference]
    edits: dict[_Reference, bytes]

    def rewritten(self) -> bytes:
        chunks: list[bytes] = []
        offset = 0
        for ref, replacement in sorted(self.edits.items(), key=lambda pair: pair[0].start):
            chunks.extend((self.data[offset : ref.start], replacement))
            offset = ref.end
        chunks.append(self.data[offset:])
        return b"".join(chunks)


@dataclass
class _Rewrite:
    target: Path
    snapshot: _Snapshot
    original: bytes
    replacement: bytes
    temp: Path | None = None

    def prepare(self) -> None:
        self.snapshot.verify(self.target)
        with tempfile.NamedTemporaryFile(dir=self.target.parent, delete=False) as handle:
            self.temp = Path(handle.name)
            handle.write(self.replacement)

    def publish(self) -> None:
        assert self.temp is not None
        _replace_temp_file(
            self.temp,
            self.target,
            # A brief deny-delete handle can surface as WinError 5 on rename.
            default_retries=3,
            precheck=lambda: self.snapshot.verify(self.target),
        )
        self.temp = None

    def rollback(self) -> None:
        def _precheck() -> None:
            snapshot = _Snapshot.capture(self.target)
            if self.target.read_bytes() != self.replacement:
                raise ValueError(f"Working-copy file changed after external import: {self.target}")
            snapshot.verify(self.target)

        _precheck()
        temp: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.target.parent, delete=False) as handle:
                temp = Path(handle.name)
                handle.write(self.original)
            _replace_temp_file(temp, self.target, default_retries=3, precheck=_precheck)
            temp = None
        finally:
            if temp is not None:
                _unlink_temp_file(temp)


def _external_file(base: Path, value: str, project_root: Path) -> Path:
    ref = PureWindowsPath(value)
    if (
        ref.anchor
        or not ref.parts
        or ".." not in ref.parts
        or re.split(r"[/\\]", value)[-1] in {"", ".", ".."}
    ):
        raise ValueError(f"Expected a parent-relative external filename: {value!r}")
    cursor = base
    left_project = False
    for part in ref.parts:
        if part == "..":
            if cursor == cursor.parent or not stat.S_ISDIR(_unlinked_stat(cursor).st_mode):
                raise ValueError(f"Invalid parent traversal: {value!r}")
            cursor = cursor.parent
        else:
            if not _safe_component(part):
                raise ValueError(f"Unsafe external path component: {part!r}")
            cursor /= part
        if not is_same_or_subpath(cursor, project_root):
            left_project = True
        elif left_project:
            raise ValueError(f"External reference traverses back into the source: {value!r}")
    if not left_project:
        raise ValueError(f"External reference stays inside the source: {value!r}")
    return cursor


class _Bundle:
    """Discover a finite set of companions without copying a directory tree."""

    def __init__(self, project_root: Path, *, internal: bool = False) -> None:
        self._project_root = project_root
        self._internal = internal
        self.files: dict[Path, _Snapshot] = {}
        self._active_vrts: set[Path] = set()

    def _add(self, path: Path) -> bool:
        if path in self.files:
            return False
        if (
            is_same_or_subpath(path, self._project_root) != self._internal
            or not _safe_component(path.name)
            or len(self.files) >= _MAX_BUNDLE_FILES
        ):
            raise ValueError(f"Unsafe or oversized input bundle: {path}")
        self.files[path] = _Snapshot.capture(path)
        return True

    @staticmethod
    def _siblings(path: Path, names: set[str]) -> dict[str, Path]:
        found: dict[str, Path] = {}
        for child in path.parent.iterdir():
            name = child.name.casefold()
            if name in names:
                if name in found:
                    raise ValueError(f"Conflicting case variants of external input: {child}")
                found[name] = child
        return found

    def _add_raster(self, container: Path, filename: str) -> None:
        ref = PureWindowsPath(filename)
        if ref.anchor or ref.suffix.casefold() not in _RASTERS:
            raise ValueError(f"Unsupported raster source in {container}: {filename!r}")
        path = container.parent
        for part in ref.parts:
            # An imported bundle must be relocatable below its own folder. A
            # local mosaic may refer to sibling tiles within the same project.
            if part == ".." and self._internal and path != self._project_root:
                if not stat.S_ISDIR(_unlinked_stat(path).st_mode):
                    raise ValueError(f"Invalid raster source directory: {path}")
                path = path.parent
            elif _safe_component(part):
                path /= part
            else:
                raise ValueError(f"Unsafe raster source in {container}: {filename!r}")
        self.add(path)

    def _vrt(self, path: Path) -> None:
        if self.files[path].size > _MAX_VRT_BYTES or len(self._active_vrts) >= _MAX_VRT_DEPTH:
            raise ValueError(f"VRT exceeds safety limits: {path}")
        with path.open("rb") as handle:
            data = handle.read(_MAX_VRT_BYTES + 1)
        self.files[path].verify(path)
        parser = ET.XMLParser(target=_VRTParser())
        root = ET.fromstring(data, parser=parser)
        if root.tag != "VRTDataset":
            raise ValueError(f"Unsupported VRT dataset: {path}")
        for elem in root.iter():
            if (
                elem.tag not in _VRT_ELEMENTS
                or any(name.casefold() == "subclass" for name in elem.attrib)
                or (
                    elem.tag == "Metadata" and elem.get("domain", "") not in {"", "IMAGE_STRUCTURE"}
                )
            ):
                raise ValueError(f"Unsupported VRT element: {elem.tag}")
        sources = list(root.iter("SourceFilename"))
        if not sources:
            raise ValueError(f"VRT has no supported raster sources: {path}")
        self._active_vrts.add(path)
        for source in sources:
            if source.attrib != {"relativeToVRT": "1"}:
                raise ValueError(f"VRT source is not relative to {path}: {source.text!r}")
            self._add_raster(path, source.text or "")
        self._active_vrts.remove(path)

    def _terrain(self, path: Path, *, is_base: bool = False) -> str | None:
        tiles, base_name = _terrain_rasters(path, is_base=is_base)
        self.files[path].verify(path)
        for filename in tiles:
            self._add_raster(path, filename)
        stem = path.stem.casefold()
        for child in path.parent.iterdir():
            child_stem = child.stem.casefold()
            if child.suffix.casefold() in {".tif", ".tiff", ".vrt"} and (
                child_stem == stem or child_stem.startswith(stem + ".")
            ):
                self.add(child)
        return base_name

    def _terrain_base(self, wrapper: Path, filename: str) -> None:
        link = f"{wrapper.name}:/Terrain -> {filename!r}:/Terrain"
        if not self._internal:
            raise ValueError(f"Unsupported link in external terrain HDF: {link}")
        if not _safe_component(filename) or PureWindowsPath(filename).suffix.casefold() != ".hdf":
            raise ValueError(f"Unsafe terrain link {link}; expected a sibling .hdf filename")
        if _MODEL_HDF.search(filename) or _MODEL_HDF.search(wrapper.name):
            raise ValueError(f"Terrain link {link} cannot use a model or result HDF")

        # Apply containment, filesystem link and snapshot checks before any HDF5 access.
        target = wrapper.with_name(filename)
        if not self._add(target) or self.files[target] == self.files[wrapper]:
            raise ValueError(f"Terrain link {link} refers to itself")
        try:
            self._terrain(target, is_base=True)
        except FileNotFoundError:
            raise  # Preserve the missing asset's filename for the project audit.
        except (OSError, RuntimeError, KeyError, ET.ParseError) as exc:
            # HDF5 errors (e.g. a truncated superblock) can omit the opened filename.
            raise ValueError(f"Cannot read linked terrain {filename}: {exc}") from exc

    def add(self, path: Path) -> None:
        if path in self._active_vrts:
            raise ValueError(f"Circular VRT source: {path}")
        if not self._add(path):
            return
        suffix = path.suffix.casefold()
        if suffix == ".dss":
            return
        stem = path.stem.casefold()
        if suffix == ".shp":
            required = {stem + ext for ext in _SHAPE_REQUIRED}
            siblings = self._siblings(path, required | {stem + ext for ext in _SHAPE_OPTIONAL})
            if not required.issubset(siblings):
                raise ValueError(f"External shapefile is missing its .shx or .dbf file: {path}")
            for child in siblings.values():
                self._add(child)
        elif suffix == ".hdf":
            base_name = self._terrain(path)
            if base_name is not None:
                self._terrain_base(path, base_name)
        else:
            names = {stem + ext for ext in _RASTER_SIDECARS}
            names.update(path.name.casefold() + ext for ext in (".ovr", ".msk", ".aux.xml"))
            for child in self._siblings(path, names).values():
                self._add(child)
            if suffix == ".vrt":
                self._vrt(path)


class _VRTParser(ET.TreeBuilder):
    def doctype(self, *_args: object) -> None:
        _reject_doctype()


def terrain_dependencies(path: Path, project_root: Path) -> tuple[Path, ...]:
    """Use the staging rules for both local and parent-relative terrain inventories."""
    bundle = _Bundle(project_root, internal=path.is_relative_to(project_root))
    bundle.add(path)
    return tuple(bundle.files)


class ExternalInputs:
    """Collect supported external file references and make an isolated working copy."""

    def __init__(self, project_root: Path) -> None:
        self._root = _absolute(project_root)
        self.folder_name = "_external_inputs"
        self.warnings: list[str] = []
        self.total_bytes = 0
        self._models: dict[Path, _Model] = {}
        self._groups: dict[Path, Path] = {}
        self._assets: dict[Path, tuple[Path, _Snapshot]] = {}
        self._asset_names: dict[str, Path] = {}
        self._inputs: dict[Path, Path] = {}

    def _model(self, path: Path) -> _Model:
        if path not in self._models:
            snapshot = _Snapshot.capture(path)
            data = path.read_bytes()
            snapshot.verify(path)
            parse = _xml_references if path.suffix.casefold() == ".rasmap" else _text_references
            self._models[path] = _Model(data, snapshot, parse(data), {})
        return self._models[path]

    def _register(self, source: Path) -> Path:
        # Check the original spelling for links before resolving Windows short names.
        snapshot = _Snapshot.capture(source)
        canonical = source.resolve(strict=True)
        snapshot.verify(source)
        snapshot.verify(canonical)
        source = canonical
        if source in self._inputs:
            return self._inputs[source]
        bundle = _Bundle(self._root)
        bundle.add(source)
        if not self._groups:
            used = {child.name.casefold() for child in self._root.iterdir()}
            index = 0
            while self.folder_name.casefold() in used:
                index += 1
                self.folder_name = f"_external_inputs_{index}"

        group = self._groups.get(
            source.parent, Path(self.folder_name) / f"{len(self._groups) + 1:04d}"
        )
        additions = {
            group / asset.relative_to(source.parent): (asset, snapshot)
            for asset, snapshot in bundle.files.items()
        }
        names: dict[str, Path] = {}
        for staged, entry in additions.items():
            name = str(staged).casefold()
            collision = self._asset_names.get(name) or names.setdefault(name, staged)
            if collision != staged or (staged in self._assets and self._assets[staged] != entry):
                raise ValueError(f"Conflicting external input files for {staged}")
        self._groups[source.parent] = group
        self._asset_names.update(names)
        for staged, entry in additions.items():
            if staged not in self._assets:
                self._assets[staged] = entry
                self.total_bytes += entry[1].size
            # Worker staging also checks dependencies reached through a terrain HDF/VRT.
            self._inputs.setdefault(entry[0], staged)
        relative = group / source.name
        self.warnings.append(f"Imported external input {source} as {relative}.")
        return relative

    def accept(self, path: Path, key: str, value: str) -> bool:
        """Return whether this unsafe scanner reference has a supported private import."""
        path = _absolute(path)
        suffix = path.suffix.casefold()
        key = _key(key)
        if not path.is_relative_to(self._root):
            return False
        is_xml = suffix == ".rasmap"
        if not (is_xml or (re.fullmatch(r"\.u\d{2}", suffix) and key in _DSS_KEYS)):
            return False

        value = _clean(value)
        try:
            source = _external_file(path.parent, value, self._root)
            model = self._model(path)
            matches = [
                ref for ref in model.references if ref.key == key and _clean(ref.value) == value
            ]
            asset_suffix = source.suffix.casefold()
            allowed = {".dss": {"dss"}, ".hdf": {"terrain"}, ".shp": {"gis"}}
            kinds = (
                {"terrain", "gis"} if asset_suffix in _RASTERS else allowed.get(asset_suffix, set())
            )
            if not matches or any(ref.kind not in kinds for ref in matches):
                return False
            if asset_suffix == ".hdf" and _MODEL_HDF.search(source.name):
                return False
            staged = self._register(source)
        except (FileNotFoundError, NotADirectoryError, ValueError, expat.ExpatError, ET.ParseError):
            return False

        local = os.path.relpath(staged, path.parent.relative_to(self._root))
        replacement = str(PureWindowsPath(local))
        if is_xml:
            replacement = escape(replacement, {'"': "&quot;", "'": "&apos;"})
            # ASCII character references also work in legacy Windows XML encodings.
            encoded = replacement.encode("ascii", errors="xmlcharrefreplace")
        else:
            encoded = replacement.encode("utf-8", errors="surrogateescape")
        for ref in matches:
            model.edits[ref] = encoded
        return True

    def relative_path(self, source_input: Path) -> Path | None:
        """Map a source descriptor's original filename to the staged relative filename."""
        path = Path(os.path.abspath(self._root / source_input))
        return self._inputs.get(path) or self._inputs.get(path.resolve())

    def verify_sources(self) -> None:
        """Check imported files and their companion assets against the initial inventory."""
        for asset, snapshot in self._assets.values():
            snapshot.verify(asset)

    def seed(self, dest_dir: Path) -> None:
        """Copy cataloged files and apply the planned edits to matching working-copy files."""
        if not self._assets:
            return
        dest_dir = _absolute(dest_dir)
        if not stat.S_ISDIR(_unlinked_stat(dest_dir).st_mode) or paths_overlap(
            dest_dir, self._root
        ):
            raise ValueError(f"Invalid external-input working-copy destination: {dest_dir}")
        reserved = dest_dir / self.folder_name
        if any(
            child.name.casefold() == self.folder_name.casefold() for child in dest_dir.iterdir()
        ):
            raise FileExistsError(f"External import folder already exists: {reserved}")

        rewrites: list[_Rewrite] = []
        for path, model in self._models.items():
            if not model.edits:
                continue
            model.snapshot.verify(path)
            target = dest_dir / path.relative_to(self._root)
            snapshot = _Snapshot.capture(target)
            if target.read_bytes() != model.data:
                raise ValueError(f"Working-copy model does not match the scanned file: {target}")
            rewrites.append(_Rewrite(target, snapshot, model.data, model.rewritten()))
        self.verify_sources()

        reserved.mkdir()
        published: list[_Rewrite] = []
        try:
            for staged, (asset, snapshot) in self._assets.items():
                parent = reserved
                _unlinked_stat(parent)
                for part in staged.parts[1:-1]:
                    parent /= part
                    parent.mkdir(exist_ok=True)
                    _unlinked_stat(parent)
                target = parent / staged.name
                snapshot.verify(asset)
                with asset.open("rb") as source:
                    fd_stat = os.fstat(source.fileno())
                    if snapshot != _Snapshot.from_stat(fd_stat, asset):
                        raise ValueError(f"External input changed before copying: {asset}")
                    with target.open("xb") as output:
                        shutil.copyfileobj(source, output)
                    post_stat = os.fstat(source.fileno())
                    if (
                        snapshot != _Snapshot.from_stat(post_stat, asset)
                        or post_stat.st_ctime_ns != fd_stat.st_ctime_ns
                    ):
                        raise ValueError(f"External input changed during copying: {asset}")
                snapshot.verify(asset)

            for rewrite in rewrites:
                rewrite.prepare()
            for path, model in self._models.items():
                if model.edits:
                    model.snapshot.verify(path)
            self.verify_sources()
            for rewrite in rewrites:
                rewrite.publish()
                published.append(rewrite)
        except BaseException:
            # Keep the assets if restoring a published path fails; it might still need them.
            for rewrite in reversed(published):
                rewrite.rollback()
            safe_rmtree(reserved)
            raise
        finally:
            for rewrite in rewrites:
                if rewrite.temp is not None:
                    _unlink_temp_file(rewrite.temp)
