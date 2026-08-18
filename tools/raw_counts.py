"""Print raw ADC counts from the board, with NO calibration applied.

Use this to collect calibration data: the numbers printed here are exactly
what the FPGA sampled, independent of whatever version of calibration.py
this machine happens to have checked out.

    python -m tools.raw_counts COM3

Column order is physical: I_sc, I_bat, V_bus, V_sc.
"""
import sys
from struct import pack
from interfaz.serial_protocol.protocol import HessSerialPort

CMD = 7                                    # KLV_all
NAMES = ["I_sc", "I_bat", "V_bus", "V_sc"]  # payload order for key 7

def main():
    port = sys.argv[1] if len(sys.argv) > 1 else "COM3"
    n = int(sys.argv[2]) if len(sys.argv) > 2 else 20

    sp = HessSerialPort(port, 921600, bytesize=8, stopbits=1, timeout=1.0)
    sp.write(pack("B", CMD))
    got = 0
    try:
        while got < n:
            key, payload_len = sp.read_header()
            if key is None:
                print("timeout - is SW[8] up?", file=sys.stderr)
                return 1
            if key != CMD or not payload_len:
                continue
            payload = sp.read(payload_len)
            if len(payload) < payload_len:
                continue
            counts = [int.from_bytes(payload[i:i + 2], "big")
                      for i in range(0, payload_len, 2)]
            print("  ".join(f"{nm}={c:4d}" for nm, c in zip(NAMES, counts)))
            got += 1
    finally:
        sp.write(pack("B", 0))          # STOP
        sp.close()
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
