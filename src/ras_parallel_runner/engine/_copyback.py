"""Classify model output references and validate paths used for publication."""

from __future__ import annotations

import os
import re
from pathlib import Path, PureWindowsPath

from ras_parallel_runner.engine._workspace_fs import is_link_or_junction

_PLAN_FILE_RE = re.compile(r"\.p(\d{2})$", re.IGNORECASE)
_WINDOWS_DEVICE_RE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])$", re.I)


def relative_reference(model_file: Path, root: Path, value: str) -> Path | None:
    ref = PureWindowsPath(value.strip().strip("\"'").strip())
    if not ref.parts or ref.anchor:
        return None
    relative = Path(os.path.normpath(model_file.parent.relative_to(root).joinpath(*ref.parts)))
    if not relative.parts or ".." in relative.parts:
        return None
    return relative


def check_unlinked(path: Path) -> None:
    """Refuse link components, including linked ancestors of a missing file."""
    for component in (*reversed(path.parents), path):
        if is_link_or_junction(component):
            raise OSError(f"Refusing symlink or junction in path: {component}")


def check_output_path(root: Path, relative: Path) -> Path:
    """Check a relative artifact path before opening or creating any entries."""
    if relative.is_absolute() or not relative.parts:
        raise OSError(f"Invalid output path: {relative}")
    for part in relative.parts:
        if (
            part.endswith((" ", "."))
            or _WINDOWS_DEVICE_RE.fullmatch(part.partition(".")[0])
            or any(char in '<>:"/\\|?*' or ord(char) < 32 for char in part)
        ):
            raise OSError(f"Invalid output path component: {part!r}")
    path = root / relative
    check_unlinked(path)
    if os.path.lexists(path) and not path.is_file():
        raise OSError(f"Output path is not a regular file: {path}")
    for parent in path.parents:
        if os.path.lexists(parent) and not parent.is_dir():
            raise OSError(f"Output parent is not a directory: {parent}")
    return path


def geometry_associations(hdf: Path) -> dict[tuple[str, str], str]:
    """Read authored layer names and paths, ignoring regenerated file dates."""
    from ras_commander import RasMap

    try:
        geometry = RasMap.get_hdf_geometry_association(hdf, resolve_paths=False)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
        raise OSError(f"Cannot verify geometry associations in {hdf.name}: {exc}") from exc
    associations = {}
    for record in (geometry, *geometry.get("two_d_area_terrain_associations", ())):
        area = record.get("flow_area", "")
        for key, value in record.items():
            if value and key.endswith(("_layer_name", "_raw_filename")):
                if key.endswith("_raw_filename"):
                    value = PureWindowsPath(value).as_posix().casefold()
                associations[area, key] = value
    return associations


class ModelReferences:
    """Collect explicit input paths and plan-level DSS output declarations."""

    def __init__(self, root: Path, project_stem: str) -> None:
        self.root = root
        self.project_stem = project_stem
        self.inputs: set[str] = set()
        self.prior_solutions: dict[Path, tuple[Path, ...]] = {}
        self.dss_outputs: dict[str, dict[str, Path]] = {}
        self.geometries: dict[str, str] = {}

    def record(self, model_file: Path, key: str, value: str) -> None:
        match = _PLAN_FILE_RE.fullmatch(model_file.suffix)
        is_project_plan = (
            match is not None
            and model_file.parent == self.root
            and model_file.stem.casefold() == self.project_stem.casefold()
        )
        if is_project_plan and key == "geom file":
            assert match is not None
            geom = value.strip().casefold()
            if re.fullmatch(r"g\d{2}", geom):
                self.geometries[match[1]] = geom[1:]
        relative = relative_reference(model_file, self.root, value)
        if relative is None:
            return
        explicit_dss_output = "dss" in key and ("export" in key or "output" in key)
        direct_dss_key = key in {"dss file", "dss filename"}
        if is_project_plan and (direct_dss_key or explicit_dss_output):
            assert match is not None
            if direct_dss_key and relative.as_posix().casefold() == "dss":
                relative = Path(f"{self.project_stem}.dss")
            if relative.suffix.casefold() == ".dss":
                self.dss_outputs.setdefault(match[1], {})[relative.as_posix().casefold()] = relative
                return
        # Include dormant references conservatively. Project-level exports have
        # no per-plan ownership and must never be treated as a unique output.
        self.inputs.add(relative.as_posix().casefold())

    def dss_routes(
        self, selected: frozenset[str], existing: dict[str, str]
    ) -> tuple[dict[str, list[tuple[Path, Path]]], set[str], list[str]]:
        routes: dict[str, list[tuple[Path, Path]]] = {}
        output_only: set[str] = set()
        warnings: list[str] = []
        for plan, outputs in self.dss_outputs.items():
            for key, relative in outputs.items():
                if key in existing:
                    relative = Path(existing[key])
                protected = self.is_protected(relative)
                if not protected:
                    output_only.add(key)
                if plan not in selected:
                    continue
                shared = sum(key in declared for declared in self.dss_outputs.values()) > 1
                ambiguous = len(outputs) > 1
                destination = relative
                if protected or shared or ambiguous:
                    destination = Path("_dss_outputs", f"p{plan}") / relative
                    warnings.append(
                        f"Plan p{plan} DSS output {relative} is shared, protected, or ambiguous; "
                        f"results will be saved separately to {destination}."
                    )
                routes.setdefault(plan, []).append((relative, destination))
        return routes, output_only, warnings

    def is_protected(self, relative: Path) -> bool:
        return any(
            path.as_posix().casefold() in self.inputs for path in (relative, *relative.parents)
        )
