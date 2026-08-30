"""The two acquisition workers, end to end against the synthetic board."""
import csv
import json
from pathlib import Path

import pytest

from interfaz.acquisition.csv_worker import CsvAcquisitionWorker
from interfaz.acquisition.streaming_worker import StreamingWorker
from interfaz.serial_protocol import telemetry
from interfaz.serial_protocol.framing import Register


def test_streaming_worker_normal_start_sample_and_clean_stop(qtbot, virtual_port):
    names = ["v_bus", "i_sc", "s_1", "d_1"]
    mask = telemetry.mask_of(names)
    ctrl = {"break": False}
    samples = []
    errors = []
    worker = StreamingWorker(virtual_port, mask, ctrl)
    worker.data_ready.connect(lambda t, values: samples.append((t, values)))
    worker.status_msg.connect(
        lambda message, level: errors.append(message) if level == "error" else None
    )

    worker.start()
    qtbot.waitUntil(lambda: bool(samples), timeout=3000)
    ctrl["break"] = True
    qtbot.waitUntil(lambda: not worker.isRunning(), timeout=3000)

    timestamp, values = samples[-1]
    assert timestamp >= 0
    # A mixed selection across all three groups arrives as one row.
    assert sorted(values) == sorted(names)
    assert errors == []
    assert not virtual_port._running


def test_streaming_worker_uses_the_boards_sampling_period(qtbot, virtual_port):
    mask = telemetry.mask_of(["v_bus"])
    ctrl = {"break": False}
    samples = []
    worker = StreamingWorker(virtual_port, mask, ctrl)
    worker.data_ready.connect(lambda t, v: samples.append(t))

    worker.start()
    qtbot.waitUntil(lambda: len(samples) > 1, timeout=3000)
    ctrl["break"] = True
    qtbot.waitUntil(lambda: not worker.isRunning(), timeout=3000)

    assert worker.period == pytest.approx(telemetry.sample_period(mask))
    # Timestamps come from the row counter, so they only ever move forward.
    assert samples == sorted(samples)


def test_csv_worker_exports_a_mixed_selection(qtbot, virtual_port, tmp_path):
    """The example from the brief: a bus voltage, a surface and a duty cycle."""
    names = ["v_bus", "s_1", "d_1"]
    mask = telemetry.mask_of(names)
    finished = []
    errors = []
    worker = CsvAcquisitionWorker(
        virtual_port,
        mask,
        duration=0.04,
        output_signals=names,
        trigger_config={"enabled": False},
        output_directory=tmp_path,
    )
    worker.finished.connect(finished.append)
    worker.status_msg.connect(
        lambda message, level: errors.append(message) if level == "error" else None
    )

    worker.start()
    qtbot.waitUntil(lambda: bool(finished), timeout=5000)

    assert errors == []
    assert len(finished) == 1
    output = Path(finished[0])
    assert output.parent == tmp_path

    with output.open(newline="", encoding="utf-8") as file:
        rows = list(csv.reader(file))

    # Only the selected signals, plus the reconstructed time column, with units.
    assert rows[0] == ["Time [s]", "v_bus [V]", "s_1", "d_1"]
    assert len(rows) > 2
    assert all(len(row) == 4 for row in rows[1:])
    assert not virtual_port._running


def test_csv_time_column_is_exactly_n_times_the_hardware_period(
        qtbot, virtual_port, tmp_path):
    """The claim the whole export rests on: t[n] = n * Ts, from the board."""
    mask = telemetry.mask_of(["v_bus", "i_sc"])
    finished = []
    worker = CsvAcquisitionWorker(
        virtual_port, mask, duration=0.05, output_signals=["v_bus", "i_sc"],
        trigger_config={"enabled": False}, output_directory=tmp_path)
    worker.finished.connect(finished.append)

    worker.start()
    qtbot.waitUntil(lambda: bool(finished), timeout=5000)

    lines = Path(finished[0]).read_text(encoding="utf-8").splitlines()
    stamps = [float(line.split(",")[0]) for line in lines[1:]]
    period = telemetry.sample_period(mask)

    assert stamps[0] == 0.0
    for index, stamp in enumerate(stamps):
        assert stamp == pytest.approx(index * period, abs=1e-12)
    assert stamps[-1] <= 0.05


def test_csv_worker_writes_metadata_that_reproduces_the_conversion(
        qtbot, virtual_port, tmp_path):
    names = ["v_bus", "s_1"]
    mask = telemetry.mask_of(names)
    finished = []
    worker = CsvAcquisitionWorker(
        virtual_port, mask, duration=0.03, output_signals=names,
        trigger_config={"enabled": False}, output_directory=tmp_path)
    worker.finished.connect(finished.append)

    worker.start()
    qtbot.waitUntil(lambda: bool(finished), timeout=5000)

    meta = json.loads(
        Path(finished[0]).with_suffix(".meta.json").read_text(encoding="utf-8"))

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


def test_csv_worker_refuses_an_empty_selection(qtbot, virtual_port, tmp_path):
    errors = []
    finished = []
    worker = CsvAcquisitionWorker(
        virtual_port, telemetry.mask_of(["v_bus"]), duration=0.05,
        output_signals=[], trigger_config={"enabled": False},
        output_directory=tmp_path)
    worker.status_msg.connect(
        lambda message, level: errors.append(message) if level == "error" else None)
    worker.finished.connect(finished.append)

    worker.start()
    qtbot.waitUntil(lambda: bool(finished), timeout=3000)

    assert finished == [""]
    assert any("at least one signal" in message for message in errors)


def test_a_running_export_will_not_let_its_selection_change(qtbot, virtual_port):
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
