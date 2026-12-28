"""@brief Canned electronic-load test profiles (`STEP`, `PULSES`, placeholder `US06`).
@ingroup eload

Each preset is a sequence of `LoadStep(seconds, mode, value)` entries played by
`gui.eload.controller.LoadController`. `STEP` and `PULSES` are bench-ready
transient tests; `US06` is flagged `provisional=True` as a stand-in until a
pack-scaled current profile is defined.
"""
from dataclasses import dataclass

from gui.eload.commands import LoadMode


@dataclass(frozen=True)
class LoadStep:
    """Hold one setpoint for `seconds` (mode travels per step so profiles can cross modes)."""
    seconds: float
    mode: LoadMode
    value: float


@dataclass(frozen=True)
class Preset:
    """One named profile, and whether it is the real thing yet."""
    name: str
    summary: str
    steps: tuple
    provisional: bool = False

    @property
    def duration(self) -> float:
        return sum(step.seconds for step in self.steps)

    def describe(self) -> str:
        """The sentence the card shows under the picker."""
        head = f"{self.summary}\n{len(self.steps)} steps, {self.duration:.1f} s total."
        if self.provisional:
            head += ("\n\nPLACEHOLDER. The real profile has not been defined "
                     "yet -- this runs a stand-in, not the standard cycle.")
        return head


def _pulse_train(count, high, low, high_s, low_s, mode=LoadMode.CC) -> tuple:
    """Generate `count` pulses from `low` to `high`, starting and ending at `low`."""
    steps = [LoadStep(low_s, mode, low)]
    for _ in range(count):
        steps.append(LoadStep(high_s, mode, high))
        steps.append(LoadStep(low_s, mode, low))
    return tuple(steps)


## Single large load step and release for bus-voltage transient testing.
STEP = Preset(
    name="STEP",
    summary="One large load step and its release.",
    steps=(
        LoadStep(3.0, LoadMode.CC, 1.0),
        LoadStep(5.0, LoadMode.CC, 10.0),
        LoadStep(3.0, LoadMode.CC, 1.0),
    ),
)

## Ten 0.5 s pulses testing sustained supercapacitor peak-shaving.
PULSES = Preset(
    name="PULSES",
    summary="Ten 0.5 s pulses on a light baseline.",
    steps=_pulse_train(count=10, high=12.0, low=1.0, high_s=0.5, low_s=1.0),
)

## Placeholder drive-cycle profile (`provisional=True`).
US06 = Preset(
    name="US06",
    summary="Aggressive drive cycle, as a battery-current profile.",
    steps=(
        LoadStep(10.0, LoadMode.CC, 2.0),
        LoadStep(6.0, LoadMode.CC, 14.0),
        LoadStep(8.0, LoadMode.CC, 6.0),
        LoadStep(4.0, LoadMode.CC, 18.0),
        LoadStep(12.0, LoadMode.CC, 3.0),
    ),
    provisional=True,
)

## Presets in UI selector order.
PRESETS = (STEP, PULSES, US06)

## Lookup table keyed by preset name.
BY_NAME = {preset.name: preset for preset in PRESETS}
