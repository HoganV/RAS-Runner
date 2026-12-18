"""Unit tests for HEC-RAS live progress parsing and `.bco##` tailing."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from ras_parallel_runner.engine.progress_parser import (
    DEFAULT_BCO_POLL_MAX_BYTES,
    ProgressParser,
    SimulationWindow,
    classify_bco_log_level,
    is_notable_bco_line,
    is_relevant_bco_line,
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
    assert snap.percent is None and snap.eta_seconds is None

    snap = parser.feed_line("Complete Process")
    assert snap.complete_process_seen is True
    assert snap.percent is None and snap.eta_seconds is None


@pytest.mark.parametrize("steady", [False, True])
def test_post_processor_reports_only_fresh_task_progress(steady):
    clock = _FakeClock()
    parser = ProgressParser(is_steady=steady, clock=clock)
    assert parser.feed_line("Run PostProcess=-1").stage == "Preparing"
    parser.feed_line("Unsteady Flow Simulation 99.0%")
    progress = parser.feed_line("Post-Processor 40.0%")
    assert progress.stage == "Post-Processor"
    assert progress.percent == 40.0 and progress.eta_seconds is None
    # Live 7.0 restarts the bar between tasks.
    assert parser.feed_line("Post-Processor 7.8%").percent == 7.8
    for noise in (
        "Volume accounting error: 0.01%",
        "Unsteady Flow Simulation 01JAN2024 23:59:00 99.9%",
        "Geometry Preprocessor 81.0%",
        "Post-Processor cpu 95%",
    ):
        assert parser.feed_line(noise).percent == 7.8
    clock.advance(180)
    assert parser.feed_line("Post-Processor 7.8%").percent is None
    assert parser.feed_line("Post-processing: 56% complete").percent == 56
    assert parser.feed_line("Post-Processor 100.0%").percent is None
    assert parser.feed_line("Post-Processor 0.0%").percent is None
    assert parser.feed_line("Post-Processor 24%").percent == 24
    assert parser.feed_line("Starting Floodplain Mapping").percent is None
    assert parser.feed_line("Post-Processor 70%").percent is None
    mapping = parser.feed_line("Floodplain Mapping 25.0%")
    assert mapping.percent == 25.0 and mapping.eta_seconds is None
    assert parser.feed_line("01JAN2024 23:59:00 99.9%").percent == 25.0
    assert parser.feed_line("Floodplain Mapping 9.0%").percent == 9.0
    assert parser.feed_line("Complete Process").percent is None
    assert not is_notable_bco_line("Post-Processor 40.0%")


def test_unsteady_bco_burst_does_not_seed_eta(tmp_path: Path) -> None:
    clock = _FakeClock()
    window = SimulationWindow(datetime(2024, 1, 1), datetime(2024, 1, 2))
    parser = ProgressParser(sim_window=window, clock=clock, ema_alpha=0.5)
    bco_file = tmp_path / "Model.bco01"

    parser.feed_line("Geometry Preprocessor 80%")
    clock.advance(20.0)
    parser.feed_line("Starting Unsteady Flow Computations")
    clock.advance(0.01)
    bco_file.write_text(
        "COMPUTED STAGES AND DISCHARGES AT T = 1.5 HOURS - 1/ 1/2024 AT TIME 01:30:00\n"
        "COMPUTED STAGES AND DISCHARGES AT T = 2.0 HOURS - 1/ 1/2024 AT TIME 02:00:00\n",
        encoding="utf-8",
    )
    _, snap = parser.poll_bco_file(bco_file, notable_only=True)
    assert snap.stage == "Unsteady Flow Simulation"
    assert snap.percent == pytest.approx(2 / 24 * 100)
    assert snap.sim_time == "01JAN2024 02:00:00"
    assert snap.eta_seconds is None

    clock.advance(1.0)
    with bco_file.open("a", encoding="utf-8") as handle:
        handle.write(
            "COMPUTED STAGES AND DISCHARGES AT T = 6.0 HOURS - 1/ 1/2024 AT TIME 06:00:00\n"
        )
    _, snap = parser.poll_bco_file(bco_file, notable_only=True)
    assert snap.percent == pytest.approx(25.0)
    assert snap.eta_seconds == pytest.approx(3.03)


def test_unsteady_explicit_percent_fallback_uses_elapsed_eta_guard() -> None:
    clock = _FakeClock()
    parser = ProgressParser(clock=clock)
    parser.feed_line("Starting Unsteady Flow Computations")

    clock.advance(0.5)
    snap = parser.feed_line("Unsteady Flow Simulation 25%")
    assert (snap.percent, snap.sim_time, snap.eta_seconds) == (25.0, "", None)

    clock.advance(0.5)
    snap = parser.feed_line("Unsteady Flow Simulation 50%")
    assert (snap.percent, snap.sim_time, snap.eta_seconds) == (50.0, "", 1.0)


@pytest.mark.parametrize("is_steady", [False, True])
def test_geometry_progress_returns_to_busy_without_fresh_substep_percent(is_steady: bool) -> None:
    clock = _FakeClock()
    window = SimulationWindow(datetime(2024, 1, 1), datetime(2024, 1, 2))
    parser = ProgressParser(sim_window=window, clock=clock, is_steady=is_steady)
    clock.advance(10)
    parser.feed_line("Running 60%")

    for line in (
        "Starting Geometry Preprocessor",
        "Geometry Preprocessor 0.0%",
        "Geometry Preprocessor 100.0%",
        "Geometry Preprocessor mesh slope 23.0%",
        "75.0%",
        "01JAN2024 06:00:00",
        "Starting Time: 01JAN2024 2400",
        "COMPUTED STAGES AND DISCHARGES AT T = -1.0 HOURS - 1/ 1/2024 AT TIME 06:00:00",
    ):
        snap = parser.feed_line(line)
        assert (snap.stage, snap.percent, snap.sim_time, snap.eta_seconds) == (
            "Geometry Preprocessor",
            None,
            "",
            None,
        )

    for percent in (93.0, 95.1, 51.0, 99.0):
        snap = parser.feed_line(f"Geometry Preprocessor {percent}%")
        assert (snap.percent, snap.sim_time, snap.eta_seconds) == (percent, "", None)

    clock.advance(2.0)
    assert parser.feed_line("Geometry Preprocessor 99.0%").percent == 99.0
    clock.advance(2.0)
    assert parser.snapshot.percent is None
    assert parser.feed_line("Geometry Preprocessor 99.0%").percent is None
    assert parser.feed_line("Geometry Preprocessor 99.1%").percent == 99.0
    assert parser.feed_line("Geometry Preprocessor").percent is None
    assert parser.feed_line("Geometry Preprocessor 60.0%").percent == 60.0
    assert parser.feed_line("Geometry Preprocessor 100.0%").percent is None
    assert parser.feed_line("Geometry Preprocessor 30.0%").percent == 30.0
    assert parser.feed_line("Finished Geometry Preprocessor").percent is None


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


def test_fast_skip_numeric_and_hydraulic_rows_preserves_all_signals() -> None:
    noise_lines = [
        "10  15370.43   945.21   0.0001   2345.67   -0.002",
        "   -123.45  0.0000  9999.99  1.23E-04",
        "*** Start of New Time Step ***",
        "Solving for Time Window",
        "Iter   River   Reach   RS   WSEL   Q",
        "10 White 15370.43 945.21 2D Interior Area 0.001",
    ]
    for line in noise_lines:
        assert not is_notable_bco_line(line)
        assert not is_relevant_bco_line(line)
        assert classify_bco_log_level(line) == "INFO"

    signal_lines = [
        "Starting Geometry Preprocessor",
        "Computing 2D Hydraulic Property Tables ... 40%",
        "Starting Unsteady Flow Computations",
        "01JAN2024 06:00:00",
        "!WARNING, USED COMPUTED CHANGES IN FLOW AND STAGE AT MINIMUM ERROR.",
        "ERROR: Solution diverged at cell 12",
        "forrtl: severe (157): Program Exception",
        "Starting Post Processor",
        "Starting Floodplain Mapping",
        "Complete Process",
    ]
    for line in signal_lines:
        assert is_relevant_bco_line(line), f"Expected signal line to stay relevant: {line!r}"

    assert classify_bco_log_level(
        "!WARNING, USED COMPUTED CHANGES IN FLOW AND STAGE AT MINIMUM ERROR."
    ) == "WARNING"
    assert classify_bco_log_level("ERROR: Solution diverged at cell 12") == "ERROR"
    assert classify_bco_log_level("forrtl: severe (157): Program Exception") == "ERROR"

    window = SimulationWindow(
        start=datetime(2024, 1, 1, 0, 0, 0),
        end=datetime(2024, 1, 2, 0, 0, 0),
    )
    parser = ProgressParser(is_steady=False, sim_window=window)
    bulk = (
        ["Starting Unsteady Flow Computations"]
        + [f"  {i:5d}  15370.43   945.21   0.0001   2345.67" for i in range(5000)]
        + ["  01JAN2024 12:00:00"]
        + [f"10 White {i}.00 945.21 2D Interior Area" for i in range(2000)]
        + ["!WARNING, USED COMPUTED CHANGES IN FLOW AND STAGE AT MINIMUM ERROR."]
        + ["  01JAN2024 24:00:00"]
    )
    snap = parser.feed_lines(bulk)
    assert snap.stage == "Unsteady Flow Simulation"
    assert snap.sim_time == "01JAN2024 24:00:00"
    assert snap.percent == pytest.approx(99.0)


def test_poll_bco_file_bounded_max_bytes_partial_tail_and_final_flush(tmp_path: Path) -> None:
    assert DEFAULT_BCO_POLL_MAX_BYTES > 0
    plan_file = tmp_path / "Large.p01"
    plan_file.write_text(
        "Simulation Date=01JAN2024,0000,02JAN2024,0000\n",
        encoding="utf-8",
    )
    bco_file = tmp_path / "Large.bco01"

    numeric_block = [f"  {i:4d}  100.25  200.50  0.0001  -0.002" for i in range(60)]
    expected_lines = [
        "Starting Geometry Preprocessor",
        "Computing 2D Hydraulic Property Tables ... 50%",
        "Starting Unsteady Flow Computations",
        *numeric_block[:30],
        "01JAN2024 06:00:00",
        "!WARNING, USED COMPUTED CHANGES IN FLOW AND STAGE AT MINIMUM ERROR — check cell",
        *numeric_block[30:],
        "01JAN2024 18:00:00",
        "Complete Process",
    ]
    # Omit trailing newline to verify final flush delivers the last partial line.
    raw_content = "\r\n".join(expected_lines)
    bco_file.write_bytes(raw_content.encode("utf-8"))

    # 1. Public contract (notable_only=False) with tiny max_bytes=256.
    parser_all = ProgressParser(is_steady=False, plan_file=plan_file)
    collected_all: list[str] = []
    ticks = 0
    while parser_all.has_unread_bco_bytes(bco_file):
        prev_off = parser_all.bco_offset
        chunk_lines, _ = parser_all.poll_bco_file(bco_file, max_bytes=256)
        assert 0 < (parser_all.bco_offset - prev_off) <= 256
        collected_all.extend(chunk_lines)
        ticks += 1

    assert ticks > 5
    expected_stripped = [ln.strip() for ln in expected_lines]
    # Last line had no newline, so it must still be held in the partial-line buffer.
    assert collected_all == expected_stripped[:-1]
    assert parser_all.snapshot.complete_process_seen is False

    tail_lines, snap_all = parser_all.poll_bco_file(bco_file, flush=True, max_bytes=256)
    collected_all.extend(tail_lines)
    assert collected_all == expected_stripped
    assert snap_all.sim_time == "01JAN2024 18:00:00"
    assert snap_all.percent == pytest.approx(99.0)
    assert snap_all.complete_process_seen is True

    # 2. notable_only=True yields identical snapshot while returning only notable lines.
    parser_notable = ProgressParser(is_steady=False, plan_file=plan_file)
    collected_notable: list[str] = []
    while parser_notable.has_unread_bco_bytes(bco_file):
        chunk_lines, _ = parser_notable.poll_bco_file(
            bco_file, max_bytes=256, notable_only=True
        )
        collected_notable.extend(chunk_lines)
    tail_notable, snap_notable = parser_notable.poll_bco_file(
        bco_file, flush=True, max_bytes=256, notable_only=True
    )
    collected_notable.extend(tail_notable)

    assert snap_notable.stage == snap_all.stage
    assert snap_notable.sim_time == snap_all.sim_time
    assert snap_notable.percent == snap_all.percent
    assert snap_notable.complete_process_seen is True
    assert collected_notable == [ln for ln in expected_lines if is_notable_bco_line(ln)]

    with pytest.raises(ValueError, match="max_bytes"):
        parser_all.poll_bco_file(bco_file, max_bytes=0)


def test_bco_header_metadata_timestamps_do_not_jump_to_99() -> None:
    window = SimulationWindow(
        start=datetime(1900, 1, 2, 0, 0),
        end=datetime(1900, 1, 3, 0, 0),
    )
    parser = ProgressParser(
        is_steady=False,
        sim_window=window,
        initial_stage="Running HEC-RAS",
    )

    snap = parser.feed_lines(
        [
            "HEC-RAS - River Analysis System",
            "Plan Name:     Unsteady Run with 2D 50ft Grid",
            "Starting Time:   01Jan1900 2400",
            "Ending Time:     02Jan1900 2400",
            "Start Time: 02JAN1900 00:00:00",
            "End Date: 03JAN1900 00:00:00",
            "Simulation Window: 02JAN1900 12:00:00",
            "Run Date: 02JAN1900 18:00:00",
        ]
    )

    assert snap.stage == "Running HEC-RAS"
    assert snap.sim_time == ""
    assert snap.percent == pytest.approx(0.0)
    assert snap.eta_seconds is None


def test_hecras7_computed_stages_rows_progress_warmup_and_flood_filtering(
    tmp_path: Path,
) -> None:
    clock = _FakeClock(start=10.0)
    plan_file = tmp_path / "Junction.p01"
    plan_file.write_text(
        "Simulation Date=03SEP1998,0000,05SEP1998,2400\n",
        encoding="utf-8",
    )
    bco_file = tmp_path / "Junction.bco01"

    warmup_line = (
        "COMPUTED STAGES AND DISCHARGES AT T =     -1.5833 HOURS -  9/ 2/1998 AT TIME   0:00:00"
    )
    t0_line = (
        "COMPUTED STAGES AND DISCHARGES AT T =      0.0000 HOURS -  9/ 2/1998 AT TIME  24:00:00"
    )
    mid_line = (
        "COMPUTED STAGES AND DISCHARGES AT T =     36.0000 HOURS -  9/ 4/1998 AT TIME  12:00:00"
    )
    end_line = (
        "COMPUTED STAGES AND DISCHARGES AT T =     71.9167 HOURS -  9/ 5/1998 AT TIME  23:55:00"
    )
    muncie_line = (
        "COMPUTED STAGES AND DISCHARGES AT T =     23.9972 HOURS -  1/ 2/1900 AT TIME  23:59:50"
    )

    # Frequent COMPUTED STAGES rows must not flood IPC or user log streams.
    for row in (warmup_line, t0_line, mid_line, end_line, muncie_line):
        assert is_relevant_bco_line(row) is False
        assert is_notable_bco_line(row) is False

    parser = ProgressParser(
        is_steady=False,
        plan_file=plan_file,
        clock=clock,
        initial_stage="Running HEC-RAS",
    )

    # Header + negative warmup hours keep progress at 0%.
    snap = parser.feed_lines(
        [
            "Starting Time:   02Sep1998 2400",
            "Ending Time:     05Sep1998 2400",
            "Starting Unsteady Flow Computations",
            warmup_line,
        ]
    )
    assert snap.stage == "Unsteady Flow Simulation"
    assert snap.sim_time == ""
    assert snap.percent == pytest.approx(0.0)
    assert snap.eta_seconds is None

    # T = 0 (24:00:00 on 9/2/1998 == 03SEP1998 00:00:00) establishes sim_time cleanly.
    snap = parser.feed_line(t0_line)
    assert snap.sim_time == "02SEP1998 24:00:00"
    assert snap.percent == pytest.approx(0.0)

    # 36h / 72h == 50% with positive ETA after clock advances.
    clock.advance(20.0)
    snap = parser.feed_line(mid_line)
    assert snap.sim_time == "04SEP1998 12:00:00"
    assert snap.percent == pytest.approx(50.0)
    assert snap.eta_seconds == pytest.approx(20.0)

    # 71.9167h / 72h == 99.88% -> clamped at 99% pre-verify.
    clock.advance(20.0)
    snap = parser.feed_line(end_line)
    assert snap.sim_time == "05SEP1998 23:55:00"
    assert snap.percent == pytest.approx(99.0)

    # Direct `.bco##` polling with notable_only=True extracts progress even though
    # is_relevant_bco_line / is_notable_bco_line filter COMPUTED STAGES rows.
    bco_file.write_text(
        "\n".join(
            [
                "Starting Time:   02Sep1998 2400",
                "Ending Time:     05Sep1998 2400",
                "Starting Unsteady Flow Computations",
                warmup_line,
                t0_line,
                mid_line,
                end_line,
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    poll_parser = ProgressParser(
        is_steady=False,
        plan_file=plan_file,
        clock=clock,
        initial_stage="Running HEC-RAS",
    )
    notable_lines, poll_snap = poll_parser.poll_bco_file(
        bco_file,
        max_bytes=4096,
        notable_only=True,
    )
    assert poll_snap.stage == "Unsteady Flow Simulation"
    assert poll_snap.sim_time == "05SEP1998 23:55:00"
    assert poll_snap.percent == pytest.approx(99.0)
    assert all("COMPUTED STAGES" not in ln for ln in notable_lines)

    # Also verify single-digit M/D/1900 format from Muncie `.bco03`.
    muncie_parser = ProgressParser(
        is_steady=False,
        sim_window=SimulationWindow(
            start=datetime(1900, 1, 2, 0, 0),
            end=datetime(1900, 1, 3, 0, 0),
        ),
        initial_stage="Running HEC-RAS",
    )
    muncie_snap = muncie_parser.feed_line(muncie_line)
    assert muncie_snap.stage == "Unsteady Flow Simulation"
    assert muncie_snap.sim_time == "02JAN1900 23:59:50"
    assert muncie_snap.percent == pytest.approx(99.0)

    # First valid computed step directly after Geometry Preprocessor (without header)
    # must transition to Unsteady Flow Simulation and reset geometry percentage,
    # while negative warmup or corrupt rows stay in Geometry Preprocessor.
    geom_fallback_parser = ProgressParser(
        is_steady=False,
        plan_file=plan_file,
        clock=clock,
        initial_stage="Running HEC-RAS",
    )
    geom_fallback_parser.feed_lines(
        [
            "Geometry Preprocessor 90%",
            warmup_line,
            "COMPUTED STAGES AND DISCHARGES AT T = 12.0000 HOURS - 99/99/1998 AT TIME 12:00:00",
        ]
    )
    assert geom_fallback_parser.snapshot.stage == "Geometry Preprocessor"
    assert geom_fallback_parser.snapshot.percent == pytest.approx(90.0)
    fallback_snap = geom_fallback_parser.feed_line(mid_line)
    assert fallback_snap.stage == "Unsteady Flow Simulation"
    assert fallback_snap.sim_time == "04SEP1998 12:00:00"
    assert fallback_snap.percent == pytest.approx(50.0)


def test_windows_2d_native_status_line_prefers_in_window_timestamp_else_explicit_percent() -> None:
    native_line = "Unsteady Flow Simulation 11FEB2099 02:57:00 90.4%"
    assert is_relevant_bco_line(native_line) is True

    # 1. Timestamp in window: timestamp-derived percent (2h57m / 6h = 49.17%) wins over 90.4%.
    in_window_parser = ProgressParser(
        is_steady=False,
        sim_window=SimulationWindow(
            start=datetime(2099, 2, 11, 0, 0),
            end=datetime(2099, 2, 11, 6, 0),
        ),
        initial_stage="Running HEC-RAS",
    )
    snap_in = in_window_parser.feed_line(native_line)
    assert snap_in.stage == "Unsteady Flow Simulation"
    assert snap_in.sim_time == "11FEB2099 02:57:00"
    assert snap_in.percent == pytest.approx((177.0 / 360.0) * 100.0, abs=0.05)

    # 2. Timestamp out of window and no prior in-window timestamp: fall back to explicit %.
    out_window_parser = ProgressParser(
        is_steady=False,
        sim_window=SimulationWindow(
            start=datetime(1900, 1, 2, 0, 0),
            end=datetime(1900, 1, 3, 0, 0),
        ),
        initial_stage="Running HEC-RAS",
    )
    # Invalid negative, >100%, and metric percentages remain rejected.
    out_window_parser.feed_lines(
        [
            "Unsteady Flow Simulation 11FEB2099 02:57:00 -5.0%",
            "Unsteady Flow Simulation 11FEB2099 02:57:00 125.0%",
            "Volume accounting error 90.4%",
        ]
    )
    assert out_window_parser.snapshot.percent == pytest.approx(0.0)

    snap_out = out_window_parser.feed_line(native_line)
    assert snap_out.stage == "Unsteady Flow Simulation"
    assert snap_out.sim_time == ""
    assert snap_out.percent == pytest.approx(90.4)

    # Explicit 100.0% remains capped at 99.0% pre-verify.
    snap_cap = out_window_parser.feed_line("Unsteady Flow Simulation 11FEB2099 03:16:00 100.0%")
    assert snap_cap.percent == pytest.approx(99.0)

    # 3. No simulation window: records both sim_time and explicit %.
    no_window_parser = ProgressParser(
        is_steady=False,
        sim_window=None,
        initial_stage="Running HEC-RAS",
    )
    snap_untimed = no_window_parser.feed_line("Unsteady Flow Simulation 60.0%")
    assert snap_untimed.stage == "Unsteady Flow Simulation"
    assert snap_untimed.sim_time == ""
    assert snap_untimed.percent == pytest.approx(60.0)

    snap_none = no_window_parser.feed_line(native_line)
    assert snap_none.stage == "Unsteady Flow Simulation"
    assert snap_none.sim_time == "11FEB2099 02:57:00"
    assert snap_none.percent == pytest.approx(90.4)

    # 4. Once an in-window timestamp establishes progress, an out-of-window explicit %
    # must not override it.
    mixed_parser = ProgressParser(
        is_steady=False,
        sim_window=SimulationWindow(
            start=datetime(1900, 1, 2, 0, 0),
            end=datetime(1900, 1, 3, 0, 0),
        ),
        initial_stage="Running HEC-RAS",
    )
    mixed_parser.feed_line("02JAN1900 12:00:00")
    assert mixed_parser.snapshot.percent == pytest.approx(50.0)
    snap_mixed = mixed_parser.feed_line(native_line)
    assert snap_mixed.sim_time == "02JAN1900 12:00:00"
    assert snap_mixed.percent == pytest.approx(50.0)


def test_untimed_native_percent_does_not_pin_interleaved_simulation_progress(
    tmp_path: Path,
) -> None:
    clock = _FakeClock()
    window = SimulationWindow(start=datetime(1900, 1, 2), end=datetime(1900, 1, 3))
    parser = ProgressParser(sim_window=window, clock=clock)
    bco_file = tmp_path / "Model.bco03"

    parser.feed_line("Geometry Preprocessor 80%")
    snap = parser.feed_line("Unsteady Flow Simulation 60.0%")
    assert snap.stage == "Unsteady Flow Simulation"
    assert snap.percent == 0.0
    assert snap.sim_time == ""
    clock.advance(2.0)
    assert parser.feed_line("Unsteady Flow Simulation 60.0%") == snap

    bco_file.write_text(
        "COMPUTED STAGES AND DISCHARGES AT T = 3.2222 HOURS - 1/ 2/1900 AT TIME 3:13:20\n",
        encoding="utf-8",
    )
    _, first_step = parser.poll_bco_file(bco_file, notable_only=True)
    assert first_step.sim_time == "02JAN1900 03:13:20"
    assert first_step.percent == pytest.approx(11_600 / 86_400 * 100)

    later_step = parser.feed_line("Unsteady Flow Simulation 02JAN1900 04:30:00 18.8%")
    assert later_step.sim_time == "02JAN1900 04:30:00"
    assert later_step.percent == pytest.approx(4.5 / 24 * 100)

    with bco_file.open("a", encoding="utf-8") as handle:
        handle.write(
            "COMPUTED STAGES AND DISCHARGES AT T = 4.0000 HOURS - 1/ 2/1900 AT TIME 4:00:00\n"
        )
    _, late_bco = parser.poll_bco_file(bco_file, notable_only=True)
    assert late_bco == later_step
    assert parser.feed_line("Unsteady Flow Simulation 02JAN1900 04:15:00 95.0%") == later_step


@pytest.mark.parametrize(
    "provisional_line",
    ["80% complete", "Unsteady Flow Simulation 01JAN2024 12:00:00 80.0%"],
)
def test_first_in_window_clock_replaces_provisional_percent_and_eta(
    provisional_line: str,
) -> None:
    clock = _FakeClock()
    window = SimulationWindow(start=datetime(2024, 1, 2), end=datetime(2024, 1, 3))
    parser = ProgressParser(
        sim_window=window, clock=clock, initial_stage="Unsteady Flow Simulation"
    )

    clock.advance(4.0)
    snap = parser.feed_line(provisional_line)
    assert snap.percent == pytest.approx(80.0)
    assert snap.eta_seconds == pytest.approx(1.0)
    assert snap.sim_time == ""

    clock.advance(1.0)
    snap = parser.feed_line("Unsteady Flow Simulation 02JAN2024 00:30:00 2.1%")
    assert snap.percent == pytest.approx(0.5 / 24 * 100)
    assert snap.sim_time == "02JAN2024 00:30:00"
    assert snap.eta_seconds is None
    assert parser.feed_line("90% complete") == snap

    clock.advance(5.0)
    snap = parser.feed_line("Unsteady Flow Simulation 02JAN2024 06:00:00 25.0%")
    assert snap.percent == pytest.approx(25.0)
    assert snap.eta_seconds == pytest.approx(30.0)


def test_running_hecras_stage_monotonicity_and_no_sim_time_backslide() -> None:
    window = SimulationWindow(
        start=datetime(2024, 1, 1, 0, 0),
        end=datetime(2024, 1, 2, 0, 0),
    )
    parser = ProgressParser(
        is_steady=False,
        sim_window=window,
        initial_stage="Running HEC-RAS",
    )

    # Generic initial stage "Running HEC-RAS" promotes to Unsteady Flow Simulation on timestamp.
    snap = parser.feed_line("01JAN2024 12:00:00")
    assert snap.stage == "Unsteady Flow Simulation"
    assert snap.sim_time == "01JAN2024 12:00:00"
    assert snap.percent == pytest.approx(50.0)

    # Out-of-order older timestamp must not backslide sim_time or percent.
    snap = parser.feed_line("01JAN2024 06:00:00")
    assert snap.sim_time == "01JAN2024 12:00:00"
    assert snap.percent == pytest.approx(50.0)

    # Out-of-order earlier stage line (Geometry Preprocessor) must not backslide stage or percent.
    snap = parser.feed_line("Geometry Preprocessor 80%")
    assert snap.stage == "Unsteady Flow Simulation"
    assert snap.percent == pytest.approx(50.0)

    # Advance to Post-Processor -> Verifying -> must never regress on late BCO or set_stage calls.
    snap = parser.feed_line("Starting Post-Processor")
    assert snap.stage == "Post-Processor"

    snap = parser.feed_line("Unsteady Flow Simulation 01JAN2024 18:00:00 75.0%")
    assert snap.stage == "Post-Processor"
    assert snap.sim_time == "01JAN2024 12:00:00"
    assert snap.percent is None

    snap = parser.set_stage("Verifying")
    assert snap.stage == "Verifying"

    for stale_stage in (
        "Preparing",
        "Starting HEC-RAS",
        "Running HEC-RAS",
        "Geometry Preprocessor",
        "Unsteady Flow Simulation",
        "Post-Processor",
        "Floodplain Mapping",
    ):
        assert parser.set_stage(stale_stage).stage == "Verifying"

    snap = parser.feed_lines(
        [
            "Starting Geometry Preprocessor",
            "Starting Unsteady Flow Computations",
            "Starting Post-Processor",
            "Starting Floodplain Mapping",
        ]
    )
    assert snap.stage == "Verifying"

    # Steady plans remain indeterminate even when fed HEC-RAS 7 / Windows 2D lines.
    steady_parser = ProgressParser(is_steady=True, initial_stage="Running HEC-RAS")
    steady_snap = steady_parser.feed_lines(
        [
            "Unsteady Flow Simulation 11FEB2099 02:57:00 90.4%",
            "COMPUTED STAGES AND DISCHARGES AT T = 23.9972 HOURS - 1/ 2/1900 AT TIME 23:59:50",
        ]
    )
    assert steady_snap.percent is None
    assert steady_snap.eta_seconds is None


def test_poll_bco_file_handles_windows_zero_byte_stat_size_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan_file = tmp_path / "Active.p01"
    plan_file.write_text(
        "Simulation Date=01JAN1900,2400,02JAN1900,2400\n",
        encoding="utf-8",
    )
    bco_file = tmp_path / "Active.bco01"
    empty_bco = tmp_path / "Empty.bco01"
    empty_bco.write_bytes(b"")

    lines_content = [
        "Starting Time:   01Jan1900 2400",
        "Ending Time:     02Jan1900 2400",
        "Starting Unsteady Flow Computations",
        *[f"  {i:4d}  100.25  200.50  0.0001  -0.002" for i in range(40)],
        "COMPUTED STAGES AND DISCHARGES AT T =     12.0000 HOURS -  1/ 2/1900 AT TIME  12:00:00",
        "COMPUTED STAGES AND DISCHARGES AT T =     23.9972 HOURS -  1/ 2/1900 AT TIME  23:59:50",
    ]
    bco_file.write_text("\n".join(lines_content) + "\n", encoding="utf-8")

    # Simulate Windows NTFS reporting st_size == 0 while the file is actively written.
    real_stat = Path.stat

    class _ZeroSizeStat:
        def __init__(self, wrapped: object) -> None:
            self._wrapped = wrapped
            self.st_size = 0

        def __getattr__(self, name: str) -> object:
            return getattr(self._wrapped, name)

    def _fake_stat(self: Path, *args: object, **kwargs: object) -> object:
        res = real_stat(self, *args, **kwargs)
        if self == bco_file:
            return _ZeroSizeStat(res)
        return res

    monkeypatch.setattr(Path, "stat", _fake_stat)
    assert bco_file.stat().st_size == 0

    parser = ProgressParser(
        is_steady=False,
        plan_file=plan_file,
        initial_stage="Running HEC-RAS",
    )
    assert parser.has_unread_bco_bytes(bco_file) is True

    ticks = 0
    while parser.has_unread_bco_bytes(bco_file):
        prev_offset = parser.bco_offset
        _, snap = parser.poll_bco_file(bco_file, max_bytes=256, notable_only=True)
        delta = parser.bco_offset - prev_offset
        assert 0 < delta <= 256
        ticks += 1

    assert ticks > 3
    assert parser.has_unread_bco_bytes(bco_file) is False
    assert snap.stage == "Unsteady Flow Simulation"
    assert snap.sim_time == "02JAN1900 23:59:50"
    assert snap.percent == pytest.approx(99.0)

    # Truly empty 0-byte file reports no unread bytes and polls cleanly.
    empty_parser = ProgressParser(is_steady=False, plan_file=plan_file)
    assert empty_parser.has_unread_bco_bytes(empty_bco) is False
    empty_lines, empty_snap = empty_parser.poll_bco_file(empty_bco, max_bytes=256)
    assert empty_lines == []
    assert empty_parser.bco_offset == 0
    assert empty_snap.percent == pytest.approx(0.0)
