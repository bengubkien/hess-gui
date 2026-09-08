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
LOCKED_FLAGS = (ControlFlag.CROSS_SURFACE_SC, ControlFlag.CROSS_SURFACE_BAT,
                ControlFlag.DECOUPLING)

#: Gated on something else being selected first, not on connecting. The
#: decoupling needs both cross surfaces; the adaptive law needs the decoupling.
DEPENDENT_FLAGS = (ControlFlag.DECOUPLING,
                   ControlFlag.ADAPTIVE_SC, ControlFlag.ADAPTIVE_BAT)


def select_cross_surfaces(window):
    """Tick both cross-surface boxes, which is what the decoupling needs."""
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
    # Every bit the firmware acts on is clickable. The adaptive pair is not:
    # ADAPTIVE_LAW_BUILT is False, matching a firmware that does not
    # instantiate the module.
    # Every bit the firmware acts on and that is legal right now. The
    # adaptive pair is out because ADAPTIVE_LAW_BUILT is False; the decoupling
    # is out because it needs both cross-coupled surfaces first.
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

    # And back off again, one at a time.
    main_window._control_checks[ControlFlag.CROSS_SURFACE_SC].click()
    assert main_window._board_config == int(
        ControlFlag.CONTROLLER_STC | ControlFlag.CROSS_SURFACE_BAT)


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
    """Closing a PWM enable takes away everything that would bump the duty.

    Driven through the real poll rather than by calling the handler, because
    what is being checked is that a switch moved on the board reaches the
    panel at all -- nothing announces it, so if the timer is not running the
    interlock silently never engages.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    box = main_window._control_checks[ControlFlag.CROSS_SURFACE_SC]
    assert box.isEnabled() and main_window.arch_switch.isEnabled()

    main_window.serial_object.pwm_enable = BoardStatus.PWM_SC
    qtbot.waitUntil(lambda: not box.isEnabled(), timeout=2000)

    assert main_window._board_status == BoardStatus.PWM_SC
    assert not main_window.arch_switch.isEnabled()
    for flag in LOCKED_FLAGS:
        assert not main_window._control_checks[flag].isEnabled()

    # Everything else keeps working: the interlock is about the bits that step
    # the duty cycle, not about locking the panel because a converter is on.
    assert main_window._control_checks[ControlFlag.FEEDFORWARD].isEnabled()


def test_the_lock_names_the_switch_that_has_to_be_opened(main_window, qtbot):
    """A disabled control has to say what would re-enable it.

    It is on the board, not in this window, so a tooltip that only said
    "unavailable" would send an operator hunting through the interface for
    something to click.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    box = main_window._control_checks[ControlFlag.CROSS_SURFACE_BAT]

    main_window.serial_object.pwm_enable = BoardStatus.PWM_BAT
    qtbot.waitUntil(lambda: not box.isEnabled(), timeout=2000)

    tip = box.toolTip()
    assert "converter 2 (battery)" in tip
    assert "converter 1" not in tip
    assert "PWM enable" in tip

    main_window.serial_object.pwm_enable = (
        BoardStatus.PWM_SC | BoardStatus.PWM_BAT)
    qtbot.waitUntil(lambda: "converter 1" in box.toolTip(), timeout=2000)


def test_opening_the_switches_gives_the_controls_back(main_window, qtbot):
    """The lock lifts on its own, and the tooltips go back to explaining."""
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    box = main_window._control_checks[ControlFlag.CROSS_SURFACE_SC]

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
    locked. There is no such board now: the greeting *is* the status read, so
    refusing it refuses everything. That is the stronger outcome -- unlocking a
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
    assert not main_window._board_config & int(ControlFlag.DECOUPLING)
    assert not main_window.serial_object.control_config & int(
        ControlFlag.DECOUPLING)
    assert "needs both cross-coupled" in main_window.label_status.text()


def test_gains_come_from_the_board_and_go_back_to_it(main_window, qtbot):
    """The boxes open showing the board's values, not this window's defaults.

    A gain outlives a session. An interface that opened with its own numbers
    showing would be stating a tuning nobody chose.
    """
    connect_virtual(main_window, qtbot)

    # The board powers up on the undecoupled pair, whatever that pair is now.
    assert main_window.spin_lambda_sc.value() == pytest.approx(
        from_gain(RECOMMENDED_GAINS[False][0]), abs=5e-4)
    assert main_window.spin_alpha_sc.value() == pytest.approx(
        from_gain(RECOMMENDED_GAINS[False][1]), abs=5e-4)

    main_window.spin_lambda_bat.setValue(1.25)
    main_window.spin_lambda_bat.editingFinished.emit()

    assert main_window._board_gains[Register.LAMBDA_BAT] == 1.25 * 4096
    assert main_window.serial_object.gains[Register.LAMBDA_BAT] == 1.25 * 4096
    # And the others were left alone.
    assert (main_window.serial_object.gains[Register.LAMBDA_SC]
            == RECOMMENDED_GAINS[False][0])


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


def test_the_preset_button_loads_the_set_that_matches_the_mode(
    main_window, qtbot
):
    """Two sets, and no single factor between them, so somebody has to choose.

    The button is that choice made explicit. It is not wired to the decoupling
    switch, because toggling that to compare would then silently throw away
    whatever had been tuned.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()

    # Undecoupled: the set the board already powers up with.
    main_window.spin_lambda_sc.setValue(7.5)
    main_window.spin_lambda_sc.editingFinished.emit()
    main_window.btn_gain_preset.click()

    # Read from the table rather than spelled out: the undecoupled pair moved
    # when the super-twisting integrator was fixed, and a literal here is one
    # more place for the next move to go stale.
    assert main_window.spin_lambda_sc.value() == pytest.approx(
        from_gain(RECOMMENDED_GAINS[False][0]), abs=5e-4)
    assert (main_window.serial_object.gains[Register.LAMBDA_SC]
            == RECOMMENDED_GAINS[False][0])
    assert "undecoupled" in main_window.label_status.text()

    # Decoupled: the published set, and the board gets it bit for bit.
    select_cross_surfaces(main_window)
    main_window._control_checks[ControlFlag.DECOUPLING].click()
    main_window.btn_gain_preset.click()

    wanted = RECOMMENDED_GAINS[True]
    assert main_window.serial_object.gains[Register.LAMBDA_SC] == wanted[0]
    assert main_window.serial_object.gains[Register.ALPHA_SC] == wanted[1]
    assert main_window.serial_object.gains[Register.LAMBDA_BAT] == wanted[2]
    assert main_window.serial_object.gains[Register.ALPHA_BAT] == wanted[3]
    assert main_window.spin_alpha_sc.value() == pytest.approx(
        from_gain(wanted[1]), abs=1e-3)
    assert "decoupled" in main_window.label_status.text()


def test_leaving_a_gain_box_alone_does_not_move_the_gain(main_window, qtbot):
    """A register step is 1/4096; the box shows three decimals. They do not
    round-trip.

    8100 counts displays as 1.978, and reading 1.978 back gives 8102. Without
    care, tabbing through the panel would walk every gain a couple of counts
    each time -- silently, and only visibly after enough passes to matter.
    """
    connect_virtual(main_window, qtbot)
    main_window.btn_gain_preset.click()          # undecoupled set
    select_cross_surfaces(main_window)
    main_window._control_checks[ControlFlag.DECOUPLING].click()
    main_window.btn_gain_preset.click()          # decoupled set: awkward values

    before = dict(main_window.serial_object.gains)
    assert before[Register.LAMBDA_SC] == RECOMMENDED_GAINS[True][0]

    # Focus in and out of every box, touching nothing.
    for _register, attr, _label in main_window_gain_fields():
        getattr(main_window, attr).editingFinished.emit()

    assert main_window.serial_object.gains == before


def main_window_gain_fields():
    from gui.main_window import _GAIN_FIELDS
    return _GAIN_FIELDS


def test_the_gains_follow_the_decoupling_switch_both_ways(main_window, qtbot):
    """Ticking the decoupling loads its gains, and unticking loads the others.

    Overwriting whatever was there is the point, not a side effect. The two
    sets are not interchangeable and there is no single factor between them, so
    running one in the other's mode is not a slight mistuning -- it is the
    wrong controller, on a panel whose switches all say the right thing.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    select_cross_surfaces(main_window)
    port = main_window.serial_object

    # Something deliberately wrong, to prove it gets replaced.
    main_window.spin_lambda_sc.setValue(7.5)
    main_window.spin_lambda_sc.editingFinished.emit()
    assert port.gains[Register.LAMBDA_SC] == to_gain(7.5)

    main_window._control_checks[ControlFlag.DECOUPLING].click()

    wanted = RECOMMENDED_GAINS[True]
    assert port.gains[Register.LAMBDA_SC] == wanted[0]
    assert port.gains[Register.ALPHA_SC] == wanted[1]
    assert port.gains[Register.LAMBDA_BAT] == wanted[2]
    assert port.gains[Register.ALPHA_BAT] == wanted[3]
    assert "loaded the decoupled gains" in main_window.label_status.text()

    # And back the other way.
    main_window._control_checks[ControlFlag.DECOUPLING].click()

    assert port.gains[Register.LAMBDA_SC] == RECOMMENDED_GAINS[False][0]
    assert "loaded the undecoupled gains" in main_window.label_status.text()


def test_other_switches_do_not_disturb_a_tuning(main_window, qtbot):
    """Only the decoupling moves the gains, and only when it changes.

    If any click in the panel reloaded them, ticking feedforward would throw
    away a tuning session -- which is the failure this whole mechanism exists
    to prevent, arriving from the other direction.
    """
    connect_virtual(main_window, qtbot)
    main_window.arch_switch.click()
    select_cross_surfaces(main_window)
    main_window._control_checks[ControlFlag.DECOUPLING].click()

    main_window.spin_lambda_bat.setValue(1.75)
    main_window.spin_lambda_bat.editingFinished.emit()
    tuned = dict(main_window.serial_object.gains)

    main_window._control_checks[ControlFlag.FEEDFORWARD].click()
    assert main_window.serial_object.gains == tuned

    # And clicking a cross surface that is already on changes nothing either.
    main_window._control_checks[ControlFlag.CROSS_SURFACE_BAT].click()   # off
    main_window._control_checks[ControlFlag.CROSS_SURFACE_BAT].click()   # on
    # Turning it off dropped the decoupling, which reloaded the undecoupled
    # set; turning it back on does not re-tick the decoupling, so the gains
    # stay where that left them rather than bouncing.
    assert main_window.serial_object.gains[Register.LAMBDA_BAT] == (
        RECOMMENDED_GAINS[False][2])


def test_the_preset_button_still_says_what_it_loaded(main_window, qtbot):
    """clicked emits a bool, and PyQt feeds it to the first optional argument.

    That argument is `announce`, so connecting the slot directly turned the
    button silent -- it still worked, it just stopped telling you which set it
    had loaded. Worth pinning: it is invisible from the behaviour of the gains.
    """
    connect_virtual(main_window, qtbot)
    main_window.btn_gain_preset.click()
    assert "Loaded the undecoupled gains" in main_window.label_status.text()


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
