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


def set_status_text(label, text, status_type="info"):
    """Set the status label text and color.

    Color is driven by the ``level`` dynamic property so it stays theme-aware:
    the active stylesheet defines the color for each level.

    status_type: "info", "success", "error"
    """
    label.setText(text)
    label.setProperty("level", status_type)
    # Re-evaluate the stylesheet so the new property selector takes effect.
    label.style().unpolish(label)
    label.style().polish(label)
