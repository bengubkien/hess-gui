"""The electronic load: framing, both dialects, the controller, and the bench.

Every test that crosses the wire runs twice, once per dialect, because the
``load_port`` fixture is parametrised. That is the point of the negotiation --
either language may be what an IT8514B on the bench answers -- and it means a
change to one encoder cannot pass by riding on the other.
"""
import time

import pytest

from gui import bench as bench_module
from gui.bench import EventLoop
from gui.eload import controller as controller_module
from gui.eload import framing
from gui.eload.commands import IT8514B, LoadMode
from gui.eload.controller import LoadController
from gui.eload.presets import BY_NAME as PRESET_BY_NAME
from gui.eload.presets import PRESETS, LoadStep, Preset
from gui.eload.protocol import (BinaryDialect, ElectronicLoad, LoadError,
                                ScpiDialect, negotiate)
from gui.eload.virtual_load import (VIRTUAL_LOAD_ID, VirtualLoadPort,
                                    operating_point)

from helpers import connect_virtual, refused, view, wait_until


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
class Driven:
    """A :class:`LoadController` driven from the test thread.

    The controller's methods and its timers share one thread -- the bench's
    loop -- and need no locks because of it. So every call made here is
    forwarded to that thread, and what the controller reports is kept for the
    test to read. Plain attributes (``reading``, ``step_index``...) are read
    directly.
    """

    def __init__(self, loop):
        self._loop = loop
        #: The status bar's history, as ``(text, level)``.
        self.messages = []
        #: ``step_index`` at the moment of each change, in order.
        self.changes = []
        self.controller = LoadController(
            loop, lambda: self.changes.append(self.controller.step_index),
            lambda text, level: self.messages.append((text, level)))

    def __getattr__(self, name):
        attribute = getattr(self.controller, name)
        if not callable(attribute):
            return attribute
        return lambda *args: self._loop.call(attribute, *args)


@pytest.fixture
def loop():
    event_loop = EventLoop()
    yield event_loop
    event_loop.close()


@pytest.fixture
def driven(loop):
    """A controller with nothing connected, and the loop it runs on."""
    return Driven(loop)


@pytest.fixture
def controller(driven, monkeypatch):
    """A controller on the synthetic load, torn down with its timers stopped.

    The measurement poll is pushed out of reach: these tests call it by hand to
    count failures, and a real one landing between two of those would be a
    failure nobody counted.
    """
    monkeypatch.setattr(controller_module, "POLL_S", 3600)
    assert driven.connect_to(VIRTUAL_LOAD_ID, "9600")
    yield driven
    driven.disconnect_load()


def _short(name="SHORT", seconds=0.01, values=(1.0, 4.0, 2.0)):
    """A preset that plays in milliseconds rather than in seconds."""
    return Preset(name=name, summary="test profile",
                  steps=tuple(LoadStep(seconds, LoadMode.CC, value)
                              for value in values))


def test_connecting_reports_the_instrument_it_found(driven):
    assert driven.connect_to(VIRTUAL_LOAD_ID, "9600")
    assert driven.connected
    assert "IT8514B" in driven.load.identity
    assert driven.changes, "nothing told the bench to redraw"
    driven.disconnect_load()


def test_connecting_to_a_port_with_nothing_on_it_says_so(driven):
    assert driven.connect_to("COM-nothing-here", "9600") is False
    assert driven.messages[-1][1] == "error"
    assert driven.connected is False


def test_writing_with_no_load_connected_is_refused_not_ignored(driven):
    """The operator finds out from the status bar, not from nothing happening."""
    assert driven.apply(LoadMode.CC, 5.0) is False
    assert driven.messages[-1][1] == "error"


def test_the_link_drops_after_three_silent_polls(controller, monkeypatch):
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

    seen = len(controller.changes)
    controller._read_measurement()
    assert controller.connected is False
    assert len(controller.changes) > seen, "the bench was never told"
    assert any("stopped answering" in text for text, _ in controller.messages)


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


def test_the_poll_runs_on_its_own_and_gives_up_on_a_dead_link(driven,
                                                              monkeypatch):
    """The timer, not the handler called by hand: that it is armed at all, and
    that it keeps going until the link is gone."""
    monkeypatch.setattr(controller_module, "POLL_S", 0.02)
    assert driven.connect_to(VIRTUAL_LOAD_ID, "9600")
    driven.apply(LoadMode.CC, 5.0)
    driven.set_input(True)

    wait_until(lambda: driven.reading
               and driven.reading["current"] == pytest.approx(5.0, abs=1e-3))

    def silent():
        raise LoadError("no reply from the load")

    monkeypatch.setattr(driven.load, "measure", silent)
    wait_until(lambda: not driven.connected)
    assert driven.reading is None


def test_a_preset_plays_every_step_in_order(controller):
    controller.set_input(True)
    controller.start_preset(_short())

    wait_until(lambda: controller.running_preset is None)
    assert [index for index in controller.changes if index >= 0] == [0, 1, 2]
    # The last step is still standing. A profile that ended is not a profile
    # that was undone: winding the setpoint back to zero on the way out would
    # be this code deciding what a finished test should leave behind.
    assert controller.load.setpoint == pytest.approx(2.0)


def test_starting_a_preset_with_the_input_open_says_so(controller):
    """A dry run is legitimate; a dry run mistaken for a real one is not."""
    controller.start_preset(_short())
    assert any("input open" in text for text, _ in controller.messages)
    controller.stop_preset()


def test_stopping_a_preset_leaves_the_setpoint_and_the_input_alone(controller):
    controller.set_input(True)
    controller.start_preset(_short(seconds=5.0))

    controller.stop_preset()
    assert controller.running_preset is None
    assert controller.load.setpoint == pytest.approx(1.0)
    assert controller.input_on is True


def test_a_preset_stops_on_the_first_step_the_load_refuses(controller,
                                                           monkeypatch):
    def refuse(_mode, _value):
        raise LoadError("the load refused the command: parameter out of range")

    monkeypatch.setattr(controller.load, "apply", refuse)
    controller.start_preset(_short())

    assert controller.running_preset is None
    # The last message, not the first: starting a preset says what it is doing
    # before the first step is written, and the refusal is what follows it.
    text, level = controller.messages[-1]
    assert level == "error"
    assert "refused a step" in text


def test_disconnecting_stops_a_running_preset_and_opens_the_input(controller):
    port = controller.load._port
    controller.set_input(True)
    controller.start_preset(_short(seconds=5.0))
    assert controller.running_preset is not None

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


def test_disconnecting_when_nothing_was_open_says_nothing(driven):
    """Called on shutdown and ahead of every connect, so it must be quiet.

    A message about an instrument that was never there is worse than no
    message: the status bar is shared with the board, and this would overwrite
    whatever the board had just said.
    """
    driven.disconnect_load()
    assert driven.messages == []


# ----------------------------------------------------------------------
# the load, through the bench
# ----------------------------------------------------------------------
# Nothing here trusts the page to have greyed a control out. A load is a power
# instrument: what reaches it is decided by the bench, and each of these says
# what the bench does with a command it should not obey.
def connect_load(bench):
    """Connect the load, having chosen the synthetic instrument."""
    bench.command("load_connect", {"port": VIRTUAL_LOAD_ID})
    return bench.load


def test_the_load_refuses_everything_until_a_load_answers(bench):
    """A card that took a setpoint with nothing behind it would be collecting
    a number to throw away. The page greys it out; the bench says no."""
    for name, args in (("load_apply", {"mode": "CC", "value": 5.0}),
                       ("load_input", {"on": True}),
                       ("load_preset", {"name": "STEP"})):
        bench.loop.call(setattr, bench, "status", ("", "info"))
        bench.command(name, args)
        assert bench.status[1] == "error", name
        assert "No electronic load connected" in bench.status[0], name
    refused(bench, "load_connect", {"port": ""})

    connect_load(bench)
    bench.command("load_apply", {"mode": "CC", "value": 5.0})
    assert bench.status[1] == "success"


def test_the_board_and_the_load_connect_independently(bench):
    """Two instruments, two links. Neither gates the other.

    Worth stating: they share a port list and a status bar, and it would be an
    easy thing to accidentally tie together.
    """
    connect_load(bench)
    state = view(bench)
    assert state["load"]["connected"] and not state["board"]["connected"]
    assert bench.port is None
    refused(bench, "load_reference", {"channel": "v_bus", "value": 24.0})

    bench.command("load_disconnect")
    connect_virtual(bench)
    assert view(bench)["board"]["connected"]
    assert not bench.load.connected


def test_nothing_reaches_the_load_until_load_is_applied(bench):
    """The one behaviour the card was specified around.

    Choosing a source, or a mode, and typing a number are proposals. A box that
    wrote as it was typed would walk a 240 A load through every prefix of the
    number on its way to the one that was meant. Only ``load_apply`` writes.
    """
    controller = connect_load(bench)
    port = controller.load._port

    for source in ("preset", "manual"):
        bench.command("load_source", {"source": source})
    assert port.mode is None
    assert port.setpoints[LoadMode.CC] == 0.0

    bench.command("load_apply", {"mode": "CC", "value": 7.5})
    assert port.mode is LoadMode.CC
    assert port.setpoints[LoadMode.CC] == pytest.approx(7.5)


def test_loading_a_setpoint_never_arms_the_input(bench):
    """A setpoint is a number. An armed input is current. Two presses."""
    controller = connect_load(bench)
    bench.command("load_apply", {"mode": "CC", "value": 5.0})
    assert controller.input_on is False

    bench.command("load_input", {"on": True})
    assert controller.input_on is True
    assert view(bench)["load"]["input_on"] is True

    bench.command("load_input", {"on": False})
    assert controller.input_on is False
    assert view(bench)["load"]["input_on"] is False


def test_a_preset_runs_and_stops_from_the_bench(bench):
    controller = connect_load(bench)
    bench.command("load_source", {"source": "preset"})
    bench.command("load_preset", {"name": "STEP"})

    state = view(bench)["load"]
    assert state["source"] == "preset"
    assert controller.running_preset is PRESET_BY_NAME["STEP"]
    assert state["preset"]["name"] == "STEP"
    assert state["preset"]["index"] == 0
    assert state["preset"]["total"] == len(PRESET_BY_NAME["STEP"].steps)

    bench.command("load_stop")
    assert controller.running_preset is None
    assert view(bench)["load"]["preset"] is None


def test_flipping_back_to_manual_stops_a_running_preset(bench):
    """A preset playing under a MANUAL page showing a different setpoint would
    be the card lying about what the instrument is doing."""
    controller = connect_load(bench)
    bench.command("load_source", {"source": "preset"})
    bench.command("load_preset", {"name": "STEP"})
    assert controller.running_preset is not None

    bench.command("load_source", {"source": "manual"})
    assert controller.running_preset is None
    assert view(bench)["load"]["source"] == "manual"
    refused(bench, "load_source", {"source": "nonsense"})


def test_a_provisional_preset_says_so_to_the_browser():
    """US06 runs a stand-in, and the card must not let that pass for the
    standard cycle."""
    texts = {preset["name"]: preset["text"]
             for preset in bench_module.meta()["load"]["presets"]}
    assert "PLACEHOLDER" in texts["US06"]
    assert "PLACEHOLDER" not in texts["STEP"]


def test_the_readouts_show_the_instrument_and_blank_when_it_goes(bench):
    controller = connect_load(bench)
    bench.command("load_apply", {"mode": "CC", "value": 5.0})
    bench.command("load_input", {"on": True})
    bench.loop.call(controller._read_measurement)

    reading = view(bench)["load"]["reading"]
    assert reading["current"] == pytest.approx(5.0, abs=1e-3)
    assert reading["voltage"] > 0.0

    bench.command("load_disconnect")
    assert view(bench)["load"]["reading"] is None


def test_disconnecting_the_load_opens_the_input(bench):
    controller = connect_load(bench)
    port = controller.load._port
    bench.command("load_input", {"on": True})
    assert port.input_on is True

    bench.command("load_disconnect")
    assert port.input_on is False
    assert controller.connected is False


def test_closing_the_bench_opens_the_input(bench):
    """The worst version of an armed load is one with no interface left to say
    so."""
    controller = connect_load(bench)
    port = controller.load._port
    bench.command("load_input", {"on": True})
    assert port.input_on is True

    bench.close()
    assert port.input_on is False


def test_the_load_reports_into_the_bench_status_bar(bench):
    connect_load(bench)
    assert "Electronic load" in bench.status[0]
    assert bench.status[1] == "success"


# ----------------------------------------------------------------------
# nobody watching
# ----------------------------------------------------------------------
def arm_load_and_run_a_preset(bench):
    """The state worth guarding: input armed, a long profile playing."""
    controller = connect_load(bench)
    bench.command("load_input", {"on": True})
    bench.loop.call(controller.start_preset, _short(seconds=5.0))
    assert controller.input_on and controller.running_preset is not None
    return controller


def test_a_bench_nobody_is_watching_opens_the_load_input(bench, monkeypatch):
    """The same reasoning as closing the window of the desktop interface.

    A load left sinking current after the page that armed it has gone is the
    worst version of that state, because nothing on any screen says so. A
    reload reconnects within the grace period; a closed laptop lid does not.
    """
    monkeypatch.setattr(bench_module, "VIEWER_GRACE_S", 0.2)
    controller = arm_load_and_run_a_preset(bench)

    bench.viewer_joined()
    bench.viewer_left()

    wait_until(lambda: "No browser connected" in bench.status[0])
    assert bench.status[1] == "error"
    assert controller.input_on is False
    assert controller.running_preset is None
    assert controller.connected, "only the current stops, not the link"


def test_a_reload_within_the_grace_period_changes_nothing(bench, monkeypatch):
    monkeypatch.setattr(bench_module, "VIEWER_GRACE_S", 0.2)
    controller = arm_load_and_run_a_preset(bench)

    bench.viewer_joined()
    bench.viewer_left()
    bench.viewer_joined()                    # the page came back
    time.sleep(0.5)                          # well past the grace period
    bench.loop.call(lambda: None)            # and everything queued has run

    assert controller.input_on is True
    assert controller.running_preset is not None
    assert "No browser connected" not in bench.status[0]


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


def test_a_silent_scpi_load_drops_the_link(driven, monkeypatch):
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
    monkeypatch.setattr(controller_module, "POLL_S", 3600)
    assert driven.connect_to(VIRTUAL_LOAD_ID, "9600")

    port.go_quiet()
    driven._read_measurement()
    driven._read_measurement()
    assert driven._poll_failures == 2
    assert driven.connected is True

    driven._read_measurement()
    assert driven.connected is False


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
