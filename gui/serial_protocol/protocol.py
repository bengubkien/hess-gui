"""@brief Continuous KLV serial transport and dual-thread reply demultiplexer.
@ingroup serial_protocol

The board streams KLV packets back to back:

@verbatim
  Wire packet:   FF | (key << 4) | len | payload   (len = even payload bytes)

  RX demux (single reader owns the port while capturing):
    UART bytes --> _parse() --[keys 0..3]--> read_packets() --> RowAssembler --> Capture
                            --[key 4]------> CRC16 check --> _responses queue --> transact()
@endverbatim

This layer enforces framing (sync, even length, back-to-back continuity) and
leaves ADC range validation to `RowAssembler`, which knows the active selection
mask.

Flushing the serial buffer mid-capture splits packets and produces false-sync
spikes; call `reset_stream()` only between captures. Because only one thread
reads the port during acquisition, `read_packets()` always siphons key-4
command replies into a thread-safe queue drained by `transact()` /
`take_responses()`.
"""
import threading
import time
from collections import Counter, deque

from serial import Serial

from gui.serial_protocol.framing import (RESPONSE_KEY, Op, frame,
                                         parse_response)

SYNC = 0xFF
_MAX_BUFFER = 1 << 16           # safety valve; framing never needs this much

## Silence window (seconds) before releasing a trailing packet without a
## following `0xFF` sync byte. Needed for standalone command replies sent when
## the telemetry stream is stopped (50 ms >> 130 us inter-packet gap, << UI
## command timeout).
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
        self.overflows = 0          # times the buffer was dumped for lagging
        self.rejects = Counter()    # reason -> count, for diagnostics
        self.responses_bad_crc = 0
        # Bounded: a reply nobody waits for -- a stop sent on the way out --
        # stays queued now that a transaction takes only its own.
        self._responses = deque(maxlen=64)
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
        """Return every complete packet available as `(key, payload)`.

        Trailing partial bytes are retained for the next call so framing
        survives across reads. Key-4 replies are always decoded and queued for
        `take_responses()` regardless of `accept_keys`.

        - `accept_keys`: iterable of telemetry keys to accept; others are
          treated as false syncs and skipped.
        - `block`: wait for 1 byte on the port timeout when idle (paces the
          capture worker; cleared by `transact()` so unresponsive boards stay
          bounded by its own timeout).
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
            # Consumer fell behind. Slicing mid-buffer would leave the parser
            # mid-packet and fabricate plausible-looking samples, so discard
            # everything and resync on the next clean header.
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
        """Write one command frame in a single `write()` (avoids USB split timeouts)."""
        self.write(frame(op, address, value))

    def take_responses(self) -> list:
        """Remove and return every reply received so far."""
        with self._resp_lock:
            out = list(self._responses)
            self._responses.clear()
        return out

    def _claim(self, op: int, address: int):
        """Remove and return the oldest reply to `(op, address)`, or `None`.

        Matching `(op, address)` prevents concurrent waiters (e.g. status poll
        vs capture start/stop) from stealing each other's replies.
        """
        with self._resp_lock:
            for response in self._responses:
                if response.op == op and response.address == address:
                    self._responses.remove(response)
                    return response
        return None

    def transact(self, op: int, address: int, value: int = 0,
                 timeout: float = 0.25, pump: bool = True):
        """Send one frame and wait for the board's reply to that `(op, address)`.

        Returns a `Response`, or `None` on timeout (frames failing CRC receive
        no reply). Set `pump=False` while a capture worker owns port reads so
        this drains responses queued by that thread instead of reading in
        parallel.
        """
        # A reply still queued for this same question answers an earlier ask
        # that gave up waiting; it must not answer this one.
        while self._claim(op, address) is not None:
            pass
        self.send_frame(op, address, value)
        deadline = time.monotonic() + timeout
        while True:
            if pump:
                self.read_packets(block=False)
            response = self._claim(op, address)
            if response is not None:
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
    def _drop(self, reason):
        """Count one rejected packet, by reason."""
        self.frames_dropped += 1
        self.rejects[reason] += 1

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
                self._drop("invalid length")
                i += 1
                continue
            if i + 2 + length > n:              # rest of the packet not here yet
                break
            if accept_keys is not None and key not in accept_keys:
                self._drop(f"unexpected key {key}")
                i += 1                          # false sync: keep looking
                continue
            payload = bytes(buf[i + 2:i + 2 + length])
            end = i + 2 + length
            if end >= n:
                # Nothing follows yet. Normally that means the next packet is
                # still arriving, so the packet waits. But the last packet of a
                # burst has nothing coming after it, and a reply sent with the
                # stream stopped is exactly that case -- so once the line has
                # been quiet long enough, release it.
                if quiet:
                    packets.append((key, payload))
                    i = end
                break
            # Packets are back to back, so the next byte has to be the sync
            # byte. If it is not, bytes were lost inside this packet and its
            # words are shifted even though each one is a valid 12-bit number.
            if buf[end] != SYNC:
                self._drop("packet not contiguous (bytes lost)")
                i += 1
                continue
            packets.append((key, payload))
            i = end
        return packets, i
