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
from ras_parallel_runner.ui.design import make_font, tokens
from ras_parallel_runner.ui.icons import add_clear_action, icon

DEFAULT_MAX_LOG_ENTRIES = 5000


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
        # Keep Qt document lengths so eviction can remove one entire rendered record,
        # including multiline messages, without scanning or rebuilding the document.
        self._rendered_lengths: deque[int] = deque()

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
        self.search_edit.setAccessibleName("Search log messages")
        self._search_action = self.search_edit.addAction(
            icon("search", color=tokens().muted, size=15), QLineEdit.ActionPosition.LeadingPosition
        )
        self._clear_search_action = add_clear_action(self.search_edit, "Clear log search")
        self.search_edit.textChanged.connect(self._rebuild_view)
        filter_bar.addWidget(self.search_edit, 1)

        layout.addLayout(filter_bar)

        # Muted monospace log viewport
        self.text_edit = QPlainTextEdit(self)
        self.text_edit.setObjectName("logViewport")
        self.text_edit.setReadOnly(True)
        self.text_edit.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.text_edit.setUndoRedoEnabled(False)
        self.text_edit.setAccessibleName("Log output console")
        self.text_edit.setFont(make_font(pixel_size=12, monospace=True))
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
        self.save_btn.setIconSize(QSize(15, 15))
        self.save_btn.clicked.connect(self._prompt_save_log)
        footer_bar.addWidget(self.save_btn)

        layout.addLayout(footer_bar)

        self._log_colors: dict[str, str] = {}
        self.refresh_theme()

    def refresh_theme(self) -> None:
        """Update existing log formatting without rebuilding the filtered document."""
        t = tokens()
        vertical = self.text_edit.verticalScrollBar()
        horizontal = self.text_edit.horizontalScrollBar()
        top, left = vertical.value(), horizontal.value()

        self._search_action.setIcon(icon("search", color=t.muted, size=15))
        self._clear_search_action.setIcon(icon("close", color=t.muted, size=15))
        self.save_btn.setIcon(icon("download", color=t.muted, size=15))
        self.count_label.setStyleSheet(f"color: {t.muted}; font-size: 12px;")
        self.text_edit.setStyleSheet(
            f"""
            QPlainTextEdit#logViewport {{
                background-color: {t.surface};
                color: {t.ink_secondary};
                border: 1px solid {t.control_border};
                border-radius: 8px;
                padding: 8px 10px;
                font-family: '{t.mono_family}', 'Consolas', monospace;
                font-size: 12px;
                selection-background-color: {t.accent};
                selection-color: {t.on_accent};
            }}
            QPlainTextEdit#logViewport:focus {{
                border-color: {t.accent};
            }}
            QPlainTextEdit#logViewport:disabled {{
                background-color: {t.disabled_bg};
                color: {t.disabled_fg};
            }}
            """
        )

        colors = {
            "muted": t.muted,
            "context": t.accent_ink,
            "body": t.ink_secondary,
            "warning": t.notice_fg,
            "error": t.danger_fg,
        }
        self._fmt_muted = self._make_format(colors["muted"])
        self._fmt_ctx = self._make_format(colors["context"])
        self._fmt_info_body = self._make_format(colors["body"])
        self._fmt_warn_tag = self._make_format(colors["warning"], bold=True)
        self._fmt_warn_body = self._make_format(colors["warning"])
        self._fmt_err_tag = self._make_format(colors["error"], bold=True)
        self._fmt_err_body = self._make_format(colors["error"])
        changed = {
            QColor(old).rgba(): QColor(colors[role])
            for role, old in self._log_colors.items()
            if old != colors[role]
        }
        self._log_colors = colors
        if changed and not self.text_edit.document().isEmpty():
            self._recolor_document(changed)

        vertical.setValue(top)
        horizontal.setValue(left)

    @property
    def max_entries(self) -> int:
        return self._max_entries

    @property
    def total_count(self) -> int:
        return len(self._buffer)

    @property
    def visible_count(self) -> int:
        return len(self._rendered_lengths)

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
            length = self._rendered_lengths.popleft()
            cursor = QTextCursor(self.text_edit.document())
            # Include the separator only if another visible record follows.
            cursor.setPosition(
                length + bool(self._rendered_lengths), QTextCursor.MoveMode.KeepAnchor,
            )
            cursor.removeSelectedText()

        if self._matches_filters(record):
            self._append_formatted_line(record)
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
        self._rendered_lengths.clear()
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

    def _recolor_document(self, colors: dict[int, QColor]) -> None:
        document = self.text_edit.document()
        runs = []
        block = document.begin()
        while block.isValid():
            fragments = block.begin()
            while not fragments.atEnd():
                fragment = fragments.fragment()
                color = colors.get(fragment.charFormat().foreground().color().rgba())
                if color is not None:
                    runs.append((fragment.position(), fragment.length(), color))
                fragments += 1
            block = block.next()

        # Collect fragment positions before editing, which can invalidate their iterators.
        cursor = QTextCursor(document)
        foreground = QTextCharFormat()
        cursor.beginEditBlock()
        try:
            for position, length, color in runs:
                cursor.setPosition(position)
                cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
                foreground.setForeground(color)
                cursor.mergeCharFormat(foreground)
        finally:
            cursor.endEditBlock()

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
            self._rendered_lengths.clear()
            for rec in self._buffer:
                if self._matches_filters(rec):
                    self._append_formatted_line(rec, scroll=False)
        finally:
            self.text_edit.setUpdatesEnabled(True)

        if self.follow_checkbox.isChecked():
            self._scroll_to_bottom()
        self._update_count_label()

    def _append_formatted_line(self, record: _LogRecord, *, scroll: bool = True) -> None:
        cursor = QTextCursor(self.text_edit.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)

        if record.level in {"ERROR", "CRITICAL"}:
            tag_fmt, body_fmt = self._fmt_err_tag, self._fmt_err_body
        elif record.level in {"WARNING", "WARN"}:
            tag_fmt, body_fmt = self._fmt_warn_tag, self._fmt_warn_body
        elif record.level == "DEBUG":
            tag_fmt, body_fmt = self._fmt_muted, self._fmt_muted
        else:
            tag_fmt, body_fmt = self._fmt_muted, self._fmt_info_body

        cursor.beginEditBlock()
        if self._rendered_lengths:
            cursor.insertText("\n")
        start = cursor.position()

        cursor.insertText(f"{record.timestamp} ", self._fmt_muted)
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
        self._rendered_lengths.append(cursor.position() - start)
        cursor.endEditBlock()

        if scroll and self.follow_checkbox.isChecked():
            self._scroll_to_bottom()

    def _scroll_to_bottom(self) -> None:
        scrollbar = self.text_edit.verticalScrollBar()
        if scrollbar is not None:
            scrollbar.setValue(scrollbar.maximum())

    def _update_count_label(self) -> None:
        self.count_label.setText(f"{self.visible_count} / {len(self._buffer)}")

    def _prompt_save_log(self) -> None:
        path_str, _ = QFileDialog.getSaveFileName(
            self,
            "Save Filtered Log",
            "ras_parallel_run.log",
            "Log Files (*.log *.txt);;All Files (*)",
        )
        if path_str:
            self.export_to_file(Path(path_str))
