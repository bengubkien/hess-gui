"""@brief FPGA command frames, KLV key-4 replies, register map, and CRC-16/MODBUS.
@ingroup serial_protocol

Authoritative host-side definition paired with
`hess-regulation/src/rtl/communication/uart/uart_rx_decoder.v`. Both implementations
are pinned against each other by `CRC_VECTORS`, duplicated verbatim in
`tb_crc16.v`.

@verbatim
  Command (9 B, PC -> FPGA):
    AA | OP | ADDR | V3 | V2 | V1 | V0 | CRC_LO | CRC_HI

  Reply (12 B, FPGA -> PC, KLV key 4):
    FF | 4A | OP | STATUS | ADDR_H | ADDR_L | V3 V2 V1 V0 | CRC_LO CRC_HI
@endverbatim

- `0xAA` sync cannot be forged by a stuck line (`0x00`/`0xFF`) and distinguishes
  PC -> board frames from `0xFF`-prefixed telemetry packets.
- CRC-16/MODBUS (reflected polynomial `0xA001`, init `0xFFFF`) covers all
  preceding bytes (sync/KLV header included) and travels **low byte first**.
- Frames that fail CRC get no reply: the board cannot trust the decoded address,
  so silence is the honest response.
- Every valid reply echoes the value the register actually holds after the
  operation, revealing masking or refusal.
"""
from enum import IntEnum
from struct import pack, unpack
from typing import NamedTuple, Optional

## Start byte of a PC -> FPGA command frame.
SYNC = 0xAA

## Fixed byte length of every command frame.
FRAME_LEN = 9

## KLV key (`4`) and payload length (`10`) for command replies.
## Covered by the CRC and baked into `CRC_VECTORS` and `tb_crc16.v`.
RESPONSE_KEY = 4
RESPONSE_PAYLOAD_LEN = 10

## Fixed-point scale shared with firmware measurements/references (`sfix32_En20`).
FIXED_SCALE = 1 << 20

## Fixed-point scale for super-twisting gains (`sfix32_En12` in `stc.v`).
GAIN_SCALE = 1 << 12


class Op(IntEnum):
    """Register operation code carried in byte 1 of a command frame."""

    WRITE = 0x01
    READ = 0x02


class Status(IntEnum):
    """Status code returned in a key-4 reply.

    `OK` means the reply value matches the write; any other code means the
    reply carries what the register still holds.
    """

    OK = 0x00
    ## Unknown register address.
    BAD_ADDR = 0x01
    ## Register exists but cannot be written.
    READ_ONLY = 0x02
    ## Operation byte was neither WRITE nor READ.
    BAD_OP = 0x03
    ## Value outside valid register range; nothing changed.
    RANGE = 0x04
    ## Register frozen while telemetry is running (`TELEM_SEL`). Stop first.
    BUSY = 0x05


class Register(IntEnum):
    """Board register map (`0x20-0x2F` STC gains, `0x30-0x3F` reserved for PI gains)."""

    ## Control configuration word (masked to `CONFIG_MASK`).
    CONFIG = 0x00
    ## Telemetry stream run bit (`0` = stopped, `1` = running).
    STREAM = 0x01

    ## 13-bit telemetry selection mask (`telemetry.CANONICAL`); frozen (`Status.BUSY`) while running.
    TELEM_SEL = 0x02

    ## Read-only: 250 kHz loop-clock divider derived by the FPGA (`telemetry.period_from_divider`).
    TELEM_DIV = 0x03

    ## Read-only: rows dropped by the FPGA because UART TX was busy; cleared on stream start.
    TELEM_DROPS = 0x04

    I_SC_REF = 0x10
    I_BAT_REF = 0x11
    V_SC_REF = 0x12
    V_BUS_REF = 0x13

    ## Super-twisting gain setpoints (`sfix32_En12`, negative values rejected with `Status.RANGE`).
    LAMBDA_SC = 0x20
    ALPHA_SC = 0x21
    LAMBDA_BAT = 0x22
    ALPHA_BAT = 0x23

    ## Read-only: active STC gains currently driving the controllers (tracks adaptive law when enabled).
    LAMBDA_SC_LIVE = 0x24
    ALPHA_SC_LIVE = 0x25
    LAMBDA_BAT_LIVE = 0x26
    ALPHA_BAT_LIVE = 0x27

    ## Read-only board status (`BoardStatus` PWM switches `SW[1:0]`).
    STATUS = 0x70

    ## Read-only wire-contract version (`3` = battery 1, supercapacitor 2).
    PROTOCOL = 0x71


## Must match `uart_rx_decoder.v`; also recorded in `.meta.json` export sidecars.
PROTOCOL_VERSION = 3


## Implemented bits of `Register.CONFIG` (higher bits masked off by firmware).
CONFIG_MASK = 0xFFFF


## Whether firmware instantiates `adaptive_law`; kept in step with `hess-regulation`.
ADAPTIVE_LAW_BUILT = True


## Reference signal name -> register address (inverted by `VirtualHessPort`).
REFERENCE_REGISTERS = {
    'i_sc': Register.I_SC_REF,
    'i_bat': Register.I_BAT_REF,
    'v_sc': Register.V_SC_REF,
    'v_bus': Register.V_BUS_REF,
}


# ----------------------------------------------------------------------
# CRC
# ----------------------------------------------------------------------
def crc16(data: bytes) -> int:
    """CRC-16/MODBUS over `data` (bit-serial to match `crc16.v`)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc


## Shared `(payload_bytes, expected_crc)` test vectors duplicated verbatim in
## `hess-regulation/tb/phase_1/tb_crc16.v`.
CRC_VECTORS = (
    # write 0x04 to the control configuration word
    (bytes([0xAA, 0x01, 0x00, 0x00, 0x00, 0x00, 0x04]), 0x1811),
    # read the bus voltage reference
    (bytes([0xAA, 0x02, 0x13, 0x00, 0x00, 0x00, 0x00]), 0x2B95),
    # write 24.0 V (0x01800000 in Q12.20) to the bus voltage reference
    (bytes([0xAA, 0x01, 0x13, 0x01, 0x80, 0x00, 0x00]), 0x0C95),
    # the reply to the first vector, covering the KLV header as well
    (bytes([0xFF, 0x4A, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x04]), 0x98CA),
)


# ----------------------------------------------------------------------
# fixed point
# ----------------------------------------------------------------------
def to_fixed(value: float) -> int:
    """Engineering units -> the signed Q12.20 word the firmware holds.

    Clamped rather than wrapped: a reference that overflows into the opposite
    sign is the kind of thing that reaches a converter before anybody notices.
    """
    raw = int(value * FIXED_SCALE)
    return max(min(raw, (1 << 31) - 1), -(1 << 31))


def to_gain(value: float) -> int:
    """Engineering units -> Q20.12 gain word.

    Rounds rather than truncating (unlike `to_fixed`) so typed gain values do
    not drift by 1 LSB on readback. Clamped at zero because firmware refuses
    negative gains.
    """
    raw = round(value * GAIN_SCALE)
    return max(min(raw, (1 << 31) - 1), 0)


def from_gain(raw: int) -> float:
    """Inverse of `to_gain` (unsigned)."""
    return raw / GAIN_SCALE


def from_fixed(raw: int) -> float:
    """Inverse of `to_fixed`, treating `raw` as signed 32-bit two's complement."""
    if raw >= 1 << 31:
        raw -= 1 << 32
    return raw / FIXED_SCALE


# ----------------------------------------------------------------------
# command frames
# ----------------------------------------------------------------------
def frame(op: int, address: int, value: int = 0) -> bytes:
    """Build one 9-byte command frame for a single `write()` call.

    Must be sent in one write: split across two USB transactions the adapter
    adds 1-16 ms and firmware aborts unfinished frames after `BYTE_TIMEOUT`
    (100 ms in `uart_rx_decoder.v`).
    """
    body = pack('>BBBI', SYNC, int(op) & 0xFF, int(address) & 0xFF,
                int(value) & 0xFFFFFFFF)
    return body + pack('<H', crc16(body))


def write_frame(address: int, value: int) -> bytes:
    """Build one register write frame."""
    return frame(Op.WRITE, address, value)


def read_frame(address: int) -> bytes:
    """Build one register read frame (value bytes are sent as zero and ignored)."""
    return frame(Op.READ, address, 0)


def parse_frame(data: bytes) -> Optional[tuple]:
    """Decode a 9-byte command frame the way firmware does, or `None` if invalid.

    Used by `VirtualHessPort` so synthetic validation shares the exact host spec.
    """
    if len(data) != FRAME_LEN or data[0] != SYNC:
        return None
    if unpack('<H', data[7:9])[0] != crc16(data[0:7]):
        return None
    op, address = data[1], data[2]
    value = unpack('>I', data[3:7])[0]
    return op, address, value


# ----------------------------------------------------------------------
# responses
# ----------------------------------------------------------------------
class Response(NamedTuple):
    """One reply from the board's register file."""

    op: int
    status: int
    address: int
    value: int

    @property
    def ok(self) -> bool:
        return self.status == Status.OK

    @property
    def as_float(self) -> float:
        """The value read as Q12.20, for the reference registers."""
        return from_fixed(self.value)

    def describe(self) -> str:
        """A short phrase for the status bar, in the operator's terms."""
        return {
            Status.OK: "applied",
            Status.BAD_ADDR: f"no register {self.address:#04x} on this board",
            Status.READ_ONLY: f"register {self.address:#04x} is read-only",
            Status.BAD_OP: "the board did not recognise the operation",
            Status.RANGE: "value out of range for that register",
            Status.BUSY: "stop the capture before changing this",
        }.get(self.status, f"unknown status {self.status:#04x}")


def response_payload(op: int, status: int, address: int, value: int) -> bytes:
    """The 10-byte KLV payload of a reply, CRC included.

    Used by the virtual device to answer, and by the tests to build the bytes a
    real board would put on the wire.
    """
    head = pack('>BBBBH', 0xFF, (RESPONSE_KEY << 4) | RESPONSE_PAYLOAD_LEN,
                int(op) & 0xFF, int(status) & 0xFF, int(address) & 0xFFFF)
    head += pack('>I', int(value) & 0xFFFFFFFF)
    return head[2:] + pack('<H', crc16(head))


def response_packet(op: int, status: int, address: int, value: int) -> bytes:
    """The whole 12-byte KLV packet, header included."""
    return bytes([0xFF, (RESPONSE_KEY << 4) | RESPONSE_PAYLOAD_LEN]) + \
        response_payload(op, status, address, value)


def parse_response(payload: bytes) -> Optional[Response]:
    """Decode a 10-byte key-4 reply payload, or `None` on length/CRC error.

    The CRC covers the KLV header (`0xFF`, `0x4A`), which is reconstructed
    here because framing has already matched those two bytes.
    """
    if len(payload) != RESPONSE_PAYLOAD_LEN:
        return None
    covered = bytes([0xFF, (RESPONSE_KEY << 4) | RESPONSE_PAYLOAD_LEN]) + payload[:8]
    if unpack('<H', payload[8:10])[0] != crc16(covered):
        return None
    op, status, address = payload[0], payload[1], unpack('>H', payload[2:4])[0]
    value = unpack('>I', payload[4:8])[0]
    return Response(op, status, address, value)
