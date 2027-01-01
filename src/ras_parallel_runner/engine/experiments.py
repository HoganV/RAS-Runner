"""Sequential project queues, throughput benchmarks, and isolated parameter sweeps."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import random
import re
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ras_commander import RasPrj

from ras_parallel_runner import __version__
from ras_parallel_runner.engine import manifest
from ras_parallel_runner.engine._workspace_fs import (
    is_link_or_junction,
    is_same_or_subpath,
    paths_overlap,
    safe_rmtree,
)
from ras_parallel_runner.engine.workspace import WorkspaceManager
from ras_parallel_runner.models.config import BatchConfig, OutputMode
from ras_parallel_runner.models.events import (
    BatchFinishedEvent,
    LogEvent,
    PlanFinishedEvent,
    PlanProgressEvent,
)
from ras_parallel_runner.models.plan import PlanDescriptor, PlanState

if TYPE_CHECKING:
    from ras_parallel_runner.ui.engine_adapter import EngineServices, SchedulerLike

ExperimentMode = Literal["queue", "benchmark", "sweep"]
_SUCCESS_STATES = {PlanState.COMPLETED, PlanState.COMPLETED_WITH_WARNINGS}
_MAX_ROWS = 1000
_FT_TO_M = 0.3048
_NUMBER = re.compile(rb"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_TRANSIENT_SUFFIXES = {".tmp", ".lock", ".lck"}


@dataclass(frozen=True)
class _Parameter:
    minimum: float
    maximum: float
    integer: bool = False
    length: bool = False


# Scalar plan options documented by ras-commander's RasPlan option tables.
_PARAMETERS = {
    "UNET Theta": _Parameter(0.6, 1.0),
    "UNET ZTol": _Parameter(0.000001, 100.0, length=True),
    "UNET MxIter": _Parameter(1, 1000, integer=True),
    "UNET D2 Theta": _Parameter(0.6, 1.0),
    "UNET D2 Z Tol": _Parameter(0.000001, 100.0, length=True),
    "UNET D2 Max Iterations": _Parameter(1, 1000, integer=True),
}
SWEEP_PARAMETERS = tuple(_PARAMETERS)


@dataclass(frozen=True)
class SweepRange:
    key: str
    low: float
    high: float

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or self.key not in _PARAMETERS:
            raise ValueError(f"Unsupported plan parameter: {self.key!r}")
        spec = _PARAMETERS[self.key]
        for value in (self.low, self.high):
            if type(value) not in (int, float) or not spec.minimum <= value <= spec.maximum:
                raise ValueError(
                    f"{self.key} bounds must be between {spec.minimum} and {spec.maximum}."
                )
            if spec.integer and value != int(value):
                raise ValueError(f"{self.key} requires whole-number bounds.")
        if self.low > self.high:
            raise ValueError(f"{self.key}: minimum exceeds maximum.")


@dataclass(frozen=True)
class SweepTemplate:
    seed: int
    trials: int
    parameters: tuple[SweepRange, ...]
    length_units: Literal["m", "ft"] | None = None

    def __post_init__(self) -> None:
        if type(self.seed) is not int or not 0 <= self.seed < 2**64:
            raise ValueError("Seed must be an integer from 0 to 18446744073709551615.")
        if type(self.trials) is not int or not 1 <= self.trials <= _MAX_ROWS:
            raise ValueError(f"Trial count must be an integer from 1 to {_MAX_ROWS}.")
        if not self.parameters or not all(isinstance(p, SweepRange) for p in self.parameters):
            raise ValueError("Add at least one supported parameter.")
        if len({p.key for p in self.parameters}) != len(self.parameters):
            raise ValueError("Each sweep parameter can be used only once.")
        if self.length_units not in (None, "m", "ft"):
            raise ValueError("Template length units must be m or ft.")
        if any(_PARAMETERS[p.key].length for p in self.parameters) and self.length_units is None:
            raise ValueError("Choose template length units for water-surface tolerances.")

    def sample(self) -> tuple[dict[str, int | float], ...]:
        """Independent uniform draws in template order; integer bounds are inclusive."""
        rng = random.Random(self.seed)
        samples = []
        for _ in range(self.trials):
            values: dict[str, int | float] = {}
            for parameter in self.parameters:
                draw = rng.random()
                if _PARAMETERS[parameter.key].integer:
                    values[parameter.key] = int(parameter.low) + int(
                        draw * (int(parameter.high) - int(parameter.low) + 1)
                    )
                else:
                    values[parameter.key] = parameter.low + draw * (parameter.high - parameter.low)
            samples.append(values)
        return tuple(samples)

    def to_dict(self) -> dict:
        return {"version": 1, **asdict(self)}

    @classmethod
    def load(cls, path: Path) -> SweepTemplate:
        path = _checked_path(path)
        if not path.is_file() or path.stat().st_size > 64 * 1024:
            raise ValueError("Select a regular sweep template JSON file under 64 KiB.")
        document = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(document, dict)
            or document.keys() != {"version", "seed", "trials", "length_units", "parameters"}
            or type(document["version"]) is not int
            or document["version"] != 1
            or not isinstance(document["parameters"], list)
            or not 1 <= len(document["parameters"]) <= len(_PARAMETERS)
        ):
            raise ValueError("Invalid version 1 sweep template.")
        parameters = []
        for entry in document["parameters"]:
            if not isinstance(entry, dict) or entry.keys() != {"key", "low", "high"}:
                raise ValueError("Each parameter needs key, low, and high fields.")
            parameters.append(SweepRange(**entry))
        return cls(
            document["seed"], document["trials"], tuple(parameters), document["length_units"]
        )

    def save(self, path: Path) -> None:
        path = _checked_path(path)
        if path.suffix.casefold() != ".json":
            raise ValueError("Save sweep templates with a .json extension.")
        _write_json(path, self.to_dict())


@dataclass(frozen=True)
class QueueEntry:
    project_prj: Path
    plans: tuple[str, ...] | None  # None means all plans in this project.

    def __post_init__(self) -> None:
        if self.plans is not None:
            _validate_plans(self.plans)


@dataclass(frozen=True)
class BenchmarkTrial:
    workers: int
    cores: int

    def __post_init__(self) -> None:
        if any(type(value) is not int or value < 1 for value in (self.workers, self.cores)):
            raise ValueError("Workers and cores per worker must be positive integers.")

    @property
    def label(self) -> str:
        return f"{self.workers} × {self.cores}"


@dataclass(frozen=True)
class TrialResult:
    index: int
    label: str
    project_prj: Path
    plans: tuple[str, ...]
    layout: BenchmarkTrial
    state: str
    project_units: str | None = None
    snapshot_sha256: str | None = None
    output_dir: Path | None = None
    manifest_path: Path | None = None
    elapsed_seconds: float | None = None
    parameters: dict[str, int | float] | None = None
    plan_results: tuple[dict, ...] = ()
    notes: tuple[str, ...] = ()
    benchmark_eligible: bool = False

    @property
    def verified_plans(self) -> int:
        return sum(plan["verified_output"] for plan in self.plan_results)


@dataclass(frozen=True)
class BenchmarkSummary:
    baseline_trial: int
    recommended_trial: int
    speedups: dict[int, float]


@dataclass(frozen=True)
class ExperimentReport:
    mode: ExperimentMode
    directory: Path
    trials: tuple[TrialResult, ...]
    cancelled: bool
    benchmark: BenchmarkSummary | None = None

    @property
    def path(self) -> Path:
        return self.directory / "experiment.json"


@dataclass(frozen=True)
class ExperimentProgress:
    index: int
    total: int
    message: str
    result: TrialResult | None = None


@dataclass(frozen=True)
class _Trial:
    entry: QueueEntry
    layout: BenchmarkTrial
    label: str
    parameters: dict[str, int | float] | None = None


@dataclass(frozen=True)
class _Snapshot:
    project: Path
    fingerprint: str
    plans: tuple[str, ...]
    descriptors: tuple[PlanDescriptor, ...]
    units: Literal["m", "ft"]
    notes: tuple[str, ...]


class _Cancelled(Exception):
    pass


def _validate_plans(plans: tuple[str, ...]) -> None:
    if not plans or any(not re.fullmatch(r"[0-9]{2}", plan) for plan in plans):
        raise ValueError("Enter two-digit plan numbers or * for all plans.")
    if len(set(plans)) != len(plans):
        raise ValueError("Plan numbers must be unique within a batch.")


def _checked_path(path: Path) -> Path:
    """Check the lexical path before resolving anything; reject redirected ancestors."""
    try:
        path = Path(path).expanduser()
    except RuntimeError as exc:
        raise ValueError(f"Could not expand path: {path}") from exc
    if ".." in path.parts:
        raise ValueError(f"Parent traversal is not allowed: {path}")
    path = path.absolute()
    for entry in (*reversed(path.parents), path):
        if entry.anchor != str(entry) and (
            any(char in entry.name for char in ':\\<>|"?*')
            or entry.name.endswith((" ", "."))
            or any(ord(char) < 32 for char in entry.name)
        ):
            raise ValueError(f"Unsafe path component: {entry}")
        try:
            st = entry.lstat()
        except FileNotFoundError:
            continue
        if (
            is_link_or_junction(entry)
            or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode))
        ):
            raise ValueError(f"Refusing link, reparse point, or special file: {entry}")
    return path


def _checked_project(path: Path) -> Path:
    project = _checked_path(path)
    if (
        project.suffix.casefold() != ".prj"
        or not project.is_file()
        or project.parent == project.parent.parent
    ):
        raise ValueError(f"Select a .prj file in a dedicated project folder: {project}")
    return project


def _write_json(path: Path, document: dict) -> None:
    content = json.dumps(document, indent=2, default=str, allow_nan=False) + "\n"
    manifest._atomic_write_text(path, content)


def _copy_tree(
    source: Path, destination: Path, checkpoint: Callable[[], None], *, fingerprint: bool
) -> str:
    """Copy only regular files; retain source mtimes without propagating writable aliases."""
    directories: list[tuple[Path, os.stat_result]] = []
    files: list[tuple[Path, os.stat_result]] = []
    for root, names, filenames in os.walk(source, onerror=_raise_os_error):
        checkpoint()
        directory = _checked_path(Path(root))
        relative = directory.relative_to(source)
        if len(relative.parts) > 64:
            raise ValueError(f"Project nesting exceeds 64 levels: {directory}")
        directories.append((relative, directory.stat()))
        seen: set[str] = set()
        for name in sorted(names + filenames):
            path = _checked_path(directory / name)
            folded = name.casefold()
            if folded in seen:
                raise ValueError(f"Case-insensitive filename collision: {path}")
            seen.add(folded)
            # Generated files can be model inputs (e.g. a referenced .rst).
            # Leave that distinction to WorkspaceManager.
            if path.is_file() and path.suffix.casefold() not in _TRANSIENT_SUFFIXES:
                files.append((path.relative_to(source), path.stat()))

    required_bytes = sum(info.st_size for _, info in files)
    if shutil.disk_usage(destination).free < required_bytes:
        raise OSError(f"Not enough free space for a {required_bytes:,}-byte model snapshot.")
    for relative, _ in directories:
        (destination / relative).mkdir(exist_ok=True)

    tree_hash = hashlib.sha256()
    for relative, expected in sorted(files):
        checkpoint()
        src = _checked_path(source / relative)
        dst = destination / relative
        file_hash = hashlib.sha256()
        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        with os.fdopen(os.open(src, flags), "rb") as reader, dst.open("xb") as writer:
            _check_unchanged(src, os.fstat(reader.fileno()), expected)
            while chunk := reader.read(1024 * 1024):
                checkpoint()
                writer.write(chunk)
                if fingerprint:
                    file_hash.update(chunk)
            _check_unchanged(src, os.fstat(reader.fileno()), expected)
        os.utime(dst, ns=(expected.st_atime_ns, expected.st_mtime_ns))
        if fingerprint:
            tree_hash.update(relative.as_posix().encode("utf-8", "surrogateescape") + b"\0")
            tree_hash.update(file_hash.digest())
    for relative, expected in (*directories, *files):
        checkpoint()
        src = _checked_path(source / relative)
        _check_unchanged(src, src.stat(), expected)
    return tree_hash.hexdigest() if fingerprint else ""


def _raise_os_error(error: OSError) -> None:
    raise error


def _check_unchanged(path: Path, actual: os.stat_result, expected: os.stat_result) -> None:
    if (
        stat.S_IFMT(actual.st_mode) != stat.S_IFMT(expected.st_mode)
        or not os.path.samestat(actual, expected)
        or (actual.st_size, actual.st_mtime_ns) != (expected.st_size, expected.st_mtime_ns)
    ):
        raise ValueError(f"Project path changed while taking a snapshot: {path}")


def _override_plan(data: bytes, parameters: dict[str, int | float], path: Path) -> bytes:
    """Replace unique numeric values, retaining original encoding, spacing, and line endings."""
    matches: dict[str, int] = {}
    lines = data.splitlines(keepends=True)
    in_description = False
    in_named_area = False
    keys = {key.lower().encode("ascii"): key for key in parameters}
    for index, line in enumerate(lines):
        body = line.rstrip(b"\r\n")
        marker = body.strip().upper()
        if marker.startswith(b"BEGIN DESCRIPTION"):
            in_description = True
        elif marker.startswith(b"END DESCRIPTION"):
            in_description = False
        if in_description:
            continue
        raw_key, separator, raw_value = body.partition(b"=")
        key_bytes = raw_key.removeprefix(b"\xef\xbb\xbf").strip(b" \t")
        normalized = b" ".join(key_bytes.lower().split())
        if separator and normalized == b"unet d2 name":
            in_named_area = True
        if not separator or normalized not in keys:
            continue
        key = keys[normalized]
        if key_bytes != key.encode("ascii"):
            raise ValueError(f"{path.name}: {key} must use the exact plan key.")
        if key in matches or (key.startswith("UNET D2 ") and in_named_area):
            raise ValueError(f"{path.name}: {key} must be a unique global plan option.")
        match = re.fullmatch(rb"([ \t]*)(\S+)([ \t]*)", raw_value)
        if match is None or not _NUMBER.fullmatch(match[2]):
            raise ValueError(f"{path.name}: {key} must contain one numeric scalar.")
        value = format(Decimal(str(parameters[key])), "f").encode("ascii")
        lines[index] = raw_key + separator + match[1] + value + match[3] + line[len(body) :]
        matches[key] = index
    if missing := parameters.keys() - matches.keys():
        raise ValueError(f"{path.name} does not contain: {', '.join(sorted(missing))}.")
    return b"".join(lines)


def _plan_result(event: PlanFinishedEvent, dest: Path) -> dict:
    metrics = event.metrics
    verified = (
        event.state in _SUCCESS_STATES
        and metrics.completion_verified
        and _is_output_file(metrics.output_hdf, dest)
    )
    values = {
        name: value
        for name in (
            "wall_seconds",
            "solver_seconds",
            "geompre_seconds",
            "postprocess_seconds",
            "volume_error_pct",
            "max_wsel_error",
            "max_iterations",
        )
        if (value := getattr(metrics, name)) is not None and math.isfinite(value)
    }
    return {
        "plan": event.plan_number,
        "state": event.state.value,
        "verified_output": verified,
        "completion_verified": metrics.completion_verified,
        "output_hdf": metrics.output_hdf,
        "retained_worker_dir": metrics.retained_worker_dir,
        "message": metrics.summary_message,
        "warning_count": metrics.warning_count,
        "error_count": metrics.error_count,
        **values,
    }


def _is_output_file(path: Path | None, dest: Path) -> bool:
    if path is None:
        return False
    try:
        checked = _checked_path(path)
        return checked.is_file() and is_same_or_subpath(checked, dest)
    except (OSError, ValueError):
        return False


class ExperimentRunner:
    """Single-use experiment coordinator. Call run in a background thread; cancel is thread-safe."""

    def __init__(
        self,
        config: BatchConfig,
        *,
        services: EngineServices,
        mode: ExperimentMode,
        output_parent: Path,
        queue: tuple[QueueEntry, ...] = (),
        benchmark: tuple[BenchmarkTrial, ...] = (),
        sweep: SweepTemplate | None = None,
        emit: Callable[[ExperimentProgress], None] | None = None,
    ) -> None:
        if config.remote_profile is not None:
            raise ValueError("Experiments currently require a local HEC-RAS configuration.")
        self._config = replace(config, selected_plans=list(config.selected_plans))
        self._services = services
        self._mode = mode
        self._output_parent = output_parent
        self._sweep = sweep
        self._emit = emit
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._started = False
        self._scheduler: SchedulerLike | None = None
        layout = BenchmarkTrial(config.max_workers, config.num_cores)

        if mode == "queue" and 1 <= len(queue) <= _MAX_ROWS:
            self._trials = tuple(_Trial(entry, layout, entry.project_prj.name) for entry in queue)
        elif mode == "benchmark" and 2 <= len(benchmark) <= _MAX_ROWS:
            entry = QueueEntry(config.project_prj, tuple(config.selected_plans))
            if len(set(benchmark)) != len(benchmark):
                raise ValueError("Benchmark worker/core pairs must be distinct.")
            if any(trial.workers > len(config.selected_plans) for trial in benchmark):
                raise ValueError("Benchmark workers cannot exceed the number of selected plans.")
            self._trials = tuple(_Trial(entry, trial, trial.label) for trial in benchmark)
        elif mode == "sweep" and sweep is not None:
            entry = QueueEntry(config.project_prj, tuple(config.selected_plans))
            self._trials = tuple(
                _Trial(entry, layout, f"Sample {index}", values)
                for index, values in enumerate(sweep.sample(), start=1)
            )
        else:
            raise ValueError("Add queue entries, two benchmark trials, or a sweep template.")

    def cancel(self) -> None:
        with self._lock:
            self._cancel.set()
            scheduler = self._scheduler
        if scheduler is not None:
            scheduler.cancel_all()

    def _checkpoint(self) -> None:
        if self._cancel.is_set():
            raise _Cancelled

    def _progress(self, index: int, message: str, result: TrialResult | None = None) -> None:
        if self._emit is not None:
            self._emit(ExperimentProgress(index, len(self._trials), message, result))

    def _cleanup_temp_dir(self, path: Path, *, index: int = 0) -> None:
        try:
            safe_rmtree(path)
        except OSError as exc:
            message = f"Warning: could not remove temporary directory {path}: {exc}"
            logging.getLogger(__name__).warning(message)
            self._progress(index, message)

    @contextmanager
    def _temp_dir(self, prefix: str, parent: Path, *, index: int = 0) -> Iterator[Path]:
        path = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
        try:
            yield path
        finally:
            self._cleanup_temp_dir(path, index=index)

    def _allocate(self) -> tuple[Path, dict[Path, Path | str], Path]:
        projects: dict[Path, Path | str] = {}
        for path in dict.fromkeys(
            (self._config.project_prj, *(trial.entry.project_prj for trial in self._trials))
        ):
            try:
                projects[path] = _checked_project(path)
            except (OSError, ValueError) as exc:
                if self._mode != "queue":
                    raise
                projects[path] = str(exc)
        output = _checked_path(self._output_parent)
        scratch = _checked_path(self._config.scratch_root)
        if output == output.parent or scratch == scratch.parent or paths_overlap(output, scratch):
            raise ValueError("Use separate, non-overlapping output and scratch folders.")
        for project in {path for path in projects.values() if isinstance(path, Path)}:
            if is_same_or_subpath(output, project.parent) or paths_overlap(scratch, project.parent):
                raise ValueError(
                    f"Output and scratch folders must be outside source: {project.parent}"
                )
        # The budget uses the requested layout (before any scheduler worker cap).
        for layout in dict.fromkeys(trial.layout for trial in self._trials):
            self._check_budget(layout)
        output.mkdir(parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix=f"{self._mode}-", dir=output))
        return directory, projects, scratch

    def _check_budget(self, layout: BenchmarkTrial) -> str | None:
        level, message = self._services.assess_budget(
            self._services.detect_hardware(), layout.workers, layout.cores,
            ram_per_worker_gb=self._config.ram_per_worker_gb,
        )
        if level not in {"green", "amber"}:
            raise ValueError(f"{layout.label}: {message}")
        return message if level == "amber" else None

    def _snapshot(self, project: Path, entry: QueueEntry, destination: Path) -> _Snapshot:
        fingerprint = _copy_tree(project.parent, destination, self._checkpoint, fingerprint=True)
        copy = destination / project.name
        self._checkpoint()
        # Use the same active-path checks as scheduler preflight, before asking RasPrj to load.
        inspection = replace(
            self._config,
            project_prj=copy,
            selected_plans=list(entry.plans or ()),
            output_mode=OutputMode.WORKING_COPY,
            import_external_inputs=False,
        )
        inventory = WorkspaceManager(inspection)._scan_source_project()
        loaded = self._services.load_project(copy, self._config.ras_exe)
        self._checkpoint()
        if _checked_path(loaded.project_prj) != copy:
            raise ValueError(f"Project loader returned a different project for {copy.name}.")
        if external := getattr(loaded, "external_paths", ()):
            raise ValueError(f"{copy.name} has external project references: {', '.join(external)}")
        by_number = {plan.plan_number: plan for plan in loaded.plans}
        if len(by_number) != len(loaded.plans):
            raise ValueError(f"Project {copy.name} has duplicate plan numbers.")
        selected = tuple(by_number) if entry.plans is None else entry.plans
        _validate_plans(selected)
        if missing := set(selected) - by_number.keys():
            raise ValueError(f"{copy.name}: plan(s) not found: {', '.join(sorted(missing))}")
        descriptors = tuple(by_number[number] for number in selected)
        for plan in descriptors:
            plan_file = plan.plan_file or copy.with_suffix(f".p{plan.plan_number}")
            if not _checked_path(plan_file).is_file():
                raise ValueError(f"Plan p{plan.plan_number} file is missing: {plan_file}")
            for path in (plan_file, *plan.input_files, *plan.input_dirs):
                if not is_same_or_subpath(_checked_path(path), destination):
                    raise ValueError(
                        f"Plan p{plan.plan_number} uses a path outside its copy: {path}"
                    )
        units: Literal["m", "ft"] = "m" if loaded.is_metric else "ft"
        notes = tuple(dict.fromkeys((*inventory.warnings, *loaded.warnings)))
        return _Snapshot(copy, fingerprint, selected, descriptors, units, notes)

    def run(self) -> ExperimentReport:
        with self._lock:
            if self._started:
                raise RuntimeError("An ExperimentRunner can only be run once.")
            self._started = True
        directory, projects, scratch = self._allocate()
        base = projects[self._config.project_prj]
        base_units = "ft"
        if isinstance(base, Path):
            try:
                base_units = RasPrj.get_project_units(_checked_path(base)) or "ft"
            except (OSError, ValueError):
                if self._mode != "queue":
                    raise
        results = []
        for index, trial in enumerate(self._trials, start=1):
            project = projects[trial.entry.project_prj]
            results.append(
                TrialResult(
                    index,
                    trial.label,
                    project if isinstance(project, Path) else trial.entry.project_prj,
                    trial.entry.plans or (),
                    trial.layout,
                    "not_run",
                    parameters=trial.parameters,
                )
            )
        report = self._report(directory, results)
        self._progress(0, f"Output: {directory}")
        with self._temp_dir("inputs-", directory) as input_root:
            reference = None
            for index, (trial, result) in enumerate(zip(self._trials, results, strict=True)):
                if self._cancel.is_set():
                    break
                self._progress(result.index, f"{trial.label}: preparing isolated inputs…")
                queue_model: Path | None = None
                try:
                    project = projects[trial.entry.project_prj]
                    if isinstance(project, str):
                        raise ValueError(project)
                    if reference is None or self._mode == "queue":
                        project = _checked_project(project)
                        model = (
                            input_root / f"model-{result.index:04d}"
                            if self._mode == "queue"
                            else input_root / "model"
                        )
                        if self._mode == "queue":
                            queue_model = model
                        model.mkdir()
                        reference = self._snapshot(project, trial.entry, model)
                        if self._sweep is not None:
                            assert result.parameters is not None
                            _sweep_updates(
                                self._sweep,
                                result.parameters,
                                reference.descriptors,
                                reference.project,
                                reference.units,
                            )
                    result = replace(
                        result,
                        plans=reference.plans,
                        project_units=reference.units,
                        snapshot_sha256=reference.fingerprint,
                        notes=reference.notes,
                    )
                    result = self._execute_trial(result, reference, base_units, scratch, directory)
                except _Cancelled:
                    result = replace(result, state="cancelled")
                except Exception as exc:
                    result = replace(result, state="failed", notes=(*result.notes, str(exc)))
                finally:
                    if queue_model is not None:
                        self._cleanup_temp_dir(queue_model, index=result.index)
                results[index] = result
                report = self._report(directory, results)
                self._progress(
                    result.index, f"{trial.label}: {result.state.replace('_', ' ')}", result
                )
                # Benchmark and sweep share a single baseline; if it could not be loaded,
                # there is no independent model to fall back to for the remaining trials.
                if result.project_units is None and self._mode != "queue":
                    break
        if report.cancelled != self._cancel.is_set():
            report = self._report(directory, results)
        return report

    def _execute_trial(
        self, result: TrialResult, snapshot: _Snapshot, base_units: str, scratch: Path, root: Path
    ) -> TrialResult:
        self._checkpoint()
        warning = self._check_budget(result.layout)
        if warning:
            result = replace(result, notes=(*result.notes, warning))
            self._progress(result.index, warning)
        dest = root / f"trial-{result.index:04d}"
        # Sweep overrides go on a fresh copy of the same baseline. Benchmark likewise
        # keeps its baseline independent of the scheduler and of any earlier trial.
        if self._mode == "queue":
            return self._schedule(
                result, snapshot.project, snapshot.descriptors, base_units, dest, scratch
            )
        with self._temp_dir(
            "trial-", snapshot.project.parent.parent, index=result.index
        ) as model:
            _copy_tree(snapshot.project.parent, model, self._checkpoint, fingerprint=False)
            project = model / snapshot.project.name
            descriptors = tuple(
                _rebase_plan(plan, snapshot.project.parent, model) for plan in snapshot.descriptors
            )
            if result.parameters is not None:
                assert self._sweep is not None
                updates = _sweep_updates(
                    self._sweep, result.parameters, descriptors, project, snapshot.units
                )
                for path, content in updates:
                    path.write_bytes(content)
            return self._schedule(result, project, descriptors, base_units, dest, scratch)

    def _schedule(
        self,
        result: TrialResult,
        project: Path,
        descriptors: tuple[PlanDescriptor, ...],
        base_units: str,
        dest: Path,
        scratch: Path,
    ) -> TrialResult:
        config = self._config
        threshold = config.max_wsel_error_warn
        if base_units != result.project_units:
            threshold = threshold * _FT_TO_M if base_units == "ft" else threshold / _FT_TO_M
        layout = result.layout
        same_layout = (layout.workers, layout.cores) == (config.max_workers, config.num_cores)
        batch = replace(
            config,
            project_prj=project,
            experiment_source_prj=result.project_prj,
            project_units=result.project_units,
            selected_plans=list(result.plans),
            output_mode=OutputMode.WORKING_COPY,
            dest_folder=dest,
            scratch_root=scratch,
            max_workers=layout.workers,
            num_cores=layout.cores,
            smart_skip=False,
            in_place_confirmed=False,
            import_external_inputs=False,
            affinity_masks=config.affinity_masks
            if same_layout and self._mode != "benchmark"
            else (),
            max_wsel_error_warn=threshold,
        )
        capture = _BatchEvents(
            lambda message: self._progress(result.index, f"{result.label}: {message}")
        )
        scheduler = self._services.create_scheduler(batch, list(descriptors), capture)
        with self._lock:
            self._checkpoint()
            self._scheduler = scheduler
        started = time.monotonic()
        failure = None
        try:
            self._progress(result.index, f"{result.label}: running {len(result.plans)} plan(s)…")
            scheduler.run()
        except Exception as exc:
            failure = str(exc)
        finally:
            elapsed = time.monotonic() - started
            with self._lock:
                self._scheduler = None
        result = capture.result(
            result, dest, elapsed, cancelled=self._cancel.is_set(), failure=failure
        )
        return result

    def _report(self, directory: Path, results: list[TrialResult]) -> ExperimentReport:
        benchmark = _summarize_benchmark(results) if self._mode == "benchmark" else None
        report = ExperimentReport(
            self._mode, directory, tuple(results), self._cancel.is_set(), benchmark
        )
        _write_json(
            report.path,
            {
                "version": 1,
                "runner_version": __version__,
                "ras_version": self._config.ras_version,
                "ras_exe": self._config.ras_exe,
                "template": self._sweep.to_dict() if self._sweep is not None else None,
                **asdict(report),
            },
        )
        return report


def _rebase_plan(plan: PlanDescriptor, source: Path, destination: Path) -> PlanDescriptor:
    def rebase(path: Path | None) -> Path | None:
        return None if path is None else destination / path.absolute().relative_to(source)

    return replace(
        plan,
        plan_file=rebase(plan.plan_file),
        hdf_file=None,
        input_files=tuple(rebase(path) for path in plan.input_files),
        input_dirs=tuple(rebase(path) for path in plan.input_dirs),
    )


def _sweep_updates(
    template: SweepTemplate,
    values: dict[str, int | float],
    plans: tuple[PlanDescriptor, ...],
    project: Path,
    units: str,
) -> list[tuple[Path, bytes]]:
    if any(_PARAMETERS[key].length for key in values) and units != template.length_units:
        raise ValueError(
            f"Template tolerances are in {template.length_units}; this project uses {units}."
        )
    updates = []
    for plan in plans:
        if plan.is_steady:
            raise ValueError(
                f"Sweep options require unsteady plans (p{plan.plan_number} is steady)."
            )
        path = _checked_path(plan.plan_file or project.with_suffix(f".p{plan.plan_number}"))
        if path.parent != project.parent or path.suffix.casefold() != f".p{plan.plan_number}":
            raise ValueError(f"Unexpected sweep target for p{plan.plan_number}: {path}")
        updates.append((path, _override_plan(path.read_bytes(), values, path)))
    return updates


class _BatchEvents:
    """Collect terminal scheduler evidence without pushing worker log traffic onto the Qt queue."""

    def __init__(self, progress: Callable[[str], None]) -> None:
        self._lock = threading.Lock()
        self._plans: list[PlanFinishedEvent] = []
        self._finish: list[BatchFinishedEvent] = []
        self._logs: list[str] = []
        self._retried = False
        self._progress = progress
        self._last_progress = 0.0

    def __call__(self, event: object) -> None:
        message = ""
        with self._lock:
            if isinstance(event, PlanFinishedEvent):
                self._plans.append(event)
                message = f"p{event.plan_number} {event.state.value.replace('_', ' ')}"
            elif isinstance(event, BatchFinishedEvent):
                self._finish.append(event)
            elif isinstance(event, PlanProgressEvent):
                now = time.monotonic()
                if now - self._last_progress >= 0.25:
                    self._last_progress = now
                    message = f"p{event.plan_number}: {event.stage}"
                    if event.percent is not None and math.isfinite(event.percent):
                        message += f" ({event.percent:.0f}%)"
            elif isinstance(event, LogEvent):
                self._retried |= event.text.startswith("Retrying plan ")
                if event.level.upper() in {"WARNING", "ERROR"} and event.text not in self._logs:
                    self._logs.append(event.text)
        if message:
            self._progress(message)

    def result(
        self,
        trial: TrialResult,
        dest: Path,
        elapsed: float,
        *,
        cancelled: bool,
        failure: str | None,
    ) -> TrialResult:
        plans = sorted(self._plans, key=lambda event: event.plan_number)
        evidence = tuple(_plan_result(event, dest) for event in plans)
        manifest = self._finish[0].manifest_path if len(self._finish) == 1 else None
        manifest = manifest if _is_output_file(manifest, dest) else None
        verified = (
            sorted(event.plan_number for event in plans) == sorted(trial.plans)
            and all(plan["verified_output"] for plan in evidence)
            and manifest is not None
            and failure is None
        )
        cancelled |= any(event.state == PlanState.CANCELLED for event in plans)
        notes = [*trial.notes, *self._logs]
        if failure is not None:
            notes.append(failure)
        if not verified and not cancelled:
            notes.append(
                "Batch did not produce verified outputs for every selected plan and a manifest."
            )
        if self._retried:
            notes.append("A plan was retried; this run is excluded from benchmark comparisons.")
        # A stop during scheduler cleanup still halts the experiment after this trial.
        return replace(
            trial,
            state="verified" if verified else ("cancelled" if cancelled else "failed"),
            output_dir=dest if dest.is_dir() else None,
            manifest_path=manifest,
            plan_results=evidence,
            elapsed_seconds=elapsed,
            notes=tuple(dict.fromkeys(notes)),
            benchmark_eligible=(
                verified
                and not self._retried
                and elapsed > 0
                and all(plan["error_count"] == 0 for plan in evidence)
            ),
        )


def _summarize_benchmark(results: list[TrialResult]) -> BenchmarkSummary | None:
    comparable = [
        row for row in results if row.benchmark_eligible and row.elapsed_seconds is not None
    ]
    if len(comparable) < 2:
        return None
    baseline = comparable[0]
    comparable = [
        row
        for row in comparable
        if (row.project_prj, row.plans, row.snapshot_sha256, row.project_units)
        == (baseline.project_prj, baseline.plans, baseline.snapshot_sha256, baseline.project_units)
    ]
    if len(comparable) < 2:
        return None
    elapsed = {row.index: row.elapsed_seconds for row in comparable}
    timings = {index: seconds for index, seconds in elapsed.items() if seconds is not None}
    fastest = min(timings, key=timings.__getitem__)
    return BenchmarkSummary(
        baseline.index,
        fastest,
        {index: timings[baseline.index] / seconds for index, seconds in timings.items()},
    )
