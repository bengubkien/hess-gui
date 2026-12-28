"""@brief Single-threaded bench coordinator, instruments, and safety interlocks.
@ingroup bench

Everything the operator can do goes through `Bench.command()`, and nothing
else talks to the hardware. The web page is a pure view: it renders what
`Bench.view()` returns and posts commands back. Enforcing all interlocks on
the host that owns the instrument links ensures a stale or second browser tab
cannot bypass them.

@verbatim
  Browser(s) <-- POST /api/<cmd> ---+---> server.py (Hub)
             --- SSE /events    <---+          |
                                               v  EventLoop.call / post
                                      +------------------+
                                      |  Bench (1 thread)|
                                      +------------------+
                                       |       |        |
                      Capture thread --+       |        +-- Flasher thread
                      (port RX owner)          |            (openFPGALoader)
                             |                 |
                DE10-Lite <--+    IT8514B <----+----> UDP5080-60
                 (UART)           (RS-232)             (USBTMC)
@endverbatim

STC control-mode interlock dependency chain (register `0x00`):

@verbatim
  CROSS_SURFACE_SC (conv 2) --> CROSS_SURFACE_BAT (conv 1) --> DECOUPLING --> ADAPTIVE_SC / ADAPTIVE_BAT
        [one-way live]                [one-way live]           [PWM-locked]          [PWM-locked]
@endverbatim

- **PWM-locked** (`_LIVE_LOCKED`, architecture selector, adaptive laws):
  refused while either PWM switch (`SW[1:0]`) is closed or unknown.
- **One-way live** (`_LIVE_ONE_WAY`): may be enabled while switching, never
  disabled until the PWM switch is opened.
- **FLASH**: refused while exporting, virtual board connected, load input or
  preset active, supply output live/unknown, or any PWM switch closed/unknown.
"""
import asyncio
import concurrent.futures
import threading
import time
from pathlib import Path

from gui.acquisition.capture import Capture, Export
from gui.eload.commands import IT8514B, MODE_HINTS, MODE_ORDER, LoadMode
from gui.eload.controller import LoadController
from gui.eload.presets import BY_NAME as PRESET_BY_NAME
from gui.eload.presets import PRESETS
from gui.eload.protocol import BAUD_RATES as LOAD_BAUD_RATES
from gui.eload.protocol import DEFAULT_BAUD as LOAD_DEFAULT_BAUD
from gui.eload.virtual_load import VIRTUAL_LOAD_ID, VIRTUAL_LOAD_LABEL
from gui.flasher import PASSES as FLASH_PASSES, parse_line
from gui.psu.controller import SupplyController
from gui.psu.protocol import UDP5080_60
from gui.psu.protocol import devices as usbtmc_devices
from gui.psu.virtual_supply import VIRTUAL_SUPPLY_ID, VIRTUAL_SUPPLY_LABEL
from gui.serial_protocol import telemetry
from gui.serial_protocol.commands import STATUS_MASK, BoardStatus, ControlFlag
from gui.serial_protocol.framing import (ADAPTIVE_LAW_BUILT, CONFIG_MASK,
                                         REFERENCE_REGISTERS, Op, Register,
                                         from_fixed, from_gain, to_fixed,
                                         to_gain)
from gui.serial_protocol.ports import real_ports
from gui.serial_protocol.protocol import HessSerialPort
from gui.serial_protocol.virtual_port import (VIRTUAL_PORT_ID,
                                              VIRTUAL_PORT_LABEL,
                                              VirtualHessPort)

# ----------------------------------------------------------------------
# the control panel, as tables
# ----------------------------------------------------------------------
# How the two converters are named wherever the interface groups by them: the
# control card's boxes and the signal pickers' headings.
_BATTERY = "Converter 1 · Battery"
_SUPERCAPACITOR = "Converter 2 · Supercapacitor"

# The control configuration bits, grouped by the converter they act on.
#
# The two converters are not interchangeable and the bits are not symmetric --
# gain scheduling exists on converter 2 only. Converter 2 is the
# supercapacitor side: i_sc inside, the bus outside. Converter 1 is the
# battery side: i_bat inside, v_sc outside. See hess-regulation control_subsystem.v.
#
# Each group is (caption, signal path, rows); each row is (flag, checkbox
# text, status-bar chip, tooltip).
_PI_GROUPS = (
    (_BATTERY, "v_sc → i_bat", (
        (ControlFlag.CASCADE_VSC, "Outer voltage loop", "PI_V-1",
         "On: the supercapacitor voltage PI sets i_bat_ref.\n"
         "Off: i_bat_ref comes from the Reference card."),
    )),
    (_SUPERCAPACITOR, "v_bus → i_sc", (
        (ControlFlag.CASCADE_VBUS, "Outer voltage loop", "PI_V-2",
         "On: the bus voltage PI sets i_sc_ref.\n"
         "Off: i_sc_ref comes from the Reference card."),
        (ControlFlag.GAIN_SCHEDULING, "Voltage gain scheduling", "GS-2",
         "Bus voltage PI only: Kp and Ki follow the inductor current instead "
         "of staying fixed."),
    )),
)

# The same two converters under the super-twisting architecture. The captions
# match the PI ones; the paths differ because there is no cascade here -- the
# surface goes straight to a duty cycle.
_STC_GROUPS = (
    (_BATTERY, "s → d_1", (
        (ControlFlag.CROSS_SURFACE_BAT, "Cross-coupled surface", "XS-1",
         "On: s = (i_bat − i_bat_ref) + k_1·(v_sc − v_sc_ref). Also corrects "
         "v_sc.\nOff: s = i_bat − i_bat_ref. Plain current."),
        (ControlFlag.ADAPTIVE_BAT, "Adaptive gain law", "ASTW-1",
         "On: λ climbs while |s| is outside the detector tube and falls "
         "inside it; α = ζ·λ.\nOff: both hold the values in the boxes below."),
    )),
    (_SUPERCAPACITOR, "s → d_2", (
        (ControlFlag.CROSS_SURFACE_SC, "Cross-coupled surface", "XS-2",
         "On: s = (v_bus − v_bus_ref) + k_2·(i_sc − i_sc_ref). Regulates the "
         "bus.\nOff: s = i_sc − i_sc_ref. Plain current."),
        (ControlFlag.ADAPTIVE_SC, "Adaptive gain law", "ASTW-2",
         "On: λ climbs while |s| is outside the detector tube and falls "
         "inside it; α = ζ·λ.\nOff: both hold the values in the boxes below."),
    )),
)

# Super-twisting bits that act on both converters at once. The decoupling
# inverts a single 2x2 input matrix, so it belongs to neither converter; it
# joins the shared card, and only under STC.
_STC_SHARED_ROWS = (
    (ControlFlag.DECOUPLING, "Diffeomorphic decoupling", "DEC",
     "On: w → duty cycle through the inverse of the plant's input matrix, so "
     "loop gain stops following v_bus and the currents.\n"
     "Off: w is the duty cycle directly.\n"
     "Needs both cross-coupled surfaces."),
)

# Bits that survive the architecture switch. Feedforward is summed into the
# duty cycle *after* the PI/STC mux (duty_cycle_calculator), so it belongs to
# neither law.
_SHARED_GROUP = ("Both converters", "w → u", (
    (ControlFlag.FEEDFORWARD, "Feedforward", "FF",
     "Adds d_ff = 1 − v_sc / v_bus_ref to both duty cycles.\nSummed after "
     "the controller, so it applies under PI and STC alike."),
))

# Where each signal sits in the pickers: (box heading, short label). The box
# names the converter, so the short label leaves it out; the full label stays
# for plots, readouts and the reference card, which have no box around them.
# The bus belongs to neither converter, so its box takes the shared card's
# name. Order within a box is the telemetry display order.
_SIGNAL_PICKER = {
    "i_bat": (_BATTERY, "Current"), "v_bat": (_BATTERY, "Voltage"),
    "s_1": (_BATTERY, "Sliding surface"), "alpha_1": (_BATTERY, "Integral gain"),
    "lambda_1": (_BATTERY, "Proportional gain"), "d_1": (_BATTERY, "Duty cycle"),
    "i_sc": (_SUPERCAPACITOR, "Current"), "v_sc": (_SUPERCAPACITOR, "Voltage"),
    "s_2": (_SUPERCAPACITOR, "Sliding surface"), "alpha_2": (_SUPERCAPACITOR, "Integral gain"),
    "lambda_2": (_SUPERCAPACITOR, "Proportional gain"), "d_2": (_SUPERCAPACITOR, "Duty cycle"),
    "v_bus": (_SHARED_GROUP[0], "Bus voltage"),
}

# (label, flag contributed to the word, groups, tooltip, shared-card rows).
_ARCHITECTURES = (
    ("PI", ControlFlag(0), _PI_GROUPS,
     "an outer voltage loop sets each inner current loop's reference.", ()),
    ("STC", ControlFlag.CONTROLLER_STC, _STC_GROUPS,
     "one sliding surface per converter, straight to a duty cycle. No "
     "cascade.", _STC_SHARED_ROWS),
)

# Flag -> (caption, text, chip, tooltip), for every checkbox there is.
_ROWS = {
    row[0]: (caption,) + row[1:]
    for caption, _path, rows in _PI_GROUPS + _STC_GROUPS + (_SHARED_GROUP,)
    for row in rows
}
_ROWS.update({row[0]: ("Both converters",) + row[1:] for row in _STC_SHARED_ROWS})

# The flags each architecture owns: its own groups and what it lends the
# shared card, so a decoupling ticked under STC does not survive into the
# word sent under PI.
_ARCH_FLAGS = tuple(
    tuple(row[0] for _c, _p, rows in groups for row in rows)
    + tuple(row[0] for row in extra)
    for _n, _f, groups, _t, extra in _ARCHITECTURES)
_SHARED_FLAGS = tuple(row[0] for row in _SHARED_GROUP[2])

# Configuration bits an operator must not change while a power stage is
# switching, because the duty cycle steps when they do. The architecture
# selector belongs to the same set and is handled beside these.
#
# Short on purpose. Feedforward and the two cascade bits step the duty cycle
# as well, but they are changed live on this bench as a matter of course, and
# locking a control an operator relies on is its own kind of hazard.
_LIVE_LOCKED = (ControlFlag.DECOUPLING,)

# Switched on while a converter is switching, but not off again.
#
# On steps the duty cycle by 4094 * lambda * sqrt(|s|), with s the bus error
# at that instant -- a couple of hundred counts near the reference, over a
# thousand volts away. The integrator is untouched, so the loop re-converges
# and the step is the whole cost. Bringing the pair up is a staged job, so
# this direction has to stay open with a stage running.
#
# Off is refused: dropping converter 2's surface takes converter 1 and the
# decoupling with it, stepping both duty cycles at once and falling back to a
# surface whose integrator state is now meaningless. An operator backing out
# of a cross-coupled run opens a PWM switch first.
_LIVE_ONE_WAY = (ControlFlag.CROSS_SURFACE_SC, ControlFlag.CROSS_SURFACE_BAT)

_ADAPTIVE = (ControlFlag.ADAPTIVE_SC, ControlFlag.ADAPTIVE_BAT)

# The four gain registers, supercapacitor then battery: label, converter.
_GAIN_FIELDS = (
    (Register.LAMBDA_SC, "λ_sc", 2),
    (Register.ALPHA_SC, "α_sc", 2),
    (Register.LAMBDA_BAT, "λ_bat", 1),
    (Register.ALPHA_BAT, "α_bat", 1),
)

# Which adaptive-law bit owns each gain, and where its live value is read.
_GAIN_OWNER = {
    Register.LAMBDA_SC: (ControlFlag.ADAPTIVE_SC, Register.LAMBDA_SC_LIVE),
    Register.ALPHA_SC: (ControlFlag.ADAPTIVE_SC, Register.ALPHA_SC_LIVE),
    Register.LAMBDA_BAT: (ControlFlag.ADAPTIVE_BAT, Register.LAMBDA_BAT_LIVE),
    Register.ALPHA_BAT: (ControlFlag.ADAPTIVE_BAT, Register.ALPHA_BAT_LIVE),
}

_GAIN_TOOLTIP = ("%s — converter %d super-twisting gain.\nType it here, then "
                 "press LOAD to write all four to the board.")

## Maximum gain accepted from the UI. Zero is the floor because the board
## refuses negatives; this ceiling prevents register overflow.
GAIN_MAX = 9999.0

BOARD_BAUD_RATES = ('115200', '250000', '500000', '921600')

# ----------------------------------------------------------------------
# timing
# ----------------------------------------------------------------------
## Status poll interval while idle (watching physical toggle switches).
STATUS_POLL_S = 0.5
## Status poll interval after consecutive read failures.
STATUS_POLL_QUIET_S = 1.0
## Status poll interval while streaming (replies outrank telemetry in the
## packer, so polling halves its rate and stops altogether during CSV export).
STATUS_POLL_STREAM_S = 1.0
## Timeout per status read (USB adapters add 1-16 ms per transaction).
STATUS_POLL_TIMEOUT = 0.15
## Consecutive failed polls before switch state becomes unknown and relocks
## live-guarded controls.
STATUS_POLL_FAILURES = 3

## Seconds with no browser connected before opening the load input and turning
## the supply output off.
VIEWER_GRACE_S = 10.0

## Delay after opening a real serial port before probing the board.
SETTLE_S = 2.0

LOG_LENGTH = 30
FILES_SHOWN = 20


# ----------------------------------------------------------------------
class EventLoop:
    """One thread that runs the bench's logic and its timers, in order."""

    def __init__(self):
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever,
                                        name="bench", daemon=True)
        self._thread.start()

    def call(self, fn, *args):
        """Run `fn` on the loop thread and return its result, or raise."""
        if threading.current_thread() is self._thread:
            return fn(*args)
        done = concurrent.futures.Future()

        def run():
            try:
                done.set_result(fn(*args))
            except BaseException as exc:
                done.set_exception(exc)

        self._loop.call_soon_threadsafe(run)
        return done.result()

    def post(self, fn, *args):
        """Queue `fn` for the loop thread and return at once. Any thread."""
        self._loop.call_soon_threadsafe(fn, *args)

    def later(self, seconds, fn, *args):
        """Run `fn` after `seconds`. Loop thread only; returns a handle."""
        return self._loop.call_later(seconds, fn, *args)

    def close(self):
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=2)
        if not self._thread.is_alive():
            self._loop.close()


class Bench:
    """The instruments and the rules about them. See the module docstring.

    - `captures`: directory where CSV exports and `.meta.json` sidecars are written.
    - `publish(event, payload)`: broadcasts to every browser; called from the
      bench thread and from the capture thread.
    - `flasher`: `gui.flasher.Flasher` instance run by FLASH, or `None`.
    """

    def __init__(self, captures, publish, flasher=None):
        self.captures = Path(captures)
        self.captures.mkdir(parents=True, exist_ok=True)
        self._publish = publish
        self.loop = EventLoop()
        self.load = LoadController(self.loop, self._changed, self._say)
        self.load_source = "manual"
        self.supply = SupplyController(self.loop, self._changed, self._say)
        ## `(label, path)` per USBTMC device; the supply's own device list.
        self.supply_devices = []

        self.port = None
        self.port_label = None
        self.connecting = False
        self.ports = []
        # (port, baud) of the last real port connected to, so a flash can
        # reconnect to the board it took the link from.
        self._link = None

        # The flash write. Its own flag rather than asking the flasher: the
        # write is over when its result has been handled here, not when the
        # loader exits.
        self.flasher = flasher
        self.flashing = False
        self.flash_phase = None
        self.flash_percent = None
        # Which bar of the write this is, counting from 1: the loader draws
        # one per flash region, each restarting at 0. _flash_bar is where the
        # last one stood, which info lines between bars do not reset.
        self.flash_pass = 0
        self._flash_bar = None
        self._flash_reconnect = None

        # The panel: what the operator asked for. Ticks on both architecture
        # pages are kept, so switching back finds the page as it was left.
        self.arch = 0
        self.ticks = set()

        # The board: what it confirmed. None is "nobody knows", which is a
        # different thing from zero -- the interlock reads unknown as live.
        self.board_config = None
        self.board_status = None
        self.board_gains = {}
        self.live_gains = {}
        self.board_refs = {}
        self._status_failures = 0
        self._poll_handle = None

        # Capture.
        self.mode = None                # "stream" or "export"
        self.stream_sel = list(telemetry.DISPLAY_ORDER[telemetry.HESS])
        self.plot_sel = []              # held by plot windows still open
        self.export_sel = []
        self.duration = 2.0
        self.edge = None
        self.channel = None
        self.level = 24.0
        self.capture = None
        self.active = []
        self.paused = False
        self.run_id = 0
        self._t_offset = 0.0
        self._last_t = 0.0
        self._worker_error = None
        self.files = []

        self.status = ("Ready", "info")
        self.log = []
        self.viewers = 0
        self._dirty = False
        self.loop.call(self._startup)

    def _startup(self):
        self.ports = real_ports()
        self.supply_devices = usbtmc_devices()
        self._refresh_files()

    def close(self):
        """Quiet the instruments and stop the thread. For shutdown and tests."""
        def shutdown():
            if self._acquiring():
                self._stop_capture()
            self.load.disconnect_load()
            self.supply.disconnect_supply()
            self._cancel_poll()
            if self.flasher is not None:
                self.flasher.stop()
            if self.port is not None:
                try:
                    self.port.close()
                except Exception:
                    pass
        self.loop.call(shutdown)
        self.loop.close()

    # ------------------------------------------------------------------
    # plumbing
    # ------------------------------------------------------------------
    def command(self, name: str, args: dict = None):
        """Run one operator command on the bench thread. Safe from any thread.

        Only methods named `cmd_*` are reachable. A command the bench refuses
        says why in the status bar every browser shows, rather than to the one
        that asked.
        """
        return self.loop.call(self._command, name, dict(args or {}))

    def _command(self, name, args):
        handler = getattr(self, f"cmd_{name}", None)
        try:
            if handler is None:
                raise ValueError(f"unknown command {name!r}")
            return handler(**args)
        except (ValueError, KeyError, TypeError) as exc:
            self._say(f"Refused: {exc}", "error")
        finally:
            self._changed()

    def _changed(self):
        """Something in the view moved; send it once this turn is over."""
        if not self._dirty:
            self._dirty = True
            self.loop.post(self._flush)

    def _flush(self):
        self._dirty = False
        self._publish("state", self.view())

    def _say(self, text, level="info"):
        self.status = (text, level)
        self.log = (self.log + [(time.strftime("%H:%M:%S"), text, level)]
                    )[-LOG_LENGTH:]
        self._changed()

    def viewer_joined(self):
        self.loop.post(self._viewers_moved, 1)

    def viewer_left(self):
        self.loop.post(self._viewers_moved, -1)

    def _viewers_moved(self, delta):
        self.viewers = max(0, self.viewers + delta)
        if not self.viewers:
            # Plot windows are pop-ups of a browser page: they go with it.
            self._set_plot_sel([])
            self.loop.later(VIEWER_GRACE_S, self._check_unattended)
        self._changed()

    def _check_unattended(self):
        """Nobody has been watching for a while: stop the load drawing, and
        the supply driving.

        The same reasoning as closing the window of the desktop interface: an
        instrument left delivering power after the interface that switched it
        on has gone is the worst version of that state, because nothing on any
        screen says so. An export carries on -- it ends by itself and writes a
        file -- and the converters' PWM enables are physical switches either
        way.
        """
        if self.viewers:
            return
        if self.load.connected:
            running = self.load.running_preset is not None
            self.load.stop_preset(quiet=True)
            if self.load.input_on or running:
                self.load.set_input(False)
                self._say(f"No browser connected for {VIEWER_GRACE_S:g} s: "
                          f"load input opened"
                          f"{' and preset stopped' if running else ''}",
                          "error")
        if self.supply.output_live:
            self.supply.set_output(False)
            self._say(f"No browser connected for {VIEWER_GRACE_S:g} s: "
                      "supply output turned off", "error")

    # ------------------------------------------------------------------
    # state queries
    # ------------------------------------------------------------------
    @property
    def connected(self) -> bool:
        """A port is open *and* has been checked. Not during the settle delay:
        until the presence check passes, nothing is known to be on the other
        end, and a stream started then would talk to whatever is."""
        return (self.port is not None and self.port.is_open
                and not self.connecting)

    def _acquiring(self) -> bool:
        return self.capture is not None and self.capture.is_alive()

    def _exporting(self) -> bool:
        return self._acquiring() and self.capture.export is not None

    def _stages_live(self) -> bool:
        """Whether any converter is switching, erring towards yes.

        A board that has never answered counts as live. Unlocking the controls
        that step the duty cycle because a question went unanswered is the one
        failure this whole mechanism exists to prevent.
        """
        return self.board_status is None or bool(self.board_status)

    def _ticked(self, flag) -> bool:
        return flag in self.ticks

    def _owned_flags(self, arch=None) -> tuple:
        """The bits the given architecture's panel can put in the word."""
        return _ARCH_FLAGS[self.arch if arch is None else arch] + _SHARED_FLAGS

    def _control_flags(self) -> int:
        """The configuration word the panel currently describes.

        Only the selected architecture's bits: the other page keeps its ticks,
        but under STC a cascade bit would name a mux that is not in the signal
        path at all.
        """
        flags = int(_ARCHITECTURES[self.arch][1])
        for flag in self._owned_flags():
            if self._ticked(flag):
                flags |= int(flag)
        return flags

    def _decoupling_allowed(self) -> bool:
        """Both cross surfaces: the inverse belongs to those surfaces. Its
        second channel divides by a term built from k2, which exists only in
        the cross-coupled one."""
        return all(self._ticked(f) for f in _LIVE_ONE_WAY)

    def _adaptive_allowed(self) -> bool:
        """The law's constants are sized for the decoupled plant: undecoupled,
        lambda would start some eight thousand times too high."""
        return self._ticked(ControlFlag.DECOUPLING)

    def _cross_bat_allowed(self) -> bool:
        """Converter 2's surface first: it regulates the bus, and converter 1's
        is built on a bus it assumes is already held."""
        return self._ticked(ControlFlag.CROSS_SURFACE_SC)

    def _live_lock_tip(self) -> str:
        """Why a control is dead, naming the switch that has to be opened."""
        if self.board_status is None:
            return ("The board has not reported its PWM switches, so this is "
                    "held closed: changing it steps the duty cycle.")
        names = []
        if self.board_status & BoardStatus.PWM_SC:
            names.append("converter 2 (supercapacitor)")
        if self.board_status & BoardStatus.PWM_BAT:
            names.append("converter 1 (battery)")
        return ("Changing this steps the duty cycle, and " + " and ".join(names)
                + (" is" if len(names) == 1 else " are") + " switching.\n"
                "Open the PWM enable on the board first.")

    def _arch_state(self):
        """(enabled, tooltip) for the architecture selector."""
        connected, live = self.connected, self._stages_live()
        tip = "Control architecture.\n" + "\n".join(
            f"{name}: {text}" for name, _f, _g, text, _x in _ARCHITECTURES)
        return (connected and not live,
                self._live_lock_tip() if connected and live else tip)

    def _flag_state(self, flag):
        """(enabled, tooltip) for one checkbox: who may click it, and why not.

        Two reasons end in a disabled box. What the bitstream lacks is a
        constant (ADAPTIVE_LAW_BUILT), not a question put to the board. The
        interlock is the opposite -- only the board can answer it, which is
        why the status poll keeps asking. Nothing on the board enforces it, on
        purpose: a board that refused writes according to its own switches
        would be one more way to strand hardware in a state it cannot be
        talked out of, and it has to stay operable from a plain terminal.
        """
        connected, live = self.connected, self._stages_live()
        blocked = connected and live
        base = _ROWS[flag][3]

        if flag in _LIVE_LOCKED:
            needs_surfaces = not self._decoupling_allowed()
            enabled = connected and not live and not needs_surfaces
            if needs_surfaces and connected:
                # Named first: an operator who has not selected the surfaces
                # is not waiting on a switch.
                tip = ("Select the cross-coupled surface on both converters "
                       "first: the inverse belongs to those surfaces.")
            else:
                tip = self._live_lock_tip() if blocked else base
            return enabled, tip

        if flag in _LIVE_ONE_WAY:
            bat_waits = (flag == ControlFlag.CROSS_SURFACE_BAT
                         and not self._cross_bat_allowed())
            ticked = self._ticked(flag)
            enabled = connected and not bat_waits and not (live and ticked)
            if not connected:
                tip = base
            elif bat_waits:
                tip = ("Close converter 2's cross-coupled surface first: that "
                       "is the loop that regulates the bus, and converter 1's "
                       "surface is built on a bus it assumes is already held.")
            elif live and ticked:
                tip = ("On with the stage switching is allowed; off is not.\n"
                       "Dropping it steps both duty cycles and leaves the "
                       "integrator holding a state that belonged to the other "
                       "surface. Open the PWM switch first.")
            elif live:
                tip = (base + "\n\nSwitching this on while the stage runs "
                       "steps the duty cycle once, by an amount set by how far "
                       "the bus is from its reference. Set the reference first "
                       "and the step is small.")
            else:
                tip = base
            return enabled, tip

        if flag in _ADAPTIVE:
            needs_decoupling = not self._adaptive_allowed()
            enabled = (connected and ADAPTIVE_LAW_BUILT and not live
                       and not needs_decoupling)
            if not ADAPTIVE_LAW_BUILT:
                tip = ("This firmware has no adaptive_law: the gains stay at "
                       "the values in the boxes.")
            elif needs_decoupling and connected:
                tip = ("Select the diffeomorphic decoupling first. Undecoupled, "
                       "the adaptation starts thousands of times too high.")
            else:
                tip = self._live_lock_tip() if blocked else base
            return enabled, tip

        return connected, base

    # ------------------------------------------------------------------
    # register transactions
    # ------------------------------------------------------------------
    def _register(self, op, address, value=0, timeout=None):
        """One register transaction, routed around whoever owns the port.

        While a capture runs its thread is the only reader; this drains what
        that thread has queued instead of reading in parallel.
        """
        if not self.connected:
            return None
        extra = {} if timeout is None else {'timeout': timeout}
        try:
            return self.port.transact(op, address, value,
                                      pump=not self._acquiring(), **extra)
        except Exception as exc:
            self._say(f"Serial error: {exc}", "error")
            return None

    def _sync_presence(self) -> bool:
        """Read the PWM switches and verify converter mapping compatibility."""
        self.board_status = None
        response = self._register(Op.READ, Register.STATUS)
        if response is None or not response.ok:
            self._say("The board did not answer: it may be running an older "
                      "bitstream, or nothing that speaks this protocol",
                      "error")
            return False
        version = self._register(Op.READ, Register.PROTOCOL)
        if (version is None or not version.ok
                or version.value != telemetry.PROTOCOL_VERSION):
            self._say("Incompatible converter mapping: rebuild and load "
                      f"firmware for protocol {telemetry.PROTOCOL_VERSION} "
                      "(battery 1, supercapacitor 2)", "error")
            return False
        self.board_status = BoardStatus(response.value & STATUS_MASK)
        return True

    def _sync_references(self):
        """Read the four references the board holds, so the value box can
        never sit on a number the board has not confirmed."""
        self.board_refs = {}
        missing = False
        for register in REFERENCE_REGISTERS.values():
            response = self._register(Op.READ, register)
            if response is None or not response.ok:
                missing = True
                continue
            # Signed: both current references are bipolar.
            self.board_refs[register] = response.as_float
        if missing:
            self._say("The board did not report its loaded reference", "error")

    def _adopt_config(self) -> bool:
        """Read the configuration word, and make the panel show it.

        Nothing is written. Pushing this panel's defaults the moment an
        interface connects would open both cascades on a running board; taking
        the board's word instead means the boxes say what the board is doing
        from the first look, and the next change is made against that.
        """
        response = self._register(Op.READ, Register.CONFIG)
        if response is None or not response.ok:
            self.board_config = None
            return False
        self.board_config = response.value & CONFIG_MASK
        self.arch = 1 if self.board_config & ControlFlag.CONTROLLER_STC else 0
        owned = self._owned_flags()
        self.ticks = ({f for f in self.ticks if f not in owned}
                      | {f for f in owned if self.board_config & f})
        return True

    def _read_gains(self) -> bool:
        """The board's gains, not this interface's: they outlive a session."""
        self.board_gains = {}
        for register, _label, _converter in _GAIN_FIELDS:
            response = self._register(Op.READ, register)
            if response is None or not response.ok:
                return False
            self.board_gains[register] = response.value
        return True

    def _send_config(self) -> bool:
        """Write the panel's word and report what the board says it applied."""
        wanted = self._control_flags()
        response = self._register(Op.WRITE, Register.CONFIG, wanted)
        if response is None:
            # A frame that fails its CRC gets no reply, so silence means the
            # link rather than the board's opinion.
            self.board_config = None
            self._say("No reply from board: control configuration not "
                      "confirmed", "error")
            return False
        self.board_config = response.value & CONFIG_MASK
        if not response.ok:
            self._say("Board refused the control configuration: "
                      f"{response.describe()}", "error")
            return False
        if self.board_config != wanted:
            self._say(f"Board applied {self.board_config:#06x}, not "
                      f"{wanted:#06x}", "error")
            return False
        self._say("Control configuration applied", "success")
        return True

    def _enforce_dependencies(self) -> bool:
        """Clear what lost what it needs, in one pass. True if anything went.

        Converter 1's surface first, since dropping it may be what leaves the
        decoupling without its pair; then the decoupling; then the law that
        hangs off it. All in the same word: doing it over two writes would put
        a word on the wire that still carried a law whose gains only make
        sense decoupled.
        """
        dropped = False
        for flag, allowed in ((ControlFlag.CROSS_SURFACE_BAT, self._cross_bat_allowed),
                              (ControlFlag.DECOUPLING, self._decoupling_allowed),
                              (ControlFlag.ADAPTIVE_SC, self._adaptive_allowed),
                              (ControlFlag.ADAPTIVE_BAT, self._adaptive_allowed)):
            if self._ticked(flag) and not allowed():
                self.ticks.discard(flag)
                dropped = True
        return dropped

    def _config_changed(self):
        dropped = self._enforce_dependencies()
        self._send_config()
        if dropped:
            self._say("Switched off what no longer had what it needs: "
                      "converter 1's surface needs converter 2's, the "
                      "decoupling needs both, and the adaptive law needs the "
                      "decoupling", "error")

    # ------------------------------------------------------------------
    # the status poll
    # ------------------------------------------------------------------
    def _schedule_poll(self, seconds):
        self._cancel_poll()
        self._poll_handle = self.loop.later(seconds, self._poll)

    def _cancel_poll(self):
        if self._poll_handle is not None:
            self._poll_handle.cancel()
            self._poll_handle = None

    def _poll_interval(self) -> float:
        return STATUS_POLL_STREAM_S if self._acquiring() else STATUS_POLL_S

    def _poll(self):
        """Refresh the switch positions, and the gains the law owns.

        Declines to run during an export even if something rescheduled it: a
        reply outranks telemetry in the packer, so a poll costs a row, and an
        export writes that row to a file.
        """
        self._poll_handle = None
        if not self.connected or self._exporting():
            return
        before = self.board_status
        response = self._register(Op.READ, Register.STATUS,
                                  timeout=STATUS_POLL_TIMEOUT)
        if response is not None and response.ok:
            self.board_status = BoardStatus(response.value & STATUS_MASK)
            self._status_failures = 0
            interval = self._poll_interval()
        else:
            # A failed read leaves the last answer standing -- an interlock
            # that flapped on every dropped reply is one an operator learns to
            # work around -- until enough have failed that the link is gone.
            self._status_failures += 1
            interval = STATUS_POLL_QUIET_S
            if self._status_failures >= STATUS_POLL_FAILURES:
                self.board_status = None
        if self.board_status != before:
            self._changed()
        self._refresh_live_gains()
        self._schedule_poll(interval)

    def _refresh_live_gains(self):
        """Read the gains the adaptive law owns; leave the operator's alone."""
        for register, _label, _converter in _GAIN_FIELDS:
            flag, live_register = _GAIN_OWNER[register]
            if not self._ticked(flag):
                continue
            response = self._register(Op.READ, live_register,
                                      timeout=STATUS_POLL_TIMEOUT)
            if response is not None and response.ok \
                    and self.live_gains.get(live_register) != response.value:
                self.live_gains[live_register] = response.value
                self._changed()

    def _resume_poll(self):
        """Put the poll back, with one immediate read so the panel is not dark."""
        if self.connected:
            self._schedule_poll(0)

    # ------------------------------------------------------------------
    # commands: the board link
    # ------------------------------------------------------------------
    def cmd_refresh_ports(self):
        self.ports = real_ports()
        self.supply_devices = usbtmc_devices()
        self._say("Ports refreshed", "info")

    def cmd_connect(self, port: str, baud=921600):
        if self.connected or self.connecting:
            return
        if self.flashing:
            raise ValueError("the board is being flashed")
        try:
            if port == VIRTUAL_PORT_ID:
                link, label, settle = VirtualHessPort(), VIRTUAL_PORT_LABEL, 0
            else:
                link = HessSerialPort(port, int(baud), bytesize=8, stopbits=1,
                                      timeout=1.0)
                label, settle = port, SETTLE_S
                self._link = (port, baud)
        except Exception as exc:
            self._say(f"Connection failed: {exc}", "error")
            return
        self.port, self.port_label, self.connecting = link, label, True
        self._say(f"Connecting to: {label}...", "info")
        self.loop.later(settle, self._on_connected, link)

    def _on_connected(self, link):
        if link is not self.port:
            return          # disconnected during the settle; maybe reconnected
        self.connecting = False
        if not self.connected:
            self._say("Connection lost during initialization", "error")
            self._changed()
            return
        self._say(f"Connected to: {self.port_label}", "success")

        # Establish that there is something on the other end that understands
        # these frames before believing anything else it says.
        if not self._sync_presence():
            self.port.close()
            self.port = None
            self._changed()
            return

        self._sync_references()
        self._adopt_config()
        if not self._read_gains():
            self._say("The board did not report its super-twisting gains",
                      "error")
        self._status_failures = 0
        self._schedule_poll(STATUS_POLL_S)
        if self.mode == "stream":
            self._start_stream(fresh=True)
        self._changed()

    def cmd_disconnect(self):
        if self._acquiring():
            self._stop_capture()
        if self.port is not None:
            try:
                self.port.close()
            except Exception:
                pass
        self.port = None
        self.connecting = False
        # Nothing is known about any board any more, which is a different
        # thing from knowing a bit is clear.
        self.board_config = None
        self.board_status = None
        self.board_gains = {}
        self.live_gains = {}
        self.board_refs = {}
        self._cancel_poll()
        self._say(f"Disconnected from: {self.port_label}", "error")

    # ------------------------------------------------------------------
    # commands: the board's flash
    # ------------------------------------------------------------------
    def _flash_state(self):
        """(enabled, tooltip) for FLASH. The first line of the tip is the
        refusal, so it names what to do about it.

        A board that is not connected may be flashed, and has to be: one with
        no firmware never answers. Its switches are then unknown, which the
        confirmation in the browser asks the operator about instead. A board
        that is connected has to report both switches open: while the FPGA
        reconfigures its logic is not running, the PWM enables read by it do
        nothing, and the gate-drive pins float.
        """
        if self.flasher is None:
            return False, "This server was started without a firmware image."
        problem = self.flasher.problem()
        if problem:
            return False, problem
        if self.flashing:
            return False, "The board is being flashed."
        if self.connecting:
            return False, "Wait for the connection to finish."
        if self.connected and self.port_label == VIRTUAL_PORT_LABEL:
            return False, ("Disconnect the virtual device first: FLASH writes "
                           "the real board, and the check after it would ask "
                           "the virtual one.")
        if self._exporting():
            return False, ("Stop the export first: disconnecting for the write "
                           "would cut the capture short.")
        if self.load.input_on or self.load.running_preset is not None:
            return False, ("Open the load's input first: nothing should be "
                           "drawing current while the converters are "
                           "uncontrolled.")
        if self.supply.output_live:
            return False, ("Turn the supply's output off first: nothing should "
                           "be powering the converters while they are "
                           "uncontrolled.")
        if self.connected and self._stages_live():
            if self.board_status is None:
                return False, ("The board has not reported its PWM switches. "
                               "Disconnect to flash it anyway.")
            names = []
            if self.board_status & BoardStatus.PWM_SC:
                names.append("converter 2 (supercapacitor)")
            if self.board_status & BoardStatus.PWM_BAT:
                names.append("converter 1 (battery)")
            return False, ("Open the PWM enable of " + " and ".join(names)
                           + " first: while the FPGA reconfigures, its logic "
                           "stops and the gate-drive pins float.")
        return True, (f"Write {self.flasher.image.name} to the board's "
                      "configuration flash with openFPGALoader.\nThe board is "
                      "disconnected for the write, a minute or two, and "
                      "reconnected after it.")

    def cmd_flash(self, confirmed=False):
        """Write the firmware image to the board's flash.

        `confirmed` is the operator's acknowledgement, from the browser dialog,
        that the power stage is de-energized: the one thing the bench cannot
        verify for a board that is not answering.
        """
        enabled, tip = self._flash_state()
        if not enabled:
            raise ValueError(tip.splitlines()[0])
        if confirmed is not True:
            raise ValueError("confirm that both PWM switches are open and the "
                             "power stage is de-energized")
        reconnect = self._link if self.connected else None
        if self.port is not None:
            self.cmd_disconnect()
        try:
            self.flasher.start(
                lambda text: self._from_flasher(self._flash_line, text),
                lambda code, tail: self._from_flasher(self._flash_done, code,
                                                      tail))
        except OSError as exc:
            self._say(f"Flash did not start: {exc}", "error")
            return
        self.flashing = True
        self.flash_phase, self.flash_percent = "Starting", None
        self.flash_pass, self._flash_bar = 0, None
        self._flash_reconnect = reconnect
        self._say(f"Flashing {self.flasher.image.name}...", "info")

    def _from_flasher(self, fn, *args):
        """Loader thread. A write killed by shutdown reports after the loop
        has gone, and there is nobody left to tell."""
        try:
            self.loop.post(fn, *args)
        except RuntimeError:
            pass

    def _flash_line(self, text):
        """One line from the loader: a progress redraw, or a step's name."""
        progress = parse_line(text)
        if progress is None:
            phase, percent = text, None
        else:
            phase, percent = progress
            phase = phase or self.flash_phase
            if self._flash_bar is None or percent < self._flash_bar:
                self.flash_pass += 1
                self._changed()
            self._flash_bar = percent
        # The bar redraws far more often than a browser needs; whole percents
        # are enough.
        if (phase, None if percent is None else int(percent)) != (
                self.flash_phase, None if self.flash_percent is None
                else int(self.flash_percent)):
            self._changed()
        self.flash_phase, self.flash_percent = phase, percent

    def _flash_done(self, code, tail):
        self.flashing = False
        self.flash_phase = self.flash_percent = None
        self.flash_pass, self._flash_bar = 0, None
        reconnect, self._flash_reconnect = self._flash_reconnect, None
        if code != 0:
            # Not reconnected: "did not answer" would write over the reason,
            # and a board whose write failed may well not.
            last = tail[-1] if tail else "no output"
            self._say(f"Flash failed (exit {code}): {last}", "error")
            return
        if reconnect is None:
            self._say(f"Firmware written: {self.flasher.image.name}. Connect "
                      "to check it", "success")
            return
        self._say(f"Firmware written: {self.flasher.image.name}", "success")
        # The presence check on the way in is the check of the new image: a
        # mismatched one gets the same refusal as any other.
        self.cmd_connect(*reconnect)

    # ------------------------------------------------------------------
    # commands: control configuration
    # ------------------------------------------------------------------
    def cmd_set_arch(self, index: int):
        index = int(index)
        if index not in range(len(_ARCHITECTURES)):
            raise ValueError(f"no architecture {index}")
        if not self.connected:
            raise ValueError("serial not connected")
        enabled, tip = self._arch_state()
        if not enabled:
            raise ValueError(tip.splitlines()[0])
        if index != self.arch:
            self.arch = index
            self._config_changed()

    def cmd_set_flag(self, flag: str, on: bool):
        flag = ControlFlag[flag]
        if flag not in self._owned_flags():
            raise ValueError(f"{flag.name} is not part of the "
                             f"{_ARCHITECTURES[self.arch][0]} architecture")
        if not self.connected:
            raise ValueError("serial not connected")
        enabled, tip = self._flag_state(flag)
        if not enabled:
            raise ValueError(tip.splitlines()[0])
        if bool(on) == self._ticked(flag):
            return
        (self.ticks.add if on else self.ticks.discard)(flag)
        self._config_changed()

    def cmd_load_gains(self, values: dict):
        """Write the gains the operator owns. What the LOAD button does.

        All of them every time, not just the ones that changed: a tuning is
        the four numbers together. A gain the adaptive law owns is skipped --
        its box is a readout, and writing it back would be writing the law's
        own output into the setpoint it is ignoring.
        """
        if not self.connected:
            raise ValueError("serial not connected")
        # All checked before the first write: a bad number in the box that
        # happens to come last must not leave the others applied.
        wanted = []
        for register, _label, _converter in _GAIN_FIELDS:
            flag, _live = _GAIN_OWNER[register]
            if self._ticked(flag):
                continue
            value = float(values[register.name])
            if not 0.0 <= value <= GAIN_MAX:
                raise ValueError(f"{register.name} must be between 0 and "
                                 f"{GAIN_MAX:g}")
            wanted.append((register, value))
        sent = 0
        for register, value in wanted:
            response = self._register(Op.WRITE, register, to_gain(value))
            if response is None:
                self._say("No reply from board: gain not applied", "error")
                return
            self.board_gains[register] = response.value
            if not response.ok:
                self._say(f"Gain {response.describe()}", "error")
                return
            sent += 1
        if sent == 0:
            self._say("The adaptive law owns all four gains: nothing to write",
                      "error")
        elif sent == len(_GAIN_FIELDS):
            self._say("Gains applied", "success")
        else:
            self._say(f"{sent} of {len(_GAIN_FIELDS)} gains applied; the "
                      "adaptive law owns the rest", "success")

    def cmd_load_reference(self, channel: str, value: float):
        if not self.connected:
            raise ValueError("serial not connected")
        register = REFERENCE_REGISTERS[channel]
        low, high = _reference_span(channel)
        value = float(value)
        if not low <= value <= high:
            raise ValueError(f"{channel} reference must be between {low:g} "
                             f"and {high:g}")
        wanted = to_fixed(value) & 0xFFFFFFFF
        response = self._register(Op.WRITE, register, wanted)
        if response is None:
            self.board_refs.pop(register, None)
            self._say("No reply from board: reference not confirmed", "error")
            return
        if not response.ok:
            self._say(f"Board refused the reference: {response.describe()}",
                      "error")
            return
        # What the board says it holds, which is not always what was asked --
        # and the difference is the whole reason for asking.
        self.board_refs[register] = response.as_float
        if response.value != wanted:
            self._say(f"Board applied {response.as_float:.3f}, not "
                      f"{from_fixed(wanted):.3f}", "error")
        else:
            self._say("Reference applied", "success")

    # ------------------------------------------------------------------
    # commands: capture
    # ------------------------------------------------------------------
    def cmd_set_mode(self, mode: str):
        if mode not in ("stream", "export"):
            raise ValueError(f"unknown mode {mode!r}")
        if self._exporting():
            raise ValueError("stop the export first")
        if mode == self.mode:
            return
        if self._acquiring():
            self._stop_capture()
        self.paused = False
        self.mode = mode
        if mode == "stream":
            # Streaming is a service, not a command to configure: selecting
            # it turns it on, and plots are views onto it.
            if self.connected:
                self._start_stream(fresh=True)
        else:
            self._say_export_selection()

    def cmd_select(self, kind: str, name: str, on: bool):
        """Tick or untick one signal in the Streaming or the Export card."""
        if name not in telemetry.BY_NAME:
            raise ValueError(f"unknown signal {name!r}")
        if kind == "export" and self._exporting():
            raise ValueError("stop the export before changing what it "
                             "records: the board holds one selection for the "
                             "whole capture")
        current = {"stream": self.stream_sel, "export": self.export_sel}[kind]
        names = set(current) | {name} if on else set(current) - {name}
        names = telemetry.display_order(names)
        if kind == "stream":
            self.stream_sel = names
            self._restream()
        else:
            self.export_sel = names
            self._refresh_trigger()
            if self.mode == "export" and not self._acquiring():
                self._say_export_selection()

    def cmd_plots(self, signals):
        """The browser reports which signals its open stream plots draw.

        Those keep streaming after they are unticked, until their window is
        closed: a plot is a view onto the stream, and a view the board stops
        feeding just hangs.
        """
        unknown = [n for n in signals if n not in telemetry.BY_NAME]
        if unknown:
            raise ValueError(f"unknown signal {unknown[0]!r}")
        self._set_plot_sel(signals)

    def _set_plot_sel(self, signals):
        self.plot_sel = telemetry.display_order(set(signals))
        self._restream()

    def _stream_names(self) -> list:
        """What the board sends while streaming: the ticks, plus whatever an
        open plot is still drawing."""
        return telemetry.display_order(set(self.stream_sel) | set(self.plot_sel))

    def _restream(self):
        """Bring a running stream onto `_stream_names`.

        The board holds one selection per capture, so a change while
        streaming stops and starts again -- a few milliseconds. Only a
        stream: an export running beside this card must not be ended to
        start a stream in its place.
        """
        if (self._acquiring() and not self._exporting() and not self.paused
                and set(self.active) != set(self._stream_names())):
            self._stop_capture()
            self.loop.post(self._restart_stream)

    def cmd_export_settings(self, **changes):
        if self._exporting():
            raise ValueError("stop the export before changing its settings")
        if "duration" in changes:
            duration = float(changes["duration"])
            if not 0.01 <= duration <= 3600:
                raise ValueError("duration must be between 0.01 and 3600 s")
            self.duration = duration
        if "channel" in changes:
            if changes["channel"] not in self._trigger_channels():
                raise ValueError(f"{changes['channel']!r} is not a ticked "
                                 "measurement")
            self.channel = changes["channel"]
        if "edge" in changes:
            edge = changes["edge"]
            if edge not in (None, "rising", "falling"):
                raise ValueError(f"unknown trigger edge {edge!r}")
            if edge and not self._trigger_channels():
                raise ValueError("tick a measurement to trigger on first")
            self.edge = edge
        if "level" in changes:
            self.level = float(changes["level"])
        self._refresh_trigger()

    def cmd_play(self):
        """Start, or resume after a pause, whichever mode is selected."""
        if not self.connected:
            raise ValueError("not connected")
        if self.mode == "stream":
            # Resuming keeps the traces and carries the time axis on.
            self._start_stream(fresh=not self.paused)
        elif self.mode == "export":
            self._start_export()
        else:
            raise ValueError("select Export or Streaming")
        self.paused = False

    def cmd_pause(self):
        """Quiet the board but leave the plots exactly as they are."""
        if self._acquiring():
            self.paused = True
            self._stop_capture()

    # ------------------------------------------------------------------
    def _trigger_channels(self) -> list:
        """The ticked physical measurements: the only ones a level in volts or
        amps means anything for, and a channel not exported is not sent."""
        return [n for n in telemetry.DISPLAY_ORDER[telemetry.HESS]
                if n in self.export_sel]

    def _refresh_trigger(self):
        keep = self._trigger_channels()
        if self.channel not in keep:
            self.channel = keep[0] if keep else None
        if not keep:
            self.edge = None
        if self.channel is not None:
            low, high = _span(self.channel)
            self.level = min(max(self.level, low), high)

    def _say_export_selection(self):
        if self.export_sel:
            self._say(f"{len(self.export_sel)} signal(s) selected for export",
                      "success")
        else:
            self._say("Select at least one signal to export", "info")

    def _begin_run(self):
        """A fresh run: browsers clear their traces, time restarts at zero."""
        self.run_id += 1
        self._t_offset = self._last_t = 0.0

    def _new_capture(self, names, export=None):
        self._worker_error = None
        self.active = list(names)
        capture = Capture(
            self.port, telemetry.mask_of(names), self._on_sample,
            lambda text, level: self.loop.post(self._worker_status, text, level),
            lambda filename: self.loop.post(self._capture_finished, capture,
                                            filename),
            export=export)
        self.capture = capture
        capture.start()

    def _start_stream(self, fresh=True):
        """Stream exactly what is ticked: the six controller quantities are 32
        bits each, so sending unwanted ones costs the wanted ones their rate."""
        if not self.connected or self._acquiring():
            return
        names = self._stream_names()
        if not names:
            self._say("Tick the signals to stream", "error")
            return
        if fresh:
            self._begin_run()
        else:
            self._t_offset = self._last_t
        self._new_capture(names)
        self._say("Streaming", "success")

    def _restart_stream(self):
        """Back on the new selection, unless it emptied or something else
        started in between."""
        if self.connected and not self._acquiring() and self._stream_names():
            self._start_stream(fresh=False)

    def _start_export(self):
        if self._acquiring():
            return
        if not self.export_sel:
            raise ValueError("select at least one signal to export")
        trigger = ((self.channel, self.edge, self.level)
                   if self.edge and self.channel else None)
        self._begin_run()
        self._new_capture(self.export_sel, Export(
            self.duration, tuple(self.export_sel), self.captures, trigger))
        # The poll comes off the wire for the length of the export, and the
        # switch positions go unknown rather than stale -- which reads as
        # live, so the controls that step the duty cycle lock meanwhile.
        self._cancel_poll()
        self.board_status = None
        self._say("Exporting", "success")

    def _stop_capture(self):
        capture = self.capture
        if capture is None:
            return
        # Sent, not confirmed: the capture thread owns the reply path, and
        # sends its own stop on the way out.
        try:
            self.port.send_frame(Op.WRITE, Register.STREAM, 0)
        except Exception:
            pass
        capture.stop()
        # Bounded: one read timeout plus the stop frame is the worst case.
        capture.join(timeout=5)
        if capture.is_alive():
            self._say("The acquisition thread did not stop", "error")
        self.active = []

    def _on_sample(self, stamp, values):
        """Capture thread. Plot time is acquisition time, carried across a
        pause so the axis stays monotonic."""
        self._last_t = stamp + self._t_offset
        self._publish("sample", {"run": self.run_id, "t": self._last_t,
                                 "v": values})

    def _worker_status(self, text, level):
        # Remembered as well as shown: a worker that fails says why and then
        # finishes, and "Streaming stopped" must not write over the reason.
        if level == "error":
            self._worker_error = text
        self._say(text, level)

    def _capture_finished(self, capture, filename):
        if capture is not self.capture:
            return          # superseded by a capture that is already running
        self.capture = None
        self.active = []
        self._resume_poll()
        if capture.export is not None:
            self._refresh_files()
            if filename:
                note = f". {self._worker_error}" if self._worker_error else ""
                self._say(f"Saved CSV: {Path(filename).name}{note}",
                          "error" if self._worker_error else "success")
                return
            text = "Export stopped"
        else:
            text = "Paused" if self.paused else "Streaming stopped"
        if self._worker_error:
            self._say(self._worker_error, "error")
        else:
            self._say(text, "info")

    def _refresh_files(self):
        found = sorted(self.captures.glob("*.csv"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        self.files = [{"name": p.name, "size": p.stat().st_size,
                       "time": time.strftime("%Y-%m-%d %H:%M:%S",
                                             time.localtime(p.stat().st_mtime)),
                       "meta": p.with_suffix(".meta.json").is_file()}
                      for p in found[:FILES_SHOWN]]

    # ------------------------------------------------------------------
    # commands: the load
    # ------------------------------------------------------------------
    def cmd_load_connect(self, port: str, baud=LOAD_DEFAULT_BAUD):
        if not port:
            raise ValueError("no load port selected")
        self.load.connect_to(port, baud)

    def cmd_load_disconnect(self):
        self.load.disconnect_load()

    def cmd_load_apply(self, mode: str, value: float):
        self.load.apply(LoadMode[mode], float(value))

    def cmd_load_input(self, on: bool):
        self.load.set_input(bool(on))

    def cmd_load_source(self, source: str):
        """MANUAL or PRESET. A running preset does not survive the flip:
        leaving it playing under a MANUAL page would be the card lying."""
        if source not in ("manual", "preset"):
            raise ValueError(f"unknown load source {source!r}")
        self.load.stop_preset()
        self.load_source = source

    def cmd_load_preset(self, name: str):
        self.load.start_preset(PRESET_BY_NAME[name])

    def cmd_load_stop(self):
        self.load.stop_preset()

    # ------------------------------------------------------------------
    # commands: the supply
    # ------------------------------------------------------------------
    def cmd_supply_connect(self, port: str):
        """Open a USBTMC supply at `port` (`/dev/usbtmcN` or virtual ID)."""
        if not port:
            raise ValueError("no supply device selected")
        self.supply.connect_to(port)

    def cmd_supply_disconnect(self):
        self.supply.disconnect_supply()

    def cmd_supply_apply(self, values: dict):
        """SET: the six boxes, written in a safe order. Never the output."""
        self.supply.apply(dict(values))

    def cmd_supply_output(self, on: bool):
        if not isinstance(on, bool):
            raise ValueError("the output is on or off")
        self.supply.set_output(on)

    def cmd_supply_clear(self):
        self.supply.clear_trips()

    # ------------------------------------------------------------------
    # what the browser draws
    # ------------------------------------------------------------------
    def view(self) -> dict:
        """Everything a browser needs to draw the bench as it is now."""
        connected = self.connected
        arch_enabled, arch_tip = self._arch_state()
        flags = {}
        for flag in _ROWS:
            enabled, tip = self._flag_state(flag)
            flags[flag.name] = {"checked": self._ticked(flag),
                                "enabled": enabled, "tip": tip}
        return {
            "status": {"text": self.status[0], "level": self.status[1]},
            "log": self.log,
            "viewers": self.viewers,
            "ports": self.ports,
            "board": {"connected": connected, "connecting": self.connecting,
                      "port": self.port_label if connected else None},
            "flash": self._flash_view(),
            "capture": self._capture_view(),
            "control": {
                "arch": self.arch,
                "arch_enabled": arch_enabled,
                "arch_tip": arch_tip,
                "flags": flags,
                "gains": {register.name: self._gain_view(register, label, conv)
                          for register, label, conv in _GAIN_FIELDS},
                "chips": self._chips(),
            },
            "refs": {name: self.board_refs.get(register)
                     for name, register in REFERENCE_REGISTERS.items()},
            "load": self._load_view(),
            "supply": self._supply_view(),
        }

    def _flash_view(self) -> dict:
        enabled, tip = self._flash_state()
        return {
            "enabled": enabled,
            "tip": tip,
            "running": self.flashing,
            "phase": self.flash_phase,
            "percent": self.flash_percent,
            "pass": self.flash_pass,
            "passes": FLASH_PASSES,
            "image": self.flasher.image_info() if self.flasher else None,
        }

    def _capture_view(self) -> dict:
        rate = None
        if self.export_sel:
            mask = telemetry.mask_of(self.export_sel)
            hz = telemetry.sample_hz(mask)
            rate = {"text": f"{hz:,.0f} Hz", "tip": (
                f"{hz:,.1f} samples/s per signal, set by the FPGA.\n"
                f"{telemetry.bytes_per_row(mask)} bytes per row in "
                f"{len(telemetry.plan(mask))} packet(s); divider "
                f"{telemetry.divider(mask)} on the 250 kHz control clock.\n"
                f"Time column is n x {telemetry.sample_period(mask) * 1e6:.2f} us.")}
        return {
            "mode": self.mode,
            "running": self._acquiring(),
            "exporting": self._exporting(),
            "paused": self.paused,
            "stream": self.stream_sel,
            "export": self.export_sel,
            "duration": self.duration,
            "edge": self.edge,
            "channel": self.channel,
            "level": self.level,
            "trigger_channels": self._trigger_channels(),
            "rate": rate,
            "active": self.active,
            "run": self.run_id,
            "files": self.files,
        }

    def _gain_view(self, register, label, converter) -> dict:
        """While the law owns a gain the box is a readout of what the
        controller is using, not an input: watching lambda climb and settle is
        the one part of the adaptation visible from outside."""
        flag, live_register = _GAIN_OWNER[register]
        adapting = self.connected and self._ticked(flag)
        raw = self.live_gains.get(live_register) if adapting else None
        if raw is None:
            raw = self.board_gains.get(register)
        return {
            "value": None if raw is None else from_gain(raw),
            "adaptive": adapting,
            "enabled": self.connected and not adapting,
            "tip": ("The adaptive law is driving this gain. Read-only: the "
                    "value is what the controller is using right now."
                    if adapting else _GAIN_TOOLTIP % (label, converter)),
        }

    def _chips(self) -> list:
        """What the *board* reports, beside what the panel asked for.

          idle      no board to ask
          pending   asked, never confirmed
          on / off  the board says this bit is set, or clear
          mismatch  the board disagrees with the panel
        """
        connected, board = self.connected, self.board_config
        name, arch_flag = _ARCHITECTURES[self.arch][:2]
        if not connected:
            state = "idle"
        elif board is None:
            state = "pending"
        else:
            wanted = bool(arch_flag & ControlFlag.CONTROLLER_STC)
            state = ("mismatch" if wanted != bool(board & ControlFlag.CONTROLLER_STC)
                     else "on")
        chips = [{"label": name, "state": state,
                  "tip": self._arch_state()[1]}]
        for flag in self._owned_flags():
            caption, text, chip, tip = _ROWS[flag]
            if not connected:
                state = "idle"
            elif board is None:
                state = "pending"
            else:
                actual = bool(board & flag)
                state = ("mismatch" if actual != self._ticked(flag)
                         else "on" if actual else "off")
            chips.append({"label": chip, "state": state,
                          "tip": f"{caption} — {text}\n{tip}"})
        return chips

    def _load_view(self) -> dict:
        load = self.load
        preset = load.running_preset
        step = None
        if preset is not None and load.step_index >= 0:
            current = preset.steps[load.step_index]
            step = {"name": preset.name, "index": load.step_index,
                    "total": len(preset.steps),
                    "text": f"{preset.name}: step {load.step_index + 1} of "
                            f"{len(preset.steps)}\n{current.value:g} "
                            f"{current.mode.unit} ({current.mode.label}) for "
                            f"{current.seconds:g} s"}
        device = load.load if load.connected else None
        return {
            "connected": load.connected,
            "label": device.label if device else None,
            "identity": device.identity if device else None,
            "input_on": load.input_on,
            "source": self.load_source,
            "mode": device.mode.name if device and device.mode else None,
            "setpoint": device.setpoint if device else None,
            "reading": load.reading,
            "preset": step,
        }

    def _supply_view(self) -> dict:
        supply = self.supply
        device = supply.supply if supply.connected else None
        state = supply.state if device else None
        return {
            "connected": supply.connected,
            "devices": self.supply_devices,
            "identity": device.identity if device else None,
            "settings": device.settings if device else None,
            "output_on": supply.output_on,
            "regulation": state["regulation"] if state else None,
            "trips": state["trips"] if state else [],
            "reading": state["reading"] if state else None,
        }


# ----------------------------------------------------------------------
# what never changes
# ----------------------------------------------------------------------
def _span(name) -> tuple:
    """The calibrated span of one ADC channel, from its two endpoints."""
    decode = telemetry.BY_NAME[name].decode
    ends = (decode(0), decode(telemetry.MAX_ADC_COUNT))
    return min(ends), max(ends)


def _reference_span(name) -> tuple:
    """The measurable span, widened to include zero so a loop can always be
    asked to hold at nothing. Both current channels are bipolar."""
    low, high = _span(name)
    return min(low, 0.0), max(high, 0.0)


def meta() -> dict:
    """The tables a browser builds its page from, sent once per connection."""
    hess = telemetry.DISPLAY_ORDER[telemetry.HESS]
    return {
        "protocol": telemetry.PROTOCOL_VERSION,
        "signals": [
            {"name": s.name, "label": s.label, "group": s.group,
             "heading": _SIGNAL_PICKER[s.name][0], "short": _SIGNAL_PICKER[s.name][1],
             "unit": s.unit, "tip": (
                 f"{s.name}{f' [{s.unit}]' if s.unit else ' (dimensionless)'}\n"
                 f"{s.bits}-bit {'signed' if s.signed else 'unsigned'}, "
                 f"{s.scale}\n{s.source}")}
            for group in telemetry.GROUPS
            for s in (telemetry.BY_NAME[n] for n in telemetry.DISPLAY_ORDER[group])
        ],
        "groups": list(telemetry.GROUPS),
        "readouts": list(hess),
        "spans": {name: _span(name) for name in hess},
        "references": [
            {"name": name, "label": telemetry.BY_NAME[name].label,
             "unit": telemetry.BY_NAME[name].unit,
             "span": _reference_span(name)}
            for name in ("i_sc", "i_bat", "v_bus", "v_sc")
        ],
        "board": {"virtual": [VIRTUAL_PORT_LABEL, VIRTUAL_PORT_ID],
                  "bauds": list(BOARD_BAUD_RATES), "baud": "921600"},
        "control": {
            "architectures": [
                {"name": name,
                 "groups": [{"caption": c, "path": p,
                             "flags": [r[0].name for r in rows]}
                            for c, p, rows in groups],
                 "shared": [r[0].name for r in extra]}
                for name, _f, groups, _t, extra in _ARCHITECTURES],
            "shared": {"caption": _SHARED_GROUP[0], "path": _SHARED_GROUP[1],
                       "flags": [r[0].name for r in _SHARED_GROUP[2]]},
            "flags": {flag.name: {"text": text, "chip": chip}
                      for flag, (_c, text, chip, _t) in _ROWS.items()},
            "gains": [{"key": register.name, "label": label,
                       "converter": converter}
                      for register, label, converter in _GAIN_FIELDS],
            "gain_max": GAIN_MAX,
        },
        "load": {
            "virtual": [VIRTUAL_LOAD_LABEL, VIRTUAL_LOAD_ID],
            "bauds": list(LOAD_BAUD_RATES), "baud": LOAD_DEFAULT_BAUD,
            "modes": [{"name": m.name, "label": m.label, "unit": m.unit,
                       "decimals": m.decimals, "span": m.span(IT8514B),
                       "step": m.step(IT8514B), "hint": MODE_HINTS[m]}
                      for m in MODE_ORDER],
            "presets": [{"name": p.name, "text": p.describe()}
                        for p in PRESETS],
        },
        # No baud rates: a USBTMC device has none, and the card leaves the
        # box out when there is nothing to put in it.
        "supply": {
            "virtual": [VIRTUAL_SUPPLY_LABEL, VIRTUAL_SUPPLY_ID],
            "spans": {key: UDP5080_60.span(key)
                      for key in ("voltage", "current", "ovp", "ocp")},
        },
    }
