"""Drive the real scheduler, spawned worker, RAS Commander and Windows Job Object."""

import json
import queue
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import h5py
import psutil
import pytest

from ras_parallel_runner.engine import runner
from ras_parallel_runner.engine.project_loader import load_project
from ras_parallel_runner.engine.scheduler import BatchScheduler
from ras_parallel_runner.models import BatchConfig, LogEvent, PlanProgressEvent

from ..synthetic import create_synthetic_project, write_synthetic_plan_hdf

pytestmark = [
    pytest.mark.simulated_ras,
    pytest.mark.skipif(sys.platform != "win32", reason="Windows executable launch contract"),
]


def _launch(root: Path, number: str) -> dict:
    return json.loads((root / f"{number}.json").read_text())


@pytest.fixture
def run_batch(tmp_path, simulator_exe, monkeypatch, watch_source):
    monkeypatch.setenv("RPR_SIM_ROOT", str(tmp_path))

    def run(scenarios, *, on_progress=None, shared_geometry=False):
        project = create_synthetic_project(tmp_path, list(scenarios), stem="Test Model")
        watch_source(project.parent)
        (tmp_path / "scenarios.json").write_text(json.dumps(scenarios))
        if shared_geometry:
            with h5py.File(tmp_path / "geometry.hdf", "w") as hdf:
                hdf.attrs["File Type"] = "HEC-RAS Geometry"
                hdf.create_dataset("Geometry/Cross Sections/Attributes", data=[1])
                hdf.create_dataset("Geometry/GeomPreprocess/Status", data=[1])
        for number, scenario in scenarios.items():
            if scenario in {"missing", "crash", "hang"}:
                continue
            write_synthetic_plan_hdf(
                tmp_path / f"{number}.hdf",
                project_stem=project.stem,
                plan_number="99" if scenario == "mismatch" else number,
                plan_title=f"Synthetic Plan {number}",
                complete=scenario != "incomplete",
            )
        cfg = BatchConfig(
            project,
            simulator_exe,
            "6.6",
            list(scenarios),
            max_workers=len(scenarios),
            num_cores=1,
            dest_folder=tmp_path / "results",
            scratch_root=tmp_path / "scratch",
            dedup_geompre=shared_geometry,
            smart_skip=False,
            max_runtime_seconds=90,
        )
        logs = []
        progress = queue.Queue()

        def emit(event):
            if isinstance(event, LogEvent):
                logs.append(event.text)
            elif (
                isinstance(event, PlanProgressEvent)
                and event.stage == "Unsteady Flow Simulation"
                and event.percent == 50
            ):
                progress.put(event.plan_number)

        # The only substituted service: no user registry or real installation.
        # Never authorize an executable other than this session's private fixture.
        def fixture_only(exe, version):
            return exe.resolve(strict=True) == simulator_exe and version == "6.6", "RprSim"

        plans = load_project(project, ras_exe=simulator_exe).plans
        batch = BatchScheduler(cfg, plans, emit, tcu_checker=fixture_only)
        # Keep assertions and test actions on the pytest thread. The scheduler
        # catches exceptions in event handlers, including assertion failures.
        blocked = {n for n, action in scenarios.items() if action in {"wait", "hang"}}
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(batch.run)
            task.add_done_callback(lambda _: progress.put(None))
            try:
                while blocked:
                    try:
                        number = progress.get(timeout=100)
                    except queue.Empty:
                        pytest.fail(f"No progress for {blocked}:\n" + "\n".join(logs))
                    assert number is not None, "\n".join(logs)
                    blocked.discard(number)
                if on_progress:
                    on_progress(batch)
                for number, action in scenarios.items():
                    if action == "wait":
                        (tmp_path / f"{number}.go").touch()
                result = task.result(timeout=100)
            finally:
                if not task.done():
                    batch.cancel_all()

        assert result.manifest_path, "\n".join(logs)
        rows = json.loads(result.manifest_path.read_text(encoding="utf-8"))["plans"]
        for number in scenarios:
            assert (tmp_path / f"{number}.json").exists(), "\n".join(logs)
        return {row["plan_number"]: row for row in rows}, logs

    return run


def test_live_progress_and_verified_publication(run_batch, tmp_path):
    rows, logs = run_batch({"01": "wait"})
    launch = _launch(tmp_path, "01")
    assert Path(launch["plan"]).name == "Test Model.p01"
    assert launch["affinity"] == "disabled"
    assert any(f"(PID {launch['pid']})" in text for text in logs)
    row = rows["01"]
    assert row["state"] == "completed" and row["completion_verified"], "\n".join(logs)
    assert row["volume_error_pct"] == pytest.approx(0.05)
    output = tmp_path / "results" / "Test Model.p01.hdf"
    assert Path(row["output_hdf"]) == output
    assert output.read_bytes() == (tmp_path / "01.hdf").read_bytes()
    assert not list((tmp_path / "scratch").glob("*"))


@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("missing", "verification failed"),
        ("incomplete", "complete_process_missing"),
        ("mismatch", "plan filename mismatch"),
        ("crash", "exit status 42"),
    ],
)
def test_rejected_outputs_are_never_published(run_batch, tmp_path, scenario, reason):
    rows, _ = run_batch({"01": scenario})
    row = rows["01"]
    assert row["state"] == "failed" and not row["completion_verified"], row
    assert reason in row["summary_message"], row
    assert row["output_hdf"] is None
    assert not (tmp_path / "results" / "Test Model.p01.hdf").exists()
    retained = Path(row["retained_worker_dir"])
    assert (retained / "Test Model.bco01").is_file()
    assert (retained / "Test Model.p01.hdf").exists() == (scenario in {"incomplete", "mismatch"})


def test_parallel_plans_reuse_one_preprocessing_run_in_private_slots(run_batch, tmp_path):
    def check_both_live(batch):
        launches = [_launch(tmp_path, n) for n in ("01", "02")]
        assert len({r["worker"] for r in launches}) == 2
        assert len({r["project"] for r in launches}) == 2
        expected = (tmp_path / "geometry.hdf").read_bytes()
        for launch in launches:
            project = Path(launch["project"])
            assert project.is_relative_to(batch.config.scratch_root)
            assert project.with_suffix(".c01").read_bytes() == b"compiled tables"
            assert project.with_suffix(".g01.hdf").read_bytes() == expected
            assert launch["reuse"]

    rows, logs = run_batch(
        {"01": "wait", "02": "wait"}, shared_geometry=True, on_progress=check_both_live
    )
    assert (tmp_path / "geometry.log").read_text().splitlines() == ["01"], "\n".join(logs)
    for number in ("01", "02"):
        assert rows[number]["state"] == "completed", "\n".join(logs)
        output = tmp_path / "results" / f"Test Model.p{number}.hdf"
        assert output.read_bytes() == (tmp_path / f"{number}.hdf").read_bytes()
    assert not list((tmp_path / "scratch").glob("*"))


@pytest.mark.parametrize("action", ["cancel_one", "cancel_all", "timeout"])
def test_stop_terminates_only_owned_process_trees(run_batch, tmp_path, action, monkeypatch):
    scenarios = {"01": "hang"}
    if action != "timeout":
        scenarios["02"] = "wait" if action == "cancel_one" else "hang"
    processes = []

    def stop(batch):
        for number, scenario in scenarios.items():
            if scenario != "hang":
                continue
            launch = _launch(tmp_path, number)
            worker, parent, child = (psutil.Process(launch[k]) for k in ("worker", "pid", "child"))
            assert parent.ppid() == worker.pid and child.ppid() == parent.pid
            assert Path(parent.exe()) == Path(child.exe()) == batch.config.ras_exe
            processes.extend((worker, parent, child))

        if action == "cancel_one":
            assert batch.cancel_plan("01")
        elif action == "cancel_all":
            batch.cancel_all()
        else:
            # Expire only the supervisor's clock once the descendant is alive.
            # The production timeout, Job Object and OS teardown still run.
            clock = SimpleNamespace(monotonic=lambda: time.monotonic() + 120)
            monkeypatch.setattr(runner, "time", clock)

    rows, logs = run_batch(scenarios, on_progress=stop)
    _, alive = psutil.wait_procs(processes, timeout=5)
    assert not alive, f"Surviving processes: {alive}"
    for number, scenario in scenarios.items():
        row = rows[number]
        output = tmp_path / "results" / f"Test Model.p{number}.hdf"
        if scenario == "wait":
            assert row["state"] == "completed", "\n".join(logs)
            assert output.read_bytes() == (tmp_path / f"{number}.hdf").read_bytes()
            continue
        if action == "timeout":
            assert row["state"] == "failed" and "timed out" in row["summary_message"], row
            assert Path(row["retained_worker_dir"]).is_dir()
        else:
            assert row["state"] == "cancelled" and not row["retained_worker_dir"], row
        assert not row["completion_verified"] and not row["output_hdf"]
        assert not output.exists()


def test_locked_destination_preserves_previous_and_recovers_verified_output(run_batch, tmp_path):
    output = tmp_path / "results" / "Test Model.p01.hdf"

    def hold_previous_result(_batch):
        # Normal Windows file handles deny replacement until closed.
        output.write_bytes(b"previous result")
        locks.enter_context(output.open("rb"))

    with ExitStack() as locks:
        rows, logs = run_batch({"01": "wait"}, on_progress=hold_previous_result)
    row = rows["01"]
    assert row["state"] == "failed" and row["completion_verified"], "\n".join(logs)
    assert row["output_hdf"] is None and output.read_bytes() == b"previous result"
    expected = (tmp_path / "01.hdf").read_bytes()
    assert (Path(row["retained_worker_dir"]) / output.name).read_bytes() == expected
    (pending,) = (tmp_path / "scratch").glob(f"*/_pending_copyback/p01_*/{output.name}")
    assert pending.read_bytes() == expected
