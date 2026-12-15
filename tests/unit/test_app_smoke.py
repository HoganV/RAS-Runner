"""Smoke tests verifying core dependencies and PySide6 MainWindow startup."""

from __future__ import annotations

import h5py
import psutil
import pytest
import ras_commander

from ras_parallel_runner import __version__
from ras_parallel_runner.ui.main_window import MainWindow


def test_core_runtime_dependencies_importable() -> None:
    assert __version__
    assert hasattr(ras_commander, "RasCmdr")
    assert hasattr(ras_commander, "RasPrj")
    assert hasattr(ras_commander, "HdfResultsPlan")
    assert psutil.cpu_count(logical=True) >= 1
    assert h5py.__version__


@pytest.mark.gui
def test_main_window_initializes_cleanly(qapp) -> None:
    window = MainWindow()
    try:
        assert "RAS Parallel Runner" in window.windowTitle()
        assert window.centralWidget() is not None
        assert window.statusBar().currentMessage() == "Ready"
    finally:
        window.close()
