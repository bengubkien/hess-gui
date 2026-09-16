"""Pure helpers shared by CSV export and its tests.

This module has no Qt or serial dependencies, so trigger behaviour and
column selection can be verified without the GUI runtime installed.

The time column is ``n * Ts``, with ``n`` counted from the packet stream and
``Ts`` from the board's own divider. Host arrival times are not usable: the
USB serial adapter delivers bytes in batches and holds each one for 1-16 ms.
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
