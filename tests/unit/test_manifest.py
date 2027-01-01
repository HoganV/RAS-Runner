"""Unit tests for incremental run manifest writing, exports, and retry selection."""

from __future__ import annotations

import csv
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ras_parallel_runner.engine import manifest as manifest_mod
from ras_parallel_runner.engine.manifest import (
    MANIFEST_FILENAME,
    SCHEMA_VERSION,
    ManifestWriter,
    export_csv,
    export_json,
    export_markdown,
    retry_plans,
)
from ras_parallel_runner.models import (
    BatchConfig,
    OutputMode,
    PlanDescriptor,
    PlanJob,
    PlanQaMetrics,
    PlanState,
)


def _make_config(
    tmp_path: Path,
    *,
    selected_plans: list[str] | None = None,
    compute_sha256: bool = False,
) -> BatchConfig:
    prj = tmp_path / "source" / "CedarCreek.prj"
    prj.parent.mkdir(parents=True, exist_ok=True)
    prj.write_text("Proj Title=CedarCreek\n", encoding="utf-8")
    ras_exe = tmp_path / "HEC-RAS" / "Ras.exe"
    ras_exe.parent.mkdir(parents=True, exist_ok=True)
    ras_exe.write_bytes(b"")
    return BatchConfig(
        project_prj=prj,
        ras_exe=ras_exe,
        ras_version="6.6",
        selected_plans=selected_plans or ["01", "02", "03"],
        max_workers=2,
        num_cores=4,
        output_mode=OutputMode.WORKING_COPY,
        dest_folder=tmp_path / "dest",
        scratch_root=tmp_path / "scratch",
        compute_sha256=compute_sha256,
    )


def _make_job(
    plan_number: str,
    *,
    title: str = "",
    state: PlanState = PlanState.QUEUED,
    is_steady: bool = False,
    qa: PlanQaMetrics | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> PlanJob:
    desc = PlanDescriptor(
        plan_number=plan_number,
        plan_title=title or f"Plan {plan_number}",
        short_id=f"P{plan_number}",
        geometry_number="01",
        flow_number=plan_number,
        is_steady=is_steady,
    )
    return PlanJob(
        descriptor=desc,
        selected=True,
        state=state,
        started_at=started_at,
        finished_at=finished_at,
        qa=qa or PlanQaMetrics(),
    )


def test_manifest_writer_incremental_atomic_snapshots(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, selected_plans=["01", "02"], compute_sha256=False)
    dest = tmp_path / "output_run"
    out_hdf = dest / "CedarCreek.p01.hdf"

    jobs = [
        _make_job("01", title="10yr Existing", state=PlanState.QUEUED),
        _make_job("02", title="100yr Existing", state=PlanState.QUEUED),
    ]
    writer = ManifestWriter(cfg, dest, jobs)
    assert writer.path == dest / MANIFEST_FILENAME

    # First incremental snapshot while both plans are queued.
    writer.write()
    assert writer.path.is_file()
    snap1 = json.loads(writer.path.read_text(encoding="utf-8"))
    assert snap1["schema_version"] == SCHEMA_VERSION
    assert snap1["project"]["project_prj"] == str(cfg.project_prj)
    assert snap1["project"]["destination"] == str(dest)
    assert snap1["hecras"]["ras_version"] == "6.6"
    assert snap1["settings"]["max_workers"] == 2
    assert snap1["settings"]["num_cores"] == 4
    assert snap1["settings"]["compute_sha256"] is False
    assert snap1["host"]["logical_cores"] >= 1
    assert snap1["host"]["os"]
    assert [p["state"] for p in snap1["plans"]] == ["queued", "queued"]

    # Mutate jobs in place and write second snapshot.
    out_hdf.write_bytes(b"synthetic-hdf-bytes-01")
    jobs[0].state = PlanState.COMPLETED
    jobs[0].started_at = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    jobs[0].finished_at = datetime(2026, 12, 15, 10, 1, 30, tzinfo=UTC)
    jobs[0].qa = PlanQaMetrics(
        completion_verified=True,
        wall_seconds=90.0,
        solver_seconds=84.5,
        geompre_seconds=3.2,
        volume_error_pct=0.04,
        max_wsel_error=0.01,
        warning_count=0,
        error_count=0,
        summary_message="Verified Complete Process | Vol Err: 0.04%",
        output_hdf=out_hdf,
    )
    jobs[1].state = PlanState.RUNNING
    jobs[1].worker_id = 2

    writer.write()
    snap2 = json.loads(writer.path.read_text(encoding="utf-8"))
    assert snap2["run_id"] == snap1["run_id"]
    assert snap2["created_at"] == snap1["created_at"]
    assert snap2["summary"]["completed"] == 1
    assert snap2["summary"]["running"] == 1

    p01 = snap2["plans"][0]
    assert p01["plan_number"] == "01"
    assert p01["state"] == "completed"
    assert p01["completion_verified"] is True
    assert p01["wall_seconds"] == pytest.approx(90.0)
    assert p01["solver_seconds"] == pytest.approx(84.5)
    assert p01["geompre_seconds"] == pytest.approx(3.2)
    assert p01["volume_error_pct"] == pytest.approx(0.04)
    assert p01["max_wsel_error"] == pytest.approx(0.01)
    assert p01["output_hdf"] == str(out_hdf)
    assert p01["output_hdf_size_bytes"] == len(b"synthetic-hdf-bytes-01")
    assert p01["output_hdf_mtime"] is not None
    assert p01["output_hdf_sha256"] is None

    # No temporary files left behind after atomic writes.
    leftover_tmps = list(dest.glob("*.tmp"))
    assert leftover_tmps == []


def test_manifest_writer_sha256_toggle_and_caching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dest = tmp_path / "dest_sha"
    dest.mkdir(parents=True, exist_ok=True)
    hdf_file = dest / "CedarCreek.p01.hdf"
    hdf_file.write_bytes(b"payload-v1")

    hash_calls: list[Path] = []
    real_hasher = manifest_mod._compute_file_sha256

    def _counting_hasher(path: Path) -> str:
        hash_calls.append(path)
        return real_hasher(path)

    monkeypatch.setattr(manifest_mod, "_compute_file_sha256", _counting_hasher)

    # 1. compute_sha256=False never invokes hasher.
    cfg_off = _make_config(tmp_path, selected_plans=["01"], compute_sha256=False)
    job = _make_job(
        "01",
        state=PlanState.COMPLETED,
        qa=PlanQaMetrics(completion_verified=True, output_hdf=hdf_file),
    )
    ManifestWriter(cfg_off, dest, [job]).write()
    assert hash_calls == []

    # 2. compute_sha256=True hashes once and reuses cache across repeated writes.
    cfg_on = _make_config(tmp_path, selected_plans=["01"], compute_sha256=True)
    writer = ManifestWriter(cfg_on, dest, [job])
    writer.write()
    writer.write()
    assert len(hash_calls) == 1

    data1 = json.loads(writer.path.read_text(encoding="utf-8"))
    assert data1["plans"][0]["output_hdf_sha256"] == hashlib.sha256(b"payload-v1").hexdigest()

    # 3. Updating file contents invalidates cache key and recalculates SHA-256.
    hdf_file.write_bytes(b"payload-v2-different-length")
    writer.write()
    assert len(hash_calls) == 2

    data2 = json.loads(writer.path.read_text(encoding="utf-8"))
    assert (
        data2["plans"][0]["output_hdf_sha256"]
        == hashlib.sha256(b"payload-v2-different-length").hexdigest()
    )


def test_manifest_writer_sanitizes_non_finite_floats(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, selected_plans=["01"])
    job = _make_job(
        "01",
        state=PlanState.COMPLETED_WITH_WARNINGS,
        qa=PlanQaMetrics(
            completion_verified=True,
            wall_seconds=float("nan"),
            solver_seconds=float("inf"),
            volume_error_pct=float("nan"),
            max_wsel_error=float("-inf"),
        ),
    )
    writer = ManifestWriter(cfg, tmp_path / "dest_nan", [job])
    writer.write()

    loaded = json.loads(writer.path.read_text(encoding="utf-8"))
    rec = loaded["plans"][0]
    assert rec["wall_seconds"] == 0.0
    assert rec["solver_seconds"] is None
    assert rec["volume_error_pct"] is None
    assert rec["max_wsel_error"] is None


def test_retry_plans_selects_failed_cancelled_and_interrupted_states(tmp_path: Path) -> None:
    cfg = _make_config(
        tmp_path,
        selected_plans=["01", "02", "03", "04", "05", "06", "07", "08"],
    )
    jobs = [
        _make_job("01", state=PlanState.COMPLETED),
        _make_job("02", state=PlanState.SKIPPED),
        _make_job("03", state=PlanState.COMPLETED_WITH_WARNINGS),
        _make_job("04", state=PlanState.FAILED),
        _make_job("05", state=PlanState.CANCELLED),
        _make_job("06", state=PlanState.RUNNING),
        _make_job("07", state=PlanState.QUEUED),
        _make_job("08", state=PlanState.PENDING),
    ]
    writer = ManifestWriter(cfg, tmp_path / "dest_retry", jobs)
    writer.write()

    assert retry_plans(writer.path, cfg.project_prj) == ["04", "05", "06", "07", "08"]
    assert retry_plans(writer.path, cfg.project_prj, include_warnings=True) == [
        "03",
        "04",
        "05",
        "06",
        "07",
        "08",
    ]

    # Case-variant / non-normalized path to the same project succeeds on Windows.
    alt_path = cfg.project_prj.parent / "." / cfg.project_prj.name
    assert retry_plans(writer.path, alt_path) == ["04", "05", "06", "07", "08"]


def test_retry_plans_validates_project_and_malformed_inputs(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, selected_plans=["01"])
    writer = ManifestWriter(cfg, tmp_path / "dest_valid", [_make_job("01", state=PlanState.FAILED)])
    writer.write()

    # Different project path must be rejected.
    other_prj = tmp_path / "other" / "OtherModel.prj"
    with pytest.raises(ValueError, match="mismatch"):
        retry_plans(writer.path, other_prj)

    # Missing manifest raises FileNotFoundError.
    with pytest.raises(FileNotFoundError):
        retry_plans(tmp_path / "does_not_exist.json", cfg.project_prj)

    # Directory path raises ValueError.
    with pytest.raises(ValueError, match="regular file"):
        retry_plans(tmp_path, cfg.project_prj)

    # Invalid JSON raises ValueError.
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError, match="Malformed manifest JSON"):
        retry_plans(bad_json, cfg.project_prj)

    # Non-dict root raises ValueError.
    list_root = tmp_path / "list_root.json"
    list_root.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        retry_plans(list_root, cfg.project_prj)

    # Missing project_prj in manifest raises ValueError.
    no_prj = tmp_path / "no_prj.json"
    no_prj.write_text(json.dumps({"plans": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="project_prj"):
        retry_plans(no_prj, cfg.project_prj)

    # Malformed plan_number (non two-digit) raises ValueError.
    bad_plan_num = tmp_path / "bad_plan_num.json"
    bad_plan_num.write_text(
        json.dumps(
            {
                "project": {"project_prj": str(cfg.project_prj)},
                "plans": [{"plan_number": "p01", "state": "failed"}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="two-digit plan_number"):
        retry_plans(bad_plan_num, cfg.project_prj)

    # Unrecognized state raises ValueError.
    bad_state = tmp_path / "bad_state.json"
    bad_state.write_text(
        json.dumps(
            {
                "project": {"project_prj": str(cfg.project_prj)},
                "plans": [{"plan_number": "01", "state": "exploded"}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unrecognized state"):
        retry_plans(bad_state, cfg.project_prj)


def test_export_csv_and_markdown_reports(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, selected_plans=["01", "02"], compute_sha256=True)
    dest = tmp_path / "dest_export"
    dest.mkdir(parents=True, exist_ok=True)
    hdf_p01 = dest / "CedarCreek.p01.hdf"
    hdf_p01.write_bytes(b"export-hdf-data")
    failed_dir = dest / "_failed_workers" / "plan_02"
    failed_dir.mkdir(parents=True, exist_ok=True)

    jobs = [
        _make_job(
            "01",
            title="100yr | Proposed\nBridge",
            state=PlanState.COMPLETED_WITH_WARNINGS,
            qa=PlanQaMetrics(
                completion_verified=True,
                wall_seconds=45.25,
                solver_seconds=41.5,
                geompre_seconds=2.1,
                unsteady_seconds=38.75,
                postprocess_seconds=0.65,
                max_iterations=9,
                volume_error_pct=1.75,
                max_wsel_error=0.08,
                warning_count=2,
                error_count=0,
                summary_message="Completed with warnings (vol | check)",
                output_hdf=hdf_p01,
            ),
        ),
        _make_job(
            "02",
            title="500yr Existing",
            state=PlanState.FAILED,
            qa=PlanQaMetrics(
                completion_verified=False,
                wall_seconds=12.0,
                error_count=1,
                summary_message="Incomplete run: 'Complete Process' marker not found",
                retained_worker_dir=failed_dir,
            ),
        ),
    ]
    writer = ManifestWriter(cfg, dest, jobs)
    writer.write()

    csv_out = tmp_path / "reports" / "nested" / "summary.csv"
    md_out = tmp_path / "reports" / "nested" / "qa_report.md"
    json_out = tmp_path / "snapshots" / "run.json"

    export_json(writer.path, json_out)
    assert json.loads(json_out.read_bytes()) == json.loads(writer.path.read_bytes())
    assert retry_plans(json_out, cfg.project_prj) == ["02"]
    export_csv(writer.path, csv_out)
    export_markdown(writer.path, md_out)

    # Verify CSV contents and column preservation.
    with csv_out.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 2
    assert rows[0]["plan_number"] == "01"
    assert rows[0]["state"] == "completed_with_warnings"
    assert rows[0]["completion_verified"] == "true"
    assert rows[0]["volume_error_pct"] == "1.75"
    assert rows[0]["unsteady_seconds"] == "38.75"
    assert rows[0]["postprocess_seconds"] == "0.65"
    assert rows[0]["max_iterations"] == "9"
    assert rows[0]["output_hdf_sha256"] == hashlib.sha256(b"export-hdf-data").hexdigest()
    assert rows[1]["plan_number"] == "02"
    assert rows[1]["state"] == "failed"
    assert rows[1]["volume_error_pct"] == ""
    assert rows[1]["retained_worker_dir"] == str(failed_dir)

    # Verify Markdown contents, escaped pipes/newlines, and artifact links.
    md_text = md_out.read_text(encoding="utf-8")
    assert "# HEC-RAS Parallel Runner QA Report" in md_text
    assert "## Run Metadata" in md_text
    assert "## Plan QA Results" in md_text
    assert "## Artifacts & Diagnostics" in md_text
    assert "100yr \\| Proposed Bridge" in md_text
    assert "Completed with warnings (vol \\| check)" in md_text
    assert "1.750000%" in md_text
    assert hashlib.sha256(b"export-hdf-data").hexdigest() in md_text
    assert str(failed_dir) in md_text

    # No leftover temporary files.
    assert list(csv_out.parent.glob("*.tmp")) == []


def test_export_csv_and_markdown_reject_overwriting_input_manifest(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, selected_plans=["01"])
    dest = tmp_path / "dest_no_overwrite"
    writer = ManifestWriter(cfg, dest, [_make_job("01", state=PlanState.COMPLETED)])
    writer.write()

    original_bytes = writer.path.read_bytes()
    candidate_targets = [
        writer.path,
        writer.path.parent / "." / writer.path.name,
        writer.path.parent / writer.path.name.upper(),
    ]

    for target in candidate_targets:
        with pytest.raises(ValueError, match="must not overwrite input manifest"):
            export_csv(writer.path, target)
        with pytest.raises(ValueError, match="must not overwrite input manifest"):
            export_json(writer.path, target)
        with pytest.raises(ValueError, match="must not overwrite input manifest"):
            export_markdown(writer.path, target)

    assert writer.path.read_bytes() == original_bytes


def test_export_markdown_uses_fixed_decimal_errors(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, selected_plans=["01", "02", "03", "04", "05"])
    jobs = [
        _make_job(
            "01",
            state=PlanState.COMPLETED,
            qa=PlanQaMetrics(completion_verified=True, volume_error_pct=0.0010475),
        ),
        _make_job(
            "02",
            state=PlanState.COMPLETED,
            qa=PlanQaMetrics(
                completion_verified=True, volume_error_pct=2.59e-6, max_wsel_error=1e-5
            ),
        ),
        _make_job(
            "03",
            state=PlanState.COMPLETED,
            qa=PlanQaMetrics(completion_verified=True, volume_error_pct=-0.0010475),
        ),
        _make_job(
            "04",
            state=PlanState.COMPLETED,
            qa=PlanQaMetrics(completion_verified=True, volume_error_pct=0.0),
        ),
        _make_job(
            "05",
            state=PlanState.COMPLETED,
            qa=PlanQaMetrics(completion_verified=True, volume_error_pct=1.75),
        ),
    ]
    writer = ManifestWriter(cfg, tmp_path / "dest_small_vol", jobs)
    writer.write()

    md_out = tmp_path / "small_vol_report.md"
    export_markdown(writer.path, md_out)
    md_text = md_out.read_text(encoding="utf-8")

    assert "| 0.001048% |" in md_text
    assert "| 0.000003% | 0.000010 |" in md_text
    assert "| -0.001048% |" in md_text
    assert "| 0.000000% |" in md_text
    assert "| 1.750000% |" in md_text


@pytest.mark.parametrize("unit", ["m", "ft", None])
def test_qa_traceability_and_legacy_manifests(tmp_path, unit):
    from ras_parallel_runner import __version__

    cfg = _make_config(tmp_path)
    cfg.project_units = unit
    writer = ManifestWriter(cfg, tmp_path / "output", [
        _make_job("01", qa=PlanQaMetrics(max_wsel_error=0.12))
    ])
    writer.write()
    data = json.loads(writer.path.read_text(encoding="utf-8"))
    assert data["runner_version"] == __version__
    assert data["wsel_unit"] == unit
    if unit is None:
        del data["runner_version"], data["wsel_unit"]
        writer.path.write_text(json.dumps(data), encoding="utf-8")
    csv_out = tmp_path / "plans.csv"
    md_out = tmp_path / "plans.md"
    export_csv(writer.path, csv_out)
    export_markdown(writer.path, md_out)
    with csv_out.open(encoding="utf-8", newline="") as file:
        row = next(csv.DictReader(file))
    expected = unit or "unknown"
    assert row["runner_version"] == (__version__ if unit else "unknown")
    assert row["wsel_unit"] == expected
    assert row["max_wsel_error"] == "0.12"
    report = md_out.read_text(encoding="utf-8")
    assert f"Max WSEL Err ({expected})" in report
    assert f"wsel_warn=`0.1 {expected}`" in report
    assert f"**Runner version:** `{row['runner_version']}`" in report


def test_retry_writes_original_snapshot_and_protects_other_runs(tmp_path, monkeypatch):
    cfg = _make_config(tmp_path)
    job = _make_job("01")
    writer = ManifestWriter(cfg, tmp_path / "work", [job])
    writer.write()
    job.state = PlanState.FAILED
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("locked")

        patch.setattr(manifest_mod, "_atomic_write_text", fail)
        with pytest.raises(OSError, match="locked"):
            writer.write()
    job.state = PlanState.QUEUED
    writer.retry_write()
    assert json.loads(writer.path.read_text("utf-8"))["plans"][0]["state"] == "failed"
    other = ManifestWriter(cfg, writer.path.parent, [job])
    other.write()
    before = writer.path.read_bytes()
    with pytest.raises(ValueError, match="different run"):
        writer.retry_write()
    assert writer.path.read_bytes() == before
