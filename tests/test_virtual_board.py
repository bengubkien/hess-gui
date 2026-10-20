import time

import pytest

from gui.serial_protocol import telemetry
from gui.serial_protocol.commands import BoardStatus, ControlFlag
from gui.serial_protocol.framing import (
    CONFIG_MASK,
    Op,
    Register,
    Status,
    frame,
    from_fixed,
    to_fixed,
)
from gui.acquisition.row_assembler import RowAssembler
from gui.serial_protocol.virtual_port import DEFAULT_REFS


def wait_for_rows(port, mask, timeout=1.0):
    """Start telemetry on ``mask`` and return the rows that come back."""
    assert port.write_register(Register.STREAM, 0).ok
    port.reset_stream()
    assert port.write_register(Register.TELEM_SEL, mask).ok
    assert port.write_register(Register.STREAM, 1).ok

    assembler = RowAssembler(mask)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = assembler.feed(port.read_packets(assembler.keys, block=False))
        if rows:
            return [sample.raw for sample in rows]
        time.sleep(0.002)
    raise AssertionError(f"no telemetry received for selection {mask:#06x}")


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
    # The greeting checks both physical switch state and mapping version.
    hello = virtual_port.read_register(Register.STATUS)
    assert hello.ok
    assert virtual_port.read_register(Register.PROTOCOL).value == 3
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
    assert virtual_port.read_register(Register.STATUS).value == 2

    virtual_port.pwm_enable = BoardStatus.PWM_BAT
    assert virtual_port.read_register(Register.STATUS).value == 1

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


#: What a healthy converter reads. The synthetic board swings around its
#: references, so anything outside these is a decoding fault rather than an
#: unusual operating point.
NORMAL_RANGES = {
    "i_sc": (-3.0, 3.0),
    "i_bat": (0.0, 3.0),
    "v_bus": (22.0, 26.0),
    "v_sc": (8.0, 16.0),
    "v_bat": (22.0, 26.0),
    "s_1": (-1.0, 1.0),
    "s_2": (-1.0, 1.0),
    "alpha_1": (5.0, 15.0),
    "lambda_1": (0.0, 1.0),
    "alpha_2": (5.0, 15.0),
    "lambda_2": (0.0, 1.0),
    "d_1": (0.0, 1.0),
    "d_2": (0.0, 1.0),
}


@pytest.mark.parametrize("name", [s.name for s in telemetry.CANONICAL])
def test_every_signal_alone_decodes_into_its_normal_range(virtual_port, name):
    """One signal at a time: the narrowest selection the board can be given."""
    mask = telemetry.mask_of([name])
    row = wait_for_rows(virtual_port, mask)[-1]
    value = telemetry.decode_row(row)[name]

    low, high = NORMAL_RANGES[name]
    assert low <= value <= high


def test_the_whole_selection_arrives_as_one_row(virtual_port):
    """Thirteen signals, four packets, reassembled into a single instant."""
    names = [s.name for s in telemetry.CANONICAL]
    mask = telemetry.mask_of(names)
    assert len(telemetry.plan(mask)) == 4

    row = wait_for_rows(virtual_port, mask)[-1]
    values = telemetry.decode_row(row)

    assert sorted(values) == sorted(names)
    for name, value in values.items():
        low, high = NORMAL_RANGES[name]
        assert low <= value <= high, f"{name} = {value}"


def test_a_mixed_selection_spans_the_three_groups(virtual_port):
    """The example from the brief: bus voltage, a surface, a duty cycle."""
    names = ["v_bus", "s_1", "d_1"]
    row = wait_for_rows(virtual_port, telemetry.mask_of(names))[-1]
    assert sorted(telemetry.decode_row(row)) == sorted(names)


def test_the_board_reports_the_divider_the_interface_predicts(virtual_port):
    """A disagreement here would be a wrong time axis and nothing else."""
    for names in (["v_bus"], ["s_1"], ["i_sc", "v_bus"],
                  [s.name for s in telemetry.CANONICAL]):
        mask = telemetry.mask_of(names)
        assert virtual_port.write_register(Register.STREAM, 0).ok
        assert virtual_port.write_register(Register.TELEM_SEL, mask).ok
        answer = virtual_port.read_register(Register.TELEM_DIV)
        assert answer.ok and answer.value == telemetry.divider(mask)


def test_the_selection_mask_is_masked_to_thirteen_bits(virtual_port):
    reply = virtual_port.write_register(Register.TELEM_SEL, 0xFFFFFFFF)
    assert reply.ok and reply.value == 0x1FFF


def test_nothing_is_sent_before_a_selection_is_made(virtual_port):
    """An empty plan produces no packets, exactly as the firmware does."""
    virtual_port.reset_stream()
    assert virtual_port.write_register(Register.TELEM_SEL, 0).ok
    assert virtual_port.write_register(Register.STREAM, 1).ok
    time.sleep(0.05)
    assert virtual_port.read_packets(block=False) == []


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
        (Op.WRITE, Register.PROTOCOL, 2, Status.READ_ONLY),
        (Op.WRITE, Register.STREAM, 8, Status.RANGE),
    ],
)
def test_invalid_register_operations_are_explicitly_refused(
    virtual_port, op, register, value, status
):
    response = virtual_port.transact(op, register, value)

    assert not response.ok
    assert response.status == status


def test_a_transaction_takes_only_its_own_reply(virtual_port):
    """Two askers can be waiting at once -- the status poll while a capture
    starts or stops -- and neither may throw the other's answer away.

    Before, every transaction emptied the reply queue on the way in and took
    whatever it found on the way out, so a poll landing in the middle of a
    capture's start could make the start fail with a firmware-mismatch error.
    """
    virtual_port.send_frame(Op.READ, Register.STATUS)    # someone else's ask
    assert virtual_port.read_register(Register.PROTOCOL).value == 3
    assert [r.address for r in pump_responses(virtual_port)] == [
        Register.STATUS]
