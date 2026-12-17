"""Isolated worker workspace staging, NTFS junctions, and atomic consolidation.

``WorkspaceManager`` protects the source HEC-RAS model by:

1. Validating paths, disk headroom, symlinks/junctions, and model-file path
   references during ``prepare()``.
2. Seeding an independent model copy, including prior results only when used
   as inputs. In-place runs keep the seed entirely in scratch.
3. Staging each scheduled plan into its own fresh worker slot under a unique
   scratch run directory, using private copies of model/geometry/DSS files and
   NTFS directory junctions to the staged copy of pure static geospatial
   folders (with automatic copy fallback). Remote slots use copies only.
4. Atomically consolidating verified plan-specific outputs back to the
   destination under a lock without overwriting protected model inputs.
5. Safely retaining failed slots under ``_failed_workers`` (preserving slots in
   place if retention fails) and removing worker junctions via ``os.rmdir`` so
   junction targets and the source project are never mutated or deleted.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PureWindowsPath

from ras_parallel_runner.engine import _file_use, project_loader
from ras_parallel_runner.engine._copyback import (
    ModelReferences,
    check_output_path,
    check_unlinked,
    geometry_associations,
    relative_reference,
)
from ras_parallel_runner.engine._workspace_fs import (
    _DEFAULT_RMTREE_SHARING_LOCK_RETRIES,
    MapperTerrain,
    _replace_temp_file,
    _unlink_temp_file,
    atomic_copy_file,
    create_junction,
    detect_cloud_sync_marker,
    file_digest,
    is_filesystem_root,
    is_link_or_junction,
    is_same_or_subpath,
    nearest_existing_ancestor,
    normalized_real_path,
    paths_overlap,
    rmdir_empty_with_retries,
    safe_copy_dir_no_links,
    safe_rmtree,
    volume_key,
)
from ras_parallel_runner.engine.external_inputs import ExternalInputs
from ras_parallel_runner.models.config import BatchConfig, OutputMode
from ras_parallel_runner.models.plan import PlanDescriptor

logger = logging.getLogger(__name__)

_DISK_HEADROOM_FACTOR = 1.25
_LOW_DISK_MARGIN_BYTES = 5 * 1024**3  # 5 GiB warning threshold
_MAX_SCAN_DEPTH = 64
_LONG_PATH_WARN_CHARS = 180
_STAGED_PATH_WARN_CHARS = 220
_CLOSE_RMDIR_RETRIES = 10
_CLOSE_RMDIR_RETRY_DELAY = 0.05

_PLAN_NUM_RE = re.compile(r"^\d{2}$")
_SHORT_RAS_ID_RE = re.compile(r"^[pguqfs]\d{2}$", re.IGNORECASE)
_RUNNER_DIRS = frozenset({"_dss_outputs", "_failed_workers", "_pending_copyback"})
_RUNNER_FILES = frozenset({"run_manifest.json", "run_manifest.csv", "run_summary.csv"})

# HEC-RAS model text files inspected for unsafe external/absolute paths.
_MODEL_TEXT_EXT_RE = re.compile(r"^\.(prj|rasmap|[pgufqs]\d{2})$", re.IGNORECASE)

# Plan-specific output files skipped when seeding working copy / worker slots.
_RESTART_OUTPUT_RE = re.compile(
    r"(?P<stem>.+)\.p(?P<plan>[0-9]{2})"
    r"(?:\.[0-9]{1,2}(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[0-9]{4} [0-9]{4})?"
    r"\.rst",
    re.IGNORECASE,
)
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
    r"|\.rst$"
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

_OBSERVED_SERIES_KEY = "observed time series"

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


class CopybackConflict(WorkspacePreflightError):
    """A project file is in use or cannot be replaced in place."""


class WorkspaceSafetyError(WorkspacePreflightError):
    """Raised when unsafe links, recursion, or external path escapes are found."""


class WorkspaceConsolidationError(WorkspaceError):
    """Raised when consolidating verified worker outputs back to destination fails."""


def _require_replaceable(targets: set[Path], *, wait: bool) -> None:
    """Allow the usual transient sharing-lock grace period during publication only."""
    attempts = _DEFAULT_RMTREE_SHARING_LOCK_RETRIES if wait else 1
    for attempt in range(attempts):
        locked: list[Path] = []
        errors: list[str] = []
        for target in sorted(targets):
            try:
                if project_loader._is_file_write_locked(target):
                    locked.append(target)
            except OSError as exc:
                errors.append(f"{target} — {exc.strerror or exc}")
        if errors or not locked:
            break
        if attempt + 1 < attempts:
            time.sleep(0.05 * (attempt + 1))

    if locked:
        errors.extend(f"{path} — write-locked or blocked from replacement" for path in locked)
        apps = _file_use.locking_applications(locked)
        if apps:
            errors.append(f"Applications using these files: {', '.join(apps)}")
    if errors:
        raise CopybackConflict("Cannot replace selected outputs:\n" + "\n".join(errors))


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
    snapshot: dict[str, _FileState]
    warnings: tuple[str, ...]
    quarantine_files: dict[str, tuple[int, ...]]


@dataclass(frozen=True)
class _ActiveSlot:
    """Tracks a currently staged worker slot."""

    slot_dir: Path
    plan_number: str
    geometry_number: str | None
    static_links: frozenset[str]


_FileState = tuple[int, int, int, int, int]
_Artifact = tuple[Path, Path]  # Staged file and destination-relative path.


@dataclass
class _PlanOutputs:
    auxiliary: list[_Artifact]
    embedded_pair: tuple[_Artifact, _Artifact] | None = None


def _file_state(st: os.stat_result) -> _FileState:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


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
    if name_cf in _RUNNER_FILES:
        return True
    if ".rasrunner." in name_cf and name_cf.endswith(".tmp"):
        return True
    if any(name_cf.endswith(sfx) for sfx in _SKIP_TEMP_SUFFIXES):
        return True
    return bool(_RESTART_OUTPUT_RE.fullmatch(name_cf) or _PLAN_OUTPUT_FILE_RE.search(name_cf))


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
    # DSS record fields are excluded by key, never by the number of slashes:
    # a deep absolute filename can look just like a DSS record.
    if _SHORT_RAS_ID_RE.fullmatch(cleaned):
        return None
    if cleaned.startswith("\\\\") or cleaned.startswith("//"):
        return f"unsafe UNC/network path {cleaned!r}"
    ref = PureWindowsPath(cleaned)
    if ref.drive:
        return f"unsafe drive path {cleaned!r}"
    if ref.root:
        return f"unsafe root-relative path {cleaned!r}"
    if any(":" in part or (part != ".." and part.endswith((" ", "."))) for part in ref.parts):
        return f"unsafe Windows path component in {cleaned!r}"

    # Resolve relative to the *copy*, whose root will have a different name.
    # Even ../OriginalModel/file leaves the worker slot when staged.
    relative = base_dir.relative_to(project_root).joinpath(*ref.parts)
    normalized = Path(os.path.normpath(relative))
    if ".." in normalized.parts or not is_same_or_subpath(project_root / normalized, project_root):
        return f"external relative path escape {cleaned!r}"
    return None


def _record_writable_dir(
    key: str, value: str, path: Path, project_root: Path, private_dirs: set[str]
) -> None:
    """A planned output makes a directory non-static even before the file exists."""
    ref = value.strip().strip("\"'").strip()
    if not ref or ref.lower().startswith(("http://", "https://")):
        return
    is_output = "output" in key or "export" in key or key == "resultsfolder"
    if not (
        is_output
        or key == _OBSERVED_SERIES_KEY
        or "dss" in key
        or ref.casefold().endswith(".dss")
    ):
        return
    relative = path.parent.relative_to(project_root).joinpath(*PureWindowsPath(ref).parts)
    parts = Path(os.path.normpath(relative)).parts
    if parts:
        private_dirs.add(parts[0].casefold())


def _scan_rasmap_file(
    path: Path,
    project_root: Path,
    private_dirs: set[str],
    references: ModelReferences,
    external: ExternalInputs | None,
) -> list[str]:
    """Scan a ``.rasmap`` XML file for unsafe external/absolute path references.

    Returns non-fatal warnings; raises ``WorkspaceSafetyError`` on unsafe paths.
    """
    warnings: list[str] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise WorkspaceSafetyError(f"Failed to read model file {path.name}: {exc}") from exc

    pairs: list[tuple[str, str, str]] = []
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        warnings.append(
            f"Could not parse {path.name} as strict XML; "
            "scanned path attributes with fallback parser."
        )
        for attr_name, attr_val in _RASMAP_ATTR_FALLBACK_RE.findall(text):
            pairs.append((attr_name, attr_val, ""))
    else:
        sections = {
            node: section.tag.rsplit("}", 1)[-1].casefold()
            for section in root for node in section.iter()
        }
        for elem in root.iter():
            for attr_name, attr_val in elem.attrib.items():
                if attr_name.casefold() in _RASMAP_PATH_ATTRS:
                    pairs.append((attr_name, attr_val, sections.get(elem, "")))

    for attr_name, attr_val, section in pairs:
        reason = _check_path_reference(attr_val, base_dir=path.parent, project_root=project_root)
        if reason is not None:
            if (
                attr_name.casefold() in {"filename", "terrainfile"}
                and external is not None
                and external.accept(path, attr_name, attr_val)
            ):
                continue
            raise WorkspaceSafetyError(
                f"Unsafe path reference in {path.name} ({attr_name}): {reason}"
            )
        _record_writable_dir(attr_name.casefold(), attr_val, path, project_root, private_dirs)
        # Mapper indexes generated results in the project's own .rasmap. That
        # display link alone does not turn a plan output into a model input.
        kind = {"results": "p", "geometries": "g"}.get(section)
        if kind and attr_name.casefold() == "filename":
            relative = relative_reference(path, project_root, attr_val)
            if relative and re.fullmatch(
                rf"{re.escape(references.project_stem)}\.{kind}[0-9]{{2}}\.hdf",
                relative.as_posix(), re.IGNORECASE,
            ):
                continue
        references.record(path, attr_name.casefold(), attr_val)
    return warnings


def _scan_key_value_model_file(
    path: Path,
    project_root: Path,
    private_dirs: set[str],
    references: ModelReferences,
    external: ExternalInputs | None,
) -> _TextFileScanResult:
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
    prior = None
    if re.fullmatch(r"\.u\d{2}", suffix_cf):
        flow = project_loader._extract_dss_and_restart_refs(path)
        # Active boundaries can implicitly use the project DSS.
        for value in flow.active_dss:
            references.record(path, "dss file", value)
        if flow.prior_ws:
            prior = relative_reference(path, project_root, flow.prior_ws)
            if prior is not None:
                references.prior_solutions[path] = project_loader.prior_ws_candidates(prior)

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
        display_key = key.strip().lstrip("\ufeff")
        key_cf = " ".join(display_key.casefold().split())
        if not key_cf:
            continue

        if key_cf == _OBSERVED_SERIES_KEY and "|" in value:
            # The category and wrapper describe the series; only the field names a file.
            category, _, field = value.partition("|")
            sub_key, separator, sub_val = field.partition("=")
            if (
                not separator
                or not category.strip()
                or "=" in category
                or not sub_key.strip()
                or "|" in sub_key
            ):
                raise WorkspaceSafetyError(
                    f"Malformed observed time series in {path.name}:{line_no} "
                    f"({display_key}): {value.strip()!r}"
                )
            display_key = f"{display_key}={category.strip()}|{sub_key.strip()}"
            field_key = " ".join(sub_key.casefold().split())
            if "file" not in field_key and any(
                marker in field_key for marker in _NON_PATH_KEY_MARKERS
            ):
                continue
            if not any(marker in field_key for marker in _PATH_KEY_MARKERS):
                continue
            # Keep the wrapper key so observed files are always classified as inputs.
            value = sub_val
            filename = value.strip().strip("\"'").strip()
            if filename.casefold().startswith(("http://", "https://")):
                raise WorkspaceSafetyError(
                    f"Unsafe path reference in {path.name}:{line_no} ({display_key}): "
                    f"observed series requires a local file, got {filename!r}"
                )
        # Meteorological BC keys retain their category for external input matching.
        elif key_cf == "met bc" and "|" in value and "=" in value:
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
            if external is not None and external.accept(path, key_cf, value):
                continue
            raise WorkspaceSafetyError(
                f"Unsafe path reference in {path.name}:{line_no} ({display_key}): {reason}"
            )
        _record_writable_dir(key_cf, value, path, project_root, private_dirs)
        if (
            key_cf == "prior ws filename" and prior is not None
            and relative_reference(path, project_root, value) == prior
            and re.search(r"\.(?:p\d{2}\.hdf|o\d{2})$", prior.name, re.IGNORECASE)
        ):
            # The immutable seed protects both direct and implicit prior results.
            # Only in-place publication would replace the input in the source.
            continue
        references.record(path, key_cf, value)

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


def _has_dir_entries(path: Path) -> bool:
    """Return True only when *path* is a readable non-link directory with entries."""
    try:
        if is_link_or_junction(path):
            return False
        with os.scandir(path) as it:
            return next(it, None) is not None
    except OSError:
        return False


class WorkspaceManager:
    """Manages isolated per-worker HEC-RAS workspaces and safe output consolidation."""

    def __init__(self, config: BatchConfig) -> None:
        self._config = config
        self._source_prj = Path(os.path.abspath(str(config.project_prj)))
        self._source_dir = self._source_prj.parent
        self._project_stem = self._source_prj.stem
        self._in_place = config.output_mode == OutputMode.IN_PLACE
        self._selected = frozenset(_validate_plan_number(plan) for plan in config.selected_plans)
        self._external_inputs = ExternalInputs(self._source_dir)
        self._import_external = self._external_inputs if config.import_external_inputs else None
        self._references = ModelReferences(self._source_dir, self._project_stem)
        self.terrain_inputs: frozenset[Path] = frozenset()
        self.mapper_terrain: MapperTerrain | None = None
        self.prior_inputs: dict[Path, frozenset[Path]] = {}
        self._prior_result_names: set[str] = set()

        self._destination: Path | None = None
        self._run_dir: Path | None = None
        self._seed_dir: Path | None = None
        self._source_snapshot: dict[str, _FileState] = {}
        self._source_names: dict[str, str] = {}
        self._excluded_dss: set[str] = set()
        self._dss_routes: dict[str, list[tuple[Path, Path]]] = {}
        self._inventory: _SourceInventory | None = None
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
        self._parked_slots: dict[int, _ActiveSlot] = {}
        self._retained_dirs: list[Path] = []
        self._preserved_slots: list[Path] = []
        self._orphan_slots: list[Path] = []
        self.cleanup_warnings: list[str] = []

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

    @property
    def manifest_dir(self) -> Path:
        return self.run_dir if self._in_place else self.destination

    def inspect_source(self) -> None:
        """Validate and inventory the source without allocating destination or scratch space."""
        with self._state_lock:
            if self._prepared:
                raise WorkspaceError("WorkspaceManager.prepare() has already been called")
            if self._closed:
                raise WorkspaceError("WorkspaceManager has already been closed")
            if self._inventory is not None:
                return

        if self._in_place and self._config.in_place_confirmed is not True:
            raise WorkspacePreflightError(
                "IN_PLACE output mode requires explicit per-run confirmation."
            )

        # 2. Validate source project path.
        try:
            check_unlinked(self._source_prj)
        except OSError as exc:
            raise WorkspaceSafetyError(str(exc)) from exc
        if not self._source_prj.is_file() or self._source_prj.suffix.casefold() != ".prj":
            raise WorkspacePreflightError(
                f"Source project file does not exist or is not a .prj file: {self._source_prj}"
            )
        if is_filesystem_root(self._source_dir):
            raise WorkspacePreflightError(
                f"Refusing filesystem root as source project directory: {self._source_dir}"
            )
        self._inventory = self._scan_source_project()

    def prepare(self, runnable: frozenset[str] | None = None) -> list[str]:
        """Materialize a validated snapshot for just the plans that will run."""
        self.inspect_source()
        assert self._inventory is not None
        inventory = self._inventory
        self._inventory = None
        warnings = list(inventory.warnings)
        if runnable is not None:
            if not runnable.issubset(self._selected):
                raise WorkspaceSafetyError("Runnable plans must belong to the selected batch.")
            self._selected = runnable

        # Validate scratch root and destination path before touching disk.
        scratch_root = Path(os.path.abspath(str(self._config.scratch_root)))
        try:
            check_unlinked(scratch_root)
        except OSError as exc:
            raise WorkspaceSafetyError(str(exc)) from exc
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
            try:
                check_unlinked(dest_path)
            except OSError as exc:
                raise WorkspaceSafetyError(str(exc)) from exc
            if dest_path.exists() and not self._in_place:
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
        elif not self._in_place:
            # Preview sibling target for overlap / disk checks before allocation.
            dest_path = self._source_dir.parent / f"{self._source_dir.name}_parallel_preview"
        else:
            dest_path = self._source_dir

        if self._in_place and dest_path != self._source_dir:
            raise WorkspacePreflightError(
                "IN_PLACE destination must be the project's parent folder."
            )

        # 4. Refuse source / destination / scratch overlap.
        if paths_overlap(self._source_dir, scratch_root):
            raise WorkspacePreflightError(
                f"Source directory ({self._source_dir}) and scratch_root ({scratch_root}) overlap."
            )
        if not self._in_place and paths_overlap(self._source_dir, dest_path):
            raise WorkspacePreflightError(
                f"Source directory ({self._source_dir}) and destination ({dest_path}) overlap."
            )
        if paths_overlap(dest_path, scratch_root):
            raise WorkspacePreflightError(
                f"Destination ({dest_path}) and scratch_root ({scratch_root}) overlap."
            )

        if self._in_place:
            self._preflight_copyback()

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
        use_junctions_assumed = bool(inventory.static_dir_names) and (
            self._config.remote_profile is None
        )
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
            if not self._in_place and dest_is_explicit:
                if not dest_preexisted:
                    dest_path.mkdir(parents=True, exist_ok=False)
                    created_dest = dest_path
            elif not self._in_place:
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

            if not self._selected:
                # Skipped plans point into the source. Only their manifest needs a home.
                self._verify_source_unmodified(inventory.snapshot)
                if self._in_place:
                    created_run_dir = _make_unique_dir(scratch_root, f"{self._project_stem}_run")
                with self._state_lock:
                    self._destination = dest_path
                    self._run_dir = created_run_dir
                    self._prepared = True
                return warnings

            created_run_dir = _make_unique_dir(scratch_root, f"{self._project_stem}_run")
            seed_dir = created_run_dir / "_model_seed"
            seed_dir.mkdir()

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

            copy_root = seed_dir if self._in_place else dest_path
            self._seed_destination(copy_root, inventory, created_dest_children)
            private_dirs = inventory.other_dir_names
            if self._external_inputs.total_bytes or self._external_inputs.warnings:
                imported = self._external_inputs.folder_name
                self._external_inputs.seed(copy_root)
                private_dirs += (imported,)
                created_dest_children.append(copy_root / imported)
            if not self._in_place:
                # Published writable files must never feed later worker slots.
                for name in inventory.base_root_files:
                    shutil.copy2(dest_path / name, seed_dir / name)
                for name in private_dirs:
                    safe_copy_dir_no_links(dest_path / name, seed_dir / name)

            # Verify source was not mutated or deleted while copying.
            self._verify_source_unmodified(inventory.snapshot)
            warnings.extend(self._staged_path_warnings(created_run_dir, copy_root))

            # Probe links to the immutable static copy, never to the source.
            use_junctions = False
            if use_junctions_assumed:
                probe_target = copy_root / inventory.static_dir_names[0]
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
                        seeded=True,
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
                except OSError as exc:
                    self._warn_cleanup(
                        f"Prepare rollback failed to remove scratch run directory "
                        f"{created_run_dir}: {exc}"
                    )
            if created_dest is not None and os.path.lexists(created_dest):
                try:
                    safe_rmtree(created_dest)
                except OSError as exc:
                    self._warn_cleanup(
                        f"Prepare rollback failed to remove destination directory "
                        f"{created_dest}: {exc}"
                    )
            elif dest_preexisted:
                for child in created_dest_children:
                    if os.path.lexists(child):
                        try:
                            safe_rmtree(child)
                        except OSError as exc:
                            self._warn_cleanup(
                                f"Prepare rollback failed to remove destination entry "
                                f"{child}: {exc}"
                            )
            raise

        with self._state_lock:
            self._destination = dest_path
            self._run_dir = created_run_dir
            self._seed_dir = seed_dir
            self._source_snapshot = inventory.snapshot
            self._base_root_files = inventory.base_root_files
            self._static_dir_names = inventory.static_dir_names
            self._other_dir_names = private_dirs
            self._use_junctions = use_junctions
            self._prepared = True

        return warnings

    def stage(self, worker_id: int, plan: PlanDescriptor) -> Path:
        """Stage a fresh, isolated per-plan workspace slot and return its ``.prj`` path."""
        _validate_worker_id(worker_id)
        plan_num = _validate_plan_number(plan.plan_number)
        geom_num = _normalize_geom_number(plan.geometry_number)
        if plan_num not in self._selected:
            raise WorkspaceSafetyError(f"Plan p{plan_num} is not selected for this run.")
        if self._in_place:
            declared_geom = self._references.geometries.get(plan_num)
            if geom_num is not None and geom_num != declared_geom:
                raise WorkspaceSafetyError(
                    f"Geometry does not match the model for plan p{plan_num}."
                )
            geom_num = declared_geom

        with self._state_lock:
            self._require_open()
            assert self._seed_dir is not None and self._run_dir is not None
            seed_dir = self._seed_dir
            static_root = self._static_root
            run_dir = self._run_dir
            base_root_files = self._base_root_files
            static_dir_names = self._static_dir_names
            other_dir_names = self._other_dir_names
            use_junctions = self._use_junctions

            # Detach any leftover active slot for this worker_id to clean before re-staging.
            previous_slot = self._active_slots.pop(worker_id, None)
            parked_slot = self._parked_slots.pop(worker_id, None)
            self._slot_seq += 1
            seq = self._slot_seq

        if previous_slot is not None:
            try:
                safe_rmtree(previous_slot.slot_dir)
            except OSError:
                with self._state_lock:
                    self._orphan_slots.append(previous_slot.slot_dir)
                raise
            if os.path.lexists(previous_slot.slot_dir):
                with self._state_lock:
                    self._orphan_slots.append(previous_slot.slot_dir)

        check_unlinked(run_dir)
        check_unlinked(seed_dir)
        if parked_slot is None:
            slot_dir = run_dir / f"worker_{worker_id:02d}_p{plan_num}_{seq:03d}"
            slot_dir.mkdir(parents=False, exist_ok=False)
            static_links: set[str] = set()
        else:
            slot_dir = parked_slot.slot_dir
            static_links = set()

        try:
            if parked_slot is not None:
                static_links = self._scrub_slot(parked_slot)
            # Copy root model files, target plan geometry HDF/cache, and private DSS copies.
            own_results = {
                f"{self._project_stem}.p{plan_num}.hdf".casefold(),
                f"{self._project_stem}.o{plan_num}".casefold(),
            }
            for filename in base_root_files:
                # Another plan may consume these from the seed as a prior solution.
                # The producing worker must never be verified against its old result.
                if filename.casefold() in own_results:
                    continue
                file_geom = _geom_cache_number(filename)
                if file_geom is not None and geom_num is not None and file_geom != geom_num:
                    continue
                src_file = seed_dir / filename
                if is_link_or_junction(src_file) or not src_file.is_file():
                    raise WorkspaceError(
                        f"Working-copy base file missing or invalid during staging: {src_file}"
                    )
                shutil.copy2(src_file, slot_dir / filename)

            # Copy non-static subdirectories privately (e.g. DSS subfolders).
            for dirname in other_dir_names:
                safe_copy_dir_no_links(
                    seed_dir / dirname,
                    slot_dir / dirname,
                )

            # Link or copy pure static geospatial directories from working-copy destination
            # (NEVER directly from the source project directory).
            for dirname in static_dir_names:
                if dirname in static_links:
                    continue
                dest_static = static_root / dirname
                worker_static = slot_dir / dirname
                if use_junctions:
                    try:
                        create_junction(dest_static, worker_static)
                        static_links.add(dirname)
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
            for source_input in (*plan.input_files, *plan.input_dirs):
                try:
                    imported = self._external_inputs.relative_path(source_input)
                    relative = imported or Path(os.path.abspath(source_input)).relative_to(
                        self._source_dir
                    )
                except ValueError as exc:
                    raise WorkspaceSafetyError(f"External model input: {source_input}") from exc
                if relative.as_posix().casefold() in self._excluded_dss and any(
                    relative.as_posix().casefold() == source.as_posix().casefold()
                    for source, _ in self._dss_routes.get(plan_num, ())
                ):
                    # The project inventory may list an existing plan DSS export with inputs.
                    continue
                staged = slot_dir / relative
                present = staged.is_dir() if source_input in plan.input_dirs else staged.is_file()
                if not present:
                    raise WorkspaceError(f"Required model input missing in worker slot: {relative}")
        except BaseException:
            try:
                safe_rmtree(slot_dir)
            except OSError:
                with self._state_lock:
                    self._orphan_slots.append(slot_dir)
            else:
                if os.path.lexists(slot_dir):
                    with self._state_lock:
                        self._orphan_slots.append(slot_dir)
            raise

        with self._state_lock:
            self._active_slots[worker_id] = _ActiveSlot(
                slot_dir, plan_num, geom_num, frozenset(static_links)
            )

        return staged_prj

    @property
    def _static_root(self) -> Path:
        if self._in_place:
            assert self._seed_dir is not None
            return self._seed_dir
        return self.destination

    def consolidate(self, worker_id: int, plan: PlanDescriptor) -> Path:
        """Atomically copy verified plan outputs from worker slot to destination.

        Returns the verified destination ``.p##.hdf`` path, published last.
        """
        _validate_worker_id(worker_id)
        plan_num = _validate_plan_number(plan.plan_number)
        if plan_num not in self._selected:
            raise WorkspaceConsolidationError(f"Plan p{plan_num} is not selected for this run.")

        with self._state_lock:
            self._require_prepared()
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

        hdf_relative = Path(f"{self._project_stem}.p{plan_num}.hdf")
        staged_hdf = slot.slot_dir / hdf_relative
        try:
            check_unlinked(staged_hdf)
        except OSError as exc:
            raise WorkspaceConsolidationError(str(exc)) from exc
        if is_link_or_junction(staged_hdf) or not staged_hdf.is_file():
            raise WorkspaceConsolidationError(
                f"Verified output HDF not found in worker slot: {staged_hdf}"
            )
        if staged_hdf.stat().st_size <= 0:
            raise WorkspaceConsolidationError(
                f"Output HDF is empty (0 bytes) in worker slot: {staged_hdf}"
            )

        contents = [(staged_hdf, hdf_relative)]
        with self._consolidate_lock:
            try:
                outputs = self._collect_plan_output_files(slot)
                contents[:0] = [*outputs.auxiliary, *(outputs.embedded_pair or ())]
                if self._in_place:
                    self._verify_source_unmodified(self._source_snapshot, publishing=True)
                if self._references.is_protected(hdf_relative):
                    raise WorkspaceSafetyError(
                        f"Result HDF is referenced as a model input: {hdf_relative}"
                    )
                if self._in_place:
                    # Check the whole publication set before installing even the first
                    # auxiliary file. The plan HDF (published last) may now be in use.
                    targets = {
                        self._publication_target(self.destination, rel) for _, rel in contents
                    }
                    self._check_copyback_access(targets, publishing=True)
                for src, relative in outputs.auxiliary:
                    self._publish_artifact(src, relative)
                if outputs.embedded_pair:
                    self._publish_geometry_pair(*outputs.embedded_pair)
                return self._publish_artifact(staged_hdf, hdf_relative)
            except (OSError, WorkspaceError) as exc:
                recovery = self._save_pending_copyback(plan_num, contents)
                raise WorkspaceConsolidationError(
                    f"Atomic consolidation failed for plan p{plan_num}: {exc}. {recovery}"
                ) from exc

    def _publish_artifact(self, src: Path, relative: Path) -> Path:
        target = self._publication_target(self.destination, relative)
        if self._in_place:
            self._publish_in_place(src, target)
            name = target.relative_to(self.destination).as_posix()
            self._source_snapshot[name] = _file_state(target.lstat())
            self._source_names[name.casefold()] = name
        else:
            checksum = file_digest(src) if self._config.compute_sha256 else None
            atomic_copy_file(src, target, expected_sha256=checksum)
        return target

    def _publish_geometry_pair(self, hdf: _Artifact, xfile: _Artifact) -> None:
        """Install the disposable run geometry first, restoring it if the HDF is locked."""
        assert self._seed_dir is not None
        _, relative = xfile
        previous = self._publication_target(self.destination, relative)
        original = check_output_path(self._seed_dir, relative)
        if previous.is_file() != original.is_file() or (
            previous.is_file() and file_digest(previous) != file_digest(original)
        ):
            raise WorkspaceSafetyError(f"Run geometry changed during this run: {previous}")
        target = self._publish_artifact(*xfile)
        installed = _file_state(target.lstat())
        try:
            self._publish_artifact(*hdf)
        except (OSError, WorkspaceError) as exc:
            try:
                check_unlinked(target)
                if _file_state(target.lstat()) != installed:
                    raise WorkspaceSafetyError(f"Run geometry was edited during rollback: {target}")
                if original.is_file():
                    self._publish_artifact(original, relative)
                else:
                    target.unlink()
                    if self._in_place:
                        self._source_snapshot.pop(target.name)
                        self._source_names.pop(target.name.casefold())
            except (OSError, WorkspaceError) as rollback:
                raise WorkspaceSafetyError(f"{exc}; geometry rollback failed: {rollback}") from exc
            raise

    def _publish_in_place(self, src: Path, target: Path) -> None:
        """Verify the copy, then recheck the model just before the final rename."""
        temporary = target.with_name(f".{target.name}.rasrunner.{uuid.uuid4().hex[:8]}.tmp")
        owned = False
        replaced = False
        try:
            digest = file_digest(src)
            target.parent.mkdir(parents=True, exist_ok=True)
            # Reserve the name before atomic_copy_file can replace its contents.
            with temporary.open("xb"):
                owned = True
            atomic_copy_file(src, temporary, expected_sha256=digest)

            def _precheck() -> None:
                check_unlinked(target)
                # A large HDF may take minutes to copy to the temporary file.
                _require_replaceable({target}, wait=True)
                self._verify_source_unmodified(
                    self._source_snapshot, publishing=True, ignore=temporary
                )
                check_unlinked(target)

            _replace_temp_file(
                temporary,
                target,
                default_retries=3,
                precheck=_precheck,
            )
            replaced = True
        finally:
            if owned and not replaced:
                try:
                    check_unlinked(temporary)
                except OSError as exc:
                    logger.warning(
                        "Refusing to remove linked temporary file %s: %s", temporary, exc
                    )
                else:
                    _unlink_temp_file(temporary)

    def _publication_target(self, root: Path, relative: Path) -> Path:
        if self._in_place:
            relative = Path(self._source_names.get(relative.as_posix().casefold(), str(relative)))
        target = check_output_path(root, relative)
        if self._in_place:
            actual = _file_state(target.lstat()) if target.exists() else None
            if actual != self._source_snapshot.get(relative.as_posix()):
                raise WorkspaceSafetyError(f"Output changed during this run: {target}")
        return target

    def _save_pending_copyback(self, plan_num: str, contents: list[tuple[Path, Path]]) -> str:
        """Preserve verified artifacts independently of a locked publication destination."""
        try:
            pending = self.run_dir / "_pending_copyback"
            check_unlinked(pending)
            saved = _make_unique_dir(pending, f"p{plan_num}")
        except (OSError, WorkspaceError) as exc:
            return f"Could not create recovery folder: {exc}. Original worker slot remains."

        failures = []
        for src, relative in contents:
            target = None
            try:
                check_unlinked(src)
                target = check_output_path(saved, relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, target)
                # The recovery copy is verified independently of the failed publication.
                if file_digest(src) != file_digest(target):
                    raise OSError(f"Checksum mismatch for {target}")
            except OSError as exc:
                failures.append(str(exc))
                if target is not None:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError as cleanup_error:
                        failures.append(str(cleanup_error))
        detail = f"Recovery folder: {saved}."
        if failures:
            detail += f" Some artifacts could not be recovered ({'; '.join(failures)})."
        return detail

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

    def _discard_slot(self, slot: _ActiveSlot) -> None:
        try:
            safe_rmtree(slot.slot_dir)
        except OSError:
            with self._state_lock:
                self._orphan_slots.append(slot.slot_dir)
            raise
        if os.path.lexists(slot.slot_dir):
            with self._state_lock:
                self._orphan_slots.append(slot.slot_dir)

    def cleanup(self, worker_id: int) -> None:
        """Safely remove just *worker_id*'s active or parked slot."""
        _validate_worker_id(worker_id)
        with self._state_lock:
            slot = self._active_slots.pop(worker_id, None)
            if slot is None:
                slot = self._parked_slots.pop(worker_id, None)

        if slot is None:
            return

        self._discard_slot(slot)

    def reset_slot(self, worker_id: int) -> None:
        """Park a successful slot after discarding all private and modified entries."""
        _validate_worker_id(worker_id)
        with self._state_lock:
            self._require_open()
            slot = self._active_slots.pop(worker_id, None)
        if slot is None:
            return

        try:
            links = self._scrub_slot(slot)
        except OSError:
            self._discard_slot(slot)
            return

        parked = False
        with self._state_lock:
            if (
                not self._closed
                and worker_id not in self._parked_slots
                and worker_id not in self._active_slots
            ):
                self._parked_slots[worker_id] = _ActiveSlot(
                    slot.slot_dir, slot.plan_number, slot.geometry_number, frozenset(links)
                )
                parked = True
        if not parked:
            self._discard_slot(slot)

    def _scrub_slot(self, slot: _ActiveSlot) -> set[str]:
        check_unlinked(slot.slot_dir)
        preserved: set[str] = set()
        first_error: OSError | None = None
        for child in slot.slot_dir.iterdir():
            if child.name in slot.static_links and is_link_or_junction(child):
                target = self._static_root / child.name
                if (
                    not is_link_or_junction(target)
                    and target.is_dir()
                    and normalized_real_path(child) == normalized_real_path(target)
                ):
                    preserved.add(child.name)
                    continue
            try:
                safe_rmtree(child, retries=1)
            except OSError as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error
        return preserved

    def close(self) -> None:
        """Remove owned seed and parked slots; preserve active and recoverable work."""
        with self._state_lock:
            if self._closed:
                self.cleanup_warnings.clear()
            self._closed = True
            run_dir = self._run_dir
            parked_slots = tuple(self._parked_slots.values())
            self._parked_slots.clear()
            seed_dir = self._seed_dir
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

        try:
            check_unlinked(run_dir)
        except OSError as exc:
            self._warn_cleanup(
                f"Skipped scratch run cleanup for unsafe path {run_dir}: {exc}"
            )
            return

        parked_errors: dict[Path, OSError] = {}
        parked_dirs: set[Path] = set()
        for slot in parked_slots:
            parked_dirs.add(slot.slot_dir)
            try:
                safe_rmtree(slot.slot_dir)
            except OSError as exc:
                parked_errors[slot.slot_dir] = exc
                orphan_slots.append(slot.slot_dir)
            else:
                if os.path.lexists(slot.slot_dir):
                    orphan_slots.append(slot.slot_dir)

        preserve_seed_static = (
            self._in_place
            and self._use_junctions
            and has_non_orphan_holders
            and bool(self._static_dir_names)
        )
        if seed_dir is not None:
            self._remove_seed(seed_dir, preserve_static=preserve_seed_static)

        remaining_orphans: list[Path] = []
        for slot_dir in dict.fromkeys(orphan_slots):
            if not os.path.lexists(slot_dir):
                continue
            if (
                slot_dir in protected_slots
                or slot_dir.parent != run_dir
                or is_link_or_junction(slot_dir)
                or not os.path.isdir(slot_dir)
            ):
                remaining_orphans.append(slot_dir)
                if slot_dir not in protected_slots:
                    if slot_dir in parked_errors:
                        self._warn_cleanup(
                            f"Failed to remove parked worker directory {slot_dir}: "
                            f"{parked_errors[slot_dir]}"
                        )
                    else:
                        self._warn_cleanup(
                            f"Scratch worker directory remained after cleanup: {slot_dir}"
                        )
                continue
            removed = not _has_dir_entries(slot_dir) and rmdir_empty_with_retries(
                slot_dir,
                retries=_CLOSE_RMDIR_RETRIES,
                retry_delay=_CLOSE_RMDIR_RETRY_DELAY,
            )
            if not removed and os.path.lexists(slot_dir):
                remaining_orphans.append(slot_dir)
                if slot_dir in parked_errors:
                    self._warn_cleanup(
                        f"Failed to remove parked worker directory {slot_dir}: "
                        f"{parked_errors[slot_dir]}"
                    )
                elif slot_dir in parked_dirs:
                    self._warn_cleanup(
                        f"Parked worker directory remained after cleanup: {slot_dir}"
                    )
                else:
                    self._warn_cleanup(
                        f"Scratch worker directory remained after cleanup: {slot_dir}"
                    )

        seed_remains = seed_dir is not None and os.path.lexists(seed_dir)
        has_pending_copyback = os.path.lexists(run_dir / "_pending_copyback")
        with self._state_lock:
            snapshot_set = set(orphan_slots)
            concurrent_additions = [p for p in self._orphan_slots if p not in snapshot_set]
            self._orphan_slots = remaining_orphans + concurrent_additions
            has_blockers = (
                has_non_orphan_holders
                or seed_remains
                or has_pending_copyback
                or bool(self._orphan_slots)
                or bool(self._active_slots or self._preserved_slots or self._retained_dirs)
            )

        failed_root = run_dir / "_failed_workers"
        if failed_root.is_dir() and not is_link_or_junction(failed_root):
            try:
                os.rmdir(failed_root)
            except OSError:
                pass

        if self._in_place:
            return  # The manifest directory is part of the public run record.
        if has_blockers:
            try:
                os.rmdir(run_dir)
            except OSError:
                # Non-empty (retained failures, preserved slots, or orphan work): leave intact.
                pass
        elif os.path.lexists(run_dir):
            removed = not _has_dir_entries(run_dir) and rmdir_empty_with_retries(
                run_dir,
                retries=_CLOSE_RMDIR_RETRIES,
                retry_delay=_CLOSE_RMDIR_RETRY_DELAY,
            )
            if not removed and os.path.lexists(run_dir):
                self._warn_cleanup(f"Scratch run directory remained after cleanup: {run_dir}")

    def _warn_cleanup(self, message: str) -> None:
        with self._state_lock:
            self.cleanup_warnings.append(message)
        logger.warning("%s", message)

    def _remove_seed(self, seed_dir: Path, *, preserve_static: bool = False) -> None:
        if not os.path.lexists(seed_dir):
            return
        if preserve_static:
            try:
                check_unlinked(seed_dir)
                children = list(seed_dir.iterdir())
            except OSError as exc:
                self._warn_cleanup(f"Failed to inspect scratch seed directory {seed_dir}: {exc}")
                return
            static_cf = {name.casefold() for name in self._static_dir_names}
            for child in children:
                if child.name.casefold() in static_cf:
                    continue
                err: OSError | None = None
                try:
                    safe_rmtree(child)
                except OSError as exc:
                    err = exc
                if (
                    os.path.lexists(child)
                    and not is_link_or_junction(child)
                    and child.is_dir()
                    and not _has_dir_entries(child)
                ):
                    rmdir_empty_with_retries(
                        child,
                        retries=_CLOSE_RMDIR_RETRIES,
                        retry_delay=_CLOSE_RMDIR_RETRY_DELAY,
                    )
                if os.path.lexists(child):
                    if err is not None:
                        self._warn_cleanup(
                            f"Failed to remove private seed entry {child}: {err}"
                        )
                    else:
                        self._warn_cleanup(f"Private seed entry remained after cleanup: {child}")
            return

        err = None
        try:
            safe_rmtree(seed_dir)
        except OSError as exc:
            err = exc
        if (
            os.path.lexists(seed_dir)
            and not is_link_or_junction(seed_dir)
            and seed_dir.is_dir()
            and not _has_dir_entries(seed_dir)
        ):
            rmdir_empty_with_retries(
                seed_dir,
                retries=_CLOSE_RMDIR_RETRIES,
                retry_delay=_CLOSE_RMDIR_RETRY_DELAY,
            )
        if os.path.lexists(seed_dir):
            if err is not None:
                self._warn_cleanup(f"Failed to remove scratch seed directory {seed_dir}: {err}")
            else:
                self._warn_cleanup(f"Scratch seed directory remained after cleanup: {seed_dir}")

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
        static_dirs_bytes = 0
        max_existing_plan_hdf = 0
        max_geom_hdf = 0
        snapshot: dict[str, _FileState] = {}
        warnings: list[str] = []
        quarantine_files: dict[str, tuple[int, ...]] = {}
        private_dirs: set[str] = set()
        directories: list[tuple[str, int, bool]] = []

        with os.scandir(self._source_dir) as it:
            top_entries = sorted(it, key=lambda e: e.name.casefold())

        for entry in top_entries:
            child = Path(entry.path)
            if is_link_or_junction(child):
                raise WorkspaceSafetyError(
                    f"Refusing symlink or NTFS junction inside source project: {child}"
                )

            if entry.is_file(follow_symlinks=False):
                # Windows DirEntry.stat() can omit file IDs. Use lstat for both
                # the inventory and every comparison with a publication target.
                st = child.lstat()
                snapshot[entry.name] = _file_state(st)
                name_cf = entry.name.casefold()

                if re.search(r"\.p\d{2}\.hdf$", name_cf):
                    max_existing_plan_hdf = max(max_existing_plan_hdf, st.st_size)

                if _MODEL_TEXT_EXT_RE.fullmatch(child.suffix):
                    if child.suffix.casefold() == ".rasmap":
                        warnings.extend(
                            _scan_rasmap_file(
                                child,
                                self._source_dir,
                                private_dirs,
                                self._references,
                                self._import_external,
                            )
                        )
                    else:
                        scan_result = _scan_key_value_model_file(
                            child,
                            self._source_dir,
                            private_dirs,
                            self._references,
                            self._import_external,
                        )
                        warnings.extend(scan_result.warnings)
                        if scan_result.quarantine_lines and not _is_skipped_file_name(entry.name):
                            quarantine_files[entry.name] = scan_result.quarantine_lines

                base_root_files.append(entry.name)
                if re.search(r"\.g\d{2}\.hdf$", name_cf):
                    max_geom_hdf = max(max_geom_hdf, st.st_size)

            elif entry.is_dir(follow_symlinks=False) and entry.name.casefold() not in _RUNNER_DIRS:
                dir_bytes, is_pure_static, dir_warnings = self._inspect_subdir(
                    child,
                    rel_prefix=entry.name,
                    depth=1,
                    snapshot=snapshot,
                    quarantine_files=quarantine_files,
                    private_dirs=private_dirs,
                )
                warnings.extend(dir_warnings)
                directories.append((entry.name, dir_bytes, is_pure_static))

        # Validate nested HDF/VRT references even on a forced run. An apparently
        # local terrain can still point outside the worker after copying.
        try:
            self.terrain_inputs, self.mapper_terrain = project_loader._current_terrain_inventory(
                self._source_prj
            )
        except (OSError, ValueError) as exc:
            raise WorkspaceSafetyError(f"Terrain preflight failed: {exc}") from exc

        for entry in top_entries:
            if entry.name.casefold() == "_dss_outputs" and entry.is_dir(follow_symlinks=False):
                self._snapshot_tree(Path(entry.path), snapshot)
        self._source_names = {name.casefold(): name for name in snapshot}
        if self._in_place and len(self._source_names) != len(snapshot):
            raise WorkspaceSafetyError(
                "Source contains case-colliding paths; cannot publish safely."
            )
        for flow, candidates in self._references.prior_solutions.items():
            names = {path.as_posix().casefold() for path in candidates}
            existing = names.intersection(self._source_names)
            self.prior_inputs[flow] = frozenset(
                self._source_dir / self._source_names[name] for name in existing
            )
            self._prior_result_names.update(existing)
        if self._in_place:
            self._references.inputs.update(self._prior_result_names)
        self._dss_routes, self._excluded_dss, dss_warnings = self._references.dss_routes(
            self._selected, self._source_names
        )
        warnings.extend(dss_warnings)
        warnings.extend(self._external_inputs.warnings)
        base_root_files = [name for name in base_root_files if not self._skip_seed_file(name)]
        base_copied_bytes = sum(snapshot[name][2] for name in base_root_files)
        base_copied_bytes += self._external_inputs.total_bytes

        # A file scanned later may target a directory encountered earlier.
        for name, dir_bytes, is_pure_static in directories:
            if is_pure_static and name.casefold() not in private_dirs:
                static_dir_names.append(name)
                static_dirs_bytes += dir_bytes
            else:
                other_dir_names.append(name)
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
        snapshot: dict[str, _FileState],
        quarantine_files: dict[str, tuple[int, ...]],
        private_dirs: set[str],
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
                    if entry.name.casefold() not in _RUNNER_DIRS:
                        _walk(child, rel_path, cur_depth + 1)
                elif entry.is_file(follow_symlinks=False):
                    st = child.lstat()
                    snapshot[rel_path] = _file_state(st)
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
                            warnings.extend(
                                _scan_rasmap_file(
                                    child,
                                    self._source_dir,
                                    private_dirs,
                                    self._references,
                                    self._import_external,
                                )
                            )
                        else:
                            scan_result = _scan_key_value_model_file(
                                child,
                                self._source_dir,
                                private_dirs,
                                self._references,
                                self._import_external,
                            )
                            warnings.extend(scan_result.warnings)
                            if scan_result.quarantine_lines and not _is_skipped_file_name(
                                entry.name
                            ):
                                quarantine_files[rel_path] = scan_result.quarantine_lines

                    if not _is_skipped_file_name(entry.name) or suffix_cf in {".rst", ".hdf"} or (
                        re.fullmatch(r"\.o\d{2}", suffix_cf)
                    ):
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
        seeded: bool = False,
    ) -> list[str]:
        """Validate free space on destination and scratch volumes."""
        warnings: list[str] = []
        plan_count = len(self._selected)
        if not plan_count:
            return warnings
        workers = min(plan_count, self._config.max_workers)

        dest_needed = plan_count * inventory.estimated_output_hdf_bytes
        dest_needed += inventory.estimated_output_hdf_bytes  # atomic temp on publication volume
        if not seeded and not self._in_place:
            dest_needed += inventory.base_copied_bytes + inventory.static_dirs_bytes
        per_worker_copy = inventory.base_copied_bytes + (
            0 if use_junctions else inventory.static_dirs_bytes
        )
        scratch_needed = workers * (
            per_worker_copy + inventory.estimated_output_hdf_bytes
        )
        if self._config.remote_profile is not None:
            # Portable requests use a private bundle alongside the staging slot.
            scratch_needed += workers * (
                per_worker_copy + inventory.estimated_output_hdf_bytes
            )
        elif self._config.dedup_geompre and plan_count > 1:
            # Cache and private overlay can coexist with live slot copies.
            scratch_needed += inventory.base_copied_bytes + (
                workers * inventory.estimated_output_hdf_bytes
            )
        if not seeded:
            scratch_needed += inventory.base_copied_bytes
            if self._in_place:
                scratch_needed += inventory.static_dirs_bytes
        scratch_needed += inventory.estimated_output_hdf_bytes  # recovery if publication fails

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

    def _skip_seed_file(self, relative: str) -> bool:
        key = relative.casefold()
        if key in self._excluded_dss:
            return True
        if key in self._prior_result_names:
            return False
        if key.endswith(".rst") and self._references.is_protected(Path(relative)):
            return False  # A prior restart may be an explicit input to another plan.
        return _is_skipped_file_name(Path(relative).name)

    def _copy_source_subdir(self, src: Path, dst: Path) -> None:
        for child in src.iterdir():
            if is_link_or_junction(child):
                raise WorkspaceSafetyError(f"Refusing linked model entry: {child}")
            target = dst / child.name
            if child.is_dir() and child.name.casefold() not in _RUNNER_DIRS:
                target.mkdir()
                self._copy_source_subdir(child, target)
            elif child.is_file() and not self._skip_seed_file(
                child.relative_to(self._source_dir).as_posix()
            ):
                shutil.copy2(child, target)

    def _seed_destination(
        self,
        dest_dir: Path,
        inventory: _SourceInventory,
        created_children: list[Path],
    ) -> None:
        """Copy source model files and static dirs once into working-copy destination."""
        if is_link_or_junction(dest_dir) or not dest_dir.is_dir():
            raise WorkspaceSafetyError(f"Invalid working-copy destination: {dest_dir}")
        for filename in inventory.base_root_files:
            src_file = self._source_dir / filename
            if is_link_or_junction(src_file) or not src_file.is_file():
                raise WorkspaceError(
                    f"Source file changed or vanished during workspace preparation: {src_file}"
                )
            dst_file = dest_dir / filename
            dst_file.touch(exist_ok=False)
            created_children.append(dst_file)
            shutil.copy2(src_file, dst_file)

        for dirname in (*inventory.static_dir_names, *inventory.other_dir_names):
            src_sub = self._source_dir / dirname
            dst_sub = dest_dir / dirname
            dst_sub.mkdir()
            created_children.append(dst_sub)
            check_unlinked(src_sub)
            self._copy_source_subdir(src_sub, dst_sub)

        for rel_path, line_numbers in inventory.quarantine_files.items():
            dst_file = dest_dir / Path(*rel_path.split("/"))
            if not is_same_or_subpath(dst_file, dest_dir) or is_same_or_subpath(
                dst_file, self._source_dir
            ):
                raise WorkspaceSafetyError(
                    f"Refusing to quarantine file outside working-copy destination: {dst_file}"
                )
            _quarantine_working_copy_file(dst_file, line_numbers)

    def _snapshot_tree(
        self, root: Path, actual: dict[str, _FileState], depth: int = 0, ignore: Path | None = None
    ) -> None:
        if depth > _MAX_SCAN_DEPTH:
            raise WorkspaceSafetyError(f"Directory nesting exceeds safety limit: {root}")
        with os.scandir(root) as entries:
            for entry in entries:
                child = Path(entry.path)
                if child == ignore:
                    continue
                relative = child.relative_to(self._source_dir).as_posix()
                if is_link_or_junction(child):
                    raise WorkspaceSafetyError(f"Symlink or junction appeared in source: {child}")
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.casefold() not in _RUNNER_DIRS or (
                        root == self._source_dir and entry.name.casefold() == "_dss_outputs"
                    ):
                        self._snapshot_tree(child, actual, depth + 1, ignore)
                elif entry.is_file(follow_symlinks=False):
                    actual[relative] = _file_state(child.lstat())

    def _verify_source_unmodified(
        self,
        expected_snapshot: dict[str, _FileState],
        *,
        publishing: bool = False,
        ignore: Path | None = None,
    ) -> None:
        """Guard against concurrent source mutation or deletion."""
        check_unlinked(self._source_prj)
        try:
            self._external_inputs.verify_sources()
        except (OSError, ValueError) as exc:
            raise WorkspaceSafetyError(f"External input changed during this run: {exc}") from exc
        if not self._source_dir.is_dir() or not self._source_prj.is_file():
            raise WorkspaceError(
                f"Source project was deleted during workspace preparation: {self._source_dir}"
            )
        actual: dict[str, _FileState] = {}
        self._snapshot_tree(self._source_dir, actual, ignore=ignore)
        if actual != expected_snapshot:
            if publishing:
                raise WorkspaceSafetyError("Source project was changed during execution.")
            raise WorkspaceError(
                "Source project directory was modified during workspace preparation; "
                "aborting to guarantee a consistent working copy."
            )

    def _auxiliary_names(
        self, plan_num: str, geometry_number: str | None, filenames: tuple[str, ...]
    ) -> set[str]:
        stem_cf = self._project_stem.casefold()
        names = {
            f"{stem_cf}.bco{plan_num}",
            f"{stem_cf}.o{plan_num}",
            f"{stem_cf}.ic.o{plan_num}",
            f"{stem_cf}.c{plan_num}",
            f"{stem_cf}.x{plan_num}",
        }
        for name in filenames:
            match = _RESTART_OUTPUT_RE.fullmatch(name)
            if match and match["stem"].casefold() == stem_cf and match["plan"] == plan_num:
                names.add(name.casefold())
        if not self._in_place:
            names.update(
                f"{stem_cf}.p{plan_num}.{suffix}"
                for suffix in ("log", "blf", "txt", "comp_msgs.txt", "computemsgs.txt")
            )
        if geometry_number is not None:
            names.add(f"{stem_cf}.g{geometry_number}.hdf")
            names.add(f"{stem_cf}.c{geometry_number}")
            names.add(f"{stem_cf}.x{geometry_number}")
        return names

    def _preflight_copyback(self) -> None:
        from ras_parallel_runner.engine.geom_dedup import _geometry_files, _needs_preprocessing

        if not self._selected:
            return  # Smart Skip left no outputs to publish.
        targets: set[Path] = set()
        root_files = tuple(name for name in self._source_names if "/" not in name)
        try:
            for plan in sorted(self._selected):
                if f"{self._project_stem}.p{plan}".casefold() not in self._source_names:
                    raise WorkspaceSafetyError(f"Selected plan p{plan} is missing from the model.")
                names = self._auxiliary_names(
                    plan, self._references.geometries.get(plan), root_files,
                )
                hdf = f"{self._project_stem}.p{plan}.hdf".casefold()
                if self._references.is_protected(Path(hdf)):
                    raise WorkspaceSafetyError(f"Result HDF is referenced as a model input: {hdf}")
                names.add(hdf)
                names.update(dst.as_posix().casefold() for _, dst in self._dss_routes.get(plan, ()))
                for name in sorted(names):
                    if self._references.is_protected(Path(name)):
                        continue
                    target = check_output_path(
                        self._source_dir, Path(self._source_names.get(name, name))
                    )
                    if _GEOM_CACHE_RE.search(name) and name.endswith(".hdf") and target.is_file():
                        tag = target.with_suffix("").suffix[1:]
                        products = _geometry_files(self._source_prj, tag)
                        if products[0].is_file() and not _needs_preprocessing(*products):
                            continue
                    if name in self._source_names:
                        targets.add(target)
        except OSError as exc:
            raise WorkspaceSafetyError(str(exc)) from exc
        self._check_copyback_access(targets, publishing=False)

    def _check_copyback_access(self, targets: set[Path], *, publishing: bool) -> None:
        _require_replaceable(targets, wait=publishing)
        # The project and map are never replaced, but an open RAS session can
        # save them during a run, invalidating the snapshot used for copy-back.
        users = _file_use.ras_file_users(
            targets | {self._source_prj, self._source_prj.with_suffix(".rasmap")}
        )
        if users:
            details = "\n".join(
                f"{path} — {', '.join(sorted(apps))}" for path, apps in sorted(users.items())
            )
            raise CopybackConflict(f"Project files are open in HEC-RAS or RAS Mapper:\n{details}")

    def _staged_path_warnings(self, run_dir: Path, copy_root: Path) -> list[str]:
        preview = run_dir / f"worker_{self._config.max_workers:02d}_p00_100"
        return [
            f"Staged path exceeds {_STAGED_PATH_WARN_CHARS} characters: "
            f"{preview / path.relative_to(copy_root)}"
            for path in copy_root.rglob("*")
            if len(str(preview / path.relative_to(copy_root))) > _STAGED_PATH_WARN_CHARS
        ]

    def _collect_plan_output_files(self, slot: _ActiveSlot) -> _PlanOutputs:
        """Select regular, generated artifacts and their publication paths."""
        assert self._seed_dir is not None
        children = sorted(slot.slot_dir.iterdir(), key=lambda path: path.name.casefold())
        allowed = self._auxiliary_names(
            slot.plan_number, slot.geometry_number, tuple(child.name for child in children)
        )
        outputs = _PlanOutputs([])
        geometry_changes = {}
        for child in children:
            key = child.name.casefold()
            if key not in allowed:
                continue
            protected = self._references.is_protected(Path(child.name))
            if protected and not _GEOM_CACHE_RE.search(key):
                continue
            if key.endswith(".rst") and (
                is_link_or_junction(child) or not child.is_file() or not child.stat().st_size
            ):
                raise WorkspaceSafetyError(f"Invalid restart output: {child.name}")
            if is_link_or_junction(child) or not child.is_file():
                continue
            previous_name = self._source_names.get(key, child.name)
            baseline = self._seed_dir / previous_name
            if _GEOM_CACHE_RE.search(key):
                if baseline.is_file() and (
                    child.stat().st_mtime_ns == baseline.stat().st_mtime_ns
                    and file_digest(child) == file_digest(baseline)
                ):
                    continue
                number = _geom_cache_number(key)
                if number == slot.geometry_number:
                    geometry_changes[child.suffix.casefold()] = (child, Path(previous_name))
                    continue
                if (
                    protected or not child.stat().st_size or baseline.exists()
                    or number in self._references.geometries.values()
                ):
                    continue  # A cache for a different geometry was not ours to replace.
            outputs.auxiliary.append((child, Path(previous_name)))

        if geometry_changes:
            self._collect_geometry_outputs(slot, geometry_changes, outputs)

        for relative, destination in self._dss_routes.get(slot.plan_number, ()):
            if self._references.is_protected(destination):
                continue
            child = check_output_path(slot.slot_dir, relative)
            if not child.is_file() or not child.stat().st_size:
                continue
            baseline = self._seed_dir / relative
            if baseline.is_file() and file_digest(child) == file_digest(baseline):
                continue
            outputs.auxiliary.append((child, destination))
        return outputs

    def _collect_geometry_outputs(
        self, slot: _ActiveSlot, changes: dict[str, _Artifact], outputs: _PlanOutputs,
    ) -> None:
        """Keep or replace a matched embedded-table pair, never just its changed half."""
        from ras_parallel_runner.engine.geom_dedup import (
            _embedded_compiled_tables_status,
            _geometry_files,
            _is_fresh_file,
            embedded_geometry_ready,
        )

        assert self._seed_dir is not None and slot.geometry_number is not None
        tag = f"g{slot.geometry_number}"
        geom, hdf, tables, xfile = _geometry_files(slot.slot_dir / self._source_prj.name, tag)
        authored = self._seed_dir / geom.name
        if not authored.is_file():
            return
        oldest = authored.stat().st_mtime_ns
        # A standalone .c## indicates legacy preprocessing. In its absence a
        # regenerated .x## or compiled 7.x HDF requires the matching other half.
        if not _is_fresh_file(tables, oldest_ns=oldest) and (
            xfile.suffix in changes or (
                ".hdf" in changes and _embedded_compiled_tables_status(hdf)[0]
            )
        ):
            previous, old_x = (
                check_output_path(
                    self.destination, Path(self._source_names.get(path.name.casefold(), path.name))
                )
                for path in (hdf, xfile)
            )
            if embedded_geometry_ready(previous, old_x, oldest_ns=oldest):
                return  # Also covers a pair already published by a sibling worker.
            if ".hdf" not in changes or xfile.suffix not in changes:
                raise WorkspaceSafetyError(f"Missing refreshed geometry product for {tag}")
            new_hdf, new_x = changes[".hdf"], changes[xfile.suffix]
            if any(self._references.is_protected(rel) for _, rel in (new_hdf, new_x)):
                raise WorkspaceSafetyError(f"Cannot replace protected geometry products for {tag}")
            if not embedded_geometry_ready(new_hdf[0], new_x[0], oldest_ns=oldest):
                raise WorkspaceSafetyError(f"Incomplete compiled geometry pair for {tag}")
            self._verify_geometry_associations(previous, new_hdf[0])
            outputs.embedded_pair = new_hdf, new_x
            return

        for child, relative in changes.values():
            if self._references.is_protected(relative) or not child.stat().st_size:
                continue
            if child.suffix.casefold() == ".hdf":
                previous = check_output_path(self.destination, relative)
                if not self._geometry_hdf_needs_update(child, previous, self._seed_dir / relative):
                    continue
                self._verify_geometry_associations(previous, child)
            outputs.auxiliary.append((child, relative))

    @staticmethod
    def _verify_geometry_associations(previous: Path, candidate: Path) -> None:
        if previous.is_file() and previous.stat().st_size:
            saved = geometry_associations(previous)
            if saved and not saved.items() <= geometry_associations(candidate).items():
                raise WorkspaceSafetyError(f"Authored geometry associations changed in {candidate}")

    def _geometry_hdf_needs_update(self, artifact: Path, previous: Path, baseline: Path) -> bool:
        import h5py

        geometry = baseline.with_suffix("")
        if not geometry.is_file() or artifact.stat().st_mtime_ns < geometry.stat().st_mtime_ns:
            return False
        if (
            previous.is_file() and previous.stat().st_size
            and previous.stat().st_mtime_ns >= geometry.stat().st_mtime_ns
        ):
            return False
        # Plan QA is not evidence that a separately generated geometry HDF is
        # readable. Never overwrite a geometry with an empty or partial product.
        with h5py.File(artifact, "r") as hdf:
            if not isinstance(hdf.get("Geometry", getlink=True), h5py.HardLink) or not isinstance(
                hdf.get("Geometry"), h5py.Group
            ):
                raise WorkspaceSafetyError(f"Missing Geometry group in {artifact.name}")
        return True
