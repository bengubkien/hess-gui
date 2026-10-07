"""The load's link and its two timers, apart from anything that draws.

Two things run on timers: the measurement poll, which is the only traffic on
the wire when nothing is being asked and which stops the moment the link drops,
and the preset runner, which writes one setpoint per step. Nothing else -- the
mode and the setpoint are never re-sent, because the load holds what it was
given and restating it would be writing to a power instrument for no reason.

Every method runs on the bench's event-loop thread (see :mod:`gui.bench`),
which is also where the timers fire, so nothing here needs a lock.
"""
from serial import SerialException

from gui.eload.protocol import ElectronicLoad, LoadError
from gui.eload.virtual_load import VIRTUAL_LOAD_ID, VirtualLoadPort

#: How often to ask the load what it is measuring, in seconds. Fast enough to
#: see a preset step land; at 9600 baud the poll uses a small fraction of the
#: link.
POLL_S = 0.5

#: Consecutive failed polls before the link is declared gone. Three rather than
#: one: a USB link drops a transaction now and then without the device having
#: gone anywhere. Three missed polls is a second and a half of silence.
POLL_FAILURES = 3


class LoadController:
    """Owns the link to the load and the timers that talk to it.

    loop    -- anything with ``later(seconds, fn)`` returning a handle with
               ``cancel()``; the bench's event loop
    changed -- called with no arguments whenever something below changed
    status  -- called with ``(text, level)`` for the status bar
    """

    def __init__(self, loop, changed, status):
        self._loop = loop
        self._changed = changed
        self.status = status
        self.load = None
        #: The last reading, ``{"voltage", "current", "power"}`` with None for
        #: any quantity the instrument fumbled; None with no load.
        self.reading = None
        self._poll_failures = 0
        self._poll_handle = None
        self._preset = None
        #: Index of the step being held, or -1 with no preset running.
        self.step_index = -1
        self._step_handle = None

    # -- link ----------------------------------------------------------
    @property
    def connected(self) -> bool:
        return self.load is not None and self.load.is_open

    @property
    def input_on(self) -> bool:
        return bool(self.load is not None and self.load.input_on)

    def connect_to(self, port_name: str, baudrate) -> bool:
        """Open a load on ``port_name``. Returns whether it answered.

        The synthetic device is opened through exactly the same call as a real
        one, negotiation included, so what a test exercises here is the real
        handshake with a different wire underneath it.
        """
        if self.connected:
            self.disconnect_load()
        try:
            if port_name == VIRTUAL_LOAD_ID:
                self.load = ElectronicLoad.attach(VirtualLoadPort(),
                                                  "Virtual load")
            else:
                self.load = ElectronicLoad.open(port_name, baudrate)
        except (LoadError, SerialException, OSError, ValueError) as exc:
            self.load = None
            self.status(f"Electronic load: {exc}", "error")
            self._changed()
            return False

        self._poll_failures = 0
        self._schedule_poll()
        self.status(f"Electronic load ready: {self.load.identity}", "success")
        self._changed()
        return True

    def disconnect_load(self):
        """Stop everything, open the input, and let the port go.

        In this order: stopping the preset first keeps a step from landing on a
        port being closed underneath it, and opening the input before dropping
        the link is the point of the whole method -- see
        :meth:`gui.eload.protocol.ElectronicLoad.close`.
        """
        had_load = self.load is not None
        self.stop_preset(quiet=True)
        self._cancel_poll()
        if self.load is not None:
            self.load.close()
            self.load = None
        self.reading = None
        self._poll_failures = 0
        if not had_load:
            # Nothing was open, so nothing was disconnected. This is called
            # ahead of every connect, so saying otherwise would report an event
            # that did not happen.
            return
        self.status("Electronic load disconnected", "info")
        self._changed()

    # -- writing -------------------------------------------------------
    def _guard(self, action, what: str) -> bool:
        """Run one instrument write, and say so in the status bar if it failed.

        A refused command does not drop the link -- the instrument is plainly
        there -- but a timeout or a closed port does.
        """
        if not self.connected:
            self.status(f"No electronic load connected: {what} not sent",
                        "error")
            return False
        try:
            action()
        except LoadError as exc:
            self.status(f"Electronic load: {exc}", "error")
            return False
        except (SerialException, OSError) as exc:
            self.status(f"Electronic load link lost: {exc}", "error")
            self.disconnect_load()
            return False
        return True

    def apply(self, mode, value: float) -> bool:
        """Select a mode and write its setpoint. What LOAD does in MANUAL."""
        if not self._guard(lambda: self.load.apply(mode, value), "setpoint"):
            return False
        self.status(f"Electronic load set to {value:g} {mode.unit} "
                    f"({mode.label})", "success")
        self._changed()
        return True

    def set_input(self, on: bool) -> bool:
        """Arm or open the input.

        Kept out of :meth:`apply` on purpose. Writing a setpoint and starting
        to draw current are two decisions, and a typo in a value box should not
        be able to make the second one.
        """
        if not self._guard(lambda: self.load.set_input(on), "input state"):
            return False
        self.status("Electronic load input ON" if on
                    else "Electronic load input off",
                    "success" if on else "info")
        self._changed()
        return True

    # -- measurement ---------------------------------------------------
    def _schedule_poll(self):
        self._poll_handle = self._loop.later(POLL_S, self._read_measurement)

    def _cancel_poll(self):
        if self._poll_handle is not None:
            self._poll_handle.cancel()
            self._poll_handle = None

    def _read_measurement(self):
        """One poll. Drops the link after POLL_FAILURES silent ones."""
        self._poll_handle = None
        if not self.connected:
            return
        try:
            reading = self.load.measure()
        except (LoadError, SerialException, OSError):
            self._poll_failures += 1
            if self._poll_failures >= POLL_FAILURES:
                self.status("Electronic load stopped answering", "error")
                self.disconnect_load()
                return
        else:
            self._poll_failures = 0
            if reading != self.reading:
                self.reading = reading
                self._changed()
        self._schedule_poll()

    # -- presets -------------------------------------------------------
    @property
    def running_preset(self):
        """The preset being played, or None."""
        return self._preset

    def start_preset(self, preset) -> bool:
        """Play a profile, one setpoint per step. What LOAD does in PRESET.

        The input is not armed here. A sequence of setpoints into an open input
        draws nothing, which is a reasonable dry run and the only way to watch
        a profile play before committing the converter to it. What it must not
        be is a surprise, so an unarmed input is said out loud.
        """
        if not self.connected:
            self.status("No electronic load connected: preset not started",
                        "error")
            return False
        if not preset.steps:
            self.status(f"{preset.name} has no steps", "error")
            return False

        self.stop_preset(quiet=True)
        self._preset = preset
        self.step_index = -1
        if not self.input_on:
            self.status(f"{preset.name} running with the input open: nothing "
                        "is being drawn until INPUT is on", "info")
        else:
            self.status(f"{preset.name} running", "success")
        self._advance_preset()
        return bool(self._preset)

    def _advance_preset(self):
        """Write the next step, and book the one after it.

        The timer is set from the step just written, not the one coming: a
        step's duration is how long it is *held*, so the clock starts when its
        setpoint lands.
        """
        self._step_handle = None
        if self._preset is None:
            return
        self.step_index += 1
        if self.step_index >= len(self._preset.steps):
            name = self._preset.name
            self._finish_preset()
            self.status(f"{name} finished", "success")
            return

        step = self._preset.steps[self.step_index]
        if not self._guard(lambda: self.load.apply(step.mode, step.value),
                           "preset step"):
            name = self._preset.name if self._preset else "Preset"
            self._finish_preset()
            self.status(f"{name} stopped: the load refused a step", "error")
            return

        self._changed()
        self._step_handle = self._loop.later(max(0.001, step.seconds),
                                             self._advance_preset)

    def stop_preset(self, quiet: bool = False):
        """Stop the runner where it is. The setpoint written last stays.

        Stopping does not open the input and does not wind the setpoint back
        to zero. Both would be this object deciding what a halted test leaves
        the converter looking at; INPUT is one press away, and it is the
        operator's press.
        """
        running = self._preset is not None
        name = self._preset.name if running else ""
        self._finish_preset()
        if running and not quiet:
            self.status(f"{name} stopped", "info")

    def _finish_preset(self):
        if self._step_handle is not None:
            self._step_handle.cancel()
            self._step_handle = None
        was_running = self._preset is not None
        self._preset = None
        self.step_index = -1
        if was_running:
            self._changed()
