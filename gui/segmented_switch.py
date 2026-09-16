"""A two-position sliding switch, labelled with text instead of glyphs.

The track, the knob and the cross-fading labels come from
:class:`~gui.sliding_track.SlidingTrack`; what this adds is being a *button*. A
theme toggle is one thing you turn on, while a control architecture is a choice
between two alternatives, and the control should say which of the two it is.

Deliberately two positions only. A third architecture is not another stop on
this slider: once the ends of the travel stop being the only options, a knob
sliding between them is the wrong picture, and the control becomes a segmented
row of buttons -- see :class:`~gui.pill_selector.PillSelector`.
"""
from PyQt6.QtWidgets import QAbstractButton

from gui.sliding_track import SlidingTrack


class SegmentedSwitch(SlidingTrack, QAbstractButton):
    """Pick one of two alternatives. Checked means the right-hand label."""

    def __init__(self, left: str, right: str, palette, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self._init_track((left, right), palette)
        self.toggled.connect(lambda checked: self._slide_to(int(checked), True))

    def current_index(self) -> int:
        """0 for the left label, 1 for the right one."""
        return 1 if self.isChecked() else 0

    def set_index(self, index: int):
        """Move to a position without animating or emitting ``toggled``.

        For restoring a remembered choice, where a slide from the wrong end
        would look like the interface changing its mind rather than catching
        up.
        """
        self.blockSignals(True)
        self.setChecked(bool(index))
        self.blockSignals(False)
        self._slide_to(int(bool(index)), animate=False)
