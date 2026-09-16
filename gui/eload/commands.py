"""What the load can be asked for: its four modes, and what it is rated at.

One table per thing that has to be said twice. A mode is a name in the pill, a
unit on the spin box, a keyword in a SCPI line, a code in a binary frame and a
setpoint register -- five spellings of one idea, and keeping them in a single
row is what stops the pill saying CP while the wire says constant voltage.

The ratings are the plate on the front of the instrument, not a guess taken
from the value the GUI happens to allow. They bound the spin box, so a number
the load would refuse cannot be typed in the first place: there is no reply to
a refused setpoint worth showing an operator that "240 A max" would not have
said first.
"""
from dataclasses import dataclass
from enum import Enum


@dataclass(frozen=True)
class Rating:
    """The four spans one instrument works within, in volts, amps, watts, ohms.

    ``resistance`` is a pair because a load's lower resistance limit is not
    zero and never can be: it is a controlled current sink, and at zero ohms
    there is nothing left to control.
    """
    voltage: float
    current: float
    power: float
    resistance: tuple


#: The IT8514B on the bench: 120 V, 240 A, 1200 W.
#:
#: Taken from ITECH's published figures for the model rather than measured, and
#: worth a glance at the instrument's own plate before a session that goes
#: anywhere near a limit -- the "B" and "C" variants of this frame differ, and
#: the C is a 500 V part. Correcting a number here corrects every spin box,
#: because nothing downstream carries its own copy.
IT8514B = Rating(voltage=120.0, current=240.0, power=1200.0,
                 resistance=(0.05, 7500.0))


class LoadMode(Enum):
    """The four regulation modes, each holding one quantity steady.

    The value of each member is the SCPI function keyword, because that is the
    spelling with no shorter form: ``CC`` is the panel's word and ``0`` is the
    frame's byte, but ``CURR`` is what the instrument's own parser reads.
    """
    CC = "CURR"
    CV = "VOLT"
    CP = "POW"
    CR = "RES"

    @property
    def unit(self) -> str:
        return _MODES[self].unit

    @property
    def label(self) -> str:
        return _MODES[self].label

    @property
    def code(self) -> int:
        """The mode's number in a binary ``SET_MODE`` frame."""
        return _MODES[self].code

    @property
    def decimals(self) -> int:
        return _MODES[self].decimals

    def span(self, rating: Rating = IT8514B) -> tuple:
        """``(low, high)`` this mode's setpoint may take on one instrument.

        Three of the four start at zero -- no current, no volts, no watts are
        all things a load can be asked for. Resistance does not, which is why
        the rating carries a pair for it and single numbers for the rest.
        """
        if self is LoadMode.CR:
            return rating.resistance
        return (0.0, getattr(rating, _MODES[self].rating_field))

    def step(self, rating: Rating = IT8514B) -> float:
        """A sensible nudge for the spin box: a thousandth of the full span."""
        low, high = self.span(rating)
        return max(10.0 ** -self.decimals, round((high - low) / 1000.0, 3))


@dataclass(frozen=True)
class _Mode:
    label: str
    unit: str
    code: int
    rating_field: str
    decimals: int


#: Mode -> everything about it that is not its SCPI keyword.
#:
#: ``code`` is ITECH's own numbering and is not alphabetical or otherwise
#: derivable: constant power is 2 and constant resistance is 3, with the two
#: current-and-voltage modes below them. The order the pill shows is a separate
#: decision, made in :data:`MODE_ORDER`.
#:
#: The decimals are what the front panel shows, so a value typed here and a
#: value read off the instrument are the same number of digits. Milliamp
#: resolution on a 240 A part would be three digits of noise.
_MODES = {
    LoadMode.CC: _Mode("CC", "A", 0, "current", 3),
    LoadMode.CV: _Mode("CV", "V", 1, "voltage", 3),
    LoadMode.CP: _Mode("CP", "W", 2, "power", 2),
    LoadMode.CR: _Mode("CR", "Ω", 3, "resistance", 3),
}

#: The order the pill lays the modes out in, which is the order the request
#: named them: the two the converter is normally tested against first, then the
#: two that clamp it.
MODE_ORDER = (LoadMode.CC, LoadMode.CR, LoadMode.CP, LoadMode.CV)

#: Mode -> the sentence the hint panel shows for it.
MODE_HINTS = {
    LoadMode.CC: "Constant current. The load draws the set amps whatever the "
                 "converter's bus does, so the bus voltage is free to sag.",
    LoadMode.CR: "Constant resistance. Current follows the bus voltage through "
                 "Ohm's law, which is the closest of the four to a real "
                 "resistive load.",
    LoadMode.CP: "Constant power. Current rises as the bus falls, so a "
                 "drooping bus is loaded harder rather than less -- the "
                 "harshest of the four on a converter near its limit.",
    LoadMode.CV: "Constant voltage. The load sinks whatever current holds the "
                 "bus at the set volts, which makes it a clamp rather than a "
                 "load.",
}

#: What a measurement carries, in the order the card shows it.
MEASURED = ("voltage", "current", "power")

#: Unit for each measured quantity.
MEASURED_UNITS = {"voltage": "V", "current": "A", "power": "W"}
