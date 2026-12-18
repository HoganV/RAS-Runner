"""Light and dark design system for RAS Parallel Runner.

Provides a cohesive color palette, Segoe UI 14px typographic scale, Fusion-based
QProxyStyle (for crisp checkboxes and guaranteed visible native combo/spinbox
arrows with zero external asset files), and objectName-scoped QSS applied via
``apply_design(window)``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontDatabase,
    QIcon,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QLabel,
    QProxyStyle,
    QPushButton,
    QStyle,
    QStyleFactory,
    QStyleOption,
    QStyleOptionComboBox,
    QStyleOptionSpinBox,
    QTabBar,
    QToolButton,
    QWidget,
)


@dataclass(frozen=True)
class DesignTokens:
    """Immutable color and typography tokens for one appearance."""

    dark: bool = False

    # Surfaces & canvas
    canvas: str = "#F4F7FA"
    surface: str = "#FFFFFF"
    soft_surface: str = "#EEF3F7"
    surface_hover: str = "#F5F8FB"
    surface_subtle: str = "#F8FAFC"
    quiet_hover: str = "#E8F0F5"
    quiet_pressed: str = "#E2EBF1"
    track: str = "#DFE9EF"
    inactive_selection: str = "#E6F1F4"

    # Borders & dividers
    border: str = "#DCE5EB"
    border_strong: str = "#BDCDD8"
    divider: str = "#E6EDF2"
    control_border: str = "#718493"

    # Text hierarchy
    ink: str = "#142D43"
    ink_secondary: str = "#2A455B"
    muted: str = "#455F71"
    subtle: str = "#506677"
    disabled_fg: str = "#506574"
    disabled_bg: str = "#E1EAF0"

    # Primary brand accent (teal)
    accent: str = "#00766F"
    accent_hover: str = "#00635D"
    accent_pressed: str = "#00524D"
    accent_ink: str = "#005A54"
    accent_soft: str = "#E5F5F2"
    accent_soft_border: str = "#A8DBD3"
    accent_selection: str = "#CEF0EB"
    on_accent: str = "#FFFFFF"

    # Semantic caution / status
    notice_bg: str = "#FFF9EC"
    notice_border: str = "#EED39B"
    notice_fg: str = "#7C4D00"

    danger_fg: str = "#AA241A"
    danger_bg: str = "#FEF3F2"
    danger_pressed: str = "#FDE5E2"
    danger_border: str = "#BA6660"
    danger_border_hover: str = "#B44D45"

    success_fg: str = "#096444"
    success_bg: str = "#E7F6F0"
    success_border: str = "#A9DEC9"

    # Typography
    font_family: str = "Segoe UI"
    mono_family: str = "Cascadia Mono"
    base_font_px: int = 14


LIGHT_TOKENS = DesignTokens()
DARK_TOKENS = DesignTokens(
    dark=True,
    canvas="#101820",
    surface="#192530",
    soft_surface="#243644",
    surface_hover="#283B49",
    surface_subtle="#1D2B37",
    quiet_hover="#293D4D",
    quiet_pressed="#324855",
    track="#354C5B",
    inactive_selection="#233E46",
    border="#3C5161",
    border_strong="#93ADBE",
    divider="#344755",
    control_border="#7E9BAD",
    ink="#F0F6FA",
    ink_secondary="#D2E0E9",
    muted="#BCD0DD",
    subtle="#B4C8D6",
    disabled_fg="#ACC0CF",
    disabled_bg="#303F4B",
    accent="#5DE1CE",
    accent_hover="#83EFE0",
    accent_pressed="#3BC5B4",
    accent_ink="#96F4E7",
    accent_soft="#164341",
    accent_soft_border="#458D86",
    accent_selection="#1C504E",
    on_accent="#082C2B",
    notice_bg="#3E301A",
    notice_border="#9B7939",
    notice_fg="#FFCF79",
    danger_fg="#FFA9A1",
    danger_bg="#45262D",
    danger_pressed="#582E36",
    danger_border="#C47877",
    danger_border_hover="#F5958C",
    success_fg="#82E8B5",
    success_bg="#163B32",
    success_border="#4A9A7C",
)

# Qt has one application palette. Look up the corresponding immutable design
# when painting or creating widgets, never capture the active colors at import.
_active_tokens = LIGHT_TOKENS


def tokens() -> DesignTokens:
    return _active_tokens


_OFFSCREEN_FONTS_LOADED = False


def _ensure_offscreen_fonts() -> None:
    """Register Windows Segoe UI fonts when Qt offscreen starts with an empty font DB."""
    global _OFFSCREEN_FONTS_LOADED
    if _OFFSCREEN_FONTS_LOADED or QApplication.instance() is None:
        return
    if QFontDatabase.families():
        _OFFSCREEN_FONTS_LOADED = True
        return
    windir = os.environ.get("WINDIR")
    if windir:
        fonts_dir = Path(windir) / "Fonts"
        for filename in ("segoeui.ttf", "seguisb.ttf", "segoeuib.ttf", "arial.ttf"):
            font_path = fonts_dir / filename
            if font_path.is_file():
                QFontDatabase.addApplicationFont(str(font_path))
    _OFFSCREEN_FONTS_LOADED = True


def make_font(
    *,
    pixel_size: int = LIGHT_TOKENS.base_font_px,
    weight: QFont.Weight = QFont.Weight.Normal,
    uppercase: bool = False,
    letter_spacing: float | None = None,
    monospace: bool = False,
) -> QFont:
    """Create a pixel-sized QFont that stays well-proportioned on Windows and offscreen."""
    family = tokens().mono_family if monospace else tokens().font_family
    font = QFont(family)
    if monospace:
        font.setStyleHint(QFont.StyleHint.Monospace)
    else:
        font.setStyleHint(QFont.StyleHint.SansSerif)
    font.setPixelSize(pixel_size)
    font.setWeight(weight)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    if uppercase:
        font.setCapitalization(QFont.Capitalization.AllUppercase)
    if letter_spacing is not None:
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, letter_spacing)
    return font


def build_palette(tokens: DesignTokens | None = None) -> QPalette:
    """Match inherited Qt controls, popups and dialogs to the custom painters."""
    if tokens is None:
        tokens = _active_tokens
    pal = QPalette()

    def _set(
        role: QPalette.ColorRole,
        active: str,
        *,
        disabled: str | None = None,
        inactive: str | None = None,
    ) -> None:
        c_active = QColor(active)
        c_inactive = QColor(inactive) if inactive is not None else c_active
        c_disabled = QColor(disabled) if disabled is not None else c_active
        pal.setColor(QPalette.ColorGroup.Active, role, c_active)
        pal.setColor(QPalette.ColorGroup.Inactive, role, c_inactive)
        pal.setColor(QPalette.ColorGroup.Disabled, role, c_disabled)

    _set(QPalette.ColorRole.Window, tokens.canvas)
    _set(QPalette.ColorRole.WindowText, tokens.ink, disabled=tokens.disabled_fg)
    _set(QPalette.ColorRole.Base, tokens.surface, disabled=tokens.disabled_bg)
    _set(QPalette.ColorRole.AlternateBase, tokens.surface_subtle, disabled=tokens.disabled_bg)
    _set(QPalette.ColorRole.ToolTipBase, tokens.soft_surface if tokens.dark else tokens.ink)
    _set(QPalette.ColorRole.ToolTipText, tokens.ink if tokens.dark else tokens.surface)
    _set(QPalette.ColorRole.PlaceholderText, tokens.subtle, disabled=tokens.disabled_fg)
    _set(QPalette.ColorRole.Text, tokens.ink, disabled=tokens.disabled_fg)
    _set(QPalette.ColorRole.Button, tokens.surface, disabled=tokens.disabled_bg)
    _set(QPalette.ColorRole.ButtonText, tokens.ink, disabled=tokens.disabled_fg)
    _set(QPalette.ColorRole.BrightText, tokens.on_accent)

    _set(QPalette.ColorRole.Light, tokens.surface)
    _set(QPalette.ColorRole.Midlight, tokens.soft_surface)
    _set(QPalette.ColorRole.Mid, tokens.border)
    _set(QPalette.ColorRole.Dark, tokens.control_border)
    _set(QPalette.ColorRole.Shadow, tokens.muted)

    _set(
        QPalette.ColorRole.Highlight,
        tokens.accent,
        inactive=tokens.muted,
        disabled=tokens.disabled_fg,
    )
    _set(
        QPalette.ColorRole.HighlightedText,
        tokens.on_accent,
        inactive=tokens.surface,
        disabled=tokens.disabled_bg,
    )
    _set(QPalette.ColorRole.Link, tokens.accent, disabled=tokens.disabled_fg)
    _set(QPalette.ColorRole.LinkVisited, tokens.accent_ink, disabled=tokens.disabled_fg)

    accent_role = getattr(QPalette.ColorRole, "Accent", None)
    if accent_role is not None:
        _set(accent_role, tokens.accent, disabled=tokens.disabled_fg)

    return pal


class _DesignProxyStyle(QProxyStyle):
    """Fusion-backed QProxyStyle adding crisp vector checkboxes and clean focus/arrows."""

    def __init__(self) -> None:
        base = QStyleFactory.create("Fusion")
        super().__init__(base)

    def polish(self, widget_or_obj) -> None:  # type: ignore[override]
        super().polish(widget_or_obj)
        if isinstance(widget_or_obj, QLabel) and widget_or_obj.objectName() == "eyebrow":
            font = QFont(widget_or_obj.font())
            font.setCapitalization(QFont.Capitalization.AllUppercase)
            font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 0.9)
            widget_or_obj.setFont(font)

    def styleHint(self, hint, option=None, widget=None, returnData=None):  # type: ignore[override]
        if hint == QStyle.StyleHint.SH_EtchDisabledText:
            return 0
        if hint == QStyle.StyleHint.SH_ComboBox_Popup:
            return 0
        if hint == QStyle.StyleHint.SH_ItemView_ShowDecorationSelected:
            return 1
        return super().styleHint(hint, option, widget, returnData)

    def standardIcon(self, standard_icon, option=None, widget=None):  # type: ignore[override]
        # Fusion supplies black file-picker arrows even with a dark palette,
        # and a white-on-yellow warning symbol in light mode.
        from ras_parallel_runner.ui.icons import icon

        sp = QStyle.StandardPixmap
        if standard_icon == sp.SP_MessageBoxWarning:
            return icon("warning", color=tokens().notice_fg, size=40)
        if standard_icon == sp.SP_MessageBoxInformation:
            return icon("info", color=tokens().accent, size=40)
        arrows = {
            sp.SP_ArrowLeft: "arrow-left",
            sp.SP_ArrowRight: "arrow-right",
            sp.SP_ArrowUp: "arrow-up",
            sp.SP_FileDialogToParent: "arrow-up",
        }
        if standard_icon in arrows:
            return icon(arrows[standard_icon], color=tokens().ink_secondary, size=16)
        if standard_icon == sp.SP_LineEditClearButton:
            return icon("close", size=16)
        return super().standardIcon(standard_icon, option, widget)

    def generatedIconPixmap(self, mode, pixmap, option):  # type: ignore[override]
        # QLabel pixmaps (e.g. recent projects while loading) don't have the
        # explicit Disabled variant provided by our QIcons.
        if mode == QIcon.Mode.Disabled and pixmap.hasAlphaChannel():
            tinted = QPixmap(pixmap)
            painter = QPainter(tinted)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
            painter.fillRect(tinted.rect(), QColor(tokens().disabled_fg))
            painter.end()
            return tinted
        return super().generatedIconPixmap(mode, pixmap, option)

    def sizeFromContents(self, contents_type, option, size: QSize, widget=None) -> QSize:  # type: ignore[override]
        result = super().sizeFromContents(contents_type, option, size, widget)
        if contents_type in (
            QStyle.ContentsType.CT_ComboBox,
            QStyle.ContentsType.CT_SpinBox,
        ):
            return QSize(result.width() + 8, max(result.height(), 36))
        return result

    def drawComplexControl(  # type: ignore[override]
        self,
        control,
        option,
        painter: QPainter,
        widget: QWidget | None = None,
    ) -> None:
        if control == QStyle.ComplexControl.CC_ComboBox and isinstance(
            option, QStyleOptionComboBox
        ):
            self._draw_combobox(option, painter, widget)
            return
        if control == QStyle.ComplexControl.CC_SpinBox and isinstance(
            option, QStyleOptionSpinBox
        ):
            self._draw_spinbox(option, painter, widget)
            return
        super().drawComplexControl(control, option, painter, widget)

    def _draw_combobox(
        self,
        option: QStyleOptionComboBox,
        painter: QPainter,
        widget: QWidget | None,
    ) -> None:
        t = tokens()
        state = option.state
        enabled = bool(state & QStyle.StateFlag.State_Enabled)
        hovered = bool(state & QStyle.StateFlag.State_MouseOver)
        focused = bool(state & (QStyle.StateFlag.State_HasFocus | QStyle.StateFlag.State_On))

        bg = QColor(t.surface if enabled else t.disabled_bg)
        if not enabled:
            border = QColor(t.control_border)
            border_w = 1.0
        elif focused:
            border = QColor(t.accent)
            border_w = 1.5
        elif hovered:
            border = QColor(t.muted)
            border_w = 1.0
        else:
            border = QColor(t.control_border)
            border_w = 1.0

        rect = QRectF(option.rect).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(QBrush(bg))
        painter.setPen(QPen(border, border_w))
        painter.drawRoundedRect(rect, 7.0, 7.0)
        painter.restore()

        arrow_rect = self.subControlRect(
            QStyle.ComplexControl.CC_ComboBox,
            option,
            QStyle.SubControl.SC_ComboBoxArrow,
            widget,
        )
        arrow_opt = QStyleOption(option)
        arrow_opt.rect = arrow_rect
        self._draw_arrow_indicator(
            QStyle.PrimitiveElement.PE_IndicatorArrowDown,
            arrow_opt,
            painter,
        )

    def _draw_spinbox(
        self,
        option: QStyleOptionSpinBox,
        painter: QPainter,
        widget: QWidget | None,
    ) -> None:
        t = tokens()
        state = option.state
        enabled = bool(state & QStyle.StateFlag.State_Enabled)
        hovered = bool(state & QStyle.StateFlag.State_MouseOver)
        focused = bool(state & QStyle.StateFlag.State_HasFocus)

        bg = QColor(t.surface if enabled else t.disabled_bg)
        if not enabled:
            border = QColor(t.control_border)
            border_w = 1.0
        elif focused:
            border = QColor(t.accent)
            border_w = 1.5
        elif hovered:
            border = QColor(t.muted)
            border_w = 1.0
        else:
            border = QColor(t.control_border)
            border_w = 1.0

        up_rect = self.subControlRect(
            QStyle.ComplexControl.CC_SpinBox,
            option,
            QStyle.SubControl.SC_SpinBoxUp,
            widget,
        )
        down_rect = self.subControlRect(
            QStyle.ComplexControl.CC_SpinBox,
            option,
            QStyle.SubControl.SC_SpinBoxDown,
            widget,
        )
        btn_left = min(up_rect.left(), down_rect.left())
        rect = QRectF(option.rect).adjusted(0.5, 0.5, -0.5, -0.5)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Clip stepper strip cleanly inside the rounded field silhouette.
        clip = QPainterPath()
        clip.addRoundedRect(rect, 7.0, 7.0)
        painter.setClipPath(clip)

        painter.fillRect(rect, bg)

        for sub_ctrl, sub_rect, step, arrow in (
            (
                QStyle.SubControl.SC_SpinBoxUp, up_rect,
                QAbstractSpinBox.StepEnabledFlag.StepUpEnabled,
                QStyle.PrimitiveElement.PE_IndicatorSpinUp,
            ),
            (
                QStyle.SubControl.SC_SpinBoxDown, down_rect,
                QAbstractSpinBox.StepEnabledFlag.StepDownEnabled,
                QStyle.PrimitiveElement.PE_IndicatorSpinDown,
            ),
        ):
            sub_active = bool(option.activeSubControls & sub_ctrl)
            sunken = bool(state & QStyle.StateFlag.State_Sunken) and sub_active
            arrow_opt = QStyleOption(option)
            arrow_opt.rect = sub_rect
            if not sub_active:
                arrow_opt.state &= ~QStyle.StateFlag.State_MouseOver
            if not enabled or not option.stepEnabled & step:
                arrow_opt.state &= ~QStyle.StateFlag.State_Enabled
                fill = QColor(t.disabled_bg)
            elif sunken:
                fill = QColor(t.accent_selection)
            elif hovered and sub_active:
                fill = QColor(t.soft_surface)
            else:
                fill = QColor(t.surface_subtle)
            painter.fillRect(QRectF(sub_rect), fill)
            self._draw_arrow_indicator(arrow, arrow_opt, painter)

        div_pen = QPen(QColor(t.divider), 1.0)
        painter.setPen(div_pen)
        painter.drawLine(QPointF(btn_left, rect.top()), QPointF(btn_left, rect.bottom()))
        mid_y = (up_rect.bottom() + down_rect.top()) / 2.0 + 0.5
        painter.drawLine(QPointF(btn_left, mid_y), QPointF(rect.right(), mid_y))

        painter.setClipping(False)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(border, border_w))
        painter.drawRoundedRect(rect, 7.0, 7.0)
        painter.restore()

    def drawPrimitive(  # type: ignore[override]
        self,
        element,
        option: QStyleOption,
        painter: QPainter,
        widget: QWidget | None = None,
    ) -> None:
        if element in (
            QStyle.PrimitiveElement.PE_IndicatorCheckBox,
            QStyle.PrimitiveElement.PE_IndicatorItemViewItemCheck,
        ):
            self._draw_checkbox_indicator(option, painter)
            return
        if element == QStyle.PrimitiveElement.PE_IndicatorRadioButton:
            self._draw_radio_indicator(option, painter)
            return
        branch = element == QStyle.PrimitiveElement.PE_IndicatorBranch
        if (branch and option.state & QStyle.StateFlag.State_Children) or element in (
            QStyle.PrimitiveElement.PE_IndicatorArrowDown,
            QStyle.PrimitiveElement.PE_IndicatorArrowUp,
            QStyle.PrimitiveElement.PE_IndicatorArrowLeft,
            QStyle.PrimitiveElement.PE_IndicatorArrowRight,
            QStyle.PrimitiveElement.PE_IndicatorSpinUp,
            QStyle.PrimitiveElement.PE_IndicatorSpinDown,
        ):
            self._draw_arrow_indicator(element, option, painter)
            return
        if element == QStyle.PrimitiveElement.PE_FrameFocusRect:
            self._draw_focus_rect(option, painter, widget)
            return
        super().drawPrimitive(element, option, painter, widget)

    @staticmethod
    def _draw_radio_indicator(option: QStyleOption, painter: QPainter) -> None:
        t = tokens()
        state = option.state
        enabled = bool(state & QStyle.StateFlag.State_Enabled)
        checked = bool(state & QStyle.StateFlag.State_On)
        hovered = bool(state & QStyle.StateFlag.State_MouseOver)
        pressed = bool(state & QStyle.StateFlag.State_Sunken)
        focused = bool(state & QStyle.StateFlag.State_HasFocus)

        raw = option.rect
        diameter = max(12, min(raw.width(), raw.height(), 16))
        cx = raw.x() + raw.width() / 2.0
        cy = raw.y() + raw.height() / 2.0
        radius = (diameter - 1.4) / 2.0

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if checked:
            accent = t.accent_pressed if pressed else t.accent_hover if hovered else t.accent
            fill = QColor(accent if enabled else t.disabled_fg)
            painter.setBrush(QBrush(fill))
            painter.setPen(QPen(fill, 1.2))
            painter.drawEllipse(QPointF(cx, cy), radius, radius)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(t.on_accent)))
            painter.drawEllipse(QPointF(cx, cy), radius * 0.42, radius * 0.42)
        else:
            fill = QColor(t.disabled_bg if not enabled else t.accent_soft if pressed else t.surface)
            border = QColor(t.accent if enabled and (hovered or focused) else t.control_border)
            painter.setBrush(QBrush(fill))
            painter.setPen(QPen(border, 1.3))
            painter.drawEllipse(QPointF(cx, cy), radius, radius)
        painter.restore()

    @staticmethod
    def _draw_checkbox_indicator(option: QStyleOption, painter: QPainter) -> None:
        t = tokens()
        state = option.state
        enabled = bool(state & QStyle.StateFlag.State_Enabled)
        checked = bool(state & QStyle.StateFlag.State_On)
        indeterminate = bool(state & QStyle.StateFlag.State_NoChange)
        hovered = bool(state & QStyle.StateFlag.State_MouseOver)
        pressed = bool(state & QStyle.StateFlag.State_Sunken)
        focused = bool(state & QStyle.StateFlag.State_HasFocus)

        raw = option.rect
        side = min(raw.width(), raw.height(), 16)
        side = max(side, 12)
        cx = raw.x() + (raw.width() - side) / 2.0
        cy = raw.y() + (raw.height() - side) / 2.0
        box = QRectF(cx + 0.6, cy + 0.6, side - 1.2, side - 1.2)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        if checked or indeterminate:
            if not enabled:
                fill = border = QColor(t.disabled_fg)
            elif pressed:
                fill = border = QColor(t.accent_pressed)
            elif hovered:
                fill = QColor(t.accent_hover)
                border = QColor(t.accent_hover)
            else:
                fill = QColor(t.accent)
                border = QColor(t.accent)
            painter.setBrush(QBrush(fill))
            painter.setPen(QPen(border, 1.2))
            painter.drawRoundedRect(box, 4.0, 4.0)

            mark_pen = QPen(QColor(t.on_accent), 2.0)
            mark_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            mark_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(mark_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)

            if indeterminate:
                y_mid = box.center().y()
                painter.drawLine(
                    QPointF(box.left() + box.width() * 0.25, y_mid),
                    QPointF(box.right() - box.width() * 0.25, y_mid),
                )
            else:
                path = QPainterPath()
                path.moveTo(box.left() + box.width() * 0.23, box.top() + box.height() * 0.53)
                path.lineTo(box.left() + box.width() * 0.43, box.top() + box.height() * 0.74)
                path.lineTo(box.left() + box.width() * 0.78, box.top() + box.height() * 0.30)
                painter.drawPath(path)
        else:
            if not enabled:
                fill = QColor(t.disabled_bg)
                border = QColor(t.control_border)
            else:
                fill = QColor(t.accent_soft if pressed else t.surface)
                border = QColor(t.accent if (hovered or focused) else t.control_border)
            painter.setBrush(QBrush(fill))
            painter.setPen(QPen(border, 1.3))
            painter.drawRoundedRect(box, 4.0, 4.0)

        painter.restore()

    @staticmethod
    def _draw_arrow_indicator(
        element: QStyle.PrimitiveElement,
        option: QStyleOption,
        painter: QPainter,
    ) -> None:
        t = tokens()
        enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        branch = element == QStyle.PrimitiveElement.PE_IndicatorBranch
        if branch and option.state & QStyle.StateFlag.State_Selected:
            # A selected tree row also highlights the disclosure gutter.
            color = option.palette.color(QPalette.ColorRole.HighlightedText)
        else:
            color = QColor(t.disabled_fg if not enabled else (t.accent_ink if hovered else t.ink))

        rect = QRectF(option.rect)
        cx = rect.center().x()
        cy = rect.center().y()
        is_spin = element in (
            QStyle.PrimitiveElement.PE_IndicatorSpinUp,
            QStyle.PrimitiveElement.PE_IndicatorSpinDown,
        )
        half_w = 3.2 if is_spin else 4.2
        half_h = 1.8 if is_spin else 2.3
        points_up = element in (
            QStyle.PrimitiveElement.PE_IndicatorArrowUp,
            QStyle.PrimitiveElement.PE_IndicatorSpinUp,
        )

        path = QPainterPath()
        if points_up:
            path.moveTo(cx - half_w, cy + half_h)
            path.lineTo(cx, cy - half_h)
            path.lineTo(cx + half_w, cy + half_h)
        else:
            path.moveTo(cx - half_w, cy - half_h)
            path.lineTo(cx, cy + half_h)
            path.lineTo(cx + half_w, cy - half_h)

        painter.save()
        if branch and not option.state & QStyle.StateFlag.State_Open:
            left = option.direction == Qt.LayoutDirection.RightToLeft
        elif element in (
            QStyle.PrimitiveElement.PE_IndicatorArrowLeft,
            QStyle.PrimitiveElement.PE_IndicatorArrowRight,
        ):
            left = element == QStyle.PrimitiveElement.PE_IndicatorArrowLeft
        else:
            left = None
        if left is not None:
            painter.translate(rect.center())
            painter.rotate(90 if left else -90)
            painter.translate(-rect.center())
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(color, 1.9)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        painter.restore()

    @staticmethod
    def _draw_focus_rect(
        option: QStyleOption, painter: QPainter, widget: QWidget | None
    ) -> None:
        # Fusion passes a tight text rectangle. Buttons already have QSS focus
        # borders; framing their text again can strike through short labels.
        color = tokens().accent
        rect = QRectF(option.rect).adjusted(1.0, 1.0, -1.0, -1.0)
        if isinstance(widget, QPushButton) and widget.objectName() == "primary":
            # An inset ring remains visible even on a same-color outer surface.
            rect = QRectF(widget.rect()).adjusted(4, 4, -4, -4)
            color = tokens().on_accent
        elif isinstance(widget, (QPushButton, QToolButton)):
            return
        elif isinstance(widget, QTabBar):
            rect = QRectF(widget.tabRect(widget.currentIndex())).adjusted(2, 2, -2, -4)
        elif option.state & QStyle.StateFlag.State_Selected:
            color = tokens().on_accent
        if rect.width() < 4.0 or rect.height() < 4.0:
            return
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(color), 1.5)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, 5.0, 5.0)
        painter.restore()


def build_stylesheet(tokens: DesignTokens | None = None) -> str:
    """Build the objectName- and component-scoped stylesheet for the app window."""
    t = tokens or _active_tokens
    return f"""
/* ---------- Root Canvas & Structural Chrome ---------- */
QMainWindow, QDialog {{
    background-color: {t.canvas};
    color: {t.ink};
    font-family: "{t.font_family}", "Segoe UI Variable Text", Arial, sans-serif;
    font-size: {t.base_font_px}px;
}}

QWidget#canvas {{
    background-color: {t.canvas};
    color: {t.ink};
}}

QFrame#masthead {{
    background-color: {t.surface};
    border: none;
    border-bottom: 1px solid {t.border};
    border-radius: 0px;
}}

QFrame#footer {{
    background-color: {t.surface};
    border: none;
    border-top: 1px solid {t.border};
    border-radius: 0px;
}}

QFrame#surface {{
    background-color: {t.surface};
    border: 1px solid {t.border};
    border-radius: 10px;
}}

QFrame#softSurface {{
    background-color: {t.soft_surface};
    border: 1px solid {t.border};
    border-radius: 10px;
}}

QFrame#notice {{
    background-color: {t.notice_bg};
    border: 1px solid {t.notice_border};
    border-radius: 8px;
}}

QFrame[frameShape="4"], QFrame[frameShape="5"] {{
    color: {t.divider};
    background-color: {t.divider};
    border: none;
}}

/* ---------- Typography Hierarchy ---------- */
QLabel {{
    background: transparent;
    border: none;
    color: {t.ink};
    font-size: {t.base_font_px}px;
}}

QLabel:disabled {{
    color: {t.disabled_fg};
}}

QLabel#brand {{
    font-size: 18px;
    font-weight: 600;
    color: {t.ink};
}}

QLabel#pageTitle {{
    font-size: 26px;
    font-weight: 600;
    color: {t.ink};
}}

QLabel#sectionTitle {{
    font-size: 17px;
    font-weight: 600;
    color: {t.ink};
}}

QLabel#fieldLabel {{
    font-size: 13px;
    font-weight: 600;
    color: {t.ink};
}}

QLabel#muted {{
    font-size: 13px;
    font-weight: 400;
    color: {t.muted};
}}

QLabel#eyebrow {{
    font-size: 11px;
    font-weight: 600;
    color: {t.muted};
}}

QLabel#small {{
    font-size: 12px;
    font-weight: 400;
    color: {t.muted};
}}

QLabel#accent {{
    color: {t.accent};
    font-weight: 700;
}}

QLabel#dangerText {{
    color: {t.danger_fg};
    font-weight: 600;
}}

QLabel#noticeText {{
    color: {t.notice_fg};
    font-weight: 500;
}}

/* ---------- Buttons (QPushButton & QToolButton) ---------- */
QPushButton, QToolButton {{
    background-color: {t.surface};
    color: {t.ink};
    border: 1px solid {t.control_border};
    border-radius: 8px;
    padding: 0px 14px;
    min-height: 34px;
    font-size: 14px;
    font-weight: 500;
}}

QPushButton:hover, QToolButton:hover {{
    background-color: {t.surface_hover};
    border-color: {t.muted};
}}

QPushButton:pressed, QToolButton:pressed {{
    background-color: {t.soft_surface};
    border-color: {t.muted};
}}

QPushButton:focus, QToolButton:focus {{
    border: 2px solid {t.accent};
    padding: 0px 13px;
    min-height: 32px;
}}

QPushButton:disabled, QToolButton:disabled {{
    background-color: {t.disabled_bg};
    color: {t.disabled_fg};
    border-color: {t.control_border};
}}

QPushButton#updateAvailable:enabled {{
    background-color: {t.accent_soft};
    color: {t.accent_ink};
    border: 1px solid {t.accent_soft_border};
    font-weight: 600;
    font-size: 13px;
    min-height: 30px;
    padding: 0px 11px;
}}

QPushButton#updateAvailable:hover:enabled, QPushButton#updateAvailable:focus:enabled {{
    background-color: {t.accent_selection};
    border-color: {t.accent};
}}

/* Primary: 40px total height, 8px radius */
QPushButton#primary, QToolButton#primary {{
    background-color: {t.accent};
    color: {t.on_accent};
    border: 1px solid {t.accent};
    border-radius: 8px;
    padding: 0px 18px;
    min-height: 38px;
    font-size: 14px;
    font-weight: 600;
}}

QPushButton#primary:hover, QToolButton#primary:hover {{
    background-color: {t.accent_hover};
    border-color: {t.accent_hover};
}}

QPushButton#primary:pressed, QToolButton#primary:pressed {{
    background-color: {t.accent_pressed};
    border-color: {t.accent_pressed};
}}

QToolButton#primary:focus {{
    border: 2px solid {t.on_accent};
    padding: 0px 17px;
    min-height: 36px;
}}

QPushButton#primary:disabled, QToolButton#primary:disabled {{
    background-color: {t.disabled_bg};
    color: {t.disabled_fg};
    border-color: {t.control_border};
}}

/* Secondary: 36px total height (34px inner + 2px border), 8px radius */
QPushButton#secondary, QToolButton#secondary {{
    background-color: {t.surface};
    color: {t.ink};
    border: 1px solid {t.control_border};
    border-radius: 8px;
    padding: 0px 14px;
    min-height: 34px;
    font-size: 14px;
    font-weight: 500;
}}

QPushButton#secondary:hover, QToolButton#secondary:hover {{
    background-color: {t.surface_hover};
    border-color: {t.muted};
}}

QPushButton#secondary:pressed, QToolButton#secondary:pressed {{
    background-color: {t.soft_surface};
    border-color: {t.muted};
}}

QPushButton#secondary:focus, QToolButton#secondary:focus {{
    border: 2px solid {t.accent};
    padding: 0px 13px;
    min-height: 32px;
}}

QPushButton#secondary:disabled, QToolButton#secondary:disabled {{
    background-color: {t.disabled_bg};
    color: {t.disabled_fg};
    border-color: {t.control_border};
}}

/* Quiet: borderless hover */
QPushButton#quiet, QToolButton#quiet {{
    background-color: transparent;
    color: {t.ink_secondary};
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 0px 10px;
    min-height: 32px;
    font-size: 14px;
    font-weight: 500;
}}

QPushButton#quiet:hover, QToolButton#quiet:hover {{
    background-color: {t.quiet_hover};
    color: {t.ink};
    border-color: transparent;
}}

QPushButton#quiet:pressed, QToolButton#quiet:pressed {{
    background-color: {t.quiet_pressed};
    color: {t.ink};
}}

QPushButton#quiet:focus, QToolButton#quiet:focus {{
    border: 1px solid {t.accent};
    background-color: {t.accent_soft};
    color: {t.ink};
}}

QPushButton#quiet:disabled, QToolButton#quiet:disabled {{
    background-color: transparent;
    color: {t.disabled_fg};
    border-color: transparent;
}}

/* Danger: soft red outline */
QPushButton#danger, QToolButton#danger {{
    background-color: {t.surface};
    color: {t.danger_fg};
    border: 1px solid {t.danger_border};
    border-radius: 8px;
    padding: 0px 14px;
    min-height: 34px;
    font-size: 14px;
    font-weight: 600;
}}

QPushButton#danger:hover, QToolButton#danger:hover {{
    background-color: {t.danger_bg};
    border-color: {t.danger_border_hover};
}}

QPushButton#danger:pressed, QToolButton#danger:pressed {{
    background-color: {t.danger_pressed};
    border-color: {t.danger_fg};
}}

QPushButton#danger:focus, QToolButton#danger:focus {{
    border: 2px solid {t.danger_fg};
    padding: 0px 13px;
    min-height: 32px;
}}

QPushButton#danger:disabled, QToolButton#danger:disabled {{
    background-color: {t.disabled_bg};
    color: {t.disabled_fg};
    border-color: {t.control_border};
}}

/* Icon Button: 32x32 compact icon-only button */
QPushButton#iconButton, QToolButton#iconButton {{
    background-color: transparent;
    color: {t.muted};
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 0px;
    min-width: 30px;
    min-height: 30px;
}}

QToolButton#iconButton {{
    min-width: 27px;
    min-height: 27px;
}}

QPushButton#iconButton:hover, QToolButton#iconButton:hover {{
    background-color: {t.quiet_hover};
    color: {t.ink};
}}

QPushButton#iconButton:pressed, QToolButton#iconButton:pressed {{
    background-color: {t.quiet_pressed};
    color: {t.ink};
}}

QPushButton#iconButton:focus, QToolButton#iconButton:focus {{
    border: 1px solid {t.accent};
    background-color: {t.accent_soft};
}}

QPushButton#iconButton:disabled, QToolButton#iconButton:disabled {{
    background-color: transparent;
    color: {t.disabled_fg};
}}

QPushButton:checked, QToolButton:checked,
QPushButton#quiet:checked, QToolButton#quiet:checked {{
    background-color: {t.accent_soft};
    color: {t.accent_ink};
    border-color: {t.accent};
}}

QPushButton:checked:focus, QToolButton:checked:focus,
QPushButton#quiet:checked:focus, QToolButton#quiet:checked:focus {{
    background-color: {t.accent_selection};
    border-color: {t.ink};
}}

QPushButton:checked:disabled, QToolButton:checked:disabled,
QPushButton#quiet:checked:disabled, QToolButton#quiet:checked:disabled {{
    background-color: {t.disabled_bg};
    color: {t.disabled_fg};
    border-color: {t.disabled_fg};
}}

QPushButton#quiet:focus:pressed, QToolButton#quiet:focus:pressed,
QPushButton#iconButton:focus:pressed, QToolButton#iconButton:focus:pressed {{
    background-color: {t.quiet_pressed};
}}

QToolButton#iconButton::menu-indicator {{
    image: none;
    width: 0px;
}}

/* Qt's fallback file picker packs an icon into each square toolbar button. */
QFileDialog QToolButton {{
    padding: 0px;
    min-width: 30px;
    min-height: 30px;
}}

/* ---------- Text Inputs & Search ---------- */
QLineEdit, QPlainTextEdit, QTextEdit {{
    background-color: {t.surface};
    color: {t.ink};
    placeholder-text-color: {t.subtle};
    border: 1px solid {t.control_border};
    border-radius: 7px;
    padding: 5px 10px;
    selection-background-color: {t.accent};
    selection-color: {t.on_accent};
    font-size: 14px;
}}

QLineEdit {{
    min-height: 24px;
}}

QLineEdit:hover, QPlainTextEdit:hover, QTextEdit:hover {{
    border-color: {t.muted};
}}

QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus {{
    border: 1px solid {t.accent};
}}

QLineEdit:read-only:enabled, QLineEdit#search:read-only:enabled,
QPlainTextEdit:read-only:enabled, QTextEdit:read-only:enabled {{
    background-color: {t.soft_surface};
}}

QLineEdit:disabled, QLineEdit#search:disabled, QPlainTextEdit:disabled, QTextEdit:disabled {{
    background-color: {t.disabled_bg};
    color: {t.disabled_fg};
    border-color: {t.control_border};
}}

QAbstractSpinBox QLineEdit, QComboBox QLineEdit,
QAbstractSpinBox QLineEdit:read-only:enabled, QComboBox QLineEdit:read-only:enabled {{
    background: transparent;
    border: none;
    border-radius: 0px;
    padding: 0px 4px;
    min-height: 0px;
}}

QLineEdit QToolButton {{
    background: transparent;
    border: none;
    border-radius: 4px;
    padding: 0px;
    min-width: 0px;
    min-height: 0px;
}}

QLineEdit QToolButton:hover {{
    background-color: {t.soft_surface};
    border: none;
}}

QLineEdit#search {{
    background-color: {t.surface};
    color: {t.ink};
    border: 1px solid {t.control_border};
    border-radius: 8px;
    padding: 0px 10px;
    min-height: 34px;
    font-size: 14px;
}}

QLineEdit#search:hover {{
    border-color: {t.muted};
}}

QLineEdit#search:focus {{
    border: 2px solid {t.accent};
    padding: 0px 9px;
    min-height: 32px;
}}

/* ---------- ComboBox Popup (Frames & Arrows Drawn by _DesignProxyStyle) ---------- */
QComboBox QAbstractItemView {{
    background-color: {t.surface};
    color: {t.ink};
    border: 1px solid {t.control_border};
    border-radius: 8px;
    padding: 4px;
    outline: 0;
    selection-background-color: {t.accent_soft};
    selection-color: {t.ink};
}}

QComboBox QAbstractItemView::item {{
    min-height: 30px;
    padding: 3px 9px;
    border: 1px solid transparent;
    border-radius: 5px;
}}

QComboBox QAbstractItemView::item:hover {{
    background-color: {t.surface_hover};
}}

QComboBox QAbstractItemView::item:selected {{
    background-color: {t.accent_soft};
    color: {t.accent_ink};
    border-color: {t.accent};
}}

QComboBox QAbstractItemView::item:disabled {{
    color: {t.disabled_fg};
    background: transparent;
}}

/* ---------- Checkboxes & Radio Buttons (Indicators Drawn by _DesignProxyStyle) ---------- */
QCheckBox, QRadioButton {{
    background: transparent;
    color: {t.ink};
    spacing: 8px;
    font-size: 14px;
}}

QCheckBox:disabled, QRadioButton:disabled {{
    color: {t.disabled_fg};
}}

/* ---------- Menus & Tooltips ---------- */
QMenuBar {{
    background-color: {t.surface};
    color: {t.ink};
    border-bottom: 1px solid {t.border};
    padding: 2px 6px;
}}

QMenuBar::item {{
    background: transparent;
    padding: 5px 10px;
    border-radius: 6px;
}}

QMenuBar::item:selected {{
    background-color: {t.soft_surface};
}}

QMenu {{
    background-color: {t.surface};
    color: {t.ink};
    border: 1px solid {t.control_border};
    border-radius: 8px;
    padding: 5px;
}}

QMenu::item {{
    padding: 5px 13px;
    border: 1px solid transparent;
    border-radius: 5px;
    background: transparent;
}}

QMenu::item:selected {{
    background-color: {t.accent_soft};
    color: {t.accent_ink};
    border-color: {t.accent};
}}

QMenu::item:disabled {{
    color: {t.disabled_fg};
    background: transparent;
}}

QMenu::separator {{
    height: 1px;
    background-color: {t.divider};
    margin: 5px 8px;
}}

QToolTip {{
    background-color: {t.soft_surface if t.dark else t.ink};
    color: {t.ink if t.dark else t.surface};
    border: 1px solid {t.control_border};
    border-radius: 6px;
    padding: 6px 10px;
    font-size: 12px;
}}

/* ---------- Tables & Headings ---------- */
QTableView, QTableWidget {{
    background-color: {t.surface};
    alternate-background-color: {t.surface_subtle};
    color: {t.ink};
    border: 1px solid {t.border};
    border-radius: 8px;
    gridline-color: {t.divider};
    selection-background-color: {t.accent};
    selection-color: {t.on_accent};
    outline: 0;
}}

QTableView::item, QTableWidget::item {{
    padding: 6px 10px;
    border: none;
}}

QTableView::item:hover, QListView::item:hover, QTreeView::item:hover {{
    background-color: {t.surface_hover};
}}

QTableView::item:selected, QListView::item:selected, QTreeView::item:selected {{
    background-color: {t.accent};
    color: {t.on_accent};
}}

QTableView::item:selected:!active, QListView::item:selected:!active,
QTreeView::item:selected:!active {{
    background-color: {t.muted};
    color: {t.surface};
}}

QTableView::item:focus {{
    border: 1px solid {t.accent};
    padding: 5px 9px;
}}

QTableView::item:selected:focus {{
    border-color: {t.on_accent};
}}

QHeaderView {{
    background-color: {t.surface_subtle};
    border: none;
}}

QHeaderView::section {{
    background-color: {t.surface_subtle};
    color: {t.muted};
    font-size: 12px;
    font-weight: 600;
    padding: 8px 10px;
    border: none;
    border-bottom: 1px solid {t.border};
    border-right: 1px solid {t.divider};
}}

QHeaderView::section:last {{
    border-right: none;
}}

QHeaderView::section:hover {{
    background-color: {t.soft_surface};
    color: {t.ink};
}}

QTableCornerButton::section {{
    background-color: {t.surface_subtle};
    border: none;
    border-bottom: 1px solid {t.border};
    border-right: 1px solid {t.divider};
}}

/* ---------- Scroll Areas & Scroll Bars ---------- */
QScrollArea {{
    /* Keep keyboard scrolling without framing the whole panel on a click. */
    qproperty-focusPolicy: TabFocus;
    background: transparent;
    border: 1px solid transparent;
}}

QScrollArea:focus {{
    border-color: {t.accent};
}}

QScrollArea > QWidget > QWidget {{
    background: transparent;
}}

QScrollBar:vertical {{
    background: transparent;
    width: 10px;
    margin: 2px;
}}

QScrollBar::handle:vertical {{
    background-color: {t.control_border};
    border-radius: 4px;
    min-height: 28px;
}}

QScrollBar::handle:vertical:hover {{
    background-color: {t.muted};
}}

QScrollBar::handle:vertical:pressed {{
    background-color: {t.ink_secondary};
}}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: none;
    border: none;
    height: 0px;
}}

QScrollBar:horizontal {{
    background: transparent;
    height: 10px;
    margin: 2px;
}}

QScrollBar::handle:horizontal {{
    background-color: {t.control_border};
    border-radius: 4px;
    min-width: 28px;
}}

QScrollBar::handle:horizontal:hover {{
    background-color: {t.muted};
}}

QScrollBar::handle:horizontal:pressed {{
    background-color: {t.ink_secondary};
}}

QScrollBar::handle:disabled {{
    background-color: {t.disabled_fg};
}}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: none;
    border: none;
    width: 0px;
}}

/* ---------- Supporting Controls ---------- */
/* Fusion lightens the highlight behind inline progress labels. */
QProgressBar[textVisible="true"] {{
    selection-background-color: {t.accent_hover};
    selection-color: {t.on_accent};
}}

QProgressBar[textVisible="true"]:disabled {{
    selection-background-color: {t.muted};
}}

QProgressBar[textVisible="false"] {{
    background-color: {t.track};
    border: 1px solid {t.control_border};
    border-radius: 5px;
    min-height: 6px;
    max-height: 8px;
}}

QProgressBar[textVisible="false"]::chunk {{
    background-color: {t.accent};
    border-radius: 4px;
}}

QTabWidget::pane {{
    border: none;
    border-top: 1px solid {t.border};
    background: transparent;
}}

QTabBar::tab {{
    background: transparent;
    color: {t.ink_secondary};
    border: none;
    border-bottom: 2px solid transparent;
    padding: 8px 14px;
    font-weight: 500;
}}

QTabBar::tab:hover {{
    color: {t.ink};
}}

QTabBar::tab:selected {{
    color: {t.accent};
    border-bottom: 2px solid {t.accent};
    font-weight: 600;
}}

QTabBar::tab:disabled {{
    color: {t.disabled_fg};
    font-style: italic;
}}

QSplitter::handle {{
    background: transparent;
}}

QSplitter::handle:hover {{
    background-color: {t.border};
}}

QStatusBar {{
    background-color: {t.surface};
    color: {t.muted};
    border-top: 1px solid {t.border};
}}

QStatusBar::item {{
    border: none;
}}
""".strip()


@lru_cache(maxsize=2)
def _stylesheet(theme: DesignTokens) -> str:
    return build_stylesheet(theme)


def apply_design(window: QWidget, *, dark: bool | None = None) -> None:
    """Apply a theme to a window; new dialogs inherit the current appearance.

    Set ``dark`` at startup and on appearance changes. The application palette
    also covers popup windows outside the stylesheet's widget tree.
    """
    global _active_tokens
    if dark is not None:
        _active_tokens = DARK_TOKENS if dark else LIGHT_TOKENS
    _ensure_offscreen_fonts()
    palette = build_palette()
    font = make_font()

    app = QApplication.instance()
    if isinstance(app, QApplication):
        # Qt 6.8+ can also request matching native window chrome on Windows.
        if dark is not None and hasattr(app.styleHints(), "setColorScheme"):
            app.styleHints().setColorScheme(Qt.ColorScheme.Dark if dark else Qt.ColorScheme.Light)
        if not isinstance(app.style(), _DesignProxyStyle):
            app.setStyle(_DesignProxyStyle())
        if app.palette() != palette:
            app.setPalette(palette)
        if app.font() != font:
            app.setFont(font)

    window.setPalette(palette)
    window.setFont(font)
    window.setStyleSheet(_stylesheet(tokens()))


__all__ = [
    "DesignTokens",
    "LIGHT_TOKENS",
    "DARK_TOKENS",
    "tokens",
    "apply_design",
    "build_palette",
    "build_stylesheet",
    "make_font",
]
