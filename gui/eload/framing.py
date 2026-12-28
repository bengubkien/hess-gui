"""@brief ITECH IT8500-series fixed 26-byte binary framing.
@ingroup eload

@verbatim
  Frame (26 B, both directions):
    AA | addr | cmd | data[0..21] (little-endian, zero-padded) | sum(0..24) & 0xFF
@endverbatim

All quantities use integer thousandths (mV, mW, mohm) except current, which
uses ten-thousandths (0.1 mA) to cover the 240 A range. `gui.eload.protocol`
negotiates between SCPI and this older binary dialect automatically.
"""
import struct

## Start byte of every frame in both directions.
SYNC = 0xAA

## Fixed frame length including header and checksum.
FRAME_LEN = 26

## Payload length between the command byte and checksum.
DATA_LEN = FRAME_LEN - 4

## Factory-default instrument address.
DEFAULT_ADDRESS = 0x00


class Command:
    """ITECH binary command bytes used by this interface."""

    ## `data[0]`: `0` = local front panel, `1` = remote (required before writes take effect).
    REMOTE = 0x20
    ## `data[0]`: `0` = input open, `1` = input armed.
    INPUT = 0x21
    ## Protection limits in mV / 0.1 mA / mW.
    MAX_VOLTAGE = 0x22
    MAX_CURRENT = 0x24
    MAX_POWER = 0x26
    ## `data[0]`: mode code (`LoadMode.code`).
    MODE = 0x28
    ## Mode-specific setpoint registers.
    CC_CURRENT = 0x2A
    CV_VOLTAGE = 0x2C
    CP_POWER = 0x2E
    CR_RESISTANCE = 0x30
    ## Read live voltage, current, power, and state flags.
    READ_INPUT = 0x5F
    ## Read model, firmware version, and serial number (binary handshake greeting).
    READ_PRODUCT = 0x6A
    ## Reply command byte carrying a status byte in `data[0]` (never sent by host).
    ACK = 0x12


## `Command.ACK` status byte -> human-readable meaning (`0x80` is success).
STATUS_TEXT = {
    0x80: "OK",
    0x90: "checksum error",
    0xA0: "parameter out of range",
    0xB0: "command not supported",
    0xC0: "command not valid now",
}

## Status byte indicating command accepted.
STATUS_OK = 0x80

## Integer scale factors from engineering units to wire counts.
SCALE_VOLT = 1000        # mV
SCALE_AMP = 10000        # 0.1 mA
SCALE_WATT = 1000        # mW
SCALE_OHM = 1000         # milliohm

## `LoadMode.code` -> `(setpoint_command, scale)`.
SETPOINT_COMMANDS = {
    0: (Command.CC_CURRENT, SCALE_AMP),      # CC
    1: (Command.CV_VOLTAGE, SCALE_VOLT),     # CV
    2: (Command.CP_POWER, SCALE_WATT),       # CP
    3: (Command.CR_RESISTANCE, SCALE_OHM),   # CR
}


def checksum(body: bytes) -> int:
    """Low byte of the sum of the first 25 frame bytes."""
    return sum(body) & 0xFF


def frame(command: int, data: bytes = b"", address: int = DEFAULT_ADDRESS) -> bytes:
    """Build one zero-padded, checksummed 26-byte frame."""
    if len(data) > DATA_LEN:
        raise ValueError(f"{len(data)} bytes of data will not fit in a frame")
    body = bytes((SYNC, address & 0xFF, command & 0xFF)) \
        + bytes(data).ljust(DATA_LEN, b"\x00")
    return body + bytes((checksum(body),))


def encode(value: float, scale: int) -> bytes:
    """Encode a setpoint into 4 little-endian bytes (rounded to avoid float-truncation drift)."""
    counts = int(round(value * scale))
    if not 0 <= counts <= 0xFFFFFFFF:
        raise ValueError(f"{value} does not fit a 32-bit setpoint")
    return struct.pack("<I", counts)


def decode(raw: bytes, scale: int) -> float:
    """Four little-endian bytes back into an engineering unit."""
    return struct.unpack("<I", raw)[0] / float(scale)


class LoadReply:
    """One 26-byte frame from the instrument, checked and unpacked."""

    def __init__(self, command: int, data: bytes, address: int):
        self.command = command
        self.data = data
        self.address = address

    @property
    def status(self):
        """The status byte of an acknowledgement, or None for a data reply."""
        return self.data[0] if self.command == Command.ACK else None

    @property
    def ok(self) -> bool:
        """True unless this is an acknowledgement that says no.

        A data reply has no status byte and is not "not OK": it is the answer
        to a question, and the answer arriving is the success.
        """
        return self.status in (None, STATUS_OK)

    def describe(self) -> str:
        """The failure in words, for the status bar."""
        if self.ok:
            return "OK"
        return STATUS_TEXT.get(self.status, f"status 0x{self.status:02X}")

    def __repr__(self):
        return (f"LoadReply(command=0x{self.command:02X}, "
                f"status={self.status}, data={self.data.hex()})")


def parse(raw: bytes) -> LoadReply:
    """Unpack a 26-byte reply frame, raising `ValueError` on length, sync, or checksum error."""
    if len(raw) != FRAME_LEN:
        raise ValueError(f"reply is {len(raw)} bytes, not {FRAME_LEN}")
    if raw[0] != SYNC:
        raise ValueError(f"reply starts with 0x{raw[0]:02X}, not 0x{SYNC:02X}")
    if raw[-1] != checksum(raw[:-1]):
        raise ValueError("reply checksum does not match")
    return LoadReply(raw[2], raw[3:-1], raw[1])


def measurement(reply: LoadReply) -> dict:
    """Extract `voltage`, `current`, and `power` from a `Command.READ_INPUT` reply."""
    return {
        "voltage": decode(reply.data[0:4], SCALE_VOLT),
        "current": decode(reply.data[4:8], SCALE_AMP),
        "power": decode(reply.data[8:12], SCALE_WATT),
    }


def product(reply: LoadReply) -> str:
    """Extract the 5-byte ASCII model string from a `Command.READ_PRODUCT` reply."""
    model = reply.data[0:5].decode("ascii", "replace").strip("\x00 ")
    return model or "unknown"
