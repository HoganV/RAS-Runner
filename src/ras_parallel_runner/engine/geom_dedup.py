"""Run and share verified native geometry preprocessing in isolated workspaces."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import psutil

from ras_parallel_runner.engine._copyback import geometry_associations
from ras_parallel_runner.engine._worker_proc import (
    ProgressReader,
    WorkerRequest,
    _load_windows_progress_reader,
    _sanitize_frozen_dll_search_path,
)
from ras_parallel_runner.engine._workspace_fs import (
    file_digest,
    is_link_or_junction,
    is_same_or_subpath,
)
from ras_parallel_runner.engine.runner import (
    PlanRunner,
    _norm_resolved_path,
    _validate_staged_not_source,
)
from ras_parallel_runner.logging_config import ensure_standard_streams
from ras_parallel_runner.models.config import BatchConfig
from ras_parallel_runner.models.events import LogEvent, PlanProgressEvent, WorkerStatusEvent
from ras_parallel_runner.models.plan import PlanDescriptor

_NUMBER = re.compile(r"[0-9]{2}")
_HECRAS_VERSION = re.compile(
    r"^HEC-RAS\s+(?P<major>\d+)\.(?P<minor>\d+)(?:\.\d+)?\b", re.IGNORECASE
)
_1D_PROPERTY_TABLES = (
    "Geometry/Cross Sections/Property Tables/XSEC Info",
    "Geometry/Cross Sections/Property Tables/XSEC Value",
)
_2D_COMPILED_DATASETS = (
    "Cells Volume Elevation Info",
    "Cells Volume Elevation Values",
    "Faces Area Elevation Info",
    "Faces Area Elevation Values",
)
_PHASE_WORKER_ID = 1  # The scheduler stages the representative in slot 1.
_NATIVE_STAGE = "Geometry Preprocessor"
_NATIVE_PROGRESS = re.compile(r"Geometry Preprocessor(?: [0-9]{1,3}\.[0-9]%)?")
_SEED_FLAGS = {"run htab": "0", "unet use existing ib tables": "-1"}
_FLAG_LABELS = {
    "run htab": "Run HTab",
    "unet use existing ib tables": "UNET Use Existing IB Tables",
}
_GEOMETRY_ONLY_FLAGS = {
    "run unet": "0",
    "run sediment": "0",
    "run postprocess": "0",
    "run post process": "0",
    "run rasmapper": "0",
    "run wqnet": "0",
}


def _geometry_tag(plan: PlanDescriptor) -> str | None:
    number = (plan.geometry_number or "").strip().lower().removeprefix("g")
    return f"g{number}" if _NUMBER.fullmatch(number) else None


def _geometry_files(prj: Path, tag: str) -> tuple[Path, Path, Path, Path]:
    base = prj.with_suffix(f".{tag}")
    number = tag[1:]
    return (
        base,
        base.with_name(f"{base.name}.hdf"),
        prj.with_suffix(f".c{number}"),
        prj.with_suffix(f".x{number}"),
    )


def _stamp(path: Path) -> list[int] | None:
    """Identify an input across copy2-based staging, or return None if absent."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return [info.st_size, info.st_mtime_ns]


def _decode_attr(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace").strip("\x00").strip()
    if hasattr(value, "decode"):
        return value.decode("utf-8", errors="replace").strip("\x00").strip()
    return str(value).strip("\x00").strip()


def _nonempty_dataset(root: Any, rel_path: str) -> bool:
    import h5py

    obj = root.get(rel_path)
    return isinstance(obj, h5py.Dataset) and obj.size > 0


def _embedded_compiled_tables_status(path: Path) -> tuple[bool, str]:
    """Qualify a HEC-RAS 7.x geometry HDF with real nonempty compiled tables."""
    import h5py

    try:
        with h5py.File(path, "r") as hdf:
            version = _decode_attr(hdf.attrs.get("File Version"))
            match = _HECRAS_VERSION.match(version)
            if not match or int(match.group("major")) < 7:
                return False, f"unsupported File Version for embedded tables: {version!r}"

            verified_families = 0
            if _nonempty_dataset(hdf, "Geometry/Cross Sections/Attributes"):
                missing_xs = [p for p in _1D_PROPERTY_TABLES if not _nonempty_dataset(hdf, p)]
                if missing_xs:
                    return False, f"missing compiled 1D tables: {', '.join(missing_xs)}"
                verified_families += 1

            areas = hdf.get("Geometry/2D Flow Areas")
            if isinstance(areas, h5py.Group):
                populated_areas = [
                    (name, item)
                    for name, item in areas.items()
                    if name != "Attributes"
                    and isinstance(item, h5py.Group)
                    and _nonempty_dataset(item, "Cells Center Coordinate")
                ]
                for name, area in populated_areas:
                    missing_2d = [
                        d for d in _2D_COMPILED_DATASETS if not _nonempty_dataset(area, d)
                    ]
                    if missing_2d:
                        return (
                            False,
                            f"2D area {name!r} missing compiled tables: {', '.join(missing_2d)}",
                        )
                if populated_areas:
                    verified_families += 1

            if verified_families == 0:
                return False, "no populated compiled geometry tables found"
            return True, f"embedded compiled tables verified ({version})"
    except (OSError, KeyError, ValueError) as exc:
        return False, f"could not inspect embedded tables: {exc}"


def geometry_groups(
    config: BatchConfig, plans: list[PlanDescriptor]
) -> dict[str, list[PlanDescriptor]]:
    """Return shared geometries whose compiled inputs need rebuilding."""
    if not config.dedup_geompre:
        return {}

    candidates: dict[str, list[PlanDescriptor]] = {}
    for plan in plans:
        tag = _geometry_tag(plan)
        if tag and not plan.is_steady:
            candidates.setdefault(tag, []).append(plan)

    groups = {}
    for tag, members in candidates.items():
        if len({member.plan_number for member in members}) < 2:
            continue
        geom, hdf, tables, xfile = _geometry_files(Path(config.project_prj), tag)
        try:
            if not geom.is_file() or geom.stat().st_size == 0:
                continue
            if (
                config.force_geompre
                or config.clear_geompre
                or _needs_preprocessing(geom, hdf, tables, xfile)
            ):
                groups[tag] = members
        except OSError:
            # An inaccessible source geometry cannot be qualified for sharing.
            continue
    return groups


def _is_fresh_file(path: Path, *, oldest_ns: int) -> bool:
    if is_link_or_junction(path) or not path.is_file():
        return False
    stamp = _stamp(path)
    return stamp is not None and stamp[0] > 0 and stamp[1] >= oldest_ns


def _needs_preprocessing(geom: Path, hdf: Path, tables: Path, xfile: Path) -> bool:
    geom_mtime = geom.stat().st_mtime_ns
    if _is_fresh_file(tables, oldest_ns=geom_mtime):
        return not _is_fresh_file(hdf, oldest_ns=geom_mtime)
    return not embedded_geometry_ready(hdf, xfile, oldest_ns=geom_mtime)


def embedded_geometry_ready(hdf: Path, xfile: Path, *, oldest_ns: int) -> bool:
    """Use the same 7.x product test for cache reuse and final publication."""
    return (
        _is_fresh_file(hdf, oldest_ns=oldest_ns)
        and _is_fresh_file(xfile, oldest_ns=oldest_ns)
        and _embedded_compiled_tables_status(hdf)[0]
    )


def _check_private_file(path: Path, *, optional: bool = False) -> None:
    if is_link_or_junction(path):
        raise RuntimeError(f"Refusing to use linked geometry workspace file: {path}")
    if optional and not path.exists():
        return
    if not path.is_file() or path.stat().st_nlink != 1:
        raise RuntimeError(f"Expected an isolated regular geometry workspace file: {path}")


def _plan_records(text: bytes) -> tuple[list[str], dict[str, list[tuple[int, str]]]]:
    from ras_commander._ras_text import _split_ras_records
    from ras_commander.RasPlan import _iter_plan_key_lines

    # Latin-1 is a lossless byte mapping for legacy RAS plan text.
    records = _split_ras_records(text.decode("latin-1"))
    fields: dict[str, list[tuple[int, str]]] = {}
    for index, key, raw in _iter_plan_key_lines(records):
        fields.setdefault(key.strip().lower(), []).append((index, raw.strip().lower()))
    return records, fields


def _updated_flags(text: bytes, flags: dict[str, str], *, add_missing: bool = False) -> bytes:
    records, fields = _plan_records(text)
    newline = re.search(r"\r\n|\r|\n", text.decode("latin-1"))
    ending = newline[0] if newline else "\r\n"
    for key, value in flags.items():
        for index, _ in fields.get(key, []):
            original_key, raw = records[index].split("=", 1)
            if raw.strip() != value:
                leading = raw[: len(raw) - len(raw.lstrip(" \t"))]
                trailing = raw[len(raw.rstrip(" \t\r\n")) :]
                records[index] = f"{original_key}={leading}{value}{trailing}"
        if add_missing and key not in fields:
            if records and not records[-1].endswith(("\r", "\n")):
                records.append(ending)
            records.append(f"{_FLAG_LABELS[key]}= {value}{ending}")
    return "".join(records).encode("latin-1")


def _staged_inputs(
    config: BatchConfig, plan: PlanDescriptor, staged_prj: Path, cache_root: Path
) -> tuple[str, Path, Path, Path, Path, Path]:
    _validate_staged_not_source(staged_prj, config, plan)
    if is_link_or_junction(staged_prj.parent) or is_link_or_junction(cache_root):
        raise RuntimeError("Geometry preprocessing requires a private staging slot and cache.")
    source = Path(config.project_prj).parent
    if is_same_or_subpath(cache_root, source) or is_same_or_subpath(staged_prj, source):
        raise RuntimeError("Geometry staging and cache must be outside the source directory.")
    tag = _geometry_tag(plan)
    if tag is None or not _NUMBER.fullmatch(plan.plan_number) or plan.is_steady:
        raise RuntimeError(f"{plan.plan_tag} has no supported shared geometry for preprocessing.")
    plan_path = staged_prj.with_suffix(f".{plan.plan_tag}")
    geom, hdf, tables, xfile = _geometry_files(staged_prj, tag)
    for path in (staged_prj, plan_path, geom):
        _check_private_file(path)
    for path in (hdf, tables, xfile):
        _check_private_file(path, optional=True)
    return tag, plan_path, geom, hdf, tables, xfile


def _check_plan(plan_path: Path, tag: str) -> bytes:
    text = plan_path.read_bytes()
    _, fields = _plan_records(text)
    geom_refs = [value for _, value in fields.get("geom file", [])]
    if geom_refs != [tag]:
        raise RuntimeError(f"{plan_path.name} must reference only the matching geometry ({tag}).")
    flow_refs = [value for _, value in fields.get("flow file", [])]
    if len(flow_refs) != 1 or not re.fullmatch(r"u[0-9]{2}", flow_refs[0]):
        raise RuntimeError(f"Shared geometry preprocessing requires an unsteady plan: {plan_path}")
    for key in ("run sediment", "run wqnet"):
        if any(value != "0" for _, value in fields.get(key, [])):
            raise RuntimeError(f"Shared geometry preprocessing does not support {key}: {plan_path}")
    return text


def _verify_fresh_file(path: Path, *, oldest_ns: int) -> None:
    _check_private_file(path, optional=True)
    stamp = _stamp(path)
    if stamp is None or stamp[0] == 0 or stamp[1] < oldest_ns:
        raise RuntimeError(f"Geometry preprocessor did not produce a fresh {path.name}.")
    with path.open("rb") as stream:
        if not stream.read(1):
            raise RuntimeError(f"Geometry product is unreadable: {path.name}")


def _verify_products(
    hdf: Path, tables: Path, xfile: Path, *, oldest_ns: int
) -> tuple[Path, ...]:
    from ras_commander.geom import GeomPreprocessor

    _verify_fresh_file(hdf, oldest_ns=oldest_ns)
    ready, detail = GeomPreprocessor._geometry_hdf_readiness(hdf)
    if not ready:
        raise RuntimeError(f"Geometry HDF {hdf.name} is not usable: {detail}")

    _check_private_file(tables, optional=True)
    _check_private_file(xfile, optional=True)

    if tables.exists():
        # Legacy .c## has no supported reader; native success, a fresh write,
        # and readable nonempty bytes are required before it can be reused.
        _verify_fresh_file(tables, oldest_ns=oldest_ns)
        products: list[Path] = [hdf, tables]
        if xfile.exists():
            _verify_fresh_file(xfile, oldest_ns=oldest_ns)
            products.append(xfile)
        return tuple(products)

    embedded_ok, embedded_detail = _embedded_compiled_tables_status(hdf)
    if not embedded_ok:
        raise RuntimeError(
            f"Geometry preprocessor did not produce a fresh {tables.name} "
            f"and {hdf.name} lacks verified embedded tables ({embedded_detail})."
        )
    # HEC-RAS 7.x requires the fresh .x## preprocessor output alongside .g##.hdf.
    _verify_fresh_file(xfile, oldest_ns=oldest_ns)
    return (hdf, xfile)


def _find_geometry_launcher(
    owner: psutil.Process, executable: Path, project: Path, plan: Path, started: float
) -> tuple[int, float] | None:
    """Only accept an unambiguous direct launch for the exact staged project and plan."""
    expected = tuple(_norm_resolved_path(path) for path in (executable, project, plan))
    matches = []
    for child in owner.children(recursive=False):
        try:
            created = child.create_time()
            if created < started or child.ppid() != owner.pid:
                continue
            args = child.cmdline()
            if len(args) != 4 or args[1] != "-c":
                continue
            paths = (child.exe(), args[0], args[2], args[3])
            if not all(Path(path).is_absolute() for path in paths):
                continue
            actual = tuple(_norm_resolved_path(Path(path)) for path in paths)
            if actual == (expected[0], *expected):
                matches.append((child.pid, created))
        except (OSError, psutil.Error):
            continue
    return matches[0] if len(matches) == 1 else None


def _sample_geometry_progress(
    reader: ProgressReader,
    executable: Path,
    project: Path,
    plan: Path,
    started: float,
    send: Callable[[str], None],
    stop: threading.Event,
) -> None:
    """Observe the owned launcher until the native geometry call returns."""
    owner = psutil.Process()
    identity = None
    previous = None
    while not stop.is_set():
        try:
            if identity is None:
                identity = _find_geometry_launcher(owner, executable, project, plan, started)
            line = reader(*identity) if identity is not None else None
        except (OSError, psutil.Error):
            line = None
        if (
            line is not None
            and line != previous
            and _NATIVE_PROGRESS.fullmatch(line)
            and not stop.is_set()
        ):
            send(line)
            previous = line
        stop.wait(0.75)


def _geometry_worker(request: WorkerRequest, msg_queue: Any, start_gate: Any) -> None:
    """Native geometry-only target for the PlanRunner supervisor."""
    ensure_standard_streams()
    try:
        if not start_gate.wait(timeout=30.0):
            raise RuntimeError("Geometry worker timed out waiting for its Job Object start gate.")

        from ras_commander import RasPrj, init_ras_project
        from ras_commander.geom import GeomPreprocessor

        exe_or_version = request.ras_version
        if request.ras_exe is not None and str(request.ras_exe) not in {"", "."}:
            if not Path(request.ras_exe).is_file():
                raise RuntimeError(f"HEC-RAS executable does not exist: {request.ras_exe}")
            exe_or_version = str(request.ras_exe)
        ras = init_ras_project(
            request.staged_prj,
            ras_version=exe_or_version,
            ras_object=RasPrj(),
            load_results_summary=False,
            load_hdf_metadata=False,
            hide_intro=True,
            accept_tcu=False,
        )

        _sanitize_frozen_dll_search_path()
        plan_path = request.staged_prj.with_suffix(f".p{request.plan_number}")
        plan_text = plan_path.read_bytes()
        # Some HEC-RAS versions use different capitalization of these keys.
        # Explicitly disable them so the library's narrower matcher cannot
        # leave an unsteady or post-processing step enabled.
        plan_path.write_bytes(_updated_flags(plan_text, _GEOMETRY_ONLY_FLAGS))

        reader = _load_windows_progress_reader()
        executable = getattr(ras, "ras_exe_path", None)
        stop = threading.Event()
        progress_lock = threading.Lock()

        def send_progress(text: str) -> None:
            with progress_lock:
                if not stop.is_set():
                    msg_queue.put({"kind": "bco_msg", "text": text})

        sampler = None
        if reader is not None and executable:
            sampler = threading.Thread(
                target=_sample_geometry_progress,
                args=(
                    reader, Path(executable), request.staged_prj, plan_path,
                    time.time(), send_progress, stop,
                ),
                daemon=True,
            )
            try:
                sampler.start()
            except RuntimeError:
                sampler = None  # Missing telemetry must not stop preprocessing.
        try:
            msg_queue.put({"kind": "stage", "stage": _NATIVE_STAGE})
            result = GeomPreprocessor.run_geometry_preprocessor(
                plan_path,
                ras_object=ras,
                max_wait=request.max_runtime_seconds,
                force=True,
                clear_geompre=True,
                geometry_only=True,
                restore_plan_settings=True,
                dialog_watchdog=True,
                native_worker_threads=request.num_cores,
                require_complete_products=True,
                engine="native",
            )
        finally:
            with progress_lock:
                stop.set()
            if sampler is not None:
                sampler.join(timeout=0.2)
        if not result.success:
            raise RuntimeError(result.error or "Native geometry preprocessing failed.")
        plan_path.write_bytes(plan_text)
        if result.signal_detected:
            raise RuntimeError(f"Geometry-only run reported a flow start: {result.signal_detected}")
        for warning in result.warnings:
            msg_queue.put({"kind": "log", "level": "WARNING", "text": warning})
        msg_queue.put({"kind": "result", "ok": True, "verified": True})
    except Exception as exc:
        msg_queue.put({"kind": "exception", "error": str(exc) or type(exc).__name__})


def prepare_geometry(
    config: BatchConfig,
    plan: PlanDescriptor,
    staged_prj: Path,
    cache_root: Path,
    emit: Callable[[object], None],
    cancel: threading.Event,
) -> None:
    """Run one representative and atomically publish its verified geometry products."""
    tag, plan_path, geom, hdf, tables, xfile = _staged_inputs(
        config, plan, staged_prj, cache_root
    )
    _check_plan(plan_path, tag)
    target = cache_root / tag
    if target.exists() or is_link_or_junction(target):
        raise RuntimeError(f"Geometry cache entry already exists: {target}")

    def check_cancel() -> None:
        if cancel.is_set():
            raise RuntimeError(f"Shared preprocessing for {tag} was cancelled.")

    def emit_stage(stage: str, percent: float | None = None) -> None:
        if not cancel.is_set():
            emit(PlanProgressEvent(plan.plan_number, _PHASE_WORKER_ID, stage, percent))
        if not cancel.is_set():
            status = stage if percent is None else f"{stage} ({round(percent)}%)"
            emit(WorkerStatusEvent(_PHASE_WORKER_ID, plan.plan_number, f"{tag}: {status}"))

    check_cancel()
    geom_digest = file_digest(geom)
    input_hdf = _stamp(hdf)
    associations = geometry_associations(hdf) if input_hdf and input_hdf[0] else {}
    emit(
        LogEvent(
            datetime.now().strftime("%H:%M:%S"),
            "INFO",
            f"Preprocessing shared geometry {tag} using {plan.plan_tag}.",
            _PHASE_WORKER_ID,
            plan.plan_number,
        )
    )

    accepting_worker_events = True

    def forward_diagnostics(event: object) -> None:
        if not accepting_worker_events or cancel.is_set():
            return
        if isinstance(event, LogEvent) and event.level in {"WARNING", "ERROR"}:
            emit(replace(event, text=f"{tag} geometry preprocessing: {event.text}"))
        elif (
            isinstance(event, PlanProgressEvent)
            and event.worker_id == _PHASE_WORKER_ID
            and event.plan_number == plan.plan_number
            and event.stage == _NATIVE_STAGE
            and not event.sim_time
            and event.eta_seconds is None
            and (event.percent is None or 0.0 < event.percent < 99.5)
        ):
            emit_stage(f"Running {_NATIVE_STAGE}", event.percent)

    # Remove disposable .c##/.x## beforehand to enforce fresh outputs; preserve
    # authored data in a copied HDF and let the native preprocessor refresh it.
    tables.unlink(missing_ok=True)
    xfile.unlink(missing_ok=True)
    started = time.time_ns()
    emit_stage("Starting geometry worker")
    check_cancel()
    try:
        # Workspace staging excludes source .bco files, but the native launch
        # can create a new one. Only the worker's scoped dialog samples drive
        # shared geometry progress.
        PlanRunner(worker_target=_geometry_worker, poll_bco=False).run(
            config, plan, staged_prj, _PHASE_WORKER_ID, forward_diagnostics, cancel
        )
    finally:
        accepting_worker_events = False

    check_cancel()
    emit_stage("Verifying geometry")
    check_cancel()
    if file_digest(geom) != geom_digest:
        raise RuntimeError(f"Native preprocessing changed the authored geometry text {geom.name}.")
    if _stamp(hdf) == input_hdf:
        raise RuntimeError(f"Native preprocessing did not refresh {hdf.name}.")
    verified_paths = _verify_products(
        hdf,
        tables,
        xfile,
        oldest_ns=max(geom.stat().st_mtime_ns, started - 1_000_000_000),
    )
    if associations and not associations.items() <= geometry_associations(hdf).items():
        raise RuntimeError(f"Preprocessing changed authored geometry associations for {tag}.")

    check_cancel()
    emit_stage("Caching geometry")
    check_cancel()
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cache_root, prefix=f".{tag}-") as tmp:
        pending = Path(tmp) / tag
        pending.mkdir()
        products = {}
        for path in verified_paths:
            copy = pending / path.name
            shutil.copy2(path, copy)
            products[path.name] = _stamp(copy)
        (pending / "inputs.json").write_text(
            json.dumps(
                {
                    "geometry_sha256": geom_digest,
                    "input_hdf": input_hdf,
                    "products": products,
                }
            ),
            encoding="utf-8",
        )
        check_cancel()
        pending.rename(target)


def seed_geometry(
    config: BatchConfig, plan: PlanDescriptor, staged_prj: Path, cache_root: Path
) -> BatchConfig:
    """Seed a fresh slot from a verified cache entry or raise without changing its flags."""
    tag, plan_path, geom, hdf, tables, xfile = _staged_inputs(
        config, plan, staged_prj, cache_root
    )
    plan_text = _check_plan(plan_path, tag)
    entry = cache_root / tag
    if not entry.is_dir() or is_link_or_junction(entry):
        raise RuntimeError(f"No verified shared geometry cache for {tag}.")
    metadata = entry / "inputs.json"
    _check_private_file(metadata)
    evidence = json.loads(metadata.read_text(encoding="utf-8"))
    if (
        not isinstance(evidence, dict)
        or evidence.get("geometry_sha256") != file_digest(geom)
        or evidence.get("input_hdf") != _stamp(hdf)
    ):
        raise RuntimeError(f"Geometry inputs differ from the shared {tag} preprocessing inputs.")

    verified = _verify_products(
        entry / hdf.name,
        entry / tables.name,
        entry / xfile.name,
        oldest_ns=geom.stat().st_mtime_ns,
    )
    product_stamps = {path.name: _stamp(path) for path in verified}
    if evidence.get("products") != product_stamps:
        raise RuntimeError(f"Shared geometry cache products changed after verification: {tag}.")

    with tempfile.TemporaryDirectory(dir=staged_prj.parent, prefix=f".{tag}-seed-") as tmp:
        pending = Path(tmp)
        for cached in verified:
            shutil.copy2(cached, pending / cached.name)
        patched_plan = pending / plan_path.name
        patched_plan.write_bytes(_updated_flags(plan_text, _SEED_FLAGS, add_missing=True))
        shutil.copymode(plan_path, patched_plan)

        dest_by_name = {dest.name: dest for dest in (hdf, tables, xfile)}
        to_install = [dest_by_name[path.name] for path in verified]
        to_remove = [dest for dest in (tables, xfile) if dest not in to_install]

        # A slot is private until this function returns. Keep original files
        # (including stale .c##/.x## removed by this mode) for rollback and
        # publish the plan flags only after all geometry products are in place.
        backups: dict[Path, Path | None] = {}
        try:
            for dest in to_install:
                backup = pending / f"{dest.name}.original"
                backups[dest] = dest.replace(backup) if dest.exists() else None
                (pending / dest.name).replace(dest)
            for dest in to_remove:
                if dest.exists():
                    backup = pending / f"{dest.name}.original"
                    backups[dest] = dest.replace(backup)
            patched_plan.replace(plan_path)
        except OSError:
            for dest, backup in backups.items():
                if backup is None:
                    dest.unlink(missing_ok=True)
                else:
                    backup.replace(dest)
            raise

    return replace(config, clear_geompre=False, force_geompre=False)
