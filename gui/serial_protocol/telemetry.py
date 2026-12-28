"""@brief Telemetry signal table, canonical wire order, and KLV chunk planner.
@ingroup serial_protocol

Authoritative host-side definition paired with `telemetry_planner.v` and
`telemetry_sequencer.v` in `hess-regulation`. Shared test cases in
`tb_telemetry_planner.v` and `tests/test_telemetry.py` pin dividers and chunk
layouts across both repositories.

### Wire format

One *row* is one converter instant latched on a single 250 kHz loop edge and
split into up to 4 KLV packets (keys `0..3`, max 5 x 16-bit words per packet):

@verbatim
  Packet:  FF | (key << 4) | len | raw big-endian values

  Canonical interleaved order (mask bits 0..12, guarantees <= 4 chunks):
    0:s_1(2w) 1:s_2(2w) 2:i_sc(1w) 3:alpha_1(2w) 4:lambda_1(2w) 5:i_bat(1w)
    6:alpha_2(2w) 7:lambda_2(2w) 8:v_bus(1w) 9:v_sc(1w) 10:v_bat(1w)
    11:d_1(1w) 12:d_2(1w)
@endverbatim

### Time axis

There is no sample counter on the wire. The FPGA publishes its sampling divider
in register `0x03`, and the host reconstructs `t[n] = n * divider / 250000`.
Host arrival timestamps are never used due to 1-16 ms USB serial batching.
"""
from typing import Callable, Dict, List, NamedTuple, Sequence, Tuple

from gui import calibration
from gui.serial_protocol.framing import (FIXED_SCALE, GAIN_SCALE,
                                         PROTOCOL_VERSION)

# PROTOCOL_VERSION comes from framing and is checked against register 0x71.
# Version 3 maps numbered signals to hardware tags: battery = 1, SC = 2.

## Control-loop clock in Hz (50 MHz crystal / 200 in `clk_generator.v`).
LOOP_HZ = 250_000.0

## First KLV telemetry key; chunk *k* travels on `FIRST_KEY + k`.
FIRST_KEY = 0

## Max 16-bit words per packet (10 payload bytes, matching FPGA 96-bit path).
MAX_CHUNK_WORDS = 5

## Exhaustively verified upper bound on chunks per row (keeps keys 0..3 separate from key 4 replies).
MAX_CHUNKS = 4

## Full-scale 12-bit PWM counter value (`duty_cycle_calculator` clamps near 90%).
DUTY_FULL_SCALE = 4095


def _signed(raw: int, bits: int) -> int:
    """Reinterpret an unsigned word as two's complement."""
    if raw >= 1 << (bits - 1):
        raw -= 1 << bits
    return raw


class Signal(NamedTuple):
    """One measurable quantity and its wire encode/decode pair.

    `decode` turns raw wire counts into engineering units; `encode` is its
    inverse for `VirtualHessPort` so both directions stay pinned together.
    """

    ## Wire/mask identifier and CSV column stem.
    name: str
    ## Human-readable label shown in plots, tooltips, and reference controls.
    label: str
    ## Logical signal group (`HESS`, `STC`, or `DC-DC`).
    group: str
    ## Size on the wire in 16-bit words (`1` or `2`).
    words: int
    ## Whether the raw integer is two's complement signed.
    signed: bool
    ## Engineering unit, or `""` for dimensionless quantities.
    unit: str
    ## Scaling description recorded in `.meta.json` sidecars.
    scale: str
    ## Firmware signal provenance recorded in `.meta.json` sidecars.
    source: str
    decode: Callable[[int], float]
    encode: Callable[[float], int]

    @property
    def bits(self) -> int:
        return 16 * self.words


def _fixed(scale: int, bits: int) -> Tuple[Callable, Callable]:
    """Signed fixed point with `scale = 2**fraction_bits`."""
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


## Logical signal group labels.
HESS = "HESS"
STC = "STC"
DCDC = "DC-DC"


## All 13 signals in wire order (interleaved 1-word and 2-word signals so
## greedy 5-word packing fits every non-empty mask into <= 4 chunks).
## Exhaustively verified in `tb_telemetry_planner.v` and `tests/test_telemetry.py`.
CANONICAL: Tuple[Signal, ...] = (
    Signal("s_1", "Battery converter sliding surface", STC, 2, True, "", "raw / 2**20",
           "control_subsystem s_bat_selected (s_bat), sfix32_En20",
           _S_DECODE, _S_ENCODE),
    Signal("s_2", "Supercapacitor converter sliding surface", STC, 2, True, "", "raw / 2**20",
           "control_subsystem s_sc_selected (s_sc), sfix32_En20",
           _S_DECODE, _S_ENCODE),
    Signal("i_sc", "Supercapacitor current", HESS, 1, False, "A",
           "affine ADC calibration, see calibration.py",
           "adc_channel_1, 12-bit count",
           *_adc_pair(calibration.conv_isc)),
    Signal("alpha_1", "Battery converter integral gain", STC, 2, True, "", "raw / 2**12",
           "control_subsystem alpha_bat_live, sfix32_En12",
           _G_DECODE, _G_ENCODE),
    Signal("lambda_1", "Battery converter proportional gain", STC, 2, True, "", "raw / 2**12",
           "control_subsystem lambda_bat_live, sfix32_En12",
           _G_DECODE, _G_ENCODE),
    Signal("i_bat", "Battery current", HESS, 1, False, "A",
           "affine ADC calibration, see calibration.py",
           "adc_channel_3, 12-bit count",
           *_adc_pair(calibration.conv_ibat)),
    Signal("alpha_2", "Supercapacitor converter integral gain", STC, 2, True, "", "raw / 2**12",
           "control_subsystem alpha_sc_live, sfix32_En12",
           _G_DECODE, _G_ENCODE),
    Signal("lambda_2", "Supercapacitor converter proportional gain", STC, 2, True, "", "raw / 2**12",
           "control_subsystem lambda_sc_live, sfix32_En12",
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
    Signal("d_1", "Battery converter duty cycle", DCDC, 1, False, "",
           f"raw / {DUTY_FULL_SCALE}",
           "control_subsystem d_1 (battery), ufix12",
           _duty_decode, _duty_encode),
    Signal("d_2", "Supercapacitor converter duty cycle", DCDC, 1, False, "",
           f"raw / {DUTY_FULL_SCALE}",
           "control_subsystem d_2 (supercapacitor), ufix12",
           _duty_decode, _duty_encode),
)

## Canonical index of each signal (also its bit position in `Register.TELEM_SEL`).
INDEX: Dict[str, int] = {s.name: i for i, s in enumerate(CANONICAL)}

BY_NAME: Dict[str, Signal] = {s.name: s for s in CANONICAL}

## Human-facing UI and CSV column order (distinct from wire-packed `CANONICAL`).
DISPLAY_ORDER: Dict[str, Tuple[str, ...]] = {
    HESS: ("i_sc", "i_bat", "v_bus", "v_sc", "v_bat"),
    STC: ("s_1", "s_2", "alpha_1", "lambda_1", "alpha_2", "lambda_2"),
    DCDC: ("d_1", "d_2"),
}

## Ordered tuple of signal group keys.
GROUPS: Tuple[str, ...] = (HESS, STC, DCDC)

## Subset of signals carrying 12-bit unsigned ADC counts (values > `0x0FFF` flag misalignment).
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
    """One KLV packet's worth of a telemetry row."""

    ## KLV key it travels on (`FIRST_KEY + index`).
    key: int
    ## Zero-based chunk position in the row.
    index: int
    ## Signal names carried in payload order.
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


def bytes_per_row(mask: int) -> int:
    """Bytes a row costs on the wire, headers included."""
    return sum(c.packet_len for c in plan(mask))


def divider(mask: int) -> int:
    """Compute the 250 kHz loop-clock divider matching `telemetry_planner.v`.

    At 921600 baud (8N1, ~92.6 kB/s) with one idle byte-time per chunk and
    ~35% UART headroom, `units = 2*words + 3*chunks` and
    `div = max(16, ceil(units * 31 / 8))`. The FPGA's register `0x03` governs
    at runtime; this predicts the rate for UI display and cross-checking.
    """
    chunks = plan(mask)
    words = sum(c.words for c in chunks)
    units = 2 * words + 3 * len(chunks)
    return max(16, -(-units * 31 // 8))


def sample_hz(mask: int) -> float:
    """Rows per second the board will produce for this selection."""
    return LOOP_HZ / divider(mask)


def sample_period(mask: int) -> float:
    """Seconds between rows. The CSV time column is `n` times this."""
    return divider(mask) / LOOP_HZ


def period_from_divider(div: int) -> float:
    """Sampling period from the divider the board reported."""
    return div / LOOP_HZ


# ----------------------------------------------------------------------
# decoding
# ----------------------------------------------------------------------
def unpack_chunk(chunk: Chunk, payload: bytes) -> Dict[str, int]:
    """Decode big-endian raw integers from one chunk payload.

    Raises `ValueError` on a length mismatch so misalignment fails cleanly
    instead of manufacturing plausible-looking samples.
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

    The only cheap check there is against a misframed row.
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
