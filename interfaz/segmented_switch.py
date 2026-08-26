"""A two-position sliding switch, labelled with text instead of glyphs.

Same visual family as :class:`~interfaz.theme_switch.ThemeSwitch` -- the
rounded-rectangle track, the accent knob, the 160 ms slide -- but the knob
covers half the track and each half carries a word. That difference is the
point: a theme toggle is one thing you turn on, while a control architecture
is a choice between two alternatives, and the control should say which of the
two it is.

Deliberately two positions only. A third architecture is not another stop on
this slider: once the ends of the travel stop being the only options, a knob
sliding between them is the wrong picture, and the control becomes a segmented
row of buttons instead.

The labels are painted rather than laid out as child QLabels so the one under
the knob can cross-fade from the muted colour to the on-accent colour as the
knob arrives, instead of snapping halfway through the slide.
"""

from PyQt6.QtCore import QPropertyAnimation, QRectF, QSize, Qt, pyqtProperty
from PyQt6.QtGui import QColor, QFont, QFontMetricsF, QPainter
from PyQt6.QtWidgets import QAbstractButton

#: Track height. Matches the theme switch, so the two read as one family even
#: though they never appear side by side.
TRACK_H = 28
#: Gap between the knob and the inside of the track.
_PAD = 3
#: Breathing room either side of the longest label, inside its own half.
_LABEL_PAD = 13
#: Corner radii: the 8 px the QSS gives buttons and inputs, with the smaller
#: knob rounded proportionally so it reads as the same family of shape.
_TRACK_R, _KNOB_R = 8, 6
#: Label type. Short uppercase words need the extra tracking to stay legible
#: at a size this far below the body text.
_FONT_PT = 9.0
_TRACKING = 108.0
#: How long the knob takes to cross, in milliseconds. Public so that anything
#: the switch reshapes can travel with it rather than after it.
SLIDE_MS = 160


def _mix(first: str, second: str, ratio: float) -> QColor:
    """Blend two palette colours; ratio 0 gives the first, 1 the second."""
    a, b = QColor(first), QColor(second)
    return QColor(
        round(a.red() + (b.red() - a.red()) * ratio),
        round(a.green() + (b.green() - a.green()) * ratio),
        round(a.blue() + (b.blue() - a.blue()) * ratio),
    )


class SegmentedSwitch(QAbstractButton):
    """Pick one of two alternatives. Checked means the right-hand label."""

    def __init__(self, left: str, right: str, palette, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)

        self._labels = (left, right)
        self._palette = palette
        self._offset = 1.0 if self.isChecked() else 0.0

        self._font = QFont()
        self._measure()

        # Same duration as the theme switch: long enough to read as a slide,
        # short enough that the panel swapping underneath it does not look
        # like a separate event.
        self._anim = QPropertyAnimation(self, b"offset", self)
        self._anim.setDuration(SLIDE_MS)

        self.toggled.connect(self._animate_to)

    # -- geometry ------------------------------------------------------
    def _measure(self):
        """Size the halves to the longest label, and the track to two halves.

        Equal halves rather than halves sized to their own label: unequal ones
        make the knob change width as it travels, and the shorter word ends up
        reading as the lesser option rather than the other option.
        """
        self._font = QFont(self.font())
        self._font.setPointSizeF(_FONT_PT)
        self._font.setBold(True)
        self._font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, _TRACKING)

        metrics = QFontMetricsF(self._font)
        widest = max(metrics.horizontalAdvance(text) for text in self._labels)
        self._half = round(widest) + 2 * _LABEL_PAD
        self._width = 2 * self._half + 2 * _PAD
        self.updateGeometry()

    def sizeHint(self):
        return QSize(self._width, TRACK_H)

    # -- animated knob position ----------------------------------------
    def _get_offset(self) -> float:
        return self._offset

    def _set_offset(self, value: float):
        self._offset = value
        self.update()

    #: 0.0 with the knob fully left, 1.0 fully right.
    offset = pyqtProperty(float, fget=_get_offset, fset=_set_offset)

    def _animate_to(self, checked: bool):
        self._anim.stop()
        self._anim.setStartValue(self._offset)
        self._anim.setEndValue(1.0 if checked else 0.0)
        self._anim.start()

    # -- state ---------------------------------------------------------
    def current_index(self) -> int:
        """0 for the left label, 1 for the right one."""
        return 1 if self.isChecked() else 0

    def set_index(self, index: int):
        """Move to a position without animating or emitting ``toggled``.

        For restoring a remembered choice, where a slide from the wrong end
        would look like the interface changing its mind rather than catching
        up.
        """
        self._anim.stop()
        self.blockSignals(True)
        self.setChecked(bool(index))
        self.blockSignals(False)
        self._offset = 1.0 if index else 0.0
        self.update()

    # -- theming -------------------------------------------------------
    def apply_theme(self, palette):
        self._palette = palette
        self.update()

    # -- painting ------------------------------------------------------
    def paintEvent(self, event):
        p = self._palette
        live = self.isEnabled()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Track. The border picks up the accent on hover and focus, matching
        # what the QSS does to every other control.
        track = QRectF(0.5, 0.5, self._width - 1, TRACK_H - 1)
        hot = live and (self.underMouse() or self.hasFocus())
        painter.setPen(QColor(p.accent if hot else p.border))
        painter.setBrush(QColor(p.surface_alt))
        painter.drawRoundedRect(track, _TRACK_R, _TRACK_R)

        # Knob. Disabled it drops to the card colour rather than vanishing:
        # which architecture is selected still has to be readable on a panel
        # that is merely waiting for a board.
        travel = self._width - 2 * _PAD - self._half
        knob_x = _PAD + travel * self._offset
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(p.accent if live else p.surface))
        painter.drawRoundedRect(
            QRectF(knob_x, _PAD, self._half, TRACK_H - 2 * _PAD), _KNOB_R, _KNOB_R)

        # Labels, each centred in its own half and coloured by how much of the
        # knob has arrived over it.
        painter.setFont(self._font)
        for index, text in enumerate(self._labels):
            covered = 1.0 - self._offset if index == 0 else self._offset
            colour = _mix(p.text_muted, p.on_accent, covered) if live \
                else QColor(p.text_muted)
            painter.setPen(colour)
            painter.drawText(
                QRectF(_PAD + index * self._half, _PAD,
                       self._half, TRACK_H - 2 * _PAD),
                int(Qt.AlignmentFlag.AlignCenter), text)

    # Hover only changes the outline, so a repaint on enter/leave is enough.
    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)

    def changeEvent(self, event):
        """Re-measure on a font change, repaint on an enable change."""
        super().changeEvent(event)
        if event.type() == event.Type.FontChange:
            self._measure()
        self.update()
