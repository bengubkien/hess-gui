"""How many telemetry rows per second this machine can decode, against what the
board sends.

Replays pre-built KLV bytes through the real receive path -- framing, row
reassembly, decoding and, for an export, CSV formatting -- with no serial port
and no GUI, and compares the rate it reaches with the rate the board produces
for the same selection. Run it on the machine that will own the serial port:

    python -m tools.bench_pipeline

A headroom under 1x means that machine falls behind the board for that
selection: the serial buffer grows until it overflows and rows are lost.
"""
import csv
import io
import time

from serial import Serial

from gui.acquisition.row_assembler import RowAssembler
from gui.serial_protocol import telemetry
from gui.serial_protocol.protocol import HessSerialPort
from gui.serial_protocol.virtual_port import DEFAULT_REFS, waveforms

#: Bytes handed over per read, about what a USB adapter delivers in one batch.
READ_CHUNK = 4096

SELECTIONS = {
    "1 signal (fastest)": ["v_bus"],
    "5 HESS signals": list(telemetry.DISPLAY_ORDER[telemetry.HESS]),
    "all 13 signals": [s.name for s in telemetry.CANONICAL],
}


class ReplayPort(HessSerialPort):
    """A HessSerialPort that reads from a byte string instead of a device."""

    def __init__(self, data: bytes):
        Serial.__init__(self)       # unopened: touches no hardware
        self._init_framing()
        self._data = memoryview(data)
        self._pos = 0

    @property
    def in_waiting(self) -> int:
        return min(READ_CHUNK, len(self._data) - self._pos)

    def read(self, size=1) -> bytes:
        out = bytes(self._data[self._pos:self._pos + size])
        self._pos += len(out)
        return out

    @property
    def done(self) -> bool:
        return self._pos >= len(self._data)


def build_stream(mask: int, rows: int) -> bytes:
    period = telemetry.sample_period(mask)
    names = telemetry.names_of(mask)
    out = bytearray()
    for k in range(rows):
        values = waveforms(k * period, DEFAULT_REFS)
        raw = {n: telemetry.BY_NAME[n].encode(values[n]) for n in names}
        for packet in telemetry.pack_row(mask, raw):
            out.extend(packet)
    return bytes(out)


def run(mask: int, data: bytes, export: bool) -> tuple:
    port = ReplayPort(data)
    assembler = RowAssembler(mask)
    columns = telemetry.display_order(telemetry.names_of(mask))
    period = telemetry.sample_period(mask)
    sink = io.StringIO()
    writer = csv.writer(sink)
    rows = 0
    start = time.perf_counter()
    while not port.done:
        batch = assembler.feed(port.read_packets(accept_keys=assembler.keys,
                                                 block=False))
        if export:
            for sample in batch:
                values = telemetry.decode_row(sample.raw)
                writer.writerow([f"{sample.slot * period:.9f}"] +
                                [f"{values[n]:.6f}" for n in columns])
        elif batch:
            telemetry.decode_row(batch[-1].raw)    # streaming shows the newest
        rows += len(batch)
    return rows, time.perf_counter() - start


def main():
    seconds = 2.0
    print(f"{'selection':<20} {'board':>9} {'export':>16} {'stream':>16}")
    for label, names in SELECTIONS.items():
        mask = telemetry.mask_of(names)
        board_hz = telemetry.sample_hz(mask)
        data = build_stream(mask, int(board_hz * seconds))
        cells = []
        for export in (True, False):
            rows, elapsed = run(mask, data, export)
            hz = rows / elapsed
            cells.append(f"{hz:>8,.0f} ({hz / board_hz:4.1f}x)")
        print(f"{label:<20} {board_hz:>7,.0f}Hz {cells[0]:>16} {cells[1]:>16}")
    print("\nrows/s decoded, and headroom over the board's rate; under 1x "
          "falls behind.")


if __name__ == "__main__":
    main()
