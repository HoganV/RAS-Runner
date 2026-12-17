"""Focused unit tests for WorkspaceManager scratch cleanup and warnings."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import pytest

from ras_parallel_runner.engine import workspace as ws_mod
from ras_parallel_runner.engine._workspace_fs import is_link_or_junction
from ras_parallel_runner.engine.scheduler import BatchScheduler
from ras_parallel_runner.engine.workspace import WorkspaceManager
from ras_parallel_runner.models.config import OutputMode
from ras_parallel_runner.models.events import LogEvent
from ras_parallel_runner.models.plan import PlanDescriptor

from .test_workspace import _build_sample_project, _make_config


def test_scrub_slot_continues_cleaning_heavy_siblings_and_preserves_junctions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    dest = tmp_path / "dest"
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    wm.prepare()

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    slot_dir = wm.stage(1, plan1).parent
    slot = wm._active_slots[1]

    locked_file = slot_dir / "00_locked.tmp"
    locked_file.write_bytes(b"locked")
    heavy_sibling = slot_dir / "zz_heavy_private"
    heavy_sibling.mkdir()
    (heavy_sibling / "big.bin").write_bytes(b"X" * 4096)

    real_rmtree = ws_mod.safe_rmtree

    def _fail_on_locked(target: Path, **kwargs: Any) -> None:
        if target == locked_file:
            raise PermissionError("simulated locked file")
        real_rmtree(target, **kwargs)

    monkeypatch.setattr(ws_mod, "safe_rmtree", _fail_on_locked)

    with pytest.raises(PermissionError, match="simulated locked file"):
        wm._scrub_slot(slot)

    assert locked_file.exists()
    assert not heavy_sibling.exists()
    assert not (slot_dir / "DSS").exists()
    assert (dest / "Terrain" / "DEM.tif").is_file()
    if wm._use_junctions:
        assert is_link_or_junction(slot_dir / "Terrain")

    monkeypatch.setattr(ws_mod, "safe_rmtree", real_rmtree)
    wm.cleanup(1)
    wm.close()


def _disable_junctions(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_junction(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no junction")

    monkeypatch.setattr(ws_mod, "create_junction", _no_junction)


def test_failed_reset_slot_removes_copied_terrain_and_does_not_reuse_slot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    dest = tmp_path / "dest"
    _disable_junctions(monkeypatch)
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    wm.prepare()
    assert not wm._use_junctions

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    plan2 = PlanDescriptor(plan_number="02", geometry_number="02")
    slot1 = wm.stage(1, plan1).parent
    wm.stage(2, plan2)
    retained = wm.retain(2, plan2)
    assert (slot1 / "Terrain" / "DEM.tif").is_file()
    assert not is_link_or_junction(slot1 / "Terrain")

    # Simulate _scrub_slot failing before reaching the copied Terrain directory.
    def _early_fail(_slot: Any) -> set[str]:
        raise PermissionError("scrub aborted before Terrain")

    monkeypatch.setattr(wm, "_scrub_slot", _early_fail)

    wm.reset_slot(1)

    # Fallback safe_rmtree discarded the copied Terrain and slot; not parked or orphaned.
    assert not slot1.exists()
    assert 1 not in wm._parked_slots
    assert slot1 not in wm._orphan_slots
    assert retained.is_dir()

    # Next stage gets a fresh slot directory, not the failed slot path.
    fresh = wm.stage(1, plan1).parent
    assert fresh != slot1
    wm.cleanup(1)
    wm.close()
    assert retained.is_dir()
    assert (dest / "Terrain" / "DEM.tif").is_file()


def test_failed_reset_slot_records_orphan_only_when_fallback_rmtree_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    watch_source,
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    watch_source(prj.parent)
    dest = tmp_path / "dest"
    _disable_junctions(monkeypatch)
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    wm.prepare()

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    slot1 = wm.stage(1, plan1).parent
    locked = slot1 / "00_locked.tmp"
    locked.write_bytes(b"still-locked")

    real_rmtree = ws_mod.safe_rmtree
    rmtree_calls: list[Path] = []

    def _fail_locked(target: Path, **kwargs: Any) -> None:
        rmtree_calls.append(target)
        if target == locked:
            raise PermissionError("still locked")
        if target == slot1:
            for child in list(slot1.iterdir()):
                if child != locked:
                    real_rmtree(child)
            raise PermissionError("slot still holds locked file")
        real_rmtree(target, **kwargs)

    monkeypatch.setattr(ws_mod, "safe_rmtree", _fail_locked)
    monkeypatch.setattr(ws_mod, "_CLOSE_RMDIR_RETRY_DELAY", 0.001)

    with pytest.raises(PermissionError, match="still holds locked file"):
        wm.reset_slot(1)

    assert slot1 in rmtree_calls
    assert not (slot1 / "Terrain").exists()
    assert slot1 in wm._orphan_slots
    assert 1 not in wm._parked_slots

    wm.close()
    assert any(str(slot1) in w for w in wm.cleanup_warnings)
    assert (dest / "Terrain" / "DEM.tif").is_file()


def test_close_retries_lingering_empty_parked_slot_even_with_protected_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    dest = tmp_path / "dest"
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    wm.prepare()

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    plan2 = PlanDescriptor(plan_number="02", geometry_number="02")
    slot1 = wm.stage(1, plan1).parent
    wm.reset_slot(1)
    reused = wm.stage(1, plan2).parent
    assert reused == slot1
    wm.reset_slot(1)

    # Worker 2 fails and is retained under _failed_workers (protected evidence).
    slot2 = wm.stage(2, plan2).parent
    (slot2 / "clue.txt").write_text("failed", encoding="utf-8")
    retained = wm.retain(2, plan2)
    untracked = wm.run_dir / "untracked_empty"
    untracked.mkdir()

    # Simulate NTFS delete-pending where safe_rmtree empties slot1 and returns
    # WITHOUT error, yet the empty directory still exists until a later os.rmdir retry.
    real_rmtree = ws_mod.safe_rmtree
    real_rmdir = os.rmdir
    rmdir_attempts = 0

    def _rmtree_leaves_empty_slot1(target: Path, **kwargs: Any) -> None:
        if target == slot1:
            for child in list(slot1.iterdir()):
                real_rmtree(child)
            return  # Returns without error while empty slot1 lingers.
        real_rmtree(target, **kwargs)

    def _flaky_rmdir(target: os.PathLike[str] | str) -> None:
        nonlocal rmdir_attempts
        if Path(target) == slot1:
            rmdir_attempts += 1
            if rmdir_attempts < 3:
                raise PermissionError("transient NTFS delete-pending")
        real_rmdir(target)

    monkeypatch.setattr(ws_mod, "safe_rmtree", _rmtree_leaves_empty_slot1)
    monkeypatch.setattr(os, "rmdir", _flaky_rmdir)
    monkeypatch.setattr(ws_mod, "_CLOSE_RMDIR_RETRY_DELAY", 0.001)

    wm.close()

    assert rmdir_attempts == 3
    assert not slot1.exists()
    assert wm.cleanup_warnings == []
    assert (retained / "clue.txt").read_text(encoding="utf-8") == "failed"
    assert untracked.is_dir()


def test_close_warns_for_seed_and_parked_slot_and_scheduler_forwards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    watch_source,
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    watch_source(prj.parent)
    dest = tmp_path / "dest"
    cfg = _make_config(prj, tmp_path / "scratch", dest)
    wm = WorkspaceManager(cfg)
    wm.prepare()

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    slot1 = wm.stage(1, plan1).parent
    wm.reset_slot(1)
    # Without junctions a parked slot is empty and the fallback rmdir succeeds.
    # Leave a file behind so the simulated lock prevents cleanup on every host.
    (slot1 / "locked.tmp").write_bytes(b"locked")
    seed_dir = wm.run_dir / "_model_seed"

    def _fail_all(_target: Path, **_kwargs: Any) -> None:
        raise PermissionError("locked")

    monkeypatch.setattr(ws_mod, "safe_rmtree", _fail_all)
    monkeypatch.setattr(ws_mod, "_CLOSE_RMDIR_RETRY_DELAY", 0.001)

    events: list[object] = []
    scheduler = BatchScheduler(cfg, [], emit=events.append)
    scheduler._workspace = wm

    with caplog.at_level(logging.WARNING, logger="ras_parallel_runner.engine.workspace"):
        scheduler._close_workspace_safely()

    assert any(str(seed_dir) in w for w in wm.cleanup_warnings)
    assert any(str(slot1) in w for w in wm.cleanup_warnings)
    assert any(str(seed_dir) in r.message for r in caplog.records)
    assert any(str(slot1) in r.message for r in caplog.records)

    warn_logs = [e.text for e in events if isinstance(e, LogEvent) and e.level == "WARNING"]
    assert any(str(seed_dir) in text for text in warn_logs)
    assert any(str(slot1) in text for text in warn_logs)


def test_close_warns_when_final_empty_run_dir_cannot_be_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    dest = tmp_path / "dest"
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))
    wm.prepare()
    run_dir = wm.run_dir

    real_rmdir = os.rmdir

    def _lock_run_dir(target: os.PathLike[str] | str) -> None:
        if Path(target) == run_dir:
            raise PermissionError("run_dir locked")
        real_rmdir(target)

    monkeypatch.setattr(os, "rmdir", _lock_run_dir)
    monkeypatch.setattr(ws_mod, "_CLOSE_RMDIR_RETRY_DELAY", 0.001)

    wm.close()

    assert run_dir.is_dir()
    assert any(str(run_dir) in w for w in wm.cleanup_warnings)


def test_in_place_retained_worker_preserves_seed_static_targets_and_cleans_private_seed(
    tmp_path: Path,
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    wm = WorkspaceManager(
        _make_config(
            prj,
            tmp_path / "scratch",
            output_mode=OutputMode.IN_PLACE,
            in_place_confirmed=True,
        )
    )
    wm.prepare()

    plan1 = PlanDescriptor(plan_number="01", geometry_number="01")
    slot1 = wm.stage(1, plan1).parent
    (slot1 / "solver.err").write_text("diverged", encoding="utf-8")
    retained = wm.retain(1, plan1)

    manifest = wm.manifest_dir / "run_manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    seed_dir = wm.run_dir / "_model_seed"

    wm.close()

    assert wm.cleanup_warnings == []
    assert manifest.is_file()
    assert (retained / "solver.err").read_text(encoding="utf-8") == "diverged"
    if wm._use_junctions:
        # Static junction target in _model_seed is preserved; duplicated private seed files removed.
        assert (seed_dir / "Terrain" / "DEM.tif").is_file()
        assert (retained / "Terrain" / "DEM.tif").is_file()
        assert not (seed_dir / "Coastal.prj").exists()
        assert not (seed_dir / "DSS").exists()
        assert sorted(p.name for p in seed_dir.iterdir()) == sorted(wm._static_dir_names)
    else:
        assert not seed_dir.exists()


def test_prepare_rollback_warns_with_leftover_path_and_cleans_siblings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    watch_source,
) -> None:
    prj = _build_sample_project(tmp_path / "src")
    watch_source(prj.parent)
    dest = tmp_path / "dest"
    wm = WorkspaceManager(_make_config(prj, tmp_path / "scratch", dest))

    def _boom(*_args: Any) -> None:
        raise RuntimeError("injected prepare failure")

    monkeypatch.setattr(wm, "_verify_source_unmodified", _boom)

    real_rmtree = ws_mod.safe_rmtree
    failed_run_dir: list[Path] = []

    def _fail_run_dir(target: Path, **kwargs: Any) -> None:
        if "_run_" in target.name:
            failed_run_dir.append(target)
            raise PermissionError("locked scratch run dir")
        real_rmtree(target, **kwargs)

    monkeypatch.setattr(ws_mod, "safe_rmtree", _fail_run_dir)

    with pytest.raises(RuntimeError, match="injected prepare failure"):
        wm.prepare()

    assert len(failed_run_dir) == 1
    assert not dest.exists()
    assert any(str(failed_run_dir[0]) in w for w in wm.cleanup_warnings)
