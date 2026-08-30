"""A segmented row of pills: pick one of several, with a sliding knob.

The same visual family as :class:`~interfaz.segmented_switch.SegmentedSwitch` --
the rounded track, the accent knob, the 160 ms slide, the labels cross-fading
as the knob arrives over them -- and deliberately a separate class rather than
a widened one.

``SegmentedSwitch`` is two positions on purpose, and says so: a knob sliding
between two ends is the right picture for a choice between two alternatives,
and its own docstring notes that a third option makes it the wrong picture and
calls for a segmented row of buttons instead. This is that row. Both stay
because they answer different questions: PI *or* STC is a decision about the
converter, while HESS / STC / DC-DC is navigation between groups of signals and
changes nothing about the board.

Which is also why this one never disables itself over a missing board. It
scrolls a list of checkboxes; there is nothing to be connected to.
"""

from PyQt6.QtCore import (QPropertyAnimation, QRectF, QSize, Qt, pyqtProperty,
                          pyqtSignal)
from PyQt6.QtGui import QColor, QFont, QFontMetricsF, QPainter
from PyQt6.QtWidgets import QWidget

from interfaz.segmented_switch import (SLIDE_MS, TRACK_H, _KNOB_R, _LABEL_PAD,
                                       _PAD, _TRACK_R, _FONT_PT, _TRACKING,
                                       _mix)


class PillSelector(QWidget):
    """Pick one of ``labels``. Emits :attr:`selected` with the new index."""

    #: The index that is now current. Not emitted by :meth:`set_index`, which
    #: exists for restoring a remembered choice without looking like the
    #: interface changed its mind.
    selected = pyqtSignal(int)

    def __init__(self, labels, palette, parent=None):
        super().__init__(parent)
        if len(labels) < 2:
            raise ValueError("a selector needs at least two options")
        self._labels = tuple(labels)
        self._palette = palette
        self._index = 0
        self._offset = 0.0

        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._font = QFont()
        self._measure()

        self._anim = QPropertyAnimation(self, b"offset", self)
        self._anim.setDuration(SLIDE_MS)

    # -- geometry ------------------------------------------------------
    def _measure(self):
        """Size every segment to the widest label.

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

    # -- state ---------------------------------------------------------
    def current_index(self) -> int:
        return self._index

    def current_label(self) -> str:
        return self._labels[self._index]

    def set_index(self, index: int, animate: bool = False):
        """Move to a position. Emits nothing -- the caller already knows."""
        index = max(0, min(int(index), len(self._labels) - 1))
        self._index = index
        self._anim.stop()
        if animate:
            self._anim.setStartValue(self._offset)
            self._anim.setEndValue(float(index))
            self._anim.start()
        else:
            self._offset = float(index)
            self.update()

    # -- interaction ---------------------------------------------------
    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        index = int((event.position().x() - _PAD) // self._seg)
        index = max(0, min(index, len(self._labels) - 1))
        if index != self._index:
            self.set_index(index, animate=True)
            self.selected.emit(index)

    def keyPressEvent(self, event):
        """Arrow keys walk the row, so the control is reachable without a mouse."""
        step = {Qt.Key.Key_Left: -1, Qt.Key.Key_Right: 1}.get(event.key())
        if step is None:
            return super().keyPressEvent(event)
        index = max(0, min(self._index + step, len(self._labels) - 1))
        if index != self._index:
            self.set_index(index, animate=True)
            self.selected.emit(index)

    # -- theming -------------------------------------------------------
    def apply_theme(self, palette):
        self._palette = palette
        self.update()

    # -- painting ------------------------------------------------------
    def paintEvent(self, event):
        p = self._palette
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        track = QRectF(0.5, 0.5, self._width - 1, TRACK_H - 1)
        hot = self.underMouse() or self.hasFocus()
        painter.setPen(QColor(p.accent if hot else p.border))
        painter.setBrush(QColor(p.surface_alt))
        painter.drawRoundedRect(track, _TRACK_R, _TRACK_R)

        knob_x = _PAD + self._seg * self._offset
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(p.accent))
        painter.drawRoundedRect(
            QRectF(knob_x, _PAD, self._seg, TRACK_H - 2 * _PAD), _KNOB_R, _KNOB_R)

        painter.setFont(self._font)
        for index, text in enumerate(self._labels):
            # How much of the knob is over this segment, so the label under it
            # fades to the on-accent colour as it arrives rather than snapping
            # halfway through the slide.
            covered = max(0.0, 1.0 - abs(self._offset - index))
            painter.setPen(_mix(p.text_muted, p.on_accent, covered))
            painter.drawText(
                QRectF(_PAD + index * self._seg, _PAD,
                       self._seg, TRACK_H - 2 * _PAD),
                int(Qt.AlignmentFlag.AlignCenter), text)

    def enterEvent(self, event):
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.update()
        super().leaveEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == event.Type.FontChange:
            self._measure()
        self.update()
