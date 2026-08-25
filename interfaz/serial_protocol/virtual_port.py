"""A synthetic HESS board, for exercising the interface without hardware.

Selecting the test device in the port list connects to this instead of a real
serial port. It answers the same command set and produces the same KLV byte
stream, so samples travel the genuine framing, validation and calibration path
rather than being injected straight into the plots -- what gets validated is
the real receive pipeline.

The waveforms are scaled the way the plant is: currents of a few amps against
a bus of tens of volts. Drawn on one axis the currents flatten into a line at
the bottom, which is the case that multiple plot windows exist to solve.
"""
import math
import threading
import time
from struct import unpack

from serial import Serial

from interfaz.calibration import to_counts
from interfaz.serial_protocol.commands import (Command, CONFIG_CMD,
                                                CONFIG_ADDR_FLAGS)
from interfaz.serial_protocol.protocol import HessSerialPort, SYNC

#: Sentinel stored as the port combo userData for the test device.
VIRTUAL_PORT_ID = "__virtual__"
VIRTUAL_PORT_LABEL = "Virtual device"

SAMPLE_HZ = 1000.0          # synthetic sample rate
MAX_BURST = int(SAMPLE_HZ)  # at most 1 s of catch-up per generate()

#: Signal order per data command. Must match calibration.CALIBRATION_MAP,
#: which is indexed by the signal position within the packet.
CHANNELS = {
    Command.ISC:      ('i_sc',),
    Command.IBAT:     ('i_bat',),
    Command.VBUS:     ('v_bus',),
    Command.VSC:      ('v_sc',),
    Command.ISC_VBUS: ('i_sc', 'v_bus'),
    Command.IBAT_VSC: ('i_bat', 'v_sc'),
    Command.ALL:      ('i_sc', 'i_bat', 'v_bus', 'v_sc', 'v_bat'),
}

REF_WRITE = {Command.REF_ISC: 'i_sc', Command.REF_IBAT: 'i_bat',
             Command.REF_VBUS: 'v_bus', Command.REF_VSC: 'v_sc'}
REF_READ = {Command.REFRESH_ISC: 'i_sc', Command.REFRESH_IBAT: 'i_bat',
            Command.REFRESH_VBUS: 'v_bus', Command.REFRESH_VSC: 'v_sc'}

DEFAULT_REFS = {'i_sc': 0.0, 'i_bat': 1.5, 'v_bus': 24.0, 'v_sc': 12.0}


def _triangle(t, period):
    """Rising/falling ramp in [-1, 1] with the given period."""
    return 4.0 * abs((t / period) % 1.0 - 0.5) - 1.0


def waveforms(t: float, refs: dict) -> dict:
    """Instantaneous value of every channel at time ``t``, in A and V.

    Each signal swings around its loaded reference, so writing a reference from
    the GUI visibly moves the trace -- enough to tell that the reference path
    works end to end.
    """
    return {
        'i_sc':  refs['i_sc'] + 2.0 * math.sin(2 * math.pi * t / 3.0),
        'i_bat': refs['i_bat'] + 0.8 * math.sin(2 * math.pi * t / 7.0),
        # Fast ripple on the bus: the sort of detail that vanishes when the
        # axis is stretched to fit a current swinging over its whole range.
        'v_bus': refs['v_bus'] + 0.4 * math.sin(2 * math.pi * t / 1.1),
        'v_sc':  refs['v_sc'] + 3.0 * _triangle(t, 11.0),
        # v_bat has no reference to swing around: it is a measurement only,
        # with no write command in the protocol. A battery under load sags
        # slowly, so a small drift is a more honest stand-in than a sine.
        'v_bat': 24.0 - 0.5 * _triangle(t, 23.0),
    }


def _packet(key: int, counts) -> bytes:
    payload = b''.join(int(c).to_bytes(2, 'big') for c in counts)
    return bytes([SYNC, (key << 4) | len(payload)]) + payload


class VirtualHessPort(HessSerialPort):
    """Quacks like :class:`HessSerialPort`, backed by a signal generator.

    Only the transport is replaced. ``read_packets`` and its framing come from
    the real class, so a bug in the packet layout here would surface exactly as
    it would with a misbehaving board.
    """

    def __init__(self, *args, **kwargs):
        # Serial.__init__ with no port builds an unopened instance and touches
        # no hardware. HessSerialPort.__init__ is bypassed deliberately: it
        # forwards its arguments to Serial, which would try to open a device.
        Serial.__init__(self)
        self._buf = bytearray()
        self.frames_dropped = 0
        self.overflows = 0
        self.rejects = {}

        # write() runs on the GUI thread while read_packets() runs on the
        # acquisition thread, so every field below is guarded.
        self._lock = threading.RLock()
        self._pending = bytearray()
        self._command = None
        self._t0 = time.perf_counter()
        self._generated = 0
        self._refs = dict(DEFAULT_REFS)
        #: Last control configuration word written (register 0). Stored so a
        #: write is accepted and can be inspected from a test; it deliberately
        #: does not alter the synthetic waveforms, which model a plant, not a
        #: controller.
        self.control_config = 0

        self.is_open = True

    # ------------------------------------------------------------------
    # transport
    # ------------------------------------------------------------------
    def close(self):
        with self._lock:
            self._command = None
            self._pending.clear()
        self.is_open = False

    def reset_input_buffer(self):
        with self._lock:
            self._pending.clear()
            # Re-base the clock so a pause does not release a backlog at once.
            self._t0 = time.perf_counter()
            self._generated = 0

    @property
    def in_waiting(self) -> int:
        with self._lock:
            self._generate()
            return len(self._pending)

    def read(self, size=1) -> bytes:
        with self._lock:
            self._generate()
            if self._pending:
                chunk = bytes(self._pending[:size])
                del self._pending[:size]
                return chunk
        # Nothing to hand over. Pace the caller instead of letting it spin: a
        # real port would be blocking on its read timeout here.
        time.sleep(0.001)
        return b""

    def write(self, data) -> int:
        cmd = data[0] if data else Command.STOP
        with self._lock:
            if cmd == CONFIG_CMD:
                # 0x1F | address | 4 value bytes. An unimplemented address is
                # dropped, the same as the board does.
                if len(data) >= 6 and data[1] == CONFIG_ADDR_FLAGS:
                    self.control_config = unpack('>I', bytes(data[2:6]))[0] & 0xFF
            elif cmd in CHANNELS:
                self._command = cmd
                self._t0 = time.perf_counter()
                self._generated = 0
            elif cmd == Command.STOP:
                self._command = None
            elif cmd in REF_WRITE and len(data) >= 5:
                self._refs[REF_WRITE[cmd]] = unpack('>i', bytes(data[1:5]))[0] / (2 ** 20)
            elif cmd in REF_READ:
                self._queue_reference(cmd)
        return len(data)

    # ------------------------------------------------------------------
    # generation
    # ------------------------------------------------------------------
    def _queue_reference(self, cmd):
        raw = int(self._refs[REF_READ[cmd]] * (2 ** 20)) & 0xFFFFFFFF
        self._pending.extend(bytes([SYNC, (cmd << 4) | 4]) + raw.to_bytes(4, 'big'))
        if self._command is None:
            # _parse only releases a packet once the following sync byte has
            # arrived -- that is its guard against dropped bytes. While idle
            # nothing follows this one, so supply the sync it is waiting for.
            self._pending.append(SYNC)

    def _generate(self):
        """Top up the byte stream to match elapsed wall-clock time."""
        if self._command is None:
            return
        due = int((time.perf_counter() - self._t0) * SAMPLE_HZ)
        if due <= self._generated:
            return
        # If the consumer stalled, skip the backlog rather than synthesising an
        # unbounded burst; a real link would simply have lost those samples.
        start = max(self._generated, due - MAX_BURST)
        names = CHANNELS[self._command]
        for k in range(start, due):
            values = waveforms(k / SAMPLE_HZ, self._refs)
            self._pending.extend(_packet(self._command, [
                to_counts(self._command, i, values[name])
                for i, name in enumerate(names)]))
        self._generated = due
