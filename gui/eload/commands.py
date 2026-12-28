"""@brief Electronic load regulation modes and IT8514B hardware ratings.
@ingroup eload

Keeps each mode's display label, unit, SCPI keyword, binary code, and rating
span in one place so UI limits and wire encodings cannot drift. Ratings match
the instrument nameplate and bound UI number inputs before anything reaches the
wire.
"""
from dataclasses import dataclass
from enum import Enum


@dataclass(frozen=True)
class Rating:
    """Instrument operating spans in volts, amps, watts, and ohms.

    `resistance` is a `(min, max)` pair because an electronic load is a
    controlled current sink and cannot regulate down to 0 ohm.
    """
    voltage: float
    current: float
    power: float
    resistance: tuple


## Published nameplate ratings for the ITECH IT8514B (120 V, 240 A, 1200 W).
IT8514B = Rating(voltage=120.0, current=240.0, power=1200.0,
                 resistance=(0.05, 7500.0))


class LoadMode(Enum):
    """Regulation modes whose values carry the canonical SCPI function keyword."""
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
        """Mode byte used in a binary `SET_MODE` frame."""
        return _MODES[self].code

    @property
    def decimals(self) -> int:
        return _MODES[self].decimals

    def span(self, rating: Rating = IT8514B) -> tuple:
        """Return `(low, high)` setpoint bounds for this mode on `rating`."""
        if self is LoadMode.CR:
            return rating.resistance
        return (0.0, getattr(rating, _MODES[self].rating_field))

    def step(self, rating: Rating = IT8514B) -> float:
        """Default number-input step size (one thousandth of full span)."""
        low, high = self.span(rating)
        return max(10.0 ** -self.decimals, round((high - low) / 1000.0, 3))


@dataclass(frozen=True)
class _Mode:
    label: str
    unit: str
    code: int
    rating_field: str
    decimals: int


# Mode -> UI metadata and ITECH binary code (CC=0, CV=1, CP=2, CR=3).
# Decimals match the front-panel display resolution.
_MODES = {
    LoadMode.CC: _Mode("CC", "A", 0, "current", 3),
    LoadMode.CV: _Mode("CV", "V", 1, "voltage", 3),
    LoadMode.CP: _Mode("CP", "W", 2, "power", 2),
    LoadMode.CR: _Mode("CR", "Ω", 3, "resistance", 3),
}

## Display order in the mode selector pill (CC/CR first, then CP/CV).
MODE_ORDER = (LoadMode.CC, LoadMode.CR, LoadMode.CP, LoadMode.CV)

## Short tooltip description for each mode.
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
