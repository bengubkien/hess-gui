"""Vector icons, painted at runtime.

Drawn rather than shipped as image files, and drawn rather than loaded from SVG,
for two reasons: QtSvg is a separate package the app would otherwise not need,
and a file on disk has its colour baked in. These follow the active palette --
the same geometry is painted in the text colour for the enabled state and the
muted colour for the disabled one -- and they are rendered at the screen's
device pixel ratio, so they stay sharp on a HiDPI display.

Shapes are described in a unit square and scaled to whatever size is asked for.
"""
import math

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

#: Logical size of the transport icons, in pixels.
ICON_PX = 18

_CORNER = 0.09      # stroke width used to round the play triangle corners


def _draw_play(painter, color):
    """A right-pointing triangle with softened corners.

    The rounding comes from stroking the outline with a round-joined pen as
    well as filling it, which is cheaper than building a rounded path by hand
    and looks the same at icon sizes. The triangle is drawn slightly inset so
    that the stroke lands inside the intended bounds.
    """
    path = QPainterPath()
    path.moveTo(0.32, 0.23)
    path.lineTo(0.32, 0.77)
    path.lineTo(0.73, 0.50)
    path.closeSubpath()

    pen = QPen(color, _CORNER)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    painter.setBrush(color)
    painter.drawPath(path)


def _draw_pause(painter, color):
    """Two rounded bars -- the shape U+2016 only gestures at."""
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(color)
    radius = 0.05
    painter.drawRoundedRect(QRectF(0.27, 0.20, 0.17, 0.60), radius, radius)
    painter.drawRoundedRect(QRectF(0.56, 0.20, 0.17, 0.60), radius, radius)


def _draw_sun(painter, color):
    """A filled disc ringed by eight short rays."""
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(color)
    painter.drawEllipse(QPointF(0.5, 0.5), 0.17, 0.17)

    pen = QPen(color, 0.075)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    inner, outer = 0.26, 0.37
    for step in range(8):
        angle = math.radians(step * 45.0)
        dx, dy = math.cos(angle), math.sin(angle)
        painter.drawLine(QPointF(0.5 + inner * dx, 0.5 + inner * dy),
                         QPointF(0.5 + outer * dx, 0.5 + outer * dy))


def _draw_moon(painter, color):
    """A crescent, cut as the difference of two overlapping discs.

    Subtracting one path from another gives a clean inner edge; drawing the
    bite in the background colour would only work on a flat background, and the
    knob this sits on is not always flat.
    """
    disc = QPainterPath()
    disc.addEllipse(QPointF(0.5, 0.5), 0.30, 0.30)

    bite = QPainterPath()
    bite.addEllipse(QPointF(0.66, 0.36), 0.28, 0.28)

    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(color)
    painter.drawPath(disc.subtracted(bite))


_SHAPES = {'play': _draw_play, 'pause': _draw_pause,
           'sun': _draw_sun, 'moon': _draw_moon}


def _pixmap(shape, color, size, ratio):
    physical = max(1, round(size * ratio))
    pm = QPixmap(physical, physical)
    pm.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    # Paint in the unit square: scaling by the physical size keeps the geometry
    # resolution independent.
    painter.scale(physical, physical)
    _SHAPES[shape](painter, QColor(color))
    painter.end()

    # Set after painting, so the scale above is unambiguously in device pixels.
    pm.setDevicePixelRatio(ratio)
    return pm


def transport_icon(shape: str, palette, size: int = ICON_PX, ratio: float = 1.0) -> QIcon:
    """A themed play or pause icon, with its own disabled rendering.

    Qt greys a disabled icon itself, but the result is washed out against these
    palettes; supplying the muted colour explicitly keeps disabled buttons
    matching the disabled text beside them.
    """
    icon = QIcon()
    icon.addPixmap(_pixmap(shape, palette.text, size, ratio), QIcon.Mode.Normal)
    icon.addPixmap(_pixmap(shape, palette.text_muted, size, ratio), QIcon.Mode.Disabled)
    return icon


def paint_shape(painter, shape: str, color, rect):
    """Paint one of the shapes above into ``rect`` on an existing painter.

    The theme switch draws its glyph straight onto the widget rather than going
    through a QIcon, so it needs the unit-square geometry without the pixmap
    round trip.
    """
    painter.save()
    painter.translate(rect.x(), rect.y())
    painter.scale(rect.width(), rect.height())
    _SHAPES[shape](painter, QColor(color))
    painter.restore()
