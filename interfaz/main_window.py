import os
import platform

from PyQt6 import uic
from PyQt6.QtCore import (QEasingCurve, QParallelAnimationGroup, QSize, Qt,
                          QVariantAnimation)
from PyQt6.QtWidgets import (QAbstractSpinBox, QApplication, QCheckBox,
                             QDoubleSpinBox, QFrame, QGridLayout, QHBoxLayout,
                             QLabel, QMainWindow, QPushButton, QSizePolicy,
                             QStackedWidget, QVBoxLayout, QWidget)
from PyQt6.QtCore import pyqtSignal, QTimer

from interfaz.serial_protocol.protocol import HessSerialPort
from interfaz.serial_protocol.ports import available_ports
from interfaz.serial_protocol.virtual_port import (VirtualHessPort, VIRTUAL_PORT_ID,
                                                   VIRTUAL_PORT_LABEL)
from interfaz.serial_protocol.commands import (RECOMMENDED_GAINS, STATUS_MASK,
                                               BoardStatus, Command,
                                               ControlFlag, get_data_names,
                                               get_short_names)
from interfaz.serial_protocol.framing import (ADAPTIVE_LAW_BUILT, CONFIG_MASK,
                                              Op, Register, from_fixed,
                                              from_gain, to_fixed, to_gain)
from interfaz.acquisition.csv_worker import CsvAcquisitionWorker
from interfaz.acquisition.streaming_worker import StreamingWorker
from interfaz.plotting.plot_manager import PlotManager
from interfaz.calibration import calibrate
from interfaz import styles
from interfaz.icons import transport_icon, ICON_PX
from interfaz.segmented_switch import SegmentedSwitch, SLIDE_MS
from interfaz.theme import DARK, ThemeManager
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
#: Each entry is (caption, signal path, rows, extras), and each row is
#: (attribute, flag, checkbox text, status-bar chip, tooltip). An empty signal
#: path leaves the caption on its own. ``extras`` names a block of controls
#: that are not checkboxes and is None for almost every group; see
#: :meth:`MainWindow._build_control_group`.
#:
#: Both cascade bits carry the same label: inside a sub-card that already names
#: its converter, "Outer voltage loop" says everything the longer name did. The
#: chips have to stand alone in the status bar, so those keep the number.
_PI_GROUPS = (
    ("Converter 1 · Supercapacitor", "v_bus → i_sc", (
        ("check_cascade_vbus", ControlFlag.CASCADE_VBUS,
         "Outer voltage loop", "PI_V-1",
         "Closed: the bus voltage PI sets the supercapacitor current "
         "reference.\nOpen: that current follows the reference loaded here."),
        ("check_gain_scheduling", ControlFlag.GAIN_SCHEDULING,
         "Voltage gain scheduling", "GS-1",
         "Bus voltage loop only: the supercapacitor voltage PI is a "
         "fixed-gain module and ignores this bit."),
    ), None),
    ("Converter 2 · Battery", "v_sc → i_bat", (
        ("check_cascade_vsc", ControlFlag.CASCADE_VSC,
         "Outer voltage loop", "PI_V-2",
         "Closed: the supercapacitor voltage PI sets the battery current "
         "reference.\nOpen: that current follows the reference loaded here."),
    ), None),
)

#: The same two converters under the super-twisting architecture.
#:
#: The captions are deliberately identical to the PI ones so that flipping the
#: switch swaps the contents of two sub-cards rather than rebuilding the panel:
#: the converters do not change, only the law driving them.
#:
#: The hints change, though, and they say the real difference. There is no
#: cascade here -- the surface is built from the measurements and the external
#: references directly and goes straight to a duty cycle -- so the arrow points
#: at d_1 and d_2 instead of at an inner loop's reference. It says "s" and not
#: a particular surface because which one it is depends on the first switch in
#: the card.
_STC_GROUPS = (
    ("Converter 1 · Supercapacitor", "s → d_1", (
        ("check_cross_sc", ControlFlag.CROSS_SURFACE_SC,
         "Cross-coupled surface", "XS-1",
         "Open: s = i_sc − i_sc_ref, the plain current surface this converter "
         "is brought up on.\nClosed: s = (v_bus − v_bus_ref) + k₂(i_sc − "
         "i_sc_ref), the published surface that regulates the bus."),
        ("check_adaptive_sc", ControlFlag.ADAPTIVE_SC,
         "Adaptive gain law", "ASTW-1",
         "Closed: λ and α follow the adaptation law, rising while |s| is "
         "outside the detector tube and falling inside it.\nOpen: the gains "
         "hold the fixed values the controller was tuned with."),
    ), None),
    ("Converter 2 · Battery", "s → d_2", (
        ("check_cross_bat", ControlFlag.CROSS_SURFACE_BAT,
         "Cross-coupled surface", "XS-2",
         "Open: s = i_bat − i_bat_ref, the plain current surface this "
         "converter is brought up on.\nClosed: s = (i_bat − i_bat_ref) + "
         "k₁(v_sc − v_sc_ref), the published surface that also corrects the "
         "supercapacitor voltage."),
        ("check_adaptive_bat", ControlFlag.ADAPTIVE_BAT,
         "Adaptive gain law", "ASTW-2",
         "Closed: λ and α follow the adaptation law, rising while |s| is "
         "outside the detector tube and falling inside it.\nOpen: the gains "
         "hold the fixed values the controller was tuned with."),
    ), None),
    # A third sub-card the PI page has no counterpart for. The decoupling acts
    # on both converters at once -- it inverts one 2x2 input matrix -- so it
    # cannot sit in either converter's card, and the gains are gathered beside
    # it because which set is right depends on it.
    ("Both converters", "w → u", (
        ("check_decoupling", ControlFlag.DECOUPLING,
         "Diffeomorphic decoupling", "DEC",
         "Closed: the controller output is read as the published work's "
         "control action and turned into a duty cycle by inverting the "
         "plant's input matrix, so the loop gain stops depending on the "
         "operating point.\nOpen: the output is the duty cycle directly.\n\n"
         "Needs both cross-coupled surfaces: the inverse it applies belongs to "
         "those surfaces, and is the wrong one for the plain current ones."),
    ), "gains"),
)

#: Bits that survive the architecture switch, in a sub-card of their own below
#: it. Feedforward is summed into the duty cycle *after* the PI/STC mux
#: (duty_cycle_calculator), so it belongs to neither law and would be a lie on
#: either page. Keeping it out of the swap also keeps the card from reflowing
#: around the one control that did not change.
_SHARED_GROUPS = (
    ("Both converters", "", (
        ("check_feedforward", ControlFlag.FEEDFORWARD,
         "Feedforward", "FF",
         "Adds the feedforward term to both duty cycles. Applies to whichever "
         "architecture is selected: it is summed in after the controller."),
    ), None),
)

#: The architectures the switch chooses between, in track order: index 0 is the
#: left-hand label, index 1 the right-hand one. Each entry is
#: (label, flag contributed to the configuration word, groups, tooltip).
#:
#: Two, and the widget that selects them holds two. A third law is not another
#: position on that slider -- see interfaz.segmented_switch.
_ARCHITECTURES = (
    ("PI", ControlFlag(0), _PI_GROUPS,
     "Cascaded proportional-integral control: an outer voltage loop feeding "
     "an inner current loop on each converter."),
    ("STC", ControlFlag.CONTROLLER_STC, _STC_GROUPS,
     "Super-twisting sliding-mode control: a second-order sliding surface per "
     "converter, driving its duty cycle directly with no cascade."),
)


#: Configuration bits an operator must not change while a power stage is
#: switching, because the duty cycle steps when they do. See
#: :meth:`MainWindow._apply_capabilities`.
#:
#: The architecture selector belongs to the same set and is handled beside
#: these; it is not a checkbox, so it is not in the tuple.
#:
#: Deliberately short. Feedforward and the two cascade bits step the duty cycle
#: as well, and adding either here is one line -- but they have always been
#: changed live on this bench, and locking a control an operator relies on is
#: its own kind of hazard. These two are the ones the interlock was asked for.
_LIVE_LOCKED = (ControlFlag.CROSS_SURFACE_SC, ControlFlag.CROSS_SURFACE_BAT,
                ControlFlag.DECOUPLING)

#: The four gain registers, in the order RECOMMENDED_GAINS lists them, and the
#: attribute each spin box is reachable under.
_GAIN_FIELDS = (
    (Register.LAMBDA_SC, 'spin_lambda_sc'),
    (Register.ALPHA_SC, 'spin_alpha_sc'),
    (Register.LAMBDA_BAT, 'spin_lambda_bat'),
    (Register.ALPHA_BAT, 'spin_alpha_bat'),
)

#: Which adaptive-law bit owns each gain box, and where to read that box's
#: live value from while the law has it. Empty for a board with the law off:
#: then the setpoint is what is in effect and the two agree.
_GAIN_OWNER = {
    Register.LAMBDA_SC: (ControlFlag.ADAPTIVE_SC, Register.LAMBDA_SC_LIVE),
    Register.ALPHA_SC: (ControlFlag.ADAPTIVE_SC, Register.ALPHA_SC_LIVE),
    Register.LAMBDA_BAT: (ControlFlag.ADAPTIVE_BAT, Register.LAMBDA_BAT_LIVE),
    Register.ALPHA_BAT: (ControlFlag.ADAPTIVE_BAT, Register.ALPHA_BAT_LIVE),
}

#: What a gain box will accept. The lower bound is zero because the board
#: refuses negatives; the upper one is a long way above anything sensible and
#: exists only so the box cannot be made to overflow the register. A gain far
#: too large saturates the duty cycle, which is visible in a second and breaks
#: nothing, so there is no case for a tighter limit invented here.
_GAIN_MAX = 9999.0

#: How often to ask the board for its switch positions, in milliseconds.
#:
#: The thing being watched is a finger on a toggle, so twice a second is
#: already far faster than the event. The cost is nine bytes out and twelve
#: back, which next to a telemetry stream running at 50 packets a second is
#: nothing.
STATUS_POLL_MS = 500

#: The interval after the board has stopped answering.
#:
#: HessSerialPort.transact blocks its caller until the reply arrives or the
#: timeout expires, and this one is called from the GUI thread. A board that
#: went quiet would otherwise have the interface spending a fixed slice of
#: every tick waiting for a reply that is not coming, which reads as the window
#: going sluggish for no visible reason. Backing off costs nothing: there is
#: nothing to learn from a board that is not talking.
STATUS_POLL_QUIET_MS = 1000

#: How long to wait for the status reply, in seconds.
#:
#: The reply itself is 21 bytes, about 230 us on the wire. What sets this is
#: not the wire: the USB serial adapter holds each transaction between 1 and 16
#: ms (see BYTE_TIMEOUT in uart_rx_decoder.v), so a round trip can legitimately
#: take some 32 ms with nothing wrong. 50 ms looked generous against the wire
#: time and was in fact under two adapter buffers of margin -- three slow round
#: trips in a row would have locked the panel against a board that was
#: answering perfectly.
#:
#: Still much shorter than the default transact timeout, because this runs on
#: the GUI thread and every millisecond of it is one the window is not
#: repainting.
STATUS_POLL_TIMEOUT = 0.15

#: Consecutive failed polls before the switch positions are called unknown --
#: which locks the controls again, the same as a board that never answered.
#:
#: Not one: a single dropped reply is a dropped reply, and greying half the
#: panel every time one goes missing would teach an operator to ignore the
#: interlock. Two and a half seconds of silence is a link that is gone.
STATUS_POLL_FAILURES = 3


def _flags_of(groups) -> tuple:
    """Every configuration bit a set of groups owns, flattened."""
    return tuple(row[1] for _caption, _path, rows, _extras in groups
                 for row in rows)


def _architecture_tooltip() -> str:
    """One tooltip naming both architectures, for the switch and its chip.

    Both halves rather than only the selected one: the question a tooltip on a
    two-position switch answers is what the other position would do.
    """
    return "Control architecture.\n\n" + "\n\n".join(
        f"{name} — {tip}" for name, _flag, _groups, tip in _ARCHITECTURES)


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
        # Needs the stylesheet: both of these are measurements, and the padding
        # they measure comes from the QSS.
        self._pin_control_panel_geometry()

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
        # The tooltip each box was built with, kept so that a control greyed
        # out for a missing capability can explain itself and then get its own
        # description back when a board that has it connects.
        self._control_tooltips = {}
        self._control_captions = []

        # The architecture selector, centred under the title. It sits above the
        # sub-cards rather than among them because it decides what they are:
        # everything below it changes meaning when the knob moves, and a
        # control that reframes a panel cannot be one more row inside it.
        #
        # The palette is a placeholder: ThemeManager does not exist yet this
        # early in __init__, and its apply() reaches the switch through
        # _on_theme_changed before the window is ever shown.
        left, right = (name for name, _f, _g, _t in _ARCHITECTURES)
        self.arch_switch = SegmentedSwitch(left, right, DARK, card)
        self.arch_switch.setAccessibleName("Control architecture")
        self.arch_switch.setToolTip(_architecture_tooltip())
        self.arch_switch.setEnabled(False)
        switch_row = QHBoxLayout()
        switch_row.setContentsMargins(0, 0, 0, 2)
        switch_row.addStretch(1)
        switch_row.addWidget(self.arch_switch)
        switch_row.addStretch(1)
        card_layout.addLayout(switch_row)

        # One page per architecture, with the same captions on both so that
        # flipping the switch swaps the contents of two sub-cards instead of
        # rebuilding the panel. A stacked layout takes the height of its
        # tallest page, so the card does not resize as the knob slides -- the
        # PI page carries one row more than the STC page.
        self.arch_pages = QStackedWidget(card)
        self._arch_flags = []
        self._arch_groups = []
        for _name, flag, groups, _tip in _ARCHITECTURES:
            page = QWidget(self.arch_pages)
            page_layout = QVBoxLayout(page)
            page_layout.setContentsMargins(0, 0, 0, 0)
            page_layout.setSpacing(8)
            built = []
            for caption, path, rows, extras in groups:
                group = self._build_control_group(page, caption, path, rows,
                                                  extras)
                page_layout.addWidget(group)
                built.append(group)
            self._arch_groups.append(built)
            # Keeps the shorter page's sub-cards pinned to the top, so a group
            # does not drift down the card when the other page is the tall one.
            page_layout.addStretch(1)
            self.arch_pages.addWidget(page)
            self._arch_flags.append((flag, _flags_of(groups)))
        card_layout.addWidget(self.arch_pages)

        # Bits that outlive the choice, below the swapping region.
        for caption, path, rows, extras in _SHARED_GROUPS:
            card_layout.addWidget(self._build_control_group(card, caption,
                                                            path, rows,
                                                            extras))
        self._shared_flags = _flags_of(_SHARED_GROUPS)

        # Holds the per-sub-card height animations of one flip, so that a
        # second flip mid-slide replaces them instead of fighting them.
        self._group_anim = QParallelAnimationGroup(self)
        self.arch_switch.toggled.connect(self._on_architecture_changed)

        self.right_column_layout.addWidget(card)
        self.right_column_layout.addWidget(self.frame_7)
        self.right_column_layout.addStretch(1)

        # The board is only told what to do once the operator actually asks for
        # something. Pushing this panel's defaults the moment a second copy of
        # the interface connects would open both cascades on a board that is
        # already running.
        #
        # This used to be re-sent once a second, forever, to paper over the
        # fact that a board reset silently returned the configuration to zero
        # while the panel still showed whatever was last ticked. That was 3600
        # unchecked six-byte writes an hour down a link with no integrity
        # checking, and a single bit flip in the leading byte was enough to
        # stop the telemetry or drive a reference to zero. The configuration is
        # now read back instead, so the gap it covered is closed by knowing
        # rather than by repeating.
        self._board_config = None      # last word the board confirmed
        # PWM switch positions, or None while no board has ever answered. None
        # is not the same as zero: zero means both stages are open, None means
        # nobody knows, and the interlock treats those differently.
        self._board_status = None
        self._status_failures = 0      # consecutive polls with no reply
        # What the board confirmed each gain register holds, by register. Empty
        # until it answers, like _board_config.
        self._board_gains = {}
        # Which gain set the boxes are meant to be holding, tracked so that a
        # change of the decoupling switch can be told apart from any other
        # click in the panel. False is the board's power-up state.
        self._gains_follow_decoupling = False
        # What each gain box was last *shown*, after the box rounded it to the
        # decimals it displays. A register holds 1/4096 steps and the box shows
        # three decimals, so the two do not round-trip: 8100 counts displays as
        # 1.978, and reading 1.978 back gives 8102. Comparing against what was
        # displayed rather than against the register is what stops merely
        # tabbing through a box from walking the gain a couple of counts every
        # time.
        self._gain_shown = {}
        self._worker_error = None      # why the last capture stopped, if it failed

    def _pin_control_panel_geometry(self):
        """Stop the architecture switch from moving anything it does not change.

        Two measurements, both taken once the stylesheet is up because the
        padding they depend on comes from the QSS.

        The pages do not hold the same number of rows -- PI has one more than
        STC -- and a stacked layout is as tall as its tallest page, so that
        difference has to land somewhere. Left alone it pools at the bottom of
        the shorter page as a hole. Handing it all to one sub-card closes the
        hole but makes two groups that carry the same single row look unequal,
        which is worse: on the STC page the asymmetry says something about the
        converters that is not true.

        So every group on a page takes the same share of its page's slack. A
        page with nothing to make up (the tallest one) is left at its natural
        heights, and groups that started equal stay equal. Any remainder that
        does not divide goes to the trailing stretch, where at most a pixel of
        it is ever visible.
        """
        naturals = [[group.sizeHint().height() for group in groups]
                    for groups in self._arch_groups]
        spacing = [self.arch_pages.widget(page).layout().spacing()
                   for page in range(len(self._arch_groups))]
        totals = [sum(heights) + gap * (len(heights) - 1)
                  for heights, gap in zip(naturals, spacing)]
        tallest = max(totals)

        # Fixed rather than a minimum: a sub-card that may still grow leaves the
        # layout free to hand it a spare pixel on one page and the trailing
        # stretch on the other, which is enough to shift a boundary by one when
        # the knob moves.
        self._group_targets = []
        for groups, heights, total in zip(self._arch_groups, naturals, totals):
            share = (tallest - total) // len(groups)
            targets = [height + share for height in heights]
            for group, target in zip(groups, targets):
                group.setFixedHeight(target)
            self._group_targets.append(targets)

        # The architecture chip is sized for the longest name it can show, so
        # the pills beside it do not shuffle sideways on a flip.
        widest = 0
        for name, _flag, _groups, _tip in _ARCHITECTURES:
            self.chip_architecture.setText(name)
            widest = max(widest, self.chip_architecture.sizeHint().width())
        self.chip_architecture.setFixedWidth(widest)
        # Puts the chip back to the selected architecture after the loop above
        # left it showing the last one measured. Not connected is stated rather
        # than asked: the port is opened further down __init__.
        self._update_control_chips(False)

    def _build_control_group(self, parent, caption, path, rows,
                             extras=None) -> QFrame:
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

        # A group stretched to match a taller counterpart on another page
        # carries its rows in the middle of the room it was given rather than
        # pinned under the caption, so the extra height reads as a card with
        # space in it instead of a gap someone forgot to close. Both stretches
        # collapse to nothing on the page that set the height.
        group_layout.addStretch(1)
        for attr, flag, text, _chip, tip in rows:
            box = QCheckBox(text, group)
            box.setObjectName(attr)
            box.setToolTip(tip)
            box.setEnabled(False)
            group_layout.addWidget(box)
            setattr(self, attr, box)
            self._control_checks[flag] = box
            self._control_tooltips[flag] = tip
            box.toggled.connect(self._on_control_config_changed)

        if extras == 'gains':
            self._build_gain_controls(group, group_layout)

        group_layout.addStretch(1)

        return group

    def _build_gain_controls(self, parent, layout):
        """The four super-twisting gains, and the button that fills them in.

        They live beside the decoupling switch rather than in each converter's
        own card because which set of numbers is right is decided by that
        switch, and a tuning split across two cards would hide that.

        Written on editingFinished rather than behind a button of their own:
        four values would mean four buttons or one that writes all four, and
        the board echoes what it stored, so the box shows the truth either way.
        """
        grid = QGridLayout()
        grid.setContentsMargins(0, 4, 0, 0)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)

        for column, symbol in ((1, "\u03bb"), (2, "\u03b1")):
            head = QLabel(symbol, parent)
            head.setProperty("role", "captionHint")
            head.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._control_captions.append(head)
            grid.addWidget(head, 0, column)

        self._gain_boxes = {}
        for index, (register, attr) in enumerate(_GAIN_FIELDS):
            row = 1 + index // 2
            column = 1 + index % 2
            if column == 1:
                tag = QLabel("Conv. %d" % row, parent)
                tag.setProperty("role", "captionHint")
                self._control_captions.append(tag)
                grid.addWidget(tag, row, 0)

            box = QDoubleSpinBox(parent)
            box.setObjectName(attr)
            box.setDecimals(3)
            box.setRange(0.0, _GAIN_MAX)
            box.setSingleStep(0.1)
            box.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
            box.setToolTip(
                "Super-twisting gain, converter %d. Written when you finish "
                "editing; the box then shows what the board stored." % row)
            box.setEnabled(False)
            # Bound at construction so the slot knows which register it owns
            # without having to work it out from the sender.
            box.editingFinished.connect(
                lambda reg=register: self._send_gain(reg))
            grid.addWidget(box, row, column)
            setattr(self, attr, box)
            self._gain_boxes[register] = box

        layout.addLayout(grid)

        self.btn_gain_preset = QPushButton("Load recommended", parent)
        self.btn_gain_preset.setEnabled(False)
        # Through a lambda, not connected directly: clicked emits a bool,
        # and PyQt would feed it to the first optional parameter -- which
        # is `announce`, so the button would silently stop saying what it
        # had loaded.
        self.btn_gain_preset.clicked.connect(
            lambda: self._load_recommended_gains())
        layout.addWidget(self.btn_gain_preset)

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
        # Only as wide as the chips it holds. Left to take whatever width the
        # status bar offered, the strip hands the surplus to its labels, and a
        # pill's size then depends on how many other pills are on screen --
        # so FF grew every time the shorter STC set replaced the PI one.
        # The message label absorbs the difference instead; it is the one
        # widget here with an Ignored width policy.
        self.chip_strip.setSizePolicy(QSizePolicy.Policy.Maximum,
                                      QSizePolicy.Policy.Preferred)
        chip_layout = QHBoxLayout(self.chip_strip)
        chip_layout.setContentsMargins(0, 0, 0, 0)
        chip_layout.setSpacing(5)

        # The architecture leads the strip. With two laws on the board it is
        # the fact the rest of the chips have to be read against: "PI_V-1 off"
        # and "ASTW-1 off" are different sentences, and only this says which
        # one is being spoken.
        self.chip_architecture = QLabel(_ARCHITECTURES[0][0], self.chip_strip)
        self.chip_architecture.setProperty("role", "chip")
        self.chip_architecture.setProperty("state", "idle")
        self.chip_architecture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.chip_architecture.setToolTip(_architecture_tooltip())
        chip_layout.addWidget(self.chip_architecture)
        chip_layout.addWidget(self._status_separator(self.chip_strip))

        # Both architectures' chips are built up front and the inactive set is
        # hidden. Rebuilding the strip on every flip would mean laying the
        # status bar out again underneath a window that is otherwise still.
        self._control_chips = {}
        self._arch_chips = []
        for _name, _flag, groups, _tip in _ARCHITECTURES:
            self._arch_chips.append(
                [self._build_chip(chip_layout, caption, row)
                 for caption, _path, rows, _x in groups for row in rows])
        for caption, _path, rows, _extras in _SHARED_GROUPS:
            for row in rows:
                self._build_chip(chip_layout, caption, row)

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

        # The PWM switches are on the board and nothing announces them, so the
        # only way to keep the interlock honest is to keep asking. Started on
        # connect and stopped on disconnect rather than left running, so a
        # window with no port open puts nothing on any wire.
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(STATUS_POLL_MS)
        self._status_timer.timeout.connect(self._poll_board_status)
        # Explicitly not connected: the port is opened further down __init__,
        # so there is nothing yet for _connected() to look at.
        self._update_control_chips(False)

    def _build_chip(self, layout, caption, row) -> QLabel:
        """One status-bar chip for one configuration bit."""
        _attr, flag, text, chip_text, tip = row
        chip = QLabel(chip_text, self.chip_strip)
        chip.setProperty("role", "chip")
        chip.setProperty("state", "idle")
        # A pill is its label plus the QSS padding, never wider: a chip that
        # stretches puts its text off-centre inside its own background.
        chip.setAlignment(Qt.AlignmentFlag.AlignCenter)
        chip.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        # A chip stands alone down here, away from the sub-card that says which
        # converter it belongs to, and both cascades share a label -- so the
        # tooltip carries the converter itself.
        chip.setToolTip(f"{caption} — {text}\n{tip}")
        layout.addWidget(chip)
        self._control_chips[flag] = chip
        return chip

    def _status_separator(self, parent=None) -> QFrame:
        """A hairline between two zones of the status bar."""
        line = QFrame(parent or self.status_bar)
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
        """Show what the *board* reports, next to what the panel asked for.

        The checkboxes are the request; these chips are the confirmation. They
        used to read the checkboxes, which meant a chip was filled because
        somebody ticked a box, not because anything reached the board -- a
        write that was lost or refused left the strip confidently wrong.

        Four states, and each says something the others do not:

          idle      no board to ask
          pending   asked, never confirmed. Only appears when a transaction
                    fails, so it does not flicker on every click: a healthy
                    round trip is tens of milliseconds and resolves before
                    anything is repainted.
          on / off  the board says this bit is set, or clear
          mismatch  the board disagrees with the panel
        """
        if connected is None:
            connected = self._connected()

        index = self.arch_switch.current_index()
        name = _ARCHITECTURES[index][0]
        if self.chip_architecture.text() != name:
            self.chip_architecture.setText(name)
        for position, chips in enumerate(self._arch_chips):
            for chip in chips:
                chip.setVisible(position == index)

        board = self._board_config
        if not connected:
            architecture_state = "idle"
        elif board is None:
            architecture_state = "pending"
        else:
            wanted = bool(int(_ARCHITECTURES[index][1]) & int(ControlFlag.CONTROLLER_STC))
            actual = bool(board & int(ControlFlag.CONTROLLER_STC))
            architecture_state = "mismatch" if wanted != actual else "on"
        styles.set_state(self.chip_architecture, architecture_state)

        for flag, chip in self._control_chips.items():
            if not connected:
                state = "idle"
            elif board is None:
                state = "pending"
            else:
                actual = bool(board & int(flag))
                wanted = self._control_checks[flag].isChecked()
                state = "mismatch" if actual != wanted else ("on" if actual else "off")
            styles.set_state(chip, state)

    # ------------------------------------------------------------------
    # control configuration
    # ------------------------------------------------------------------
    def _on_architecture_changed(self, _checked):
        """Swap the panel to the selected architecture and tell the board.

        The selector is a bit of the same configuration word as everything else
        on the panel, so there is no separate message: rebuilding the word is
        what sends it.
        """
        previous = self.arch_pages.currentIndex()
        index = self.arch_switch.current_index()
        self.arch_pages.setCurrentIndex(index)
        self._animate_architecture_swap(previous, index)
        self._on_control_config_changed()

    def _animate_architecture_swap(self, previous, index):
        """Grow the incoming sub-cards out of the shape the outgoing ones held.

        A stacked widget swaps pages whole, so without this the new sub-cards
        appear already at their final size and the only thing that moved is the
        text inside them. Starting each one at its counterpart's current height
        and running it to its own turns the swap into the boxes reshaping,
        which is the same event the knob is describing -- so it runs for exactly
        as long as the knob takes to cross.

        Starting from whatever the outgoing card measures right now, rather than
        from a remembered value, is what makes a flip interrupted halfway pick
        up from where it was left instead of jumping.
        """
        self._group_anim.stop()
        self._group_anim.clear()
        if previous == index or previous < 0:
            return

        for group, other, target in zip(self._arch_groups[index],
                                        self._arch_groups[previous],
                                        self._group_targets[index]):
            start = other.height()
            if start == target:
                continue
            step = QVariantAnimation(self)
            step.setStartValue(start)
            step.setEndValue(target)
            step.setDuration(SLIDE_MS)
            step.setEasingCurve(QEasingCurve.Type.OutCubic)
            # setFixedHeight rather than a minimumHeight animation: a card
            # animating upward from below its own sizeHint would snap straight
            # to it, because a minimum under the hint does not bind.
            step.valueChanged.connect(
                lambda value, card=group: card.setFixedHeight(int(value)))
            self._group_anim.addAnimation(step)

        self._group_anim.start()

    def _control_flags(self) -> int:
        """The configuration word the panel currently describes.

        Only the selected architecture's bits are read. The other page keeps
        whatever was ticked on it -- switching back has to find the panel as it
        was left -- but a bit from a page that is not on screen has no business
        in the word, and under STC a cascade bit would name a mux that is not
        in the signal path at all.
        """
        architecture, active = self._arch_flags[self.arch_switch.current_index()]
        flags = int(architecture)
        for flag in active + self._shared_flags:
            if self._control_checks[flag].isChecked():
                flags |= int(flag)
        return flags

    def _register(self, op, address, value=0, timeout=None):
        """One register transaction, routed around whoever owns the port.

        While a capture runs, the acquisition thread is the only reader; this
        drains what that thread has already queued instead of reading in
        parallel. With nothing running it reads the port itself.

        ``timeout`` overrides the port's default. It exists for the status
        poll, which runs on the GUI thread on a timer rather than behind an
        operator's click, so how long it can block matters.
        """
        if not self._connected():
            return None
        extra = {} if timeout is None else {'timeout': timeout}
        try:
            return self.serial_object.transact(op, address, value,
                                               pump=not self._is_acquiring(),
                                               **extra)
        except Exception as e:
            styles.set_status_text(
                self.label_status, f"Serial error: {e}", "error")
            return None

    def _read_control_config(self) -> bool:
        """Ask the board for its configuration word. True if it answered."""
        response = self._register(Op.READ, Register.CONFIG)
        if response is None or not response.ok:
            self._board_config = None
            return False
        self._board_config = response.value & CONFIG_MASK
        return True

    def _send_control_config(self) -> bool:
        """Write the panel's word and report what the board says it applied."""
        wanted = self._control_flags()
        response = self._register(Op.WRITE, Register.CONFIG, int(wanted))

        if response is None:
            # No reply at all. A frame that fails its CRC gets none, because
            # the board has no reason to trust the address it would name, so
            # silence means the link rather than the board's opinion.
            self._board_config = None
            styles.set_status_text(
                self.label_status,
                "No reply from board: control configuration not confirmed",
                "error")
            return False

        self._board_config = response.value & CONFIG_MASK
        if not response.ok:
            styles.set_status_text(
                self.label_status,
                f"Board refused the control configuration: {response.describe()}",
                "error")
            return False
        if self._board_config != int(wanted):
            styles.set_status_text(
                self.label_status,
                f"Board applied {self._board_config:#06x}, not "
                f"{int(wanted):#06x}", "error")
            return False

        styles.set_status_text(
            self.label_status, "Control configuration applied", "success")
        return True

    def _on_control_config_changed(self):
        if not self._connected():
            self._update_control_chips()
            styles.set_status_text(self.label_status, "Serial not connected", "error")
            return
        dropped = self._enforce_decoupling_dependency()
        # The chips are painted from the reply, not from the click, so this
        # runs first and the strip only moves once the board has spoken.
        self._send_control_config()
        switched = self._sync_gains_to_mode()
        self._update_control_chips()
        self._apply_capabilities()
        self._apply_gain_ownership()
        if dropped:
            styles.set_status_text(
                self.label_status,
                "Switched off what no longer had what it needs: the "
                "decoupling needs both cross-coupled surfaces, and the "
                "adaptive law needs the decoupling", "error")
        elif switched:
            styles.set_status_text(
                self.label_status,
                "Decoupling {}: loaded the {} gains".format(
                    "on" if self._gains_follow_decoupling else "off",
                    "decoupled" if self._gains_follow_decoupling
                    else "undecoupled"), "success")

    def _sync_gains_to_mode(self) -> bool:
        """Load the gain set the decoupling switch calls for. True if it did.

        The two sets are not interchangeable and there is no single factor
        between them, so running one in the other's mode is not a slight
        mistuning -- it is the wrong controller. Leaving the operator to
        remember the button meant the most likely mistake was a badly tuned
        loop that looked correctly configured, because the switch said what
        they intended and only the numbers said otherwise.

        So the gains follow the switch, in both directions. It overwrites
        whatever was there, hand-tuned or not; that is deliberate, and it is
        why the recommended values are also still on a button -- reloading
        after a tuning session is one click either way.

        Only on an actual change of the switch, not on every click in the
        panel: otherwise ticking feedforward would quietly undo a tuning.
        """
        decoupled = self._control_checks[ControlFlag.DECOUPLING].isChecked()
        if decoupled == self._gains_follow_decoupling:
            return False
        self._gains_follow_decoupling = decoupled
        self._load_recommended_gains(announce=False)
        return True

    def _adaptive_allowed(self) -> bool:
        """Whether the adaptive law can be selected at all right now.

        It needs the decoupling, and not for tidiness. Its constants are the
        published work's, sized for the decoupled plant: undecoupled, lambda
        would start about eight thousand times above anything this loop can
        take and saturate the duty cycle on the first tick.

        Which means it also needs both cross surfaces, transitively -- the
        decoupling does.
        """
        return self._control_checks[ControlFlag.DECOUPLING].isChecked()

    def _decoupling_allowed(self) -> bool:
        """Whether the decoupling can be selected at all right now.

        It inverts the input matrix belonging to the cross-coupled surfaces --
        its second channel divides by a term built from k2, which exists only
        in that surface. On the plain current surfaces the input gain is a
        different quantity, so the decoupling would be applying the wrong
        inverse rather than a slightly mistuned one.
        """
        return all(self._control_checks[flag].isChecked()
                   for flag in (ControlFlag.CROSS_SURFACE_SC,
                                ControlFlag.CROSS_SURFACE_BAT))

    def _enforce_decoupling_dependency(self) -> bool:
        """Clear the decoupling if its surfaces went away. True if it did.

        Greying the box is not enough on its own: a disabled box keeps its tick,
        and turning a cross surface off with the decoupling already on would
        otherwise send the board a combination that is simply wrong.

        Signals are blocked so this does not re-enter through the toggled
        handler; the caller is about to send the word anyway.
        """
        dropped = False
        # Order matters: the decoupling first, because the adaptive law hangs
        # off it. Dropping the decoupling has to take the law with it in the
        # same pass, or the word sent to the board would still carry a law
        # whose gains only make sense decoupled.
        box = self._control_checks[ControlFlag.DECOUPLING]
        if box.isChecked() and not self._decoupling_allowed():
            box.blockSignals(True)
            box.setChecked(False)
            box.blockSignals(False)
            dropped = True

        for flag in (ControlFlag.ADAPTIVE_SC, ControlFlag.ADAPTIVE_BAT):
            box = self._control_checks[flag]
            if box.isChecked() and not self._adaptive_allowed():
                box.blockSignals(True)
                box.setChecked(False)
                box.blockSignals(False)
                dropped = True

        return dropped

    def _set_control_config_enabled(self, enabled: bool):
        for box in self._control_checks.values():
            styles.set_checkable_style(box, enabled)
        for box in self._gain_boxes.values():
            styles.set_checkable_style(box, enabled)
        styles.set_button_style(self.btn_gain_preset, enabled)
        for label in self._control_captions:
            styles.set_label_style(label, enabled)
        styles.set_label_style(self.label_control, enabled, is_title=True)
        # The architecture switch is not enabled by connecting: it also needs
        # the board to report that it contains the other architecture at all.
        # _apply_capabilities has the last word.
        self.arch_switch.setEnabled(False)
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
        """React to a theme switch: recolor the toggles and every open plot."""
        self.theme_switch.apply_theme(palette)
        self.arch_switch.apply_theme(palette)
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
        self._status_timer.stop()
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

        # Establish that there is something on the other end that understands
        # these frames, before believing anything else it says. If it does not
        # answer this, nothing further will work and the failures downstream
        # would be harder to read than this one.
        if not self.sync_board_presence():
            self._status_timer.stop()
            self._set_control_config_enabled(False)
            self._update_control_chips()
            styles.set_button_style(self.btn_disconnect, True)
            styles.set_button_style(self.btn_connect, False)
            return

        # Make the board hand over what it is already holding, so neither the
        # value box nor the status chips ever show a number nobody confirmed.
        self.sync_board_references()
        self._read_control_config()
        if not self._read_board_gains():
            styles.set_status_text(
                self.label_status,
                "The board did not report its super-twisting gains", "error")
        # The status word was already read by sync_board_presence, which is
        # the same register: the greeting and the switch positions are one
        # transaction, not two.
        self._status_failures = 0
        self._status_timer.setInterval(STATUS_POLL_MS)
        self._status_timer.start()
        # Enabled, but nothing is written yet: the board keeps whatever it has
        # until the operator changes something here. The chips show what it
        # actually has in the meantime.
        self._set_control_config_enabled(True)
        self._apply_capabilities()
        self._update_control_chips()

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
        # Nothing is known about any board any more, which is a different thing
        # from knowing a bit is clear -- the chips have a state for each.
        self._board_config = None
        self._board_status = None
        self._board_gains = {}
        self._gains_follow_decoupling = False
        self._status_timer.stop()
        self._set_control_config_enabled(False)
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

        register = self._selected_reference_register()
        if register is None:
            styles.set_status_text(self.label_status, "Select reference channel", "error")
            return

        wanted = to_fixed(self.spinbox_ref_value.value())

        # Toda la trama sale en UNA escritura. Repartirla en transacciones USB
        # distintas mete la latencia del adaptador entre medio (1 a 16 ms) y el
        # decodificador de la placa abandona la trama a los 100 ms.
        response = self._register(Op.WRITE, register, wanted & 0xFFFFFFFF)

        if response is None:
            self._board_refs.pop(register, None)
            styles.set_status_text(
                self.label_status,
                "No reply from board: reference not confirmed", "error")
            return
        if not response.ok:
            styles.set_status_text(
                self.label_status,
                f"Board refused the reference: {response.describe()}", "error")
            return

        # What the board says it holds, which is not always what was asked --
        # and the difference is the whole reason for asking.
        self._board_refs[register] = response.as_float
        if response.value != (wanted & 0xFFFFFFFF):
            styles.set_status_text(
                self.label_status,
                f"Board applied {response.as_float:.3f}, not "
                f"{from_fixed(wanted & 0xFFFFFFFF):.3f}", "error")
        else:
            styles.set_status_text(
                self.label_status, "Reference applied", "success")
        self._show_board_reference()

    def _reference_keys(self):
        """Reference radio -> the register holding that channel's reference."""
        return {self.radio_ref_isc: Register.I_SC_REF,
                self.radio_ref_ibat: Register.I_BAT_REF,
                self.radio_ref_vbus: Register.V_BUS_REF,
                self.radio_ref_vsc: Register.V_SC_REF}

    def _selected_reference_register(self):
        """The register behind whichever reference radio is checked."""
        for radio, register in self._reference_keys().items():
            if radio.isChecked():
                return register
        return None

    def sync_board_references(self):
        """Read the four references the board is holding, right after connect.

        This used to be the REFRESH button: one channel at a time, whenever
        the operator remembered to press it, so the value box could sit on a
        number the board had never confirmed. Asking once at connect covers
        every channel before any of them can be shown.

        One transaction per register, each with its own deadline. They used to
        go out together and be collected under a single one, which was faster
        when nothing answered -- but a reply now carries the address it belongs
        to, so there is nothing to be gained by having several in flight and a
        good deal of ambiguity to be avoided.
        """
        self._board_refs.clear()
        if not self._connected():
            return

        missing = []
        for register in self._reference_keys().values():
            response = self._register(Op.READ, register)
            if response is None or not response.ok:
                missing.append(register)
                continue
            # Signed, via from_fixed: both current references are bipolar, and
            # reading one unsigned turns a small negative value into a number
            # in the thousands.
            self._board_refs[register] = response.as_float

        if missing:
            styles.set_status_text(
                self.label_status,
                "The board did not report its loaded reference", "error")
        self._show_board_reference()

    def sync_board_presence(self) -> bool:
        """Check something on the other end speaks this protocol, and read it.

        Without this the interface cannot tell a board running an old bitstream
        from one that understands these frames: both answer a write the same
        way, which is to say not at all. Failing here is worth stopping on,
        because every later transaction would fail in a less legible way.

        What matters is not the value but that a reply comes back OK: it means
        the board found the sync byte, checked the CRC and answered the address
        asked for, which no older bitstream does by accident. There used to be
        a dedicated identification register for this; it held a build number
        set by hand that nobody kept current, and a stale number misleads worse
        than a missing register informs.

        The status word does the job and is needed anyway, so the greeting and
        the first read of the switch positions are one transaction rather than
        two -- and the full timeout applies here, unlike the polling read.
        """
        self._board_status = None
        if not self._connected():
            return False

        response = self._register(Op.READ, Register.STATUS)
        if response is None or not response.ok:
            styles.set_status_text(
                self.label_status,
                "The board did not answer: it may be running an older "
                "bitstream, or nothing that speaks this protocol", "error")
            return False

        self._board_status = BoardStatus(response.value & STATUS_MASK)
        return True

    def _read_board_gains(self) -> bool:
        """Read all four gains and put them in the boxes. True if it answered.

        The board's values, not this window's: the gains outlive a session, so
        an interface that opened with its own defaults showing would be stating
        a tuning nobody chose.
        """
        self._board_gains = {}
        for register, _attr in _GAIN_FIELDS:
            response = self._register(Op.READ, register)
            if response is None or not response.ok:
                return False
            self._board_gains[register] = response.value
            self._show_gain(register)
        return True

    def _show_gain(self, register):
        """Put the board's word for one gain in its box, without writing back.

        Records what the box ended up showing, which is not what it was given:
        the box rounds to the decimals it displays. See ``_gain_shown``.
        """
        box = self._gain_boxes[register]
        box.blockSignals(True)
        box.setValue(from_gain(self._board_gains[register]))
        box.blockSignals(False)
        self._gain_shown[register] = box.value()

    def _send_gain(self, register, raw=None) -> bool:
        """Write one gain to its register and show what the board kept.

        ``raw`` writes an exact register word instead of whatever the box shows.
        The recommended sets are held as the firmware's own constants, and
        putting one through a three-decimal box on the way out would land a
        couple of counts off the value it is supposed to be.
        """
        if not self._connected():
            return False

        box = self._gain_boxes[register]
        if raw is None:
            if box.value() == self._gain_shown.get(register):
                # editingFinished also fires on focus loss, so most of these
                # are a box being left alone rather than a value being changed.
                # Compared against what was shown, not against the register:
                # the two do not round-trip.
                return True
            wanted = to_gain(box.value())
        else:
            wanted = raw

        response = self._register(Op.WRITE, register, wanted)
        if response is None:
            styles.set_status_text(
                self.label_status, "No reply from board: gain not applied",
                "error")
            return False

        self._board_gains[register] = response.value
        self._show_gain(register)
        if not response.ok:
            styles.set_status_text(
                self.label_status, f"Gain {response.describe()}", "error")
            return False
        styles.set_status_text(self.label_status, "Gain applied", "success")
        return True

    def _load_recommended_gains(self, announce=True):
        """Fill the four boxes with the set that suits the current mode.

        A button and not a side effect of the decoupling switch. The two sets
        are not interchangeable, so something has to offer them -- but doing it
        automatically would throw away a tuning every time somebody toggled the
        switch to compare, and the undecoupled numbers are a starting point
        from one operating point in simulation, not a result that has earned
        the right to overwrite anybody's work.
        """
        decoupled = self._control_checks[ControlFlag.DECOUPLING].isChecked()
        for (register, _attr), value in zip(_GAIN_FIELDS,
                                            RECOMMENDED_GAINS[decoupled]):
            # The word, not the box's reading of it. _send_gain then refreshes
            # the box from what the board echoed.
            self._send_gain(register, raw=value)

        if announce and self._connected():
            styles.set_status_text(
                self.label_status,
                "Loaded the {} gains".format(
                    "decoupled" if decoupled else "undecoupled"), "success")

    def _read_board_status(self) -> bool:
        """Ask the board which power stages are switching. True if it said.

        A failed read leaves the previous answer in place. The alternative --
        clearing it -- would make the interlock flap every time a reply was
        dropped, and a control that greys itself out at random is one an
        operator learns to work around.
        """
        response = self._register(Op.READ, Register.STATUS,
                                  timeout=STATUS_POLL_TIMEOUT)
        if response is None or not response.ok:
            return False
        self._board_status = BoardStatus(response.value & STATUS_MASK)
        return True

    def _poll_board_status(self):
        """Timer slot: refresh the switch positions and the controls they gate.

        Only repaints when the answer changed. The poll runs four times a
        second and the answer changes when somebody moves a switch, so almost
        every tick would otherwise restyle a panel that did not move.
        """
        if not self._connected():
            return
        before = self._board_status

        if self._read_board_status():
            self._status_failures = 0
            self._status_timer.setInterval(STATUS_POLL_MS)
        else:
            self._status_failures += 1
            # Back off on the first miss, not on the third. How long to wait
            # before calling the switches unknown and how often to keep asking
            # are separate questions: the first is about safety, the second is
            # about how much of the GUI thread a silent board gets to hold.
            self._status_timer.setInterval(STATUS_POLL_QUIET_MS)
            if self._status_failures >= STATUS_POLL_FAILURES:
                # The board has stopped answering, so nobody knows where its
                # switches are any more. Saying so locks the controls again,
                # which is the same answer a board that never spoke gets.
                self._board_status = None

        if self._board_status != before:
            self._apply_capabilities()

        self._refresh_live_gains()

    def _refresh_live_gains(self):
        """Update the boxes the adaptive law owns, from the board.

        Only those: a box the operator still owns must not have what they are
        typing overwritten underneath them.
        """
        for register, box in self._gain_boxes.items():
            flag, live_register = _GAIN_OWNER[register]
            if not self._control_checks[flag].isChecked():
                continue
            response = self._register(Op.READ, live_register,
                                      timeout=STATUS_POLL_TIMEOUT)
            if response is None or not response.ok:
                continue
            value = from_gain(response.value)
            if box.value() != value:
                box.blockSignals(True)
                box.setValue(value)
                box.blockSignals(False)
                self._gain_shown[register] = box.value()

    def _stages_live(self) -> bool:
        """Whether any converter is switching, erring towards yes.

        A board that has never answered counts as live. Unlocking the controls
        that step the duty cycle because a question went unanswered is the one
        failure this whole mechanism exists to prevent.
        """
        return self._board_status is None or bool(self._board_status)

    def _apply_capabilities(self):
        """Grey out what the firmware does not contain, and what is unsafe now.

        Two different reasons, both ending in a disabled control, so they share
        a method: what the bitstream lacks, and what must not change while the
        converters are switching.

        The first is a constant and not a question put to the board. An
        operator can tick a law that no instantiated module reads, and the
        board acknowledges the write exactly as if it had worked -- the bit
        reaches logic that was never elaborated. There is nothing to ask, so
        :data:`ADAPTIVE_LAW_BUILT` follows the firmware by hand, and the
        architecture selector is offered on the same assumption.

        The second is the interlock, and it is the opposite: the answer is only
        ever the board's. The PWM enables are physical switches, so :meth:`
        _poll_board_status` keeps asking, and the architecture selector and the
        surface bits in :data:`_LIVE_LOCKED` are dead whenever a stage is live.
        Those controls step the duty cycle when they change -- an integrator
        released from zero, a surface that jumps in value -- and doing that to
        an energised converter is how a bench gets damaged.

        Nothing on the board enforces this. That is deliberate: a board that
        refused writes according to its own switches would be one more way to
        strand hardware in a state it cannot be talked out of, and it has to
        stay operable from a plain terminal.

        Runs after :meth:`_set_control_config_enabled`, which enables the whole
        panel; this has the last word on the controls it owns.
        """
        connected = self._connected()
        live = self._stages_live()
        # Only meaningful while connected: disconnected, everything is off for
        # the simpler reason and the interlock has nothing to say.
        blocked = connected and live

        self.arch_switch.setEnabled(connected and not live)
        self.arch_switch.setToolTip(
            self._live_lock_tooltip() if blocked else _architecture_tooltip())

        for flag in _LIVE_LOCKED:
            box = self._control_checks[flag]
            # The decoupling has a second condition of its own, and it is the
            # one worth naming: an operator who has not selected the surfaces
            # yet is not waiting on a switch they need to open.
            needs_surfaces = (flag == ControlFlag.DECOUPLING
                              and not self._decoupling_allowed())
            styles.set_checkable_style(
                box, connected and not live and not needs_surfaces)
            if needs_surfaces and connected:
                box.setToolTip(
                    "Select the cross-coupled surface on both converters "
                    "first. The decoupling inverts the input matrix those "
                    "surfaces define; on the plain current surfaces it would "
                    "apply the wrong inverse.")
            else:
                box.setToolTip(self._live_lock_tooltip() if blocked
                               else self._control_tooltips[flag])

        needs_decoupling = not self._adaptive_allowed()
        for flag in (ControlFlag.ADAPTIVE_SC, ControlFlag.ADAPTIVE_BAT):
            box = self._control_checks[flag]
            styles.set_checkable_style(
                box, connected and ADAPTIVE_LAW_BUILT and not live
                and not needs_decoupling)
            if not ADAPTIVE_LAW_BUILT:
                box.setToolTip(
                    "This firmware does not instantiate adaptive_law: the "
                    "gains stay at the fixed values the controller was tuned "
                    "with.")
            elif needs_decoupling and connected:
                # Named before the interlock, because an operator who has not
                # selected the decoupling yet is not waiting on a switch.
                box.setToolTip(
                    "Select the diffeomorphic decoupling first. The "
                    "adaptation constants are the published work's, sized for "
                    "the decoupled plant: undecoupled, the gain would start "
                    "thousands of times too high.")
            elif blocked:
                box.setToolTip(self._live_lock_tooltip())
            else:
                box.setToolTip(self._control_tooltips[flag])

        self._apply_gain_ownership()

    def _apply_gain_ownership(self):
        """Hand each gain box to the adaptive law, or take it back.

        While the law owns a gain it writes it every loop tick, so the box
        cannot be an input any more. It stays a readout instead of going blank:
        watching lambda climb and settle is the one thing about the adaptation
        that is visible from outside, and it is the figure from the paper.
        """
        for register, box in self._gain_boxes.items():
            flag, _live = _GAIN_OWNER[register]
            adapting = (self._connected()
                        and self._control_checks[flag].isChecked())
            box.setReadOnly(adapting)
            styles.set_checkable_style(box, self._connected() and not adapting)
            if adapting:
                box.setToolTip(
                    "The adaptive law is driving this gain. The value is the "
                    "one the controller is using right now, refreshed from "
                    "the board.")
            else:
                box.setToolTip(
                    "Super-twisting gain. Written when you finish editing; "
                    "the box then shows what the board stored.")

    def _live_lock_tooltip(self) -> str:
        """Why a control is dead, naming the switch that has to be opened.

        Naming it matters. "Disabled while the converters are switching" leaves
        an operator hunting for something in this window to click, when what
        has to move is a toggle on the board.
        """
        if self._board_status is None:
            return ("The board has not reported its PWM switches, so this is "
                    "held closed. Anything that changes here steps the duty "
                    "cycle, and there is no way to tell whether a converter "
                    "is live.")
        names = []
        if self._board_status & BoardStatus.PWM_SC:
            names.append("converter 1 (supercapacitor)")
        if self._board_status & BoardStatus.PWM_BAT:
            names.append("converter 2 (battery)")
        return ("Changing this steps the duty cycle, and " + " and ".join(names)
                + (" is" if len(names) == 1 else " are") + " switching. Open "
                "the PWM enable on the board first.")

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
        self._worker_error = None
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
            self._finish_status("Export stopped")

    def start_streaming(self, fresh=True):
        """Stream every channel.

        Always ALL, never a narrower command. The link carries it comfortably,
        and it means the checkboxes only choose what to *plot* -- so any
        combination works, including the pairs the board has no command for
        (there is no "both currents", see serial_protocol/commands.py).
        """
        if not self._connected() or self._is_acquiring():
            return

        self._worker_error = None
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

        # Cleared here, on this thread, before the worker can run. See the
        # note in StreamingWorker.run.
        self.ctrl['break'] = False
        self.streaming_worker.start()
        self._update_transport()
        styles.set_status_text(self.label_status, "Streaming", "success")

    def streaming_finished(self):
        self.enable_lectura_signal.emit()
        self.stream_started = False
        self._update_transport()
        self._finish_status("Paused" if self._paused else "Streaming stopped")

    def handle_worker_status(self, msg, msg_type):
        # An error is remembered as well as shown. A worker that fails emits
        # its reason and then finishes, and the finish handler used to write
        # "Streaming stopped" straight over it -- which is the one case where
        # the message was the only way to learn the board had refused.
        if msg_type == "error":
            self._worker_error = msg
        styles.set_status_text(self.label_status, msg, msg_type)

    def _finish_status(self, text, level="info"):
        """Say how a capture ended, unless its worker already said why."""
        if self._worker_error:
            styles.set_status_text(self.label_status, self._worker_error, "error")
        else:
            styles.set_status_text(self.label_status, text, level)

    def stop_acquisition(self):
        if self.serial_object is not None and self.serial_object.is_open:
            # Sent, not confirmed. The worker sends its own stop and waits for
            # nothing either: this runs while a thread still owns the port, and
            # on the way out of a window that is closing.
            try:
                self.serial_object.send_frame(Op.WRITE, Register.STREAM,
                                              Command.STOP)
            except Exception:
                pass

        self.ctrl['break'] = True

        # Stop background worker threads
        if hasattr(self, 'csv_worker') and self.csv_worker.isRunning():
            self.csv_worker.stop()
            self.csv_worker.wait()

        if hasattr(self, 'streaming_worker') and self.streaming_worker.isRunning():
            # Bounded. An unbounded wait on the GUI thread turns any worker
            # that fails to notice the flag into a frozen window with no way
            # out; five seconds is many times the worst case, which is one
            # read timeout plus the stop frame.
            if not self.streaming_worker.wait(5000):
                styles.set_status_text(
                    self.label_status,
                    "The acquisition thread did not stop", "error")

        self.stream_started = False
        self._active_signals = []

        # The checkboxes are deliberately left as they are. They choose what to
        # plot, not what to acquire, so a pause must not wipe the selection.
        self.enable_lectura_signal.emit()
        self._update_transport()
