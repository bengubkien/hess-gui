import os
import platform

from PyQt6 import uic
from PyQt6.QtCore import (QEasingCurve, QEvent, QParallelAnimationGroup, QSize,
                          Qt, QVariantAnimation)
from PyQt6.QtWidgets import (QAbstractSpinBox, QApplication, QCheckBox,
                             QDoubleSpinBox, QFrame, QGridLayout, QHBoxLayout,
                             QLabel, QMainWindow, QPushButton, QScrollArea,
                             QSizePolicy, QStackedWidget, QVBoxLayout, QWidget)
from PyQt6.QtCore import pyqtSignal, QTimer

from gui.serial_protocol.protocol import HessSerialPort
from gui.serial_protocol.ports import available_ports
from gui.serial_protocol.virtual_port import (VirtualHessPort, VIRTUAL_PORT_ID,
                                              VIRTUAL_PORT_LABEL)
from gui.serial_protocol.commands import (STATUS_MASK,
                                          BoardStatus, ControlFlag)
from gui.serial_protocol import telemetry
from gui.serial_protocol.framing import (ADAPTIVE_LAW_BUILT, CONFIG_MASK,
                                         Op, Register, from_fixed,
                                         from_gain, to_fixed, to_gain)
from gui.eload.controller import LoadController
from gui.eload.panel import LoadLinkPanel, LoadPanel
from gui.acquisition.csv_worker import CsvAcquisitionWorker
from gui.acquisition.streaming_worker import StreamingWorker
from gui.plotting.plot_manager import PlotManager
from gui import styles
from gui.icons import transport_icon, ICON_PX
from gui.pill_selector import PillSelector
from gui.segmented_switch import SegmentedSwitch, SLIDE_MS
from gui.theme import DARK, ThemeManager
from gui.theme_switch import ThemeSwitch


#: Short label for each signal, used wherever the full name does not fit: the
#: trigger channel combo and the live readouts in the status bar.
#:
#: The canonical name *is* the short label now: the signal table already spells
#: every signal the way the control panel and the firmware do (`v_bus`, `s_1`),
#: so there is one spelling across the whole window and no second table to keep
#: in step.
_SIGNAL_LABELS = {s.name: s.name for s in telemetry.CANONICAL}

#: Which signals a readout strip shows. The five physical measurements only:
#: the strip is a glance at the converter, and it has room for five.
_READOUT_SIGNALS = telemetry.DISPLAY_ORDER[telemetry.HESS]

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
#: that are not checkboxes, and is None for every group but the shared one;
#: see :meth:`MainWindow._build_control_group`.
#:
#: Both cascade bits carry the same label: inside a sub-card that already names
#: its converter, "Outer voltage loop" says everything the longer name did. The
#: chips have to stand alone in the status bar, so those keep the number.
_PI_GROUPS = (
    ("Converter 1 · Supercapacitor", "v_bus → i_sc", (
        ("check_cascade_vbus", ControlFlag.CASCADE_VBUS,
         "Outer voltage loop", "PI_V-1",
         "On: the bus voltage PI sets i_sc_ref.\n"
         "Off: i_sc_ref comes from the Reference card."),
        ("check_gain_scheduling", ControlFlag.GAIN_SCHEDULING,
         "Voltage gain scheduling", "GS-1",
         "Bus voltage PI only: Kp and Ki follow the inductor current instead "
         "of staying fixed."),
    ), None),
    ("Converter 2 · Battery", "v_sc → i_bat", (
        ("check_cascade_vsc", ControlFlag.CASCADE_VSC,
         "Outer voltage loop", "PI_V-2",
         "On: the supercapacitor voltage PI sets i_bat_ref.\n"
         "Off: i_bat_ref comes from the Reference card."),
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
         "On: s = (v_bus − v_bus_ref) + k_2·(i_sc − i_sc_ref). Regulates the "
         "bus.\nOff: s = i_sc − i_sc_ref. Plain current."),
        ("check_adaptive_sc", ControlFlag.ADAPTIVE_SC,
         "Adaptive gain law", "ASTW-1",
         "On: λ climbs while |s| is outside the detector tube and falls "
         "inside it; α = ζ·λ.\nOff: both hold the values in the boxes below."),
    ), None),
    ("Converter 2 · Battery", "s → d_2", (
        ("check_cross_bat", ControlFlag.CROSS_SURFACE_BAT,
         "Cross-coupled surface", "XS-2",
         "On: s = (i_bat − i_bat_ref) + k_1·(v_sc − v_sc_ref). Also corrects "
         "v_sc.\nOff: s = i_bat − i_bat_ref. Plain current."),
        ("check_adaptive_bat", ControlFlag.ADAPTIVE_BAT,
         "Adaptive gain law", "ASTW-2",
         "On: λ climbs while |s| is outside the detector tube and falls "
         "inside it; α = ζ·λ.\nOff: both hold the values in the boxes below."),
    ), None),
)

#: The super-twisting bits that act on both converters at once rather than on
#: one of them.
#:
#: The decoupling inverts a single 2x2 input matrix, so it belongs to neither
#: converter's card, and the gains are gathered beside it because which set is
#: right depends on it. That used to buy it a third sub-card headed "Both
#: converters" -- directly above the shared sub-card of the same name, which
#: said the two were different things when they are not. So these rows go
#: *into* that shared card instead, joining the column of checkboxes it already
#: had, and are revealed and folded away with the architecture. The gains they
#: decide the values of go in a box of their own at the foot of the same card;
#: see :meth:`MainWindow._build_stc_switches` and
#: :meth:`MainWindow._build_stc_gains`.
#:
#: Same row shape as a group's rows, so the chips and the flag bookkeeping read
#: them exactly as they read any other row.
_STC_SHARED_ROWS = (
    ("check_decoupling", ControlFlag.DECOUPLING,
     "Diffeomorphic decoupling", "DEC",
     "On: w → duty cycle through the inverse of the plant's input matrix, so "
     "loop gain stops following v_bus and the currents.\n"
     "Off: w is the duty cycle directly.\n"
     "Needs both cross-coupled surfaces."),
)

#: Bits that survive the architecture switch, in a sub-card of their own below
#: it. Feedforward is summed into the duty cycle *after* the PI/STC mux
#: (duty_cycle_calculator), so it belongs to neither law and would be a lie on
#: either page.
#:
#: ``extras`` marks this as the card the super-twisting pieces fold out of, so
#: everything that acts on both converters is in one place under one heading:
#: the checkboxes above this row, the boxed gains below it.
_SHARED_GROUPS = (
    ("Both converters", "w → u", (
        ("check_feedforward", ControlFlag.FEEDFORWARD,
         "Feedforward", "FF",
         "Adds d_ff = 1 − v_sc / v_bus_ref to both duty cycles.\nSummed after "
         "the controller, so it applies under PI and STC alike."),
    ), "stc"),
)

#: The architectures the switch chooses between, in track order: index 0 is the
#: left-hand label, index 1 the right-hand one. Each entry is
#: (label, flag contributed to the configuration word, groups, tooltip, rows
#: contributed to the shared sub-card).
#:
#: Two, and the widget that selects them holds two. A third law is not another
#: position on that slider -- see gui.segmented_switch.
_ARCHITECTURES = (
    ("PI", ControlFlag(0), _PI_GROUPS,
     "an outer voltage loop sets each inner current loop's reference.",
     ()),
    ("STC", ControlFlag.CONTROLLER_STC, _STC_GROUPS,
     "one sliding surface per converter, straight to a duty cycle. No "
     "cascade.",
     _STC_SHARED_ROWS),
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
#: its own kind of hazard.
#:
#: The two cross-coupled surfaces used to be here too and are not any more.
#: Bringing the pair up is a staged job -- close the bus loop on converter 1,
#: see it hold, then hand converter 2 its own surface -- and requiring both
#: power stages to be open for it meant the staging could not be done at all.
#: What replaces the lock is :data:`_LIVE_ONE_WAY`: they can be switched on
#: with the stage running, and not off. See :meth:`MainWindow._cross_enabled`.
_LIVE_LOCKED = (ControlFlag.DECOUPLING,)

#: Switched on while a converter is switching, but not off again.
#:
#: Turning one of these on steps the duty cycle by 4094 * lambda * sqrt(|s|),
#: and s is the bus error the instant it is ticked -- a couple of hundred
#: counts if the bus is near its reference, over a thousand if it is volts
#: away. The integrator is not touched, so there is no wind-up to unload and
#: the loop re-converges; the step is the whole cost.
#:
#: Off is the direction that is refused. Dropping converter 1's surface takes
#: converter 2 and the decoupling with it, so one click would step both duty
#: cycles at once, and the surface it falls back to is the one whose integrator
#: state is now meaningless. There is no bench procedure that needs it: an
#: operator backing out of a cross-coupled run opens a switch first.
_LIVE_ONE_WAY = (ControlFlag.CROSS_SURFACE_SC, ControlFlag.CROSS_SURFACE_BAT)

#: The four gain registers, converter 1 then converter 2: the
#: attribute each spin box is reachable under, and the label beside it.
#:
#: The label names the gain the way the register does and the way the rest of
#: this window names a signal -- symbol, then which converter it belongs to.
#: The boxes used to be a matrix with the symbols along the top and the
#: converters down the side, which meant a card headed "both converters"
#: carried a third spelling of a split its two neighbours already state in
#: full. A label against its own box says the same thing once.
_GAIN_FIELDS = (
    (Register.LAMBDA_SC, 'spin_lambda_sc', "λ_sc"),
    (Register.ALPHA_SC, 'spin_alpha_sc', "α_sc"),
    (Register.LAMBDA_BAT, 'spin_lambda_bat', "λ_bat"),
    (Register.ALPHA_BAT, 'spin_alpha_bat', "α_bat"),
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

#: The smallest the window may be dragged. Below this the status bar starts
#: dropping its readings (see _update_status_density) and the scroll area is
#: carrying almost the whole layout, which is usable but not pleasant. Chosen
#: to sit under a 1366 x 768 panel's usable height with room to spare.
_MIN_WINDOW = (900, 520)

#: Qt's own "no maximum", spelled out. Handing setMaximumHeight this is how a
#: cap put on for an animation is taken off again.
_UNBOUNDED = 16777215

#: Lo que dice una caja de ganancia cuando el operador la maneja. Vive
#: aca porque _apply_gain_ownership lo vuelve a poner cuando la ley
#: adaptiva suelta la caja, y dos copias del mismo texto se separan.
_GAIN_TOOLTIP = ("%s \u2014 converter %d super-twisting gain.\nType it here, "
                 "then press LOAD to write all four to the board.")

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

#: The interval while a live stream is running.
#:
#: A poll costs a telemetry row: a reply outranks telemetry in the packer, and
#: twelve bytes is about 130 us against a sampling period as short as 80 us.
#: An export cannot afford that -- every row it drops is a hole in a CSV -- so
#: there the poll comes off the wire altogether. Streaming writes nothing, so
#: the same row is a pixel nobody misses, and paying it is what buys an
#: interlock that reports the board instead of one that holds the control
#: panel closed for as long as the plots are running.
#:
#: Slower than the idle rate all the same: half the ticks for half the rows,
#: and a finger on a toggle is still far slower than one second.
STATUS_POLL_STREAM_MS = 1000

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

#: How wide the tooltip panel is allowed to be, in pixels.
#:
#: It takes a third of the window between these two. The lower bound is a
#: readable measure for the two-paragraph tooltips this panel exists for; the
#: upper one keeps a line short enough that the eye finds the next one, which
#: is the whole reason a column of text is not simply as wide as it can be.
HINT_MIN_WIDTH = 300
HINT_MAX_WIDTH = 460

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
    return "Control architecture.\n" + "\n".join(
        f"{name}: {tip}" for name, _flag, _groups, tip, _x in _ARCHITECTURES)


def _unit_of(signal_name: str) -> str:
    """Engineering unit of a signal, or "" for a dimensionless one.

    Straight out of the signal table. It used to be guessed from the display
    name -- anything with "current" in it was amps -- which worked while every
    signal was a voltage or a current and stopped working the moment sliding
    surfaces, gains and duty cycles arrived.
    """
    signal = telemetry.BY_NAME.get(signal_name)
    return signal.unit if signal else ""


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
        # Built before the columns, because the columns are where its two cards
        # go. The controller is the only thing that holds the link; both cards
        # watch it, and neither knows the other exists.
        self.load_controller = LoadController(self)
        self.load_link = LoadLinkPanel(self.load_controller, self.centralwidget)
        self.load_panel = LoadPanel(self.load_controller, self.centralwidget)
        self.load_controller.status.connect(self._on_load_status)
        self._compose_settings_columns()
        self._compose_control_column()
        self._compose_status_bar()
        self._compose_hint_panel()
        self._assemble_columns()
        self._shown_once = False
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
        self._reserve_control_growth()
        self._measure_signal_panels()
        self._pin_load_panel_geometry()
        # Also a measurement, and it has to come after the two above: the size
        # the window opens at is the size the panel it holds turned out to be,
        # in the taller of the two architectures.
        self._size_to_content()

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

        self.combo_trigger_edge.addItem("Skip", None)
        self.combo_trigger_edge.addItem("Rising", "rising")
        self.combo_trigger_edge.addItem("Falling", "falling")
        # The channel list follows the ticked HESS boxes; see
        # _refresh_trigger_channels.
        self._refresh_trigger_channels()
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

        # Two independent selections now: what to plot live, and what to
        # record. They used to be one list, which meant you could not watch the
        # bus while recording a surface.
        for box in self.stream_checks.values():
            box.stateChanged.connect(self._on_stream_selection_changed)
        for box in self.export_checks.values():
            box.stateChanged.connect(self._on_export_selection_changed)
        self._update_export_rate()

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
        # The panel is placed by hand, so a window that changed shape under it
        # has to be told to place it again.
        if getattr(self, "hint_panel", None) is not None \
                and self.hint_panel.isVisible():
            self._place_hint_panel()

    def _size_to_content(self):
        """Open at a size that shows the whole window, and no larger.

        Four columns of cards have one honest width -- the width they need --
        and a number typed into Designer stops being that the first time a
        label changes. So the size is asked for rather than remembered: the
        layout's own hint, plus a little room so nothing sits against the
        frame, clamped to what the screen actually offers.

        The clamp is not a formality. Four columns want some 1200 px between
        them, which is most of a 1366-wide laptop panel and all of a smaller
        one; unclamped, this would open a window whose right-hand column is off
        the edge of the screen.
        """
        # Small enough for any laptop panel, large enough that the status
        # bar still has room for a message beside the readings.
        self.setMinimumSize(*_MIN_WINDOW)

        # The window's own hint no longer includes the cards: a scroll area
        # reports what its viewport needs, not what is inside it, so asking the
        # window would open it at the size of an empty frame.
        #
        # So what the cards want is asked of the holder directly, and what the
        # scroll area would have contributed on its own is taken back out. The
        # rest of the window -- header, status bar, spacings, margins -- still
        # comes from Qt, so nothing here has to be kept in step by hand.
        hint = self.sizeHint()
        holder = self.body_scroll.widget().sizeHint()
        spare = self.body_scroll.sizeHint()
        grow_w = max(0, holder.width() - spare.width())
        grow_h = max(0, holder.height() - spare.height())

        screen = self.screen()
        room = screen.availableGeometry() if screen is not None else None

        width = hint.width() + grow_w + 24
        height = hint.height() + grow_h + 24
        if room is not None:
            width = min(width, room.width() - 40)
            height = min(height, room.height() - 60)
        # No `max(..., minimumHeight())` here any more. That is what used to
        # undo the clamp two lines above: the window inherited the content's
        # minimum, which is larger than a laptop panel, so the clamp computed
        # the right number and then handed back the wrong one. With the columns
        # in a scroll area the window has no such floor and the clamp stands.
        self.resize(width, height)

        # Centred on the screen it will open on, so a window sized to its
        # content does not also open half off the side of a small display.
        if room is not None:
            self.move(room.center().x() - self.width() // 2,
                      max(room.top(),
                          room.center().y() - self.height() // 2))

    def _compose_settings_columns(self):
        """Wrap the connection card, and the Reference card, in columns.

        The .ui file declares the cards and this decides which column each ends
        up in. Keeping that split means a card can be moved between columns
        without reopening Designer, which is how the Reference card came to sit
        in a column of its own beside Control.
        """
        self.left_column = QWidget(self.centralwidget)
        self.left_column.setObjectName("left_column")
        self.left_column_layout = QVBoxLayout(self.left_column)
        self.left_column_layout.setContentsMargins(0, 0, 0, 0)
        self.left_column_layout.setSpacing(10)

        self.left_column_layout.addWidget(self.frame_2)
        # The second instrument under the first, in the column that is already
        # about what is plugged in. Both arrive over USB-over-IP and both are
        # connected to the same way, so they read as one question asked twice.
        self.left_column_layout.addWidget(self.load_link)
        self.left_column_layout.addStretch(1)

        # The two signal pickers. Both cards get the same control -- a pill
        # over a column of checkboxes -- because they answer the same question
        # about different things: which signals do I want here.
        self.stream_pill, self.stream_checks = self._build_signal_panel(
            self.frame_4, self.verticalLayout_4, "stream",
            insert_at=self.verticalLayout_4.indexOf(self.label_signals_caption) + 1)
        self.export_pill, self.export_checks = self._build_signal_panel(
            self.frame_5, self.verticalLayout_5, "export")
        # The Streaming card opens on the five physical measurements, which is
        # what the board used to send unconditionally. Pressing Play without
        # touching anything still shows the converter.
        #
        # Export opens empty on purpose: it writes a file, and which columns go
        # in it is a decision, not a default.
        for name in telemetry.DISPLAY_ORDER[telemetry.HESS]:
            self.stream_checks[name].setChecked(True)

        self.verticalLayout_2.addStretch(1)

        # The references the open loops follow, beside the switches that decide
        # whether a loop reads them at all. Stacked under Control it was pushed
        # off the bottom of the window every time the super-twisting block
        # unfolded; side by side, neither card can move the other.
        self.reference_column = QWidget(self.centralwidget)
        self.reference_column.setObjectName("reference_column")
        self.reference_column_layout = QVBoxLayout(self.reference_column)
        self.reference_column_layout.setContentsMargins(0, 0, 0, 0)
        self.reference_column_layout.setSpacing(10)

        self.reference_column_layout.addWidget(self.frame_7)
        # Under the references, at the far right. What the converter is told to
        # hold, and then what it is being asked to hold it against: the load is
        # the other half of that sentence and belongs beside it.
        self.reference_column_layout.addWidget(self.load_panel)
        self.reference_column_layout.addStretch(1)

    def _build_signal_panel(self, card, layout, kind, insert_at=None):
        """A pill over one checkbox per signal, only one group visible at a time.

        Laid out as a sub-card, the same shape the Control panel uses for a
        converter: a slightly lighter panel with its own border, the selector
        centred at the top of it, the rows underneath. Both cards then read as
        the same kind of object -- a thing you configure -- instead of one
        being a bare list of checkboxes.

        Every checkbox is built once and kept for the life of the window. The
        pill only sets ``setVisible``, so switching groups cannot lose a tick --
        which matters because an export selection is routinely assembled across
        all three groups: the bus voltage under HESS, a surface under STC, a
        duty cycle under DC-DC.

        The boxes for every group live in one column with all but the current
        group hidden, rather than in a QStackedWidget: a stack is as tall as
        its tallest page, which is exactly the block of dead space under the
        two-row DC-DC group that this is meant to avoid.
        """
        checks = {}

        group_card = QFrame(card)
        group_card.setProperty("subcard", True)
        group_card.setFrameShape(QFrame.Shape.StyledPanel)
        card_layout = QVBoxLayout(group_card)
        card_layout.setContentsMargins(10, 8, 10, 8)
        card_layout.setSpacing(6)

        pill = PillSelector(telemetry.GROUPS, DARK, group_card)
        pill.setToolTip(
            "Which group of signals the boxes below show.\n"
            "Switching groups never changes what is ticked.")
        pill.selected.connect(
            lambda _index, k=kind: self._apply_signal_group(k, animate=True))

        pill_row = QHBoxLayout()
        pill_row.setContentsMargins(0, 0, 0, 0)
        pill_row.addStretch(1)
        pill_row.addWidget(pill)
        pill_row.addStretch(1)
        card_layout.addLayout(pill_row)

        # The rows live inside a shutter, the same two-frame trick the control
        # panel uses: the outer frame's height is what gets animated and clips
        # its child, while the inner one keeps its natural height so the rows
        # are revealed rather than squashed.
        shutter = QFrame(group_card)
        shutter_layout = QVBoxLayout(shutter)
        shutter_layout.setContentsMargins(0, 0, 0, 0)
        shutter_layout.setSpacing(0)

        holder = QFrame(shutter)
        holder.setObjectName(f"{kind}_signal_boxes")
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 0, 0, 0)
        holder_layout.setSpacing(4)
        shutter_layout.addWidget(holder, 0, Qt.AlignmentFlag.AlignTop)

        for group in telemetry.GROUPS:
            for name in telemetry.DISPLAY_ORDER[group]:
                signal = telemetry.BY_NAME[name]
                box = QCheckBox(signal.label, holder)
                box.setObjectName(f"{kind}_check_{name}")
                box.setCursor(Qt.CursorShape.PointingHandCursor)
                box.setProperty("signalGroup", group)
                box.setToolTip(self._signal_tooltip(signal))
                holder_layout.addWidget(box)
                checks[name] = box

        card_layout.addWidget(shutter)

        if insert_at is None:
            layout.addWidget(group_card)
        else:
            layout.insertWidget(insert_at, group_card)

        setattr(self, f"{kind}_signal_holder", holder)
        setattr(self, f"{kind}_signal_shutter", shutter)
        setattr(self, f"{kind}_signal_heights", {})
        setattr(self, f"{kind}_signal_anim", None)
        return pill, checks

    def _measure_signal_panels(self):
        """Record each group's height, once the stylesheet is on.

        Has to run after ``theme.apply()``: the QSS sets the font and the row
        padding, so a height measured before it is a few pixels short of what
        the rows really need -- and a shutter pinned to a short height does not
        scroll, it squeezes, clipping the descender off every label.

        The width is pinned to the widest group so only the height moves. A
        card that changed width as well would shove the whole column sideways
        on every pill press.
        """
        for kind in ("stream", "export"):
            checks = getattr(self, f"{kind}_checks")
            holder = getattr(self, f"{kind}_signal_holder")
            heights = getattr(self, f"{kind}_signal_heights")

            widest = 0
            for group in telemetry.GROUPS:
                for name, box in checks.items():
                    box.setVisible(telemetry.BY_NAME[name].group == group)
                hint = holder.sizeHint()
                heights[group] = hint.height()
                widest = max(widest, hint.width())
            holder.setMinimumWidth(widest)
            self._apply_signal_group(kind)

    @staticmethod
    def _signal_tooltip(signal) -> str:
        """What a signal is, where it comes from, and how it is scaled."""
        unit = f" [{signal.unit}]" if signal.unit else " (dimensionless)"
        return (f"{signal.name}{unit}\n"
                f"{signal.bits}-bit "
                f"{'signed' if signal.signed else 'unsigned'}, {signal.scale}\n"
                f"{signal.source}")

    def _apply_signal_group(self, kind, animate=False):
        """Show one group's boxes and hide the rest. Ticks are untouched.

        The card is exactly as tall as the group on show, so DC-DC does not
        leave four empty rows below its two boxes. That height change is
        animated over the same 160 ms the architecture flip uses, and for the
        same reason: a card that resizes instantly reads as the layout
        breaking, while one that travels reads as a drawer.
        """
        pill = getattr(self, f"{kind}_pill")
        checks = getattr(self, f"{kind}_checks")
        shutter = getattr(self, f"{kind}_signal_shutter")
        heights = getattr(self, f"{kind}_signal_heights")

        group = pill.current_label()
        start = shutter.height() if animate else heights[group]
        for name, box in checks.items():
            box.setVisible(telemetry.BY_NAME[name].group == group)
        target = heights[group]

        running = getattr(self, f"{kind}_signal_anim")
        if running is not None:
            running.stop()

        if not animate or start == target:
            shutter.setFixedHeight(target)
            setattr(self, f"{kind}_signal_anim", None)
            return

        step = self._height_animation(shutter, start, target, fixed=True)
        setattr(self, f"{kind}_signal_anim", step)
        step.start()

    def _compose_control_column(self):
        """The control configuration card: architecture, and one card per bit.

        Everything the two converters are told to do, in the column immediately
        left of the references those loops follow when they are open.
        """
        self.right_column = QWidget(self.centralwidget)
        self.right_column.setObjectName("right_column")
        self.right_column_layout = QVBoxLayout(self.right_column)
        self.right_column_layout.setContentsMargins(0, 0, 0, 0)
        self.right_column_layout.setSpacing(10)

        card = QFrame(self.right_column)
        card.setObjectName("frame_control")
        # Dynamic property the global stylesheet keys off to paint a surface
        # (see gui.theme); plain frames stay transparent.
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
        # The collapsible pieces of the shared sub-card, in the order they
        # appear in it: the super-twisting checkboxes above the shared rows,
        # and the boxed gains below them. Filled by _new_stc_shutter.
        self._stc_shutters = []

        # The architecture selector, centred under the title. It sits above the
        # sub-cards rather than among them because it decides what they are:
        # everything below it changes meaning when the knob moves, and a
        # control that reframes a panel cannot be one more row inside it.
        #
        # The palette is a placeholder: ThemeManager does not exist yet this
        # early in __init__, and its apply() reaches the switch through
        # _on_theme_changed before the window is ever shown.
        left, right = (name for name, _f, _g, _t, _x in _ARCHITECTURES)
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
        # rebuilding the panel.
        #
        # The pages are not padded to a common height any more. A stacked
        # layout wants to be as tall as its tallest page, and the difference
        # used to be shared out among the sub-cards as blank room inside them,
        # which left the PI page holding two boxes with a hole under each. The
        # stack is given an explicit height instead -- the current page's own --
        # and _animate_architecture_swap runs it between the two on a flip.
        self.arch_pages = QStackedWidget(card)
        self._arch_flags = []
        self._arch_groups = []
        for _name, flag, groups, _tip, extra_rows in _ARCHITECTURES:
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
            # Holds the sub-cards against the top of the page while the stack
            # is mid-animation and taller than they are.
            page_layout.addStretch(1)
            self.arch_pages.addWidget(page)
            # An architecture owns the bits on its page *and* the ones it
            # contributes to the shared sub-card, so that a decoupling ticked
            # under STC does not survive into the word sent under PI.
            self._arch_flags.append(
                (flag, _flags_of(groups) + tuple(r[1] for r in extra_rows)))
        card_layout.addWidget(self.arch_pages)

        # Bits that outlive the choice, below the swapping region. This card
        # also holds the super-twisting block that folds out of it.
        for caption, path, rows, extras in _SHARED_GROUPS:
            card_layout.addWidget(self._build_control_group(card, caption,
                                                            path, rows,
                                                            extras))
        self._shared_flags = _flags_of(_SHARED_GROUPS)

        # Holds the height animations of one flip -- the stack's, and the
        # super-twisting block's -- so that a second flip mid-slide replaces
        # them instead of fighting them.
        self._group_anim = QParallelAnimationGroup(self)
        # Connected once, not per flip: the group is reused, and reconnecting
        # on every crossing would leave one handler behind each time.
        self._group_anim.finished.connect(
            lambda: self._set_stc_block_shown(self._stc_selected()))
        self.arch_switch.toggled.connect(self._on_architecture_changed)

        self.right_column_layout.addWidget(card)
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
        """Measure the panel's two moving parts, and fold the closed one away.

        Every measurement here is taken once the stylesheet is up, because the
        padding it depends on comes from the QSS.

        Nothing is padded to a common size any more. The sub-cards are as tall
        as the rows they hold, the stack is as tall as the page on show, and
        the super-twisting block is as tall as it needs to be or is not there
        at all. What the flip used to hide by making everything the same size,
        it now shows: :meth:`_animate_architecture_swap` runs the two heights
        from what they are to what they become.
        """
        self._pin_arch_page_height()
        if not self._stc_selected():
            self._set_stc_block_shown(False)

        # The architecture chip is sized for the longest name it can show, so
        # the pills beside it do not shuffle sideways on a flip.
        widest = 0
        for name, _flag, _groups, _tip, _x in _ARCHITECTURES:
            self.chip_architecture.setText(name)
            widest = max(widest, self.chip_architecture.sizeHint().width())
        self.chip_architecture.setFixedWidth(widest)
        # Puts the chip back to the selected architecture after the loop above
        # left it showing the last one measured. Not connected is stated rather
        # than asked: the port is opened further down __init__.
        self._update_control_chips(False)

    def _reserve_control_growth(self):
        """Keep the room the control panel's tallest state will need.

        The panel is not the same height on both architectures any more -- that
        is the point of the flip -- and a column that grew by the height of the
        super-twisting block would otherwise be asking the window to grow with
        it, or be clipped by a window that would not.

        So the column is given a floor that already includes the growth. The
        card still sits at its own height at the top of it; what is reserved is
        empty space underneath, which is invisible until the block unfolds into
        it. The window then opens tall enough for either architecture and never
        resizes when the knob moves.
        """
        tallest = max(self._page_height(page)
                      for page in range(self.arch_pages.count()))
        growth = tallest - self.arch_pages.height()
        if not self._stc_selected():
            # Each folded piece, and the gap above it that its sub-card's
            # layout drops along with it while it is hidden.
            for shutter, _body in self._stc_shutters:
                growth += (shutter.sizeHint().height()
                           + shutter.parentWidget().layout().spacing())
        self.right_column.setMinimumHeight(
            self.right_column.sizeHint().height() + growth)

    def _pin_load_panel_geometry(self):
        """Measure the load card's moving part, and reserve the room it needs.

        The same two steps the control panel gets, for the same reason. Its
        MANUAL and PRESET pages are not the same height -- a value box is
        shorter than a picker with a paragraph under it -- so the stack is held
        at the height of the page on show, and the column it sits in is given a
        floor that already includes the taller one. The card then unfolds into
        room that was always there, and flipping the switch never resizes the
        window or loses the bottom of a card off the end of the column.
        """
        self.load_panel.pin_page_height()
        self.reference_column.setMinimumHeight(
            self.reference_column.sizeHint().height()
            + self.load_panel.reserve_height())

    def _pin_arch_page_height(self):
        """Hold the stack at the height of the page it is showing.

        A stacked layout wants to be as tall as its tallest page, which is how
        the shorter one came to carry a hole. Asked rather than remembered:
        a page's hint is a few pixels short until the window has been shown
        once and the style has finished with it, and a cached number taken in
        __init__ clips the last row by exactly that much.
        """
        self.arch_pages.setFixedHeight(
            self._page_height(self.arch_pages.currentIndex()))

    def _page_height(self, index) -> int:
        """How tall one architecture's page wants to be."""
        return self.arch_pages.widget(index).sizeHint().height()

    def showEvent(self, event):
        super().showEvent(event)
        # Re-measured on the first show: only then is the style finished with
        # the sub-cards, and the hint taken in __init__ was a row's last two
        # pixels short of the truth.
        if not self._shown_once:
            self._shown_once = True
            self._pin_arch_page_height()
            self._reserve_control_growth()
            self._pin_load_panel_geometry()
            # And only now is the content's own hint worth asking for, which
            # is what _size_to_content needs: called from __init__ it saw an
            # unstyled holder and opened the window at its floor.
            self._size_to_content()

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
        if path:
            hint = QLabel(path, group)
            hint.setProperty("role", "captionHint")
            hint.setEnabled(False)
            self._control_captions.append(hint)
            head.addWidget(hint)
            if extras == 'stc':
                # The shared card's hint names the decoupling's map and nothing
                # else in the card, so it comes and goes with the block that
                # holds it -- under PI there is no w to turn into a u.
                self._stc_hint = hint
        group_layout.addLayout(head)

        # The card reads switches first, then numbers. The decoupling joins the
        # rows that outlive the architecture -- they are all checkboxes and
        # belong in one column of them -- and the gains it decides the values
        # of go in a box of their own at the foot of the card.
        if extras == 'stc':
            self._build_stc_switches(group, group_layout)

        # No padding above or below the rows. A sub-card is exactly as tall as
        # what it holds; making the two pages agree is the stack's job, not
        # something bought here with blank room inside every box.
        for attr, flag, text, _chip, tip in rows:
            box = self._build_control_check(group, attr, flag, text, tip)
            group_layout.addWidget(box)

        if extras == 'stc':
            self._build_stc_gains(group, group_layout)

        return group

    def _build_control_check(self, parent, attr, flag, text, tip) -> QCheckBox:
        """One configuration bit as a checkbox, registered by its flag."""
        box = QCheckBox(text, parent)
        box.setObjectName(attr)
        box.setToolTip(tip)
        box.setEnabled(False)
        setattr(self, attr, box)
        self._control_checks[flag] = box
        self._control_tooltips[flag] = tip
        box.toggled.connect(self._on_control_config_changed)
        return box

    def _new_stc_shutter(self, parent, top_margin=0):
        """One collapsible piece of the shared sub-card. Returns its body.

        Two nested frames, and the split is what makes the reveal read as a
        reveal:

          the shutter  its height is what gets animated, and a child is clipped
                       to its parent, so this is what turns a height into how
                       much of the piece is on screen.
          the body     the contents, pinned to their natural height. Left to
                       the layout they would be *squeezed* into whatever the
                       shutter currently is -- at half travel the button became
                       a two-pixel line -- which looks like the panel being
                       crushed rather than a drawer opening.

        Registered in ``_stc_shutters``, which is what the architecture flip
        animates: the pieces sit at opposite ends of the sub-card with a row
        that outlives the architecture between them, so there is more than one
        of them and they have to open together.
        """
        # QFrames, not bare QWidgets: the stylesheet paints every plain QWidget
        # with the window colour and leaves only frames transparent, so a
        # QWidget here would put a darker rectangle inside the sub-card.
        shutter = QFrame(parent)
        shutter_layout = QVBoxLayout(shutter)
        shutter_layout.setContentsMargins(0, 0, 0, 0)
        shutter_layout.setSpacing(0)

        body = QFrame(shutter)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, top_margin, 0, 0)
        body_layout.setSpacing(2)

        # Pinned to the top of the shutter: as it opens, the piece appears from
        # its own first row down rather than sliding up out of the one below.
        shutter_layout.addWidget(body, 0, Qt.AlignmentFlag.AlignTop)
        self._stc_shutters.append((shutter, body))
        return shutter, body_layout, body

    def _build_stc_switches(self, parent, layout):
        """The super-twisting bits that are checkboxes, above the shared rows."""
        shutter, body_layout, body = self._new_stc_shutter(parent)
        for attr, flag, text, _chip, tip in _STC_SHARED_ROWS:
            body_layout.addWidget(
                self._build_control_check(body, attr, flag, text, tip))
        layout.addWidget(shutter)

    def _build_stc_gains(self, parent, layout):
        """The gains, boxed, at the foot of the shared sub-card.

        A box rather than a caption alone. The four fields are the only numbers
        in a card of switches, and the caption naming them would otherwise
        carry the same weight as the card's own heading -- so the thing that
        says they are a group is an outline, and the heading stays the heading.

        The margin above it is the air the outline needs: butted against the
        last checkbox at the layout's own two pixels, the two borders read as
        one crowded rule.
        """
        shutter, body_layout, body = self._new_stc_shutter(parent, top_margin=6)

        well = QFrame(body)
        well.setProperty("well", True)
        well.setFrameShape(QFrame.Shape.StyledPanel)
        well_layout = QVBoxLayout(well)
        well_layout.setContentsMargins(8, 6, 8, 8)
        well_layout.setSpacing(4)
        self._build_gain_controls(well, well_layout)

        body_layout.addWidget(well)
        layout.addWidget(shutter)

    def _pin_stc_body_heights(self) -> list:
        """Hold each piece's contents at its own height, and report the heights.

        Asked for again on every reveal rather than measured once: the height
        a spin box wants is the style's business, and the style has not
        finished with it when __init__ runs.
        """
        heights = []
        for _shutter, body in self._stc_shutters:
            height = body.sizeHint().height()
            body.setFixedHeight(height)
            heights.append(height)
        return heights

    def _build_gain_controls(self, parent, layout):
        """The four super-twisting gains, and the button that fills them in.

        They live in the same card as the decoupling switch rather than in each
        converter's own, because which set of numbers is right is decided by
        that switch, and a tuning split across two cards would hide that.

        Written on editingFinished rather than behind a button of their own:
        four values would mean four buttons or one that writes all four, and
        the board echoes what it stored, so the box shows the truth either way.

        Laid out as four labelled fields in two rows, which is the same shape
        the Export settings card two columns over uses. A label sits against
        the box it names, so nothing has to be read off a header a row away,
        and the pairing the law actually cares about -- lambda with alpha on
        one converter -- is a row rather than a diagonal.
        """
        title = QLabel("GAINS", parent)
        title.setProperty("role", "caption")
        title.setEnabled(False)
        self._control_captions.append(title)
        layout.addWidget(title)

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(4)
        # Only the boxes take the spare width; the labels stay their own size,
        # so the two columns of fields line up with each other.
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)

        self._gain_boxes = {}
        self._gain_tooltips = {}
        for index, (register, attr, label) in enumerate(_GAIN_FIELDS):
            # Two per converter, in register order: the first row is the
            # supercapacitor's pair, the second the battery's.
            converter = 1 + index // 2
            row, column = index // 2, 2 * (index % 2)

            tag = QLabel(label, parent)
            tag.setProperty("role", "captionHint")
            self._control_captions.append(tag)
            grid.addWidget(tag, row, column)

            box = QDoubleSpinBox(parent)
            box.setObjectName(attr)
            # Cuatro decimales y no tres, para que apretar LOAD sin haber
            # tocado nada no pueda cambiar una ganancia. El registro es Q20.12
            # y su paso es 1/4096 = 0.000244: con tres decimales una palabra
            # como 0x1FA4 (1.97754) se muestra 1.978 y se devolveria como
            # 0x1FA6, o sea que el boton caminaria la sintonia un par de
            # cuentas cada vez que se lo aprieta.
            box.setDecimals(4)
            box.setRange(0.0, _GAIN_MAX)
            box.setSingleStep(0.1)
            box.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
            self._gain_tooltips[register] = _GAIN_TOOLTIP % (label, converter)
            box.setToolTip(self._gain_tooltips[register])
            box.setEnabled(False)
            # valueChanged y no editingFinished: aca ya no se escribe nada
            # hasta que se apriete LOAD, asi que lo unico que hay que hacer es
            # marcar que la caja tiene algo que la placa no tiene, y eso es
            # cierto desde la primera tecla.
            box.valueChanged.connect(
                lambda _value, reg=register: self._mark_gain_pending(reg))
            grid.addWidget(box, row, column + 1)
            setattr(self, attr, box)
            self._gain_boxes[register] = box

        layout.addLayout(grid)

        # "LOAD", igual que el boton de la tarjeta de referencias: escribe en
        # la placa los numeros que tiene al lado.
        #
        # Antes hacia lo contrario -- llenaba las cajas con un juego
        # recomendado y descartaba lo que hubiera escrito el operador -- y eso
        # se leia como que las ganancias se reseteaban solas, porque para el
        # modo sin desacoplar ese juego es ademas el de encendido de la placa.
        # Los juegos recomendados siguen anotados en RECOMMENDED_GAINS, que es
        # documentacion; la interfaz ya no los ofrece.
        self.btn_gain_load = QPushButton("LOAD", parent)
        self.btn_gain_load.setToolTip(
            "Write the four gains above to the board.\nThe boxes stay "
            "marked until you do; afterwards they show what the board "
            "stored.")
        self.btn_gain_load.setEnabled(False)
        # Por lambda y no conectado directo: clicked emite un bool y PyQt se lo
        # pasaria al primer parametro opcional del slot.
        self.btn_gain_load.clicked.connect(lambda: self._load_gains())
        layout.addWidget(self.btn_gain_load)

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
        for name in _READOUT_SIGNALS:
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
        for _name, _flag, groups, _tip, extra_rows in _ARCHITECTURES:
            chips = [self._build_chip(chip_layout, caption, row)
                     for caption, _path, rows, _x in groups for row in rows]
            # The rows an architecture lends the shared sub-card belong to that
            # architecture down here too: DEC hides with the STC page.
            chips += [self._build_chip(chip_layout, "Both converters", row)
                      for row in extra_rows]
            self._arch_chips.append(chips)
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

    # ------------------------------------------------------------------
    # hint panel
    # ------------------------------------------------------------------
    def _compose_hint_panel(self):
        """One place where every tooltip in this window is read.

        The tooltips here are not labels. Several are two paragraphs saying
        what a bit does closed and what it does open, and a floating box that
        follows the cursor is the wrong shape for that: it covers the control
        it is describing, it is dismissed by the mouse moving to read it, and
        it lands wherever the pointer happened to be. So they are all shown in
        one fixed panel instead, low on the left, where a long one can be read
        without hiding anything the operator is reaching for.

        It is a child of the central widget with its geometry set by hand
        rather than an item in a layout: a panel that took part in the layout
        would resize the whole window every time the mouse rested on a
        checkbox.
        """
        self.hint_panel = QFrame(self.centralwidget)
        self.hint_panel.setObjectName("hint_panel")
        # An overlay must not eat the clicks aimed at whatever is under it.
        self.hint_panel.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        panel_layout = QVBoxLayout(self.hint_panel)
        panel_layout.setContentsMargins(12, 9, 12, 10)
        panel_layout.setSpacing(0)

        self.hint_label = QLabel("", self.hint_panel)
        self.hint_label.setProperty("role", "hint")
        # Plain text, explicitly: a tooltip that happens to contain an angle
        # bracket is a sentence, not markup, and Qt guesses otherwise.
        self.hint_label.setTextFormat(Qt.TextFormat.PlainText)
        self.hint_label.setWordWrap(True)
        self.hint_label.setAlignment(Qt.AlignmentFlag.AlignLeft |
                                     Qt.AlignmentFlag.AlignTop)
        panel_layout.addWidget(self.hint_label)

        self.hint_panel.hide()
        # The widget the panel is currently speaking for, so that leaving it is
        # what puts the panel away and leaving anything else is not.
        self._hint_source = None

        # Application-wide: the events that ask for a tooltip are delivered to
        # the widget under the cursor, which is as deep as the line edit inside
        # a spin box, and there is no one parent they all pass through.
        QApplication.instance().installEventFilter(self)

    def eventFilter(self, obj, event):
        """Turn this window's tooltip requests into the panel, and swallow them.

        Returning True on a ToolTip event is what stops Qt from also popping
        its own yellow box: the request has been answered. Only for widgets
        inside this window -- a plot window is a separate top level and keeps
        the ordinary tooltips, which suit the short labels it has.
        """
        kind = event.type()
        if kind == QEvent.Type.ToolTip and self._owns(obj):
            text = self._hint_text(obj)
            if text:
                self._show_hint(text, obj)
            else:
                self._hide_hint()
            return True
        if self.hint_panel.isVisible():
            # Put away when the pointer leaves the control it is speaking for,
            # when the window loses focus, and on any click. The click matters:
            # several of these tooltips are rewritten by _apply_capabilities as
            # the configuration changes, so the one on screen when a box is
            # ticked is the one that just stopped being true.
            if ((kind == QEvent.Type.Leave and obj is self._hint_source)
                    or kind == QEvent.Type.MouseButtonPress
                    or (kind == QEvent.Type.WindowDeactivate and obj is self)):
                self._hide_hint()
        return super().eventFilter(obj, event)

    def _owns(self, obj) -> bool:
        """Whether a widget belongs to this window."""
        return isinstance(obj, QWidget) and (obj is self or
                                             self.isAncestorOf(obj))

    def _hint_text(self, widget) -> str:
        """The tooltip in force at ``widget``, walking out to its ancestors.

        A ToolTip event arrives at whatever is literally under the pointer, and
        that is often a part rather than a control: the line edit of a spin
        box, the label inside a button. Qt's own handling walks up until it
        finds a tooltip, and so does this.
        """
        while widget is not None:
            text = widget.toolTip()
            if text:
                return text
            if widget is self:
                break
            widget = widget.parentWidget()
        return ""

    def _show_hint(self, text, source):
        """Put one tooltip in the panel and place it above the status bar."""
        self._hint_source = source
        self.hint_label.setText(text)
        self._place_hint_panel()
        self.hint_panel.show()
        # Above the cards it overlaps. Siblings stack in creation order, and
        # the columns are built after this panel is.
        self.hint_panel.raise_()

    def _hide_hint(self):
        self._hint_source = None
        self.hint_panel.hide()

    def _place_hint_panel(self):
        """Size the panel to its text and pin it to the bottom-left corner.

        Wrapped text has no single sizeHint -- how tall it is depends on how
        wide it is allowed to be -- so the width is chosen first, from the
        window, and the height is then asked for at that width.

        The border comes out of the width before the question is put and goes
        back on after. A layout measures its own margins but not a border the
        stylesheet painted around it, so asking it directly returned a panel
        two pixels short -- which is invisible on most tooltips and cut the
        last line off the long ones.
        """
        margin = 14
        width = max(HINT_MIN_WIDTH, min(HINT_MAX_WIDTH, self.width() // 3))
        width = min(width, max(HINT_MIN_WIDTH, self.width() - 2 * margin))
        self.hint_panel.setFixedWidth(width)

        # frameWidth() rather than a constant matching the QSS: Qt reports the
        # stylesheet's border here, so the two cannot drift apart.
        border = self.hint_panel.frameWidth()
        height = self.hint_panel.layout().heightForWidth(width - 2 * border)
        height = height + 2 * border if height > 0 else 0
        if height <= 0:                       # no wrapping needed
            height = self.hint_panel.sizeHint().height()

        # The status bar is a sibling in the same coordinate space, so its top
        # is the floor this panel sits on.
        bottom = self.status_bar.geometry().top() - 8
        self.hint_panel.setGeometry(margin, max(0, bottom - height),
                                    width, height)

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

    def _stc_selected(self) -> bool:
        """Whether the architecture on show is the one that owns the block."""
        return bool(_ARCHITECTURES[self.arch_switch.current_index()][4])

    def _set_stc_block_shown(self, shown: bool):
        """Put the super-twisting block at one end of its travel, at once.

        The animation's two endpoints, so the opening state and an interrupted
        flip come to rest in exactly the same place as a completed one.
        """
        self._stc_hint.setVisible(shown)
        if shown:
            self._pin_stc_body_heights()
        for shutter, _body in self._stc_shutters:
            shutter.setVisible(shown)
            # Released rather than pinned at the measured height: what the
            # shutter is holding back has a height of its own, and once it is
            # fully open the shutter has no more business setting it.
            shutter.setMaximumHeight(_UNBOUNDED if shown else 0)

    def _animate_architecture_swap(self, previous, index):
        """Run the panel's two heights from what they are to what they become.

        Two things move on a flip, and they are the two the flip actually
        changes. The stacked pages hold a different number of rows, so the
        stack's height runs between them; and the super-twisting block folds
        out of the shared sub-card, or back into it, above a feedforward row
        that does not move at all.

        Both run for exactly as long as the knob takes to cross, because the
        knob is describing this same event. Starting from whatever each one
        measures right now, rather than from a remembered value, is what makes
        a flip interrupted halfway pick up from where it was left.
        """
        self._group_anim.stop()
        self._group_anim.clear()
        shown = self._stc_selected()
        if previous == index or previous < 0:
            # Nothing to travel between, but the stop above may have caught a
            # flip mid-slide -- so put both parts down at their resting size
            # rather than leaving them wherever the interruption found them.
            self._pin_arch_page_height()
            self._set_stc_block_shown(shown)
            return

        # Measured before anything is made visible, so an expansion that starts
        # from a folded piece starts from zero rather than from the height it
        # would have had.
        starts = [0 if shutter.isHidden() else min(shutter.height(),
                                                   shutter.maximumHeight())
                  for shutter, _body in self._stc_shutters]
        # Shown before they grow and hidden only once they have finished
        # shrinking, so there is something on screen to animate either way.
        ends = [0] * len(starts)
        if shown:
            self._stc_hint.setVisible(True)
            for shutter, _body in self._stc_shutters:
                shutter.setVisible(True)
            ends = self._pin_stc_body_heights()

        self._group_anim.addAnimation(self._height_animation(
            self.arch_pages, self.arch_pages.height(),
            self._page_height(index), fixed=True))
        for (shutter, _body), start, end in zip(self._stc_shutters, starts,
                                                ends):
            self._group_anim.addAnimation(
                self._height_animation(shutter, start, end))
        self._group_anim.start()

    def _height_animation(self, widget, start, end, fixed=False):
        """One widget's height, run from ``start`` to ``end`` over a flip.

        ``fixed`` pins the height at both ends instead of only capping it: the
        stacked pages have to be held at the current page's height, while the
        block only has to be prevented from exceeding its own.
        """
        step = QVariantAnimation(self)
        step.setStartValue(int(start))
        step.setEndValue(int(end))
        step.setDuration(SLIDE_MS)
        step.setEasingCurve(QEasingCurve.Type.OutCubic)
        if fixed:
            # setFixedHeight rather than a minimumHeight animation: a widget
            # animating upward from below its own sizeHint would snap straight
            # to it, because a minimum under the hint does not bind.
            step.valueChanged.connect(
                lambda value, w=widget: w.setFixedHeight(int(value)))
        else:
            step.valueChanged.connect(
                lambda value, w=widget: w.setMaximumHeight(int(value)))
        return step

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
        self._update_control_chips()
        self._apply_capabilities()
        self._apply_gain_ownership()
        if dropped:
            styles.set_status_text(
                self.label_status,
                "Switched off what no longer had what it needs: "
                "converter 2's surface needs converter 1's, the decoupling "
                "needs both, and the adaptive law needs the decoupling",
                "error")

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

    def _cross_bat_allowed(self) -> bool:
        """Whether converter 2's cross surface can be selected yet.

        Converter 1's first. Its surface is the one carrying the bus voltage
        error, so it is the loop that makes the bus regulated at all; handing
        converter 2 a surface built on the supercapacitor voltage while nothing
        is holding the bus is a pair of loops fighting over an unregulated
        rail. Doing it in this order means each step is one loop closing
        against something that is already steady.
        """
        return self._control_checks[ControlFlag.CROSS_SURFACE_SC].isChecked()

    def _cross_enabled(self, flag) -> bool:
        """Whether one cross-surface box can be clicked right now."""
        if not self._connected():
            return False
        if flag == ControlFlag.CROSS_SURFACE_BAT and not self._cross_bat_allowed():
            return False
        # Ticked and a stage is switching: it stays ticked. See _LIVE_ONE_WAY.
        if self._stages_live() and self._control_checks[flag].isChecked():
            return False
        return True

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
        # Converter 2's surface leans on converter 1's, so it goes first:
        # dropping it may be what leaves the decoupling without its pair, and
        # the decoupling is checked after.
        box = self._control_checks[ControlFlag.CROSS_SURFACE_BAT]
        if box.isChecked() and not self._cross_bat_allowed():
            box.blockSignals(True)
            box.setChecked(False)
            box.blockSignals(False)
            dropped = True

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
        styles.set_button_style(self.btn_gain_load, enabled)
        for label in self._control_captions:
            styles.set_label_style(label, enabled)
        styles.set_label_style(self.label_control, enabled, is_title=True)
        # The architecture switch is not enabled by connecting: it also needs
        # the board to report that it contains the other architecture at all.
        # _apply_capabilities has the last word.
        self.arch_switch.setEnabled(False)
        self._update_control_chips(enabled)

    def _assemble_columns(self):
        """Lay the four columns out side by side, inside a scroll area.

        Connection, then the capture settings, then the control configuration,
        then the references those loops follow.

        The scroll area is what lets the window be smaller than the cards it
        holds. Without it the window inherited the content's own minimum --
        1715 x 820 px, measured -- and `_size_to_content` then clamped the size
        to the screen and immediately lost the clamp to `minimumHeight()`. On a
        1366 x 768 laptop panel that put the bottom 112 px of every column
        under the edge of the screen, which is where the PLOT button lives: the
        last widget of the tallest column. Nothing was wrong with the layout,
        there was simply no way to reach the end of it.

        The columns still never wrap. A wrapping mode would stack a column the
        window has no height for and clip the one beside it, which is the
        problem this is fixing rather than a second way to solve it; scrolling
        keeps the four-column reading and puts the part that does not fit one
        gesture away instead of nowhere.
        """
        holder = QWidget()
        holder.setObjectName("body_holder")
        grid = QGridLayout(holder)
        grid.setContentsMargins(self.body_layout.contentsMargins())
        grid.setHorizontalSpacing(self.body_layout.horizontalSpacing())
        grid.setVerticalSpacing(self.body_layout.verticalSpacing())

        alignment = Qt.AlignmentFlag.AlignTop
        columns = (self.left_column, self.center_column, self.right_column,
                   self.reference_column)
        for column, widget in enumerate(columns):
            grid.addWidget(widget, 0, column, 1, 1, alignment)

        # The denser settings column receives a little more of the spare room.
        for column, stretch in enumerate((2, 3, 2, 2)):
            grid.setColumnStretch(column, stretch)
        # Spare height goes to the empty row below, so the cards stay at the top.
        grid.setRowStretch(0, 0)
        grid.setRowStretch(1, 1)

        self.body_scroll = QScrollArea()
        self.body_scroll.setObjectName("body_scroll")
        self.body_scroll.setWidget(holder)
        # Resizable, so on a screen with room the holder stretches to fill the
        # viewport and the layout behaves exactly as it did before.
        self.body_scroll.setWidgetResizable(True)
        self.body_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.body_scroll.viewport().setAutoFillBackground(False)
        holder.setAutoFillBackground(False)

        # The empty grid that came from the .ui is replaced rather than reused:
        # a QGridLayout already installed in the main layout cannot be moved to
        # a widget without detaching it first, and there is nothing in it worth
        # carrying over but its margins, which were copied above.
        index = self.verticalLayout_main.indexOf(self.body_layout)
        self.verticalLayout_main.removeItem(self.body_layout)
        self.body_layout.setParent(None)
        self.verticalLayout_main.insertWidget(index, self.body_scroll)
        # Everything spare goes to the scroll area; the header and the status
        # bar keep their own heights.
        self.verticalLayout_main.setStretch(index, 1)

    def _update_status_density(self):
        """Drop the live readings when the status bar runs out of room.

        Five readings and the chips need around 800 px between them. Below
        roughly 1100 px of window there is not enough left over for a message
        anyone can read, and a status bar that cannot show its status is a
        worse trade than one reading fewer.

        A safety net rather than something the operator will see: four columns
        of cards put the window's own minimum above this threshold, so it takes
        a narrower body -- a card removed, a column merged -- to reach it.
        """
        mode = "wide" if self.width() >= 1100 else "compact"
        if mode == self._responsive_layout_mode:
            return
        self.readout_strip.setVisible(mode == "wide")
        self._readout_separator.setVisible(mode == "wide")
        self._responsive_layout_mode = mode

    def _on_load_status(self, text, level):
        """Put one of the load controller's messages in the status bar.

        The same strip the board's messages use, deliberately. There is one
        bench and one operator, and a second message area for the second
        instrument would be a second place to have to look -- the sentences
        say which instrument they are about.
        """
        styles.set_status_text(self.label_status, text, level)

    def _on_theme_changed(self, palette):
        """React to a theme switch: recolor the toggles and every open plot."""
        self.theme_switch.apply_theme(palette)
        self.arch_switch.apply_theme(palette)
        self.stream_pill.apply_theme(palette)
        self.export_pill.apply_theme(palette)
        self.load_panel.apply_theme(palette)
        self._apply_transport_icons(palette)
        self.plots.apply_theme(palette)

    # ------------------------------------------------------------------
    # plot windows
    # ------------------------------------------------------------------
    def _checked(self, boxes) -> list:
        """Ticked signals from one checkbox set, in display order.

        Display order, not wire order: this feeds plot legends and CSV columns,
        where a human is reading. The wire order is an implementation detail of
        the packing and lives in the signal table.

        Ticks in a group that is not currently shown still count. The pill only
        decides which boxes are visible; hiding a box is not unticking it.
        """
        return telemetry.display_order(
            [name for name, box in boxes.items() if box.isChecked()])

    def _checked_signals(self) -> list:
        """Ticked signals in the Streaming card: what the live plots show."""
        return self._checked(self.stream_checks)

    def _export_signals(self) -> list:
        """Ticked signals in the Export card: the CSV columns."""
        return self._checked(self.export_checks)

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

    def _exporting(self) -> bool:
        """Whether the capture that is writing a file is running.

        The distinction the interlock poll turns on: a row lost to a register
        reply is a hole in a CSV during an export and a pixel during a stream.
        """
        worker = getattr(self, 'csv_worker', None)
        return worker is not None and worker.isRunning()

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
        """Quiet both instruments, then close the plot windows so it can exit.

        The load is let go first and unconditionally. Closing the window is the
        same act of giving up control that pressing DISCONNECT is, and it opens
        the input for the same reason -- a load left sinking current after the
        interface that armed it has gone is the worst version of that state,
        because there is no longer anything on screen saying so.
        """
        self._status_timer.stop()
        self.load_controller.disconnect_load()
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
        self._on_export_selection_changed()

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
        self._gain_shown = {}
        for box in self._gain_boxes.values():
            styles.set_state(box, "")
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
        for box in self.stream_checks.values():
            styles.set_checkable_style(box, True)
        self._update_transport()

    def lectura_disable(self):
        styles.set_label_style(self.label_signals, False, is_title=True)
        styles.set_label_style(self.label_signals_caption, False)
        styles.set_button_style(self.btn_plot, False)
        styles.set_button_style(self.btn_play, False)
        styles.set_button_style(self.btn_pause, False)
        for box in self.stream_checks.values():
            styles.set_checkable_style(box, False)

    def trigger_enable(self):
        styles.set_label_style(self.label_export_settings, True, is_title=True)
        styles.set_label_style(self.label_duration, True)
        styles.set_label_style(self.label_trigger_edge, True)
        styles.set_label_style(self.label_rate, True)
        styles.set_label_style(self.label_rate_value, True)
        styles.set_checkable_style(self.spin_export_duration, True)
        styles.set_checkable_style(self.combo_trigger_edge, True)
        for box in self.export_checks.values():
            styles.set_checkable_style(box, True)
        self._update_trigger_controls()

    def trigger_disable(self):
        for label in (self.label_export_settings, self.label_duration,
                      self.label_trigger_level, self.label_trigger_channel,
                      self.label_trigger_edge, self.label_rate,
                      self.label_rate_value):
            styles.set_label_style(label, False, is_title=label is self.label_export_settings)
        for widget in (self.spin_export_duration, self.spin_trigger_level,
                       self.combo_trigger_channel, self.combo_trigger_edge):
            styles.set_checkable_style(widget, False)
        for box in self.export_checks.values():
            styles.set_checkable_style(box, False)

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

        Both ends come from the signal table's own decoder, so a recalibration
        moves the limits with the readings instead of leaving a stale constant
        behind.
        """
        decode = telemetry.BY_NAME[channel].decode
        endpoints = (decode(0), decode(telemetry.MAX_ADC_COUNT))
        return min(endpoints), max(endpoints)

    def _refresh_trigger_channels(self):
        """Offer only the ticked HESS signals as trigger channels.

        The trigger compares a calibrated physical reading against a level in
        volts or amps, which is meaningful for the five measurements and not
        for a dimensionless surface, gain or duty cycle. And a channel that is
        not being exported cannot be watched at all, because the board is not
        sending it.

        With no HESS signal ticked the combo empties and the edge falls back to
        Skip, so an STC-only export simply starts on the button.
        """
        boxes = getattr(self, "export_checks", None)
        keep = ([n for n in telemetry.DISPLAY_ORDER[telemetry.HESS]
                 if boxes[n].isChecked()] if boxes else [])
        previous = self.combo_trigger_channel.currentData()

        self.combo_trigger_channel.blockSignals(True)
        self.combo_trigger_channel.clear()
        for name in keep:
            self.combo_trigger_channel.addItem(_SIGNAL_LABELS.get(name, name), name)
        if previous in keep:
            self.combo_trigger_channel.setCurrentIndex(keep.index(previous))
        self.combo_trigger_channel.blockSignals(False)

        if not keep and self.combo_trigger_edge.currentData() is not None:
            self.combo_trigger_edge.setCurrentIndex(0)   # Skip
        self._update_trigger_level_range()
        self._update_trigger_controls()

    def _update_trigger_level_range(self):
        """Follow the selected channel's calibrated ADC range and unit."""
        channel = self.combo_trigger_channel.currentData()
        if channel not in telemetry.BY_NAME:
            return
        low, high = self._channel_span(channel)
        self.spin_trigger_level.setRange(low, high)
        self.spin_trigger_level.setSuffix(f" {_unit_of(channel)}")

    def _selected_reference(self):
        """Signal name of the ticked reference radio, or None.

        Canonical names, the same ones the signal table and the firmware use,
        so the value box can take its range straight from the channel's own
        decoder.
        """
        for radio, name in ((self.radio_ref_isc, "i_sc"),
                            (self.radio_ref_ibat, "i_bat"),
                            (self.radio_ref_vbus, "v_bus"),
                            (self.radio_ref_vsc, "v_sc")):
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
        for register, _attr, _label in _GAIN_FIELDS:
            response = self._register(Op.READ, register)
            if response is None or not response.ok:
                return False
            self._board_gains[register] = response.value
            self._show_gain(register)
        return True

    def _show_gain(self, register):
        """Put the board's word for one gain in its box, without writing back.

        Records what the box ended up showing, which is not always what it was
        given, and clears the pending mark: after this the box and the register
        agree, which is exactly what the mark means.
        """
        box = self._gain_boxes[register]
        box.blockSignals(True)
        box.setValue(from_gain(self._board_gains[register]))
        box.blockSignals(False)
        self._gain_shown[register] = box.value()
        styles.set_state(box, "")

    def _mark_gain_pending(self, register):
        """Mark a box whose value the board does not have yet.

        Without this the boxes would quietly lie: nothing is written until
        LOAD, so between typing and pressing it the number on screen is a
        proposal and not a reading. The mark comes off in _show_gain, when the
        board has answered with what it stored.
        """
        box = self._gain_boxes[register]
        pending = box.value() != self._gain_shown.get(register)
        styles.set_state(box, "pending" if pending else "")

    def _send_gain(self, register) -> bool:
        """Write one gain to its register and show what the board kept."""
        if not self._connected():
            return False

        response = self._register(Op.WRITE, register, to_gain(
            self._gain_boxes[register].value()))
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
        return True

    def _load_gains(self):
        """Write the four boxes to the board. What the LOAD button does.

        All four every time, not just the ones that changed: a tuning is the
        four numbers together, and an operator who edited two of them and
        pressed the button once should not have to wonder which two went.
        Writing a gain that already holds that value costs one frame and
        changes nothing.

        The exception is a gain the adaptive law owns. That box is a readout of
        what the law is doing, so sending it back would be writing the law's
        own output into the setpoint it is ignoring.
        """
        if not self._connected():
            styles.set_status_text(
                self.label_status, "Serial not connected", "error")
            return

        sent = 0
        for register, _attr, _label in _GAIN_FIELDS:
            flag, _live = _GAIN_OWNER[register]
            if self._control_checks[flag].isChecked():
                continue
            if not self._send_gain(register):
                # _send_gain has already put the reason in the status bar.
                return
            sent += 1

        if sent == 0:
            styles.set_status_text(
                self.label_status,
                "The adaptive law owns all four gains: nothing to write",
                "error")
        else:
            styles.set_status_text(
                self.label_status,
                "Gains applied" if sent == len(_GAIN_FIELDS)
                else f"{sent} of {len(_GAIN_FIELDS)} gains applied; the "
                     f"adaptive law owns the rest", "success")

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

    def _suspend_status_poll(self):
        """Take the interlock poll off the wire for the length of an export.

        Every poll is a register read, and a reply outranks telemetry in the
        packer: twelve bytes is about 130 us on the wire while the fastest
        sampling period is 80 us, so one poll reliably costs a row -- more when
        the adaptive law adds four live-gain reads on top. An export is being
        written to a file and the row it loses is a hole in it, so the poll
        stops rather than pays.

        The switch positions then go *unknown* rather than stale, which is the
        safe direction: :meth:`_stages_live` reads unknown as live, so the
        controls that step the duty cycle lock themselves for the duration
        instead of acting on an answer from before the capture started.
        Reconfiguring the controller in the middle of a recording is not
        something to offer anyway.

        Streaming is the other case and does not come here. It writes nothing,
        so it keeps polling at :data:`STATUS_POLL_STREAM_MS` and keeps the
        panel usable -- watching a change take effect on the live plots is what
        the mode is for.
        """
        self._status_timer.stop()
        self._board_status = None
        self._apply_capabilities()

    def _resume_status_poll(self):
        """Put it back, with one immediate read so the panel is not left dark."""
        if not self._connected():
            return
        self._read_board_status()
        self._apply_capabilities()
        self._status_timer.setInterval(self._poll_interval())
        self._status_timer.start()

    def _poll_interval(self) -> int:
        """How often to poll, given what is on the wire right now.

        ``stream_started`` rather than the worker's own state: this is asked
        from the handler that runs when a stream ends, and the thread that
        emitted that signal has not necessarily returned from run() yet.
        """
        return STATUS_POLL_STREAM_MS if self.stream_started else STATUS_POLL_MS

    def _poll_board_status(self):
        """Timer slot: refresh the switch positions and the controls they gate.

        Only repaints when the answer changed. The poll runs twice a second and
        the answer changes when somebody moves a switch, so almost every tick
        would otherwise restyle a panel that did not move.

        An export is the one thing that stops it: see :meth:`
        _suspend_status_poll`. A stream keeps it, more slowly.
        """
        if not self._connected() or self._exporting():
            return
        before = self._board_status

        if self._read_board_status():
            self._status_failures = 0
            self._status_timer.setInterval(self._poll_interval())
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
                styles.set_state(box, "")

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
            needs_surfaces = not self._decoupling_allowed()
            styles.set_checkable_style(
                box, connected and not live and not needs_surfaces)
            if needs_surfaces and connected:
                box.setToolTip(
                    "Select the cross-coupled surface on both converters "
                    "first: the inverse belongs to those surfaces.")
            else:
                box.setToolTip(self._live_lock_tooltip() if blocked
                               else self._control_tooltips[flag])

        for flag in _LIVE_ONE_WAY:
            box = self._control_checks[flag]
            styles.set_checkable_style(box, self._cross_enabled(flag))
            if not connected:
                box.setToolTip(self._control_tooltips[flag])
            elif flag == ControlFlag.CROSS_SURFACE_BAT \
                    and not self._cross_bat_allowed():
                box.setToolTip(
                    "Close converter 1's cross-coupled surface first: that is "
                    "the loop that regulates the bus, and converter 2's "
                    "surface is built on a bus it assumes is already held.")
            elif live and box.isChecked():
                box.setToolTip(
                    "On with the stage switching is allowed; off is not.\n"
                    "Dropping it steps both duty cycles and leaves the "
                    "integrator holding a state that belonged to the other "
                    "surface. Open the PWM switch first.")
            elif live:
                box.setToolTip(
                    self._control_tooltips[flag] + "\n\n"
                    "Switching this on while the stage runs steps the duty "
                    "cycle once, by an amount set by how far the bus is from "
                    "its reference. Set the reference first and the step is "
                    "small.")
            else:
                box.setToolTip(self._control_tooltips[flag])

        needs_decoupling = not self._adaptive_allowed()
        for flag in (ControlFlag.ADAPTIVE_SC, ControlFlag.ADAPTIVE_BAT):
            box = self._control_checks[flag]
            styles.set_checkable_style(
                box, connected and ADAPTIVE_LAW_BUILT and not live
                and not needs_decoupling)
            if not ADAPTIVE_LAW_BUILT:
                box.setToolTip(
                    "This firmware has no adaptive_law: the gains stay at the "
                    "values in the boxes.")
            elif needs_decoupling and connected:
                # Named before the interlock, because an operator who has not
                # selected the decoupling yet is not waiting on a switch.
                box.setToolTip(
                    "Select the diffeomorphic decoupling first. Undecoupled, "
                    "the adaptation starts thousands of times too high.")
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
                    "The adaptive law is driving this gain. Read-only: the "
                    "value is what the controller is using right now.")
            else:
                box.setToolTip(self._gain_tooltips[register])

    def _live_lock_tooltip(self) -> str:
        """Why a control is dead, naming the switch that has to be opened.

        Naming it matters. "Disabled while the converters are switching" leaves
        an operator hunting for something in this window to click, when what
        has to move is a toggle on the board.
        """
        if self._board_status is None:
            return ("The board has not reported its PWM switches, so this is "
                    "held closed: changing it steps the duty cycle.")
        names = []
        if self._board_status & BoardStatus.PWM_SC:
            names.append("converter 1 (supercapacitor)")
        if self._board_status & BoardStatus.PWM_BAT:
            names.append("converter 2 (battery)")
        return ("Changing this steps the duty cycle, and " + " and ".join(names)
                + (" is" if len(names) == 1 else " are") + " switching.\n"
                "Open the PWM enable on the board first.")

    def _show_board_reference(self):
        """Put the board's own value for the selected channel in the box."""
        for radio, key in self._reference_keys().items():
            if radio.isChecked() and key in self._board_refs:
                self.spinbox_ref_value.setValue(self._board_refs[key])
                return

    def _on_stream_selection_changed(self):
        """A live selection change restarts the stream on the new signals.

        The board is sending a fixed set of chunks and cannot be reconfigured
        without stopping, so the honest thing is to stop and start again --
        which takes a few milliseconds and is invisible next to a plot updating
        at 50 Hz. Doing anything else would leave the plots labelled with
        signals the board is no longer sending.
        """
        if self.streaming_worker_running() and not self._paused:
            self.stop_acquisition()
            # Restart on the next turn of the event loop, not here. The old
            # worker's finished signal is still queued at this point, and
            # starting inline would let it land *after* the new stream began
            # and mark the window stopped over a stream that is running.
            QTimer.singleShot(0, self._restart_streaming)

    def _restart_streaming(self):
        """Bring the stream back on the current selection, if there is one.

        Guarded rather than assumed: several boxes ticked in quick succession
        queue several of these, and the selection may have emptied in between.
        """
        if (self._connected() and not self._is_acquiring()
                and self._checked_signals()):
            self.start_streaming(fresh=False)

    def _on_export_selection_changed(self):
        """Update the rate and the trigger list; never touch a running export.

        A running export keeps the selection it started with. The board refuses
        the change anyway (Status.BUSY), and it has to: rows of two different
        shapes on the wire would be indistinguishable, and the CSV already has
        its header written.
        """
        self._update_export_rate()
        self._refresh_trigger_channels()
        if not self.radio_export.isChecked() or self._is_acquiring():
            return
        selected = self._export_signals()
        if selected:
            styles.set_status_text(
                self.label_status,
                f"{len(selected)} signal(s) selected for export", "success")
        else:
            styles.set_status_text(
                self.label_status, "Select at least one signal to export", "info")

    def _update_export_rate(self):
        """Show the sampling rate the ticked signals will actually get.

        Fewer signals means fewer bytes per row, which means the board can
        sample faster -- so the number moves as boxes are ticked. This is the
        interface predicting what the firmware will choose; the board reports
        the divider it really used when the capture starts, and the worker says
        so if the two disagree.
        """
        names = self._export_signals()
        if not names:
            self.label_rate_value.setText("--")
            self.label_rate_value.setToolTip(
                "Tick at least one signal to export.")
            return
        mask = telemetry.mask_of(names)
        hz = telemetry.sample_hz(mask)
        chunks = len(telemetry.plan(mask))
        self.label_rate_value.setText(f"{hz:,.0f} Hz")
        self.label_rate_value.setToolTip(
            f"{hz:,.1f} samples/s per signal, set by the FPGA.\n"
            f"{telemetry.bytes_per_row(mask)} bytes per row in {chunks} "
            f"packet(s); divider {telemetry.divider(mask)} on the 250 kHz "
            f"control clock.\n"
            f"Time column is n x {telemetry.sample_period(mask) * 1e6:.2f} us.")

    def streaming_worker_running(self) -> bool:
        worker = getattr(self, "streaming_worker", None)
        return worker is not None and worker.isRunning()

    def _lock_export_selection(self, locked: bool):
        """Hold the export selection still while a capture is running.

        The board refuses the change anyway -- register 0x02 answers BUSY once
        telemetry starts -- but a box that ticks and does nothing is worse than
        one that cannot be ticked. Stopping is the way to reconfigure, and the
        controls should say so rather than accept a click and ignore it.

        The Streaming card is deliberately left alone: changing what you are
        watching restarts the stream, which costs a few milliseconds and no
        data, because nothing is being written.
        """
        held = ("Stop the export before changing what it records: the board "
                "holds one selection for the whole capture.")
        for name, box in self.export_checks.items():
            styles.set_checkable_style(box, not locked)
            box.setToolTip(held if locked
                           else self._signal_tooltip(telemetry.BY_NAME[name]))

        # The pill stays live: scrolling to another group is only looking.
        for widget in (self.spin_export_duration, self.combo_trigger_edge,
                       self.combo_trigger_channel, self.spin_trigger_level):
            styles.set_checkable_style(widget, not locked)

    def start_export_acquisition(self):
        if not self._connected() or self._is_acquiring():
            return
        output_signals = self._export_signals()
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

        # The board sends exactly what was ticked and nothing else, which is
        # what buys the sampling rate: fewer signals, fewer bytes per row,
        # faster rows. So the CSV columns and what the board carries are now
        # the same set, and a plot window can only show signals from it.
        mask = telemetry.mask_of(output_signals)
        self._worker_error = None
        self._active_signals = list(output_signals)
        self.plots.begin(output_signals, open_default=True)

        self.csv_worker = CsvAcquisitionWorker(
            self.serial_object, mask, self.spin_export_duration.value(),
            output_signals, trigger_config)
        self.csv_worker.data_ready.connect(self.plots.dispatch)
        self.csv_worker.data_ready.connect(self._on_sample)
        self.csv_worker.status_msg.connect(self.handle_worker_status)
        self.csv_worker.finished.connect(self.export_acquisition_finished)

        self.csv_worker.start()
        self._lock_export_selection(True)
        self._suspend_status_poll()
        self._update_transport()

    def export_acquisition_finished(self, filename):
        self.enable_lectura_signal.emit()
        self._resume_status_poll()
        self._lock_export_selection(False)
        self._update_trigger_controls()
        self._update_transport()
        if filename:
            styles.set_status_text(self.label_status, f"Saved CSV: {filename}", "success")
        else:
            self._finish_status("Export stopped")

    def start_streaming(self, fresh=True):
        """Stream the ticked signals.

        Exactly what is ticked, no more. The board used to send all five
        channels regardless and the checkboxes only chose what to *plot*, which
        was affordable when telemetry was five ADC counts. It is not any more:
        the six controller quantities are 32 bits each, and sending unwanted
        ones would cost sampling rate on the ones that are wanted.

        The price is that a plot window can only show signals in the running
        selection; :meth:`generate_plot` says so when it cannot.
        """
        if not self._connected() or self._is_acquiring():
            return

        names = self._checked_signals()
        if not names:
            styles.set_status_text(
                self.label_status, "Tick the signals to stream", "error")
            return

        self._worker_error = None
        self._active_signals = list(names)
        # Streaming does not clear the windows on resume, and does not conjure
        # one either: it runs continuously, so a window generated later simply
        # fills in from the live stream.
        if fresh:
            self.plots.begin(self._active_signals, open_default=False)
        else:
            self.plots.resume()

        self.stream_started = True
        self.streaming_worker = StreamingWorker(
            self.serial_object, telemetry.mask_of(names), self.ctrl)
        self.streaming_worker.data_ready.connect(self.plots.dispatch)
        self.streaming_worker.data_ready.connect(self._on_sample)
        self.streaming_worker.status_msg.connect(self.handle_worker_status)
        self.streaming_worker.finished.connect(self.streaming_finished)

        # Cleared here, on this thread, before the worker can run. See the
        # note in StreamingWorker.run.
        self.ctrl['break'] = False
        self.streaming_worker.start()
        # The interlock poll stays on the wire, unlike an export: what it costs
        # is a row of pixels, and what it buys is a control panel that is still
        # usable while the plots run. See STATUS_POLL_STREAM_MS.
        if self._status_timer.isActive():
            self._status_timer.setInterval(STATUS_POLL_STREAM_MS)
        self._update_transport()
        styles.set_status_text(self.label_status, "Streaming", "success")

    def streaming_finished(self):
        self.enable_lectura_signal.emit()
        # Cleared first: it is what _poll_interval reads, and this is the
        # moment the stream stops paying for its own slower cadence.
        self.stream_started = False
        # Nothing was suspended, so this is only the cadence going back to
        # idle -- with the immediate read that keeps the panel from waiting a
        # second for its first answer.
        self._resume_status_poll()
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
                self.serial_object.send_frame(Op.WRITE, Register.STREAM, 0)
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
