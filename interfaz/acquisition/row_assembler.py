"""Reassemble telemetry rows from the chunks they arrive in.

One row is one instant of the converter, and it may be spread across up to four
KLV packets. There is no sample number on the wire -- deliberately, it would
cost bytes on every packet -- so the only thing that says which chunk is which
is the packet key: chunk *k* of a row travels on key *k*.

That makes reassembly a matter of expecting the right key next:

* key 0 always starts a row;
* the following chunk must be the next key in the plan;
* anything else means bytes were lost, so the partial row is discarded and the
  assembler waits for the next key 0.

What this cannot detect
-----------------------
If an entire row goes missing -- every one of its chunks -- nothing here
notices, because what arrives next is a clean key 0 and looks like the row
that should follow. The time axis then has a gap that reads as continuous.

That is accepted rather than solved: detecting it would need a counter on every
packet, and the board is sized so it does not happen. What guards it instead is
the board's own dropped-row counter (register 0x04), which the workers read at
the end of a capture, plus a sampling divider chosen with about 35% of the line
left spare.

No Qt and no serial imports here, so the whole thing is testable without a
display or a board.
"""
from typing import Dict, Iterable, List, Optional, Tuple

from interfaz.serial_protocol import telemetry


class RowAssembler:
    """Feed it ``(key, payload)`` pairs, get finished rows of raw integers.

    Stateful and not thread safe: one assembler belongs to one capture, on the
    thread that reads the port.
    """

    def __init__(self, mask: int):
        self.mask = mask
        self.plan = telemetry.plan(mask)
        self._by_key = {chunk.key: chunk for chunk in self.plan}
        #: How many chunks a complete row takes.
        self.expected = len(self.plan)

        #: Rows thrown away because their chunk sequence broke.
        self.partial_rows = 0
        #: Rows thrown away because an ADC word did not fit in 12 bits, which
        #: means the reader was misaligned inside an otherwise well-formed
        #: packet.
        self.bad_rows = 0
        #: Complete rows handed out since the assembler was created. This is
        #: ``n`` in ``t[n] = n * Ts``.
        self.rows = 0

        self._pending: Dict[str, int] = {}
        self._next_index = 0
        #: Whether we are already skipping the tail of a row we cannot finish.
        #: Without it, a row that lost its *first* chunk would count once per
        #: orphaned chunk instead of once.
        self._orphaned = False

    # ------------------------------------------------------------------
    def reset(self) -> None:
        """Drop any half-built row. Call between captures, never during one."""
        self._pending = {}
        self._next_index = 0
        self._orphaned = False

    # ------------------------------------------------------------------
    def feed(self, packets: Iterable[Tuple[int, bytes]]) -> List[Dict[str, int]]:
        """Consume packets and return the rows they completed.

        Each returned row is ``{signal name: raw integer}`` covering the whole
        selection. Decoding to engineering units is
        :func:`telemetry.decode_row`; it is kept separate so a caller that only
        needs some of the columns does not pay for the rest.
        """
        finished = []
        for key, payload in packets:
            row = self._feed_one(key, payload)
            if row is not None:
                finished.append(row)
        return finished

    # ------------------------------------------------------------------
    def _feed_one(self, key: int, payload: bytes) -> Optional[Dict[str, int]]:
        chunk = self._by_key.get(key)
        if chunk is None:
            # A key outside the active plan. Either the selection changed under
            # us or this is a false sync that survived framing; either way the
            # row being built is not trustworthy.
            self._discard()
            return None

        if chunk.index != self._next_index:
            # Out of sequence. If this is a fresh start of a row, take it --
            # that is the resynchronisation point. Otherwise drop and wait for
            # one.
            self._discard()
            if chunk.index != 0:
                return None

        try:
            values = telemetry.unpack_chunk(chunk, payload)
        except ValueError:
            # Right key, wrong length: the packet is not what the plan says it
            # should be, so the reader is misaligned.
            self._discard()
            return None

        if chunk.index == 0:
            self._pending = {}
            self._orphaned = False
        self._pending.update(values)
        self._next_index = chunk.index + 1

        if self._next_index < self.expected:
            return None

        row = self._pending
        self._pending = {}
        self._next_index = 0

        if not telemetry.raw_looks_valid(row):
            # Every word framed correctly and the sequence was intact, but an
            # ADC count came back larger than the converter can produce. That
            # is misalignment that happened to land on packet boundaries.
            # Returning it would put a plausible-looking spike in the CSV.
            self.bad_rows += 1
            return None

        self.rows += 1
        return row

    # ------------------------------------------------------------------
    def _discard(self) -> None:
        """Abandon the row in progress, and count it once.

        Two shapes of the same fault. Either chunks had already been collected
        -- the row lost something in the middle -- or none had and a chunk
        arrived that is not a row start, which means the row lost its *first*
        chunk and everything until the next key 0 is an orphan. Both are one
        lost row; the ``_orphaned`` latch is what stops the second shape being
        counted once per leftover chunk.
        """
        if self._next_index:
            self.partial_rows += 1
        elif not self._orphaned:
            self.partial_rows += 1
        self._orphaned = True
        self._pending = {}
        self._next_index = 0

    # ------------------------------------------------------------------
    @property
    def keys(self) -> frozenset:
        """The KLV keys this selection uses, for ``read_packets``."""
        return frozenset(self._by_key)
