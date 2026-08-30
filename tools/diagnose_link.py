"""Diagnostico del enlace serie: de donde salen las muestras corrompidas.

Corre una matriz de ensayos sobre la misma placa y en la misma sesion, para
separar dos preguntas que hasta ahora estaban mezcladas:

  1. LECTOR: el lector antiguo (vaciaba el buffer en cada iteracion) frente al
     nuevo (mantiene el buffer y conserva el paquete parcial). Si el antiguo
     sale limpio y el nuevo no, el cambio de lector expuso una perdida de bytes
     que ya existia. Si los dos salen igual de sucios, el lector no tiene nada
     que ver.

  2. CANAL: cada comando transmite bytes distintos. Si transmitir un canal se
     corrompe mucho mas que otro, el contenido de los datos influye en el
     enlace, y la explicacion mas probable es que la placa este escuchando su
     propia linea de transmision.

     Antes esa hipotesis tenia una consecuencia directa: el flujo de V_bus
     contiene el byte 0x04, que el decodificador viejo interpretaba como
     "transmitir V_sc", asi que la placa se cambiaba el modo a si misma. Con el
     protocolo de tramas eso ya no puede pasar -- un byte suelto no es un
     comando, hace falta un sincronismo, nueve bytes y un CRC -- pero el
     acoplamiento en si, si existe, sigue corrompiendo muestras. Esta matriz
     mide eso, no el efecto que tenia.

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

from serial import SerialException
from serial.tools import list_ports

from interfaz.acquisition.row_assembler import RowAssembler
from interfaz.serial_protocol import telemetry
from interfaz.serial_protocol.framing import Op, Register
from interfaz.serial_protocol.protocol import HessSerialPort

BAUD = 921600
UMBRAL_CUENTAS = 50      # separa el jitter normal (~2) de una corrupcion (>80)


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


def arrancar(sp, mask):
    """Deja la placa emitiendo la seleccion pedida.

    Dos escrituras, y en este orden: la seleccion se congela mientras la
    telemetria corre, asi que primero se para, luego se elige, luego se
    arranca.
    """
    sp.send_frame(Op.WRITE, Register.STREAM, 0)
    time.sleep(0.05)
    sp.write_register(Register.TELEM_SEL, mask)
    sp.send_frame(Op.WRITE, Register.STREAM, 1)


def leer_con_vaciado(sp, mask, n, nombres):
    """Lector antiguo: reset_input_buffer() en cada iteracion.

    Solo sirve con selecciones de un paquete, que es a lo que este script se
    limita: lee una cabecera y su valor, sin ningun estado entre paquetes.
    """
    clave = telemetry.FIRST_KEY
    sp.reset_input_buffer()
    arrancar(sp, mask)
    muestras = []
    limite = time.monotonic() + 20.0
    while len(muestras) < n and time.monotonic() < limite:
        sp.reset_input_buffer()
        key, largo = _cabecera_antigua(sp)
        if key is None or key != clave or not largo:
            continue
        payload = sp.read(largo)
        if len(payload) < largo:
            continue
        counts = [int.from_bytes(payload[i:i + 2], "big")
                  for i in range(0, largo, 2)]
        if len(counts) == len(nombres):
            muestras.append(counts)
    return muestras


def leer_con_buffer(sp, mask, n, nombres):
    """Lector nuevo: buffer propio, conserva el paquete parcial."""
    sp.reset_stream()
    arrancar(sp, mask)
    ensamblador = RowAssembler(mask)
    muestras = []
    limite = time.monotonic() + 20.0
    while len(muestras) < n and time.monotonic() < limite:
        for fila in ensamblador.feed(
                sp.read_packets(accept_keys=ensamblador.keys)):
            muestras.append([fila[nm] for nm in nombres])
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

    # Selecciones de un solo paquete, que es lo que el lector antiguo sabe
    # leer. Lo que se compara son los lectores, no las selecciones: hacen
    # falta tamanos distintos para ver si la perdida depende de cuantos bytes
    # lleva cada paquete.
    ensayos = []
    for etiqueta, nombres in (("1 senal", ["v_bus"]),
                              ("2 senales", ["i_sc", "v_bus"]),
                              ("5 senales", list(
                                  telemetry.DISPLAY_ORDER[telemetry.HESS]))):
        mask = telemetry.mask_of(nombres)
        assert len(telemetry.plan(mask)) == 1, etiqueta
        ensayos.append(("vaciado", etiqueta, mask))
        ensayos.append(("buffer", etiqueta, mask))

    print(f"# puerto {port} @ {BAUD}, {n} muestras por ensayo")
    print(f"# umbral de corrupcion: {UMBRAL_CUENTAS} cuentas de ADC")
    print(f"# CIERRE EL GUI ANTES DE CORRER ESTO")
    print()
    filas = []
    for modo, etiqueta, mask in ensayos:
        nombres = telemetry.names_of(mask)
        try:
            sp = abrir(port)
        except SerialException as exc:
            print(f"no se pudo abrir {port}: {exc}", file=sys.stderr)
            print("  (otro proceso lo tiene abierto? cierre el GUI)", file=sys.stderr)
            return 1
        try:
            lector = leer_con_vaciado if modo == "vaciado" else leer_con_buffer
            t0 = time.monotonic()
            muestras = lector(sp, mask, n, nombres)
            dt = time.monotonic() - t0
            rechazos = getattr(sp, "frames_dropped", 0)
            desbordes = getattr(sp, "overflows", 0)
        finally:
            try:
                sp.send_frame(Op.WRITE, Register.STREAM, 0)
            finally:
                sp.close()
            time.sleep(0.2)

        malas, total, detalle = tasa_corrupcion(muestras, nombres)
        pct = (malas / total * 100) if total else float("nan")
        filas.append((modo, etiqueta, total, malas, pct, dt, rechazos,
                      desbordes, detalle))
        print(f"  {modo:8s} {etiqueta:10s}: {malas:4d}/{total:<4d} corruptas "
              f"({pct:5.2f}%) en {dt:5.2f}s  rechazos={rechazos} desbordes={desbordes}")

    print()
    print("=" * 72)
    print(f"{'lector':10s} {'seleccion':>11s} {'muestras':>9s} "
          f"{'corruptas':>10s} {'%':>7s}  detalle")
    print("-" * 72)
    for modo, etiqueta, total, malas, pct, dt, rech, desb, det in filas:
        d = " ".join(f"{k}={v}" for k, v in sorted(det.items())) or "-"
        print(f"{modo:10s} {etiqueta:>11s} {total:9d} {malas:10d} {pct:6.2f}%  {d}")
    print("=" * 72)
    print()
    print("Como leerlo:")
    print("  vaciado limpio y buffer sucio  -> el cambio de lector expuso una")
    print("                                    perdida de bytes preexistente")
    print("  los dos igual de sucios        -> el lector no es la causa")
    print("  peor con mas senales           -> la perdida crece con el tamano")
    print("                                    del paquete, no con el canal")
    print("  igual en las tres              -> la causa no depende del trafico")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
