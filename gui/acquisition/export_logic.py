"""Pure helpers shared by CSV export and its tests.

This module deliberately has no Qt or serial dependencies.  Trigger behavior
and column selection can therefore be verified on development machines that do
not have the GUI runtime installed.

``interpolated_timestamps`` used to live here: it spread a batch of samples
over the wall-clock interval in which the host happened to read them. That was
never a measurement of anything -- the USB serial adapter delivers bytes in
batches and holds each one between 1 and 16 ms -- and it is gone. The FPGA now
fixes the sampling instant and publishes its divider, so the time column is
``n * Ts`` with ``n`` counted from the packet stream.
"""

VALID_TRIGGER_EDGES = frozenset({"rising", "falling"})


def ordered_signal_subset(available, requested):
    """Return requested signals in packet order, rejecting unknown names."""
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
