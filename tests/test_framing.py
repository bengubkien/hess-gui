import pytest

from interfaz.serial_protocol.framing import (
    CRC_VECTORS,
    FIXED_SCALE,
    Op,
    Register,
    Response,
    Status,
    crc16,
    frame,
    from_fixed,
    parse_frame,
    parse_response,
    read_frame,
    response_packet,
    to_fixed,
    write_frame,
)


@pytest.mark.parametrize(("covered", "expected"), CRC_VECTORS)
def test_crc_matches_shared_firmware_vectors(covered, expected):
    assert crc16(covered) == expected


@pytest.mark.parametrize("value", [-12.5, -0.125, 0.0, 1.5, 12.0, 24.0, 48.25])
def test_normal_fixed_point_values_round_trip(value):
    assert from_fixed(to_fixed(value) & 0xFFFFFFFF) == pytest.approx(
        value, abs=1 / FIXED_SCALE
    )


def test_fixed_point_conversion_clamps_instead_of_wrapping():
    assert to_fixed(1e9) == (1 << 31) - 1
    assert to_fixed(-1e9) == -(1 << 31)


def test_normal_read_and_write_frames_parse_back_to_the_same_command():
    value = to_fixed(24.0)

    assert parse_frame(write_frame(Register.V_BUS_REF, value)) == (
        Op.WRITE,
        Register.V_BUS_REF,
        value,
    )
    assert parse_frame(read_frame(Register.V_BUS_REF)) == (
        Op.READ,
        Register.V_BUS_REF,
        0,
    )


def test_bad_command_crc_is_rejected():
    damaged = bytearray(frame(Op.WRITE, Register.CONFIG, 4))
    damaged[-1] ^= 0x01

    assert parse_frame(bytes(damaged)) is None


def test_normal_acknowledgement_round_trip():
    packet = response_packet(Op.WRITE, Status.OK, Register.I_BAT_REF, to_fixed(-1.25))
    response = parse_response(packet[2:])

    assert response == Response(
        Op.WRITE,
        Status.OK,
        Register.I_BAT_REF,
        to_fixed(-1.25) & 0xFFFFFFFF,
    )
    assert response.ok
    assert response.as_float == pytest.approx(-1.25)
    assert response.describe() == "applied"


def test_bad_acknowledgement_crc_is_rejected():
    packet = bytearray(response_packet(Op.READ, Status.OK, Register.CONFIG, 0))
    packet[-1] ^= 0x80

    assert parse_response(bytes(packet[2:])) is None
