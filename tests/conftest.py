"""Shared pytest configuration and fixtures."""

from __future__ import annotations

import os

import pytest

# Default to offscreen Qt rendering during test runs so tests run cleanly in CI
# and headless terminals without popping up windows.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="session")
def qapp():
    """Return a single session-scoped QApplication for GUI unit tests."""
    from ras_parallel_runner.app import create_application

    return create_application([])
