"""@brief Linux USBTMC transport and SCPI driver for the UNI-T UDP5080-60 supply.
@ingroup psu

Communicates over Linux's kernel `usbtmc` class driver (`/dev/usbtmcN`) using
only the Python standard library; on Windows only `VirtualSupplyLink` is
available. SCPI mnemonics are centralized in the command table below so manual
discrepancies can be fixed in one place.

Because the supply rejects any setpoint above 95% of its protection threshold,
`PowerSupply.apply()` orders each `(setpoint, limit)` pair safely before
reading settings back:

@verbatim
  Protection rising  (new_limit >= held_limit):  write limit    --> write setpoint
  Protection falling (new_limit <  held_limit):  write setpoint --> write limit
  Then write OVP/OCP enables and verify readback against held values.
@endverbatim
"""
import math
import os
import struct
import time
from dataclasses import dataclass
from pathlib import Path

## Read timeout in seconds applied via `USBTMC_IOCTL_SET_TIMEOUT`.
TIMEOUT_S = 1.0

## Fallback inter-command delay when the instrument lacks `:SYST:ERR?`.
GAP_S = 0.02

## Maximum single USBTMC reply read buffer size in bytes.
READ_SIZE = 4096

# USBTMC_IOCTL_SET_TIMEOUT (_IOW('[', 10, __u32)) overrides the 5 s kernel default.
_SET_TIMEOUT = 0x40045B0A
# USBTMC_IOCTL_CLEAR (_IO('[', 2)) flushes stale input/output queues after a timeout.
_CLEAR = 0x5B02

## Device and sysfs roots scanned by `devices()`.
DEV = Path("/dev")
SYSFS = Path("/sys/class/usbmisc")


class SupplyError(Exception):
    """The supply refused a command, or did not answer one."""


@dataclass(frozen=True)
class Rating:
    """Operating and protection limits (105% rated max for `ovp`/`ocp`)."""
    model: str
    voltage: float
    current: float
    power: float
    ovp: float
    ocp: float

    def span(self, key) -> tuple:
        """Return `(0.0, max)` for one numeric setting key."""
        return (0.0, getattr(self, key))


## Nameplate ratings for the UNI-T UDP5080-60, matched by the 2nd `*IDN?` field.
UDP5080_60 = Rating("UDP5080-60", voltage=80.0, current=60.0, power=1200.0,
                    ovp=84.0, ocp=63.0)
RATINGS = {UDP5080_60.model: UDP5080_60}

# -- the command table -------------------------------------------------
IDENTIFY = "*IDN?"
## Error-queue query (`0,"No error"` when empty); SCPI writes are otherwise silent.
ERROR_QUERY = ":SYST:ERR?"
## Maximum stale faults cleared at connect.
ERROR_DRAIN = 8
REMOTE = ":SYST:REM"
LOCAL = ":SYST:LOC"
OUTPUT = ":OUTP"
## Comma-separated `voltage,current,power` query.
MEASURE = ":MEAS:ALL?"
## Active regulation mode query (`CV` or `CC`).
REGULATION = ":OUTP:CVCC?"
## Protection trip queries and latch-clear commands.
TRIPPED = (("OVP", ":VOLT:PROT:TRIP?"), ("OCP", ":CURR:PROT:TRIP?"))
CLEAR = (":VOLT:PROT:CLE", ":CURR:PROT:CLE")
## Questionable-status condition register query.
QUESTIONABLE = ":STAT:QUES:COND?"

## Settings managed by `SET`: `(key, scpi_header, python_type)`.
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

## `(setpoint, protection)` pairs subject to the 95% write-ordering constraint.
PAIRS = (("voltage", "ovp"), ("current", "ocp"))

## Questionable-status fault bit positions (`0`/`1` are CV/CC; `12`/`13` are cal info).
FAULT_BITS = ((4, "OTP"), (7, "OPP"), (9, "OVP"), (10, "OCP"),
              (11, "front-panel OCP"), (2, "fan fault"), (8, "sense fault"),
              (5, "PFC overheating"), (6, "MOSFET overheating"))


# ----------------------------------------------------------------------
# the link
# ----------------------------------------------------------------------
class UsbtmcLink:
    """Open Linux `/dev/usbtmcN` file descriptor with timeout and clear-on-stall."""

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
    """Return `(label, path)` for every USBTMC device from sysfs (no USB traffic)."""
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
    """Open link to one supply.

    `settings` caches the last confirmed readback from the instrument; live
    measurements, output state, regulation mode, and trips come from `poll()`.
    """

    def __init__(self, link, label: str):
        self._link = link
        self.label = label
        self.identity = None
        self.rating = None
        ## Whether this instrument answers `ERROR_QUERY`, detected at connect.
        self.checks_errors = False
        self.settings = {}

    # -- opening and closing -------------------------------------------
    @classmethod
    def attach(cls, link, label: str):
        """Identify the supply on `link`, take remote control, and read settings.

        Shared by `open()` and `VirtualSupplyLink` so tests exercise the real
        handshake.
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
        """Open `/dev/usbtmcN` and attach to the supply answering on it."""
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
        """Validate, write changed settings in 95%-safe order, and verify readback.

        Raises `SupplyError` if any value is out of range, refused, or silently
        clamped to a different readback value.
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
        """Query measurements, regulation mode, output state, and active trips.

        Unparseable numeric fields return `None`; silence raises `SupplyError`.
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
        """Validate and normalize `wanted` against `self.rating`."""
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
    """Compare written vs readback value allowing 4-sig-fig formatting (`2.400e+01`) + 1 mV/mA."""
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
