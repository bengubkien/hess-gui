"""Hardware tags define converter identity independently of GUI/protocol enums."""
import pytest

from gui.acquisition import capture
from gui.bench import _PI_GROUPS, _STC_GROUPS
from gui.serial_protocol import telemetry
from gui.serial_protocol.commands import BoardStatus, ControlFlag
from gui.serial_protocol.framing import Op, Register, Status
from gui.serial_protocol.virtual_port import VIRTUAL_PORT_ID, VirtualHessPort

from helpers import connect_virtual, refused, view, wait_until


def test_hardware_tags_own_the_controls_and_numbered_telemetry():
    pi = {caption: (path, rows) for caption, path, rows in _PI_GROUPS}
    stc = {caption: (path, rows) for caption, path, rows in _STC_GROUPS}
    battery = "Converter 1 · Battery"
    sc = "Converter 2 · Supercapacitor"
    assert pi[battery][0] == "v_sc → i_bat"
    assert pi[sc][0] == "v_bus → i_sc"
    assert stc[battery][0] == "s → d_1"
    assert stc[sc][0] == "s → d_2"
    assert pi[battery][1][0][0] == ControlFlag.CASCADE_VSC
    assert pi[sc][1][0][0] == ControlFlag.CASCADE_VBUS
    assert stc[battery][1][0][0] == ControlFlag.CROSS_SURFACE_BAT
    assert stc[sc][1][0][0] == ControlFlag.CROSS_SURFACE_SC
    assert BoardStatus.PWM_BAT == 0x01
    assert BoardStatus.PWM_SC == 0x02
    for number, side in ((1, "bat"), (2, "sc")):
        assert f"s_{side}_selected" in telemetry.BY_NAME[f"s_{number}"].source
        assert f"alpha_{side}_live" in telemetry.BY_NAME[f"alpha_{number}"].source
        assert f"lambda_{side}_live" in telemetry.BY_NAME[f"lambda_{number}"].source


def test_semantic_registers_and_flags_keep_their_existing_addresses():
    assert (Register.I_SC_REF, Register.I_BAT_REF, Register.V_SC_REF,
            Register.V_BUS_REF) == (0x10, 0x11, 0x12, 0x13)
    assert (Register.LAMBDA_SC, Register.ALPHA_SC, Register.LAMBDA_BAT,
            Register.ALPHA_BAT) == (0x20, 0x21, 0x22, 0x23)
    assert (ControlFlag.CASCADE_VBUS, ControlFlag.CASCADE_VSC,
            ControlFlag.ADAPTIVE_SC, ControlFlag.ADAPTIVE_BAT,
            ControlFlag.CROSS_SURFACE_SC, ControlFlag.CROSS_SURFACE_BAT) == (
                0x02, 0x04, 0x10, 0x20, 0x100, 0x200)


def test_protocol_mapping_version_is_read_only(virtual_port):
    answer = virtual_port.read_register(0x71)
    assert answer.ok and answer.value == 3 == telemetry.PROTOCOL_VERSION
    answer = virtual_port.write_register(0x71, 2)
    assert answer.status == Status.READ_ONLY and answer.value == 3


@pytest.mark.parametrize("legacy_status,legacy_value", [
    (Status.BAD_ADDR, 0), (Status.OK, 2), (Status.OK, 4)])
def test_capture_refuses_incompatible_mapping_before_writing(
        virtual_port, monkeypatch, legacy_status, legacy_value):
    writes = []
    original = virtual_port._apply

    def legacy(op, address, value):
        if op == Op.WRITE:
            writes.append((address, value))
        if address == 0x71:
            return legacy_status, legacy_value
        return original(op, address, value)

    monkeypatch.setattr(virtual_port, "_apply", legacy)
    with pytest.raises(capture.TelemetryError, match="incompatible converter mapping"):
        capture.start(virtual_port, telemetry.mask_of(["d_1", "s_1"]))
    assert writes == []
    assert not virtual_port._running


@pytest.mark.parametrize("legacy_status,legacy_value", [
    (Status.BAD_ADDR, 0), (Status.OK, 2), (Status.OK, 4)])
def test_bench_refuses_an_old_or_unknown_converter_mapping(
        bench, monkeypatch, legacy_status, legacy_value):
    original = VirtualHessPort._apply
    writes = []
    opened = []

    def legacy(self, op, address, value):
        if self not in opened:
            opened.append(self)
        if op == Op.WRITE:
            writes.append((address, value))
        if address == 0x71:
            return legacy_status, legacy_value
        return original(self, op, address, value)

    monkeypatch.setattr(VirtualHessPort, "_apply", legacy)
    bench.command("connect", {"port": VIRTUAL_PORT_ID})
    wait_until(lambda: "Incompatible converter mapping" in
               bench.loop.call(lambda: bench.status[0]))

    assert writes == []
    assert bench.board_status is None
    assert not view(bench)["control"]["arch_enabled"]
    assert bench.loop.call(lambda: bench._poll_handle) is None
    # The link is let go, not left open behind a refused connection.
    assert bench.port is None and not any(port.is_open for port in opened)
    # And with no board there is nothing to write a reference to.
    refused(bench, "load_reference", {"channel": "v_bus", "value": 24.0})


@pytest.mark.parametrize("raw_status,expected", [
    (0x01, "converter 1 (battery)"), (0x02, "converter 2 (supercapacitor)")])
def test_raw_board_switch_bits_name_the_correct_hardware_stage(
        bench, raw_status, expected):
    connect_virtual(bench)
    bench.port.pwm_enable = raw_status
    bench.loop.call(bench._poll)                # as if the timer had fired

    control = view(bench)["control"]
    assert expected in control["arch_tip"]
    assert "converter 2" in control["gains"]["LAMBDA_SC"]["tip"]
    assert "converter 1" in control["gains"]["LAMBDA_BAT"]["tip"]
