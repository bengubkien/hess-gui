"""The signal table, and the packing plan the board and this side both follow.

This is the authoritative host-side definition of what the board can measure
and how it puts it on the wire. Its counterparts in the firmware are
``boost-fw/src/rtl/communication/klv/telemetry_planner.v`` (the packing) and
``telemetry_sequencer.v`` (the sampling). The three are pinned against each
other by the named cases in ``tb_telemetry_planner.v`` and by the tests in
``tests/test_telemetry.py``, which assert the same divisors and chunk layouts.

What replaced what
------------------
Telemetry used to be a fixed packet per combination of signals: KLV key 1 was
i_sc alone, key 5 was the pair i_sc+v_bus, key 7 was "all five". Seven keys,
seven ``case`` branches in the packer, and no way to ask for anything that was
not already one of them.

Now the interface writes a thirteen-bit selection mask to register 0x02 and the
board packs whatever was asked for. Every one of the old fixed packets is
reachable as a selection, so nothing was lost and the key space came back:
telemetry now uses 0-3, the reply uses 4, and 5-15 are unused.

The wire format
---------------
One *row* is one instant of the converter: every selected signal, latched by
the FPGA on a single control-clock edge. A row is split into *chunks*, each of
which is one KLV packet::

    FF | (key << 4) | len | raw values, big endian

with key 0 for the first chunk, 1 for the second, and so on -- the key *is* the
chunk's position in the row, and nothing else. The interface knows the mask, so
it knows which signals and which widths are in each chunk. That is why the
payload carries no identifiers, no sample number, no timestamp and no CRC --
only raw data.

A packet holds at most ten payload bytes (the 4-bit length field and the
firmware's 96-bit internal path), and a value is never split across two
packets. Four chunks are enough for any selection; see :data:`CANONICAL`.
Key 4 is the command reply, and 5-15 are unused.

Time
----
There is no sample counter on the wire. The board samples on a hardware
divider of the 250 kHz control clock, publishes the divider in register 0x03,
and the interface reconstructs ``t[n] = n * divider / 250000``.

Host arrival times are not usable for this and are not used: the USB serial
adapter delivers bytes in batches and holds each one between 1 and 16 ms, so
when a batch arrived says nothing about when its contents were measured.
"""
from typing import Callable, Dict, List, NamedTuple, Sequence, Tuple

from interfaz import calibration
from interfaz.serial_protocol.framing import FIXED_SCALE, GAIN_SCALE

#: Bumped whenever the wire format or the signal table changes in a way that
#: makes an older interface misread a newer board, or the reverse. Recorded in
#: every export's metadata so a capture can be decoded years later.
#:
#: The board does not report a version. It deliberately has no such register --
#: the one it used to have was set by hand, nobody kept it current, and a stale
#: number misleads worse than a missing one informs. What identifies a capture
#: is this constant plus the selection and divider that were in force, all of
#: which the metadata carries.
PROTOCOL_VERSION = 2

#: Control-loop frequency, in hertz. The PLL divides the 50 MHz board clock by
#: 200 (``ip/clk_generator/clk_generator.v``), and the sampling divider counts
#: this clock.
LOOP_HZ = 250_000.0

#: KLV key of the first chunk of a row. Chunk *k* travels on ``FIRST_KEY + k``,
#: so with the base at zero the key and the chunk index are the same number.
FIRST_KEY = 0

#: Payload bytes a single packet can carry: ten, which is five 16-bit words.
#: Set by the 4-bit KLV length field and the firmware's 96-bit packet path.
MAX_CHUNK_WORDS = 5

#: Chunks a row can need. Four, and that is a proven bound rather than a hope:
#: ``tb_telemetry_planner`` walks all 8191 non-empty selections and none exceeds
#: it. It is why keys 0-3 are enough and 5-15 stayed free.
MAX_CHUNKS = 4

#: Full-scale duty cycle count. ``pwm_generator`` compares a ufix12 duty
#: against a counter that wraps at 4095, so this is what turns a raw count into
#: a fraction. ``duty_cycle_calculator`` clamps at 3686 (~90%) to protect the
#: hardware, so a healthy capture never reaches 1.0.
DUTY_FULL_SCALE = 4095


def _signed(raw: int, bits: int) -> int:
    """Reinterpret an unsigned word as two's complement."""
    if raw >= 1 << (bits - 1):
        raw -= 1 << bits
    return raw


class Signal(NamedTuple):
    """One measurable quantity, and everything needed to read it off the wire.

    ``decode`` takes the raw integer exactly as it arrived and returns
    engineering units. ``encode`` is its inverse, used only by the synthetic
    board to build packets the real receive path can decode -- so there is one
    conversion in the codebase per signal, not two that can drift.
    """

    #: Identifier used on the wire table, in the mask, and as the CSV column.
    name: str
    #: What the interface shows a human. The five measurements are named for
    #: the thing they measure; the controller signals are named for the role
    #: they play in the law, because "alpha_1" tells an operator nothing about
    #: what moving it would do.
    label: str
    #: Which pill the checkbox lives under: HESS, STC or DC-DC.
    group: str
    #: 16-bit words this signal occupies. 1 or 2.
    words: int
    #: Whether the raw word is two's complement.
    signed: bool
    #: Engineering unit, or "" for a dimensionless quantity.
    unit: str
    #: How the fixed point is scaled, for the export metadata. Free text
    #: because the three families genuinely differ.
    scale: str
    #: Where the value comes from in the firmware, for anyone reading a capture
    #: a year later and asking what exactly was measured.
    source: str
    decode: Callable[[int], float]
    encode: Callable[[float], int]

    @property
    def bits(self) -> int:
        return 16 * self.words


def _adc(conv, inv) -> Tuple[Callable, Callable]:
    return (lambda raw: conv(raw), lambda value: inv(value))


def _fixed(scale: int, bits: int) -> Tuple[Callable, Callable]:
    """Signed fixed point with ``scale`` = 2**fraction bits."""
    def decode(raw: int) -> float:
        return _signed(raw, bits) / scale

    def encode(value: float) -> int:
        return int(round(value * scale)) & ((1 << bits) - 1)

    return decode, encode


def _adc_pair(conv) -> Tuple[Callable, Callable]:
    """Forward and inverse of an affine ADC calibration.

    The inverse is recovered by probing the forward function at two points
    rather than copying its coefficients, which is what keeps the synthetic
    board honest the next time the bench is recalibrated.
    """
    def decode(raw: int) -> float:
        return conv(float(raw))

    def encode(value: float) -> int:
        zero = conv(0.0)
        slope = conv(1.0) - zero
        return max(0, min(int(round((value - zero) / slope)), 0x0FFF))

    return decode, encode


_S_DECODE, _S_ENCODE = _fixed(FIXED_SCALE, 32)
_G_DECODE, _G_ENCODE = _fixed(GAIN_SCALE, 32)


def _duty_decode(raw: int) -> float:
    return raw / DUTY_FULL_SCALE


def _duty_encode(value: float) -> int:
    return max(0, min(int(round(value * DUTY_FULL_SCALE)), 0x0FFF))


#: Group names. They are the pill labels, so they are spelled the way they are
#: shown.
HESS = "HESS"
STC = "STC"
DCDC = "DC-DC"


#: Every signal, **in the order it travels on the wire**.
#:
#: This is not the order the interface shows them in and not the order of the
#: CSV columns; see :data:`DISPLAY_ORDER` for that. It is chosen so that greedy
#: packing wastes nothing.
#:
#: Why it looks shuffled: a packet holds five 16-bit words, the six controller
#: quantities take two words each and the seven others take one. Grouped by
#: family -- five one-word signals, then six two-word ones, then two one-word
#: ones -- greedy packing leaves a one-word hole in three consecutive packets
#: and a full selection needs five. Interleaving the narrow signals between the
#: wide ones fills those holes and brings it to four, which is the arithmetic
#: minimum (19 words at 5 per packet). Four packets is also what makes keys
#: 12-15 sufficient.
#:
#: ``tb_telemetry_planner`` and :func:`test_no_selection_needs_a_fifth_chunk` both
#: check that bound exhaustively, so this order cannot be changed casually.
CANONICAL: Tuple[Signal, ...] = (
    Signal("s_1", "First sliding surface", STC, 2, True, "", "raw / 2**20",
           "control_subsystem g_stc.w_s2 (s_sc), sfix32_En20",
           _S_DECODE, _S_ENCODE),
    Signal("s_2", "Second sliding surface", STC, 2, True, "", "raw / 2**20",
           "control_subsystem g_stc.w_s1 (s_bat), sfix32_En20",
           _S_DECODE, _S_ENCODE),
    Signal("i_sc", "Supercapacitor current", HESS, 1, False, "A",
           "affine ADC calibration, see calibration.py",
           "adc_channel_1, 12-bit count",
           *_adc_pair(calibration.conv_isc)),
    Signal("alpha_1", "First integral gain", STC, 2, True, "", "raw / 2**12",
           "control_subsystem alpha_sc_live, sfix32_En12",
           _G_DECODE, _G_ENCODE),
    Signal("lambda_1", "First proportional gain", STC, 2, True, "", "raw / 2**12",
           "control_subsystem lambda_sc_live, sfix32_En12",
           _G_DECODE, _G_ENCODE),
    Signal("i_bat", "Battery current", HESS, 1, False, "A",
           "affine ADC calibration, see calibration.py",
           "adc_channel_3, 12-bit count",
           *_adc_pair(calibration.conv_ibat)),
    Signal("alpha_2", "Second integral gain", STC, 2, True, "", "raw / 2**12",
           "control_subsystem alpha_bat_live, sfix32_En12",
           _G_DECODE, _G_ENCODE),
    Signal("lambda_2", "Second proportional gain", STC, 2, True, "", "raw / 2**12",
           "control_subsystem lambda_bat_live, sfix32_En12",
           _G_DECODE, _G_ENCODE),
    Signal("v_bus", "Bus voltage", HESS, 1, False, "V",
           "affine ADC calibration, see calibration.py",
           "adc_channel_2, 12-bit count",
           *_adc_pair(calibration.conv_vbus)),
    Signal("v_sc", "Supercapacitor voltage", HESS, 1, False, "V",
           "affine ADC calibration, see calibration.py",
           "adc_channel_4, 12-bit count",
           *_adc_pair(calibration.conv_vsc)),
    Signal("v_bat", "Battery voltage", HESS, 1, False, "V",
           "affine ADC calibration, see calibration.py",
           "adc_channel_5, 12-bit count",
           *_adc_pair(calibration.conv_vbat)),
    Signal("d_1", "First control action", DCDC, 1, False, "",
           f"raw / {DUTY_FULL_SCALE}",
           "control_subsystem d_1, ufix12",
           _duty_decode, _duty_encode),
    Signal("d_2", "Second control action", DCDC, 1, False, "",
           f"raw / {DUTY_FULL_SCALE}",
           "control_subsystem d_2, ufix12",
           _duty_decode, _duty_encode),
)

#: Canonical index of each signal, which is also its bit in the selection mask.
INDEX: Dict[str, int] = {s.name: i for i, s in enumerate(CANONICAL)}

BY_NAME: Dict[str, Signal] = {s.name: s for s in CANONICAL}

#: The order the interface shows signals in, and the order of the CSV columns:
#: by group, and within a group by converter. Deliberately *not* the wire
#: order -- that one is arranged for packing, and a column layout arranged for
#: packing would be unreadable.
DISPLAY_ORDER: Dict[str, Tuple[str, ...]] = {
    HESS: ("i_sc", "i_bat", "v_bus", "v_sc", "v_bat"),
    STC: ("s_1", "s_2", "alpha_1", "lambda_1", "alpha_2", "lambda_2"),
    DCDC: ("d_1", "d_2"),
}

#: The pills, in the order they appear on the control.
GROUPS: Tuple[str, ...] = (HESS, STC, DCDC)

#: Signals whose raw word is a 12-bit ADC count. A larger value means the
#: reader lost alignment, which is the one sanity check the old per-key range
#: test used to provide. It survives the move to chunks: the interface knows
#: the mask, so it knows which words in a chunk are ADC counts.
ADC_SIGNALS = frozenset(
    s.name for s in CANONICAL if s.source.startswith("adc_channel"))

MAX_ADC_COUNT = 0x0FFF


# ----------------------------------------------------------------------
# selection masks
# ----------------------------------------------------------------------
def mask_of(names: Sequence[str]) -> int:
    """Selection mask for a set of signal names. Unknown names are an error."""
    mask = 0
    for name in names:
        if name not in INDEX:
            raise ValueError(f"unknown signal: {name!r}")
        mask |= 1 << INDEX[name]
    return mask


def names_of(mask: int) -> List[str]:
    """The selected signals, in canonical (wire) order."""
    return [s.name for i, s in enumerate(CANONICAL) if mask >> i & 1]


def display_order(names: Sequence[str]) -> List[str]:
    """The same signals, in the order a human should see them."""
    wanted = set(names)
    out = []
    for group in GROUPS:
        out.extend(n for n in DISPLAY_ORDER[group] if n in wanted)
    return out


# ----------------------------------------------------------------------
# the packing plan
# ----------------------------------------------------------------------
class Chunk(NamedTuple):
    """One KLV packet's worth of a row."""

    #: KLV key it travels on.
    key: int
    #: Position in the row, 0-based. ``key - FIRST_KEY``.
    index: int
    #: The signals it carries, in payload order.
    signals: Tuple[str, ...]

    @property
    def words(self) -> int:
        return sum(BY_NAME[n].words for n in self.signals)

    @property
    def payload_len(self) -> int:
        """Payload bytes, which is what the KLV length nibble carries."""
        return 2 * self.words

    @property
    def packet_len(self) -> int:
        """Bytes on the wire, header included."""
        return self.payload_len + 2


def plan(mask: int) -> List[Chunk]:
    """Split a selection into packets, exactly the way the firmware does.

    Greedy over the canonical order: a signal goes into the packet being filled
    if it fits whole, otherwise that packet is closed and a new one started.
    Nothing is reordered and nothing is split, so both sides reach the same
    answer from the mask alone -- which is the whole reason the wire needs no
    per-packet descriptor.
    """
    chunks: List[Chunk] = []
    current: List[str] = []
    fill = 0
    for name in names_of(mask):
        size = BY_NAME[name].words
        if fill + size > MAX_CHUNK_WORDS:
            chunks.append(Chunk(FIRST_KEY + len(chunks), len(chunks),
                                tuple(current)))
            current, fill = [], 0
        current.append(name)
        fill += size
    if current:
        chunks.append(Chunk(FIRST_KEY + len(chunks), len(chunks),
                            tuple(current)))
    if len(chunks) > MAX_CHUNKS:
        # Unreachable with the canonical order -- proven by exhaustion in the
        # tests -- but a reordering that broke the bound would otherwise
        # collide with the reply on key 4, which would corrupt the stream
        # instead of failing.
        raise ValueError(f"selection needs {len(chunks)} chunks, "
                         f"more than the {MAX_CHUNKS} keys reserved")
    return chunks


def chunk_keys(mask: int) -> List[int]:
    return [c.key for c in plan(mask)]


def bytes_per_row(mask: int) -> int:
    """Bytes a row costs on the wire, headers included."""
    return sum(c.packet_len for c in plan(mask))


def divider(mask: int) -> int:
    """The control-clock divider the board will use for this selection.

    Repeats ``telemetry_planner.v`` exactly, including the integer rounding. The
    interface needs it before the board answers, to show a rate next to the
    Export button; the value the board reports in register 0x03 is the one that
    actually governs, and the workers check the two agree.

    The budget: 921600 baud, 8N1, is about 92,600 bytes/s, and a packet costs
    roughly one extra byte-time between packets while the packer notices the
    transmitter went idle. Charging that as one unit per chunk and running at
    about 65% of the line gives 31/8 loop cycles per unit.

    The margin is not politeness. Without it a row's last packet would still be
    going out when the next sample tick arrives; the board drops that row, and
    the host's time axis -- which assumes consecutive rows -- silently shifts.
    """
    chunks = plan(mask)
    words = sum(c.words for c in chunks)
    units = 2 * words + 3 * len(chunks)
    return max(16, -(-units * 31 // 8))


def sample_hz(mask: int) -> float:
    """Rows per second the board will produce for this selection."""
    return LOOP_HZ / divider(mask)


def sample_period(mask: int) -> float:
    """Seconds between rows. The CSV time column is ``n`` times this."""
    return divider(mask) / LOOP_HZ


def period_from_divider(div: int) -> float:
    """Sampling period from the divider the board reported."""
    return div / LOOP_HZ


# ----------------------------------------------------------------------
# decoding
# ----------------------------------------------------------------------
def unpack_chunk(chunk: Chunk, payload: bytes) -> Dict[str, int]:
    """Raw integers out of one packet's payload. ``None`` if it is malformed.

    Raises ValueError on a length mismatch: a payload that is not the length
    the plan says means the reader is misaligned, and guessing at it would
    manufacture plausible-looking samples.
    """
    if len(payload) != chunk.payload_len:
        raise ValueError(
            f"chunk {chunk.index}: expected {chunk.payload_len} payload "
            f"bytes, got {len(payload)}")
    out: Dict[str, int] = {}
    pos = 0
    for name in chunk.signals:
        width = BY_NAME[name].words * 2
        out[name] = int.from_bytes(payload[pos:pos + width], "big")
        pos += width
    return out


def raw_looks_valid(raw: Dict[str, int]) -> bool:
    """Whether the ADC counts in a row are inside the converter's 12 bits.

    The only cheap check there is against a misframed row, and the reason the
    old per-key range test is not missed: the mask says which words are ADC
    counts, so the same guard applies without being tied to a packet key.
    """
    return all(raw[name] <= MAX_ADC_COUNT
               for name in raw if name in ADC_SIGNALS)


def decode_row(raw: Dict[str, int]) -> Dict[str, float]:
    """Raw integers -> engineering units, signal by signal."""
    return {name: BY_NAME[name].decode(value) for name, value in raw.items()}


def pack_row(mask: int, raw: Dict[str, int]) -> List[bytes]:
    """Build the KLV packets of one row. Used by the synthetic board and tests.

    The inverse of the receive path, through the same plan, so a round trip
    exercises the real framing rather than a second implementation of it.
    """
    packets = []
    for chunk in plan(mask):
        payload = b"".join(
            int(raw[name]).to_bytes(BY_NAME[name].words * 2, "big")
            for name in chunk.signals)
        packets.append(
            bytes([0xFF, (chunk.key << 4) | len(payload)]) + payload)
    return packets


def column_label(name: str) -> str:
    """CSV header for a signal: its name, and its unit when it has one."""
    unit = BY_NAME[name].unit
    return f"{name} [{unit}]" if unit else name
