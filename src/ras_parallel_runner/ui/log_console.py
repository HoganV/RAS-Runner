"""Bounded, filterable, and searchable log console widget."""

from __future__ import annotations

import re
from bisect import bisect_left
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QSignalBlocker, QSize
from PySide6.QtGui import QColor, QFont, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.models import LogEvent
from ras_parallel_runner.ui.design import TOKENS, make_font
from ras_parallel_runner.ui.icons import icon

DEFAULT_MAX_LOG_ENTRIES = 5000

# Muted light-theme log typography colors aligned with ui.design.
_LOG_TS_COLOR = "#7A91A0"
_LOG_INFO_TAG_COLOR = "#526B7B"
_LOG_CONTEXT_TAG_COLOR = "#00635D"
_LOG_BODY_COLOR = "#2A455B"
_LOG_WARN_TAG_COLOR = "#9A5B00"
_LOG_WARN_BODY_COLOR = "#7C4D00"
_LOG_ERR_TAG_COLOR = "#B42318"
_LOG_ERR_BODY_COLOR = "#912018"
_LOG_DEBUG_COLOR = "#7A91A0"


def _natural_sort_key(label: str) -> tuple[tuple[str | int, ...], str]:
    parts = re.split(r"(\d+)", label.casefold())
    return tuple(int(part) if index % 2 else part for index, part in enumerate(parts)), label


@dataclass(frozen=True)
class _LogRecord:
    timestamp: str
    level: str
    worker_id: int | None
    plan_number: str | None
    text: str
    formatted: str


class LogConsole(QWidget):
    """Searchable ring-buffer log viewer with level, worker, and plan filters."""

    def __init__(
        self,
        max_entries: int = DEFAULT_MAX_LOG_ENTRIES,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._max_entries = max(100, max_entries)
        self._buffer: deque[_LogRecord] = deque(maxlen=self._max_entries)
        self._known_workers: set[int] = set()
        self._known_plans: set[str] = set()
        self._visible_count = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        # Compact filter bar
        filter_bar = QHBoxLayout()
        filter_bar.setContentsMargins(0, 0, 0, 0)
        filter_bar.setSpacing(6)

        self.level_combo = QComboBox(self)
        self.level_combo.addItems(["All Levels", "INFO", "WARNING", "ERROR", "DEBUG"])
        self.level_combo.setMinimumWidth(110)
        self.level_combo.setAccessibleName("Log level filter")
        self.level_combo.currentIndexChanged.connect(self._rebuild_view)
        filter_bar.addWidget(self.level_combo)

        self.worker_combo = QComboBox(self)
        self.worker_combo.addItem("All Workers", None)
        self.worker_combo.setMinimumWidth(118)
        self.worker_combo.setAccessibleName("Log worker filter")
        self.worker_combo.currentIndexChanged.connect(self._rebuild_view)
        filter_bar.addWidget(self.worker_combo)

        self.plan_combo = QComboBox(self)
        self.plan_combo.addItem("All Plans", None)
        self.plan_combo.setMinimumWidth(106)
        self.plan_combo.setAccessibleName("Log plan filter")
        self.plan_combo.currentIndexChanged.connect(self._rebuild_view)
        filter_bar.addWidget(self.plan_combo)

        self.search_edit = QLineEdit(self)
        self.search_edit.setObjectName("search")
        self.search_edit.setPlaceholderText("Filter log messages… (Ctrl+L)")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setAccessibleName("Search log messages")
        search_icon = icon("search", color=TOKENS.muted, size=15)
        if not search_icon.isNull():
            self.search_edit.addAction(search_icon, QLineEdit.ActionPosition.LeadingPosition)
        self.search_edit.textChanged.connect(self._rebuild_view)
        filter_bar.addWidget(self.search_edit, 1)

        layout.addLayout(filter_bar)

        # Muted monospace log viewport
        self.text_edit = QPlainTextEdit(self)
        self.text_edit.setObjectName("logViewport")
        self.text_edit.setReadOnly(True)
        self.text_edit.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.text_edit.setMaximumBlockCount(self._max_entries)
        self.text_edit.setAccessibleName("Log output console")
        self.text_edit.setFont(make_font(pixel_size=12, monospace=True))
        self.text_edit.setStyleSheet(
            f"QPlainTextEdit#logViewport {{"
            f" background-color: {TOKENS.surface};"
            f" color: {_LOG_BODY_COLOR};"
            f" border: 1px solid {TOKENS.border};"
            f" border-radius: 8px;"
            f" padding: 8px 10px;"
            f" font-family: '{TOKENS.mono_family}', 'Consolas', monospace;"
            f" font-size: 12px;"
            f" selection-background-color: {TOKENS.accent_selection};"
            f" selection-color: {TOKENS.ink};"
            f"}}"
        )
        self.text_edit.setPlaceholderText(
            "Execution messages, stage updates, and hydraulic QA diagnostics will appear here."
        )
        layout.addWidget(self.text_edit, 1)

        # Compact footer utility bar
        footer_bar = QHBoxLayout()
        footer_bar.setContentsMargins(2, 0, 0, 0)
        footer_bar.setSpacing(10)

        self.count_label = QLabel("0 / 0", self)
        self.count_label.setObjectName("small")
        self.count_label.setStyleSheet(f"color: {TOKENS.muted}; font-size: 12px;")
        footer_bar.addWidget(self.count_label)
        footer_bar.addStretch(1)

        self.follow_checkbox = QCheckBox("Follow", self)
        self.follow_checkbox.setChecked(True)
        self.follow_checkbox.setToolTip("Automatically scroll to newest log entries")
        footer_bar.addWidget(self.follow_checkbox)

        self.clear_btn = QPushButton("Clear", self)
        self.clear_btn.setObjectName("quiet")
        self.clear_btn.setAccessibleName("Clear log console")
        self.clear_btn.clicked.connect(self.clear)
        footer_bar.addWidget(self.clear_btn)

        self.save_btn = QPushButton("Save…", self)
        self.save_btn.setObjectName("secondary")
        self.save_btn.setAccessibleName("Save log to file")
        save_icon = icon("download", color=TOKENS.muted, size=15)
        if not save_icon.isNull():
            self.save_btn.setIcon(save_icon)
            self.save_btn.setIconSize(QSize(15, 15))
        self.save_btn.clicked.connect(self._prompt_save_log)
        footer_bar.addWidget(self.save_btn)

        layout.addLayout(footer_bar)

        self._fmt_ts = self._make_format(_LOG_TS_COLOR)
        self._fmt_ctx = self._make_format(_LOG_CONTEXT_TAG_COLOR)
        self._fmt_info_tag = self._make_format(_LOG_INFO_TAG_COLOR)
        self._fmt_info_body = self._make_format(_LOG_BODY_COLOR)
        self._fmt_warn_tag = self._make_format(_LOG_WARN_TAG_COLOR, bold=True)
        self._fmt_warn_body = self._make_format(_LOG_WARN_BODY_COLOR)
        self._fmt_err_tag = self._make_format(_LOG_ERR_TAG_COLOR, bold=True)
        self._fmt_err_body = self._make_format(_LOG_ERR_BODY_COLOR)
        self._fmt_debug = self._make_format(_LOG_DEBUG_COLOR)

    @property
    def max_entries(self) -> int:
        return self._max_entries

    @property
    def total_count(self) -> int:
        return len(self._buffer)

    @property
    def visible_count(self) -> int:
        return self._visible_count

    def append_event(self, event: LogEvent) -> None:
        """Append a LogEvent into the bounded ring buffer and update the view."""
        level = (event.level or "INFO").upper()
        ts = event.timestamp or datetime.now().strftime("%H:%M:%S")
        tags = [ts, f"[{level}]"]
        if event.worker_id is not None:
            tags.append(f"[W{event.worker_id}]")
            self._register_worker(event.worker_id)
        if event.plan_number:
            p_tag = (
                event.plan_number
                if event.plan_number.startswith("p")
                else f"p{event.plan_number}"
            )
            tags.append(f"[{p_tag}]")
            self._register_plan(event.plan_number)

        formatted = f"{' '.join(tags)} {event.text}"
        record = _LogRecord(
            timestamp=ts,
            level=level,
            worker_id=event.worker_id,
            plan_number=event.plan_number,
            text=event.text,
            formatted=formatted,
        )
        evicted = self._buffer[0] if len(self._buffer) == self._max_entries else None
        self._buffer.append(record)
        if evicted is not None and self._matches_filters(evicted):
            self._visible_count = max(0, self._visible_count - 1)

        if self._matches_filters(record):
            self._append_formatted_line(record)
            self._visible_count = min(self._visible_count + 1, self._max_entries)
        self._update_count_label()

    def append_info(
        self,
        text: str,
        *,
        level: str = "INFO",
        worker_id: int | None = None,
        plan_number: str | None = None,
    ) -> None:
        """Convenience helper for UI-generated status messages."""
        self.append_event(
            LogEvent(
                timestamp=datetime.now().strftime("%H:%M:%S"),
                level=level,
                text=text,
                worker_id=worker_id,
                plan_number=plan_number,
            )
        )

    def set_worker_filter(self, worker_id: int | None) -> None:
        if worker_id is not None:
            self._register_worker(worker_id)
        idx = self.worker_combo.findData(worker_id)
        if idx >= 0:
            self.worker_combo.setCurrentIndex(idx)

    def set_plan_filter(self, plan_number: str | None) -> None:
        if plan_number is not None:
            self._register_plan(plan_number)
        idx = self.plan_combo.findData(plan_number)
        if idx >= 0:
            self.plan_combo.setCurrentIndex(idx)

    def focus_search(self) -> None:
        self.search_edit.setFocus()
        self.search_edit.selectAll()

    def clear(self) -> None:
        self._buffer.clear()
        self.text_edit.clear()
        self._visible_count = 0
        self._update_count_label()

    def export_to_file(self, output_path: Path) -> None:
        """Write currently filtered log lines to disk."""
        lines = [rec.formatted for rec in self._buffer if self._matches_filters(rec)]
        output_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _make_format(color: str, *, bold: bool = False) -> QTextCharFormat:
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(color))
        if bold:
            fmt.setFontWeight(QFont.Weight.DemiBold)
        return fmt

    def _register_worker(self, worker_id: int) -> None:
        if worker_id in self._known_workers:
            return
        self._known_workers.add(worker_id)
        self._insert_filter_item(self.worker_combo, f"Worker W{worker_id}", worker_id)

    def _register_plan(self, plan_number: str) -> None:
        if plan_number in self._known_plans:
            return
        self._known_plans.add(plan_number)
        tag = plan_number if plan_number.startswith("p") else f"p{plan_number}"
        self._insert_filter_item(self.plan_combo, f"Plan {tag}", plan_number)

    @staticmethod
    def _insert_filter_item(combo: QComboBox, label: str, data: int | str) -> None:
        # Skip the "All" row and use the original data to break identical-label ties.
        index = bisect_left(
            range(combo.count()),
            (_natural_sort_key(label), data),
            lo=1,
            key=lambda row: (_natural_sort_key(combo.itemText(row)), combo.itemData(row)),
        )
        # Qt keeps the same item selected when its row shifts.
        with QSignalBlocker(combo):
            combo.insertItem(index, label, data)

    def _matches_filters(self, record: _LogRecord) -> bool:
        selected_level = self.level_combo.currentText()
        if selected_level != "All Levels" and record.level != selected_level:
            return False

        selected_worker = self.worker_combo.currentData()
        if selected_worker is not None and record.worker_id != selected_worker:
            return False

        selected_plan = self.plan_combo.currentData()
        if selected_plan is not None and record.plan_number != selected_plan:
            return False

        needle = self.search_edit.text().strip().lower()
        if needle and needle not in record.formatted.lower():
            return False

        return True

    def _rebuild_view(self) -> None:
        self.text_edit.setUpdatesEnabled(False)
        try:
            self.text_edit.clear()
            visible = 0
            for rec in self._buffer:
                if self._matches_filters(rec):
                    self._append_formatted_line(rec, scroll=False)
                    visible += 1
            self._visible_count = visible
        finally:
            self.text_edit.setUpdatesEnabled(True)

        if self.follow_checkbox.isChecked():
            self._scroll_to_bottom()
        self._update_count_label()

    def _append_formatted_line(self, record: _LogRecord, *, scroll: bool = True) -> None:
        cursor = self.text_edit.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)

        if record.level in {"ERROR", "CRITICAL"}:
            tag_fmt, body_fmt = self._fmt_err_tag, self._fmt_err_body
        elif record.level in {"WARNING", "WARN"}:
            tag_fmt, body_fmt = self._fmt_warn_tag, self._fmt_warn_body
        elif record.level == "DEBUG":
            tag_fmt, body_fmt = self._fmt_debug, self._fmt_debug
        else:
            tag_fmt, body_fmt = self._fmt_info_tag, self._fmt_info_body

        if self.text_edit.document().characterCount() > 1:
            cursor.insertText("\n")

        cursor.insertText(record.timestamp, self._fmt_ts)
        cursor.insertText(" ", self._fmt_ts)
        cursor.insertText(f"[{record.level}]", tag_fmt)

        if record.worker_id is not None:
            cursor.insertText(f" [W{record.worker_id}]", self._fmt_ctx)
        if record.plan_number:
            p_tag = (
                record.plan_number
                if record.plan_number.startswith("p")
                else f"p{record.plan_number}"
            )
            cursor.insertText(f" [{p_tag}]", self._fmt_ctx)

        cursor.insertText(f" {record.text}", body_fmt)

        if scroll and self.follow_checkbox.isChecked():
            self._scroll_to_bottom()

    def _scroll_to_bottom(self) -> None:
        scrollbar = self.text_edit.verticalScrollBar()
        if scrollbar is not None:
            scrollbar.setValue(scrollbar.maximum())

    def _update_count_label(self) -> None:
        self.count_label.setText(f"{self._visible_count} / {len(self._buffer)}")

    def _prompt_save_log(self) -> None:
        path_str, _ = QFileDialog.getSaveFileName(
            self,
            "Save Filtered Log",
            "ras_parallel_run.log",
            "Log Files (*.log *.txt);;All Files (*)",
        )
        if path_str:
            self.export_to_file(Path(path_str))
