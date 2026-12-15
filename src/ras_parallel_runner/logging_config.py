"""Application logging setup for RAS Parallel Runner."""

from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import IO, Any

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_DEVNULL_STREAMS: list[IO[str]] = []


def ensure_standard_streams() -> None:
    """Guarantee writable ``sys.stdout`` and ``sys.stderr`` in windowed builds.

    PyInstaller ``--windowed`` (``console=False``) executables on Windows set
    ``sys.stdout`` and ``sys.stderr`` to ``None``. Any library that writes to
    standard streams or attaches a default ``logging.StreamHandler`` will raise
    ``AttributeError`` unless valid fallback streams are present.
    """
    for attr in ("stdout", "stderr"):
        if getattr(sys, attr, None) is None:
            stream = open(os.devnull, "w", encoding="utf-8", errors="replace")
            _DEVNULL_STREAMS.append(stream)
            setattr(sys, attr, stream)


def _is_usable_console_stream(stream: Any) -> bool:
    if stream is None or stream in _DEVNULL_STREAMS:
        return False
    return callable(getattr(stream, "write", None))


class _SafeStreamHandler(logging.StreamHandler):
    """StreamHandler that degrades gracefully on legacy Windows codepages."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
        except UnicodeEncodeError:
            try:
                msg = self.format(record)
                stream = self.stream
                encoding = getattr(stream, "encoding", None) or "utf-8"
                safe_msg = msg.encode(encoding, errors="replace").decode(
                    encoding, errors="replace"
                )
                stream.write(safe_msg + self.terminator)
                self.flush()
            except Exception:
                self.handleError(record)


def default_log_file() -> Path:
    """Return the default per-user log file path for frozen GUI sessions."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        base = Path(local_app_data) / "RasParallelRunner" / "logs"
    else:
        base = Path.home() / ".ras_parallel_runner" / "logs"
    return base / "ras_parallel_runner.log"


def configure_logging(
    level: int = logging.INFO,
    log_file: Path | None = None,
) -> logging.Logger:
    """Configure root logging for CLI, GUI, and frozen windowed execution."""
    ensure_standard_streams()

    handlers: list[logging.Handler] = []
    has_console = _is_usable_console_stream(sys.stderr)
    if has_console:
        handlers.append(_SafeStreamHandler(sys.stderr))

    target_log_file = log_file
    explicit_log_file = log_file is not None
    if target_log_file is None and getattr(sys, "frozen", False) and not has_console:
        target_log_file = default_log_file()

    if target_log_file is not None:
        try:
            target_log_file.parent.mkdir(parents=True, exist_ok=True)
            handlers.append(
                RotatingFileHandler(
                    target_log_file,
                    maxBytes=5 * 1024 * 1024,
                    backupCount=3,
                    encoding="utf-8",
                )
            )
        except OSError:
            if explicit_log_file:
                raise

    if not handlers:
        handlers.append(logging.NullHandler())

    logging.basicConfig(
        level=level,
        format=LOG_FORMAT,
        datefmt=DATE_FORMAT,
        handlers=handlers,
        force=True,
    )
    return logging.getLogger("ras_parallel_runner")
