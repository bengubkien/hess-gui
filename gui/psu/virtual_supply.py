"""@brief Synthetic UNI-T UDP5080-60 supply for hardware-free operation and tests.
@ingroup psu

Parses SCPI commands independently of `gui.psu.protocol`'s command table,
enforces the 95% setpoint-to-protection margin via `:SYST:ERR?`, and drives a
noiseless 8 ohm resistor load so CV/CC transitions are deterministic.
"""
from collections import deque

VIRTUAL_SUPPLY_ID = "__virtual_supply__"
VIRTUAL_SUPPLY_LABEL = "Virtual supply"

IDENTITY = "Unitrend,UDP5080-60,VIRTUAL,1.02.0822"

## Fixed output load resistance (ohm) determining CV vs CC operation.
LOAD_R = 8.0

## Instrument hard limits (105% of nominal rating).
LIMITS = {"VOLT": 84.0, "CURR": 63.0, "VOLT:PROT": 84.0, "CURR:PROT": 63.0}

## Maximum allowed ratio of setpoint to protection threshold (95%).
MARGIN = 0.95

## Questionable-status bit positions driven by this simulator.
BIT_CV, BIT_CC, BIT_OVP, BIT_OCP = 0, 1, 9, 10


def _sci(value: float) -> str:
    """Format a number in 4-sig-fig manual notation (e.g. `2.400e+001`)."""
    mantissa, exponent = f"{value:.3e}".split("e")
    return f"{mantissa}e{int(exponent):+04d}"


class VirtualSupplyLink:
    """In-memory USBTMC-like link emulating a UDP5080-60 supply."""

    def __init__(self):
        self.is_open = True
        ## Remote-control latch; in local mode writes are silently ignored.
        self.remote = False
        self.output = False
        self.values = {"VOLT": 12.0, "CURR": 2.0,
                       "VOLT:PROT": 84.0, "CURR:PROT": 63.0}
        self.enabled = {"VOLT:PROT": True, "CURR:PROT": False}
        ## Latched protection trips (`"VOLT:PROT"` and/or `"CURR:PROT"`).
        self.tripped = set()
        ## Extra questionable-status fault bitmask injectable by tests.
        self.faults = 0
        self.errors = deque()
        self.history = []
        self._out = deque()

    # -- the link surface ----------------------------------------------
    def write(self, data: bytes):
        if not self.is_open:
            raise OSError("write to a closed virtual supply")
        for line in data.decode("ascii", "replace").splitlines():
            if line.strip():
                self._answer(line.strip())

    def read(self) -> bytes:
        return self._out.popleft() if self._out else b""

    def close(self):
        self.is_open = False

    # -- what the supply is doing --------------------------------------
    def trip(self, which: str = "VOLT:PROT"):
        """What a real trip does: latch the protection and drop the output."""
        self.tripped.add(which)
        self.output = False

    def operating_point(self) -> tuple:
        """(volts, amps, "CV" or "CC") at the terminals."""
        if not self.output:
            return 0.0, 0.0, "CV"
        volts, limit = self.values["VOLT"], self.values["CURR"]
        if volts / LOAD_R <= limit:
            return volts, volts / LOAD_R, "CV"
        return limit * LOAD_R, limit, "CC"

    # -- SCPI ----------------------------------------------------------
    def _reply(self, text: str):
        self._out.append((text + "\n").encode("ascii"))

    def _fault(self, code: int, text: str):
        self.errors.append(f'{code},"{text}"')

    def _answer(self, line: str):
        self.history.append(line)
        head, _, argument = line.partition(" ")
        head = head.upper().lstrip(":")
        if head.startswith("SOUR:"):
            head = head[len("SOUR:"):]
        argument = argument.strip().upper()

        if head == "*IDN?":
            self._reply(IDENTITY)
        elif head == "SYST:ERR?":
            self._reply(self.errors.popleft() if self.errors
                        else '0,"No error"')
        elif head in ("SYST:REM", "SYST:LOC"):
            self.remote = head == "SYST:REM"
        elif head == "MEAS:ALL?":
            volts, amps, _mode = self.operating_point()
            self._reply(f"{_sci(volts)},{_sci(amps)},{_sci(volts * amps)}")
        elif head == "OUTP:CVCC?":
            self._reply(self.operating_point()[2])
        elif head == "OUTP?":
            self._reply("ON" if self.output else "OFF")
        elif head == "OUTP":
            self._set_output(argument in ("ON", "1"))
        elif head in ("VOLT:PROT:TRIP?", "CURR:PROT:TRIP?"):
            self._reply("1" if head.rsplit(":", 1)[0] in self.tripped else "0")
        elif head in ("VOLT:PROT:CLE", "CURR:PROT:CLE"):
            if self.remote:
                self.tripped.discard(head.rsplit(":", 1)[0])
        elif head == "STAT:QUES:COND?":
            self._reply(str(self._questionable()))
        elif head in ("VOLT:PROT:STAT?", "CURR:PROT:STAT?"):
            self._reply("1" if self.enabled[head[:-len(":STAT?")]] else "0")
        elif head in ("VOLT:PROT:STAT", "CURR:PROT:STAT"):
            if argument not in ("ON", "OFF", "1", "0"):
                self._fault(-224, "Illegal parameter value")
            elif self.remote:
                self.enabled[head[:-len(":STAT")]] = argument in ("ON", "1")
        elif head.endswith("?") and head[:-1] in self.values:
            self._reply(_sci(self.values[head[:-1]]))
        elif head in self.values:
            self._set_value(head, argument)
        else:
            self._fault(-113, "Undefined header")

    def _set_output(self, on: bool):
        if on and self.tripped:
            self._fault(-221, "Settings conflict; protection tripped")
        elif self.remote:
            self.output = on

    def _set_value(self, key: str, argument: str):
        try:
            value = float(argument)
        except ValueError:
            self._fault(-104, "Data type error")
            return
        if not 0.0 <= value <= LIMITS[key]:
            self._fault(-222, "Data out of range")
            return
        setpoint = "VOLT" if key.startswith("VOLT") else "CURR"
        proposed = {**self.values, key: value}
        if proposed[setpoint] > MARGIN * proposed[setpoint + ":PROT"] + 1e-9:
            self._fault(-221, "Settings conflict; setpoint above 95% of "
                        "protection")
            return
        if self.remote:
            self.values[key] = value

    def _questionable(self) -> int:
        bits = self.faults
        if self.output:
            bits |= 1 << (BIT_CV if self.operating_point()[2] == "CV"
                          else BIT_CC)
        if "VOLT:PROT" in self.tripped:
            bits |= 1 << BIT_OVP
        if "CURR:PROT" in self.tripped:
            bits |= 1 << BIT_OCP
        return bits
