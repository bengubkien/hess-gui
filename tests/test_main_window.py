import pytest

from interfaz.serial_protocol.commands import ControlFlag
from interfaz.serial_protocol.framing import Op, Register, Response, Status
from interfaz.serial_protocol.virtual_port import (DEFAULT_REFS,
                                                   VIRTUAL_BUILD_ID,
                                                   VIRTUAL_PORT_ID)


#: The two boxes gated on ADAPTIVE_LAW_BUILT rather than on connecting.
ADAPTIVE_FLAGS = (ControlFlag.ADAPTIVE_SC, ControlFlag.ADAPTIVE_BAT)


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
    qtbot.waitUntil(lambda: window._board_build is not None, timeout=2000)


def test_normal_connect_synchronizes_identity_references_and_configuration(
    main_window, qtbot
):
    connect_virtual(main_window, qtbot)

    assert main_window._board_build == VIRTUAL_BUILD_ID
    assert main_window._board_config == 0
    assert sorted(main_window._board_refs.values()) == pytest.approx(
        sorted(DEFAULT_REFS.values())
    )
    # Every bit the firmware acts on is clickable. The adaptive pair is not:
    # ADAPTIVE_LAW_BUILT is False, matching a firmware that does not
    # instantiate the module.
    assert enabled_flags(main_window) == (
        set(main_window._control_checks) - set(ADAPTIVE_FLAGS))
    assert main_window.arch_switch.isEnabled()
    assert "Connected to: Virtual device" in main_window.label_status.text()

    port = main_window.serial_object
    main_window.btn_disconnect.click()
    assert not port.is_open
    assert main_window._board_build is None
    assert main_window.btn_connect.isEnabled()


def test_adaptive_boxes_open_when_the_firmware_instantiates_the_law(
    main_window, qtbot, monkeypatch
):
    """Flipping ADAPTIVE_LAW_BUILT is all it takes to offer the gain law.

    The board is not consulted and cannot be: it accepts and acknowledges those
    two bits whether or not any module reads them. So the check is that the one
    constant standing in for that knowledge is wired to the two boxes, and that
    they describe the law again instead of why they were unavailable.

    main_window imports the name, so it is the copy in that module's namespace
    that has to be patched; patching framing would not be seen.
    """
    from interfaz import main_window as main_window_module

    monkeypatch.setattr(main_window_module, "ADAPTIVE_LAW_BUILT", True)
    connect_virtual(main_window, qtbot)

    assert enabled_flags(main_window) == set(main_window._control_checks)
    for flag in ADAPTIVE_FLAGS:
        assert main_window._control_checks[flag].toolTip() == (
            main_window._control_tooltips[flag])
        assert "detector tube" in main_window._control_checks[flag].toolTip()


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
    connect_virtual(main_window, qtbot)
    main_window.radio_streaming.click()
    qtbot.waitUntil(lambda: main_window._latest_sample is not None, timeout=3000)

    assert main_window.stream_started
    assert list(main_window._latest_sample) == [
        "Supercapacitor current",
        "Battery current",
        "Bus voltage",
        "Supercapacitor voltage",
        "Battery voltage",
    ]

    main_window.stop_acquisition()
    qtbot.waitUntil(lambda: not main_window._is_acquiring(), timeout=3000)
    assert not main_window.stream_started
    assert main_window.serial_object._command is None


class RefusingIdentityPort:
    is_open = True

    def transact(self, op, address, value=0, pump=True):
        return Response(Op.READ, Status.BAD_ADDR, address, 0)


def test_identity_read_with_error_status_is_not_accepted(main_window):
    main_window.serial_object = RefusingIdentityPort()

    assert not main_window.sync_board_identity()
    assert main_window._board_build is None
    assert "did not identify itself" in main_window.label_status.text()
