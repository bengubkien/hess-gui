"""Rebuilding rows from chunks, and what happens when chunks go missing.

There is no sample counter on the wire, so the only thing holding a row
together is the order of the packet keys. These tests are about the failure
modes that ordering leaves open, and about the one it cannot cover.
"""
import pytest

from gui.acquisition.row_assembler import RowAssembler
from gui.serial_protocol import telemetry

#: A selection that spans three packets, so a row can be broken in the middle
#: rather than only at its edges.
NAMES = ["s_1", "s_2", "i_sc", "alpha_1", "lambda_1", "i_bat", "alpha_2"]
MASK = telemetry.mask_of(NAMES)


def raw_row(seed: int) -> dict:
    """A row of distinguishable values. ADC counts stay inside 12 bits."""
    return {
        "s_1": 0x00100000 + seed,
        "s_2": 0xFFF00000 + seed,
        "i_sc": 0x0100 + seed,
        "alpha_1": 0x0000A000 + seed,
        "lambda_1": 0x00000800 + seed,
        "i_bat": 0x0200 + seed,
        "alpha_2": 0x0000B000 + seed,
    }


def feed(assembler, packets):
    """Just the values, for assertions that are not about the time axis.

    Most of these tests care which rows survive, not which slot each landed in;
    the slot-specific behaviour has tests of its own below.
    """
    return [sample.raw for sample in assembler.feed(packets)]


def packets_of(row, mask=MASK):
    """The chunks of one row, as (key, payload) the way the port hands them."""
    return [(p[1] >> 4, p[2:]) for p in telemetry.pack_row(mask, row)]


def test_the_selection_spans_several_packets():
    assert len(telemetry.plan(MASK)) == 3


def test_a_whole_row_comes_back_intact():
    assembler = RowAssembler(MASK)
    rows = feed(assembler, packets_of(raw_row(1)))
    assert rows == [raw_row(1)]
    assert assembler.rows == 1
    assert assembler.partial_rows == 0


def test_a_row_is_only_delivered_once_its_last_chunk_arrives():
    assembler = RowAssembler(MASK)
    chunks = packets_of(raw_row(2))
    assert feed(assembler, chunks[:1]) == []
    assert feed(assembler, chunks[1:2]) == []
    assert feed(assembler, chunks[2:]) == [raw_row(2)]


def test_several_rows_in_one_batch():
    assembler = RowAssembler(MASK)
    batch = packets_of(raw_row(1)) + packets_of(raw_row(2)) + packets_of(raw_row(3))
    assert feed(assembler, batch) == [raw_row(1), raw_row(2), raw_row(3)]
    assert assembler.rows == 3


# ----------------------------------------------------------------------
# partial rows
# ----------------------------------------------------------------------
def test_a_missing_middle_chunk_discards_the_row_and_resynchronises():
    assembler = RowAssembler(MASK)
    broken = packets_of(raw_row(1))
    del broken[1]                       # chunk on key 1 never arrives

    rows = feed(assembler, broken + packets_of(raw_row(2)))

    # The mutilated row is gone, and the next clean one is delivered whole --
    # not a splice of the two, which is the failure that would matter.
    assert rows == [raw_row(2)]
    assert assembler.partial_rows == 1


def test_a_missing_first_chunk_discards_the_row():
    assembler = RowAssembler(MASK)
    broken = packets_of(raw_row(1))[1:]     # starts at key 1

    rows = feed(assembler, broken + packets_of(raw_row(2)))

    assert rows == [raw_row(2)]
    assert assembler.partial_rows >= 1


def test_a_repeated_first_chunk_restarts_the_row():
    """Key 0 is the resynchronisation anchor: it always begins a row."""
    assembler = RowAssembler(MASK)
    first = packets_of(raw_row(1))
    second = packets_of(raw_row(2))

    rows = feed(assembler, [first[0], second[0], second[1], second[2]])

    assert rows == [raw_row(2)]
    assert assembler.partial_rows == 1


def test_a_key_outside_the_plan_breaks_the_row():
    assembler = RowAssembler(MASK)
    chunks = packets_of(raw_row(1))
    rows = feed(assembler, [chunks[0], (9, b"\x00\x00"), chunks[1], chunks[2]])
    assert rows == []
    assert assembler.partial_rows >= 1


def test_a_chunk_of_the_wrong_length_breaks_the_row():
    assembler = RowAssembler(MASK)
    chunks = packets_of(raw_row(1))
    truncated = (chunks[0][0], chunks[0][1][:-2])
    rows = feed(assembler, [truncated] + chunks[1:] + packets_of(raw_row(2)))
    assert rows == [raw_row(2)]


def test_an_impossible_adc_count_rejects_the_row():
    """Correct framing, correct sequence, and still misaligned.

    A 12-bit channel cannot report more than 0x0FFF. A row that does is bytes
    that happened to land on packet boundaries, and letting it through puts a
    plausible-looking spike in the CSV.
    """
    assembler = RowAssembler(MASK)
    bad = raw_row(1)
    bad["i_sc"] = 0x1234
    assert feed(assembler, packets_of(bad)) == []
    assert assembler.bad_rows == 1
    assert assembler.rows == 0


def test_a_whole_missing_row_cannot_be_detected():
    """The known blind spot, asserted so it stays a decision and not a surprise.

    With every chunk of a row lost, what arrives next is a clean key 0 and is
    indistinguishable from the row that should have followed. Catching it would
    need a counter on every packet; instead the board counts its own dropped
    rows in register 0x04 and the workers report it.
    """
    assembler = RowAssembler(MASK)
    rows = feed(assembler, packets_of(raw_row(1)) + packets_of(raw_row(3)))
    assert rows == [raw_row(1), raw_row(3)]
    assert assembler.partial_rows == 0      # nothing looked wrong
    assert assembler.rows == 2              # and so n is now off by one


# ----------------------------------------------------------------------
# bookkeeping
# ----------------------------------------------------------------------
def test_row_count_is_the_n_of_the_time_axis():
    assembler = RowAssembler(MASK)
    for seed in range(5):
        feed(assembler, packets_of(raw_row(seed)))
    assert assembler.rows == 5

    period = telemetry.sample_period(MASK)
    assert [n * period for n in range(assembler.rows)][-1] == pytest.approx(
        4 * period)


def test_reset_drops_a_half_built_row():
    assembler = RowAssembler(MASK)
    feed(assembler, packets_of(raw_row(1))[:2])
    assembler.reset()
    assert feed(assembler, packets_of(raw_row(2))) == [raw_row(2)]


def test_keys_match_the_plan():
    assembler = RowAssembler(MASK)
    assert assembler.keys == frozenset(c.key for c in telemetry.plan(MASK))
    assert assembler.keys == frozenset({0, 1, 2})


def test_a_single_signal_row_needs_one_chunk():
    mask = telemetry.mask_of(["v_bus"])
    assembler = RowAssembler(mask)
    assert assembler.expected == 1
    row = {"v_bus": 0x0ABC}
    assert feed(assembler, packets_of(row, mask)) == [row]


# ----------------------------------------------------------------------
# the physical time axis
# ----------------------------------------------------------------------
def test_a_discarded_partial_row_leaves_a_gap_in_the_slots():
    """The lost sample keeps its slot, so later rows do not slide earlier.

    This is what makes `t = slot * Ts` an honest time axis rather than a
    contiguous relabelling of whatever survived.
    """
    assembler = RowAssembler(MASK)
    broken = packets_of(raw_row(2))
    del broken[1]

    samples = assembler.feed(packets_of(raw_row(1)) + broken
                             + packets_of(raw_row(3)))

    assert [s.slot for s in samples] == [0, 2]
    assert [s.raw for s in samples] == [raw_row(1), raw_row(3)]
    assert assembler.partial_rows == 1


def test_a_discarded_invalid_row_leaves_a_gap_in_the_slots():
    """Same for a row that framed correctly but cannot be true."""
    assembler = RowAssembler(MASK)
    bad = raw_row(2)
    bad["i_sc"] = 0x1234                      # beyond a 12-bit channel

    samples = assembler.feed(packets_of(raw_row(1)) + packets_of(bad)
                             + packets_of(raw_row(3)))

    assert [s.slot for s in samples] == [0, 2]
    assert assembler.bad_rows == 1


def test_slots_are_consecutive_when_nothing_is_lost():
    assembler = RowAssembler(MASK)
    batch = []
    for seed in range(5):
        batch += packets_of(raw_row(seed))
    assert [s.slot for s in assembler.feed(batch)] == [0, 1, 2, 3, 4]


def test_reset_returns_the_slot_counter_to_zero():
    """It measures time from the start of a capture, not of the process."""
    assembler = RowAssembler(MASK)
    assembler.feed(packets_of(raw_row(1)))
    assert assembler.slot == 1
    assembler.reset()
    assert assembler.slot == 0
    assert [s.slot for s in assembler.feed(packets_of(raw_row(2)))] == [0]
