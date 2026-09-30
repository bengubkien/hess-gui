"""Starting and stopping a telemetry capture, the same way for both workers.

Order matters -- get a step wrong and the result looks fine but is not:

First verify the mapping version (0x71); matching mask widths alone cannot
detect exchanged converter identities.

1. **Stop first.** The board refuses a selection change while telemetry is
   running (``Status.BUSY``), since two row shapes on the wire at once would
   be indistinguishable.
2. **Send the selection, check the reply.** The board echoes the mask it
   kept; a changed mask means firmware and interface disagree about the
   signal table, and every later row would be misread.
3. **Ask for the divider.** The board sets the sampling period, not the PC --
   the reply is what the time axis is built from.
4. **Start, and confirm.** An unacknowledged start leaves the window saying
   "capturing" over a plot that never moves.

On the way out, read the board's dropped-row counter: it is the only sign
that the time axis is wrong, since a row that never arrived leaves no trace.
"""
from gui.serial_protocol import telemetry
from gui.serial_protocol.framing import Register


class TelemetryError(IOError):
    """The board would not start a capture on the terms it was asked for."""


def verify_protocol(port, timeout: float = 0.25):
    """Refuse telemetry whose numbered signals belong to an older mapping."""
    answer = port.read_register(Register.PROTOCOL, timeout=timeout)
    if (answer is None or not answer.ok
            or answer.value != telemetry.PROTOCOL_VERSION):
        raise TelemetryError(
            "incompatible converter mapping: load firmware for protocol "
            f"{telemetry.PROTOCOL_VERSION} (battery 1, supercapacitor 2)")


def start(port, mask: int, timeout: float = 0.25):
    """Configure the board and start telemetry.

    Returns ``(divider, warning)``: the divider the board reported, and either
    ``None`` or a message worth putting in front of the operator.

    Raises :class:`TelemetryError` if the board did not answer, refused, or
    accepted something other than what was asked for.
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
