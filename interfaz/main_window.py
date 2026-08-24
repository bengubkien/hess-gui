import os
import platform
import time
from struct import pack

from PyQt6 import uic
from PyQt6.QtCore import QSize
from PyQt6.QtWidgets import QMainWindow, QApplication
from PyQt6.QtCore import pyqtSignal, QTimer

from interfaz.serial_protocol.protocol import HessSerialPort
from interfaz.serial_protocol.ports import available_ports
from interfaz.serial_protocol.virtual_port import (VirtualHessPort, VIRTUAL_PORT_ID,
                                                   VIRTUAL_PORT_LABEL)
from interfaz.serial_protocol.commands import Command, get_data_names
from interfaz.acquisition.csv_worker import CsvAcquisitionWorker
from interfaz.acquisition.streaming_worker import StreamingWorker
from interfaz.plotting.plot_manager import PlotManager
from interfaz import styles
from interfaz.icons import transport_icon, ICON_PX
from interfaz.theme import ThemeManager

class MainWindow(QMainWindow):
    enable_lectura_signal = pyqtSignal()
    disable_lectura_signal = pyqtSignal()
    enable_trigger_signal = pyqtSignal()
    disable_trigger_signal = pyqtSignal()
    enable_formato_signal = pyqtSignal()
    disable_formato_signal = pyqtSignal()
    enable_ref_signal = pyqtSignal()
    disable_ref_signal = pyqtSignal()
    enable_load_ref_signal = pyqtSignal()
    disable_load_ref_signal = pyqtSignal()

    def __init__(self):
        super().__init__()

        # Load Qt Designer layout relative to module location
        ui_path = os.path.join(os.path.dirname(__file__), 'main_window.ui')
        uic.loadUi(ui_path, self)
        self.setWindowTitle("HESS Interface")

        # Theme management: apply the global stylesheet and wire the toggle.
        # PlotManager must exist before the first apply(), which recolors any
        # open plot windows through _on_theme_changed.
        self.theme = ThemeManager(QApplication.instance(), self)
        self.plots = PlotManager(self.theme, self)
        self.theme.theme_changed.connect(self._on_theme_changed)
        self.btn_theme_toggle.clicked.connect(self.theme.toggle)
        self.theme.apply()

        styles.set_status_text(self.label_status, "Ready", "info")

        # Initialise Input Masks
        self.input_csv_time.setInputMask("99.99")
        self.input_trigger_value.setInputMask("9.99")
        self.input_csv_time.setText("02.00")
        self.input_trigger_value.setText("1.00")

        # Connect GUI Buttons
        self.btn_refresh_ports.clicked.connect(self.refresh_ports)
        self.btn_connect.clicked.connect(self.connect_serial)
        self.btn_connect.clicked.connect(self.enable_formato_signal)
        self.btn_disconnect.clicked.connect(self.disconnect_serial)
        self.btn_disconnect.clicked.connect(self.disable_lectura_signal)
        self.btn_disconnect.clicked.connect(self.disable_formato_signal)
        self.btn_disconnect.clicked.connect(self.disable_trigger_signal)
        self.btn_load_ref.clicked.connect(self.load_reference)
        self.btn_refresh_ref.clicked.connect(self.refresh_reference)

        self.btn_plot.clicked.connect(self.generate_plot)
        self.btn_play.clicked.connect(self.play)
        self.btn_pause.clicked.connect(self.pause)
        self._apply_transport_icons(self.theme.current())

        # Acquisition modes selection
        self.radio_csv.toggled.connect(self.switch_to_csv)
        self.radio_streaming.toggled.connect(self.switch_to_streaming)

        self.stream_started = False
        self.comando = 0            # CSV only: which columns to record
        self._active_signals = []   # what the running acquisition carries
        self._paused = False        # pause keeps the traces; a fresh run clears
        self.ctrl = {'break': False, 'ref_key': 0, 'ref_val': 0}
        self.serial_object = None

        # Link Thread / Worker Management signals
        self.enable_ref_signal.connect(self.ref_enable)
        self.disable_ref_signal.connect(self.ref_disable)
        self.enable_lectura_signal.connect(self.lectura_enable)
        self.disable_lectura_signal.connect(self.lectura_disable)
        self.enable_trigger_signal.connect(self.trigger_enable)
        self.disable_trigger_signal.connect(self.trigger_disable)
        self.enable_formato_signal.connect(self.formato_enable)
        self.disable_formato_signal.connect(self.formato_disable)
        self.enable_load_ref_signal.connect(self.ref_load_enable)
        self.disable_load_ref_signal.connect(self.ref_load_disable)

        # Connect references checkboxes to load enable
        self.radio_ref_isc.clicked.connect(self.ref_load_enable)
        self.radio_ref_ibat.clicked.connect(self.ref_load_enable)
        self.radio_ref_vbus.clicked.connect(self.ref_load_enable)
        self.radio_ref_vsc.clicked.connect(self.ref_load_enable)

        # Connect command configuration checkboxes
        self.check_isc.stateChanged.connect(self.update_command)
        self.check_ibat.stateChanged.connect(self.update_command)
        self.check_vbus.stateChanged.connect(self.update_command)
        self.check_vsc.stateChanged.connect(self.update_command)
        # check_vbat is connected so the status label stays current, but
        # update_command() deliberately ignores it: CSV still picks a narrow
        # command and v_bat only rides along inside ALL. See
        # docs/csv_export_rework.txt section 1.
        self.check_vbat.stateChanged.connect(self.update_command)

        # Spinbox Configuration
        self.spinbox_ref_value.setDecimals(3)
        self.spinbox_ref_value.setSingleStep(0.005)

        # Prepopulate ports list
        self.refresh_ports()

    def _on_theme_changed(self, palette):
        """React to a theme switch: update the toggle label and every open plot."""
        self.btn_theme_toggle.setText("Light mode" if self.theme.is_dark() else "Dark mode")
        self._apply_transport_icons(palette)
        self.plots.apply_theme(palette)

    # ------------------------------------------------------------------
    # plot windows
    # ------------------------------------------------------------------
    def _checked_signals(self) -> list:
        """Names of the ticked reading checkboxes, in packet order.

        Indexed into the ALL packet's name list rather than hardcoded, so the
        names always match the ones the acquisition workers put in their sample
        dicts. Positions rather than per-signal commands: v_bat has no command
        of its own -- the 4-bit KLV key space is full -- so its only identity is
        where it sits inside ALL.
        """
        names = get_data_names(Command.ALL)
        boxes = (self.check_isc, self.check_ibat, self.check_vbus,
                 self.check_vsc, self.check_vbat)
        return [names[i] for i, box in enumerate(boxes) if box.isChecked()]

    def generate_plot(self):
        """Open a window showing the ticked signals.

        Windows are never edited after creation: to change what one shows, close
        it and generate another. That keeps the plots a plain reflection of the
        checkboxes with no hidden per-window state.
        """
        names = self._checked_signals()
        if not names:
            styles.set_status_text(self.label_status, "Tick the signals to plot", "error")
            return
        win = self.plots.new_window(names)

        # Mid-run the checkboxes can ask for signals the frozen command does not
        # send. Those lines stay empty rather than plotting a false zero, so say
        # so instead of leaving the user staring at a blank trace.
        absent = [n for n in names if n not in self._active_signals] if self._is_acquiring() else []
        if absent:
            styles.set_status_text(
                self.label_status,
                f'Plot opened: {win.windowTitle()} - {len(absent)} signal(s) '
                f'not in the running stream', "info")
        else:
            styles.set_status_text(
                self.label_status, f'Plot opened: {win.windowTitle()}', "success")

    def _is_acquiring(self) -> bool:
        for name in ('csv_worker', 'streaming_worker'):
            worker = getattr(self, name, None)
            if worker is not None and worker.isRunning():
                return True
        return False

    def _apply_transport_icons(self, palette):
        """Repaint the play/pause icons for the active palette.

        They are pixmaps, so unlike everything else in the window they cannot be
        restyled by the stylesheet and have to be regenerated on a theme change.
        """
        ratio = self.devicePixelRatioF()
        for button, shape in ((self.btn_play, 'play'), (self.btn_pause, 'pause')):
            button.setIcon(transport_icon(shape, palette, ICON_PX, ratio))
            button.setIconSize(QSize(ICON_PX, ICON_PX))

    def _connected(self) -> bool:
        return self.serial_object is not None and self.serial_object.is_open

    def _update_transport(self):
        """Make play/pause show what is actually running."""
        running = self._is_acquiring()
        styles.set_button_style(self.btn_play, self._connected() and not running)
        styles.set_button_style(self.btn_pause, running)

    def play(self):
        """Start, or resume after a pause, whichever mode is selected."""
        if not self._connected():
            styles.set_status_text(self.label_status, "Not connected", "error")
            return
        if self.radio_streaming.isChecked():
            # Resuming keeps the traces and carries the time axis on; starting
            # cold clears them.
            self.start_streaming(fresh=not self._paused)
        else:
            self.start_csv_acquisition()
        self._paused = False

    def pause(self):
        """Quiet the board but leave the plots exactly as they are.

        This is what the old STOP did, minus destroying what you were looking
        at: the traces stay on screen and play continues the time axis.
        """
        if not self._is_acquiring():
            return
        self._paused = True
        self.stop_acquisition()

    def closeEvent(self, event):
        """Quiet the board, then close the plot windows so the app can exit."""
        if self._is_acquiring():
            self.stop_acquisition()
        self.plots.close_all()
        super().closeEvent(event)

    def switch_to_csv(self):
        if not self.radio_csv.isChecked():
            return
        if self._is_acquiring():
            self.stop_acquisition()      # leaving streaming: quiet the board
        self._paused = False
        self.enable_trigger_signal.emit()
        self.enable_lectura_signal.emit()

    def switch_to_streaming(self):
        """Selecting Streaming turns the stream on.

        Streaming is a service rather than a command to be configured: it runs,
        and plot windows are views onto it. Nothing has to be selected first and
        there is no START to press.
        """
        if not self.radio_streaming.isChecked():
            return
        self.disable_trigger_signal.emit()
        self.enable_lectura_signal.emit()
        self._paused = False
        if self._connected():
            self.start_streaming(fresh=True)

    def refresh_ports(self):
        self.baudrates = ['1200', '1800', '2400', '4800', '9600', '19200', '38400', '57600', '115200', '250000', '500000', '921600']
        self.combo_ports.clear()
        self.combo_baudrates.clear()
        # The label is for the user; the device name rides along as item data,
        # so renaming a board in the UI cannot change what actually gets opened.
        for label, port_name in available_ports():
            self.combo_ports.addItem(label, port_name)
        self.combo_baudrates.addItems(self.baudrates)
        self.combo_baudrates.setCurrentText(self.baudrates[-1])

        styles.set_status_text(self.label_status, "Ports refreshed", "info")
        styles.set_button_style(self.btn_connect, True)

    def connect_serial(self):
        selected = self.combo_ports.currentData()
        if not selected:
            styles.set_status_text(self.label_status, "No port selected", "error")
            return
        self.baud = self.combo_baudrates.currentText()

        try:
            if selected == VIRTUAL_PORT_ID:
                self.port = VIRTUAL_PORT_LABEL
                self.serial_object = VirtualHessPort()
                settle_ms = 0        # nothing to reset, nothing to wait for
            else:
                self.port = "/dev/" + selected if platform.system() == 'Linux' else selected
                self.serial_object = HessSerialPort(self.port, self.baud, bytesize=8, stopbits=1, timeout=1.0)
                settle_ms = 2000     # Arduino bootloader reset
            styles.set_status_text(self.label_status, f"Connecting to: {self.port}...", "info")

            # Disable buttons during connection initialization
            styles.set_button_style(self.btn_connect, False)
            styles.set_button_style(self.btn_refresh_ports, False)

            QTimer.singleShot(settle_ms, self._on_serial_connected)
        except Exception as e:
            styles.set_status_text(self.label_status, f"Connection failed: {str(e)}", "error")
            print(f"Error opening serial port: {e}")
            styles.set_button_style(self.btn_connect, True)
            styles.set_button_style(self.btn_refresh_ports, True)

    def _on_serial_connected(self):
        if self.serial_object is None or not self.serial_object.is_open:
            styles.set_status_text(self.label_status, "Connection lost during initialization", "error")
            styles.set_button_style(self.btn_connect, True)
            styles.set_button_style(self.btn_refresh_ports, True)
            return

        styles.set_status_text(self.label_status, f"Connected to: {self.port}", "success")
        self.enable_ref_signal.emit()

        styles.set_button_style(self.btn_disconnect, True)
        styles.set_button_style(self.btn_refresh_ports, False)
        styles.set_button_style(self.btn_connect, False)

        if self.radio_csv.isChecked():
            self.switch_to_csv()
        elif self.radio_streaming.isChecked():
            self.switch_to_streaming()

    def disconnect_serial(self):
        if self._is_acquiring():
            self.stop_acquisition()
        if self.serial_object is not None:
            try:
                self.serial_object.close()
            except Exception:
                pass
        self.disable_ref_signal.emit()
        self.disable_load_ref_signal.emit()
        styles.set_status_text(self.label_status, f"Disconnected from: {self.port}", "error")

        styles.set_button_style(self.btn_connect, True)
        styles.set_button_style(self.btn_refresh_ports, True)
        styles.set_button_style(self.btn_disconnect, False)
        self._update_transport()

    def lectura_enable(self):
        styles.set_label_style(self.label_readings, True, is_title=True)
        styles.set_button_style(self.btn_plot, True)
        styles.set_checkable_style(self.check_isc, True)
        styles.set_checkable_style(self.check_ibat, True)
        styles.set_checkable_style(self.check_vbus, True)
        styles.set_checkable_style(self.check_vsc, True)
        styles.set_checkable_style(self.check_vbat, True)
        self._update_transport()

    def lectura_disable(self):
        styles.set_label_style(self.label_readings, False, is_title=True)
        styles.set_button_style(self.btn_plot, False)
        styles.set_button_style(self.btn_play, False)
        styles.set_button_style(self.btn_pause, False)
        styles.set_checkable_style(self.check_isc, False)
        styles.set_checkable_style(self.check_ibat, False)
        styles.set_checkable_style(self.check_vbus, False)
        styles.set_checkable_style(self.check_vsc, False)
        styles.set_checkable_style(self.check_vbat, False)

    def trigger_enable(self):
        styles.set_label_style(self.label_csv_time, True, is_title=True)
        styles.set_label_style(self.label_trigger, True, is_title=True)
        styles.set_label_style(self.label_edge, True, is_title=True)

        styles.set_checkable_style(self.radio_trigger_i, True)
        styles.set_checkable_style(self.radio_trigger_u, True)
        styles.set_checkable_style(self.radio_rising_edge, True)
        styles.set_checkable_style(self.radio_falling_edge, True)
        styles.set_checkable_style(self.input_csv_time, True)
        styles.set_checkable_style(self.input_trigger_value, True)

    def trigger_disable(self):
        styles.set_label_style(self.label_csv_time, False, is_title=True)
        styles.set_label_style(self.label_trigger, False, is_title=True)
        styles.set_label_style(self.label_edge, False, is_title=True)

        styles.set_checkable_style(self.radio_trigger_i, False)
        styles.set_checkable_style(self.radio_trigger_u, False)
        styles.set_checkable_style(self.radio_rising_edge, False)
        styles.set_checkable_style(self.radio_falling_edge, False)
        styles.set_checkable_style(self.input_csv_time, False)
        styles.set_checkable_style(self.input_trigger_value, False)

    def formato_enable(self):
        styles.set_label_style(self.label_format, True, is_title=True)
        styles.set_checkable_style(self.radio_csv, True)
        styles.set_checkable_style(self.radio_streaming, True)

    def formato_disable(self):
        styles.set_label_style(self.label_format, False, is_title=True)
        styles.set_checkable_style(self.radio_csv, False)
        styles.set_checkable_style(self.radio_streaming, False)

    def ref_enable(self):
        styles.set_label_style(self.label_reference, True, is_title=True)
        styles.set_checkable_style(self.radio_ref_isc, True)
        styles.set_checkable_style(self.radio_ref_ibat, True)
        styles.set_checkable_style(self.radio_ref_vbus, True)
        styles.set_checkable_style(self.radio_ref_vsc, True)

    def ref_disable(self):
        styles.set_label_style(self.label_reference, False, is_title=True)
        styles.set_checkable_style(self.radio_ref_isc, False)
        styles.set_checkable_style(self.radio_ref_ibat, False)
        styles.set_checkable_style(self.radio_ref_vbus, False)
        styles.set_checkable_style(self.radio_ref_vsc, False)

    def ref_load_enable(self):
        styles.set_checkable_style(self.spinbox_ref_value, True)
        styles.set_button_style(self.btn_load_ref, True)
        styles.set_button_style(self.btn_refresh_ref, True)

    def ref_load_disable(self):
        styles.set_checkable_style(self.spinbox_ref_value, False)
        styles.set_button_style(self.btn_load_ref, False)
        styles.set_button_style(self.btn_refresh_ref, False)

    def load_reference(self):
        if self.serial_object is None or not self.serial_object.is_open:
            styles.set_status_text(self.label_status, "Serial not connected", "error")
            return

        if self.radio_ref_isc.isChecked():
            print("Loading Isc ref")
            cmd = Command.REF_ISC
        elif self.radio_ref_ibat.isChecked():
            print("Loading Ibat ref")
            cmd = Command.REF_IBAT
        elif self.radio_ref_vbus.isChecked():
            print("Loading Vbus ref")
            cmd = Command.REF_VBUS
        elif self.radio_ref_vsc.isChecked():
            print("Loading Vsc ref")
            cmd = Command.REF_VSC
        else:
            styles.set_status_text(self.label_status, "Select reference channel", "error")
            return

        valor_escalonado = self.spinbox_ref_value.value() * (2**20)
        valor_clampeado = max(min(valor_escalonado, (2 ** (32 - 1)) - 1),
                              -(2 ** (32 - 1)))

        # El comando y los cuatro bytes del valor se envian en UNA escritura.
        # Enviarlos de a uno los reparte en transacciones USB distintas, con
        # la latencia del adaptador entre medio (1 a 16 ms), y el
        # decodificador de la placa abandona la secuencia por timeout.
        self.serial_object.write(pack('B', cmd) + pack('>i', int(valor_clampeado)))
        styles.set_status_text(self.label_status, "Reference loaded", "success")

    def refresh_reference(self):
        if self.serial_object is None or not self.serial_object.is_open:
            styles.set_status_text(self.label_status, "Serial not connected", "error")
            return

        if self.radio_ref_isc.isChecked():
            print("Refreshing I1 ref")
            wait = Command.REFRESH_ISC
        elif self.radio_ref_ibat.isChecked():
            print("Refreshing I2 ref")
            wait = Command.REFRESH_IBAT
        elif self.radio_ref_vbus.isChecked():
            print("Refreshing V1 ref")
            wait = Command.REFRESH_VBUS
        elif self.radio_ref_vsc.isChecked():
            print("Refreshing V2 ref")
            wait = Command.REFRESH_VSC
        else:
            styles.set_status_text(self.label_status, "Select reference channel", "error")
            return

        self.serial_object.write(pack('B', wait))

        if self.stream_started:
            self.ctrl['ref_key'] = wait
            # The streaming worker will read the reference from serial, update self.ctrl['ref_val'],
            # and emit the ref_refreshed signal which is connected to self.spinbox_ref_value.setValue.
        else:
            value = None
            deadline = time.monotonic() + 2.0
            while value is None and time.monotonic() < deadline:
                for key, payload in self.serial_object.read_packets(accept_keys={wait}):
                    if len(payload) == 4:
                        value = int.from_bytes(payload, byteorder='big') / (2 ** 20)
                        break

            if value is None:
                styles.set_status_text(
                    self.label_status,
                    "No reply from the board (is the comms switch on?)", "error")
            else:
                self.spinbox_ref_value.setValue(value)
                styles.set_status_text(self.label_status, "Reference refreshed", "success")

    def update_command(self):
        isc = self.check_isc.isChecked()
        ibat = self.check_ibat.isChecked()
        vbus = self.check_vbus.isChecked()
        vsc = self.check_vsc.isChecked()

        if isc and ibat and vbus and vsc:
            self.comando = 7
        elif isc and vbus and not ibat and not vsc:
            self.comando = 5
        elif ibat and vsc and not isc and not vbus:
            self.comando = 6
        elif isc and not ibat and not vbus and not vsc:
            self.comando = 1
        elif ibat and not isc and not vbus and not vsc:
            self.comando = 2
        elif vbus and not isc and not ibat and not vsc:
            self.comando = 3
        elif vsc and not isc and not ibat and not vbus:
            self.comando = 4
        else:
            self.comando = 0

        if self.radio_streaming.isChecked():
            # Streaming carries every channel, so the checkboxes only pick what
            # to plot and no combination can be wrong.
            return
        if self.comando != 0:
            styles.set_status_text(self.label_status, "Valid command configuration", "success")
        else:
            # CSV records exactly the columns asked for, and the board has no
            # command for some pairs -- there is no "both currents".
            styles.set_status_text(
                self.label_status,
                "The board cannot record this combination to CSV", "error")

    def start_csv_acquisition(self):
        if self.comando == 0:
            styles.set_status_text(self.label_status, "Configure valid signal combination", "error")
            return

        if not self.radio_rising_edge.isChecked() and not self.radio_falling_edge.isChecked():
            styles.set_status_text(self.label_status, "Select trigger edge", "error")
            return

        try:
            duration = float(self.input_csv_time.text())
        except ValueError:
            duration = 2.0

        try:
            trigger_val = float(self.input_trigger_value.text())
        except ValueError:
            trigger_val = 1.0

        # Route samples to whichever windows are open; opens one showing
        # everything if the user has not set any up.
        self._active_signals = get_data_names(self.comando)
        self.plots.begin(self._active_signals, open_default=True)

        trigger_config = {
            'enabled': True,
            'type': 'I' if self.radio_trigger_i.isChecked() else 'U',
            'edge': 'rising' if self.radio_rising_edge.isChecked() else ('falling' if self.radio_falling_edge.isChecked() else None),
            'value': trigger_val
        }

        self.csv_worker = CsvAcquisitionWorker(self.serial_object, self.comando, duration, trigger_config)
        self.csv_worker.data_ready.connect(self.plots.dispatch)
        self.csv_worker.status_msg.connect(self.handle_worker_status)
        self.csv_worker.finished.connect(self.csv_acquisition_finished)

        self.csv_worker.start()
        self._update_transport()

    def csv_acquisition_finished(self, filename):
        self.enable_lectura_signal.emit()
        self._update_transport()
        if filename:
            styles.set_status_text(self.label_status, f"Saved CSV: {filename}", "success")
        else:
            styles.set_status_text(self.label_status, "CSV Acquisition stopped", "info")

    def start_streaming(self, fresh=True):
        """Stream every channel.

        Always ALL, never a narrower command. The link carries it comfortably,
        and it means the checkboxes only choose what to *plot* -- so any
        combination works, including the pairs the board has no command for
        (there is no "both currents", see serial_protocol/commands.py).
        """
        if not self._connected() or self._is_acquiring():
            return

        self._active_signals = get_data_names(Command.ALL)
        # Streaming does not clear the windows on resume, and does not conjure
        # one either: it runs continuously, so a window generated later simply
        # fills in from the live stream.
        if fresh:
            self.plots.begin(self._active_signals, open_default=False)
        else:
            self.plots.resume()

        self.stream_started = True
        self.streaming_worker = StreamingWorker(self.serial_object, Command.ALL, self.ctrl)
        self.streaming_worker.data_ready.connect(self.plots.dispatch)
        self.streaming_worker.status_msg.connect(self.handle_worker_status)
        self.streaming_worker.ref_refreshed.connect(self.spinbox_ref_value.setValue)
        self.streaming_worker.finished.connect(self.streaming_finished)

        self.streaming_worker.start()
        self._update_transport()
        styles.set_status_text(self.label_status, "Streaming", "success")

    def streaming_finished(self):
        self.enable_lectura_signal.emit()
        self.stream_started = False
        self._update_transport()
        styles.set_status_text(
            self.label_status,
            "Paused" if self._paused else "Streaming stopped", "info")

    def handle_worker_status(self, msg, msg_type):
        styles.set_status_text(self.label_status, msg, msg_type)

    def stop_acquisition(self):
        if self.serial_object is not None and self.serial_object.is_open:
            try:
                self.serial_object.write(pack('B', Command.STOP))
            except Exception:
                pass

        self.ctrl['break'] = True

        # Stop background worker threads
        if hasattr(self, 'csv_worker') and self.csv_worker.isRunning():
            self.csv_worker.stop()
            self.csv_worker.wait()

        if hasattr(self, 'streaming_worker') and self.streaming_worker.isRunning():
            self.streaming_worker.wait()

        self.stream_started = False
        self._active_signals = []

        # The checkboxes are deliberately left as they are. They choose what to
        # plot, not what to acquire, so a pause must not wipe the selection.
        self.enable_lectura_signal.emit()
        self._update_transport()
