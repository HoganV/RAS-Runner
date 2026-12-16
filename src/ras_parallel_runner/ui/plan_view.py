"""Staged presentation layer for the HEC-RAS plan QTableView.

Configures column visibility, adaptive sizing, typography, semantic cell
delegates, and header presentation for the three table stages:

- ``'plans'``: Plan selection (checkbox + ID), Title, Geometry, Flow, Type,
  and friendly Existing Results status.
- ``'monitor'``: Plan ID, Title, State, thin-track Progress with ETA /
  indeterminate stage support, and Elapsed time.
- ``'results'``: Plan ID, Title, State, Elapsed time, and QA severity details.

Models, proxy filters, and host signals are never modified or replaced.
"""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic
from typing import Final

from PySide6.QtCore import (
    QAbstractProxyModel,
    QEvent,
    QModelIndex,
    QPersistentModelIndex,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QRegion,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHeaderView,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QWidget,
)

from ras_parallel_runner.models import ExistingResultStatus, PlanJob, PlanState
from ras_parallel_runner.ui.engine_adapter import PAUSE_STAGES, PAUSED_STAGE, RESUMING_STAGE
from ras_parallel_runner.ui.formatting import (
    format_duration,
    is_active_state,
    state_display_label,
)
from ras_parallel_runner.ui.plan_table_model import PROGRESS_DATA_ROLE, PlanTableModel

# ---------------------------------------------------------------------------
# Palette & geometry constants (aligned with ui.design light canvas tokens)
# ---------------------------------------------------------------------------
_SURFACE: Final[str] = "#FFFFFF"
_HEADER_BG: Final[str] = "#F8FAFC"
_HEADER_HOVER_BG: Final[str] = "#EEF3F7"
_SELECTED_BG: Final[str] = "#E5F5F2"
_SELECTED_INACTIVE_BG: Final[str] = "#EEF6F5"
_SELECTED_INACTIVE_BAR: Final[str] = "#8FC5C0"
_SELECTED_DIVIDER: Final[str] = "#CBEBE6"

_BORDER: Final[str] = "#DCE5EB"
_DIVIDER: Final[str] = "#E6EDF2"
_CHECKBOX_BORDER: Final[str] = "#B3C5D2"
_CHECKBOX_DISABLED_BG: Final[str] = "#EDF2F6"
_CHECKBOX_DISABLED_BORDER: Final[str] = "#D2DFE7"
_CHECKBOX_DISABLED_FILL: Final[str] = "#B4CECB"

_INK: Final[str] = "#142D43"
_INK_SECONDARY: Final[str] = "#2A455B"
_INK_UNSELECTED: Final[str] = "#3D5566"
_MUTED: Final[str] = "#526B7B"
_SUBTLE: Final[str] = "#7A91A0"

_TEAL: Final[str] = "#00766F"
_TEAL_HOVER: Final[str] = "#00635D"
_TEAL_INK: Final[str] = "#005A54"
_TEAL_HALO: Final[str] = "#CBEBE6"
_TEAL_SOFT: Final[str] = "#6AB8B2"
_TRACK_BG: Final[str] = "#E3ECEF"

_SUCCESS_FG: Final[str] = "#0A6B49"
_SUCCESS_DOT: Final[str] = "#12805C"
_WARN_FG: Final[str] = "#8A5200"
_WARN_DOT: Final[str] = "#D9820B"
_DANGER_FG: Final[str] = "#B42318"
_DANGER_DOT: Final[str] = "#D92D20"
_NEUTRAL_DOT: Final[str] = "#94A7B5"
_HOLLOW_DOT: Final[str] = "#9BB0BE"

_FONT_FAMILY: Final[str] = "Segoe UI"
_MONO_FAMILY: Final[str] = "Consolas"

_ROW_HEIGHT: Final[int] = 43
_HEADER_HEIGHT: Final[int] = 36
_CHECKBOX_SIZE: Final[int] = 16
_FIRST_COL_PAD: Final[int] = 14
_CELL_PAD_X: Final[int] = 12
_DOT_SIZE: Final[float] = 7.0

_VALID_STAGES: Final[frozenset[str]] = frozenset({"plans", "monitor", "results"})
_STAGE_PROP: Final[str] = "_plan_view_stage"

_TABLE_QSS: Final[str] = f"""
QTableView {{
    background-color: {_SURFACE};
    color: {_INK};
    border: 1px solid {_BORDER};
    border-radius: 8px;
    selection-background-color: {_SELECTED_BG};
    selection-color: {_INK};
    outline: 0;
}}
QTableView::item {{
    border: none;
    padding: 0px;
}}
QTableView::item:selected {{
    background-color: {_SELECTED_BG};
    color: {_INK};
}}
QTableView::item:selected:!active {{
    background-color: {_SELECTED_INACTIVE_BG};
    color: {_INK};
}}
"""


@dataclass(frozen=True)
class _ColumnSpec:
    column: int
    header: str
    width: int
    stretch: bool = False
    right_align: bool = False


_STAGE_COLUMNS: Final[dict[str, tuple[_ColumnSpec, ...]]] = {
    "plans": (
        _ColumnSpec(PlanTableModel.COL_PLAN, "Plan", 94),
        _ColumnSpec(PlanTableModel.COL_TITLE, "Title", 280, stretch=True),
        _ColumnSpec(PlanTableModel.COL_GEOM, "Geometry", 86),
        _ColumnSpec(PlanTableModel.COL_FLOW, "Flow", 74),
        _ColumnSpec(PlanTableModel.COL_TYPE, "Type", 94),
        _ColumnSpec(PlanTableModel.COL_EXISTING, "Existing Results", 136),
    ),
    "monitor": (
        _ColumnSpec(PlanTableModel.COL_PLAN, "Plan", 70),
        _ColumnSpec(PlanTableModel.COL_TITLE, "Title", 240, stretch=True),
        _ColumnSpec(PlanTableModel.COL_STATUS, "State", 162),
        _ColumnSpec(PlanTableModel.COL_PROGRESS, "Progress", 228),
        _ColumnSpec(PlanTableModel.COL_ELAPSED, "Elapsed", 88, right_align=True),
    ),
    "results": (
        _ColumnSpec(PlanTableModel.COL_PLAN, "Plan", 70),
        _ColumnSpec(PlanTableModel.COL_TITLE, "Title", 224, stretch=True),
        _ColumnSpec(PlanTableModel.COL_STATUS, "State", 162),
        _ColumnSpec(PlanTableModel.COL_ELAPSED, "Elapsed", 88, right_align=True),
        _ColumnSpec(PlanTableModel.COL_QA, "QA Details", 252),
    ),
}

_HEADER_LABELS: Final[dict[int, str]] = {
    PlanTableModel.COL_PLAN: "Plan",
    PlanTableModel.COL_TITLE: "Title",
    PlanTableModel.COL_GEOM: "Geometry",
    PlanTableModel.COL_FLOW: "Flow",
    PlanTableModel.COL_TYPE: "Type",
    PlanTableModel.COL_EXISTING: "Existing Results",
    PlanTableModel.COL_STATUS: "State",
    PlanTableModel.COL_PROGRESS: "Progress",
    PlanTableModel.COL_ELAPSED: "Elapsed",
    PlanTableModel.COL_QA: "QA Details",
}

_EXISTING_FRIENDLY_BY_TEXT: Final[dict[str, tuple[str, str, str, bool]]] = {
    "missing": ("No results", _MUTED, _HOLLOW_DOT, True),
    "no results": ("No results", _MUTED, _HOLLOW_DOT, True),
    "complete": ("Current", _SUCCESS_FG, _SUCCESS_DOT, False),
    "current": ("Current", _SUCCESS_FG, _SUCCESS_DOT, False),
    "stale": ("Outdated", _WARN_FG, _WARN_DOT, False),
    "outdated": ("Outdated", _WARN_FG, _WARN_DOT, False),
    "incomplete": ("Incomplete", _WARN_FG, _WARN_DOT, False),
}

_EXISTING_FRIENDLY_BY_ENUM: Final[dict[ExistingResultStatus, tuple[str, str, str, bool]]] = {
    ExistingResultStatus.MISSING: ("No results", _MUTED, _HOLLOW_DOT, True),
    ExistingResultStatus.COMPLETE: ("Current", _SUCCESS_FG, _SUCCESS_DOT, False),
    ExistingResultStatus.STALE: ("Outdated", _WARN_FG, _WARN_DOT, False),
    ExistingResultStatus.INCOMPLETE: ("Incomplete", _WARN_FG, _WARN_DOT, False),
}


# ---------------------------------------------------------------------------
# Font & lookup helpers
# ---------------------------------------------------------------------------
def _make_font(
    pixel_size: int,
    weight: QFont.Weight = QFont.Weight.Normal,
    *,
    monospace: bool = False,
) -> QFont:
    font = QFont(_MONO_FAMILY if monospace else _FONT_FAMILY)
    font.setStyleHint(QFont.StyleHint.Monospace if monospace else QFont.StyleHint.SansSerif)
    font.setPixelSize(pixel_size)
    font.setWeight(weight)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    return font


def _job_for_index(index: QModelIndex | QPersistentModelIndex) -> PlanJob | None:
    model = index.model()
    if model is None:
        return None
    if isinstance(model, QAbstractProxyModel):
        src_index = model.mapToSource(index)
        src_model = model.sourceModel()
        if isinstance(src_model, PlanTableModel):
            return src_model.job_at(src_index.row())
        return None
    if isinstance(model, PlanTableModel):
        return model.job_at(index.row())
    return None


def _paint_cell_frame(
    painter: QPainter,
    option: QStyleOptionViewItem,
    index: QModelIndex | QPersistentModelIndex,
) -> None:
    """Paint crisp white/selected row fill, optional left focus bar, and bottom hairline."""
    rect = option.rect
    selected = bool(option.state & QStyle.StateFlag.State_Selected)
    active = bool(option.state & QStyle.StateFlag.State_Active)

    if selected:
        bg = QColor(_SELECTED_BG if active else _SELECTED_INACTIVE_BG)
    else:
        bg = QColor(_SURFACE)

    painter.fillRect(rect, bg)

    # Soft left accent bar on the leftmost visible column for selected rows
    if selected and index.column() == PlanTableModel.COL_PLAN:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        bar = QRectF(rect.left() + 1.0, rect.top() + 3.0, 3.0, max(0.0, rect.height() - 7.0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor(_TEAL if active else _SELECTED_INACTIVE_BAR)))
        painter.drawRoundedRect(bar, 1.5, 1.5)
        painter.restore()

    # Subtle hairline horizontal row divider (no vertical grid lines)
    divider_color = _SELECTED_DIVIDER if (selected and active) else _DIVIDER
    painter.fillRect(QRect(rect.left(), rect.bottom(), rect.width(), 1), QColor(divider_color))


def _draw_status_dot(
    painter: QPainter,
    cx: float,
    cy: float,
    color_hex: str,
    *,
    hollow: bool = False,
    halo_hex: str | None = None,
) -> None:
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    radius = _DOT_SIZE / 2.0
    center = QPointF(cx, cy)

    if halo_hex is not None:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor(halo_hex)))
        painter.drawEllipse(center, radius + 2.5, radius + 2.5)

    if hollow:
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(color_hex), 1.4))
        painter.drawEllipse(center, radius - 0.5, radius - 0.5)
    else:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor(color_hex)))
        painter.drawEllipse(center, radius, radius)
    painter.restore()


def _draw_checkbox(
    painter: QPainter,
    box_rect: QRect,
    *,
    checked: bool,
    enabled: bool,
    hovered: bool,
) -> None:
    box = QRectF(
        box_rect.left() + 0.6,
        box_rect.top() + 0.6,
        box_rect.width() - 1.2,
        box_rect.height() - 1.2,
    )
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    if checked:
        if not enabled:
            fill = QColor(_CHECKBOX_DISABLED_FILL)
        elif hovered:
            fill = QColor(_TEAL_HOVER)
        else:
            fill = QColor(_TEAL)
        painter.setBrush(QBrush(fill))
        painter.setPen(QPen(fill, 1.2))
        painter.drawRoundedRect(box, 4.0, 4.0)

        mark_pen = QPen(QColor(_SURFACE), 2.0)
        mark_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        mark_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(mark_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        path = QPainterPath()
        path.moveTo(box.left() + box.width() * 0.23, box.top() + box.height() * 0.53)
        path.lineTo(box.left() + box.width() * 0.43, box.top() + box.height() * 0.74)
        path.lineTo(box.left() + box.width() * 0.78, box.top() + box.height() * 0.30)
        painter.drawPath(path)
    else:
        fill = QColor(_SURFACE if enabled else _CHECKBOX_DISABLED_BG)
        if not enabled:
            border = QColor(_CHECKBOX_DISABLED_BORDER)
        elif hovered:
            border = QColor(_TEAL)
        else:
            border = QColor(_CHECKBOX_BORDER)
        painter.setBrush(QBrush(fill))
        painter.setPen(QPen(border, 1.3))
        painter.drawRoundedRect(box, 4.0, 4.0)

    painter.restore()


def _coerce_plan_state(value: object) -> PlanState | None:
    if isinstance(value, PlanState):
        return value
    if isinstance(value, str):
        try:
            return PlanState(value)
        except ValueError:
            return None
    return None


def _state_visuals(state: PlanState) -> tuple[str, str, bool, str | None, QFont.Weight]:
    """Return (text_color, dot_color, hollow, halo_color, font_weight) for a PlanState."""
    if is_active_state(state):
        return (_TEAL_INK, _TEAL, False, _TEAL_HALO, QFont.Weight.DemiBold)
    if state == PlanState.COMPLETED:
        return (_SUCCESS_FG, _SUCCESS_DOT, False, None, QFont.Weight.Medium)
    if state == PlanState.COMPLETED_WITH_WARNINGS:
        return (_WARN_FG, _WARN_DOT, False, None, QFont.Weight.Medium)
    if state == PlanState.FAILED:
        return (_DANGER_FG, _DANGER_DOT, False, None, QFont.Weight.DemiBold)
    if state == PlanState.SKIPPED:
        return (_MUTED, _SUCCESS_DOT, True, None, QFont.Weight.Normal)
    if state in {PlanState.QUEUED, PlanState.CANCELLED}:
        return (_MUTED, _NEUTRAL_DOT, False, None, QFont.Weight.Normal)
    return (_SUBTLE, _HOLLOW_DOT, True, None, QFont.Weight.Normal)


# ---------------------------------------------------------------------------
# Custom header view (meaningful labels, matching alignment, clean sort arrows)
# ---------------------------------------------------------------------------
class _PlanHeaderView(QHeaderView):
    """Flat, light-themed table header with column-matched alignment and teal sort arrows."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Orientation.Horizontal, parent)
        self._hovered_section: int = -1
        self._header_font = _make_font(12, QFont.Weight.DemiBold)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.setHighlightSections(False)
        self.setSectionsMovable(False)
        self.setStretchLastSection(False)
        self.setMinimumSectionSize(56)
        self.setFixedHeight(_HEADER_HEIGHT)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        idx = self.logicalIndexAt(int(event.position().x()))
        if idx != self._hovered_section:
            old = self._hovered_section
            self._hovered_section = idx
            if old >= 0:
                self.updateSection(old)
            if idx >= 0:
                self.updateSection(idx)
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802
        if self._hovered_section >= 0:
            old = self._hovered_section
            self._hovered_section = -1
            self.updateSection(old)
        super().leaveEvent(event)

    def paintSection(self, painter: QPainter, rect: QRect, logical_index: int) -> None:  # noqa: N802
        if not rect.isValid():
            return

        hovered = logical_index == self._hovered_section and self.sectionsClickable()
        sorted_here = (
            self.isSortIndicatorShown() and self.sortIndicatorSection() == logical_index
        )

        painter.save()
        painter.fillRect(rect, QColor(_HEADER_HOVER_BG if hovered else _HEADER_BG))
        painter.fillRect(QRect(rect.left(), rect.bottom(), rect.width(), 1), QColor(_BORDER))

        label = _HEADER_LABELS.get(logical_index)
        if label is None and self.model() is not None:
            raw = self.model().headerData(
                logical_index, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole
            )
            label = str(raw or "")
        label = label or ""

        painter.setFont(self._header_font)
        fm = QFontMetrics(self._header_font)
        text_color = _INK if (hovered or sorted_here) else _MUTED
        painter.setPen(QColor(text_color))

        right_align = logical_index == PlanTableModel.COL_ELAPSED
        left_pad = _FIRST_COL_PAD if logical_index == PlanTableModel.COL_PLAN else _CELL_PAD_X
        right_pad = _FIRST_COL_PAD if right_align else _CELL_PAD_X
        arrow_reserve = 14 if sorted_here else 0

        avail_w = max(8, rect.width() - left_pad - right_pad - arrow_reserve)
        elided = fm.elidedText(label, Qt.TextElideMode.ElideRight, avail_w)
        text_w = fm.horizontalAdvance(elided)

        if right_align:
            text_rect = QRect(
                rect.left() + left_pad + arrow_reserve,
                rect.top(),
                max(0, rect.width() - left_pad - right_pad - arrow_reserve),
                rect.height() - 1,
            )
            painter.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                elided,
            )
            arrow_cx = float(rect.right() - right_pad - text_w - 8)
        else:
            text_rect = QRect(
                rect.left() + left_pad,
                rect.top(),
                avail_w,
                rect.height() - 1,
            )
            painter.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                elided,
            )
            arrow_cx = float(rect.left() + left_pad + text_w + 8)

        if sorted_here and rect.width() >= left_pad + right_pad + 16:
            arrow_cy = rect.top() + (rect.height() - 1) / 2.0
            ascending = self.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
            self._draw_sort_chevron(painter, arrow_cx, arrow_cy, ascending)

        painter.restore()

    @staticmethod
    def _draw_sort_chevron(
        painter: QPainter, cx: float, cy: float, ascending: bool
    ) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(_TEAL), 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        hw, hh = 3.4, 2.0
        path = QPainterPath()
        if ascending:
            path.moveTo(cx - hw, cy + hh)
            path.lineTo(cx, cy - hh)
            path.lineTo(cx + hw, cy + hh)
        else:
            path.moveTo(cx - hw, cy - hh)
            path.lineTo(cx, cy + hh)
            path.lineTo(cx + hw, cy - hh)
        painter.drawPath(path)
        painter.restore()


# ---------------------------------------------------------------------------
# Primary cell delegate (Plan, Title, Geom, Flow, Type, Existing, State, Elapsed, QA)
# ---------------------------------------------------------------------------
class _PlanCellDelegate(QStyledItemDelegate):
    """Paints clean, stage-aware cells while overriding noisy hardcoded model brushes."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._stage: str = "plans"
        self._font_plan = _make_font(13, QFont.Weight.DemiBold)
        self._font_title_primary = _make_font(14, QFont.Weight.DemiBold)
        self._font_title_muted = _make_font(14, QFont.Weight.Medium)
        self._font_body = _make_font(13, QFont.Weight.Normal)
        self._font_body_med = _make_font(13, QFont.Weight.Medium)
        self._font_body_semi = _make_font(13, QFont.Weight.DemiBold)
        self._font_mono = _make_font(13, QFont.Weight.Normal, monospace=True)

    @property
    def stage(self) -> str:
        return self._stage

    def set_stage(self, stage: str) -> None:
        self._stage = stage

    def sizeHint(  # noqa: N802
        self,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> QSize:
        hint = super().sizeHint(option, index)
        return QSize(hint.width(), _ROW_HEIGHT)

    @staticmethod
    def _checkbox_rect(cell_rect: QRect) -> QRect:
        y = cell_rect.top() + (cell_rect.height() - _CHECKBOX_SIZE) // 2
        return QRect(cell_rect.left() + _FIRST_COL_PAD, y, _CHECKBOX_SIZE, _CHECKBOX_SIZE)

    def editorEvent(  # noqa: N802
        self,
        event: QEvent,
        model,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> bool:
        if index.column() != PlanTableModel.COL_PLAN:
            return super().editorEvent(event, model, option, index)

        if self._stage != "plans":
            # Never toggle checkboxes in monitor or results stages.
            return False

        flags = model.flags(index)
        checkable = bool(
            flags & Qt.ItemFlag.ItemIsEnabled and flags & Qt.ItemFlag.ItemIsUserCheckable
        )
        if not checkable:
            return False

        etype = event.type()
        if etype in {QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick}:
            if isinstance(event, QMouseEvent) and event.button() == Qt.MouseButton.LeftButton:
                hit_rect = self._checkbox_rect(option.rect).adjusted(-6, -6, 6, 6)
                if hit_rect.contains(event.position().toPoint()):
                    if etype == QEvent.Type.MouseButtonRelease:
                        current = index.data(Qt.ItemDataRole.CheckStateRole)
                        is_checked = current in {
                            Qt.CheckState.Checked,
                            Qt.CheckState.Checked.value,
                        }
                        target = (
                            Qt.CheckState.Unchecked if is_checked else Qt.CheckState.Checked
                        )
                        return bool(model.setData(index, target, Qt.ItemDataRole.CheckStateRole))
                    # Swallow double-click on the checkbox itself to avoid opening QA dialog.
                    return True
            return False

        if etype == QEvent.Type.KeyPress:
            return super().editorEvent(event, model, option, index)

        return False

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        painter.save()
        _paint_cell_frame(painter, option, index)

        col = index.column()
        job = _job_for_index(index)
        text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")

        if col == PlanTableModel.COL_PLAN:
            self._paint_plan(painter, option, index, text)
        elif col == PlanTableModel.COL_TITLE:
            self._paint_title(painter, option, job, text)
        elif col in {PlanTableModel.COL_GEOM, PlanTableModel.COL_FLOW}:
            self._paint_code_tag(painter, option, text)
        elif col == PlanTableModel.COL_TYPE:
            self._paint_simple_text(painter, option, text, self._font_body, _MUTED)
        elif col == PlanTableModel.COL_EXISTING:
            self._paint_existing(painter, option, job, text)
        elif col == PlanTableModel.COL_STATUS:
            self._paint_state(painter, option, job, text)
        elif col == PlanTableModel.COL_ELAPSED:
            self._paint_elapsed(painter, option, text)
        elif col == PlanTableModel.COL_QA:
            self._paint_qa(painter, option, job, text)
        else:
            self._paint_simple_text(painter, option, text, self._font_body, _INK)

        painter.restore()

    def _paint_plan(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
        text: str,
    ) -> None:
        rect = option.rect
        text_left = rect.left() + _FIRST_COL_PAD

        if self._stage == "plans":
            box = self._checkbox_rect(rect)
            raw_check = index.data(Qt.ItemDataRole.CheckStateRole)
            checked = raw_check in {Qt.CheckState.Checked, Qt.CheckState.Checked.value}
            flags = index.flags()
            enabled = bool(
                (option.state & QStyle.StateFlag.State_Enabled)
                and (flags & Qt.ItemFlag.ItemIsUserCheckable)
            )
            hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
            _draw_checkbox(painter, box, checked=checked, enabled=enabled, hovered=hovered)
            text_left = box.right() + 10

        text_rect = QRect(
            text_left, rect.top(), max(0, rect.right() - text_left - 8), rect.height()
        )
        painter.setFont(self._font_plan)
        painter.setPen(QColor(_INK))
        fm = QFontMetrics(self._font_plan)
        elided = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(0, text_rect.width()))
        painter.drawText(
            text_rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), elided
        )

    def _paint_title(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        job: PlanJob | None,
        text: str,
    ) -> None:
        if self._stage == "plans" and job is not None and not job.selected:
            font, color = self._font_title_muted, _INK_UNSELECTED
        elif (
            self._stage != "plans"
            and job is not None
            and job.state in {PlanState.SKIPPED, PlanState.PENDING}
        ):
            font, color = self._font_title_muted, _MUTED
        else:
            font, color = self._font_title_primary, _INK
        if (
            self._stage == "plans" and job is not None and not job.descriptor.is_steady
            and option.rect.width() > 208
        ):
            cores = job.descriptor.configured_cores
            label = f"{cores} cores" if cores else "All available"
            painter.setFont(self._font_body)
            painter.setPen(QColor(_MUTED if cores else _WARN_FG))
            label_width = QFontMetrics(self._font_body).horizontalAdvance(label) + _CELL_PAD_X
            painter.drawText(
                option.rect.adjusted(0, 0, -_CELL_PAD_X, 0),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                label,
            )
            option = QStyleOptionViewItem(option)
            option.rect = option.rect.adjusted(0, 0, -label_width, 0)
        self._paint_simple_text(painter, option, text, font, color)

    def _paint_code_tag(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        text: str,
    ) -> None:
        is_placeholder = text in {"", "--"}
        font = self._font_body if is_placeholder else self._font_body_med
        color = _SUBTLE if is_placeholder else _MUTED
        self._paint_simple_text(painter, option, text or "--", font, color)

    def _paint_existing(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        job: PlanJob | None,
        raw_text: str,
    ) -> None:
        if job is not None and job.descriptor.existing_status in _EXISTING_FRIENDLY_BY_ENUM:
            label, fg, dot_color, hollow = _EXISTING_FRIENDLY_BY_ENUM[
                job.descriptor.existing_status
            ]
        else:
            label, fg, dot_color, hollow = _EXISTING_FRIENDLY_BY_TEXT.get(
                raw_text.strip().lower(),
                (raw_text or "No results", _MUTED, _HOLLOW_DOT, True),
            )
        self._paint_dot_label(
            painter,
            option.rect,
            label,
            fg=fg,
            dot_color=dot_color,
            hollow=hollow,
            halo_color=None,
            font=self._font_body_med if not hollow else self._font_body,
        )

    def _paint_state(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        job: PlanJob | None,
        raw_text: str,
    ) -> None:
        rect = option.rect
        if job is not None:
            fg, dot_color, hollow, halo_color, weight = _state_visuals(job.state)
            main_label = state_display_label(job.state)
            if job.state is PlanState.RUNNING and job.stage in {PAUSED_STAGE, RESUMING_STAGE}:
                main_label = job.stage
                if job.stage == PAUSED_STAGE:
                    fg, dot_color, halo_color = _WARN_FG, _WARN_DOT, None
            worker_suffix = (
                f" · W{job.worker_id}"
                if job.worker_id is not None and is_active_state(job.state)
                else ""
            )
        else:
            fg, dot_color, hollow, halo_color, weight = (
                _MUTED,
                _NEUTRAL_DOT,
                False,
                None,
                QFont.Weight.Normal,
            )
            main_label = raw_text
            worker_suffix = ""

        font = (
            self._font_body_semi
            if weight == QFont.Weight.DemiBold
            else (self._font_body_med if weight == QFont.Weight.Medium else self._font_body)
        )

        dot_cx = rect.left() + _CELL_PAD_X + _DOT_SIZE / 2.0 + 1.0
        dot_cy = rect.top() + rect.height() / 2.0
        _draw_status_dot(painter, dot_cx, dot_cy, dot_color, hollow=hollow, halo_hex=halo_color)

        text_left = int(dot_cx + _DOT_SIZE / 2.0 + 9)
        avail_w = max(0, rect.right() - text_left - _CELL_PAD_X)
        if avail_w <= 0:
            return

        fm_main = QFontMetrics(font)
        if worker_suffix:
            fm_sub = QFontMetrics(self._font_body)
            suffix_w = fm_sub.horizontalAdvance(worker_suffix)
            main_w = fm_main.horizontalAdvance(main_label)
            if main_w + suffix_w <= avail_w:
                painter.setFont(font)
                painter.setPen(QColor(fg))
                painter.drawText(
                    QRect(text_left, rect.top(), main_w + 2, rect.height()),
                    int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                    main_label,
                )
                painter.setFont(self._font_body)
                painter.setPen(QColor(_MUTED))
                painter.drawText(
                    QRect(text_left + main_w, rect.top(), avail_w - main_w, rect.height()),
                    int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                    worker_suffix,
                )
                return
            combined = f"{main_label}{worker_suffix}"
        else:
            combined = main_label

        painter.setFont(font)
        painter.setPen(QColor(fg))
        elided = fm_main.elidedText(combined, Qt.TextElideMode.ElideRight, avail_w)
        painter.drawText(
            QRect(text_left, rect.top(), avail_w, rect.height()),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            elided,
        )

    def _paint_elapsed(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        text: str,
    ) -> None:
        rect = option.rect.adjusted(_CELL_PAD_X, 0, -_FIRST_COL_PAD, 0)
        is_placeholder = text in {"", "--", "--:--"}
        painter.setFont(self._font_mono)
        painter.setPen(QColor(_SUBTLE if is_placeholder else _INK_SECONDARY))
        fm = QFontMetrics(self._font_mono)
        elided = fm.elidedText(text or "--:--", Qt.TextElideMode.ElideRight, max(0, rect.width()))
        painter.drawText(
            rect, int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter), elided
        )

    def _paint_qa(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        job: PlanJob | None,
        text: str,
    ) -> None:
        state = job.state if job is not None else None
        if state == PlanState.COMPLETED:
            font, color = self._font_body_med, _SUCCESS_FG
        elif state == PlanState.COMPLETED_WITH_WARNINGS:
            font, color = self._font_body_med, _WARN_FG
        elif state == PlanState.FAILED:
            font, color = self._font_body_semi, _DANGER_FG
        elif state in {PlanState.SKIPPED, PlanState.CANCELLED}:
            font, color = self._font_body, _MUTED
        else:
            lower = text.strip().lower()
            if lower == "ok":
                font, color = self._font_body_med, _SUCCESS_FG
            elif lower.startswith("failed"):
                font, color = self._font_body_semi, _DANGER_FG
            elif lower and lower != "--":
                font, color = self._font_body_med, _WARN_FG
            else:
                font, color = self._font_body, _SUBTLE
        self._paint_simple_text(painter, option, text or "--", font, color)

    @staticmethod
    def _paint_simple_text(
        painter: QPainter,
        option: QStyleOptionViewItem,
        text: str,
        font: QFont,
        color_hex: str,
    ) -> None:
        rect = option.rect.adjusted(_CELL_PAD_X, 0, -_CELL_PAD_X, 0)
        painter.setFont(font)
        painter.setPen(QColor(color_hex))
        fm = QFontMetrics(font)
        elided = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(0, rect.width()))
        painter.drawText(
            rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), elided
        )

    @staticmethod
    def _paint_dot_label(
        painter: QPainter,
        rect: QRect,
        label: str,
        *,
        fg: str,
        dot_color: str,
        hollow: bool,
        halo_color: str | None,
        font: QFont,
    ) -> None:
        dot_cx = rect.left() + _CELL_PAD_X + _DOT_SIZE / 2.0 + 1.0
        dot_cy = rect.top() + rect.height() / 2.0
        _draw_status_dot(painter, dot_cx, dot_cy, dot_color, hollow=hollow, halo_hex=halo_color)

        text_left = int(dot_cx + _DOT_SIZE / 2.0 + 9)
        avail_w = max(0, rect.right() - text_left - _CELL_PAD_X)
        painter.setFont(font)
        painter.setPen(QColor(fg))
        fm = QFontMetrics(font)
        elided = fm.elidedText(label, Qt.TextElideMode.ElideRight, avail_w)
        painter.drawText(
            QRect(text_left, rect.top(), avail_w, rect.height()),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            elided,
        )


# ---------------------------------------------------------------------------
# Progress column delegate (thin teal track + percentage/ETA + indeterminate)
# ---------------------------------------------------------------------------
class _ProgressDelegate(QStyledItemDelegate):
    """Paints a refined thin progress track with percentage, ETA, and indeterminate stages."""

    def __init__(self, table: QTableView) -> None:
        super().__init__(table)
        self._table = table
        self._viewport = table.viewport()
        self._monitoring = False
        self._animation_timer = QTimer(self)
        self._animation_timer.setInterval(45)
        self._animation_timer.timeout.connect(self._update_animation)
        self._viewport.installEventFilter(self)
        self._font_primary = _make_font(13, QFont.Weight.DemiBold)
        self._font_medium = _make_font(13, QFont.Weight.Medium)
        self._font_secondary = _make_font(12, QFont.Weight.Normal)

    def set_monitoring(self, enabled: bool) -> None:
        self._monitoring = enabled
        if not enabled:
            self._animation_timer.stop()

    def eventFilter(self, watched, event: QEvent) -> bool:  # noqa: N802
        if watched is self._viewport:
            if event.type() == QEvent.Type.Hide:
                self._animation_timer.stop()
            return False
        return super().eventFilter(watched, event)

    def _update_animation(self) -> None:
        table = self._table
        viewport = table.viewport()
        column = PlanTableModel.COL_PROGRESS
        model = table.model()
        dirty = QRegion()
        if (
            self._monitoring
            and viewport.isVisible()
            and viewport.updatesEnabled()
            and not table.isColumnHidden(column)
            and model is not None
        ):
            bounds = viewport.rect()
            x = table.columnViewportPosition(column)
            width = table.columnWidth(column)
            if x <= bounds.right() and x + width > bounds.left():
                # Walk only the rows intersecting the viewport, in their current view order.
                y = bounds.top()
                while y <= bounds.bottom():
                    row = table.rowAt(y)
                    if row < 0:
                        break
                    index = model.index(row, column, table.rootIndex())
                    cell = QRect(x, table.rowViewportPosition(row), width, table.rowHeight(row))
                    y = cell.bottom() + 1
                    payload = index.data(PROGRESS_DATA_ROLE)
                    if (
                        isinstance(payload, dict)
                        and payload.get("percent") is None
                        and payload.get("stage") not in PAUSE_STAGES
                    ):
                        state = _coerce_plan_state(payload.get("state"))
                        if state is not None and is_active_state(state):
                            dirty += cell.intersected(bounds)

        if dirty.isEmpty():
            self._animation_timer.stop()
        else:
            viewport.update(dirty)

    def sizeHint(  # noqa: N802
        self,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> QSize:
        hint = super().sizeHint(option, index)
        return QSize(hint.width(), _ROW_HEIGHT)

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        painter.save()
        _paint_cell_frame(painter, option, index)

        payload = index.data(PROGRESS_DATA_ROLE)
        if not isinstance(payload, dict):
            fallback = str(index.data(Qt.ItemDataRole.DisplayRole) or "--")
            self._paint_centered_label(painter, option.rect, fallback, _SUBTLE)
            painter.restore()
            return

        state = _coerce_plan_state(payload.get("state"))
        percent: float | None = payload.get("percent")
        stage_text = str(payload.get("stage") or "").strip()
        eta_seconds: float | None = payload.get("eta_seconds")
        eta_label = (
            f"ETA {format_duration(eta_seconds)}"
            if eta_seconds is not None and eta_seconds > 0
            else ""
        )

        if state is PlanState.RUNNING and stage_text in PAUSE_STAGES:
            clamped = max(0.0, min(100.0, float(percent or 0.0)))
            self._paint_bar_layout(
                painter,
                option.rect,
                left_text=stage_text,
                right_text="" if percent is None else f"{int(round(clamped))}%",
                left_color=_WARN_FG,
                left_font=self._font_medium,
                fill_fraction=clamped / 100.0,
                fill_color=_WARN_DOT,
            )
        elif state is not None and is_active_state(state) and percent is None:
            label = stage_text or f"{state_display_label(state)}..."
            if state == PlanState.PREPROCESSING and stage_text in {"", "GeomPre"}:
                label = "Geometry Preprocessor"
            self._paint_bar_layout(
                painter,
                option.rect,
                left_text=label,
                right_text=eta_label,
                left_color=_TEAL_INK,
                left_font=self._font_medium,
                fill_fraction=0.0,
                fill_color=_TEAL,
                indeterminate=True,
            )
            viewport = self._table.viewport()
            if (
                self._monitoring
                and not self._animation_timer.isActive()
                and viewport.isVisible()
                and viewport.updatesEnabled()
                and option.rect.intersects(viewport.rect())
            ):
                # Normal view paints (including scrolls and model changes) restart activity.
                self._animation_timer.start()
        elif state is None:
            fallback = str(index.data(Qt.ItemDataRole.DisplayRole) or "--")
            self._paint_centered_label(painter, option.rect, fallback, _MUTED)
        elif state == PlanState.PENDING:
            self._paint_centered_label(painter, option.rect, "--", _SUBTLE)
        elif state == PlanState.QUEUED:
            self._paint_centered_label(painter, option.rect, "Queued", _SUBTLE)
        elif state == PlanState.SKIPPED:
            self._paint_centered_label(painter, option.rect, "Current", _MUTED)
        elif state in {PlanState.COMPLETED, PlanState.COMPLETED_WITH_WARNINGS}:
            is_clean = state == PlanState.COMPLETED
            color = _SUCCESS_FG if is_clean else _WARN_FG
            bar_color = _SUCCESS_DOT if is_clean else _WARN_DOT
            self._paint_bar_layout(
                painter,
                option.rect,
                left_text="100%",
                right_text="",
                left_color=color,
                left_font=self._font_medium,
                fill_fraction=1.0,
                fill_color=bar_color,
            )
        elif state in {PlanState.FAILED, PlanState.CANCELLED}:
            is_failed = state == PlanState.FAILED
            fg = _DANGER_FG if is_failed else _MUTED
            bar_color = _DANGER_DOT if is_failed else _NEUTRAL_DOT
            if percent is not None and percent > 0:
                clamped = max(0.0, min(100.0, float(percent)))
                self._paint_bar_layout(
                    painter,
                    option.rect,
                    left_text=f"{int(round(clamped))}%",
                    right_text="Stopped" if is_failed else "Cancelled",
                    left_color=fg,
                    left_font=self._font_medium,
                    fill_fraction=clamped / 100.0,
                    fill_color=bar_color,
                )
            else:
                self._paint_centered_label(
                    painter, option.rect, state_display_label(state), fg
                )
        elif is_active_state(state) and percent is not None:
            clamped = max(0.0, min(100.0, float(percent)))
            is_geometry = (
                state == PlanState.PREPROCESSING or stage_text.casefold() == "geometry preprocessor"
            )
            state_name = state_display_label(state).lower()
            extra_stage = (
                stage_text
                if stage_text and stage_text.lower() not in {state_name, "running"}
                else ""
            )
            self._paint_bar_layout(
                painter,
                option.rect,
                left_text=f"{'Geometry ' if is_geometry else ''}{int(round(clamped))}%",
                right_text=eta_label if is_geometry else eta_label or extra_stage,
                left_color=_INK,
                left_font=self._font_primary,
                fill_fraction=clamped / 100.0,
                fill_color=_TEAL,
            )
        else:
            fallback = str(index.data(Qt.ItemDataRole.DisplayRole) or "--")
            self._paint_centered_label(painter, option.rect, fallback, _MUTED)

        painter.restore()

    def _paint_centered_label(
        self, painter: QPainter, rect: QRect, text: str, color_hex: str
    ) -> None:
        inner = rect.adjusted(_CELL_PAD_X, 0, -_CELL_PAD_X, 0)
        painter.setFont(self._font_secondary)
        painter.setPen(QColor(color_hex))
        fm = QFontMetrics(self._font_secondary)
        elided = fm.elidedText(text, Qt.TextElideMode.ElideRight, max(0, inner.width()))
        painter.drawText(
            inner, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), elided
        )

    def _paint_bar_layout(
        self,
        painter: QPainter,
        rect: QRect,
        *,
        left_text: str,
        right_text: str,
        left_color: str,
        left_font: QFont,
        fill_fraction: float,
        fill_color: str,
        indeterminate: bool = False,
    ) -> None:
        inner_left = rect.left() + _CELL_PAD_X
        inner_w = max(16, rect.width() - 2 * _CELL_PAD_X)
        text_top = rect.top() + 7
        text_h = 18

        fm_left = QFontMetrics(left_font)
        fm_right = QFontMetrics(self._font_secondary)

        right_drawn = ""
        right_w = 0
        if right_text:
            left_natural = fm_left.horizontalAdvance(left_text)
            remaining = inner_w - left_natural - 8
            if remaining >= 32:
                right_drawn = fm_right.elidedText(
                    right_text, Qt.TextElideMode.ElideRight, remaining
                )
                right_w = fm_right.horizontalAdvance(right_drawn)

        left_avail = max(12, inner_w - (right_w + 8 if right_drawn else 0))
        left_elided = fm_left.elidedText(left_text, Qt.TextElideMode.ElideRight, left_avail)

        painter.setFont(left_font)
        painter.setPen(QColor(left_color))
        painter.drawText(
            QRect(inner_left, text_top, left_avail, text_h),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            left_elided,
        )

        if right_drawn:
            painter.setFont(self._font_secondary)
            painter.setPen(QColor(_MUTED))
            painter.drawText(
                QRect(inner_left + inner_w - right_w, text_top, right_w, text_h),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                right_drawn,
            )

        # Thin 4px progress track
        track_h = 4.0
        track_y = float(rect.bottom() - 11)
        track = QRectF(float(inner_left), track_y, float(inner_w), track_h)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor(_TRACK_BG)))
        painter.drawRoundedRect(track, 2.0, 2.0)

        if indeterminate:
            seg_w = min(inner_w, max(24.0, inner_w * 0.34))
            phase = monotonic() % 2.4 / 1.2
            seg_x = float(inner_left) + (inner_w - seg_w) * (1.0 - abs(phase - 1.0))
            seg = QRectF(seg_x, track_y, seg_w, track_h)
            grad = QLinearGradient(seg.left(), track_y, seg.right(), track_y)
            grad.setColorAt(0.0, QColor(_TEAL_SOFT))
            grad.setColorAt(0.25, QColor(_TEAL))
            grad.setColorAt(0.75, QColor(_TEAL))
            grad.setColorAt(1.0, QColor(_TEAL_SOFT))
            painter.setBrush(QBrush(grad))
            painter.drawRoundedRect(seg, 2.0, 2.0)
        elif fill_fraction > 0.0:
            fill_w = max(4.0, min(float(inner_w), float(inner_w) * fill_fraction))
            fill_rect = QRectF(float(inner_left), track_y, fill_w, track_h)
            painter.setBrush(QBrush(QColor(fill_color)))
            painter.drawRoundedRect(fill_rect, 2.0, 2.0)

        painter.restore()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def configure_plan_table(table: QTableView, stage: str) -> None:
    """Configure a plan ``QTableView`` for the given workflow stage.

    Idempotently applies column subset, adaptive widths, row geometry, clean
    light styling, and semantic delegates without modifying models, filters,
    or host signal connections.

    Parameters
    ----------
    table:
        Target ``QTableView`` backed by ``PlanTableModel`` or
        ``PlanFilterProxyModel``.
    stage:
        Workflow stage name: ``'plans'``, ``'monitor'``, or ``'results'``.
    """
    normalized = stage.strip().lower()
    if normalized not in _VALID_STAGES:
        allowed = ", ".join(sorted(_VALID_STAGES))
        raise ValueError(f"Unsupported plan table stage {stage!r}; expected one of: {allowed}")

    prev_stage = table.property(_STAGE_PROP)
    stage_changed = prev_stage != normalized

    # Preserve non-empty host objectName; provide sensible default otherwise.
    if not table.objectName():
        table.setObjectName("planTable")

    # View geometry & interaction defaults (preserve existing sorting/model/signals).
    table.setFrameShape(QFrame.Shape.NoFrame)
    table.setShowGrid(False)
    table.setAlternatingRowColors(False)
    table.setWordWrap(False)
    table.setTextElideMode(Qt.TextElideMode.ElideRight)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    table.setMouseTracking(True)
    table.viewport().setMouseTracking(True)

    if table.styleSheet() != _TABLE_QSS:
        table.setStyleSheet(_TABLE_QSS)

    # Consistent generous ~43px row height.
    v_header = table.verticalHeader()
    v_header.setVisible(False)
    v_header.setMinimumSectionSize(_ROW_HEIGHT)
    v_header.setDefaultSectionSize(_ROW_HEIGHT)
    v_header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)

    # Install custom horizontal header once while preserving sort state.
    h_header = table.horizontalHeader()
    if not isinstance(h_header, _PlanHeaderView):
        was_sorting = table.isSortingEnabled()
        prev_sort_col = h_header.sortIndicatorSection()
        prev_sort_order = h_header.sortIndicatorOrder()
        prev_sort_shown = h_header.isSortIndicatorShown()

        custom_header = _PlanHeaderView(table)
        table.setHorizontalHeader(custom_header)
        custom_header.setSectionsClickable(was_sorting)
        custom_header.setSortIndicatorShown(was_sorting or prev_sort_shown)
        if was_sorting and prev_sort_col >= 0:
            custom_header.blockSignals(True)
            custom_header.setSortIndicator(prev_sort_col, prev_sort_order)
            custom_header.blockSignals(False)
        h_header = custom_header
    else:
        if table.isSortingEnabled():
            h_header.setSectionsClickable(True)
            h_header.setSortIndicatorShown(True)

    # Install / update semantic delegates (idempotent across stage switches).
    cell_delegate = table.itemDelegate()
    if not isinstance(cell_delegate, _PlanCellDelegate):
        cell_delegate = _PlanCellDelegate(table)
        table.setItemDelegate(cell_delegate)
    cell_delegate.set_stage(normalized)

    progress_delegate = table.itemDelegateForColumn(PlanTableModel.COL_PROGRESS)
    if not isinstance(progress_delegate, _ProgressDelegate):
        progress_delegate = _ProgressDelegate(table)
        table.setItemDelegateForColumn(PlanTableModel.COL_PROGRESS, progress_delegate)
    progress_delegate.set_monitoring(normalized == "monitor")

    # Apply stage column subset, resize modes, and widths.
    model = table.model()
    col_count = model.columnCount() if model is not None else len(PlanTableModel.HEADERS)
    specs = _STAGE_COLUMNS[normalized]
    visible_by_col = {spec.column: spec for spec in specs}

    for col in range(col_count):
        spec = visible_by_col.get(col)
        if spec is None:
            table.setColumnHidden(col, True)
            continue
        table.setColumnHidden(col, False)
        mode = (
            QHeaderView.ResizeMode.Stretch
            if spec.stretch
            else QHeaderView.ResizeMode.Interactive
        )
        h_header.setSectionResizeMode(col, mode)
        if stage_changed and not spec.stretch:
            table.setColumnWidth(col, spec.width)

    table.setProperty(_STAGE_PROP, normalized)
    h_header.viewport().update()
    table.viewport().update()


__all__ = ["configure_plan_table"]
