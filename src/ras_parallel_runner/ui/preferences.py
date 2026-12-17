"""JSON persistence for desktop run defaults."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, TypeGuard

from PySide6.QtCore import QIODevice, QSaveFile, QStandardPaths

from ras_parallel_runner.models import AffinityMode
from ras_parallel_runner.ui.formatting import default_wsel_threshold, wsel_unit_label

if TYPE_CHECKING:
    from ras_parallel_runner.ui.resource_panel import ResourcePanel

logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 1


def _preferences_path(path: Path | None) -> Path:
    if path is not None:
        return path
    location = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppConfigLocation)
    if not location:
        raise OSError("No application configuration directory available")
    return Path(location) / "preferences.json"


def _read_preferences(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as file:
            data = json.load(file)
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError) as exc:
        logger.warning("Ignoring invalid desktop preferences at %s: %s", path, exc)
        return {}

    # Schema 0 uses the same settings fields but predates the version marker.
    version = data.get("schema_version", 0)
    if type(version) is not int or version not in (0, _SCHEMA_VERSION):
        raise ValueError(f"Unsupported desktop preferences schema version at {path}: {version!r}")
    return data


def _load_preferences(path: Path | None) -> dict:
    try:
        return _read_preferences(_preferences_path(path))
    except (OSError, ValueError) as exc:
        logger.warning("Could not read desktop preferences: %s", exc)
        return {}


def _in_range(value: object, minimum: float, maximum: float) -> TypeGuard[int | float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and minimum <= value <= maximum
    )


def _wsel_thresholds(data: dict) -> dict[str, float]:
    saved = data.get("wsel_thresholds")
    if not isinstance(saved, dict):
        return {}
    thresholds = {}
    for is_metric in (False, True):
        unit = wsel_unit_label(is_metric)
        threshold = saved.get(unit)
        if _valid_wsel_threshold(threshold, is_metric):
            thresholds[unit] = float(threshold)
    return thresholds


def _valid_wsel_threshold(value: object, is_metric: bool) -> TypeGuard[int | float]:
    # Match the dialog's accepted WSEL range (0.0 ft for US, 0.001 m for metric).
    return _in_range(value, 0.001 if is_metric else 0.0, 50.0)


def _stored_path(value: object) -> Path | None:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        return None
    path = Path(value.strip())
    return path if path.is_absolute() else None


def _preferred_ras_exe(value: object) -> Path | None:
    path = _stored_path(value)
    if path is None or path.name.casefold() != "ras.exe":
        return None
    try:
        resolved = path.resolve(strict=True)
        if resolved.name.casefold() == "ras.exe" and resolved.is_file():
            return path
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RuntimeError) as exc:
        logger.warning("Ignoring invalid preferred Ras.exe path %s: %s", path, exc)
    return None


def _scratch_root(value: object) -> Path | None:
    path = _stored_path(value)
    if path is None:
        return None
    try:
        resolved = path.resolve()
        if resolved != resolved.parent and (not resolved.exists() or resolved.is_dir()):
            return path
    except (OSError, ValueError, RuntimeError) as exc:
        logger.warning("Ignoring invalid scratch folder %s: %s", path, exc)
    return None


def _refresh_thresholds(panel: ResourcePanel) -> None:
    settings = panel.advanced_settings
    panel._refresh_thresholds_label()
    panel.thresholds_changed.emit(settings.max_vol_error_pct_warn, settings.max_wsel_error_warn)


def restore_preferences(panel: ResourcePanel, path: Path | None = None) -> Path | None:
    """Restore user run defaults and return the preferred executable if it still exists."""
    data = _load_preferences(path)
    if not data:
        return None

    settings = panel.advanced_settings
    affinity = data.get("affinity_mode")
    if isinstance(affinity, str) and affinity in tuple(AffinityMode):
        settings.affinity_mode = AffinityMode(affinity)
    timeout = data.get("max_runtime_minutes")
    if type(timeout) is int and 0 <= timeout <= 10080:
        settings.max_runtime_minutes = timeout
    volume = data.get("max_vol_error_pct_warn")
    if _in_range(volume, 0.01, 100.0):
        settings.max_vol_error_pct_warn = float(volume)

    for key, checkbox in (
        ("keep_failed", panel.keep_failed_check),
        ("smart_skip", panel.smart_skip_check),
        ("dedup_check", panel.dedup_check),
    ):
        checked = data.get(key)
        if isinstance(checked, bool):
            checkbox.setChecked(checked)
    compute_sha256 = data.get("compute_sha256")
    if isinstance(compute_sha256, bool):
        settings.compute_sha256 = compute_sha256

    for key, spin in (("max_workers", panel.workers_spin), ("num_cores", panel.cores_spin)):
        value = data.get(key)
        if type(value) is int and spin.minimum() <= value <= spin.maximum():
            spin.setValue(value)
    ram = data.get("ram_per_worker_gb")
    if _in_range(ram, panel.ram_spin.minimum(), panel.ram_spin.maximum()):
        panel.ram_spin.setValue(float(ram))
    scratch = _scratch_root(data.get("scratch_root"))
    if scratch is not None:
        panel.scratch_edit.setText(str(scratch))

    _refresh_thresholds(panel)
    panel.settings_changed.emit()
    return _preferred_ras_exe(data.get("preferred_ras_exe"))


def restore_unit_threshold(panel: ResourcePanel, is_metric: bool, path: Path | None = None) -> None:
    """Restore only the new project's unit-specific WSEL threshold after setting its context."""
    thresholds = _wsel_thresholds(_load_preferences(path))
    threshold = thresholds.get(wsel_unit_label(is_metric))
    settings = panel.advanced_settings
    settings.wsel_customized = threshold is not None
    settings.max_wsel_error_warn = (
        threshold if threshold is not None else default_wsel_threshold(is_metric)
    )
    _refresh_thresholds(panel)


def save_preferences(panel: ResourcePanel, ras_exe: Path | None, path: Path | None = None) -> None:
    """Atomically save allowed defaults and update only the loaded project's WSEL unit."""
    try:
        target = _preferences_path(path)
        thresholds = _wsel_thresholds(_read_preferences(target))
        settings = panel.advanced_settings
        if panel._project_prj is not None:
            unit = wsel_unit_label(panel._is_metric)
            threshold = settings.max_wsel_error_warn
            if settings.wsel_customized and _valid_wsel_threshold(threshold, panel._is_metric):
                thresholds[unit] = threshold
            else:
                thresholds.pop(unit, None)

        scratch = panel.scratch_root()
        data = {
            "schema_version": _SCHEMA_VERSION,
            "preferred_ras_exe": str(ras_exe.absolute()) if ras_exe is not None else None,
            "max_workers": panel.max_workers,
            "num_cores": panel.num_cores,
            "ram_per_worker_gb": panel.ram_per_worker_gb,
            "scratch_root": str(scratch.absolute()) if scratch is not None else None,
            "affinity_mode": settings.affinity_mode.value,
            "max_runtime_minutes": settings.max_runtime_minutes,
            "max_vol_error_pct_warn": settings.max_vol_error_pct_warn,
            "wsel_thresholds": thresholds,
            "keep_failed": panel.keep_failed_check.isChecked(),
            "smart_skip": panel.smart_skip_check.isChecked(),
            "compute_sha256": settings.compute_sha256,
            "dedup_check": panel.dedup_check.isChecked(),
        }
        content = (json.dumps(data, indent=2, allow_nan=False) + "\n").encode("utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        # QSaveFile stages a sibling temporary file and replaces target on commit.
        file = QSaveFile(str(target))
        if not file.open(QIODevice.OpenModeFlag.WriteOnly):
            raise OSError(file.errorString())
        if file.write(content) != len(content):
            file.cancelWriting()
            raise OSError(file.errorString())
        if not file.commit():
            raise OSError(file.errorString())
    except (OSError, ValueError) as exc:
        logger.warning("Could not save desktop preferences: %s", exc)
