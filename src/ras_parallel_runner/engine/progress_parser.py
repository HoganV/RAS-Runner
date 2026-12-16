"""Live progress extraction for HEC-RAS plans from `.p##` and `.bco##` files."""

from __future__ import annotations

import codecs
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

# Bounded `.bco##` incremental polling & streaming constants.
DEFAULT_BCO_POLL_MAX_BYTES: int = 1 * 1024 * 1024  # 1 MiB per live poll tick
_BCO_STREAM_CHUNK_BYTES: int = 512 * 1024  # 512 KiB streaming read chunk
_MAX_BCO_PENDING_CHARS: int = 64 * 1024  # Safety cap for malformed lines without '\n'

_HAS_ALPHA_RE = re.compile(r"[A-Za-z]")
_HAS_ALPHA_OR_PCT_RE = re.compile(r"[A-Za-z%]")
_HAS_DIGIT_RE = re.compile(r"\d")

_MONTHS: dict[str, int] = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}

# Matches HEC-RAS date + time such as:
#   "15SEP2024 12:00:00", "1JAN2024 0600", "02JAN2024  24:00", "15Sep2024 12:30:15"
_SIM_TIMESTAMP_RE = re.compile(
    r"\b(?P<day>\d{1,2})(?P<mon>JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"
    r"(?P<year>\d{4})\s+"
    r"(?P<time>\d{2}:\d{2}(?::\d{2})?|\d{4})\b",
    re.IGNORECASE,
)

_DATE_ONLY_RE = re.compile(
    r"^(?P<day>\d{1,2})(?P<mon>JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"
    r"(?P<year>\d{4})$",
    re.IGNORECASE,
)

_EXPLICIT_PERCENT_RE = re.compile(r"(?<!\w)(?P<pct>\d{1,3}(?:\.\d+)?)\s*%")

# Lines containing these markers carry wall-clock metadata, not simulation timestamps.
_WALL_CLOCK_MARKERS = (
    "run date",
    "date/time",
    "date and time",
    "execution date",
    "started at",
    "completed at",
    "modified",
    "created",
    "wall clock",
    "system time",
)

# Lines containing these markers report hydraulic/system metrics in %, not progress %.
_NON_PROGRESS_PERCENT_MARKERS = (
    "error",
    "vol",
    "accounting",
    "diff",
    "ratio",
    "courant",
    "tolerance",
    "memory",
    "cpu",
    "ram",
    "efficiency",
    "slope",
    "grade",
    "percent of",
)

# Stage detection rules ordered from most specific to general.
_STAGE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:starting\s+)?(?:floodplain\s+mapping|computing\s+floodplain|ras\s*mapper\s+mapping)\b",
            re.IGNORECASE,
        ),
        "Floodplain Mapping",
    ),
    (
        re.compile(
            r"\b(?:starting\s+|performing\s+)?(?:post[\s-]*processor|post[\s-]*processing"
            r"|writing\s+(?:results\s+to\s+)?hdf)\b",
            re.IGNORECASE,
        ),
        "Post-Processor",
    ),
    (
        re.compile(
            r"\b(?:starting\s+|performing\s+)?(?:unsteady\s+flow\s+(?:computations|simulation)"
            r"|running\s+unsteady)\b",
            re.IGNORECASE,
        ),
        "Unsteady Flow Simulation",
    ),
    (
        re.compile(
            r"\b(?:starting\s+|performing\s+|computing\s+)?(?:steady\s+flow\s+(?:computations|simulation))\b",
            re.IGNORECASE,
        ),
        "Steady Flow Simulation",
    ),
    (
        re.compile(
            r"\b(?:starting\s+|performing\s+)?(?:geometr(?:y|ic)\s+preprocessor"
            r"|computing\s+2d\s+(?:flow\s+area|hydraulic\s+property\s+tables)"
            r"|processing\s+2d|writing\s+geometry\s+hdf)\b",
            re.IGNORECASE,
        ),
        "Geometry Preprocessor",
    ),
)

_COMPLETE_PROCESS_RE = re.compile(r"\bcomplete\s+process\b", re.IGNORECASE)

_ERROR_LINE_RE = re.compile(
    r"(?:\berror\b\s*[:\-]"
    r"|\bunsteady\s+flow\s+simulation\s+failed\b"
    r"|\bsteady\s+flow\s+simulation\s+failed\b"
    r"|\bsimulation\s+(?:went\s+unstable|stopped|aborted|failed)\b"
    r"|\bstopped\s+due\s+to\b"
    r"|\bdivergen(?:ce|t)\b"
    r"|\bfailed\s+to\s+converge\b"
    r"|\bforrtl:\s*severe\b"
    r"|\bfatal\s+error\b)",
    re.IGNORECASE,
)

_NOTABLE_LINE_RE = re.compile(
    r"(?:\bstarting\b|\bfinished\b|\bcomplete\s+process\b|\bwarning\b|\berror\b"
    r"|\bdivergen(?:ce|t)\b|\bunstable\b|\bfailed\b|\bforrtl\b|\bpost[\s-]*processor\b"
    r"|\bpreprocessor\b|\bfloodplain\s+mapping\b)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SimulationWindow:
    """Simulation start and end datetimes parsed from a HEC-RAS `.p##` plan file."""

    start: datetime
    end: datetime

    @property
    def total_seconds(self) -> float:
        return (self.end - self.start).total_seconds()


@dataclass(frozen=True)
class ProgressSnapshot:
    """Point-in-time progress state for a single running HEC-RAS plan."""

    stage: str
    percent: float | None = None
    sim_time: str = ""
    eta_seconds: float | None = None
    complete_process_seen: bool = False
    error_detected: bool = False
    error_message: str = ""


def parse_hecras_datetime(date_str: str, time_str: str) -> datetime | None:
    """Parse a HEC-RAS date (`DDMMMYYYY`) and time (`HHMM`, `HH:MM`, `HH:MM:SS`).

    Supports HEC-RAS's end-of-day ``2400`` / ``24:00`` / ``24:00:00`` convention,
    which maps to ``00:00:00`` on the following calendar day.
    """
    date_match = _DATE_ONLY_RE.match(date_str.strip())
    if not date_match:
        return None

    day = int(date_match.group("day"))
    month = _MONTHS[date_match.group("mon").upper()]
    year = int(date_match.group("year"))

    raw_time = time_str.strip()
    if not raw_time:
        return None

    if ":" in raw_time:
        parts = raw_time.split(":")
        if len(parts) not in (2, 3) or not all(part.isdigit() for part in parts):
            return None
        hour = int(parts[0])
        minute = int(parts[1])
        second = int(parts[2]) if len(parts) == 3 else 0
    elif len(raw_time) == 4 and raw_time.isdigit():
        hour = int(raw_time[:2])
        minute = int(raw_time[2:])
        second = 0
    else:
        return None

    try:
        base_date = datetime(year, month, day)
    except ValueError:
        return None

    if hour == 24 and minute == 0 and second == 0:
        return base_date + timedelta(days=1)

    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        return None

    return base_date.replace(hour=hour, minute=minute, second=second)


def parse_simulation_date_line(line: str) -> SimulationWindow | None:
    """Parse a HEC-RAS `.p##` `Simulation Date=` line into a :class:`SimulationWindow`."""
    stripped = line.strip()
    if not stripped.lower().startswith("simulation date="):
        return None

    _, value = stripped.split("=", 1)
    parts = [part.strip() for part in value.split(",")]
    if len(parts) < 4:
        return None

    start_dt = parse_hecras_datetime(parts[0], parts[1])
    end_dt = parse_hecras_datetime(parts[2], parts[3])
    if start_dt is None or end_dt is None or end_dt <= start_dt:
        return None

    return SimulationWindow(start=start_dt, end=end_dt)


def parse_plan_simulation_window(plan_file: Path) -> SimulationWindow | None:
    """Read a HEC-RAS `.p##` file and extract its simulation start/end window."""
    if not plan_file.is_file():
        return None

    try:
        content = plan_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    for line in content.splitlines():
        if line.strip().lower().startswith("simulation date="):
            return parse_simulation_date_line(line)
    return None


_WARNING_LINE_RE = re.compile(r"\bwarning\b\s*[:\-]?", re.IGNORECASE)


def _has_stage_candidate(lower: str) -> bool:
    return (
        "steady" in lower
        or "geometr" in lower
        or "post" in lower
        or "floodplain" in lower
        or "mapper" in lower
        or "hdf" in lower
        or "computing" in lower
        or "processing" in lower
    )


def _has_error_candidate(lower: str) -> bool:
    return (
        "error" in lower
        or "failed" in lower
        or "simulation" in lower
        or "stopped" in lower
        or "divergen" in lower
        or "forrtl" in lower
    )


def _has_notable_candidate(lower: str) -> bool:
    return (
        "warning" in lower
        or "error" in lower
        or "starting" in lower
        or "finished" in lower
        or "complete" in lower
        or "divergen" in lower
        or "unstable" in lower
        or "failed" in lower
        or "forrtl" in lower
        or "post" in lower
        or "preprocessor" in lower
        or "floodplain" in lower
    )


def _has_month_candidate(lower: str) -> bool:
    return (
        "jan" in lower
        or "feb" in lower
        or "mar" in lower
        or "apr" in lower
        or "may" in lower
        or "jun" in lower
        or "jul" in lower
        or "aug" in lower
        or "sep" in lower
        or "oct" in lower
        or "nov" in lower
        or "dec" in lower
    )


def is_notable_bco_line(line: str) -> bool:
    """Return True if a `.bco##` line should be surfaced in the user log stream."""
    stripped = line.strip()
    if not stripped or _HAS_ALPHA_RE.search(stripped) is None:
        return False
    if not _has_notable_candidate(stripped.lower()):
        return False
    return _NOTABLE_LINE_RE.search(stripped) is not None


def is_relevant_bco_line(line: str) -> bool:
    """Return True if a `.bco##` / callback line may carry progress, stage, error, or log signal.

    Cheaply rejects pure-numeric and routine hydraulic table rows so high-volume
    `.bco##` streams do not flood IPC queues, while preserving every warning,
    error, percentage, simulation timestamp, stage transition, completion marker,
    and notable log line.
    """
    stripped = line.strip()
    if not stripped or _HAS_ALPHA_OR_PCT_RE.search(stripped) is None:
        return False
    lower = stripped.lower()
    if (
        _has_notable_candidate(lower)
        or _has_stage_candidate(lower)
        or _has_error_candidate(lower)
        or "%" in stripped
    ):
        return True
    return _HAS_DIGIT_RE.search(stripped) is not None and _has_month_candidate(lower)


def classify_bco_log_level(line: str) -> str:
    """Return a log level (`ERROR`, `WARNING`, or `INFO`) for a `.bco##` line."""
    stripped = line.strip()
    if not stripped or _HAS_ALPHA_RE.search(stripped) is None:
        return "INFO"
    lower = stripped.lower()
    if _has_error_candidate(lower) and _ERROR_LINE_RE.search(stripped):
        return "ERROR"
    if "warning" in lower and _WARNING_LINE_RE.search(stripped):
        return "WARNING"
    return "INFO"


class ProgressParser:
    """Incremental parser for HEC-RAS callback messages and `.bco##` compute logs.

    Tracks active stage, simulation timestamp, clamped progress percentage (0..99
    during live execution), and EMA-smoothed ETA once progress reaches 5%.
    For steady plans, progress remains indeterminate (`percent=None`, `eta_seconds=None`).
    """

    def __init__(
        self,
        *,
        is_steady: bool = False,
        sim_window: SimulationWindow | None = None,
        plan_file: Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        ema_alpha: float = 0.3,
        initial_stage: str = "Preparing",
    ) -> None:
        self.is_steady = is_steady
        self._clock = clock
        self._ema_alpha = max(0.05, min(1.0, ema_alpha))

        if sim_window is not None:
            self.sim_window: SimulationWindow | None = sim_window
        elif not is_steady and plan_file is not None:
            self.sim_window = parse_plan_simulation_window(plan_file)
        else:
            self.sim_window = None

        now = self._clock()
        self._started_at: float = now
        self._sim_stage_started_at: float = now

        self._stage: str = initial_stage
        self._percent: float | None = None if is_steady else 0.0
        self._sim_time: str = ""
        self._eta_seconds: float | None = None
        self._complete_process_seen: bool = False
        self._error_detected: bool = False
        self._error_message: str = ""

        # Incremental `.bco##` byte offset, UTF-8 decoder, and partial-line buffer.
        self._bco_offset: int = 0
        self._bco_pending: str = ""
        self._bco_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    @property
    def bco_offset(self) -> int:
        """Return the current byte offset tailed in the `.bco##` file."""
        return self._bco_offset

    def has_unread_bco_bytes(self, bco_path: Path) -> bool:
        """Return True if ``bco_path`` currently has unread bytes beyond ``bco_offset``."""
        try:
            if not bco_path.is_file():
                return False
            file_size = bco_path.stat().st_size
            return file_size > self._bco_offset or (0 < file_size < self._bco_offset)
        except OSError:
            return False

    @property
    def snapshot(self) -> ProgressSnapshot:
        """Return an immutable snapshot of the current progress state."""
        return ProgressSnapshot(
            stage=self._stage,
            percent=self._percent,
            sim_time=self._sim_time,
            eta_seconds=self._eta_seconds,
            complete_process_seen=self._complete_process_seen,
            error_detected=self._error_detected,
            error_message=self._error_message,
        )

    def set_stage(self, stage: str) -> ProgressSnapshot:
        """Explicitly update the active stage (e.g. from lifecycle callbacks)."""
        cleaned = stage.strip()
        if cleaned and cleaned != self._stage:
            self._transition_stage(cleaned)
        return self.snapshot

    def _feed_stripped_line(self, stripped: str, *, lower: str | None = None) -> None:
        """Fast-path a single non-empty, already-stripped line into parser state."""
        if lower is None:
            if _HAS_ALPHA_OR_PCT_RE.search(stripped) is None:
                return
            lower = stripped.lower()

        # 1. Detect stage transitions.
        if _has_stage_candidate(lower):
            for pattern, stage_name in _STAGE_PATTERNS:
                if pattern.search(stripped):
                    self._transition_stage(stage_name)
                    break

        # 2. Detect completion signal.
        if "complete" in lower and _COMPLETE_PROCESS_RE.search(stripped):
            self._complete_process_seen = True
            if not self.is_steady and self._percent is not None:
                self._percent = max(self._percent, 99.0)
                self._eta_seconds = 0.0

        # 3. Detect diagnostic error / divergence signals.
        if _has_error_candidate(lower) and _ERROR_LINE_RE.search(stripped):
            self._error_detected = True
            if not self._error_message:
                self._error_message = stripped

        # 4. Extract progress (unsteady only; steady stays indeterminate).
        if not self.is_steady:
            updated_pct: float | None = None
            if _HAS_DIGIT_RE.search(stripped) is not None and _has_month_candidate(lower):
                updated_pct = self._extract_simulation_timestamp_progress(
                    stripped, lower=lower
                )
            if updated_pct is None and "%" in stripped:
                updated_pct = self._extract_explicit_percent(stripped, lower=lower)

            if updated_pct is not None:
                self._apply_percent(updated_pct)

    def feed_line(self, line: str) -> ProgressSnapshot:
        """Process a single log or `.bco##` line and return the updated snapshot."""
        stripped = line.strip()
        if stripped:
            self._feed_stripped_line(stripped)
        return self.snapshot

    def feed_lines(self, lines: Iterable[str]) -> ProgressSnapshot:
        """Process a sequence of lines in order and return the final snapshot."""
        for line in lines:
            stripped = line.strip()
            if stripped:
                self._feed_stripped_line(stripped)
        return self.snapshot

    def poll_bco_file(
        self,
        bco_path: Path,
        *,
        flush: bool = False,
        max_bytes: int | None = DEFAULT_BCO_POLL_MAX_BYTES,
        notable_only: bool = False,
    ) -> tuple[list[str], ProgressSnapshot]:
        """Tail newly appended bytes from a `.bco##` file and feed complete lines.

        Handles missing files, file truncation/recreation, and partial trailing lines.
        Reads are streamed in bounded chunks and capped at ``max_bytes`` per live tick
        (when ``flush=False``) to keep memory bounded and cancellation responsive on
        very large `.bco##` files.

        Pass ``flush=True`` once the worker process has exited to stream any remaining
        bytes to EOF and flush any trailing line that did not end with a newline.
        Pass ``notable_only=True`` to still feed every line into parser state while
        returning only notable lines (``is_notable_bco_line``) to avoid allocating
        large line lists.
        """
        if max_bytes is not None and max_bytes <= 0:
            raise ValueError("max_bytes must be > 0 or None")

        new_lines: list[str] = []

        def _process_raw_line(part: str) -> None:
            if notable_only:
                if not part or _HAS_ALPHA_OR_PCT_RE.search(part) is None:
                    return
                stripped = part.strip()
                if not stripped:
                    return
                lower = stripped.lower()
                self._feed_stripped_line(stripped, lower=lower)
                if _has_notable_candidate(lower) and _NOTABLE_LINE_RE.search(stripped) is not None:
                    new_lines.append(stripped)
            else:
                stripped = part.strip()
                if not stripped:
                    return
                new_lines.append(stripped)
                self._feed_stripped_line(stripped)

        def _consume_decoded_text(decoded: str) -> None:
            if not decoded:
                return
            text = self._bco_pending + decoded
            if "\r" in text:
                text = text.replace("\r\n", "\n").replace("\r", "\n")
            parts = text.split("\n")
            self._bco_pending = parts[-1]
            for part in parts[:-1]:
                _process_raw_line(part)
            if len(self._bco_pending) > _MAX_BCO_PENDING_CHARS:
                # Safety cap against malformed lines with no newline.
                _process_raw_line(self._bco_pending)
                self._bco_pending = ""

        try:
            if bco_path.is_file():
                file_size = bco_path.stat().st_size
                if file_size < self._bco_offset:
                    # File was recreated or truncated by a new run.
                    self._bco_offset = 0
                    self._bco_pending = ""
                    self._bco_decoder.reset()

                if flush or file_size > self._bco_offset:
                    chunk_limit = (
                        min(_BCO_STREAM_CHUNK_BYTES, max_bytes)
                        if max_bytes is not None
                        else _BCO_STREAM_CHUNK_BYTES
                    )
                    remaining = None if flush else (file_size - self._bco_offset)
                    if remaining is not None and max_bytes is not None:
                        remaining = min(remaining, max_bytes)

                    if remaining is None or remaining > 0:
                        with bco_path.open("rb") as handle:
                            handle.seek(self._bco_offset)
                            while True:
                                to_read = (
                                    chunk_limit
                                    if remaining is None
                                    else min(chunk_limit, remaining)
                                )
                                if to_read <= 0:
                                    break
                                raw = handle.read(to_read)
                                if not raw:
                                    break
                                self._bco_offset += len(raw)
                                if remaining is not None:
                                    remaining -= len(raw)
                                _consume_decoded_text(
                                    self._bco_decoder.decode(raw, final=False)
                                )
        except OSError:
            pass

        if flush:
            tail_decoded = self._bco_decoder.decode(b"", final=True)
            if tail_decoded:
                _consume_decoded_text(tail_decoded)
            if self._bco_pending:
                _process_raw_line(self._bco_pending)
                self._bco_pending = ""
            self._bco_decoder.reset()

        return new_lines, self.snapshot

    def _transition_stage(self, new_stage: str) -> None:
        prev_stage = self._stage
        self._stage = new_stage

        if new_stage == "Unsteady Flow Simulation" and prev_stage != new_stage:
            self._sim_stage_started_at = self._clock()
            self._eta_seconds = None
            if not self.is_steady:
                # Reset any Geometry Preprocessor sub-percentage so unsteady time
                # progression starts cleanly from 0%.
                self._percent = 0.0
                self._sim_time = ""

    def _extract_simulation_timestamp_progress(
        self, line: str, *, lower: str | None = None
    ) -> float | None:
        low = line.lower() if lower is None else lower
        if any(marker in low for marker in _WALL_CLOCK_MARKERS):
            return None

        match = _SIM_TIMESTAMP_RE.search(line)
        if not match:
            return None

        date_str = f"{match.group('day')}{match.group('mon')}{match.group('year')}"
        time_str = match.group("time")
        parsed_dt = parse_hecras_datetime(date_str, time_str)
        if parsed_dt is None:
            return None

        if self.sim_window is None or self.sim_window.total_seconds <= 0:
            # Record formatted sim time even if `.p##` window wasn't available.
            self._sim_time = f"{date_str.upper()} {time_str}"
            return None

        # Guard against stray wall-clock timestamps that fall outside the plan's
        # simulation window (allow 1-second tolerance at boundaries).
        if parsed_dt < self.sim_window.start - timedelta(seconds=1):
            return None
        if parsed_dt > self.sim_window.end + timedelta(seconds=1):
            return None

        if self._stage in ("Preparing", "Starting HEC-RAS"):
            self._transition_stage("Unsteady Flow Simulation")

        self._sim_time = f"{date_str.upper()} {time_str}"
        elapsed_sim = (parsed_dt - self.sim_window.start).total_seconds()
        raw_pct = (elapsed_sim / self.sim_window.total_seconds) * 100.0
        return max(0.0, min(99.0, raw_pct))

    def _extract_explicit_percent(
        self, line: str, *, lower: str | None = None
    ) -> float | None:
        low = line.lower() if lower is None else lower
        if any(marker in low for marker in _NON_PROGRESS_PERCENT_MARKERS):
            return None

        match = _EXPLICIT_PERCENT_RE.search(line)
        if not match:
            return None

        try:
            value = float(match.group("pct"))
        except ValueError:
            return None

        if not (0.0 <= value <= 100.0):
            return None

        # When a simulation window is active during Unsteady Flow Simulation,
        # prefer timestamp-derived progress unless no timestamp has been seen yet.
        if (
            self._stage == "Unsteady Flow Simulation"
            and self.sim_window is not None
            and self._sim_time
        ):
            return None

        return max(0.0, min(99.0, value))

    def _apply_percent(self, pct: float) -> None:
        clamped = max(0.0, min(99.0, pct))
        if self._percent is not None and clamped < self._percent:
            return
        self._percent = clamped

        if clamped >= 5.0:
            now = self._clock()
            ref_start = (
                self._sim_stage_started_at
                if self._stage == "Unsteady Flow Simulation"
                else self._started_at
            )
            elapsed_wall = max(0.0, now - ref_start)
            if elapsed_wall > 0.0:
                raw_eta = (elapsed_wall / clamped) * (100.0 - clamped)
                if self._eta_seconds is None:
                    self._eta_seconds = max(0.0, raw_eta)
                else:
                    smoothed = (
                        self._ema_alpha * raw_eta
                        + (1.0 - self._ema_alpha) * self._eta_seconds
                    )
                    self._eta_seconds = max(0.0, smoothed)
