"""The PC -> board command frame, and the board's reply to it.

This is the authoritative definition on the host side; its counterpart is
``boost-fw/src/rtl/communication/uart/uart_rx_decoder.v``. The two are pinned
against each other by the test vectors in :data:`CRC_VECTORS`, which appear
verbatim in that module's testbench -- if one side changes, the vectors stop
matching and something fails loudly instead of corrupting a live converter.

Command frame, always nine bytes::

    AA | OP | ADDR | V3 | V2 | V1 | V0 | CRC_LO | CRC_HI

``0xAA`` is the sync byte. It cannot be produced by a stuck line the way
``0x00`` and ``0xFF`` can, and it differs from the ``0xFF`` that starts every
telemetry packet, so a captured trace says which direction a byte came from
without any further context.

Fixed length rather than a length field: the board counts to nine and checks
the CRC, with nothing to parse and nothing to get wrong. A read wastes four
value bytes, which at ~92,600 bytes/s is 97 us on a command that happens when
an operator clicks something.

``CRC16`` is CRC-16/MODBUS (reflected polynomial ``0xA001``, init ``0xFFFF``)
over the seven preceding bytes, sync included, sent **low byte first** -- the
conventional Modbus wire order. That ordering is the single most likely place
for the two implementations to disagree, which is why there are test vectors.

Reply, a KLV packet on key 4::

    FF | 4A | OP | STATUS | ADDR_H | ADDR_L | V3 V2 V1 V0 | CRC_LO CRC_HI

Key 4 sits immediately above the telemetry chunk keys, which run 0-3: a row's
packets are numbered by their key, and the reply is the next number along.

Ten payload bytes: even, and within the 15 the 4-bit KLV length field allows.
The address takes two bytes rather than one because ``protocol.py`` rejects an
odd payload -- payloads are whole 16-bit words.

The value is what the register actually holds after the operation, not what was
asked for. Asking for one value and being told another is information: it means
the board masked or refused the write.

A frame that fails its CRC gets no reply at all. The board cannot say "the
write to register X failed" when it has no reason to believe X is the address
that was sent. The host sees silence, and silence is the honest answer.
"""
from enum import IntEnum
from struct import pack, unpack
from typing import NamedTuple, Optional

#: Start of a command frame. See the module docstring for why this value.
SYNC = 0xAA

#: Every command frame is exactly this long.
FRAME_LEN = 9

#: KLV key the board replies on, and the payload length it always carries.
#:
#: The CRC covers the KLV header, so this value is baked into
#: :data:`CRC_VECTORS` and into ``tb_crc16.v``. Moving it means recomputing
#: both, which is the point of having the vectors at all.
RESPONSE_KEY = 4
RESPONSE_PAYLOAD_LEN = 10

#: Fixed-point scale shared with the firmware: Q12.20.
FIXED_SCALE = 1 << 20

#: The super-twisting gains use a different one. ``stc.v`` declares alpha and
#: lambda as sfix32_En12, not En20 like everything else: a gain needs range
#: rather than resolution -- the published alpha is about 40 and the decoupled
#: lambda about 2, while a current reference never leaves single digits.
GAIN_SCALE = 1 << 12


class Op(IntEnum):
    """What a frame asks the board to do."""

    WRITE = 0x01
    READ = 0x02


class Status(IntEnum):
    """What the board did about it.

    ``OK`` means the value in the reply is the value that was asked for. Any
    other code means the reply's value is what the register holds instead --
    which is the useful thing to show an operator.
    """

    OK = 0x00
    #: No such register.
    BAD_ADDR = 0x01
    #: The register exists but cannot be written.
    READ_ONLY = 0x02
    #: The operation byte was neither WRITE nor READ.
    BAD_OP = 0x03
    #: The value is outside what the register accepts; nothing was changed.
    RANGE = 0x04
    #: The register cannot be changed right now. Only the telemetry selection
    #: uses it: it is frozen while telemetry is running, because changing the
    #: plan mid-capture would give the host rows of two different shapes with
    #: nothing on the wire to tell them apart. Stop first.
    BUSY = 0x05


class Register(IntEnum):
    """The board's register map.

    Adding a tunable later means picking an unused address here and in the
    firmware's matching table. It costs no opcodes, which is the whole point of
    the rework: the old protocol had exhausted its 0-15 command space, which is
    what forced the ``0x1F`` configuration escape hatch to exist beside it.

    0x20-0x2F are reserved for the super-twisting gains and 0x30-0x3F for the
    PI gains, so that reconnecting those controllers does not touch the wire
    format again.
    """

    #: Control configuration word. Only the low 16 bits exist; the board masks
    #: the rest and reports back what it kept. See :data:`CONFIG_MASK`.
    CONFIG = 0x00
    #: Telemetry: 0 stops, 1 runs. It used to select one of eight fixed
    #: packets; those are gone, and what to send now comes from :attr:`TELEM_SEL`.
    STREAM = 0x01

    #: Which signals to send, as the thirteen-bit mask defined by
    #: ``telemetry.CANONICAL``. Written once before a capture starts. The board
    #: masks it to thirteen bits and reports back what it kept, and refuses the
    #: write with :attr:`Status.BUSY` while telemetry is running.
    TELEM_SEL = 0x02

    #: Read-only: the control-clock divider the board derived from the
    #: selection, which sets the sampling period. The host reconstructs its
    #: time axis from this and nothing else -- see
    #: :func:`interfaz.serial_protocol.telemetry.period_from_divider`.
    #:
    #: The board decides it rather than accepting one, because the constraint
    #: is the board's: a period the UART cannot sustain makes it drop rows.
    TELEM_DIV = 0x03

    #: Read-only: rows the board discarded because the previous row was still
    #: going out. Zero for a healthy capture, and cleared every time telemetry
    #: starts.
    #:
    #: It exists to be able to prove the time axis rather than assume it. With
    #: no sample counter on the wire, a dropped row shifts every later
    #: timestamp and leaves no other trace.
    TELEM_DROPS = 0x04

    I_SC_REF = 0x10
    I_BAT_REF = 0x11
    V_SC_REF = 0x12
    V_BUS_REF = 0x13

    #: Super-twisting gains, converter 1 then converter 2, in Q20.12 (see
    #: :data:`GAIN_SCALE`). They were compile-time parameters of
    #: ``control_subsystem`` until the board gained these registers, which meant
    #: every value cost a full rebuild.
    #:
    #: The board refuses a negative gain with ``RANGE``. Both are positive by
    #: construction in the super-twisting law, and a sign error does not give a
    #: worse controller -- it gives one that pushes away from the surface.
    #: There is no upper limit: a huge gain saturates the duty cycle, which is
    #: visible immediately and breaks nothing.
    LAMBDA_SC = 0x20
    ALPHA_SC = 0x21
    LAMBDA_BAT = 0x22
    ALPHA_BAT = 0x23

    #: The gains the controller is *actually using*, same format and order,
    #: read-only. Two blocks of addresses because they are two different
    #: things: 0x20 is what was asked for, 0x24 is what is happening.
    #:
    #: With the adaptive law off they agree. With it on, the law drives lambda
    #: and alpha and the setpoints sit there without effect -- so this is the
    #: only way to see the gain evolve, which is the one thing about the law
    #: that can be observed from outside at all.
    LAMBDA_SC_LIVE = 0x24
    ALPHA_SC_LIVE = 0x25
    LAMBDA_BAT_LIVE = 0x26
    ALPHA_BAT_LIVE = 0x27

    #: Read-only board state: which power stages are switching. See
    #: :class:`~interfaz.serial_protocol.commands.BoardStatus` for the bits.
    #:
    #: The PWM enables are physical switches on the board, so this is the only
    #: way the interface can know whether a converter is live -- and it has to
    #: know, because the controls it must not let an operator change mid-flight
    #: are exactly the ones that step the duty cycle.
    #:
    #: It is also what the interface greets the board with. There is no
    #: identification register: the board used to answer a protocol version
    #: here, a capability word at 0x72 and a build number at 0x71, and all
    #: three are gone. The build number went last, because it was set by hand
    #: and nobody kept it current -- a stale number misleads worse than a
    #: missing register informs.
    #:
    #: What the interface needs at connect is not which version is on the other
    #: end but whether anything there understands these frames, and any read
    #: coming back OK settles that: it means the board found the sync byte,
    #: checked the CRC and answered the address asked for, which no older
    #: bitstream does by accident. Which features exist is assumed rather than
    #: asked -- see :data:`ADAPTIVE_LAW_BUILT`.
    STATUS = 0x70


#: Bits of :attr:`Register.CONFIG` the board actually stores. The rest are
#: masked away and the reply reports the masked value, so a word that does not
#: fit comes home visibly changed rather than silently truncated.
#:
#: Bits 8-15 are free. The register was widened before the first of them was
#: needed, deliberately: changing the width later, with 8-bit bitstreams
#: already in the field, would force this interface to tell the two apart.
CONFIG_MASK = 0xFFFF


#: Whether the firmware instantiates ``adaptive_law``. False today: the module
#: is in the project and compiles, but nothing instantiates it, so the two
#: adaptive bits of the configuration word would reach a board that does not
#: read them.
#:
#: The interface greys those two boxes out while this is False. That is a
#: decision taken here and not a question put to the board -- the board accepts
#: and acknowledges the write either way, so the answer has to be known rather
#: than discovered.
#:
#: True since the law was rewritten and instantiated. The module HDL Coder
#: produced was in the project but did not work: it compared the signed sliding
#: variable against the detector tube instead of its magnitude, so the gain
#: fell when the surface ran away on the negative side, and its integrator step
#: truncated to zero so the gain could never rise at all.
ADAPTIVE_LAW_BUILT = True


#: Which register holds which signal's reference. One table; the synthetic
#: board inverts it rather than keeping a second copy.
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
    """CRC-16/MODBUS over ``data``.

    Bit-serial, to match the firmware's implementation shape rather than to be
    fast: these run on nine-byte frames a few times per operator action.
    """
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc


#: (bytes covered, expected CRC). These are duplicated verbatim in
#: ``tb/phase_1/tb_crc16.v``; the pair is what keeps the two implementations
#: honest while there is no shared protocol document.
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
    """Engineering units -> the Q20.12 word a gain register holds.

    Rounds rather than truncating, unlike :func:`to_fixed`. A reference is a
    physical quantity where losing the last count means nothing; a gain is
    typed by an operator, and 2.0 arriving as 1.99976 because the float landed
    a hair low is the kind of difference that shows up later as a mystery.

    Clamped at zero: the board refuses negatives, and sending one to be told so
    is a round trip that teaches nobody anything.
    """
    raw = round(value * GAIN_SCALE)
    return max(min(raw, (1 << 31) - 1), 0)


def from_gain(raw: int) -> float:
    """Inverse of :func:`to_gain`. Unsigned: the board refuses negatives."""
    return raw / GAIN_SCALE


def from_fixed(raw: int) -> float:
    """Inverse of :func:`to_fixed`, treating ``raw`` as a signed 32-bit word.

    Signed matters: both current references are bipolar, and reading one as
    unsigned turns a small negative value into a number in the thousands.
    """
    if raw >= 1 << 31:
        raw -= 1 << 32
    return raw / FIXED_SCALE


# ----------------------------------------------------------------------
# command frames
# ----------------------------------------------------------------------
def frame(op: int, address: int, value: int = 0) -> bytes:
    """Build one command frame, ready for a single ``write()``.

    One write, always. Split across two USB transactions the adapter inserts
    1-16 ms between them, and the board abandons an unfinished frame after
    100 ms. See ``BYTE_TIMEOUT`` in ``uart_rx_decoder.v``.
    """
    body = pack('>BBBI', SYNC, int(op) & 0xFF, int(address) & 0xFF,
                int(value) & 0xFFFFFFFF)
    return body + pack('<H', crc16(body))


def write_frame(address: int, value: int) -> bytes:
    """One register write."""
    return frame(Op.WRITE, address, value)


def read_frame(address: int) -> bytes:
    """One register read. The value bytes are sent and ignored."""
    return frame(Op.READ, address, 0)


def parse_frame(data: bytes) -> Optional[tuple]:
    """Decode a command frame the way the board does. ``None`` if it is bad.

    Only the virtual device needs this -- the host never receives frames -- but
    it lives here so the synthetic board validates with exactly the same code
    the real one is specified against, rather than a second implementation that
    can drift.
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
    """Decode a key-8 payload. ``None`` if the length or the CRC is wrong.

    The CRC covers the KLV header too, so it is reconstructed here rather than
    carried in: those two bytes are fixed for this key and length, and a packet
    that reached this function has already been framed against them.
    """
    if len(payload) != RESPONSE_PAYLOAD_LEN:
        return None
    covered = bytes([0xFF, (RESPONSE_KEY << 4) | RESPONSE_PAYLOAD_LEN]) + payload[:8]
    if unpack('<H', payload[8:10])[0] != crc16(covered):
        return None
    op, status, address = payload[0], payload[1], unpack('>H', payload[2:4])[0]
    value = unpack('>I', payload[4:8])[0]
    return Response(op, status, address, value)
