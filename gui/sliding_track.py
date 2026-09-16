"""The shared body of the two hand-painted sliding controls.

A rounded track, an accent knob that slides between segments, and labels that
cross-fade from muted to on-accent as the knob arrives over them. Painted
rather than laid out as child QLabels, because a QSS indicator cannot animate
and a cross-fade needs the label and the knob drawn together.

This is a plain mixin and not a base widget on purpose: the two controls that
use it want different Qt bases -- :class:`~gui.segmented_switch.SegmentedSwitch`
is a QAbstractButton so that a two-way choice is a button, while
:class:`~gui.pill_selector.PillSelector` is a QWidget with its own click and
arrow-key handling. PyQt registers ``offset`` from here for either.
"""
from PyQt6.QtCore import QPropertyAnimation, QRectF, QSize, Qt, pyqtProperty
from PyQt6.QtGui import QColor, QFont, QFontMetricsF, QPainter

#: Track height, shared with :class:`~gui.theme_switch.ThemeSwitch` so the
#: three read as one family even though they never appear side by side.
TRACK_H = 28
#: Gap between the knob and the inside of the track.
_PAD = 3
#: Breathing room either side of the longest label, inside its own segment.
_LABEL_PAD = 13
#: Corner radii: the 8 px the QSS gives buttons and inputs, with the smaller
#: knob rounded proportionally so it reads as the same family of shape.
_TRACK_R, _KNOB_R = 8, 6
#: Label type. Short uppercase words need the extra tracking to stay legible
#: at a size this far below the body text.
_FONT_PT = 9.0
_TRACKING = 108.0
#: How long the knob takes to cross, in milliseconds. Public so that anything
#: the control reshapes can travel with it rather than after it.
SLIDE_MS = 160


def _mix(first: str, second: str, ratio: float) -> QColor:
    """Blend two palette colours; ratio 0 gives the first, 1 the second."""
    a, b = QColor(first), QColor(second)
    return QColor(
        round(a.red() + (b.red() - a.red()) * ratio),
        round(a.green() + (b.green() - a.green()) * ratio),
        round(a.blue() + (b.blue() - a.blue()) * ratio),
    )


class SlidingTrack:
    """Geometry, knob animation, painting and theming for a labelled track."""

    def _init_track(self, labels, palette):
        """Call from the host's ``__init__``, after ``super().__init__``."""
        self._labels = tuple(labels)
        self._palette = palette
        self._offset = 0.0

        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)

        self._font = QFont()
        self._measure()

        self._anim = QPropertyAnimation(self, b"offset", self)
        self._anim.setDuration(SLIDE_MS)

    # -- geometry ------------------------------------------------------
    def _measure(self):
        """Size every segment to the widest label, and the track to all of them.

        Equal segments rather than segments sized to their own text: unequal
        ones make the knob change width as it travels, and the short label ends
        up reading as the lesser option rather than another option.
        """
        self._font = QFont(self.font())
        self._font.setPointSizeF(_FONT_PT)
        self._font.setBold(True)
        self._font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, _TRACKING)

        metrics = QFontMetricsF(self._font)
        widest = max(metrics.horizontalAdvance(text) for text in self._labels)
        self._seg = round(widest) + 2 * _LABEL_PAD
        self._width = len(self._labels) * self._seg + 2 * _PAD
        self.updateGeometry()

    def sizeHint(self):
        return QSize(self._width, TRACK_H)

    def minimumSizeHint(self):
        return self.sizeHint()

    # -- animated knob position ----------------------------------------
    def _get_offset(self) -> float:
        return self._offset

    def _set_offset(self, value: float):
        self._offset = value
        self.update()

    #: Knob position in segments: 0.0 over the first label, 1.0 over the second.
    offset = pyqtProperty(float, fget=_get_offset, fset=_set_offset)

    def _slide_to(self, index: int, animate: bool):
        """Put the knob over ``index``, travelling there or arriving at once."""
        self._anim.stop()
        if animate:
            self._anim.setStartValue(self._offset)
            self._anim.setEndValue(float(index))
            self._anim.start()
        else:
            self._offset = float(index)
            self.update()

    def _clamp(self, index: int) -> int:
        return max(0, min(int(index), len(self._labels) - 1))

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
        hot = live and (self.underMouse() or self.hasFocus())
        painter.setPen(QColor(p.accent if hot else p.border))
        painter.setBrush(QColor(p.surface_alt))
        painter.drawRoundedRect(QRectF(0.5, 0.5, self._width - 1, TRACK_H - 1),
                                _TRACK_R, _TRACK_R)

        # Knob. Disabled it drops to the card colour rather than vanishing:
        # which option is selected still has to be readable on a panel that is
        # merely waiting for an instrument.
        knob_x = _PAD + self._seg * self._offset
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(p.accent if live else p.surface))
        painter.drawRoundedRect(
            QRectF(knob_x, _PAD, self._seg, TRACK_H - 2 * _PAD),
            _KNOB_R, _KNOB_R)

        # Labels, each centred in its own segment and coloured by how much of
        # the knob has arrived over it -- so the one under it fades in rather
        # than snapping halfway through the slide.
        painter.setFont(self._font)
        for index, text in enumerate(self._labels):
            covered = max(0.0, 1.0 - abs(self._offset - index))
            painter.setPen(_mix(p.text_muted, p.on_accent, covered) if live
                           else QColor(p.text_muted))
            painter.drawText(
                QRectF(_PAD + index * self._seg, _PAD,
                       self._seg, TRACK_H - 2 * _PAD),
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
