from __future__ import annotations

import os
import pickle
import shutil
import threading
from dataclasses import replace
from pathlib import Path
from queue import Queue
from types import SimpleNamespace
from typing import NamedTuple

import h5py
import pytest

from ras_parallel_runner.engine import geom_dedup
from ras_parallel_runner.engine._worker_proc import WorkerRequest
from ras_parallel_runner.models.config import BatchConfig
from ras_parallel_runner.models.events import LogEvent, PlanProgressEvent, WorkerStatusEvent
from ras_parallel_runner.models.plan import PlanDescriptor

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
        def __init__(self, *, worker_target):
            assert pickle.loads(pickle.dumps(worker_target)) is geom_dedup._geometry_worker

        def run(self, config, plan, staged_prj, worker_id, emit, cancel):
            calls.append((config, plan))
            assert not cancel.is_set()
            assert not staged_prj.with_suffix(".c01").exists()
            _write_hdf(staged_prj.with_suffix(".g01.hdf"))
            staged_prj.with_suffix(".c01").write_bytes(b"new tables")
            assert not (model.cache / "g01").exists()
            emit(LogEvent("", "WARNING", "Native test warning", worker_id, plan.plan_number))
            emit(LogEvent("", "INFO", "Plan compute completed and verified.", worker_id))
            emit(PlanProgressEvent(plan.plan_number, worker_id, "Completed", 100))

    monkeypatch.setattr(geom_dedup, "PlanRunner", Runner)
    return calls


def test_prepare_and_seed_preserve_source_and_hydraulic_flags(model, fake_runner):
    cfg, plans, staged, cache = model
    cfg = replace(cfg, force_geompre=True, clear_geompre=True)
    source_before = {path: path.read_bytes() for path in cfg.project_prj.parent.iterdir()}
    events = []
    geom_dedup.prepare_geometry(cfg, plans[0], staged, cache, events.append, threading.Event())
    assert fake_runner == [(cfg, plans[0])]
    assert {type(event) for event in events} == {LogEvent, PlanProgressEvent, WorkerStatusEvent}
    assert [event.stage for event in events if isinstance(event, PlanProgressEvent)] == [
        "Geometry Preprocessor"
    ]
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
    assert all(path.read_bytes() == before for path, before in source_before.items())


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
    with pytest.raises(RuntimeError):
        geom_dedup.prepare_geometry(cfg, plans[0], staged, cache, lambda _: None, cancel)
    assert not cache.exists() or not list(cache.iterdir())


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
