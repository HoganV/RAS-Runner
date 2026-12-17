"""Read-only, on-demand data for the plan QA dialog."""

from __future__ import annotations

import codecs
import math
import os
import stat
from collections.abc import Callable
from concurrent.futures import CancelledError
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Event

import h5py
import numpy as np
import pandas as pd
from ras_commander.hdf import HdfBase, HdfMesh, HdfResultsMesh, HdfUtils

from ras_parallel_runner.engine.hdf_qa import (
    _MAX_WSEL_ERROR_COLUMNS,
    _VOLUME_ERROR_PCT_COLUMNS,
    _extract_runtime_and_vol_from_messages,
    _parse_float,
    _read_compute_messages,
    _read_runtime,
    _Runtime,
)
from ras_parallel_runner.models.plan import (
    format_error_number,
    format_volume_error,
    format_wsel_number,
)

_UNSTEADY_SUMMARY = "Results/Unsteady/Summary"
_ERROR_ATTRIBUTES = {
    *_MAX_WSEL_ERROR_COLUMNS,
    *_VOLUME_ERROR_PCT_COLUMNS,
    "error",
    "volume error",
    "volume accounting error",
}
_SUMMARY_2D_PATH = (
    "Results/Unsteady/Output/Output Blocks/Base Output/Summary Output/2D Flow Areas"
)
_CELL_MAX_WSEL_ERROR_VAR = "Cell Maximum Water Surface Error"
_CELL_MAX_WSEL_ERROR_COL = "cell_maximum_water_surface_error"
_CELL_MAX_WSEL_ERROR_TIME_COL = "cell_maximum_water_surface_error_time"
_CELL_MAX_WSEL_ERROR_KEY = "2D cell max WSEL error"
_CELL_MAX_WSEL_ERROR_LOCATION_KEY = "2D cell max WSEL error location"
_MAX_IN_MEMORY_SUMMARY_CELLS = 500_000
_SUMMARY_CHUNK_SIZE = 65_536
_MAX_RETAINED_LOG_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class QaDetails:
    messages: str
    log_path: Path | None
    volume: tuple[tuple[str, str], ...]
    diagnostics: tuple[tuple[str, str], ...]
    runtime: _Runtime
    notes: tuple[str, ...]


@dataclass(frozen=True)
class _CellMaxWselError:
    value: float
    unit: str
    mesh_name: str
    cell_id: int
    time_text: str | None


def _decode_hdf_text(value: object) -> str:
    if isinstance(value, np.ndarray) and value.size == 1:
        value = value.item()
    if isinstance(value, (bytes, np.bytes_)):
        return bytes(value).decode("utf-8", errors="replace").rstrip("\0")
    return str(value)


def _normalize_length_unit(raw: object) -> str:
    if raw is None:
        return ""
    text = _decode_hdf_text(raw).strip()
    if not text or text.startswith("Multiple values:"):
        return ""
    lowered = text.casefold()
    if lowered in {"ft", "foot", "feet", "us survey foot", "us survey feet"}:
        return "ft"
    if lowered in {"m", "meter", "meters", "metre", "metres"}:
        return "m"
    return text


def _dataset_wsel_unit(handle: h5py.File, ds: h5py.Dataset | None) -> str:
    if ds is not None:
        unit = _normalize_length_unit(ds.attrs.get("Units"))
        if unit:
            return unit
        units_per_row = ds.attrs.get("Units per row")
        if isinstance(units_per_row, (np.ndarray, list, tuple)) and len(units_per_row) > 0:
            unit = _normalize_length_unit(units_per_row[0])
            if unit:
                return unit
    units_system = handle.attrs.get("Units System")
    if units_system is not None:
        system = _decode_hdf_text(units_system).strip().casefold()
        if "si" in system or "metric" in system:
            return "m"
        if "us" in system or "english" in system or "customary" in system:
            return "ft"
    return ""


def _dataset_time_unit(ds: h5py.Dataset) -> str:
    units_per_row = ds.attrs.get("Units per row")
    if isinstance(units_per_row, (np.ndarray, list, tuple)) and len(units_per_row) > 1:
        raw = _decode_hdf_text(units_per_row[1]).strip().casefold()
        if raw in {"hour", "hours", "hr", "hrs", "h"}:
            return "hours"
        if raw in {"day", "days", "d"}:
            return "days"
    return "days"


def _format_timestamp(value: object) -> str | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(value, datetime):
        if value.microsecond == 0:
            return value.strftime("%Y-%m-%d %H:%M:%S")
        return value.strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip(".")
    try:
        ts = pd.Timestamp(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if pd.isna(ts):
        return None
    if ts.microsecond == 0 and ts.nanosecond == 0:
        return ts.strftime("%Y-%m-%d %H:%M:%S")
    return ts.strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip(".")


def _format_cell_max_wsel_value(value: float, unit: str) -> str:
    number = format_wsel_number(value)
    if number == "--":
        return "--"
    return f"{number} {unit}" if unit else number


def _format_cell_max_wsel_rows(result: _CellMaxWselError) -> tuple[tuple[str, str], ...]:
    location_parts = [result.mesh_name, f"cell {result.cell_id}"]
    if result.time_text:
        location_parts.append(result.time_text)
    return (
        (_CELL_MAX_WSEL_ERROR_KEY, _format_cell_max_wsel_value(result.value, result.unit)),
        (_CELL_MAX_WSEL_ERROR_LOCATION_KEY, " · ".join(location_parts)),
    )


def _discover_2d_wsel_error_datasets(
    handle: h5py.File,
) -> list[tuple[str, h5py.Dataset, int]]:
    group = handle.get(_SUMMARY_2D_PATH)
    if group is None:
        return []
    if not isinstance(group, h5py.Group):
        raise TypeError(f"'{_SUMMARY_2D_PATH}' is not an HDF5 group.")

    found: list[tuple[str, h5py.Dataset, int]] = []
    for mesh_name in sorted(group.keys()):
        mesh_group = group.get(mesh_name)
        if not isinstance(mesh_group, h5py.Group):
            continue
        ds = mesh_group.get(_CELL_MAX_WSEL_ERROR_VAR)
        if ds is None:
            continue
        if not isinstance(ds, h5py.Dataset):
            raise TypeError(
                f"'{_CELL_MAX_WSEL_ERROR_VAR}' in 2D area '{mesh_name}' is not a dataset."
            )
        if ds.dtype.kind not in ("f", "i", "u"):
            raise TypeError(
                f"'{_CELL_MAX_WSEL_ERROR_VAR}' in 2D area '{mesh_name}' has non-numeric "
                f"dtype {ds.dtype}."
            )
        if ds.ndim == 1:
            n_cells = int(ds.shape[0])
        elif ds.ndim == 2 and ds.shape[0] == 2:
            n_cells = int(ds.shape[1])
        else:
            raise ValueError(
                f"'{_CELL_MAX_WSEL_ERROR_VAR}' in 2D area '{mesh_name}' has unexpected "
                f"shape {ds.shape}."
            )
        found.append((mesh_name, ds, n_cells))
    return found


def _physical_cell_counts_safe(handle: h5py.File) -> dict[str, int]:
    counts: dict[str, int] = {}
    try:
        counts.update(HdfResultsMesh._physical_cell_counts(handle))
    except Exception:
        pass
    attrs_ds = handle.get("Geometry/2D Flow Areas/Attributes")
    if isinstance(attrs_ds, h5py.Dataset):
        names = attrs_ds.dtype.names or ()
        if "Name" in names and "Cell Count" in names:
            for row in attrs_ds[()]:
                mesh_name = _decode_hdf_text(row["Name"]).strip()
                count = int(row["Cell Count"])
                if mesh_name and count >= 0 and mesh_name not in counts:
                    counts[mesh_name] = count
    return counts


def _extract_cell_max_from_dataframe(
    handle: h5py.File,
    df: pd.DataFrame,
    datasets_by_mesh: dict[str, h5py.Dataset],
) -> _CellMaxWselError | None:
    if df.empty or _CELL_MAX_WSEL_ERROR_COL not in df.columns:
        return None
    if "is_ghost_cell" in df.columns:
        df = df.loc[~df["is_ghost_cell"]]
        if df.empty:
            return None
    zero_meshes = {name for name, count in _physical_cell_counts_safe(handle).items() if count == 0}
    if zero_meshes:
        df = df.loc[~df["mesh_name"].isin(zero_meshes)]
        if df.empty:
            return None
    raw_values = df[_CELL_MAX_WSEL_ERROR_COL].to_numpy(dtype=np.float64, copy=False)
    finite = np.isfinite(raw_values)
    if not np.any(finite):
        return None
    magnitudes = np.where(finite, np.abs(raw_values), -1.0)
    best_pos = int(np.argmax(magnitudes))
    best_value = float(raw_values[best_pos])
    mesh_name = str(df["mesh_name"].iat[best_pos])
    cell_id = int(df["cell_id"].iat[best_pos])
    time_text: str | None = None
    if _CELL_MAX_WSEL_ERROR_TIME_COL in df.columns:
        time_text = _format_timestamp(df[_CELL_MAX_WSEL_ERROR_TIME_COL].iat[best_pos])
    ds = datasets_by_mesh.get(mesh_name)
    unit = _dataset_wsel_unit(handle, ds) or _normalize_length_unit(df.attrs.get("Units"))
    return _CellMaxWselError(
        value=0.0 if best_value == 0.0 else best_value,
        unit=unit,
        mesh_name=mesh_name,
        cell_id=cell_id,
        time_text=time_text,
    )


def _read_2d_cell_max_chunked(
    handle: h5py.File,
    datasets: list[tuple[str, h5py.Dataset, int]],
    check_cancelled: Callable[[], None],
) -> _CellMaxWselError | None:
    counts = _physical_cell_counts_safe(handle)
    best: tuple[str, h5py.Dataset, int, float] | None = None
    best_mag = -1.0

    for mesh_name, ds, n_cells in datasets:
        check_cancelled()
        phys_count = counts.get(mesh_name)
        limit = min(n_cells, phys_count) if phys_count is not None else n_cells
        if limit <= 0:
            continue
        for start in range(0, limit, _SUMMARY_CHUNK_SIZE):
            check_cancelled()
            stop = min(start + _SUMMARY_CHUNK_SIZE, limit)
            chunk = ds[0, start:stop] if ds.ndim == 2 else ds[start:stop]
            values = np.asarray(chunk, dtype=np.float64)
            finite = np.isfinite(values)
            if not np.any(finite):
                continue
            magnitudes = np.where(finite, np.abs(values), -1.0)
            local_pos = int(np.argmax(magnitudes))
            local_mag = float(magnitudes[local_pos])
            if best is None or local_mag > best_mag:
                best_mag = local_mag
                val = float(values[local_pos])
                best = (mesh_name, ds, start + local_pos, 0.0 if val == 0.0 else val)

    if best is None:
        return None

    mesh_name, ds, cell_id, best_value = best
    time_text: str | None = None
    if ds.ndim == 2 and ds.shape[0] >= 2:
        raw_time = float(ds[1, cell_id])
        if math.isfinite(raw_time):
            try:
                start_time = HdfBase.get_simulation_start_time(handle)
                converted = HdfUtils.convert_timesteps_to_datetimes(
                    np.array([raw_time], dtype=np.float64),
                    start_time,
                    time_unit=_dataset_time_unit(ds),
                )
                if len(converted) > 0:
                    time_text = _format_timestamp(converted[0])
            except (ValueError, TypeError, OverflowError):
                time_text = None

    return _CellMaxWselError(
        value=best_value,
        unit=_dataset_wsel_unit(handle, ds),
        mesh_name=mesh_name,
        cell_id=cell_id,
        time_text=time_text,
    )


def _read_2d_cell_max_wsel_rows(
    handle: h5py.File,
    check_cancelled: Callable[[], None],
) -> tuple[tuple[str, str], ...]:
    datasets = _discover_2d_wsel_error_datasets(handle)
    if not datasets:
        return ()
    total_cells = sum(n_cells for _, _, n_cells in datasets)
    if total_cells <= 0:
        return ()

    check_cancelled()
    result: _CellMaxWselError | None = None
    datasets_by_mesh = {mesh_name: ds for mesh_name, ds, _ in datasets}
    used_ras_commander = False

    all_days = all(_dataset_time_unit(ds) == "days" for _, ds, _ in datasets)
    if (
        all_days
        and total_cells <= _MAX_IN_MEMORY_SUMMARY_CELLS
        and "Geometry/2D Flow Areas" in handle
    ):
        try:
            geom_meshes = set(HdfMesh._mesh_area_names(handle))
            if set(datasets_by_mesh).issubset(geom_meshes):
                df = HdfResultsMesh.get_mesh_summary_output(
                    handle,
                    _CELL_MAX_WSEL_ERROR_VAR,
                    include_ghost_cells=False,
                    include_geometry=False,
                )
                if not df.empty:
                    result = _extract_cell_max_from_dataframe(handle, df, datasets_by_mesh)
                    used_ras_commander = True
        except (ValueError, KeyError, RuntimeError, TypeError, OverflowError, UnicodeDecodeError):
            used_ras_commander = False

    if not used_ras_commander:
        result = _read_2d_cell_max_chunked(handle, datasets, check_cancelled)

    if result is None:
        return ()
    return _format_cell_max_wsel_rows(result)


def _attribute_rows(handle: h5py.File, path: str) -> tuple[tuple[str, str], ...]:
    group = handle.get(path)
    if group is None:
        return ()
    if not isinstance(group, h5py.Group):
        raise TypeError(f"'{path}' is not an HDF5 group.")
    rows = []
    for name, value in group.attrs.items():
        if isinstance(value, np.ndarray) and value.size == 1:
            value = value.item()
        if isinstance(value, bytes):
            value = value.decode("utf-8", errors="replace").rstrip("\0")
        text = str(value)
        if name.strip().casefold() in _ERROR_ATTRIBUTES:
            number = _parse_float(value)
            if number is not None:
                suffix = "%" if text.rstrip().endswith("%") else ""
                text = format_error_number(number, suffix=suffix)
        rows.append((str(name), text))
    return tuple(rows)


def _retained_log_paths(
    root: Path, plan_number: str, project_stem: str | None
) -> list[Path]:
    suffixes = (
        f".p{plan_number}.computemsgs.txt",
        f".p{plan_number}.comp_msgs.txt",
        f".bco{plan_number}",
    )
    paths = sorted(root.iterdir(), key=lambda path: path.name.casefold())
    matches = [
        (path, path.name.casefold().removesuffix(suffix))
        for suffix in suffixes
        for path in paths
        if path.name.casefold().endswith(suffix)
    ]
    if project_stem is None:
        stems = {stem for _, stem in matches}
        if len(stems) > 1:
            raise ValueError("Multiple projects have a retained log for this plan number.")
        project_stem = next(iter(stems), "")
    return [path for path, stem in matches if stem == project_stem.casefold()]


def _read_retained_log(path: Path) -> tuple[str, bool]:
    """Accept only a regular file in the retained worker; avoid links and binary files."""
    if not stat.S_ISREG(path.lstat().st_mode) or path.resolve().parent != path.parent.resolve():
        raise ValueError("Not a regular file in the retained worker.")
    flags = os.O_RDONLY
    for flag in ("O_BINARY", "O_NOFOLLOW", "O_NONBLOCK"):
        flags |= getattr(os, flag, 0)
    with os.fdopen(os.open(path, flags), "rb") as log:
        if not stat.S_ISREG(os.fstat(log.fileno()).st_mode):
            raise ValueError("Not a regular text file.")
        content = log.read(_MAX_RETAINED_LOG_BYTES + 1)

    truncated = len(content) > _MAX_RETAINED_LOG_BYTES
    content = content[:_MAX_RETAINED_LOG_BYTES]
    if content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = content.decode("utf-16", errors="replace")
    else:
        try:
            text = codecs.getincrementaldecoder("utf-8-sig")().decode(
                content, final=not truncated
            )
        except UnicodeDecodeError:
            text = content.decode("cp1252", errors="replace")
    if "\0" in text:
        raise ValueError("File contains binary data.")
    return text, truncated


def load_qa_details(
    hdf_path: Path | None,
    *,
    retained_worker_dir: Path | None,
    plan_number: str,
    project_stem: str | None,
    cancel: Event,
) -> QaDetails:
    """Read HDF metadata and the full embedded log, or a failed worker's text log.

    The caller supplies a retained workspace only for failed runs. Missing sections
    produce notes while leaving the remaining available sections inspectable.
    """
    def check_cancelled() -> None:
        if cancel.is_set():
            raise CancelledError

    check_cancelled()
    messages = ""
    log_path = None
    volume: tuple[tuple[str, str], ...] = ()
    diagnostics: tuple[tuple[str, str], ...] = ()
    runtime = _Runtime()
    msg_volume_pct = None
    notes: list[str] = []
    if hdf_path is not None:
        try:
            if not hdf_path.is_file():
                raise OSError("Path is missing or is not a regular file.")
            with h5py.File(hdf_path, "r") as handle:
                try:
                    messages = _read_compute_messages(handle, check_cancelled)
                    if messages.strip():
                        log_path = hdf_path
                    else:
                        notes.append("The HDF has no embedded compute messages.")
                except (OSError, TypeError, ValueError, RuntimeError) as exc:
                    notes.append(f"Could not read embedded compute messages: {exc}")
                check_cancelled()
                try:
                    volume = _attribute_rows(handle, f"{_UNSTEADY_SUMMARY}/Volume Accounting")
                except (OSError, TypeError, ValueError, RuntimeError) as exc:
                    notes.append(f"Could not read HDF volume accounting: {exc}")
                try:
                    diagnostics = _attribute_rows(handle, _UNSTEADY_SUMMARY)
                except (OSError, TypeError, ValueError, RuntimeError) as exc:
                    notes.append(f"Could not read the HDF unsteady summary: {exc}")
                check_cancelled()
                try:
                    diagnostics += _read_2d_cell_max_wsel_rows(handle, check_cancelled)
                except (OSError, TypeError, ValueError, RuntimeError) as exc:
                    notes.append(f"Could not read 2D cell max WSEL error: {exc}")
            check_cancelled()
            runtime, msg_volume_pct = _read_runtime(hdf_path, messages)
        except OSError as exc:
            notes.append(f"Could not read HDF '{hdf_path.name}': {exc}")

    if log_path is None and retained_worker_dir is not None:
        try:
            for path in _retained_log_paths(retained_worker_dir, plan_number, project_stem):
                check_cancelled()
                try:
                    text, truncated = _read_retained_log(path)
                except (OSError, ValueError) as exc:
                    notes.append(f"Could not read retained log '{path.name}': {exc}")
                    continue
                if text.strip():
                    messages, log_path = text, path
                    if truncated:
                        notes.append("Showing the first 8 MiB of the retained text log.")
                    break
            else:
                notes.append("No readable retained compute log for this plan.")
        except (OSError, ValueError) as exc:
            notes.append(f"Could not select a retained compute log: {exc}")
        if log_path is not None:
            text_runtime, text_volume_pct = _extract_runtime_and_vol_from_messages(messages)
            merged = (
                hdf_value if hdf_value is not None else text_value
                for hdf_value, text_value in zip(runtime, text_runtime, strict=True)
            )
            runtime = _Runtime(*merged)
            if msg_volume_pct is None:
                msg_volume_pct = text_volume_pct

    if not volume and msg_volume_pct is not None:
        volume = (("Overall volume error (compute log)", format_volume_error(msg_volume_pct)),)

    check_cancelled()
    return QaDetails(messages, log_path, volume, diagnostics, runtime, tuple(notes))
