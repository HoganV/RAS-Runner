"""Live per-worker status strip widget."""

from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.models import PlanProgressEvent, WorkerStatusEvent
from ras_parallel_runner.ui.formatting import format_duration
from ras_parallel_runner.ui.theme import current_theme


class WorkerCard(QFrame):
    """Compact clickable status card for a single worker slot."""

    clicked = Signal(int)

    def __init__(self, worker_id: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.worker_id = worker_id
        self._plan_number: str | None = None
        self._status_text: str = "Idle"
        self._started_at: datetime | None = None
        self._selected: bool = False

        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setMinimumWidth(185)
        self.setMaximumWidth(255)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(f"Worker {worker_id} status card")
        self.setToolTip(f"Click to filter logs to Worker W{worker_id}")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 5, 8, 5)
        layout.setSpacing(3)

        header_row = QHBoxLayout()
        header_row.setSpacing(6)

        self.title_label = QLabel(f"W{worker_id}: Idle", self)
        header_row.addWidget(self.title_label, 1)

        self.elapsed_label = QLabel("--:--", self)
        header_row.addWidget(self.elapsed_label)
        layout.addLayout(header_row)

        self.status_label = QLabel("Idle", self)
        self.status_label.setWordWrap(False)
        layout.addWidget(self.status_label)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setMaximumHeight(8)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        layout.addWidget(self.progress_bar)

        self._apply_style(active=False)

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.worker_id)
        super().mousePressEvent(event)

    def set_selected(self, selected: bool) -> None:
        self._selected = selected
        self._apply_style(active=self._plan_number is not None)

    def set_status(self, plan_number: str | None, status_text: str) -> None:
        if plan_number != self._plan_number:
            self._plan_number = plan_number
            self._started_at = datetime.now() if plan_number is not None else None
            if plan_number is None:
                self.progress_bar.setRange(0, 100)
                self.progress_bar.setValue(0)
                self.elapsed_label.setText("--:--")
        self._status_text = status_text or ("Idle" if plan_number is None else "Running")

        if plan_number is None:
            self.title_label.setText(f"W{self.worker_id}: Idle")
            self.status_label.setText(self._status_text)
            self._apply_style(active=False)
        else:
            tag = f"p{plan_number}" if not plan_number.startswith("p") else plan_number
            self.title_label.setText(f"W{self.worker_id}: {tag}")
            self.status_label.setText(self._status_text)
            self._apply_style(active=True)

    def set_progress(self, stage: str, percent: float | None) -> None:
        if stage:
            pct_suffix = f" ({int(round(percent))}%)" if percent is not None else ""
            self.status_label.setText(f"{stage}{pct_suffix}")
        if percent is None:
            self.progress_bar.setRange(0, 0)
        else:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(max(0, min(100, int(round(percent)))))

    def tick(self) -> None:
        if self._started_at is not None and self._plan_number is not None:
            secs = (datetime.now() - self._started_at).total_seconds()
            self.elapsed_label.setText(format_duration(secs))

    def reset_idle(self) -> None:
        self.set_status(None, "Idle")

    def _apply_style(self, *, active: bool) -> None:
        theme = current_theme(self)
        border = (
            theme.card_selected_border
            if self._selected
            else (theme.card_active_border if active else theme.card_idle_border)
        )
        bg = theme.card_active_bg if active else theme.card_idle_bg
        title_fg = theme.card_active_title if active else theme.card_idle_title
        status_fg = theme.card_active_status if active else theme.card_idle_status
        elapsed_fg = theme.card_active_elapsed if active else theme.card_idle_elapsed
        border_width = 2 if self._selected else 1
        self.setStyleSheet(
            f"WorkerCard {{ background-color: {bg}; border: {border_width}px solid {border}; "
            "border-radius: 5px; }"
        )
        self.title_label.setStyleSheet(f"font-weight: 600; color: {title_fg};")
        self.status_label.setStyleSheet(f"color: {status_fg}; font-size: 11px;")
        self.elapsed_label.setStyleSheet(f"color: {elapsed_fg}; font-size: 11px;")


class WorkerStrip(QWidget):
    """Horizontal scrollable strip showing live per-worker slot status cards."""

    worker_selected = Signal(object)  # int | None

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._cards: dict[int, WorkerCard] = {}
        self._selected_worker: int | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(3)

        header = QHBoxLayout()
        header.setContentsMargins(2, 0, 2, 0)
        self.heading_label = QLabel("Workers", self)
        self.heading_label.setStyleSheet("font-weight: 600;")
        header.addWidget(self.heading_label)

        theme = current_theme(self)
        self.summary_label = QLabel("Idle — configure workers and start a run", self)
        self.summary_label.setStyleSheet(f"color: {theme.text_muted}; font-size: 11px;")
        header.addWidget(self.summary_label)
        header.addStretch(1)
        outer.addLayout(header)

        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setFixedHeight(74)

        self._container = QWidget(self._scroll)
        self._cards_layout = QHBoxLayout(self._container)
        self._cards_layout.setContentsMargins(0, 2, 0, 2)
        self._cards_layout.setSpacing(8)
        self._cards_layout.addStretch(1)

        self._scroll.setWidget(self._container)
        outer.addWidget(self._scroll)

        self.set_worker_count(2)

    def set_worker_count(self, count: int) -> None:
        """Ensure exactly 1..count worker cards exist and are reset to idle."""
        count = max(1, count)
        for worker_id in list(self._cards):
            if worker_id > count:
                card = self._cards.pop(worker_id)
                self._cards_layout.removeWidget(card)
                card.deleteLater()
        if self._selected_worker is not None and self._selected_worker > count:
            self._selected_worker = None
            self.worker_selected.emit(None)

        for worker_id in range(1, count + 1):
            if worker_id not in self._cards:
                card = WorkerCard(worker_id, self._container)
                card.clicked.connect(self._on_card_clicked)
                # Insert before trailing stretch
                self._cards_layout.insertWidget(self._cards_layout.count() - 1, card)
                self._cards[worker_id] = card

        self._update_summary()

    def reset_all(self) -> None:
        for card in self._cards.values():
            card.reset_idle()
        self._update_summary()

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
        if self._selected_worker == worker_id:
            self._selected_worker = None
        else:
            self._selected_worker = worker_id
        for wid, card in self._cards.items():
            card.set_selected(wid == self._selected_worker)
        self.worker_selected.emit(self._selected_worker)

    def _update_summary(self) -> None:
        total = len(self._cards)
        active = sum(1 for card in self._cards.values() if card._plan_number is not None)
        if active == 0:
            self.summary_label.setText(f"{total} slot(s) ready (click a card to filter logs)")
        else:
            self.summary_label.setText(f"{active} / {total} active (click a card to filter logs)")
