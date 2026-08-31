"""Live streaming: the same wire path as Export, without writing a file."""
import time

from PyQt6.QtCore import QThread, pyqtSignal

from gui.acquisition import session
from gui.acquisition.row_assembler import RowAssembler
from gui.serial_protocol import telemetry

PLOT_HZ = 50.0                      # cap on how often the live plot is updated


class StreamingWorker(QThread):
    data_ready = pyqtSignal(float, dict)  # timestamp, values_dict
    finished = pyqtSignal()
    status_msg = pyqtSignal(str, str)     # message, type

    def __init__(self, serial_port, mask, ctrl):
        """
        mask -- selection mask; see gui.serial_protocol.telemetry
        ctrl -- dict shared with MainWindow containing keys:
                    - 'break': bool
        """
        super().__init__()
        self.serial_port = serial_port
        self.mask = mask
        self.ctrl = ctrl
        self.time_elapsed = 0.0
        #: The sampling period the board reported, once it has answered.
        self.period = 0.0

    def run(self):
        assembler = RowAssembler(self.mask)
        dropped_rows = None
        origin = None

        # The stop has to happen even if the start is what failed. session.start
        # writes STREAM=1 last, so a start whose acknowledgement is lost raises
        # here with the board already streaming; returning without stopping it
        # left the link running while the window reported a failure.
        try:
            try:
                divider, warning = session.start(self.serial_port, self.mask)
            except Exception as exc:
                self.status_msg.emit(f"Failed to start streaming: {exc}", "error")
                return
            if warning:
                self.status_msg.emit(warning, "info")
            self.period = telemetry.period_from_divider(divider)

            # ctrl['break'] is cleared by whoever starts this thread, before
            # start(), and never here. Clearing it here was a deadlock: stop() runs
            # on the GUI thread and can set the flag before this line executes, at
            # which point this wiped the request and looped forever while the GUI
            # sat in QThread.wait(). Connecting and immediately disconnecting was
            # enough to hang the window.
            self.time_elapsed = 0.0

            last_plot = time.perf_counter()
            warned_backlog = False

            while not self.ctrl['break']:
                try:
                    packets = self.serial_port.read_packets(
                        accept_keys=assembler.keys)
                    rows = assembler.feed(packets)
                    if not rows:
                        continue

                    # Only the newest row is displayed, so the rest of the batch is
                    # skipped rather than flooding the plot with thousands of
                    # points. At up to 12 kHz, decoding every row just to discard
                    # it would starve the GUI.
                    now = time.perf_counter()
                    if now - last_plot >= 1.0 / PLOT_HZ:
                        # The time axis is the board's, not the host's: the sample
                        # in slot n was taken at n * period, whenever it arrived.
                        latest = rows[-1]
                        if origin is None:
                            origin = latest.slot
                        stamp = (latest.slot - origin) * self.period
                        self.time_elapsed = stamp
                        self.data_ready.emit(
                            stamp, telemetry.decode_row(latest.raw))
                        last_plot = now

                    if not warned_backlog and self.serial_port.backlog > 32768:
                        warned_backlog = True
                        self.status_msg.emit(
                            "Serial backlog growing: display may lag behind the board.",
                            "info")

                except Exception as e:
                    self.status_msg.emit(f"Streaming error: {str(e)}", "error")
                    break

        finally:
            if getattr(self.serial_port, "is_open", False):
                dropped_rows = session.stop(self.serial_port)
            self._report_health(assembler, dropped_rows)
            self.finished.emit()

    # ------------------------------------------------------------------
    def _report_health(self, assembler, dropped_rows):
        notes = []
        if self.serial_port.frames_dropped:
            notes.append(f"{self.serial_port.frames_dropped} trama(s) "
                         f"descartada(s) por el lector")
        if assembler.partial_rows:
            notes.append(f"{assembler.partial_rows} fila(s) incompleta(s)")
        if assembler.bad_rows:
            notes.append(f"{assembler.bad_rows} fila(s) fuera de rango")
        if dropped_rows:
            notes.append(f"{dropped_rows} fila(s) perdida(s) en la placa")
        if notes:
            self.status_msg.emit(", ".join(notes) + ".", "info")
