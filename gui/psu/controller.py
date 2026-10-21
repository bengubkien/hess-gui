"""The supply's link and its poll, apart from anything that draws.

One thing runs on a timer: the poll, which asks for the output state, the
readings and any tripped protection twice a second, and stops the moment the
link drops. Settings are never re-sent: the supply holds what it was given.

Every method runs on the bench's event-loop thread (see :mod:`gui.bench`),
which is also where the timer fires, so nothing here needs a lock.
"""
from gui.psu.protocol import PowerSupply, SupplyError
from gui.psu.virtual_supply import (VIRTUAL_SUPPLY_ID, VIRTUAL_SUPPLY_LABEL,
                                    VirtualSupplyLink)

#: How often to ask the supply what it is doing, in seconds. A trip turns the
#: output off within milliseconds; this is how soon the page says so.
POLL_S = 0.5

#: Consecutive failed polls before the link is declared gone, as for the load.
POLL_FAILURES = 3


class SupplyController:
    """Owns the link to the supply and the timer that talks to it.

    loop    -- anything with ``later(seconds, fn)`` returning a handle with
               ``cancel()``; the bench's event loop
    changed -- called with no arguments whenever something below changed
    status  -- called with ``(text, level)`` for the status bar
    """

    def __init__(self, loop, changed, status):
        self._loop = loop
        self._changed = changed
        self.status = status
        self.supply = None
        #: The last poll: ``reading``, ``output``, ``regulation``, ``trips``.
        #: None with no supply, or before the first answer.
        self.state = None
        self._poll_failures = 0
        self._poll_handle = None

    # -- link ----------------------------------------------------------
    @property
    def connected(self) -> bool:
        return self.supply is not None and self.supply.is_open

    @property
    def output_on(self) -> bool:
        """The supply said its output is on."""
        return bool(self.state and self.state["output"])

    @property
    def output_live(self) -> bool:
        """The output may be on: said so, or not known. What interlocks read.

        Unknown counts as on. A supply that has not answered about its output
        has not said it is off, and FLASH and the unattended check are no place
        to give it the benefit of the doubt.
        """
        return self.connected and (self.state is None
                                   or self.state["output"] is not False)

    def connect_to(self, path: str) -> bool:
        """Open the supply at ``path``. Returns whether it answered.

        The virtual supply goes through the same greeting as a real one, so a
        test exercises the real handshake with only the wire replaced.
        """
        if self.connected:
            self.disconnect_supply()
        try:
            if path == VIRTUAL_SUPPLY_ID:
                supply = PowerSupply.attach(VirtualSupplyLink(),
                                            VIRTUAL_SUPPLY_LABEL)
            else:
                supply = PowerSupply.open(path)
        except (SupplyError, OSError, ImportError) as exc:
            # ImportError: a real device asked for on a machine without the
            # kernel driver, which is any machine but Linux.
            self.status(f"Power supply: {exc}", "error")
            self._changed()
            return False

        self.supply, self.state, self._poll_failures = supply, None, 0
        self.status(f"Power supply ready: {supply.identity}", "success")
        # Asked at once rather than in half a second: a supply left on by the
        # last session must not show OUTPUT OFF in the meantime.
        self._tick()
        self._changed()
        return True

    def disconnect_supply(self):
        """Stop the poll, turn the output off, and let the device go."""
        had_supply = self.supply is not None
        self._cancel_poll()
        if self.supply is not None:
            self.supply.close()
            self.supply = None
        self.state = None
        self._poll_failures = 0
        if had_supply:
            self.status("Power supply disconnected", "info")
            self._changed()

    # -- writing -------------------------------------------------------
    def _guard(self, action, what: str) -> bool:
        """Run one instrument write, and say so in the status bar if it failed.

        A refused command does not drop the link, but a broken device does.
        """
        if not self.connected:
            self.status(f"No power supply connected: {what} not sent", "error")
            return False
        try:
            action()
        except SupplyError as exc:
            self.status(f"Power supply: {exc}", "error")
            return False
        except OSError as exc:
            self.status(f"Power supply link lost: {exc}", "error")
            self.disconnect_supply()
            return False
        return True

    def apply(self, values: dict) -> bool:
        """Write the settings. What SET does. The output is not touched."""
        done = self._guard(lambda: self.supply.apply(values), "settings")
        # Redrawn either way: a refusal part-way leaves some writes in place,
        # and the settings were read back to show which.
        self._changed()
        if done:
            held = self.supply.settings
            self.status(f"Power supply set to {held['voltage']:g} V, "
                        f"{held['current']:g} A", "success")
        return done

    def set_output(self, on: bool) -> bool:
        """Turn the output on or off. Nothing else in the bench turns it on."""
        if not self._guard(lambda: self.supply.set_output(on), "output state"):
            return False
        if self.state is not None:
            # Recorded first, so the poll below does not report the change as
            # the supply's own doing.
            self.state = {**self.state, "output": on}
        self._poll_once()
        self.status("Power supply output ON" if on
                    else "Power supply output off",
                    "success" if on else "info")
        self._changed()
        return True

    def clear_trips(self) -> bool:
        """Reset tripped protection. The output stays off until OUTPUT."""
        if not self._guard(lambda: self.supply.clear_trips(), "clear"):
            return False
        self._poll_once()
        self.status("Power supply protection cleared. The output stays off "
                    "until OUTPUT is pressed", "info")
        self._changed()
        return True

    # -- the poll ------------------------------------------------------
    def _schedule_poll(self):
        self._poll_handle = self._loop.later(POLL_S, self._tick)

    def _cancel_poll(self):
        if self._poll_handle is not None:
            self._poll_handle.cancel()
            self._poll_handle = None

    def _tick(self):
        self._poll_handle = None
        if not self.connected:
            return
        self._poll_once()
        if self.connected:
            self._schedule_poll()

    def _poll_once(self):
        """One poll. Drops the link after POLL_FAILURES silent ones."""
        try:
            state = self.supply.poll()
        except (SupplyError, OSError):
            self._poll_failures += 1
            if self._poll_failures >= POLL_FAILURES:
                self.status("Power supply stopped answering", "error")
                self.disconnect_supply()
            return
        self._poll_failures = 0
        previous, self.state = self.state, state
        if state != previous:
            self._changed()
        if previous is None:
            return
        tripped = [name for name in state["trips"]
                   if name not in previous["trips"]]
        if tripped:
            off = "; its output is off" if state["output"] is False else ""
            self.status(f"Power supply tripped: {', '.join(tripped)}{off}",
                        "error")
        elif previous["output"] and state["output"] is False:
            self.status("Power supply turned its output off by itself",
                        "error")
