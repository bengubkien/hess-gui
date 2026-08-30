"""The signal table, the packing plan, and the fixed-point decoding.

These are the tests that pin the host side against the firmware. Several of the
numbers here appear verbatim in ``boost-fw/tb/phase_1/tb_telemetry_planner.v``: if
one side's packing or divider changes without the other's, one of the two
starts failing instead of the two quietly disagreeing about what a capture
means.
"""
import pytest

from interfaz.serial_protocol import telemetry
from interfaz.serial_protocol.telemetry import (BY_NAME, CANONICAL, FIRST_KEY,
                                                MAX_CHUNKS, MAX_CHUNK_WORDS)


# ----------------------------------------------------------------------
# the table itself
# ----------------------------------------------------------------------
def test_canonical_order_and_mask_bits_agree():
    assert len(CANONICAL) == 13
    for index, signal in enumerate(CANONICAL):
        assert telemetry.INDEX[signal.name] == index
        assert telemetry.mask_of([signal.name]) == 1 << index


def test_every_signal_belongs_to_exactly_one_pill():
    grouped = [name for group in telemetry.GROUPS
               for name in telemetry.DISPLAY_ORDER[group]]
    assert sorted(grouped) == sorted(s.name for s in CANONICAL)
    assert len(grouped) == len(set(grouped))


def test_the_three_pills_carry_what_the_brief_asked_for():
    assert telemetry.DISPLAY_ORDER[telemetry.STC] == (
        "s_1", "s_2", "alpha_1", "lambda_1", "alpha_2", "lambda_2")
    assert telemetry.DISPLAY_ORDER[telemetry.DCDC] == ("d_1", "d_2")
    assert set(telemetry.DISPLAY_ORDER[telemetry.HESS]) == {
        "i_sc", "i_bat", "v_bus", "v_sc", "v_bat"}


def test_names_come_back_in_wire_order_and_display_order_regroups_them():
    picked = ["d_1", "v_bus", "s_1"]
    assert telemetry.names_of(telemetry.mask_of(picked)) == ["s_1", "v_bus", "d_1"]
    assert telemetry.display_order(picked) == ["v_bus", "s_1", "d_1"]


def test_unknown_signal_is_refused():
    with pytest.raises(ValueError, match="unknown signal"):
        telemetry.mask_of(["motor_speed"])


# ----------------------------------------------------------------------
# packing
# ----------------------------------------------------------------------
def test_full_selection_matches_the_firmware_testbench():
    mask = telemetry.mask_of([s.name for s in CANONICAL])
    chunks = telemetry.plan(mask)
    assert [c.words for c in chunks] == [5, 5, 5, 4]
    assert [c.key for c in chunks] == [0, 1, 2, 3]
    assert telemetry.bytes_per_row(mask) == 46
    assert telemetry.divider(mask) == 194


@pytest.mark.parametrize(("names", "chunks", "row_bytes", "div"), [
    (["v_bus"], 1, 4, 20),
    (["s_1"], 1, 6, 28),
    (["i_sc", "v_bus"], 1, 6, 28),
    (["i_sc", "i_bat", "v_bus"], 1, 8, 35),
])
def test_named_selections_match_the_firmware(names, chunks, row_bytes, div):
    """The same four cases tb_telemetry_planner checks by name."""
    mask = telemetry.mask_of(names)
    assert len(telemetry.plan(mask)) == chunks
    assert telemetry.bytes_per_row(mask) == row_bytes
    assert telemetry.divider(mask) == div


def test_no_selection_needs_a_fifth_chunk():
    """Exhaustive, because this bound is what makes keys 0-3 sufficient.

    A fifth chunk would take key 4, which is the command reply. The canonical
    order exists to keep this at four; the same sweep runs in
    tb_telemetry_planner against the synthesisable version.
    """
    worst = 0
    for mask in range(1, 1 << len(CANONICAL)):
        chunks = telemetry.plan(mask)
        worst = max(worst, len(chunks))
        assert all(c.words <= MAX_CHUNK_WORDS for c in chunks)
    assert worst == MAX_CHUNKS


def test_packing_never_splits_a_value_and_never_reorders():
    for mask in range(1, 1 << len(CANONICAL)):
        chunks = telemetry.plan(mask)
        flat = [name for c in chunks for name in c.signals]
        # Every selected signal appears once, in canonical order, whole.
        assert flat == telemetry.names_of(mask)
        for chunk in chunks:
            assert chunk.payload_len == sum(BY_NAME[n].words * 2
                                            for n in chunk.signals)
            assert chunk.payload_len % 2 == 0
            assert 2 <= chunk.payload_len <= 10


def test_chunk_keys_are_the_chunk_index():
    """Ascending from zero, so the key and the position are the same number."""
    mask = telemetry.mask_of(["s_1", "s_2", "alpha_1", "lambda_1", "alpha_2"])
    for position, chunk in enumerate(telemetry.plan(mask)):
        assert chunk.key == FIRST_KEY + position == position
        assert chunk.index == position


def test_no_chunk_key_can_collide_with_the_command_reply():
    """Four chunks max, keys 0-3; the reply sits just above them on key 4."""
    from interfaz.serial_protocol.framing import RESPONSE_KEY

    assert RESPONSE_KEY == MAX_CHUNKS
    for mask in range(1, 1 << len(CANONICAL)):
        assert all(c.key < RESPONSE_KEY for c in telemetry.plan(mask))


def test_empty_selection_packs_to_nothing():
    assert telemetry.plan(0) == []
    assert telemetry.bytes_per_row(0) == 0


# ----------------------------------------------------------------------
# sampling rate
# ----------------------------------------------------------------------
def test_fewer_signals_never_sample_slower():
    """The whole point of selection-based export: drop a signal, go faster."""
    every = [s.name for s in CANONICAL]
    full = telemetry.sample_hz(telemetry.mask_of(every))
    for drop in every:
        fewer = [n for n in every if n != drop]
        assert telemetry.sample_hz(telemetry.mask_of(fewer)) >= full


def test_the_line_is_never_oversubscribed():
    """Every selection has to fit in 921600 baud with room to spare.

    Without margin the board drops rows, and a dropped row shifts the time axis
    with nothing on the wire to say so.
    """
    byte_hz = 921600 / 10.0
    for mask in range(1, 1 << len(CANONICAL)):
        load = telemetry.bytes_per_row(mask) * telemetry.sample_hz(mask)
        assert load < 0.8 * byte_hz


def test_time_is_reconstructed_from_the_divider_alone():
    mask = telemetry.mask_of(["v_bus"])
    period = telemetry.sample_period(mask)
    assert period == pytest.approx(20 / 250_000.0)
    assert telemetry.period_from_divider(20) == pytest.approx(period)
    assert [n * period for n in range(4)] == pytest.approx(
        [0.0, 8e-5, 1.6e-4, 2.4e-4])


# ----------------------------------------------------------------------
# fixed point
# ----------------------------------------------------------------------
def test_surfaces_keep_their_sign():
    """s = i - i_ref is a tracking error; losing the sign inverts its meaning."""
    for name in ("s_1", "s_2"):
        signal = BY_NAME[name]
        assert signal.signed and signal.bits == 32
        assert signal.decode(0xFFF00000) == pytest.approx(-1.0, abs=1e-6)
        assert signal.decode(0x00100000) == pytest.approx(1.0, abs=1e-6)
        assert signal.decode(0xFFFFFFFF) < 0


@pytest.mark.parametrize("name", ["s_1", "s_2"])
@pytest.mark.parametrize("value", [-12.5, -0.001, 0.0, 0.001, 7.25])
def test_surface_round_trip(name, value):
    signal = BY_NAME[name]
    assert signal.decode(signal.encode(value)) == pytest.approx(value, abs=2 ** -20)


@pytest.mark.parametrize("name", ["alpha_1", "lambda_1", "alpha_2", "lambda_2"])
@pytest.mark.parametrize("value", [0.0, 0.5, 2.0, 40.0, 1234.5])
def test_gain_round_trip_keeps_useful_precision(name, value):
    """Q20.12: one count is 1/4096, far finer than a gain is ever tuned."""
    signal = BY_NAME[name]
    assert signal.bits == 32
    assert signal.decode(signal.encode(value)) == pytest.approx(value, abs=2 ** -12)


@pytest.mark.parametrize("value", [0.0, 0.25, 0.5, 0.9])
def test_duty_round_trip(value):
    """ufix12 against a 4095 count: one count is 0.024%."""
    for name in ("d_1", "d_2"):
        signal = BY_NAME[name]
        assert signal.bits == 16 and not signal.signed
        assert signal.decode(signal.encode(value)) == pytest.approx(
            value, abs=1 / telemetry.DUTY_FULL_SCALE)


def test_adc_signals_round_trip_within_one_count():
    for name in telemetry.DISPLAY_ORDER[telemetry.HESS]:
        signal = BY_NAME[name]
        midpoint = signal.decode(0x800)
        raw = signal.encode(midpoint)
        one_count = abs(signal.decode(1) - signal.decode(0))
        assert 0 <= raw <= 0x0FFF
        assert signal.decode(raw) == pytest.approx(midpoint, abs=one_count)


# ----------------------------------------------------------------------
# round trip through the wire format
# ----------------------------------------------------------------------
def test_pack_and_unpack_are_inverses():
    names = ["i_sc", "v_bus", "s_1", "alpha_1", "d_2"]
    mask = telemetry.mask_of(names)
    raw = {"i_sc": 0x0123, "v_bus": 0x0456, "s_1": 0xFFF00000,
           "alpha_1": 0x0000A000, "d_2": 0x0777}

    packets = telemetry.pack_row(mask, raw)
    assert len(packets) == len(telemetry.plan(mask))

    recovered = {}
    for chunk, packet in zip(telemetry.plan(mask), packets):
        assert packet[0] == 0xFF
        assert packet[1] == (chunk.key << 4) | chunk.payload_len
        recovered.update(telemetry.unpack_chunk(chunk, packet[2:]))
    assert recovered == raw


def test_a_chunk_of_the_wrong_length_is_refused():
    chunk = telemetry.plan(telemetry.mask_of(["s_1", "v_bus"]))[0]
    with pytest.raises(ValueError, match="payload bytes"):
        telemetry.unpack_chunk(chunk, b"\x00" * (chunk.payload_len - 2))


def test_out_of_range_adc_counts_are_spotted():
    """The misframing guard that used to be a per-key check in protocol.py."""
    assert telemetry.raw_looks_valid({"v_bus": 0x0FFF, "s_1": 0xFFFFFFFF})
    assert not telemetry.raw_looks_valid({"v_bus": 0x1000})


def test_column_labels_carry_units_only_where_they_exist():
    assert telemetry.column_label("v_bus") == "v_bus [V]"
    assert telemetry.column_label("i_sc") == "i_sc [A]"
    assert telemetry.column_label("s_1") == "s_1"
    assert telemetry.column_label("d_1") == "d_1"
