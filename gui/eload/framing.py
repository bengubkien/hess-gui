"""ITECH's fixed 26-byte command frame, as the IT8500 series speaks it.

    AA | addr | cmd | 22 data bytes | checksum

Every frame is 26 bytes whether or not the command has anything to say, the
checksum is the low byte of the sum of the other 25, and multi-byte fields are
little-endian. The instrument answers every frame with another 26-byte frame:
either the data that was asked for, or command 0x12 carrying a status byte.

Everything is in integer units of a thousandth, except current, which is in
ten-thousandths -- 0.1 mA. That is not a typo in this file: an IT8514B sinks
240 A and a milliamp step across that range would be four and a half digits,
so ITECH gave current one more than the rest. :func:`encode` and :func:`decode`
are the only two places that know it.

This is the older of the two dialects. Units with newer firmware answer SCPI
text instead, and :mod:`gui.eload.protocol` picks between them by asking; see
its ``negotiate``. Nothing here is specific to the IT8514B, so an IT8511+ or an
IT8512+ on the same bench speaks it too.
"""
import struct

#: First byte of every frame, in both directions.
SYNC = 0xAA

#: Frame length, header and checksum included. Fixed by the protocol.
FRAME_LEN = 26

#: Bytes of payload between the command and the checksum.
DATA_LEN = FRAME_LEN - 4

#: The address the load answers on. Settable from its front panel; zero is the
#: factory value and the only one this GUI offers, because a bench with two
#: loads on one link is not the bench this was written for.
DEFAULT_ADDRESS = 0x00


class Command:
    """The command bytes this GUI uses. ITECH's numbering, not a re-mapping."""

    #: data[0]: 0 hands the front panel back, 1 takes control. Nothing else is
    #: accepted until this has been sent -- a load in local mode acknowledges a
    #: setpoint and then ignores it.
    REMOTE = 0x20
    #: data[0]: 0 opens the input, 1 arms it.
    INPUT = 0x21
    #: Protection limits, in mV / 0.1 mA / mW.
    MAX_VOLTAGE = 0x22
    MAX_CURRENT = 0x24
    MAX_POWER = 0x26
    #: data[0]: the mode's ``code`` (see :class:`gui.eload.commands.LoadMode`).
    MODE = 0x28
    #: One setpoint register per mode, in that mode's own unit.
    CC_CURRENT = 0x2A
    CV_VOLTAGE = 0x2C
    CP_POWER = 0x2E
    CR_RESISTANCE = 0x30
    #: Reads back what the input is actually doing: volts, amps, watts, and
    #: the state bits behind them.
    READ_INPUT = 0x5F
    #: Model, serial and firmware. Used as the binary dialect's greeting, the
    #: way ``*IDN?`` is used as SCPI's.
    READ_PRODUCT = 0x6A
    #: What a write comes back as. The command byte of a reply, never sent.
    ACK = 0x12


#: Status byte in an :attr:`Command.ACK` reply -> what it means.
#:
#: 0x80 is the only one that means the instrument did the thing. The other four
#: are worth telling apart: a checksum error is a wire problem, an out-of-range
#: parameter is this GUI's problem, and an unsupported command means the load
#: on the bench is not the one this dialect was written for.
STATUS_TEXT = {
    0x80: "OK",
    0x90: "checksum error",
    0xA0: "parameter out of range",
    0xB0: "command not supported",
    0xC0: "command not valid now",
}

#: The one status that means success.
STATUS_OK = 0x80

#: Multiplier from an engineering unit to the integer the frame carries.
SCALE_VOLT = 1000        # mV
SCALE_AMP = 10000        # 0.1 mA
SCALE_WATT = 1000        # mW
SCALE_OHM = 1000         # milliohm

#: Mode -> the command that writes that mode's setpoint, and its scale.
#: Filled in by :mod:`gui.eload.protocol`, which is where the two tables meet.
SETPOINT_COMMANDS = {
    0: (Command.CC_CURRENT, SCALE_AMP),      # CC
    1: (Command.CV_VOLTAGE, SCALE_VOLT),     # CV
    2: (Command.CP_POWER, SCALE_WATT),       # CP
    3: (Command.CR_RESISTANCE, SCALE_OHM),   # CR
}


def checksum(body: bytes) -> int:
    """Low byte of the sum of the 25 bytes before it."""
    return sum(body) & 0xFF


def frame(command: int, data: bytes = b"", address: int = DEFAULT_ADDRESS) -> bytes:
    """One 26-byte frame, zero-padded and checksummed.

    ``data`` is whatever the command carries, shorter than the 22-byte field in
    every case this GUI uses; the rest is zeros, which is what the instrument
    expects rather than something it tolerates.
    """
    if len(data) > DATA_LEN:
        raise ValueError(f"{len(data)} bytes of data will not fit in a frame")
    body = bytes((SYNC, address & 0xFF, command & 0xFF)) \
        + bytes(data).ljust(DATA_LEN, b"\x00")
    return body + bytes((checksum(body),))


def encode(value: float, scale: int) -> bytes:
    """One setpoint as the four little-endian bytes the frame carries.

    Rounded rather than truncated. Truncation turns 1.0 A into 0.9999 A once
    the float that arrived from a spin box lands a count low, and a load that
    reports back what it was given would then have to be described as
    disagreeing with the GUI over the last digit.
    """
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

        A data reply is not an acknowledgement and has no status byte, so it is
        not "not OK": it is the answer to a question, and the answer arriving
        is the success.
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
    """Unpack a reply frame, raising :class:`ValueError` on a bad one.

    Length, sync byte and checksum, in that order -- each one is cheaper than
    the next and rules out a different failure. Length catches a short read,
    sync catches a stream that has lost its place, and the checksum catches the
    corruption neither of those can see.
    """
    if len(raw) != FRAME_LEN:
        raise ValueError(f"reply is {len(raw)} bytes, not {FRAME_LEN}")
    if raw[0] != SYNC:
        raise ValueError(f"reply starts with 0x{raw[0]:02X}, not 0x{SYNC:02X}")
    if raw[-1] != checksum(raw[:-1]):
        raise ValueError("reply checksum does not match")
    return LoadReply(raw[2], raw[3:-1], raw[1])


def measurement(reply: LoadReply) -> dict:
    """Volts, amps and watts out of a :attr:`Command.READ_INPUT` reply.

    The three live in the first twelve bytes of the payload; what follows is
    the state word, which this GUI does not use -- the input's on/off state is
    something it set and therefore already knows, and the protection bits are
    better read off the instrument's own display than paraphrased here.
    """
    return {
        "voltage": decode(reply.data[0:4], SCALE_VOLT),
        "current": decode(reply.data[4:8], SCALE_AMP),
        "power": decode(reply.data[8:12], SCALE_WATT),
    }


def product(reply: LoadReply) -> str:
    """Model out of a :attr:`Command.READ_PRODUCT` reply.

    The model is five ASCII bytes, the two after it are the firmware version,
    and the serial number follows. Only the model is shown: it is the part that
    answers "is this the instrument I think it is", which is the whole reason
    the greeting is sent at all.
    """
    model = reply.data[0:5].decode("ascii", "replace").strip("\x00 ")
    return model or "unknown"
