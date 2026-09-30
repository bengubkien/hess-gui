"""Print raw ADC counts from the board, with NO calibration applied.

Use this to collect calibration data: the numbers printed here are exactly what
the FPGA sampled, independent of whatever version of calibration.py this machine
happens to have checked out.

    python -m tools.raw_counts                      # auto-detect the port
    python -m tools.raw_counts COM3                 # explicit port
    python -m tools.raw_counts COM3 50              # port + sample count
    python -m tools.raw_counts --signals i_sc,v_bus

Columns follow wire order. The default selection is the five physical
measurements; --signals takes any subset of telemetry.CANONICAL.
"""
import platform
import sys
import time

from serial import SerialException
from serial.tools import list_ports

from gui.acquisition.session import verify_protocol
from gui.acquisition.row_assembler import RowAssembler
from gui.serial_protocol import telemetry
from gui.serial_protocol.framing import Op, Register
from gui.serial_protocol.protocol import HessSerialPort

BAUD = 921600
DEFAULT_SIGNALS = list(telemetry.DISPLAY_ORDER[telemetry.HESS])


def resolve_port(arg):
    """Pick a device path, auto-detecting when one wasn't given."""
    if arg:
        # the GUI stores bare names on Linux ("ttyUSB0"); accept either form
        if platform.system() == "Linux" and not arg.startswith("/dev/"):
            arg = "/dev/" + arg
        return arg
    ports = list_ports.comports()
    return ports[0].device if len(ports) == 1 else None


def _print_ports(stream=sys.stderr):
    for port in list_ports.comports():
        print(f"    {port.device}    {port.description}", file=stream)


def _start(sp, mask):
    """Stop, select, then start. The selection is frozen while telemetry runs."""
    verify_protocol(sp)
    sp.reset_stream()
    sp.send_frame(Op.WRITE, Register.STREAM, 0)
    time.sleep(0.05)
    sp.reset_stream()
    sp.write_register(Register.TELEM_SEL, mask)
    divider = sp.read_register(Register.TELEM_DIV)
    sp.send_frame(Op.WRITE, Register.STREAM, 1)
    return divider


def _capture(sp, mask, names, n):
    """Collect n rows, held in memory rather than printed as they arrive.

    Writing to the terminal during a capture -- over SSH especially -- stalls
    the loop, the buffer falls behind and bytes are lost, which is
    indistinguishable from the board dropping them.
    """
    assembler = RowAssembler(mask)
    rows = []
    deadline = time.monotonic() + 10.0
    while len(rows) < n:
        if time.monotonic() > deadline:
            print("Timed out waiting for data. Check the cable and the port.",
                  file=sys.stderr)
            break
        for sample in assembler.feed(
                sp.read_packets(accept_keys=assembler.keys)):
            rows.append([sample.raw[name] for name in names])
            deadline = time.monotonic() + 10.0
            if len(rows) >= n:
                break
    return rows, assembler


def main():
    args = sys.argv[1:]
    names = list(DEFAULT_SIGNALS)
    if "--signals" in args:
        k = args.index("--signals")
        names = [n.strip() for n in args[k + 1].split(",") if n.strip()]
        del args[k:k + 2]

    unknown = [n for n in names if n not in telemetry.BY_NAME]
    if unknown:
        print(f"unknown signals: {', '.join(unknown)}", file=sys.stderr)
        print(f"valid: {', '.join(s.name for s in telemetry.CANONICAL)}",
              file=sys.stderr)
        return 1
    mask = telemetry.mask_of(names)
    names = telemetry.names_of(mask)        # wire order

    if args and args[0].isdigit():          # a bare sample count
        args = [None] + args
    port = resolve_port(args[0] if args else None)
    n = int(args[1]) if len(args) > 1 else 20

    if port is None:
        if not list_ports.comports():
            print("No serial ports found. Is the board plugged in?",
                  file=sys.stderr)
        else:
            print("Several ports found - name one explicitly:", file=sys.stderr)
            _print_ports()
        return 1

    try:
        # exclusive=True fails if another process already holds the port. Two
        # readers steal bytes from each other, which looks exactly like the
        # board losing them.
        sp = HessSerialPort(port, BAUD, bytesize=8, stopbits=1, timeout=1.0,
                            exclusive=True)
    except SerialException as exc:
        print(f"Could not open {port}: {exc}", file=sys.stderr)
        _print_ports()
        if platform.system() == "Linux":
            print("You may also need to be in the 'dialout' group:\n"
                  "    sudo usermod -aG dialout $USER", file=sys.stderr)
        return 1

    try:
        divider = _start(sp, mask)
    except (IOError, SerialException) as exc:
        sp.close()
        print(str(exc), file=sys.stderr)
        return 1
    try:
        rows, assembler = _capture(sp, mask, names, n)
    finally:
        try:
            sp.send_frame(Op.WRITE, Register.STREAM, 0)
        finally:
            sp.close()

    period = (telemetry.period_from_divider(divider.value)
              if divider is not None and divider.ok
              else telemetry.sample_period(mask))
    print(f"# {port} @ {BAUD} - raw values, unconverted")
    print(f"# hardware sampling: {1.0 / period:.1f} Hz "
          f"({period * 1e6:.2f} us per row)")
    for counts in rows:
        print("  ".join(f"{name}={count:d}"
                        for name, count in zip(names, counts)))
    print(f"# {len(rows)} rows | frames rejected: {sp.frames_dropped}"
          f" | buffer overflows: {sp.overflows}"
          f" | partial rows: {assembler.partial_rows}"
          f" | out-of-range rows: {assembler.bad_rows}")
    for reason, count in sorted(sp.rejects.items(), key=lambda kv: -kv[1]):
        print(f"#   {count:6d}  {reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
