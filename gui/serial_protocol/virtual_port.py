"""A synthetic HESS board, for exercising the interface without hardware.

Selecting the test device in the port list connects to this instead of a real
serial port. It answers the same command frames and produces the same KLV byte
stream, so samples travel the genuine framing, validation and calibration path
rather than being injected straight into the plots -- what gets validated is
the real receive pipeline.

It also models the register file the way the firmware does, statuses included:
an unknown address is refused rather than ignored, a write to a read-only
register comes back as such, the configuration word is masked to sixteen bits
and reported back masked, and a stream value other than 0 or 1 is rejected
without changing anything. A GUI that handles the synthetic board's replies
correctly handles the real one's.

The waveforms are scaled the way the plant is: currents of a few amps against
a bus of tens of volts. Drawn on one axis the currents flatten into a line at
the bottom, which is the case that multiple plot windows exist to solve.
"""
import math
import threading
import time

from serial import Serial

from gui.serial_protocol import telemetry
from gui.serial_protocol.commands import (RECOMMENDED_GAINS,
                                          STATUS_MASK, BoardStatus)
from gui.serial_protocol.framing import (CONFIG_MASK, FRAME_LEN, PROTOCOL_VERSION,
                                         REFERENCE_REGISTERS, Op,
                                         Register, Status, from_fixed,
                                         parse_frame, response_packet,
                                         to_fixed)
from gui.serial_protocol.protocol import HessSerialPort

#: What the port lists offer for the test device, and what selecting it sends.
VIRTUAL_PORT_ID = "__virtual__"
VIRTUAL_PORT_LABEL = "Virtual device"

#: Rows of catch-up this device will synthesise in one go. The row period is
#: whatever the selection implies, so at the fastest selection this is a little
#: under a second of backlog; past that, a stalled consumer simply loses
#: samples, which is what a real link does too.
MAX_BURST = 12_000

#: Board time each synthesised value is held for. The waveforms are computed
#: once per hold and the packet repeated for every row inside it. Every row is
#: still on the wire at the board's own period, so framing, reassembly and the
#: time axis are exercised exactly as before; a one-millisecond step is
#: invisible on a ten-second plot. Computing all the waveforms for each of
#: 12,500 rows a second cost a Raspberry Pi 3 more than the decoding did, and
#: together they were more than the Pi could do.
HOLD_S = 0.001

#: How long a read with nothing to hand over waits. A USB serial adapter
#: delivers bytes in batches every 1-16 ms, so a reader woken every
#: millisecond is not something a real link ever asks of it -- and on a Pi
#: the per-wake overhead was a large share of the cost.
IDLE_READ_S = 0.005

#: The command frame's sync byte. Named apart from protocol.SYNC (0xFF, the
#: telemetry header) because both appear in this file and confusing them would
#: be silent.
SYNC_CMD = 0xAA

#: The four gain registers, in the order RECOMMENDED_GAINS lists them.
GAIN_REGISTERS = (Register.LAMBDA_SC, Register.ALPHA_SC,
                  Register.LAMBDA_BAT, Register.ALPHA_BAT)

#: Their read-only counterparts, in the same order: what the controller is
#: actually using. Paired by position, so index i of one belongs with index i
#: of the other.
LIVE_REGISTERS = (Register.LAMBDA_SC_LIVE, Register.ALPHA_SC_LIVE,
                  Register.LAMBDA_BAT_LIVE, Register.ALPHA_BAT_LIVE)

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

        # The controller's own variables. The surfaces are tracking errors, so
        # they hover near zero and change sign -- which is what makes them
        # useful here: a decoder that loses the sign shows it immediately. The
        # duty cycles sit where a boost converter at this ratio would.
        's_1': 0.30 * math.sin(2 * math.pi * t / 2.0),
        's_2': -0.20 * math.sin(2 * math.pi * t / 5.0),
        'alpha_1': 10.0 + 0.5 * _triangle(t, 13.0),
        'lambda_1': 0.5 + 0.05 * _triangle(t, 17.0),
        'alpha_2': 10.0 + 0.5 * _triangle(t, 19.0),
        'lambda_2': 0.5 + 0.05 * _triangle(t, 29.0),
        'd_1': 0.50 + 0.05 * math.sin(2 * math.pi * t / 3.5),
        'd_2': 0.45 + 0.05 * math.sin(2 * math.pi * t / 4.5),
    }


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
        self._planned = None        # the selection _generate last planned for
        self._refs = dict(DEFAULT_REFS)

        #: Register 0x01: whether telemetry is running.
        self._running = False
        #: Register 0x02: the selection mask. Nothing is sent until it is set,
        #: mirroring the firmware, where an empty plan produces no packets.
        self._sel = 0
        #: Register 0x04. This device never actually falls behind -- it
        #: synthesises exactly as many rows as wall-clock time allows -- but it
        #: models the counter's *lifetime* so the host's stop-then-read
        #: sequence is exercised: cleared when a run starts, preserved across
        #: the stop that precedes the read. Hardcoding it to zero is what let a
        #: firmware bug that always reported zero go unnoticed.
        self._drops = 0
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
            self._running = False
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
        time.sleep(IDLE_READ_S)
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
            if address == Register.PROTOCOL:
                return Status.READ_ONLY, PROTOCOL_VERSION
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
                if value > 1:
                    return Status.RANGE, int(self._running)
                self._set_stream(bool(value))
                return Status.OK, value
            if address == Register.TELEM_SEL:
                if self._running:
                    # Frozen while running, exactly as the firmware freezes it:
                    # a plan that changed mid-capture would put rows of two
                    # shapes on the wire with nothing to tell them apart.
                    return Status.BUSY, self._sel
                self._sel = value & 0x1FFF
                return Status.OK, self._sel
            if address in (Register.TELEM_DIV, Register.TELEM_DROPS):
                return Status.READ_ONLY, self._read_telem(address)
            if address in REFERENCE_OF:
                self._refs[REFERENCE_OF[address]] = from_fixed(value)
                return Status.OK, value & 0xFFFFFFFF
            return Status.BAD_ADDR, 0

        if op == Op.READ:
            if address == Register.PROTOCOL:
                return Status.OK, PROTOCOL_VERSION
            if address == Register.STATUS:
                return Status.OK, int(self.pwm_enable) & STATUS_MASK
            if address in GAIN_REGISTERS:
                return Status.OK, self.gains[address]
            if address in LIVE_REGISTERS:
                return Status.OK, self.live_gains[address]
            if address == Register.CONFIG:
                return Status.OK, self.control_config
            if address == Register.STREAM:
                return Status.OK, int(self._running)
            if address in (Register.TELEM_SEL, Register.TELEM_DIV,
                           Register.TELEM_DROPS):
                return Status.OK, self._read_telem(address)
            if address in REFERENCE_OF:
                return Status.OK, to_fixed(self._refs[REFERENCE_OF[address]]) & 0xFFFFFFFF
            return Status.BAD_ADDR, 0

        return Status.BAD_OP, 0

    def _read_telem(self, address) -> int:
        if address == Register.TELEM_SEL:
            return self._sel
        if address == Register.TELEM_DIV:
            # Computed from the selection, the way the board computes it, so a
            # divider mismatch between the two implementations shows up here
            # rather than as a wrong time axis on real hardware.
            return telemetry.divider(self._sel) if self._sel else 0
        return self._drops

    def _set_stream(self, running: bool):
        # Cleared on the way *up*, like the firmware's rising-edge reset, so a
        # stop leaves the finished run's count readable.
        if running and not self._running:
            self._drops = 0
        self._running = running
        self._t0 = time.perf_counter()
        self._generated = 0

    # ------------------------------------------------------------------
    # generation
    # ------------------------------------------------------------------
    def _generate(self):
        """Top up the byte stream to match elapsed wall-clock time.

        Rows are produced on the board's own period, the one the divider
        implies, so a capture from this device has the same time base a real
        one would -- which is what lets the workers' t = n*Ts arithmetic be
        exercised without hardware.
        """
        if not self._running or not self._sel:
            return
        if self._planned != self._sel:
            # The selection cannot change mid-run (TELEM_SEL answers BUSY), so
            # this is worked out once per capture rather than on every read.
            self._planned = self._sel
            self._period = telemetry.sample_period(self._sel)
            self._names = telemetry.names_of(self._sel)
            self._hold = max(1, round(HOLD_S / self._period))
        due = int((time.perf_counter() - self._t0) / self._period)
        if due <= self._generated:
            return
        # If the consumer stalled, skip the backlog rather than synthesising an
        # unbounded burst; a real link would simply have lost those samples.
        k = max(self._generated, due - MAX_BURST)
        while k < due:
            # To the next hold boundary, counted from the start of the run so
            # the steps fall in the same place however the reads are timed.
            end = min(due, (k // self._hold + 1) * self._hold)
            values = waveforms(k * self._period, self._refs)
            raw = {name: telemetry.BY_NAME[name].encode(values[name])
                   for name in self._names}
            self._pending += b"".join(telemetry.pack_row(self._sel, raw)) * (end - k)
            k = end
        self._generated = due

