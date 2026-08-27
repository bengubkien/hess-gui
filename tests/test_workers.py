import csv
from pathlib import Path

from interfaz.acquisition.csv_worker import CsvAcquisitionWorker
from interfaz.acquisition.streaming_worker import StreamingWorker
from interfaz.serial_protocol.commands import Command, get_data_names


def test_streaming_worker_normal_start_sample_and_clean_stop(qtbot, virtual_port):
    ctrl = {"break": False}
    samples = []
    errors = []
    worker = StreamingWorker(virtual_port, Command.ALL, ctrl)
    worker.data_ready.connect(lambda timestamp, values: samples.append((timestamp, values)))
    worker.status_msg.connect(
        lambda message, level: errors.append(message) if level == "error" else None
    )

    worker.start()
    qtbot.waitUntil(lambda: bool(samples), timeout=3000)
    ctrl["break"] = True
    qtbot.waitUntil(lambda: not worker.isRunning(), timeout=3000)

    timestamp, values = samples[-1]
    assert timestamp >= 0
    assert list(values) == get_data_names(Command.ALL)
    assert errors == []
    assert virtual_port._command is None


def test_csv_worker_normal_export_contains_selected_signals(
    qtbot, virtual_port, tmp_path
):
    output_signals = ["Battery current", "Bus voltage"]
    finished = []
    errors = []
    worker = CsvAcquisitionWorker(
        virtual_port,
        Command.ALL,
        duration=0.04,
        output_signals=output_signals,
        trigger_config={"enabled": False},
        output_directory=tmp_path,
    )
    worker.finished.connect(finished.append)
    worker.status_msg.connect(
        lambda message, level: errors.append(message) if level == "error" else None
    )

    worker.start()
    qtbot.waitUntil(lambda: not worker.isRunning(), timeout=3000)

    assert errors == []
    assert len(finished) == 1
    output = Path(finished[0])
    assert output.parent == tmp_path
    with output.open(newline="", encoding="utf-8") as file:
        rows = list(csv.reader(file))
    assert rows[0] == ["Time", *output_signals]
    assert len(rows) > 2
    assert all(len(row) == 3 for row in rows[1:])
    assert virtual_port._command is None
