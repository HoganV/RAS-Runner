"""Dispatch one staged HEC-RAS plan with ras-commander's supported remote adapters."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path, PureWindowsPath
from typing import Any

from ras_parallel_runner.engine._worker_proc import WorkerRequest, _sanitize_frozen_dll_search_path
from ras_parallel_runner.engine._workspace_fs import (
    atomic_copy_file,
    is_link_or_junction,
    safe_copy_dir_no_links,
    safe_rmtree,
)
from ras_parallel_runner.engine.runner import (
    PlanRunner,
    _now_timestamp,
    _validate_staged_not_source,
)
from ras_parallel_runner.models.config import AffinityMode, BatchConfig, OutputMode
from ras_parallel_runner.models.events import LogEvent
from ras_parallel_runner.models.plan import PlanDescriptor

_HOST = r"[A-Za-z0-9][A-Za-z0-9.-]{0,126}"
_TOKEN = r"[A-Za-z0-9][A-Za-z0-9._+-]{0,126}"
_SHA = r"[0-9a-f]{64}"
_POSIX_PATH = r"(?:/[A-Za-z0-9_+.-]+)+"
_WIN_COMPONENT = r"[A-Za-z0-9_()+-](?:[A-Za-z0-9_()+ .-]*[A-Za-z0-9_()+-])?"
_WIN_PATH = rf"[A-Za-z]:\\{_WIN_COMPONENT}(?:\\{_WIN_COMPONENT})*"
_TERMINAL_SLURM = {
    "COMPLETED", "BOOT_FAIL", "CANCELLED", "DEADLINE", "FAILED", "NODE_FAIL",
    "OUT_OF_MEMORY", "PREEMPTED", "REVOKED", "TIMEOUT",
}
_DEFAULT_TIMEOUT = 3600

_REQUIRED = {
    "docker": {"image", "ras_executable"},
    "slurm": {
        "hostname", "username", "remote_scratch", "apptainer_image",
        "apptainer_image_sha256", "ras_executable",
    },
    "psexec": {"hostname", "share_path", "worker_folder", "ras_executable", "session_id"},
}
_OPTIONAL = {
    "docker": {"memory"},
    "slurm": {"partition", "account", "qos", "time_limit", "memory", "port"},
    "psexec": set(),
}


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Remote profile contains duplicate fields.")
        result[name] = value
    return result


def _load_profile(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384:
            raise ValueError("Remote profile exceeds 16 KiB.")
        profile = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("Remote profile must be a readable UTF-8 JSON file.") from None

    if not isinstance(profile, dict) or type(profile.get("version")) is not int:
        raise ValueError("Remote profile must be a JSON object with version 1.")
    if profile["version"] != 1:
        raise ValueError("Only remote profile version 1 is supported.")
    backend = profile.get("backend")
    if not isinstance(backend, str) or backend not in _REQUIRED:
        raise ValueError("Remote profile backend must be docker, slurm, or psexec.")
    missing = _REQUIRED[backend] - profile.keys()
    if missing:
        raise ValueError(f"{backend} profile is missing: {', '.join(sorted(missing))}.")
    if profile.keys() - (_REQUIRED[backend] | _OPTIONAL[backend] | {"version", "backend"}):
        raise ValueError(f"{backend} profile contains unsupported fields; see docs/remote.md.")

    patterns = {
        "hostname": _HOST,
        "username": _TOKEN,
        "share_path": rf"\\\\{_HOST}\\{_WIN_COMPONENT}(?:\\{_WIN_COMPONENT})*",
        "worker_folder": _WIN_PATH,
        "ras_executable": (
            _WIN_PATH if backend == "psexec" else rf"(?:{_WIN_PATH}|{_POSIX_PATH})"
        ),
        "image": rf"[a-z0-9._-]+(?::[0-9]+)?(?:/[a-z0-9._-]+)+@sha256:{_SHA}",
        "memory": r"[1-9][0-9]{0,8}[kKmMgG]" if backend == "docker" else r"[1-9][0-9]{0,8}[KMGTP]",
        "remote_scratch": _POSIX_PATH,
        "apptainer_image": _POSIX_PATH,
        "apptainer_image_sha256": _SHA,
        "partition": _TOKEN,
        "account": _TOKEN,
        "qos": _TOKEN,
        "time_limit": r"(?:[0-9]{1,3}-)?[0-9]{1,2}:[0-5][0-9]:[0-5][0-9]",
    }
    for name, pattern in patterns.items():
        if name in profile and (
            not isinstance(profile[name], str) or not re.fullmatch(pattern, profile[name])
        ):
            raise ValueError(f"Invalid {name} in {backend} profile.")
    for name in ("share_path", "worker_folder", "ras_executable", "remote_scratch",
                 "apptainer_image"):
        if name in profile and {".", ".."}.intersection(re.split(r"[/\\]", profile[name])):
            raise ValueError(f"Invalid {name} in {backend} profile.")
    for name, upper in (("session_id", 65535), ("port", 65535)):
        if name in profile and (type(profile[name]) is not int or not 1 <= profile[name] <= upper):
            raise ValueError(f"Invalid {name} in {backend} profile.")
    if re.split(r"[/\\]", profile["ras_executable"])[-1].casefold() != "ras.exe":
        raise ValueError(f"{backend} ras_executable must name HEC-RAS Ras.exe.")
    if backend == "psexec":
        from ras_commander.ExecutionArtifacts import program_version_major

        share_host = profile["share_path"].split("\\")[2]
        if share_host.casefold() != profile["hostname"].casefold():
            raise ValueError("PsExec share_path must use the configured hostname.")
        # PsExec infers the result format solely from the remote installation path.
        parents = PureWindowsPath(profile["ras_executable"]).parents
        versions = (program_version_major(path.name) for path in parents)
        major = next((value for value in versions if value is not None), None)
        if major is None or major < 5:
            raise ValueError("PsExec ras_executable needs a versioned HEC-RAS 5+ folder, e.g. 6.6.")
    return profile


def validate_profile(path: Path) -> str:
    """Validate the JSON profile locally and return its backend; raises ValueError."""
    return _load_profile(Path(path))["backend"]


def _profile_digest(profile: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()


def prepare_remote_config(config: BatchConfig) -> BatchConfig:
    """Freeze the selected profile for this batch without copying its contents into reports."""
    if config.remote_profile is None or config.output_mode is not OutputMode.WORKING_COPY:
        raise ValueError("Remote execution requires a profile and Working Copy output.")
    profile = _load_profile(config.remote_profile)
    backend = profile["backend"]
    if config.affinity_mode is AffinityMode.DISJOINT_PINNED:
        raise ValueError("Disjoint slot pinning is only available for local workers.")
    if backend != "psexec" and config.num_cores != 1:
        raise ValueError(f"{backend} portable execution requires exactly one core per plan.")
    if backend == "psexec" and sys.platform != "win32":
        raise ValueError("PsExec dispatch requires a Windows controller.")
    return replace(
        config, dedup_geompre=False, remote_backend=backend,
        remote_profile_digest=_profile_digest(profile),
        max_runtime_seconds=config.max_runtime_seconds if config.max_runtime_seconds is not None
        else _DEFAULT_TIMEOUT,
    )


@dataclass(frozen=True)
class _Dispatch:
    profile: dict[str, Any]
    directory: Path
    execution_id: str
    geometry_number: str = ""


class _DispatchError(RuntimeError):
    """An application-authored diagnostic safe to forward from a worker."""


def _make_request(dispatch: _Dispatch, request: WorkerRequest, project: Path) -> Path:
    from ras_commander.remote import PreprocessPolicy, RasExecutionRequest

    # Windows is_file() cannot prove the names will resolve on a case-sensitive host.
    plan_name = f"{project.stem}.p{request.plan_number}"
    names = {item.name for item in project.parent.iterdir()}
    if not {project.name, plan_name} <= names:
        raise _DispatchError(
            f"Portable execution requires the exact filenames {project.name} and {plan_name}."
        )
    for name in names:
        if match := re.fullmatch(
            rf"{re.escape(project.stem)}(\.[gufc][0-9]{{2}}(?:\.hdf)?)", name, re.IGNORECASE
        ):
            expected = project.stem + match[1].lower()
            if name != expected:
                raise _DispatchError(f"Portable execution requires {expected} instead of {name}.")

    profile = dispatch.profile
    identity = profile.get("image") or f"sif:sha256:{profile['apptainer_image_sha256']}"
    geometry = dispatch.geometry_number
    policy = PreprocessPolicy.REBUILD
    if re.fullmatch(r"[0-9]{2}", geometry) and not (request.clear_geompre or request.force_geompre):
        cache = (
            project.with_suffix(f".c{geometry}"),
            project.with_suffix(f".g{geometry}.hdf"),
        )
        authored = project.with_suffix(f".g{geometry}")
        if authored.is_file() and all(
            path.is_file() and path.stat().st_size > 0
            and path.stat().st_mtime_ns >= authored.stat().st_mtime_ns
            for path in cache
        ):
            policy = PreprocessPolicy.REUSE
    if request.force_geompre:
        from ras_parallel_runner.engine.geom_dedup import _updated_flags

        # Portable REBUILD removes .c##, while FORCE_REBUILD also deletes
        # .g##.hdf and its authored associations. Force the native geometry
        # step through the private plan instead, as local RasCmdr does.
        plan = project.parent / plan_name
        plan.write_bytes(
            _updated_flags(
                plan.read_bytes(),
                {"run htab": "-1", "unet use existing ib tables": "0"},
                add_missing=True,
            )
        )
    portable = RasExecutionRequest.create(
        execution_id=dispatch.execution_id,
        request_directory=dispatch.directory,
        source_project_path=project.relative_to(dispatch.directory).as_posix(),
        plan_number=request.plan_number,
        output_directory="results",
        ras_executable=profile["ras_executable"],
        container_identity=identity,
        preprocess_policy=policy,
        timeout_seconds=math.ceil(request.max_runtime_seconds or _DEFAULT_TIMEOUT),
    )
    path = dispatch.directory / "request.json"
    portable.write(path)
    return path


def _docker_options(profile: dict[str, Any]) -> dict[str, Any]:
    return {"pull": "never", "memory": profile.get("memory")}


def _run_docker(dispatch: _Dispatch, request_path: Path) -> tuple[Path, Any]:
    from ras_commander.remote import RasPortableDocker

    if not shutil.which("docker"):
        raise _DispatchError("Install the Docker CLI and put it on PATH.")
    options = _docker_options(dispatch.profile)
    command = RasPortableDocker.build_execute_command(request_path, **options)
    container = command[command.index("--name") + 1]
    if not re.fullmatch(rf"ras-portable-{dispatch.execution_id}-[0-9a-f]{{12}}", container):
        raise _DispatchError("Unexpected ras-commander Docker container naming contract.")
    (dispatch.directory / "docker-container").write_text(container, encoding="ascii")
    result = RasPortableDocker.execute_request(request_path, **options)
    if not result.success or result.receipt is None or not result.receipt.success:
        raise _DispatchError("Docker did not return a verified HEC-RAS result.")
    return request_path, result.receipt


def _slurm_settings(profile: dict[str, Any]) -> tuple[Any, Any]:
    from ras_commander.remote import SlurmSiteConfig, SlurmTransportConfig

    digest = profile["apptainer_image_sha256"]
    return (
        SlurmSiteConfig(
            site_name="ras-runner",
            apptainer_image=profile["apptainer_image"],
            apptainer_image_sha256=digest,
            container_identity=f"sif:sha256:{digest}",
            execution_mode="array",
            slots_per_node=1,
            slurm_memory=profile.get("memory"),
            time_limit=profile.get("time_limit", "02:00:00"),
            partition=profile.get("partition"),
            account=profile.get("account"),
            qos=profile.get("qos"),
        ),
        SlurmTransportConfig(
            mode="ssh",
            transfer_mode="scp",
            hostname=profile["hostname"],
            username=profile["username"],
            remote_scratch=profile["remote_scratch"],
            port=profile.get("port", 22),
        ),
    )


def _check_slurm_clients() -> None:
    """Collection of results/. needs scp's default SFTP transport (OpenSSH 9+)."""
    ssh, scp = shutil.which("ssh"), shutil.which("scp")
    if not ssh or not scp or Path(ssh).parent != Path(scp).parent:
        raise _DispatchError("Install matching OpenSSH 9+ ssh and scp clients on PATH.")
    try:
        version = subprocess.run(
            (ssh, "-V"), capture_output=True, timeout=5, check=False, shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _DispatchError("Could not check the OpenSSH client version.") from exc
    match = re.search(rb"OpenSSH(?:_for_Windows)?_(\d+)\.", version.stderr + version.stdout)
    if version.returncode or not match or int(match[1]) < 9:
        raise _DispatchError("Slurm result retrieval requires OpenSSH 9+ with SFTP-mode scp.")


def _run_slurm(
    dispatch: _Dispatch, request_path: Path, send: Callable[[dict[str, Any]], None],
) -> tuple[Path, Any]:
    from ras_commander.remote import RasSlurm

    _check_slurm_clients()
    site, transport = _slurm_settings(dispatch.profile)
    rendered = RasSlurm.render_submission(
        [request_path], dispatch.directory / "submission", site=site,
        submission_id=dispatch.execution_id,
    )
    staged = RasSlurm.stage(rendered, transport)
    (dispatch.directory / "slurm-submitting").touch()
    submission = RasSlurm.submit(staged)
    if not isinstance(submission.job_id, str) or not re.fullmatch(r"[0-9]+", submission.job_id):
        raise _DispatchError("Slurm did not return a valid job ID.")
    send({"kind": "log", "text": f"Slurm job {submission.job_id} submitted."})
    send({"kind": "stage", "stage": "Waiting for Slurm"})
    while True:
        # sacct can append a truncation marker or an actor ("CANCELLED by 123").
        state = RasSlurm.status(submission).allocation_state.strip().upper()
        state = state.partition(" ")[0].rstrip("+")
        if state in _TERMINAL_SLURM:
            break
        time.sleep(2)
    (dispatch.directory / "slurm-terminal").touch()
    if state != "COMPLETED":
        raise _DispatchError(f"Slurm allocation ended with state {state}.")
    send({"kind": "stage", "stage": "Retrieving Slurm result"})
    collection = RasSlurm.collect(submission)
    receipt = collection.receipts.get(dispatch.execution_id)
    if not collection.success or receipt is None or not receipt.success:
        raise _DispatchError("Slurm did not return a verified HEC-RAS result.")
    (collected_request,) = submission.request_paths
    return collected_request, receipt


def _run_psexec(dispatch: _Dispatch, request: WorkerRequest, project: Path) -> Path:
    from ras_commander import RasPrj, init_ras_project
    from ras_commander.remote import PsexecWorker
    from ras_commander.remote.PsexecWorker import execute_psexec_plan

    profile = dispatch.profile
    psexec = shutil.which("PsExec.exe")
    if not psexec:
        raise _DispatchError("Install Sysinternals PsExec.exe and put it on PATH.")
    ras = init_ras_project(
        project, ras_version=str(request.ras_exe), ras_object=RasPrj(),
        load_results_summary=False, hide_intro=True, accept_tcu=False,
        load_hdf_metadata=False,
    )
    worker = PsexecWorker(
        worker_type="psexec", hostname=profile["hostname"], share_path=profile["share_path"],
        worker_folder=profile["worker_folder"], ras_exe_path=profile["ras_executable"],
        session_id=profile["session_id"], psexec_path=psexec, cores_per_plan=request.num_cores,
        max_runtime_minutes=(request.max_runtime_seconds or _DEFAULT_TIMEOUT) / 60,
    )
    (dispatch.directory / "psexec-started").touch()
    if not execute_psexec_plan(
        worker=worker, plan_number=request.plan_number, ras_obj=ras,
        num_cores=request.num_cores, clear_geompre=request.clear_geompre,
        force_geompre=request.force_geompre, force_rerun=True, autoclean=True,
        sub_worker_id=request.worker_id, copy_geometry_outputs=False,
    ):
        raise _DispatchError("PsExec did not return a verified HEC-RAS result.")
    return project.with_suffix(f".p{request.plan_number}.hdf")


def _execute(
    dispatch: _Dispatch, request: WorkerRequest, send: Callable[[dict[str, Any]], None],
) -> None:
    from ras_commander.remote import RasExecutionRequest

    staged_prj = request.staged_prj
    project = dispatch.directory / "project" / staged_prj.name
    result_name = f"{staged_prj.stem}.p{request.plan_number}.hdf"
    send({"kind": "stage", "stage": "Preparing private remote inputs"})
    try:
        safe_copy_dir_no_links(
            staged_prj.parent, project.parent, skip_file_names_cf=(result_name.casefold(),),
        )
    except OSError:
        raise _DispatchError(
            "Could not copy private staged inputs; check for links and disk space."
        ) from None
    backend = dispatch.profile["backend"]
    send({"kind": "stage", "stage": f"Dispatching HEC-RAS via {backend}"})
    digest = None
    if backend == "psexec":
        artifact = _run_psexec(dispatch, request, project)
    else:
        request_path = _make_request(dispatch, request, project)
        if backend == "docker":
            request_path, receipt = _run_docker(dispatch, request_path)
        else:
            request_path, receipt = _run_slurm(dispatch, request_path, send)
        _, output = RasExecutionRequest.read(request_path).resolve_paths(request_path)
        artifact = output / receipt.result_hdf_path
        if (
            not artifact.is_relative_to(output)
            or ".." in artifact.relative_to(output).parts
            or not artifact.resolve().is_relative_to(output)
            or any(is_link_or_junction(path) for path in (artifact, *artifact.parents)
                   if path.is_relative_to(dispatch.directory))
        ):
            raise _DispatchError("Remote receipt points outside the private result directory.")
        digest = receipt.result_hdf_sha256
    if artifact.name != result_name or not artifact.is_file() or artifact.stat().st_size == 0:
        raise _DispatchError("Remote job did not return the expected final plan HDF.")
    send({"kind": "stage", "stage": "Staging retrieved plan HDF for local QA"})
    atomic_copy_file(artifact, staged_prj.with_name(result_name), expected_sha256=digest)


def _cancel_remote(dispatch: _Dispatch) -> None:
    directory = dispatch.directory
    if dispatch.profile["backend"] == "slurm":
        from ras_commander.remote import RasSlurm, SlurmSubmission

        submission = SlurmSubmission.read(directory / "submission" / "slurm_submission.json")
        _, transport = _slurm_settings(dispatch.profile)
        if submission.submission_id != dispatch.execution_id or submission.transport != transport:
            raise _DispatchError("Slurm cancellation handle does not match this run.")
        if not RasSlurm.cancel(submission):
            raise _DispatchError("Slurm did not return a job ID before interruption.")
    else:
        name = (directory / "docker-container").read_text(encoding="ascii")
        if not re.fullmatch(rf"ras-portable-{dispatch.execution_id}-[0-9a-f]{{12}}", name):
            raise _DispatchError("Docker cancellation handle does not match this run.")
        result = subprocess.run(
            ("docker", "container", "rm", "--force", name), capture_output=True,
            timeout=10, check=False, shell=False,
        )
        if result.returncode and b"No such container: " + name.encode() not in result.stderr:
            raise _DispatchError("Docker could not confirm container removal.")


def _remote_worker(
    dispatch: _Dispatch, cleanup: bool, request: WorkerRequest, messages: Any, start_gate: Any,
) -> None:
    if not start_gate.wait(timeout=30):
        return
    try:
        # Third-party command lines, worker stdout and stderr are not application telemetry.
        with open(os.devnull, "w", encoding="utf-8") as sink:
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                logging.disable(logging.CRITICAL)
                _sanitize_frozen_dll_search_path()
                if cleanup:
                    _cancel_remote(dispatch)
                else:
                    _execute(dispatch, request, messages.put)
        messages.put({"kind": "result", "ok": True, "verified": True})
    except _DispatchError as exc:
        messages.put({"kind": "exception", "error": str(exc)})
    except ImportError:
        messages.put({
            "kind": "exception",
            "error": "Remote execution requires ras-commander 0.127 or newer.",
        })
    except Exception:
        backend = dispatch.profile["backend"]
        action = "cancellation" if cleanup else "dispatch or result retrieval"
        messages.put({"kind": "exception", "error": f"{backend} {action} failed."})


class RemotePlanRunner:
    """Run authorized remote HEC-RAS jobs and leave the final HDF in the worker slot."""

    def run(
        self, config: BatchConfig, plan: PlanDescriptor, staged_prj: Path, worker_id: int,
        emit: Callable[[object], None], cancel: threading.Event,
    ) -> None:
        if cancel.is_set():
            raise RuntimeError(f"Plan {plan.plan_tag} was cancelled before remote launch.")
        if config.remote_profile is None or config.output_mode != OutputMode.WORKING_COPY:
            raise RuntimeError("Remote execution requires a profile and Working Copy mode.")
        try:
            profile = _load_profile(Path(config.remote_profile))
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None
        digest = config.remote_profile_digest
        if digest and digest != _profile_digest(profile):
            raise RuntimeError("Remote profile changed after preflight. Start a new batch.")
        backend = profile["backend"]
        if config.affinity_mode == AffinityMode.DISJOINT_PINNED:
            raise RuntimeError("Disjoint pinned affinity is not supported by remote workers.")
        if backend != "psexec" and config.num_cores != 1:
            raise RuntimeError(f"{backend} portable execution requires exactly one core per plan.")
        if backend == "psexec" and sys.platform != "win32":
            raise RuntimeError("PsExec dispatch requires a Windows controller.")
        if not re.fullmatch(r"[0-9]{2}", plan.plan_number):
            raise RuntimeError("Remote execution requires a two-digit HEC-RAS plan number.")
        if backend == "psexec" and not re.fullmatch(_WIN_COMPONENT, staged_prj.stem):
            raise RuntimeError("Project name uses characters unsupported by PsExec execution.")
        if is_link_or_junction(staged_prj) or is_link_or_junction(staged_prj.parent):
            raise RuntimeError("Remote execution requires a private, unlinked staged project.")
        staged_prj = staged_prj.resolve()
        _validate_staged_not_source(staged_prj, config, plan)
        source_dirs = [config.project_prj.parent.resolve()]
        if plan.plan_file is not None:
            source_dirs.append(plan.plan_file.parent.resolve())
        if any(staged_prj.is_relative_to(source) for source in source_dirs):
            raise RuntimeError(
                "Remote execution requires a staged project outside the source tree."
            )
        timeout = config.max_runtime_seconds
        if timeout is None:
            timeout = _DEFAULT_TIMEOUT
        if not math.isfinite(timeout) or timeout <= 0:
            raise RuntimeError("Remote execution timeout must be positive and finite.")

        def log(level: str, text: str) -> None:
            emit(LogEvent(_now_timestamp(), level, text, worker_id, plan.plan_number))

        dispatch = _Dispatch(
            profile, Path(tempfile.mkdtemp(prefix="remote-", dir=staged_prj.parent.parent)),
            f"ras-{uuid.uuid4().hex}",
            plan.geometry_number,
        )
        run_config = replace(config, max_runtime_seconds=timeout)
        try:
            log("INFO", f"{backend} HEC-RAS execution {dispatch.execution_id}.")
            runner = PlanRunner(worker_target=partial(_remote_worker, dispatch, False))
            runner.run(run_config, plan, staged_prj, worker_id, emit, cancel)
        except RuntimeError:
            self._cleanup_failed_run(dispatch, run_config, plan, staged_prj, worker_id, log)
            raise
        finally:
            try:
                safe_rmtree(dispatch.directory)
            except OSError:
                log(
                    "WARNING",
                    f"Could not delete the private remote execution bundle: {dispatch.directory}",
                )

    @staticmethod
    def _cleanup_failed_run(
        dispatch: _Dispatch, config: BatchConfig, plan: PlanDescriptor, staged_prj: Path,
        worker_id: int, log: Callable[[str, str], None],
    ) -> None:
        directory = dispatch.directory
        if (directory / "psexec-started").exists():
            log("WARNING", "PsExec has no remote cancel API; the solver may still be running.")
            return
        docker = (directory / "docker-container").exists()
        slurm = (directory / "slurm-submitting").exists() and not (
            directory / "slurm-terminal"
        ).exists()
        if not (docker or slurm):
            return
        cleanup = PlanRunner(worker_target=partial(_remote_worker, dispatch, True))
        try:
            cleanup.run(
                replace(config, max_runtime_seconds=15), plan, staged_prj, worker_id,
                lambda _event: None, threading.Event(),
            )
            log("INFO", f"{dispatch.profile['backend']} accepted remote cleanup.")
        except RuntimeError:
            log("WARNING", f"Remote cleanup could not be confirmed for {dispatch.execution_id}.")
