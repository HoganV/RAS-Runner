from __future__ import annotations

import os
import pickle
import shutil
import threading
import time
from dataclasses import replace
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from typing import NamedTuple

import h5py
import pytest

from ras_parallel_runner.engine import geom_dedup, progress_parser, runner
from ras_parallel_runner.engine._worker_proc import WorkerRequest
from ras_parallel_runner.engine.scheduler import BatchScheduler
from ras_parallel_runner.models.config import BatchConfig
from ras_parallel_runner.models.events import (
    LogEvent,
    PlanProgressEvent,
    PlanStateEvent,
    WorkerStatusEvent,
)
from ras_parallel_runner.models.plan import PlanDescriptor, PlanState

_PLAN = (
    b"Plan Title=Rivi\xe8re\r\n"
    b"Geom File=g01\r\n"
    b"Flow File=u01\r\n"
    b"Begin DESCRIPTION\r\n"
    b"Run HTab= -1\r\n"
    b"END DESCRIPTION\r\n"
    b"Run HTab= -1 \r\n"
    b"Run UNET= -1\r\n"
    b"Run PostProcess= -1\r\n"
    b"UNET Use Existing IB Tables= 0"
)


class _Model(NamedTuple):
    config: BatchConfig
    plans: list[PlanDescriptor]
    staged: Path
    cache: Path


def _write_hdf(path: Path) -> None:
    with h5py.File(path, "w") as hdf:
        hdf.attrs["File Type"] = "HEC-RAS Geometry"
        hdf.create_dataset("Geometry/Cross Sections/Attributes", data=[1])


@pytest.fixture
def model(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    prj = source / "test.prj"
    prj.write_text("Proj Title=Test\n")
    prj.with_suffix(".g01").write_text("Geom Title=Test\n")
    for number in ("01", "02"):
        prj.with_suffix(f".p{number}").write_bytes(_PLAN)
    _write_hdf(prj.with_suffix(".g01.hdf"))
    prj.with_suffix(".c01").write_bytes(b"old tables")
    plans = [
        PlanDescriptor(number, geometry_number="01", plan_file=prj.with_suffix(f".p{number}"))
        for number in ("01", "02")
    ]
    cfg = BatchConfig(prj, Path("."), "6.6", ["01", "02"], max_workers=2, num_cores=2)

    scratch = tmp_path / "run"
    staged = Path(shutil.copytree(source, scratch / "representative")) / prj.name
    return _Model(cfg, plans, staged, scratch / "_geom_cache")


def test_geometry_groups_requires_shared_geometry_and_preprocessing(model):
    cfg, plans, _, _ = model
    assert geom_dedup.geometry_groups(cfg, plans) == {}
    assert geom_dedup.geometry_groups(replace(cfg, force_geompre=True), plans) == {"g01": plans}
    assert geom_dedup.geometry_groups(replace(cfg, clear_geompre=True), plans) == {"g01": plans}
    disabled = replace(cfg, dedup_geompre=False, force_geompre=True)
    assert geom_dedup.geometry_groups(disabled, plans) == {}

    tables = cfg.project_prj.with_suffix(".c01")
    tables.unlink()
    assert geom_dedup.geometry_groups(cfg, plans) == {"g01": plans}
    tables.write_bytes(b"fresh tables")

    hdf = cfg.project_prj.with_suffix(".g01.hdf")
    os.utime(hdf, (1, 1))
    assert geom_dedup.geometry_groups(cfg, plans) == {"g01": plans}
    hdf.unlink()
    assert geom_dedup.geometry_groups(cfg, plans) == {"g01": plans}

    for bad in ("", "1", "../../01", "g012"):
        bad_pair = [plans[0], replace(plans[1], geometry_number=bad)]
        assert geom_dedup.geometry_groups(cfg, bad_pair) == {}
    assert geom_dedup.geometry_groups(cfg, [plans[0], plans[0]]) == {}
    assert geom_dedup.geometry_groups(cfg, [plans[0], replace(plans[1], is_steady=True)]) == {}
    cfg.project_prj.with_suffix(".g01").unlink()
    assert geom_dedup.geometry_groups(replace(cfg, clear_geompre=True), plans) == {}


@pytest.fixture
def fake_runner(monkeypatch, model):
    calls = []

    class Runner:
        def __init__(self, *, worker_target, poll_bco):
            assert pickle.loads(pickle.dumps(worker_target)) is geom_dedup._geometry_worker
            assert not poll_bco

        def run(self, config, plan, staged_prj, worker_id, emit, cancel):
            calls.append((config, plan))
            assert not cancel.is_set()
            assert not staged_prj.with_suffix(".c01").exists()
            stage = "Geometry Preprocessor"
            for event in (
                PlanProgressEvent("01", 1, "Preparing"),
                PlanProgressEvent("01", 1, stage),
                PlanProgressEvent("01", 1, stage, 42.5),
                PlanProgressEvent("01", 1, stage),
                PlanProgressEvent("01", 1, stage, 99.9),
                PlanProgressEvent("01", 1, stage, 100.0),
                PlanProgressEvent("01", 1, stage, 0.0),
                PlanProgressEvent("01", 1, stage, 56.0, "01JAN2026 00:00:00"),
                PlanProgressEvent("01", 1, stage, 56.0, eta_seconds=20.0),
                PlanProgressEvent("02", 1, stage, 80.0),
                PlanProgressEvent("01", 2, stage, 80.0),
            ):
                emit(event)
            _write_hdf(staged_prj.with_suffix(".g01.hdf"))
            staged_prj.with_suffix(".c01").write_bytes(b"new tables")
            assert not (model.cache / "g01").exists()
            emit(LogEvent("", "WARNING", "Native test warning", worker_id, plan.plan_number))
            emit(LogEvent("", "INFO", "Plan compute completed and verified.", worker_id))
            emit(PlanProgressEvent(plan.plan_number, worker_id, "Unsteady Flow Simulation", 88))
            emit(PlanProgressEvent(plan.plan_number, worker_id, "Completed", 100))

    monkeypatch.setattr(geom_dedup, "PlanRunner", Runner)
    return calls


def test_prepare_and_seed_preserve_source_and_hydraulic_flags(model, fake_runner, watch_source):
    cfg, plans, staged, cache = model
    cfg = replace(cfg, force_geompre=True, clear_geompre=True)
    watch_source(cfg.project_prj.parent)
    events = []
    geom_dedup.prepare_geometry(cfg, plans[0], staged, cache, events.append, threading.Event())
    assert fake_runner == [(cfg, plans[0])]
    assert {type(event) for event in events} == {LogEvent, PlanProgressEvent, WorkerStatusEvent}
    assert [event for event in events if isinstance(event, PlanProgressEvent)] == [
        PlanProgressEvent("01", 1, "Starting geometry worker"),
        PlanProgressEvent("01", 1, "Running Geometry Preprocessor"),
        PlanProgressEvent("01", 1, "Running Geometry Preprocessor", 42.5),
        PlanProgressEvent("01", 1, "Running Geometry Preprocessor"),
        PlanProgressEvent("01", 1, "Verifying geometry"),
        PlanProgressEvent("01", 1, "Caching geometry"),
    ]
    assert WorkerStatusEvent(1, "01", "g01: Running Geometry Preprocessor (42%)") in events
    assert not any("completed" in event.text for event in events if isinstance(event, LogEvent))

    for plan in plans:
        slot = Path(shutil.copytree(cfg.project_prj.parent, cache.parent / plan.plan_tag))
        prj = slot / staged.name
        effective = geom_dedup.seed_geometry(cfg, plan, prj, cache)
        assert effective == replace(cfg, force_geompre=False, clear_geompre=False)
        text = prj.with_suffix(f".{plan.plan_tag}").read_bytes()
        assert text == _PLAN.replace(b"Run HTab= -1 ", b"Run HTab= 0 ").replace(
            b"UNET Use Existing IB Tables= 0", b"UNET Use Existing IB Tables= -1"
        )
        assert prj.with_suffix(".c01").read_bytes() == b"new tables"
        assert prj.with_suffix(".g01.hdf").read_bytes() == (cache / "g01/test.g01.hdf").read_bytes()
    assert cfg.force_geompre and cfg.clear_geompre


def test_cache_rejects_lost_area_terrain_association(model, fake_runner):
    cfg, plans, staged, cache = model
    with h5py.File(staged.with_suffix(".g01.hdf"), "a") as geometry:
        area = geometry.create_group("Geometry/2D Flow Areas/Basin")
        area.attrs["Terrain Filename"] = r".\Terrain\basin.hdf"
    with pytest.raises(RuntimeError, match="geometry associations"):
        geom_dedup.prepare_geometry(
            cfg, plans[0], staged, cache, lambda _: None, threading.Event(),
        )
    assert not (cache / "g01").exists()


@pytest.mark.parametrize(
    "problem", ["native failure", "cancel", "tables", "stale hdf", "empty HDF"]
)
def test_failed_preprocessing_never_publishes_cache(model, monkeypatch, problem):
    cfg, plans, staged, cache = model
    cancel = threading.Event()

    class Runner:
        def __init__(self, **kwargs):
            pass

        def run(self, config, plan, path, worker_id, emit, cancel):
            if problem == "native failure":
                raise RuntimeError("native failure")
            if problem != "tables":
                path.with_suffix(".c01").write_bytes(b"new")
            if problem == "empty HDF":
                with h5py.File(path.with_suffix(".g01.hdf"), "w") as hdf:
                    hdf.create_group("Geometry")
            elif problem != "stale hdf":
                _write_hdf(path.with_suffix(".g01.hdf"))
            if problem == "cancel":
                cancel.set()

    monkeypatch.setattr(geom_dedup, "PlanRunner", Runner)
    events = []
    with pytest.raises(RuntimeError):
        geom_dedup.prepare_geometry(cfg, plans[0], staged, cache, events.append, cancel)
    assert not cache.exists() or not list(cache.iterdir())
    stages = [event.stage for event in events if isinstance(event, PlanProgressEvent)]
    assert stages == (
        ["Starting geometry worker"]
        if problem in {"native failure", "cancel"}
        else ["Starting geometry worker", "Verifying geometry"]
    )


@pytest.mark.parametrize("problem", ["geometry text", "geometry reference", "cached HDF", "tables"])
def test_seed_rejects_invalid_cache_without_patching_plan(model, fake_runner, problem):
    cfg, plans, staged, cache = model
    geom_dedup.prepare_geometry(cfg, plans[0], staged, cache, lambda _: None, threading.Event())
    prj = Path(shutil.copytree(cfg.project_prj.parent, cache.parent / "slot")) / staged.name
    plan_path = prj.with_suffix(".p02")
    if problem == "geometry text":
        prj.with_suffix(".g01").write_text("Geom Title=Other\n")
    elif problem == "geometry reference":
        plan_path.write_bytes(_PLAN.replace(b"Geom File=g01", b"Geom File=g02"))
    elif problem == "cached HDF":
        (cache / "g01/test.g01.hdf").write_bytes(b"invalid HDF")
    else:
        os.utime(cache / "g01/test.c01", (1, 1))
    original = plan_path.read_bytes()

    with pytest.raises(RuntimeError):
        geom_dedup.seed_geometry(cfg, plans[1], prj, cache)

    assert plan_path.read_bytes() == original
    assert prj.with_suffix(".c01").read_bytes() == b"old tables"


def test_seed_refuses_source_path(model):
    cfg, plans, _, cache = model
    with pytest.raises(RuntimeError, match="source"):
        geom_dedup.seed_geometry(cfg, plans[0], cfg.project_prj, cache)
    assert cfg.project_prj.with_suffix(".p01").read_bytes() == _PLAN


def test_seed_rolls_back_if_installing_second_product_fails(model, fake_runner, monkeypatch):
    cfg, plans, staged, cache = model
    geom_dedup.prepare_geometry(cfg, plans[0], staged, cache, lambda _: None, threading.Event())
    prj = Path(shutil.copytree(cfg.project_prj.parent, cache.parent / "slot")) / staged.name
    original_hdf = prj.with_suffix(".g01.hdf").read_bytes()
    real_replace = Path.replace

    def replace_path(path, target):
        if path.name == target.name == "test.c01":
            raise OSError("cannot install geometry tables")
        return real_replace(path, target)

    monkeypatch.setattr(Path, "replace", replace_path)
    with pytest.raises(OSError, match="cannot install geometry tables"):
        geom_dedup.seed_geometry(cfg, plans[1], prj, cache)

    assert prj.with_suffix(".g01.hdf").read_bytes() == original_hdf
    assert prj.with_suffix(".c01").read_bytes() == b"old tables"
    assert prj.with_suffix(".p02").read_bytes() == _PLAN


def test_worker_calls_real_geometry_only_api_with_scoped_flags(model, monkeypatch):
    import ras_commander
    from ras_commander.geom import GeomPreprocessor

    cfg, _, staged, _ = model
    ras = object()
    calls = []

    def init_project(prj, **kwargs):
        assert prj == staged
        assert kwargs["accept_tcu"] is False
        assert kwargs["ras_version"] == cfg.ras_version
        return ras

    def preprocessor(plan_path, **kwargs):
        calls.append(plan_path)
        assert msg_queue.get_nowait() == {
            "kind": "stage",
            "stage": "Geometry Preprocessor",
        }
        assert kwargs["ras_object"] is ras
        assert kwargs["geometry_only"] is True
        assert kwargs["clear_geompre"] is True
        assert kwargs["force"] is True
        assert kwargs["require_complete_products"] is True
        assert kwargs["engine"] == "native"
        assert kwargs["max_wait"] == 30
        assert kwargs["native_worker_threads"] == 2
        assert b"Run UNET= 0\r\n" in plan_path.read_bytes()
        assert b"Run PostProcess= 0\r\n" in plan_path.read_bytes()
        return SimpleNamespace(success=True, signal_detected=None, warnings=[])

    monkeypatch.setattr(ras_commander, "init_ras_project", init_project)
    monkeypatch.setattr(GeomPreprocessor, "run_geometry_preprocessor", preprocessor)
    msg_queue = Queue()
    start_gate = threading.Event()
    start_gate.set()
    request = WorkerRequest("01", False, staged, cfg.ras_exe, "6.6", 2, False, False, 30, True, 0)

    geom_dedup._geometry_worker(request, msg_queue, start_gate)

    assert calls == [staged.with_suffix(".p01")]
    assert msg_queue.get_nowait() == {"kind": "result", "ok": True, "verified": True}
    assert calls[0].read_bytes() == _PLAN


def test_worker_does_not_report_geometry_before_project_initializes(model, monkeypatch):
    import ras_commander

    def fail_init(*args, **kwargs):
        raise RuntimeError("Cannot initialize staged project")

    monkeypatch.setattr(ras_commander, "init_ras_project", fail_init)
    cfg, _, staged, _ = model
    request = WorkerRequest("01", False, staged, cfg.ras_exe, "6.6", 2, False, False, 30, True, 1)
    msg_queue = Queue()
    start_gate = threading.Event()
    start_gate.set()

    geom_dedup._geometry_worker(request, msg_queue, start_gate)

    assert msg_queue.get_nowait() == {
        "kind": "exception",
        "error": "Cannot initialize staged project",
    }
    assert msg_queue.empty()


def test_geometry_launcher_lookup_requires_fresh_exact_direct_child(tmp_path):
    exe = tmp_path / "HEC-RAS 6.6" / "Ras.exe"
    prj = tmp_path / "scratch" / "Model.prj"
    plan = prj.with_suffix(".p01")

    def child(pid, *, created=101.0, parent=10, image=exe, project=prj, selected=plan):
        return SimpleNamespace(
            pid=pid,
            ppid=lambda: parent,
            create_time=lambda: created,
            exe=lambda: str(image),
            cmdline=lambda: [str(exe), "-c", str(project), str(selected)],
        )

    def get_children(*, recursive):
        assert not recursive
        return children

    owner = SimpleNamespace(pid=10, children=get_children)
    children = [
        child(11, created=99.0),
        child(12, parent=11),
        child(13, image=tmp_path / "other" / "Ras.exe"),
        child(14, project=tmp_path / "other" / prj.name),
        child(15, selected=prj.with_suffix(".p02")),
        child(16),
    ]
    assert geom_dedup._find_geometry_launcher(owner, exe, prj, plan, 100.0) == (16, 101.0)
    children.append(child(17))
    assert geom_dedup._find_geometry_launcher(owner, exe, prj, plan, 100.0) is None


def test_geometry_sampler_reuses_identity_and_emits_only_native_geometry(monkeypatch, tmp_path):
    samples = iter((
        "Unsteady Flow Simulation 28.5%",
        "Geometry Preprocessor 22.0%",
        "Geometry Preprocessor 22.0%",
        "Geometry Preprocessor 100.0%",
        "Geometry Preprocessor",
        "Geometry Preprocessor 40.0%",
    ))
    seen = []

    def read(pid, created):
        assert (pid, created) == (16, 101.0)
        line = next(samples, None)
        if line is None:
            stop.set()
        return line

    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda _: stop.is_set())
    find_calls = []

    def find(*args):
        find_calls.append(args)
        return (16, 101.0)

    monkeypatch.setattr(geom_dedup, "_find_geometry_launcher", find)
    monkeypatch.setattr(geom_dedup.psutil, "Process", object)
    geom_dedup._sample_geometry_progress(
        read, tmp_path / "Ras.exe", tmp_path / "m.prj", tmp_path / "m.p01", 100.0,
        seen.append, stop,
    )
    assert seen == [
        "Geometry Preprocessor 22.0%",
        "Geometry Preprocessor 100.0%",
        "Geometry Preprocessor",
        "Geometry Preprocessor 40.0%",
    ]
    assert len(find_calls) == 1


def _fake_geometry_telemetry_worker(request, msg_queue, start_gate):
    assert start_gate.wait(5)
    request.staged_prj.with_suffix(".bco01").write_text(
        "Geometry Preprocessor 88.0%\nUnsteady Flow Simulation 10.0%\n"
    )
    msg_queue.put({"kind": "stage", "stage": "Geometry Preprocessor"})
    msg_queue.put({"kind": "bco_msg", "text": "Geometry Preprocessor 42.5%"})
    time.sleep(0.8)
    msg_queue.put({"kind": "bco_msg", "text": "Geometry Preprocessor 42.5%"})
    time.sleep(0.1)
    msg_queue.put({"kind": "bco_msg", "text": "Geometry Preprocessor 100.0%"})
    msg_queue.put({"kind": "bco_msg", "text": "Geometry Preprocessor 42.5%"})
    time.sleep(0.1)
    msg_queue.put({"kind": "bco_msg", "text": "Geometry Preprocessor 100.0%"})
    time.sleep(0.1)
    msg_queue.put({"kind": "result", "ok": True, "verified": True})


def test_geometry_supervisor_expires_unchanged_progress_and_ignores_bco(model, monkeypatch):
    cfg, plans, staged, _ = model
    monkeypatch.setattr(progress_parser, "_GEOMETRY_PROGRESS_FRESH_SECONDS", 0.3)
    monkeypatch.setattr(runner, "_PROGRESS_INTERVAL_SECONDS", 0.02)
    events = []
    runner.PlanRunner(
        worker_target=_fake_geometry_telemetry_worker,
        poll_bco=False,
        poll_interval_seconds=0.01,
        bco_poll_interval_seconds=0.01,
    ).run(cfg, plans[0], staged, 1, events.append, threading.Event())
    assert [event for event in events if isinstance(event, PlanProgressEvent)] == [
        PlanProgressEvent("01", 1, "Preparing"),
        PlanProgressEvent("01", 1, "Geometry Preprocessor"),
        PlanProgressEvent("01", 1, "Geometry Preprocessor", 42.5),
        PlanProgressEvent("01", 1, "Geometry Preprocessor"),
        PlanProgressEvent("01", 1, "Geometry Preprocessor", 42.5),
        PlanProgressEvent("01", 1, "Geometry Preprocessor"),
        PlanProgressEvent("01", 1, "Completed", 100.0, eta_seconds=0.0),
    ]


@pytest.mark.parametrize("cancel_at_stage", [None, "01", "02", "all"])
def test_scheduler_shared_geometry_phases_and_cancellation(model, monkeypatch, cancel_at_stage):
    cfg, plans, staged, _ = model
    cfg = replace(cfg, force_geompre=True)
    events = []
    saved_emit = []

    def stage(worker_id, plan):
        assert worker_id == 1
        assert plan.plan_number == "01"
        assert events[-1] == WorkerStatusEvent(1, "01", "Staging g01")
        assert [(job.state, job.worker_id, job.status_message) for job in scheduler.jobs] == [
            (PlanState.PREPROCESSING, 1, "Staging g01"),
            (PlanState.PREPROCESSING, None, "Waiting for g01"),
        ]
        assert scheduler.move_to_top("02")
        if cancel_at_stage == "02":
            assert scheduler.cancel_plan("02")
        elif cancel_at_stage == "all":
            assert scheduler.cancel_plan("01")
            assert scheduler.cancel_plan("02")
        return staged

    def prepare(_config, plan, _staged, _root, emit, cancel):
        assert plan.plan_number == "01"
        assert not cancel.is_set()
        saved_emit.append(emit)
        emit(PlanProgressEvent("01", 1, "Running Geometry Preprocessor", 42.5))
        emit(WorkerStatusEvent(1, "01", "g01: Running Geometry Preprocessor (42%)"))
        if cancel_at_stage == "01":
            assert scheduler.cancel_plan("01")
            assert not cancel.is_set()
            emit(PlanProgressEvent("01", 1, "Running Geometry Preprocessor", 75.0))
            emit(WorkerStatusEvent(1, "01", "g01: Running Geometry Preprocessor (75%)"))
            assert events[-1] == WorkerStatusEvent(
                1, "02", "g01: Running Geometry Preprocessor (75%)"
            )

    def cleanup(worker_id):
        assert worker_id == 1
        if cancel_at_stage != "all":
            visible_plan = "02" if cancel_at_stage == "01" else "01"
            assert events[-1] == WorkerStatusEvent(1, visible_plan, "Cleaning up geometry")
            saved_emit[0](PlanProgressEvent("01", 1, "Late geometry update", 48.0))

    monkeypatch.setattr(geom_dedup, "prepare_geometry", prepare)
    scheduler = BatchScheduler(cfg, plans, events.append)
    scheduler._workspace = SimpleNamespace(
        run_dir=staged.parent.parent, stage=stage, cleanup=cleanup
    )
    assert not scheduler._selection_errors
    scheduler._enqueue_jobs(scheduler._check_existing_results())
    try:
        scheduler._prepare_shared_geometry()
    finally:
        scheduler._manifest_io.shutdown()
    if cancel_at_stage == "all":
        assert not saved_emit
    else:
        saved_emit[0](PlanProgressEvent("01", 1, "After geometry cleanup", 52.0))

    expected_states = [
        PlanStateEvent("01", PlanState.PREPROCESSING, 1, "Staging g01"),
        PlanStateEvent("02", PlanState.PREPROCESSING, None, "Waiting for g01"),
    ]
    if cancel_at_stage == "01":
        expected_states.append(
            PlanStateEvent("02", PlanState.PREPROCESSING, 1, "Running Geometry Preprocessor")
        )
    if cancel_at_stage == "all":
        expected_states.append(PlanStateEvent("02", PlanState.PREPROCESSING, 1, "Staging g01"))
    assert [
        event for event in events
        if isinstance(event, PlanStateEvent) and event.state is PlanState.PREPROCESSING
    ] == expected_states
    expected = [PlanProgressEvent("01", 1, "Staging g01")]
    if cancel_at_stage != "all":
        expected.append(PlanProgressEvent("01", 1, "Running Geometry Preprocessor", 42.5))
        if cancel_at_stage == "01":
            expected.append(PlanProgressEvent("02", 1, "Running Geometry Preprocessor", 75.0))
        expected.append(
            PlanProgressEvent("02" if cancel_at_stage == "01" else "01", 1, "Cleaning up geometry")
        )
    assert [event for event in events if isinstance(event, PlanProgressEvent)] == expected
    remaining = [number for number in ("02", "01") if cancel_at_stage not in {number, "all"}]
    assert [job.plan_number for job in scheduler._queue] == remaining
    assert scheduler._cached_plans == set(remaining)
    for job in scheduler.jobs:
        assert job.worker_id is None
        expected_state = PlanState.QUEUED if job.plan_number in remaining else PlanState.CANCELLED
        assert job.state is expected_state


def test_scheduler_clears_expired_geometry_without_erasing_hydraulic_percent(model):
    cfg, plans, _, _ = model
    scheduler = BatchScheduler(cfg, plans, lambda _: None)
    job = scheduler.jobs[0]
    emit = scheduler._make_runner_emitter(job)
    try:
        emit(PlanProgressEvent("01", 1, "Geometry Preprocessor", 42.5))
        assert job.progress_percent == 42.5
        emit(PlanProgressEvent("01", 1, "Geometry Preprocessor"))
        assert job.progress_percent is None
        emit(PlanProgressEvent("01", 1, "Geometry Preprocessor", 55.5))
        emit(PlanProgressEvent("01", 1, "Unsteady Flow Simulation"))
        assert job.progress_percent is None
        emit(PlanProgressEvent("01", 1, "Unsteady Flow Simulation", 25.0))
        emit(PlanProgressEvent("01", 1, "Verifying"))
        assert job.progress_percent == 25.0
    finally:
        scheduler._manifest_io.shutdown()


def _write_compiled_7x_hdf(
    path: Path,
    *,
    version: str = "HEC-RAS 7.0 April 2026",
    include_xs_attrs: bool = True,
    include_xsec_tables: bool = True,
    include_stray_geompre: bool = False,
    include_2d_area: bool = False,
    include_2d_tables: bool = True,
) -> None:
    with h5py.File(path, "w") as hdf:
        hdf.attrs["File Type"] = "HEC-RAS Results"
        hdf.attrs["File Version"] = version
        if include_xs_attrs:
            hdf.create_dataset("Geometry/Cross Sections/Attributes", data=[1])
        if include_stray_geompre:
            hdf.create_dataset("Geometry/GeomPreprocess/Stray", data=[1])
        if include_xsec_tables:
            hdf.create_dataset("Geometry/Cross Sections/Property Tables/XSEC Info", data=[1])
            hdf.create_dataset("Geometry/Cross Sections/Property Tables/XSEC Value", data=[1.0])
        if include_2d_area:
            area = hdf.create_group("Geometry/2D Flow Areas/Perimeter 1")
            area.create_dataset("Cells Center Coordinate", data=[[0.0, 0.0]])
            if include_2d_tables:
                for ds in (
                    "Cells Volume Elevation Info",
                    "Cells Volume Elevation Values",
                    "Faces Area Elevation Info",
                    "Faces Area Elevation Values",
                ):
                    area.create_dataset(ds, data=[1])


def test_embedded_7x_prepare_seed_groups_and_stale_c_cleanup(model, monkeypatch):
    cfg, plans, staged, cache = model
    staged.with_suffix(".x01").write_bytes(b"stale x")

    class Runner:
        def __init__(self, *, worker_target, poll_bco):
            pass

        def run(self, config, plan, staged_prj, worker_id, emit, cancel):
            assert not staged_prj.with_suffix(".c01").exists()
            assert not staged_prj.with_suffix(".x01").exists()
            _write_compiled_7x_hdf(staged_prj.with_suffix(".g01.hdf"))
            staged_prj.with_suffix(".x01").write_bytes(b"fresh 7.0 x01")

    monkeypatch.setattr(geom_dedup, "PlanRunner", Runner)
    geom_dedup.prepare_geometry(cfg, plans[0], staged, cache, lambda _: None, threading.Event())
    assert not (cache / "g01/test.c01").exists()
    assert (cache / "g01/test.x01").read_bytes() == b"fresh 7.0 x01"

    prj = Path(shutil.copytree(cfg.project_prj.parent, cache.parent / "slot")) / staged.name
    prj.with_suffix(".x01").write_bytes(b"old x")
    seeded = geom_dedup.seed_geometry(cfg, plans[1], prj, cache)
    assert not seeded.clear_geompre and not seeded.force_geompre
    assert not prj.with_suffix(".c01").exists()
    assert prj.with_suffix(".x01").read_bytes() == b"fresh 7.0 x01"
    assert b"Run HTab= 0 \r\n" in prj.with_suffix(".p02").read_bytes()
    assert b"UNET Use Existing IB Tables= -1" in prj.with_suffix(".p02").read_bytes()

    # Source already has verified 7.0 embedded HDF + fresh .x01 (no .c01) -> no rebuild needed.
    cfg.project_prj.with_suffix(".c01").unlink()
    _write_compiled_7x_hdf(cfg.project_prj.with_suffix(".g01.hdf"))
    cfg.project_prj.with_suffix(".x01").write_bytes(b"fresh source x01")
    assert geom_dedup.geometry_groups(cfg, plans) == {}
    cfg.project_prj.with_suffix(".x01").unlink()
    assert geom_dedup.geometry_groups(cfg, plans) == {"g01": plans}


@pytest.mark.parametrize(
    "case",
    [
        "missing x01",
        "empty x01",
        "legacy 6x hdf",
        "stray geompre only",
        "missing xsec",
        "incomplete 2d",
    ],
)
def test_embedded_7x_prepare_rejects_unqualified_products(model, monkeypatch, case):
    cfg, plans, staged, cache = model

    class Runner:
        def __init__(self, *, worker_target, poll_bco):
            pass

        def run(self, config, plan, staged_prj, worker_id, emit, cancel):
            hdf = staged_prj.with_suffix(".g01.hdf")
            xfile = staged_prj.with_suffix(".x01")
            if case == "missing x01":
                _write_compiled_7x_hdf(hdf)
            elif case == "empty x01":
                _write_compiled_7x_hdf(hdf)
                xfile.write_bytes(b"")
            elif case == "legacy 6x hdf":
                _write_compiled_7x_hdf(hdf, version="HEC-RAS 6.6 September 2024")
                xfile.write_bytes(b"x")
            elif case == "stray geompre only":
                _write_compiled_7x_hdf(
                    hdf,
                    include_xs_attrs=False,
                    include_xsec_tables=False,
                    include_stray_geompre=True,
                )
                xfile.write_bytes(b"x")
            elif case == "missing xsec":
                _write_compiled_7x_hdf(hdf, include_xsec_tables=False)
                xfile.write_bytes(b"x")
            else:
                _write_compiled_7x_hdf(hdf, include_2d_area=True, include_2d_tables=False)
                xfile.write_bytes(b"x")

    monkeypatch.setattr(geom_dedup, "PlanRunner", Runner)
    with pytest.raises(RuntimeError):
        geom_dedup.prepare_geometry(cfg, plans[0], staged, cache, lambda _: None, threading.Event())
    assert not (cache / "g01").exists()


def test_embedded_7x_seed_rolls_back_removed_stale_c_on_failure(model, monkeypatch):
    cfg, plans, staged, cache = model

    class Runner:
        def __init__(self, *, worker_target, poll_bco):
            pass

        def run(self, config, plan, staged_prj, worker_id, emit, cancel):
            _write_compiled_7x_hdf(staged_prj.with_suffix(".g01.hdf"))
            staged_prj.with_suffix(".x01").write_bytes(b"fresh 7.0 x01")

    monkeypatch.setattr(geom_dedup, "PlanRunner", Runner)
    geom_dedup.prepare_geometry(cfg, plans[0], staged, cache, lambda _: None, threading.Event())

    prj = Path(shutil.copytree(cfg.project_prj.parent, cache.parent / "slot")) / staged.name
    prj.with_suffix(".x01").write_bytes(b"old x")
    original_hdf = prj.with_suffix(".g01.hdf").read_bytes()
    real_replace = Path.replace

    def fail_on_plan(path, target):
        if target.name == "test.p02":
            raise OSError("cannot replace plan")
        return real_replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_on_plan)
    with pytest.raises(OSError, match="cannot replace plan"):
        geom_dedup.seed_geometry(cfg, plans[1], prj, cache)

    assert prj.with_suffix(".g01.hdf").read_bytes() == original_hdf
    assert prj.with_suffix(".c01").read_bytes() == b"old tables"
    assert prj.with_suffix(".x01").read_bytes() == b"old x"
    assert prj.with_suffix(".p02").read_bytes() == _PLAN


@pytest.mark.parametrize("tamper", ["missing x", "stale x", "unexpected c", "linked x"])
def test_embedded_7x_seed_rejects_tampered_cache_and_linked_x(model, monkeypatch, tamper):
    cfg, plans, staged, cache = model

    class Runner:
        def __init__(self, *, worker_target, poll_bco):
            pass

        def run(self, config, plan, staged_prj, worker_id, emit, cancel):
            _write_compiled_7x_hdf(staged_prj.with_suffix(".g01.hdf"))
            staged_prj.with_suffix(".x01").write_bytes(b"fresh 7.0 x01")

    monkeypatch.setattr(geom_dedup, "PlanRunner", Runner)
    geom_dedup.prepare_geometry(cfg, plans[0], staged, cache, lambda _: None, threading.Event())

    prj = Path(shutil.copytree(cfg.project_prj.parent, cache.parent / "slot")) / staged.name
    if tamper == "missing x":
        (cache / "g01/test.x01").unlink()
    elif tamper == "stale x":
        os.utime(cache / "g01/test.x01", (1, 1))
    elif tamper == "unexpected c":
        (cache / "g01/test.c01").write_bytes(b"bogus")
    else:
        x_staged = prj.with_suffix(".x01")
        x_staged.write_bytes(b"x")
        real_link = geom_dedup.is_link_or_junction
        monkeypatch.setattr(
            geom_dedup, "is_link_or_junction", lambda p: True if p == x_staged else real_link(p)
        )

    with pytest.raises(RuntimeError):
        geom_dedup.seed_geometry(cfg, plans[1], prj, cache)
    assert prj.with_suffix(".p02").read_bytes() == _PLAN
    assert prj.with_suffix(".c01").read_bytes() == b"old tables"


def test_legacy_carries_fresh_x_file_when_produced(model, monkeypatch):
    cfg, plans, staged, cache = model

    class Runner:
        def __init__(self, *, worker_target, poll_bco):
            pass

        def run(self, config, plan, staged_prj, worker_id, emit, cancel):
            _write_hdf(staged_prj.with_suffix(".g01.hdf"))
            staged_prj.with_suffix(".c01").write_bytes(b"legacy tables")
            staged_prj.with_suffix(".x01").write_bytes(b"legacy x01")

    monkeypatch.setattr(geom_dedup, "PlanRunner", Runner)
    geom_dedup.prepare_geometry(cfg, plans[0], staged, cache, lambda _: None, threading.Event())
    prj = Path(shutil.copytree(cfg.project_prj.parent, cache.parent / "slot")) / staged.name
    geom_dedup.seed_geometry(cfg, plans[1], prj, cache)
    assert prj.with_suffix(".c01").read_bytes() == b"legacy tables"
    assert prj.with_suffix(".x01").read_bytes() == b"legacy x01"
