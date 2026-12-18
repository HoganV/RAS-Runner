"""Unattended offscreen self-test for source and frozen Windows builds.

Verifies standard stream safety, core runtime dependencies, lazy ``ras_commander``
APIs, synthetic project loading + HDF QA inspection, offscreen PySide6 GUI startup,
and ``multiprocessing`` (``spawn``) worker startup without invoking HEC-RAS.
"""

from __future__ import annotations

import json
import logging
import multiprocessing
import os
import platform
import sys
import tempfile
import traceback
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ras_parallel_runner import __version__
from ras_parallel_runner.logging_config import ensure_standard_streams
from ras_parallel_runner.runtime_cache import current_runtime

logger = logging.getLogger(__name__)


def _spawn_worker_probe(result_path: str) -> None:
    """Child process entrypoint for verifying frozen ``spawn`` workers."""
    ensure_standard_streams()
    payload: dict[str, Any] = {
        "ok": False,
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "executable": sys.executable,
    }
    try:
        import h5py
        import psutil
        import ras_commander

        from ras_parallel_runner.engine._worker_proc import WorkerRequest, worker_main

        assert callable(worker_main) and WorkerRequest is not None

        resolved: dict[str, str] = {}
        for symbol in (
            "RasCmdr",
            "RasPrj",
            "init_ras_project",
            "RasTcu",
            "HdfResultsPlan",
            "RasPlan",
        ):
            obj = getattr(ras_commander, symbol)
            resolved[symbol] = getattr(obj, "__module__", type(obj).__name__)

        win32_loaded = False
        if sys.platform == "win32":
            import win32con
            import win32gui
            import win32process

            win32_loaded = all(
                mod is not None for mod in (win32gui, win32con, win32process)
            )

        with tempfile.TemporaryDirectory() as tmp:
            probe_hdf = Path(tmp) / "child_probe.hdf"
            with h5py.File(probe_hdf, "w") as handle:
                handle.attrs["probe"] = "ok"
            with h5py.File(probe_hdf, "r") as handle:
                assert handle.attrs["probe"] == "ok"

        payload.update(
            {
                "ok": True,
                "ras_commander_version": getattr(ras_commander, "__version__", "unknown"),
                "h5py_version": h5py.__version__,
                "psutil_version": psutil.__version__,
                "win32_loaded": win32_loaded,
                "resolved_symbols": resolved,
            }
        )
    except Exception as exc:
        payload["error"] = f"{type(exc).__name__}: {exc}"
        payload["traceback"] = traceback.format_exc()

    out = Path(result_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _run_check(name: str, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        details = fn()
        return {"ok": True, "details": details}
    except Exception as exc:
        logger.exception("Self-test check '%s' failed", name)
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(),
        }


def _check_streams_and_logging() -> dict[str, Any]:
    ensure_standard_streams()
    assert sys.stdout is not None
    assert sys.stderr is not None
    sys.stdout.write("")
    sys.stdout.flush()
    sys.stderr.write("")
    sys.stderr.flush()
    logger.info("Self-test unicode stream check: %s", "\u2550" * 4)
    return {
        "stdout_type": type(sys.stdout).__name__,
        "stderr_type": type(sys.stderr).__name__,
    }


def _check_core_dependencies() -> dict[str, Any]:
    import ssl
    from http.client import HTTPSConnection

    import h5py
    import numpy
    import pandas
    import psutil
    import PySide6

    # urllib can silently omit HTTPS support if the packaged OpenSSL DLLs
    # are incompatible. Construct a verified TLS context without connecting.
    context = ssl.create_default_context()
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    assert callable(HTTPSConnection)

    cpu_logical = psutil.cpu_count(logical=True) or 0
    assert cpu_logical >= 1, "psutil returned < 1 logical CPU"
    mem_total = psutil.virtual_memory().total
    assert mem_total > 0, "psutil returned invalid virtual_memory().total"

    with tempfile.TemporaryDirectory() as tmp:
        probe_hdf = Path(tmp) / "probe.hdf"
        with h5py.File(probe_hdf, "w") as handle:
            handle.attrs["File Type"] = b"HEC-RAS Results"
            handle.create_dataset("probe", data=numpy.array([1.0, 2.0, 3.0]))
        with h5py.File(probe_hdf, "r") as handle:
            values = handle["probe"][:].tolist()
        assert values == [1.0, 2.0, 3.0]

    win32_modules: list[str] = []
    if sys.platform == "win32":
        import pywintypes
        import win32api
        import win32con
        import win32gui
        import win32process

        for mod in (pywintypes, win32api, win32con, win32gui, win32process):
            win32_modules.append(mod.__name__)

    return {
        "openssl": ssl.OPENSSL_VERSION,
        "PySide6": PySide6.__version__,
        "h5py": h5py.__version__,
        "hdf5": h5py.version.hdf5_version,
        "numpy": numpy.__version__,
        "pandas": pandas.__version__,
        "psutil": psutil.__version__,
        "cpu_logical": cpu_logical,
        "win32_modules": win32_modules,
    }


def _check_ras_commander_apis() -> dict[str, Any]:
    import ras_commander

    required_symbols = {
        "RasCmdr": ("compute_plan", "cancel_plan"),
        "RasPrj": (),
        "init_ras_project": (),
        "RasTcu": ("is_accepted", "status"),
        "HdfResultsPlan": (
            "get_compute_messages",
            "get_runtime_data",
            "get_volume_accounting",
            "get_unsteady_summary",
        ),
        "RasPlan": ("set_num_cores", "is_plan_steady_state"),
        "ExecutionCallback": (),
        "SynchronizedCallback": (),
        "DialogWatchdog": (),
    }

    resolved: dict[str, dict[str, Any]] = {}
    for name, attrs in required_symbols.items():
        obj = getattr(ras_commander, name)
        missing = [attr for attr in attrs if not callable(getattr(obj, attr, None))]
        if missing:
            raise AssertionError(
                f"ras_commander.{name} missing callable attributes: {missing}"
            )
        resolved[name] = {
            "module": getattr(obj, "__module__", type(obj).__name__),
            "verified_callables": list(attrs),
        }

    return {
        "ras_commander_version": getattr(ras_commander, "__version__", "unknown"),
        "symbols": resolved,
    }


def _check_engine_modules() -> dict[str, Any]:
    import importlib

    required_modules: dict[str, tuple[str, ...]] = {
        "ras_parallel_runner.engine.geom_dedup": ("prepare_geometry", "seed_geometry"),
        "ras_parallel_runner.engine.external_inputs": ("ExternalInputs",),
        "ras_parallel_runner.engine.hardware": ("disjoint_affinity_masks",),
        "ras_parallel_runner.engine.remote": ("RemotePlanRunner", "validate_profile"),
        "ras_parallel_runner.ui.experiments": ("ExperimentsDialog",),
        "ras_parallel_runner.ui.preferences": ("restore_preferences", "save_preferences"),
        "ras_commander.geom": ("GeomPreprocessor",),
        "ras_commander.remote": ("RasSlurm", "RasPortableDocker", "PsexecWorker"),
        "ras_parallel_runner.engine.project_loader": ("load_project",),
        "ras_parallel_runner.engine.hdf_qa": ("inspect_hdf", "classify_qa"),
        "ras_parallel_runner.engine.workspace": ("WorkspaceManager",),
        "ras_parallel_runner.engine.runner": ("PlanRunner",),
        "ras_parallel_runner.engine.manifest": (
            "ManifestWriter",
            "export_csv",
            "export_json",
            "export_markdown",
            "retry_plans",
        ),
        "ras_parallel_runner.engine.scheduler": ("BatchScheduler",),
        "ras_parallel_runner.engine._worker_proc": ("WorkerRequest", "worker_main"),
        "ras_parallel_runner.engine._win_job": ("WindowsJobObject",),
    }

    verified: dict[str, list[str]] = {}
    for module_name, symbols in required_modules.items():
        mod = importlib.import_module(module_name)
        missing = [sym for sym in symbols if getattr(mod, sym, None) is None]
        if missing:
            raise AssertionError(f"{module_name} missing required symbols: {missing}")
        verified[module_name] = list(symbols)

    remote_module = importlib.import_module("ras_commander.remote")
    launcher = Path(remote_module.__file__).with_name("portable_slurm_launcher.py")
    if not launcher.is_file():
        raise AssertionError("Portable Slurm launcher missing from installation.")
    return {"modules": verified, "slurm_launcher": str(launcher)}


class _SyntheticSmokeRasPrjFilter(logging.Filter):
    """Narrowly capture expected no-HEC-RAS/TCU logs during synthetic project smoke."""

    _TARGET_LOGGER = "ras_commander.RasPrj"
    _EXPECTED_ERROR_PREFIXES = (
        "HEC-RAS Version Ras.exe is not recognized or installed.",
        "HEC-RAS Version 6.6 is not recognized or installed.",
        "HEC-RAS Version 6.6 folder exists but Ras.exe not found at expected path:",
    )
    _EXPECTED_WARNING_PREFIX = "HEC-RAS Version 6.6 was not found. Running HEC-RAS will fail."
    _EXPECTED_TCU_SUBSTRING = "Terms & Conditions for Use have NOT been accepted"

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != self._TARGET_LOGGER:
            return True
        try:
            message = record.getMessage()
        except Exception:
            return True
        if record.levelno == logging.ERROR and message.startswith(
            self._EXPECTED_ERROR_PREFIXES
        ):
            return False
        if record.levelno == logging.WARNING and (
            message.startswith(self._EXPECTED_WARNING_PREFIX)
            or (
                message.startswith("HEC-RAS ")
                and self._EXPECTED_TCU_SUBSTRING in message
            )
        ):
            return False
        return True


def _check_ras_commander_project_smoke() -> dict[str, Any]:
    import h5py
    from ras_commander import HdfResultsPlan, RasPlan, RasPrj, init_ras_project

    from ras_parallel_runner.engine.hdf_qa import inspect_hdf
    from ras_parallel_runner.engine.project_loader import load_project
    from ras_parallel_runner.models.plan import ExistingResultStatus

    with tempfile.TemporaryDirectory() as tmp:
        project_dir = Path(tmp)
        prj_path = project_dir / "SmokeProj.prj"
        prj_path.write_text(
            "Proj Title=Self Test Project\n"
            "Current Plan=p01\n"
            "Geom File=g01\n"
            "Unsteady File=u01\n"
            "Plan File=p01\n"
            "English Units\n",
            encoding="utf-8",
        )
        (project_dir / "SmokeProj.p01").write_text(
            "Plan Title=Plan 01\n"
            "Short Identifier=p01\n"
            "Geom File=g01\n"
            "Flow File=u01\n"
            "Simulation Date=01JAN2020,0000,02JAN2020,0000\n"
            "Computation Interval=1MIN\n",
            encoding="utf-8",
        )
        (project_dir / "SmokeProj.g01").write_text("Geom Title=Geom 01\n", encoding="utf-8")
        (project_dir / "SmokeProj.u01").write_text("Flow Title=Flow 01\n", encoding="utf-8")
        (project_dir / "SmokeProj.rasmap").write_text(
            "<RASMapper>\n"
            "  <Version>2.0.0</Version>\n"
            '  <Geometries Checked="True" Expanded="True">\n'
            '    <Layer Name="Geom 01" Type="RASGeometry" Filename=".\\SmokeProj.g01.hdf" />\n'
            "  </Geometries>\n"
            "</RASMapper>\n",
            encoding="utf-8",
        )

        hdf_path = project_dir / "SmokeProj.p01.hdf"
        with h5py.File(hdf_path, "w") as handle:
            handle.attrs["File Type"] = b"HEC-RAS Results"
            summary = handle.create_group("Results/Summary")
            summary.attrs["Compute Process"] = b"Complete Process"
            handle.create_dataset(
                "Results/Summary/Compute Messages (text)",
                data=b"Complete Process\n",
            )

        logger.info(
            "Read-only synthetic project; HEC-RAS installation and TCU are not required."
        )

        # Explicitly forbid implicit TCU/license acceptance during read-only smoke checks,
        # and narrowly capture only expected RasPrj executable-discovery/TCU logs for this
        # synthetic check while preserving any unexpected errors.
        ras_prj_logger = logging.getLogger(_SyntheticSmokeRasPrjFilter._TARGET_LOGGER)
        ras_prj_filter = _SyntheticSmokeRasPrjFilter()
        ras_prj_logger.addFilter(ras_prj_filter)
        try:
            prj = RasPrj()
            init_ras_project(
                str(project_dir),
                "6.6",
                ras_object=prj,
                load_results_summary=False,
                hide_intro=True,
                accept_tcu=False,
                load_hdf_metadata=False,
            )
            assert len(prj.plan_df) == 1, f"Expected 1 plan row, got {len(prj.plan_df)}"
            plan_num = str(prj.plan_df.iloc[0]["plan_number"])
            assert plan_num == "01", f"Unexpected plan_number: {plan_num!r}"
            is_steady = bool(RasPlan.is_plan_steady_state("01", ras_object=prj))
            assert is_steady is False, "Expected unsteady plan classification"

            # Exercise real engine project loader on the synthetic fixture.
            snapshot = load_project(prj_path)
        finally:
            ras_prj_logger.removeFilter(ras_prj_filter)

        messages = HdfResultsPlan.get_compute_messages(hdf_path)
        assert "Complete Process" in (messages or ""), (
            f"Unexpected compute messages: {messages!r}"
        )

        assert len(snapshot.plans) == 1, (
            f"load_project expected 1 plan, got {len(snapshot.plans)}"
        )
        loaded_plan = snapshot.plans[0]
        assert loaded_plan.plan_number == "01", (
            f"load_project unexpected plan_number: {loaded_plan.plan_number!r}"
        )
        assert loaded_plan.is_steady is False, "load_project expected unsteady plan"
        assert loaded_plan.existing_status == ExistingResultStatus.COMPLETE, (
            f"Unexpected existing_status: {loaded_plan.existing_status!r}"
        )

        qa = inspect_hdf(hdf_path)
        assert qa.completion_verified is True, (
            f"inspect_hdf did not verify completion: {qa.summary_message!r}"
        )
        assert qa.error_count == 0, f"inspect_hdf reported errors: {qa.error_count}"

        return {
            "plan_count": len(prj.plan_df),
            "plan_number": plan_num,
            "is_steady": is_steady,
            "compute_messages_verified": True,
            "loader_plan_count": len(snapshot.plans),
            "loader_existing_status": loaded_plan.existing_status.value,
            "hdf_qa_completion_verified": qa.completion_verified,
            "hdf_qa_summary": qa.summary_message,
        }


def _check_qt_gui_offscreen(argv: Sequence[str] | None) -> dict[str, Any]:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    from PySide6.QtCore import QLibraryInfo

    from ras_parallel_runner.app import create_application, resolve_app_icon_path
    from ras_parallel_runner.ui.engine_adapter import EngineServices
    from ras_parallel_runner.ui.main_window import MainWindow

    plugins_path = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath))
    platforms_dir = plugins_path / "platforms"
    assert platforms_dir.is_dir(), f"Qt platforms plugin directory missing: {platforms_dir}"

    plugin_files = sorted(p.name for p in platforms_dir.iterdir() if p.is_file())
    if sys.platform == "win32":
        for required_plugin in ("qwindows.dll", "qoffscreen.dll"):
            assert required_plugin in plugin_files, (
                f"Missing required Qt platform plugin {required_plugin} in {platforms_dir}"
            )

    app = create_application(list(argv) if argv is not None else [sys.argv[0]])
    icon_path = resolve_app_icon_path()
    icon_loaded = not app.windowIcon().isNull()
    if icon_path is not None:
        assert icon_loaded, f"Application window icon failed to load from {icon_path}"

    # Exercise production services without reading or persisting user run preferences.
    window = MainWindow(services=EngineServices())
    try:
        window.show()
        app.processEvents()
        title = window.windowTitle()
        assert "RAS Parallel Runner" in title, f"Unexpected window title: {title!r}"
        assert window.centralWidget() is not None, "MainWindow centralWidget is None"
        assert not window.welcome_page.example_map.pixmap().isNull(), "Missing Baxter River map"
        return {
            "platform_name": app.platformName(),
            "plugins_path": str(plugins_path),
            "platform_plugins": plugin_files,
            "window_title": title,
            "window_icon_path": str(icon_path) if icon_path is not None else None,
            "window_icon_loaded": icon_loaded,
        }
    finally:
        window.close()
        app.processEvents()


def _check_multiprocessing_spawn(timeout_seconds: float) -> dict[str, Any]:
    ctx = multiprocessing.get_context("spawn")
    with tempfile.TemporaryDirectory() as tmp:
        result_file = Path(tmp) / "mp_worker_result.json"
        proc = ctx.Process(target=_spawn_worker_probe, args=(str(result_file),))
        proc.start()
        proc.join(timeout=timeout_seconds)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=5.0)
            if proc.is_alive():
                proc.kill()
                proc.join(timeout=5.0)
            raise TimeoutError(
                f"Spawned worker process did not exit within {timeout_seconds:.1f}s"
            )

        if proc.exitcode != 0:
            raise RuntimeError(
                f"Spawned worker process exited with non-zero code {proc.exitcode}"
            )
        if not result_file.is_file():
            raise RuntimeError("Spawned worker process did not write its result file")

        child_data = json.loads(result_file.read_text(encoding="utf-8"))
        if not child_data.get("ok"):
            raise RuntimeError(
                f"Spawned worker probe reported failure: {child_data.get('error')}"
            )
        if child_data.get("pid") == os.getpid():
            raise AssertionError("Spawned worker PID matched parent PID")
        return child_data


def _check_notices_bundle() -> dict[str, Any]:
    if not getattr(sys, "frozen", False):
        return {"skipped_not_frozen": True}

    exe_dir = Path(sys.executable).resolve().parent
    meipass = getattr(sys, "_MEIPASS", None)
    candidates = [exe_dir / "THIRD_PARTY_NOTICES.txt"]
    if meipass:
        candidates.append(Path(meipass) / "THIRD_PARTY_NOTICES.txt")

    found = next((p for p in candidates if p.is_file()), None)
    assert found is not None, (
        "THIRD_PARTY_NOTICES.txt not found in frozen bundle: "
        + ", ".join(str(p) for p in candidates)
    )
    return {
        "notices_path": str(found),
        "notices_size_bytes": found.stat().st_size,
    }


def _write_report_atomic(report_path: Path, report: dict[str, Any]) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = report_path.with_suffix(report_path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    os.replace(tmp_path, report_path)


def run_self_test(
    report_path: Path,
    *,
    argv: Sequence[str] | None = None,
    mp_timeout_seconds: float = 30.0,
) -> int:
    """Run unattended offscreen self-test checks and write a JSON report.

    Returns ``0`` when all checks pass and ``1`` otherwise.
    """
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    checks: dict[str, dict[str, Any]] = {
        "streams_and_logging": _run_check(
            "streams_and_logging", _check_streams_and_logging
        ),
        "core_dependencies": _run_check(
            "core_dependencies", _check_core_dependencies
        ),
        "ras_commander_apis": _run_check(
            "ras_commander_apis", _check_ras_commander_apis
        ),
        "engine_modules": _run_check("engine_modules", _check_engine_modules),
        "ras_commander_project_smoke": _run_check(
            "ras_commander_project_smoke", _check_ras_commander_project_smoke
        ),
        "qt_gui_offscreen": _run_check(
            "qt_gui_offscreen", lambda: _check_qt_gui_offscreen(argv)
        ),
        "multiprocessing_spawn": _run_check(
            "multiprocessing_spawn",
            lambda: _check_multiprocessing_spawn(mp_timeout_seconds),
        ),
        "notices_bundle": _run_check("notices_bundle", _check_notices_bundle),
    }

    all_passed = all(result.get("ok") is True for result in checks.values())
    runtime = current_runtime()
    report: dict[str, Any] = {
        "status": "passed" if all_passed else "failed",
        "version": __version__,
        "timestamp_utc": datetime.now(UTC).isoformat(),
        "environment": {
            "frozen": bool(getattr(sys, "frozen", False)),
            "meipass": getattr(sys, "_MEIPASS", None),
            "executable": sys.executable,
            "runtime": str(runtime) if runtime is not None else None,
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "qt_qpa_platform": os.environ.get("QT_QPA_PLATFORM"),
            "pid": os.getpid(),
        },
        "checks": checks,
    }

    _write_report_atomic(report_path, report)
    return 0 if all_passed else 1
