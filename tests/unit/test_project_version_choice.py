"""Unit and offscreen UI tests for project-saved HEC-RAS version detection and selection."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from PySide6.QtCore import QStandardPaths

from ras_parallel_runner.engine.hardware import HardwareInfo, assess_budget
from ras_parallel_runner.engine.project_loader import ProjectSnapshot
from ras_parallel_runner.engine.ras_discovery import (
    RasInstallation,
    choose_installation_for_project,
    detect_project_saved_version,
)
from ras_parallel_runner.models import ExistingResultStatus, PlanDescriptor
from ras_parallel_runner.ui.engine_adapter import EngineServices
from ras_parallel_runner.ui.main_window import MainWindow
from ras_parallel_runner.ui.preferences import save_preferences
from ras_parallel_runner.ui.resource_panel import ResourcePanel


def _make_fake_exe(root: Path, version_dir: str) -> Path:
    exe = root / version_dir / "Ras.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ_SYNTHETIC_RAS")
    return exe.resolve()


def _make_installations(root: Path) -> dict[str, RasInstallation]:
    return {
        "7.0": RasInstallation(exe=_make_fake_exe(root, "7.0"), version="7.0"),
        "6.6": RasInstallation(exe=_make_fake_exe(root, "6.6"), version="6.6"),
        "6.4.1": RasInstallation(exe=_make_fake_exe(root, "6.4.1"), version="6.4.1"),
        "6.7 Beta 5": RasInstallation(
            exe=_make_fake_exe(root, "6.7 Beta 5"),
            version="6.7 Beta 5",
            is_prerelease=True,
        ),
    }


def _make_snapshot(prj: Path) -> ProjectSnapshot:
    return ProjectSnapshot(
        project_prj=prj,
        project_title=prj.stem,
        is_metric=False,
        plans=[
            PlanDescriptor(
                plan_number="01",
                plan_title="Synthetic Plan 01",
                short_id="Plan01",
                geometry_number="01",
                flow_number="01",
                is_steady=False,
                configured_cores=2,
                existing_status=ExistingResultStatus.MISSING,
            )
        ],
        warnings=[],
    )


def _wait_until(qapp, predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    qapp.processEvents()
    assert predicate(), "Timed out waiting for Qt UI condition"


class _FakeServices(EngineServices):
    def __init__(self, installations: list[RasInstallation]) -> None:
        self.hardware = HardwareInfo(
            physical_cores=8,
            logical_cores=16,
            total_ram_gb=32.0,
            available_ram_gb=24.0,
        )
        self.installations = list(installations)
        self.load_calls: list[tuple[Path, Path | None]] = []
        self.tcu_checks: list[tuple[Path, str]] = []
        self.load_hooks: dict[Path, Callable[[], None]] = {}
        self.load_errors: dict[Path, Exception] = {}

    def detect_hardware(self) -> HardwareInfo:
        return self.hardware

    def assess_budget(
        self,
        hw: HardwareInfo,
        *,
        workers: int,
        cores: int,
        ram_per_worker_gb: float = 4.0,
    ) -> tuple[str, str]:
        return assess_budget(hw, workers=workers, cores=cores, ram_per_worker_gb=ram_per_worker_gb)

    def discover_installations(self) -> list[RasInstallation]:
        return list(self.installations)

    def identify_installation(self, exe_path: Path) -> RasInstallation:
        resolved = exe_path.resolve()
        for inst in self.installations:
            if inst.exe.resolve() == resolved:
                return inst
        return RasInstallation(exe=resolved, version=resolved.parent.name, source="custom")

    def check_tcu(self, ras_exe: Path, version: str) -> tuple[bool, str]:
        self.tcu_checks.append((ras_exe, version))
        return (True, f"TCU accepted for {version}")

    def load_project(self, project_prj: Path, *, ras_exe: Path | None = None) -> ProjectSnapshot:
        self.load_calls.append((project_prj, ras_exe))
        hook = self.load_hooks.get(project_prj)
        if hook is not None:
            hook()
        err = self.load_errors.get(project_prj)
        if err is not None:
            raise err
        return _make_snapshot(project_prj)


# ----------------------------------------------------------------------
# Detection, normalization, fallback precedence, and path safety tests
# ----------------------------------------------------------------------


def test_detect_explicit_prj_program_version_ignores_description_block(tmp_path: Path) -> None:
    prj = tmp_path / "explicit.prj"
    prj.write_text(
        "\n".join(
            [
                "Proj Title=Explicit Version Project",
                "Begin DESCRIPTION:",
                "Program Version=5.07",
                "Current Plan=p01",
                "END DESCRIPTION:",
                "Program Version=7.00",
                "Current Plan=p01",
                "Plan File=p01",
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "explicit.p01").write_text(
        "Plan Title=Old Plan\nProgram Version=6.60\n",
        encoding="utf-8",
    )

    saved = detect_project_saved_version(prj)
    assert saved.version == "7.0"
    assert saved.raw_version == "7.00"
    assert saved.source == "project"
    assert saved.source_file == prj
    assert saved.is_prerelease is False


def test_detect_current_plan_version_beats_newer_other_plan_and_ignores_description(
    tmp_path: Path,
) -> None:
    prj = tmp_path / "normal.prj"
    prj.write_text(
        "\n".join(
            [
                "Proj Title=Normal Project Without Prj Version",
                "Begin DESCRIPTION:",
                "Program Version=4.10",
                "Current Plan=p99",
                "END DESCRIPTION:",
                "Current Plan=p01",
                "Plan File=p01",
                "Plan File=p02",
            ]
        ),
        encoding="utf-8",
    )
    p01 = tmp_path / "normal.p01"
    p01.write_text(
        "\n".join(
            [
                "Plan Title=Current Plan",
                "Begin DESCRIPTION:",
                "Program Version=9.99",
                "END DESCRIPTION:",
                "Program Version=6.60",
            ]
        ),
        encoding="utf-8",
    )
    p02 = tmp_path / "normal.p02"
    p02.write_text("Plan Title=Newer Other Plan\nProgram Version=7.00\n", encoding="utf-8")
    os.utime(p01, (1_700_000_000, 1_700_000_000))
    os.utime(p02, (1_700_005_000, 1_700_005_000))

    saved = detect_project_saved_version(prj)
    assert saved.version == "6.6"
    assert saved.raw_version == "6.60"
    assert saved.source == "current_plan"
    assert saved.source_file == p01


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("7.00", "7.0"),
        ("6.60", "6.6"),
        ("5.07", "5.0.7"),
        ("6.41", "6.4.1"),
        ("6.4.1", "6.4.1"),
        ("5.00", "5.0"),
    ],
)
def test_detect_normalizes_declared_program_versions(
    tmp_path: Path, raw: str, expected: str
) -> None:
    prj = tmp_path / "ver.prj"
    prj.write_text("Proj Title=Norm\nCurrent Plan=p01\nPlan File=p01\n", encoding="utf-8")
    (tmp_path / "ver.p01").write_text(f"Plan Title=P1\nProgram Version={raw}\n", encoding="utf-8")

    saved = detect_project_saved_version(prj)
    assert saved.version == expected
    assert saved.raw_version == raw
    assert saved.is_prerelease is False


def test_detect_falls_back_to_most_recently_modified_versioned_listed_plan(tmp_path: Path) -> None:
    prj = tmp_path / "fallback.prj"
    prj.write_text(
        "\n".join(
            [
                "Proj Title=Fallback Project",
                "Current Plan=p01",
                "Plan File=p01",
                "Plan File=p02",
                "Plan File=p03",
                "Plan File=p04",
            ]
        ),
        encoding="utf-8",
    )
    # p01 (Current Plan) has no Program Version.
    (tmp_path / "fallback.p01").write_text("Plan Title=No Version\n", encoding="utf-8")
    p02 = tmp_path / "fallback.p02"
    p02.write_text("Plan Title=Older\nProgram Version=6.60\n", encoding="utf-8")
    p03 = tmp_path / "fallback.p03"
    p03.write_text("Plan Title=Newest Versioned\nProgram Version=5.07\n", encoding="utf-8")
    p04 = tmp_path / "fallback.p04"
    p04.write_text("Plan Title=Newest Unversioned\n", encoding="utf-8")

    os.utime(p02, (1_700_000_100, 1_700_000_100))
    os.utime(p03, (1_700_000_200, 1_700_000_200))
    os.utime(p04, (1_700_000_900, 1_700_000_900))

    saved = detect_project_saved_version(prj)
    assert saved.version == "5.0.7"
    assert saved.source == "latest_plan"
    assert saved.source_file == p03


def test_detect_rejects_non_local_plan_paths_and_external_executables(tmp_path: Path) -> None:
    outside = tmp_path / "outside.p01"
    outside.write_text("Plan Title=Outside\nProgram Version=7.00\n", encoding="utf-8")
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    prj = proj_dir / "model.prj"
    prj.write_text(
        "\n".join(
            [
                "Proj Title=Untrusted Paths",
                r"Current Plan=..\outside.p01",
                r"Plan File=C:\Windows\System32\cmd.exe",
                r"Plan File=..\outside.p01",
                "Plan File=sub/p02",
                "Plan File=p03.exe",
                "Plan File=p02",
            ]
        ),
        encoding="utf-8",
    )
    local_plan = proj_dir / "model.p02"
    local_plan.write_text("Plan Title=Safe Local\nProgram Version=6.60\n", encoding="utf-8")

    saved = detect_project_saved_version(prj)
    assert saved.version == "6.6"
    assert saved.source == "latest_plan"
    assert saved.source_file == local_plan


def test_choose_installation_exact_patch_match_and_prerelease_avoidance(tmp_path: Path) -> None:
    installs = _make_installations(tmp_path)
    install_list = [
        installs["7.0"],
        installs["6.6"],
        installs["6.4.1"],
        installs["6.7 Beta 5"],
    ]

    # Exact patch match overrides unrelated preference.
    prj_patch = tmp_path / "patch.prj"
    prj_patch.write_text("Proj Title=Patch\nCurrent Plan=p01\nPlan File=p01\n", encoding="utf-8")
    (tmp_path / "patch.p01").write_text("Program Version=6.41\n", encoding="utf-8")
    choice = choose_installation_for_project(prj_patch, install_list, preferred=installs["7.0"])
    assert choice.matched is True
    assert choice.installation == installs["6.4.1"]
    assert "6.4.1" in choice.reason

    # Patch mismatch (6.4.0 / 6.4 vs installed 6.4.1) must NOT falsely match 6.4.1.
    prj_minor = tmp_path / "minor.prj"
    prj_minor.write_text("Proj Title=Minor\nCurrent Plan=p01\nPlan File=p01\n", encoding="utf-8")
    (tmp_path / "minor.p01").write_text("Program Version=6.40\n", encoding="utf-8")
    choice_minor = choose_installation_for_project(
        prj_minor, install_list, preferred=installs["6.6"]
    )
    assert choice_minor.matched is False
    assert choice_minor.installation == installs["6.6"]
    assert "6.4" in choice_minor.reason

    # Prerelease saved version must NOT silently select installed 6.7 Beta 5.
    prj_beta = tmp_path / "beta.prj"
    prj_beta.write_text("Proj Title=Beta\nCurrent Plan=p01\nPlan File=p01\n", encoding="utf-8")
    (tmp_path / "beta.p01").write_text("Program Version=6.70 Beta 5\n", encoding="utf-8")
    choice_beta = choose_installation_for_project(prj_beta, install_list, preferred=None)
    assert choice_beta.matched is False
    assert choice_beta.installation == installs["7.0"]
    assert choice_beta.installation.is_prerelease is False

    # Only prereleases installed + no explicit preference -> do not silently pick prerelease.
    choice_only_pre = choose_installation_for_project(
        prj_beta, [installs["6.7 Beta 5"]], preferred=None
    )
    assert choice_only_pre.matched is False
    assert choice_only_pre.installation is None


# ----------------------------------------------------------------------
# Offscreen MainWindow UI integration tests
# ----------------------------------------------------------------------


@pytest.mark.gui
def test_mainwindow_matches_saved_version_against_unrelated_preference_and_falls_back(
    qapp, tmp_path: Path
) -> None:
    installs = _make_installations(tmp_path)
    services = _FakeServices(
        [
            installs["7.0"],
            installs["6.6"],
            installs["6.4.1"],
            installs["6.7 Beta 5"],
        ]
    )
    win = MainWindow(services=services)
    try:
        # Simulate user preference set to an unrelated version (6.4.1).
        assert win.add_custom_installation(installs["6.4.1"].exe)
        assert win.selected_installation() == installs["6.4.1"]

        # Open project saved with 6.60 -> should auto-select 6.6 over preference 6.4.1.
        prj_66 = tmp_path / "proj_66.prj"
        prj_66.write_text("Proj Title=P66\nCurrent Plan=p01\nPlan File=p01\n", encoding="utf-8")
        (tmp_path / "proj_66.p01").write_text("Program Version=6.60\n", encoding="utf-8")

        services.tcu_checks.clear()
        win.load_project_async(prj_66)
        _wait_until(qapp, lambda: win._loaded_prj_path == prj_66 and not win._is_loading)

        # Same chosen ras_exe flows to load_project, UI/TCU, and BatchConfig.
        assert services.load_calls[-1] == (prj_66, installs["6.6"].exe)
        assert win.selected_installation() == installs["6.6"]
        assert (installs["6.6"].exe, "6.6") in services.tcu_checks
        cfg = win._batch_config(list(win._snapshot.plans))
        assert cfg.ras_exe == installs["6.6"].exe
        assert cfg.ras_version == "6.6"
        assert "Auto-selected HEC-RAS 6.6" in win.shell.engine_btn.toolTip()
        assert "Auto-selected HEC-RAS 6.6" in win.engine_dialog.tcu_detail_label.text()
        assert "Auto-selected HEC-RAS 6.6" in win.statusBar().currentMessage()

        # Open a different project saved with missing version 5.07 -> retain preferred 6.4.1.
        prj_507 = tmp_path / "proj_507.prj"
        prj_507.write_text("Proj Title=P507\nCurrent Plan=p01\nPlan File=p01\n", encoding="utf-8")
        (tmp_path / "proj_507.p01").write_text("Program Version=5.07\n", encoding="utf-8")

        services.tcu_checks.clear()
        win.load_project_async(prj_507)
        _wait_until(qapp, lambda: win._loaded_prj_path == prj_507 and not win._is_loading)

        assert services.load_calls[-1] == (prj_507, installs["6.4.1"].exe)
        assert win.selected_installation() == installs["6.4.1"]
        assert (installs["6.4.1"].exe, "6.4.1") in services.tcu_checks
        cfg_missing = win._batch_config(list(win._snapshot.plans))
        assert cfg_missing.ras_exe == installs["6.4.1"].exe
        assert cfg_missing.ras_version == "6.4.1"
        assert "5.0.7" in win.shell.engine_btn.toolTip()
        assert "kept preferred HEC-RAS 6.4.1" in win.shell.engine_btn.toolTip()
        assert "5.0.7" in win.statusBar().currentMessage()
    finally:
        win.close()


@pytest.mark.gui
def test_mainwindow_missing_version_without_preference_uses_newest_stable(
    qapp, tmp_path: Path
) -> None:
    installs = _make_installations(tmp_path)
    # Intentionally put prerelease first to verify fallback picks newest stable (7.0).
    services = _FakeServices([installs["6.7 Beta 5"], installs["6.6"], installs["7.0"]])
    win = MainWindow(services=services)
    try:
        prj = tmp_path / "proj_missing.prj"
        prj.write_text("Proj Title=Missing\nCurrent Plan=p01\nPlan File=p01\n", encoding="utf-8")
        (tmp_path / "proj_missing.p01").write_text("Program Version=5.07\n", encoding="utf-8")

        win.load_project_async(prj)
        _wait_until(qapp, lambda: win._loaded_prj_path == prj and not win._is_loading)

        assert services.load_calls[-1] == (prj, installs["7.0"].exe)
        assert win.selected_installation() == installs["7.0"]
        assert "using newest stable HEC-RAS 7.0" in win.shell.engine_btn.toolTip()
    finally:
        win.close()


@pytest.mark.gui
def test_mainwindow_manual_override_survives_same_project_reload_and_stale_loads(
    qapp, tmp_path: Path
) -> None:
    installs = _make_installations(tmp_path)
    services = _FakeServices([installs["7.0"], installs["6.6"], installs["6.4.1"]])
    win = MainWindow(services=services)
    try:
        prj_a = tmp_path / "proj_a.prj"
        prj_a.write_text("Proj Title=A\nCurrent Plan=p01\nPlan File=p01\n", encoding="utf-8")
        (tmp_path / "proj_a.p01").write_text("Program Version=6.60\n", encoding="utf-8")

        win.load_project_async(prj_a)
        _wait_until(qapp, lambda: win._loaded_prj_path == prj_a and not win._is_loading)
        assert win.selected_installation() == installs["6.6"]

        # User manually switches installation to 7.0.
        win.ras_combo.setCurrentIndex(0)
        qapp.processEvents()
        assert win.selected_installation() == installs["7.0"]
        assert "Manually selected HEC-RAS 7.0" in win.shell.engine_btn.toolTip()
        assert "6.6" in win.shell.engine_btn.toolTip()

        # Reloading the same project must respect the manual override.
        win.reload_project()
        _wait_until(qapp, lambda: len(services.load_calls) == 2 and not win._is_loading)
        assert services.load_calls[-1] == (prj_a, installs["7.0"].exe)
        assert win.selected_installation() == installs["7.0"]
        cfg = win._batch_config(list(win._snapshot.plans))
        assert cfg.ras_exe == installs["7.0"].exe
        assert "Manually selected HEC-RAS 7.0" in win.shell.engine_btn.toolTip()

        # Failed load of a different project must not alter the active installation.
        prj_fail = tmp_path / "proj_fail.prj"
        prj_fail.write_text("Proj Title=Fail\nProgram Version=6.41\n", encoding="utf-8")
        services.load_errors[prj_fail] = RuntimeError("synthetic parse failure")
        win.load_project_async(prj_fail)
        _wait_until(qapp, lambda: not win._is_loading)
        assert win.selected_installation() == installs["7.0"]

        # Stale background load must not overwrite a newer project's version choice.
        prj_slow = tmp_path / "proj_slow.prj"
        prj_slow.write_text("Proj Title=Slow\nProgram Version=6.41\n", encoding="utf-8")
        prj_fast = tmp_path / "proj_fast.prj"
        prj_fast.write_text("Proj Title=Fast\nProgram Version=6.60\n", encoding="utf-8")

        slow_entered = threading.Event()
        slow_release = threading.Event()

        def _slow_hook() -> None:
            slow_entered.set()
            slow_release.wait(timeout=5.0)

        services.load_hooks[prj_slow] = _slow_hook
        win.load_project_async(prj_slow)
        assert slow_entered.wait(timeout=5.0)
        win.load_project_async(prj_fast)
        _wait_until(qapp, lambda: win._loaded_prj_path == prj_fast and not win._is_loading)
        assert win.selected_installation() == installs["6.6"]

        slow_release.set()
        time.sleep(0.05)
        qapp.processEvents()
        assert win._loaded_prj_path == prj_fast
        assert win.selected_installation() == installs["6.6"]
    finally:
        win.close()


@pytest.mark.gui
def test_mainwindow_restored_saved_preference_overridden_by_exact_match_on_startup(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    installs = _make_installations(tmp_path)
    config_dir = tmp_path / "config" / "RasParallelRunner"

    def _writable_location(location: QStandardPaths.StandardLocation) -> str:
        assert location == QStandardPaths.StandardLocation.AppConfigLocation
        return str(config_dir)

    monkeypatch.setattr(QStandardPaths, "writableLocation", _writable_location)
    panel = ResourcePanel()
    save_preferences(panel, installs["6.4.1"].exe)
    panel.close()

    services = _FakeServices([installs["7.0"], installs["6.6"], installs["6.4.1"]])
    monkeypatch.setattr(
        "ras_parallel_runner.ui.main_window.EngineServices",
        lambda: services,
    )
    win = MainWindow()
    try:
        # Startup restored saved preference 6.4.1.
        assert win.selected_installation() == installs["6.4.1"]

        # Opening a project saved with 6.60 picks exact match 6.6 over saved preference 6.4.1.
        prj = tmp_path / "startup_66.prj"
        prj.write_text("Proj Title=Startup66\nCurrent Plan=p01\nPlan File=p01\n", encoding="utf-8")
        (tmp_path / "startup_66.p01").write_text("Program Version=6.60\n", encoding="utf-8")

        win.load_project_async(prj)
        _wait_until(qapp, lambda: win._loaded_prj_path == prj and not win._is_loading)
        assert services.load_calls[-1] == (prj, installs["6.6"].exe)
        assert win.selected_installation() == installs["6.6"]
    finally:
        win.close()
