import time

import pytest

from interfaz.calibration import calibrate
from interfaz.serial_protocol.commands import (BoardStatus, Command,
                                               ControlFlag)
from interfaz.serial_protocol.framing import (
    CONFIG_MASK,
    Op,
    Register,
    Status,
    frame,
    from_fixed,
    to_fixed,
)
from interfaz.serial_protocol.protocol import HessSerialPort
from interfaz.serial_protocol.virtual_port import (
    CHANNELS,
    DEFAULT_REFS,
)


def wait_for_packets(port, command, timeout=1.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        packets = port.read_packets({command}, block=False)
        if packets:
            return packets
        time.sleep(0.002)
    raise AssertionError(f"no telemetry received for command {command}")


def pump_responses(port, timeout=0.2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        port.read_packets(block=False)
        responses = port.take_responses()
        if responses:
            return responses
        time.sleep(0.002)
    return []


def test_normal_identity_and_initial_registers(virtual_port):
    # The status register is what the interface greets a board with now: any
    # read coming back OK is what says something on the other end understands
    # these frames at all.
    hello = virtual_port.read_register(Register.STATUS)
    assert hello.ok
    assert virtual_port.read_register(Register.CONFIG).value == 0

    for name, register in {
        "i_sc": Register.I_SC_REF,
        "i_bat": Register.I_BAT_REF,
        "v_bus": Register.V_BUS_REF,
        "v_sc": Register.V_SC_REF,
    }.items():
        response = virtual_port.read_register(register)
        assert response.ok
        assert response.as_float == pytest.approx(DEFAULT_REFS[name], abs=1e-6)


def test_normal_configuration_and_signed_reference_writes(virtual_port):
    flags = int(ControlFlag.CASCADE_VBUS | ControlFlag.FEEDFORWARD)
    config = virtual_port.write_register(Register.CONFIG, flags)
    reference = virtual_port.write_register(
        Register.I_BAT_REF, to_fixed(-2.25) & 0xFFFFFFFF
    )

    assert config.ok and config.value == flags
    assert virtual_port.control_config == flags
    assert reference.ok
    assert reference.as_float == pytest.approx(-2.25)
    assert from_fixed(virtual_port.read_register(Register.I_BAT_REF).value) == pytest.approx(
        -2.25
    )


def test_retired_capability_register_is_refused(virtual_port):
    """0x72 is gone from the firmware, so it is gone here.

    The capability word used to live there. A synthetic board that still
    answered it would let the interface keep reading a register the real board
    would refuse, which is the one way this stand-in can mislead.

    0x70, which held the protocol version, is not tested here: the status
    register took the address over.
    """
    response = virtual_port.read_register(0x72)

    assert not response.ok
    assert response.status == Status.BAD_ADDR


def test_status_register_reports_the_pwm_switches(virtual_port):
    """0x70 mirrors the two enables, one bit each, in converter order."""
    assert virtual_port.read_register(Register.STATUS).value == 0

    virtual_port.pwm_enable = BoardStatus.PWM_SC
    assert virtual_port.read_register(Register.STATUS).value == 1

    virtual_port.pwm_enable = BoardStatus.PWM_BAT
    assert virtual_port.read_register(Register.STATUS).value == 2

    virtual_port.pwm_enable = BoardStatus.PWM_SC | BoardStatus.PWM_BAT
    status = virtual_port.read_register(Register.STATUS)
    assert status.ok and status.value == 3


def test_status_register_cannot_be_written(virtual_port):
    """The enables are physical switches; the host does not get to set them.

    If it could, the interface could unlock its own interlock by writing the
    answer it wanted -- which would make the whole mechanism decorative.
    """
    virtual_port.pwm_enable = BoardStatus.PWM_BAT

    response = virtual_port.write_register(Register.STATUS, 0)

    assert response.status == Status.READ_ONLY
    assert response.value == int(BoardStatus.PWM_BAT)
    assert virtual_port.pwm_enable == BoardStatus.PWM_BAT


def test_configuration_register_keeps_sixteen_bits_and_masks_the_rest(virtual_port):
    """Bits 8-15 are stored, and anything above them is refused visibly.

    Nothing reads the high byte yet. What is being checked is that it survives
    the round trip, so that the first flag to claim one of those bits does not
    also have to discover that the register never kept it.
    """
    high = virtual_port.write_register(Register.CONFIG, 0x0100)
    assert high.ok and high.value == 0x0100
    assert virtual_port.read_register(Register.CONFIG).value == 0x0100

    overflow = virtual_port.write_register(Register.CONFIG, 0xDEADBEEF)
    assert overflow.ok
    assert overflow.value == 0xDEADBEEF & CONFIG_MASK == 0xBEEF
    assert virtual_port.control_config == 0xBEEF


@pytest.mark.parametrize("command", list(CHANNELS))
def test_every_normal_stream_mode_produces_valid_calibrated_samples(
    virtual_port, command
):
    virtual_port.reset_stream()
    response = virtual_port.write_register(Register.STREAM, command)
    assert response.ok and response.value == command

    key, payload = wait_for_packets(virtual_port, command)[-1]
    words = HessSerialPort.words(payload)
    values = [calibrate(key, index, word) for index, word in enumerate(words)]

    assert key == command
    assert len(words) == len(CHANNELS[command])
    assert all(0 <= word <= 0x0FFF for word in words)
    normal_ranges = {
        "i_sc": (-3.0, 3.0),
        "i_bat": (0.0, 3.0),
        "v_bus": (22.0, 26.0),
        "v_sc": (8.0, 16.0),
        "v_bat": (22.0, 26.0),
    }
    assert all(
        normal_ranges[channel][0] <= value <= normal_ranges[channel][1]
        for channel, value in zip(CHANNELS[command], values)
    )


def test_all_stream_values_are_in_expected_normal_operating_ranges(virtual_port):
    assert virtual_port.write_register(Register.STREAM, Command.ALL).ok
    key, payload = wait_for_packets(virtual_port, Command.ALL)[-1]
    values = [
        calibrate(key, index, word)
        for index, word in enumerate(HessSerialPort.words(payload))
    ]

    expected_ranges = [(-3.0, 3.0), (0.0, 3.0), (22.0, 26.0), (8.0, 16.0), (22.0, 26.0)]
    assert all(low <= value <= high for value, (low, high) in zip(values, expected_ranges))


def test_split_command_is_applied_only_when_the_frame_is_complete(virtual_port):
    command = frame(Op.WRITE, Register.CONFIG, 0x88)

    virtual_port.write(command[:4])
    assert virtual_port.control_config == 0
    assert pump_responses(virtual_port, timeout=0.02) == []

    virtual_port.write(command[4:])
    response = pump_responses(virtual_port)[0]
    assert response.ok and response.value == 0x88
    assert virtual_port.control_config == 0x88


def test_corrupted_command_has_no_ack_and_changes_no_state(virtual_port):
    command = bytearray(frame(Op.WRITE, Register.CONFIG, 0xFF))
    command[-1] ^= 1

    virtual_port.write(command)

    assert pump_responses(virtual_port, timeout=0.08) == []
    assert virtual_port.control_config == 0


@pytest.mark.parametrize(
    ("op", "register", "value", "status"),
    [
        (Op.READ, 0x69, 0, Status.BAD_ADDR),
        (Op.WRITE, Register.STATUS, 9, Status.READ_ONLY),
        (Op.READ, 0x71, 0, Status.BAD_ADDR),   # retired build identifier
        (Op.WRITE, Register.STREAM, 8, Status.RANGE),
    ],
)
def test_invalid_register_operations_are_explicitly_refused(
    virtual_port, op, register, value, status
):
    response = virtual_port.transact(op, register, value)

    assert not response.ok
    assert response.status == status
