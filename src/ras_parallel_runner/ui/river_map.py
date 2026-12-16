"""Bespoke QPainter hydraulic GIS map illustration for the WelcomePage hero panel."""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
)
from PySide6.QtWidgets import QSizePolicy, QWidget


def _cubic_point(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    t: float,
) -> tuple[float, float]:
    mt = 1.0 - t
    mt2 = mt * mt
    t2 = t * t
    x = mt2 * mt * p0[0] + 3.0 * mt2 * t * p1[0] + 3.0 * mt * t2 * p2[0] + t2 * t * p3[0]
    y = mt2 * mt * p0[1] + 3.0 * mt2 * t * p1[1] + 3.0 * mt * t2 * p2[1] + t2 * t * p3[1]
    return (x, y)


def _cubic_tangent(
    p0: tuple[float, float],
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    t: float,
) -> tuple[float, float]:
    mt = 1.0 - t
    dx = (
        3.0 * mt * mt * (p1[0] - p0[0])
        + 6.0 * mt * t * (p2[0] - p1[0])
        + 3.0 * t * t * (p3[0] - p2[0])
    )
    dy = (
        3.0 * mt * mt * (p1[1] - p0[1])
        + 6.0 * mt * t * (p2[1] - p1[1])
        + 3.0 * t * t * (p3[1] - p2[1])
    )
    return (dx, dy)


class RiverMapIllustration(QWidget):
    """Bespoke antialiased GIS illustration: meandering river, contours, 2D mesh, and XS cuts."""

    # Two C1-continuous cubic Bezier segments forming a natural S-curve river meander
    _SEG1 = ((0.77, -0.05), (0.74, 0.21), (0.27, 0.19), (0.37, 0.48))
    _SEG2 = ((0.37, 0.48), (0.47, 0.77), (0.78, 0.65), (0.29, 1.06))

    # Slender upper-left tributary joining near the first bend
    _TRIB = ((-0.04, 0.21), (0.13, 0.23), (0.26, 0.29), (0.38, 0.36))

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._drag_state: str = "idle"
        self.setMinimumWidth(280)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def set_drag_state(self, state: str) -> None:
        if self._drag_state != state:
            self._drag_state = state
            self.update()

    def _river_sample(self, s: float) -> tuple[tuple[float, float], tuple[float, float]]:
        """Sample river centerline point and right-hand unit normal at s in [0, 1]."""
        if s <= 0.5:
            t = max(0.0, min(1.0, s * 2.0))
            pos = _cubic_point(*self._SEG1, t)
            tan = _cubic_tangent(*self._SEG1, t)
        else:
            t = max(0.0, min(1.0, (s - 0.5) * 2.0))
            pos = _cubic_point(*self._SEG2, t)
            tan = _cubic_tangent(*self._SEG2, t)
        length = math.hypot(tan[0], tan[1]) or 1.0
        normal = (-tan[1] / length, tan[0] / length)
        return pos, normal

    @staticmethod
    def _pt(u: float, v: float, w: float, h: float) -> QPointF:
        return QPointF(u * w, v * h)

    def _right_rounded_clip(self, w: float, h: float, radius: float = 11.0) -> QPainterPath:
        r = min(radius, w * 0.5, h * 0.5)
        path = QPainterPath()
        path.moveTo(0.0, 0.0)
        path.lineTo(w - r, 0.0)
        path.quadTo(w, 0.0, w, r)
        path.lineTo(w, h - r)
        path.quadTo(w, h, w - r, h)
        path.lineTo(0.0, h)
        path.closeSubpath()
        return path

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        del event
        w = float(self.width())
        h = float(self.height())
        if w <= 2.0 or h <= 2.0:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        painter.setClipPath(self._right_rounded_clip(w, h, radius=11.0))

        self._paint_landscape_base(painter, w, h)
        self._paint_elevation_terraces(painter, w, h)
        self._paint_topographic_contours(painter, w, h)
        self._paint_floodplain_mesh(painter, w, h)
        self._paint_tributary(painter, w, h)
        self._paint_main_river(painter, w, h)
        self._paint_cross_sections(painter, w, h)
        self._paint_cartographic_accents(painter, w, h)

        painter.end()

    def _paint_landscape_base(self, painter: QPainter, w: float, h: float) -> None:
        grad = QLinearGradient(0.0, 0.0, w, h)
        if self._drag_state == "valid":
            grad.setColorAt(0.0, QColor("#F0FAF9"))
            grad.setColorAt(0.55, QColor("#E1F3F1"))
            grad.setColorAt(1.0, QColor("#D5E9EC"))
        elif self._drag_state == "invalid":
            grad.setColorAt(0.0, QColor("#FCF9F2"))
            grad.setColorAt(0.55, QColor("#F2F4F2"))
            grad.setColorAt(1.0, QColor("#E4ECEF"))
        else:
            grad.setColorAt(0.0, QColor("#F6FAFA"))
            grad.setColorAt(0.52, QColor("#E9F4F3"))
            grad.setColorAt(1.0, QColor("#DCEAF0"))
        painter.fillRect(QRectF(0.0, 0.0, w, h), grad)

    def _paint_elevation_terraces(self, painter: QPainter, w: float, h: float) -> None:
        painter.setPen(Qt.PenStyle.NoPen)

        # Upper-left upland slope
        nw_outer = QPainterPath()
        nw_outer.moveTo(0.0, 0.0)
        nw_outer.lineTo(0.58 * w, 0.0)
        nw_outer.cubicTo(0.42 * w, 0.14 * h, 0.18 * w, 0.20 * h, 0.0, 0.56 * h)
        nw_outer.closeSubpath()
        painter.fillPath(nw_outer, QColor(20, 45, 67, 10))

        nw_inner = QPainterPath()
        nw_inner.moveTo(0.0, 0.0)
        nw_inner.lineTo(0.36 * w, 0.0)
        nw_inner.cubicTo(0.24 * w, 0.11 * h, 0.12 * w, 0.15 * h, 0.0, 0.34 * h)
        nw_inner.closeSubpath()
        painter.fillPath(nw_inner, QColor(20, 45, 67, 12))

        # Lower-right upland slope
        se_outer = QPainterPath()
        se_outer.moveTo(w, h)
        se_outer.lineTo(0.46 * w, h)
        se_outer.cubicTo(0.64 * w, 0.86 * h, 0.84 * w, 0.72 * h, w, 0.42 * h)
        se_outer.closeSubpath()
        painter.fillPath(se_outer, QColor(20, 45, 67, 11))

        se_inner = QPainterPath()
        se_inner.moveTo(w, h)
        se_inner.lineTo(0.70 * w, h)
        se_inner.cubicTo(0.82 * w, 0.90 * h, 0.91 * w, 0.80 * h, w, 0.65 * h)
        se_inner.closeSubpath()
        painter.fillPath(se_inner, QColor(20, 45, 67, 13))

        # Upper-right subtle bluff
        ne_bluff = QPainterPath()
        ne_bluff.moveTo(w, 0.0)
        ne_bluff.lineTo(0.86 * w, 0.0)
        ne_bluff.cubicTo(0.88 * w, 0.14 * h, 0.92 * w, 0.24 * h, w, 0.32 * h)
        ne_bluff.closeSubpath()
        painter.fillPath(ne_bluff, QColor(20, 45, 67, 9))

    def _paint_topographic_contours(self, painter: QPainter, w: float, h: float) -> None:
        painter.setBrush(Qt.BrushStyle.NoBrush)

        # (start, ctrl1, ctrl2, end, is_index)
        contours: list[
            tuple[
                tuple[float, float],
                tuple[float, float],
                tuple[float, float],
                tuple[float, float],
                bool,
            ]
        ] = [
            # Northwest valley wall contours
            ((0.20, -0.02), (0.14, 0.08), (0.06, 0.11), (-0.02, 0.19), False),
            ((0.36, -0.02), (0.24, 0.11), (0.12, 0.15), (-0.02, 0.34), True),
            ((0.48, -0.02), (0.34, 0.13), (0.16, 0.18), (-0.02, 0.45), False),
            ((0.58, -0.02), (0.42, 0.14), (0.18, 0.21), (-0.02, 0.56), False),
            ((0.66, -0.02), (0.50, 0.17), (0.15, 0.25), (-0.02, 0.68), True),
            # Mid-left valley bench contours sweeping beneath the bend
            ((-0.02, 0.78), (0.10, 0.69), (0.17, 0.66), (0.22, 0.78), False),
            ((-0.02, 0.90), (0.08, 0.83), (0.14, 0.84), (0.15, 1.02), False),
            # Southeast valley wall contours
            ((0.46, 1.02), (0.64, 0.86), (0.84, 0.72), (1.02, 0.42), True),
            ((0.58, 1.02), (0.74, 0.88), (0.88, 0.76), (1.02, 0.53), False),
            ((0.70, 1.02), (0.82, 0.90), (0.91, 0.80), (1.02, 0.65), True),
            ((0.81, 1.02), (0.89, 0.94), (0.95, 0.87), (1.02, 0.77), False),
            ((0.90, 1.02), (0.95, 0.97), (0.98, 0.93), (1.02, 0.88), False),
            # East / northeast bluff contours
            ((0.86, -0.02), (0.88, 0.14), (0.92, 0.24), (1.02, 0.32), False),
            ((0.92, -0.02), (0.94, 0.10), (0.97, 0.18), (1.02, 0.23), False),
            ((1.02, 0.37), (0.84, 0.45), (0.68, 0.46), (0.64, 0.57), False),
        ]

        index_pen = QPen(QColor(20, 45, 67, 64), 1.05)
        index_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        minor_pen = QPen(QColor(82, 107, 123, 44), 0.78)
        minor_pen.setCapStyle(Qt.PenCapStyle.RoundCap)

        for p0, p1, p2, p3, is_index in contours:
            path = QPainterPath(self._pt(p0[0], p0[1], w, h))
            path.cubicTo(
                self._pt(p1[0], p1[1], w, h),
                self._pt(p2[0], p2[1], w, h),
                self._pt(p3[0], p3[1], w, h),
            )
            painter.setPen(index_pen if is_index else minor_pen)
            painter.drawPath(path)

    def _paint_floodplain_mesh(self, painter: QPainter, w: float, h: float) -> None:
        """Draw a subtle HEC-RAS 2D computational mesh along the meander floodplain."""
        n_along = 16
        lateral_offsets = (-0.145, -0.094, -0.046, 0.0, 0.046, 0.094, 0.145)
        scale = min(w, h)

        grid: list[list[QPointF]] = []
        for i in range(n_along + 1):
            s = 0.03 + 0.94 * (i / n_along)
            (ux, uy), (nx, ny) = self._river_sample(s)
            # Wider inundation envelope in the central meander loop
            envelope = 0.80 + 0.28 * math.sin(math.pi * s)
            row: list[QPointF] = []
            for j, lat in enumerate(lateral_offsets):
                # Deterministic micro-irregularity so mesh reads as unstructured GIS cells
                jitter_n = 0.005 * math.sin(i * 1.9 + j * 2.3)
                jitter_t = 0.005 * math.cos(i * 1.4 - j * 1.7)
                tx, ty = ny, -nx
                off_n = (lat * envelope + jitter_n) * scale
                off_t = jitter_t * scale
                row.append(
                    QPointF(
                        ux * w + nx * off_n + tx * off_t,
                        uy * h + ny * off_n + ty * off_t,
                    )
                )
            grid.append(row)

        n_lat = len(lateral_offsets)
        mesh_alpha_boost = 12 if self._drag_state == "valid" else 0

        for i in range(n_along):
            s_mid = 0.03 + 0.94 * ((i + 0.5) / n_along)
            long_fade = math.sin(math.pi * max(0.05, min(0.95, s_mid)))
            for j in range(n_lat - 1):
                dist_from_center = abs((j + 0.5) - (n_lat - 1) / 2.0) / ((n_lat - 1) / 2.0)
                if dist_from_center > 0.88 and (i % 3 == 0):
                    # Feather outer boundary organically
                    continue

                p00 = grid[i][j]
                p10 = grid[i + 1][j]
                p11 = grid[i + 1][j + 1]
                p01 = grid[i][j + 1]

                cell = QPainterPath(p00)
                cell.lineTo(p10)
                cell.lineTo(p11)
                cell.lineTo(p01)
                cell.closeSubpath()

                depth_factor = max(0.0, 1.0 - dist_from_center) * long_fade
                fill_alpha = int(7 + 22 * depth_factor + mesh_alpha_boost * 0.4)
                stroke_alpha = int(16 + 32 * depth_factor + mesh_alpha_boost * 0.5)

                painter.setPen(QPen(QColor(0, 118, 111, stroke_alpha), 0.65))
                painter.setBrush(QColor(0, 146, 136, fill_alpha))
                painter.drawPath(cell)

                # Subtle cell-center dots in inner computational cells
                if dist_from_center < 0.68 and 0.14 < s_mid < 0.86:
                    cx = (p00.x() + p10.x() + p11.x() + p01.x()) * 0.25
                    cy = (p00.y() + p10.y() + p11.y() + p01.y()) * 0.25
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(0, 118, 111, int(36 + 26 * depth_factor)))
                    painter.drawEllipse(QPointF(cx, cy), 1.05, 1.05)

    def _paint_tributary(self, painter: QPainter, w: float, h: float) -> None:
        p0, p1, p2, p3 = self._TRIB
        path = QPainterPath(self._pt(p0[0], p0[1], w, h))
        path.cubicTo(
            self._pt(p1[0], p1[1], w, h),
            self._pt(p2[0], p2[1], w, h),
            self._pt(p3[0], p3[1], w, h),
        )
        painter.setBrush(Qt.BrushStyle.NoBrush)

        halo = QPen(QColor(145, 214, 209, 110), 6.2)
        halo.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(halo)
        painter.drawPath(path)

        stream = QPen(QColor(13, 134, 128, 195), 3.1)
        stream.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(stream)
        painter.drawPath(path)

        glint = QPen(QColor(225, 249, 247, 140), 0.9)
        glint.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(glint)
        painter.drawPath(path)

    def _build_main_river_path(self, w: float, h: float) -> QPainterPath:
        s1 = self._SEG1
        s2 = self._SEG2
        path = QPainterPath(self._pt(s1[0][0], s1[0][1], w, h))
        path.cubicTo(
            self._pt(s1[1][0], s1[1][1], w, h),
            self._pt(s1[2][0], s1[2][1], w, h),
            self._pt(s1[3][0], s1[3][1], w, h),
        )
        path.cubicTo(
            self._pt(s2[1][0], s2[1][1], w, h),
            self._pt(s2[2][0], s2[2][1], w, h),
            self._pt(s2[3][0], s2[3][1], w, h),
        )
        return path

    def _paint_main_river(self, painter: QPainter, w: float, h: float) -> None:
        river = self._build_main_river_path(w, h)
        scale = min(w, h) / 310.0
        painter.setBrush(Qt.BrushStyle.NoBrush)

        # 1. Soft floodplain shallow-water fringe
        fringe = QPen(QColor(0, 148, 138, 26), 25.0 * scale)
        fringe.setCapStyle(Qt.PenCapStyle.RoundCap)
        fringe.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(fringe)
        painter.drawPath(river)

        # 2. Pale turquoise bank halo
        bank = QPen(QColor(136, 210, 205, 148), 16.0 * scale)
        bank.setCapStyle(Qt.PenCapStyle.RoundCap)
        bank.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(bank)
        painter.drawPath(river)

        # 3. Rich turquoise main channel body with depth gradient
        channel_grad = QLinearGradient(0.75 * w, 0.0, 0.25 * w, h)
        channel_grad.setColorAt(0.0, QColor("#0E6270"))
        channel_grad.setColorAt(0.42, QColor("#00766F"))
        channel_grad.setColorAt(0.72, QColor("#0D948C"))
        channel_grad.setColorAt(1.0, QColor("#0A5F6E"))
        channel_pen = QPen(channel_grad, 11.2 * scale)
        channel_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        channel_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(channel_pen)
        painter.drawPath(river)

        # 4. Delicate pale aqua thalweg centerline highlight
        thalweg = QPen(QColor(226, 250, 248, 175), 1.55 * scale)
        thalweg.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(thalweg)
        painter.drawPath(river)

    def _paint_cross_sections(self, painter: QPainter, w: float, h: float) -> None:
        """Draw crisp perpendicular 1D hydraulic cross-sections with bank station markers."""
        scale = min(w, h)
        # (s_along_river, half_span_fraction)
        stations = (
            (0.14, 0.115),
            (0.28, 0.130),
            (0.44, 0.140),
            (0.60, 0.135),
            (0.74, 0.128),
            (0.87, 0.118),
        )

        xs_pen = QPen(QColor(20, 45, 67, 168), 1.15)
        xs_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        bank_offset = 7.4 * (scale / 310.0)

        for s, half_span in stations:
            (ux, uy), (nx, ny) = self._river_sample(s)
            cx, cy = ux * w, uy * h
            span = half_span * scale
            p_left = QPointF(cx - nx * span, cy - ny * span)
            p_right = QPointF(cx + nx * span, cy + ny * span)

            # Subtle white backing so XS lines stay crisp over the turquoise channel
            backing_pen = QPen(QColor(255, 255, 255, 110), 2.4)
            backing_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(backing_pen)
            painter.drawLine(p_left, p_right)

            # Main navy cross-section cut line
            painter.setPen(xs_pen)
            painter.drawLine(p_left, p_right)

            # Endpoint station nodes
            painter.setPen(QPen(QColor(255, 255, 255, 210), 1.0))
            painter.setBrush(QColor(20, 45, 67, 190))
            painter.drawEllipse(p_left, 2.0, 2.0)
            painter.drawEllipse(p_right, 2.0, 2.0)

            # Channel bank station markers (subtle crisp teal dots with white halo)
            b_left = QPointF(cx - nx * bank_offset, cy - ny * bank_offset)
            b_right = QPointF(cx + nx * bank_offset, cy + ny * bank_offset)
            painter.setPen(QPen(QColor("#FFFFFF"), 1.0))
            painter.setBrush(QColor("#00766F"))
            painter.drawEllipse(b_left, 2.2, 2.2)
            painter.drawEllipse(b_right, 2.2, 2.2)

    def _paint_cartographic_accents(self, painter: QPainter, w: float, h: float) -> None:
        # Clean hairline left separator integrating illustration with white hero panel
        painter.setPen(QPen(QColor("#E4EDF2"), 1.0))
        painter.drawLine(QPointF(0.5, 0.0), QPointF(0.5, h))

        # Quiet GIS coordinate registration crosshairs in upland corners
        tick_pen = QPen(QColor(20, 45, 67, 38), 0.9)
        painter.setPen(tick_pen)
        for u, v in ((0.14, 0.14), (0.86, 0.16), (0.84, 0.82)):
            x, y = u * w, v * h
            painter.drawLine(QPointF(x - 4.5, y), QPointF(x + 4.5, y))
            painter.drawLine(QPointF(x, y - 4.5), QPointF(x, y + 4.5))

        # Minimal scale-bar motif in lower-right corner
        bar_len = 34.0
        bx = w - 18.0 - bar_len
        by = h - 16.0
        scale_pen = QPen(QColor(20, 45, 67, 92), 1.1)
        scale_pen.setCapStyle(Qt.PenCapStyle.FlatCap)
        painter.setPen(scale_pen)
        painter.drawLine(QPointF(bx, by), QPointF(bx + bar_len, by))
        painter.drawLine(QPointF(bx, by - 3.5), QPointF(bx, by + 0.5))
        painter.drawLine(QPointF(bx + bar_len * 0.5, by - 2.5), QPointF(bx + bar_len * 0.5, by))
        painter.drawLine(QPointF(bx + bar_len, by - 3.5), QPointF(bx + bar_len, by + 0.5))
