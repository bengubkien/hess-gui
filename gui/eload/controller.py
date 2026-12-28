"""@brief Electronic load link manager, measurement poller, and preset runner.
@ingroup eload

Two timers run on the bench `EventLoop` thread (`gui.bench`): the 2 Hz
measurement poll and the step-by-step preset runner. Because all methods and
timers share that single thread, no internal locking is required.
"""
from serial import SerialException

from gui.eload.protocol import ElectronicLoad, LoadError
from gui.eload.virtual_load import VIRTUAL_LOAD_ID, VirtualLoadPort

## Measurement poll period in seconds (2 Hz).
POLL_S = 0.5

## Consecutive failed polls before dropping the link (tolerates transient USB glitches).
POLL_FAILURES = 3


class LoadController:
    """Owns the load link, measurement poll, and preset step timer.

    - `loop`: timer scheduler providing `later(seconds, fn)` with `.cancel()`.
    - `changed()`: notified whenever UI-visible state changes.
    - `status(text, level)`: reports operator messages to the status bar.
    """

    def __init__(self, loop, changed, status):
        self._loop = loop
        self._changed = changed
        self.status = status
        self.load = None
        ## Latest `{"voltage", "current", "power"}` dict, or `None` when disconnected.
        self.reading = None
        self._poll_failures = 0
        self._poll_handle = None
        self._preset = None
        ## Active preset step index, or `-1` when idle.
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
        """Open a load on `port_name`, returning whether negotiation succeeded.

        The virtual load uses the exact same `ElectronicLoad.attach()` handshake
        as a real serial port.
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
        """Stop any running preset, open the input, and close the port.

        Stopping the preset first prevents a scheduled step from hitting a
        closing port; `ElectronicLoad.close()` opens the input before teardown.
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
        """Arm or open the load input (deliberately separate from `apply()`)."""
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
