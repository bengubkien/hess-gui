import os
import datetime
from struct import pack
from PyQt6.QtCore import QThread, pyqtSignal
from interfaz.calibration import calibrate
from interfaz.serial_protocol.commands import Command, get_data_names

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
        
    def stop(self):
        self._is_running = False

    def run(self):
        # 1. Send command to hardware
        try:
            self.serial_port.write(pack('B', self.command))
        except Exception as e:
            self.status_msg.emit(f"Failed to send command to device: {str(e)}", "error")
            self.finished.emit("")
            return
        
        # 2. Wait for trigger
        if self.trigger_config.get('enabled', False):
            if not self.wait_for_trigger():
                # Stop command on device
                try:
                    self.serial_port.write(pack('B', Command.STOP))
                except Exception:
                    pass
                return
            
        # 3. CSV File setup
        now = datetime.datetime.now()
        filename = f"{now.year}-{now.month:02d}-{now.day:02d}-{now.hour:02d}_{now.minute:02d}_{now.second:02d}.csv"
        
        signal_names = get_data_names(self.command)
        headers = ["Time"] + signal_names
        
        try:
            with open(filename, "w", encoding="utf-8") as f:
                # Write CSV header
                f.write(",".join(headers) + "\n")
                
                time_elapsed = 0.0
                
                while time_elapsed < self.duration and self._is_running:
                    self.serial_port.reset_input_buffer()
                    key, payload_len = self.serial_port.read_header()
                    if key is None or payload_len is None:
                        continue
                        
                    # Read all data bytes
                    raw_bytes = self.serial_port.read(payload_len)
                    if len(raw_bytes) < payload_len:
                        continue
                        
                    # Calibrate data points
                    values = {}
                    num_signals = payload_len // 2
                    
                    for i in range(num_signals):
                        val_idx = i * 2
                        raw_val = int.from_bytes(raw_bytes[val_idx:val_idx+2], byteorder='big')
                        
                        calibrated_val = 0.0
                        sig_name = signal_names[i] if i < len(signal_names) else f"Signal_{i}"
                        
                        calibrated_val = calibrate(key, i, raw_val)
                                
                        values[sig_name] = calibrated_val
                        
                    # Write to file
                    row_data = [f"{time_elapsed:.4f}"] + [f"{values[name]:.4f}" for name in signal_names]
                    f.write(",".join(row_data) + "\n")
                    
                    # Emit data for live plot
                    self.data_ready.emit(time_elapsed, values)
                    
                    # Update elapsed time
                    time_elapsed += ((2 * (num_signals + 1)) / 70892.3) * 100
                    
            # Stop command on device
            self.serial_port.write(pack('B', Command.STOP))
            self.finished.emit(filename)
            
        except Exception as e:
            try:
                self.serial_port.write(pack('B', Command.STOP))
            except Exception:
                pass
            self.status_msg.emit(f"Error during CSV acquisition: {str(e)}", "error")
            self.finished.emit("")
            
    def wait_for_trigger(self) -> bool:
        edge = self.trigger_config.get('edge')
        trigger_val = self.trigger_config.get('value', 0.0)
        trigger_type = self.trigger_config.get('type') # 'I' or 'U'
        
        if edge not in ('rising', 'falling'):
            self.status_msg.emit("Select trigger edge (Rising/Falling)", "error")
            return False
            
        self.status_msg.emit("Waiting for trigger...", "info")
        
        # Read initial sample
        self.serial_port.reset_input_buffer()
        key, payload_len = self.serial_port.read_header()
        if key is None or payload_len is None:
            return False
            
        raw_bytes = self.serial_port.read(payload_len)
        if len(raw_bytes) < payload_len:
            return False
            
        init_val = self.get_trigger_signal_value(key, payload_len, raw_bytes, trigger_type)
        if init_val is None:
            return False
            
        prev_val = init_val
        trigger_armed = False
        
        while self._is_running:
            self.serial_port.reset_input_buffer()
            key, payload_len = self.serial_port.read_header()
            if key is None or payload_len is None:
                continue
                
            raw_bytes = self.serial_port.read(payload_len)
            if len(raw_bytes) < payload_len:
                continue
                
            curr_val = self.get_trigger_signal_value(key, payload_len, raw_bytes, trigger_type)
            if curr_val is None:
                continue
                
            delta = 0.0
            if abs(curr_val - prev_val) > 0.05:
                delta = curr_val - prev_val
                prev_val = curr_val
                
            # Arm logic
            if edge == 'rising' and curr_val < trigger_val:
                trigger_armed = True
            elif edge == 'falling' and curr_val > trigger_val:
                trigger_armed = True
                
            # Trigger logic
            if trigger_armed:
                if edge == 'rising' and delta > 0 and curr_val > trigger_val:
                    self.status_msg.emit("Trigger activated!", "success")
                    return True
                elif edge == 'falling' and delta < 0 and curr_val < trigger_val:
                    self.status_msg.emit("Trigger activated!", "success")
                    return True
                    
        return False
        
    def get_trigger_signal_value(self, key, payload_len, raw_bytes, trigger_type) -> float | None:
        num_signals = payload_len // 2
        if num_signals == 0:
            return None
            
        vals = []
        for i in range(num_signals):
            val_idx = i * 2
            raw_val = int.from_bytes(raw_bytes[val_idx:val_idx+2], byteorder='big')
            
            calibrated_val = 0.0
            calibrated_val = calibrate(key, i, raw_val)
            vals.append(calibrated_val)
            
        if payload_len == 4:
            if trigger_type == 'I':
                return vals[0]
            elif trigger_type == 'U':
                return vals[1]
        elif payload_len == 8:
            if trigger_type == 'I':
                return vals[0]
            elif trigger_type == 'U':
                return vals[2]
        else:
            return vals[0]
            
        return None
