"""A sliding dark / light switch.

A QCheckBox with a restyled indicator was the cheaper option, but a QSS
indicator cannot animate and cannot carry a vector glyph that follows the
palette. Painting the whole control keeps the knob travel smooth and lets the
sun and moon use the same drawing code as the transport icons.

The track and knob are rounded rectangles rather than a pill, using the same
corner radius the stylesheet gives buttons and inputs, so the switch sits in
the header as one more control of the same family.

Checked means light. The knob sits on the left over the moon in dark mode and
slides right onto the sun in light mode, so the glyph under the knob is always
the mode currently in force.
"""

from PyQt6.QtCore import (QPointF, QPropertyAnimation, QRectF, QSize, Qt,
                          pyqtProperty)
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtWidgets import QAbstractButton

from interfaz.icons import paint_shape

#: Overall control size, in logical pixels.
TRACK_W, TRACK_H = 56, 28
#: Gap between the knob and the inside of the track.
_PAD = 3
_KNOB = TRACK_H - 2 * _PAD
#: Glyph size inside the knob and on the idle side of the track.
_GLYPH = 15
#: Corner radii. These match the 8px the QSS gives buttons and inputs, with the
#: smaller knob rounded proportionally so it reads as the same family of shape.
_TRACK_R, _KNOB_R = 8, 6


class ThemeSwitch(QAbstractButton):
    """Toggle between the dark and light palettes."""

    def __init__(self, palette, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setToolTip("Toggle dark / light theme")
        self.setAccessibleName("Dark / light theme")

        self._palette = palette
        self._offset = 1.0 if self.isChecked() else 0.0

        # Duration is short enough that the switch never feels like it lags the
        # repaint of the window behind it, which happens in one go.
        self._anim = QPropertyAnimation(self, b"offset", self)
        self._anim.setDuration(160)

        self.toggled.connect(self._animate_to)

    # -- geometry ------------------------------------------------------
    def sizeHint(self):
        return QSize(TRACK_W, TRACK_H)

    # -- animated knob position ----------------------------------------
    def _get_offset(self) -> float:
        return self._offset

    def _set_offset(self, value: float):
        self._offset = value
        self.update()

    #: 0.0 with the knob fully left (dark), 1.0 fully right (light).
    offset = pyqtProperty(float, fget=_get_offset, fset=_set_offset)

    def _animate_to(self, checked: bool):
        self._anim.stop()
        self._anim.setStartValue(self._offset)
        self._anim.setEndValue(1.0 if checked else 0.0)
        self._anim.start()

    # -- theming -------------------------------------------------------
    def set_state(self, is_dark: bool):
        """Move the knob to match an externally applied theme, without animating.

        Used at start-up, where the persisted theme is applied before the
        switch is ever on screen and a slide from the wrong end would just look
        like a glitch.
        """
        self._anim.stop()
        self.blockSignals(True)
        self.setChecked(not is_dark)
        self.blockSignals(False)
        self._offset = 0.0 if is_dark else 1.0
        self.update()

    def apply_theme(self, palette):
        self._palette = palette
        self.update()

    # -- painting ------------------------------------------------------
    def paintEvent(self, event):
        p = self._palette
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Track. The border picks up the accent on hover and focus, matching
        # what the QSS does to every other control.
        track = QRectF(0.5, 0.5, TRACK_W - 1, TRACK_H - 1)
        outline = p.accent if (self.underMouse() or self.hasFocus()) else p.border
        painter.setPen(QColor(outline))
        painter.setBrush(QColor(p.surface_alt))
        painter.drawRoundedRect(track, _TRACK_R, _TRACK_R)

        # The glyph on the side the knob is not covering, drawn muted so it
        # reads as the option on offer rather than the current state.
        idle_shape = 'sun' if self._offset < 0.5 else 'moon'
        idle_x = TRACK_W - _PAD - _KNOB if self._offset < 0.5 else _PAD
        self._paint_glyph(painter, idle_shape, p.text_muted,
                          idle_x + (_KNOB - _GLYPH) / 2)

        # Knob, and the glyph for the mode in force.
        travel = TRACK_W - 2 * _PAD - _KNOB
        knob_x = _PAD + travel * self._offset
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(p.accent))
        painter.drawRoundedRect(QRectF(knob_x, _PAD, _KNOB, _KNOB),
                                _KNOB_R, _KNOB_R)

        self._paint_glyph(painter, 'moon' if self._offset < 0.5 else 'sun',
                          p.on_accent, knob_x + (_KNOB - _GLYPH) / 2)

    def _paint_glyph(self, painter, shape, color, x):
        y = (TRACK_H - _GLYPH) / 2
        paint_shape(painter, shape, color, QRectF(x, y, _GLYPH, _GLYPH))

    # Hover only changes the outline, so a repaint on enter/leave is enough.
    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)
