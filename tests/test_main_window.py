import pytest

from interfaz.serial_protocol.commands import ControlFlag
from interfaz.serial_protocol.framing import Op, PROTO_VERSION, Register, Response, Status
from interfaz.serial_protocol.virtual_port import DEFAULT_REFS, VIRTUAL_PORT_ID


def connect_virtual(window, qtbot):
    index = window.combo_ports.findData(VIRTUAL_PORT_ID)
    assert index >= 0
    window.combo_ports.setCurrentIndex(index)
    # Use the button as an operator does. It also enables the acquisition-mode
    # controls through a second signal connected by MainWindow.
    window.btn_connect.click()
    qtbot.waitUntil(lambda: window._board_identity is not None, timeout=2000)


def test_normal_connect_synchronizes_identity_references_and_configuration(
    main_window, qtbot
):
    connect_virtual(main_window, qtbot)

    assert main_window._board_identity == (PROTO_VERSION, 0, 0)
    assert main_window._board_config == 0
    assert sorted(main_window._board_refs.values()) == pytest.approx(
        sorted(DEFAULT_REFS.values())
    )
    assert all(box.isEnabled() for box in main_window._control_checks.values())
    assert not main_window.arch_switch.isEnabled()
    assert "Connected to: Virtual device" in main_window.label_status.text()

    port = main_window.serial_object
    main_window.btn_disconnect.click()
    assert not port.is_open
    assert main_window._board_identity is None
    assert main_window.btn_connect.isEnabled()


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
    assert main_window._board_identity is None
    assert "did not identify itself" in main_window.label_status.text()
