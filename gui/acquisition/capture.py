"""One telemetry capture: live streaming, or an export to CSV.

Both are the same wire path -- start the board, read rows, stop the board --
and an export only adds a file, a duration and an optional trigger. So there is
one worker, and streaming is an export with nowhere to write.

Starting and stopping, in an order that matters -- get a step wrong and the
result looks fine but is not:

0. **Check the mapping version** (0x71). Matching mask widths alone cannot
   detect exchanged converter identities.
1. **Stop first.** The board refuses a selection change while telemetry is
   running (``Status.BUSY``), since two row shapes on the wire at once would
   be indistinguishable.
2. **Send the selection, check the reply.** The board echoes the mask it
   kept; a changed mask means firmware and interface disagree about the
   signal table, and every later row would be misread.
3. **Ask for the divider.** The board sets the sampling period, not the PC --
   the reply is what the time axis is built from.
4. **Start, and confirm.** An unacknowledged start leaves the interface saying
   "capturing" over a plot that never moves.

On the way out, read the board's dropped-row counter: it is the only sign that
the time axis is wrong, since a row that never arrived leaves no trace.

Time is ``t = n * Ts``, with ``n`` counted from the packet stream and ``Ts``
from the board's own divider. Host arrival times are not usable: the USB serial
adapter delivers bytes in batches and holds each one for 1-16 ms.
"""
import csv
import datetime
import json
import threading
import time
from pathlib import Path
from typing import NamedTuple, Optional

from gui.acquisition.row_assembler import RowAssembler
from gui.serial_protocol import telemetry
from gui.serial_protocol.framing import Register

#: Cap on how often a sample is handed to the display. Every row still reaches
#: the file; at up to 12 kHz, decoding every row only to throw it away would
#: starve everything else.
PLOT_HZ = 50.0

VALID_TRIGGER_EDGES = frozenset({"rising", "falling"})


class TelemetryError(IOError):
    """The board would not start a capture on the terms it was asked for."""


# ----------------------------------------------------------------------
# pure helpers
# ----------------------------------------------------------------------
def ordered_signal_subset(available, requested):
    """Return requested signals in ``available`` order, rejecting unknowns."""
    available = tuple(available)
    requested = tuple(dict.fromkeys(requested))
    unknown = set(requested) - set(available)
    if unknown:
        raise ValueError(f"unknown signal(s): {', '.join(sorted(unknown))}")
    return [name for name in available if name in requested]


def threshold_crossed(previous, current, level, edge):
    """Whether two consecutive samples cross ``level`` in ``edge`` direction."""
    if edge == "rising":
        return previous < level <= current
    if edge == "falling":
        return previous > level >= current
    raise ValueError(f"unknown trigger edge: {edge!r}")


# ----------------------------------------------------------------------
# board session
# ----------------------------------------------------------------------
def verify_protocol(port, timeout: float = 0.25):
    """Refuse telemetry whose numbered signals belong to an older mapping."""
    answer = port.read_register(Register.PROTOCOL, timeout=timeout)
    if (answer is None or not answer.ok
            or answer.value != telemetry.PROTOCOL_VERSION):
        raise TelemetryError(
            "incompatible converter mapping: load firmware for protocol "
            f"{telemetry.PROTOCOL_VERSION} (battery 1, supercapacitor 2)")


def start(port, mask: int, timeout: float = 0.25):
    """Configure the board and start telemetry; see the module docstring.

    Returns ``(divider, warning)``: the divider the board reported, and either
    ``None`` or a message worth putting in front of the operator. Raises
    :class:`TelemetryError` if the board did not answer, refused, or accepted
    something other than what was asked for.
    """
    if not mask:
        raise TelemetryError("select at least one signal")

    verify_protocol(port, timeout)

    # Idempotent: stopping something already stopped is a write of 0 over a 0.
    port.write_register(Register.STREAM, 0, timeout=timeout)
    port.reset_stream()

    reply = port.write_register(Register.TELEM_SEL, mask, timeout=timeout)
    if reply is None:
        raise TelemetryError("the board did not acknowledge the signal selection")
    if not reply.ok:
        raise TelemetryError(
            f"the board refused the signal selection: {reply.describe()}")
    if reply.value != mask:
        raise TelemetryError(
            f"the board kept a different selection ({reply.value:#06x}) than "
            f"the one sent ({mask:#06x}); firmware and interface disagree "
            f"about the signal table")

    answer = port.read_register(Register.TELEM_DIV, timeout=timeout)
    if answer is None:
        raise TelemetryError("the board did not report its sampling divider")
    divider = answer.value
    if divider <= 0:
        raise TelemetryError(f"the board reported a nonsensical divider "
                             f"({divider})")

    # The board's number governs; ours exists only to flag a disagreement.
    warning = None
    predicted = telemetry.divider(mask)
    if divider != predicted:
        warning = (f"the board samples at {telemetry.LOOP_HZ / divider:.1f} Hz "
                   f"(divider {divider}), not the {predicted} this interface "
                   f"expected. Using the board's. Check the firmware version.")

    started = port.write_register(Register.STREAM, 1, timeout=timeout)
    if started is None:
        raise TelemetryError("the board did not acknowledge the start command")
    if not started.ok:
        raise TelemetryError(
            f"the board refused to start: {started.describe()}")

    return divider, warning


def stop(port, timeout: float = 0.25):
    """Stop telemetry and return the board's dropped-row count, or ``None``.

    Called on every exit path, including ones already handling a failure, so it
    never raises: a board that stopped answering must not turn tearing down a
    capture into another stall.
    """
    dropped = None
    try:
        port.write_register(Register.STREAM, 0, timeout=timeout)
        answer = port.read_register(Register.TELEM_DROPS, timeout=timeout)
        if answer is not None and answer.ok:
            dropped = answer.value
    except Exception:
        pass
    try:
        port.reset_stream()
    except Exception:
        pass
    return dropped


# ----------------------------------------------------------------------
# the worker
# ----------------------------------------------------------------------
class Export(NamedTuple):
    """What turns a capture into a file."""

    #: Seconds of board time to record, counted from the first row written.
    duration: float
    #: CSV columns: a subset of the capture's selection.
    columns: tuple
    directory: Path
    #: ``(channel, edge, level)`` to wait for before recording, or None.
    trigger: Optional[tuple] = None


class Capture(threading.Thread):
    """Run one capture on its own thread, reporting through three callbacks.

    on_sample(t, values)  -- the newest row, at most PLOT_HZ times a second
    on_status(text, level) -- something to put in front of the operator
    on_finished(filename) -- once, last; the CSV path, or None

    The callbacks run on this thread. The thread owns the port's read side for
    its whole life: anyone else wanting a register reply sends the frame and
    drains :meth:`HessSerialPort.take_responses` instead of reading.
    """

    def __init__(self, port, mask, on_sample, on_status, on_finished,
                 export: Optional[Export] = None):
        super().__init__(daemon=True, name="capture")
        self.port = port
        self.mask = mask
        self.export = export
        self.on_sample = on_sample
        self.on_status = on_status
        self.on_finished = on_finished
        self._halt = threading.Event()
        #: The sampling period the board reported, once it has answered.
        self.period = 0.0

    def stop(self):
        self._halt.set()

    def _rows(self, assembler):
        return assembler.feed(
            self.port.read_packets(accept_keys=assembler.keys))

    # ------------------------------------------------------------------
    def run(self):
        assembler = RowAssembler(self.mask)
        export = self.export
        filename = None
        handle = None
        written = 0
        completed = False
        columns = []
        try:
            if export is not None:
                columns = ordered_signal_subset(
                    telemetry.display_order(telemetry.names_of(self.mask)),
                    export.columns)
                if not columns:
                    raise ValueError("select at least one signal to export")
                if export.duration <= 0:
                    raise ValueError("export duration must be greater than zero")

            divider, warning = start(self.port, self.mask)
            if warning:
                self.on_status(warning, "info")
            self.period = telemetry.period_from_divider(divider)

            # The first row kept is t = 0, whether that is the first row of the
            # capture or the one that crossed the trigger. Rows consumed while
            # waiting for a trigger are not part of the capture and must not
            # push the origin forward -- that would start the CSV at a nonzero
            # time and, once the wait outlasted the requested duration, end the
            # export before a row was written.
            pending = []
            if export is not None and export.trigger:
                pending = self._wait_for_trigger(assembler, *export.trigger)
                if pending is None:
                    return

            writer = None
            if export is not None:
                stem = datetime.datetime.now().strftime("%Y-%m-%d-%H_%M_%S_%f")
                filename = str(Path(export.directory) / f"{stem}.csv")
                handle = open(filename, "w", encoding="utf-8", newline="")
                writer = csv.writer(handle)
                writer.writerow(["Time [s]"] + [telemetry.column_label(n)
                                                for n in columns])

            origin = None
            last_emit = 0.0
            warned_backlog = False
            while not self._halt.is_set():
                batch = pending or self._rows(assembler)
                pending = []
                if not batch:
                    continue
                if origin is None:
                    origin = batch[0].slot

                done = False
                if writer is not None:
                    for sample in batch:
                        # The board's sampling slot, not the number of rows
                        # written: a row the board sent and we could not use
                        # still consumed a tick, and that gap belongs in the
                        # time column. Closing it up would slide every later
                        # sample earlier and compress the transient.
                        stamp = (sample.slot - origin) * self.period
                        if stamp > export.duration:
                            done = True
                            break
                        values = telemetry.decode_row(sample.raw)
                        writer.writerow([f"{stamp:.9f}"] +
                                        [f"{values[n]:.6f}" for n in columns])
                        written += 1

                now = time.perf_counter()
                if now - last_emit >= 1.0 / PLOT_HZ:
                    stamp = (batch[-1].slot - origin) * self.period
                    if export is not None:
                        stamp = min(stamp, export.duration)
                    self.on_sample(stamp, telemetry.decode_row(batch[-1].raw))
                    last_emit = now

                if not warned_backlog and self.port.backlog > 32768:
                    warned_backlog = True
                    self.on_status("Serial backlog growing: the display may "
                                   "lag behind the board.", "info")
                if done:
                    break

            completed = True
        except Exception as exc:
            what = "CSV export" if export is not None else "streaming"
            self.on_status(f"Error during {what}: {exc}", "error")
        finally:
            if handle is not None:
                handle.close()
            dropped = stop(self.port)
            if export is not None and completed:
                self._write_metadata(filename, columns, written, dropped)
            self._report(assembler, written if export else None, dropped)
            self.on_finished(filename if export is not None and completed
                             else None)

    # ------------------------------------------------------------------
    def _wait_for_trigger(self, assembler, channel, edge, level):
        """Wait for an exact channel crossing and keep the crossing row."""
        if edge not in VALID_TRIGGER_EDGES:
            raise ValueError("select a rising or falling trigger edge")
        if channel not in telemetry.names_of(self.mask):
            raise ValueError(f"trigger channel is not acquired: {channel!r}")

        self.on_status(f"Waiting for {channel} trigger...", "info")
        previous = None
        decode = telemetry.BY_NAME[channel].decode
        while not self._halt.is_set():
            batch = self._rows(assembler)
            for index, sample in enumerate(batch):
                current = decode(sample.raw[channel])
                if previous is not None and threshold_crossed(
                        previous, current, float(level), edge):
                    self.on_status("Trigger activated!", "success")
                    # Keep the crossing row and everything already read after
                    # it instead of silently dropping the batch tail.
                    return batch[index:]
                previous = current
        return None

    def _write_metadata(self, csv_path, columns, rows, dropped):
        """Everything needed to reproduce the conversion, beside the CSV.

        A sidecar rather than comment lines in the CSV itself, so the file
        stays something any tool can open without skipping a preamble.
        """
        meta = {
            "protocol_version": telemetry.PROTOCOL_VERSION,
            "captured": datetime.datetime.now().isoformat(timespec="seconds"),
            "loop_hz": telemetry.LOOP_HZ,
            "sampling_divider": round(self.period * telemetry.LOOP_HZ),
            "sampling_period_s": self.period,
            "sampling_hz": (1.0 / self.period) if self.period else None,
            "requested_duration_s": self.export.duration,
            "rows": rows,
            "board_dropped_rows": dropped,
            "selection_mask": self.mask,
            "columns": [
                {
                    "name": name,
                    "header": telemetry.column_label(name),
                    "unit": telemetry.BY_NAME[name].unit,
                    "raw_bits": telemetry.BY_NAME[name].bits,
                    "signed": telemetry.BY_NAME[name].signed,
                    "scale": telemetry.BY_NAME[name].scale,
                    "firmware_source": telemetry.BY_NAME[name].source,
                }
                for name in columns
            ],
            "chunks": [
                {"key": c.key, "signals": list(c.signals),
                 "payload_bytes": c.payload_len}
                for c in telemetry.plan(self.mask)
            ],
        }
        with open(Path(csv_path).with_suffix(".meta.json"), "w",
                  encoding="utf-8") as handle:
            json.dump(meta, handle, indent=2)

    def _report(self, assembler, rows, dropped):
        """Say how healthy the link was. ``rows`` is None for a stream."""
        health = []
        if self.port.frames_dropped:
            health.append(f"{self.port.frames_dropped} frame(s) dropped")
        if self.port.overflows:
            health.append(f"{self.port.overflows} serial buffer overflow(s)")
        if assembler.partial_rows:
            health.append(f"{assembler.partial_rows} partial row(s) discarded")
        if assembler.bad_rows:
            health.append(f"{assembler.bad_rows} out-of-range row(s)")
        if rows is not None:
            note = f" ({', '.join(health)})" if health else ""
            self.on_status(f"Captured {rows} samples{note}.", "success")
        elif health:
            self.on_status(", ".join(health) + ".", "info")

        # Separate and phrased as a warning: it is the one fault that corrupts
        # the time axis rather than just costing samples.
        if dropped:
            self.on_status(
                f"The board dropped {dropped} row(s): the time axis past the "
                f"first drop is shifted. Select fewer signals.", "error")
