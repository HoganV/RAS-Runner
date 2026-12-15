"""Isolated worker workspace staging, NTFS junctions, and atomic consolidation.

``WorkspaceManager`` protects the source HEC-RAS model by:

1. Validating paths, disk headroom, symlinks/junctions, and model-file path
   references during ``prepare()``.
2. Copying the source model (excluding stale plan results) ONCE into a fresh
   working-copy destination folder.
3. Staging each scheduled plan into its own fresh worker slot under a unique
   scratch run directory, using private copies of model/geometry/DSS files and
   NTFS directory junctions pointing ONLY to the working-copy destination for
   pure static geospatial folders (with automatic copy fallback).
4. Atomically consolidating verified plan-specific outputs back to the
   destination under a lock without overwriting shared files or DSS databases.
5. Safely retaining failed slots under ``_failed_workers`` (preserving slots in
   place if retention fails) and removing worker junctions via ``os.rmdir`` so
   junction targets and the source project are never mutated or deleted.
"""

from __future__ import annotations

import os
import re
import shutil
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ras_parallel_runner.engine._workspace_fs import (
    atomic_copy_file,
    create_junction,
    detect_cloud_sync_marker,
    file_digest,
    is_filesystem_root,
    is_link_or_junction,
    is_same_or_subpath,
    nearest_existing_ancestor,
    paths_overlap,
    rmdir_empty_with_retries,
    safe_copy_dir_no_links,
    safe_rmtree,
    volume_key,
)
from ras_parallel_runner.models.config import BatchConfig, OutputMode
from ras_parallel_runner.models.plan import PlanDescriptor

_DISK_HEADROOM_FACTOR = 1.25
_LOW_DISK_MARGIN_BYTES = 5 * 1024**3  # 5 GiB warning threshold
_MAX_SCAN_DEPTH = 64
_LONG_PATH_WARN_CHARS = 180
_CLOSE_RMDIR_RETRIES = 5
_CLOSE_RMDIR_RETRY_DELAY = 0.1

_PLAN_NUM_RE = re.compile(r"^\d{2}$")
_SHORT_RAS_ID_RE = re.compile(r"^[pguqfs]\d{2}$", re.IGNORECASE)
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:(?:[\\/]|[^\s])")
_DSS_RECORD_RE = re.compile(r"^/[^\\:]*(/[^\\:]*){5,}$")

# HEC-RAS model text files inspected for unsafe external/absolute paths.
_MODEL_TEXT_EXT_RE = re.compile(r"^\.(prj|rasmap|[pgufqs]\d{2})$", re.IGNORECASE)

# Plan-specific output files skipped when seeding working copy / worker slots.
_PLAN_OUTPUT_FILE_RE = re.compile(
    r"(?:"
    r"\.p\d{2}\.hdf(?:\.[A-Za-z0-9_.-]+)?$"
    r"|\.p\d{2}\.tmp\.hdf$"
    r"|\.p\d{2}\.(?:log|blf|txt|tmp|err|out|comp_msgs\.txt|computemsgs\.txt)$"
    r"|\.bco\d{2}$"
    r"|\.ic\.o\d{2}$"
    r"|\.o\d{2}$"
    r"|\.b\d{2}$"
    r"|\.r\d{2}$"
    r"|\.d\d{2}$"
    r"|\.comp_msgs\.txt$"
    r"|\.computemsgs\.txt$"
    r")",
    re.IGNORECASE,
)
_SKIP_TEMP_SUFFIXES: tuple[str, ...] = (".tmp", ".lock", ".lck", ".log", ".blf", ".bak")

# Geometry text files (for scoping inert legacy HEC-GeoRAS provenance metadata).
_GEOM_TEXT_EXT_RE = re.compile(r"^\.g\d{2}$", re.IGNORECASE)

# Geometry HDF / preprocessor files: preserved in dest, scoped to plan geometry in workers.
_GEOM_CACHE_RE = re.compile(
    r"\.(?:g(?P<ghdf>\d{2})\.hdf|c(?P<cnum>\d{2})|x(?P<xnum>\d{2}))$",
    re.IGNORECASE,
)

# HEC-RAS model / writable file patterns forbidden inside pure static dirs.
_NON_STATIC_FILE_RE = re.compile(
    r"(?:"
    r"\.dss$"
    r"|\.rasmap$"
    r"|\.[pgufqs]\d{2}$"
    r"|\.p\d{2}\.hdf$"
    r"|\.g\d{2}\.hdf$"
    r"|\.u\d{2}\.hdf$"
    r"|\.(?:c|x|bco|o|b|r|d)\d{2}$"
    r"|\.ic\.o\d{2}$"
    r")",
    re.IGNORECASE,
)

_KNOWN_STATIC_DIR_NAMES: frozenset[str] = frozenset(
    {
        "terrain",
        "landcover",
        "land_cover",
        "land cover",
        "infiltration",
        "soils",
        "soil",
        "gis",
        "gis_data",
        "gis data",
        "spatial",
        "rasters",
        "raster",
        "dem",
        "lidar",
        "imagery",
        "basemap",
        "basemaps",
        "mannings",
    }
)

_GEOSPATIAL_ASSET_EXTS: frozenset[str] = frozenset(
    {
        ".tif",
        ".tiff",
        ".vrt",
        ".img",
        ".asc",
        ".flt",
        ".dem",
        ".shp",
        ".gpkg",
        ".hdf",
        ".ovr",
        ".tfw",
        ".las",
        ".laz",
    }
)

# RASMapper XML attributes that hold filesystem paths.
_RASMAP_PATH_ATTRS: frozenset[str] = frozenset(
    {
        "filename",
        "file",
        "path",
        "outputfolder",
        "resultsfolder",
        "source",
        "terrainfile",
        "dssfile",
        "folder",
        "directory",
    }
)
_RASMAP_ATTR_FALLBACK_RE = re.compile(
    r"""(?i)\b(Filename|File|Path|OutputFolder|ResultsFolder|Source|TerrainFile|DSSFile|Folder|Directory)\s*=\s*["']([^"']+)["']"""
)

# Text model keys that are descriptive labels, never filesystem paths.
_NON_PATH_KEY_MARKERS: tuple[str, ...] = (
    "title",
    "description",
    "notes",
    "comment",
    "version",
    "short identifier",
    "river reach",
    "boundary location",
    "storage area",
    "2d flow area",
    "flow path",
    "reach path",
    "dss path",
    "dss pathname",
    "dss record",
    "dss part",
    "dss export path",
    "observed dss path",
)

# Text model keys that may hold filesystem paths.
_PATH_KEY_MARKERS: tuple[str, ...] = (
    "file",
    "filename",
    "folder",
    "dir",
    "directory",
    "path",
    "dss",
    "restart",
    "terrain",
    "raster",
    "hdf",
    "grid",
    "precip",
    "rain",
    "netcdf",
    "hotstart",
    "output",
    "export",
    "observed",
    "gis",
    "map",
    "ic ",
)

# Inert legacy HEC-GeoRAS provenance metadata keys allowed (with warning) ONLY in .g## files.
# These are never read or written by headless HEC-RAS preprocessors or solvers.
_INERT_GEOM_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "gis dtm",
        "gis stream layer",
        "gis cross section layer",
        "gis bank lines layer",
        "gis banks layer",
        "gis flow path layer",
        "gis flow paths layer",
        "gis storage area layer",
        "gis levee layer",
        "gis ineffective flow layer",
        "gis blocked obstruction layer",
    }
)

# GUI-only export preference keys quarantined (blanked in working copy ONLY) in .prj files.
# Active data/output export paths (such as DSS Export Filename) are intentionally NOT listed here.
_QUARANTINED_PRJ_EXPORT_KEYS: frozenset[str] = frozenset(
    {
        "dxf filename",
    }
)


class WorkspaceError(RuntimeError):
    """Base error raised by ``WorkspaceManager``."""


class WorkspacePreflightError(WorkspaceError):
    """Raised when workspace preflight validation fails (paths, mode, disk)."""


class WorkspaceSafetyError(WorkspacePreflightError):
    """Raised when unsafe links, recursion, or external path escapes are found."""


class WorkspaceConsolidationError(WorkspaceError):
    """Raised when consolidating verified worker outputs back to destination fails."""


@dataclass(frozen=True)
class _TextFileScanResult:
    """Result of scanning a HEC-RAS key-value model file for unsafe paths."""

    warnings: tuple[str, ...]
    quarantine_lines: tuple[int, ...]


@dataclass(frozen=True)
class _SourceInventory:
    """Preflight inventory of the source project tree."""

    base_root_files: tuple[str, ...]
    static_dir_names: tuple[str, ...]
    other_dir_names: tuple[str, ...]
    base_copied_bytes: int
    static_dirs_bytes: int
    estimated_output_hdf_bytes: int
    snapshot: dict[str, tuple[int, int]]
    warnings: tuple[str, ...]
    quarantine_files: dict[str, tuple[int, ...]]


@dataclass(frozen=True)
class _ActiveSlot:
    """Tracks a currently staged worker slot."""

    slot_dir: Path
    plan_number: str


def _validate_worker_id(worker_id: int) -> int:
    if isinstance(worker_id, bool) or not isinstance(worker_id, int) or worker_id < 0:
        raise ValueError(f"worker_id must be a non-negative int, got {worker_id!r}")
    return worker_id


def _validate_plan_number(plan_number: str) -> str:
    if not isinstance(plan_number, str) or not _PLAN_NUM_RE.fullmatch(plan_number):
        raise ValueError(
            f"Invalid plan_number {plan_number!r}; expected two numeric digits such as '01'"
        )
    return plan_number


def _normalize_geom_number(geometry_number: str) -> str | None:
    cleaned = (geometry_number or "").strip()
    if cleaned[:1].casefold() == "g":
        cleaned = cleaned[1:]
    if _PLAN_NUM_RE.fullmatch(cleaned):
        return cleaned
    return None


def _is_skipped_file_name(filename: str) -> bool:
    name_cf = filename.casefold()
    if ".rasrunner." in name_cf and name_cf.endswith(".tmp"):
        return True
    if any(name_cf.endswith(sfx) for sfx in _SKIP_TEMP_SUFFIXES):
        return True
    return bool(_PLAN_OUTPUT_FILE_RE.search(name_cf))


def _geom_cache_number(filename: str) -> str | None:
    match = _GEOM_CACHE_RE.search(filename)
    if not match:
        return None
    return match.group("ghdf") or match.group("cnum") or match.group("xnum")


def _is_hecras_prj_file(path: Path) -> bool:
    """Distinguish a HEC-RAS ``.prj`` from an ESRI shapefile ``.prj``."""
    if path.suffix.casefold() != ".prj":
        return False
    if path.with_suffix(".shp").exists():
        return False
    try:
        head = path.read_text(encoding="utf-8", errors="ignore")[:512]
    except OSError:
        return True
    head_cf = head.casefold()
    if any(tok in head_cf for tok in ("projcs[", "geogcs[", "compd_cs[", "local_cs[", "vertcs[")):
        return False
    return True


def _is_dss_record_pathname(value: str) -> bool:
    return bool(_DSS_RECORD_RE.fullmatch(value))


def _check_path_reference(value: str, *, base_dir: Path, project_root: Path) -> str | None:
    """Return an error reason if *value* is an unsafe absolute/escaping path."""
    cleaned = value.strip().strip('"').strip("'").strip()
    if not cleaned:
        return None

    lower = cleaned.casefold()
    if lower in {"0", "1", "-1", "true", "false", "none", "null"}:
        return None
    if lower.startswith(("http://", "https://")):
        return None
    if lower.startswith("file:"):
        return f"disallowed file:// URI {cleaned!r}"
    if _is_dss_record_pathname(cleaned):
        return None
    if _SHORT_RAS_ID_RE.fullmatch(cleaned):
        return None
    if _WINDOWS_DRIVE_RE.match(cleaned):
        return f"unsafe absolute drive path {cleaned!r}"
    if cleaned.startswith("\\\\") or cleaned.startswith("//"):
        return f"unsafe UNC/network path {cleaned!r}"
    if cleaned.startswith("\\") or cleaned.startswith("/"):
        return f"unsafe root-relative path {cleaned!r}"

    rel_norm = cleaned.replace("/", os.sep)
    candidate = os.path.normpath(os.path.join(os.path.abspath(str(base_dir)), rel_norm))
    if not is_same_or_subpath(candidate, project_root):
        return f"external relative path escape {cleaned!r}"
    return None


def _scan_rasmap_file(path: Path, project_root: Path) -> list[str]:
    """Scan a ``.rasmap`` XML file for unsafe external/absolute path references.

    Returns non-fatal warnings; raises ``WorkspaceSafetyError`` on unsafe paths.
    """
    warnings: list[str] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise WorkspaceSafetyError(f"Failed to read model file {path.name}: {exc}") from exc

    pairs: list[tuple[str, str]] = []
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        warnings.append(
            f"Could not parse {path.name} as strict XML; "
            "scanned path attributes with fallback parser."
        )
        for attr_name, attr_val in _RASMAP_ATTR_FALLBACK_RE.findall(text):
            pairs.append((attr_name, attr_val))
    else:
        for elem in root.iter():
            for attr_name, attr_val in elem.attrib.items():
                if attr_name.casefold() in _RASMAP_PATH_ATTRS:
                    pairs.append((attr_name, attr_val))

    for attr_name, attr_val in pairs:
        reason = _check_path_reference(attr_val, base_dir=path.parent, project_root=project_root)
        if reason is not None:
            raise WorkspaceSafetyError(
                f"Unsafe path reference in {path.name} ({attr_name}): {reason}"
            )
    return warnings


def _scan_key_value_model_file(path: Path, project_root: Path) -> _TextFileScanResult:
    """Scan HEC-RAS text model files (``.prj``, ``.p##``, ``.u##``, ``.g##``, etc.).

    Raises ``WorkspaceSafetyError`` on active external/absolute path references.
    Inert legacy GeoRAS provenance keys in ``.g##`` files produce advisory warnings.
    External GUI-only export preferences (such as ``DXF Filename`` in ``.prj``)
    are flagged for working-copy quarantine so the source file is never modified.
    """
    try:
        with path.open("r", encoding="utf-8", errors="surrogateescape", newline="") as handle:
            raw_lines = handle.readlines()
    except OSError as exc:
        raise WorkspaceSafetyError(f"Failed to read model file {path.name}: {exc}") from exc

    suffix_cf = path.suffix.casefold()
    is_geom_file = bool(_GEOM_TEXT_EXT_RE.fullmatch(suffix_cf))
    is_prj_file = suffix_cf == ".prj"

    warnings: list[str] = []
    quarantine_lines: list[int] = []
    in_description = False

    for line_no, raw_line in enumerate(raw_lines, start=1):
        stripped = raw_line.strip()
        upper = stripped.upper()
        if upper.startswith("BEGIN DESCRIPTION"):
            in_description = True
            continue
        if upper.startswith("END DESCRIPTION"):
            in_description = False
            continue
        if in_description or "=" not in raw_line:
            continue

        key, value = raw_line.split("=", 1)
        display_key = key.strip()
        key_cf = " ".join(display_key.casefold().split())
        if not key_cf:
            continue

        # Parse HEC-RAS meteorological BC entries: "Met BC=<Category>|<SubKey>=<Value>"
        if key_cf == "met bc" and "|" in value and "=" in value:
            sub_key, sub_val = value.split("=", 1)
            display_key = f"{display_key}={sub_key.strip()}"
            key_cf = " ".join(sub_key.strip().casefold().split())
            value = sub_val

        if is_geom_file and key_cf in _INERT_GEOM_METADATA_KEYS:
            reason = _check_path_reference(value, base_dir=path.parent, project_root=project_root)
            if reason is not None:
                warnings.append(
                    f"Ignored inert legacy GIS metadata path in {path.name}:{line_no} "
                    f"({display_key}): {reason}"
                )
            continue

        if is_prj_file and key_cf in _QUARANTINED_PRJ_EXPORT_KEYS:
            reason = _check_path_reference(value, base_dir=path.parent, project_root=project_root)
            if reason is not None:
                quarantine_lines.append(line_no)
                warnings.append(
                    f"Quarantined external GUI-only export path in working copy "
                    f"{path.name}:{line_no} ({display_key}): {reason}; "
                    "cleared in working copy (source untouched)."
                )
            continue

        if any(marker in key_cf for marker in _NON_PATH_KEY_MARKERS):
            continue
        if not any(marker in key_cf for marker in _PATH_KEY_MARKERS):
            continue

        reason = _check_path_reference(value, base_dir=path.parent, project_root=project_root)
        if reason is not None:
            raise WorkspaceSafetyError(
                f"Unsafe path reference in {path.name}:{line_no} ({display_key}): {reason}"
            )

    return _TextFileScanResult(
        warnings=tuple(warnings),
        quarantine_lines=tuple(quarantine_lines),
    )


def _quarantine_working_copy_file(dst_file: Path, line_numbers: tuple[int, ...]) -> None:
    """Clear quarantined external GUI-only export values in a working-copy file.

    Never called on source files; preserves original line endings and byte content
    of all other lines.
    """
    if not line_numbers:
        return
    if is_link_or_junction(dst_file) or not dst_file.is_file():
        raise WorkspaceError(f"Cannot quarantine missing or linked working-copy file: {dst_file}")

    target_lines = frozenset(line_numbers)
    with dst_file.open("r", encoding="utf-8", errors="surrogateescape", newline="") as handle:
        raw_lines = handle.readlines()

    modified = False
    new_lines: list[str] = []
    for line_no, raw_line in enumerate(raw_lines, start=1):
        if line_no in target_lines and "=" in raw_line:
            if raw_line.endswith("\r\n"):
                body, eol = raw_line[:-2], "\r\n"
            elif raw_line.endswith("\n"):
                body, eol = raw_line[:-1], "\n"
            elif raw_line.endswith("\r"):
                body, eol = raw_line[:-1], "\r"
            else:
                body, eol = raw_line, ""
            key_part, _ = body.split("=", 1)
            new_lines.append(f"{key_part}={eol}")
            modified = True
        else:
            new_lines.append(raw_line)

    if modified:
        with dst_file.open("w", encoding="utf-8", errors="surrogateescape", newline="") as handle:
            handle.writelines(new_lines)


def _format_gib(num_bytes: int) -> str:
    return f"{num_bytes / (1024**3):.2f} GiB"


def _make_unique_dir(parent: Path, prefix: str) -> Path:
    """Create a guaranteed-unique directory under *parent* using ``exist_ok=False``."""
    parent.mkdir(parents=True, exist_ok=True)
    safe_prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", prefix).strip("._-") or "ras"
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    for _ in range(16):
        candidate = parent / f"{safe_prefix}_{stamp}_{uuid.uuid4().hex[:6]}"
        try:
            candidate.mkdir(parents=False, exist_ok=False)
            return candidate
        except FileExistsError:
            continue
    raise WorkspacePreflightError(f"Unable to allocate unique directory under {parent}")


def _rename_with_retries(
    src: Path,
    dst: Path,
    *,
    retries: int = 3,
    retry_delay: float = 0.05,
) -> None:
    last_exc: OSError | None = None
    for attempt in range(max(1, retries)):
        try:
            os.rename(src, dst)
            return
        except OSError as exc:
            last_exc = exc
            if attempt + 1 < retries:
                time.sleep(retry_delay * (attempt + 1))
    assert last_exc is not None
    raise last_exc


class WorkspaceManager:
    """Manages isolated per-worker HEC-RAS workspaces and safe output consolidation."""

    def __init__(self, config: BatchConfig) -> None:
        self._config = config
        self._source_prj = Path(os.path.abspath(str(config.project_prj)))
        self._source_dir = self._source_prj.parent
        self._project_stem = self._source_prj.stem

        self._destination: Path | None = None
        self._run_dir: Path | None = None
        self._prepared = False
        self._closed = False
        self._use_junctions = False

        self._base_root_files: tuple[str, ...] = ()
        self._static_dir_names: tuple[str, ...] = ()
        self._other_dir_names: tuple[str, ...] = ()

        self._state_lock = threading.Lock()
        self._consolidate_lock = threading.Lock()
        self._slot_seq = 0
        self._active_slots: dict[int, _ActiveSlot] = {}
        self._retained_dirs: list[Path] = []
        self._preserved_slots: list[Path] = []
        self._orphan_slots: list[Path] = []

    @property
    def destination(self) -> Path:
        if self._destination is None:
            raise WorkspaceError("WorkspaceManager.prepare() must be called first")
        return self._destination

    @property
    def run_dir(self) -> Path:
        if self._run_dir is None:
            raise WorkspaceError("WorkspaceManager.prepare() must be called first")
        return self._run_dir

    def prepare(self) -> list[str]:
        """Run preflight checks, seed working-copy destination, and create scratch run dir."""
        with self._state_lock:
            if self._prepared:
                raise WorkspaceError("WorkspaceManager.prepare() has already been called")
            if self._closed:
                raise WorkspaceError("WorkspaceManager has already been closed")

        warnings: list[str] = []

        # 1. Refuse IN_PLACE mode so the source model is never touched.
        if self._config.output_mode == OutputMode.IN_PLACE:
            raise WorkspacePreflightError(
                "IN_PLACE output mode is refused by isolated workspaces; "
                "use OutputMode.WORKING_COPY to protect the source project."
            )

        # 2. Validate source project path.
        if is_link_or_junction(self._source_prj) or is_link_or_junction(self._source_dir):
            raise WorkspaceSafetyError(
                f"Refusing symlink or junction source project path: {self._source_prj}"
            )
        if not self._source_prj.is_file() or self._source_prj.suffix.casefold() != ".prj":
            raise WorkspacePreflightError(
                f"Source project file does not exist or is not a .prj file: {self._source_prj}"
            )
        if is_filesystem_root(self._source_dir):
            raise WorkspacePreflightError(
                f"Refusing filesystem root as source project directory: {self._source_dir}"
            )

        # 3. Validate scratch root and destination path (before touching disk).
        scratch_root = Path(os.path.abspath(str(self._config.scratch_root)))
        if is_link_or_junction(scratch_root):
            raise WorkspaceSafetyError(f"Refusing symlink or junction scratch_root: {scratch_root}")
        if scratch_root.exists() and not scratch_root.is_dir():
            raise WorkspacePreflightError(f"scratch_root is not a directory: {scratch_root}")
        if is_filesystem_root(scratch_root):
            raise WorkspacePreflightError(
                f"Refusing filesystem root as scratch_root: {scratch_root}"
            )

        dest_is_explicit = self._config.dest_folder is not None
        dest_preexisted = False
        if dest_is_explicit:
            assert self._config.dest_folder is not None
            dest_path = Path(os.path.abspath(str(self._config.dest_folder)))
            if is_filesystem_root(dest_path):
                raise WorkspacePreflightError(
                    f"Refusing filesystem root as destination: {dest_path}"
                )
            if is_link_or_junction(dest_path):
                raise WorkspaceSafetyError(f"Refusing symlink or junction destination: {dest_path}")
            if dest_path.exists():
                if not dest_path.is_dir():
                    raise WorkspacePreflightError(
                        f"Destination path exists and is not a directory: {dest_path}"
                    )
                with os.scandir(dest_path) as it:
                    if any(True for _ in it):
                        raise WorkspacePreflightError(
                            f"Destination folder already exists and is not empty: {dest_path}"
                        )
                dest_preexisted = True
        else:
            # Preview sibling target for overlap / disk checks before allocation.
            dest_path = self._source_dir.parent / f"{self._source_dir.name}_parallel_preview"

        # 4. Refuse source / destination / scratch overlap.
        if paths_overlap(self._source_dir, scratch_root):
            raise WorkspacePreflightError(
                f"Source directory ({self._source_dir}) and scratch_root ({scratch_root}) overlap."
            )
        if paths_overlap(self._source_dir, dest_path):
            raise WorkspacePreflightError(
                f"Source directory ({self._source_dir}) and destination ({dest_path}) overlap."
            )
        if paths_overlap(dest_path, scratch_root):
            raise WorkspacePreflightError(
                f"Destination ({dest_path}) and scratch_root ({scratch_root}) overlap."
            )

        # 5. Inventory source, reject symlinks/junctions, and scan model files for unsafe paths.
        inventory = self._scan_source_project()
        warnings.extend(inventory.warnings)

        # 6. Cloud-sync and path-length advisory warnings.
        for label, check_path in (
            ("Source", self._source_dir),
            ("Destination", dest_path),
            ("Scratch", scratch_root),
        ):
            marker = detect_cloud_sync_marker(check_path)
            if marker is not None:
                warnings.append(
                    f"{label} path appears to reside in a cloud-synced folder ({marker}): "
                    f"{check_path}. Cloud sync locks may disrupt HEC-RAS I/O."
                )

        # 7. Disk space preflight (optimistic assuming junctions work for static dirs).
        use_junctions_assumed = bool(inventory.static_dir_names)
        warnings.extend(
            self._check_disk_space(
                dest_path=dest_path,
                scratch_root=scratch_root,
                inventory=inventory,
                use_junctions=use_junctions_assumed,
            )
        )

        # 8. Create destination and scratch run directory, then seed working copy.
        created_dest: Path | None = None
        created_dest_children: list[Path] = []
        created_run_dir: Path | None = None
        try:
            if dest_is_explicit:
                if not dest_preexisted:
                    dest_path.mkdir(parents=True, exist_ok=False)
                    created_dest = dest_path
            else:
                dest_path = _make_unique_dir(
                    self._source_dir.parent,
                    f"{self._source_dir.name}_parallel",
                )
                created_dest = dest_path
                # Re-verify allocated sibling does not overlap scratch_root.
                if paths_overlap(dest_path, scratch_root):
                    raise WorkspacePreflightError(
                        f"Allocated destination ({dest_path}) overlaps "
                        f"scratch_root ({scratch_root})."
                    )

            created_run_dir = _make_unique_dir(scratch_root, f"{self._project_stem}_run")

            if len(str(dest_path)) > _LONG_PATH_WARN_CHARS:
                warnings.append(
                    f"Destination path is {len(str(dest_path))} chars; "
                    "deep paths may hit Windows MAX_PATH limits in HEC-RAS."
                )
            if len(str(created_run_dir)) > _LONG_PATH_WARN_CHARS:
                warnings.append(
                    f"Scratch run path is {len(str(created_run_dir))} chars; "
                    "deep paths may hit Windows MAX_PATH limits in HEC-RAS."
                )

            # Seed working-copy destination once from source (never linking workers to source).
            self._seed_destination(dest_path, inventory, created_dest_children)

            # Verify source was not mutated or deleted while copying.
            self._verify_source_unmodified(inventory.snapshot)

            # Probe NTFS junction support from scratch run_dir -> working-copy destination.
            use_junctions = False
            if inventory.static_dir_names:
                probe_target = dest_path / inventory.static_dir_names[0]
                probe_link = created_run_dir / ".junction_probe"
                try:
                    create_junction(probe_target, probe_link)
                except OSError as exc:
                    use_junctions = False
                    warnings.append(
                        "NTFS directory junctions are unavailable between scratch and "
                        f"destination ({exc}); falling back to copying static geospatial folders."
                    )
                    # Re-check disk headroom with full per-worker static dir copies.
                    extra_warnings = self._check_disk_space(
                        dest_path=dest_path,
                        scratch_root=scratch_root,
                        inventory=inventory,
                        use_junctions=False,
                    )
                    for msg in extra_warnings:
                        if msg not in warnings:
                            warnings.append(msg)
                else:
                    use_junctions = True
                finally:
                    if os.path.lexists(probe_link):
                        safe_rmtree(probe_link)

        except BaseException:
            # Roll back only what prepare() created; never touch source or pre-existing user dirs.
            if created_run_dir is not None and os.path.lexists(created_run_dir):
                try:
                    safe_rmtree(created_run_dir)
                except OSError:
                    pass
            if created_dest is not None and os.path.lexists(created_dest):
                try:
                    safe_rmtree(created_dest)
                except OSError:
                    pass
            elif dest_preexisted:
                for child in created_dest_children:
                    if os.path.lexists(child):
                        try:
                            safe_rmtree(child)
                        except OSError:
                            pass
            raise

        with self._state_lock:
            self._destination = dest_path
            self._run_dir = created_run_dir
            self._base_root_files = inventory.base_root_files
            self._static_dir_names = inventory.static_dir_names
            self._other_dir_names = inventory.other_dir_names
            self._use_junctions = use_junctions
            self._prepared = True

        return warnings

    def stage(self, worker_id: int, plan: PlanDescriptor) -> Path:
        """Stage a fresh, isolated per-plan workspace slot and return its ``.prj`` path."""
        _validate_worker_id(worker_id)
        plan_num = _validate_plan_number(plan.plan_number)
        geom_num = _normalize_geom_number(plan.geometry_number)

        with self._state_lock:
            self._require_open()
            assert self._destination is not None and self._run_dir is not None
            dest_dir = self._destination
            run_dir = self._run_dir
            base_root_files = self._base_root_files
            static_dir_names = self._static_dir_names
            other_dir_names = self._other_dir_names
            use_junctions = self._use_junctions

            # Detach any leftover active slot for this worker_id to clean before re-staging.
            previous_slot = self._active_slots.pop(worker_id, None)
            self._slot_seq += 1
            seq = self._slot_seq

        if previous_slot is not None:
            try:
                safe_rmtree(previous_slot.slot_dir)
            except OSError:
                with self._state_lock:
                    self._orphan_slots.append(previous_slot.slot_dir)
                raise

        slot_dir = run_dir / f"worker_{worker_id:02d}_p{plan_num}_{seq:03d}"
        slot_dir.mkdir(parents=False, exist_ok=False)

        try:
            # Copy root model files, target plan geometry HDF/cache, and private DSS copies.
            for filename in base_root_files:
                if _is_skipped_file_name(filename):
                    continue
                file_geom = _geom_cache_number(filename)
                if file_geom is not None and geom_num is not None and file_geom != geom_num:
                    continue
                src_file = dest_dir / filename
                if is_link_or_junction(src_file) or not src_file.is_file():
                    raise WorkspaceError(
                        f"Working-copy base file missing or invalid during staging: {src_file}"
                    )
                shutil.copy2(src_file, slot_dir / filename)

            # Copy non-static subdirectories privately (e.g. DSS subfolders).
            for dirname in other_dir_names:
                safe_copy_dir_no_links(
                    dest_dir / dirname,
                    slot_dir / dirname,
                    skip_file_predicate=_is_skipped_file_name,
                )

            # Link or copy pure static geospatial directories from working-copy destination
            # (NEVER directly from the source project directory).
            for dirname in static_dir_names:
                dest_static = dest_dir / dirname
                worker_static = slot_dir / dirname
                if use_junctions:
                    try:
                        create_junction(dest_static, worker_static)
                    except OSError:
                        safe_copy_dir_no_links(
                            dest_static,
                            worker_static,
                            skip_file_predicate=_is_skipped_file_name,
                        )
                else:
                    safe_copy_dir_no_links(
                        dest_static,
                        worker_static,
                        skip_file_predicate=_is_skipped_file_name,
                    )

            staged_prj = slot_dir / self._source_prj.name
            if not staged_prj.is_file() or is_link_or_junction(staged_prj):
                raise WorkspaceError(f"Staged .prj file missing in worker slot: {staged_prj}")
        except BaseException:
            try:
                safe_rmtree(slot_dir)
            except OSError:
                with self._state_lock:
                    self._orphan_slots.append(slot_dir)
            raise

        with self._state_lock:
            self._active_slots[worker_id] = _ActiveSlot(slot_dir=slot_dir, plan_number=plan_num)

        return staged_prj

    def consolidate(self, worker_id: int, plan: PlanDescriptor) -> Path:
        """Atomically copy verified plan outputs from worker slot to destination.

        Returns the verified destination ``.p##.hdf`` path. Never overwrites
        shared model files or ``.dss`` databases.
        """
        _validate_worker_id(worker_id)
        plan_num = _validate_plan_number(plan.plan_number)

        with self._state_lock:
            self._require_prepared()
            assert self._destination is not None
            dest_dir = self._destination
            slot = self._active_slots.get(worker_id)

        if slot is None:
            raise WorkspaceConsolidationError(
                f"No active staged workspace for worker {worker_id} (plan p{plan_num})"
            )
        if slot.plan_number != plan_num:
            raise WorkspaceConsolidationError(
                f"Worker {worker_id} is staged for plan p{slot.plan_number}, "
                f"cannot consolidate plan p{plan_num}"
            )

        staged_hdf = slot.slot_dir / f"{self._project_stem}.p{plan_num}.hdf"
        if is_link_or_junction(staged_hdf) or not staged_hdf.is_file():
            raise WorkspaceConsolidationError(
                f"Verified output HDF not found in worker slot: {staged_hdf}"
            )
        if staged_hdf.stat().st_size <= 0:
            raise WorkspaceConsolidationError(
                f"Output HDF is empty (0 bytes) in worker slot: {staged_hdf}"
            )

        aux_files = self._collect_plan_output_files(slot.slot_dir, plan_num)
        expected_sha = file_digest(staged_hdf) if self._config.compute_sha256 else None
        dest_hdf = dest_dir / staged_hdf.name

        with self._consolidate_lock:
            try:
                atomic_copy_file(staged_hdf, dest_hdf)
                if expected_sha is not None:
                    actual_sha = file_digest(dest_hdf)
                    if actual_sha != expected_sha:
                        raise WorkspaceConsolidationError(
                            f"SHA-256 verification failed after copying {dest_hdf.name}"
                        )

                for aux_src in aux_files:
                    atomic_copy_file(aux_src, dest_dir / aux_src.name)
            except WorkspaceConsolidationError:
                raise
            except OSError as exc:
                raise WorkspaceConsolidationError(
                    f"Atomic consolidation failed for plan p{plan_num}: {exc}"
                ) from exc

        return dest_hdf

    def retain(self, worker_id: int, plan: PlanDescriptor) -> Path:
        """Move a failed worker slot into ``<run_dir>/_failed_workers/``.

        If moving the slot fails, the slot is detached from active reuse and
        preserved intact on disk before re-raising.
        """
        _validate_worker_id(worker_id)
        plan_num = _validate_plan_number(plan.plan_number)

        with self._state_lock:
            self._require_prepared()
            assert self._run_dir is not None
            run_dir = self._run_dir
            slot = self._active_slots.pop(worker_id, None)
            self._slot_seq += 1
            seq = self._slot_seq

        if slot is None:
            raise WorkspaceError(
                f"No active workspace slot to retain for worker {worker_id} (plan p{plan_num})"
            )
        if not os.path.lexists(slot.slot_dir):
            raise WorkspaceError(
                f"Worker {worker_id} slot directory no longer exists: {slot.slot_dir}"
            )

        failed_root = run_dir / "_failed_workers"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target_dir = failed_root / f"p{plan_num}_worker_{worker_id:02d}_{stamp}_{seq:03d}"

        try:
            failed_root.mkdir(parents=True, exist_ok=True)
            _rename_with_retries(slot.slot_dir, target_dir)
        except OSError as exc:
            # Preserve the slot in place on disk and retire it from cleanup/overwrite.
            with self._state_lock:
                self._preserved_slots.append(slot.slot_dir)
            raise WorkspaceError(
                f"Failed to move worker {worker_id} slot {slot.slot_dir} "
                f"to {target_dir}; original slot preserved on disk: {exc}"
            ) from exc

        with self._state_lock:
            self._retained_dirs.append(target_dir)

        return target_dir

    def cleanup(self, worker_id: int) -> None:
        """Safely remove just *worker_id*'s active staged slot."""
        _validate_worker_id(worker_id)
        with self._state_lock:
            slot = self._active_slots.pop(worker_id, None)

        if slot is None:
            return

        try:
            safe_rmtree(slot.slot_dir)
        except OSError:
            with self._state_lock:
                self._orphan_slots.append(slot.slot_dir)
            raise

    def close(self) -> None:
        """Remove already-emptied orphan slots and scratch run dir via ``os.rmdir`` only.

        Never scans directories, never deletes files recursively, and never touches
        active, retained, or preserved slots.
        """
        with self._state_lock:
            self._closed = True
            run_dir = self._run_dir
            orphan_slots = list(dict.fromkeys(self._orphan_slots))
            protected_slots = (
                {slot.slot_dir for slot in self._active_slots.values()}
                | set(self._preserved_slots)
                | set(self._retained_dirs)
            )
            has_non_orphan_holders = bool(
                self._active_slots or self._preserved_slots or self._retained_dirs
            )

        if run_dir is None or not os.path.lexists(run_dir):
            return

        remaining_orphans: list[Path] = []
        for slot_dir in orphan_slots:
            if not os.path.lexists(slot_dir):
                continue
            if (
                slot_dir in protected_slots
                or slot_dir.parent != run_dir
                or is_link_or_junction(slot_dir)
                or not os.path.isdir(slot_dir)
            ):
                remaining_orphans.append(slot_dir)
                continue
            if not rmdir_empty_with_retries(
                slot_dir,
                retries=_CLOSE_RMDIR_RETRIES,
                retry_delay=_CLOSE_RMDIR_RETRY_DELAY,
            ):
                remaining_orphans.append(slot_dir)

        with self._state_lock:
            snapshot_set = set(orphan_slots)
            concurrent_additions = [p for p in self._orphan_slots if p not in snapshot_set]
            self._orphan_slots = remaining_orphans + concurrent_additions
            has_blockers = (
                has_non_orphan_holders
                or bool(self._orphan_slots)
                or bool(self._active_slots or self._preserved_slots or self._retained_dirs)
            )

        failed_root = run_dir / "_failed_workers"
        if failed_root.is_dir() and not is_link_or_junction(failed_root):
            try:
                os.rmdir(failed_root)
            except OSError:
                pass

        if has_blockers:
            try:
                os.rmdir(run_dir)
            except OSError:
                # Non-empty (retained failures, preserved slots, or orphan work): leave intact.
                pass
        else:
            rmdir_empty_with_retries(
                run_dir,
                retries=_CLOSE_RMDIR_RETRIES,
                retry_delay=_CLOSE_RMDIR_RETRY_DELAY,
            )

    # ------------------------------------------------------------------
    # Internal preflight & seeding helpers
    # ------------------------------------------------------------------

    def _require_prepared(self) -> None:
        if not self._prepared or self._destination is None or self._run_dir is None:
            raise WorkspaceError("WorkspaceManager.prepare() must be called first")

    def _require_open(self) -> None:
        self._require_prepared()
        if self._closed:
            raise WorkspaceError("WorkspaceManager has already been closed")

    def _scan_source_project(self) -> _SourceInventory:
        """Walk source once: reject links, classify dirs/files, scan model paths, snapshot."""
        base_root_files: list[str] = []
        static_dir_names: list[str] = []
        other_dir_names: list[str] = []
        base_copied_bytes = 0
        static_dirs_bytes = 0
        max_existing_plan_hdf = 0
        max_geom_hdf = 0
        snapshot: dict[str, tuple[int, int]] = {}
        warnings: list[str] = []
        quarantine_files: dict[str, tuple[int, ...]] = {}

        with os.scandir(self._source_dir) as it:
            top_entries = sorted(it, key=lambda e: e.name.casefold())

        for entry in top_entries:
            child = Path(entry.path)
            if is_link_or_junction(child):
                raise WorkspaceSafetyError(
                    f"Refusing symlink or NTFS junction inside source project: {child}"
                )

            if entry.is_file(follow_symlinks=False):
                st = entry.stat(follow_symlinks=False)
                snapshot[entry.name] = (st.st_size, st.st_mtime_ns)
                name_cf = entry.name.casefold()

                if re.search(r"\.p\d{2}\.hdf$", name_cf):
                    max_existing_plan_hdf = max(max_existing_plan_hdf, st.st_size)

                if _MODEL_TEXT_EXT_RE.fullmatch(child.suffix):
                    if child.suffix.casefold() == ".rasmap":
                        warnings.extend(_scan_rasmap_file(child, self._source_dir))
                    else:
                        scan_result = _scan_key_value_model_file(child, self._source_dir)
                        warnings.extend(scan_result.warnings)
                        if scan_result.quarantine_lines and not _is_skipped_file_name(entry.name):
                            quarantine_files[entry.name] = scan_result.quarantine_lines

                if _is_skipped_file_name(entry.name):
                    continue

                base_root_files.append(entry.name)
                base_copied_bytes += st.st_size
                if re.search(r"\.g\d{2}\.hdf$", name_cf):
                    max_geom_hdf = max(max_geom_hdf, st.st_size)

            elif entry.is_dir(follow_symlinks=False):
                dir_bytes, is_pure_static, dir_warnings = self._inspect_subdir(
                    child,
                    rel_prefix=entry.name,
                    depth=1,
                    snapshot=snapshot,
                    quarantine_files=quarantine_files,
                )
                warnings.extend(dir_warnings)
                if is_pure_static:
                    static_dir_names.append(entry.name)
                    static_dirs_bytes += dir_bytes
                else:
                    other_dir_names.append(entry.name)
                    base_copied_bytes += dir_bytes

        estimated_output_hdf = max(max_existing_plan_hdf, max_geom_hdf, base_copied_bytes, 1)
        return _SourceInventory(
            base_root_files=tuple(base_root_files),
            static_dir_names=tuple(static_dir_names),
            other_dir_names=tuple(other_dir_names),
            base_copied_bytes=base_copied_bytes,
            static_dirs_bytes=static_dirs_bytes,
            estimated_output_hdf_bytes=estimated_output_hdf,
            snapshot=snapshot,
            warnings=tuple(warnings),
            quarantine_files=quarantine_files,
        )

    def _inspect_subdir(
        self,
        root_subdir: Path,
        *,
        rel_prefix: str,
        depth: int,
        snapshot: dict[str, tuple[int, int]],
        quarantine_files: dict[str, tuple[int, ...]],
    ) -> tuple[int, bool, list[str]]:
        """Recursively inspect a top-level subdir without following links.

        Returns ``(copied_bytes, is_pure_static, warnings)``.
        """
        has_non_static_file = False
        has_geo_asset = False
        total_copied_bytes = 0
        warnings: list[str] = []

        def _walk(cur_dir: Path, cur_rel: str, cur_depth: int) -> None:
            nonlocal has_non_static_file, has_geo_asset, total_copied_bytes
            if cur_depth > _MAX_SCAN_DEPTH:
                raise WorkspaceSafetyError(
                    f"Directory nesting exceeds safety limit ({_MAX_SCAN_DEPTH}): {cur_dir}"
                )
            with os.scandir(cur_dir) as it:
                entries = sorted(it, key=lambda e: e.name.casefold())

            for entry in entries:
                child = Path(entry.path)
                rel_path = f"{cur_rel}/{entry.name}"
                if is_link_or_junction(child):
                    raise WorkspaceSafetyError(
                        f"Refusing nested symlink or NTFS junction inside source project: {child}"
                    )
                if entry.is_dir(follow_symlinks=False):
                    _walk(child, rel_path, cur_depth + 1)
                elif entry.is_file(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    snapshot[rel_path] = (st.st_size, st.st_mtime_ns)
                    name_cf = entry.name.casefold()
                    suffix_cf = child.suffix.casefold()

                    if _NON_STATIC_FILE_RE.search(name_cf) or _is_hecras_prj_file(child):
                        has_non_static_file = True
                    if suffix_cf in _GEOSPATIAL_ASSET_EXTS and not re.search(
                        r"\.[pg]\d{2}\.hdf$", name_cf
                    ):
                        has_geo_asset = True

                    if _MODEL_TEXT_EXT_RE.fullmatch(suffix_cf) and (
                        suffix_cf != ".prj" or _is_hecras_prj_file(child)
                    ):
                        if suffix_cf == ".rasmap":
                            warnings.extend(_scan_rasmap_file(child, self._source_dir))
                        else:
                            scan_result = _scan_key_value_model_file(child, self._source_dir)
                            warnings.extend(scan_result.warnings)
                            if scan_result.quarantine_lines and not _is_skipped_file_name(
                                entry.name
                            ):
                                quarantine_files[rel_path] = scan_result.quarantine_lines

                    if not _is_skipped_file_name(entry.name):
                        total_copied_bytes += st.st_size

        _walk(root_subdir, rel_prefix, depth)

        top_name_cf = root_subdir.name.casefold()
        is_pure_static = (not has_non_static_file) and (
            top_name_cf in _KNOWN_STATIC_DIR_NAMES or has_geo_asset
        )
        return total_copied_bytes, is_pure_static, warnings

    def _check_disk_space(
        self,
        *,
        dest_path: Path,
        scratch_root: Path,
        inventory: _SourceInventory,
        use_junctions: bool,
    ) -> list[str]:
        """Validate free space on destination and scratch volumes."""
        warnings: list[str] = []
        plan_count = max(1, len(self._config.selected_plans))

        dest_needed = (
            inventory.base_copied_bytes
            + inventory.static_dirs_bytes
            + plan_count * inventory.estimated_output_hdf_bytes
        )
        per_worker_copy = inventory.base_copied_bytes + (
            0 if use_junctions else inventory.static_dirs_bytes
        )
        scratch_needed = self._config.max_workers * (
            per_worker_copy + inventory.estimated_output_hdf_bytes
        )

        # Group by volume so same-drive dest + scratch share a combined budget.
        vol_requests: dict[str, tuple[Path, int, list[str]]] = {}
        for label, target, needed in (
            ("destination", dest_path, dest_needed),
            ("scratch", scratch_root, scratch_needed),
        ):
            vkey = volume_key(target)
            anchor = nearest_existing_ancestor(target)
            if vkey in vol_requests:
                prev_anchor, prev_bytes, labels = vol_requests[vkey]
                labels.append(label)
                vol_requests[vkey] = (prev_anchor, prev_bytes + needed, labels)
            else:
                vol_requests[vkey] = (anchor, needed, [label])

        for vkey, (anchor, estimated_bytes, labels) in vol_requests.items():
            free_bytes = shutil.disk_usage(anchor).free
            required_bytes = int(estimated_bytes * _DISK_HEADROOM_FACTOR)
            label_desc = " + ".join(labels)
            if free_bytes < required_bytes:
                raise WorkspacePreflightError(
                    f"Insufficient disk space on volume {vkey} ({label_desc}): "
                    f"{_format_gib(free_bytes)} free, require at least "
                    f"{_format_gib(required_bytes)} "
                    f"(1.25x estimated {_format_gib(estimated_bytes)})."
                )
            remaining_after = free_bytes - estimated_bytes
            if remaining_after < _LOW_DISK_MARGIN_BYTES:
                warnings.append(
                    f"Low disk margin on volume {vkey} ({label_desc}): "
                    f"{_format_gib(free_bytes)} free, estimated usage "
                    f"{_format_gib(estimated_bytes)} leaves less than 5.00 GiB margin."
                )

        return warnings

    def _seed_destination(
        self,
        dest_dir: Path,
        inventory: _SourceInventory,
        created_children: list[Path],
    ) -> None:
        """Copy source model files and static dirs once into working-copy destination."""
        for filename in inventory.base_root_files:
            src_file = self._source_dir / filename
            if is_link_or_junction(src_file) or not src_file.is_file():
                raise WorkspaceError(
                    f"Source file changed or vanished during workspace preparation: {src_file}"
                )
            dst_file = dest_dir / filename
            shutil.copy2(src_file, dst_file)
            created_children.append(dst_file)

        for dirname in (*inventory.static_dir_names, *inventory.other_dir_names):
            src_sub = self._source_dir / dirname
            dst_sub = dest_dir / dirname
            created_children.append(dst_sub)
            safe_copy_dir_no_links(
                src_sub,
                dst_sub,
                skip_file_predicate=_is_skipped_file_name,
            )

        for rel_path, line_numbers in inventory.quarantine_files.items():
            dst_file = dest_dir / Path(*rel_path.split("/"))
            if not is_same_or_subpath(dst_file, dest_dir) or is_same_or_subpath(
                dst_file, self._source_dir
            ):
                raise WorkspaceSafetyError(
                    f"Refusing to quarantine file outside working-copy destination: {dst_file}"
                )
            _quarantine_working_copy_file(dst_file, line_numbers)

    def _verify_source_unmodified(self, expected_snapshot: dict[str, tuple[int, int]]) -> None:
        """Guard against concurrent source mutation or deletion during ``prepare()``."""
        if not self._source_dir.is_dir() or not self._source_prj.is_file():
            raise WorkspaceError(
                f"Source project was deleted during workspace preparation: {self._source_dir}"
            )
        actual: dict[str, tuple[int, int]] = {}

        def _collect(cur_dir: Path, rel_prefix: str) -> None:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    child = Path(entry.path)
                    rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                    if is_link_or_junction(child):
                        raise WorkspaceSafetyError(
                            f"Symlink or junction appeared in source during preparation: {child}"
                        )
                    if entry.is_dir(follow_symlinks=False):
                        _collect(child, rel)
                    elif entry.is_file(follow_symlinks=False):
                        st = entry.stat(follow_symlinks=False)
                        actual[rel] = (st.st_size, st.st_mtime_ns)

        _collect(self._source_dir, "")
        if actual != expected_snapshot:
            raise WorkspaceError(
                "Source project directory was modified during workspace preparation; "
                "aborting to guarantee a consistent working copy."
            )

    def _collect_plan_output_files(self, slot_dir: Path, plan_num: str) -> list[Path]:
        """Return optional plan-specific non-DSS output files to consolidate."""
        stem_cf = self._project_stem.casefold()
        allowed_names_cf = {
            f"{stem_cf}.bco{plan_num}",
            f"{stem_cf}.o{plan_num}",
            f"{stem_cf}.ic.o{plan_num}",
            f"{stem_cf}.p{plan_num}.log",
            f"{stem_cf}.p{plan_num}.blf",
            f"{stem_cf}.p{plan_num}.txt",
            f"{stem_cf}.p{plan_num}.comp_msgs.txt",
            f"{stem_cf}.p{plan_num}.computemsgs.txt",
        }
        collected: list[Path] = []
        with os.scandir(slot_dir) as it:
            for entry in sorted(it, key=lambda e: e.name.casefold()):
                name_cf = entry.name.casefold()
                if name_cf not in allowed_names_cf:
                    continue
                # Never consolidate DSS files or links.
                if name_cf.endswith(".dss"):
                    continue
                child = Path(entry.path)
                if is_link_or_junction(child) or not entry.is_file(follow_symlinks=False):
                    continue
                collected.append(child)
        return collected
