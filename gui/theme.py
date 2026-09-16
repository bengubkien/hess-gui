"""Centralized theming for the application.

A single source of truth for colors, fonts and the global Qt stylesheet (QSS).
The whole UI is driven from the stylesheet applied to the QApplication, so Qt's
``:disabled`` / ``:hover`` / ``:focus`` pseudo-states handle state changes and
individual widgets never need inline stylesheets.

The palette is monochrome: every surface, outline and piece of emphasis is a
step on one neutral ramp, and the accent is simply its far end. Colour is spent
only where it carries information -- the success and error status colours, and
the plot series -- so that anything coloured in this window means something.

Widgets opt into styling through dynamic properties read by the QSS:
    * ``card="true"``      on group frames        -> surface background + border
    * ``subcard="true"``   on groups inside a card -> lighter nested surface
    * ``well="true"``      on a group inside a sub-card -> outline, no fill
    * ``role="title"``     on section headings    -> larger, bold accent text
    * ``role="caption"``   on field/group labels  -> small muted uppercase text
    * ``role="chip"``      on status-bar pills    -> rounded state indicator
    * ``role="note"``      on a wrapped explanatory label -> muted prose
    * ``role="hint"``      on the tooltip panel's label -> quiet body text
    * ``armed="true"``    on the load input button -> red, because it is on
    * ``primary="true"``   on call-to-action buttons -> filled accent button
    * ``level="..."``      on ``label_status``    -> info / success / error color
    * ``state="..."``      on chips and readouts  -> on / off / idle / pending /
                                                    mismatch / live / stale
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

    # Accent and its interaction states.
    #
    # Monochrome by design: the accent is the far end of the neutral ramp --
    # near-white on dark, near-black on light -- so emphasis comes from
    # contrast rather than from a hue. It still behaves like an accent
    # everywhere it is used (filled buttons, checked boxes, focus rings, the
    # switch knobs), which is why it keeps the name.
    accent: str
    accent_hover: str
    accent_pressed: str
    on_accent: str     # text/icon color drawn on top of the accent

    # Status colors. The two that carry a verdict stay chromatic: red is the
    # only thing in an error message that is legible before the sentence is
    # read, and a greyscale one would have to be read to be noticed. `info`
    # goes neutral, because it marks a message rather than a verdict.
    success: str
    error: str
    info: str

    # Matplotlib plot. The series keep their hues: five traces separated only
    # by shade of grey stop being separable the moment two of them cross, and
    # a plot is the one place in this window where colour is the data rather
    # than decoration.
    plot_bg: str
    plot_grid: str
    plot_axis: str
    plot_text: str
    plot_series: tuple  # line colors, cycled across signals


# Font stack: native Windows UI font first, with cross-platform fallbacks.
FONT_FAMILY = '"Segoe UI", "Inter", "Roboto", "Helvetica Neue", Arial, sans-serif'

# Monospace stack for the live readouts in the status bar. Tabular digits keep
# a value from shifting sideways every time it changes sign or crosses ten.
MONO_FAMILY = ('"Cascadia Mono", "Consolas", "SF Mono", "DejaVu Sans Mono", '
               '"Courier New", monospace')


#: Four steps of neutral for the surfaces, then a text pair, then the accent at
#: the bright end of the same ramp. Titles land brighter than body text rather
#: than a different colour from it, so the hierarchy survives being printed,
#: screenshotted or read by someone who cannot separate two hues.
DARK = Palette(
    name="dark",
    window="#0f1114",
    surface="#16181c",
    surface_alt="#1e2126",
    border="#2b2f36",
    text="#dfe1e5",
    text_muted="#8b919b",
    accent="#f4f5f7",
    accent_hover="#ffffff",
    accent_pressed="#d3d6db",
    on_accent="#101216",
    success="#5cc98f",
    error="#f0736b",
    #: Neutral on purpose: an informational message is the resting state of the
    #: status label, and the QSS already paints that muted.
    info="#8b919b",
    plot_bg="#16181c",
    plot_grid="#2b2f36",
    plot_axis="#5f656e",
    plot_text="#dfe1e5",
    plot_series=("#7aa2f7", "#6cc49a", "#e0af68", "#f0736b",
                 "#bb9af7", "#5fc9d6", "#e58fb1"),
)


#: The same ramp inverted. The accent is darker than the body text here, for
#: the same reason it is brighter than it on dark: the emphatic end of the
#: scale is the end furthest from the page.
LIGHT = Palette(
    name="light",
    window="#f6f7f8",
    surface="#ffffff",
    surface_alt="#f0f1f3",
    border="#dcdfe4",
    text="#24272c",
    text_muted="#6e747d",
    accent="#0d0f12",
    accent_hover="#2b2f36",
    accent_pressed="#000000",
    on_accent="#ffffff",
    success="#2f8f5b",
    error="#c9453d",
    info="#6e747d",
    plot_bg="#ffffff",
    plot_grid="#dcdfe4",
    plot_axis="#9aa0a8",
    plot_text="#24272c",
    plot_series=("#3b6bb8", "#2f8f5b", "#b8791f", "#c9453d",
                 "#8259c4", "#2b8b9c", "#b8547f"),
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

/* Groups nested inside a card. A lighter surface and a tighter radius keep
   them visibly subordinate to the card that holds them. */
QFrame[subcard="true"] {{
    background-color: {p.surface_alt};
    border: 1px solid {p.border};
    border-radius: 8px;
}}
/* An unchecked indicator is normally painted in `surface_alt`, which is what a
   sub-card is filled with -- it would vanish. Only the unchecked state is
   redirected, so the accent fill of a ticked box is left alone. */
QFrame[subcard="true"] QCheckBox::indicator:unchecked,
QFrame[subcard="true"] QRadioButton::indicator:unchecked {{
    background-color: {p.surface};
}}

/* A group inside a sub-card: an outline and nothing else. There is no fourth
   surface on the ramp to give it, and every fill available collides with one
   of the two an input can have -- `surface_alt` enabled, `surface` disabled --
   so a filled well would swallow its own spin boxes in one state or the other.
   An outline groups them without claiming a depth the palette cannot paint. */
QFrame[well="true"] {{
    background-color: transparent;
    border: 1px solid {p.border};
    border-radius: 6px;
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

/* Small uppercase labels that name a field or a group of controls. Deliberately
   quiet: they are signposts, not content. */
QLabel[role="caption"] {{
    font-size: 8pt;
    font-weight: 700;
    color: {p.text_muted};
    padding: 1px 0;
}}
/* The muted color is already the disabled color, so a disabled caption needs no
   rule of its own -- but saying so keeps it from picking up the generic one. */
QLabel[role="caption"]:disabled {{
    color: {p.text_muted};
}}
/* The right-hand half of a group caption: what the group actually does, in the
   same notation as the firmware's signal names. */
QLabel[role="captionHint"] {{
    font-family: {MONO_FAMILY};
    font-size: 8pt;
    color: {p.text_muted};
}}
QLabel[role="captionHint"]:disabled {{
    color: {p.text_muted};
}}
/* A sentence rather than a signpost: what a preset will do, wrapped under the
   picker. Proportional and not monospaced -- captionHint is a signal name and
   this is prose, and a wrapped paragraph in a mono face reads as output. */
QLabel[role="note"] {{
    font-size: 8.5pt;
    color: {p.text_muted};
}}
QLabel[role="note"]:disabled {{
    color: {p.text_muted};
}}

/* ---- Hint panel -------------------------------------------------------- */
/* Where every tooltip in the main window is shown: a fixed panel above the
   status bar rather than a box that follows the cursor. Painted one step
   brighter than a card and given a visible edge, because it floats over the
   cards instead of sitting among them and has to read as being in front. */
QFrame#hint_panel {{
    background-color: {p.surface_alt};
    border: 1px solid {p.border};
    border-radius: 10px;
}}
QLabel[role="hint"] {{
    color: {p.text};
    font-size: 9.5pt;
    background-color: transparent;
}}

/* ---- Status bar -------------------------------------------------------- */
/* A full-width strip: the message on the left, the live readings and the
   control-loop state on the right. */
QFrame#status_bar {{
    background-color: {p.surface};
    border-top: 1px solid {p.border};
}}

/* Message zone; color is driven by its `level` dynamic property. */
QLabel#label_status {{
    color: {p.text_muted};
    font-size: 9.5pt;
    padding: 2px 0;
}}
QLabel#label_status[level="success"] {{ color: {p.success}; }}
QLabel#label_status[level="error"]   {{ color: {p.error}; }}
QLabel#label_status[level="info"]    {{ color: {p.info}; }}

/* Live readings: a muted name and a brighter value, both monospaced. The name
   is a signal identifier (`v_bus`), spelled the way the control panel and the
   firmware spell it, and a proportional bold crushes the underscore against
   the baseline until it reads as `vbus`. */
QLabel[role="readoutName"] {{
    font-family: {MONO_FAMILY};
    font-size: 8.5pt;
    font-weight: 700;
    color: {p.text_muted};
}}
QLabel[role="readoutValue"] {{
    font-family: {MONO_FAMILY};
    font-size: 9.5pt;
    font-weight: 600;
    color: {p.text};
}}
/* `stale` is the last reading of a finished run, `idle` is no reading at all. */
QLabel[role="readoutValue"][state="stale"] {{ color: {p.text_muted}; }}
QLabel[role="readoutValue"][state="idle"]  {{ color: {p.text_muted}; }}

/* Control-loop chips: filled when the loop is closed, outlined when it is
   open, borderless while there is no board to ask. */
QLabel[role="chip"] {{
    font-size: 8pt;
    font-weight: 700;
    padding: 3px 9px;
    border: 1px solid transparent;
    border-radius: 9px;
    background-color: transparent;
    color: {p.text_muted};
}}
QLabel[role="chip"][state="off"] {{
    border-color: {p.border};
}}
QLabel[role="chip"][state="on"] {{
    background-color: {p.accent};
    border-color: {p.accent};
    color: {p.on_accent};
}}
/* `pending` is a bit the board was asked about but never confirmed: dashed,
   because an outline that is merely thinner would read as `off`, and `off`
   here means the board said so. It only appears when a transaction fails --
   a healthy round trip resolves in tens of milliseconds, well before any
   repaint -- so it never flickers past on an ordinary click.
   `mismatch` is worse than either: the board answered, and disagreed. */
QLabel[role="chip"][state="pending"] {{
    border-color: {p.border};
    border-style: dashed;
}}
QLabel[role="chip"][state="mismatch"] {{
    background-color: {p.error};
    border-color: {p.error};
    color: {p.on_accent};
}}

/* Hairline separator between the status-bar zones. */
QFrame[role="separator"] {{
    background-color: {p.border};
    border: none;
}}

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

/* The electronic load's input, while it is armed. The only chromatic control
   in this window, and the exception the palette already allows for: red is
   what is legible before it is read, and an instrument that is drawing current
   must not be a state the operator has to go looking for. Everything else that
   is merely "on" stays monochrome. */
QPushButton[armed="true"] {{
    background-color: {p.error};
    color: {p.window};
    border: 1px solid {p.error};
}}
QPushButton[armed="true"]:hover {{
    border-color: {p.text};
}}
QPushButton[armed="true"]:disabled {{
    background-color: {p.surface_alt};
    color: {p.text_muted};
    border-color: {p.border};
}}

/* Transport buttons carry painted icons (see gui/icons.py), so they only
   need the padding trimmed to keep the glyph centred in a narrow button. */
QPushButton#btn_play, QPushButton#btn_pause {{
    padding: 6px 10px;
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

/* ---- Scroll area holding the four columns -------------------------------
   Frameless and transparent, so on a screen with room it is invisible and the
   page looks exactly as it did before the columns were put inside it. The bars
   are styled because the application sets a global stylesheet: left alone they
   would render in the platform's own colours, which is a light scrollbar down
   the side of the dark theme. */
QScrollArea#body_scroll, QScrollArea#body_scroll > QWidget > QWidget {{
    background: transparent;
    border: none;
}}
QScrollBar:vertical, QScrollBar:horizontal {{
    background: transparent;
    margin: 0;
}}
QScrollBar:vertical {{ width: 10px; }}
QScrollBar:horizontal {{ height: 10px; }}
QScrollBar::handle:vertical, QScrollBar::handle:horizontal {{
    background: {p.border};
    border-radius: 5px;
    min-height: 32px;
    min-width: 32px;
}}
QScrollBar::handle:hover {{
    background: {p.text_muted};
}}
QScrollBar::add-line, QScrollBar::sub-line {{
    height: 0;
    width: 0;
}}
QScrollBar::add-page, QScrollBar::sub-page {{
    background: transparent;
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
/* Una caja de ganancia que tiene algo que la placa todavia no tiene. Nada se
   escribe hasta que se aprieta LOAD, asi que entre que se tipea y se aprieta
   el numero en pantalla es una propuesta y no una lectura, y la caja lo dice
   en vez de hacerlas pasar por lo mismo. */
QDoubleSpinBox[state="pending"] {{
    border-color: {p.info};
    color: {p.info};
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
/* Every spin box here is typed into rather than nudged, so all of them hide
   their arrows. A styled subcontrol still reserves its box once the stylesheet
   gives it a width, which quietly ate 18px of every numeric field and clipped
   the unit off the end of it. Zero width gives that room back. */
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button,
QSpinBox::up-button, QSpinBox::down-button {{
    width: 0;
    border: none;
}}
"""


class ThemeManager(QObject):
    """Owns the active theme, applies it to the app, and persists the choice."""

    #: Emitted with the new :class:`Palette` whenever the theme changes. Lets
    #: non-QSS widgets (e.g. the matplotlib plot) recolor themselves.
    theme_changed = pyqtSignal(object)

    #: Base style under the stylesheet.
    #:
    #: Everything this window looks like comes from ``build_stylesheet``, so
    #: the base style is not deciding any colour -- it decides *behaviour* the
    #: stylesheet cannot reach, and the platform default is the wrong one here.
    #: Qt picks ``windows11``, whose combo-box popup animates itself in and out
    #: and has had a run of dismissal bugs since it arrived in 6.7; painting a
    #: stylesheet over that popup is exactly the combination those reports
    #: involve, and the symptom is a dropdown that stays on screen after an
    #: item is chosen.
    #:
    #: Fusion is the conventional base for an application that draws itself
    #: entirely in QSS: it is the same on every platform, so what is on screen
    #: here is what is on screen anywhere, and it has none of the native
    #: popup machinery to disagree with.
    BASE_STYLE = "Fusion"

    def __init__(self, app, parent=None):
        super().__init__(parent)
        self._app = app
        # Before the first apply(), so no widget is ever polished against the
        # platform style and then re-polished against this one.
        app.setStyle(self.BASE_STYLE)
        # Organisation/application for the stored theme choice. Still
        # "interfaz" on purpose: it is the key the preference was saved under,
        # and renaming it with the package would silently reset everyone's
        # dark/light choice to the default.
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
