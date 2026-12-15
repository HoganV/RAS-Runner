"""Allow running via `python -m ras_parallel_runner`."""

from ras_parallel_runner.app import main

if __name__ == "__main__":
    raise SystemExit(main())
