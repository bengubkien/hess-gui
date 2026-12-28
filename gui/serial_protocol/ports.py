"""@brief Serial port discovery and USB adapter friendly naming.
@ingroup serial_protocol

Run directly to inspect attached VID/PID descriptors for `FRIENDLY_NAMES`:

@verbatim
    python -m gui.serial_protocol.ports
@endverbatim
"""
from serial.tools import list_ports

## `(vid, pid)` -> human-readable device name shown in port selectors.
FRIENDLY_NAMES = {
    (0x10c4, 0xea60): "DE10-Lite",   # Silicon Labs CP2102
    (0x067b, 0x2303): "IT8514B",     # Prolific PL2303 on the electronic load
}


def real_ports() -> list:
    """Return `(label, device)` for every attached serial port.

    The label is shown in the UI while `device` is what gets opened, so
    friendly names cannot alter device addressing.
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
