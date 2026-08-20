"""Print raw ADC counts from the board, with NO calibration applied.

Use this to collect calibration data: the numbers printed here are exactly
what the FPGA sampled, independent of whatever version of calibration.py
this machine happens to have checked out.

    python -m tools.raw_counts                  # auto-detect the port
    python -m tools.raw_counts /dev/ttyUSB0     # Linux, explicit
    python -m tools.raw_counts COM3             # Windows, explicit
    python -m tools.raw_counts 50               # auto-detect, 50 samples
    python -m tools.raw_counts COM3 50          # port + sample count

Column order is physical: I_sc, I_bat, V_bus, V_sc.
"""
import platform
import sys
import time
from struct import pack

from serial import SerialException
from serial.tools import list_ports

from interfaz.serial_protocol.protocol import HessSerialPort

# Comando por defecto: 7 = todas las senales. Con --cmd N se puede pedir otro,
# para comprobar si el problema depende del canal que se transmite.
CMD_POR_DEFECTO = 7
NOMBRES = {1: ["I_sc"], 2: ["I_bat"], 3: ["V_bus"], 4: ["V_sc"],
           5: ["I_sc", "V_bus"], 6: ["I_bat", "V_sc"],
           7: ["I_sc", "I_bat", "V_bus", "V_sc"]}


def list_available():
    return list(list_ports.comports())


def resolve_port(arg):
    """Pick a device path, auto-detecting when one wasn't given."""
    if arg:
        # the GUI stores bare names on Linux ("ttyUSB0"); accept either form
        if platform.system() == "Linux" and not arg.startswith("/dev/"):
            arg = "/dev/" + arg
        return arg
    ports = list_available()
    return ports[0].device if len(ports) == 1 else None


def main():
    args = sys.argv[1:]
    cmd = CMD_POR_DEFECTO
    if "--cmd" in args:
        k = args.index("--cmd")
        cmd = int(args[k + 1])
        del args[k:k + 2]
    if cmd not in NOMBRES:
        print(f"comando {cmd} no es de datos (validos 1-7)", file=sys.stderr)
        return 1
    nombres = NOMBRES[cmd]
    # allow a bare sample count as the only argument
    if args and args[0].isdigit():
        args = [None] + args
    port_arg = args[0] if args else None
    n = int(args[1]) if len(args) > 1 else 20

    port = resolve_port(port_arg)
    if port is None:
        ports = list_available()
        if not ports:
            print("No serial ports found. Is the board plugged in?", file=sys.stderr)
        else:
            print("Several ports found - name one explicitly:", file=sys.stderr)
            for p in ports:
                print(f"    {p.device}    {p.description}", file=sys.stderr)
        return 1

    try:
        # exclusive=True falla si otro proceso ya tiene el puerto abierto.
        # Dos lectores sobre el mismo puerto se roban bytes entre si, que es
        # indistinguible de que la placa los pierda.
        sp = HessSerialPort(port, 921600, bytesize=8, stopbits=1,
                            timeout=1.0, exclusive=True)
    except SerialException as exc:
        print(f"Could not open {port}: {exc}", file=sys.stderr)
        ports = list_available()
        if ports:
            print("Available ports:", file=sys.stderr)
            for p in ports:
                print(f"    {p.device}    {p.description}", file=sys.stderr)
        if platform.system() == "Linux":
            print("On Linux you may also need to be in the 'dialout' group:",
                  file=sys.stderr)
            print("    sudo usermod -aG dialout $USER   (then log out and back in)",
                  file=sys.stderr)
        return 1

    # Se captura en memoria y se imprime al final: escribir en la terminal
    # durante la captura (sobre todo por SSH) frena el lazo, el buffer se
    # atrasa y se pierden bytes, que es indistinguible de un fallo de la placa.
    sp.reset_stream()
    sp.write(pack("B", cmd))
    muestras = []
    deadline = time.monotonic() + 10.0
    try:
        while len(muestras) < n:
            if time.monotonic() > deadline:
                print("Timed out waiting for data. Is the comms switch on?",
                      file=sys.stderr)
                break
            for key, payload in sp.read_packets(accept_keys={cmd}):
                counts = HessSerialPort.words(payload)
                if len(counts) != len(nombres):
                    continue
                muestras.append(counts)
                deadline = time.monotonic() + 10.0
                if len(muestras) >= n:
                    break
    finally:
        try:
            sp.write(pack("B", 0))      # STOP
        finally:
            sp.close()

    print(f"# {port} @ 921600 - cuentas crudas del ADC, sin calibrar")
    for counts in muestras:
        print("  ".join(f"{nm}={c:4d}" for nm, c in zip(nombres, counts)))
    print(f"# {len(muestras)} muestras | tramas rechazadas: {sp.frames_dropped}"
          f" | desbordes de buffer: {sp.overflows}")
    for motivo, cuenta in sorted(sp.rejects.items(), key=lambda kv: -kv[1]):
        print(f"#   {cuenta:6d}  {motivo}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
