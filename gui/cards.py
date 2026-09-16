"""The window's repeated furniture: cards, sub-cards, captions, titles.

One definition each, so a card built in Python looks exactly like a card
declared in the .ui file. All four set the dynamic properties the global
stylesheet keys off (see :mod:`gui.theme`) and nothing else -- there is no
inline styling anywhere in this window.
"""
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout


def _framed(parent, prop, margins, spacing) -> tuple:
    frame = QFrame(parent)
    frame.setProperty(prop, True)
    frame.setFrameShape(QFrame.Shape.StyledPanel)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return frame, layout


def card(parent, margins=(12, 10, 12, 12), spacing=6) -> tuple:
    """A top-level card, returning it and its layout."""
    return _framed(parent, "card", margins, spacing)


def subcard(parent, margins=(10, 8, 10, 8), spacing=6) -> tuple:
    """A panel nested inside a card: lighter surface, tighter radius."""
    return _framed(parent, "subcard", margins, spacing)


def caption(parent, text: str) -> QLabel:
    """The small uppercase label that names a field or a group."""
    label = QLabel(text, parent)
    label.setProperty("role", "caption")
    return label


def title(parent, text: str) -> QLabel:
    """A card's heading, centred."""
    label = QLabel(text, parent)
    label.setProperty("role", "title")
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    return label


def centred(widget, bottom: int = 2) -> QHBoxLayout:
    """One widget held in the middle of its own row."""
    row = QHBoxLayout()
    row.setContentsMargins(0, 0, 0, bottom)
    row.addStretch(1)
    row.addWidget(widget)
    row.addStretch(1)
    return row
