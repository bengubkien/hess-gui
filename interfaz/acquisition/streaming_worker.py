import time
from struct import pack
from PyQt6.QtCore import QThread, pyqtSignal
from interfaz.calibration import calibrate, CalibrationError
from interfaz.filtering import Despiker
from interfaz.serial_protocol.commands import Command, get_data_names
from interfaz.serial_protocol.protocol import HessSerialPort

REF_KEYS = frozenset({12, 13, 14, 15})
PLOT_HZ = 50.0                      # cap on how often the live plot is updated


class StreamingWorker(QThread):
    data_ready = pyqtSignal(float, dict) # timestamp, values_dict
    finished = pyqtSignal()
    status_msg = pyqtSignal(str, str)    # message, type ("success", "error", "info")
    ref_refreshed = pyqtSignal(float)

    def __init__(self, serial_port, command, ctrl):
        """
        ctrl: dict shared with MainWindow containing keys:
            - 'break': bool
            - 'ref_key': int
            - 'ref_val': float
        """
        super().__init__()
        self.serial_port = serial_port
        self.command = command
        self.ctrl = ctrl
        self.time_elapsed = 0.0

    def run(self):
        signal_names = get_data_names(self.command)
        n_expected = len(signal_names)

        try:
            self.serial_port.reset_stream()
            self.serial_port.write(pack('B', self.command))
        except Exception as e:
            self.status_msg.emit(f"Failed to send streaming command: {str(e)}", "error")
            self.finished.emit()
            return

        self.ctrl['break'] = False
        self.ctrl['ref_key'] = 0
        self.time_elapsed = 0.0

        t0 = time.perf_counter()
        last_plot = 0.0
        bad_samples = 0
        despiker = Despiker(3)   # descarta muestras corrompidas en el enlace
        warned_backlog = False

        while not self.ctrl['break']:
            try:
                pending_ref = self.ctrl['ref_key']
                accept = {self.command} | ({pending_ref} if pending_ref else set())
                packets = self.serial_port.read_packets(accept_keys=accept)
                now = time.perf_counter() - t0

                if not packets:
                    continue

                # Only the newest sample is displayed, so scan the batch
                # cheaply and calibrate once - at 23k packets/s, converting
                # every one just to discard it would starve the GUI.
                newest = None
                for key, payload in packets:
                    if key in REF_KEYS:
                        if key == pending_ref and len(payload) == 4:
                            val = int.from_bytes(payload, byteorder='big') / (2 ** 20)
                            self.ctrl['ref_val'] = val
                            self.ctrl['ref_key'] = 0
                            pending_ref = 0
                            self.ref_refreshed.emit(val)
                    elif len(payload) == 2 * n_expected:
                        newest = (key, payload)
                    else:
                        bad_samples += 1

                latest = None
                if newest is not None:
                    key, payload = newest
                    try:
                        latest = {signal_names[i]: calibrate(key, i, c)
                                  for i, c in enumerate(HessSerialPort.words(payload))}
                    except CalibrationError:
                        bad_samples += 1

                # the newest sample is the live value; the rest of the batch is
                # skipped rather than flooding the plot with thousands of points
                if latest is not None:
                    latest = despiker.apply(latest)

                if latest is not None and now - last_plot >= 1.0 / PLOT_HZ:
                    self.time_elapsed = now
                    self.data_ready.emit(now, latest)
                    last_plot = now

                if not warned_backlog and self.serial_port.backlog > 32768:
                    warned_backlog = True
                    self.status_msg.emit(
                        "Serial backlog growing: display may lag behind the board.",
                        "info")

            except Exception as e:
                self.status_msg.emit(f"Streaming error: {str(e)}", "error")
                break

        dropped = self.serial_port.frames_dropped + bad_samples
        if dropped or despiker.rejected:
            self.status_msg.emit(
                f"{dropped} trama(s) descartada(s), "
                f"{despiker.rejected} muestra(s) corrompida(s) filtrada(s).", "info")

        # Stop command on device
        try:
            self.serial_port.write(pack('B', Command.STOP))
            self.serial_port.reset_stream()
        except Exception:
            pass
        self.finished.emit()
