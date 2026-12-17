"""Remote execution API binding with fake workers and no live infrastructure."""

from __future__ import annotations

import importlib
import json
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import h5py
import pytest
import ras_commander
from ras_commander.remote import RasExecutionRequest, RasPortableDocker, RasSlurm, SlurmStatus
from ras_commander.remote.ExecutionContract import sha256_file
from ras_commander.remote.PortableExecution import _prepare_preprocessing

from ras_parallel_runner.engine import remote
from ras_parallel_runner.engine._worker_proc import WorkerRequest
from ras_parallel_runner.models.config import BatchConfig, OutputMode
from ras_parallel_runner.models.plan import PlanDescriptor

from .remote_worker_helpers import _hung_fake_worker

_DOCKER = {
    "version": 1,
    "backend": "docker",
    "image": "registry.example/raster/hecras@sha256:" + "a" * 64,
    "ras_executable": r"C:\Program Files\HEC\HEC-RAS\6.6\Ras.exe",
}
_SLURM = {
    "version": 1,
    "backend": "slurm",
    "hostname": "hpc.example",
    "username": "analyst",
    "remote_scratch": "/scratch/analyst/ras-runner",
    "apptainer_image": "/apps/ras/6.6.sif",
    "apptainer_image_sha256": "b" * 64,
    "ras_executable": "/opt/hec/6.6/Ras.exe",
}
_PSEXEC = {
    "version": 1,
    "backend": "psexec",
    "hostname": "ras-worker",
    "share_path": r"\\ras-worker\RasRemote",
    "worker_folder": r"C:\RasRemote",
    "ras_executable": r"C:\Program Files\HEC\HEC-RAS\6.6\Ras.exe",
    "session_id": 2,
}


@pytest.fixture
def job(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    source_prj = source / "model.prj"
    source_prj.write_text("original", encoding="utf-8")
    stage = tmp_path / "run" / "stage"
    stage.mkdir(parents=True)
    staged_prj = stage / "model.prj"
    staged_prj.write_text("staged", encoding="utf-8")
    (stage / "model.p01").write_text("Geom File=g01\n", encoding="utf-8")
    (stage / "model.p01.hdf").write_bytes(b"stale")
    profile = tmp_path / "profile.json"
    profile.write_text(json.dumps(_DOCKER), encoding="utf-8")
    config = BatchConfig(
        project_prj=source_prj, ras_exe=tmp_path / "Ras.exe", ras_version="6.6",
        selected_plans=["01"], max_workers=1, num_cores=1, remote_profile=profile,
    )
    request = WorkerRequest(
        plan_number="01", is_steady=False, staged_prj=staged_prj, ras_exe=config.ras_exe,
        ras_version="6.6", num_cores=1, clear_geompre=False, force_geompre=False,
        max_runtime_seconds=90, disable_omp_affinity=True, worker_id=2,
    )
    return config, request


def _dispatch(tmp_path, profile):
    directory = tmp_path / "bundle"
    directory.mkdir()
    return remote._Dispatch(profile, directory, "ras-test", "01")


@pytest.mark.parametrize("payload", [_DOCKER, _SLURM, _PSEXEC])
def test_validate_profile(tmp_path, payload):
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert remote.validate_profile(path) == payload["backend"]


@pytest.mark.parametrize(
    "payload",
    [
        _DOCKER | {"env": {"PASSWORD": "secret"}},
        _DOCKER | {"image": "hecras:latest"},
        _SLURM | {"remote_scratch": "/scratch/../other"},
        _SLURM | {"hostname": "host;whoami"},
        _PSEXEC | {"share_path": r"\\other-worker\RasRemote"},
        _PSEXEC | {"ras_executable": r"C:\%VAR%\Ras.exe"},
        _PSEXEC | {"ras_executable": r"C:\HEC-RAS\Ras.exe"},
        _PSEXEC | {"ras_executable": r"C:\HEC-RAS\4.1\Ras.exe"},
        _PSEXEC | {"session_id": True},
        _PSEXEC | {"version": True},
    ],
)
def test_reject_unsupported_profile(tmp_path, payload):
    path = tmp_path / "profile.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError) as exc:
        remote.validate_profile(path)
    assert "secret" not in str(exc.value)


def _fake_receipt(path, *, digest=None):
    portable = RasExecutionRequest.read(path)
    source, output = portable.resolve_paths(path)
    assert not source.with_suffix(".p01.hdf").exists()
    result = output / "runtime" / source.with_suffix(".p01.hdf").name
    result.parent.mkdir(parents=True)
    result.write_bytes(b"fresh HDF")
    return SimpleNamespace(
        success=True, result_hdf_path=result.relative_to(output).as_posix(),
        result_hdf_sha256=digest or sha256_file(result),
    )


@pytest.mark.parametrize("outcome", ["success", "failure", "digest mismatch", "traversal"])
def test_docker_runs_private_portable_request(tmp_path, job, monkeypatch, outcome):
    config, request = job
    dispatch = _dispatch(tmp_path, _DOCKER | {"memory": "4g"})
    monkeypatch.setattr(remote.shutil, "which", lambda name: name)

    def execute_request(path, *, pull, memory):
        assert pull == "never"
        assert memory == "4g"
        portable = RasExecutionRequest.read(path)
        assert portable.num_cores == 1
        assert portable.ras_executable == _DOCKER["ras_executable"]
        assert portable.preprocess_policy == "rebuild"
        assert portable.timeout_seconds == 90
        assert portable.container_identity == _DOCKER["image"]
        if outcome == "failure":
            return SimpleNamespace(success=False, receipt=None)
        receipt = _fake_receipt(path, digest="0" * 64 if outcome == "digest mismatch" else None)
        if outcome == "traversal":
            receipt.result_hdf_path = "../project/model.p01.hdf"
        return SimpleNamespace(success=True, receipt=receipt)

    monkeypatch.setattr(RasPortableDocker, "execute_request", execute_request)
    output = request.staged_prj.with_suffix(".p01.hdf")
    if outcome != "success":
        with pytest.raises((OSError, remote._DispatchError)):
            remote._execute(dispatch, request, lambda _event: None)
        assert output.read_bytes() == b"stale"
    else:
        remote._execute(dispatch, request, lambda _event: None)
        assert output.read_bytes() == b"fresh HDF"
    assert config.project_prj.read_text(encoding="utf-8") == "original"
    assert (dispatch.directory / "docker-container").read_text().startswith(
        "ras-portable-ras-test-"
    )


def test_preflight_freezes_remote_profile_and_rejects_invalid_combinations(job):
    cfg, request = job
    with pytest.raises(ValueError, match="one core"):
        remote.prepare_remote_config(replace(cfg, num_cores=4))
    with pytest.raises(ValueError, match="Working Copy"):
        remote.prepare_remote_config(replace(cfg, output_mode=OutputMode.IN_PLACE))
    frozen = remote.prepare_remote_config(cfg)
    assert frozen.remote_backend == "docker"
    assert frozen.dedup_geompre is False
    cfg.remote_profile.write_text(json.dumps(_DOCKER | {"memory": "8g"}))
    with pytest.raises(RuntimeError, match="changed after preflight"):
        remote.RemotePlanRunner().run(
            frozen, PlanDescriptor("01"), request.staged_prj, 1, lambda _: None, threading.Event()
        )


def test_portable_execution_catches_windows_filename_case_before_dispatch(tmp_path, job):
    _, request = job
    prj = request.staged_prj
    prj.with_suffix(".p01").rename(prj.with_suffix(".P01"))
    with pytest.raises(remote._DispatchError, match="exact filenames"):
        remote._execute(_dispatch(tmp_path, _DOCKER), request, lambda _: None)


@pytest.mark.parametrize("profile", [_DOCKER, _SLURM], ids=["docker", "slurm"])
def test_portable_force_preprocessing_preserves_authored_geometry(
    tmp_path, job, monkeypatch, profile,
):
    _, request = job
    project = request.staged_prj
    plan = project.with_suffix(".p01")
    original_plan = b"Geom File=g01\r\nRun HTab= 0\r\nUNET Use Existing IB Tables= -1\r\n"
    plan.write_bytes(original_plan)
    project.with_suffix(".g01").write_bytes(b"authored geometry")
    tables = project.with_suffix(".c01")
    tables.write_bytes(b"existing compiled tables")
    geometry = project.with_suffix(".g01.hdf")
    with h5py.File(geometry, "w") as hdf:
        hdf.attrs["Terrain Filename"] = "Terrain/dem.hdf"
    assert all(
        path.stat().st_mtime_ns >= project.with_suffix(".g01").stat().st_mtime_ns
        for path in (tables, geometry)
    )

    def execute(_dispatch, path, *_args):
        portable = RasExecutionRequest.read(path)
        source, _ = portable.resolve_paths(path)
        private_plan = source.with_suffix(".p01")
        assert portable.preprocess_policy == "rebuild"
        assert b"Run HTab= -1\r\nUNET Use Existing IB Tables= 0\r\n" in private_plan.read_bytes()
        assert source.with_suffix(".c01").read_bytes() == tables.read_bytes()
        # Exercise the installed ras-commander cleanup used by both backends.
        evidence, _ = _prepare_preprocessing(portable.preprocess_policy, source, private_plan)
        assert evidence["verified_absent_before_compute"] == ["model.c01"]
        with h5py.File(source.with_suffix(".g01.hdf")) as hdf:
            assert hdf.attrs["Terrain Filename"] == "Terrain/dem.hdf"
        return path, _fake_receipt(path)

    monkeypatch.setattr(remote, f"_run_{profile['backend']}", execute)
    remote._execute(
        _dispatch(tmp_path, profile), replace(request, force_geompre=True), lambda _: None
    )

    assert plan.read_bytes() == original_plan
    assert tables.read_bytes() == b"existing compiled tables"
    with h5py.File(geometry) as hdf:
        assert hdf.attrs["Terrain Filename"] == "Terrain/dem.hdf"


def test_slurm_rejects_legacy_scp_before_submission(monkeypatch):
    monkeypatch.setattr(remote.shutil, "which", lambda name: name)
    monkeypatch.setattr(
        remote.subprocess, "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stderr=b"OpenSSH_8.1p1", stdout=b""),
    )
    with pytest.raises(remote._DispatchError, match="SFTP"):
        remote._check_slurm_clients()


@pytest.mark.parametrize("terminal", ["COMPLETED", "FAILED", "CANCELLED by 1234"])
def test_slurm_collects_rendered_request(tmp_path, job, monkeypatch, terminal):
    _, request = job
    dispatch = _dispatch(tmp_path, _SLURM)
    monkeypatch.setattr(remote.shutil, "which", lambda name: name)

    def version(command, **kwargs):
        assert command == ("ssh", "-V") and not kwargs["shell"]
        return SimpleNamespace(returncode=0, stderr=b"OpenSSH_for_Windows_9.5p1", stdout=b"")

    monkeypatch.setattr(remote.subprocess, "run", version)
    monkeypatch.setattr(remote.time, "sleep", lambda _: None)
    states = iter(["PENDING", terminal])

    def stage(rendered, transport):
        assert rendered.site.execution_mode == "array"
        assert transport.mode == "ssh"
        assert transport.transfer_mode == "scp"
        assert transport.identity_file is None
        return replace(
            rendered, transport=transport,
            remote_directory=f"{transport.remote_scratch}/{rendered.submission_id}",
        )

    def submit(staged):
        submitted = replace(staged, job_id="123")
        submitted.write(staged.submission_directory / "slurm_submission.json")
        return submitted

    def collect(submission):
        assert submission.job_id == "123"
        (request_path,) = submission.request_paths
        assert request_path.is_relative_to(submission.submission_directory)
        receipt = _fake_receipt(request_path)
        return SimpleNamespace(success=True, receipts={dispatch.execution_id: receipt})

    monkeypatch.setattr(RasSlurm, "stage", stage)
    monkeypatch.setattr(RasSlurm, "submit", submit)
    monkeypatch.setattr(RasSlurm, "status", lambda _job: SlurmStatus(next(states)))
    monkeypatch.setattr(RasSlurm, "collect", collect)
    output = request.staged_prj.with_suffix(".p01.hdf")
    if terminal == "COMPLETED":
        remote._execute(dispatch, request, lambda _event: None)
        assert output.read_bytes() == b"fresh HDF"
    else:
        with pytest.raises(remote._DispatchError, match="allocation ended"):
            remote._execute(dispatch, request, lambda _event: None)
        assert output.read_bytes() == b"stale"
    assert (dispatch.directory / "slurm-terminal").is_file()

    cancelled = []
    monkeypatch.setattr(RasSlurm, "cancel", lambda job: not cancelled.append(job.job_id))
    remote._cancel_remote(dispatch)
    assert cancelled == ["123"]


def test_psexec_dispatch_with_current_user(tmp_path, job, monkeypatch):
    _, request = job
    dispatch = _dispatch(tmp_path, _PSEXEC)
    monkeypatch.setattr(remote.shutil, "which", lambda _: r"C:\Tools\PsExec.exe")

    def init_ras_project(project, *, ras_version, ras_object, **kwargs):
        assert isinstance(ras_object, ras_commander.RasPrj)
        assert kwargs["accept_tcu"] is False
        assert ras_version == str(request.ras_exe)
        return project

    def execute_psexec_plan(
        *, worker, plan_number, ras_obj, num_cores, clear_geompre, force_geompre,
        force_rerun, autoclean, sub_worker_id, copy_geometry_outputs,
    ):
        assert worker.credentials == {}
        assert worker.system_account is False
        assert worker.max_runtime_minutes == 1.5
        assert plan_number == "01"
        assert num_cores == 1 and sub_worker_id == 2
        assert force_rerun and autoclean
        assert not (clear_geompre or force_geompre or copy_geometry_outputs)
        assert ras_obj.is_relative_to(dispatch.directory)
        result = ras_obj.with_suffix(".p01.hdf")
        assert not result.exists()
        result.write_bytes(b"PsExec HDF")
        return True

    module = importlib.import_module("ras_commander.remote.PsexecWorker")
    monkeypatch.setattr(ras_commander, "init_ras_project", init_ras_project)
    monkeypatch.setattr(module, "execute_psexec_plan", execute_psexec_plan)
    remote._execute(dispatch, request, lambda _event: None)
    assert request.staged_prj.with_suffix(".p01.hdf").read_bytes() == b"PsExec HDF"


@pytest.mark.parametrize("cancel_run", [False, True])
def test_supervisor_interrupts_local_worker_and_attempts_remote_cleanup(
    job, monkeypatch, cancel_run,
):
    config, request = job
    config = replace(config, max_runtime_seconds=5 if cancel_run else 1.5)
    monkeypatch.setattr(remote, "_remote_worker", _hung_fake_worker)
    cancel = threading.Event()
    interrupted = threading.Event()
    thread = None
    if cancel_run:
        def cancel_when_worker_starts():
            deadline = time.monotonic() + 4
            while not request.staged_prj.with_suffix(".started").exists():
                if interrupted.wait(0.02) or time.monotonic() > deadline:
                    return
            cancel.set()

        thread = threading.Thread(target=cancel_when_worker_starts)
        thread.start()

    try:
        expected = "cancelled" if cancel_run else "timed out"
        with pytest.raises(RuntimeError, match=expected):
            remote.RemotePlanRunner().run(
                config, PlanDescriptor("01"), request.staged_prj, 2, lambda _: None, cancel,
            )
    finally:
        interrupted.set()
        if thread is not None:
            thread.join()

    assert request.staged_prj.with_suffix(".started").is_file()
    assert request.staged_prj.with_suffix(".cleanup").is_file()
    assert not list(request.staged_prj.parent.parent.glob("remote-*"))


def test_remote_requires_an_isolated_working_copy(job):
    config, request = job
    runner = remote.RemotePlanRunner()
    plan = PlanDescriptor("01")
    with pytest.raises(RuntimeError, match="Working Copy"):
        runner.run(
            replace(config, output_mode=OutputMode.IN_PLACE), plan,
            request.staged_prj, 2, lambda _: None, threading.Event(),
        )
    with pytest.raises(RuntimeError, match="directly on source"):
        runner.run(config, plan, config.project_prj, 2, lambda _: None, threading.Event())


def test_docker_cancellation_targets_only_the_owned_container(tmp_path, monkeypatch):
    dispatch = _dispatch(tmp_path, _DOCKER)
    container = "ras-portable-ras-test-0123456789ab"
    (dispatch.directory / "docker-container").write_text(container, encoding="ascii")

    def run(command, **kwargs):
        assert command == ("docker", "container", "rm", "--force", container)
        assert kwargs["shell"] is False and kwargs["timeout"] == 10
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(remote.subprocess, "run", run)
    remote._cancel_remote(dispatch)
