"""Unit tests for HEC-RAS live progress parsing and `.bco##` tailing."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from ras_parallel_runner.engine.progress_parser import (
    ProgressParser,
    SimulationWindow,
    classify_bco_log_level,
    is_notable_bco_line,
    parse_hecras_datetime,
    parse_plan_simulation_window,
    parse_simulation_date_line,
)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.parametrize(
    ("date_str", "time_str", "expected"),
    [
        ("01JAN2024", "0000", datetime(2024, 1, 1, 0, 0, 0)),
        ("1Jan2024", "0630", datetime(2024, 1, 1, 6, 30, 0)),
        ("15SEP2024", "12:00", datetime(2024, 9, 15, 12, 0, 0)),
        ("15sep2024", "12:34:56", datetime(2024, 9, 15, 12, 34, 56)),
        # HEC-RAS 2400 / 24:00 end-of-day convention
        ("05JAN2024", "2400", datetime(2024, 1, 6, 0, 0, 0)),
        ("05JAN2024", "24:00", datetime(2024, 1, 6, 0, 0, 0)),
        ("31DEC2024", "24:00:00", datetime(2025, 1, 1, 0, 0, 0)),
    ],
)
def test_parse_hecras_datetime_valid(date_str: str, time_str: str, expected: datetime) -> None:
    assert parse_hecras_datetime(date_str, time_str) == expected


@pytest.mark.parametrize(
    ("date_str", "time_str"),
    [
        ("", "0000"),
        ("01JAN2024", ""),
        ("31FEB2024", "0000"),
        ("01JAN2024", "24:30"),
        ("01JAN2024", "25:00"),
        ("01XXX2024", "1200"),
        ("not-a-date", "12:00"),
    ],
)
def test_parse_hecras_datetime_invalid(date_str: str, time_str: str) -> None:
    assert parse_hecras_datetime(date_str, time_str) is None


def test_parse_simulation_date_line_and_plan_file(tmp_path: Path) -> None:
    win = parse_simulation_date_line("Simulation Date=01JAN2024,0000,05JAN2024,2400")
    assert win is not None
    assert win.start == datetime(2024, 1, 1, 0, 0, 0)
    assert win.end == datetime(2024, 1, 6, 0, 0, 0)
    assert win.total_seconds == 5 * 86400.0

    # Spaces and colons
    win2 = parse_simulation_date_line("Simulation Date= 15SEP2024 , 00:00 , 18SEP2024 , 12:00 ")
    assert win2 is not None
    assert win2.total_seconds == 3.5 * 86400.0

    # Steady / empty / reversed return None
    assert parse_simulation_date_line("Simulation Date=,,,") is None
    assert parse_simulation_date_line("Simulation Date=05JAN2024,1200,05JAN2024,1200") is None
    assert parse_simulation_date_line("Simulation Date=06JAN2024,0000,05JAN2024,0000") is None

    plan_file = tmp_path / "Model.p01"
    plan_file.write_text(
        "Plan Title=100yr Unsteady\n"
        "Short Identifier=100yr\n"
        "Simulation Date=15SEP2024,0000,16SEP2024,0000\n"
        "Computation Interval=1MIN\n",
        encoding="utf-8",
    )
    parsed = parse_plan_simulation_window(plan_file)
    assert parsed == SimulationWindow(
        start=datetime(2024, 9, 15, 0, 0),
        end=datetime(2024, 9, 16, 0, 0),
    )
    assert parse_plan_simulation_window(tmp_path / "missing.p99") is None


def test_steady_plan_progress_remains_indeterminate() -> None:
    parser = ProgressParser(is_steady=True)

    assert parser.snapshot.stage == "Preparing"
    assert parser.snapshot.percent is None
    assert parser.snapshot.eta_seconds is None

    bco_lines = [
        "HEC-RAS 6.6 Steady Flow",
        "Starting Geometry Preprocessor",
        "Finished Geometry Preprocessor",
        "Starting Steady Flow Computations",
        "Computing Profile 1 of 4 (25%)",
        "Starting Post Processor",
        "Starting Floodplain Mapping",
        "Complete Process",
    ]
    seen_stages: list[str] = []
    for line in bco_lines:
        snap = parser.feed_line(line)
        if not seen_stages or seen_stages[-1] != snap.stage:
            seen_stages.append(snap.stage)
        # Steady plans never fabricate percentage or ETA.
        assert snap.percent is None
        assert snap.eta_seconds is None

    assert seen_stages == [
        "Preparing",
        "Geometry Preprocessor",
        "Steady Flow Simulation",
        "Post-Processor",
        "Floodplain Mapping",
    ]
    assert parser.snapshot.complete_process_seen is True
    assert parser.snapshot.error_detected is False


def test_unsteady_2d_progress_stages_wallclock_guard_and_eta_smoothing() -> None:
    clock = _FakeClock(start=1000.0)
    window = SimulationWindow(
        start=datetime(2024, 9, 15, 0, 0, 0),
        end=datetime(2024, 9, 16, 0, 0, 0),  # 24 hours total
    )
    parser = ProgressParser(
        is_steady=False,
        sim_window=window,
        clock=clock,
        ema_alpha=0.5,
    )

    # Wall-clock header timestamp outside the simulation window must NOT jump to 99%.
    snap = parser.feed_line("HEC-RAS 7.0.1 Run Date: 15DEC2026 14:30:00")
    assert snap.percent == 0.0
    assert snap.sim_time == ""

    # Geometry preprocessor sub-progress resets when Unsteady Flow starts.
    snap = parser.feed_line("Starting Geometry Preprocessor")
    assert snap.stage == "Geometry Preprocessor"
    snap = parser.feed_line("Computing 2D Hydraulic Property Tables ... 60%")
    assert snap.percent == pytest.approx(60.0)

    clock.advance(20.0)
    snap = parser.feed_line("Starting Unsteady Flow Computations")
    assert snap.stage == "Unsteady Flow Simulation"
    assert snap.percent == 0.0
    assert snap.eta_seconds is None

    # Below 5% (00:30 = 2.083%): ETA remains None.
    clock.advance(2.0)
    snap = parser.feed_line("  15SEP2024 00:30:00   2D Iterations: 2")
    assert snap.percent == pytest.approx((0.5 / 24.0) * 100.0)
    assert snap.sim_time == "15SEP2024 00:30:00"
    assert snap.eta_seconds is None

    # At 25% (06:00) after 10s elapsed in unsteady stage: raw_eta = (10 / 25) * 75 = 30.0s.
    clock.advance(8.0)  # total elapsed in unsteady stage = 10.0s
    snap = parser.feed_line("  15SEP2024 06:00:00   Max WSEL Error: 0.004")
    assert snap.percent == pytest.approx(25.0)
    assert snap.eta_seconds == pytest.approx(30.0)

    # At 50% (12:00) after 30s elapsed: raw_eta = (30 / 50) * 50 = 30.0s; then speed up:
    # At 50% after 20s elapsed: raw_eta = 20.0s, EMA(alpha=0.5) = 0.5*20 + 0.5*30 = 25.0s.
    clock.advance(10.0)  # total elapsed = 20.0s
    snap = parser.feed_line("  15SEP2024 12:00:00   Iterations: 3")
    assert snap.percent == pytest.approx(50.0)
    assert snap.eta_seconds == pytest.approx(25.0)

    # Volume accounting % lines must NOT overwrite simulation percent.
    snap = parser.feed_line("Overall Volume Accounting Error in Percentage = 0.03%")
    assert snap.percent == pytest.approx(50.0)

    # End-of-window timestamp (15SEP2024 24:00:00 -> 100% raw) clamps to 99.0%.
    clock.advance(10.0)
    snap = parser.feed_line("  15SEP2024 24:00:00   Done")
    assert snap.percent == pytest.approx(99.0)

    snap = parser.feed_line("Starting Post Processor")
    assert snap.stage == "Post-Processor"

    snap = parser.feed_line("Complete Process")
    assert snap.complete_process_seen is True
    assert snap.percent == pytest.approx(99.0)
    assert snap.eta_seconds == pytest.approx(0.0)


def test_mixed_1d2d_divergence_and_error_detection() -> None:
    parser = ProgressParser(is_steady=False)

    lines = [
        "Starting Geometry Preprocessor",
        "Starting Unsteady Flow Computations",
        "15SEP2024 02:00:00  1D/2D Coupling Iterations: 4",
        "WARNING: Maximum iterations exceeded at River Reach 100",
        "ERROR: Unsteady flow simulation failed - solution went unstable (Divergence)",
        "forrtl: severe (157): Program Exception - access violation",
    ]
    snap = parser.feed_lines(lines)

    assert snap.stage == "Unsteady Flow Simulation"
    assert snap.sim_time == "15SEP2024 02:00:00"
    assert snap.error_detected is True
    assert "Unsteady flow simulation failed" in snap.error_message
    assert snap.complete_process_seen is False

    assert is_notable_bco_line("Starting Unsteady Flow Computations")
    assert is_notable_bco_line("WARNING: Maximum iterations exceeded")
    assert is_notable_bco_line("ERROR: Divergence detected")
    assert not is_notable_bco_line("  15SEP2024 02:00:00  Iterations: 2")

    assert classify_bco_log_level("Starting Unsteady Flow Computations") == "INFO"
    assert classify_bco_log_level("WARNING: Maximum iterations exceeded") == "WARNING"
    assert classify_bco_log_level("ERROR: Divergence detected") == "ERROR"


def test_bco_incremental_tailing_partial_lines_and_truncation(tmp_path: Path) -> None:
    plan_file = tmp_path / "Cedar.p01"
    plan_file.write_text(
        "Simulation Date=01JAN2024,0000,02JAN2024,0000\n",
        encoding="utf-8",
    )
    bco_file = tmp_path / "Cedar.bco01"

    parser = ProgressParser(is_steady=False, plan_file=plan_file)

    # Missing file returns empty without error.
    lines, snap = parser.poll_bco_file(bco_file)
    assert lines == []
    assert snap.stage == "Preparing"

    # Write first chunk including a partial trailing line without newline.
    bco_file.write_text(
        "Starting Unsteady Flow Computations\r\n01JAN2024 06:00",
        encoding="utf-8",
    )
    lines, snap = parser.poll_bco_file(bco_file)
    assert lines == ["Starting Unsteady Flow Computations"]
    assert snap.stage == "Unsteady Flow Simulation"
    assert snap.percent == 0.0

    # Append completion of the partial line plus another complete line.
    with bco_file.open("a", encoding="utf-8") as handle:
        handle.write(":00\r\n01JAN2024 12:00:00")

    lines, snap = parser.poll_bco_file(bco_file)
    assert lines == ["01JAN2024 06:00:00"]
    assert snap.percent == pytest.approx(25.0)

    # Flushing on process exit delivers the trailing line without newline.
    lines, snap = parser.poll_bco_file(bco_file, flush=True)
    assert lines == ["01JAN2024 12:00:00"]
    assert snap.percent == pytest.approx(50.0)

    # Truncation / file recreation resets offset cleanly.
    bco_file.write_text("Complete Process\n", encoding="utf-8")
    lines, snap = parser.poll_bco_file(bco_file)
    assert lines == ["Complete Process"]
    assert snap.complete_process_seen is True
