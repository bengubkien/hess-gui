"""The load's two cards: the link on the left, the controls on the right.

Both are built here rather than in :mod:`gui.main_window`, and both are plain
widgets the window only has to place. The load is a second instrument, and
everything it needs is in one package.

The two cards do not talk to each other. Both watch a
:class:`~gui.eload.controller.LoadController`, which holds the link, so
connecting in the left card lights up the right one through the same signal a
dropped link would use to put it out again.
"""
from PyQt6.QtCore import (QEasingCurve, Qt, QVariantAnimation)
from PyQt6.QtWidgets import (QAbstractSpinBox, QComboBox, QDoubleSpinBox,
                             QFrame, QHBoxLayout, QLabel, QPushButton,
                             QSizePolicy, QStackedWidget, QVBoxLayout, QWidget)

from gui import cards, styles
from gui.eload.commands import (IT8514B, MEASURED, MEASURED_UNITS,
                                MODE_HINTS, MODE_ORDER, LoadMode)
from gui.eload.controller import LoadController
from gui.eload.ports import load_ports
from gui.eload.presets import PRESETS
from gui.eload.protocol import BAUD_RATES, DEFAULT_BAUD
from gui.pill_selector import PillSelector
from gui.segmented_switch import SegmentedSwitch
from gui.sliding_track import SLIDE_MS
from gui.theme import DARK

#: The two things the right-hand card can be doing, in switch order.
MANUAL, PRESET = 0, 1


class LoadLinkPanel(QFrame):
    """The connection card, laid out to match the board's one exactly.

    Same order and same words: a port, a baud rate, CONNECT, then UPDATE beside
    DISCONNECT. An operator who has used one of these has used both.

    The baud rate is shown rather than hidden because the load's is set from
    its own front panel menu and the two have to agree -- the single most
    common reason an ITECH on a bench says nothing at all.
    """

    def __init__(self, controller: LoadController, parent=None):
        super().__init__(parent)
        self.controller = controller

        self.setProperty("card", True)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(4)

        self.label_title = cards.title(self, "Electronic load")
        layout.addWidget(self.label_title)

        self.label_port = cards.caption(self, "PORT")
        layout.addWidget(self.label_port)
        self.combo_ports = QComboBox(self)
        self.combo_ports.setObjectName("combo_load_ports")
        self.combo_ports.setCursor(Qt.CursorShape.PointingHandCursor)
        self.combo_ports.setToolTip(
            "Which port the load is on. The list is the same one the board's "
            "card shows -- both instruments reach this machine over "
            "USB-over-IP, and nothing in a port's description says which of "
            "the two is behind it.")
        layout.addWidget(self.combo_ports)
        layout.addSpacing(4)

        self.label_baud = cards.caption(self, "BAUD RATE")
        layout.addWidget(self.label_baud)
        self.combo_baudrates = QComboBox(self)
        self.combo_baudrates.setObjectName("combo_load_baudrates")
        self.combo_baudrates.setCursor(Qt.CursorShape.PointingHandCursor)
        self.combo_baudrates.setToolTip(
            "Must match the rate set in the load's own System menu. 9600 is "
            "the factory value.")
        self.combo_baudrates.addItems(BAUD_RATES)
        self.combo_baudrates.setCurrentText(DEFAULT_BAUD)
        layout.addWidget(self.combo_baudrates)
        layout.addSpacing(10)

        self.btn_connect = QPushButton("CONNECT", self)
        self.btn_connect.setObjectName("btn_load_connect")
        self.btn_connect.setProperty("primary", True)
        self.btn_connect.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_connect.setToolTip(
            "Open the port and ask the instrument what it is.\n"
            "The reply decides which command set the rest of the session "
            "uses: SCPI text on newer firmware, ITECH's binary frame on the "
            "IT8500 generation.")
        layout.addWidget(self.btn_connect)

        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        self.btn_refresh = QPushButton("UPDATE", self)
        self.btn_refresh.setObjectName("btn_load_refresh")
        self.btn_refresh.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_refresh.setToolTip("Refresh available ports")
        self.btn_disconnect = QPushButton("DISCONNECT", self)
        self.btn_disconnect.setObjectName("btn_load_disconnect")
        self.btn_disconnect.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_disconnect.setToolTip(
            "Open the input, hand the front panel back, and close the port.\n"
            "The input is opened first and always: disconnecting is giving up "
            "control, and a load left sinking current with nothing watching it "
            "is the one state this card will not walk away from.")
        buttons.addWidget(self.btn_refresh)
        buttons.addWidget(self.btn_disconnect)
        layout.addLayout(buttons)

        self.btn_refresh.clicked.connect(self.refresh_ports)
        self.btn_connect.clicked.connect(self._connect)
        self.btn_disconnect.clicked.connect(controller.disconnect_load)
        controller.link_changed.connect(self._on_link_changed)

        self.refresh_ports()
        self._on_link_changed(False)

    def refresh_ports(self):
        """Rebuild the port list, keeping the selection if it is still there.

        Pressing UPDATE because a load was plugged in after the window opened
        should not also move the selection off the port already picked.
        """
        wanted = self.combo_ports.currentData()
        self.combo_ports.clear()
        for label, port_name in load_ports():
            self.combo_ports.addItem(label, port_name)
        index = self.combo_ports.findData(wanted)
        if index >= 0:
            self.combo_ports.setCurrentIndex(index)

    def _connect(self):
        port_name = self.combo_ports.currentData()
        if not port_name:
            self.controller.status.emit("No load port selected", "error")
            return
        self.controller.connect_to(port_name,
                                   self.combo_baudrates.currentText())

    def _on_link_changed(self, connected: bool):
        """Only one of CONNECT and DISCONNECT is ever live, like the board's."""
        self.btn_connect.setEnabled(not connected)
        self.btn_refresh.setEnabled(not connected)
        self.btn_disconnect.setEnabled(connected)
        self.combo_ports.setEnabled(not connected)
        self.combo_baudrates.setEnabled(not connected)


class LoadPanel(QFrame):
    """The control card: pick a mode and a value, or pick a canned test.

    Nothing here reaches the instrument on its own. Moving the pill, typing a
    number, choosing a preset -- all of it is a proposal until LOAD is pressed.
    A spin box that wrote as it was typed would take a load asked for 120 A
    through 1 A and 12 A first, and on a 240 A instrument every one of those
    intermediate values is legal, so nothing would refuse them.

    Arming the input is a separate press for a stronger version of the same
    reason: a setpoint is a number, and an armed input is current.
    """

    def __init__(self, controller: LoadController, parent=None):
        super().__init__(parent)
        self.controller = controller

        self.setProperty("card", True)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(8)

        self.label_title = cards.title(self, "Load control")
        layout.addWidget(self.label_title)

        # Centred under the title and above the pages, where the architecture
        # switch sits in the control panel and for the same reason: it decides
        # what the pages are.
        self.switch_source = SegmentedSwitch("MANUAL", "PRESET", DARK, self)
        self.switch_source.setAccessibleName("Load setpoint source")
        self.switch_source.setToolTip(
            "MANUAL: one mode and one value, written when LOAD is pressed.\n"
            "PRESET: a canned profile, played step by step until it ends or "
            "STOP is pressed.")
        layout.addLayout(cards.centred(self.switch_source))

        self.pages = QStackedWidget(self)
        self.pages.addWidget(self._build_manual_page())
        self.pages.addWidget(self._build_preset_page())
        layout.addWidget(self.pages)

        # LOAD takes the width; INPUT keeps its own, like the Reference
        # card's value box and button.
        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.btn_load = QPushButton("LOAD", self)
        self.btn_load.setObjectName("btn_load_apply")
        self.btn_load.setProperty("primary", True)
        self.btn_load.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_input = QPushButton("INPUT OFF", self)
        self.btn_input.setObjectName("btn_load_input")
        self.btn_input.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_input.setToolTip(
            "Arm or open the load's input. Armed, it draws whatever the "
            "current setpoint says; open, it draws nothing whatever has been "
            "written to it.\n"
            "Never armed by LOAD, by a preset, or by anything else in this "
            "window. This button is the only thing that turns it on.")
        actions.addWidget(self.btn_load, 1)
        actions.addWidget(self.btn_input)
        layout.addLayout(actions)

        layout.addWidget(self._build_readout())

        self.switch_source.toggled.connect(self._on_source_changed)
        self.btn_load.clicked.connect(self._on_load)
        self.btn_input.clicked.connect(self._on_input)
        controller.link_changed.connect(self._on_link_changed)
        controller.measured.connect(self._on_measured)
        controller.input_changed.connect(self._on_input_changed)
        controller.preset_step.connect(self._on_preset_step)

        # Runs the stack between its two page heights on a flip, over the same
        # duration as the knob that caused it.
        self._page_anim = QVariantAnimation(self)
        self._page_anim.setDuration(SLIDE_MS)
        self._page_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._page_anim.valueChanged.connect(
            lambda value: self.pages.setFixedHeight(int(value)))

        self._on_mode_changed(0)
        self._on_preset_changed(0)
        self._on_link_changed(False)

    # -- building ------------------------------------------------------
    def _build_manual_page(self) -> QWidget:
        """The mode pill over the value it sets.

        A sub-card, the shape this window uses everywhere for a thing you
        configure: selector centred at the top, the field it governs beneath.
        """
        page = QWidget(self.pages)
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(6)

        group, group_layout = cards.subcard(page)
        self.pill_mode = PillSelector([m.label for m in MODE_ORDER], DARK,
                                      group)
        self.pill_mode.selected.connect(self._on_mode_changed)
        group_layout.addLayout(cards.centred(self.pill_mode))

        self.label_setpoint = cards.caption(group, "SETPOINT")
        group_layout.addWidget(self.label_setpoint)

        self.spin_setpoint = QDoubleSpinBox(group)
        self.spin_setpoint.setObjectName("spin_load_setpoint")
        self.spin_setpoint.setButtonSymbols(
            QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.spin_setpoint.setKeyboardTracking(False)
        group_layout.addWidget(self.spin_setpoint)

        page_layout.addWidget(group)
        page_layout.addStretch(1)
        return page

    def _build_preset_page(self) -> QWidget:
        """The test picker over a description of what it will do."""
        page = QWidget(self.pages)
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(6)

        group, group_layout = cards.subcard(page)
        self.label_preset = cards.caption(group, "TEST")
        group_layout.addWidget(self.label_preset)

        self.combo_preset = QComboBox(group)
        self.combo_preset.setObjectName("combo_load_preset")
        self.combo_preset.setCursor(Qt.CursorShape.PointingHandCursor)
        for preset in PRESETS:
            self.combo_preset.addItem(preset.name, preset)
        self.combo_preset.currentIndexChanged.connect(self._on_preset_changed)
        group_layout.addWidget(self.combo_preset)

        # What the chosen profile does, and whether it is a stand-in. A preset
        # that claimed to be US06 while running five arbitrary steps would be
        # the worst thing in this card.
        self.label_preset_note = QLabel("", group)
        self.label_preset_note.setProperty("role", "note")
        self.label_preset_note.setTextFormat(Qt.TextFormat.PlainText)
        self.label_preset_note.setWordWrap(True)
        self.label_preset_note.setAlignment(Qt.AlignmentFlag.AlignLeft |
                                            Qt.AlignmentFlag.AlignTop)
        group_layout.addWidget(self.label_preset_note)

        page_layout.addWidget(group)
        page_layout.addStretch(1)
        return page

    def _build_readout(self) -> QFrame:
        """Volts, amps and watts as the instrument reports them.

        The only numbers in this card that are not the GUI's own. Everything
        above is what the load was told; this is what it is doing, which
        diverges the moment a limit is reached or the converter cannot supply
        what was asked for.
        """
        group, group_layout = cards.subcard(self)
        group.setToolTip(
            "Measured at the load's own terminals, twice a second.\n"
            "These are the instrument's numbers, not this window's: a "
            "setpoint it could not reach shows up here and nowhere else.")
        group_layout.setSpacing(4)
        group_layout.addWidget(cards.caption(group, "MEASURED"))

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        self._readouts = {}
        for name in MEASURED:
            cell = QHBoxLayout()
            cell.setContentsMargins(0, 0, 0, 0)
            cell.setSpacing(5)
            title = QLabel(MEASURED_UNITS[name], group)
            title.setProperty("role", "readoutName")
            value = QLabel("--", group)
            value.setProperty("role", "readoutValue")
            value.setProperty("state", "idle")
            value.setAlignment(Qt.AlignmentFlag.AlignRight |
                               Qt.AlignmentFlag.AlignVCenter)
            # Fixed width and a monospaced face: these change twice a second
            # and must not shuffle the row while they do.
            value.setMinimumWidth(62)
            value.setSizePolicy(QSizePolicy.Policy.Expanding,
                                QSizePolicy.Policy.Preferred)
            cell.addWidget(title)
            cell.addWidget(value)
            row.addLayout(cell, 1)
            self._readouts[name] = value
        group_layout.addLayout(row)
        return group

    # -- geometry ------------------------------------------------------
    def pin_page_height(self):
        """Hold the stack at the height of the page it is showing.

        Asked for after the stylesheet is up: a page's hint is a few pixels
        short until the style has finished with it, and those pixels are the
        bottom of a spin box.
        """
        self.pages.setFixedHeight(self._page_height(self.pages.currentIndex()))

    def _page_height(self, index: int) -> int:
        return self.pages.widget(index).sizeHint().height()

    def reserve_height(self) -> int:
        """How much taller than now this card can get, in pixels.

        The column it sits in gets this as extra floor, so flipping to the
        taller page unfolds into room that was already there instead of asking
        the window to grow. Same trick as the control panel's
        ``_reserve_control_growth``.
        """
        tallest = max(self._page_height(index)
                      for index in range(self.pages.count()))
        return max(0, tallest - self.pages.height())

    # -- state ---------------------------------------------------------
    def current_mode(self) -> LoadMode:
        return MODE_ORDER[self.pill_mode.current_index()]

    def current_preset(self):
        return self.combo_preset.currentData()

    def _on_mode_changed(self, index: int):
        """Give the value box the selected mode's range, unit and resolution.

        Qt's default range is 0 to 99.99, which refuses most of a 240 A load
        and all of a 1200 W one. The instrument's own plate is the honest
        limit, so a number the load would reject cannot be typed.
        """
        mode = MODE_ORDER[max(0, min(index, len(MODE_ORDER) - 1))]
        # The connected instrument's plate if there is one, the IT8514B's
        # otherwise: the box has to be bounded before anything is plugged in.
        rating = self.controller.load.rating if self.controller.connected             else IT8514B
        low, high = mode.span(rating)
        self.spin_setpoint.setDecimals(mode.decimals)
        self.spin_setpoint.setRange(low, high)
        self.spin_setpoint.setSingleStep(mode.step(rating))
        self.spin_setpoint.setSuffix(f" {mode.unit}")
        self.spin_setpoint.setToolTip(
            f"{MODE_HINTS[mode]}\n\n{low:g} to {high:g} {mode.unit}. "
            "Nothing is written until LOAD is pressed.")
        self.pill_mode.setToolTip(MODE_HINTS[mode])

    def _on_preset_changed(self, _index: int):
        preset = self.current_preset()
        if preset is None:
            return
        self.label_preset_note.setText(preset.describe())
        self.combo_preset.setToolTip(preset.describe())

    def _on_source_changed(self, _checked: bool):
        """Swap the page, and run the stack's height between the two.

        A running preset does not survive the flip: leaving it playing under a
        MANUAL page showing a different setpoint would be the card lying about
        what the instrument is doing.
        """
        index = self.switch_source.current_index()
        self.controller.stop_preset()
        self.pages.setCurrentIndex(index)
        self._page_anim.stop()
        self._page_anim.setStartValue(self.pages.height())
        self._page_anim.setEndValue(self._page_height(index))
        self._page_anim.start()
        self._refresh_load_button()

    # -- acting --------------------------------------------------------
    def _on_load(self):
        """What LOAD does, which depends on which page is showing.

        In MANUAL it writes the mode and the value. In PRESET it starts the
        profile, or stops one already running -- the same button, because a
        separate STOP would be dead half the time.
        """
        if self.switch_source.current_index() == MANUAL:
            self.controller.apply(self.current_mode(),
                                  self.spin_setpoint.value())
            return
        if self.controller.running_preset is not None:
            self.controller.stop_preset()
        else:
            preset = self.current_preset()
            if preset is not None:
                self.controller.start_preset(preset)

    def _on_input(self):
        self.controller.set_input(not self.controller.input_on)

    # -- reacting ------------------------------------------------------
    def _on_link_changed(self, connected: bool):
        """Light the card up, or put it out.

        Everything below the title goes with the link: a card that accepted a
        setpoint with nothing on the other end would be collecting a number to
        throw away.
        """
        self.label_title.setEnabled(connected)
        for widget in (self.switch_source, self.pill_mode, self.spin_setpoint,
                       self.combo_preset, self.btn_load, self.btn_input,
                       self.label_setpoint, self.label_preset,
                       self.label_preset_note):
            widget.setEnabled(connected)
        if not connected:
            self._on_input_changed(False)
            for value in self._readouts.values():
                value.setText("--")
                styles.set_state(value, "idle")
        else:
            # The rating may have come from the instrument rather than from the
            # default, so the value box is re-ranged against whatever answered.
            self._on_mode_changed(self.pill_mode.current_index())
        self._refresh_load_button()

    def _on_input_changed(self, on: bool):
        """Say whether the input is armed, in words and in colour.

        The only chromatic control in this window: the palette keeps red for
        what has to be legible before it is read, and an armed input is not a
        state to have to go looking for.
        """
        self.btn_input.setText("INPUT ON" if on else "INPUT OFF")
        styles.set_property(self.btn_input, "armed", bool(on))

    def _on_measured(self, reading: dict):
        """Show one poll. A quantity the instrument fumbled reads as dashes."""
        for name, value in self._readouts.items():
            number = reading.get(name)
            if number is None:
                value.setText("--")
                styles.set_state(value, "stale")
            else:
                value.setText(f"{number:8.3f}")
                styles.set_state(value, "")

    def _on_preset_step(self, index: int, total: int):
        """Follow a running profile in the picker and on the button."""
        self._refresh_load_button()
        preset = self.controller.running_preset
        if preset is None or index < 0:
            self._on_preset_changed(self.combo_preset.currentIndex())
            return
        step = preset.steps[index]
        self.label_preset_note.setText(
            f"{preset.name}: step {index + 1} of {total}\n"
            f"{step.value:g} {step.mode.unit} ({step.mode.label}) "
            f"for {step.seconds:g} s")

    def _refresh_load_button(self):
        """LOAD, or STOP while a profile is playing.

        The picker and the switch are locked for the duration: changing either
        mid-test would leave the card describing a profile that is not the one
        running.
        """
        running = self.controller.running_preset is not None
        preset_page = self.switch_source.current_index() == PRESET
        self.btn_load.setText("STOP" if running else "LOAD")
        if self.controller.connected:
            self.combo_preset.setEnabled(not running)
            self.switch_source.setEnabled(not running)
        if running:
            tip = ("Stop the running profile. The setpoint it wrote last "
                   "stays, and the input is left exactly as it is.")
        elif preset_page:
            tip = ("Start the selected profile. It writes one setpoint per "
                   "step and nothing in between, and draws nothing at all "
                   "unless the input is already armed.")
        else:
            tip = ("Write the mode and the value above to the load.\n"
                   "The only thing in this card that reaches the instrument "
                   "-- moving the pill or typing a number changes nothing "
                   "until this is pressed.")
        self.btn_load.setToolTip(tip)

    # -- theming -------------------------------------------------------
    def apply_theme(self, palette):
        """Recolour the two hand-painted controls; the QSS does the rest."""
        self.switch_source.apply_theme(palette)
        self.pill_mode.apply_theme(palette)
