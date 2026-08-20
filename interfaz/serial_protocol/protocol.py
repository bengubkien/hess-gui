"""Serial transport and KLV packet framing for the HESS board.

The board streams KLV packets back to back:

    FF | (key << 4) | len | payload            (len = payload bytes only)

Data packets (keys 1-7) carry one 16-bit ADC count per signal.  Reference
packets (keys 12-15) carry a single 32-bit fixed point value.

Framing is only reliable if the byte stream is read *continuously*.  Flushing
the driver buffer part way through a capture cuts packets in half, and the
reader then resynchronises on whatever byte happens to arrive next - which
shows up in the data as large positive or negative spikes.  Call
:meth:`reset_stream` when starting or stopping a capture, never during one.
"""
from serial import Serial

SYNC = 0xFF
MAX_ADC_COUNT = 0x0FFF          # 12-bit ADC: a larger word means misalignment
DATA_KEYS = frozenset({1, 2, 3, 4, 5, 6, 7})
_MAX_BUFFER = 1 << 16           # safety valve; framing never needs this much


class HessSerialPort(Serial):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._buf = bytearray()
        self.frames_dropped = 0
        self.overflows = 0      # veces que se descarto el buffer por atraso
        self.rejects = {}       # motivo -> cuenta, para diagnostico

    # ------------------------------------------------------------------
    # stream handling
    # ------------------------------------------------------------------
    def reset_stream(self):
        """Discard buffered bytes. Safe between captures, never during one."""
        self._buf.clear()
        self.frames_dropped = 0
        self.overflows = 0
        self.reset_input_buffer()

    @property
    def backlog(self) -> int:
        """Bytes not yet processed, in the driver queue plus our own buffer."""
        return self.in_waiting + len(self._buf)

    def read_packets(self, accept_keys=None):
        """Return every complete packet available, as ``(key, payload)``.

        A trailing partial packet is kept for the next call instead of being
        thrown away, so framing survives across reads and no sample is lost.

        accept_keys -- iterable of keys to accept; anything else is treated as
                       a false sync and skipped rather than consumed, so a real
                       packet just after it is still found.
        """
        waiting = self.in_waiting
        chunk = self.read(waiting) if waiting else self.read(1)
        if chunk:
            self._buf.extend(chunk)
        if len(self._buf) > _MAX_BUFFER:
            # El consumidor no da abasto. Recortar por la mitad dejaria al
            # lector en mitad de un paquete y fabricaria muestras que parecen
            # validas, que es justo el defecto que tenia el vaciado anterior.
            # Se descarta todo y se resincroniza desde una cabecera limpia.
            self._buf.clear()
            self.overflows += 1

        if accept_keys is not None:
            accept_keys = frozenset(accept_keys)
        packets, consumed = self._parse(self._buf, accept_keys)
        if consumed:
            del self._buf[:consumed]
        return packets

    def _parse(self, buf, accept_keys):
        packets = []
        n = len(buf)
        i = 0
        while i + 1 < n:
            if buf[i] != SYNC or not 0x00 < buf[i + 1] < 0xFF:
                i += 1
                continue
            key, length = buf[i + 1] >> 4, buf[i + 1] & 0x0F
            if length < 2 or length % 2:        # payload is whole 16-bit words
                self.frames_dropped += 1
                _motivo = "longitud invalida"
                self.rejects[_motivo] = self.rejects.get(_motivo, 0) + 1
                i += 1
                continue
            if i + 2 + length > n:              # rest of the packet not here yet
                break
            payload = bytes(buf[i + 2:i + 2 + length])
            motivo = self._reject_reason(key, payload, accept_keys)
            if motivo:
                self.frames_dropped += 1
                self.rejects[motivo] = self.rejects.get(motivo, 0) + 1
                i += 1                          # false sync: keep looking
                continue
            # Comprobacion de continuidad: los paquetes van pegados, asi que
            # el byte siguiente tiene que ser el de sincronismo. Si no lo es,
            # se perdieron bytes dentro de este paquete y sus palabras estan
            # desplazadas, aunque cada una sea un numero de 12 bits valido.
            # Se descarta y se resincroniza, en vez de entregar datos malos.
            fin = i + 2 + length
            if fin >= n:
                break                       # falta el byte siguiente: esperar
            if buf[fin] != SYNC:
                self.frames_dropped += 1
                _m = "paquete sin continuidad (bytes perdidos)"
                self.rejects[_m] = self.rejects.get(_m, 0) + 1
                i += 1
                continue
            packets.append((key, payload))
            i = fin
        return packets, i

    @staticmethod
    def _reject_reason(key, payload, accept_keys):
        """Devuelve el motivo de rechazo, o None si el paquete es aceptable."""
        if accept_keys is not None and key not in accept_keys:
            return f"clave inesperada {key}"
        if key in DATA_KEYS:
            if any(w > MAX_ADC_COUNT for w in HessSerialPort.words(payload)):
                return "palabra fuera del rango de 12 bits"
        return None

    @staticmethod
    def words(payload):
        """Split a payload into 16-bit big endian words."""
        return [int.from_bytes(payload[i:i + 2], "big")
                for i in range(0, len(payload), 2)]
