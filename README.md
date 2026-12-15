# RAS Parallel Runner

Standalone Windows desktop GUI (PySide6 + `ras-commander`) for running multiple independent HEC-RAS plans concurrently in isolated NTFS-junction workspaces with live progress tracking and post-run HDF QA verification.

See [`ras-runner-plan.md`](ras-runner-plan.md) for the full technical architecture and phased roadmap.

## Development Setup

```powershell
# Create and sync local virtual environment (using uv or pip)
uv sync --extra dev

# Run unit tests (no HEC-RAS installation required)
.venv\Scripts\pytest -m "not integration"

# Launch the desktop GUI
.venv\Scripts\ras-parallel-runner
```

## Project Layout

- `src/ras_parallel_runner/models/` — Core configuration, plan state, QA metrics, and event dataclasses
- `src/ras_parallel_runner/engine/` — Hardware telemetry, HEC-RAS discovery/TCU, project loader, NTFS-junction workspace manager, runner, scheduler, HDF QA, and manifest export
- `src/ras_parallel_runner/ui/` — PySide6 desktop GUI components
- `tests/unit/` — Fast automated unit tests (run in CI on `windows-latest`)
- `tests/integration/` — Opt-in integration tests against a local HEC-RAS install (`pytest -m integration`)
