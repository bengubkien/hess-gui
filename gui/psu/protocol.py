"""Talking to the supply: the USBTMC link, and SCPI over it.

The UDP5080-60 has no serial port. Its USB socket is a USBTMC device, which
Linux's own ``usbtmc`` driver exposes as ``/dev/usbtmcN``: a write is one
command, a read is one reply, and the kernel does the USB framing. That needs
nothing beyond the standard library, which is why the supply is reached this way
on the Pi. Windows has no such driver, so there the list holds only the virtual
supply.

The command set is SCPI, from UNI-T's UDP5000 programming manual (REV 0, August
2024). That revision has copy-paste errors in it, so the mnemonics are kept in
one table below, where a spelling the instrument turns out not to read is fixed
once.

Everything here is synchronous and runs on the bench's thread. A USBTMC round
trip takes milliseconds, so the six questions of a poll cost nothing to speak of.
"""
import math
import os
import struct
import time
from dataclasses import dataclass
from pathlib import Path

#: How long a read waits for a reply before calling the instrument absent.
TIMEOUT_S = 1.0

#: Gap after a command when the instrument cannot be asked whether it took it.
#: With the error queue available, waiting for its answer is the gap.
GAP_S = 0.02

#: The most a single reply is read as. Replies here are a few dozen bytes.
READ_SIZE = 4096

#: ``USBTMC_IOCTL_SET_TIMEOUT`` from ``linux/usb/tmc.h``: _IOW('[', 10, __u32).
#: The kernel's own default is five seconds, which would make an unplugged
#: supply hold the bench for that long on every question.
_SET_TIMEOUT = 0x40045B0A
#: ``USBTMC_IOCTL_CLEAR``: _IO('[', 2). A device clear, which empties the
#: instrument's input and output queues.
_CLEAR = 0x5B02

#: Where the kernel lists its USBTMC devices, and where it describes them.
DEV = Path("/dev")
SYSFS = Path("/sys/class/usbmisc")


class SupplyError(Exception):
    """The supply refused a command, or did not answer one."""


@dataclass(frozen=True)
class Rating:
    """What one model may be asked for, in volts and amps.

    ``ovp`` and ``ocp`` are the tops of the protection ranges, 105 % of the
    rated output. The power bounds no single box: the supply caps volts times
    amps by itself, and turns its output off near 105 % of the rating.
    """
    model: str
    voltage: float
    current: float
    power: float
    ovp: float
    ocp: float

    def span(self, key) -> tuple:
        """``(low, high)`` of one numeric setting."""
        return (0.0, getattr(self, key))


#: From UNI-T's UDP5000 datasheet. The model string is the second field of the
#: instrument's ``*IDN?`` answer, which is how a connected unit is matched to
#: its row: a UDP5040-40 on this table's numbers could be asked for twice its
#: rated voltage.
UDP5080_60 = Rating("UDP5080-60", voltage=80.0, current=60.0, power=1200.0,
                    ovp=84.0, ocp=63.0)
RATINGS = {UDP5080_60.model: UDP5080_60}

# -- the command table -------------------------------------------------
IDENTIFY = "*IDN?"
#: ``0,"No error"`` when the queue is empty. SCPI answers a command with
#: silence whether it worked or not, so this is the only acknowledgement.
ERROR_QUERY = ":SYST:ERR?"
#: Faults left over from before connecting, cleared at most this many times.
ERROR_DRAIN = 8
#: Remote locks the front panel; local hands it back.
REMOTE = ":SYST:REM"
LOCAL = ":SYST:LOC"
OUTPUT = ":OUTP"
#: Volts, amps and watts in one reply, comma separated.
MEASURE = ":MEAS:ALL?"
#: ``CV`` or ``CC``: which of the two setpoints is holding the output.
REGULATION = ":OUTP:CVCC?"
#: Protection that has tripped, and turned the output off.
TRIPPED = (("OVP", ":VOLT:PROT:TRIP?"), ("OCP", ":CURR:PROT:TRIP?"))
CLEAR = (":VOLT:PROT:CLE", ":CURR:PROT:CLE")
#: The questionable-status condition register, as an integer.
QUESTIONABLE = ":STAT:QUES:COND?"

#: The settings SET writes: (key, header, kind). Written as ``header value``,
#: read back as ``header?``.
SETTINGS = (
    ("voltage", ":VOLT", float),
    ("current", ":CURR", float),
    ("ovp", ":VOLT:PROT", float),
    ("ovp_on", ":VOLT:PROT:STAT", bool),
    ("ocp", ":CURR:PROT", float),
    ("ocp_on", ":CURR:PROT:STAT", bool),
)
KINDS = {key: kind for key, _header, kind in SETTINGS}
_HEADERS = {key: header for key, header, _kind in SETTINGS}

#: Each setpoint and the protection value above it. The supply refuses a
#: setpoint over 95 % of its protection value, so the order they are written
#: in matters; see :meth:`PowerSupply.apply`.
PAIRS = (("voltage", "ovp"), ("current", "ocp"))

#: Questionable-status bits that mean something tripped or is wrong, beyond the
#: two the trip queries already ask about. Bits 0 and 1 are CV and CC, and 12
#: and 13 report missing calibration points, which is not a trip.
FAULT_BITS = ((4, "OTP"), (7, "OPP"), (9, "OVP"), (10, "OCP"),
              (11, "front-panel OCP"), (2, "fan fault"), (8, "sense fault"),
              (5, "PFC overheating"), (6, "MOSFET overheating"))


# ----------------------------------------------------------------------
# the link
# ----------------------------------------------------------------------
class UsbtmcLink:
    """One open ``/dev/usbtmcN``: a write sends a command, a read takes a reply.

    A read with nothing to collect waits for the timeout and comes back empty,
    the same as the virtual supply's, so silence looks alike from either.
    """

    def __init__(self, path, timeout: float = TIMEOUT_S):
        import fcntl                  # Linux only; nothing else has the device
        self._ioctl = fcntl.ioctl
        self._fd = os.open(path, os.O_RDWR)
        try:
            self._ioctl(self._fd, _SET_TIMEOUT,
                        struct.pack("I", int(timeout * 1000)))
        except OSError:
            pass                      # an older kernel keeps its own timeout
        self.is_open = True

    def write(self, data: bytes):
        os.write(self._fd, data)

    def read(self) -> bytes:
        """One reply, or nothing after the timeout.

        A timeout clears the device on the way out. A reply that was only
        late would otherwise wait in the supply and answer the next question,
        and every reading after it would be the one before -- a voltage shown
        as a current, an output state taken from a trip query.
        """
        try:
            return os.read(self._fd, READ_SIZE)
        except TimeoutError:
            try:
                self._ioctl(self._fd, _CLEAR)
            except OSError:
                pass                  # gone altogether; the next write says so
            return b""

    def close(self):
        if self.is_open:
            self.is_open = False
            os.close(self._fd)


def devices(dev: Path = DEV, sysfs: Path = SYSFS) -> list:
    """``(label, path)`` for every USBTMC device the kernel has found.

    The label comes from the USB descriptor in sysfs, so refreshing the list
    never sends the instrument anything.
    """
    out = []
    for path in sorted(dev.glob("usbtmc*")):
        usb = (sysfs / path.name / "device").resolve().parent
        name = " ".join(text for text in (_read(usb / "manufacturer"),
                                          _read(usb / "product")) if text)
        out.append((f"{path.name} · {name}" if name else path.name, str(path)))
    return out


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


# ----------------------------------------------------------------------
# the instrument
# ----------------------------------------------------------------------
class PowerSupply:
    """An open link to one supply.

    ``settings`` is what the supply reports holding, read at connect and again
    after every write, so the card never shows a number the instrument did not
    take. What it is doing -- its output, its readings, its trips -- is asked
    for by :meth:`poll`.
    """

    def __init__(self, link, label: str):
        self._link = link
        self.label = label
        self.identity = None
        self.rating = None
        #: Whether this instrument answers :data:`ERROR_QUERY`, decided at
        #: connect. Checking against one that does not would fail every write.
        self.checks_errors = False
        self.settings = {}

    # -- opening and closing -------------------------------------------
    @classmethod
    def attach(cls, link, label: str):
        """Greet whatever is on ``link``, take remote, and read its settings.

        Separate from :meth:`open` so the virtual supply goes through this
        same path, greeting and all.
        """
        supply = cls(link, label)
        reply = supply._ask(IDENTIFY)
        fields = [field.strip() for field in reply.split(",")]
        if len(fields) < 2:
            raise SupplyError("nothing on this device answered as a SCPI "
                              "instrument")
        rating = RATINGS.get(fields[1])
        if rating is None:
            raise SupplyError(f"this is a {fields[1] or 'unnamed instrument'}; "
                              f"the GUI knows {', '.join(RATINGS)}")
        supply.identity, supply.rating = reply, rating
        supply.checks_errors = supply._drain_errors()
        supply._write(REMOTE)
        supply.settings = supply.read_settings()
        return supply

    @classmethod
    def open(cls, path):
        """Open a real ``/dev/usbtmcN`` and attach to what answers on it."""
        link = UsbtmcLink(path)
        try:
            return cls.attach(link, path)
        except Exception:
            link.close()
            raise

    @property
    def is_open(self) -> bool:
        return bool(getattr(self._link, "is_open", False))

    def close(self):
        """Turn the output off, hand the panel back, and let the device go.

        The output goes first and always: disconnecting is giving up control,
        and a supply left driving the converter with nothing watching it is the
        one state to never walk away from. Failures are swallowed because this
        is a teardown path.
        """
        for step in (lambda: self.set_output(False),
                     lambda: self._write(LOCAL),
                     self._link.close):
            try:
                step()
            except Exception:
                pass

    # -- commands ------------------------------------------------------
    def read_settings(self) -> dict:
        return {key: self._ask_value(header + "?", kind)
                for key, header, kind in SETTINGS}

    def apply(self, wanted: dict):
        """Write the settings in ``wanted`` that differ from what is held.

        Every value is checked against the rating before anything is sent. The
        writes are then ordered so that each setpoint stays under its
        protection value at every step: when a protection value rises it goes
        first, and when it falls the setpoint goes first. Either way the supply
        never sees a pair it would refuse on the way to one it would accept.

        The settings are read back afterwards. A value the supply holds
        differently from what was sent is an error, because a refusal is not
        always reported: some are a silent clamp.
        """
        wanted = self._checked(wanted)
        keys = []
        for setpoint, limit in PAIRS:
            raising = wanted[limit] >= self.settings[limit]
            keys += (limit, setpoint) if raising else (setpoint, limit)
        keys += ("ovp_on", "ocp_on")
        try:
            for key in keys:
                if not _same(wanted[key], self.settings[key]):
                    self._write(_format(key, wanted[key]))
        except SupplyError:
            # Refused part-way: the writes before it stuck, so the card has to
            # show what the supply holds now, not what it held before SET.
            self.settings = self.read_settings()
            raise
        held = self.read_settings()
        self.settings = {key: wanted[key] if _same(wanted[key], held[key])
                         else held[key] for key in held}
        for key, _header, _kind in SETTINGS:
            if not _same(wanted[key], held[key]):
                raise SupplyError(f"the supply holds {_format(key, held[key])} "
                                  f"after {_format(key, wanted[key])}")

    def set_output(self, on: bool):
        self._write(f"{OUTPUT} {'ON' if on else 'OFF'}")

    def clear_trips(self):
        """Reset the protection latches. The output stays off."""
        for command in CLEAR:
            self._write(command)

    def poll(self) -> dict:
        """What the supply is doing now.

        An answer that does not parse is a fumble and comes back as None. No
        answer at all is the link going, and raises -- see
        :meth:`gui.eload.protocol.ScpiDialect.measure`, which this follows.
        """
        fields = self._ask(MEASURE).split(",")
        values = [_number(text) for text in fields]
        if len(values) != 3:
            values = [None] * 3
        reading = dict(zip(("voltage", "current", "power"), values))
        regulation = self._ask(REGULATION).upper()
        trips = [name for name, query in TRIPPED if _flag(self._ask(query))]
        bits = _number(self._ask(QUESTIONABLE))
        if bits is not None:
            trips += [name for bit, name in FAULT_BITS
                      if int(bits) >> bit & 1 and name not in trips]
        return {"reading": reading,
                "output": _flag(self._ask(OUTPUT + "?")),
                "regulation": regulation if regulation in ("CV", "CC") else None,
                "trips": trips}

    # -- the wire ------------------------------------------------------
    def _checked(self, wanted: dict) -> dict:
        """``wanted`` as numbers and booleans, every one inside the rating."""
        if set(wanted) != set(KINDS):
            raise SupplyError("SET needs " + ", ".join(KINDS))
        out = {}
        for key, kind in KINDS.items():
            value = wanted[key]
            if kind is bool:
                if not isinstance(value, bool):
                    raise SupplyError(f"{key} must be on or off")
                out[key] = value
                continue
            value = round(float(value), 3)
            low, high = self.rating.span(key)
            if not low <= value <= high:
                raise SupplyError(f"{_format(key, value)} is outside the "
                                  f"{self.rating.model}'s range, {low:g} to "
                                  f"{high:g}")
            out[key] = value
        return out

    def _write(self, line: str):
        self._link.write((line + "\n").encode("ascii"))
        if self.checks_errors:
            reply = self._ask(ERROR_QUERY)
            if not reply:
                raise SupplyError(f"no reply after {line}")
            if _error_code(reply) != 0:
                raise SupplyError(f"the supply refused {line}: {reply}")
        else:
            time.sleep(GAP_S)

    def _ask(self, line: str) -> str:
        """Send a question and return its answer. Silence raises."""
        self._link.write((line + "\n").encode("ascii"))
        reply = self._link.read().decode("ascii", "replace").strip()
        if not reply:
            raise SupplyError(f"no reply to {line}")
        return reply

    def _ask_value(self, line: str, kind):
        reply = self._ask(line)
        value = _flag(reply) if kind is bool else _number(reply)
        if value is None:
            raise SupplyError(f"unreadable reply to {line}: {reply}")
        return value

    def _drain_errors(self) -> bool:
        """Empty the error queue, and report whether there is one to check.

        Stale faults are cleared so the first thing this GUI sends is not
        blamed for what the previous user left behind.
        """
        for _ in range(ERROR_DRAIN):
            try:
                reply = self._ask(ERROR_QUERY)
            except SupplyError:
                return False          # no queue; nothing to check against
            code = _error_code(reply)
            if code is None:
                return False
            if code == 0:
                return True
        return True


# ----------------------------------------------------------------------
def _format(key, value) -> str:
    """One setting as the command that writes it."""
    if KINDS[key] is bool:
        return f"{_HEADERS[key]} {'ON' if value else 'OFF'}"
    return f"{_HEADERS[key]} {value:.3f}"


def _same(a, b) -> bool:
    """Whether a value read back is the one written.

    The manual gives replies as four significant figures (``2.400e+01``), so
    24.002 V can come back as 24.00. The tolerance is that rounding, plus the
    supply's own 1 mV / 1 mA step.
    """
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    return abs(a - b) <= max(0.001, 5e-4 * abs(a)) + 1e-9


def _number(text: str):
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _flag(text: str):
    return {"1": True, "ON": True, "0": False, "OFF": False}.get(
        text.strip().upper())


def _error_code(reply: str):
    try:
        return int(reply.split(",")[0].strip())
    except (ValueError, IndexError):
        return None
