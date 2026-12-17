"""Crisp vector icon library rendered via QPainter in a 24x24 stroke grid.

Zero external asset files, zero emoji, zero QtSvg dependency. Every icon uses
rounded strokes in a 24x24 viewBox and renders native 1x and 2x HiDPI
pixmaps (plus muted disabled states) for sharp display on Windows and offscreen.
"""

from __future__ import annotations

import math
from collections.abc import Callable

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QGuiApplication,
    QIcon,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QLineEdit

from ras_parallel_runner.ui.design import tokens

DEFAULT_ICON_SIZE = 18
_VIEWBOX = 24.0
_STROKE_WIDTH = 2.2

_DrawFn = Callable[[QPainter, QColor], None]


def _poly(points: list[tuple[float, float]], *, closed: bool = False) -> QPainterPath:
    path = QPainterPath()
    if not points:
        return path
    path.moveTo(points[0][0], points[0][1])
    for x, y in points[1:]:
        path.lineTo(x, y)
    if closed:
        path.closeSubpath()
    return path


def _dot(painter: QPainter, color: QColor, cx: float, cy: float, radius: float = 1.05) -> None:
    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QBrush(color))
    painter.drawEllipse(QPointF(cx, cy), radius, radius)
    painter.restore()


def _draw_folder(p: QPainter, _c: QColor) -> None:
    path = QPainterPath()
    path.moveTo(3.0, 7.2)
    path.arcTo(QRectF(3.0, 5.2, 4.0, 4.0), 180.0, -90.0)
    path.lineTo(9.2, 5.2)
    path.lineTo(11.0, 7.2)
    path.lineTo(19.0, 7.2)
    path.arcTo(QRectF(17.0, 7.2, 4.0, 4.0), 90.0, -90.0)
    path.lineTo(21.0, 17.2)
    path.arcTo(QRectF(17.0, 15.2, 4.0, 4.0), 0.0, -90.0)
    path.lineTo(5.0, 19.2)
    path.arcTo(QRectF(3.0, 15.2, 4.0, 4.0), 270.0, -90.0)
    path.closeSubpath()
    p.drawPath(path)


def _draw_folder_open(p: QPainter, _c: QColor) -> None:
    back = QPainterPath()
    back.moveTo(3.0, 17.4)
    back.lineTo(3.0, 7.0)
    back.arcTo(QRectF(3.0, 5.0, 4.0, 4.0), 180.0, -90.0)
    back.lineTo(9.0, 5.0)
    back.lineTo(10.8, 7.0)
    back.lineTo(17.2, 7.0)
    back.arcTo(QRectF(15.2, 7.0, 4.0, 4.0), 90.0, -90.0)
    back.lineTo(19.2, 10.0)
    p.drawPath(back)

    flap = QPainterPath()
    flap.moveTo(3.2, 17.6)
    flap.lineTo(5.2, 11.4)
    flap.quadTo(5.6, 10.2, 6.9, 10.2)
    flap.lineTo(19.8, 10.2)
    flap.quadTo(21.1, 10.2, 20.7, 11.5)
    flap.lineTo(19.0, 17.6)
    flap.quadTo(18.6, 19.0, 17.1, 19.0)
    flap.lineTo(4.7, 19.0)
    flap.quadTo(3.0, 19.0, 3.2, 17.6)
    p.drawPath(flap)


def _draw_file(p: QPainter, _c: QColor) -> None:
    body = QPainterPath()
    body.moveTo(14.0, 3.2)
    body.lineTo(6.8, 3.2)
    body.arcTo(QRectF(4.8, 3.2, 4.0, 4.0), 90.0, 90.0)
    body.lineTo(4.8, 18.8)
    body.arcTo(QRectF(4.8, 16.8, 4.0, 4.0), 180.0, 90.0)
    body.lineTo(17.2, 20.8)
    body.arcTo(QRectF(15.2, 16.8, 4.0, 4.0), 270.0, 90.0)
    body.lineTo(19.2, 8.4)
    body.closeSubpath()
    p.drawPath(body)
    p.drawPath(_poly([(14.0, 3.4), (14.0, 8.4), (19.0, 8.4)]))


def _draw_upload(p: QPainter, _c: QColor) -> None:
    tray = QPainterPath()
    tray.moveTo(4.2, 15.8)
    tray.lineTo(4.2, 17.8)
    tray.arcTo(QRectF(4.2, 15.8, 4.0, 4.0), 180.0, 90.0)
    tray.lineTo(17.8, 19.8)
    tray.arcTo(QRectF(15.8, 15.8, 4.0, 4.0), 270.0, 90.0)
    tray.lineTo(19.8, 15.8)
    p.drawPath(tray)
    p.drawLine(QPointF(12.0, 15.2), QPointF(12.0, 4.4))
    p.drawPath(_poly([(7.8, 8.6), (12.0, 4.4), (16.2, 8.6)]))


def _draw_download(p: QPainter, _c: QColor) -> None:
    tray = QPainterPath()
    tray.moveTo(4.2, 15.8)
    tray.lineTo(4.2, 17.8)
    tray.arcTo(QRectF(4.2, 15.8, 4.0, 4.0), 180.0, 90.0)
    tray.lineTo(17.8, 19.8)
    tray.arcTo(QRectF(15.8, 15.8, 4.0, 4.0), 270.0, 90.0)
    tray.lineTo(19.8, 15.8)
    p.drawPath(tray)
    p.drawLine(QPointF(12.0, 4.4), QPointF(12.0, 14.8))
    p.drawPath(_poly([(7.8, 10.6), (12.0, 14.8), (16.2, 10.6)]))


def _draw_clock(p: QPainter, _c: QColor) -> None:
    p.drawEllipse(QPointF(12.0, 12.0), 8.6, 8.6)
    p.drawPath(_poly([(12.0, 7.4), (12.0, 12.0), (15.4, 13.8)]))


def _draw_close(p: QPainter, _c: QColor) -> None:
    p.drawLine(QPointF(6.2, 6.2), QPointF(17.8, 17.8))
    p.drawLine(QPointF(17.8, 6.2), QPointF(6.2, 17.8))


def _draw_check(p: QPainter, _c: QColor) -> None:
    p.drawPath(_poly([(4.8, 12.4), (9.6, 17.2), (19.2, 7.2)]))


def _draw_arrow_right(p: QPainter, _c: QColor) -> None:
    p.drawLine(QPointF(4.6, 12.0), QPointF(19.0, 12.0))
    p.drawPath(_poly([(13.4, 6.4), (19.0, 12.0), (13.4, 17.6)]))


def _draw_arrow_left(p: QPainter, _c: QColor) -> None:
    p.drawLine(QPointF(19.4, 12.0), QPointF(5.0, 12.0))
    p.drawPath(_poly([(10.6, 6.4), (5.0, 12.0), (10.6, 17.6)]))


def _draw_arrow_up(p: QPainter, _c: QColor) -> None:
    p.drawLine(QPointF(12.0, 19.4), QPointF(12.0, 5.0))
    p.drawPath(_poly([(6.4, 10.6), (12.0, 5.0), (17.6, 10.6)]))


def _draw_chevron_down(p: QPainter, _c: QColor) -> None:
    p.drawPath(_poly([(6.2, 9.2), (12.0, 15.0), (17.8, 9.2)]))


def _draw_chevron_right(p: QPainter, _c: QColor) -> None:
    p.drawPath(_poly([(9.2, 6.2), (15.0, 12.0), (9.2, 17.8)]))


def _draw_settings(p: QPainter, _c: QColor) -> None:
    # Symmetric 6-tooth gear with crisp inner bearing circle.
    p.drawEllipse(QPointF(12.0, 12.0), 3.1, 3.1)
    teeth = 6
    r_inner = 6.7
    r_outer = 9.0
    points: list[tuple[float, float]] = []
    step = 2.0 * math.pi / teeth
    for i in range(teeth):
        base = i * step - math.pi / 2.0
        for angle, radius in (
            (base - step * 0.28, r_inner),
            (base - step * 0.16, r_outer),
            (base + step * 0.16, r_outer),
            (base + step * 0.28, r_inner),
        ):
            points.append((12.0 + math.cos(angle) * radius, 12.0 + math.sin(angle) * radius))
    p.drawPath(_poly(points, closed=True))


def _draw_more(p: QPainter, c: QColor) -> None:
    for x in (5.0, 12.0, 19.0):
        _dot(p, c, x, 12.0, 2.3)


def _draw_moon(p: QPainter, _c: QColor) -> None:
    crescent = QPainterPath(QPointF(20.8, 13.6))
    crescent.cubicTo(19.9, 18.6, 15.1, 21.8, 10.2, 20.8)
    crescent.cubicTo(5.3, 19.8, 2.1, 15.1, 3.2, 10.2)
    crescent.cubicTo(4.0, 6.5, 6.9, 3.8, 10.5, 3.2)
    crescent.cubicTo(7.4, 10.1, 13.9, 16.6, 20.8, 13.6)
    p.drawPath(crescent)


def _draw_sun(p: QPainter, _c: QColor) -> None:
    center = QPointF(12, 12)
    p.drawEllipse(center, 4.1, 4.1)
    for i in range(8):
        angle = i * math.pi / 4
        direction = QPointF(math.cos(angle), math.sin(angle))
        p.drawLine(center + direction * 7, center + direction * 10)


def _draw_refresh(p: QPainter, _c: QColor) -> None:
    arc = QPainterPath()
    rect = QRectF(4.2, 4.2, 15.6, 15.6)
    arc.arcMoveTo(rect, 38.0)
    arc.arcTo(rect, 38.0, 294.0)
    p.drawPath(arc)
    p.drawPath(_poly([(19.6, 4.8), (19.2, 9.2), (14.8, 8.8)]))


def _draw_search(p: QPainter, _c: QColor) -> None:
    p.drawEllipse(QPointF(10.6, 10.6), 6.2, 6.2)
    p.drawLine(QPointF(15.2, 15.2), QPointF(19.8, 19.8))


def _draw_play(p: QPainter, _c: QColor) -> None:
    p.drawPath(_poly([(7.2, 5.2), (18.8, 12.0), (7.2, 18.8)], closed=True))


def _draw_pause(p: QPainter, _c: QColor) -> None:
    for x in (8.0, 16.0):
        p.drawLine(QPointF(x, 5.8), QPointF(x, 18.2))


def _draw_stop(p: QPainter, _c: QColor) -> None:
    p.drawRoundedRect(QRectF(5.8, 5.8, 12.4, 12.4), 2.2, 2.2)


def _draw_summary(p: QPainter, _c: QColor) -> None:
    p.drawRoundedRect(QRectF(4.0, 4.0, 16.0, 16.0), 2.6, 2.6)
    p.drawLine(QPointF(8.2, 15.8), QPointF(8.2, 12.2))
    p.drawLine(QPointF(12.0, 15.8), QPointF(12.0, 8.4))
    p.drawLine(QPointF(15.8, 15.8), QPointF(15.8, 10.6))


def _draw_log(p: QPainter, _c: QColor) -> None:
    p.drawRoundedRect(QRectF(3.6, 4.6, 16.8, 14.8), 2.4, 2.4)
    p.drawPath(_poly([(7.2, 9.4), (10.0, 12.0), (7.2, 14.6)]))
    p.drawLine(QPointF(12.4, 14.6), QPointF(16.8, 14.6))


def _draw_info(p: QPainter, c: QColor) -> None:
    p.drawEllipse(QPointF(12.0, 12.0), 8.6, 8.6)
    p.drawLine(QPointF(12.0, 11.4), QPointF(12.0, 16.2))
    _dot(p, c, 12.0, 8.1, 1.05)


def _draw_warning(p: QPainter, c: QColor) -> None:
    tri = QPainterPath()
    tri.moveTo(10.6, 4.8)
    tri.quadTo(12.0, 2.8, 13.4, 4.8)
    tri.lineTo(20.4, 17.4)
    tri.quadTo(21.4, 19.4, 19.1, 19.4)
    tri.lineTo(4.9, 19.4)
    tri.quadTo(2.6, 19.4, 3.6, 17.4)
    tri.closeSubpath()
    p.drawPath(tri)
    p.drawLine(QPointF(12.0, 9.4), QPointF(12.0, 13.5))
    _dot(p, c, 12.0, 16.5, 1.05)


def _draw_shield(p: QPainter, _c: QColor) -> None:
    shield = QPainterPath()
    shield.moveTo(12.0, 3.2)
    shield.lineTo(19.4, 6.0)
    shield.lineTo(19.4, 11.4)
    shield.cubicTo(19.4, 16.1, 16.1, 19.2, 12.0, 20.8)
    shield.cubicTo(7.9, 19.2, 4.6, 16.1, 4.6, 11.4)
    shield.lineTo(4.6, 6.0)
    shield.closeSubpath()
    p.drawPath(shield)


def _draw_cpu(p: QPainter, _c: QColor) -> None:
    p.drawRoundedRect(QRectF(6.8, 6.8, 10.4, 10.4), 1.8, 1.8)
    p.drawRoundedRect(QRectF(10.0, 10.0, 4.0, 4.0), 0.7, 0.7)
    for offset in (9.4, 14.6):
        p.drawLine(QPointF(offset, 3.6), QPointF(offset, 6.6))
        p.drawLine(QPointF(offset, 17.4), QPointF(offset, 20.4))
        p.drawLine(QPointF(3.6, offset), QPointF(6.6, offset))
        p.drawLine(QPointF(17.4, offset), QPointF(20.4, offset))


def _draw_drive(p: QPainter, c: QColor) -> None:
    p.drawRoundedRect(QRectF(3.8, 5.6, 16.4, 12.8), 2.4, 2.4)
    p.drawLine(QPointF(4.0, 13.2), QPointF(20.0, 13.2))
    _dot(p, c, 7.2, 15.8, 1.0)
    _dot(p, c, 10.4, 15.8, 1.0)


def _draw_layers(p: QPainter, _c: QColor) -> None:
    p.drawPath(
        _poly([(12.0, 4.2), (20.0, 8.4), (12.0, 12.6), (4.0, 8.4)], closed=True)
    )
    p.drawPath(_poly([(4.0, 12.4), (12.0, 16.6), (20.0, 12.4)]))
    p.drawPath(_poly([(4.0, 16.4), (12.0, 20.6), (20.0, 16.4)]))


def _draw_external(p: QPainter, _c: QColor) -> None:
    box = QPainterPath()
    box.moveTo(13.6, 5.6)
    box.lineTo(7.2, 5.6)
    box.arcTo(QRectF(5.2, 5.6, 4.0, 4.0), 90.0, 90.0)
    box.lineTo(5.2, 16.8)
    box.arcTo(QRectF(5.2, 14.8, 4.0, 4.0), 180.0, 90.0)
    box.lineTo(16.4, 18.8)
    box.arcTo(QRectF(14.4, 14.8, 4.0, 4.0), 270.0, 90.0)
    box.lineTo(18.4, 10.6)
    p.drawPath(box)
    p.drawLine(QPointF(11.4, 12.6), QPointF(19.2, 4.8))
    p.drawPath(_poly([(14.8, 4.8), (19.2, 4.8), (19.2, 9.2)]))


def _draw_plus(p: QPainter, _c: QColor) -> None:
    p.drawLine(QPointF(12.0, 5.2), QPointF(12.0, 18.8))
    p.drawLine(QPointF(5.2, 12.0), QPointF(18.8, 12.0))


def _draw_trash(p: QPainter, _c: QColor) -> None:
    p.drawLine(QPointF(4.4, 6.8), QPointF(19.6, 6.8))
    p.drawPath(_poly([(9.0, 6.8), (9.0, 4.6), (15.0, 4.6), (15.0, 6.8)]))
    body = QPainterPath()
    body.moveTo(6.2, 6.8)
    body.lineTo(7.1, 18.2)
    body.quadTo(7.2, 19.6, 8.6, 19.6)
    body.lineTo(15.4, 19.6)
    body.quadTo(16.8, 19.6, 16.9, 18.2)
    body.lineTo(17.8, 6.8)
    p.drawPath(body)
    p.drawLine(QPointF(10.2, 10.6), QPointF(10.2, 16.0))
    p.drawLine(QPointF(13.8, 10.6), QPointF(13.8, 16.0))


def _draw_menu(p: QPainter, _c: QColor) -> None:
    p.drawLine(QPointF(4.2, 6.6), QPointF(19.8, 6.6))
    p.drawLine(QPointF(4.2, 12.0), QPointF(19.8, 12.0))
    p.drawLine(QPointF(4.2, 17.4), QPointF(19.8, 17.4))


def _draw_circle_check(p: QPainter, _c: QColor) -> None:
    p.drawEllipse(QPointF(12.0, 12.0), 8.6, 8.6)
    p.drawPath(_poly([(8.4, 12.2), (10.9, 14.7), (15.8, 9.6)]))


def _draw_help(p: QPainter, c: QColor) -> None:
    p.drawEllipse(QPointF(12.0, 12.0), 8.6, 8.6)
    q = QPainterPath()
    q.moveTo(9.4, 9.4)
    q.cubicTo(9.4, 7.6, 10.7, 6.8, 12.1, 6.8)
    q.cubicTo(13.8, 6.8, 14.8, 7.8, 14.8, 9.2)
    q.cubicTo(14.8, 10.6, 13.7, 11.2, 12.6, 11.8)
    q.quadTo(12.0, 12.1, 12.0, 13.3)
    p.drawPath(q)
    _dot(p, c, 12.0, 16.5, 1.05)


def _draw_filter(p: QPainter, _c: QColor) -> None:
    p.drawPath(
        _poly(
            [
                (3.8, 5.2),
                (20.2, 5.2),
                (14.0, 12.4),
                (14.0, 18.2),
                (10.0, 19.6),
                (10.0, 12.4),
            ],
            closed=True,
        )
    )


_REGISTRY: dict[str, _DrawFn] = {
    "arrow-left": _draw_arrow_left,
    "arrow-right": _draw_arrow_right,
    "arrow-up": _draw_arrow_up,
    "check": _draw_check,
    "chevron-down": _draw_chevron_down,
    "chevron-right": _draw_chevron_right,
    "circle-check": _draw_circle_check,
    "clock": _draw_clock,
    "close": _draw_close,
    "cpu": _draw_cpu,
    "download": _draw_download,
    "drive": _draw_drive,
    "external": _draw_external,
    "file": _draw_file,
    "filter": _draw_filter,
    "folder": _draw_folder,
    "folder-open": _draw_folder_open,
    "help": _draw_help,
    "info": _draw_info,
    "layers": _draw_layers,
    "log": _draw_log,
    "menu": _draw_menu,
    "moon": _draw_moon,
    "more": _draw_more,
    "pause": _draw_pause,
    "play": _draw_play,
    "plus": _draw_plus,
    "refresh": _draw_refresh,
    "search": _draw_search,
    "settings": _draw_settings,
    "shield": _draw_shield,
    "stop": _draw_stop,
    "summary": _draw_summary,
    "sun": _draw_sun,
    "trash": _draw_trash,
    "upload": _draw_upload,
    "warning": _draw_warning,
}

ICON_NAMES: tuple[str, ...] = tuple(sorted(_REGISTRY))

# Thin, isolated strokes can fall entirely between pixels on a 1× display.
_SIMPLE_STROKES = {
    _draw_arrow_left, _draw_arrow_right, _draw_arrow_up, _draw_chevron_down, _draw_chevron_right,
    _draw_pause, _draw_plus,
}

_ICON_CACHE: dict[tuple[str, str, int, str], QIcon] = {}


def _normalize_name(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def _render_pixmap(draw_fn: _DrawFn, color: QColor, size: int, dpr: float) -> QPixmap:
    pixel_dim = max(1, int(round(size * dpr)))
    image = QImage(pixel_dim, pixel_dim, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)

    painter = QPainter(image)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        scale = pixel_dim / _VIEWBOX
        painter.scale(scale, scale)

        pen = QPen(color)
        width = _STROKE_WIDTH
        if draw_fn in _SIMPLE_STROKES:
            width = max(width, 1.8 / scale)
        pen.setWidthF(width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        draw_fn(painter, color)
    finally:
        painter.end()

    pm = QPixmap.fromImage(image)
    pm.setDevicePixelRatio(dpr)
    return pm


def pixmap(
    name: str,
    color: str | None = None,
    size: int = DEFAULT_ICON_SIZE,
    dpr: float = 2.0,
) -> QPixmap:
    """Render a crisp vector icon directly to a QPixmap.

    Unknown icon names return a null QPixmap harmlessly.
    """
    if QGuiApplication.instance() is None or size <= 0:
        return QPixmap()
    draw_fn = _REGISTRY.get(_normalize_name(name))
    if draw_fn is None:
        return QPixmap()
    qcolor = QColor(color or tokens().muted)
    if not qcolor.isValid():
        qcolor = QColor(tokens().muted)
    return _render_pixmap(draw_fn, qcolor, size, max(1.0, float(dpr)))


def icon(
    name: str,
    color: str | None = None,
    size: int = DEFAULT_ICON_SIZE,
) -> QIcon:
    """Return a crisp 24x24 stroke-based QIcon at logical ``size``.

    Unknown icon names return an empty ``QIcon()`` without raising.
    """
    if QGuiApplication.instance() is None or size <= 0:
        return QIcon()

    canonical = _normalize_name(name)
    draw_fn = _REGISTRY.get(canonical)
    if draw_fn is None:
        return QIcon()

    qcolor = QColor(color or tokens().muted)
    if not qcolor.isValid():
        qcolor = QColor(tokens().muted)

    key = (canonical, qcolor.name(QColor.NameFormat.HexArgb), int(size), tokens().disabled_fg)
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached

    result = QIcon()
    for dpr in (1.0, 2.0):
        result.addPixmap(_render_pixmap(draw_fn, qcolor, size, dpr), QIcon.Mode.Normal)

    disabled_color = QColor(tokens().disabled_fg)
    for dpr in (1.0, 2.0):
        result.addPixmap(
            _render_pixmap(draw_fn, disabled_color, size, dpr),
            QIcon.Mode.Disabled,
        )

    _ICON_CACHE[key] = result
    return result


def add_clear_action(edit: QLineEdit, label: str) -> QAction:
    """Give search and path fields a visible, named alternative to Qt's gray clear icon."""
    action = edit.addAction(icon("close", size=15), QLineEdit.ActionPosition.TrailingPosition)
    action.setText(label)
    action.triggered.connect(edit.clear)
    action.setVisible(bool(edit.text()))
    edit.textChanged.connect(lambda text: action.setVisible(bool(text)))
    return action


def clear_icon_cache() -> None:
    """Clear the rendered icon cache (primarily for tests)."""
    _ICON_CACHE.clear()


__all__ = [
    "DEFAULT_ICON_SIZE",
    "ICON_NAMES",
    "add_clear_action",
    "clear_icon_cache",
    "icon",
    "pixmap",
]
