"""Read-only HEC-RAS project loader, staleness detector, and preflight path auditor."""

from __future__ import annotations

import ctypes
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any

import pandas as pd
from ras_commander import RasPlan, RasPrj, init_ras_project

from ras_parallel_runner.engine._workspace_fs import MapperTerrain, safe_rmtree, stale_input_reason
from ras_parallel_runner.engine.external_inputs import terrain_dependencies
from ras_parallel_runner.models.plan import (
    ExistingResultStatus,
    PlanDescriptor,
    PlanQaMetrics,
)

logger = logging.getLogger(__name__)

_PROJ_TITLE_RE = re.compile(r"^\s*Proj Title\s*=\s*(.*)$", re.IGNORECASE | re.MULTILINE)
_STAGED_TEXT_SUFFIX_RE = re.compile(r"^\.[pgufqs]\d{2,3}$", re.IGNORECASE)
_PLAN_FILE_SUFFIX_RE = re.compile(r"^\.p\d{2,3}$", re.IGNORECASE)
_CLOUD_DIR_TOKENS = (
    "onedrive",
    "sharepoint",
    "dropbox",
    "google drive",
    "googledrive",
    "icloud",
    "box sync",
)
_CLOUD_ENV_VARS = ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")
_VALID_FLOW_PREFIXES = frozenset({"u", "f", "q"})
_PLACEHOLDER_REF_VALUES = frozenset({"none", "null"})
_STAGED_FILES_OPEN_ATTEMPTS = 19
_STAGED_FILES_OPEN_RETRY_DELAY = 0.05


@dataclass
class ProjectSnapshot:
    """Read-only inventory and preflight audit snapshot of a HEC-RAS project."""

    project_prj: Path
    plans: list[PlanDescriptor]
    warnings: list[str]
    is_metric: bool
    project_title: str = ""
    project_name: str = ""
    external_paths: list[str] = field(default_factory=list)
    missing_files: list[str] = field(default_factory=list)
    locked_hdf_files: list[Path] = field(default_factory=list)
    is_cloud_synced: bool = False

    @property
    def project_dir(self) -> Path:
        return self.project_prj.parent


def _read_text_safe(path: Path) -> str | None:
    """Read a HEC-RAS plain-text file with UTF-8/latin-1 fallback."""
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError:
            continue
        except OSError:
            return None
    return None


def _normalize_two_digit_number(value: Any, *, strip_prefixes: str = "pgufqs") -> str:
    """Normalize a plan/geometry/flow number to two digits without letter prefix."""
    if value is None:
        return ""
    if isinstance(value, float) and pd.isna(value):
        return ""
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "<na>"}:
        return ""
    if text[0].lower() in strip_prefixes and len(text) > 1 and text[1:].isdigit():
        text = text[1:]
    if text.isdigit():
        return text.zfill(2)
    return text


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and pd.isna(value):
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"nan", "none", "<na>"} else text


def _first_clean_value(row: pd.Series, *keys: str) -> str:
    """Return the first non-empty, non-NaN string value across ``keys``."""
    for key in keys:
        val = _clean_str(row.get(key))
        if val:
            return val
    return ""


def _extract_configured_cores(row: pd.Series) -> int | None:
    """Return configured positive core count from plan metadata, or None for All Available."""
    for key in ("UNET D2 Cores", "UNET D1 Cores", "PS Cores"):
        raw = row.get(key)
        if raw is None or (isinstance(raw, float) and pd.isna(raw)):
            continue
        try:
            val = int(raw)
        except (TypeError, ValueError):
            continue
        if val > 0:
            return val
    return None


def _stage_project_text_files(project_prj: Path, stage_dir: Path) -> Path:
    """Copy only small project text files to ``stage_dir`` so the source dir stays untouched."""
    source_dir = project_prj.parent
    stem_cf = project_prj.stem.casefold()

    staged_prj = stage_dir / project_prj.name
    shutil.copyfile(project_prj, staged_prj)

    for entry in source_dir.iterdir():
        if not entry.is_file():
            continue
        name = entry.name
        if name.casefold() == project_prj.name.casefold():
            continue
        # Match files belonging to this project stem:
        # <stem>.p##, <stem>.g##, <stem>.u##, <stem>.f##, <stem>.q##, <stem>.s##, <stem>.rasmap
        if not name.casefold().startswith(stem_cf + "."):
            continue
        remainder = name[len(project_prj.stem) :]
        if remainder.casefold() == ".rasmap" or _STAGED_TEXT_SUFFIX_RE.match(remainder):
            shutil.copyfile(entry, stage_dir / name)

    return staged_prj


def _wait_for_staged_files_readable(stage_dir: Path) -> None:
    """Check staged text files with one retry budget for transient read locks."""
    with os.scandir(stage_dir) as entries:
        pending = [Path(entry.path) for entry in entries if entry.is_file(follow_symlinks=False)]

    for attempt in range(1, _STAGED_FILES_OPEN_ATTEMPTS + 1):
        still_locked: list[Path] = []
        for path in pending:
            try:
                with path.open("rb") as fh:
                    fh.read(1)
            except PermissionError as exc:
                if attempt == _STAGED_FILES_OPEN_ATTEMPTS:
                    if exc.filename:
                        raise
                    raise PermissionError(exc.errno, exc.strerror or str(exc), str(path)) from exc
                still_locked.append(path)
        if not still_locked:
            return
        pending = still_locked
        time.sleep(_STAGED_FILES_OPEN_RETRY_DELAY * attempt)


@dataclass
class _AuditCollector:
    """Mutable accumulator for preflight path-audit findings during ``load_project``."""

    project_dir: Path
    external_paths: list[str] = field(default_factory=list)
    missing_files: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    missing_terrain: bool = False
    mapper: MapperTerrain | None = None

    def record_missing(self, label: str, warning: str) -> None:
        self.missing_files.append(label)
        self.warnings.append(warning)


@dataclass(frozen=True)
class _FileRefAudit:
    """External input references parsed from a plan or flow file."""

    active_dss: list[str] = field(default_factory=list)
    dormant_dss: list[str] = field(default_factory=list)
    active_restart: list[str] = field(default_factory=list)
    dormant_restart: list[str] = field(default_factory=list)
    prior_ws: str = ""
    other_inputs: list[str] = field(default_factory=list)
    raster_folders: list[str] = field(default_factory=list)
    unset_inputs: list[str] = field(default_factory=list)


def _parse_hecras_bool(raw: str) -> bool | None:
    """Parse a HEC-RAS text boolean (``True``/``False``, ``1``/``-1``/``0``)."""
    token = raw.strip().casefold()
    if token in {"true", "1", "-1", "yes", "enable", "enabled"}:
        return True
    if token in {"false", "0", "no", "disable", "disabled"}:
        return False
    return None


def _is_cloud_synced_path(path: Path) -> bool:
    """Return True if ``path`` resides under a known cloud-sync folder."""
    lowered_parts = [part.casefold() for part in path.parts]
    for part in lowered_parts:
        for token in _CLOUD_DIR_TOKENS:
            if token in part:
                return True

    resolved = path.resolve()
    for env_name in _CLOUD_ENV_VARS:
        env_val = os.environ.get(env_name, "").strip()
        if not env_val:
            continue
        try:
            cloud_root = Path(env_val).resolve()
            if resolved.is_relative_to(cloud_root):
                return True
        except (OSError, ValueError):
            continue
    return False


def _is_absolute_ref(raw_ref: str) -> bool:
    # A drive-relative (C:file) or rooted (\file) reference is not project-relative.
    return bool(PureWindowsPath(raw_ref.strip()).anchor)


def _resolve_reference_path(project_dir: Path, raw_ref: str) -> Path:
    ref = raw_ref.strip().strip('"').strip("'")
    if _is_absolute_ref(ref):
        return Path(ref)
    return project_dir.joinpath(*PureWindowsPath(ref).parts).resolve()


def _classify_path_reference(
    raw_ref: str,
    source_label: str,
    audit: _AuditCollector,
    *,
    check_missing: bool = True,
    directory: bool = False,
) -> tuple[Path | None, bool]:
    """Audit a file reference for absolute/external paths and missing targets.

    Returns ``(resolved_path, is_missing_required)``.
    """
    cleaned = raw_ref.strip().strip('"').strip("'")
    if not cleaned:
        return None, False

    is_abs = _is_absolute_ref(cleaned)
    try:
        resolved = _resolve_reference_path(audit.project_dir, cleaned)
    except OSError:
        if check_missing:
            audit.record_missing(
                f"{source_label}: {cleaned}",
                f"Unresolvable referenced file in {source_label}: '{cleaned}'.",
            )
            return None, True
        return None, False

    proj_resolved = audit.project_dir.resolve()
    try:
        inside_project = resolved.is_relative_to(proj_resolved)
    except ValueError:
        inside_project = False

    if is_abs:
        audit.external_paths.append(cleaned)
        if not inside_project:
            audit.warnings.append(
                f"External absolute path in {source_label}: '{cleaned}' "
                "(outside project folder; worker staging will require path handling)."
            )
        else:
            audit.warnings.append(
                f"Absolute path in {source_label}: '{cleaned}' "
                "(may cause portability or worker-isolation issues)."
            )
    elif not inside_project:
        audit.external_paths.append(cleaned)
        audit.warnings.append(
            f"External relative path in {source_label}: '{cleaned}' "
            f"(resolves outside project folder to {resolved})."
        )

    if check_missing and not (resolved.is_dir() if directory else resolved.is_file()):
        kind = "folder" if directory else "file"
        audit.record_missing(
            f"{source_label}: {cleaned}",
            f"Missing referenced {kind} in {source_label}: '{cleaned}' ({resolved}).",
        )
        return resolved, True

    return resolved, False


def _extract_dss_and_restart_refs(
    file_path: Path, *, is_plan_file: bool = False
) -> _FileRefAudit:
    """Parse active and dormant DSS, initial condition and gridded inputs line-by-line.

    Line-oriented parsing prevents empty ``DSS File=`` or ``Restart Filename=``
    entries from matching the next line, and respects HEC-RAS enable/disable
    flags (``Use Restart=0`` / ``Use DSS=False``) so dormant references are
    distinguished from active inputs.
    """
    content = _read_text_safe(file_path)
    if not content:
        return _FileRefAudit()

    active_dss: list[str] = []
    dormant_dss: list[str] = []
    restart_entries: list[str] = []
    use_restart: bool | None = None
    use_prior_ws: bool | None = None
    prior_ws_filename = ""
    met_fields: dict[str, dict[str, str]] = {}
    met_modes: dict[str, bool | None] = {}

    # Gates and the boundary itself can have different DSS activation flags.
    section_dss: dict[str, list[str]] = {}
    section_use_dss: dict[str, bool] = {}

    def _flush_dss_section() -> None:
        for prefix in ("", "gate "):
            entries = section_dss.get(prefix, [])
            enabled = section_use_dss.get(prefix)
            if enabled is False:
                dormant_dss.extend(entries)
            elif enabled and not entries and not is_plan_file:
                # An enabled boundary with no filename uses the project DSS.
                active_dss.append(file_path.with_suffix(".dss").name)
            else:
                active_dss.extend(entries)
        section_dss.clear()
        section_use_dss.clear()

    in_description = False
    for raw_line in content.splitlines():
        line = raw_line.strip().casefold()
        if line.startswith("begin description"):
            in_description = True
        elif line.startswith("end description"):
            in_description = False
        if in_description:
            continue
        key, sep, value = raw_line.partition("=")
        if not sep:
            continue
        key_cf = key.strip().casefold()
        val = value.strip().strip("\"'").strip()

        if key_cf in {"boundary location", "met bc"}:
            _flush_dss_section()
            if key_cf == "met bc":
                # RAS stores gridded meteorology inline, not on a separate DSS File line.
                category, _, field_value = val.partition("|")
                field_name, _, setting = field_value.partition("=")
                fields = met_fields.setdefault(category.strip().casefold(), {})
                fields[field_name.strip().casefold()] = setting.strip().strip("\"'")
        elif key_cf.endswith(" mode"):
            met_modes[key_cf.removesuffix(" mode")] = _parse_hecras_bool(val)
        elif key_cf in {"use dss", "gate use dss"}:
            parsed_dss_flag = _parse_hecras_bool(val)
            if parsed_dss_flag is not None:
                section_use_dss[key_cf.removesuffix("use dss")] = parsed_dss_flag
        elif key_cf in {"dss file", "gate dss file"}:
            if not val or val.casefold() in _PLACEHOLDER_REF_VALUES:
                continue
            # In .p## files, HEC-RAS writes `DSS File=dss` as a shorthand default output tag.
            if val.casefold() == "dss":
                if is_plan_file:
                    continue
                if not (file_path.parent / val).is_file():
                    val = file_path.with_suffix(".dss").name
            section_dss.setdefault(key_cf.removesuffix("dss file"), []).append(val)
        elif key_cf == "use prior ws":
            use_prior_ws = _parse_hecras_bool(val)
        elif key_cf == "prior ws filename":
            prior_ws_filename = "" if val.casefold() in _PLACEHOLDER_REF_VALUES else val
        elif key_cf == "use restart":
            parsed_restart_flag = _parse_hecras_bool(val)
            if parsed_restart_flag is not None:
                use_restart = parsed_restart_flag
        elif key_cf == "restart filename":
            if val and val.casefold() not in _PLACEHOLDER_REF_VALUES:
                restart_entries.append(val)

    _flush_dss_section()

    other_inputs: list[str] = []
    raster_folders: list[str] = []
    unset_inputs: list[str] = []
    # Restart takes precedence. Without the legacy Use Prior WS flag, the
    # filename itself selects prior water surface (Prior WS Profile is optional).
    prior_ws_selected = use_restart is not True and (
        use_prior_ws is True or (use_prior_ws is None and bool(prior_ws_filename))
    )
    if use_restart and not restart_entries:
        unset_inputs.append("Restart Filename")
    if prior_ws_selected and not prior_ws_filename:
        unset_inputs.append("Prior WS Filename")
    for category, fields in met_fields.items():
        mode = fields.get("mode", "gridded").casefold()
        if met_modes.get(category) is False or mode != "gridded":
            continue
        source = fields.get("gridded source", "").casefold()
        keys = ["gridded filename"]
        if source != "dss":
            keys.extend(("gridded gdal filename", "gridded gdal folder"))
        if not source.startswith("gdal"):
            keys.extend(("dss file", "gridded dss filename"))
        found = False
        for key in keys:
            filename = fields.get(key, "")
            if filename and filename.casefold() not in _PLACEHOLDER_REF_VALUES:
                found = True
                if key.endswith("folder"):
                    raster_folders.append(filename)
                else:
                    other_inputs.append(filename)
        if not found and source and met_modes.get(category) is True:
            unset_inputs.append(f"Gridded {category} input")

    if use_restart is False or prior_ws_selected:
        active_restart: list[str] = []
        dormant_restart = restart_entries
    else:
        active_restart = restart_entries
        dormant_restart = []

    return _FileRefAudit(
        active_dss=active_dss,
        dormant_dss=dormant_dss,
        active_restart=active_restart,
        dormant_restart=dormant_restart,
        prior_ws=prior_ws_filename if prior_ws_selected else "",
        other_inputs=other_inputs,
        raster_folders=raster_folders,
        unset_inputs=unset_inputs,
    )


def _audit_rasmap(rasmap_path: Path, audit: _AuditCollector) -> list[Path]:
    """Audit layer references and collect terrain files shared by the project's plans."""
    terrain_inputs: list[Path] = []
    if not rasmap_path.is_file():
        return terrain_inputs

    try:
        mtime_ns = rasmap_path.stat().st_mtime_ns
        content = _read_text_safe(rasmap_path)
    except OSError:
        content = None
    if not content:
        audit.missing_terrain = True
        audit.warnings.append(f"Could not read RASMapper file: {rasmap_path.name}")
        return terrain_inputs

    try:
        root = ET.fromstring(content)
    except ET.ParseError as exc:
        audit.missing_terrain = True
        audit.warnings.append(f"Malformed RASMapper XML in {rasmap_path.name}: {exc}")
        return terrain_inputs

    # Audit input sections (Terrains, Geometries, MapLayers); skip Results (outputs).
    registrations: list[tuple[str, Path]] = []
    for section in root:
        section_tag = section.tag.rsplit("}", 1)[-1]
        if section_tag not in {"Terrains", "Geometries", "MapLayers"}:
            continue
        if section_tag == "Terrains":
            # Keep the Mapper file so freshness checks can verify terrain registrations.
            terrain_inputs.append(rasmap_path)
        for layer in section.iter():
            if layer.tag.rsplit("}", 1)[-1] not in {"Layer", "Terrain"}:
                continue
            filename = (layer.get("Filename") or layer.get("TerrainFile") or "").strip()
            if not filename:
                continue
            resolved, is_missing = _classify_path_reference(
                filename,
                f"{rasmap_path.name} ({section_tag})",
                audit,
                check_missing=(section_tag != "Geometries"),
            )
            if section_tag != "Terrains":
                continue
            if is_missing or resolved is None:
                audit.missing_terrain = True
                continue
            if layer in section:  # Nested elevation edits aren't independent terrains.
                registrations.append((layer.get("Name", "").strip(), resolved))
            try:
                terrain_inputs.extend(terrain_dependencies(resolved, audit.project_dir))
            except (OSError, ValueError, ET.ParseError, RuntimeError, KeyError) as exc:
                terrain_inputs.append(resolved)
                audit.missing_terrain = True
                warning = f"Cannot verify terrain inputs for {resolved.name}: {exc}"
                if isinstance(exc, FileNotFoundError):
                    audit.record_missing(str(exc.filename), warning)
                else:
                    audit.warnings.append(warning)

    if rasmap_path in terrain_inputs:
        audit.mapper = MapperTerrain(rasmap_path, mtime_ns, tuple(registrations))
    return list(dict.fromkeys(terrain_inputs))


def current_terrain_inputs(project_prj: Path) -> frozenset[Path]:
    """Re-discover new tiles or sidecars once per batch, before allowing Smart Skip."""
    return _current_terrain_inventory(project_prj)[0]


def _current_terrain_inventory(project_prj: Path) -> tuple[frozenset[Path], MapperTerrain | None]:
    project_prj = project_prj.resolve()
    audit = _AuditCollector(project_prj.parent)
    paths = _audit_rasmap(project_prj.with_suffix(".rasmap"), audit)
    if audit.missing_terrain:
        raise ValueError("; ".join(audit.warnings))
    return frozenset(paths), audit.mapper


def _is_file_write_locked(path: Path) -> bool:
    """Check whether ``path`` is currently locked against writing by another process.

    Read-only probe: never writes bytes or alters file modification time.
    """
    if not path.is_file():
        return False

    if sys.platform == "win32":
        try:
            from ctypes import wintypes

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

            generic_write = 0x40000000
            file_share_read = 0x00000001
            open_existing = 3
            file_attribute_normal = 0x80
            invalid_handle = ctypes.c_void_p(-1).value
            error_sharing_violation = 32
            error_lock_violation = 33

            handle = create_file(
                str(path),
                generic_write,
                file_share_read,
                None,
                open_existing,
                file_attribute_normal,
                None,
            )
            if handle == invalid_handle:
                err = ctypes.get_last_error()
                return err in (error_sharing_violation, error_lock_violation)
            close_handle(handle)
            return False
        except Exception as exc:
            logger.debug("Write-lock probe failed for %s: %s", path, exc)
            return False

    return False


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _extract_declared_flow_prefix(row: pd.Series, is_steady: bool) -> str | None:
    """Return the declared flow-file family prefix (``u``, ``f``, or ``q``) from plan metadata."""
    prefix = _clean_str(row.get("flow_file_prefix")).lower()
    if prefix in _VALID_FLOW_PREFIXES:
        return prefix

    raw_flow = _clean_str(row.get("Flow File"))
    if len(raw_flow) > 1 and raw_flow[0].lower() in _VALID_FLOW_PREFIXES and raw_flow[1:].isdigit():
        return raw_flow[0].lower()

    if _clean_str(row.get("quasi_unsteady_number")):
        return "q"
    if _clean_str(row.get("unsteady_number")):
        return "u"

    flow_type = _clean_str(row.get("flow_type")).casefold()
    if flow_type == "quasi-unsteady":
        return "q"
    if flow_type == "steady":
        return "f"
    if flow_type == "unsteady":
        return "u"

    return "f" if is_steady else "u"


def _resolve_flow_file_path(
    project_dir: Path,
    project_stem: str,
    flow_number: str,
    flow_prefix: str | None,
    is_steady: bool,
    *,
    flow_type: str = "",
) -> Path | None:
    """Resolve the declared flow file path without falling back to another flow family."""
    if not flow_number:
        return None
    if flow_prefix and flow_prefix.lower() in _VALID_FLOW_PREFIXES:
        prefix = flow_prefix.lower()
    else:
        ft = flow_type.strip().casefold()
        if ft == "quasi-unsteady":
            prefix = "q"
        elif ft == "steady":
            prefix = "f"
        elif ft == "unsteady":
            prefix = "u"
        else:
            prefix = "f" if is_steady else "u"
    return project_dir / f"{project_stem}.{prefix}{flow_number}"


def _audit_required_file(
    path: Path,
    *,
    missing_label: str,
    warning_message: str,
    audit: _AuditCollector,
    staleness_inputs: list[Path],
) -> bool:
    """Record ``path`` for staleness if present, or log a missing-file audit entry."""
    if path.is_file():
        staleness_inputs.append(path)
        return True
    audit.record_missing(missing_label, warning_message)
    return False


def prior_ws_candidates(prior: Path) -> tuple[Path, ...]:
    """A prior solution can name a result directly or a plan with modern/legacy results."""
    if not _PLAN_FILE_SUFFIX_RE.fullmatch(prior.suffix):
        return (prior,)
    return prior, prior.with_name(prior.name + ".hdf"), prior.with_suffix(f".o{prior.suffix[2:]}")


def _audit_embedded_references(
    file_path: Path,
    *,
    is_plan_file: bool,
    audit: _AuditCollector,
    staleness_inputs: list[Path],
    input_dirs: list[Path],
) -> bool:
    """Audit active file and folder references in a plan or flow file.

    Dormant/disabled references (e.g., ``Use Restart=0`` or ``Use DSS=False``)
    are intentionally skipped so they do not raise false missing-file errors or
    invalidate up-to-date results.

    Returns ``True`` if any required active reference is missing on disk.
    """
    refs = _extract_dss_and_restart_refs(file_path, is_plan_file=is_plan_file)
    has_missing = bool(refs.unset_inputs)
    for label in refs.unset_inputs:
        audit.record_missing(f"{file_path.name}: {label}", f"{label} unset in {file_path.name}.")

    # In .p## files, DSS File may refer to an output DSS created at runtime.
    for ref in refs.active_dss:
        resolved, is_missing = _classify_path_reference(
            ref,
            file_path.name,
            audit,
            check_missing=not is_plan_file,
        )
        if is_missing:
            has_missing = True
        if resolved is not None and resolved.is_file():
            staleness_inputs.append(resolved)

    for ref in (*refs.active_restart, *refs.other_inputs):
        resolved, is_missing = _classify_path_reference(
            ref,
            file_path.name,
            audit,
            check_missing=True,
        )
        if is_missing:
            has_missing = True
        if resolved is not None and resolved.is_file():
            staleness_inputs.append(resolved)

    if refs.prior_ws:
        prior, missing = _classify_path_reference(refs.prior_ws, file_path.name, audit)
        has_missing |= missing
        if prior is not None and not missing:
            staleness_inputs.extend(path for path in prior_ws_candidates(prior) if path.is_file())

    for ref in refs.raster_folders:
        folder, missing = _classify_path_reference(ref, file_path.name, audit, directory=True)
        if missing or folder is None or not folder.is_relative_to(audit.project_dir):
            has_missing = True
        else:
            input_dirs.append(folder)

    return has_missing


def _audit_plan_inputs(
    *,
    plan_num: str,
    plan_file: Path,
    geom_file: Path | None,
    geom_hdf: Path | None,
    flow_file: Path | None,
    sediment_file: Path | None,
    terrain_inputs: list[Path],
    audit: _AuditCollector,
) -> tuple[list[Path], list[Path], bool]:
    """Return the plan's input files, input folders, and missing-input flag."""
    staleness_inputs: list[Path] = list(terrain_inputs)
    input_dirs: list[Path] = []
    has_missing = audit.missing_terrain

    if _audit_required_file(
        plan_file,
        missing_label=f"Plan p{plan_num}: {plan_file.name}",
        warning_message=f"Plan p{plan_num} file is missing: {plan_file.name}.",
        audit=audit,
        staleness_inputs=staleness_inputs,
    ):
        if _audit_embedded_references(
            plan_file,
            is_plan_file=True,
            audit=audit,
            staleness_inputs=staleness_inputs,
            input_dirs=input_dirs,
        ):
            has_missing = True
    else:
        has_missing = True

    if geom_file is not None and not _audit_required_file(
        geom_file,
        missing_label=f"Plan p{plan_num} geometry: {geom_file.name}",
        warning_message=f"Plan p{plan_num} references missing geometry file: {geom_file.name}.",
        audit=audit,
        staleness_inputs=staleness_inputs,
    ):
        has_missing = True

    if geom_hdf is not None and geom_hdf.is_file():
        staleness_inputs.append(geom_hdf)

    if flow_file is not None:
        flow_hdf = flow_file.with_name(flow_file.name + ".hdf")
        if flow_hdf.is_file():
            staleness_inputs.append(flow_hdf)
        if _audit_required_file(
            flow_file,
            missing_label=f"Plan p{plan_num} flow: {flow_file.name}",
            warning_message=f"Plan p{plan_num} references missing flow file: {flow_file.name}.",
            audit=audit,
            staleness_inputs=staleness_inputs,
        ):
            if _audit_embedded_references(
                flow_file,
                is_plan_file=False,
                audit=audit,
                staleness_inputs=staleness_inputs,
                input_dirs=input_dirs,
            ):
                has_missing = True
        else:
            has_missing = True

    if sediment_file is not None and not _audit_required_file(
        sediment_file,
        missing_label=f"Plan p{plan_num} sediment: {sediment_file.name}",
        warning_message=f"Plan p{plan_num} references missing sediment file: {sediment_file.name}.",
        audit=audit,
        staleness_inputs=staleness_inputs,
    ):
        has_missing = True

    return staleness_inputs, input_dirs, has_missing


def _inspect_existing_plan_hdf(
    *,
    hdf_candidate: Path,
    plan: PlanDescriptor,
    has_missing_required_input: bool,
    locked_hdf_files: list[Path],
    audit: _AuditCollector,
) -> None:
    """Populate a new plan's result metadata from its source ``.p##.hdf``."""
    if not hdf_candidate.is_file():
        return

    plan.hdf_file = hdf_candidate
    if _is_file_write_locked(hdf_candidate):
        locked_hdf_files.append(hdf_candidate)
        audit.warnings.append(
            f"Result file {hdf_candidate.name} (plan {plan.plan_tag}) appears "
            "write-locked by another process (e.g., open in RASMapper)."
        )

    from ras_parallel_runner.engine import hdf_qa  # type: ignore[attr-defined]

    try:
        qa = hdf_qa.inspect_hdf(hdf_candidate)
    except Exception as exc:
        logger.warning("HDF QA inspection failed for %s: %s", hdf_candidate, exc)
        qa = PlanQaMetrics(completion_verified=False, summary_message=str(exc))

    if qa.solver_seconds is not None and qa.solver_seconds >= 0:
        plan.prior_runtime_seconds = float(qa.solver_seconds)

    if not qa.completion_verified:
        plan.existing_status = ExistingResultStatus.INCOMPLETE
        return

    # Never mark a plan COMPLETE for smart-skip when required inputs are missing.
    if has_missing_required_input:
        reason = "A required input is missing or could not be verified. See project notices."
    else:
        reason = stale_input_reason(
            hdf_candidate, plan.input_files, plan.input_dirs, mapper=audit.mapper
        )
    plan.stale_reason = reason or ""
    plan.existing_status = ExistingResultStatus.STALE if reason else ExistingResultStatus.COMPLETE


def load_project(
    project_prj: Path,
    ras_exe: Path | None = None,
) -> ProjectSnapshot:
    """Load a HEC-RAS ``.prj`` file safely without mutating the source directory or global ``ras``.

    Args:
        project_prj: Path to the HEC-RAS ``.prj`` file.
        ras_exe: Optional path to a local ``Ras.exe``. Inspection succeeds even
            when ``ras_exe`` is ``None`` and no HEC-RAS is installed locally.

    Returns:
        ``ProjectSnapshot`` containing discovered plans, units, and preflight warnings.
    """
    prj_path = Path(project_prj)
    if not prj_path.exists():
        raise FileNotFoundError(f"HEC-RAS project file not found: {prj_path}")
    if not prj_path.is_file() or prj_path.suffix.lower() != ".prj":
        raise ValueError(f"Expected a HEC-RAS .prj file, got: {prj_path}")

    prj_path = prj_path.resolve()
    project_dir = prj_path.parent
    project_stem = prj_path.stem

    prj_content = _read_text_safe(prj_path)
    if prj_content is None:
        raise ValueError(f"Could not read HEC-RAS project file: {prj_path}")

    title_match = _PROJ_TITLE_RE.search(prj_content)
    if title_match is None:
        raise ValueError(
            f"File is not a valid HEC-RAS project file (missing 'Proj Title='): {prj_path}"
        )
    project_title = title_match.group(1).strip()

    audit = _AuditCollector(project_dir=project_dir)
    locked_hdf_files: list[Path] = []

    # Check if multiple valid HEC-RAS .prj files coexist in the same folder.
    other_ras_prjs = []
    for candidate in sorted(project_dir.glob("*.prj")):
        if candidate.name.casefold() == prj_path.name.casefold():
            continue
        cand_text = _read_text_safe(candidate)
        if cand_text and _PROJ_TITLE_RE.search(cand_text):
            other_ras_prjs.append(candidate.name)
    if other_ras_prjs:
        audit.warnings.append(
            f"Multiple HEC-RAS .prj files found in {project_dir}; "
            f"loaded '{prj_path.name}' (ignored: {', '.join(other_ras_prjs)})."
        )

    is_cloud_synced = _is_cloud_synced_path(prj_path)
    if is_cloud_synced:
        audit.warnings.append(
            f"Project resides in a cloud-synced directory ({project_dir}). "
            "Use a local non-synced scratch and output folder to avoid file-locking crashes."
        )

    units = RasPrj.get_project_units(prj_path)
    is_metric = units == "m"

    # Stage only small text files into a temporary directory so init_ras_project
    # can NEVER create backups, logs, or modified files inside the source folder.
    stage_dir = Path(tempfile.mkdtemp(prefix="ras_pr_load_"))
    try:
        staged_prj = _stage_project_text_files(prj_path, stage_dir)

        ras_version_arg: str | None = (
            str(Path(ras_exe).resolve())
            if ras_exe is not None and Path(ras_exe).is_file()
            else "Ras.exe"
        )

        prj_obj = RasPrj()
        _wait_for_staged_files_readable(stage_dir)
        init_ras_project(
            staged_prj,
            ras_version=ras_version_arg,
            ras_object=prj_obj,
            load_results_summary=False,
            hide_intro=True,
            accept_tcu=False,
            load_hdf_metadata=False,
        )

        # Validate that ras-commander actually loaded the exact requested .prj file.
        if (
            not getattr(prj_obj, "prj_file", None)
            or Path(prj_obj.prj_file).name.casefold() != prj_path.name.casefold()
        ):
            raise ValueError(
                f"Expected RasPrj to load '{prj_path.name}', "
                f"but loaded '{getattr(prj_obj, 'prj_file', None)}'."
            )

        plan_df = prj_obj.plan_df if prj_obj.plan_df is not None else pd.DataFrame()

        # Audit .rasmap once for terrain inputs and external/missing layer paths.
        rasmap_path = project_dir / f"{project_stem}.rasmap"
        terrain_inputs = _audit_rasmap(rasmap_path, audit)

        plans: list[PlanDescriptor] = []
        for _idx, row in plan_df.iterrows():
            plan_num = _normalize_two_digit_number(row.get("plan_number"), strip_prefixes="p")
            if not plan_num:
                continue

            plan_title = _clean_str(row.get("Plan Title"))
            short_id = _clean_str(row.get("Short Identifier"))
            geom_num = _normalize_two_digit_number(
                _first_clean_value(row, "geometry_number", "Geom File"),
                strip_prefixes="g",
            )
            flow_num = _normalize_two_digit_number(
                _first_clean_value(
                    row, "Flow File", "unsteady_number", "quasi_unsteady_number"
                ),
                strip_prefixes="ufq",
            )
            sediment_num = _normalize_two_digit_number(
                _first_clean_value(row, "sediment_number", "Sediment File"),
                strip_prefixes="s",
            )

            flow_type = _clean_str(row.get("flow_type"))
            try:
                is_steady = bool(RasPlan.is_plan_steady_state(plan_num, ras_object=prj_obj))
            except Exception:
                is_steady = flow_type.casefold() == "steady"

            flow_prefix = _extract_declared_flow_prefix(row, is_steady)
            configured_cores = _extract_configured_cores(row)

            # Resolve real source-folder paths for this plan and its linked inputs.
            plan_file = project_dir / f"{project_stem}.p{plan_num}"
            geom_file = (
                project_dir / f"{project_stem}.g{geom_num}" if geom_num else None
            )
            geom_hdf = (
                project_dir / f"{project_stem}.g{geom_num}.hdf" if geom_num else None
            )
            flow_file = _resolve_flow_file_path(
                project_dir,
                project_stem,
                flow_num,
                flow_prefix,
                is_steady,
                flow_type=flow_type,
            )
            sediment_file = (
                project_dir / f"{project_stem}.s{sediment_num}" if sediment_num else None
            )

            input_files, input_dirs, has_missing_required_input = _audit_plan_inputs(
                plan_num=plan_num,
                plan_file=plan_file,
                geom_file=geom_file,
                geom_hdf=geom_hdf,
                flow_file=flow_file,
                sediment_file=sediment_file,
                terrain_inputs=terrain_inputs,
                audit=audit,
            )

            plan = PlanDescriptor(
                plan_number=plan_num,
                plan_title=plan_title,
                short_id=short_id,
                geometry_number=geom_num,
                flow_number=flow_num,
                is_steady=is_steady,
                configured_cores=configured_cores,
                plan_file=plan_file if plan_file.is_file() else None,
                input_files=tuple(dict.fromkeys(input_files)),
                input_dirs=tuple(dict.fromkeys(input_dirs)),
            )
            _inspect_existing_plan_hdf(
                hdf_candidate=project_dir / f"{project_stem}.p{plan_num}.hdf",
                plan=plan,
                has_missing_required_input=has_missing_required_input,
                locked_hdf_files=locked_hdf_files,
                audit=audit,
            )
            plans.append(plan)
    finally:
        try:
            safe_rmtree(stage_dir)
        except OSError as exc:
            warning = f"Could not remove temporary staging directory {stage_dir}: {exc}"
            logger.warning("%s", warning)
            audit.warnings.append(warning)

    return ProjectSnapshot(
        project_prj=prj_path,
        plans=plans,
        warnings=_dedupe_preserve_order(audit.warnings),
        is_metric=is_metric,
        project_title=project_title,
        project_name=project_stem,
        external_paths=_dedupe_preserve_order(audit.external_paths),
        missing_files=_dedupe_preserve_order(audit.missing_files),
        locked_hdf_files=locked_hdf_files,
        is_cloud_synced=is_cloud_synced,
    )
