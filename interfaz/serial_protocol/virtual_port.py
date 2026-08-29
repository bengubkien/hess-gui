"""A synthetic HESS board, for exercising the interface without hardware.

Selecting the test device in the port list connects to this instead of a real
serial port. It answers the same command frames and produces the same KLV byte
stream, so samples travel the genuine framing, validation and calibration path
rather than being injected straight into the plots -- what gets validated is
the real receive pipeline.

It also models the register file the way the firmware does, statuses included:
an unknown address is refused rather than ignored, a write to a read-only
register comes back as such, the configuration word is masked to sixteen bits
and reported back masked, and a stream mode above 7 is rejected without
changing anything. A GUI that handles the synthetic board's replies correctly
handles the real one's. That includes the addresses the board no longer has --
0x70 and 0x72 -- which are refused here for the same reason they are there.

The waveforms are scaled the way the plant is: currents of a few amps against
a bus of tens of volts. Drawn on one axis the currents flatten into a line at
the bottom, which is the case that multiple plot windows exist to solve.
"""
import math
import threading
import time

from serial import Serial

from interfaz.calibration import to_counts
from interfaz.serial_protocol.commands import (RECOMMENDED_GAINS,
                                               STATUS_MASK, BoardStatus,
                                               Command)
from interfaz.serial_protocol.framing import (CONFIG_MASK, FRAME_LEN,
                                              REFERENCE_REGISTERS, Op,
                                              Register, Status, from_fixed,
                                              parse_frame, response_packet,
                                              to_fixed)
from interfaz.serial_protocol.protocol import HessSerialPort, SYNC

#: Sentinel stored as the port combo userData for the test device.
VIRTUAL_PORT_ID = "__virtual__"
VIRTUAL_PORT_LABEL = "Virtual device"

SAMPLE_HZ = 1000.0          # synthetic sample rate
MAX_BURST = int(SAMPLE_HZ)  # at most 1 s of catch-up per generate()

#: Build identifier the synthetic board reports. Deliberately not the firmware's
#: own, so a trace or a log says which one answered.
VIRTUAL_BUILD_ID = 0x00000000

#: The command frame's sync byte. Named apart from protocol.SYNC (0xFF, the
#: telemetry header) because both appear in this file and confusing them would
#: be silent.
SYNC_CMD = 0xAA

_READ_ONLY_VALUES = {
    Register.BUILD_ID: VIRTUAL_BUILD_ID,
}

#: The four gain registers, in the order RECOMMENDED_GAINS lists them.
GAIN_REGISTERS = (Register.LAMBDA_SC, Register.ALPHA_SC,
                  Register.LAMBDA_BAT, Register.ALPHA_BAT)

#: Their read-only counterparts, in the same order: what the controller is
#: actually using. Paired by position, so index i of one belongs with index i
#: of the other.
LIVE_REGISTERS = (Register.LAMBDA_SC_LIVE, Register.ALPHA_SC_LIVE,
                  Register.LAMBDA_BAT_LIVE, Register.ALPHA_BAT_LIVE)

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

#: Which reference register holds which signal. Inverted from the protocol's
#: own table rather than written out again, so the two cannot disagree.
REFERENCE_OF = {register: name
                for name, register in REFERENCE_REGISTERS.items()}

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
        # with no register of its own. A battery under load sags slowly, so a
        # small drift is a more honest stand-in than a sine.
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
        self._init_framing()

        # write() runs on the GUI thread while read_packets() runs on the
        # acquisition thread, so every field below is guarded.
        self._lock = threading.RLock()
        self._pending = bytearray()
        self._rx = bytearray()
        self._t0 = time.perf_counter()
        self._generated = 0
        self._refs = dict(DEFAULT_REFS)

        #: Register 0x01. None while stopped, mirroring the firmware's 0.
        self._command = None
        #: Register 0x00, the control configuration word. Stored so a write is
        #: accepted and can be inspected from a test; it deliberately does not
        #: alter the synthetic waveforms, which model a plant, not a controller.
        self.control_config = 0
        #: Register 0x70, the PWM enables. On a real board these are two
        #: physical switches; here they are a plain attribute, so a test can
        #: energise the synthetic converters and watch the interface lock the
        #: controls that must not change while they switch.
        self.pwm_enable = BoardStatus(0)
        #: Registers 0x20-0x23. Power-up is the undecoupled set, matching the
        #: firmware's reset values.
        self.gains = dict(zip(GAIN_REGISTERS, RECOMMENDED_GAINS[False]))
        #: Registers 0x24-0x27. This stand-in models the register file, not the
        #: control law, so nothing here adapts on its own: writing a setpoint
        #: updates the matching live value, which is what a real board does
        #: with the adaptive law off. A test that wants to watch a gain move
        #: sets these directly, the same way it moves pwm_enable.
        self.live_gains = dict(zip(LIVE_REGISTERS, RECOMMENDED_GAINS[False]))

        self.is_open = True

    # ------------------------------------------------------------------
    # transport
    # ------------------------------------------------------------------
    def close(self):
        with self._lock:
            self._command = None
            self._pending.clear()
            self._rx.clear()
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
        """Accept bytes and act on every complete frame among them.

        Bytes are buffered rather than assumed to arrive one frame at a time.
        The board does the same, and a caller that splits a frame across two
        writes should see the same behaviour here as on hardware -- which,
        given the adapter's 1-16 ms between USB transactions, is a timeout.
        """
        with self._lock:
            self._rx.extend(bytes(data))
            self._consume_frames()
        return len(data)

    # ------------------------------------------------------------------
    # register file
    # ------------------------------------------------------------------
    def _consume_frames(self):
        """Pull every complete frame out of the receive buffer and answer it."""
        while len(self._rx) >= FRAME_LEN:
            start = self._rx.find(SYNC_CMD)
            if start < 0:
                # No byte here can begin a frame, so none of them is worth
                # keeping.
                self._rx.clear()
                return
            if start:
                del self._rx[:start]
            if len(self._rx) < FRAME_LEN:
                return
            candidate = bytes(self._rx[:FRAME_LEN])
            parsed = parse_frame(candidate)
            if parsed is None:
                # Bad CRC, or a sync byte that was really data. Step past it
                # and look again -- and answer nothing, like the board.
                del self._rx[:1]
                continue
            del self._rx[:FRAME_LEN]
            self._execute(*parsed)

    def _execute(self, op, address, value):
        status, applied = self._apply(op, address, value)
        self._pending.extend(response_packet(op, status, address, applied))

    def _apply(self, op, address, value):
        """Mirror of the firmware's dispatch. Returns (status, value stored)."""
        if op == Op.WRITE:
            if address == Register.STATUS:
                # Read-only on the real board too: these are physical switches,
                # and letting the host set them would let the interface unlock
                # its own interlock.
                return Status.READ_ONLY, int(self.pwm_enable) & STATUS_MASK
            if address in LIVE_REGISTERS:
                # What the controller is using is not something the host sets.
                return Status.READ_ONLY, self.live_gains[address]
            if address in GAIN_REGISTERS:
                if value & 0x80000000:
                    # Negative. Both gains are positive by construction, and a
                    # sign error gives a controller that pushes the wrong way.
                    return Status.RANGE, self.gains[address]
                self.gains[address] = value
                self.live_gains[LIVE_REGISTERS[GAIN_REGISTERS.index(address)]] = value
                return Status.OK, value
            if address == Register.CONFIG:
                self.control_config = value & CONFIG_MASK
                return Status.OK, self.control_config
            if address == Register.STREAM:
                if value > Command.ALL:
                    return Status.RANGE, self._stream_mode()
                self._set_stream(value)
                return Status.OK, value
            if address in REFERENCE_OF:
                self._refs[REFERENCE_OF[address]] = from_fixed(value)
                return Status.OK, value & 0xFFFFFFFF
            if address in _READ_ONLY_VALUES:
                return Status.READ_ONLY, _READ_ONLY_VALUES[address]
            return Status.BAD_ADDR, 0

        if op == Op.READ:
            if address == Register.STATUS:
                return Status.OK, int(self.pwm_enable) & STATUS_MASK
            if address in GAIN_REGISTERS:
                return Status.OK, self.gains[address]
            if address in LIVE_REGISTERS:
                return Status.OK, self.live_gains[address]
            if address == Register.CONFIG:
                return Status.OK, self.control_config
            if address == Register.STREAM:
                return Status.OK, self._stream_mode()
            if address in REFERENCE_OF:
                return Status.OK, to_fixed(self._refs[REFERENCE_OF[address]]) & 0xFFFFFFFF
            if address in _READ_ONLY_VALUES:
                return Status.OK, _READ_ONLY_VALUES[address]
            return Status.BAD_ADDR, 0

        return Status.BAD_OP, 0

    def _stream_mode(self) -> int:
        return int(self._command) if self._command is not None else 0

    def _set_stream(self, value):
        self._command = Command(value) if value else None
        self._t0 = time.perf_counter()
        self._generated = 0

    # ------------------------------------------------------------------
    # generation
    # ------------------------------------------------------------------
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

