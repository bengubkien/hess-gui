"""Canned load profiles: a sequence of setpoints, each held for a while.

A preset is a list of ``(seconds, mode, value)`` and nothing more, which is
what keeps the runner in :mod:`gui.eload.controller` short: one thing to do on
a tick, which is write the next setpoint.

PROVISIONAL. The real set of profiles has not been decided, so what is below is
the shape rather than the content. STEP and PULSES are real tests, fully
described by their own parameters, with ordinary bench values for a 24 V bus
that are meant to be edited. US06 is not: it is an EPA drive cycle given as
vehicle speed against time, and turning that into a battery current needs a
vehicle, a drivetrain and a pack this file has no business inventing. Its entry
is a flagged stand-in, so the card can offer it without the GUI claiming to run
a standard test.

Nothing here reaches the instrument until LOAD is pressed, and the runner stops
on the first write that fails.
"""
from dataclasses import dataclass

from gui.eload.commands import LoadMode


@dataclass(frozen=True)
class LoadStep:
    """Hold one setpoint for ``seconds``.

    The mode travels with the step rather than with the preset so a profile
    *can* cross modes -- a CC pulse train on a CR baseline is a real test.
    Expect a visible glitch at each crossing: the instrument re-arms its loop.
    """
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
    """``count`` pulses from ``low`` to ``high``, starting and ending low.

    Generated rather than typed out: the interesting part of a pulse train is
    its four numbers, and a table of forty rows hides them.
    """
    steps = [LoadStep(low_s, mode, low)]
    for _ in range(count):
        steps.append(LoadStep(high_s, mode, high))
        steps.append(LoadStep(low_s, mode, low))
    return tuple(steps)


#: The classic transient test: sit at a light load until the bus has settled,
#: take a large step, hold it long enough for the outer loop to recover, then
#: release it and watch the overshoot on the way back.
STEP = Preset(
    name="STEP",
    summary="One large load step and its release.",
    steps=(
        LoadStep(3.0, LoadMode.CC, 1.0),
        LoadStep(5.0, LoadMode.CC, 10.0),
        LoadStep(3.0, LoadMode.CC, 1.0),
    ),
)

#: Short pulses at a repetition rate the outer loop cannot follow. Where STEP
#: asks what the controller does once, this asks what it does repeatedly --
#: whether the supercapacitor is still doing the work by the tenth pulse, or
#: the battery has been left holding it.
PULSES = Preset(
    name="PULSES",
    summary="Ten 0.5 s pulses on a light baseline.",
    steps=_pulse_train(count=10, high=12.0, low=1.0, high_s=0.5, low_s=1.0),
)

#: The EPA US06 supplemental cycle. Not this. See the module docstring.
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

#: The order the picker lists them in: simplest test first.
PRESETS = (STEP, PULSES, US06)

#: By name, for anything that stores a choice rather than an index.
BY_NAME = {preset.name: preset for preset in PRESETS}
