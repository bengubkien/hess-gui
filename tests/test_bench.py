"""The bench: the control panel's rules, the capture and the status poll.

These drive :meth:`Bench.command` the way the browser's requests do, against the
synthetic board. Most of the rules here used to be enforced by greying a widget
out. They are enforced by the bench now, so each interlock is checked twice: the
view says the control is dead *and* the command is refused -- a stale tab, a
second tab or a script posting by hand must not get round it.
"""
import time

import pytest

from gui import bench as bench_module
from gui.bench import _ROWS, GAIN_MAX
from gui.serial_protocol import telemetry
from gui.serial_protocol.commands import (RECOMMENDED_GAINS, BoardStatus,
                                          ControlFlag)
from gui.serial_protocol.framing import (Op, Register, Response, Status,
                                         from_gain, to_gain)
from gui.serial_protocol.virtual_port import (DEFAULT_REFS, GAIN_REGISTERS,
                                              VIRTUAL_PORT_ID, VirtualHessPort)

from helpers import connect_virtual, refused, samples, view, wait_until

#: The boxes gated on ADAPTIVE_LAW_BUILT rather than on connecting.
ADAPTIVE_FLAGS = (ControlFlag.ADAPTIVE_SC, ControlFlag.ADAPTIVE_BAT)

#: The boxes the interlock takes away while a converter is switching.
LOCKED_FLAGS = (ControlFlag.DECOUPLING,)

#: Gated on something else being selected first, not on connecting. Converter
#: 1's surface needs converter 2's; the decoupling needs both cross surfaces;
#: the adaptive law needs the decoupling.
DEPENDENT_FLAGS = (ControlFlag.CROSS_SURFACE_BAT, ControlFlag.DECOUPLING,
                   ControlFlag.ADAPTIVE_SC, ControlFlag.ADAPTIVE_BAT)

#: Every signal there is, in the order the telemetry table lists them.
ALL_SIGNALS = [signal.name for signal in telemetry.CANONICAL]


# ----------------------------------------------------------------------
# what the tests below read and do
# ----------------------------------------------------------------------
def flags(bench) -> dict:
    """Each checkbox as the browser is told to draw it, by flag name."""
    return view(bench)["control"]["flags"]


def flag_view(bench, flag) -> dict:
    return flags(bench)[flag.name]


def enabled_flags(bench) -> set:
    """Configuration flags whose box is currently clickable."""
    return {ControlFlag[name] for name, box in flags(bench).items()
            if box["enabled"]}


def set_flag(bench, flag, on=True):
    bench.command("set_flag", {"flag": flag.name, "on": on})


def set_arch(bench, index):
    bench.command("set_arch", {"index": index})


def select_cross_surfaces(bench):
    """Tick both cross-surface boxes, which is what the decoupling needs.

    In this order and not the other: converter 1's box stays dead until
    converter 2's is ticked, so asking for it first would be refused.
    """
    for flag in (ControlFlag.CROSS_SURFACE_SC, ControlFlag.CROSS_SURFACE_BAT):
        set_flag(bench, flag)


def panel_state(bench):
    """Everything a refused control command has to leave exactly as it was:
    the panel, what the board confirmed, and what the board actually holds."""
    return bench.loop.call(lambda: (bench.arch, frozenset(bench.ticks),
                                    bench.board_config,
                                    bench.port.control_config))


def throw_switches(bench, status):
    """Move the PWM enables on the synthetic board, then wait for the bench to
    notice.

    Driven through the real poll rather than by calling the handler, because
    what is being checked is that a switch moved on the board reaches the
    panel at all -- nothing announces it, so if the poll is not running the
    interlock silently never engages.
    """
    bench.port.pwm_enable = status
    wait_until(lambda: bench.loop.call(lambda: bench.board_status) == status)


def gains(bench) -> dict:
    return view(bench)["control"]["gains"]


def gain_values(bench) -> dict:
    """The four numbers in the boxes, as the browser would send them back."""
    return {key: box["value"] for key, box in gains(bench).items()}


def tick(bench, kind, names, on=True):
    for name in names:
        bench.command("select", {"kind": kind, "name": name, "on": on})


def capture_view(bench) -> dict:
    return view(bench)["capture"]


def test_normal_connect_synchronizes_identity_references_and_configuration(
    bench
):
    connect_virtual(bench)
    state = view(bench)

    assert bench.board_config == 0
    assert state["refs"] == pytest.approx(DEFAULT_REFS)
    # Every bit the firmware acts on and that is legal right now. The
    # adaptive pair is out because it needs the decoupling; the decoupling is
    # out because it needs both cross surfaces; converter 1's surface is out
    # because it needs converter 2's.
    assert enabled_flags(bench) == (
        set(_ROWS) - set(ADAPTIVE_FLAGS) - set(DEPENDENT_FLAGS))
    assert state["control"]["arch_enabled"]
    assert "Connected to: Virtual device" in bench.status[0]

    port = bench.port
    bench.command("disconnect")
    assert not port.is_open
    assert bench.board_status is None
    assert bench.port is None
    assert not view(bench)["board"]["connected"]


def test_connecting_adopts_the_boards_configuration_and_writes_nothing(
    bench, monkeypatch
):
    """The panel follows the board, not the other way round.

    Pushing the panel's defaults the moment an interface connects would open
    both cascades on a board that was already running. So the boxes take the
    board's configuration word -- architecture included -- and the next change
    is made against that. Nothing at all is written on the way in.
    """
    running = int(ControlFlag.CONTROLLER_STC | ControlFlag.CROSS_SURFACE_SC
                  | ControlFlag.CROSS_SURFACE_BAT | ControlFlag.DECOUPLING
                  | ControlFlag.FEEDFORWARD)
    writes = []

    def board_already_running():
        port = VirtualHessPort()
        port.control_config = running
        original = port._apply

        def spy(op, address, value):
            if op == Op.WRITE:
                writes.append(address)
            return original(op, address, value)

        port._apply = spy
        return port

    monkeypatch.setattr(bench_module, "VirtualHessPort", board_already_running)
    connect_virtual(bench)

    state = view(bench)["control"]
    assert bench.arch == 1 and bench.board_config == running
    assert {name for name, box in state["flags"].items() if box["checked"]} == {
        "CROSS_SURFACE_SC", "CROSS_SURFACE_BAT", "DECOUPLING", "FEEDFORWARD"}
    assert "mismatch" not in {chip["state"] for chip in state["chips"]}
    assert writes == []
    assert bench.port.control_config == running


def test_the_adaptive_law_needs_the_whole_chain_beneath_it(bench):
    """Cross surfaces, then decoupling, then the law. In that order.

    Not house style: the adaptation constants are the published work's, sized
    for the decoupled plant. Undecoupled, lambda starts about eight thousand
    times above what this loop can take. So the box stays shut until the thing
    it depends on is actually selected.
    """
    connect_virtual(bench)
    set_arch(bench, 1)

    assert not flag_view(bench, ControlFlag.ADAPTIVE_SC)["enabled"]
    assert "decoupling first" in flag_view(bench, ControlFlag.ADAPTIVE_SC)["tip"]

    select_cross_surfaces(bench)
    # Surfaces alone are not enough -- and the bench says so, whatever the
    # browser was drawing.
    assert not flag_view(bench, ControlFlag.ADAPTIVE_SC)["enabled"]
    before = panel_state(bench)
    assert "decoupling first" in refused(
        bench, "set_flag", {"flag": "ADAPTIVE_SC", "on": True})
    assert panel_state(bench) == before

    set_flag(bench, ControlFlag.DECOUPLING)
    law = flag_view(bench, ControlFlag.ADAPTIVE_SC)
    assert law["enabled"]
    assert law["tip"] == _ROWS[ControlFlag.ADAPTIVE_SC][3]

    set_flag(bench, ControlFlag.ADAPTIVE_SC)
    assert bench.board_config & int(ControlFlag.ADAPTIVE_SC)


def test_dropping_the_decoupling_drops_the_adaptive_law_with_it(bench):
    """The whole chain unwinds in one pass, not one link per click.

    Turning a cross surface off has to take the decoupling *and* the law with
    it in the same configuration word. Doing it in two steps would put a word
    on the wire that still carried a law whose gains only make sense decoupled.
    """
    connect_virtual(bench)
    set_arch(bench, 1)
    select_cross_surfaces(bench)
    set_flag(bench, ControlFlag.DECOUPLING)
    set_flag(bench, ControlFlag.ADAPTIVE_SC)
    assert bench.board_config & int(ControlFlag.ADAPTIVE_SC)

    set_flag(bench, ControlFlag.CROSS_SURFACE_SC, False)

    sent = bench.port.control_config
    assert not sent & int(ControlFlag.DECOUPLING)
    assert not sent & int(ControlFlag.ADAPTIVE_SC)
    assert not flag_view(bench, ControlFlag.ADAPTIVE_SC)["checked"]


def test_the_law_takes_the_gain_boxes_and_keeps_them_updated(bench):
    """While the law owns a gain the box is a readout, not an input.

    It stays legible rather than going blank: watching lambda climb and settle
    is the only part of the adaptation visible from outside, and it is the
    figure from the paper. But it must not be editable, because the law
    rewrites it every loop tick and anything typed would be gone. The bench
    enforces that too: LOAD skips a gain the law owns instead of writing the
    law's own output back over the setpoint it is ignoring.

    Only the converter whose law is on. The other one is still the operator's.
    """
    connect_virtual(bench)
    set_arch(bench, 1)
    select_cross_surfaces(bench)
    set_flag(bench, ControlFlag.DECOUPLING)
    set_flag(bench, ControlFlag.ADAPTIVE_SC)

    owned, theirs = gains(bench)["LAMBDA_SC"], gains(bench)["LAMBDA_BAT"]
    assert owned["adaptive"] and not owned["enabled"]
    assert not theirs["adaptive"] and theirs["enabled"]
    assert "adaptive law is driving" in owned["tip"]

    # The board's gain moves on its own; the box follows it.
    port = bench.port
    port.live_gains[Register.LAMBDA_SC_LIVE] = to_gain(3.5)
    wait_until(lambda: gains(bench)["LAMBDA_SC"]["value"]
               == pytest.approx(3.5, abs=1e-3))

    # The setpoint register is untouched -- it is what was asked for, not what
    # is happening.
    assert port.gains[Register.LAMBDA_SC] != to_gain(3.5)

    # Pressing LOAD with a new value in the owned box writes the other three.
    typed = gain_values(bench)
    typed["LAMBDA_SC"], typed["LAMBDA_BAT"] = 9.0, 0.75
    kept = port.gains[Register.LAMBDA_SC]
    bench.command("load_gains", {"values": typed})
    assert port.gains[Register.LAMBDA_SC] == kept
    assert port.gains[Register.LAMBDA_BAT] == to_gain(0.75)
    assert "2 of 4" in bench.status[0]

    # And handing it back returns it to the operator.
    set_flag(bench, ControlFlag.ADAPTIVE_SC, False)
    owned = gains(bench)["LAMBDA_SC"]
    assert owned["enabled"] and not owned["adaptive"]


def test_normal_selecting_stc_sends_the_architecture_bit(bench):
    """Choosing the architecture is a write to the same configuration word.

    There is no separate message for it, so the check is that the board comes
    back holding the selector bit -- and that the PI-only cascade bits, which
    name a mux the super-twisting surfaces never pass through, are not sent
    along with it.
    """
    connect_virtual(bench)
    set_flag(bench, ControlFlag.CASCADE_VBUS)
    assert bench.board_config == int(ControlFlag.CASCADE_VBUS)

    set_arch(bench, 1)

    assert view(bench)["control"]["arch"] == 1
    assert bench.board_config == int(ControlFlag.CONTROLLER_STC)
    assert bench.port.control_config == int(ControlFlag.CONTROLLER_STC)
    assert bench.status[0] == "Control configuration applied"

    # Going back restores the PI page as it was left, cascade bit included.
    set_arch(bench, 0)
    assert bench.board_config == int(ControlFlag.CASCADE_VBUS)


def test_stc_starts_on_the_plain_current_surface(bench):
    """Selecting STC alone rides the current surface, not the cross one.

    This is the safe power-up state and the whole point of the staging: each
    converter is brought up following a current reference on its own. The board
    resets its configuration word to zero, so the two surface bits agree with
    the firmware by both being clear rather than by anyone setting them.
    """
    connect_virtual(bench)
    set_arch(bench, 1)

    assert bench.board_config == int(ControlFlag.CONTROLLER_STC)
    assert not bench.board_config & int(ControlFlag.CROSS_SURFACE_SC)
    assert not bench.board_config & int(ControlFlag.CROSS_SURFACE_BAT)


def test_cross_surfaces_are_selectable_per_converter(bench):
    """Each converter's surface is chosen on its own, in the high byte.

    Per converter because they are brought up one at a time; in the high byte
    because bits 8 and 9 are the first users of the width the configuration
    word gained, so this also proves that width survives the round trip to the
    board and back.
    """
    connect_virtual(bench)
    set_arch(bench, 1)

    set_flag(bench, ControlFlag.CROSS_SURFACE_SC)
    assert bench.board_config == int(
        ControlFlag.CONTROLLER_STC | ControlFlag.CROSS_SURFACE_SC)

    set_flag(bench, ControlFlag.CROSS_SURFACE_BAT)
    assert bench.board_config == int(
        ControlFlag.CONTROLLER_STC
        | ControlFlag.CROSS_SURFACE_SC
        | ControlFlag.CROSS_SURFACE_BAT)
    assert bench.port.control_config == bench.board_config

    # And off again. Converter 1's surface leans on converter 2's, so
    # dropping 2 drops 1 with it rather than leaving a battery loop riding a
    # bus nothing is regulating.
    set_flag(bench, ControlFlag.CROSS_SURFACE_SC, False)
    assert bench.board_config == int(ControlFlag.CONTROLLER_STC)


def test_surface_bits_are_not_sent_under_the_pi_architecture(bench):
    """They name a surface no PI loop has, so the PI page must not carry them.

    Same rule the cascade bits follow in the other direction: a page that is
    not selected keeps its ticks, but its bits stay out of the word. The bench
    refuses to tick a box that belongs to the other page at all.
    """
    connect_virtual(bench)
    set_arch(bench, 1)
    set_flag(bench, ControlFlag.CROSS_SURFACE_SC)
    assert bench.board_config & int(ControlFlag.CROSS_SURFACE_SC)

    set_arch(bench, 0)

    assert bench.board_config == 0
    # The tick survived the trip, so coming back finds the page as it was.
    assert flag_view(bench, ControlFlag.CROSS_SURFACE_SC)["checked"]

    before = panel_state(bench)
    assert "PI architecture" in refused(
        bench, "set_flag", {"flag": "CROSS_SURFACE_BAT", "on": True})
    set_arch(bench, 1)
    assert "STC architecture" in refused(
        bench, "set_flag", {"flag": "CASCADE_VBUS", "on": True})
    set_arch(bench, 0)
    assert panel_state(bench) == before


def test_normal_control_change_is_acknowledged_by_virtual_board(bench):
    connect_virtual(bench)
    set_flag(bench, ControlFlag.CASCADE_VBUS)
    set_flag(bench, ControlFlag.FEEDFORWARD)
    wanted = int(ControlFlag.CASCADE_VBUS | ControlFlag.FEEDFORWARD)

    assert bench.port.control_config == wanted
    assert bench.board_config == wanted
    assert bench.status[0] == "Control configuration applied"


def test_nothing_can_be_changed_without_a_board(bench):
    """A panel with nothing behind it is collecting numbers to throw away."""
    for name, args in (("set_arch", {"index": 1}),
                       ("set_flag", {"flag": "FEEDFORWARD", "on": True}),
                       ("load_gains", {"values": {}}),
                       ("load_reference", {"channel": "v_bus", "value": 24.0}),
                       ("play", {})):
        refused(bench, name, args)
    assert bench.arch == 0 and not bench.ticks


@pytest.mark.parametrize("name,args", [
    ("format_disk", {}),                                    # no such command
    ("view", {}),                                           # exists, is not one
    ("set_arch", {"index": 7}),                             # no such architecture
    ("set_arch", {"surprise": 1}),                          # arguments it lacks
    ("set_flag", {"flag": "NOT_A_FLAG", "on": True}),
    ("select", {"kind": "export", "name": "motor_speed", "on": True}),
])
def test_a_command_that_makes_no_sense_is_refused_not_raised(bench, name, args):
    """The browser can send anything. Nothing it sends may take the bench down
    or reach past the ``cmd_`` methods; it is told no, in the status bar."""
    refused(bench, name, args)


def test_normal_reference_write_updates_only_after_ack(bench):
    connect_virtual(bench)
    bench.command("load_reference", {"channel": "v_bus", "value": 25.5})

    assert bench.port._refs["v_bus"] == pytest.approx(25.5)
    assert view(bench)["refs"]["v_bus"] == pytest.approx(25.5)
    assert bench.status[0] == "Reference applied"


def test_a_reference_outside_the_measurable_span_is_refused(bench):
    """The span comes from the calibration, and the board is not asked."""
    connect_virtual(bench)
    for args in ({"channel": "v_bus", "value": 1e6},
                 {"channel": "v_bus", "value": float("nan")},
                 {"channel": "v_bat", "value": 12.0}):       # no such reference
        refused(bench, "load_reference", args)
    assert bench.port._refs["v_bus"] == DEFAULT_REFS["v_bus"]


def test_normal_streaming_updates_all_live_readouts_and_stops(bench):
    """Selecting Streaming turns it on, with the five measurements ticked."""
    connect_virtual(bench)
    bench.command("set_mode", {"mode": "stream"})
    wait_until(lambda: samples(bench))

    assert capture_view(bench)["running"]
    assert sorted(samples(bench)[-1]["v"]) == sorted(
        telemetry.DISPLAY_ORDER[telemetry.HESS])

    bench.command("pause")
    wait_until(lambda: not capture_view(bench)["running"])
    assert not bench.port._running


def test_streaming_carries_a_selection_mixed_across_the_three_groups(bench):
    """A surface and a duty cycle can be watched live beside the bus voltage."""
    connect_virtual(bench)
    tick(bench, "stream", ("i_sc", "i_bat", "v_sc", "v_bat"), on=False)
    tick(bench, "stream", ("s_1", "d_1"))

    bench.command("set_mode", {"mode": "stream"})
    wait_until(lambda: samples(bench))

    assert sorted(samples(bench)[-1]["v"]) == ["d_1", "s_1", "v_bus"]


def test_streaming_selected_before_connecting_starts_when_the_board_answers(
    bench
):
    bench.command("set_mode", {"mode": "stream"})
    assert not capture_view(bench)["running"]

    connect_virtual(bench)
    wait_until(lambda: samples(bench))


def test_nothing_streams_from_a_port_that_has_not_been_checked(
    bench, monkeypatch
):
    """A real port settles for a moment before its presence check, and is not
    connected until that check passes.

    Picking Streaming in that window used to start a capture on whatever was
    on the other end -- found by connecting to the wrong COM port, which
    answered with a stream error blaming the firmware.
    """
    monkeypatch.setattr(bench_module, "HessSerialPort",
                        lambda *args, **kwargs: VirtualHessPort())
    monkeypatch.setattr(bench_module, "SETTLE_S", 0.3)

    bench.command("connect", {"port": "COM99"})
    bench.command("set_mode", {"mode": "stream"})
    state = view(bench)
    assert not state["board"]["connected"] and state["board"]["connecting"]
    assert not state["capture"]["running"]
    assert refused(bench, "set_arch", {"index": 1}) == \
        "Refused: serial not connected"

    # Once the board has answered, the stream that was asked for starts.
    wait_until(lambda: samples(bench))


def test_a_connect_abandoned_during_its_settle_does_not_come_back(
    bench, monkeypatch
):
    monkeypatch.setattr(bench_module, "HessSerialPort",
                        lambda *args, **kwargs: VirtualHessPort())
    monkeypatch.setattr(bench_module, "SETTLE_S", 0.2)

    bench.command("connect", {"port": "COM99"})
    bench.command("disconnect")
    connect_virtual(bench)
    port = bench.port
    time.sleep(0.4)     # past the first attempt's settle

    assert bench.port is port and bench.connected
    assert bench.status[0] != "Connection lost during initialization"


def test_disconnecting_stops_a_running_capture(bench):
    connect_virtual(bench)
    bench.command("set_mode", {"mode": "stream"})
    wait_until(lambda: samples(bench))
    port = bench.port

    bench.command("disconnect")

    assert not capture_view(bench)["running"]
    assert not port._running


def test_resuming_a_paused_stream_keeps_the_traces_and_the_time_axis(bench):
    """Pause is not stop. The browser keeps its traces, and time carries on.

    The run number is what tells a browser to clear: it only moves when a
    stream starts afresh, never when one resumes.
    """
    connect_virtual(bench)
    bench.command("set_mode", {"mode": "stream"})
    wait_until(lambda: samples(bench))
    bench.command("pause")
    assert capture_view(bench)["paused"] and not capture_view(bench)["running"]
    before = len(samples(bench))
    last = samples(bench)[-1]["t"]

    bench.command("play")
    wait_until(lambda: len(samples(bench)) > before)

    resumed = samples(bench)[before:]
    assert {sample["run"] for sample in samples(bench)} == {1}
    assert resumed[0]["t"] >= last

    # Leaving the mode and coming back is a fresh stream.
    bench.command("pause")
    bench.command("set_mode", {"mode": "export"})
    bench.command("set_mode", {"mode": "stream"})
    wait_until(lambda: samples(bench)[-1]["run"] == 2)


def test_a_signal_in_an_open_plot_keeps_streaming_until_the_plot_closes(bench):
    """Tick A and plot it, swap the tick to B and plot that: A's plot must not
    hang. The board sends the ticks plus whatever open plots still draw."""
    connect_virtual(bench)
    tick(bench, "stream", ("i_sc", "i_bat", "v_sc", "v_bat"), on=False)
    bench.command("set_mode", {"mode": "stream"})
    wait_until(lambda: samples(bench))
    bench.command("plots", {"signals": ["v_bus"]})      # the first plot is open

    tick(bench, "stream", ["d_1"])
    tick(bench, "stream", ["v_bus"], on=False)          # untick the original
    bench.command("plots", {"signals": ["d_1", "v_bus"]})
    before = len(samples(bench))
    wait_until(lambda: len(samples(bench)) > before + 5)
    assert sorted(samples(bench)[-1]["v"]) == ["d_1", "v_bus"]
    assert capture_view(bench)["stream"] == ["d_1"]     # the ticks are untouched
    assert {sample["run"] for sample in samples(bench)} == {1}

    bench.command("plots", {"signals": ["d_1"]})        # the first plot closes
    wait_until(lambda: sorted(samples(bench)[-1]["v"]) == ["d_1"])

    bench.command("plots", {"signals": []})             # and so does the other
    tick(bench, "stream", ["d_1"], on=False)
    wait_until(lambda: not capture_view(bench)["running"])


def test_the_two_cards_keep_separate_selections(bench):
    """What you watch and what you record are different decisions."""
    tick(bench, "export", ["s_1"])
    assert "s_1" in capture_view(bench)["export"]
    assert "s_1" not in capture_view(bench)["stream"]

    tick(bench, "stream", ["d_1"])
    assert "d_1" in capture_view(bench)["stream"]
    assert "d_1" not in capture_view(bench)["export"]


def test_the_export_rate_rises_as_signals_are_unticked(bench):
    """Export speed follows the selection size, with no mode to choose."""
    tick(bench, "export", ALL_SIGNALS)
    all_hz = telemetry.sample_hz(telemetry.mask_of(ALL_SIGNALS))
    assert capture_view(bench)["rate"]["text"] == f"{all_hz:,.0f} Hz"

    tick(bench, "export", ALL_SIGNALS[:-1], on=False)
    few_hz = telemetry.sample_hz(telemetry.mask_of(ALL_SIGNALS[-1:]))
    assert few_hz > all_hz
    assert capture_view(bench)["rate"]["text"] == f"{few_hz:,.0f} Hz"

    tick(bench, "export", ALL_SIGNALS, on=False)
    assert capture_view(bench)["rate"] is None


def test_the_trigger_only_offers_ticked_physical_channels(bench):
    """A dimensionless surface has no level to cross, and an unselected
    channel is not being sent at all."""
    # With nothing ticked there is nothing to trigger on.
    refused(bench, "export_settings", {"edge": "rising"})

    tick(bench, "export", ["s_1", "d_1"])
    assert capture_view(bench)["trigger_channels"] == []
    refused(bench, "export_settings", {"edge": "rising"})
    refused(bench, "export_settings", {"channel": "s_1"})

    tick(bench, "export", ["v_bus"])
    assert capture_view(bench)["trigger_channels"] == ["v_bus"]
    bench.command("export_settings", {"edge": "rising", "channel": "v_bus"})
    assert bench.edge == "rising" and bench.channel == "v_bus"

    # Unticking the channel takes the trigger with it rather than leaving an
    # edge armed on a signal that is not on the wire.
    tick(bench, "export", ["v_bus"], on=False)
    assert capture_view(bench)["trigger_channels"] == []
    assert bench.edge is None and bench.channel is None


class RefusingIdentityPort:
    is_open = True

    def transact(self, op, address, value=0, pump=True):
        return Response(Op.READ, Status.BAD_ADDR, address, 0)

    def close(self):
        self.is_open = False


def test_a_board_that_refuses_the_greeting_is_not_accepted(bench):
    """A reply with a bad status is not an answer.

    The greeting is a read of the status register, and what makes it a greeting
    is the status coming back OK -- not that bytes came back at all. Something
    answering every address with BAD_ADDR is not a board that speaks this
    protocol, and letting it through would enable a whole control panel over a
    link that cannot carry a single command.
    """
    bench.port = RefusingIdentityPort()

    assert not bench.loop.call(bench._sync_presence)
    assert bench.board_status is None
    assert "did not answer" in bench.status[0]


# ----------------------------------------------------------------------
# the live interlock
# ----------------------------------------------------------------------
# Changing a surface, or the architecture, steps the duty cycle: a surface
# jumps in value while the integrator carries on holding a state that belonged
# to the other one. Doing that to an energised converter is what these tests
# are about preventing. The board does not refuse the write -- deliberately, so
# it stays operable from a plain terminal -- so the interface has to; and that
# interface is the bench, not whatever page is open in front of it.
def test_switching_converter_locks_the_surface_and_architecture_controls(bench):
    """Closing a PWM enable takes away what it is not safe to change."""
    connect_virtual(bench)
    set_arch(bench, 1)
    select_cross_surfaces(bench)
    set_flag(bench, ControlFlag.DECOUPLING)
    assert flag_view(bench, ControlFlag.DECOUPLING)["enabled"]
    assert view(bench)["control"]["arch_enabled"]

    throw_switches(bench, BoardStatus.PWM_SC)

    state = view(bench)["control"]
    assert bench.board_status == BoardStatus.PWM_SC
    assert not state["arch_enabled"]
    for flag in LOCKED_FLAGS:
        assert not state["flags"][flag.name]["enabled"]
    # A cross surface that is already on cannot be taken off either.
    cross_sc = state["flags"]["CROSS_SURFACE_SC"]
    assert cross_sc["checked"] and not cross_sc["enabled"]

    # The bench holds the line too, not just the picture of it.
    before = panel_state(bench)
    refused(bench, "set_arch", {"index": 0})
    refused(bench, "set_flag", {"flag": "DECOUPLING", "on": False})
    refused(bench, "set_flag", {"flag": "CROSS_SURFACE_SC", "on": False})
    assert panel_state(bench) == before

    # Everything else keeps working: the interlock is about the bits that step
    # the duty cycle, not about locking the panel because a converter is on.
    assert state["flags"]["FEEDFORWARD"]["enabled"]
    set_flag(bench, ControlFlag.FEEDFORWARD)
    assert bench.board_config & int(ControlFlag.FEEDFORWARD)


def test_a_cross_surface_can_be_closed_on_a_running_converter(bench):
    """The bus loop is closed on a converter that is already switching.

    That is the whole point of bringing the pair up in stages: converter 2
    takes the bus, it is watched, and only then does converter 1 get its own
    surface. Requiring both power stages open made the staging impossible, so
    the direction that is refused is off, not on.
    """
    connect_virtual(bench)
    set_arch(bench, 1)
    throw_switches(bench, BoardStatus.PWM_SC | BoardStatus.PWM_BAT)

    # Converter 1 waits for converter 2, live or not.
    assert flag_view(bench, ControlFlag.CROSS_SURFACE_SC)["enabled"]
    assert not flag_view(bench, ControlFlag.CROSS_SURFACE_BAT)["enabled"]
    refused(bench, "set_flag", {"flag": "CROSS_SURFACE_BAT", "on": True})

    set_flag(bench, ControlFlag.CROSS_SURFACE_SC)
    assert bench.board_config & int(ControlFlag.CROSS_SURFACE_SC)
    # Now converter 1 is offered, and converter 2 can no longer be withdrawn.
    assert flag_view(bench, ControlFlag.CROSS_SURFACE_BAT)["enabled"]
    assert not flag_view(bench, ControlFlag.CROSS_SURFACE_SC)["enabled"]
    refused(bench, "set_flag", {"flag": "CROSS_SURFACE_SC", "on": False})
    assert bench.board_config & int(ControlFlag.CROSS_SURFACE_SC)

    set_flag(bench, ControlFlag.CROSS_SURFACE_BAT)
    assert bench.board_config & int(ControlFlag.CROSS_SURFACE_BAT)
    assert not flag_view(bench, ControlFlag.CROSS_SURFACE_BAT)["enabled"]
    refused(bench, "set_flag", {"flag": "CROSS_SURFACE_BAT", "on": False})
    assert bench.board_config & int(ControlFlag.CROSS_SURFACE_BAT)


def test_the_live_tooltip_says_which_direction_is_refused(bench):
    """A box that can be ticked but not unticked has to say so."""
    connect_virtual(bench)
    set_arch(bench, 1)
    throw_switches(bench, BoardStatus.PWM_SC)

    # Converter 1, still waiting on converter 2, names what to do about it.
    assert "converter 2" in flag_view(bench, ControlFlag.CROSS_SURFACE_BAT)["tip"]

    # Converter 2, off and live: says what ticking it will cost.
    assert "steps the duty cycle" in flag_view(
        bench, ControlFlag.CROSS_SURFACE_SC)["tip"]

    set_flag(bench, ControlFlag.CROSS_SURFACE_SC)
    tip = flag_view(bench, ControlFlag.CROSS_SURFACE_SC)["tip"]
    assert "off is not" in tip
    assert "Open the PWM switch first" in tip
    # And the refusal in the status bar gives the same reason.
    assert "off is not" in refused(
        bench, "set_flag", {"flag": "CROSS_SURFACE_SC", "on": False})


def test_the_lock_names_the_switch_that_has_to_be_opened(bench):
    """A disabled control has to say what would re-enable it.

    It is on the board, not on the screen, so a tooltip that only said
    "unavailable" would send an operator hunting through the interface for
    something to click.
    """
    connect_virtual(bench)
    set_arch(bench, 1)
    select_cross_surfaces(bench)
    throw_switches(bench, BoardStatus.PWM_BAT)

    tip = flag_view(bench, ControlFlag.DECOUPLING)["tip"]
    assert "converter 1 (battery)" in tip
    assert "converter 2" not in tip
    assert "PWM enable" in tip
    # The refusal names it as well, so a script posting by hand learns it too.
    assert "converter 1 (battery)" in refused(
        bench, "set_flag", {"flag": "DECOUPLING", "on": True})

    throw_switches(bench, BoardStatus.PWM_SC | BoardStatus.PWM_BAT)
    assert "converter 2" in flag_view(bench, ControlFlag.DECOUPLING)["tip"]


def test_opening_the_switches_gives_the_controls_back(bench):
    """The lock lifts on its own, and the tooltips go back to explaining."""
    connect_virtual(bench)
    set_arch(bench, 1)
    # Ticked first: an empty cross-surface box is not held by the interlock
    # any more, so an untouched one would prove nothing here.
    set_flag(bench, ControlFlag.CROSS_SURFACE_SC)

    throw_switches(bench, BoardStatus.PWM_BAT)
    assert not flag_view(bench, ControlFlag.CROSS_SURFACE_SC)["enabled"]

    throw_switches(bench, BoardStatus(0))
    box = flag_view(bench, ControlFlag.CROSS_SURFACE_SC)
    assert box["enabled"]
    assert view(bench)["control"]["arch_enabled"]
    assert box["tip"] == _ROWS[ControlFlag.CROSS_SURFACE_SC][3]
    set_flag(bench, ControlFlag.CROSS_SURFACE_SC, False)        # and it works
    assert not bench.board_config & int(ControlFlag.CROSS_SURFACE_SC)


def test_a_board_that_will_not_answer_the_status_word_is_refused(
    bench, monkeypatch
):
    """No answer to the greeting means no connection, not a limited one.

    This used to be a board that identified itself but would not report its
    switches, and the interface connected anyway with the dangerous controls
    locked. The greeting requires status and a compatible mapping version, so
    refusing either refuses the connection. That is the stronger outcome --
    unlocking a control panel over a link that cannot carry one command was
    never useful.
    """
    original = VirtualHessPort._apply

    def refuse_status(self, op, address, value):
        if address == Register.STATUS:
            return Status.BAD_ADDR, 0
        return original(self, op, address, value)

    monkeypatch.setattr(VirtualHessPort, "_apply", refuse_status)

    bench.command("connect", {"port": VIRTUAL_PORT_ID})
    wait_until(lambda: "did not answer" in bench.loop.call(lambda: bench.status[0]))

    assert bench.board_status is None
    assert enabled_flags(bench) == set()
    assert not view(bench)["control"]["arch_enabled"]
    assert bench.loop.call(lambda: bench._poll_handle) is None
    assert bench.port is None


def test_disconnecting_stops_the_status_poll(bench):
    """Nothing keeps asking a port that is closed."""
    connect_virtual(bench)
    assert bench.loop.call(lambda: bench._poll_handle) is not None

    bench.command("disconnect")

    assert bench.loop.call(lambda: bench._poll_handle) is None
    assert bench.board_status is None


def test_a_board_that_goes_quiet_locks_the_controls_again(bench, monkeypatch):
    """Silence is not consent: losing the answer takes the controls back.

    The dangerous case is a link that dies with both switches open. The last
    thing the board said was "nothing is switching", and holding that answer
    forever would leave the panel unlocked against a board nobody can see any
    more. So after a few unanswered polls the position is called unknown, which
    is the same thing as switching.

    One dropped reply must not do it. A control that greys itself out whenever
    a frame goes missing is one an operator learns to ignore.
    """
    connect_virtual(bench)
    set_arch(bench, 1)
    # Ticked, because that is the state the interlock holds: an empty box can
    # be filled with a stage running and so is never disabled by this.
    set_flag(bench, ControlFlag.CROSS_SURFACE_SC)
    assert flag_view(bench, ControlFlag.CROSS_SURFACE_SC)["enabled"]

    # What the bench asked for, so the cadence can be read back below.
    scheduled = []
    schedule = bench._schedule_poll

    def record(seconds):
        scheduled.append(seconds)
        schedule(seconds)

    monkeypatch.setattr(bench, "_schedule_poll", record)

    port = bench.port
    original = port._apply
    quiet = {"on": True}

    def maybe_refuse(op, address, value):
        if quiet["on"] and address == Register.STATUS:
            return Status.BAD_ADDR, 0
        return original(op, address, value)

    monkeypatch.setattr(port, "_apply", maybe_refuse)

    wait_until(lambda: not flag_view(bench, ControlFlag.CROSS_SURFACE_SC)["enabled"])
    assert bench.board_status is None
    assert bench._status_failures >= bench_module.STATUS_POLL_FAILURES
    refused(bench, "set_flag", {"flag": "CROSS_SURFACE_SC", "on": False})
    # And it stops asking so often, because a poll waiting on a silent board is
    # what holds the bench's thread, and every command with it.
    assert scheduled[-1] == bench_module.STATUS_POLL_QUIET_S

    # When it comes back, so do the controls and the normal cadence.
    quiet["on"] = False
    wait_until(lambda: flag_view(bench, ControlFlag.CROSS_SURFACE_SC)["enabled"])
    assert scheduled[-1] == bench_module.STATUS_POLL_S


# ----------------------------------------------------------------------
# the decoupling, and the gains it needs
# ----------------------------------------------------------------------
def test_decoupling_needs_both_cross_surfaces(bench):
    """It inverts the input matrix the cross surfaces define.

    On the plain current surfaces that is not a slightly wrong gain, it is the
    wrong inverse -- the second channel divides by a term built from k2, which
    only the cross surface has. So the box is not offered until both surfaces
    are selected, and the bench will not take it before then.
    """
    connect_virtual(bench)
    set_arch(bench, 1)
    decoupling = ControlFlag.DECOUPLING

    assert not flag_view(bench, decoupling)["enabled"]
    assert "cross-coupled surface on both" in flag_view(bench, decoupling)["tip"]
    before = panel_state(bench)
    refused(bench, "set_flag", {"flag": "DECOUPLING", "on": True})
    assert panel_state(bench) == before

    set_flag(bench, ControlFlag.CROSS_SURFACE_SC)
    assert not flag_view(bench, decoupling)["enabled"]          # one is not both
    before = panel_state(bench)
    refused(bench, "set_flag", {"flag": "DECOUPLING", "on": True})
    assert panel_state(bench) == before

    set_flag(bench, ControlFlag.CROSS_SURFACE_BAT)
    assert flag_view(bench, decoupling)["enabled"]

    set_flag(bench, decoupling)
    assert bench.board_config & int(decoupling)


def test_dropping_a_surface_takes_the_decoupling_with_it(bench):
    """Greying the box is not enough, because a disabled box keeps its tick.

    Without this the board would be left running the decoupling against a
    current surface -- the exact combination the dependency exists to prevent,
    reached by going through a legal state and then leaving it.
    """
    connect_virtual(bench)
    set_arch(bench, 1)
    select_cross_surfaces(bench)
    set_flag(bench, ControlFlag.DECOUPLING)
    assert bench.board_config & int(ControlFlag.DECOUPLING)

    set_flag(bench, ControlFlag.CROSS_SURFACE_SC, False)

    assert not flag_view(bench, ControlFlag.DECOUPLING)["checked"]
    # Converter 1's surface goes too, for its own reason: it leans on
    # converter 2's.
    assert not flag_view(bench, ControlFlag.CROSS_SURFACE_BAT)["checked"]
    assert not bench.board_config & int(ControlFlag.DECOUPLING)
    assert not bench.board_config & int(ControlFlag.CROSS_SURFACE_BAT)
    assert not bench.port.control_config & int(ControlFlag.DECOUPLING)
    assert "the decoupling needs both" in bench.status[0]


def test_gains_come_from_the_board_and_go_back_to_it(bench):
    """The boxes open showing the board's values, not this interface's defaults.

    A gain outlives a session. An interface that opened with its own numbers
    showing would be stating a tuning nobody chose.
    """
    connect_virtual(bench)
    typed = gain_values(bench)

    # The board powers up on the undecoupled pair, whatever that pair is now.
    assert typed["LAMBDA_SC"] == pytest.approx(
        from_gain(RECOMMENDED_GAINS[False][0]), abs=5e-5)
    assert typed["ALPHA_SC"] == pytest.approx(
        from_gain(RECOMMENDED_GAINS[False][1]), abs=5e-5)

    typed["LAMBDA_BAT"] = 1.25
    bench.command("load_gains", {"values": typed})

    assert bench.board_gains[Register.LAMBDA_BAT] == 1.25 * 4096
    assert bench.port.gains[Register.LAMBDA_BAT] == 1.25 * 4096
    # The other three were written too, with the values they already held, so
    # nothing moved.
    assert (bench.port.gains[Register.LAMBDA_SC]
            == RECOMMENDED_GAINS[False][0])


def test_a_negative_gain_is_refused_and_nothing_is_written(bench):
    """Refused before the first register is touched, not part-way through.

    Both gains are positive by construction in the super-twisting law, so a
    negative one is not a worse controller but one that pushes away from the
    surface. The spin box that used to stand in front of this had a floor of
    zero; the bench is the only guard now. A tuning is four numbers together,
    so one bad number must not leave the three before it applied.

    The board refuses a negative as well, for a script or a stale interface
    that talks to it directly -- that half is the board's own, pinned here.
    """
    connect_virtual(bench)
    port = bench.port
    before = dict(port.gains)
    typed = gain_values(bench)
    typed["LAMBDA_SC"] = 0.5                       # fine, and first in line
    typed["ALPHA_BAT"] = -1.0                      # not, and last

    refused(bench, "load_gains", {"values": typed})
    assert port.gains == before

    typed["ALPHA_BAT"] = GAIN_MAX + 1
    refused(bench, "load_gains", {"values": typed})
    assert port.gains == before

    del typed["ALPHA_BAT"]                         # an incomplete tuning
    refused(bench, "load_gains", {"values": typed})
    assert port.gains == before

    response = bench.loop.call(port.write_register, Register.ALPHA_SC, 0xFFFFF800)
    assert response.status == Status.RANGE
    assert port.gains[Register.ALPHA_SC] == RECOMMENDED_GAINS[False][1]  # unchanged


def test_load_writes_all_four_boxes(bench):
    """All four every time, not only the ones that changed.

    A tuning is the four numbers together. An operator who edited two of them
    and pressed the button once should not have to work out which two went.
    """
    connect_virtual(bench)
    port = bench.port

    bench.command("load_gains", {"values": {
        "LAMBDA_SC": 0.25, "ALPHA_SC": 80.0,
        "LAMBDA_BAT": 0.35, "ALPHA_BAT": 90.0}})

    assert port.gains[Register.LAMBDA_SC] == to_gain(0.25)
    assert port.gains[Register.ALPHA_SC] == to_gain(80.0)
    assert port.gains[Register.LAMBDA_BAT] == to_gain(0.35)
    assert port.gains[Register.ALPHA_BAT] == to_gain(90.0)
    assert "Gains applied" in bench.status[0]


def test_load_without_editing_anything_moves_no_gain(bench):
    """Pressing the button twice must not walk the tuning.

    The register step is 1/4096. A box that showed three decimals sent a word
    like 0x1FA4 (1.97754) back as 0x1FA6, so every press moved four gains by a
    couple of counts -- silently, and only visible after enough presses to
    matter. The view now carries the exact value of the word, so what the
    browser echoes back is the register it came from.
    """
    connect_virtual(bench)

    # Awkward values on purpose: the decoupled set is the one that does not
    # land on round numbers.
    awkward = {register.name: from_gain(word) for register, word
               in zip(GAIN_REGISTERS, RECOMMENDED_GAINS[True])}
    bench.command("load_gains", {"values": awkward})

    before = dict(bench.port.gains)
    assert before == dict(zip(GAIN_REGISTERS, RECOMMENDED_GAINS[True]))

    bench.command("load_gains", {"values": gain_values(bench)})
    assert bench.port.gains == before


def test_the_decoupling_switch_leaves_the_gains_alone(bench):
    """Flipping it used to reload a recommended set over whatever was there.

    It was meant to stop the wrong tuning being run in the wrong mode, but it
    read as the gains resetting themselves, and under a card whose button now
    sends what is in the boxes it would also change what the next press does
    without anybody touching a gain. The two sets are still written down in
    RECOMMENDED_GAINS; choosing one is the operator's.
    """
    connect_virtual(bench)
    set_arch(bench, 1)
    select_cross_surfaces(bench)
    port = bench.port

    typed = gain_values(bench)
    typed["LAMBDA_SC"] = 7.5
    bench.command("load_gains", {"values": typed})
    assert port.gains[Register.LAMBDA_SC] == to_gain(7.5)

    set_flag(bench, ControlFlag.DECOUPLING)
    assert port.gains[Register.LAMBDA_SC] == to_gain(7.5)
    assert gain_values(bench)["LAMBDA_SC"] == pytest.approx(7.5)

    set_flag(bench, ControlFlag.DECOUPLING, False)
    assert port.gains[Register.LAMBDA_SC] == to_gain(7.5)


def test_other_switches_do_not_disturb_a_tuning(bench):
    """No click in the control panel writes a gain. Only LOAD does."""
    connect_virtual(bench)
    set_arch(bench, 1)
    select_cross_surfaces(bench)

    typed = gain_values(bench)
    typed["LAMBDA_BAT"] = 1.75
    bench.command("load_gains", {"values": typed})
    tuned = dict(bench.port.gains)

    set_flag(bench, ControlFlag.FEEDFORWARD)
    assert bench.port.gains == tuned

    set_flag(bench, ControlFlag.DECOUPLING)
    assert bench.port.gains == tuned


# ----------------------------------------------------------------------
# the capture
# ----------------------------------------------------------------------
def start_export(bench, duration):
    """Connect and start an export of the bus voltage lasting ``duration`` s.

    Long where a test needs to look at the export while it runs: the board
    produces rows at wall-clock speed, so a short one can be over before the
    next command is even sent. Such a test ends it with ``pause``.
    """
    connect_virtual(bench)
    bench.command("set_mode", {"mode": "export"})
    tick(bench, "export", ["v_bus"])
    bench.command("export_settings", {"duration": duration})
    bench.command("play")
    assert capture_view(bench)["exporting"]


def test_a_running_export_locks_its_own_selection(bench):
    """The board refuses a mid-capture change, so the bench must not take one.

    A box that ticks and then does nothing is worse than one that cannot be
    ticked: the operator has no way to tell the export ignored them. The mode
    is held for the same reason -- leaving Export would stop the capture
    writing the file.
    """
    start_export(bench, duration=5.0)
    kept = (list(bench.export_sel), bench.duration, bench.mode)

    refused(bench, "select", {"kind": "export", "name": "s_1", "on": True})
    refused(bench, "export_settings", {"duration": 1.0})
    refused(bench, "set_mode", {"mode": "stream"})
    assert (list(bench.export_sel), bench.duration, bench.mode) == kept

    # The Streaming card is another decision. Choosing signals there while an
    # export runs must not stop the export to start a stream in its place.
    bench.command("select", {"kind": "stream", "name": "s_1", "on": True})
    assert capture_view(bench)["exporting"]

    # Pausing an export ends it, keeping what it recorded.
    bench.command("pause")
    wait_until(lambda: not capture_view(bench)["running"])
    wait_until(lambda: capture_view(bench)["files"])
    assert "Saved CSV" in bench.status[0]

    tick(bench, "export", ["s_1"])
    assert "s_1" in bench.export_sel


def test_the_streaming_selection_can_be_changed_while_it_runs(bench):
    """Nothing is being written, so a restart costs milliseconds and no data."""
    connect_virtual(bench)
    bench.command("set_mode", {"mode": "stream"})
    wait_until(lambda: samples(bench))

    tick(bench, "stream", ["s_1"])
    wait_until(lambda: any("s_1" in sample["v"] for sample in samples(bench)))
    assert capture_view(bench)["running"]

    # Restarted on the same run: the traces carry on instead of clearing, and
    # the time axis does not go back to zero.
    assert len({sample["run"] for sample in samples(bench)}) == 1
    stamps = [sample["t"] for sample in samples(bench)]
    assert stamps == sorted(stamps)


def test_the_interlock_poll_is_off_the_wire_during_an_export(bench):
    """A register reply outranks telemetry, so polling costs rows.

    Twelve bytes is ~130 us on the wire; the fastest sampling period is 80 us.
    Left running, the interlock poll silently ate rows for the whole capture --
    and with the adaptive law on it took four more reads with it. An export is
    writing those rows to a file, so it stops rather than pays.
    """
    connect_virtual(bench)
    assert bench.loop.call(lambda: bench._poll_handle) is not None, \
        "should poll while idle"

    start_export(bench, duration=5.0)

    assert bench.loop.call(lambda: bench._poll_handle) is None
    # Unknown rather than stale: the interlock then errs towards locked.
    assert bench.board_status is None
    assert bench.loop.call(bench._stages_live)
    refused(bench, "set_arch", {"index": 1})

    bench.command("pause")
    wait_until(lambda: bench.loop.call(lambda: bench._poll_handle) is not None)
    wait_until(lambda: bench.loop.call(lambda: bench.board_status) is not None)


def test_the_poll_declines_to_run_even_if_something_restarts_it(bench):
    """Belt and braces: the poll itself checks before touching the port."""
    start_export(bench, duration=5.0)

    bench.loop.call(bench._poll)                  # as if its timer had fired
    assert bench.board_status is None, "the poll went to the board anyway"

    bench.command("pause")
    wait_until(lambda: not capture_view(bench)["running"])


def test_streaming_keeps_the_control_panel_usable(bench):
    """The mode exists to watch a change take effect, so it must allow one.

    Streaming writes nothing, so the row a poll costs is a pixel nobody misses.
    Paying it keeps the switch positions known, and known-and-open is what
    leaves the architecture selector and the surface bits clickable while the
    plots run. Suspending the poll here locked half the panel for as long as
    anyone was looking at a plot.
    """
    connect_virtual(bench)
    bench.command("set_mode", {"mode": "stream"})
    wait_until(lambda: samples(bench))

    assert bench.loop.call(lambda: bench._poll_handle) is not None
    assert bench.loop.call(bench._poll_interval) == (
        bench_module.STATUS_POLL_STREAM_S)
    assert bench.board_status is not None
    assert not bench.loop.call(bench._stages_live)
    assert view(bench)["control"]["arch_enabled"]
    assert flag_view(bench, ControlFlag.CROSS_SURFACE_SC)["enabled"]

    # And the switch reaches the board, mid-stream.
    set_arch(bench, 1)
    assert bench.port.control_config & int(ControlFlag.CONTROLLER_STC)
    assert bench.board_config & int(ControlFlag.CONTROLLER_STC)

    bench.command("pause")
    wait_until(lambda: not capture_view(bench)["running"])
    # And the idle cadence comes back with it.
    assert bench.loop.call(bench._poll_interval) == bench_module.STATUS_POLL_S


def test_a_switching_converter_still_locks_the_panel_while_streaming(bench):
    """The interlock is about the PWM enables, not about who owns the port."""
    connect_virtual(bench)
    bench.command("set_mode", {"mode": "stream"})
    wait_until(lambda: samples(bench))
    assert view(bench)["control"]["arch_enabled"]

    # As if somebody had thrown the enable on the board.
    throw_switches(bench, BoardStatus.PWM_SC)
    assert not view(bench)["control"]["arch_enabled"]
    before = panel_state(bench)
    refused(bench, "set_arch", {"index": 1})
    assert panel_state(bench) == before
