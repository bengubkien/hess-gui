"""Everything the load card does that is not drawing: the link, and the timers.

Apart from the panels so the two cards -- connection on the left, control on
the right -- talk to one object rather than to each other. Neither knows the
other exists; both watch this.

Two things run on timers: the measurement poll, which is the only traffic on
the wire when nothing is being asked and which stops the moment the link drops,
and the preset runner, which writes one setpoint per step. Nothing else -- the
mode and the setpoint are never re-sent, because the load holds what it was
given and restating it would be writing to a power instrument for no reason.
"""
from PyQt6.QtCore import QObject, QTimer, pyqtSignal
from serial import SerialException

from gui.eload.commands import LoadMode
from gui.eload.protocol import ElectronicLoad, LoadError
from gui.eload.virtual_load import VIRTUAL_LOAD_ID, VirtualLoadPort
from gui.serial_protocol.ports import device_path

#: How often the card asks the load what it is measuring. Twice a second: fast
#: enough to see a preset step land, slow enough that at 9600 baud the poll
#: uses a small fraction of the link and the round trip it costs the GUI thread
#: is not something an operator can feel while typing.
POLL_MS = 500

#: Consecutive failed polls before the link is declared gone. Three rather than
#: one: USB-over-IP drops a transaction now and then without the device having
#: gone anywhere. Three missed polls is a second and a half of silence.
POLL_FAILURES = 3


class LoadController(QObject):
    """Owns the link to the load and the timers that talk to it."""

    #: True when there is a load on the other end, False when there is not.
    link_changed = pyqtSignal(bool)
    #: The last reading: ``{"voltage": v, "current": i, "power": p}``, with a
    #: None for any quantity the instrument fumbled.
    measured = pyqtSignal(dict)
    #: Whether the input is armed.
    input_changed = pyqtSignal(bool)
    #: Something to put in the window's status bar: text, and a level the
    #: status label already knows how to colour.
    status = pyqtSignal(str, str)
    #: Which step of a running preset is on, and how many there are. Step -1
    #: means no preset is running.
    preset_step = pyqtSignal(int, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.load = None
        self._poll_failures = 0
        self._preset = None
        self._step_index = -1

        self._poll = QTimer(self)
        self._poll.setInterval(POLL_MS)
        self._poll.timeout.connect(self._read_measurement)

        # Single-shot and rescheduled per step, because the steps are not the
        # same length. A repeating timer would need the shortest step as its
        # interval plus a counter on top.
        self._step_timer = QTimer(self)
        self._step_timer.setSingleShot(True)
        self._step_timer.timeout.connect(self._advance_preset)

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
                self.load = ElectronicLoad.open(device_path(port_name),
                                                baudrate)
        except (LoadError, SerialException, OSError, ValueError) as exc:
            self.load = None
            self.status.emit(f"Electronic load: {exc}", "error")
            self.link_changed.emit(False)
            return False

        self._poll_failures = 0
        self._poll.start()
        self.status.emit(f"Electronic load ready: {self.load.identity}",
                         "success")
        self.link_changed.emit(True)
        self.input_changed.emit(self.load.input_on)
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
        self._poll.stop()
        if self.load is not None:
            self.load.close()
            self.load = None
        self._poll_failures = 0
        if not had_load:
            # Nothing was open, so nothing was disconnected. This is called
            # on window close and ahead of every connect, so saying otherwise
            # would report an event that did not happen.
            return
        self.input_changed.emit(False)
        self.link_changed.emit(False)
        self.status.emit("Electronic load disconnected", "info")

    # -- writing -------------------------------------------------------
    def _guard(self, action, what: str) -> bool:
        """Run one instrument write, and say so in the status bar if it failed.

        Every write goes through here so that a load which has stopped
        answering looks the same whichever command found out. A refused command
        does not drop the link -- the instrument is plainly there -- but a
        timeout or a closed port does.
        """
        if not self.connected:
            self.status.emit(f"No electronic load connected: {what} not sent",
                             "error")
            return False
        try:
            action()
        except LoadError as exc:
            self.status.emit(f"Electronic load: {exc}", "error")
            return False
        except (SerialException, OSError) as exc:
            self.status.emit(f"Electronic load link lost: {exc}", "error")
            self.disconnect_load()
            return False
        return True

    def apply(self, mode: LoadMode, value: float) -> bool:
        """Select a mode and write its setpoint. What LOAD does in MANUAL."""
        if not self._guard(lambda: self.load.apply(mode, value),
                           "setpoint"):
            return False
        self.status.emit(
            f"Electronic load set to {value:g} {mode.unit} ({mode.label})",
            "success")
        return True

    def set_input(self, on: bool) -> bool:
        """Arm or open the input.

        Kept out of :meth:`apply` on purpose. Writing a setpoint and starting
        to draw current are two decisions, and a typo in a spin box should not
        be able to make the second one.
        """
        if not self._guard(lambda: self.load.set_input(on), "input state"):
            return False
        self.input_changed.emit(self.load.input_on)
        self.status.emit(
            "Electronic load input ON" if on else "Electronic load input off",
            "success" if on else "info")
        return True

    # -- measurement ---------------------------------------------------
    def _read_measurement(self):
        """One poll. Drops the link after POLL_FAILURES silent ones."""
        if not self.connected:
            self._poll.stop()
            return
        try:
            reading = self.load.measure()
        except (LoadError, SerialException, OSError):
            self._poll_failures += 1
            if self._poll_failures >= POLL_FAILURES:
                self.status.emit(
                    "Electronic load stopped answering", "error")
                self.disconnect_load()
            return
        self._poll_failures = 0
        self.measured.emit(reading)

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
            self.status.emit("No electronic load connected: preset not started",
                             "error")
            return False
        if not preset.steps:
            self.status.emit(f"{preset.name} has no steps", "error")
            return False

        self.stop_preset(quiet=True)
        self._preset = preset
        self._step_index = -1
        if not self.input_on:
            self.status.emit(
                f"{preset.name} running with the input open: nothing is being "
                "drawn until INPUT is on", "info")
        else:
            self.status.emit(f"{preset.name} running", "success")
        self._advance_preset()
        return bool(self._preset)

    def _advance_preset(self):
        """Write the next step, and book the one after it.

        The timer is set from the step just written, not the one coming: a
        step's duration is how long it is *held*, so the clock starts when its
        setpoint lands.
        """
        if self._preset is None:
            return
        self._step_index += 1
        if self._step_index >= len(self._preset.steps):
            name = self._preset.name
            self._finish_preset()
            self.status.emit(f"{name} finished", "success")
            return

        step = self._preset.steps[self._step_index]
        if not self._guard(lambda: self.load.apply(step.mode, step.value),
                           "preset step"):
            name = self._preset.name if self._preset else "Preset"
            self._finish_preset()
            self.status.emit(f"{name} stopped: the load refused a step",
                             "error")
            return

        self.preset_step.emit(self._step_index, len(self._preset.steps))
        self._step_timer.start(max(1, int(step.seconds * 1000)))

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
            self.status.emit(f"{name} stopped", "info")

    def _finish_preset(self):
        self._step_timer.stop()
        self._preset = None
        self._step_index = -1
        self.preset_step.emit(-1, 0)
