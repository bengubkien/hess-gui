"""Talking to the load, in whichever of its two languages it answers.

ITECH shipped this frame under two command sets. The IT8500 generation takes
the fixed 26-byte binary frame in :mod:`gui.eload.framing`; units with the
newer firmware take SCPI text, the same as every other bench instrument made
this decade. Which one a given IT8514B on a given bench speaks is a question
about its firmware, not about its model number, so this asks instead of
assuming: :func:`negotiate` says hello in SCPI, and falls back to the binary
greeting if nothing readable comes back.

Asking costs one timeout in the worst case and removes the failure mode where
the instrument is addressed all session in a language it does not read,
acknowledges nothing, and appears to be broken.

Everything here is synchronous and runs on the GUI thread, like the board's own
register transactions. A command is six bytes to twenty-six, and the reply
follows within a frame time; at the 9600 baud the load leaves the factory on
that is about 55 ms for a round trip, which is a hitch and not a freeze. The
measurement poll is what keeps it honest -- it is on a timer at 2 Hz, not in a
loop.
"""
import time

from serial import Serial, SerialException

from gui.eload import framing
from gui.eload.commands import IT8514B, LoadMode, Rating

#: What the load leaves the factory on, and what its front panel menu offers.
#: The GUI lists all five; 9600 is the one to try first on an unknown unit.
BAUD_RATES = ("4800", "9600", "19200", "38400", "57600", "115200")
DEFAULT_BAUD = "9600"

#: How long to wait for a reply before calling the instrument absent.
#:
#: Generous next to the 55 ms a round trip actually takes, because the wire is
#: USB-over-IP: the link crosses a network before it reaches a USB stack, and a
#: timeout tight enough to be snappy on a local cable is a timeout that drops
#: commands over a congested one.
TIMEOUT_S = 1.0

#: Gap between a command and the next one.
#:
#: The instrument's own parser needs a breath between frames; back-to-back
#: writes are the one way to make it miss a setpoint it would otherwise take.
#: This is short enough that applying a mode and a value still reads as one
#: press of LOAD.
GAP_S = 0.03


class LoadError(Exception):
    """The instrument refused a command, or did not answer one."""


class ScpiDialect:
    """Text commands, one per line, the way a modern bench instrument reads.

    The mnemonics live in one table at the top rather than being spelled out at
    each call site, because they are the part most likely to need correcting
    against a particular firmware: ITECH accepts several spellings for the same
    thing, and a unit that wants ``:INPut`` where this sends ``:SOURce:INPut``
    should be fixed in one place.
    """

    name = "SCPI"

    #: Ask the instrument what went wrong. SCPI keeps a queue of faults and
    #: answers ``0,"No error"`` when it is empty; anything else is a complaint
    #: about a command that has already been accepted onto the wire.
    #:
    #: This is the whole of SCPI's acknowledgement. Unlike the binary dialect,
    #: where every frame comes back with a status byte, a text command is
    #: answered with silence whether it worked or not -- so a setpoint the
    #: instrument refused looks exactly like one it took, unless it is asked.
    ERROR_QUERY = ":SYST:ERR?"

    #: How many stale faults to clear at connect before giving up on emptying
    #: the queue. A bounded loop rather than ``while``: an instrument that
    #: answers the query but never empties would otherwise hang the connect.
    ERROR_DRAIN = 8

    #: Take the front panel out of the operator's hands, and give it back.
    REMOTE = ":SYST:REM"
    LOCAL = ":SYST:LOC"
    #: Which quantity the load regulates. The argument is the mode's own value
    #: -- CURR, VOLT, POW, RES -- which is why LoadMode carries it.
    FUNCTION = ":SOUR:FUNC {}"
    #: That mode's setpoint. Same keyword as the function, so one format string
    #: covers all four.
    SETPOINT = ":SOUR:{} {:.4f}"
    #: Arm and open the input.
    INPUT = ":SOUR:INP {}"
    #: What the input is doing, asked for one quantity at a time. Three
    #: questions rather than one: not every firmware implements the combined
    #: :meth:`MEAS:ARR?` form, and three short round trips at 2 Hz is nothing.
    MEASURE = {"voltage": ":MEAS:VOLT?", "current": ":MEAS:CURR?",
               "power": ":MEAS:POW?"}
    IDENTIFY = "*IDN?"

    def __init__(self):
        #: Whether this instrument answers :attr:`ERROR_QUERY`, decided once at
        #: connect. Not every firmware implements the error queue, and checking
        #: against one that does not would report every command as failed.
        self.checks_errors = False

    def _write(self, port, line: str):
        """Send a command, and find out whether the instrument objected.

        The check is the point. A SCPI write is answered with silence, so
        without asking, "the load took the setpoint" and "the load rejected the
        setpoint" are the same event as far as this GUI can see -- and the GUI
        would report the success.
        """
        port.write((line + "\n").encode("ascii"))
        if self.checks_errors:
            # No fixed delay when the instrument is going to be asked anyway.
            # The gap exists to stop a second command landing before the first
            # was parsed, and waiting for an answer proves that far better than
            # guessing at 30 ms does -- the instrument will not reply to the
            # error query until it has worked through the command in front of
            # it. The sleep is what this replaces, not something it joins.
            self._raise_on_error(port, line)
        else:
            time.sleep(GAP_S)

    def _ask(self, port, line: str) -> str:
        """Send a question and read the line that comes back.

        The input buffer is cleared first. A reply that was never collected --
        from a question that timed out, or from an instrument that volunteered
        an error -- would otherwise be handed back as the answer to this one,
        and every reading after it would be one question stale.
        """
        port.reset_input_buffer()
        port.write((line + "\n").encode("ascii"))
        raw = port.read_until(b"\n")
        return raw.decode("ascii", "replace").strip()

    # -- the error queue -----------------------------------------------
    @staticmethod
    def _error_code(reply: str):
        """The number at the front of an error reply, or None if it has none.

        ``0,"No error"`` gives 0. Anything that does not start with an integer
        is not an error-queue answer at all, which is how an instrument without
        a queue is told apart from one reporting a fault.
        """
        try:
            return int(reply.split(",")[0].strip())
        except (ValueError, IndexError):
            return None

    def _drain_errors(self, port) -> bool:
        """Empty the queue, and report whether the instrument has one.

        Run once, at connect, for two reasons. It decides whether checking is
        possible at all -- a firmware with no error queue answers nothing, and
        holding every later command against a question it cannot answer would
        fail all of them. And it clears whatever was already in there, so the
        first thing this GUI sends is not blamed for a fault left behind by
        whoever used the instrument before it.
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
        """The instrument's identity, or None if it did not answer in text.

        "Did not answer in text" covers both silences and noise: a binary-only
        unit typically says nothing, but one that echoes or half-parses can
        return bytes that are not a name. Requiring a comma is what separates
        the two -- ``*IDN?`` is defined to return four comma-separated fields,
        so a reply without one is not an identification whatever else it is.
        """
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
        """Volts, amps and watts, as three questions.

        Two failures, told apart, because they mean opposite things.

        An answer that will not parse is a fumble: the instrument is there and
        said something unusable, so that one quantity comes back as None and
        the card blanks one cell. No answer at all is silence, and silence is
        the link going away -- the read did not return early, it sat for the
        whole port timeout. That raises, so it reaches the caller by the same
        route a refused binary frame does.

        This distinction is the whole of the link-loss detection on this
        dialect. Swallowing the silence, as an earlier version of this method
        did, left :class:`~gui.eload.controller.LoadController` counting zero
        failures forever and the card lit up over an instrument that had been
        unplugged.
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
    after a write -- and it is checked. A setpoint the instrument refused is
    the one thing an operator must not be left believing was applied.
    """

    name = "binary"

    def __init__(self, address: int = framing.DEFAULT_ADDRESS):
        self.address = address

    def _transact(self, port, command: int, data: bytes = b""):
        """Send one frame, read the 26 bytes that answer it.

        Raises :class:`LoadError` on silence, on a malformed reply and on an
        acknowledgement that says no -- three different failures with three
        different sentences, because "the load did not take the setpoint" and
        "the load is not there" call for different things from the operator.
        """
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
    """Find out which language the instrument reads. Returns (dialect, name).

    SCPI is tried first because its failure is the cheap one. A binary-only
    unit ignores ``*IDN?`` and costs one timeout; a SCPI unit sent a binary
    frame instead would answer with a parser error that this code would then
    have to tell apart from a real reply, and would carry that error in its
    queue for the rest of the session.

    Raises :class:`LoadError` if neither greeting is answered, which is the
    honest outcome: something is on the port, but it is not a load this GUI
    knows how to drive.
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
    """An open link to one load, in whichever dialect it turned out to speak.

    Holds what it has been told -- the mode, the setpoint, whether the input is
    armed -- because those are things this GUI decided and the instrument has
    no separate opinion about. What the instrument measures is asked for every
    time; see :meth:`measure`.
    """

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
        """Wrap a port that is already open, negotiate, and take remote.

        Separate from :meth:`open` so the synthetic load in
        :mod:`gui.eload.virtual_load` goes through exactly this path. What the
        tests exercise is then the real negotiation and the real dialect, with
        only the wire replaced.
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
            # A port opened for an instrument that turned out not to be there
            # is a port nothing will ever close. The failure is re-raised
            # unchanged; this only makes sure it does not leak a handle.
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

        The input is opened first and deliberately. Disconnecting is giving up
        control, and a load left sinking 200 A with nothing watching it is the
        one state this card must never walk away from. If the instrument has
        already stopped answering there is nothing to be done about it, which
        is why the failure is swallowed rather than raised -- close() is called
        from a teardown path that has no use for an exception.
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

        The order matters on both dialects: a setpoint is written into the
        register of the mode named alongside it, so writing the value first
        puts it in whichever mode the load was still in.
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

        Asked every time rather than cached. This is the one number in the card
        that is the instrument's and not the GUI's, and a stale copy of it
        would be indistinguishable from a live one.
        """
        return self.dialect.measure(self._port)
