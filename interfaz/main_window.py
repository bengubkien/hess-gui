import os
import platform
import time
from struct import pack

from PyQt6 import uic
from PyQt6.QtCore import QSize, Qt
from PyQt6.QtWidgets import (QAbstractSpinBox, QApplication, QCheckBox, QFrame,
                             QHBoxLayout, QLabel, QMainWindow, QSizePolicy,
                             QVBoxLayout, QWidget)
from PyQt6.QtCore import pyqtSignal, QTimer

from interfaz.serial_protocol.protocol import HessSerialPort
from interfaz.serial_protocol.ports import available_ports
from interfaz.serial_protocol.virtual_port import (VirtualHessPort, VIRTUAL_PORT_ID,
                                                   VIRTUAL_PORT_LABEL)
from interfaz.serial_protocol.commands import (Command, ControlFlag,
                                                control_config_write,
                                                get_data_names,
                                                get_short_names)
from interfaz.acquisition.csv_worker import CsvAcquisitionWorker
from interfaz.acquisition.streaming_worker import StreamingWorker
from interfaz.plotting.plot_manager import PlotManager
from interfaz.calibration import calibrate
from interfaz import styles
from interfaz.icons import transport_icon, ICON_PX
from interfaz.theme import ThemeManager
from interfaz.theme_switch import ThemeSwitch


#: Short label for each signal, used wherever the full name does not fit: the
#: trigger channel combo and the live readouts in the status bar.
#:
#: Taken from the protocol's own table rather than written out again here, and
#: lower-cased to match the notation the control panel and the firmware use
#: (`v_bus`, `i_sc`). One spelling of a signal across the whole window.
_SIGNAL_LABELS = {
    name: short.lower() for name, short
    in zip(get_data_names(Command.ALL), get_short_names(Command.ALL))
}

#: The control configuration bits, grouped by the converter they act on.
#:
#: The board's two converters are not interchangeable and the bits are not
#: symmetric -- gain scheduling exists on converter 1 only -- so the panel says
#: which is which instead of presenting four unrelated switches. Converter 1 is
#: the supercapacitor side: its inner loop drives i_sc and its outer loop
#: regulates the bus. Converter 2 is the battery side: i_bat inside, the
#: supercapacitor voltage outside. See boost-fw control_subsystem.v.
#:
#: Each entry is (caption, signal path, rows), and each row is
#: (attribute, flag, checkbox text, status-bar chip, tooltip). An empty signal
#: path leaves the caption on its own.
#:
#: Both cascade bits carry the same label: inside a sub-card that already names
#: its converter, "Outer voltage loop" says everything the longer name did. The
#: chips have to stand alone in the status bar, so those keep the number.
_CONTROL_GROUPS = (
    ("Converter 1 · Supercapacitor", "v_bus → i_sc", (
        ("check_cascade_vbus", ControlFlag.CASCADE_VBUS,
         "Outer voltage loop", "PI_V-1",
         "Closed: the bus voltage PI sets the supercapacitor current "
         "reference.\nOpen: that current follows the reference loaded here."),
        ("check_gain_scheduling", ControlFlag.GAIN_SCHEDULING,
         "Voltage gain scheduling", "GS-1",
         "Bus voltage loop only: the supercapacitor voltage PI is a "
         "fixed-gain module and ignores this bit."),
    )),
    ("Converter 2 · Battery", "v_sc → i_bat", (
        ("check_cascade_vsc", ControlFlag.CASCADE_VSC,
         "Outer voltage loop", "PI_V-2",
         "Closed: the supercapacitor voltage PI sets the battery current "
         "reference.\nOpen: that current follows the reference loaded here."),
    )),
    ("Both converters", "", (
        ("check_feedforward", ControlFlag.FEEDFORWARD,
         "Feedforward", "FF",
         "Adds the feedforward term to both duty cycles."),
    )),
)


def _unit_of(signal_name: str) -> str:
    """Engineering unit of a signal, from its name.

    The five channels are three voltages and two currents, and the names say
    which is which; a second table mapping name to unit would only be one more
    thing to keep in step with the packet.
    """
    return "A" if "current" in signal_name.lower() else "V"


class MainWindow(QMainWindow):
    enable_lectura_signal = pyqtSignal()
    disable_lectura_signal = pyqtSignal()
    enable_trigger_signal = pyqtSignal()
    disable_trigger_signal = pyqtSignal()
    enable_mode_signal = pyqtSignal()
    disable_mode_signal = pyqtSignal()
    enable_ref_signal = pyqtSignal()
    disable_ref_signal = pyqtSignal()
    enable_load_ref_signal = pyqtSignal()
    disable_load_ref_signal = pyqtSignal()

    def __init__(self):
        super().__init__()

        # Load Qt Designer layout relative to module location
        ui_path = os.path.join(os.path.dirname(__file__), 'main_window.ui')
        uic.loadUi(ui_path, self)
        self.setWindowTitle("HESS GUI")
        self._compose_settings_columns()
        self._compose_control_column()
        self._compose_status_bar()
        self._assemble_columns()
        self._responsive_layout_mode = None
        self._update_status_density()

        # Theme management: apply the global stylesheet and wire the toggle.
        # PlotManager must exist before the first apply(), which recolors any
        # open plot windows through _on_theme_changed.
        self.theme = ThemeManager(QApplication.instance(), self)
        self.plots = PlotManager(self.theme, self)
        self.theme_switch = ThemeSwitch(self.theme.current(), self)
        self.header_layout.addWidget(self.theme_switch)
        self.theme_switch.set_state(self.theme.is_dark())
        self.theme.theme_changed.connect(self._on_theme_changed)
        self.theme_switch.toggled.connect(lambda _: self.theme.toggle())
        self.theme.apply()

        styles.set_status_text(self.label_status, "Ready", "info")

        # Compact export controls. Ranges and suffixes are explicit instead of
        # being accidental consequences of a text mask.
        self.spin_export_duration.setDecimals(2)
        self.spin_export_duration.setRange(0.01, 3600.0)
        self.spin_export_duration.setSingleStep(0.10)
        self.spin_export_duration.setButtonSymbols(
            QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.spin_export_duration.setSuffix(" s")
        self.spin_export_duration.setValue(2.0)

        for name in get_data_names(Command.ALL):
            self.combo_trigger_channel.addItem(
                _SIGNAL_LABELS.get(name, name), name)
        self.combo_trigger_edge.addItem("Skip", None)
        self.combo_trigger_edge.addItem("Rising", "rising")
        self.combo_trigger_edge.addItem("Falling", "falling")
        self.combo_trigger_channel.setCurrentIndex(
            get_data_names(Command.ALL).index("Bus voltage"))
        self.spin_trigger_level.setDecimals(2)
        self.spin_trigger_level.setSingleStep(0.05)
        self.spin_trigger_level.setButtonSymbols(
            QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.spin_trigger_level.setValue(24.0)
        self.combo_trigger_channel.currentIndexChanged.connect(
            self._update_trigger_level_range)
        self.combo_trigger_edge.currentIndexChanged.connect(
            self._update_trigger_controls)
        self._update_trigger_level_range()

        # Connect GUI Buttons
        self.btn_refresh_ports.clicked.connect(self.refresh_ports)
        self.btn_connect.clicked.connect(self.connect_serial)
        self.btn_connect.clicked.connect(self.enable_mode_signal)
        self.btn_disconnect.clicked.connect(self.disconnect_serial)
        self.btn_disconnect.clicked.connect(self.disable_lectura_signal)
        self.btn_disconnect.clicked.connect(self.disable_mode_signal)
        self.btn_disconnect.clicked.connect(self.disable_trigger_signal)
        self.btn_load_ref.clicked.connect(self.load_reference)

        self.btn_plot.clicked.connect(self.generate_plot)
        self.btn_play.clicked.connect(self.play)
        self.btn_pause.clicked.connect(self.pause)
        self._apply_transport_icons(self.theme.current())

        # Acquisition modes selection
        self.radio_export.toggled.connect(self.switch_to_export)
        self.radio_streaming.toggled.connect(self.switch_to_streaming)

        self.stream_started = False
        self._active_signals = []   # what the running acquisition carries
        self._paused = False        # pause keeps the traces; a fresh run clears
        self.ctrl = {'break': False}
        # Readback key -> reference the board reported at connect.
        self._board_refs = {}
        self.serial_object = None

        # Link Thread / Worker Management signals
        self.enable_ref_signal.connect(self.ref_enable)
        self.disable_ref_signal.connect(self.ref_disable)
        self.enable_lectura_signal.connect(self.lectura_enable)
        self.disable_lectura_signal.connect(self.lectura_disable)
        self.enable_trigger_signal.connect(self.trigger_enable)
        self.disable_trigger_signal.connect(self.trigger_disable)
        self.enable_mode_signal.connect(self.mode_enable)
        self.disable_mode_signal.connect(self.mode_disable)
        self.enable_load_ref_signal.connect(self.ref_load_enable)
        self.disable_load_ref_signal.connect(self.ref_load_disable)

        # Connect references checkboxes to load enable
        for radio in (self.radio_ref_isc, self.radio_ref_ibat,
                      self.radio_ref_vbus, self.radio_ref_vsc):
            radio.clicked.connect(self.ref_load_enable)
            radio.clicked.connect(self._update_ref_range)
            radio.clicked.connect(self._show_board_reference)

        # In both modes the board streams ALL. The checkboxes choose the
        # signals the user wants to view, and in Export mode the CSV columns.
        for checkbox in (self.check_isc, self.check_ibat, self.check_vbus,
                         self.check_vsc, self.check_vbat):
            checkbox.stateChanged.connect(self.update_signal_selection)

        # Spinbox Configuration
        self.spinbox_ref_value.setDecimals(3)
        self.spinbox_ref_value.setSingleStep(0.005)
        self.spinbox_ref_value.setButtonSymbols(
            QAbstractSpinBox.ButtonSymbols.NoButtons)
        self._update_ref_range()
        # The box takes the spare width; LOAD keeps its natural size beside it.
        self.reference_value_layout.setStretch(0, 1)

        # Everything past the connection card is dead until a board answers.
        # Starting in the disabled look says so; the cards used to open with
        # bright titles over controls that ignored every click.
        self.mode_disable()
        self.lectura_disable()
        self.trigger_disable()
        self.ref_disable()
        self.ref_load_disable()
        self._set_control_config_enabled(False)

        # Prepopulate ports list
        self.refresh_ports()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_responsive_layout_mode"):
            self._update_status_density()

    def _compose_settings_columns(self):
        """Wrap the connection card in a column of its own.

        The .ui file declares the cards and this decides which column each ends
        up in. Keeping that split means a card can be moved between columns
        without reopening Designer, which is how the Reference card came to sit
        under Control (see _compose_control_column).
        """
        self.left_column = QWidget(self.centralwidget)
        self.left_column.setObjectName("left_column")
        self.left_column_layout = QVBoxLayout(self.left_column)
        self.left_column_layout.setContentsMargins(0, 0, 0, 0)
        self.left_column_layout.setSpacing(10)

        self.left_column_layout.addWidget(self.frame_2)
        self.left_column_layout.addStretch(1)

        self.verticalLayout_2.addStretch(1)

    def _compose_control_column(self):
        """Control configuration, and the references the open loops follow.

        The two belong together: every switch here decides whether a loop takes
        its reference from the board's own outer loop or from the value typed
        into the Reference card below it, so reading one without the other says
        nothing about what the converters are actually doing.
        """
        self.right_column = QWidget(self.centralwidget)
        self.right_column.setObjectName("right_column")
        self.right_column_layout = QVBoxLayout(self.right_column)
        self.right_column_layout.setContentsMargins(0, 0, 0, 0)
        self.right_column_layout.setSpacing(10)

        card = QFrame(self.right_column)
        card.setObjectName("frame_control")
        # Dynamic property the global stylesheet keys off to paint a surface
        # (see interfaz.theme); plain frames stay transparent.
        card.setProperty("card", True)
        card.setFrameShape(QFrame.Shape.StyledPanel)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(12, 10, 12, 12)
        card_layout.setSpacing(8)

        self.label_control = QLabel("Control", card)
        self.label_control.setProperty("role", "title")
        self.label_control.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(self.label_control)

        self._control_checks = {}
        self._control_captions = []
        for caption, path, rows in _CONTROL_GROUPS:
            card_layout.addWidget(self._build_control_group(card, caption,
                                                            path, rows))

        self.right_column_layout.addWidget(card)
        self.right_column_layout.addWidget(self.frame_7)
        self.right_column_layout.addStretch(1)

        # The board is only told what to do once the operator actually asks for
        # something. Pushing this panel's defaults the moment a second copy of
        # the interface connects would open both cascades on a board that is
        # already running.
        self._control_config_asserted = False
        self._control_config_timer = QTimer(self)
        self._control_config_timer.setInterval(1000)
        self._control_config_timer.timeout.connect(self._refresh_control_config)
        self._control_config_timer.start()

    def _build_control_group(self, parent, caption, path, rows) -> QFrame:
        """One converter's worth of control bits, as a sub-card.

        The caption names the converter and the hint beside it names the
        cascade in the firmware's own notation, so a switch can be traced back
        to the loop it opens without opening the tooltip.
        """
        group = QFrame(parent)
        group.setProperty("subcard", True)
        group.setFrameShape(QFrame.Shape.StyledPanel)
        group_layout = QVBoxLayout(group)
        group_layout.setContentsMargins(10, 7, 10, 8)
        group_layout.setSpacing(2)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 2)
        head.setSpacing(10)
        title = QLabel(caption.upper(), group)
        title.setProperty("role", "caption")
        title.setEnabled(False)
        self._control_captions.append(title)
        head.addWidget(title)
        head.addStretch(1)
        # Only the per-converter groups name a cascade. The group that acts on
        # both has no single path to point at, so it gets no hint.
        if path:
            hint = QLabel(path, group)
            hint.setProperty("role", "captionHint")
            hint.setEnabled(False)
            self._control_captions.append(hint)
            head.addWidget(hint)
        group_layout.addLayout(head)

        for attr, flag, text, _chip, tip in rows:
            box = QCheckBox(text, group)
            box.setObjectName(attr)
            box.setToolTip(tip)
            box.setEnabled(False)
            group_layout.addWidget(box)
            setattr(self, attr, box)
            self._control_checks[flag] = box
            box.toggled.connect(self._on_control_config_changed)

        return group

    # ------------------------------------------------------------------
    # status bar
    # ------------------------------------------------------------------
    def _compose_status_bar(self):
        """Fill the bottom strip: message, live readings, control-loop state.

        The strip used to carry nothing but the last message. The two things an
        operator otherwise has to go looking for -- what the board is measuring
        right now, and which loops are closed -- are the two things that belong
        somewhere always visible, so they live here rather than in a panel that
        competes with the settings for space.
        """
        # The message takes whatever room the readings leave, and is clipped
        # rather than pushing them off the end of a narrow window.
        self.label_status.setSizePolicy(QSizePolicy.Policy.Ignored,
                                        QSizePolicy.Policy.Preferred)

        self.readout_strip = QFrame(self.status_bar)
        self.readout_strip.setObjectName("readout_strip")
        readout_layout = QHBoxLayout(self.readout_strip)
        readout_layout.setContentsMargins(0, 0, 0, 0)
        readout_layout.setSpacing(14)

        # Keyed by the same names the acquisition workers put in their sample
        # dicts, so a readout cannot drift from the packet it displays.
        self._readouts = {}
        for name in get_data_names(Command.ALL):
            unit = _unit_of(name)
            cell = QHBoxLayout()
            cell.setContentsMargins(0, 0, 0, 0)
            cell.setSpacing(5)

            title = QLabel(_SIGNAL_LABELS.get(name, name), self.readout_strip)
            title.setProperty("role", "readoutName")
            value = QLabel("--", self.readout_strip)
            value.setProperty("role", "readoutValue")
            value.setProperty("state", "idle")
            value.setToolTip(name)
            value.setAlignment(Qt.AlignmentFlag.AlignRight |
                               Qt.AlignmentFlag.AlignVCenter)
            # Fixed width plus a monospaced font: the numbers change eight
            # times a second and must not shuffle the row while they do.
            value.setMinimumWidth(68)

            cell.addWidget(title)
            cell.addWidget(value)
            readout_layout.addLayout(cell)
            self._readouts[name] = (value, unit)

        self.chip_strip = QFrame(self.status_bar)
        self.chip_strip.setObjectName("chip_strip")
        chip_layout = QHBoxLayout(self.chip_strip)
        chip_layout.setContentsMargins(0, 0, 0, 0)
        chip_layout.setSpacing(5)

        self._control_chips = {}
        for caption, _path, rows in _CONTROL_GROUPS:
            for _attr, flag, text, chip_text, tip in rows:
                chip = QLabel(chip_text, self.chip_strip)
                chip.setProperty("role", "chip")
                chip.setProperty("state", "idle")
                # A chip stands alone down here, away from the sub-card that
                # says which converter it belongs to, and both cascades share
                # a label -- so the tooltip carries the converter itself.
                chip.setToolTip(f"{caption} — {text}\n{tip}")
                chip_layout.addWidget(chip)
                self._control_chips[flag] = chip

        self._readout_separator = self._status_separator()
        self.status_layout.addWidget(self.readout_strip)
        self.status_layout.addWidget(self._readout_separator)
        self.status_layout.addWidget(self.chip_strip)

        self._latest_sample = None
        # Samples arrive up to 50 times a second, which is far faster than a
        # number can be read. The labels are repainted on a timer instead, so
        # the rate the eye sees is set here and not by the link.
        self._readout_timer = QTimer(self)
        self._readout_timer.setInterval(125)
        self._readout_timer.timeout.connect(self._refresh_readouts)
        self._readout_timer.start()
        # Explicitly not connected: the port is opened further down __init__,
        # so there is nothing yet for _connected() to look at.
        self._update_control_chips(False)

    def _status_separator(self) -> QFrame:
        """A hairline between two zones of the status bar."""
        line = QFrame(self.status_bar)
        line.setProperty("role", "separator")
        line.setFixedWidth(1)
        line.setFixedHeight(16)
        return line

    def _on_sample(self, _timestamp, values):
        """Keep the newest sample; _refresh_readouts is what displays it."""
        self._latest_sample = values

    def _refresh_readouts(self):
        """Repaint the live readings from the newest sample.

        A finished run leaves its last values on screen, greyed: blanking them
        the moment the stream stops throws away the end of the run, which is
        usually the part worth reading.
        """
        sample = self._latest_sample
        if sample is None:
            state = "idle"
        elif self._is_acquiring():
            state = "live"
        else:
            state = "stale"

        for name, (label, unit) in self._readouts.items():
            value = None if sample is None else sample.get(name)
            text = "--" if value is None else f"{value:.2f} {unit}"
            if label.text() != text:
                label.setText(text)
            styles.set_state(label, state)

    def _update_control_chips(self, connected=None):
        """Mirror the control panel in the status bar.

        Three states rather than two: a chip that is merely unticked and one
        that nobody has asked the board about yet mean different things, and
        showing both as "off" would claim knowledge the interface does not
        have -- the board never reports its configuration back.
        """
        if connected is None:
            connected = self._connected()
        for flag, chip in self._control_chips.items():
            if not connected:
                state = "idle"
            else:
                state = "on" if self._control_checks[flag].isChecked() else "off"
            styles.set_state(chip, state)

    # ------------------------------------------------------------------
    # control configuration
    # ------------------------------------------------------------------
    def _control_flags(self) -> int:
        """The configuration word the checkboxes currently describe."""
        flags = 0
        for flag, box in self._control_checks.items():
            if box.isChecked():
                flags |= int(flag)
        return flags

    def _send_control_config(self) -> bool:
        if not self._connected():
            return False
        try:
            self.serial_object.write(control_config_write(self._control_flags()))
        except Exception as e:
            styles.set_status_text(
                self.label_status, f"Control configuration failed: {e}", "error")
            return False
        return True

    def _on_control_config_changed(self):
        self._update_control_chips()
        if not self._connected():
            styles.set_status_text(self.label_status, "Serial not connected", "error")
            return
        if self._send_control_config():
            self._control_config_asserted = True
            styles.set_status_text(
                self.label_status, "Control configuration sent", "success")

    def _refresh_control_config(self):
        """Re-send periodically so a board reset cannot leave this panel lying.

        There is no readback: the board never reports its configuration, and
        with the switches gone nothing else shows it either. Power-cycling or
        reprogramming the board silently returns it to all zeros while these
        boxes still show whatever was last chosen. Re-sending the same word
        once a second is idempotent and closes that gap without needing a new
        packet type.
        """
        if self._control_config_asserted and self._connected():
            self._send_control_config()

    def _set_control_config_enabled(self, enabled: bool):
        for box in self._control_checks.values():
            styles.set_checkable_style(box, enabled)
        for label in self._control_captions:
            styles.set_label_style(label, enabled)
        styles.set_label_style(self.label_control, enabled, is_title=True)
        self._update_control_chips(enabled)

    def _assemble_columns(self):
        """Lay the three columns out side by side, pinned to the top.

        The columns never wrap. They fit side by side from about 860 px, which
        is narrower than the window is allowed to get, so the only thing a
        wrapping mode could ever do here is stack a column the window has no
        height for and clip the one beside it.
        """
        alignment = Qt.AlignmentFlag.AlignTop
        columns = (self.left_column, self.center_column, self.right_column)
        for column, widget in enumerate(columns):
            self.body_layout.addWidget(widget, 0, column, 1, 1, alignment)

        # The denser settings column receives a little more of the spare room.
        for column, stretch in enumerate((2, 3, 2)):
            self.body_layout.setColumnStretch(column, stretch)
        # Spare height goes to the empty row below, so the cards stay at the top.
        self.body_layout.setRowStretch(0, 0)
        self.body_layout.setRowStretch(1, 1)

    def _update_status_density(self):
        """Drop the live readings when the status bar runs out of room.

        Five readings and the chips need around 800 px between them. Below
        roughly 1100 px of window there is not enough left over for a message
        anyone can read, and a status bar that cannot show its status is a
        worse trade than one reading fewer.
        """
        mode = "wide" if self.width() >= 1100 else "compact"
        if mode == self._responsive_layout_mode:
            return
        self.readout_strip.setVisible(mode == "wide")
        self._readout_separator.setVisible(mode == "wide")
        self._responsive_layout_mode = mode

    def _on_theme_changed(self, palette):
        """React to a theme switch: recolor the toggle and every open plot."""
        self.theme_switch.apply_theme(palette)
        self._apply_transport_icons(palette)
        self.plots.apply_theme(palette)

    # ------------------------------------------------------------------
    # plot windows
    # ------------------------------------------------------------------
    def _checked_signals(self) -> list:
        """Names of the ticked reading checkboxes, in packet order.

        Indexed into the ALL packet's name list rather than hardcoded, so the
        names always match the ones the acquisition workers put in their sample
        dicts. Positions rather than per-signal commands: v_bat has no command
        of its own -- the 4-bit KLV key space is full -- so its only identity is
        where it sits inside ALL.
        """
        names = get_data_names(Command.ALL)
        boxes = (self.check_isc, self.check_ibat, self.check_vbus,
                 self.check_vsc, self.check_vbat)
        return [names[i] for i, box in enumerate(boxes) if box.isChecked()]

    def generate_plot(self):
        """Open a window showing the ticked signals.

        Windows are never edited after creation: to change what one shows, close
        it and generate another. That keeps the plots a plain reflection of the
        checkboxes with no hidden per-window state.
        """
        names = self._checked_signals()
        if not names:
            styles.set_status_text(self.label_status, "Tick the signals to plot", "error")
            return
        win = self.plots.new_window(names)

        # Mid-run the checkboxes can ask for signals the frozen command does not
        # send. Those lines stay empty rather than plotting a false zero, so say
        # so instead of leaving the user staring at a blank trace.
        absent = [n for n in names if n not in self._active_signals] if self._is_acquiring() else []
        if absent:
            styles.set_status_text(
                self.label_status,
                f'Plot opened: {win.windowTitle()} - {len(absent)} signal(s) '
                f'not in the running stream', "info")
        else:
            styles.set_status_text(
                self.label_status, f'Plot opened: {win.windowTitle()}', "success")

    def _is_acquiring(self) -> bool:
        for name in ('csv_worker', 'streaming_worker'):
            worker = getattr(self, name, None)
            if worker is not None and worker.isRunning():
                return True
        return False

    def _apply_transport_icons(self, palette):
        """Repaint the play/pause icons for the active palette.

        They are pixmaps, so unlike everything else in the window they cannot be
        restyled by the stylesheet and have to be regenerated on a theme change.
        """
        ratio = self.devicePixelRatioF()
        for button, shape in ((self.btn_play, 'play'), (self.btn_pause, 'pause')):
            button.setIcon(transport_icon(shape, palette, ICON_PX, ratio))
            button.setIconSize(QSize(ICON_PX, ICON_PX))

    def _connected(self) -> bool:
        return self.serial_object is not None and self.serial_object.is_open

    def _update_transport(self):
        """Make play/pause show what is actually running."""
        running = self._is_acquiring()
        styles.set_button_style(self.btn_play, self._connected() and not running)
        styles.set_button_style(self.btn_pause, running)

    def play(self):
        """Start, or resume after a pause, whichever mode is selected."""
        if not self._connected():
            styles.set_status_text(self.label_status, "Not connected", "error")
            return
        if self.radio_streaming.isChecked():
            # Resuming keeps the traces and carries the time axis on; starting
            # cold clears them.
            self.start_streaming(fresh=not self._paused)
        elif self.radio_export.isChecked():
            self.start_export_acquisition()
        else:
            styles.set_status_text(self.label_status, "Select Export or Streaming", "error")
            return
        self._paused = False

    def pause(self):
        """Quiet the board but leave the plots exactly as they are.

        This is what the old STOP did, minus destroying what you were looking
        at: the traces stay on screen and play continues the time axis.
        """
        if not self._is_acquiring():
            return
        self._paused = True
        self.stop_acquisition()

    def closeEvent(self, event):
        """Quiet the board, then close the plot windows so the app can exit."""
        if self._is_acquiring():
            self.stop_acquisition()
        self.plots.close_all()
        super().closeEvent(event)

    def switch_to_export(self):
        if not self.radio_export.isChecked():
            return
        if self._is_acquiring():
            self.stop_acquisition()      # leaving streaming: quiet the board
        self._paused = False
        self.enable_trigger_signal.emit()
        self.enable_lectura_signal.emit()
        self.update_signal_selection()

    def switch_to_streaming(self):
        """Selecting Streaming turns the stream on.

        Streaming is a service rather than a command to be configured: it runs,
        and plot windows are views onto it. Nothing has to be selected first and
        there is no START to press.
        """
        if not self.radio_streaming.isChecked():
            return
        self.disable_trigger_signal.emit()
        self.enable_lectura_signal.emit()
        self._paused = False
        if self._connected():
            self.start_streaming(fresh=True)

    def refresh_ports(self):
        self.baudrates = ['1200', '1800', '2400', '4800', '9600', '19200', '38400', '57600', '115200', '250000', '500000', '921600']
        self.combo_ports.clear()
        self.combo_baudrates.clear()
        # The label is for the user; the device name rides along as item data,
        # so renaming a board in the UI cannot change what actually gets opened.
        for label, port_name in available_ports():
            self.combo_ports.addItem(label, port_name)
        self.combo_baudrates.addItems(self.baudrates)
        self.combo_baudrates.setCurrentText(self.baudrates[-1])

        styles.set_status_text(self.label_status, "Ports refreshed", "info")
        styles.set_button_style(self.btn_connect, True)

    def connect_serial(self):
        selected = self.combo_ports.currentData()
        if not selected:
            styles.set_status_text(self.label_status, "No port selected", "error")
            return
        self.baud = self.combo_baudrates.currentText()

        try:
            if selected == VIRTUAL_PORT_ID:
                self.port = VIRTUAL_PORT_LABEL
                self.serial_object = VirtualHessPort()
                settle_ms = 0        # nothing to reset, nothing to wait for
            else:
                self.port = "/dev/" + selected if platform.system() == 'Linux' else selected
                self.serial_object = HessSerialPort(self.port, self.baud, bytesize=8, stopbits=1, timeout=1.0)
                settle_ms = 2000     # Arduino bootloader reset
            styles.set_status_text(self.label_status, f"Connecting to: {self.port}...", "info")

            # Disable buttons during connection initialization
            styles.set_button_style(self.btn_connect, False)
            styles.set_button_style(self.btn_refresh_ports, False)

            QTimer.singleShot(settle_ms, self._on_serial_connected)
        except Exception as e:
            styles.set_status_text(self.label_status, f"Connection failed: {str(e)}", "error")
            print(f"Error opening serial port: {e}")
            styles.set_button_style(self.btn_connect, True)
            styles.set_button_style(self.btn_refresh_ports, True)

    def _on_serial_connected(self):
        if self.serial_object is None or not self.serial_object.is_open:
            styles.set_status_text(self.label_status, "Connection lost during initialization", "error")
            styles.set_button_style(self.btn_connect, True)
            styles.set_button_style(self.btn_refresh_ports, True)
            return

        styles.set_status_text(self.label_status, f"Connected to: {self.port}", "success")
        self.enable_ref_signal.emit()
        # Make the board hand over the references it is already holding, so
        # the value box never shows a number nobody has confirmed.
        self.sync_board_references()
        # Enabled, but nothing is sent yet: the board keeps whatever it has
        # until the operator changes something here. See _refresh_control_config.
        self._set_control_config_enabled(True)

        styles.set_button_style(self.btn_disconnect, True)
        styles.set_button_style(self.btn_refresh_ports, False)
        styles.set_button_style(self.btn_connect, False)

        if self.radio_export.isChecked():
            self.switch_to_export()
        elif self.radio_streaming.isChecked():
            self.switch_to_streaming()

    def disconnect_serial(self):
        if self._is_acquiring():
            self.stop_acquisition()
        if self.serial_object is not None:
            try:
                self.serial_object.close()
            except Exception:
                pass
        self.disable_ref_signal.emit()
        self.disable_load_ref_signal.emit()
        self._board_refs.clear()
        self._set_control_config_enabled(False)
        # Reconnecting starts over: the next session must not resume pushing a
        # configuration the operator has not asked for again.
        self._control_config_asserted = False
        styles.set_status_text(self.label_status, f"Disconnected from: {self.port}", "error")

        styles.set_button_style(self.btn_connect, True)
        styles.set_button_style(self.btn_refresh_ports, True)
        styles.set_button_style(self.btn_disconnect, False)
        self._update_transport()

    def lectura_enable(self):
        styles.set_label_style(self.label_signals, True, is_title=True)
        styles.set_label_style(self.label_signals_caption, True)
        styles.set_button_style(self.btn_plot, True)
        styles.set_checkable_style(self.check_isc, True)
        styles.set_checkable_style(self.check_ibat, True)
        styles.set_checkable_style(self.check_vbus, True)
        styles.set_checkable_style(self.check_vsc, True)
        styles.set_checkable_style(self.check_vbat, True)
        self._update_transport()

    def lectura_disable(self):
        styles.set_label_style(self.label_signals, False, is_title=True)
        styles.set_label_style(self.label_signals_caption, False)
        styles.set_button_style(self.btn_plot, False)
        styles.set_button_style(self.btn_play, False)
        styles.set_button_style(self.btn_pause, False)
        styles.set_checkable_style(self.check_isc, False)
        styles.set_checkable_style(self.check_ibat, False)
        styles.set_checkable_style(self.check_vbus, False)
        styles.set_checkable_style(self.check_vsc, False)
        styles.set_checkable_style(self.check_vbat, False)

    def trigger_enable(self):
        styles.set_label_style(self.label_export_settings, True, is_title=True)
        styles.set_label_style(self.label_duration, True)
        styles.set_label_style(self.label_trigger_edge, True)
        styles.set_checkable_style(self.spin_export_duration, True)
        styles.set_checkable_style(self.combo_trigger_edge, True)
        self._update_trigger_controls()

    def trigger_disable(self):
        for label in (self.label_export_settings, self.label_duration,
                      self.label_trigger_level, self.label_trigger_channel,
                      self.label_trigger_edge):
            styles.set_label_style(label, False, is_title=label is self.label_export_settings)
        for widget in (self.spin_export_duration, self.spin_trigger_level,
                       self.combo_trigger_channel, self.combo_trigger_edge):
            styles.set_checkable_style(widget, False)

    def _update_trigger_controls(self):
        """Enable channel/level only when a threshold edge is selected."""
        active = (self.combo_trigger_edge.isEnabled() and
                  self.combo_trigger_edge.currentData() is not None)
        styles.set_label_style(self.label_trigger_level, active)
        styles.set_label_style(self.label_trigger_channel, active)
        styles.set_checkable_style(self.spin_trigger_level, active)
        styles.set_checkable_style(self.combo_trigger_channel, active)

    def _channel_span(self, channel) -> tuple:
        """The calibrated span of one channel, from the ADC's two endpoints.

        Both ends come from :func:`calibrate`, so a recalibration moves the
        limits with the readings instead of leaving a stale constant behind.
        """
        signal_names = get_data_names(Command.ALL)
        index = signal_names.index(channel)
        endpoints = (calibrate(Command.ALL, index, 0),
                     calibrate(Command.ALL, index, 0x0FFF))
        return min(endpoints), max(endpoints)

    def _update_trigger_level_range(self):
        """Follow the selected channel's calibrated ADC range and unit."""
        channel = self.combo_trigger_channel.currentData()
        if channel not in get_data_names(Command.ALL):
            return
        low, high = self._channel_span(channel)
        self.spin_trigger_level.setRange(low, high)
        self.spin_trigger_level.setSuffix(f" {_unit_of(channel)}")

    def _selected_reference(self):
        """Signal name of the ticked reference radio, or None."""
        for radio, name in ((self.radio_ref_isc, "Supercapacitor current"),
                            (self.radio_ref_ibat, "Battery current"),
                            (self.radio_ref_vbus, "Bus voltage"),
                            (self.radio_ref_vsc, "Supercapacitor voltage")):
            if radio.isChecked():
                return name
        return None

    def _update_ref_range(self):
        """Give the reference box the selected channel's range and unit.

        Qt's default range is 0 to 99.99, which silently refuses every negative
        current reference -- and both current channels are bipolar. The
        measurable span is the honest limit, widened to include zero so a loop
        can always be asked to hold at nothing.
        """
        channel = self._selected_reference()
        if channel is None:
            self.spinbox_ref_value.setSuffix("")
            return
        low, high = self._channel_span(channel)
        self.spinbox_ref_value.setRange(min(low, 0.0), max(high, 0.0))
        self.spinbox_ref_value.setSuffix(f" {_unit_of(channel)}")

    def mode_enable(self):
        styles.set_label_style(self.label_mode, True, is_title=True)
        styles.set_checkable_style(self.radio_export, True)
        styles.set_checkable_style(self.radio_streaming, True)

    def mode_disable(self):
        styles.set_label_style(self.label_mode, False, is_title=True)
        styles.set_checkable_style(self.radio_export, False)
        styles.set_checkable_style(self.radio_streaming, False)

    def _set_reference_enabled(self, enabled: bool):
        styles.set_label_style(self.label_reference, enabled, is_title=True)
        styles.set_label_style(self.label_ref_channel, enabled)
        styles.set_label_style(self.label_ref_value, enabled)
        for radio in (self.radio_ref_isc, self.radio_ref_ibat,
                      self.radio_ref_vbus, self.radio_ref_vsc):
            styles.set_checkable_style(radio, enabled)

    def ref_enable(self):
        self._set_reference_enabled(True)

    def ref_disable(self):
        self._set_reference_enabled(False)

    def ref_load_enable(self):
        styles.set_checkable_style(self.spinbox_ref_value, True)
        styles.set_button_style(self.btn_load_ref, True)

    def ref_load_disable(self):
        styles.set_checkable_style(self.spinbox_ref_value, False)
        styles.set_button_style(self.btn_load_ref, False)

    def load_reference(self):
        if self.serial_object is None or not self.serial_object.is_open:
            styles.set_status_text(self.label_status, "Serial not connected", "error")
            return

        if self.radio_ref_isc.isChecked():
            print("Loading Isc ref")
            cmd = Command.REF_ISC
        elif self.radio_ref_ibat.isChecked():
            print("Loading Ibat ref")
            cmd = Command.REF_IBAT
        elif self.radio_ref_vbus.isChecked():
            print("Loading Vbus ref")
            cmd = Command.REF_VBUS
        elif self.radio_ref_vsc.isChecked():
            print("Loading Vsc ref")
            cmd = Command.REF_VSC
        else:
            styles.set_status_text(self.label_status, "Select reference channel", "error")
            return

        valor_escalonado = self.spinbox_ref_value.value() * (2**20)
        valor_clampeado = max(min(valor_escalonado, (2 ** (32 - 1)) - 1),
                              -(2 ** (32 - 1)))

        # El comando y los cuatro bytes del valor se envian en UNA escritura.
        # Enviarlos de a uno los reparte en transacciones USB distintas, con
        # la latencia del adaptador entre medio (1 a 16 ms), y el
        # decodificador de la placa abandona la secuencia por timeout.
        self.serial_object.write(pack('B', cmd) + pack('>i', int(valor_clampeado)))
        styles.set_status_text(self.label_status, "Reference loaded", "success")

    def _reference_keys(self):
        """Reference radio -> readback command for that channel."""
        return {self.radio_ref_isc: Command.REFRESH_ISC,
                self.radio_ref_ibat: Command.REFRESH_IBAT,
                self.radio_ref_vbus: Command.REFRESH_VBUS,
                self.radio_ref_vsc: Command.REFRESH_VSC}

    def sync_board_references(self):
        """Read the four references the board is holding, right after connect.

        This used to be the REFRESH button: one channel at a time, whenever
        the operator remembered to press it, so the value box could sit on a
        number the board had never confirmed. Asking once at connect covers
        every channel before any of them can be shown.

        The four commands go out together and the replies are collected under
        a single deadline; asking one at a time would multiply the wait for a
        board that is not answering at all.
        """
        self._board_refs.clear()
        if not self._connected():
            return

        pending = set(self._reference_keys().values())
        for key in pending:
            self.serial_object.write(pack('B', key))

        deadline = time.monotonic() + 2.0
        while pending and time.monotonic() < deadline:
            for key, payload in self.serial_object.read_packets(accept_keys=pending):
                if len(payload) == 4:
                    # Signed: both current references are bipolar, and reading
                    # them unsigned turns a small negative one into a huge
                    # positive number.
                    self._board_refs[key] = int.from_bytes(
                        payload, byteorder='big', signed=True) / (2 ** 20)
                    pending.discard(key)

        if pending:
            styles.set_status_text(
                self.label_status,
                "The board did not report its loaded reference", "error")
        self._show_board_reference()

    def _show_board_reference(self):
        """Put the board's own value for the selected channel in the box."""
        for radio, key in self._reference_keys().items():
            if radio.isChecked() and key in self._board_refs:
                self.spinbox_ref_value.setValue(self._board_refs[key])
                return

    def update_signal_selection(self):
        """Keep Export feedback useful without restricting signal combinations."""
        if (not self.radio_export.isChecked() or self._is_acquiring()):
            return
        selected = self._checked_signals()
        if selected:
            styles.set_status_text(
                self.label_status,
                f"{len(selected)} signal(s) selected for export", "success")
        else:
            styles.set_status_text(
                self.label_status, "Select at least one signal to export", "info")

    def start_export_acquisition(self):
        if not self._connected() or self._is_acquiring():
            return
        output_signals = self._checked_signals()
        if not output_signals:
            styles.set_status_text(
                self.label_status, "Select at least one signal to export", "error")
            return

        edge = self.combo_trigger_edge.currentData()
        trigger_config = {
            'enabled': edge is not None,
            'channel': self.combo_trigger_channel.currentData(),
            'edge': edge,
            'value': self.spin_trigger_level.value(),
        }

        # The board always sends every channel. Checkboxes select CSV columns;
        # the default plot uses the same subset while later plot windows may use
        # any channel present in the ALL stream.
        self._active_signals = get_data_names(Command.ALL)
        self.plots.begin(output_signals, open_default=True)

        self.csv_worker = CsvAcquisitionWorker(
            self.serial_object, Command.ALL, self.spin_export_duration.value(),
            output_signals, trigger_config)
        self.csv_worker.data_ready.connect(self.plots.dispatch)
        self.csv_worker.data_ready.connect(self._on_sample)
        self.csv_worker.status_msg.connect(self.handle_worker_status)
        self.csv_worker.finished.connect(self.export_acquisition_finished)

        self.csv_worker.start()
        self._update_transport()

    def export_acquisition_finished(self, filename):
        self.enable_lectura_signal.emit()
        self._update_transport()
        if filename:
            styles.set_status_text(self.label_status, f"Saved CSV: {filename}", "success")
        else:
            styles.set_status_text(self.label_status, "Export stopped", "info")

    def start_streaming(self, fresh=True):
        """Stream every channel.

        Always ALL, never a narrower command. The link carries it comfortably,
        and it means the checkboxes only choose what to *plot* -- so any
        combination works, including the pairs the board has no command for
        (there is no "both currents", see serial_protocol/commands.py).
        """
        if not self._connected() or self._is_acquiring():
            return

        self._active_signals = get_data_names(Command.ALL)
        # Streaming does not clear the windows on resume, and does not conjure
        # one either: it runs continuously, so a window generated later simply
        # fills in from the live stream.
        if fresh:
            self.plots.begin(self._active_signals, open_default=False)
        else:
            self.plots.resume()

        self.stream_started = True
        self.streaming_worker = StreamingWorker(self.serial_object, Command.ALL, self.ctrl)
        self.streaming_worker.data_ready.connect(self.plots.dispatch)
        self.streaming_worker.data_ready.connect(self._on_sample)
        self.streaming_worker.status_msg.connect(self.handle_worker_status)
        self.streaming_worker.finished.connect(self.streaming_finished)

        self.streaming_worker.start()
        self._update_transport()
        styles.set_status_text(self.label_status, "Streaming", "success")

    def streaming_finished(self):
        self.enable_lectura_signal.emit()
        self.stream_started = False
        self._update_transport()
        styles.set_status_text(
            self.label_status,
            "Paused" if self._paused else "Streaming stopped", "info")

    def handle_worker_status(self, msg, msg_type):
        styles.set_status_text(self.label_status, msg, msg_type)

    def stop_acquisition(self):
        if self.serial_object is not None and self.serial_object.is_open:
            try:
                self.serial_object.write(pack('B', Command.STOP))
            except Exception:
                pass

        self.ctrl['break'] = True

        # Stop background worker threads
        if hasattr(self, 'csv_worker') and self.csv_worker.isRunning():
            self.csv_worker.stop()
            self.csv_worker.wait()

        if hasattr(self, 'streaming_worker') and self.streaming_worker.isRunning():
            self.streaming_worker.wait()

        self.stream_started = False
        self._active_signals = []

        # The checkboxes are deliberately left as they are. They choose what to
        # plot, not what to acquire, so a pause must not wipe the selection.
        self.enable_lectura_signal.emit()
        self._update_transport()
