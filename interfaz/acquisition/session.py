"""Starting and stopping a telemetry capture, the same way for both workers.

The handshake is short but every step of it matters, and getting one wrong
produces data that looks fine and is not:

1. **Stop first.** The board refuses a change of selection while telemetry is
   running (``Status.BUSY``), because changing the plan mid-capture would put
   rows of two different shapes on the wire with nothing to tell them apart.
2. **Send the selection and check what came back.** The board reports the mask
   it actually kept. A mask that came home changed means the two sides disagree
   about the signal table, and every row after that would be misread.
3. **Ask for the divider.** The board decides the sampling period, not the PC.
   Whatever it answers is what the time axis is built from -- the value this
   side predicts is only used to notice a disagreement.
4. **Start, and confirm.** An unacknowledged start leaves the window saying
   "capturing" over a plot that will never move.

On the way out, the board's dropped-row counter is read. It is the only thing
that can tell you the time axis is wrong, because a row that never arrived
leaves no other trace.
"""
from interfaz.serial_protocol import telemetry
from interfaz.serial_protocol.framing import Register


class TelemetryError(IOError):
    """The board would not start a capture on the terms it was asked for."""


def start(port, mask: int, timeout: float = 0.25):
    """Configure the board and start telemetry.

    Returns ``(divider, warning)``: the divider the board reported, and either
    ``None`` or a message worth putting in front of the operator.

    Raises :class:`TelemetryError` if the board did not answer, refused, or
    accepted something other than what was asked for.
    """
    if not mask:
        raise TelemetryError("select at least one signal")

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

    # The board's number governs. Ours only exists so that a disagreement is
    # visible instead of silently producing a wrong time axis.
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
