"""Build one isolated, directly launchable Windows executable per test session."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture(scope="session")
def simulator_exe(tmp_path_factory: pytest.TempPathFactory) -> Path:
    build = tmp_path_factory.mktemp("solver build")
    # RAS Commander launches a PE directly (no shell). Keep the version folder
    # but use a distinct name: this isn't an installed Ras.exe. One-folder
    # avoids the extra bootloader process used by one-file executables.
    subprocess.run(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "--onedir",
            "--log-level=WARN",
            "--name=RprSim",
            str(Path(__file__).with_name("fake_ras.py").resolve()),
        ],
        cwd=build,
        timeout=120,
        check=True,
    )
    install = (build / "dist" / "RprSim").rename(build / "6.6")
    return (install / "RprSim.exe").resolve(strict=True)
