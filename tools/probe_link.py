"""@brief Raw serial link probe for debugging silent or garbled FPGA replies.
@ingroup tools

Sends `STATUS` and `PROTOCOL` read frames and prints raw hex responses so
silence, TX/RX loopback, wrong baud rate, and bad CRCs are immediately clear:

@verbatim
    python -m tools.probe_link                  # auto-detect port
    python -m tools.probe_link /dev/ttyUSB0
    python -m tools.probe_link COM5 115200
@endverbatim
"""
import platform
import sys
import time

import serial
from serial import SerialException

from gui.serial_protocol.framing import (RESPONSE_KEY, RESPONSE_PAYLOAD_LEN,
                                         Register, Status, parse_response,
                                         read_frame)
from tools.raw_counts import _print_ports, resolve_port

BAUD = 921600

## Listen window per command frame in seconds.
LISTEN_S = 0.5

_HEADER = bytes([0xFF, (RESPONSE_KEY << 4) | RESPONSE_PAYLOAD_LEN])


def _hex(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data) if data else "(nothing)"


def _listen(sp, seconds: float) -> bytes:
    data = b""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        data += sp.read(sp.in_waiting or 1)
    return data


def _verdict(sent: bytes, got: bytes) -> str:
    """One line on what the bytes mean."""
    if not got:
        return ("silence: no byte reached the adapter's RX. The design is not "
                "running, the board's TX is not wired to the adapter's RX, or "
                "the grounds are not shared.")
    if got.startswith(sent):
        return ("echo: the frame came back unchanged, so TX is looped to RX. "
                "Fine for testing the adapter; not a board.")
    at = got.find(_HEADER)
    if at >= 0 and len(got) >= at + 2 + RESPONSE_PAYLOAD_LEN:
        reply = parse_response(got[at + 2:at + 2 + RESPONSE_PAYLOAD_LEN])
        if reply is None:
            return "a reply header, but its CRC is wrong: noise on the line."
        try:
            status = Status(reply.status).name
        except ValueError:
            status = f"{reply.status:#04x}"
        return (f"reply: register {reply.address:#04x} = {reply.value} "
                f"({reply.value:#x}), status {status}.")
    if got[:1] == b"\xff":
        return ("telemetry or a partial packet: the board is transmitting. "
                "Run it again; a capture left running can crowd the reply out.")
    return ("bytes, but not a reply: usually the wrong baud rate (try 115200), "
            "or a design that is not this firmware.")


def main():
    args = sys.argv[1:]
    port = resolve_port(args[0] if args else None)
    baud = int(args[1]) if len(args) > 1 else BAUD
    if port is None:
        print("Name the port; found:", file=sys.stderr)
        _print_ports()
        return 1

    try:
        # exclusive: a GUI still holding the port would take the reply.
        sp = serial.Serial(port, baud, bytesize=8, parity="N", stopbits=1,
                           timeout=0.05, exclusive=True)
    except SerialException as exc:
        print(f"Could not open {port}: {exc}", file=sys.stderr)
        print("If the GUI is connected to it, disconnect there first. Ports:",
              file=sys.stderr)
        _print_ports()
        if platform.system() == "Linux":
            print("Or join 'dialout': sudo usermod -aG dialout $USER",
                  file=sys.stderr)
        return 1

    print(f"# {port} @ {baud} 8N1")
    with sp:
        time.sleep(0.2)
        idle = _listen(sp, LISTEN_S)
        print(f"idle      <- {_hex(idle[:48])}"
              + (f" ... ({len(idle)} bytes)" if len(idle) > 48 else ""))
        for register in (Register.STATUS, Register.PROTOCOL):
            sp.reset_input_buffer()
            sent = read_frame(register)
            sp.write(sent)
            sp.flush()
            got = _listen(sp, LISTEN_S)
            print(f"{register.name:9} -> {_hex(sent)}")
            print(f"{'':9} <- {_hex(got[:48])}")
            print(f"{'':9}    {_verdict(sent, got)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
