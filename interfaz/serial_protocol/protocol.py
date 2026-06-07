import serial
from serial import Serial

class HessSerialPort(Serial):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        
    def read_header(self) -> tuple[int | None, int | None]:
        limite_inf = b'\xFF\x00'
        limite_sup = b'\xFF\xFF'
        size = 2
        line = bytearray()
        
        while True:
            c = self.read(1)
            if c:
                line += c
                if len(line) > size:
                    line.pop(0)
                if len(line) == size:
                    val = int.from_bytes(line, byteorder='big')
                    val_inf = int.from_bytes(limite_inf, byteorder='big')
                    val_sup = int.from_bytes(limite_sup, byteorder='big')
                    if val_inf < val < val_sup:
                        key = self._extract_key(line)
                        payload_len = self._extract_length(line)
                        return key, payload_len
            else:
                break
        return None, None
        
    def _extract_key(self, line: bytearray) -> int:
        return int(line[-1] >> 4)
        
    def _extract_length(self, line: bytearray) -> int:
        return int(line[-1] & 0x0F)
