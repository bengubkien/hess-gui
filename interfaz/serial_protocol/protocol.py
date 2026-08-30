"""Serial transport and KLV packet framing for the HESS board.

The board streams KLV packets back to back:

    FF | (key << 4) | len | payload            (len = payload bytes only)

Data packets (keys 0-3) carry one chunk of a telemetry row -- raw values, in
the widths the active selection implies; the key is the chunk's position in the
row.  Key 4 is the board's reply to a command frame, and carries its own CRC
(see framing.py).

This layer does not know what a chunk contains and does not try to: which words
are 12-bit ADC counts and which are 32-bit controller quantities depends on the
selection, which the acquisition workers hold.  So the range check that used to
live here moved to :class:`~interfaz.acquisition.row_assembler.RowAssembler`,
which has the mask.  What is left here is framing -- sync, length, continuity --
and continuity is the stronger guard anyway, because it catches bytes lost
*inside* a packet whatever the packet holds.

Framing is only reliable if the byte stream is read *continuously*.  Flushing
the driver buffer part way through a capture cuts packets in half, and the
reader then resynchronises on whatever byte happens to arrive next - which
shows up in the data as large positive or negative spikes.  Call
:meth:`reset_stream` when starting or stopping a capture, never during one.

Replies are demultiplexed here rather than by the caller.  There is one reader
-- whichever acquisition worker is running owns the port -- and it asks for one
telemetry key.  A reply arriving in the middle of that stream would have been
rejected as a false sync and counted as a dropped frame, so :meth:`read_packets`
siphons replies into a queue of its own and hands back only what was asked for.
Drain the queue with :meth:`take_responses`; it is safe to do so from another
thread.
"""
import threading
import time
from collections import deque

from serial import Serial

from interfaz.serial_protocol.framing import (RESPONSE_KEY, Op, frame,
                                              parse_response)

SYNC = 0xFF
#: Keys a telemetry chunk can arrive on: chunk *k* of a row travels on key k.
DATA_KEYS = frozenset({0, 1, 2, 3})
_MAX_BUFFER = 1 << 16           # safety valve; framing never needs this much

#: How long the stream must be quiet before a packet sitting at the end of the
#: buffer is released without the sync byte that normally follows it.
#:
#: The continuity check below only passes a packet once the *next* one has
#: started arriving, which is what catches bytes lost inside a packet.  The
#: last packet of a burst has nothing after it, so without this it would sit in
#: the buffer forever.  That is not hypothetical: with the stream stopped, a
#: reply is the only thing on the wire, and before this existed the fourth of
#: four reference readbacks could never be delivered.
#:
#: 50 ms is far longer than the 130 us between telemetry packets, so a running
#: stream never reaches it, and far shorter than the timeout an operator waits
#: on a command.
IDLE_FLUSH_S = 0.05


class HessSerialPort(Serial):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._init_framing()

    def _init_framing(self):
        """Framing state, separate from __init__ so subclasses can reuse it.

        VirtualHessPort deliberately bypasses HessSerialPort.__init__ -- it
        would forward its arguments to Serial and try to open a device -- and
        calls this instead, so the two cannot drift.
        """
        self._buf = bytearray()
        self.frames_dropped = 0
        self.overflows = 0      # veces que se descarto el buffer por atraso
        self.rejects = {}       # motivo -> cuenta, para diagnostico
        self.responses_bad_crc = 0
        self._responses = deque()
        self._resp_lock = threading.Lock()
        self._last_growth = time.monotonic()

    # ------------------------------------------------------------------
    # stream handling
    # ------------------------------------------------------------------
    def reset_stream(self):
        """Discard buffered bytes. Safe between captures, never during one."""
        self._buf.clear()
        self.frames_dropped = 0
        self.overflows = 0
        self._last_growth = time.monotonic()
        self.reset_input_buffer()

    @property
    def backlog(self) -> int:
        """Bytes not yet processed, in the driver queue plus our own buffer."""
        return self.in_waiting + len(self._buf)

    def read_packets(self, accept_keys=None, block=True):
        """Return every complete packet available, as ``(key, payload)``.

        A trailing partial packet is kept for the next call instead of being
        thrown away, so framing survives across reads and no sample is lost.

        Replies (key 8) never appear in the result. They are decoded and queued
        for :meth:`take_responses` regardless of ``accept_keys``, because the
        thread that wants them is not the thread reading the port.

        accept_keys -- iterable of keys to accept; anything else is treated as
                       a false sync and skipped rather than consumed, so a real
                       packet just after it is still found.
        block       -- with nothing waiting, wait for one byte on the port's own
                       timeout. That is what paces an acquisition worker's loop.
                       :meth:`transact` clears it: a board that has stopped
                       answering would otherwise hold the caller for a whole
                       port timeout per attempt, so seven transactions on
                       connect would freeze the window for seven seconds.
        """
        waiting = self.in_waiting
        if waiting:
            chunk = self.read(waiting)
        elif block:
            chunk = self.read(1)
        else:
            chunk = b""
        if chunk:
            self._buf.extend(chunk)
            self._last_growth = time.monotonic()
        if len(self._buf) > _MAX_BUFFER:
            # El consumidor no da abasto. Recortar por la mitad dejaria al
            # lector en mitad de un paquete y fabricaria muestras que parecen
            # validas, que es justo el defecto que tenia el vaciado anterior.
            # Se descarta todo y se resincroniza desde una cabecera limpia.
            self._buf.clear()
            self.overflows += 1

        wanted = None if accept_keys is None else frozenset(accept_keys)
        # The parser must always recognise a reply, or it would skip past one
        # byte at a time looking for a key it accepts and shred the packet.
        parse_keys = None if wanted is None else wanted | {RESPONSE_KEY}

        quiet = (time.monotonic() - self._last_growth) >= IDLE_FLUSH_S
        packets, consumed = self._parse(self._buf, parse_keys, quiet)
        if consumed:
            del self._buf[:consumed]

        out = []
        for key, payload in packets:
            if key == RESPONSE_KEY:
                response = parse_response(payload)
                if response is None:
                    self.responses_bad_crc += 1
                else:
                    with self._resp_lock:
                        self._responses.append(response)
            elif wanted is None or key in wanted:
                out.append((key, payload))
        return out

    # ------------------------------------------------------------------
    # command frames and their replies
    # ------------------------------------------------------------------
    def send_frame(self, op: int, address: int, value: int = 0) -> None:
        """Write one command frame in a single ``write()``.

        A single call is not an optimisation. Split across two USB
        transactions, the adapter inserts 1-16 ms between them, and the board
        abandons an unfinished frame after 100 ms.
        """
        self.write(frame(op, address, value))

    def take_responses(self) -> list:
        """Remove and return every reply received so far."""
        with self._resp_lock:
            out = list(self._responses)
            self._responses.clear()
        return out

    def drop_responses(self) -> None:
        """Throw away queued replies, so a stale one cannot answer a new ask."""
        with self._resp_lock:
            self._responses.clear()

    def transact(self, op: int, address: int, value: int = 0,
                 timeout: float = 0.25, pump: bool = True):
        """Send one frame and wait for the board's reply to *that* register.

        Returns a :class:`~interfaz.serial_protocol.framing.Response`, or
        ``None`` if nothing came back in time. ``None`` means the link, not the
        board's opinion: a frame that fails its CRC gets no reply at all,
        because the board has no reason to trust the address it would name.

        pump -- read the port from this call. Set it False when an acquisition
                worker already owns the port; then this only drains what that
                worker's reads have queued.
        """
        self.drop_responses()
        self.send_frame(op, address, value)
        deadline = time.monotonic() + timeout
        while True:
            if pump:
                self.read_packets(block=False)
            for response in self.take_responses():
                if response.address == address and response.op == op:
                    return response
            if time.monotonic() >= deadline:
                return None
            # Polling rather than blocking on the port keeps `timeout` the only
            # thing that bounds this call, whichever side is reading.
            time.sleep(0.002)

    def read_register(self, address: int, **kwargs):
        return self.transact(Op.READ, address, 0, **kwargs)

    def write_register(self, address: int, value: int, **kwargs):
        return self.transact(Op.WRITE, address, value, **kwargs)

    # ------------------------------------------------------------------
    # framing
    # ------------------------------------------------------------------
    def _parse(self, buf, accept_keys, quiet=False):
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
                # Nothing follows yet. Normally that means the next packet is
                # still arriving, so the packet waits. But the last packet of a
                # burst has nothing coming after it, and a reply sent with the
                # stream stopped is exactly that case -- so once the line has
                # been quiet long enough, release it.
                if quiet:
                    packets.append((key, payload))
                    i = fin
                break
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
        """Devuelve el motivo de rechazo, o None si el paquete es aceptable.

        Ya no se mira el contenido. Un pedazo de fila lleva valores de anchos
        distintos segun la seleccion vigente, que este nivel no conoce; el
        control de rango de las cuentas del ADC lo hace RowAssembler, que si la
        conoce.
        """
        if accept_keys is not None and key not in accept_keys:
            return f"clave inesperada {key}"
        return None

    @staticmethod
    def words(payload):
        """Split a payload into 16-bit big endian words."""
        return [int.from_bytes(payload[i:i + 2], "big")
                for i in range(0, len(payload), 2)]
