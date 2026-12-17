"""Exercise the experiment UI and real batch pipeline with a fake HEC-RAS solver."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QPushButton, QWidget

from ras_parallel_runner.engine import experiments
from ras_parallel_runner.engine.experiments import (
    BenchmarkTrial,
    ExperimentRunner,
    QueueEntry,
    SweepRange,
    SweepTemplate,
    _write_json,
)
from ras_parallel_runner.engine.hardware import HardwareInfo
from ras_parallel_runner.engine.manifest import retry_plans
from ras_parallel_runner.engine.scheduler import BatchScheduler
from ras_parallel_runner.engine.workspace import WorkspaceManager
from ras_parallel_runner.models import BatchConfig, OutputMode, PlanDescriptor
from ras_parallel_runner.ui.design import apply_design
from ras_parallel_runner.ui.engine_adapter import EngineServices
from ras_parallel_runner.ui.experiments import ExperimentsDialog

from ..synthetic import project_with_placeholder as _create_synthetic_project
from ..synthetic import write_synthetic_plan_hdf as _write_synthetic_plan_hdf

_THETA = "UNET D2 Theta"


class _Solver:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.block = False
        self.fail_workers: set[int] = set()
        self.observed: list[tuple[int, bytes]] = []
        self.restart_input: str | None = None

    def run(
        self,
        config: BatchConfig,
        plan: PlanDescriptor,
        staged_prj: Path,
        _worker_id: int,
        _emit: Callable,
        cancel: threading.Event,
    ) -> None:
        path = staged_prj.with_suffix(f".p{plan.plan_number}")
        if self.restart_input:
            assert (staged_prj.parent / self.restart_input).read_bytes() == b"restart input"
        self.observed.append((config.num_cores, path.read_bytes()))
        self.started.set()
        if self.block:
            cancel.wait(8)
            return
        if cancel.is_set():
            return
        _write_synthetic_plan_hdf(
            path.with_suffix(path.suffix + ".hdf"),
            project_stem=staged_prj.stem,
            plan_number=plan.plan_number,
            plan_title=plan.plan_title,
            complete=config.max_workers not in self.fail_workers,
        )


class _Services(EngineServices):
    def __init__(self) -> None:
        self.solver = _Solver()
        self.batches: list[BatchConfig] = []
        self.hardware = HardwareInfo(8, 8, 64, 64)

    def detect_hardware(self) -> HardwareInfo:
        return self.hardware

    def create_scheduler(
        self, config: BatchConfig, plans: list[PlanDescriptor], emit: Callable[[object], None]
    ) -> BatchScheduler:
        self.batches.append(config)
        return BatchScheduler(
            config,
            plans,
            emit,
            runner=self.solver,
            tcu_checker=lambda *_: (True, "synthetic test"),
            max_retries=0,
        )


@pytest.fixture
def setup(tmp_path: Path) -> tuple[BatchConfig, Path, _Services]:
    project, exe = _create_synthetic_project(tmp_path, ["01", "02"])
    return (
        BatchConfig(
            project,
            exe,
            "6.6",
            ["01", "02"],
            max_workers=1,
            num_cores=1,
            output_mode=OutputMode.IN_PLACE,
            in_place_confirmed=True,
            import_external_inputs=True,
            scratch_root=tmp_path / "scratch",
            dedup_geompre=False,
            smart_skip=True,
        ),
        tmp_path / "results",
        _Services(),
    )


def _add_theta(project: Path, plan: str, extra: bytes = b"") -> bytes:
    path = project.with_suffix(f".p{plan}")
    contents = (
        path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        + b"BEGIN DESCRIPTION:\r\nUNET D2 Theta=0.95\r\nEND DESCRIPTION:\r\n"
        + b"UNET D2 Theta= 0.9 \r\n"
        + extra
    )
    path.write_bytes(contents)
    return contents


def test_queue_runs_projects_in_order_and_converts_wsel_threshold(setup, tmp_path, watch_source):
    config, output, services = setup
    metric, _ = _create_synthetic_project(tmp_path / "second", ["03"], stem="Metric")
    metric.write_text(metric.read_text().replace("English Units", "SI Units"), encoding="utf-8")
    watch_source(config.project_prj.parent)
    watch_source(metric.parent)

    report = ExperimentRunner(
        config,
        services=services,
        mode="queue",
        output_parent=output,
        queue=(QueueEntry(metric, None), QueueEntry(config.project_prj, ("02",))),
    ).run()

    results = report.trials
    assert [(r.project_prj, r.plans, r.project_units, r.state) for r in results] == [
        (metric, ("03",), "m", "verified"),
        (config.project_prj, ("02",), "ft", "verified"),
    ]
    assert services.batches[0].max_wsel_error_warn == pytest.approx(0.03048)
    assert services.batches[1].max_wsel_error_warn == pytest.approx(0.1)
    assert all(
        cfg.output_mode == OutputMode.WORKING_COPY
        and not cfg.smart_skip
        and not cfg.in_place_confirmed
        and not cfg.import_external_inputs
        and not cfg.project_prj.exists()
        for cfg in services.batches
    )
    assert results[0].manifest_path.is_file()
    assert results[1].manifest_path.is_file()
    assert retry_plans(results[0].manifest_path, results[0].output_dir / metric.name) == []
    assert results[0].output_dir != results[1].output_dir
    assert results[0].plan_results[0]["max_wsel_error"] == pytest.approx(0.02)
    assert json.loads(report.path.read_text())["trials"][0]["project_units"] == "m"
    assert not list(report.directory.glob("inputs-*"))


def test_benchmark_compares_verified_batches_and_uses_first_eligible_baseline(setup, monkeypatch):
    config, output, services = setup
    services.solver.fail_workers.add(2)

    # Charge two synthetic core-seconds per plan. Only the experiment clock is
    # virtual; worker waits, I/O and scheduler timeouts still use real time.
    def elapsed():
        return sum(2 / cores for cores, _ in services.solver.observed)

    monkeypatch.setattr(experiments, "time", SimpleNamespace(monotonic=elapsed))
    report = ExperimentRunner(
        config,
        services=services,
        mode="benchmark",
        output_parent=output,
        benchmark=(BenchmarkTrial(2, 2), BenchmarkTrial(1, 1), BenchmarkTrial(1, 2)),
    ).run()

    assert [result.state for result in report.trials] == ["failed", "verified", "verified"]
    failed = report.trials[0]
    assert retry_plans(failed.manifest_path, failed.output_dir / config.project_prj.name) == [
        "01", "02"
    ]
    assert [r.verified_plans for r in report.trials] == [0, 2, 2]
    assert len({result.snapshot_sha256 for result in report.trials}) == 1
    assert len({result.output_dir for result in report.trials}) == 3
    assert report.benchmark is not None
    assert report.benchmark.baseline_trial == 2
    assert report.benchmark.recommended_trial == 3
    assert report.benchmark.speedups == {2: 1.0, 3: 2.0}


def test_queue_preserves_restart_inputs_and_continues_after_invalid_plan(setup):
    config, output, services = setup
    name = config.project_prj.with_suffix(".p01.rst").name
    services.solver.restart_input = name
    (config.project_prj.parent / name).write_bytes(b"restart input")
    flow = config.project_prj.with_suffix(".u02")
    with flow.open("a", encoding="utf-8") as stream:
        stream.write(f"Use Restart=True\nRestart Filename={name}\n")
    report = ExperimentRunner(
        config,
        services=services,
        mode="queue",
        output_parent=output,
        queue=(QueueEntry(config.project_prj, ("99",)), QueueEntry(config.project_prj, ("02",))),
    ).run()
    assert [r.state for r in report.trials] == ["failed", "verified"]
    assert "plan(s) not found: 99" in report.trials[0].notes[-1]
    assert len(services.batches) == 1


@pytest.mark.parametrize("invalid_kind", ["missing", "directory", "link", "missing_base"])
def test_queue_reports_invalid_project_between_valid_rows(setup, tmp_path, invalid_kind):
    config, output, services = setup
    valid = config.project_prj
    invalid = tmp_path / "invalid.prj"
    message = "Select a .prj file"
    if invalid_kind == "directory":
        invalid.mkdir()
    elif invalid_kind == "link":
        try:
            invalid.symlink_to(valid)
        except OSError as exc:
            pytest.skip(f"Symlinks unavailable: {exc}")
        message = "Refusing link"
    elif invalid_kind == "missing_base":
        config = replace(config, project_prj=invalid)

    report = ExperimentRunner(
        config,
        services=services,
        mode="queue",
        output_parent=output,
        queue=(QueueEntry(valid, ("01",)), QueueEntry(invalid, None), QueueEntry(valid, ("02",))),
    ).run()

    trials = json.loads(report.path.read_text())["trials"]
    assert [row["state"] for row in trials] == ["verified", "failed", "verified"]
    assert trials[1]["project_prj"] == str(invalid)
    assert message in trials[1]["notes"][-1]
    assert [batch.selected_plans for batch in services.batches] == [["01"], ["02"]]


def test_sweep_reproducible_samples_and_exact_isolated_overrides(setup, tmp_path, watch_source):
    config, output, services = setup
    before = _add_theta(config.project_prj, "01")
    _add_theta(config.project_prj, "02")
    watch_source(config.project_prj.parent)
    template = SweepTemplate(162, 3, (SweepRange(_THETA, 0.65, 0.80),))
    path = tmp_path / "reusable.json"
    template.save(path)
    loaded = SweepTemplate.load(path)
    assert loaded == template
    assert loaded.sample() == template.sample()
    assert loaded.sample() != replace(loaded, seed=163).sample()

    report = ExperimentRunner(
        config,
        services=services,
        mode="sweep",
        output_parent=output,
        sweep=loaded,
    ).run()

    assert len({result.output_dir for result in report.trials}) == 3
    for idx, result in enumerate(report.trials):
        sample = loaded.sample()[idx][_THETA]
        expected = before.replace(b"Theta= 0.9 ", f"Theta= {sample} ".encode())
        assert result.state == "verified"
        assert result.parameters == {_THETA: sample}
        assert (
            result.output_dir / config.project_prj.with_suffix(".p01").name
        ).read_bytes() == expected
        assert services.solver.observed[idx * 2][1] == expected
    aggregate = json.loads(report.path.read_text())
    assert aggregate["template"]["seed"] == 162
    assert aggregate["trials"][0]["parameters"] == loaded.sample()[0]


def test_failed_sweep_retries_only_against_persistent_sample(setup):
    config, output, services = setup
    _add_theta(config.project_prj, "01")
    config.selected_plans = ["01"]
    services.solver.fail_workers.add(1)
    report = ExperimentRunner(
        config,
        services=services,
        mode="sweep",
        output_parent=output,
        sweep=SweepTemplate(162, 1, (SweepRange(_THETA, 0.7, 0.7),)),
    ).run()
    trial = report.trials[0]
    assert trial.state == "failed"
    assert not services.batches[0].project_prj.exists()
    project = json.loads(trial.manifest_path.read_text())["project"]
    assert Path(project["experiment_source_prj"]) == config.project_prj
    sample = Path(project["project_prj"])
    assert sample == trial.output_dir / config.project_prj.name
    assert b"UNET D2 Theta= 0.7 " in sample.with_suffix(".p01").read_bytes()
    assert retry_plans(trial.manifest_path, sample) == ["01"]
    with pytest.raises(ValueError, match="project mismatch"):
        retry_plans(trial.manifest_path, config.project_prj)


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (b"UNET D2 Theta=0.85\r\n", "unique global"),
        (b"UNET D2 Name=Area A\r\nUNET D2 Theta=0.85\r\n", "unique global"),
        (b"UNET D2 theta=0.85\r\n", "exact plan key"),
    ],
)
def test_ambiguous_sweep_plan_fields_block_all_solver_calls(setup, extra, message):
    config, output, services = setup
    _add_theta(config.project_prj, "01", extra)
    _add_theta(config.project_prj, "02")
    report = ExperimentRunner(
        config,
        services=services,
        mode="sweep",
        output_parent=output,
        sweep=SweepTemplate(42, 2, (SweepRange(_THETA, 0.65, 0.8),)),
    ).run()
    assert [row.state for row in report.trials] == ["failed", "not_run"]
    assert message in report.trials[0].notes[-1]
    assert not services.batches


def test_write_json_formats_values_and_preserves_existing_file_on_nan(tmp_path):
    target = tmp_path / "experiment.json"
    sample_path = tmp_path / "model.prj"
    _write_json(target, {"path": sample_path, "count": 2})

    raw = target.read_text(encoding="utf-8")
    assert raw == json.dumps({"path": str(sample_path), "count": 2}, indent=2) + "\n"

    with pytest.raises(ValueError, match="Out of range float"):
        _write_json(target, {"bad": float("nan")})

    assert target.read_text(encoding="utf-8") == raw
    assert list(tmp_path.iterdir()) == [target]


def test_template_validation_and_integer_distribution(tmp_path):
    with pytest.raises(ValueError, match="Unsupported"):
        SweepRange("DSS Output Filename", 0, 1)
    with pytest.raises(ValueError, match="whole-number"):
        SweepRange("UNET MxIter", 1.5, 3)
    with pytest.raises(ValueError, match="bounds"):
        SweepRange(_THETA, float("nan"), 1)
    with pytest.raises(ValueError, match="units"):
        SweepTemplate(123, 1, (SweepRange("UNET ZTol", 0.01, 0.10),))
    params = SweepRange("UNET MxIter", 1, 3)
    with pytest.raises(ValueError, match="only once"):
        SweepTemplate(123, 1, (params, params))
    samples = SweepTemplate(123, 100, (params,)).sample()
    assert {sample[params.key] for sample in samples} == {1, 2, 3}
    assert all(type(sample[params.key]) is int for sample in samples)
    invalid = tmp_path / "invalid.json"
    invalid.write_text('{"version": 1, "parameters": []}', encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid"):
        SweepTemplate.load(invalid)


def test_sweep_does_not_reinterpret_length_parameters_in_other_units(setup):
    config, output, services = setup
    template = SweepTemplate(123, 1, (SweepRange("UNET ZTol", 0.01, 0.10),), length_units="m")
    report = ExperimentRunner(
        config, services=services, mode="sweep", output_parent=output, sweep=template
    ).run()
    assert "project uses ft" in report.trials[0].notes[-1]
    assert not services.batches


def test_output_inside_source_and_red_budget_are_blocked(setup):
    config, output, services = setup
    queue = (QueueEntry(config.project_prj, ("01",)),)
    with pytest.raises(ValueError, match="outside source"):
        ExperimentRunner(
            config,
            services=services,
            mode="queue",
            output_parent=config.project_prj.parent / "unsafe",
            queue=queue,
        ).run()
    # The default 3 GB estimate would pass. Honor the user's measured peak instead.
    services.hardware = HardwareInfo(8, 8, 8, 16)
    config.ram_per_worker_gb = 10.0
    with pytest.raises(ValueError, match="High resource risk"):
        ExperimentRunner(
            config, services=services, mode="queue", output_parent=output, queue=queue
        ).run()
    assert not output.exists()
    assert not services.batches


@pytest.mark.parametrize("folder", ["output", "scratch"])
def test_invalid_queue_entry_does_not_bypass_overlap_for_valid_source(setup, tmp_path, folder):
    config, output, services = setup
    second, _ = _create_synthetic_project(tmp_path / "second", ["01"])
    unsafe = second.parent / folder
    if folder == "output":
        output = unsafe
    else:
        config = replace(config, scratch_root=unsafe)

    with pytest.raises(ValueError, match="outside source"):
        ExperimentRunner(
            config,
            services=services,
            mode="queue",
            output_parent=output,
            queue=(QueueEntry(tmp_path / "missing.prj", None), QueueEntry(second, None)),
        ).run()
    assert not output.exists() and not unsafe.exists()
    assert not services.batches


def test_source_tree_link_and_external_model_path_fail_closed(setup, tmp_path):
    config, output, services = setup
    link = config.project_prj.parent / "Terrain" / "outside.tif"
    target = tmp_path / "outside.tif"
    target.write_bytes(b"not copied")
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"Symlinks unavailable: {exc}")
    queue = (QueueEntry(config.project_prj, ("01",)),)

    def run():
        return ExperimentRunner(
            config, services=services, mode="queue", output_parent=output, queue=queue
        ).run()

    assert "Refusing link" in run().trials[0].notes[-1]
    link.unlink()
    plan = config.project_prj.with_suffix(".p01")
    plan.write_bytes(plan.read_bytes() + b"DSS Output Filename=../original.dss\n")
    report = run()
    assert report.trials[0].state == "failed"
    assert "external" in report.trials[0].notes[-1].lower()
    assert not services.batches
    assert target.read_bytes() == b"not copied"


def test_queue_cancel_stops_active_scheduler_and_marks_remaining_not_run(setup):
    config, output, services = setup
    services.solver.block = True
    runner = ExperimentRunner(
        config,
        services=services,
        mode="queue",
        output_parent=output,
        queue=(QueueEntry(config.project_prj, ("01",)), QueueEntry(config.project_prj, ("02",))),
    )
    reports = []
    worker = threading.Thread(target=lambda: reports.append(runner.run()))
    worker.start()
    try:
        assert services.solver.started.wait(5)
        runner.cancel()
        worker.join(5)
        assert not worker.is_alive()
    finally:
        runner.cancel()
        worker.join(9)
    report = reports[0]
    assert report.cancelled
    assert [r.state for r in report.trials] == ["cancelled", "not_run"]
    assert len(services.batches) == 1


def test_queue_cancel_during_scheduler_cleanup_keeps_verified_trial(setup, monkeypatch):
    config, output, services = setup
    runner = ExperimentRunner(
        config,
        services=services,
        mode="queue",
        output_parent=output,
        queue=(QueueEntry(config.project_prj, ("01",)), QueueEntry(config.project_prj, ("02",))),
    )
    real_close = WorkspaceManager.close

    def close(workspace):
        runner.cancel()
        real_close(workspace)

    monkeypatch.setattr(WorkspaceManager, "close", close)
    report = runner.run()

    assert report.cancelled
    assert [r.state for r in report.trials] == ["verified", "not_run"]
    assert report.trials[0].verified_plans == 1
    assert report.trials[0].benchmark_eligible
    assert report.trials[0].manifest_path.is_file()
    assert json.loads(report.path.read_text())["cancelled"]
    assert len(services.batches) == 1


@pytest.mark.parametrize("mode", ["benchmark", "queue"])
def test_locked_snapshot_cleanup_preserves_outcome_and_removes_sibling_terrain(
    setup, monkeypatch, caplog, mode
):
    import ras_parallel_runner.engine._workspace_fs as ws_fs

    config, output, services = setup
    (config.project_prj.parent / "locked.txt").write_bytes(b"locked")
    terrain_dir = config.project_prj.parent / "Terrain"
    terrain_dir.mkdir(exist_ok=True)
    (terrain_dir / "dem.tif").write_bytes(b"terrain")

    real_unlink = os.unlink

    def fake_unlink(path):
        target = Path(path)
        if target.name == "locked.txt" and any(p.startswith("inputs-") for p in target.parts):
            raise PermissionError(13, "file is locked", str(path))
        real_unlink(path)

    monkeypatch.setattr(ws_fs.os, "unlink", fake_unlink)
    monkeypatch.setattr(ws_fs.time, "sleep", lambda _: None)

    progress: list[str] = []
    kwargs = (
        {
            "queue": (
                QueueEntry(config.project_prj, ("01",)),
                QueueEntry(config.project_prj, ("02",)),
            )
        }
        if mode == "queue"
        else {"benchmark": (BenchmarkTrial(1, 1), BenchmarkTrial(1, 2))}
    )
    runner = ExperimentRunner(
        config,
        services=services,
        mode=mode,
        output_parent=output,
        emit=lambda event: progress.append(event.message),
        **kwargs,
    )
    with caplog.at_level("WARNING", logger="ras_parallel_runner.engine.experiments"):
        report = runner.run()

    assert [r.state for r in report.trials] == ["verified", "verified"]
    inputs_dirs = list(report.directory.glob("inputs-*"))
    assert len(inputs_dirs) == 1
    assert not list(inputs_dirs[0].rglob("dem.tif"))
    assert list(inputs_dirs[0].rglob("locked.txt"))
    warnings = [msg for msg in progress if "could not remove temporary directory" in msg]
    assert any(str(inputs_dirs[0]) in msg and "file is locked" in msg for msg in warnings)
    assert any(msg in caplog.text for msg in warnings)


def _wait_until(qapp, condition, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if condition():
            return
        time.sleep(0.01)
    assert condition()


@pytest.fixture
def open_experiment(qapp, setup):
    config, output, services = setup
    parent = QWidget()
    apply_design(parent)
    dialog = None

    def open_dialog(mode, *, compact=False):
        nonlocal dialog
        dialog = ExperimentsDialog(config, services=services, mode=mode, parent=parent)
        dialog.output.setText(str(output))
        if compact:
            dialog.resize(800, 580)
        dialog.show()
        qapp.processEvents()
        return dialog

    yield open_dialog

    if dialog is not None:
        dialog.cancel_button.click()
        _wait_until(qapp, lambda: dialog._thread is None)
        dialog.close()
    parent.close()


def _row_is_fully_visible(table, row):
    rect = table.visualItemRect(table.item(row, 0))
    return table.isVisible() and rect.isValid() and table.viewport().rect().contains(rect)


@pytest.mark.gui
@pytest.mark.parametrize("compact", [False, True], ids=["default", "compact"])
@pytest.mark.parametrize(("mode", "compact_rows"), [("benchmark", 4), ("queue", 4), ("sweep", 3)])
def test_themed_setup_fits_rows_and_actions(qapp, open_experiment, compact, mode, compact_rows):
    dialog = open_experiment(mode, compact=compact)
    table = dialog.editor
    for row in range(table.rowCount(), 5):
        if mode == "sweep":
            dialog._append_parameter(_THETA, "0.65", "0.8")
        else:
            values = ["1", str(row + 1)] if mode == "benchmark" else [f"Model{row}.prj", "01"]
            dialog._append(table, values)
    table.scrollToTop()
    qapp.processEvents()
    if compact:
        assert dialog.width() <= 800 and dialog.height() <= 580
    visible = sum(_row_is_fully_visible(table, row) for row in range(table.rowCount()))
    assert visible >= (compact_rows if compact else 5), f"{table.viewport().height()} px viewport"
    actions = dialog.editor_group.findChildren(QPushButton)
    for button in (*actions, dialog.start_button, dialog.close_button):
        area = button.visibleRegion().boundingRect()
        assert area.width() >= button.minimumSizeHint().width(), button.text()
        assert area.height() >= button.minimumSizeHint().height(), button.text()


@pytest.mark.gui
def test_add_trial_reveals_and_selects_new_row_in_overflowing_setup(qapp, open_experiment):
    dialog = open_experiment("benchmark", compact=True)
    table = dialog.editor
    for _ in range(20):
        dialog._append(table, ["1", "1"])
    new_row = table.rowCount()
    assert not _row_is_fully_visible(table, new_row - 1)
    add = next(b for b in dialog.editor_group.findChildren(QPushButton) if b.text() == "Add trial")
    add.click()
    qapp.processEvents()
    assert table.rowCount() == new_row + 1
    assert [index.row() for index in table.selectionModel().selectedRows()] == [new_row]
    assert _row_is_fully_visible(table, new_row)


@pytest.mark.gui
def test_invalid_trial_edit_keeps_validation_visible_in_setup(setup, open_experiment):
    _, output, services = setup
    dialog = open_experiment("benchmark", compact=True)
    dialog.editor.item(0, 1).setText("not a number")
    dialog.start_button.click()
    assert dialog.tabs.currentWidget() is dialog.editor_group
    assert not dialog.status.visibleRegion().isEmpty()
    assert "whole numbers" in dialog.status.text()
    assert dialog._thread is None and not services.batches and not output.exists()


@pytest.mark.gui
@pytest.mark.parametrize("mode", ["queue", "benchmark", "sweep"])
def test_dialog_runs_each_mode_offscreen(qapp, setup, open_experiment, mode):
    config, _, _ = setup
    _add_theta(config.project_prj, "01")
    _add_theta(config.project_prj, "02")
    dialog = open_experiment(mode, compact=True)
    if mode == "sweep":
        dialog.samples.setValue(2)
    elif mode == "queue":
        dialog._append(dialog.editor, [str(config.project_prj), "02"])
    dialog.start_button.click()

    assert dialog.tabs.currentWidget() is dialog.outcome
    _wait_until(qapp, lambda: dialog._thread is None)
    assert "batches verified" in dialog.status.text(), dialog.status.text()
    assert dialog.open_output_button.isEnabled()
    assert dialog.open_trial_button.isEnabled()
    for row in (0, 1):
        assert _row_is_fully_visible(dialog.results, row)
        assert dialog.results.item(row, 1).text() == "verified"
    assert dialog.details.isVisible() and "WSEL error" in dialog.details.toPlainText()

    assert dialog.tabs.isTabEnabled(dialog.tabs.indexOf(dialog.editor_group))
    dialog.tabs.setCurrentWidget(dialog.editor_group)
    qapp.processEvents()
    assert dialog.editor.isVisible() and dialog.editor.isEnabled()
    assert dialog.status.isVisible()


@pytest.mark.gui
def test_dialog_close_and_escape_are_guarded_during_cancel(qapp, setup, open_experiment):
    _, _, services = setup
    services.solver.block = True
    dialog = open_experiment("queue", compact=True)
    dialog.start_button.click()
    _wait_until(qapp, services.solver.started.is_set)
    assert not dialog.close()
    dialog.reject()
    assert dialog.isVisible()
    assert not dialog.editor_group.isEnabled()
    dialog.cancel_button.click()
    _wait_until(qapp, lambda: dialog._thread is None)
    assert "Cancelled" in dialog.status.text()
    assert dialog.editor_group.isEnabled()
    assert dialog.close()
