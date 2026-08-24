"""Centralized theming for the application.

A single source of truth for colors, fonts and the global Qt stylesheet (QSS).
The whole UI is driven from the stylesheet applied to the QApplication, so Qt's
``:disabled`` / ``:hover`` / ``:focus`` pseudo-states handle state changes and
individual widgets never need inline stylesheets.

Widgets opt into styling through dynamic properties read by the QSS:
    * ``card="true"``      on group frames        -> surface background + border
    * ``role="title"``     on section headings    -> larger, bold accent text
    * ``primary="true"``   on call-to-action buttons -> filled accent button
    * ``level="..."``      on ``label_status``    -> info / success / error color
"""

from dataclasses import dataclass

from PyQt6.QtCore import QObject, pyqtSignal, QSettings


@dataclass(frozen=True)
class Palette:
    """A complete set of semantic colors for one theme."""
    name: str

    # Surfaces
    window: str        # application background
    surface: str       # card / group frame background
    surface_alt: str   # inputs, combos, list backgrounds
    border: str        # dividers and control outlines

    # Text
    text: str          # primary foreground
    text_muted: str    # secondary / disabled foreground

    # Accent (brand) and its interaction states
    accent: str
    accent_hover: str
    accent_pressed: str
    on_accent: str     # text/icon color drawn on top of the accent

    # Status colors
    success: str
    error: str
    info: str

    # Matplotlib plot
    plot_bg: str
    plot_grid: str
    plot_axis: str
    plot_text: str
    plot_series: tuple  # line colors, cycled across signals


# Font stack: native Windows UI font first, with cross-platform fallbacks.
FONT_FAMILY = '"Segoe UI", "Inter", "Roboto", "Helvetica Neue", Arial, sans-serif'


DARK = Palette(
    name="dark",
    window="#15171c",
    surface="#1e2128",
    surface_alt="#272b33",
    border="#363b45",
    text="#e6e8ec",
    text_muted="#7c828d",
    accent="#3b82f6",
    accent_hover="#5a96f8",
    accent_pressed="#2f6fd6",
    on_accent="#ffffff",
    success="#22c55e",
    error="#ef4444",
    info="#60a5fa",
    plot_bg="#1e2128",
    plot_grid="#363b45",
    plot_axis="#5b626d",
    plot_text="#e6e8ec",
    plot_series=("#3b82f6", "#22c55e", "#f59e0b", "#ef4444",
                 "#a855f7", "#06b6d4", "#ec4899"),
)


LIGHT = Palette(
    name="light",
    window="#f4f5f7",
    surface="#ffffff",
    surface_alt="#eef0f3",
    border="#d4d8df",
    text="#1b1e24",
    text_muted="#8a909a",
    accent="#2563eb",
    accent_hover="#3b82f6",
    accent_pressed="#1d4ed8",
    on_accent="#ffffff",
    success="#16a34a",
    error="#dc2626",
    info="#2563eb",
    plot_bg="#ffffff",
    plot_grid="#d4d8df",
    plot_axis="#8a909a",
    plot_text="#1b1e24",
    plot_series=("#2563eb", "#16a34a", "#d97706", "#dc2626",
                 "#9333ea", "#0891b2", "#db2777"),
)


def build_stylesheet(p: Palette) -> str:
    """Produce the global QSS for the given palette."""
    return f"""
* {{
    font-family: {FONT_FAMILY};
    font-size: 11pt;
    outline: none;
}}

QWidget {{
    background-color: {p.window};
    color: {p.text};
}}

QToolTip {{
    background-color: {p.surface};
    color: {p.text};
    border: 1px solid {p.border};
    padding: 4px 6px;
    border-radius: 4px;
}}

/* ---- Cards (group frames) ---------------------------------------------- */
/* Plain frames are transparent containers; only cards paint a surface. This
   keeps nested container frames see-through and avoids specificity conflicts
   with cards nested inside other cards. */
QFrame {{
    background-color: transparent;
}}
QFrame[card="true"] {{
    background-color: {p.surface};
    border: 1px solid {p.border};
    border-radius: 12px;
}}

/* ---- Labels ------------------------------------------------------------ */
QLabel {{
    background-color: transparent;
    color: {p.text};
}}
QLabel:disabled {{
    color: {p.text_muted};
}}
QLabel[role="title"] {{
    font-size: 15pt;
    font-weight: 700;
    color: {p.accent};
    padding: 2px 0;
}}
QLabel[role="title"]:disabled {{
    color: {p.text_muted};
}}
QLabel[role="appTitle"] {{
    font-size: 17pt;
    font-weight: 800;
    color: {p.text};
}}

/* Bottom status strip; color is driven by its `level` dynamic property. */
QLabel#label_status {{
    color: {p.text_muted};
    font-size: 10pt;
    padding: 6px 4px;
    border-top: 1px solid {p.border};
}}
QLabel#label_status[level="success"] {{ color: {p.success}; }}
QLabel#label_status[level="error"]   {{ color: {p.error}; }}
QLabel#label_status[level="info"]    {{ color: {p.info}; }}

/* ---- Buttons ----------------------------------------------------------- */
QPushButton {{
    background-color: {p.surface_alt};
    color: {p.text};
    border: 1px solid {p.border};
    border-radius: 8px;
    padding: 7px 14px;
    font-weight: 600;
}}
QPushButton:hover {{
    border-color: {p.accent};
}}
QPushButton:pressed {{
    background-color: {p.border};
}}
QPushButton:disabled {{
    color: {p.text_muted};
    background-color: {p.surface};
    border-color: {p.border};
}}

/* Primary call-to-action buttons. */
QPushButton[primary="true"] {{
    background-color: {p.accent};
    color: {p.on_accent};
    border: 1px solid {p.accent};
}}
QPushButton[primary="true"]:hover {{
    background-color: {p.accent_hover};
    border-color: {p.accent_hover};
}}
QPushButton[primary="true"]:pressed {{
    background-color: {p.accent_pressed};
    border-color: {p.accent_pressed};
}}
QPushButton[primary="true"]:disabled {{
    background-color: {p.surface_alt};
    color: {p.text_muted};
    border-color: {p.border};
}}

/* Transport buttons carry painted icons (see interfaz/icons.py), so they only
   need the padding trimmed to keep the glyph centred in a narrow button. */
QPushButton#btn_play, QPushButton#btn_pause {{
    padding: 6px 10px;
}}

/* Title-bar style icon button (theme toggle). */
QPushButton#btn_theme_toggle {{
    padding: 6px 12px;
}}

/* ---- Menus ------------------------------------------------------------- */
/* Right-click context menus on the text inputs. Unstyled QMenus fall back to
   the platform palette, which is light even when the app is in dark mode. */
QMenu {{
    background-color: {p.surface};
    color: {p.text};
    border: 1px solid {p.border};
    border-radius: 8px;
    padding: 4px;
}}
QMenu::item {{
    background-color: transparent;
    padding: 6px 20px;
    border-radius: 6px;
}}
QMenu::item:selected {{
    background-color: {p.accent};
    color: {p.on_accent};
}}
QMenu::item:disabled {{
    color: {p.text_muted};
}}
QMenu::separator {{
    height: 1px;
    background-color: {p.border};
    margin: 4px 6px;
}}

/* ---- Checkboxes & radio buttons ---------------------------------------- */
QCheckBox, QRadioButton {{
    background-color: transparent;
    color: {p.text};
    spacing: 8px;
    padding: 3px 0;
}}
QCheckBox:disabled, QRadioButton:disabled {{
    color: {p.text_muted};
}}
QCheckBox::indicator, QRadioButton::indicator {{
    width: 16px;
    height: 16px;
    background-color: {p.surface_alt};
    border: 1px solid {p.border};
}}
QCheckBox::indicator {{
    border-radius: 4px;
}}
QRadioButton::indicator {{
    border-radius: 8px;
}}
QCheckBox::indicator:hover, QRadioButton::indicator:hover {{
    border-color: {p.accent};
}}
QCheckBox::indicator:checked, QRadioButton::indicator:checked {{
    background-color: {p.accent};
    border-color: {p.accent};
}}
QCheckBox::indicator:disabled, QRadioButton::indicator:disabled {{
    background-color: {p.surface};
    border-color: {p.border};
}}

/* ---- Text inputs, combos & spin boxes ---------------------------------- */
QLineEdit, QComboBox, QDoubleSpinBox, QSpinBox {{
    background-color: {p.surface_alt};
    color: {p.text};
    border: 1px solid {p.border};
    border-radius: 8px;
    padding: 6px 8px;
    selection-background-color: {p.accent};
    selection-color: {p.on_accent};
}}
QLineEdit:focus, QComboBox:focus, QDoubleSpinBox:focus, QSpinBox:focus {{
    border-color: {p.accent};
}}
QLineEdit:disabled, QComboBox:disabled, QDoubleSpinBox:disabled, QSpinBox:disabled {{
    color: {p.text_muted};
    background-color: {p.surface};
}}
QComboBox::drop-down {{
    border: none;
    width: 22px;
}}
QComboBox QAbstractItemView {{
    background-color: {p.surface};
    color: {p.text};
    border: 1px solid {p.border};
    selection-background-color: {p.accent};
    selection-color: {p.on_accent};
    outline: none;
}}
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button,
QSpinBox::up-button, QSpinBox::down-button {{
    width: 18px;
    border-left: 1px solid {p.border};
    background-color: {p.surface_alt};
}}
"""


class ThemeManager(QObject):
    """Owns the active theme, applies it to the app, and persists the choice."""

    #: Emitted with the new :class:`Palette` whenever the theme changes. Lets
    #: non-QSS widgets (e.g. the matplotlib plot) recolor themselves.
    theme_changed = pyqtSignal(object)

    def __init__(self, app, parent=None):
        super().__init__(parent)
        self._app = app
        self._settings = QSettings("HESS", "interfaz")
        # Default to dark on first launch (matches the historical look).
        self._dark = self._settings.value("dark_mode", True, type=bool)

    def current(self) -> Palette:
        return DARK if self._dark else LIGHT

    def is_dark(self) -> bool:
        return self._dark

    def apply(self):
        """Apply the current palette to the application and notify listeners."""
        self._app.setStyleSheet(build_stylesheet(self.current()))
        self.theme_changed.emit(self.current())

    def toggle(self):
        """Switch between dark and light, persist, and re-apply."""
        self._dark = not self._dark
        self._settings.setValue("dark_mode", self._dark)
        self.apply()
