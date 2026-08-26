import time
from PyQt6.QtCore import QThread, pyqtSignal
from interfaz.calibration import calibrate, CalibrationError
from interfaz.serial_protocol.commands import Command, get_data_names
from interfaz.serial_protocol.framing import Op, Register
from interfaz.serial_protocol.protocol import HessSerialPort

PLOT_HZ = 50.0                      # cap on how often the live plot is updated


class StreamingWorker(QThread):
    data_ready = pyqtSignal(float, dict) # timestamp, values_dict
    finished = pyqtSignal()
    status_msg = pyqtSignal(str, str)    # message, type ("success", "error", "info")

    def __init__(self, serial_port, command, ctrl):
        """
        ctrl: dict shared with MainWindow containing keys:
            - 'break': bool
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
            # Confirmed, not just sent. An unacknowledged command leaves the
            # window showing "Streaming" over a plot that will never move.
            started = self.serial_port.write_register(Register.STREAM, self.command)
            if started is None:
                raise IOError("the board did not acknowledge the streaming command")
            if not started.ok:
                raise IOError(f"the board refused the streaming command: "
                              f"{started.describe()}")
        except Exception as e:
            self.status_msg.emit(f"Failed to send streaming command: {str(e)}", "error")
            self.finished.emit()
            return

        # ctrl['break'] is cleared by whoever starts this thread, before
        # start(), and never here. Clearing it here was a deadlock: stop() runs
        # on the GUI thread and can set the flag before this line executes, at
        # which point this wiped the request and looped forever while the GUI
        # sat in QThread.wait(). Connecting and immediately disconnecting was
        # enough to hang the window.
        self.time_elapsed = 0.0

        t0 = time.perf_counter()
        last_plot = 0.0
        bad_samples = 0
        warned_backlog = False

        while not self.ctrl['break']:
            try:
                packets = self.serial_port.read_packets(
                    accept_keys={self.command})
                now = time.perf_counter() - t0

                if not packets:
                    continue

                # Only the newest sample is displayed, so scan the batch
                # cheaply and calibrate once - at 23k packets/s, converting
                # every one just to discard it would starve the GUI.
                newest = None
                for key, payload in packets:
                    if len(payload) == 2 * n_expected:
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
        if dropped:
            self.status_msg.emit(
                f"{dropped} trama(s) descartada(s) por el lector.", "info")

        # Stop command on device. The reply is not waited for: this also runs
        # after an error, and a board that stopped answering must not turn
        # stopping a capture into another stall.
        try:
            self.serial_port.send_frame(Op.WRITE, Register.STREAM, Command.STOP)
            self.serial_port.reset_stream()
        except Exception:
            pass
        self.finished.emit()
