"""Diagnostico del enlace serie: de donde salen las muestras corrompidas.

Corre una matriz de ensayos sobre la misma placa y en la misma sesion, para
separar dos preguntas que hasta ahora estaban mezcladas:

  1. LECTOR: el lector antiguo (vaciaba el buffer en cada iteracion) frente al
     nuevo (mantiene el buffer y conserva el paquete parcial). Si el antiguo
     sale limpio y el nuevo no, el cambio de lector expuso una perdida de bytes
     que ya existia. Si los dos salen igual de sucios, el lector no tiene nada
     que ver.

  2. CANAL: cada comando transmite bytes distintos. El flujo de V_bus contiene
     el byte 0x04, que el decodificador de la placa interpreta como "transmitir
     V_sc"; el de V_sc no contiene ningun byte de comando. Si transmitir V_bus
     se corrompe mucho mas que transmitir V_sc, la placa esta escuchando su
     propia linea de transmision.

La deteccion se hace sobre cuentas crudas del ADC, no sobre unidades fisicas:
en el banco las senales son casi constantes (jitter de un par de cuentas),
mientras que una muestra corrompida se desvia decenas o cientos de cuentas.

    python -m tools.diagnose_link /dev/ttyUSB0
    python -m tools.diagnose_link /dev/ttyUSB0 --n 300
"""
import platform
import sys
import time
from statistics import median
from struct import pack

from serial import SerialException
from serial.tools import list_ports

from interfaz.serial_protocol.protocol import HessSerialPort

BAUD = 921600
UMBRAL_CUENTAS = 50      # separa el jitter normal (~2) de una corrupcion (>80)
NOMBRES = {3: ["V_bus"], 4: ["V_sc"], 7: ["I_sc", "I_bat", "V_bus", "V_sc"]}


# ----------------------------------------------------------------------
# lector antiguo: vaciaba el buffer antes de cada lectura
# ----------------------------------------------------------------------
def _cabecera_antigua(sp):
    """Reproduce read_header() tal como estaba antes de 277b932."""
    linea = bytearray()
    while True:
        c = sp.read(1)
        if not c:
            return None, None
        linea += c
        if len(linea) > 2:
            linea.pop(0)
        if len(linea) == 2:
            val = int.from_bytes(linea, "big")
            if 0xFF00 < val < 0xFFFF:
                return linea[-1] >> 4, linea[-1] & 0x0F


def leer_con_vaciado(sp, cmd, n, nombres):
    """Lector antiguo: reset_input_buffer() en cada iteracion."""
    sp.reset_input_buffer()
    sp.write(pack("B", cmd))
    muestras = []
    limite = time.monotonic() + 20.0
    while len(muestras) < n and time.monotonic() < limite:
        sp.reset_input_buffer()
        key, largo = _cabecera_antigua(sp)
        if key is None or key != cmd or not largo:
            continue
        payload = sp.read(largo)
        if len(payload) < largo:
            continue
        counts = [int.from_bytes(payload[i:i + 2], "big")
                  for i in range(0, largo, 2)]
        if len(counts) == len(nombres):
            muestras.append(counts)
    return muestras


def leer_con_buffer(sp, cmd, n, nombres):
    """Lector nuevo: buffer propio, conserva el paquete parcial."""
    sp.reset_stream()
    sp.write(pack("B", cmd))
    muestras = []
    limite = time.monotonic() + 20.0
    while len(muestras) < n and time.monotonic() < limite:
        for key, payload in sp.read_packets(accept_keys={cmd}):
            counts = HessSerialPort.words(payload)
            if len(counts) == len(nombres):
                muestras.append(counts)
                if len(muestras) >= n:
                    break
    return muestras


# ----------------------------------------------------------------------
def tasa_corrupcion(muestras, nombres):
    """Cuenta muestras que se apartan del valor tipico mas que UMBRAL_CUENTAS.

    Las senales estan quietas en el banco, asi que la mediana de la serie es el
    valor verdadero y cualquier desviacion grande es transporte, no medicion.
    """
    if not muestras:
        return 0, 0, {}
    malas = 0
    detalle = {}
    medianas = [median(m[i] for m in muestras) for i in range(len(nombres))]
    for m in muestras:
        corrupta = False
        for i, nombre in enumerate(nombres):
            if abs(m[i] - medianas[i]) > UMBRAL_CUENTAS:
                detalle[nombre] = detalle.get(nombre, 0) + 1
                corrupta = True
        if corrupta:
            malas += 1
    return malas, len(muestras), detalle


def abrir(port):
    kw = dict(bytesize=8, stopbits=1, timeout=1.0)
    if platform.system() != "Windows":
        kw["exclusive"] = True
    return HessSerialPort(port, BAUD, **kw)


def main():
    args = sys.argv[1:]
    n = 300
    if "--n" in args:
        k = args.index("--n")
        n = int(args[k + 1])
        del args[k:k + 2]
    port = args[0] if args else None
    if port is None:
        libres = list_ports.comports()
        if len(libres) != 1:
            print("indique el puerto, por ejemplo /dev/ttyUSB0", file=sys.stderr)
            for p in libres:
                print(f"    {p.device}  {p.description}", file=sys.stderr)
            return 1
        port = libres[0].device
    if platform.system() == "Linux" and not port.startswith("/dev/"):
        port = "/dev/" + port

    ensayos = [("vaciado", 3), ("buffer", 3),
               ("vaciado", 4), ("buffer", 4),
               ("vaciado", 7), ("buffer", 7)]

    print(f"# puerto {port} @ {BAUD}, {n} muestras por ensayo")
    print(f"# umbral de corrupcion: {UMBRAL_CUENTAS} cuentas de ADC")
    print(f"# CIERRE EL GUI ANTES DE CORRER ESTO")
    print()
    filas = []
    for modo, cmd in ensayos:
        nombres = NOMBRES[cmd]
        try:
            sp = abrir(port)
        except SerialException as exc:
            print(f"no se pudo abrir {port}: {exc}", file=sys.stderr)
            print("  (otro proceso lo tiene abierto? cierre el GUI)", file=sys.stderr)
            return 1
        try:
            lector = leer_con_vaciado if modo == "vaciado" else leer_con_buffer
            t0 = time.monotonic()
            muestras = lector(sp, cmd, n, nombres)
            dt = time.monotonic() - t0
            rechazos = getattr(sp, "frames_dropped", 0)
            desbordes = getattr(sp, "overflows", 0)
        finally:
            try:
                sp.write(pack("B", 0))
            finally:
                sp.close()
            time.sleep(0.2)

        malas, total, detalle = tasa_corrupcion(muestras, nombres)
        pct = (malas / total * 100) if total else float("nan")
        filas.append((modo, cmd, total, malas, pct, dt, rechazos, desbordes, detalle))
        print(f"  {modo:8s} cmd {cmd}: {malas:4d}/{total:<4d} corruptas "
              f"({pct:5.2f}%) en {dt:5.2f}s  rechazos={rechazos} desbordes={desbordes}")

    print()
    print("=" * 72)
    print(f"{'lector':10s} {'cmd':>4s} {'muestras':>9s} {'corruptas':>10s} {'%':>7s}  detalle")
    print("-" * 72)
    for modo, cmd, total, malas, pct, dt, rech, desb, det in filas:
        d = " ".join(f"{k}={v}" for k, v in sorted(det.items())) or "-"
        print(f"{modo:10s} {cmd:4d} {total:9d} {malas:10d} {pct:6.2f}%  {d}")
    print("=" * 72)
    print()
    print("Como leerlo:")
    print("  vaciado limpio y buffer sucio  -> el cambio de lector expuso una")
    print("                                    perdida de bytes preexistente")
    print("  los dos igual de sucios        -> el lector no es la causa")
    print("  cmd 3 mucho peor que cmd 4     -> la placa escucha su propia TX")
    print("  cmd 3 y cmd 4 parecidos        -> la causa no depende del canal")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
