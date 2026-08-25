"""Thin helpers for per-widget *state*.

Visual styling now lives entirely in the global stylesheet (see
:mod:`interfaz.theme`), so these helpers only flip widget state and let Qt's
``:disabled`` pseudo-state restyle them. They keep their original names/signatures
so existing call sites in :mod:`interfaz.main_window` need no changes.
"""


def set_label_style(label, enabled=True, is_title=False):
    """Enable/disable a label; the QSS recolors it (muted when disabled).

    ``is_title`` is kept for call-site compatibility — the title look comes from
    the ``role="title"`` dynamic property set in the .ui file.
    """
    label.setEnabled(enabled)


def set_button_style(button, enabled=True):
    """Enable/disable a button; the QSS handles the disabled appearance."""
    button.setEnabled(enabled)


def set_checkable_style(widget, enabled=True):
    """Enable/disable any input/checkable widget (checkbox, radio, line edit...)."""
    widget.setEnabled(enabled)


def set_property(widget, name, value):
    """Set a dynamic property and re-evaluate the stylesheet against it.

    Qt does not re-run the style selectors when a property changes, so a widget
    whose look is keyed off one keeps its old appearance until it is unpolished
    and polished again. Unchanged values are skipped: repolishing is what makes
    this expensive, and the status bar calls it several times a second.
    """
    if widget.property(name) == value:
        return
    widget.setProperty(name, value)
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def set_state(widget, state):
    """Set the ``state`` dynamic property (chips, live readouts)."""
    set_property(widget, "state", state)


def set_status_text(label, text, status_type="info"):
    """Set the status label text and color.

    Color is driven by the ``level`` dynamic property so it stays theme-aware:
    the active stylesheet defines the color for each level.

    status_type: "info", "success", "error"
    """
    label.setText(text)
    set_property(label, "level", status_type)
