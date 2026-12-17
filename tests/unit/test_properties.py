"""Generated invariants for solver scheduling and live progress, without HEC-RAS."""

from datetime import date, datetime, time, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from ras_parallel_runner.engine import hardware
from ras_parallel_runner.engine.progress_parser import (
    ProgressParser,
    SimulationWindow,
    parse_simulation_date_line,
)
from ras_parallel_runner.engine.scheduler import BatchScheduler
from ras_parallel_runner.models import BatchConfig, PlanDescriptor, PlanFinishedEvent, PlanState


@given(
    topology=st.dictionaries(
        st.integers(0, 127),  # logical CPU ID
        st.tuples(st.integers(0, 15), st.integers(0, 2)),  # physical core, speed class
        min_size=1,
        max_size=32,
    ),
    workers=st.integers(1, 4),
    cores=st.integers(1, 4),
)
def test_pinned_workers_cannot_share_a_physical_core(topology, workers, cores):
    capacity = len({physical for physical, _ in topology.values()})
    with patch.object(hardware, "_available_physical_cpus", return_value=topology):
        if workers * cores > capacity:
            with pytest.raises(ValueError, match="physical cores"):
                hardware.disjoint_affinity_masks(workers, cores)
            return

        masks = hardware.disjoint_affinity_masks(workers, cores)
        assert len(masks) == workers
        assert all(len(mask) == cores for mask in masks)
        assigned = {topology[cpu][0] for mask in masks for cpu in mask}
        assert len(assigned) == workers * cores
        hardware.validate_disjoint_affinity_masks(masks, cores)


@given(st.lists(st.integers(1, 9), min_size=1, max_size=40))
def test_cancel_before_launch_finalizes_each_selected_plan_once(selection):
    selected = [f"{n:02d}" for n in selection]
    config = BatchConfig(Path("Model.prj"), Path("Ras.exe"), "6.6", selected, 2, 2)
    plans = [PlanDescriptor(f"{n:02d}") for n in range(1, 10)]
    events = []
    batch = BatchScheduler(config, plans, events.append)
    batch.cancel_all()
    result = batch.run()

    finished = [event for event in events if isinstance(event, PlanFinishedEvent)]
    assert [event.plan_number for event in finished] == list(dict.fromkeys(selected))
    assert all(event.state is PlanState.CANCELLED for event in finished)
    assert result.summary["cancelled"] == result.summary["total"] == len(set(selected))


def _ras_date(day: date) -> str:
    # HEC-RAS uses English abbreviations regardless of the test host's locale.
    months = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
    return f"{day.day:02d}{months[day.month - 1]}{day.year}"


@given(
    day=st.dates(date(1800, 1, 1), date(2200, 12, 31)),
    offset=st.integers(-7, 365),
    midnight=st.sampled_from(["2400", "24:00", "24:00:00"]),
)
@example(day=date(2024, 2, 29), offset=0, midnight="2400")
def test_simulation_window_ends_at_following_midnight(day, offset, midnight):
    end_day = day + timedelta(days=offset)
    window = parse_simulation_date_line(
        f"Simulation Date={_ras_date(day)},0000,{_ras_date(end_day)},{midnight}"
    )
    if end_day < day:
        assert window is None
    else:
        assert window is not None
        assert window.start == datetime.combine(day, time.min)
        assert window.end == datetime.combine(end_day + timedelta(days=1), time.min)


@given(st.lists(st.integers(0, 86400), min_size=1, max_size=30))
def test_out_of_order_solver_times_never_reverse_or_finish_live_progress(seconds):
    start = datetime(2024, 1, 1)
    parser = ProgressParser(sim_window=SimulationWindow(start, start + timedelta(days=1)))
    latest = 0
    for elapsed in [*seconds, 86400]:
        timestamp = start + timedelta(seconds=elapsed)
        snapshot = parser.feed_line(f"{_ras_date(timestamp)} {timestamp:%H:%M:%S}")
        latest = max(latest, elapsed)
        assert snapshot.percent == pytest.approx(min(99.0, 100 * latest / 86400))
