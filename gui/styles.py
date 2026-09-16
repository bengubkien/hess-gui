"""Per-widget *state*, for the parts the global stylesheet keys off.

Everything visual lives in :mod:`gui.theme`; these helpers only set the dynamic
properties its selectors read, and repolish the widget so Qt re-evaluates them.
Plain enable/disable needs nothing from here -- ``:disabled`` handles it.
"""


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
    """Set the status label's text and level: "info", "success" or "error"."""
    label.setText(text)
    set_property(label, "level", status_type)
