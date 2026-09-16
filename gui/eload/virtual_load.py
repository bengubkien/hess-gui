"""A synthetic IT8514B, for exercising the load card without the instrument.

Selecting the test device in the load's port list connects to this instead of a
serial port. It parses the real command frames -- both dialects -- and answers
them the way the instrument does: acknowledgements with status bytes, a model
string for the greeting, and measurements that move when a setpoint is written.

Which means the negotiation, the encoders, the range checks and the card's own
state machine are all the real ones in a test. Only the wire is replaced.

It also refuses what the instrument refuses. A setpoint arrives while the load
is in local mode and is acknowledged and dropped, exactly as a real one does,
because that failure is silent on the bench and a GUI that survives it here is
a GUI that will not produce it there.

The source behind the input is an ideal 24 V bench supply through 0.15 ohm, and
it is noiseless on purpose. A test that asserts 5.000 A is easier to read than
one that asserts 5 A give or take, and the noise would be modelling the
converter rather than the load.
"""
import math
from collections import deque

from gui.eload import framing
from gui.eload.commands import IT8514B, LoadMode

#: Sentinel stored as the load port combo userData for the test device.
VIRTUAL_LOAD_ID = "__virtual_load__"
VIRTUAL_LOAD_LABEL = "Virtual load"

#: What the synthetic instrument calls itself, in both dialects.
MODEL = "8514B"
IDENTITY = "ITECH Ltd., IT8514B, 000000000000000, 1.05-1.03"

#: The bench supply the synthetic load is wired across: open-circuit volts and
#: the series resistance that makes the bus sag under current.
SOURCE_V = 24.0
SOURCE_R = 0.15

#: Mode code -> the SCPI keyword and the binary setpoint command agree on it,
#: so both parsers land in the same table.
_BY_CODE = {mode.code: mode for mode in LoadMode}
_BY_KEYWORD = {mode.value: mode for mode in LoadMode}


def operating_point(mode, setpoint, input_on: bool) -> dict:
    """Volts, amps and watts for one mode and setpoint against the source.

    With the input open there is no current and the full open-circuit voltage
    stands at the terminals, which is what a real load shows and not zero: the
    instrument is measuring its own terminals, and they are still connected to
    something.
    """
    if not input_on or mode is None or setpoint is None:
        return {"voltage": SOURCE_V, "current": 0.0, "power": 0.0}

    if mode is LoadMode.CC:
        current = setpoint
    elif mode is LoadMode.CR:
        current = SOURCE_V / (setpoint + SOURCE_R)
    elif mode is LoadMode.CV:
        current = max(0.0, (SOURCE_V - setpoint) / SOURCE_R)
    else:
        # Constant power against a sagging source: P = (Voc - R.i).i, so i is
        # the smaller root of R.i^2 - Voc.i + P. Past the maximum power the
        # source can deliver there is no root at all, and the load simply sits
        # at that maximum -- which is what the real one does when it runs out
        # of bus to work with.
        discriminant = SOURCE_V ** 2 - 4.0 * SOURCE_R * setpoint
        if discriminant < 0.0:
            current = SOURCE_V / (2.0 * SOURCE_R)
        else:
            current = (SOURCE_V - math.sqrt(discriminant)) / (2.0 * SOURCE_R)

    voltage = max(0.0, SOURCE_V - SOURCE_R * current)
    # A load cannot sink more than the source can push through its own
    # resistance; asking for it in CC pulls the terminals to zero instead.
    current = min(current, SOURCE_V / SOURCE_R)
    return {"voltage": voltage, "current": current,
            "power": voltage * current}


class VirtualLoadPort:
    """A port-shaped object that answers like a load on the other end.

    Implements the handful of :class:`serial.Serial` methods the dialects use
    and nothing else. Subclassing Serial the way the board's virtual port does
    would buy nothing here: that one inherits the KLV framing it needs, and
    there is no equivalent to inherit on this side.

    ``dialect`` decides which language it understands. A real instrument speaks
    one, so this one does too -- a device that answered both would make the
    negotiation untestable, since every attempt would succeed.
    """

    def __init__(self, dialect: str = "scpi", rating=IT8514B):
        if dialect not in ("scpi", "binary"):
            raise ValueError(f"unknown dialect {dialect!r}")
        self.dialect = dialect
        self.rating = rating
        self.is_open = True
        self.timeout = 0.0

        #: What the instrument is holding. ``remote`` is the one that gates the
        #: others: in local mode a setpoint is taken and then ignored.
        self.remote = False
        self.input_on = False
        self.mode = None
        self.setpoints = {mode: 0.0 for mode in LoadMode}

        #: Frames or lines written but not yet parsed, and bytes produced but
        #: not yet read.
        self._in = bytearray()
        self._out = bytearray()

        #: SCPI's error queue: faults raised by commands that were accepted
        #: silently, waiting for somebody to ask ``:SYST:ERR?``.
        self.errors = deque()

        #: Everything that was written, in order, for a test that wants to
        #: assert on the traffic rather than on the resulting state.
        self.history = []

    # -- the serial.Serial surface the dialects use --------------------
    def write(self, data: bytes) -> int:
        if not self.is_open:
            raise OSError("write to a closed virtual load")
        self._in.extend(data)
        if self.dialect == "scpi":
            self._consume_lines()
        else:
            self._consume_frames()
        return len(data)

    def read(self, size: int = 1) -> bytes:
        taken = bytes(self._out[:size])
        del self._out[:size]
        return taken

    def read_until(self, terminator: bytes = b"\n", size=None) -> bytes:
        end = self._out.find(terminator)
        if end < 0:
            # Nothing terminated: a real port would block here and come back
            # empty at its timeout, and a caller that treats an empty read as
            # silence is exactly what negotiate() relies on.
            taken, self._out = bytes(self._out), bytearray()
            return taken
        end += len(terminator)
        taken = bytes(self._out[:end])
        del self._out[:end]
        return taken

    def reset_input_buffer(self):
        """Discard replies nobody collected.

        Named for the caller's point of view, not this one: what the dialect
        calls its input is this object's output.
        """
        self._out.clear()

    def close(self):
        self.is_open = False

    @property
    def in_waiting(self) -> int:
        return len(self._out)

    # -- what the instrument is doing ----------------------------------
    def measurement(self) -> dict:
        setpoint = self.setpoints.get(self.mode) if self.mode else None
        return operating_point(self.mode, setpoint, self.input_on)

    # -- SCPI ----------------------------------------------------------
    def _consume_lines(self):
        while b"\n" in self._in:
            line, _, rest = bytes(self._in).partition(b"\n")
            self._in = bytearray(rest)
            self._answer_scpi(line.decode("ascii", "replace").strip())

    def _reply_line(self, text: str):
        self._out.extend((text + "\n").encode("ascii"))

    def _fault(self, code: int, text: str):
        """Queue a fault, the way SCPI does. Read back with ``:SYST:ERR?``.

        Queued rather than answered on the spot, because that is the whole
        awkwardness of SCPI this models: the command is accepted silently and
        the complaint has to be collected afterwards, by asking.
        """
        self.errors.append(f'{code},"{text}"')

    def _answer_scpi(self, line: str):
        if not line:
            return
        self.history.append(line)
        head, _, argument = line.partition(" ")
        head = head.upper().lstrip(":")
        argument = argument.strip()

        if head == "*IDN?":
            self._reply_line(IDENTITY)
        elif head in ("SYST:ERR?", "SYSTEM:ERROR?"):
            self._reply_line(self.errors.popleft() if self.errors
                             else '0,"No error"')
        elif head in ("SYST:REM", "SYSTEM:REMOTE"):
            self.remote = True
        elif head in ("SYST:LOC", "SYSTEM:LOCAL"):
            self.remote = False
        elif head in ("SOUR:FUNC", "SOURCE:FUNCTION"):
            mode = _BY_KEYWORD.get(argument.upper())
            if mode is None:
                self._fault(-224, "Illegal parameter value")
            elif self.remote:
                self.mode = mode
        elif head in ("SOUR:INP", "SOURCE:INPUT", "INP", "INPUT"):
            if self.remote:
                self.input_on = argument.upper() in ("ON", "1")
        elif head.startswith("MEAS"):
            reading = self.measurement()
            key = {"VOLT": "voltage", "CURR": "current",
                   "POW": "power"}.get(head.split(":")[-1].rstrip("?"))
            self._reply_line(f"{reading.get(key, 0.0):.4f}")
        elif head.startswith("SOUR:"):
            # A setpoint: the tail of the header is the mode's own keyword,
            # which is the whole reason LoadMode carries it as its value.
            mode = _BY_KEYWORD.get(head.split(":")[-1])
            if mode is None:
                self._fault(-113, "Undefined header")
                return
            try:
                value = float(argument)
            except ValueError:
                self._fault(-104, "Data type error")
                return
            low, high = mode.span(self.rating)
            if not low <= value <= high:
                # The same refusal the binary dialect answers with 0xA0, said
                # the way SCPI says it. A GUI that catches one must catch both.
                self._fault(-222, "Data out of range")
                return
            if self.remote:
                self.setpoints[mode] = value
        else:
            self._fault(-113, "Undefined header")

    # -- binary --------------------------------------------------------
    def _consume_frames(self):
        """Take whole frames off the front, skipping anything that is not one.

        Resynchronising on the sync byte rather than assuming the buffer starts
        on a frame boundary is what a real instrument does, and it is not
        theoretical here: negotiation says hello in SCPI first, so a binary
        unit has six bytes of ``*IDN?`` sitting in front of the first frame it
        is ever sent. Without this, every binary load would fail to greet.
        """
        while True:
            start = self._in.find(framing.SYNC)
            if start < 0:
                self._in.clear()
                return
            del self._in[:start]
            if len(self._in) < framing.FRAME_LEN:
                return
            raw = bytes(self._in[:framing.FRAME_LEN])
            del self._in[:framing.FRAME_LEN]
            self._answer_binary(raw)

    def _acknowledge(self, status: int):
        self._out.extend(framing.frame(framing.Command.ACK, bytes((status,))))

    def _answer_binary(self, raw: bytes):
        if raw[-1] != framing.checksum(raw[:-1]):
            self._acknowledge(0x90)
            return

        command, data = raw[2], raw[3:-1]
        self.history.append((command, bytes(data[:4])))
        Command = framing.Command

        if command == Command.READ_PRODUCT:
            payload = MODEL.encode("ascii").ljust(5, b"\x00") + b"\x01\x05"
            self._out.extend(framing.frame(Command.READ_PRODUCT, payload))
            return
        if command == Command.READ_INPUT:
            reading = self.measurement()
            payload = (framing.encode(reading["voltage"], framing.SCALE_VOLT)
                       + framing.encode(reading["current"], framing.SCALE_AMP)
                       + framing.encode(reading["power"], framing.SCALE_WATT))
            self._out.extend(framing.frame(Command.READ_INPUT, payload))
            return
        if command == Command.REMOTE:
            self.remote = bool(data[0])
            self._acknowledge(framing.STATUS_OK)
            return

        # Everything below this line is obeyed only in remote. In local it is
        # still acknowledged -- which is the trap, and the reason it is here.
        if command == Command.INPUT:
            if self.remote:
                self.input_on = bool(data[0])
            self._acknowledge(framing.STATUS_OK)
        elif command == Command.MODE:
            mode = _BY_CODE.get(data[0])
            if mode is None:
                self._acknowledge(0xA0)
                return
            if self.remote:
                self.mode = mode
            self._acknowledge(framing.STATUS_OK)
        elif command in _SETPOINT_MODES:
            mode = _SETPOINT_MODES[command]
            _cmd, scale = framing.SETPOINT_COMMANDS[mode.code]
            value = framing.decode(data[:4], scale)
            low, high = mode.span(self.rating)
            if not low <= value <= high:
                self._acknowledge(0xA0)
                return
            if self.remote:
                self.setpoints[mode] = value
            self._acknowledge(framing.STATUS_OK)
        elif command in (Command.MAX_VOLTAGE, Command.MAX_CURRENT,
                         Command.MAX_POWER):
            self._acknowledge(framing.STATUS_OK)
        else:
            self._acknowledge(0xB0)


#: Binary setpoint command -> the mode it belongs to. Inverted from the
#: protocol's own table rather than written out again, so the two cannot
#: disagree about which register holds which quantity.
_SETPOINT_MODES = {command: _BY_CODE[code]
                   for code, (command, _scale)
                   in framing.SETPOINT_COMMANDS.items()}
