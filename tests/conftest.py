"""Shared pytest configuration and fixtures."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest

from .source_integrity import assert_source_unchanged, snapshot_tree

# Default to offscreen Qt rendering during test runs so tests run cleanly in CI
# and headless terminals without popping up windows.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems() -> None:
    if "hypothesis" not in sys.modules:
        return

    # Hypothesis scans sys.modules for local source files. In ras-commander
    # 0.127 these deprecated aliases are proxies without a file. Asking their
    # __getattr__ for __file__ imports optional downloaders (requests, tqdm).
    # Register them now even if a focused run imports RAS Commander later.
    import ras_commander

    for name in ("BcoMonitor", "validation_base", "M3Model", "ebfe_models"):
        alias = sys.modules.get(f"{ras_commander.__name__}.{name}")
        if alias is not None and not isinstance(alias, ModuleType):
            vars(alias).setdefault("__file__", None)


@pytest.fixture(scope="session")
def qapp():
    """Return a single session-scoped QApplication for GUI unit tests."""
    from ras_parallel_runner.app import create_application

    return create_application([])


@pytest.fixture
def watch_source(request: pytest.FixtureRequest) -> Callable[[Path], None]:
    """Check each registered source directory at teardown, even if the test fails."""

    def watch(root: Path) -> None:
        before = snapshot_tree(root)
        request.addfinalizer(lambda: assert_source_unchanged(root, before))

    return watch
