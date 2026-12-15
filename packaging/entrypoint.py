"""PyInstaller frozen application entrypoint for RAS Parallel Runner."""

from __future__ import annotations

import multiprocessing
import sys


def _run() -> int:
    from ras_parallel_runner.logging_config import ensure_standard_streams

    ensure_standard_streams()

    from ras_parallel_runner.app import main

    return main()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(_run())
