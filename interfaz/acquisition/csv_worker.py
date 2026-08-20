import datetime
import time
from struct import pack
from PyQt6.QtCore import QThread, pyqtSignal
from interfaz.calibration import calibrate, CalibrationError
from interfaz.filtering import Despiker
from interfaz.serial_protocol.commands import Command, get_data_names
from interfaz.serial_protocol.protocol import HessSerialPort

PLOT_HZ = 50.0          # cap on live-plot updates; every sample still reaches the file


class CsvAcquisitionWorker(QThread):
    data_ready = pyqtSignal(float, dict) # timestamp, values_dict
    finished = pyqtSignal(str)           # csv filename
    status_msg = pyqtSignal(str, str)    # message, type ("success", "error", "info")

    def __init__(self, serial_port, command, duration, trigger_config):
        """
        trigger_config: dict with keys:
            - 'enabled': bool
            - 'type': 'I' or 'U'
            - 'edge': 'rising' or 'falling'
            - 'value': float
        """
        super().__init__()
        self.serial_port = serial_port
        self.command = command
        self.duration = duration
        self.trigger_config = trigger_config
        self._is_running = True
        self.despiker = Despiker(3)   # descarta muestras corrompidas en el enlace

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
                out.append(self.despiker.apply(
                    {signal_names[i]: calibrate(key, i, c)
                     for i, c in enumerate(counts)}))
            except CalibrationError:
                continue
        return out

    # ------------------------------------------------------------------
    def run(self):
        signal_names = get_data_names(self.command)

        try:
            self.serial_port.reset_stream()
            self.serial_port.write(pack('B', self.command))
        except Exception as e:
            self.status_msg.emit(f"Failed to send command to device: {str(e)}", "error")
            self.finished.emit("")
            return

        if self.trigger_config.get('enabled', False):
            if not self.wait_for_trigger(signal_names):
                try:
                    self.serial_port.write(pack('B', Command.STOP))
                except Exception:
                    pass
                return

        now_dt = datetime.datetime.now()
        filename = (f"{now_dt.year}-{now_dt.month:02d}-{now_dt.day:02d}-"
                    f"{now_dt.hour:02d}_{now_dt.minute:02d}_{now_dt.second:02d}.csv")
        headers = ["Time"] + signal_names

        try:
            with open(filename, "w", encoding="utf-8") as f:
                f.write(",".join(headers) + "\n")

                t0 = time.perf_counter()
                t_prev = 0.0
                last_plot = 0.0
                rows = 0

                while self._is_running:
                    batch = self._samples(signal_names)
                    t_now = time.perf_counter() - t0
                    if t_now >= self.duration:
                        break
                    if not batch:
                        continue

                    # spread the batch evenly over the interval it arrived in,
                    # so the time axis reflects real elapsed time
                    span = (t_now - t_prev) / len(batch)
                    for n, values in enumerate(batch, start=1):
                        stamp = t_prev + n * span
                        row = [f"{stamp:.6f}"] + [f"{values[s]:.4f}" for s in signal_names]
                        f.write(",".join(row) + "\n")
                        rows += 1
                    t_prev = t_now

                    if t_now - last_plot >= 1.0 / PLOT_HZ:
                        self.data_ready.emit(t_now, batch[-1])
                        last_plot = t_now

            try:
                self.serial_port.write(pack('B', Command.STOP))
                self.serial_port.reset_stream()
            except Exception:
                pass

            dropped = self.serial_port.frames_dropped
            note = (f" ({dropped} trama(s) descartada(s), "
                    f"{self.despiker.rejected} muestra(s) filtrada(s))"
                    if dropped or self.despiker.rejected else "")
            self.status_msg.emit(f"Captured {rows} samples{note}.", "success")
            self.finished.emit(filename)

        except Exception as e:
            try:
                self.serial_port.write(pack('B', Command.STOP))
            except Exception:
                pass
            self.status_msg.emit(f"Error during CSV acquisition: {str(e)}", "error")
            self.finished.emit("")

    # ------------------------------------------------------------------
    def wait_for_trigger(self, signal_names) -> bool:
        edge = self.trigger_config.get('edge')
        trigger_val = self.trigger_config.get('value', 0.0)
        trigger_type = self.trigger_config.get('type')  # 'I' or 'U'

        if edge not in ('rising', 'falling'):
            self.status_msg.emit("Select trigger edge (Rising/Falling)", "error")
            return False

        self.status_msg.emit("Waiting for trigger...", "info")

        prev_val = None
        trigger_armed = False

        while self._is_running:
            for values in self._samples(signal_names):
                curr_val = self.trigger_signal(values, signal_names, trigger_type)
                if curr_val is None:
                    continue
                if prev_val is None:
                    prev_val = curr_val
                    continue

                delta = 0.0
                if abs(curr_val - prev_val) > 0.05:
                    delta = curr_val - prev_val
                    prev_val = curr_val

                if edge == 'rising' and curr_val < trigger_val:
                    trigger_armed = True
                elif edge == 'falling' and curr_val > trigger_val:
                    trigger_armed = True

                if trigger_armed:
                    if edge == 'rising' and delta > 0 and curr_val > trigger_val:
                        self.status_msg.emit("Trigger activated!", "success")
                        return True
                    if edge == 'falling' and delta < 0 and curr_val < trigger_val:
                        self.status_msg.emit("Trigger activated!", "success")
                        return True
        return False

    @staticmethod
    def trigger_signal(values, signal_names, trigger_type):
        """Pick the current or voltage channel out of a calibrated sample."""
        wanted = "current" if trigger_type == 'I' else "voltage"
        for name in signal_names:
            if wanted in name.lower():
                return values.get(name)
        return values.get(signal_names[0]) if signal_names else None
