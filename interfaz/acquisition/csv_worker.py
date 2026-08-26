import csv
import datetime
import time
from pathlib import Path

from PyQt6.QtCore import QThread, pyqtSignal

from interfaz.acquisition.export_logic import (
    VALID_TRIGGER_EDGES,
    interpolated_timestamps,
    ordered_signal_subset,
    threshold_crossed,
)
from interfaz.calibration import calibrate, CalibrationError
from interfaz.serial_protocol.commands import Command, get_data_names
from interfaz.serial_protocol.framing import Op, Register
from interfaz.serial_protocol.protocol import HessSerialPort

PLOT_HZ = 50.0          # cap Qt signal traffic; every sample still reaches the file


class CsvAcquisitionWorker(QThread):
    data_ready = pyqtSignal(float, dict) # timestamp, values_dict
    finished = pyqtSignal(str)           # csv filename
    status_msg = pyqtSignal(str, str)    # message, type ("success", "error", "info")

    def __init__(self, serial_port, command, duration, output_signals,
                 trigger_config, output_directory=None):
        """
        trigger_config: dict with keys:
            - 'enabled': bool
            - 'channel': exact display name returned by get_data_names()
            - 'edge': 'rising' or 'falling'
            - 'value': float
        """
        super().__init__()
        self.serial_port = serial_port
        self.command = command
        self.duration = float(duration)
        self.output_signals = tuple(output_signals)
        self.trigger_config = dict(trigger_config)
        self.output_directory = Path(output_directory) if output_directory else Path.cwd()
        self._is_running = True

    def stop(self):
        self._is_running = False

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _samples(self, signal_names):
        """Read available packets and return a list of calibrated dicts.

        Packets whose key is not the requested command, whose word count is
        wrong, or which cannot be calibrated are dropped rather than plotted.
        """
        out = []
        for key, payload in self.serial_port.read_packets(accept_keys={self.command}):
            counts = HessSerialPort.words(payload)
            if len(counts) != len(signal_names):
                continue
            try:
                out.append({signal_names[i]: calibrate(key, i, c)
                            for i, c in enumerate(counts)})
            except CalibrationError:
                continue
        return out

    def _stop_device(self):
        """Stop and flush only between captures, regardless of exit path.

        The reply is not waited for. This runs on every exit path, including
        the ones already handling a failure, and a board that has stopped
        answering must not turn tearing down a capture into another stall.
        """
        try:
            self.serial_port.send_frame(Op.WRITE, Register.STREAM, Command.STOP)
            self.serial_port.reset_stream()
        except Exception:
            pass

    # ------------------------------------------------------------------
    def run(self):
        signal_names = get_data_names(self.command)
        filename = ""
        completed = False
        rows = 0

        try:
            if self.command != Command.ALL:
                raise ValueError("CSV export requires the ALL telemetry command")
            output_signals = ordered_signal_subset(signal_names, self.output_signals)
            if not output_signals:
                raise ValueError("select at least one signal to export")
            if self.duration <= 0:
                raise ValueError("export duration must be greater than zero")

            self.serial_port.reset_stream()
            # Confirmed, not just sent: without a reply there is no way to tell
            # a board that ignored the command from one that is producing no
            # samples, and the capture would run its whole duration to find out.
            started = self.serial_port.write_register(Register.STREAM, self.command)
            if started is None:
                raise IOError("the board did not acknowledge the streaming command")
            if not started.ok:
                raise IOError(f"the board refused the streaming command: "
                              f"{started.describe()}")

            pending_batch = []
            if self.trigger_config.get('enabled', False):
                pending_batch = self.wait_for_trigger(signal_names)
                if pending_batch is None:
                    return

            now_dt = datetime.datetime.now()
            filename = str(self.output_directory / now_dt.strftime(
                "%Y-%m-%d-%H_%M_%S_%f.csv"))
            headers = ["Time"] + output_signals

            with open(filename, "w", encoding="utf-8", newline="") as file:
                writer = csv.writer(file)
                writer.writerow(headers)

                t0 = time.perf_counter()
                t_prev = 0.0
                last_plot = 0.0

                while self._is_running:
                    if pending_batch:
                        batch = pending_batch
                        pending_batch = []
                    else:
                        batch = self._samples(signal_names)

                    t_now = time.perf_counter() - t0
                    if batch:
                        stamps = interpolated_timestamps(t_prev, t_now, len(batch))
                        for stamp, values in zip(stamps, batch):
                            if stamp > self.duration:
                                break
                            writer.writerow(
                                [f"{stamp:.6f}"] +
                                [f"{values[name]:.4f}" for name in output_signals])
                            rows += 1
                        t_prev = t_now

                        if t_now - last_plot >= 1.0 / PLOT_HZ:
                            self.data_ready.emit(min(t_now, self.duration), batch[-1])
                            last_plot = t_now

                    # Process before checking the deadline: the part of the
                    # final batch that belongs inside the duration is retained.
                    if t_now >= self.duration:
                        break

            completed = True
            dropped = getattr(self.serial_port, "frames_dropped", 0)
            overflows = getattr(self.serial_port, "overflows", 0)
            health = []
            if dropped:
                health.append(f"{dropped} frame(s) dropped")
            if overflows:
                health.append(f"{overflows} serial buffer overflow(s)")
            note = f" ({', '.join(health)})" if health else ""
            self.status_msg.emit(f"Captured {rows} samples{note}.", "success")

        except Exception as exc:
            self.status_msg.emit(f"Error during CSV export: {exc}", "error")
        finally:
            self._stop_device()
            self.finished.emit(filename if completed else "")

    # ------------------------------------------------------------------
    def wait_for_trigger(self, signal_names):
        """Wait for an exact channel crossing and keep the crossing sample."""
        edge = self.trigger_config.get('edge')
        level = float(self.trigger_config.get('value', 0.0))
        channel = self.trigger_config.get('channel')

        if edge not in VALID_TRIGGER_EDGES:
            raise ValueError("select a rising or falling trigger edge")
        if channel not in signal_names:
            raise ValueError(f"trigger channel is not acquired: {channel!r}")

        self.status_msg.emit(f"Waiting for {channel} trigger...", "info")
        previous = None

        while self._is_running:
            batch = self._samples(signal_names)
            for index, values in enumerate(batch):
                current = values[channel]
                if previous is not None and threshold_crossed(
                        previous, current, level, edge):
                    self.status_msg.emit("Trigger activated!", "success")
                    # Preserve the crossing sample and everything already read
                    # after it instead of silently dropping the batch tail.
                    return batch[index:]
                previous = current
        return None
