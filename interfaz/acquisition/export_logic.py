"""Pure helpers shared by CSV export and its tests.

This module deliberately has no Qt or serial dependencies.  Trigger behavior
and column selection can therefore be verified on development machines that do
not have the GUI runtime installed.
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


def interpolated_timestamps(previous_time, current_time, count):
    """Spread a host-read batch over its observed wall-clock interval."""
    if count <= 0:
        return []
    span = (current_time - previous_time) / count
    return [previous_time + n * span for n in range(1, count + 1)]
