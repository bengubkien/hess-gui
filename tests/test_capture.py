"""The capture, streaming and export, end to end against the synthetic board."""
import csv
import json
import threading
from pathlib import Path

import pytest

from gui.acquisition import capture
from gui.acquisition.capture import Capture, Export
from gui.serial_protocol import telemetry
from gui.serial_protocol.framing import Register

from helpers import wait_until


class Recording:
    """What one :class:`Capture` reported, gathered on its thread.

    ``finished`` is what to wait on, not the thread: ``on_finished`` is the
    last thing the capture does, so once it has fired the board is stopped and
    the file, if there is one, is closed.
    """

    def __init__(self, port, names, export=None):
        self.samples = []
        self.status = []
        self.filenames = []
        self.finished = threading.Event()
        self.capture = Capture(
            port, telemetry.mask_of(names),
            lambda t, values: self.samples.append((t, values)),
            lambda text, level: self.status.append((text, level)),
            self._finish, export=export)

    def _finish(self, filename):
        self.filenames.append(filename)
        self.finished.set()

    @property
    def errors(self):
        return [text for text, level in self.status if level == "error"]

    def wait(self, timeout=5):
        assert self.finished.wait(timeout), "the capture never finished"


@pytest.fixture
def record(virtual_port):
    """Start a capture on the synthetic board; stop whatever is left at the end."""
    started = []

    def make(names, export=None, port=None):
        recording = Recording(port or virtual_port, names, export)
        started.append(recording)
        recording.capture.start()
        return recording

    yield make
    for recording in started:
        recording.capture.stop()
        recording.capture.join(2)


def test_streaming_normal_start_sample_and_clean_stop(record, virtual_port):
    names = ["v_bus", "i_sc", "s_1", "d_1"]
    stream = record(names)

    wait_until(lambda: stream.samples, timeout=3)
    stream.capture.stop()
    stream.wait(3)

    timestamp, values = stream.samples[-1]
    assert timestamp >= 0
    # A mixed selection across all three groups arrives as one row.
    assert sorted(values) == sorted(names)
    assert stream.errors == []
    # A stream has nowhere to write, and says so.
    assert stream.filenames == [None]
    assert not virtual_port._running


def test_streaming_uses_the_boards_sampling_period(record):
    names = ["v_bus"]
    stream = record(names)

    wait_until(lambda: len(stream.samples) > 1, timeout=3)
    stream.capture.stop()
    stream.wait(3)

    assert stream.capture.period == pytest.approx(
        telemetry.sample_period(telemetry.mask_of(names)))
    # Timestamps come from the row counter, so they only ever move forward.
    stamps = [t for t, _values in stream.samples]
    assert stamps == sorted(stamps)


def test_export_writes_a_mixed_selection(record, virtual_port, tmp_path):
    """The example from the brief: a bus voltage, a surface and a duty cycle."""
    names = ["v_bus", "s_1", "d_1"]
    export = record(names, Export(0.04, tuple(names), tmp_path))

    export.wait()

    assert export.errors == []
    assert len(export.filenames) == 1
    output = Path(export.filenames[0])
    assert output.parent == tmp_path

    with output.open(newline="", encoding="utf-8") as file:
        rows = list(csv.reader(file))

    # Only the selected signals, plus the reconstructed time column, with units.
    assert rows[0] == ["Time [s]", "v_bus [V]", "s_1", "d_1"]
    assert len(rows) > 2
    assert all(len(row) == 4 for row in rows[1:])
    assert not virtual_port._running


def test_csv_time_column_is_exactly_n_times_the_hardware_period(
        record, tmp_path):
    """The claim the whole export rests on: t[n] = n * Ts, from the board."""
    names = ["v_bus", "i_sc"]
    export = record(names, Export(0.05, tuple(names), tmp_path))

    export.wait()

    lines = Path(export.filenames[0]).read_text(encoding="utf-8").splitlines()
    stamps = [float(line.split(",")[0]) for line in lines[1:]]
    period = telemetry.sample_period(telemetry.mask_of(names))

    assert stamps[0] == 0.0
    for index, stamp in enumerate(stamps):
        assert stamp == pytest.approx(index * period, abs=1e-12)
    assert stamps[-1] <= 0.05


def test_export_writes_metadata_that_reproduces_the_conversion(
        record, tmp_path):
    names = ["v_bus", "s_1"]
    mask = telemetry.mask_of(names)
    export = record(names, Export(0.03, tuple(names), tmp_path))

    export.wait()

    meta = json.loads(Path(export.filenames[0]).with_suffix(".meta.json")
                      .read_text(encoding="utf-8"))

    assert meta["protocol_version"] == telemetry.PROTOCOL_VERSION
    assert meta["selection_mask"] == mask
    assert meta["sampling_divider"] == telemetry.divider(mask)
    assert meta["sampling_period_s"] == pytest.approx(telemetry.sample_period(mask))
    assert meta["board_dropped_rows"] == 0
    assert [c["name"] for c in meta["columns"]] == names

    scales = {c["name"]: c["scale"] for c in meta["columns"]}
    assert scales["s_1"] == "raw / 2**20"
    units = {c["name"]: c["unit"] for c in meta["columns"]}
    assert units == {"v_bus": "V", "s_1": ""}

    # Enough to decode a raw capture without this codebase.
    surface = next(c for c in meta["columns"] if c["name"] == "s_1")
    assert surface["raw_bits"] == 32 and surface["signed"] is True


def test_export_refuses_an_empty_selection(record, virtual_port, tmp_path):
    export = record(["v_bus"], Export(0.05, (), tmp_path))

    export.wait(3)

    # No file, and the callback still fires: whoever is waiting must not wait
    # for ever on a capture that refused to start.
    assert export.filenames == [None]
    assert any("at least one signal" in message for message in export.errors)
    assert not virtual_port._running


def test_a_running_export_will_not_let_its_selection_change(virtual_port):
    """The board freezes the selection; stopping is the only way to change it."""
    mask = telemetry.mask_of(["v_bus", "s_1"])
    assert virtual_port.write_register(Register.TELEM_SEL, mask).ok
    assert virtual_port.write_register(Register.STREAM, 1).ok

    refused = virtual_port.write_register(Register.TELEM_SEL,
                                          telemetry.mask_of(["i_sc"]))
    assert not refused.ok
    assert refused.describe() == "stop the capture before changing this"
    assert refused.value == mask

    assert virtual_port.write_register(Register.STREAM, 0).ok
    assert virtual_port.write_register(
        Register.TELEM_SEL, telemetry.mask_of(["i_sc"])).ok


# ----------------------------------------------------------------------
# the review's regression cases
# ----------------------------------------------------------------------
def test_a_triggered_export_starts_at_zero_however_long_the_wait(record, tmp_path):
    """The trigger row is the origin, not the connection.

    Before, the origin was the absolute count of rows consumed while waiting,
    so the CSV opened at a nonzero time -- and once the wait outlasted the
    requested duration, the first row already exceeded it and the export wrote
    nothing at all.
    """
    export = record(["v_bus"], Export(0.02, ("v_bus",), tmp_path,
                                      trigger=("v_bus", "rising", 24.0)))

    export.wait(10)

    assert export.filenames[0], "the export produced no file"
    lines = Path(export.filenames[0]).read_text(encoding="utf-8").splitlines()
    stamps = [float(line.split(",")[0]) for line in lines[1:]]

    assert len(stamps) > 1, "a triggered export wrote no rows"
    assert stamps[0] == 0.0
    assert stamps[-1] <= 0.02


def test_a_trigger_on_a_signal_that_is_not_acquired_is_refused(record, tmp_path):
    """Waiting for a crossing that can never be seen would wait for ever."""
    export = record(["v_bus"], Export(0.02, ("v_bus",), tmp_path,
                                      trigger=("i_sc", "rising", 0.0)))

    export.wait(3)

    assert export.filenames == [None]
    assert any("not acquired" in message for message in export.errors)


def test_a_lost_start_acknowledgement_still_stops_the_board(record, virtual_port):
    """capture.start writes STREAM=1 last; a lost reply left it running."""
    real_write = virtual_port.write_register

    def swallow_the_start_ack(address, value, **kwargs):
        reply = real_write(address, value, **kwargs)
        if address == Register.STREAM and value == 1:
            return None                     # applied, acknowledgement lost
        return reply

    virtual_port.write_register = swallow_the_start_ack

    stream = record(["v_bus"])
    stream.wait()

    assert any("did not acknowledge" in message for message in stream.errors)
    # The board must not be left streaming behind an interface reporting failure.
    virtual_port.write_register = real_write
    assert not virtual_port._running


def test_board_drop_count_survives_the_stop_that_precedes_reading_it(
        virtual_port):
    """capture.stop writes STREAM=0 and *then* reads 0x04.

    The firmware used to clear the counter whenever enable fell, so this
    sequence always read zero -- the one number that reports a corrupted time
    axis was structurally incapable of reporting one.
    """
    mask = telemetry.mask_of(["v_bus"])
    capture.start(virtual_port, mask)
    virtual_port._drops = 7                 # as if the board had fallen behind

    dropped = capture.stop(virtual_port)
    assert dropped == 7
