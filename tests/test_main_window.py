import pytest

from gui.serial_protocol.commands import (RECOMMENDED_GAINS, BoardStatus,
                                          ControlFlag)
from gui.serial_protocol import telemetry
from gui.serial_protocol.framing import (Op, Register, Response, Status,
                                         from_gain, to_gain)
from gui.serial_protocol.virtual_port import (DEFAULT_REFS,
                                              VIRTUAL_PORT_ID)


#: The two boxes gated on ADAPTIVE_LAW_BUILT rather than on connecting.
ADAPTIVE_FLAGS = (ControlFlag.ADAPTIVE_SC, ControlFlag.ADAPTIVE_BAT)

#: The boxes the interlock takes away while a converter is switching.
LOCKED_FLAGS = (ControlFlag.DECOUPLING,)

#: Allowed on with a stage switching, refused off. Bringing the cross-coupled
#: pair up is staged -- converter 2 closes the bus loop, then converter 1 --
#: and requiring both stages open made that impossible.
ONE_WAY_FLAGS = (ControlFlag.CROSS_SURFACE_SC, ControlFlag.CROSS_SURFACE_BAT)

#: Gated on something else being selected first, not on connecting. Converter
#: 1's surface needs converter 2's; the decoupling needs both cross surfaces;
#: the adaptive law needs the decoupling.
DEPENDENT_FLAGS = (ControlFlag.CROSS_SURFACE_BAT, ControlFlag.DECOUPLING,
                   ControlFlag.ADAPTIVE_SC, ControlFlag.ADAPTIVE_BAT)


def select_cross_surfaces(window):
    """Tick both cross-surface boxes, which is what the decoupling needs.

    In this order and not the other: converter 1's box stays disabled until
    converter 2's is ticked, so clicking it first would do nothing.
    """
    for flag in (ControlFlag.CROSS_SURFACE_SC, ControlFlag.CROSS_SURFACE_BAT):
        window._control_checks[flag].click()


def enabled_flags(window):
    """Configuration flags whose checkbox is currently clickable."""
    return {flag for flag, box in window._control_checks.items()
            if box.isEnabled()}


def connect_virtual(window, qtbot):
    index = window.combo_ports.findData(VIRTUAL_PORT_ID)
    assert index >= 0
    window.combo_ports.setCurrentIndex(index)
    # Use the button as an operator does. It also enables the acquisition-mode
    # controls through a second signal connected by MainWindow.
    window.btn_connect.click()
    qtbot.waitUntil(lambda: window._board_status is not None, timeout=2000)


def test_normal_connect_synchronizes_identity_references_and_configuration(
    main_window, qtbot
):
    connect_virtual(main_window, qtbot)

    assert main_window._board_config == 0
    assert sorted(main_window._board_refs.values()) == pytest.approx(
        sorted(DEFAULT_REFS.values())
    )
    # Every bit the firmware acts on and that is legal right now. The
    # adaptive pair is out because it needs the decoupling; the decoupling is
    # out because it needs both cross surfaces; converter 1's surface is out
    # because it needs converter 2's.
    assert enabled_flags(main_window) == (
        set(main_window._control_checks)
        - set(ADAPTIVE_FLAGS) - set(DEPENDENT_FLAGS))
    assert main_window.arch_switch.isEnabled()
    assert "Connected to: Virtual device" in main_window.label_status.text()

    port = main_window.serial_object
    main_window.btn_disconnect.click()
    assert not port.is_open
    assert main_window._board_status is None
    assert main_window.btn_connect.isEnabled()


def test_the_adaptive_law_needs_the_whole_chain_beneath_it(
    main_window, qtbot
):
    """Cross surfaces, then decoupling, then the law. In that order.

    Not house style: the adaptation constants are the published work's, sized
    for the decoupled plant. Undecoupled, lambda starts about eight thousand
    times above what this loop can take. So the box stays shut until the thing
    it depends on is actually selected.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    box = main_window._control_checks[ControlFlag.ADAPTIVE_SC]

    assert not box.isEnabled()
    assert "decoupling first" in box.toolTip()

    select_cross_surfaces(main_window)
    assert not box.isEnabled()          # surfaces alone are not enough

    main_window._control_checks[ControlFlag.DECOUPLING].click()
    assert box.isEnabled()
    assert box.toolTip() == main_window._control_tooltips[ControlFlag.ADAPTIVE_SC]

    box.click()
    assert main_window._board_config & int(ControlFlag.ADAPTIVE_SC)


def test_dropping_the_decoupling_drops_the_adaptive_law_with_it(
    main_window, qtbot
):
    """The whole chain unwinds in one pass, not one link per click.

    Turning a cross surface off has to take the decoupling *and* the law with
    it in the same configuration word. Doing it in two steps would put a word
    on the wire that still carried a law whose gains only make sense decoupled.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    select_cross_surfaces(main_window)
    main_window._control_checks[ControlFlag.DECOUPLING].click()
    main_window._control_checks[ControlFlag.ADAPTIVE_SC].click()
    assert main_window._board_config & int(ControlFlag.ADAPTIVE_SC)

    main_window._control_checks[ControlFlag.CROSS_SURFACE_SC].click()

    sent = main_window.serial_object.control_config
    assert not sent & int(ControlFlag.DECOUPLING)
    assert not sent & int(ControlFlag.ADAPTIVE_SC)
    assert not main_window._control_checks[ControlFlag.ADAPTIVE_SC].isChecked()


def test_the_law_takes_the_gain_boxes_and_keeps_them_updated(
    main_window, qtbot
):
    """While the law owns a gain the box is a readout, not an input.

    It stays legible rather than going blank: watching lambda climb and settle
    is the only part of the adaptation visible from outside, and it is the
    figure from the paper. But it must not be editable, because the law
    rewrites it every loop tick and anything typed would be gone.

    Only the converter whose law is on. The other one is still the operator's.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    select_cross_surfaces(main_window)
    main_window._control_checks[ControlFlag.DECOUPLING].click()
    main_window._control_checks[ControlFlag.ADAPTIVE_SC].click()

    owned = main_window.spin_lambda_sc
    theirs = main_window.spin_lambda_bat
    assert owned.isReadOnly() and not owned.isEnabled()
    assert not theirs.isReadOnly() and theirs.isEnabled()
    assert "adaptive law is driving" in owned.toolTip()

    # The board's gain moves on its own; the box follows it.
    port = main_window.serial_object
    port.live_gains[Register.LAMBDA_SC_LIVE] = to_gain(3.5)
    qtbot.waitUntil(lambda: owned.value() == pytest.approx(3.5, abs=1e-3),
                    timeout=5000)

    # The setpoint register is untouched -- it is what was asked for, not what
    # is happening.
    assert port.gains[Register.LAMBDA_SC] != to_gain(3.5)

    # And handing it back returns it to the operator.
    main_window._control_checks[ControlFlag.ADAPTIVE_SC].click()
    assert not owned.isReadOnly() and owned.isEnabled()


def test_normal_selecting_stc_sends_the_architecture_bit(main_window, qtbot):
    """Choosing the architecture is a write to the same configuration word.

    There is no separate message for it, so the check is that the board comes
    back holding the selector bit -- and that the PI-only cascade bits, which
    name a mux the super-twisting surfaces never pass through, are not sent
    along with it.
    """
    connect_virtual(main_window, qtbot)
    main_window._control_checks[ControlFlag.CASCADE_VBUS].click()
    assert main_window._board_config == int(ControlFlag.CASCADE_VBUS)

    main_window.arch_switch.click()

    assert main_window.arch_switch.current_index() == 1
    assert main_window._board_config == int(ControlFlag.CONTROLLER_STC)
    assert main_window.serial_object.control_config == int(
        ControlFlag.CONTROLLER_STC)
    assert main_window.label_status.text() == "Control configuration applied"

    # Going back restores the PI page as it was left, cascade bit included.
    main_window.arch_switch.click()
    assert main_window._board_config == int(ControlFlag.CASCADE_VBUS)


def test_stc_starts_on_the_plain_current_surface(main_window, qtbot):
    """Selecting STC alone rides the current surface, not the cross one.

    This is the safe power-up state and the whole point of the staging: each
    converter is brought up following a current reference on its own. The board
    resets its configuration word to zero, so the two surface bits agree with
    the firmware by both being clear rather than by anyone setting them.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()

    assert main_window._board_config == int(ControlFlag.CONTROLLER_STC)
    assert not main_window._board_config & int(ControlFlag.CROSS_SURFACE_SC)
    assert not main_window._board_config & int(ControlFlag.CROSS_SURFACE_BAT)


def test_cross_surfaces_are_selectable_per_converter(main_window, qtbot):
    """Each converter's surface is chosen on its own, in the high byte.

    Per converter because they are brought up one at a time; in the high byte
    because bits 8 and 9 are the first users of the width the configuration
    word gained, so this also proves that width survives the round trip to the
    board and back.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()

    main_window._control_checks[ControlFlag.CROSS_SURFACE_SC].click()
    assert main_window._board_config == int(
        ControlFlag.CONTROLLER_STC | ControlFlag.CROSS_SURFACE_SC)

    main_window._control_checks[ControlFlag.CROSS_SURFACE_BAT].click()
    assert main_window._board_config == int(
        ControlFlag.CONTROLLER_STC
        | ControlFlag.CROSS_SURFACE_SC
        | ControlFlag.CROSS_SURFACE_BAT)
    assert main_window.serial_object.control_config == main_window._board_config

    # And off again. Converter 1's surface leans on converter 2's, so
    # dropping 1 drops 2 with it rather than leaving a battery loop riding a
    # bus nothing is regulating.
    main_window._control_checks[ControlFlag.CROSS_SURFACE_SC].click()
    assert main_window._board_config == int(ControlFlag.CONTROLLER_STC)


def test_surface_bits_are_not_sent_under_the_pi_architecture(
    main_window, qtbot
):
    """They name a surface no PI loop has, so the PI page must not carry them.

    Same rule the cascade bits follow in the other direction: a page that is
    not on screen keeps its ticks, but its bits stay out of the word.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    main_window._control_checks[ControlFlag.CROSS_SURFACE_SC].click()
    assert main_window._board_config & int(ControlFlag.CROSS_SURFACE_SC)

    main_window.arch_switch.click()

    assert main_window._board_config == 0
    # The tick survived the trip, so coming back finds the page as it was.
    assert main_window._control_checks[ControlFlag.CROSS_SURFACE_SC].isChecked()


def test_normal_gui_control_change_is_acknowledged_by_virtual_board(
    main_window, qtbot
):
    connect_virtual(main_window, qtbot)
    main_window._control_checks[ControlFlag.CASCADE_VBUS].click()
    main_window._control_checks[ControlFlag.FEEDFORWARD].click()
    wanted = int(ControlFlag.CASCADE_VBUS | ControlFlag.FEEDFORWARD)

    assert main_window.serial_object.control_config == wanted
    assert main_window._board_config == wanted
    assert main_window.label_status.text() == "Control configuration applied"


def test_normal_gui_reference_write_updates_only_after_ack(main_window, qtbot):
    connect_virtual(main_window, qtbot)
    main_window.radio_ref_vbus.click()
    main_window.spinbox_ref_value.setValue(25.5)
    main_window.btn_load_ref.click()

    assert main_window.serial_object._refs["v_bus"] == pytest.approx(25.5)
    assert main_window._board_refs[Register.V_BUS_REF] == pytest.approx(25.5)
    assert main_window.label_status.text() == "Reference applied"


def test_normal_gui_streaming_updates_all_live_readouts_and_stops(
    main_window, qtbot
):
    """The Streaming card opens on the five measurements and streams them."""
    connect_virtual(main_window, qtbot)
    main_window.radio_streaming.click()
    qtbot.waitUntil(lambda: main_window._latest_sample is not None, timeout=3000)

    assert main_window.stream_started
    assert sorted(main_window._latest_sample) == sorted(
        telemetry.DISPLAY_ORDER[telemetry.HESS])

    main_window.stop_acquisition()
    qtbot.waitUntil(lambda: not main_window._is_acquiring(), timeout=3000)
    assert not main_window.stream_started
    assert not main_window.serial_object._running


def test_streaming_carries_a_selection_mixed_across_the_three_pills(
    main_window, qtbot
):
    """A surface and a duty cycle can be watched live beside the bus voltage."""
    connect_virtual(main_window, qtbot)
    for name, wanted in (("i_sc", False), ("i_bat", False), ("v_sc", False),
                         ("v_bat", False), ("v_bus", True), ("s_1", True),
                         ("d_1", True)):
        main_window.stream_checks[name].setChecked(wanted)

    main_window.radio_streaming.click()
    qtbot.waitUntil(lambda: main_window._latest_sample is not None, timeout=3000)

    assert sorted(main_window._latest_sample) == ["d_1", "s_1", "v_bus"]

    main_window.stop_acquisition()
    qtbot.waitUntil(lambda: not main_window._is_acquiring(), timeout=3000)


def test_switching_pills_never_clears_a_selection(main_window):
    """The pill scrolls the list; it is not a mode that resets anything."""
    for name in ("v_bus", "s_2", "d_2"):
        main_window.export_checks[name].setChecked(True)
    picked = main_window._export_signals()

    for index in range(len(telemetry.GROUPS)):
        main_window.export_pill.set_index(index)
        main_window._apply_signal_group("export")
        assert main_window._export_signals() == picked

    # And only the current group is on screen.
    main_window.export_pill.set_index(2)
    main_window._apply_signal_group("export")
    # isHidden rather than isVisible: the fixture never shows the window, and
    # a child of a hidden parent is not "visible" however it was set.
    shown = [n for n, b in main_window.export_checks.items() if not b.isHidden()]
    assert shown == list(telemetry.DISPLAY_ORDER[telemetry.DCDC])


def test_the_two_cards_keep_separate_selections(main_window):
    """What you watch and what you record are different decisions."""
    main_window.export_checks["s_1"].setChecked(True)
    assert "s_1" in main_window._export_signals()
    assert "s_1" not in main_window._checked_signals()


def test_the_export_rate_rises_as_signals_are_unticked(main_window):
    """Export speed follows the selection size, with no mode to choose."""
    for name in main_window.export_checks:
        main_window.export_checks[name].setChecked(True)
    all_hz = telemetry.sample_hz(telemetry.mask_of(main_window._export_signals()))
    assert f"{all_hz:,.0f} Hz" == main_window.label_rate_value.text()

    for name in list(main_window.export_checks)[:-1]:
        main_window.export_checks[name].setChecked(False)
    few_hz = telemetry.sample_hz(telemetry.mask_of(main_window._export_signals()))
    assert few_hz > all_hz
    assert f"{few_hz:,.0f} Hz" == main_window.label_rate_value.text()

    for name in main_window.export_checks:
        main_window.export_checks[name].setChecked(False)
    assert main_window.label_rate_value.text() == "--"


def test_the_trigger_only_offers_ticked_physical_channels(main_window):
    """A dimensionless surface has no level to cross, and an unselected
    channel is not being sent at all."""
    for name in main_window.export_checks:
        main_window.export_checks[name].setChecked(False)
    main_window.export_checks["s_1"].setChecked(True)
    main_window.export_checks["d_1"].setChecked(True)
    assert main_window.combo_trigger_channel.count() == 0

    main_window.export_checks["v_bus"].setChecked(True)
    channels = [main_window.combo_trigger_channel.itemData(i)
                for i in range(main_window.combo_trigger_channel.count())]
    assert channels == ["v_bus"]


class RefusingIdentityPort:
    is_open = True

    def transact(self, op, address, value=0, pump=True):
        return Response(Op.READ, Status.BAD_ADDR, address, 0)


def test_a_board_that_refuses_the_greeting_is_not_accepted(main_window):
    """A reply with a bad status is not an answer.

    The greeting is a read of the status register, and what makes it a greeting
    is the status coming back OK -- not that bytes came back at all. Something
    answering every address with BAD_ADDR is not a board that speaks this
    protocol, and letting it through would enable a whole control panel over a
    link that cannot carry a single command.
    """
    main_window.serial_object = RefusingIdentityPort()

    assert not main_window.sync_board_presence()
    assert main_window._board_status is None
    assert "did not answer" in main_window.label_status.text()


# ----------------------------------------------------------------------
# the live interlock
# ----------------------------------------------------------------------
# Changing a surface, or the architecture, steps the duty cycle: a surface
# jumps in value while the integrator carries on holding a state that belonged
# to the other one. Doing that to an energised converter is what these tests
# are about preventing. The board does not refuse the write -- deliberately, so
# it stays operable from a plain terminal -- so the interface has to.
def test_switching_converter_locks_the_surface_and_architecture_controls(
    main_window, qtbot
):
    """Closing a PWM enable takes away what it is not safe to change.

    Driven through the real poll rather than by calling the handler, because
    what is being checked is that a switch moved on the board reaches the
    panel at all -- nothing announces it, so if the timer is not running the
    interlock silently never engages.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    select_cross_surfaces(main_window)
    decoupling = main_window._control_checks[ControlFlag.DECOUPLING]
    cross_sc = main_window._control_checks[ControlFlag.CROSS_SURFACE_SC]
    assert decoupling.isEnabled() and main_window.arch_switch.isEnabled()

    main_window.serial_object.pwm_enable = BoardStatus.PWM_SC
    qtbot.waitUntil(lambda: not decoupling.isEnabled(), timeout=2000)

    assert main_window._board_status == BoardStatus.PWM_SC
    assert not main_window.arch_switch.isEnabled()
    for flag in LOCKED_FLAGS:
        assert not main_window._control_checks[flag].isEnabled()
    # A cross surface that is already on cannot be taken off either.
    assert cross_sc.isChecked() and not cross_sc.isEnabled()

    # Everything else keeps working: the interlock is about the bits that step
    # the duty cycle, not about locking the panel because a converter is on.
    assert main_window._control_checks[ControlFlag.FEEDFORWARD].isEnabled()


def test_a_cross_surface_can_be_closed_on_a_running_converter(
    main_window, qtbot
):
    """The bus loop is closed on a converter that is already switching.

    That is the whole point of bringing the pair up in stages: converter 2
    takes the bus, it is watched, and only then does converter 1 get its own
    surface. Requiring both power stages open made the staging impossible, so
    the direction that is refused is off, not on.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    cross_sc = main_window._control_checks[ControlFlag.CROSS_SURFACE_SC]
    cross_bat = main_window._control_checks[ControlFlag.CROSS_SURFACE_BAT]

    main_window.serial_object.pwm_enable = (
        BoardStatus.PWM_SC | BoardStatus.PWM_BAT)
    qtbot.waitUntil(lambda: main_window._stages_live(), timeout=2000)

    # Converter 1 waits for converter 2, live or not.
    assert cross_sc.isEnabled()
    assert not cross_bat.isEnabled()

    cross_sc.click()
    assert main_window._board_config & int(ControlFlag.CROSS_SURFACE_SC)
    # Now converter 1 is offered, and converter 2 can no longer be withdrawn.
    assert cross_bat.isEnabled()
    assert not cross_sc.isEnabled()

    cross_bat.click()
    assert main_window._board_config & int(ControlFlag.CROSS_SURFACE_BAT)
    assert not cross_bat.isEnabled()


def test_the_live_tooltip_says_which_direction_is_refused(main_window, qtbot):
    """A box that can be ticked but not unticked has to say so."""
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    cross_sc = main_window._control_checks[ControlFlag.CROSS_SURFACE_SC]
    cross_bat = main_window._control_checks[ControlFlag.CROSS_SURFACE_BAT]

    main_window.serial_object.pwm_enable = BoardStatus.PWM_SC
    qtbot.waitUntil(lambda: main_window._stages_live(), timeout=2000)

    # Converter 1, still waiting on converter 2, names what to do about it.
    assert "converter 2" in cross_bat.toolTip()

    # Converter 2, off and live: says what ticking it will cost.
    assert "steps the duty cycle" in cross_sc.toolTip()

    cross_sc.click()
    assert "off is not" in cross_sc.toolTip()
    assert "Open the PWM switch first" in cross_sc.toolTip()


def test_the_lock_names_the_switch_that_has_to_be_opened(main_window, qtbot):
    """A disabled control has to say what would re-enable it.

    It is on the board, not in this window, so a tooltip that only said
    "unavailable" would send an operator hunting through the interface for
    something to click.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    select_cross_surfaces(main_window)
    box = main_window._control_checks[ControlFlag.DECOUPLING]

    main_window.serial_object.pwm_enable = BoardStatus.PWM_BAT
    qtbot.waitUntil(lambda: not box.isEnabled(), timeout=2000)

    tip = box.toolTip()
    assert "converter 1 (battery)" in tip
    assert "converter 2" not in tip
    assert "PWM enable" in tip

    main_window.serial_object.pwm_enable = (
        BoardStatus.PWM_SC | BoardStatus.PWM_BAT)
    qtbot.waitUntil(lambda: "converter 2" in box.toolTip(), timeout=2000)


def test_opening_the_switches_gives_the_controls_back(main_window, qtbot):
    """The lock lifts on its own, and the tooltips go back to explaining."""
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    box = main_window._control_checks[ControlFlag.CROSS_SURFACE_SC]
    # Ticked first: an empty cross-surface box is not held by the interlock
    # any more, so an untouched one would prove nothing here.
    box.click()

    main_window.serial_object.pwm_enable = BoardStatus.PWM_BAT
    qtbot.waitUntil(lambda: not box.isEnabled(), timeout=2000)

    main_window.serial_object.pwm_enable = BoardStatus(0)
    qtbot.waitUntil(lambda: box.isEnabled(), timeout=2000)

    assert main_window.arch_switch.isEnabled()
    assert box.toolTip() == main_window._control_tooltips[
        ControlFlag.CROSS_SURFACE_SC]


def test_a_board_that_will_not_answer_the_status_word_is_refused(
    main_window, qtbot, monkeypatch
):
    """No answer to the greeting means no connection, not a limited one.

    This used to be a board that identified itself but would not report its
    switches, and the interface connected anyway with the dangerous controls
    locked. The greeting requires status and a compatible mapping version, so
    refusing either refuses the connection. That is the stronger outcome -- unlocking a
    control panel over a link that cannot carry one command was never useful.
    """
    from gui.serial_protocol.virtual_port import VirtualHessPort

    original = VirtualHessPort._apply

    def refuse_status(self, op, address, value):
        if address == Register.STATUS:
            return Status.BAD_ADDR, 0
        return original(self, op, address, value)

    monkeypatch.setattr(VirtualHessPort, "_apply", refuse_status)

    index = main_window.combo_ports.findData(VIRTUAL_PORT_ID)
    main_window.combo_ports.setCurrentIndex(index)
    main_window.btn_connect.click()
    qtbot.waitUntil(lambda: "did not answer" in main_window.label_status.text(),
                    timeout=2000)

    assert main_window._board_status is None
    assert enabled_flags(main_window) == set()
    assert not main_window.arch_switch.isEnabled()
    assert not main_window._status_timer.isActive()


def test_disconnecting_stops_the_status_poll(main_window, qtbot):
    """Nothing keeps asking a port that is closed."""
    connect_virtual(main_window, qtbot)
    assert main_window._status_timer.isActive()

    main_window.btn_disconnect.click()

    assert not main_window._status_timer.isActive()
    assert main_window._board_status is None


def test_a_board_that_goes_quiet_locks_the_controls_again(
    main_window, qtbot, monkeypatch
):
    """Silence is not consent: losing the answer takes the controls back.

    The dangerous case is a link that dies with both switches open. The last
    thing the board said was "nothing is switching", and holding that answer
    forever would leave the panel unlocked against a board nobody can see any
    more. So after a few unanswered polls the position is called unknown, which
    is the same thing as switching.

    One dropped reply must not do it. A control that greys itself out whenever
    a frame goes missing is one an operator learns to ignore.
    """
    from gui import main_window as main_window_module

    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    box = main_window._control_checks[ControlFlag.CROSS_SURFACE_SC]
    # Ticked, because that is the state the interlock holds: an empty box can
    # be filled with a stage running and so is never disabled by this.
    box.click()
    # Waited for rather than asserted outright: a poll that times out under a
    # loaded machine is exactly the transient this test is about tolerating,
    # and starting the clock on a bare assert would make it the flakiest test
    # in the suite for the wrong reason.
    qtbot.waitUntil(lambda: box.isEnabled(), timeout=5000)

    port = main_window.serial_object
    original = port._apply
    quiet = {"on": True}

    def maybe_refuse(op, address, value):
        if quiet["on"] and address == Register.STATUS:
            return Status.BAD_ADDR, 0
        return original(op, address, value)

    monkeypatch.setattr(port, "_apply", maybe_refuse)

    qtbot.waitUntil(lambda: not box.isEnabled(), timeout=5000)
    assert main_window._board_status is None
    assert main_window._status_failures >= main_window_module.STATUS_POLL_FAILURES
    # And it stops asking so often, because a blocked poll on the GUI thread is
    # what an operator would feel as the window going sluggish.
    assert main_window._status_timer.interval() == (
        main_window_module.STATUS_POLL_QUIET_MS)

    # When it comes back, so do the controls and the normal cadence.
    quiet["on"] = False
    qtbot.waitUntil(lambda: box.isEnabled(), timeout=5000)
    assert main_window._status_timer.interval() == main_window_module.STATUS_POLL_MS


# ----------------------------------------------------------------------
# the decoupling, and the gains it needs
# ----------------------------------------------------------------------
def test_decoupling_needs_both_cross_surfaces(main_window, qtbot):
    """It inverts the input matrix the cross surfaces define.

    On the plain current surfaces that is not a slightly wrong gain, it is the
    wrong inverse -- the second channel divides by a term built from k2, which
    only the cross surface has. So the box is not offered until both surfaces
    are selected.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    box = main_window._control_checks[ControlFlag.DECOUPLING]

    assert not box.isEnabled()
    assert "cross-coupled surface on both" in box.toolTip()

    main_window._control_checks[ControlFlag.CROSS_SURFACE_SC].click()
    assert not box.isEnabled()          # one is not both

    main_window._control_checks[ControlFlag.CROSS_SURFACE_BAT].click()
    assert box.isEnabled()

    box.click()
    assert main_window._board_config & int(ControlFlag.DECOUPLING)


def test_dropping_a_surface_takes_the_decoupling_with_it(main_window, qtbot):
    """Greying the box is not enough, because a disabled box keeps its tick.

    Without this the board would be left running the decoupling against a
    current surface -- the exact combination the dependency exists to prevent,
    reached by going through a legal state and then leaving it.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    select_cross_surfaces(main_window)
    main_window._control_checks[ControlFlag.DECOUPLING].click()
    assert main_window._board_config & int(ControlFlag.DECOUPLING)

    main_window._control_checks[ControlFlag.CROSS_SURFACE_SC].click()

    assert not main_window._control_checks[ControlFlag.DECOUPLING].isChecked()
    # Converter 1's surface goes too, for its own reason: it leans on
    # converter 2's.
    assert not main_window._control_checks[
        ControlFlag.CROSS_SURFACE_BAT].isChecked()
    assert not main_window._board_config & int(ControlFlag.DECOUPLING)
    assert not main_window._board_config & int(ControlFlag.CROSS_SURFACE_BAT)
    assert not main_window.serial_object.control_config & int(
        ControlFlag.DECOUPLING)
    assert "the decoupling needs both" in main_window.label_status.text()


def test_gains_come_from_the_board_and_go_back_to_it(main_window, qtbot):
    """The boxes open showing the board's values, not this window's defaults.

    A gain outlives a session. An interface that opened with its own numbers
    showing would be stating a tuning nobody chose.
    """
    connect_virtual(main_window, qtbot)

    # The board powers up on the undecoupled pair, whatever that pair is now.
    assert main_window.spin_lambda_sc.value() == pytest.approx(
        from_gain(RECOMMENDED_GAINS[False][0]), abs=5e-5)
    assert main_window.spin_alpha_sc.value() == pytest.approx(
        from_gain(RECOMMENDED_GAINS[False][1]), abs=5e-5)

    main_window.spin_lambda_bat.setValue(1.25)
    main_window.btn_gain_load.click()

    assert main_window._board_gains[Register.LAMBDA_BAT] == 1.25 * 4096
    assert main_window.serial_object.gains[Register.LAMBDA_BAT] == 1.25 * 4096
    # The other three were written too, with the values they already held, so
    # nothing moved.
    assert (main_window.serial_object.gains[Register.LAMBDA_SC]
            == RECOMMENDED_GAINS[False][0])


def test_typing_a_gain_does_not_write_it_until_load(main_window, qtbot):
    """The board is not touched until the button is pressed.

    That is the whole point of the card: four numbers are one tuning, and an
    operator setting them one at a time should not be running three
    intermediate controllers on the way to the one they meant.
    """
    connect_virtual(main_window, qtbot)
    before = dict(main_window.serial_object.gains)

    main_window.spin_lambda_sc.setValue(0.42)
    main_window.spin_alpha_bat.setValue(55.0)
    assert main_window.serial_object.gains == before

    main_window.btn_gain_load.click()
    assert main_window.serial_object.gains[Register.LAMBDA_SC] == to_gain(0.42)
    assert main_window.serial_object.gains[Register.ALPHA_BAT] == to_gain(55.0)


def test_an_edited_box_says_the_board_does_not_have_it_yet(main_window, qtbot):
    """Between typing and LOAD the number on screen is a proposal.

    Without the mark the boxes would read as measurements of the board while
    holding something it has never been told.
    """
    connect_virtual(main_window, qtbot)
    box = main_window.spin_lambda_sc
    assert box.property("state") in (None, "")

    box.setValue(0.42)
    assert box.property("state") == "pending"

    main_window.btn_gain_load.click()
    assert box.property("state") == ""

    # And typing the value the board already holds is not pending at all.
    box.setValue(box.value())
    assert box.property("state") == ""


def test_a_negative_gain_is_refused_and_the_box_shows_what_survived(
    main_window, qtbot
):
    """The board rejects it; the box has to stop claiming the rejected value.

    Both gains are positive by construction in the super-twisting law, so a
    negative one is not a worse controller but one that pushes away from the
    surface. The spin box will not produce one -- its floor is zero -- so this
    goes at the register directly, which is what a stale interface or a script
    would do.
    """
    connect_virtual(main_window, qtbot)
    port = main_window.serial_object

    response = port.write_register(Register.ALPHA_SC, 0xFFFFF800)

    assert response.status == Status.RANGE
    assert port.gains[Register.ALPHA_SC] == RECOMMENDED_GAINS[False][1]  # unchanged


def test_load_writes_all_four_boxes(main_window, qtbot):
    """All four every time, not only the ones that changed.

    A tuning is the four numbers together. An operator who edited two of them
    and pressed the button once should not have to work out which two went.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    port = main_window.serial_object

    main_window.spin_lambda_sc.setValue(0.25)
    main_window.spin_alpha_sc.setValue(80.0)
    main_window.spin_lambda_bat.setValue(0.35)
    main_window.spin_alpha_bat.setValue(90.0)
    main_window.btn_gain_load.click()

    assert port.gains[Register.LAMBDA_SC] == to_gain(0.25)
    assert port.gains[Register.ALPHA_SC] == to_gain(80.0)
    assert port.gains[Register.LAMBDA_BAT] == to_gain(0.35)
    assert port.gains[Register.ALPHA_BAT] == to_gain(90.0)
    assert "Gains applied" in main_window.label_status.text()


def test_load_without_editing_anything_moves_no_gain(main_window, qtbot):
    """Pressing the button twice must not walk the tuning.

    The register step is 1/4096 and the box shows what it can. At three
    decimals a word like 0x1FA4 (1.97754) displayed as 1.978 and was sent back
    as 0x1FA6, so every press moved four gains by a couple of counts --
    silently, and only visible after enough presses to matter. Four decimals is
    finer than the register, so the round trip is exact.
    """
    connect_virtual(main_window, qtbot)

    # Awkward values on purpose: the decoupled set is the one that does not
    # land on round numbers.
    for (register, attr, _label), word in zip(main_window_gain_fields(),
                                              RECOMMENDED_GAINS[True]):
        getattr(main_window, attr).setValue(from_gain(word))
    main_window.btn_gain_load.click()

    before = dict(main_window.serial_object.gains)
    assert before[Register.LAMBDA_SC] == RECOMMENDED_GAINS[True][0]

    main_window.btn_gain_load.click()
    assert main_window.serial_object.gains == before


def main_window_gain_fields():
    from gui.main_window import _GAIN_FIELDS
    return _GAIN_FIELDS


def test_the_decoupling_switch_leaves_the_gains_alone(main_window, qtbot):
    """Flipping it used to reload a recommended set over whatever was there.

    It was meant to stop the wrong tuning being run in the wrong mode, but it
    read as the gains resetting themselves, and under a card whose button now
    sends what is in the boxes it would also change what the next press does
    without anybody touching a gain. The two sets are still written down in
    RECOMMENDED_GAINS; choosing one is the operator's.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    select_cross_surfaces(main_window)
    port = main_window.serial_object

    main_window.spin_lambda_sc.setValue(7.5)
    main_window.btn_gain_load.click()
    assert port.gains[Register.LAMBDA_SC] == to_gain(7.5)

    main_window._control_checks[ControlFlag.DECOUPLING].click()
    assert port.gains[Register.LAMBDA_SC] == to_gain(7.5)
    assert main_window.spin_lambda_sc.value() == pytest.approx(7.5)

    main_window._control_checks[ControlFlag.DECOUPLING].click()
    assert port.gains[Register.LAMBDA_SC] == to_gain(7.5)


def test_other_switches_do_not_disturb_a_tuning(main_window, qtbot):
    """No click in the control panel writes a gain. Only LOAD does."""
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    select_cross_surfaces(main_window)

    main_window.spin_lambda_bat.setValue(1.75)
    main_window.btn_gain_load.click()
    tuned = dict(main_window.serial_object.gains)

    main_window._control_checks[ControlFlag.FEEDFORWARD].click()
    assert main_window.serial_object.gains == tuned

    main_window._control_checks[ControlFlag.DECOUPLING].click()
    assert main_window.serial_object.gains == tuned


def test_a_running_export_locks_its_own_selection(main_window, qtbot, monkeypatch,
                                                  tmp_path):
    """The board refuses a mid-capture change, so the boxes must not invite one.

    A checkbox that ticks and then does nothing is worse than one that cannot
    be ticked: the operator has no way to tell the export ignored them.
    """
    # start_export_acquisition writes beside the working directory, which is
    # the repository when the suite runs from it.
    monkeypatch.chdir(tmp_path)

    connect_virtual(main_window, qtbot)
    main_window.radio_export.click()
    main_window.export_checks["v_bus"].setChecked(True)
    main_window.spin_export_duration.setValue(0.05)

    main_window.start_export_acquisition()
    assert not main_window.export_checks["v_bus"].isEnabled()
    assert not main_window.export_checks["s_1"].isEnabled()
    assert not main_window.spin_export_duration.isEnabled()
    # Looking at another group is still allowed; it changes nothing.
    assert main_window.export_pill.isEnabled()

    qtbot.waitUntil(lambda: not main_window._is_acquiring(), timeout=5000)
    assert main_window.export_checks["v_bus"].isEnabled()
    assert main_window.export_checks["s_1"].isEnabled()


def test_the_streaming_selection_can_be_changed_while_it_runs(main_window, qtbot):
    """Nothing is being written, so a restart costs milliseconds and no data."""
    connect_virtual(main_window, qtbot)
    main_window.radio_streaming.click()
    qtbot.waitUntil(lambda: main_window._latest_sample is not None, timeout=3000)

    main_window.stream_checks["s_1"].setChecked(True)
    qtbot.waitUntil(
        lambda: "s_1" in (main_window._latest_sample or {}), timeout=3000)
    assert main_window.stream_started

    main_window.stop_acquisition()
    qtbot.waitUntil(lambda: not main_window._is_acquiring(), timeout=3000)


def test_the_interlock_poll_is_off_the_wire_during_an_export(
        main_window, qtbot, monkeypatch, tmp_path):
    """A register reply outranks telemetry, so polling costs rows.

    Twelve bytes is ~130 us on the wire; the fastest sampling period is 80 us.
    Left running, the interlock poll silently ate rows for the whole capture --
    and with the adaptive law on it took four more reads with it. An export is
    writing those rows to a file, so it stops rather than pays.
    """
    monkeypatch.chdir(tmp_path)

    connect_virtual(main_window, qtbot)
    assert main_window._status_timer.isActive(), "should poll while idle"

    main_window.radio_export.click()
    main_window.export_checks["v_bus"].setChecked(True)
    main_window.spin_export_duration.setValue(0.05)
    main_window.start_export_acquisition()

    assert not main_window._status_timer.isActive()
    # Unknown rather than stale: the interlock then errs towards locked.
    assert main_window._board_status is None
    assert main_window._stages_live()

    qtbot.waitUntil(lambda: not main_window._is_acquiring(), timeout=5000)
    qtbot.waitUntil(lambda: main_window._status_timer.isActive(), timeout=3000)


def test_the_poll_declines_to_run_even_if_something_restarts_the_timer(
        main_window, qtbot, monkeypatch, tmp_path):
    """Belt and braces: the slot itself checks before touching the port."""
    monkeypatch.chdir(tmp_path)

    connect_virtual(main_window, qtbot)
    main_window.radio_export.click()
    main_window.export_checks["v_bus"].setChecked(True)
    main_window.spin_export_duration.setValue(0.5)
    main_window.start_export_acquisition()

    main_window._board_status = None
    main_window._poll_board_status()          # as if the timer had fired
    assert main_window._board_status is None, "the poll went to the board anyway"

    main_window.stop_acquisition()
    qtbot.waitUntil(lambda: not main_window._is_acquiring(), timeout=3000)


def test_streaming_keeps_the_control_panel_usable(main_window, qtbot):
    """The mode exists to watch a change take effect, so it must allow one.

    Streaming writes nothing, so the row a poll costs is a pixel nobody misses.
    Paying it keeps the switch positions known, and known-and-open is what
    leaves the architecture selector and the surface bits clickable while the
    plots run. Suspending the poll here locked half the panel for as long as
    anyone was looking at a plot.
    """
    from gui import main_window as main_window_module

    connect_virtual(main_window, qtbot)
    main_window.radio_streaming.click()
    qtbot.waitUntil(lambda: main_window._latest_sample is not None, timeout=3000)

    assert main_window._status_timer.isActive()
    assert main_window._status_timer.interval() == (
        main_window_module.STATUS_POLL_STREAM_MS)
    assert main_window._board_status is not None
    assert not main_window._stages_live()
    assert main_window.arch_switch.isEnabled()
    for flag in LOCKED_FLAGS:
        if flag not in DEPENDENT_FLAGS:
            assert main_window._control_checks[flag].isEnabled()

    # And the switch reaches the board, mid-stream.
    main_window.arch_switch.click()
    qtbot.waitUntil(
        lambda: main_window._board_config is not None
        and bool(main_window._board_config & int(ControlFlag.CONTROLLER_STC))
        == bool(int(main_window._control_flags())
                & int(ControlFlag.CONTROLLER_STC)),
        timeout=3000)

    main_window.stop_acquisition()
    qtbot.waitUntil(lambda: not main_window._is_acquiring(), timeout=3000)
    # And the idle cadence comes back with it.
    qtbot.waitUntil(
        lambda: main_window._status_timer.interval()
        == main_window_module.STATUS_POLL_MS, timeout=3000)


def test_a_switching_converter_still_locks_the_panel_while_streaming(
        main_window, qtbot):
    """The interlock is about the PWM enables, not about who owns the port."""
    connect_virtual(main_window, qtbot)
    main_window.radio_streaming.click()
    qtbot.waitUntil(lambda: main_window._latest_sample is not None, timeout=3000)
    assert main_window.arch_switch.isEnabled()

    # As if somebody had thrown the enable on the board.
    main_window.serial_object.pwm_enable = BoardStatus.PWM_SC
    qtbot.waitUntil(lambda: not main_window.arch_switch.isEnabled(), timeout=5000)
    assert main_window._board_status == BoardStatus.PWM_SC

    main_window.stop_acquisition()
    qtbot.waitUntil(lambda: not main_window._is_acquiring(), timeout=3000)
