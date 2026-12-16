"""Geometry preprocessing progress as exposed by the Qt plan table."""

from __future__ import annotations

import pytest
from PySide6.QtCore import Qt

from ras_parallel_runner.models import (
    PlanDescriptor,
    PlanFinishedEvent,
    PlanProgressEvent,
    PlanQaMetrics,
    PlanState,
    PlanStateEvent,
)
from ras_parallel_runner.ui.plan_table_model import PROGRESS_DATA_ROLE, PlanTableModel

pytestmark = pytest.mark.gui


@pytest.fixture
def model(qapp) -> PlanTableModel:
    table = PlanTableModel()
    table.set_plans(
        [
            PlanDescriptor(plan_number="01", geometry_number="03"),
            PlanDescriptor(plan_number="02", geometry_number="03"),
        ]
    )
    table.prepare_for_run(["01", "02"])
    return table


def test_shared_geometry_shows_the_representative_phase_and_dependent_wait(
    model: PlanTableModel,
) -> None:
    representative = model.index(0, PlanTableModel.COL_PROGRESS)
    dependent = model.index(1, PlanTableModel.COL_PROGRESS)

    # An unassigned preprocessing event clears any worker and solver telemetry.
    model.apply_state_event(PlanStateEvent("02", PlanState.RUNNING, worker_id=2))
    model.apply_progress_event(PlanProgressEvent("02", 2, "Unsteady", 40.0, "01JAN2025 1200", 90.0))
    model.apply_state_event(
        PlanStateEvent("02", PlanState.PREPROCESSING, message="Waiting for g03")
    )
    model.apply_state_event(PlanStateEvent("01", PlanState.PREPROCESSING, 1, "Staging g03"))

    assert representative.data() == "Staging g03"
    assert model.index(0, PlanTableModel.COL_STATUS).data() == "GeomPre (W1)"
    assert representative.data(PROGRESS_DATA_ROLE)["percent"] is None
    assert dependent.data() == "Waiting for g03"
    assert model.index(1, PlanTableModel.COL_STATUS).data() == "GeomPre"
    assert dependent.data(PROGRESS_DATA_ROLE) == {
        "state": PlanState.PREPROCESSING,
        "worker_id": None,
        "percent": None,
        "stage": "Waiting for g03",
        "eta_seconds": None,
        "sim_time": "",
        "is_steady": False,
    }

    model.apply_progress_event(PlanProgressEvent("02", 1, "Geometry Preprocessor", 75.0))
    model.apply_progress_event(
        PlanProgressEvent("01", 1, "Geometry Preprocessor", 75.0, "01JAN2025 1300", 30.0)
    )

    assert dependent.data() == "Waiting for g03"
    assert representative.data() == "Geometry Preprocessor · 75%"
    assert representative.data(PROGRESS_DATA_ROLE)["state"] == PlanState.PREPROCESSING
    assert representative.data(PROGRESS_DATA_ROLE)["worker_id"] == 1
    assert representative.data(PROGRESS_DATA_ROLE)["percent"] == 75.0
    assert representative.data(PROGRESS_DATA_ROLE)["eta_seconds"] is None
    assert "Simulation time" not in representative.data(Qt.ItemDataRole.ToolTipRole)

    model.apply_progress_event(PlanProgressEvent("01", 1, "Verifying geometry products"))
    assert representative.data() == "Verifying geometry products"
    assert representative.data(PROGRESS_DATA_ROLE)["percent"] is None
    assert dependent.data() == "Waiting for g03"


def test_geometry_queue_reset_ignores_late_progress_then_accepts_solver_progress(
    model: PlanTableModel,
) -> None:
    progress = model.index(0, PlanTableModel.COL_PROGRESS)
    model.apply_state_event(PlanStateEvent("01", PlanState.PREPROCESSING, 1, "Staging g03"))
    phase = PlanProgressEvent("01", 1, "Geometry Preprocessor", 75.0, "01JAN2025 1200", 90.0)
    model.apply_progress_event(phase)
    model.apply_state_event(PlanStateEvent("01", PlanState.QUEUED))
    model.apply_progress_event(phase)

    assert progress.data() == "Queued"
    assert progress.data(PROGRESS_DATA_ROLE)["stage"] == "Queued"
    assert progress.data(PROGRESS_DATA_ROLE)["worker_id"] is None
    assert progress.data(PROGRESS_DATA_ROLE)["percent"] is None
    assert progress.data(PROGRESS_DATA_ROLE)["eta_seconds"] is None
    assert progress.data(PROGRESS_DATA_ROLE)["sim_time"] == ""
    assert "Staging g03" not in progress.data(Qt.ItemDataRole.ToolTipRole)

    model.apply_state_event(PlanStateEvent("01", PlanState.STAGING, worker_id=2))
    model.apply_state_event(PlanStateEvent("01", PlanState.RUNNING, worker_id=2))
    model.apply_progress_event(PlanProgressEvent("01", 2, "Unsteady", 40.0, "01JAN2025 1300", 90.0))

    assert model.index(0, PlanTableModel.COL_STATUS).data() == "Running (W2)"
    assert progress.data() == "Unsteady · 40% · ETA 01:30"
    assert progress.data(PROGRESS_DATA_ROLE)["sim_time"] == "01JAN2025 1300"


@pytest.mark.parametrize("cancel_via", ["state", "finished", "fallback"])
@pytest.mark.parametrize("start_state", [PlanState.PREPROCESSING, PlanState.RUNNING])
def test_geometry_cancel_clears_progress_and_ignores_late_events(
    model: PlanTableModel, cancel_via: str, start_state: PlanState
) -> None:
    progress = model.index(0, PlanTableModel.COL_PROGRESS)
    start = PlanStateEvent("01", start_state, worker_id=1)
    phase = PlanProgressEvent("01", 1, "Geometry Preprocessor", 75.0, "01JAN2025 1200", 90.0)
    model.apply_state_event(start)
    model.apply_progress_event(phase)

    if cancel_via == "state":
        model.apply_state_event(PlanStateEvent("01", PlanState.CANCELLED, worker_id=1))
    elif cancel_via == "finished":
        model.apply_finished_event(PlanFinishedEvent("01", PlanState.CANCELLED, PlanQaMetrics()))
    else:
        assert model.mark_unfinished_plans(["01"], PlanState.CANCELLED) == ["01"]

    model.apply_state_event(PlanStateEvent("01", PlanState.CANCELLED, worker_id=1))
    model.apply_state_event(PlanStateEvent("01", PlanState.QUEUED))
    model.apply_state_event(start)
    model.apply_progress_event(phase)
    model.apply_finished_event(PlanFinishedEvent("01", PlanState.COMPLETED, PlanQaMetrics()))

    assert progress.data() == "Cancelled"
    assert progress.data(PROGRESS_DATA_ROLE)["state"] == PlanState.CANCELLED
    assert progress.data(PROGRESS_DATA_ROLE)["worker_id"] is None
    assert progress.data(PROGRESS_DATA_ROLE)["percent"] is None
    assert progress.data(PROGRESS_DATA_ROLE)["eta_seconds"] is None
    assert progress.data(PROGRESS_DATA_ROLE)["sim_time"] == ""


def test_hydraulic_cancel_retains_progress_reached(model: PlanTableModel) -> None:
    progress = model.index(0, PlanTableModel.COL_PROGRESS)
    model.apply_state_event(PlanStateEvent("01", PlanState.RUNNING, worker_id=2))
    model.apply_progress_event(PlanProgressEvent("01", 2, "Unsteady", 62.4, "01JAN2025 1300", 90.0))
    model.apply_state_event(PlanStateEvent("01", PlanState.CANCELLED, worker_id=2))
    model.apply_finished_event(PlanFinishedEvent("01", PlanState.CANCELLED, PlanQaMetrics()))

    assert model.index(0, PlanTableModel.COL_STATUS).data() == "Cancelled"
    assert progress.data() == "62%"
    assert progress.data(PROGRESS_DATA_ROLE)["percent"] == 62.4
    assert progress.data(PROGRESS_DATA_ROLE)["sim_time"] == "01JAN2025 1300"
    assert progress.data(PROGRESS_DATA_ROLE)["worker_id"] == 2
    assert progress.data(PROGRESS_DATA_ROLE)["eta_seconds"] is None
