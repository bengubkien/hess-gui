"""CSV export: the selected signals, on the board's own time base."""
import csv
import datetime
import json
import time
from pathlib import Path

from PyQt6.QtCore import QThread, pyqtSignal

from gui.acquisition import session
from gui.acquisition.export_logic import (VALID_TRIGGER_EDGES,
                                          ordered_signal_subset,
                                          threshold_crossed)
from gui.acquisition.row_assembler import RowAssembler
from gui.serial_protocol import telemetry

PLOT_HZ = 50.0          # cap Qt signal traffic; every sample still reaches the file


class CsvAcquisitionWorker(QThread):
    data_ready = pyqtSignal(float, dict)  # timestamp, values_dict
    finished = pyqtSignal(str)            # csv filename
    status_msg = pyqtSignal(str, str)     # message, type

    def __init__(self, serial_port, mask, duration, output_signals,
                 trigger_config, output_directory=None):
        """
        mask           -- selection mask written to the board
        output_signals -- signal names for the CSV columns; a subset of the mask
        trigger_config -- dict with keys:
            - 'enabled': bool
            - 'channel': signal name
            - 'edge': 'rising' or 'falling'
            - 'value': float
        """
        super().__init__()
        self.serial_port = serial_port
        self.mask = mask
        self.duration = float(duration)
        self.output_signals = tuple(output_signals)
        self.trigger_config = dict(trigger_config)
        self.output_directory = Path(output_directory) if output_directory else Path.cwd()
        self._is_running = True
        #: Sampling period the board reported, once it has answered.
        self.period = 0.0

    def stop(self):
        self._is_running = False

    # ------------------------------------------------------------------
    def _rows(self, assembler):
        """Read whatever is available and return the completed rows."""
        return assembler.feed(
            self.serial_port.read_packets(accept_keys=assembler.keys))

    # ------------------------------------------------------------------
    def run(self):
        filename = ""
        completed = False
        written = 0
        assembler = RowAssembler(self.mask)
        dropped_rows = None

        try:
            selected = telemetry.names_of(self.mask)
            columns = ordered_signal_subset(
                telemetry.display_order(selected), self.output_signals)
            if not columns:
                raise ValueError("select at least one signal to export")
            if self.duration <= 0:
                raise ValueError("export duration must be greater than zero")

            divider, warning = session.start(self.serial_port, self.mask)
            if warning:
                self.status_msg.emit(warning, "info")
            self.period = telemetry.period_from_divider(divider)

            # The first row that reaches the file is t = 0, whether that is
            # the first row of the capture or the one that crossed the trigger.
            # Rows consumed while waiting for a trigger are not part of the
            # capture and must not push the origin forward: doing so started
            # the CSV at a nonzero time, and once the wait outlasted the
            # requested duration it ended the export before a single row was
            # written.
            origin = None
            pending = []
            if self.trigger_config.get('enabled', False):
                pending = self.wait_for_trigger(assembler)
                if pending is None:
                    return

            now_dt = datetime.datetime.now()
            stem = now_dt.strftime("%Y-%m-%d-%H_%M_%S_%f")
            filename = str(self.output_directory / f"{stem}.csv")
            headers = ["Time [s]"] + [telemetry.column_label(n) for n in columns]

            with open(filename, "w", encoding="utf-8", newline="") as file:
                writer = csv.writer(file)
                writer.writerow(headers)

                last_plot = time.perf_counter()

                while self._is_running:
                    batch = pending or self._rows(assembler)
                    pending = []
                    if not batch:
                        continue

                    stop_now = False
                    for sample in batch:
                        if origin is None:
                            origin = sample.slot
                        # The board's sampling slot, not the number of rows
                        # written. A row the board sent and we could not use
                        # still consumed a tick, and that gap belongs in the
                        # time column -- closing it up would slide every later
                        # sample earlier and compress the transient.
                        #
                        # Nothing here uses when the host saw the bytes: the
                        # adapter delivers them in batches and holds each one
                        # for milliseconds.
                        stamp = (sample.slot - origin) * self.period
                        if stamp > self.duration:
                            stop_now = True
                            break
                        values = telemetry.decode_row(sample.raw)
                        writer.writerow(
                            [f"{stamp:.9f}"] +
                            [f"{values[name]:.6f}" for name in columns])
                        written += 1

                    now = time.perf_counter()
                    if batch and now - last_plot >= 1.0 / PLOT_HZ:
                        stamp = min((batch[-1].slot - origin) * self.period,
                                    self.duration)
                        self.data_ready.emit(
                            stamp, telemetry.decode_row(batch[-1].raw))
                        last_plot = now

                    if stop_now:
                        break

            completed = True

        except Exception as exc:
            self.status_msg.emit(f"Error during CSV export: {exc}", "error")
        finally:
            dropped_rows = session.stop(self.serial_port)
            if completed:
                self._write_metadata(filename, columns, written, dropped_rows)
                self._report(assembler, written, dropped_rows)
            self.finished.emit(filename if completed else "")

    # ------------------------------------------------------------------
    def _write_metadata(self, csv_path, columns, rows, dropped_rows):
        """Everything needed to reproduce the conversion, beside the CSV.

        A sidecar rather than comment lines in the CSV itself: the file stays
        something any tool can open without being told to skip a preamble, and
        the metadata stays structured instead of being prose that has to be
        parsed back.
        """
        meta = {
            "protocol_version": telemetry.PROTOCOL_VERSION,
            "captured": datetime.datetime.now().isoformat(timespec="seconds"),
            "loop_hz": telemetry.LOOP_HZ,
            "sampling_divider": round(self.period * telemetry.LOOP_HZ),
            "sampling_period_s": self.period,
            "sampling_hz": (1.0 / self.period) if self.period else None,
            "requested_duration_s": self.duration,
            "rows": rows,
            "board_dropped_rows": dropped_rows,
            "selection_mask": telemetry.mask_of(telemetry.names_of(self.mask)),
            "columns": [
                {
                    "name": name,
                    "header": telemetry.column_label(name),
                    "unit": telemetry.BY_NAME[name].unit,
                    "raw_bits": telemetry.BY_NAME[name].bits,
                    "signed": telemetry.BY_NAME[name].signed,
                    "scale": telemetry.BY_NAME[name].scale,
                    "firmware_source": telemetry.BY_NAME[name].source,
                }
                for name in columns
            ],
            "chunks": [
                {"key": c.key, "signals": list(c.signals),
                 "payload_bytes": c.payload_len}
                for c in telemetry.plan(self.mask)
            ],
        }
        path = Path(csv_path).with_suffix(".meta.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(meta, handle, indent=2)

    # ------------------------------------------------------------------
    def _report(self, assembler, rows, dropped_rows):
        health = []
        if getattr(self.serial_port, "frames_dropped", 0):
            health.append(f"{self.serial_port.frames_dropped} frame(s) dropped")
        if getattr(self.serial_port, "overflows", 0):
            health.append(f"{self.serial_port.overflows} serial buffer overflow(s)")
        if assembler.partial_rows:
            health.append(f"{assembler.partial_rows} partial row(s) discarded")
        if assembler.bad_rows:
            health.append(f"{assembler.bad_rows} out-of-range row(s)")
        note = f" ({', '.join(health)})" if health else ""
        self.status_msg.emit(f"Captured {rows} samples{note}.", "success")

        # Kept separate and phrased as a warning, because it is the one fault
        # that corrupts the time axis rather than just costing samples: with no
        # counter on the wire, a row the board never sent shifts every later
        # timestamp and leaves no other trace.
        if dropped_rows:
            self.status_msg.emit(
                f"The board dropped {dropped_rows} row(s): the time column "
                f"past the first drop is shifted. Export fewer signals.",
                "error")

    # ------------------------------------------------------------------
    def wait_for_trigger(self, assembler):
        """Wait for an exact channel crossing and keep the crossing row."""
        edge = self.trigger_config.get('edge')
        level = float(self.trigger_config.get('value', 0.0))
        channel = self.trigger_config.get('channel')

        if edge not in VALID_TRIGGER_EDGES:
            raise ValueError("select a rising or falling trigger edge")
        if channel not in telemetry.names_of(self.mask):
            raise ValueError(f"trigger channel is not acquired: {channel!r}")

        self.status_msg.emit(f"Waiting for {channel} trigger...", "info")
        previous = None
        decode = telemetry.BY_NAME[channel].decode

        while self._is_running:
            batch = self._rows(assembler)
            for index, sample in enumerate(batch):
                current = decode(sample.raw[channel])
                if previous is not None and threshold_crossed(
                        previous, current, level, edge):
                    self.status_msg.emit("Trigger activated!", "success")
                    # Preserve the crossing row and everything already read
                    # after it instead of silently dropping the batch tail.
                    return batch[index:]
                previous = current
        return None
