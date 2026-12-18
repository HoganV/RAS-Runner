"""Live per-worker status strip widget."""

from __future__ import annotations

import re
from datetime import datetime

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QFontMetrics, QKeyEvent, QPainter, QPaintEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.models import PlanProgressEvent, WorkerStatusEvent
from ras_parallel_runner.ui.design import tokens
from ras_parallel_runner.ui.engine_adapter import PAUSE_STAGES, PAUSED_STAGES
from ras_parallel_runner.ui.formatting import format_duration

_TRAILING_PERCENT_SUFFIX_RE = re.compile(r"\s+\((\d{1,3})%\)$")


class _ElidingLabel(QLabel):
    """Single-line label that elides visually without mutating ``text()``."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setWordWrap(False)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(0, hint.height())

    def elided_text(self, width: int | None = None) -> str:
        avail = self.contentsRect().width() if width is None else width
        text = self.text()
        if avail <= 0 or not text:
            return ""
        metrics = QFontMetrics(self.font())
        if metrics.horizontalAdvance(text) <= avail:
            return text
        match = _TRAILING_PERCENT_SUFFIX_RE.search(text)
        if match is not None:
            suffix = match.group(0)
            prefix = text[: match.start()]
            if prefix in PAUSE_STAGES:
                return metrics.elidedText(prefix, Qt.TextElideMode.ElideRight, avail)
            suffix_width = metrics.horizontalAdvance(suffix)
            if prefix and avail > suffix_width:
                elided_prefix = metrics.elidedText(
                    prefix,
                    Qt.TextElideMode.ElideRight,
                    avail - suffix_width,
                )
                return f"{elided_prefix}{suffix}"
        return metrics.elidedText(text, Qt.TextElideMode.ElideRight, avail)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: ARG002
        painter = QPainter(self)
        rect = self.contentsRect()
        if rect.width() <= 0 or rect.height() <= 0:
            return
        elided = self.elided_text(rect.width())
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.setFont(self.font())
        painter.drawText(rect, int(self.alignment()) | Qt.TextFlag.TextSingleLine, elided)


class WorkerCard(QFrame):
    """Compact, keyboard-accessible clickable status tile for a single worker slot."""

    clicked = Signal(int)

    def __init__(self, worker_id: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.worker_id = worker_id
        self._plan_number: str | None = None
        self._stage = "Idle"
        self._percent: int | None = None
        self._started_at: datetime | None = None
        self._selected: bool = False

        self.setObjectName("workerCard")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setMinimumWidth(180)
        self.setMaximumWidth(260)
        self.setFixedHeight(56)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(f"Worker {worker_id} status tile")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(3)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(6)

        self.title_label = _ElidingLabel(f"W{worker_id}", self)
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header_row.addWidget(self.title_label, 1)

        self.elapsed_label = QLabel("--:--", self)
        self.elapsed_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.elapsed_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        header_row.addWidget(self.elapsed_label)
        layout.addLayout(header_row)

        self.status_label = _ElidingLabel("Idle", self)
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(self.status_label)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setFixedHeight(6)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setAccessibleName(f"Worker {worker_id} progress")
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self._update_tooltips()
        self.refresh_theme()

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.worker_id)
        super().mousePressEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.clicked.emit(self.worker_id)
            event.accept()
            return
        super().keyPressEvent(event)

    def set_selected(self, selected: bool) -> None:
        if selected == self._selected:
            return
        self._selected = selected
        self._update_tooltips()
        self.refresh_theme()

    def set_status(self, plan_number: str | None, status_text: str) -> None:
        plan_changed = plan_number != self._plan_number
        active = plan_number is not None
        active_changed = active != (self._plan_number is not None)
        if plan_changed:
            self._plan_number = plan_number
            self._percent = None
            self._started_at = datetime.now() if active else None
            self.elapsed_label.setText(format_duration(0.0) if active else "--:--")
        if active_changed:
            self.refresh_theme()

        if plan_number is None:
            self.title_label.setText(f"W{self.worker_id}")
            self._stage = status_text or "Idle"
            self.status_label.setText(self._stage)
            self._set_bar_value(0)
            self._update_tooltips()
            return

        tag = plan_number if plan_number.startswith("p") else f"p{plan_number}"
        self.title_label.setText(f"W{self.worker_id}: {tag}")
        stage = status_text.removeprefix(f"{tag}: ") or "Running"
        suffix = _TRAILING_PERCENT_SUFFIX_RE.search(stage)
        if suffix:
            self.set_progress(stage[: suffix.start()], float(suffix[1]))
        elif plan_changed or stage != self._stage:
            self.set_progress(stage, None)

    @property
    def paused(self) -> bool:
        return self._plan_number is not None and self._stage in PAUSED_STAGES

    def set_progress(self, stage: str, percent: float | None) -> None:
        was_paused = self.paused
        self._stage = stage or self._stage
        pause_status = self._stage in PAUSE_STAGES
        if not pause_status or percent is not None:
            self._percent = None if percent is None else max(0, min(100, round(percent)))
        suffix = "" if self._percent is None else f" ({self._percent}%)"
        self.status_label.setText(f"{self._stage}{suffix}")
        self._set_bar_value((self._percent or 0) if pause_status else self._percent)
        if was_paused != self.paused:
            self.refresh_theme()
        self._update_tooltips()

    def _set_bar_value(self, value: int | None) -> None:
        maximum = 0 if value is None else 100
        if self.progress_bar.maximum() != maximum:
            self.progress_bar.setRange(0, maximum)
        if value is not None:
            self.progress_bar.setValue(value)

    def tick(self) -> None:
        if self._started_at is not None and self._plan_number is not None:
            secs = (datetime.now() - self._started_at).total_seconds()
            self.elapsed_label.setText(format_duration(secs))

    def reset_idle(self) -> None:
        self.set_status(None, "Idle")

    def _update_tooltips(self) -> None:
        stage_text = self.status_label.text()
        if self._plan_number is not None:
            tag = (
                self._plan_number
                if self._plan_number.startswith("p")
                else f"p{self._plan_number}"
            )
            header = f"Worker W{self.worker_id} · {tag}"
        else:
            header = f"Worker W{self.worker_id}"

        action = (
            f"Click to clear the Worker W{self.worker_id} filter"
            if self._selected
            else f"Click to filter plans and logs to Worker W{self.worker_id}"
        )
        full_tip = f"{header} — {stage_text}\n{action}"
        self.setToolTip(full_tip)
        self.status_label.setToolTip(stage_text)
        self.title_label.setToolTip(header)
        self.progress_bar.setAccessibleDescription(stage_text)
        state_desc = "filtered" if self._selected else ("assigned" if self._plan_number else "idle")
        self.setAccessibleDescription(f"{header}, {stage_text}, {state_desc}")

    def refresh_theme(self) -> None:
        t = tokens()
        if self._selected:
            bg = t.accent_soft
            hover_bg = t.accent_selection
            border = t.accent
            hover_border = t.accent_hover
            border_width = 2
            pad = 0
            title_fg = t.accent_ink
            status_fg = t.ink_secondary
            elapsed_fg = t.accent_ink
        elif self._plan_number is not None:
            bg = t.surface
            hover_bg = t.surface_hover
            border = t.control_border
            hover_border = t.accent
            border_width = 1
            pad = 1
            title_fg = t.ink
            status_fg = t.muted
            elapsed_fg = t.muted
        else:
            bg = t.surface_subtle
            hover_bg = t.surface
            border = t.control_border
            hover_border = t.accent
            border_width = 1
            pad = 1
            title_fg = t.muted
            status_fg = t.muted
            elapsed_fg = t.muted

        chunk_bg = t.accent
        if self.paused:
            status_fg = t.notice_fg
            chunk_bg = t.notice_fg

        self.setStyleSheet(
            f"QFrame#workerCard {{"
            f" background-color: {bg};"
            f" border: {border_width}px solid {border};"
            f" border-radius: 8px;"
            f" padding: {pad}px;"
            f"}}"
            f"QFrame#workerCard:hover {{"
            f" background-color: {hover_bg};"
            f" border-color: {hover_border};"
            f"}}"
            f"QFrame#workerCard:focus {{"
            f" border: 2px solid {t.ink if self._selected else t.accent};"
            f" padding: 0px;"
            f"}}"
        )
        self.title_label.setStyleSheet(
            f"color: {title_fg}; font-size: 13px; font-weight: 600; background: transparent;"
        )
        self.elapsed_label.setStyleSheet(
            f"color: {elapsed_fg}; font-size: 11px; font-weight: 500; background: transparent;"
        )
        self.status_label.setStyleSheet(
            f"color: {status_fg}; font-size: 11px; font-weight: 400; background: transparent;"
        )
        self.progress_bar.setStyleSheet(
            f"QProgressBar {{"
            f" background-color: {t.track};"
            f" border: 1px solid {t.control_border};"
            f" border-radius: 3px;"
            f" min-height: 6px;"
            f" max-height: 6px;"
            f"}}"
            f"QProgressBar::chunk {{"
            f" background-color: {chunk_bg};"
            f" border-radius: 2px;"
            f"}}"
        )


class WorkerStrip(QWidget):
    """Compact horizontal scrollable strip showing live per-worker slot tiles."""

    worker_selected = Signal(object)  # int | None

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._cards: dict[int, WorkerCard] = {}
        self._selected_worker: int | None = None

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)

        header = QHBoxLayout()
        header.setContentsMargins(2, 0, 2, 0)
        header.setSpacing(8)

        self.heading_label = QLabel("Workers", self)
        self.heading_label.setObjectName("fieldLabel")
        header.addWidget(self.heading_label)

        self.summary_label = QLabel("2 slots ready", self)
        self.summary_label.setObjectName("small")
        self.summary_label.setToolTip("Click any worker tile to filter plans and the run log.")
        header.addWidget(self.summary_label)
        header.addStretch(1)
        outer.addLayout(header)

        self._scroll = QScrollArea(self)
        self._scroll.setAccessibleName("Worker status tiles")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setFixedHeight(60)
        self._scroll.horizontalScrollBar().rangeChanged.connect(self._sync_scroll_height)

        self._container = QWidget(self._scroll)
        self._container.setStyleSheet("background: transparent;")
        self._cards_layout = QHBoxLayout(self._container)
        self._cards_layout.setContentsMargins(0, 1, 0, 1)
        self._cards_layout.setSpacing(8)
        self._cards_layout.addStretch(0)

        self._scroll.setWidget(self._container)
        outer.addWidget(self._scroll)

        self.refresh_theme()
        self.set_worker_count(2)

    def refresh_theme(self) -> None:
        """Restyle the strip and existing cards without changing worker state."""
        t = tokens()
        self.heading_label.setStyleSheet(
            f"color: {t.ink}; font-size: 12px; font-weight: 600;"
        )
        self.summary_label.setStyleSheet(f"color: {t.muted}; font-size: 12px;")
        for card in self._cards.values():
            card.refresh_theme()

    def set_worker_count(self, count: int) -> None:
        """Ensure exactly 1..count worker cards exist and are reset to idle."""
        count = max(1, count)
        removed = False
        for worker_id in list(self._cards):
            if worker_id > count:
                card = self._cards.pop(worker_id)
                self._cards_layout.removeWidget(card)
                card.hide()
                card.setParent(None)
                card.deleteLater()
                removed = True
        if self._selected_worker is not None and self._selected_worker > count:
            self.clear_selection()

        for worker_id in range(1, count + 1):
            if worker_id not in self._cards:
                card = WorkerCard(worker_id, self._container)
                card.clicked.connect(self._on_card_clicked)
                # Insert before trailing spacer with equal stretch up to max width.
                self._cards_layout.insertWidget(self._cards_layout.count() - 1, card, 1)
                self._cards[worker_id] = card

        if removed:
            self._cards_layout.invalidate()
            self._container.updateGeometry()
        self._update_summary()

    def reset_all(self) -> None:
        for card in self._cards.values():
            card.reset_idle()
        self.clear_selection()
        self._update_summary()

    def clear_selection(self) -> None:
        self._set_selected_worker(None)

    def apply_worker_event(self, event: WorkerStatusEvent) -> None:
        card = self._ensure_card(event.worker_id)
        card.set_status(event.plan_number, event.status_text)
        self._update_summary()

    def apply_progress_event(self, event: PlanProgressEvent) -> None:
        card = self._ensure_card(event.worker_id)
        if card._plan_number != event.plan_number:
            card.set_status(event.plan_number, event.stage or "Running")
        card.set_progress(event.stage, event.percent)
        self._update_summary()

    def clear_plan(self, plan_number: str, worker_id: int | None) -> None:
        card = self._cards.get(worker_id) if worker_id is not None else None
        if card is not None and card._plan_number == plan_number:
            card.reset_idle()
            self._update_summary()

    def tick(self) -> None:
        for card in self._cards.values():
            card.tick()

    def worker_ids(self) -> list[int]:
        return sorted(self._cards)

    def _ensure_card(self, worker_id: int) -> WorkerCard:
        if worker_id not in self._cards:
            self.set_worker_count(max(worker_id, len(self._cards)))
        return self._cards[worker_id]

    def _on_card_clicked(self, worker_id: int) -> None:
        self._set_selected_worker(None if self._selected_worker == worker_id else worker_id)

    def _set_selected_worker(self, worker_id: int | None) -> None:
        if worker_id == self._selected_worker:
            return
        self._selected_worker = worker_id
        for wid, card in self._cards.items():
            card.set_selected(wid == self._selected_worker)
        self._update_summary()
        self.worker_selected.emit(self._selected_worker)

    def _sync_scroll_height(self, _minimum: int, maximum: int) -> None:
        # Reserve room for the thin horizontal scrollbar only when overflowing.
        self._scroll.setFixedHeight(72 if maximum > 0 else 60)

    def _update_summary(self) -> None:
        total = len(self._cards)
        active = sum(1 for card in self._cards.values() if card._plan_number is not None)
        slot_word = "slot" if total == 1 else "slots"
        base = f"{total} {slot_word} ready" if active == 0 else f"{active} / {total} active"
        paused = sum(card.paused for card in self._cards.values())
        if paused:
            base += f" · {paused} paused"
        if self._selected_worker is not None:
            self.summary_label.setText(f"{base} · Filtering W{self._selected_worker}")
        else:
            self.summary_label.setText(base)
