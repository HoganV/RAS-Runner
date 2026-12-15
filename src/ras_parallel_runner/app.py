"""Application entry point and QApplication bootstrap."""

from __future__ import annotations

import logging
import sys
from collections.abc import Sequence

from PySide6.QtWidgets import QApplication

from ras_parallel_runner import __version__
from ras_parallel_runner.logging_config import configure_logging
from ras_parallel_runner.ui.main_window import MainWindow

logger = logging.getLogger(__name__)


def create_application(argv: Sequence[str] | None = None) -> QApplication:
    """Create or reuse the Qt QApplication instance."""
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    app = QApplication(list(argv) if argv is not None else sys.argv)
    app.setApplicationName("RAS Parallel Runner")
    app.setApplicationVersion(__version__)
    app.setOrganizationName("RASParallelRunner")
    return app


def main(argv: Sequence[str] | None = None) -> int:
    """Launch the RAS Parallel Runner desktop application."""
    configure_logging()
    logger.info("Starting RAS Parallel Runner v%s", __version__)
    app = create_application(argv)
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
