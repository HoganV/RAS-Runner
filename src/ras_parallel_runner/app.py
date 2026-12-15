"""Application entry point and QApplication bootstrap."""

from __future__ import annotations

import argparse
import logging
import multiprocessing
import sys
from collections.abc import Sequence
from pathlib import Path
from types import TracebackType

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from ras_parallel_runner import __version__
from ras_parallel_runner.logging_config import configure_logging, ensure_standard_streams

logger = logging.getLogger(__name__)


def resolve_app_icon_path() -> Path | None:
    """Locate ``ras_parallel_runner.ico`` in frozen or source layouts."""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "assets" / "ras_parallel_runner.ico")
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "_internal" / "assets" / "ras_parallel_runner.ico")
        candidates.append(exe_dir / "assets" / "ras_parallel_runner.ico")
    else:
        repo_root = Path(__file__).resolve().parent.parent.parent
        candidates.append(repo_root / "packaging" / "assets" / "ras_parallel_runner.ico")

    for path in candidates:
        if path.is_file():
            return path
    return None


def _apply_window_icon(app: QApplication) -> None:
    if not app.windowIcon().isNull():
        return
    icon_path = resolve_app_icon_path()
    if icon_path is None:
        return
    icon = QIcon(str(icon_path))
    if not icon.isNull():
        app.setWindowIcon(icon)


def create_application(argv: Sequence[str] | None = None) -> QApplication:
    """Create or reuse the Qt QApplication instance."""
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        _apply_window_icon(existing)
        return existing
    app = QApplication(list(argv) if argv is not None else sys.argv)
    app.setApplicationName("RAS Parallel Runner")
    app.setApplicationVersion(__version__)
    app.setOrganizationName("RASParallelRunner")
    _apply_window_icon(app)
    return app


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ras-parallel-runner",
        description="Standalone Windows desktop GUI for parallel HEC-RAS plan execution.",
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print the RAS Parallel Runner version and exit.",
    )
    parser.add_argument(
        "--self-test",
        metavar="REPORT_JSON",
        type=str,
        default=None,
        help=(
            "Run unattended offscreen dependency, GUI, and worker-spawn smoke checks, "
            "write a JSON report, and exit without launching the interactive event loop."
        ),
    )
    parser.add_argument(
        "--log-file",
        metavar="PATH",
        type=str,
        default=None,
        help="Optional log file path.",
    )
    return parser


def _install_exception_hook() -> None:
    previous_hook = sys.excepthook

    def _log_unhandled(
        exc_type: type[BaseException],
        exc_value: BaseException,
        exc_tb: TracebackType | None,
    ) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            previous_hook(exc_type, exc_value, exc_tb)
            return
        logger.critical("Unhandled application exception", exc_info=(exc_type, exc_value, exc_tb))
        previous_hook(exc_type, exc_value, exc_tb)

    sys.excepthook = _log_unhandled


def main(argv: Sequence[str] | None = None) -> int:
    """Launch the RAS Parallel Runner desktop application."""
    multiprocessing.freeze_support()
    ensure_standard_streams()

    raw_args = list(argv) if argv is not None else sys.argv[1:]
    parser = _build_arg_parser()
    args, qt_remaining = parser.parse_known_args(raw_args)

    if args.version:
        print(f"RAS Parallel Runner {__version__}")
        return 0

    log_file = Path(args.log_file) if args.log_file else None
    configure_logging(log_file=log_file)

    if args.self_test:
        from ras_parallel_runner.self_test import run_self_test

        logger.info("Running RAS Parallel Runner v%s self-test", __version__)
        return run_self_test(
            Path(args.self_test),
            argv=[sys.argv[0], *qt_remaining],
        )

    _install_exception_hook()
    logger.info("Starting RAS Parallel Runner v%s", __version__)

    from ras_parallel_runner.ui.main_window import MainWindow

    app = create_application([sys.argv[0], *qt_remaining])
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
