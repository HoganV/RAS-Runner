"""Focused desktop workflow outer shell for RAS Parallel Runner.

Provides the compact masthead (brand, project switcher, HEC-RAS engine status,
and overflow menu), slim 4-step connected workflow stepper, cool body canvas
stack, and stage-managed footer bar.
"""

from __future__ import annotations

from pathlib import Path
from typing import Final

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QKeyEvent,
    QPainter,
    QPalette,
    QPen,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyleOptionButton,
    QStylePainter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ras_parallel_runner.ui.design import tokens
from ras_parallel_runner.ui.icons import icon

_VALID_STAGES: Final[tuple[str, ...]] = ("welcome", "plans", "setup", "monitor", "results")
_STEP_SPECS: Final[tuple[tuple[str, str], ...]] = (
    ("plans", "Plans"),
    ("setup", "Run setup"),
    ("monitor", "Monitor"),
    ("results", "Results"),
)
_STEP_INDEX: Final[dict[str, int]] = {step_id: idx for idx, (step_id, _) in enumerate(_STEP_SPECS)}
_NAVIGABLE_TARGETS: Final[dict[str, frozenset[str]]] = {
    "welcome": frozenset(),
    "plans": frozenset(),
    "setup": frozenset({"plans"}),
    "monitor": frozenset(),
    "results": frozenset({"plans", "setup"}),
}


class _PickerButton(QPushButton):
    """Quiet borderless masthead picker button with leading icon, label, and chevron."""

    _PAD_X = 10
    _ICON_SIZE = 16
    _CHEVRON_SIZE = 14
    _GAP_LEFT = 7
    _GAP_RIGHT = 6
    _HEIGHT = 34
    _TEXT_EXTRA_PX = 3
    _ELIDE_MODE: Qt.TextElideMode = Qt.TextElideMode.ElideNone
    _MIN_WIDTH: int | None = None
    _MAX_WIDTH: int | None = None
    _HORIZONTAL_POLICY: QSizePolicy.Policy = QSizePolicy.Policy.Fixed

    def __init__(self, parent: QWidget | None = None, *, accessible_name: str = "") -> None:
        super().__init__(parent)
        self.setObjectName("quiet")
        if accessible_name:
            self.setAccessibleName(accessible_name)
        self.setFixedHeight(self._HEIGHT)
        if self._MIN_WIDTH is not None:
            self.setMinimumWidth(self._MIN_WIDTH)
        if self._MAX_WIDTH is not None:
            self.setMaximumWidth(self._MAX_WIDTH)
        self.setSizePolicy(self._HORIZONTAL_POLICY, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setIconSize(QSize(self._ICON_SIZE, self._ICON_SIZE))

    def refresh_theme(self) -> None:
        self._chevron_icon = icon("chevron-down", color=tokens().muted, size=self._CHEVRON_SIZE)
        self.update()

    def _label_font(self) -> QFont:
        font = QFont(self.font())
        font.setWeight(QFont.Weight.Medium)
        return font

    def minimumSizeHint(self) -> QSize:
        return QSize(self._MIN_WIDTH, self._HEIGHT) if self._MIN_WIDTH else self.sizeHint()

    def sizeHint(self) -> QSize:
        fm = QFontMetrics(self._label_font())
        text = self.text()
        text_w = max(fm.horizontalAdvance(text), fm.boundingRect(text).width()) if text else 0
        icon_w = (self._ICON_SIZE + self._GAP_LEFT) if not self.icon().isNull() else 0
        chrome_w = self._PAD_X * 2 + icon_w + self._GAP_RIGHT + self._CHEVRON_SIZE
        width = chrome_w + text_w + self._TEXT_EXTRA_PX
        if self._MIN_WIDTH is not None:
            width = max(self._MIN_WIDTH, width)
        if self._MAX_WIDTH is not None:
            width = min(self._MAX_WIDTH, width)
        return QSize(width, self._HEIGHT)

    def paintEvent(self, event: QEvent) -> None:  # type: ignore[override]
        opt = QStyleOptionButton()
        self.initStyleOption(opt)

        # Draw styled QSS background/hover/focus bevel only (avoid duplicate PE_FrameFocusRect)
        bevel_opt = QStyleOptionButton(opt)
        bevel_opt.text = ""
        bevel_opt.icon = QIcon()
        style_painter = QStylePainter(self)
        style_painter.drawControl(QStyle.ControlElement.CE_PushButtonBevel, bevel_opt)
        style_painter.end()

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        enabled = self.isEnabled()
        mode = QIcon.Mode.Normal if enabled else QIcon.Mode.Disabled
        t = tokens()

        h = self.height()
        w = self.width()
        x = self._PAD_X

        lead_icon = self.icon()
        if not lead_icon.isNull():
            icon_rect = QRect(x, (h - self._ICON_SIZE) // 2, self._ICON_SIZE, self._ICON_SIZE)
            lead_icon.paint(painter, icon_rect, Qt.AlignmentFlag.AlignCenter, mode)
            x += self._ICON_SIZE + self._GAP_LEFT

        avail_w = max(0, w - x - self._GAP_RIGHT - self._CHEVRON_SIZE - self._PAD_X)
        font = self._label_font()
        painter.setFont(font)
        fm = QFontMetrics(font)
        text = self.text()
        if self._ELIDE_MODE != Qt.TextElideMode.ElideNone:
            text = fm.elidedText(text, self._ELIDE_MODE, avail_w)

        if enabled:
            text_color = opt.palette.color(QPalette.ColorRole.ButtonText)
            if not text_color.isValid():
                text_color = QColor(t.ink)
        else:
            text_color = QColor(t.disabled_fg)
        painter.setPen(text_color)
        painter.drawText(
            QRect(x, 0, avail_w, h),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            text,
        )

        drawn_w = min(avail_w, fm.horizontalAdvance(text)) if text else 0
        chevron_x = min(w - self._PAD_X - self._CHEVRON_SIZE, x + drawn_w + self._GAP_RIGHT)
        chevron_y = (h - self._CHEVRON_SIZE) // 2
        self._chevron_icon.paint(
            painter,
            QRect(chevron_x, chevron_y, self._CHEVRON_SIZE, self._CHEVRON_SIZE),
            Qt.AlignmentFlag.AlignCenter,
            mode,
        )
        painter.end()


class _ProjectPickerButton(_PickerButton):
    """Quiet borderless project filename picker with folder icon, elision, and chevron."""

    _ELIDE_MODE = Qt.TextElideMode.ElideMiddle
    _MIN_WIDTH = 110
    _MAX_WIDTH = 340
    _HORIZONTAL_POLICY = QSizePolicy.Policy.Preferred

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent, accessible_name="Project options")

    def refresh_theme(self) -> None:
        super().refresh_theme()
        self.setIcon(icon("folder", color=tokens().muted, size=self._ICON_SIZE))

    def set_project_file(self, project_prj: Path | None) -> None:
        if project_prj is None:
            self.setText("")
            self.setToolTip("")
        else:
            self.setText(project_prj.name)
            self.setToolTip(str(project_prj))
        self.updateGeometry()
        self.update()


class _StepButton(QPushButton):
    """Single circular-node step in the 4-step workflow stepper."""

    _BADGE_DIAMETER = 24
    _PAD_LEFT = 8
    _PAD_RIGHT = 10
    _GAP = 8
    _HEIGHT = 36

    def __init__(
        self,
        step_id: str,
        number: int,
        label: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(label, parent)
        self.step_id = step_id
        self._number = number
        self._state = "future"

        self.setFlat(True)
        self.setFixedHeight(self._HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(label)

        self.set_step_state("future", locked_by_monitor=False)

    def refresh_theme(self) -> None:
        t = tokens()
        self._check_accent = icon("check", color=t.accent_ink, size=13)
        self._check_muted = icon("check", color=t.muted, size=13)
        self.update()

    def set_step_state(self, state: str, *, locked_by_monitor: bool) -> None:
        self._state = state
        navigable = state == "completed_nav"
        self.setEnabled(navigable)
        self.setFocusPolicy(
            Qt.FocusPolicy.StrongFocus if navigable else Qt.FocusPolicy.NoFocus
        )
        self.setCursor(
            Qt.CursorShape.PointingHandCursor if navigable else Qt.CursorShape.ArrowCursor
        )

        label = self.text()
        total = len(_STEP_SPECS)
        if state == "active":
            self.setToolTip("")
            self.setAccessibleDescription(f"Step {self._number} of {total}: current step.")
        elif state == "completed_nav":
            self.setToolTip(f"Return to {label}")
            self.setAccessibleDescription(
                f"Step {self._number} of {total}: completed. Activate to return to {label}."
            )
        elif state == "completed_locked":
            if locked_by_monitor:
                self.setToolTip("Navigation is locked while a run is active.")
                self.setAccessibleDescription(
                    f"Step {self._number} of {total}: completed, locked during active run."
                )
            else:
                self.setToolTip("Monitor is only active while a run is in progress.")
                self.setAccessibleDescription(
                    f"Step {self._number} of {total}: completed, not directly navigable."
                )
        else:
            self.setToolTip("")
            self.setAccessibleDescription(f"Step {self._number} of {total}: upcoming step.")
        self.update()

    def _label_font(self, weight: QFont.Weight) -> QFont:
        font = QFont(self.font())
        font.setPixelSize(13)
        font.setWeight(weight)
        return font

    def _badge_font(self, weight: QFont.Weight) -> QFont:
        font = QFont(self.font())
        font.setPixelSize(12)
        font.setWeight(weight)
        return font

    def sizeHint(self) -> QSize:
        fm = QFontMetrics(self._label_font(QFont.Weight.DemiBold))
        width = (
            self._PAD_LEFT
            + self._BADGE_DIAMETER
            + self._GAP
            + fm.horizontalAdvance(self.text())
            + self._PAD_RIGHT
        )
        return QSize(width, self._HEIGHT)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def enterEvent(self, event: QEvent) -> None:  # type: ignore[override]
        super().enterEvent(event)
        if self._state == "completed_nav":
            self.update()

    def leaveEvent(self, event: QEvent) -> None:  # type: ignore[override]
        super().leaveEvent(event)
        if self._state == "completed_nav":
            self.update()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self.isEnabled() and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.click()
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, event: QEvent) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        t = tokens()
        rect = QRectF(self.rect())
        hovered = self._state == "completed_nav" and self.underMouse()
        pressed = self._state == "completed_nav" and self.isDown()

        # Subtle interactive pill on hover/press for navigable steps
        if pressed:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(t.quiet_pressed))
            painter.drawRoundedRect(rect.adjusted(1.0, 2.0, -1.0, -2.0), 16.0, 16.0)
        elif hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(t.quiet_hover))
            painter.drawRoundedRect(rect.adjusted(1.0, 2.0, -1.0, -2.0), 16.0, 16.0)

        # Clear keyboard focus ring for navigable steps
        if self.hasFocus() and self.isEnabled():
            focus_pen = QPen(QColor(t.accent), 2.0)
            painter.setPen(focus_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(rect.adjusted(1.5, 2.5, -1.5, -2.5), 16.0, 16.0)

        # Circular step node
        badge_y = (self.height() - self._BADGE_DIAMETER) / 2.0
        badge_rect = QRectF(
            float(self._PAD_LEFT),
            badge_y,
            float(self._BADGE_DIAMETER),
            float(self._BADGE_DIAMETER),
        )

        if self._state == "active":
            painter.setPen(QPen(QColor(t.accent), 1.25))
            painter.setBrush(QColor(t.accent))
            painter.drawEllipse(badge_rect)

            painter.setFont(self._badge_font(QFont.Weight.DemiBold))
            painter.setPen(QColor(t.on_accent))
            painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, str(self._number))

            label_font = self._label_font(QFont.Weight.DemiBold)
            label_color = QColor(t.ink)
        elif self._state == "completed_nav":
            fill = QColor(t.accent_selection if hovered or pressed else t.accent_soft)
            painter.setPen(QPen(QColor(t.accent), 1.5))
            painter.setBrush(fill)
            painter.drawEllipse(badge_rect)

            icon_size = 13
            ix = round(badge_rect.center().x() - icon_size / 2.0)
            iy = round(badge_rect.center().y() - icon_size / 2.0)
            self._check_accent.paint(painter, QRect(ix, iy, icon_size, icon_size))

            label_font = self._label_font(QFont.Weight.Medium)
            label_color = QColor(t.accent_ink if hovered or pressed else t.ink)
        elif self._state == "completed_locked":
            painter.setPen(QPen(QColor(t.control_border), 1.25))
            painter.setBrush(QColor(t.disabled_bg))
            painter.drawEllipse(badge_rect)

            icon_size = 13
            ix = round(badge_rect.center().x() - icon_size / 2.0)
            iy = round(badge_rect.center().y() - icon_size / 2.0)
            self._check_muted.paint(painter, QRect(ix, iy, icon_size, icon_size))

            label_font = self._label_font(QFont.Weight.Medium)
            label_color = QColor(t.muted)
        else:
            painter.setPen(QPen(QColor(t.control_border), 1.25))
            painter.setBrush(QColor(t.surface))
            painter.drawEllipse(badge_rect)

            painter.setFont(self._badge_font(QFont.Weight.Medium))
            painter.setPen(QColor(t.muted))
            painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, str(self._number))

            label_font = self._label_font(QFont.Weight.Normal)
            label_color = QColor(t.muted)

        # Step label
        text_x = self._PAD_LEFT + self._BADGE_DIAMETER + self._GAP
        text_rect = QRect(text_x, 0, self.width() - text_x - self._PAD_RIGHT, self.height())
        painter.setFont(label_font)
        painter.setPen(label_color)
        painter.drawText(
            text_rect,
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            self.text(),
        )
        painter.end()


class _StepConnector(QWidget):
    """Subtle horizontal hairline connector between adjacent stepper nodes."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._state = "future"
        self.setFixedHeight(36)
        self.setMinimumWidth(24)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_connector_state(self, state: str) -> None:
        self._state = state
        self.update()

    def paintEvent(self, event: QEvent) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        t = tokens()
        colors = {"completed": t.accent, "locked": t.control_border, "future": t.border}
        pen = QPen(QColor(colors[self._state]), 2.0 if self._state != "future" else 1.25)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        mid_y = self.height() / 2.0
        pad = 8.0
        if self.width() > pad * 2:
            painter.drawLine(QPointF(pad, mid_y), QPointF(self.width() - pad, mid_y))
        painter.end()


class WorkflowShell(QWidget):
    """Outer desktop workflow shell: masthead, 4-step stepper, body stack, and footer."""

    step_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("workflowShell")

        self._stage: str = "welcome"
        self._project_path: Path | None = None
        self._app_icon_loaded: bool = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 1. Compact masthead (~62px)
        self._masthead = QFrame(self)
        self._masthead.setObjectName("masthead")
        self._masthead.setFixedHeight(62)
        masthead_layout = QHBoxLayout(self._masthead)
        masthead_layout.setContentsMargins(24, 0, 20, 0)
        masthead_layout.setSpacing(0)

        self._brand_icon = QLabel(self._masthead)
        self._brand_icon.setFixedSize(32, 32)
        self._brand_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._refresh_app_icon()
        masthead_layout.addWidget(self._brand_icon)
        masthead_layout.addSpacing(10)

        self._brand_label = QLabel("RAS Parallel Runner", self._masthead)
        self._brand_label.setObjectName("brand")
        self._brand_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        masthead_layout.addWidget(self._brand_label)

        self._masthead_divider_wrap = QWidget(self._masthead)
        divider_layout = QHBoxLayout(self._masthead_divider_wrap)
        divider_layout.setContentsMargins(16, 0, 12, 0)
        divider_layout.setSpacing(0)
        self._masthead_divider = QFrame(self._masthead_divider_wrap)
        self._masthead_divider.setFixedSize(1, 22)
        divider_layout.addWidget(self._masthead_divider, 0, Qt.AlignmentFlag.AlignVCenter)
        masthead_layout.addWidget(self._masthead_divider_wrap)

        self.project_btn = _ProjectPickerButton(self._masthead)
        masthead_layout.addWidget(self.project_btn)

        masthead_layout.addStretch(1)

        self.update_btn = QPushButton("Update available", self._masthead)
        self.update_btn.setObjectName("updateAvailable")
        self.update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.update_btn.setIconSize(QSize(16, 16))
        self.update_btn.hide()
        masthead_layout.addWidget(self.update_btn)
        masthead_layout.addSpacing(10)

        self.engine_btn = _PickerButton(
            self._masthead,
            accessible_name="HEC-RAS installation settings",
        )
        masthead_layout.addWidget(self.engine_btn)

        masthead_layout.addSpacing(6)

        self.theme_btn = QToolButton(self._masthead)
        self.theme_btn.setObjectName("iconButton")
        self.theme_btn.setAutoRaise(True)
        self.theme_btn.setFixedSize(32, 32)
        self.theme_btn.setIconSize(QSize(18, 18))
        self.theme_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        masthead_layout.addWidget(self.theme_btn)

        masthead_layout.addSpacing(6)

        self.menu_btn: QToolButton = QToolButton(self._masthead)
        self.menu_btn.setObjectName("iconButton")
        self.menu_btn.setAccessibleName("Application menu")
        self.menu_btn.setToolTip("Application menu")
        self.menu_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu_btn.setAutoRaise(True)
        self.menu_btn.setFixedSize(32, 32)
        self.menu_btn.setIconSize(QSize(18, 18))
        self.menu_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        masthead_layout.addWidget(self.menu_btn)

        root.addWidget(self._masthead)

        # 2. Slim 4-step connected workflow stepper
        self._stepper_bar = QFrame(self)
        self._stepper_bar.setObjectName("workflowStepper")
        self._stepper_bar.setFixedHeight(48)
        stepper_outer = QHBoxLayout(self._stepper_bar)
        stepper_outer.setContentsMargins(24, 0, 24, 0)
        stepper_outer.setSpacing(0)

        stepper_track = QWidget(self._stepper_bar)
        stepper_track.setMaximumWidth(760)
        stepper_track.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        track_layout = QHBoxLayout(stepper_track)
        track_layout.setContentsMargins(0, 0, 0, 0)
        track_layout.setSpacing(0)

        self._step_buttons: dict[str, _StepButton] = {}
        self._step_connectors: list[_StepConnector] = []
        for idx, (step_id, label) in enumerate(_STEP_SPECS):
            btn = _StepButton(step_id, idx + 1, label, stepper_track)
            btn.clicked.connect(lambda _checked=False, sid=step_id: self._on_step_clicked(sid))
            self._step_buttons[step_id] = btn
            track_layout.addWidget(btn)
            if idx < len(_STEP_SPECS) - 1:
                connector = _StepConnector(stepper_track)
                self._step_connectors.append(connector)
                track_layout.addWidget(connector, 1)

        stepper_outer.addStretch(1)
        stepper_outer.addWidget(stepper_track, 10)
        stepper_outer.addStretch(1)

        root.addWidget(self._stepper_bar)

        # 3. Cool body canvas stack (host populates and controls current index)
        self.body: QStackedWidget = QStackedWidget(self)
        self.body.setObjectName("canvas")
        root.addWidget(self.body, 1)

        # 4. Footer bar (~72px) with top hairline
        self.footer: QFrame = QFrame(self)
        self.footer.setObjectName("footer")
        self.footer.setMinimumHeight(72)
        self.footer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.footer_layout: QHBoxLayout = QHBoxLayout(self.footer)
        self.footer_layout.setContentsMargins(24, 14, 24, 14)
        self.footer_layout.setSpacing(12)
        root.addWidget(self.footer)

        # Initial clean state
        self.set_engine("", False, "No HEC-RAS installation selected.")
        self.set_stage("welcome")
        self.refresh_theme()

    def refresh_theme(self) -> None:
        """Refresh the current chrome and stepper without changing their state."""
        t = tokens()
        self._masthead_divider.setStyleSheet(
            f"QFrame {{ background-color: {t.border}; border: none; }}"
        )
        self._stepper_bar.setStyleSheet(
            f"QFrame#workflowStepper {{ background-color: {t.surface_subtle}; "
            f"border: none; border-bottom: 1px solid {t.border}; }}"
        )
        self.footer.setStyleSheet(
            f"QFrame#footerDivider {{ background-color: {t.border}; border: none; }}"
        )
        self.project_btn.refresh_theme()
        self.update_btn.setIcon(icon("download", color=t.accent_ink, size=16))
        self.engine_btn.refresh_theme()
        self._refresh_engine_icon()
        self.theme_btn.setIcon(icon("sun" if t.dark else "moon", color=t.ink_secondary))
        label = "Switch to light mode" if t.dark else "Switch to dark mode"
        self.theme_btn.setToolTip(label)
        self.theme_btn.setAccessibleName(label)
        self.menu_btn.setIcon(icon("more", color=t.muted, size=18))
        for button in self._step_buttons.values():
            button.refresh_theme()
        for connector in self._step_connectors:
            connector.update()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._app_icon_loaded:
            self._refresh_app_icon()

    def _refresh_app_icon(self) -> None:
        app_icon = QApplication.windowIcon()
        if app_icon.isNull():
            app_icon = self.windowIcon()
        if not app_icon.isNull():
            self._brand_icon.setPixmap(app_icon.pixmap(QSize(32, 32)))
            self._brand_icon.setVisible(True)
            self._app_icon_loaded = True
        else:
            self._brand_icon.setVisible(False)
            self._app_icon_loaded = False

    def _on_step_clicked(self, step_id: str) -> None:
        if step_id in _NAVIGABLE_TARGETS.get(self._stage, frozenset()):
            self.step_requested.emit(step_id)

    def _sync_project_visibility(self) -> None:
        show_project = self._stage != "welcome" and self._project_path is not None
        self._masthead_divider_wrap.setVisible(show_project)
        self.project_btn.setVisible(show_project)

    def set_stage(self, stage: str) -> None:
        """Update shell chrome and stepper state for the active workflow stage."""
        if stage not in _VALID_STAGES:
            raise ValueError(f"Unknown workflow stage: {stage!r}")

        self._stage = stage
        in_welcome = stage == "welcome"
        locked = stage == "monitor"

        self._stepper_bar.setVisible(not in_welcome)
        self.footer.setVisible(not in_welcome)
        self._sync_project_visibility()

        self.project_btn.setEnabled(not locked)
        self.project_btn.setCursor(
            Qt.CursorShape.ArrowCursor if locked else Qt.CursorShape.PointingHandCursor
        )
        self.engine_btn.setEnabled(not locked)
        self.engine_btn.setCursor(
            Qt.CursorShape.ArrowCursor if locked else Qt.CursorShape.PointingHandCursor
        )

        if in_welcome:
            return

        active_idx = _STEP_INDEX[stage]
        navigable = _NAVIGABLE_TARGETS[stage]

        for idx, (step_id, _label) in enumerate(_STEP_SPECS):
            btn = self._step_buttons[step_id]
            if idx == active_idx:
                btn.set_step_state("active", locked_by_monitor=locked)
            elif idx < active_idx:
                state = "completed_nav" if step_id in navigable else "completed_locked"
                btn.set_step_state(state, locked_by_monitor=locked)
            else:
                btn.set_step_state("future", locked_by_monitor=locked)

        for idx, connector in enumerate(self._step_connectors):
            if idx < active_idx:
                connector.set_connector_state("locked" if locked else "completed")
            else:
                connector.set_connector_state("future")

    def set_project(self, project_prj: Path | None) -> None:
        """Display the active project filename in the masthead with full-path tooltip."""
        self._project_path = project_prj
        self.project_btn.set_project_file(project_prj)
        self._sync_project_visibility()

    def set_engine(self, version: str, accepted: bool, message: str) -> None:
        """Update the compact HEC-RAS installation status button and tooltip."""
        ver = version.strip()
        tip = message.strip()
        self._engine_ready = bool(ver) and accepted
        self._refresh_engine_icon()

        if not ver:
            self.engine_btn.setText("No HEC-RAS")
            self.engine_btn.setToolTip(
                tip or "No HEC-RAS installation detected. Click to configure."
            )
            return

        display_ver = ver if ver.lower().startswith("hec-ras") else f"HEC-RAS {ver}"
        if accepted:
            self.engine_btn.setText(display_ver)
            self.engine_btn.setToolTip(tip or f"{display_ver} ready.")
        else:
            self.engine_btn.setText(f"{display_ver} · Setup needed")
            self.engine_btn.setToolTip(tip or f"{display_ver} setup needed. Click to configure.")

    def _refresh_engine_icon(self) -> None:
        t = tokens()
        name, color = (
            ("circle-check", t.success_fg) if self._engine_ready else ("warning", t.notice_fg)
        )
        self.engine_btn.setIcon(icon(name, color=color, size=16))
