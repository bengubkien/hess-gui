"""A segmented row of pills: pick one of several, with a sliding knob.

The same visual family as :class:`~gui.segmented_switch.SegmentedSwitch`, from
the same :class:`~gui.sliding_track.SlidingTrack`, and deliberately a separate
class rather than a widened one. The switch is two positions on purpose -- a
knob sliding between two ends is the right picture for a choice between two
alternatives, and a third option makes it the wrong picture. This is the row
that third option calls for.

Both stay because they answer different questions: PI *or* STC is a decision
about the converter, while HESS / STC / DC-DC is navigation between groups of
signals and changes nothing about the board. Which is also why this one never
disables itself over a missing board -- it scrolls a list of checkboxes, and
there is nothing to be connected to.
"""
from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QWidget

from gui.sliding_track import _PAD, SlidingTrack


class PillSelector(SlidingTrack, QWidget):
    """Pick one of ``labels``. Emits :attr:`selected` with the new index."""

    #: The index that is now current. Not emitted by :meth:`set_index`, which
    #: exists for restoring a remembered choice without looking like the
    #: interface changed its mind.
    selected = pyqtSignal(int)

    def __init__(self, labels, palette, parent=None):
        super().__init__(parent)
        if len(labels) < 2:
            raise ValueError("a selector needs at least two options")
        self._index = 0
        self._init_track(labels, palette)

    # -- state ---------------------------------------------------------
    def current_index(self) -> int:
        return self._index

    def current_label(self) -> str:
        return self._labels[self._index]

    def set_index(self, index: int, animate: bool = False):
        """Move to a position. Emits nothing -- the caller already knows."""
        self._index = self._clamp(index)
        self._slide_to(self._index, animate)

    # -- interaction ---------------------------------------------------
    def _pick(self, index: int):
        index = self._clamp(index)
        if index != self._index:
            self.set_index(index, animate=True)
            self.selected.emit(index)

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        self._pick(int((event.position().x() - _PAD) // self._seg))

    def keyPressEvent(self, event):
        """Arrow keys walk the row, so the control is reachable without a mouse."""
        step = {Qt.Key.Key_Left: -1, Qt.Key.Key_Right: 1}.get(event.key())
        if step is None:
            return super().keyPressEvent(event)
        self._pick(self._index + step)
