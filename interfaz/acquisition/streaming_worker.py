from struct import pack
from PyQt6.QtCore import QThread, pyqtSignal
from interfaz.calibration import calibrate
from interfaz.serial_protocol.commands import Command, get_data_names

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
        
        try:
            self.serial_port.write(pack('B', self.command))
        except Exception as e:
            self.status_msg.emit(f"Failed to send streaming command: {str(e)}", "error")
            self.finished.emit()
            return
            
        self.ctrl['break'] = False
        self.ctrl['ref_key'] = 0
        self.time_elapsed = 0.0
        
        while not self.ctrl['break']:
            try:
                self.serial_port.reset_input_buffer()
                key, payload_len = self.serial_port.read_header()
                if key is None or payload_len is None:
                    continue
                    
                # Read payload bytes
                raw_bytes = self.serial_port.read(payload_len)
                if len(raw_bytes) < payload_len:
                    continue
                    
                # Calibrate data points
                values = {}
                num_signals = payload_len // 2
                
                # Update elapsed time based on formula
                self.time_elapsed += (2 * (num_signals + 1)) / 92160.0
                
                for i in range(num_signals):
                    val_idx = i * 2
                    raw_val = int.from_bytes(raw_bytes[val_idx:val_idx+2], byteorder='big')
                    
                    calibrated_val = 0.0
                    sig_name = signal_names[i] if i < len(signal_names) else f"Signal_{i}"
                    
                    calibrated_val = calibrate(key, i, raw_val)
                            
                    values[sig_name] = calibrated_val
                    
                # Emit data to main thread
                self.data_ready.emit(self.time_elapsed, values)
                
                # Check for reference query request (pauses streaming temporarily)
                while self.ctrl['ref_key'] != 0:
                    r_key = 0
                    r_len = 0
                    while r_key != self.ctrl['ref_key'] and not self.ctrl['break']:
                        header = self.serial_port.read_header()
                        r_key = header[0]
                        r_len = header[1]
                        
                    if self.ctrl['break']:
                        break
                        
                    if r_len is not None and r_len > 0:
                        ref_bytes = self.serial_port.read(r_len)
                        entero = int.from_bytes(ref_bytes, byteorder='big')
                        self.ctrl['ref_val'] = entero / (2**20)
                        self.ctrl['ref_key'] = 0
                        self.ref_refreshed.emit(self.ctrl['ref_val'])
                        
            except Exception as e:
                self.status_msg.emit(f"Streaming error: {str(e)}", "error")
                break
                
        # Stop command on device
        try:
            self.serial_port.write(pack('B', Command.STOP))
        except Exception:
            pass
        self.finished.emit()
