"""Incremental run manifest writer, QA report exports, and resume/retry selection."""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import math
import os
import platform
import re
import socket
import tempfile
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psutil

from ras_parallel_runner import __version__
from ras_parallel_runner.engine import hardware
from ras_parallel_runner.engine._copyback import check_unlinked
from ras_parallel_runner.engine._workspace_fs import (
    _replace_temp_file,
    _unlink_temp_file,
)
from ras_parallel_runner.models import BatchConfig, OutputMode, PlanJob, PlanState
from ras_parallel_runner.models.plan import format_limit, format_volume_error, format_wsel_number

logger = logging.getLogger(__name__)

__all__ = [
    "SCHEMA_VERSION",
    "MANIFEST_FILENAME",
    "ManifestWriter",
    "export_csv",
    "export_json",
    "export_markdown",
    "retry_plans",
]

SCHEMA_VERSION = "1.0"
MANIFEST_FILENAME = "run_manifest.json"

_PLAN_NUMBER_RE = re.compile(r"^\d{2}$")
_SHA256_CHUNK_BYTES = 1024 * 1024
_VALID_STATE_VALUES = frozenset(state.value for state in PlanState)

_CSV_COLUMNS = (
    "plan_number",
    "plan_title",
    "short_id",
    "geometry_number",
    "flow_number",
    "flow_type",
    "state",
    "completion_verified",
    "has_warnings",
    "started_at",
    "finished_at",
    "wall_seconds",
    "solver_seconds",
    "geompre_seconds",
    "unsteady_seconds",
    "postprocess_seconds",
    "max_iterations",
    "volume_error_pct",
    "max_wsel_error",
    "warning_count",
    "error_count",
    "summary_message",
    "output_hdf",
    "output_hdf_size_bytes",
    "output_hdf_sha256",
    "retained_worker_dir",
    "wsel_unit",
    "runner_version",
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _dt_to_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.isoformat(timespec="seconds")
    return value.astimezone(UTC).isoformat(timespec="seconds")


def _finite_float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _normalize_path_key(path_value: str | Path) -> str:
    raw = str(path_value).strip()
    if not raw:
        return ""
    resolved = Path(raw).resolve(strict=False)
    return os.path.normcase(os.path.normpath(str(resolved)))


def _detect_host_specs() -> dict[str, Any]:
    """Capture host machine CPU, RAM, and OS metadata."""
    physical_cores: int | None = None
    logical_cores: int | None = None
    total_ram_gb: float | None = None
    available_ram_gb: float | None = None
    p_cores: int | None = None
    e_cores: int | None = None

    try:
        info = hardware.detect_hardware()
        physical_cores = info.physical_cores
        logical_cores = info.logical_cores
        total_ram_gb = round(info.total_ram_gb, 2)
        available_ram_gb = round(info.available_ram_gb, 2)
        p_cores = info.p_cores
        e_cores = info.e_cores
    except Exception as exc:
        logger.debug("Falling back to basic host spec detection: %s", exc)
        logical_cores = os.cpu_count()
        physical_cores = psutil.cpu_count(logical=False) or logical_cores
        try:
            vm = psutil.virtual_memory()
            bytes_per_gb = float(1024**3)
            total_ram_gb = round(vm.total / bytes_per_gb, 2)
            available_ram_gb = round(vm.available / bytes_per_gb, 2)
        except Exception:
            pass

    return {
        "hostname": socket.gethostname(),
        "os": platform.platform(),
        "os_system": platform.system(),
        "os_release": platform.release(),
        "machine": platform.machine(),
        "python_version": platform.python_version(),
        "physical_cores": physical_cores,
        "logical_cores": logical_cores,
        "p_cores": p_cores,
        "e_cores": e_cores,
        "total_ram_gb": total_ram_gb,
        "available_ram_gb": available_ram_gb,
    }


def _atomic_write_text(target: Path, content: str) -> None:
    """Write ``content`` to ``target`` atomically using a sibling temp file + ``os.replace``."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        # A short-lived reader can also cause WinError 5 on replacement,
        # which doesn't qualify for the longer sharing-violation backoff.
        _replace_temp_file(tmp_path, target, default_retries=3)
        tmp_path = None
    finally:
        if tmp_path is not None:
            _unlink_temp_file(tmp_path)


def _compute_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_SHA256_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _build_summary_counts(jobs: Sequence[PlanJob]) -> dict[str, int]:
    summary: dict[str, int] = {
        "total": len(jobs),
        PlanState.COMPLETED.value: 0,
        PlanState.COMPLETED_WITH_WARNINGS.value: 0,
        PlanState.SKIPPED.value: 0,
        PlanState.FAILED.value: 0,
        PlanState.CANCELLED.value: 0,
        PlanState.PENDING.value: 0,
    }
    for job in jobs:
        key = job.state.value
        summary[key] = summary.get(key, 0) + 1
    return summary


class ManifestWriter:
    """Write fresh atomic ``run_manifest.json`` snapshots incrementally during a batch.

    Thread-safety note: ``BatchScheduler`` serializes calls to ``write()``.
    """

    def __init__(
        self,
        config: BatchConfig,
        destination: Path,
        jobs: list[PlanJob],
    ) -> None:
        self._config = config
        self._destination = Path(destination)
        self._jobs = jobs
        self.path: Path = self._destination / MANIFEST_FILENAME
        self._run_id = uuid.uuid4().hex[:12]
        self._created_at = _utc_now_iso()
        self._last_snapshot: str | None = None
        self._host = _detect_host_specs()
        self._sha256_cache: dict[tuple[str, int, int], str] = {}

    def _inspect_artifact(
        self, output_hdf: Path | None
    ) -> tuple[int | None, str | None, str | None]:
        """Return ``(size_bytes, mtime_iso, sha256_or_none)`` for ``output_hdf``."""
        if output_hdf is None:
            return None, None, None
        hdf_path = Path(output_hdf)
        try:
            st = hdf_path.stat()
        except OSError:
            return None, None, None
        if not hdf_path.is_file():
            return None, None, None

        size_bytes = int(st.st_size)
        mtime_iso = datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat(
            timespec="seconds"
        )
        sha256_hex: str | None = None
        if self._config.compute_sha256:
            cache_key = (
                _normalize_path_key(hdf_path),
                size_bytes,
                int(st.st_mtime_ns),
            )
            cached = self._sha256_cache.get(cache_key)
            if cached is not None:
                sha256_hex = cached
            else:
                try:
                    sha256_hex = _compute_file_sha256(hdf_path)
                    self._sha256_cache[cache_key] = sha256_hex
                except OSError as exc:
                    logger.warning("Failed to compute SHA-256 for %s: %s", hdf_path, exc)
                    sha256_hex = None

        return size_bytes, mtime_iso, sha256_hex

    def _serialize_job(self, job: PlanJob) -> dict[str, Any]:
        desc = job.descriptor
        qa = job.qa
        output_hdf = qa.output_hdf

        wall_seconds = _finite_float_or_none(qa.wall_seconds)
        if wall_seconds is None:
            wall_seconds = 0.0
        if wall_seconds == 0.0 and job.started_at is not None and job.finished_at is not None:
            elapsed = (job.finished_at - job.started_at).total_seconds()
            if math.isfinite(elapsed) and elapsed > 0.0:
                wall_seconds = elapsed

        size_bytes, mtime_iso, sha256_hex = self._inspect_artifact(output_hdf)

        return {
            "plan_number": str(desc.plan_number),
            "plan_tag": desc.plan_tag,
            "plan_title": desc.plan_title,
            "short_id": desc.short_id,
            "geometry_number": desc.geometry_number,
            "flow_number": desc.flow_number,
            "is_steady": bool(desc.is_steady),
            "flow_type": desc.flow_type_label,
            "state": job.state.value,
            "worker_id": job.worker_id,
            "stage": job.stage,
            "status_message": job.status_message,
            "started_at": _dt_to_iso(job.started_at),
            "finished_at": _dt_to_iso(job.finished_at),
            "wall_seconds": round(wall_seconds, 3),
            "solver_seconds": _finite_float_or_none(qa.solver_seconds),
            "geompre_seconds": _finite_float_or_none(qa.geompre_seconds),
            "unsteady_seconds": _finite_float_or_none(qa.unsteady_seconds),
            "postprocess_seconds": _finite_float_or_none(qa.postprocess_seconds),
            "max_iterations": qa.max_iterations,
            "completion_verified": bool(qa.completion_verified),
            "has_warnings": job.needs_review,
            "volume_error_pct": _finite_float_or_none(qa.volume_error_pct),
            "max_wsel_error": _finite_float_or_none(qa.max_wsel_error),
            "warning_count": int(qa.warning_count),
            "error_count": int(qa.error_count),
            "summary_message": qa.summary_message,
            "compute_messages_tail": list(qa.compute_messages_tail),
            "output_hdf": str(output_hdf) if output_hdf is not None else None,
            "output_hdf_size_bytes": size_bytes,
            "output_hdf_mtime": mtime_iso,
            "output_hdf_sha256": sha256_hex,
            "retained_worker_dir": (
                str(qa.retained_worker_dir) if qa.retained_worker_dir is not None else None
            ),
        }

    def build_payload(self) -> dict[str, Any]:
        """Build a fresh JSON-serializable manifest dictionary from current job states."""
        now_iso = _utc_now_iso()
        cfg = self._config
        project_prj = Path(cfg.project_prj)
        project = {
            "project_prj": str(project_prj),
            "project_name": project_prj.stem,
            "destination": str(
                project_prj.parent if cfg.output_mode is OutputMode.IN_PLACE else self._destination
            ),
        }
        if cfg.experiment_source_prj is not None:
            # Only the seeded trial copy survives cleanup with the sampled inputs.
            # Use it for retry from the very first (possibly interrupted) manifest.
            project["project_prj"] = str(self._destination / project_prj.name)
            project["experiment_source_prj"] = str(cfg.experiment_source_prj)
        return {
            "schema_version": SCHEMA_VERSION,
            "runner_version": __version__,
            "wsel_unit": cfg.project_units,
            "run_id": self._run_id,
            "timestamp": now_iso,
            "created_at": self._created_at,
            "updated_at": now_iso,
            "host": dict(self._host),
            "project": project,
            "hecras": {
                "ras_exe": str(cfg.ras_exe),
                "ras_version": cfg.ras_version,
            },
            "settings": {
                "selected_plans": [str(p) for p in cfg.selected_plans],
                "max_workers": int(cfg.max_workers),
                "num_cores": int(cfg.num_cores),
                "ram_per_worker_gb": cfg.ram_per_worker_gb,
                "total_solver_cores": int(cfg.total_solver_cores),
                "output_mode": cfg.output_mode.value,
                "affinity_mode": cfg.affinity_mode.value,
                "affinity_masks": [list(mask) for mask in cfg.affinity_masks],
                "import_external_inputs": cfg.import_external_inputs,
                "execution_backend": cfg.remote_backend or "local",
                "queue_order": cfg.queue_order.value,
                "smart_skip": bool(cfg.smart_skip),
                "dedup_geompre": bool(cfg.dedup_geompre),
                "clear_geompre": bool(cfg.clear_geompre),
                "force_geompre": bool(cfg.force_geompre),
                "keep_failed_workers": bool(cfg.keep_failed_workers),
                "max_runtime_seconds": _finite_float_or_none(cfg.max_runtime_seconds),
                "max_vol_error_pct_warn": _finite_float_or_none(cfg.max_vol_error_pct_warn),
                "max_wsel_error_warn": _finite_float_or_none(cfg.max_wsel_error_warn),
                "compute_sha256": bool(cfg.compute_sha256),
            },
            "summary": _build_summary_counts(self._jobs),
            "plans": [self._serialize_job(job) for job in self._jobs],
        }

    def write(self) -> None:
        """Atomically write the latest manifest snapshot to ``self.path``."""
        self._last_snapshot = None
        self._last_snapshot = json.dumps(self.build_payload(), indent=2, allow_nan=False) + "\n"
        _atomic_write_text(self.path, self._last_snapshot)

    def retry_write(self) -> None:
        """Republish the final snapshot, preserving run identity and recorded hashes."""
        check_unlinked(self.path)
        if self.path.exists() and _load_manifest(self.path).get("run_id") != self._run_id:
            raise ValueError(f"A different run owns {self.path}")
        if self._last_snapshot is None:
            self.write()
        else:
            _atomic_write_text(self.path, self._last_snapshot)


def _load_manifest(manifest_path: Path) -> dict[str, Any]:
    """Read and validate a ``run_manifest.json`` file."""
    path = Path(manifest_path)
    if not path.exists():
        raise FileNotFoundError(f"Manifest file not found: {path}")
    if not path.is_file():
        raise ValueError(f"Manifest path is not a regular file: {path}")

    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Unable to read manifest file {path}: {exc}") from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed manifest JSON in {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError(f"Manifest root must be a JSON object in {path}")

    plans = data.get("plans")
    if not isinstance(plans, list):
        raise ValueError(f"Manifest is missing a valid 'plans' list in {path}")

    for idx, entry in enumerate(plans):
        if not isinstance(entry, dict):
            raise ValueError(f"Manifest plan entry at index {idx} must be a JSON object")

    return data


def _extract_manifest_project_prj(data: dict[str, Any]) -> str:
    project = data.get("project")
    if isinstance(project, dict):
        prj = project.get("project_prj")
        if isinstance(prj, str) and prj.strip():
            return prj.strip()
    top_level = data.get("project_prj")
    if isinstance(top_level, str) and top_level.strip():
        return top_level.strip()
    raise ValueError("Manifest is missing source 'project.project_prj' path")


def retry_plans(
    manifest_path: Path,
    project_prj: Path,
    *,
    include_warnings: bool = False,
) -> list[str]:
    """Return two-digit plan numbers from ``manifest_path`` that should be retried.

    Validates that the manifest is well-formed and belongs to ``project_prj``.
    Includes failures, cancellations and interrupted jobs. With ``include_warnings``,
    also retry completed or skipped plans marked for hydraulic review.
    """
    if project_prj is None or not str(project_prj).strip():
        raise ValueError("project_prj must be a non-empty path")

    data = _load_manifest(manifest_path)
    manifest_prj = _extract_manifest_project_prj(data)

    expected_key = _normalize_path_key(project_prj)
    actual_key = _normalize_path_key(manifest_prj)
    if not expected_key or expected_key != actual_key:
        raise ValueError(
            f"Manifest project mismatch: manifest is for '{manifest_prj}', "
            f"but current project is '{project_prj}'"
        )

    return _retry_plan_numbers(data, include_warnings=include_warnings)


def unfinished_manifest(manifest_path: Path) -> tuple[Path, list[str]]:
    """Inspect unfinished plans without accessing any paths supplied by a manifest."""
    data = _load_manifest(manifest_path)
    return Path(_extract_manifest_project_prj(data)), _retry_plan_numbers(data)


def _retry_plan_numbers(data: dict[str, Any], *, include_warnings: bool = False) -> list[str]:
    done_states = {PlanState.COMPLETED.value, PlanState.SKIPPED.value}
    if not include_warnings:
        done_states.add(PlanState.COMPLETED_WITH_WARNINGS.value)

    retryable: list[str] = []
    seen: set[str] = set()

    for idx, record in enumerate(data["plans"]):
        raw_plan_num = record.get("plan_number")
        if not isinstance(raw_plan_num, str):
            raise ValueError(
                f"Manifest plan entry at index {idx} has non-string plan_number: {raw_plan_num!r}"
            )
        plan_num = raw_plan_num.strip()
        if not _PLAN_NUMBER_RE.fullmatch(plan_num):
            raise ValueError(
                f"Manifest plan entry at index {idx} has invalid two-digit plan_number: "
                f"{raw_plan_num!r}"
            )

        raw_state = record.get("state")
        if not isinstance(raw_state, str) or not raw_state.strip():
            raise ValueError(
                f"Manifest plan p{plan_num} is missing a valid 'state' value"
            )
        state_val = raw_state.strip().lower()
        if state_val not in _VALID_STATE_VALUES:
            raise ValueError(
                f"Manifest plan p{plan_num} has unrecognized state: {raw_state!r}"
            )

        skipped_warning = (
            include_warnings and state_val == PlanState.SKIPPED.value
            and record.get("has_warnings") is True
        )
        if (state_val not in done_states or skipped_warning) and plan_num not in seen:
            seen.add(plan_num)
            retryable.append(plan_num)

    return retryable


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and not math.isfinite(value):
        return ""
    # Use round-trip precision for numeric QA fields, including near-limit values.
    return str(value)


def _validate_export_output_path(manifest_path: Path, output_path: Path) -> Path:
    """Validate that ``output_path`` is non-empty and will not overwrite ``manifest_path``."""
    if output_path is None or not str(output_path).strip():
        raise ValueError("output_path must be a non-empty path")
    src = Path(manifest_path)
    out = Path(output_path)

    # Reports can travel back to Windows alongside the manifest. Reserve
    # case variants of its filename even when exporting on a case-sensitive host.
    same_target = _normalize_path_key(src).casefold() == _normalize_path_key(out).casefold()
    if not same_target:
        try:
            same_target = src.exists() and out.exists() and os.path.samefile(src, out)
        except OSError:
            same_target = False
    if same_target:
        raise ValueError(
            f"Export output_path must not overwrite input manifest_path: {out}"
        )
    return out


def export_json(manifest_path: Path, output_path: Path) -> None:
    """Export a validated, portable copy of a run snapshot."""
    out = _validate_export_output_path(manifest_path, output_path)
    text = json.dumps(_load_manifest(manifest_path), indent=2, allow_nan=False) + "\n"
    _atomic_write_text(out, text)


def _report_metadata(data: dict[str, Any]) -> tuple[str, str]:
    # Do not attribute a legacy run to the version exporting it today.
    unit = data.get("wsel_unit")
    return unit if unit in ("ft", "m") else "unknown", str(data.get("runner_version") or "unknown")


def export_csv(manifest_path: Path, output_path: Path) -> None:
    """Export per-plan run summary and QA metrics from ``manifest_path`` to CSV."""
    out = _validate_export_output_path(manifest_path, output_path)
    data = _load_manifest(manifest_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=out.parent,
            prefix=f".{out.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            writer = csv.DictWriter(handle, fieldnames=list(_CSV_COLUMNS))
            writer.writeheader()
            unit, version = _report_metadata(data)
            for record in data["plans"]:
                row = {col: _csv_cell(record.get(col)) for col in _CSV_COLUMNS}
                row.update(wsel_unit=unit, runner_version=_csv_cell(version))
                writer.writerow(row)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_temp_file(tmp_path, out)
        tmp_path = None
    finally:
        if tmp_path is not None:
            _unlink_temp_file(tmp_path)


def _md_escape(value: Any) -> str:
    if value is None:
        return "--"
    text = str(value).replace("\r\n", " ").replace("\n", " ").replace("\r", " ").strip()
    if not text:
        return "--"
    return text.replace("|", "\\|")


def _md_float(value: Any, *, precision: int = 2, suffix: str = "") -> str:
    parsed = _finite_float_or_none(value)
    if parsed is None:
        return "--"
    return f"{parsed:.{precision}f}{suffix}"


def _md_wsel(value: Any) -> str:
    return format_wsel_number(_finite_float_or_none(value))


def export_markdown(manifest_path: Path, output_path: Path) -> None:
    """Export a structured Markdown QA report from ``manifest_path``."""
    out = _validate_export_output_path(manifest_path, output_path)
    data = _load_manifest(manifest_path)
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    hecras = data.get("hecras") if isinstance(data.get("hecras"), dict) else {}
    host = data.get("host") if isinstance(data.get("host"), dict) else {}
    settings = data.get("settings") if isinstance(data.get("settings"), dict) else {}
    summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
    plans: list[dict[str, Any]] = data["plans"]
    unit, version = _report_metadata(data)
    volume_limit = _finite_float_or_none(settings.get("max_vol_error_pct_warn"))
    wsel_limit = _finite_float_or_none(settings.get("max_wsel_error_warn"))

    lines: list[str] = [
        "# HEC-RAS Parallel Runner QA Report",
        "",
        "## Run Metadata",
        "",
        f"- **Runner version:** `{_md_escape(version)}`",
        f"- **Run ID:** `{data.get('run_id', '--')}`",
        f"- **Schema Version:** `{data.get('schema_version', '--')}`",
        f"- **Timestamp (UTC):** `{data.get('updated_at') or data.get('timestamp') or '--'}`",
        f"- **Project:** `{project.get('project_prj', '--')}`",
        f"- **Destination:** `{project.get('destination', '--')}`",
        (
            f"- **HEC-RAS:** `{hecras.get('ras_version', '--')}` "
            f"(`{hecras.get('ras_exe', '--')}`)"
        ),
        (
            f"- **Host:** `{host.get('hostname', '--')}` | `{host.get('os', '--')}` | "
            f"Cores: `{host.get('physical_cores', '--')}` physical / "
            f"`{host.get('logical_cores', '--')}` logical | "
            f"RAM: `{host.get('total_ram_gb', '--')}` GB"
        ),
        (
            f"- **Batch Settings:** workers=`{settings.get('max_workers', '--')}`, "
            f"cores/plan=`{settings.get('num_cores', '--')}`, "
            f"output_mode=`{settings.get('output_mode', '--')}`, "
            f"backend=`{settings.get('execution_backend', 'local')}`, "
            f"affinity=`{settings.get('affinity_mode', '--')}`, "
            f"vol_warn=`{format_limit(volume_limit) if volume_limit is not None else '--'}%`, "
            f"wsel_warn=`{format_limit(wsel_limit) if wsel_limit is not None else '--'} {unit}`"
        ),
        "",
        "## Batch Summary",
        "",
        f"- **Total Plans:** {summary.get('total', len(plans))}",
        f"- **Completed:** {summary.get(PlanState.COMPLETED.value, 0)}",
        (
            "- **Completed with Warnings:** "
            f"{summary.get(PlanState.COMPLETED_WITH_WARNINGS.value, 0)}"
        ),
        f"- **Skipped:** {summary.get(PlanState.SKIPPED.value, 0)}",
        f"- **Failed:** {summary.get(PlanState.FAILED.value, 0)}",
        f"- **Cancelled:** {summary.get(PlanState.CANCELLED.value, 0)}",
        "",
        "## Plan QA Results",
        "",
        (
            "| Plan | Title | Type | State | Verified | Wall (s) | Solver (s) | "
            "GeomPre (s) | Unsteady (s) | Post (s) | Max iterations | Vol Err (%) | "
            f"Max WSEL Err ({unit}) | Warnings | Errors | Summary |"
        ),
        "| --- | --- | --- | --- | --- |" + " ---: |" * 10 + " --- |",
    ]

    artifact_lines: list[str] = []
    for record in plans:
        plan_num = str(record.get("plan_number", "")).strip()
        plan_label = f"p{plan_num}" if plan_num else "--"
        verified_raw = record.get("completion_verified")
        verified = "Yes" if verified_raw is True else ("No" if verified_raw is False else "--")
        state = record.get("state")
        if state == PlanState.SKIPPED.value and record.get("has_warnings") is True:
            state = "skipped (warnings)"
        lines.append(
            "| "
            + " | ".join(
                [
                    _md_escape(plan_label),
                    _md_escape(record.get("plan_title")),
                    _md_escape(record.get("flow_type")),
                    _md_escape(state),
                    verified,
                    _md_float(record.get("wall_seconds"), precision=2),
                    _md_float(record.get("solver_seconds"), precision=2),
                    _md_float(record.get("geompre_seconds"), precision=2),
                    _md_float(record.get("unsteady_seconds")),
                    _md_float(record.get("postprocess_seconds")),
                    _md_escape(record.get("max_iterations")),
                    format_volume_error(_finite_float_or_none(record.get("volume_error_pct"))),
                    _md_wsel(record.get("max_wsel_error")),
                    _md_escape(record.get("warning_count", 0)),
                    _md_escape(record.get("error_count", 0)),
                    _md_escape(record.get("summary_message")),
                ]
            )
            + " |"
        )

        out_hdf = record.get("output_hdf")
        sha256_hex = record.get("output_hdf_sha256")
        retained = record.get("retained_worker_dir")
        if out_hdf or retained:
            details: list[str] = []
            if out_hdf:
                sha_note = f" (sha256: `{sha256_hex}`)" if sha256_hex else ""
                details.append(f"HDF: `{out_hdf}`{sha_note}")
            if retained:
                details.append(f"Retained worker: `{retained}`")
            artifact_lines.append(f"- **{plan_label}:** " + "; ".join(details))

    if artifact_lines:
        lines.extend(["", "## Artifacts & Diagnostics", "", *artifact_lines])

    lines.append("")
    _atomic_write_text(out, "\n".join(lines))
