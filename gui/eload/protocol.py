"""@brief ITECH electronic load transport with automatic SCPI/binary negotiation.
@ingroup eload

ITECH shipped the IT8500 series with two firmware dialects: newer units speak
SCPI text, while older units speak the fixed 26-byte binary frames in
`gui.eload.framing`. `negotiate()` probes automatically on connect:

@verbatim
  open/attach --> *IDN? (SCPI) --[comma reply]--> drain :SYST:ERR? --> ScpiDialect
                       |
                  [timeout/bad]
                       v
                  cmd 0x6A (Binary) --[26 B valid]--> BinaryDialect
                       |
                  [timeout/bad]
                       v
                   LoadError
@endverbatim

SCPI is tried first because binary units silently ignore `*IDN?` (costing one
timeout), whereas sending a binary frame to a SCPI unit leaves parser errors in
its queue. All methods run synchronously on the bench `EventLoop` thread.
"""
import time

from serial import Serial, SerialException

from gui.eload import framing
from gui.eload.commands import IT8514B, LoadMode, Rating

## Baud rates offered by the IT8500 front panel (`9600` is the factory default).
BAUD_RATES = ("4800", "9600", "19200", "38400", "57600", "115200")
DEFAULT_BAUD = "9600"

## Read/write timeout in seconds (generous for USB-over-IP latency).
TIMEOUT_S = 1.0

## Inter-command pacing delay in seconds when no error-queue round trip occurs.
GAP_S = 0.03


class LoadError(Exception):
    """The instrument refused a command, or did not answer one."""


class ScpiDialect:
    """Line-oriented SCPI text dialect with optional `:SYST:ERR?` verification."""

    name = "SCPI"

    ## Error-queue query (`0,"No error"` when empty); SCPI writes are otherwise silent.
    ERROR_QUERY = ":SYST:ERR?"

    ## Maximum stale errors drained on connect so a stuck queue cannot hang connect.
    ERROR_DRAIN = 8

    REMOTE = ":SYST:REM"
    LOCAL = ":SYST:LOC"
    FUNCTION = ":SOUR:FUNC {}"
    SETPOINT = ":SOUR:{} {:.4f}"
    INPUT = ":SOUR:INP {}"
    MEASURE = {"voltage": ":MEAS:VOLT?", "current": ":MEAS:CURR?",
               "power": ":MEAS:POW?"}
    IDENTIFY = "*IDN?"

    def __init__(self):
        ## Whether this firmware answers `ERROR_QUERY`, detected once at connect.
        self.checks_errors = False

    def _write(self, port, line: str):
        """Send a command, and find out whether the instrument objected.

        The check is the point: a SCPI write is answered with silence, so
        without asking, a setpoint taken and a setpoint rejected are the same
        event -- and the GUI would report the success.
        """
        port.write((line + "\n").encode("ascii"))
        if self.checks_errors:
            # No fixed delay when the instrument is going to be asked
            # anyway. The gap exists to stop a second command landing before
            # the first was parsed, and waiting for an answer proves that
            # better than guessing: the instrument will not reply to the error
            # query until it has worked through the command in front of it.
            self._raise_on_error(port, line)
        else:
            time.sleep(GAP_S)

    def _ask(self, port, line: str) -> str:
        """Send a question and read the line that comes back.

        The input buffer is cleared first: an uncollected reply -- from a
        question that timed out, or an instrument that volunteered an error --
        would otherwise answer this one, leaving every reading after it stale.
        """
        port.reset_input_buffer()
        port.write((line + "\n").encode("ascii"))
        raw = port.read_until(b"\n")
        return raw.decode("ascii", "replace").strip()

    # -- the error queue -----------------------------------------------
    @staticmethod
    def _error_code(reply: str):
        """Parse leading integer from an error-queue reply (`0,"No error"` -> `0`), or `None`."""
        try:
            return int(reply.split(",")[0].strip())
        except (ValueError, IndexError):
            return None

    def _drain_errors(self, port) -> bool:
        """Empty the queue, and report whether the instrument has one.

        Run once at connect, for two reasons. It decides whether checking is
        possible at all -- a firmware with no error queue answers nothing, and
        holding every later command against a question it cannot answer would
        fail all of them. And it clears stale faults, so the first thing this
        GUI sends is not blamed for what the previous user left behind.
        """
        for _ in range(self.ERROR_DRAIN):
            reply = self._ask(port, self.ERROR_QUERY)
            if not reply:
                return False              # no queue; nothing to check against
            code = self._error_code(reply)
            if code is None:
                return False              # answered, but not with an error code
            if code == 0:
                return True               # queue is empty and it answers
        # It answers and keeps producing faults. Checking still works; the
        # queue was simply deeper than this was willing to walk.
        return True

    def _raise_on_error(self, port, line: str):
        """Turn a queued fault into the same exception a binary refusal gives.

        Silence here is a dropped link rather than a happy instrument: the
        query was sent to something that was answering a moment ago, and the
        caller needs that to look like every other way the load can go away.
        """
        if not self.checks_errors:
            return
        reply = self._ask(port, self.ERROR_QUERY)
        if not reply:
            raise LoadError(f"no reply after {line}")
        if self._error_code(reply) == 0:
            return
        raise LoadError(f"the load refused {line.strip()}: {reply}")

    # -- handshake -----------------------------------------------------
    def greet(self, port):
        """Return `*IDN?` identity string (requiring comma-separated fields), or `None`."""
        reply = self._ask(port, self.IDENTIFY)
        if not reply or "," not in reply:
            return None
        self.checks_errors = self._drain_errors(port)
        return reply

    # -- commands ------------------------------------------------------
    def set_remote(self, port, on: bool):
        self._write(port, self.REMOTE if on else self.LOCAL)

    def set_mode(self, port, mode: LoadMode):
        self._write(port, self.FUNCTION.format(mode.value))

    def set_setpoint(self, port, mode: LoadMode, value: float):
        self._write(port, self.SETPOINT.format(mode.value, value))

    def set_input(self, port, on: bool):
        self._write(port, self.INPUT.format("ON" if on else "OFF"))

    def measure(self, port) -> dict:
        """Query voltage, current, and power.

        Unparseable replies yield `None` for that field; silence raises
        `LoadError` so `LoadController` detects link loss.
        """
        readings = {}
        for name, query in self.MEASURE.items():
            reply = self._ask(port, query)
            if not reply:
                raise LoadError(f"no reply to {query}")
            try:
                readings[name] = float(reply)
            except ValueError:
                readings[name] = None
        return readings


class BinaryDialect:
    """The fixed 26-byte frame of the IT8500 generation.

    Every command is acknowledged, so unlike SCPI there is something to check
    after a write -- and it is checked. A setpoint the instrument refused must
    not be left looking applied.
    """

    name = "binary"

    def __init__(self, address: int = framing.DEFAULT_ADDRESS):
        self.address = address

    def _transact(self, port, command: int, data: bytes = b""):
        """Send one 26-byte frame and validate the 26-byte reply (`LoadError` on fault)."""
        port.reset_input_buffer()
        port.write(framing.frame(command, data, self.address))
        raw = port.read(framing.FRAME_LEN)
        if len(raw) != framing.FRAME_LEN:
            raise LoadError("no reply from the load")
        try:
            reply = framing.parse(raw)
        except ValueError as exc:
            raise LoadError(f"unreadable reply: {exc}") from exc
        if not reply.ok:
            raise LoadError(f"the load refused the command: {reply.describe()}")
        time.sleep(GAP_S)
        return reply

    # -- handshake -----------------------------------------------------
    def greet(self, port):
        """The model string, or None if nothing answered a product read."""
        try:
            reply = self._transact(port, framing.Command.READ_PRODUCT)
        except LoadError:
            return None
        return framing.product(reply)

    # -- commands ------------------------------------------------------
    def set_remote(self, port, on: bool):
        self._transact(port, framing.Command.REMOTE, bytes((1 if on else 0,)))

    def set_mode(self, port, mode: LoadMode):
        self._transact(port, framing.Command.MODE, bytes((mode.code,)))

    def set_setpoint(self, port, mode: LoadMode, value: float):
        command, scale = framing.SETPOINT_COMMANDS[mode.code]
        self._transact(port, command, framing.encode(value, scale))

    def set_input(self, port, on: bool):
        self._transact(port, framing.Command.INPUT, bytes((1 if on else 0,)))

    def measure(self, port) -> dict:
        return framing.measurement(
            self._transact(port, framing.Command.READ_INPUT))


def negotiate(port):
    """Detect whether `port` speaks SCPI or binary; returns `(dialect, identity)`.

    Raises `LoadError` if neither greeting succeeds.
    """
    for dialect in (ScpiDialect(), BinaryDialect()):
        try:
            identity = dialect.greet(port)
        except (LoadError, SerialException, OSError, UnicodeError):
            identity = None
        if identity:
            return dialect, identity
    raise LoadError("nothing on this port answered as an ITECH load")


class ElectronicLoad:
    """Open link to one electronic load in its negotiated dialect."""

    def __init__(self, port, dialect, identity: str, label: str,
                 rating: Rating = IT8514B):
        self._port = port
        self.dialect = dialect
        self.identity = identity
        self.label = label
        self.rating = rating
        self.mode = None
        self.setpoint = None
        self.input_on = False

    # -- opening and closing -------------------------------------------
    @classmethod
    def attach(cls, port, label: str, rating: Rating = IT8514B):
        """Wrap an already-open port, negotiate dialect, and enable remote mode.

        Shared by `open()` and `gui.eload.virtual_load` so tests exercise the
        real handshake.
        """
        dialect, identity = negotiate(port)
        load = cls(port, dialect, identity, label, rating)
        # Nothing the GUI sends is obeyed until the front panel has been taken
        # away, and a load in local mode acknowledges setpoints it then
        # ignores -- which is worse than refusing them.
        dialect.set_remote(port, True)
        return load

    @classmethod
    def open(cls, port_name: str, baudrate, rating: Rating = IT8514B):
        """Open a real serial port and attach to whatever answers on it."""
        port = Serial(port_name, int(baudrate), bytesize=8, stopbits=1,
                      parity="N", timeout=TIMEOUT_S, write_timeout=TIMEOUT_S)
        try:
            return cls.attach(port, port_name, rating)
        except Exception:
            # A port opened for an instrument that is not there is a port
            # nothing will ever close. The failure is re-raised unchanged;
            # this only stops it leaking a handle.
            try:
                port.close()
            except Exception:
                pass
            raise

    @property
    def is_open(self) -> bool:
        return bool(getattr(self._port, "is_open", False))

    def close(self):
        """Open the input, hand the panel back, and let the port go.

        The input is opened first and always: disconnecting is giving up
        control, and a load left sinking 200 A with nothing watching it is the
        one state this card must never walk away from. Failures are swallowed
        because this is a teardown path with no use for an exception.
        """
        for step in (lambda: self.set_input(False),
                     lambda: self.dialect.set_remote(self._port, False),
                     self._port.close):
            try:
                step()
            except Exception:
                pass

    # -- commands ------------------------------------------------------
    def apply(self, mode: LoadMode, value: float):
        """Select a mode and write its setpoint, in that order.

        The order matters on both dialects: a setpoint lands in the register of
        the mode named alongside it, so writing the value first puts it in
        whichever mode the load was still in.
        """
        low, high = mode.span(self.rating)
        if not low <= value <= high:
            raise LoadError(
                f"{value:g} {mode.unit} is outside the {mode.label} range "
                f"({low:g} to {high:g} {mode.unit})")
        self.dialect.set_mode(self._port, mode)
        self.dialect.set_setpoint(self._port, mode, value)
        self.mode, self.setpoint = mode, value

    def set_input(self, on: bool):
        self.dialect.set_input(self._port, bool(on))
        self.input_on = bool(on)

    def measure(self) -> dict:
        """What the input is doing now: volts, amps, watts.

        Asked every time rather than cached: this is the one number in the card
        that is the instrument's and not the GUI's, and a stale copy would be
        indistinguishable from a live one.
        """
        return self.dialect.measure(self._port)
