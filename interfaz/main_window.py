import os
import platform
import time
from struct import pack

from PyQt6 import uic
from PyQt6.QtWidgets import QMainWindow, QDialog, QVBoxLayout, QPushButton, QApplication
from PyQt6.QtCore import pyqtSignal, QTimer
from PyQt6.QtSerialPort import QSerialPortInfo

from interfaz.serial_protocol.protocol import HessSerialPort
from interfaz.serial_protocol.commands import Command, get_data_names
from interfaz.acquisition.csv_worker import CsvAcquisitionWorker
from interfaz.acquisition.streaming_worker import StreamingWorker
from interfaz.plotting.live_plot import LivePlotWidget
from interfaz import styles
from interfaz.theme import ThemeManager

class PlotDialog(QDialog):
    def __init__(self, signal_names, palette, title="Live Plot", parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(820, 600)

        layout = QVBoxLayout(self)
        self.plot_widget = LivePlotWidget(signal_names, palette)
        layout.addWidget(self.plot_widget)

        # Close button inherits the global app stylesheet; flagged primary.
        self.btn_close = QPushButton("Close Plot", self)
        self.btn_close.setProperty("primary", True)
        self.btn_close.clicked.connect(self.accept)
        layout.addWidget(self.btn_close)

    def apply_theme(self, palette):
        """Recolor the embedded plot when the application theme changes."""
        self.plot_widget.apply_theme(palette)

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
    toggle_stream_started = pyqtSignal()

    def __init__(self):
        super().__init__()

        # Load Qt Designer layout relative to module location
        ui_path = os.path.join(os.path.dirname(__file__), 'main_window.ui')
        uic.loadUi(ui_path, self)
        self.setWindowTitle("HESS Interface")

        # Theme management: apply the global stylesheet and wire the toggle.
        self.plot_dialog = None
        self.theme = ThemeManager(QApplication.instance(), self)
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
        self.btn_stop.clicked.connect(self.stop_acquisition)
        self.btn_load_ref.clicked.connect(self.load_reference)
        self.btn_refresh_ref.clicked.connect(self.refresh_reference)

        # Acquisition modes selection
        self.radio_csv.toggled.connect(self.switch_to_csv)
        self.radio_streaming.toggled.connect(self.switch_to_streaming)

        self.stream_started = False
        self.comando = 0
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
        self.toggle_stream_started.connect(self.__stream_started__)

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

        # Spinbox Configuration
        self.spinbox_ref_value.setDecimals(3)
        self.spinbox_ref_value.setSingleStep(0.005)

        # Prepopulate ports list
        self.refresh_ports()

    def _on_theme_changed(self, palette):
        """React to a theme switch: update the toggle label and any open plot."""
        self.btn_theme_toggle.setText("Light mode" if self.theme.is_dark() else "Dark mode")
        if self.plot_dialog is not None:
            try:
                self.plot_dialog.apply_theme(palette)
            except RuntimeError:
                # The dialog was already closed/destroyed.
                self.plot_dialog = None

    def switch_to_csv(self):
        if self.radio_csv.isChecked():
            self.enable_trigger_signal.emit()
            self.enable_lectura_signal.emit()
            try:
                self.btn_command.clicked.disconnect()
            except Exception:
                pass
            self.btn_command.clicked.connect(self.start_csv_acquisition)

    def switch_to_streaming(self):
        if self.radio_streaming.isChecked():
            self.disable_trigger_signal.emit()
            self.enable_lectura_signal.emit()
            try:
                self.btn_command.clicked.disconnect()
            except Exception:
                pass
            self.btn_command.clicked.connect(self.start_streaming)

    def refresh_ports(self):
        self.baudrates = ['1200', '1800', '2400', '4800', '9600', '19200', '38400', '57600', '115200', '250000', '500000', '921600']
        port_list = []
        ports = QSerialPortInfo.availablePorts()
        for p in ports:
            port_list.append(p.portName())

        self.combo_ports.clear()
        self.combo_baudrates.clear()
        self.combo_ports.addItems(port_list)
        self.combo_baudrates.addItems(self.baudrates)
        self.combo_baudrates.setCurrentText(self.baudrates[-1])

        styles.set_status_text(self.label_status, "Ports refreshed", "info")
        styles.set_button_style(self.btn_connect, True)

    def connect_serial(self):
        self.port = self.combo_ports.currentText()
        self.baud = self.combo_baudrates.currentText()
        if platform.system() == 'Linux':
            self.port = "/dev/" + self.port

        try:
            self.serial_object = HessSerialPort(self.port, self.baud, bytesize=8, stopbits=1, timeout=1.0)
            styles.set_status_text(self.label_status, f"Connecting to: {self.port}...", "info")

            # Disable buttons during connection initialization
            styles.set_button_style(self.btn_connect, False)
            styles.set_button_style(self.btn_refresh_ports, False)

            # Wait 2 seconds for Arduino bootloader reset non-blockingly
            QTimer.singleShot(2000, self._on_serial_connected)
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

    def lectura_enable(self):
        styles.set_label_style(self.label_readings, True, is_title=True)
        styles.set_button_style(self.btn_command, True)
        styles.set_checkable_style(self.check_isc, True)
        styles.set_checkable_style(self.check_ibat, True)
        styles.set_checkable_style(self.check_vbus, True)
        styles.set_checkable_style(self.check_vsc, True)

    def lectura_disable(self):
        styles.set_label_style(self.label_readings, False, is_title=True)
        styles.set_button_style(self.btn_command, False)
        styles.set_checkable_style(self.check_isc, False)
        styles.set_checkable_style(self.check_ibat, False)
        styles.set_checkable_style(self.check_vbus, False)
        styles.set_checkable_style(self.check_vsc, False)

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
        styles.set_button_style(self.btn_stop, True)

    def formato_disable(self):
        styles.set_label_style(self.label_format, False, is_title=True)
        styles.set_checkable_style(self.radio_csv, False)
        styles.set_checkable_style(self.radio_streaming, False)
        styles.set_button_style(self.btn_stop, False)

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

    def __stream_started__(self):
        self.stream_started = not self.stream_started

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

        if self.comando != 0:
            styles.set_status_text(self.label_status, "Valid command configuration", "success")
        else:
            styles.set_status_text(self.label_status, "Invalid command configuration", "error")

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

        # Create live plot window matching signals
        signal_names = get_data_names(self.comando)
        self.plot_dialog = PlotDialog(signal_names, self.theme.current(), title="CSV Acquisition Live Plot", parent=self)
        self.plot_dialog.show()

        trigger_config = {
            'enabled': True,
            'type': 'I' if self.radio_trigger_i.isChecked() else 'U',
            'edge': 'rising' if self.radio_rising_edge.isChecked() else ('falling' if self.radio_falling_edge.isChecked() else None),
            'value': trigger_val
        }

        self.csv_worker = CsvAcquisitionWorker(self.serial_object, self.comando, duration, trigger_config)
        self.csv_worker.data_ready.connect(self.plot_dialog.plot_widget.update_data)
        self.csv_worker.status_msg.connect(self.handle_worker_status)
        self.csv_worker.finished.connect(self.csv_acquisition_finished)

        self.disable_lectura_signal.emit()
        self.csv_worker.start()

    def csv_acquisition_finished(self, filename):
        self.enable_lectura_signal.emit()
        if filename:
            styles.set_status_text(self.label_status, f"Saved CSV: {filename}", "success")
        else:
            styles.set_status_text(self.label_status, "CSV Acquisition stopped", "info")

    def start_streaming(self):
        if self.comando == 0:
            styles.set_status_text(self.label_status, "Configure valid signal combination", "error")
            return

        signal_names = get_data_names(self.comando)
        self.plot_dialog = PlotDialog(signal_names, self.theme.current(), title="Live Data Streaming Plot", parent=self)
        self.plot_dialog.show()

        self.toggle_stream_started.emit()
        self.streaming_worker = StreamingWorker(self.serial_object, self.comando, self.ctrl)
        self.streaming_worker.data_ready.connect(self.plot_dialog.plot_widget.update_data)
        self.streaming_worker.status_msg.connect(self.handle_worker_status)
        self.streaming_worker.ref_refreshed.connect(self.spinbox_ref_value.setValue)
        self.streaming_worker.finished.connect(self.streaming_finished)

        self.disable_lectura_signal.emit()
        self.streaming_worker.start()

    def streaming_finished(self):
        self.enable_lectura_signal.emit()
        self.stream_started = False
        styles.set_status_text(self.label_status, "Streaming stopped", "info")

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

        self.check_isc.setChecked(False)
        self.check_ibat.setChecked(False)
        self.check_vbus.setChecked(False)
        self.check_vsc.setChecked(False)

        self.enable_lectura_signal.emit()
        styles.set_status_text(self.label_status, "Acquisition stopped", "info")
