"""Application entry point and QApplication bootstrap."""

from __future__ import annotations

import argparse
import logging
import multiprocessing
import sys
from collections.abc import Sequence
from pathlib import Path
from types import TracebackType

from PySide6.QtCore import QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from ras_parallel_runner import __version__
from ras_parallel_runner.logging_config import configure_logging, ensure_standard_streams
from ras_parallel_runner.runtime_cache import install_cleanup_script, prune_runtime_cache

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
    parser.add_argument(
        "--project",
        metavar="PATH",
        type=str,
        default=None,
        help="Optional HEC-RAS .prj file to load in the GUI on startup (does not auto-run).",
    )
    return parser


_QT_FLAG_OPTIONS = frozenset(
    {
        "-cmap",
        "-dograb",
        "-nograb",
        "-reverse",
        "-sync",
        "-testability",
        "-widgetcount",
    }
)


def _extract_sole_positional_prj(
    remaining: Sequence[str],
) -> tuple[Path | None, list[str]]:
    """Extract a sole positional ``*.prj`` argument while preserving Qt options."""
    positional_indices: list[int] = []
    after_double_dash = False
    i = 0
    while i < len(remaining):
        token = remaining[i]
        if after_double_dash:
            positional_indices.append(i)
            i += 1
            continue
        if token == "--":
            after_double_dash = True
            i += 1
            continue
        if token.startswith("-") and token != "-":
            opt = token.lower()
            if "=" in opt or opt in _QT_FLAG_OPTIONS:
                i += 1
                continue
            if i + 1 < len(remaining) and not remaining[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
            continue
        positional_indices.append(i)
        i += 1

    if len(positional_indices) != 1:
        return None, list(remaining)

    prj_idx = positional_indices[0]
    candidate = remaining[prj_idx]
    if not candidate.strip() or Path(candidate).suffix.lower() != ".prj":
        return None, list(remaining)

    qt_args = [tok for idx, tok in enumerate(remaining) if idx != prj_idx]
    if qt_args and qt_args[-1] == "--":
        qt_args.pop()
    return Path(candidate).expanduser().resolve(), qt_args


def _resolve_launch_project(
    project_arg: str | None,
    remaining: Sequence[str],
) -> tuple[Path | None, list[str]]:
    """Resolve an optional launch project from ``--project`` or a sole positional ``*.prj``."""
    if project_arg is not None:
        if not project_arg.strip():
            return None, list(remaining)
        return Path(project_arg).expanduser().resolve(), list(remaining)
    return _extract_sole_positional_prj(remaining)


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

    install_cleanup_script()
    if args.version:
        print(f"RAS Parallel Runner {__version__}")
        return 0

    log_file = Path(args.log_file) if args.log_file else None
    configure_logging(log_file=log_file)
    prune_runtime_cache()

    if args.self_test:
        from ras_parallel_runner.self_test import run_self_test

        logger.info("Running RAS Parallel Runner v%s self-test", __version__)
        return run_self_test(
            Path(args.self_test),
            argv=[sys.argv[0], *qt_remaining],
        )

    initial_project, qt_args = _resolve_launch_project(args.project, qt_remaining)

    _install_exception_hook()
    logger.info("Starting RAS Parallel Runner v%s", __version__)

    from ras_parallel_runner.ui.main_window import MainWindow

    app = create_application([sys.argv[0], *qt_args])
    window = MainWindow()
    window.show()
    if getattr(sys, "frozen", False):
        QTimer.singleShot(0, window.updates.startup)
    if initial_project is not None:
        logger.info("Scheduling initial project load: %s", initial_project)
        QTimer.singleShot(
            0,
            lambda project_path=initial_project: window.load_project_async(project_path),
        )
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
