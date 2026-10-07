"""What goes in the port lists: real devices, labelled.

Run this module directly to print the identifiers of everything attached, which
is how you fill in FRIENDLY_NAMES for a new adapter::

    python -m gui.serial_protocol.ports

pyserial already leaves out the legacy ``/dev/ttyS*`` nodes Linux exposes
whether or not a UART is behind them, and hands back full device paths, so
what is listed here can be opened as it stands on every platform.
"""
from serial.tools import list_ports

#: (vendor id, product id) -> what to call the board in the UI.
#:
#: The USB descriptors name the bridge chip, not the thing it is soldered to,
#: so "FT232R USB UART" is as close as the OS gets to "DE10-Lite". Add the ids
#: of the adapter on the bench and the port list says the board name instead.
FRIENDLY_NAMES = {
    # (0x0403, 0x6001): "DE10-Lite",   # FTDI FT232R
    # (0x10c4, 0xea60): "DE10-Lite",   # Silicon Labs CP2102
    # (0x1a86, 0x7523): "DE10-Lite",   # WCH CH340
}


def real_ports() -> list:
    """``(label, device)`` for every device actually attached.

    The label is what the user sees; the device is what gets opened, so
    renaming a board in the UI cannot change which device is addressed. Both
    instruments pick from this one list, each with its own synthetic device
    appended by the interface.
    """
    out = []
    for info in sorted(list_ports.comports(), key=lambda p: p.device):
        name = FRIENDLY_NAMES.get((info.vid, info.pid)) or (
            info.description if info.description not in (None, "", "n/a")
            else None)
        out.append((f"{name} ({info.name})" if name else info.device,
                    info.device))
    return out


if __name__ == '__main__':
    for _info in list_ports.comports():
        _vid = f"0x{_info.vid:04x}" if _info.vid is not None else "-"
        _pid = f"0x{_info.pid:04x}" if _info.pid is not None else "-"
        print(f"{_info.device:14} vid={_vid:8} pid={_pid:8} "
              f"{_info.description!r} {_info.manufacturer!r}")
