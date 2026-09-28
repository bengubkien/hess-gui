"""The electronic load: framing, both dialects, the controller, and the cards.

Every test that crosses the wire runs twice, once per dialect, because the
``load_port`` fixture is parametrised. That is the point of the negotiation --
either language may be what an IT8514B on the bench answers -- and it means a
change to one encoder cannot pass by riding on the other.
"""
import pytest

from gui.eload import framing
from gui.eload.commands import IT8514B, LoadMode
from gui.eload.controller import LoadController
from gui.eload.presets import PRESETS, LoadStep, Preset
from gui.eload.protocol import (BinaryDialect, ElectronicLoad, LoadError,
                                ScpiDialect, negotiate)
from gui.eload.virtual_load import (VIRTUAL_LOAD_ID, VirtualLoadPort,
                                    operating_point)


# ----------------------------------------------------------------------
# the binary frame
# ----------------------------------------------------------------------
def test_frame_is_always_26_bytes_and_checksummed():
    raw = framing.frame(framing.Command.MODE, bytes((LoadMode.CR.code,)))
    assert len(raw) == framing.FRAME_LEN
    assert raw[0] == framing.SYNC
    assert raw[-1] == framing.checksum(raw[:-1])
    assert raw[3] == LoadMode.CR.code


def test_frame_refuses_data_that_will_not_fit():
    with pytest.raises(ValueError):
        framing.frame(framing.Command.MODE, b"\x00" * (framing.DATA_LEN + 1))


@pytest.mark.parametrize("value,scale", [
    (5.0, framing.SCALE_AMP),
    (23.456, framing.SCALE_VOLT),
    (1200.0, framing.SCALE_WATT),
    (0.05, framing.SCALE_OHM),
])
def test_setpoints_survive_the_round_trip(value, scale):
    assert framing.decode(framing.encode(value, scale), scale) == \
        pytest.approx(value)


def test_encoding_rounds_rather_than_truncates():
    """A float a count low must not come back a count low.

    1.0 A arriving from a spin box as 0.99999999 is the ordinary case, and
    truncation would put 9999 on the wire instead of 10000 -- a load that then
    reported its setpoint back would appear to disagree with the GUI.
    """
    assert framing.encode(0.99999999, framing.SCALE_AMP) == \
        framing.encode(1.0, framing.SCALE_AMP)


def test_setpoint_larger_than_32_bits_is_refused():
    with pytest.raises(ValueError):
        framing.encode(1e9, framing.SCALE_AMP)


@pytest.mark.parametrize("corrupt,reason", [
    (lambda raw: raw[:-1], "length"),
    (lambda raw: bytes((0x55,)) + raw[1:], "sync"),
    (lambda raw: raw[:-1] + bytes(((raw[-1] + 1) & 0xFF,)), "checksum"),
])
def test_a_broken_reply_is_refused(corrupt, reason):
    raw = framing.frame(framing.Command.ACK, bytes((framing.STATUS_OK,)))
    with pytest.raises(ValueError):
        framing.parse(corrupt(raw))


def test_a_refusal_carries_its_reason():
    reply = framing.parse(framing.frame(framing.Command.ACK, b"\xa0"))
    assert not reply.ok
    assert "range" in reply.describe()


def test_a_data_reply_has_no_status_and_is_not_a_refusal():
    """A reading is an answer, not an acknowledgement.

    Worth pinning: ``ok`` is False for a bad status byte, and a data frame has
    no status byte at all. Treating its first payload byte as one would make
    every measurement whose voltage started with the wrong value look refused.
    """
    reply = framing.parse(framing.frame(framing.Command.READ_INPUT, b"\x00" * 12))
    assert reply.status is None
    assert reply.ok


# ----------------------------------------------------------------------
# negotiation
# ----------------------------------------------------------------------
def test_negotiation_finds_the_dialect_the_instrument_speaks(load_port):
    dialect, identity = negotiate(load_port)
    expected = ScpiDialect if load_port.dialect == "scpi" else BinaryDialect
    assert isinstance(dialect, expected)
    assert identity


def test_a_binary_load_greets_despite_the_scpi_attempt_in_front_of_it():
    """The SCPI hello leaves six bytes in the buffer; the frame after it wins.

    This is the failure the resynchronising parser exists for, and it is not
    hypothetical: SCPI is always tried first, so a binary instrument is always
    sent ``*IDN?`` before it is sent anything it understands.
    """
    port = VirtualLoadPort("binary")
    dialect, identity = negotiate(port)
    assert isinstance(dialect, BinaryDialect)
    assert identity == "8514B"


def test_a_port_with_nothing_on_it_is_refused():
    class Silent:
        is_open = True

        def write(self, data):
            return len(data)

        def read(self, size=1):
            return b""

        def read_until(self, terminator=b"\n", size=None):
            return b""

        def reset_input_buffer(self):
            pass

    with pytest.raises(LoadError):
        negotiate(Silent())


def test_text_that_is_not_an_identification_is_not_accepted():
    """``*IDN?`` returns four comma-separated fields or it is not an answer.

    An instrument that echoes, or half-parses and replies with an error, hands
    back bytes that decode fine. Requiring the comma is what stops those being
    taken as a name and the session continuing in the wrong language.
    """
    class Echoing:
        is_open = True

        def __init__(self):
            self._out = b""

        def write(self, data):
            self._out = data
            return len(data)

        def read(self, size=1):
            return b""

        def read_until(self, terminator=b"\n", size=None):
            out, self._out = self._out, b""
            return out

        def reset_input_buffer(self):
            pass

    assert ScpiDialect().greet(Echoing()) is None


# ----------------------------------------------------------------------
# the instrument
# ----------------------------------------------------------------------
def test_attaching_takes_the_front_panel_away(load, load_port):
    """Nothing is obeyed until remote is set, so attach() must set it."""
    assert load_port.remote is True


def test_mode_is_written_before_its_setpoint(load, load_port):
    """A setpoint lands in the register of the mode named with it.

    Written the other way round it lands in whichever mode the load was still
    in, which is silent: the instrument accepts both writes and ends up in the
    right mode holding the wrong number.
    """
    load_port.history.clear()
    load.apply(LoadMode.CP, 250.0)
    if load_port.dialect == "binary":
        commands = [command for command, _data in load_port.history]
        assert commands.index(framing.Command.MODE) < \
            commands.index(framing.Command.CP_POWER)
    else:
        lines = [line.split()[0] for line in load_port.history]
        assert lines.index(":SOUR:FUNC") < lines.index(":SOUR:POW")
    assert load_port.mode is LoadMode.CP
    assert load_port.setpoints[LoadMode.CP] == pytest.approx(250.0)


@pytest.mark.parametrize("mode,value", [
    (LoadMode.CC, 300.0),      # 240 A part
    (LoadMode.CV, 200.0),      # 120 V part
    (LoadMode.CP, 2000.0),     # 1200 W part
    (LoadMode.CR, 0.0),        # a load is not a short
])
def test_a_setpoint_past_the_plate_is_refused_before_it_is_sent(load, load_port,
                                                               mode, value):
    """The rating stops it here, not at the instrument.

    Both halves matter. The refusal names the limit, which a status byte would
    not, and nothing reaches the wire -- so a rejected number cannot leave the
    load in the new mode holding the old setpoint.
    """
    load_port.history.clear()
    with pytest.raises(LoadError) as excinfo:
        load.apply(mode, value)
    assert mode.label in str(excinfo.value)
    assert load_port.history == []
    assert load_port.mode is None


def test_a_setpoint_in_local_mode_is_acknowledged_and_dropped(load_port):
    """The trap this GUI must never fall into, pinned as instrument behaviour.

    A load that was never taken out of local takes a setpoint, answers "OK",
    and ignores it. Nothing on the wire says anything is wrong. The only
    defence is that attach() sets remote, which is why that has a test of its
    own -- this one is here so the synthetic instrument keeps modelling the
    hazard rather than quietly becoming forgiving.
    """
    dialect, _identity = negotiate(load_port)
    dialect.set_mode(load_port, LoadMode.CC)
    dialect.set_setpoint(load_port, LoadMode.CC, 5.0)
    assert load_port.mode is None
    assert load_port.setpoints[LoadMode.CC] == 0.0


def test_measurements_follow_the_setpoint(load, load_port):
    load.apply(LoadMode.CC, 5.0)
    load.set_input(True)
    reading = load.measure()
    expected = operating_point(LoadMode.CC, 5.0, True)
    for name in ("voltage", "current", "power"):
        assert reading[name] == pytest.approx(expected[name], abs=1e-3)


def test_an_open_input_draws_nothing_whatever_was_written(load):
    load.apply(LoadMode.CC, 20.0)
    reading = load.measure()
    assert reading["current"] == pytest.approx(0.0)
    assert reading["power"] == pytest.approx(0.0)


def test_closing_opens_the_input_and_hands_the_panel_back(load, load_port):
    """The one thing close() exists for, past closing the port.

    Disconnecting is giving up control. A load left armed after it is the
    state with nothing watching it, so this is asserted rather than trusted.
    """
    load.apply(LoadMode.CC, 10.0)
    load.set_input(True)
    assert load_port.input_on is True

    load.close()
    assert load_port.input_on is False
    assert load_port.remote is False
    assert load_port.is_open is False


def test_opening_a_port_that_answers_nothing_leaks_no_handle(monkeypatch):
    """A failed open() closes the port it opened.

    The instrument being absent is the ordinary case -- wrong port, wrong baud
    rate -- and a handle left open on it is a port nothing can ever use again
    without restarting the application.
    """
    opened = []

    class DeadPort:
        is_open = True

        def __init__(self, *args, **kwargs):
            opened.append(self)

        def write(self, data):
            return len(data)

        def read(self, size=1):
            return b""

        def read_until(self, terminator=b"\n", size=None):
            return b""

        def reset_input_buffer(self):
            pass

        def close(self):
            self.is_open = False

    monkeypatch.setattr("gui.eload.protocol.Serial", DeadPort)
    with pytest.raises(LoadError):
        ElectronicLoad.open("COM9", 9600)
    assert opened and all(not port.is_open for port in opened)


# ----------------------------------------------------------------------
# the controller
# ----------------------------------------------------------------------
@pytest.fixture
def controller(qtbot):
    """A controller on the synthetic load, torn down with its timers stopped."""
    ctrl = LoadController()
    assert ctrl.connect_to(VIRTUAL_LOAD_ID, "9600")
    yield ctrl
    ctrl.disconnect_load()


def _short(name="SHORT", seconds=0.01, values=(1.0, 4.0, 2.0)):
    """A preset that plays in milliseconds rather than in seconds."""
    return Preset(name=name, summary="test profile",
                  steps=tuple(LoadStep(seconds, LoadMode.CC, value)
                              for value in values))


def test_connecting_reports_the_instrument_it_found(qtbot):
    ctrl = LoadController()
    with qtbot.waitSignal(ctrl.link_changed) as blocker:
        assert ctrl.connect_to(VIRTUAL_LOAD_ID, "9600")
    assert blocker.args == [True]
    assert "IT8514B" in ctrl.load.identity
    ctrl.disconnect_load()


def test_connecting_to_a_port_with_nothing_on_it_says_so(qtbot):
    ctrl = LoadController()
    with qtbot.waitSignal(ctrl.status) as blocker:
        assert ctrl.connect_to("COM-nothing-here", "9600") is False
    assert blocker.args[1] == "error"
    assert ctrl.connected is False


def test_writing_with_no_load_connected_is_refused_not_ignored(qtbot):
    """The operator finds out from the status bar, not from nothing happening."""
    ctrl = LoadController()
    with qtbot.waitSignal(ctrl.status) as blocker:
        assert ctrl.apply(LoadMode.CC, 5.0) is False
    assert blocker.args[1] == "error"


def test_the_link_drops_after_three_silent_polls(controller, qtbot,
                                                 monkeypatch):
    """One timeout is a hiccup on USB-over-IP; three is an absence.

    Both halves are asserted. Dropping on the first would make a working bench
    look flaky, and never dropping would leave the card lit up over a dead
    instrument.

    This is the controller's half only -- it patches ``measure`` to raise, so
    it says nothing about whether a real dialect ever does. It did not, on
    SCPI, for exactly that reason; see
    ``test_a_silent_scpi_load_drops_the_link`` for the half this one misses.
    """
    def silent():
        raise LoadError("no reply from the load")

    monkeypatch.setattr(controller.load, "measure", silent)
    controller._read_measurement()
    controller._read_measurement()
    assert controller.connected is True

    with qtbot.waitSignal(controller.link_changed) as blocker:
        controller._read_measurement()
    assert blocker.args == [False]


def test_a_successful_poll_forgives_the_failures_before_it(controller,
                                                           monkeypatch):
    calls = {"n": 0}
    real = controller.load.measure

    def flaky():
        calls["n"] += 1
        if calls["n"] <= 2:
            raise LoadError("no reply from the load")
        return real()

    monkeypatch.setattr(controller.load, "measure", flaky)
    for _ in range(5):
        controller._read_measurement()
    assert controller.connected is True
    assert controller._poll_failures == 0


def test_a_preset_plays_every_step_in_order(controller, qtbot):
    seen = []
    controller.preset_step.connect(
        lambda index, total: seen.append(index) if index >= 0 else None)
    controller.set_input(True)
    controller.start_preset(_short())

    qtbot.waitUntil(lambda: controller.running_preset is None, timeout=3000)
    assert seen == [0, 1, 2]
    # The last step is still standing. A profile that ended is not a profile
    # that was undone: winding the setpoint back to zero on the way out would
    # be this code deciding what a finished test should leave behind.
    assert controller.load.setpoint == pytest.approx(2.0)


def test_starting_a_preset_with_the_input_open_says_so(controller, qtbot):
    """A dry run is legitimate; a dry run mistaken for a real one is not."""
    with qtbot.waitSignal(controller.status) as blocker:
        controller.start_preset(_short())
    assert "input open" in blocker.args[0]
    controller.stop_preset()


def test_stopping_a_preset_leaves_the_setpoint_and_the_input_alone(controller,
                                                                   qtbot):
    controller.set_input(True)
    controller.start_preset(_short(seconds=5.0))
    qtbot.waitUntil(lambda: controller.load.setpoint is not None, timeout=1000)

    controller.stop_preset()
    assert controller.running_preset is None
    assert controller.load.setpoint == pytest.approx(1.0)
    assert controller.input_on is True


def test_a_preset_stops_on_the_first_step_the_load_refuses(controller, qtbot,
                                                           monkeypatch):
    def refuse(_mode, _value):
        raise LoadError("the load refused the command: parameter out of range")

    monkeypatch.setattr(controller.load, "apply", refuse)
    # Every message, not the first: starting a preset says what it is doing
    # before the first step is written, and the refusal is what follows it.
    messages = []
    controller.status.connect(lambda text, level: messages.append((text, level)))
    controller.start_preset(_short())

    assert controller.running_preset is None
    assert messages[-1][1] == "error"
    assert "refused a step" in messages[-1][0]


def test_disconnecting_stops_a_running_preset_and_opens_the_input(controller,
                                                                  qtbot):
    port = controller.load._port
    controller.set_input(True)
    controller.start_preset(_short(seconds=5.0))
    qtbot.waitUntil(lambda: controller.running_preset is not None, timeout=1000)

    controller.disconnect_load()
    assert controller.running_preset is None
    assert controller.connected is False
    assert port.input_on is False


@pytest.mark.parametrize("preset", PRESETS, ids=lambda p: p.name)
def test_every_shipped_preset_is_playable(preset):
    """Steps are positive, setpoints are inside the plate, modes are real.

    A profile is a list of numbers that reaches a power instrument without
    anybody looking at it step by step, so the list is checked here instead.
    """
    assert preset.steps
    for step in preset.steps:
        assert step.seconds > 0
        low, high = step.mode.span(IT8514B)
        assert low <= step.value <= high
    assert preset.duration == pytest.approx(
        sum(step.seconds for step in preset.steps))


# ----------------------------------------------------------------------
# the cards, in the window
# ----------------------------------------------------------------------
def _connect_load(window):
    """Press CONNECT on the load card, having selected the test device."""
    combo = window.load_link.combo_ports
    combo.setCurrentIndex(combo.findData(VIRTUAL_LOAD_ID))
    window.load_link.btn_connect.click()
    return window.load_controller


def test_the_cards_land_in_the_columns_they_were_asked_for(main_window):
    """The link on the left under Connection, the controls on the far right."""
    assert main_window.left_column_layout.indexOf(main_window.load_link) >= 0
    assert main_window.left_column_layout.indexOf(main_window.frame_2) < \
        main_window.left_column_layout.indexOf(main_window.load_link)
    assert main_window.reference_column_layout.indexOf(
        main_window.load_panel) >= 0


def test_the_control_card_is_dead_until_a_load_answers(main_window):
    """A card that took a setpoint with nothing behind it would be collecting
    a number to throw away."""
    panel = main_window.load_panel
    for widget in (panel.btn_load, panel.btn_input, panel.spin_setpoint,
                   panel.pill_mode, panel.switch_source, panel.combo_preset):
        assert not widget.isEnabled()

    _connect_load(main_window)
    for widget in (panel.btn_load, panel.btn_input, panel.spin_setpoint,
                   panel.pill_mode, panel.switch_source, panel.combo_preset):
        assert widget.isEnabled()


def test_the_board_and_the_load_connect_independently(main_window):
    """Two instruments, two links. Neither card gates the other.

    Worth stating: they share a port list and a status bar, and it would be an
    easy thing to accidentally tie together.
    """
    _connect_load(main_window)
    assert main_window.load_controller.connected is True
    assert main_window.serial_object is None
    assert not main_window.btn_load_ref.isEnabled()


def test_moving_the_pill_re_ranges_the_value_box(main_window):
    _connect_load(main_window)
    panel = main_window.load_panel

    panel.pill_mode.set_index(0)              # CC
    panel._on_mode_changed(0)
    assert panel.spin_setpoint.maximum() == pytest.approx(IT8514B.current)
    assert panel.spin_setpoint.suffix().strip() == "A"

    panel.pill_mode.set_index(2)              # CP
    panel._on_mode_changed(2)
    assert panel.spin_setpoint.maximum() == pytest.approx(IT8514B.power)
    assert panel.spin_setpoint.suffix().strip() == "W"


def test_nothing_reaches_the_load_until_load_is_pressed(main_window):
    """The one behaviour the card was specified around.

    Moving the pill and typing a number are proposals. A spin box that wrote as
    it was typed would walk a 240 A load through every prefix of the number on
    its way to the one that was meant.
    """
    controller = _connect_load(main_window)
    panel = main_window.load_panel
    port = controller.load._port

    panel.pill_mode.set_index(0)
    panel._on_mode_changed(0)
    panel.spin_setpoint.setValue(7.5)
    assert port.mode is None
    assert port.setpoints[LoadMode.CC] == 0.0

    panel.btn_load.click()
    assert port.mode is LoadMode.CC
    assert port.setpoints[LoadMode.CC] == pytest.approx(7.5)


def test_loading_a_setpoint_never_arms_the_input(main_window):
    """A setpoint is a number. An armed input is current. Two presses."""
    controller = _connect_load(main_window)
    panel = main_window.load_panel
    panel.spin_setpoint.setValue(5.0)
    panel.btn_load.click()
    assert controller.input_on is False

    panel.btn_input.click()
    assert controller.input_on is True
    assert panel.btn_input.text() == "INPUT ON"
    assert panel.btn_input.property("armed") is True

    panel.btn_input.click()
    assert controller.input_on is False
    assert panel.btn_input.property("armed") is False


def test_the_switch_swaps_the_page_and_the_button_follows(main_window):
    _connect_load(main_window)
    panel = main_window.load_panel

    assert panel.pages.currentIndex() == 0
    assert panel.btn_load.text() == "LOAD"

    panel.switch_source.setChecked(True)
    assert panel.pages.currentIndex() == 1

    panel.combo_preset.setCurrentIndex(0)
    panel.btn_load.click()
    assert main_window.load_controller.running_preset is not None
    assert panel.btn_load.text() == "STOP"
    # Locked for the duration: changing either mid-test would leave the card
    # describing a profile that is not the one playing.
    assert not panel.combo_preset.isEnabled()
    assert not panel.switch_source.isEnabled()

    panel.btn_load.click()
    assert main_window.load_controller.running_preset is None
    assert panel.btn_load.text() == "LOAD"
    assert panel.combo_preset.isEnabled()


def test_flipping_back_to_manual_stops_a_running_preset(main_window, qtbot):
    """A preset playing under a MANUAL page showing a different setpoint would
    be the card lying about what the instrument is doing."""
    controller = _connect_load(main_window)
    panel = main_window.load_panel
    panel.switch_source.setChecked(True)
    panel.btn_load.click()
    assert controller.running_preset is not None

    panel.switch_source.setChecked(False)
    assert controller.running_preset is None
    assert panel.pages.currentIndex() == 0


def test_a_provisional_preset_says_so_in_the_card(main_window):
    """US06 runs a stand-in, and the card must not let that pass for the
    standard cycle."""
    _connect_load(main_window)
    panel = main_window.load_panel
    index = panel.combo_preset.findText("US06")
    panel.combo_preset.setCurrentIndex(index)
    assert "PLACEHOLDER" in panel.label_preset_note.text()

    panel.combo_preset.setCurrentIndex(panel.combo_preset.findText("STEP"))
    assert "PLACEHOLDER" not in panel.label_preset_note.text()


def test_the_readouts_show_the_instrument_and_blank_when_it_goes(main_window):
    controller = _connect_load(main_window)
    panel = main_window.load_panel
    panel.spin_setpoint.setValue(5.0)
    panel.btn_load.click()
    panel.btn_input.click()
    controller._read_measurement()

    assert float(panel._readouts["current"].text()) == pytest.approx(5.0,
                                                                     abs=1e-3)
    assert float(panel._readouts["voltage"].text()) > 0.0

    main_window.load_link.btn_disconnect.click()
    for value in panel._readouts.values():
        assert value.text() == "--"


def test_disconnecting_from_the_card_opens_the_input(main_window):
    controller = _connect_load(main_window)
    port = controller.load._port
    main_window.load_panel.btn_input.click()
    assert port.input_on is True

    main_window.load_link.btn_disconnect.click()
    assert port.input_on is False
    assert controller.connected is False


def test_closing_the_window_opens_the_input(main_window):
    """The worst version of an armed load is one with no window left to say so."""
    controller = _connect_load(main_window)
    port = controller.load._port
    main_window.load_panel.btn_input.click()
    assert port.input_on is True

    main_window.close()
    assert port.input_on is False


def test_the_load_card_reports_into_the_window_status_bar(main_window):
    _connect_load(main_window)
    assert "Electronic load" in main_window.label_status.text()
    assert main_window.label_status.property("level") == "success"


def test_both_themes_reach_the_hand_painted_controls(main_window):
    """The switch and the pill paint themselves, so a theme change has to be
    handed to them explicitly or they stay the colour they were built with."""
    panel = main_window.load_panel
    main_window.theme.toggle()
    assert panel.switch_source._palette is main_window.theme.current()
    assert panel.pill_mode._palette is main_window.theme.current()
    main_window.theme.toggle()
    assert panel.switch_source._palette is main_window.theme.current()


def test_disconnecting_when_nothing_was_open_says_nothing(qtbot):
    """Called on window close and ahead of every connect, so it must be quiet.

    A message about an instrument that was never there is worse than no
    message: the status bar is shared with the board, and this would overwrite
    whatever the board had just said.
    """
    ctrl = LoadController()
    messages = []
    ctrl.status.connect(lambda text, level: messages.append(text))
    ctrl.disconnect_load()
    assert messages == []


# ----------------------------------------------------------------------
# SCPI has no acknowledgement of its own, so it has to be asked for one
# ----------------------------------------------------------------------
class SilentAfterGreeting(VirtualLoadPort):
    """Greets normally, then stops answering. An unplugged instrument."""

    def go_quiet(self):
        self.write = lambda data: len(data)


class NoErrorQueue(VirtualLoadPort):
    """Firmware that answers everything except ``:SYST:ERR?``."""

    def _answer_scpi(self, line):
        if line.upper().lstrip(":").startswith("SYST:ERR"):
            return
        super()._answer_scpi(line)


class Gibberish(VirtualLoadPort):
    """Answers the power query with something that is not a number."""

    def _answer_scpi(self, line):
        if line.upper().lstrip(":").startswith("MEAS:POW"):
            self._reply_line("----")
            return
        super()._answer_scpi(line)


def test_a_silent_scpi_load_drops_the_link(qtbot, monkeypatch):
    """The regression test for the bug this section exists because of.

    ``ScpiDialect.measure`` used to swallow a timed-out read and return None
    for every quantity, which is not an exception -- so the controller's
    three-strikes counter never moved, and the card stayed lit and enabled over
    an instrument that had been unplugged. Nothing caught it, because the
    controller-level test monkeypatches ``measure`` to raise and therefore only
    ever exercised the binary-shaped failure.

    So this one silences a real port and drives the real dialect.
    """
    port = SilentAfterGreeting("scpi")
    monkeypatch.setattr("gui.eload.controller.VirtualLoadPort",
                        lambda *a, **k: port)
    ctrl = LoadController()
    assert ctrl.connect_to(VIRTUAL_LOAD_ID, "9600")

    port.go_quiet()
    ctrl._read_measurement()
    ctrl._read_measurement()
    assert ctrl._poll_failures == 2
    assert ctrl.connected is True

    ctrl._read_measurement()
    assert ctrl.connected is False


def test_a_refused_scpi_setpoint_is_not_reported_as_success():
    """A SCPI write is answered with silence whether it worked or not.

    Without asking the error queue, "the load took 5000 A" and "the load
    refused 5000 A" are the same event, and the status bar would have shown the
    success. The value is sent straight to the dialect because
    :meth:`ElectronicLoad.apply` would have caught this against the plate
    first -- what is under test is the layer behind that guard.
    """
    port = VirtualLoadPort("scpi")
    dialect = ScpiDialect()
    dialect.greet(port)
    dialect.set_remote(port, True)

    with pytest.raises(LoadError) as excinfo:
        dialect.set_setpoint(port, LoadMode.CC, 5000.0)
    assert "out of range" in str(excinfo.value).lower()
    assert port.setpoints[LoadMode.CC] == 0.0


def test_a_firmware_without_an_error_queue_is_still_usable():
    """Checking is switched off rather than failing every command.

    Not every ITECH firmware implements ``:SYST:ERR?``. Holding commands
    against a question the instrument cannot answer would make a working load
    refuse everything, which is a worse failure than the one the check exists
    to catch.
    """
    port = NoErrorQueue("scpi")
    dialect = ScpiDialect()
    assert dialect.greet(port)
    assert dialect.checks_errors is False

    dialect.set_remote(port, True)
    dialect.set_setpoint(port, LoadMode.CC, 5.0)
    assert port.setpoints[LoadMode.CC] == pytest.approx(5.0)


def test_faults_left_by_somebody_else_are_cleared_at_connect():
    """Otherwise the first command this GUI sends is blamed for them."""
    port = VirtualLoadPort("scpi")
    port.errors.extend(['-222,"Data out of range"', '-113,"Undefined header"'])

    dialect = ScpiDialect()
    assert dialect.greet(port)
    assert dialect.checks_errors is True
    assert not port.errors

    dialect.set_remote(port, True)
    dialect.set_setpoint(port, LoadMode.CC, 5.0)      # must not raise


def test_a_fumbled_reading_blanks_one_cell_but_keeps_the_link():
    """Silence and nonsense are different, and must stay different.

    An unreadable answer means the instrument is there and said something
    unusable -- one cell goes blank. No answer at all means it is gone. Folding
    the two together in either direction is a bug: one way the card lies about
    a dead link, the other way a single garbled reading tears down a working
    one.
    """
    port = Gibberish("scpi")
    dialect, _identity = negotiate(port)
    reading = dialect.measure(port)

    assert reading["power"] is None
    assert reading["voltage"] is not None
    assert reading["current"] is not None


# ----------------------------------------------------------------------
# opening a real port by the name the list shows
# ----------------------------------------------------------------------
@pytest.mark.parametrize("system,listed,opened", [
    ("Linux", "ttyUSB0", "/dev/ttyUSB0"),
    ("Linux", "/dev/ttyUSB0", "/dev/ttyUSB0"),
    ("Windows", "COM3", "COM3"),
])
def test_the_load_opens_the_device_path_not_the_bare_name(qtbot, monkeypatch,
                                                          system, listed,
                                                          opened):
    """The list says ``ttyUSB0``; pyserial on Linux needs ``/dev/ttyUSB0``.

    Handing it the bare name makes it look for a file called ttyUSB0 in the
    working directory, which fails with "[Errno 2] could not open port". The
    board's card always added the prefix and the load's did not, so the load
    connected on Windows and on no Linux machine at all.
    """
    monkeypatch.setattr("gui.serial_protocol.ports.platform.system",
                        lambda: system)
    seen = []

    def fake_open(path, baudrate, rating=IT8514B):
        seen.append(path)
        raise LoadError("stop here")

    monkeypatch.setattr(ElectronicLoad, "open", staticmethod(fake_open))
    LoadController().connect_to(listed, "9600")
    assert seen == [opened]
