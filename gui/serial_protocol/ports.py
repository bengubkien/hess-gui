"""What goes in the port combo box: real devices, filtered and labelled.

Run this module directly to print the identifiers of everything attached, which
is how you fill in FRIENDLY_NAMES for a new adapter::

    python -m gui.serial_protocol.ports
"""
import platform

from PyQt6.QtSerialPort import QSerialPortInfo

from gui.serial_protocol.virtual_port import VIRTUAL_PORT_ID, VIRTUAL_PORT_LABEL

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


def is_placeholder(port_name: str) -> bool:
    """True for the legacy /dev/ttyS* nodes Linux exposes unconditionally.

    A stock kernel offers ttyS0 through ttyS31 whether or not a UART is behind
    any of them, which buries the one port that matters. USB adapters
    enumerate as ttyUSB* or ttyACM*, so nothing real is lost -- except a
    genuine motherboard RS-232 header, which would also be hidden.
    """
    if platform.system() != 'Linux':
        return False
    return port_name.startswith('ttyS') and port_name[4:].isdigit()


def label_for(info: QSerialPortInfo) -> str:
    """Human-readable name for a port, preferring an explicit alias."""
    name = info.portName()
    if info.hasVendorIdentifier() and info.hasProductIdentifier():
        alias = FRIENDLY_NAMES.get((info.vendorIdentifier(), info.productIdentifier()))
        if alias:
            return f"{alias} ({name})"
    description = info.description()
    if description:
        return f"{description} ({name})"
    return name


def device_path(port_name: str) -> str:
    """What to hand to pyserial for a name taken from the port list.

    Qt lists ports by bare name -- ``ttyUSB0``, ``COM3`` -- and on Windows the
    bare name is what gets opened. On Linux it is not: pyserial takes the name
    as a path, so a bare ``ttyUSB0`` is looked for in the working directory and
    fails with "No such file or directory". Both cards open ports through here,
    so the two cannot disagree about it again -- the load's card once did, and
    worked on Windows while failing on every Linux machine.
    """
    if platform.system() == 'Linux' and not port_name.startswith('/'):
        return '/dev/' + port_name
    return port_name


def real_ports() -> list:
    """``(label, port_name)`` for every device actually attached.

    No synthetic device appended: both port lists -- the board's and the
    load's -- end with their own, so what they share is the real hardware.
    """
    return [(label_for(info), info.portName())
            for info in QSerialPortInfo.availablePorts()
            if not is_placeholder(info.portName())]


def available_ports() -> list:
    """``(label, port_name)`` for every selectable port, test device last.

    The label is what the user sees; the port name is what gets opened, so
    renaming a board in the UI cannot change which device is addressed.
    """
    return real_ports() + [(VIRTUAL_PORT_LABEL, VIRTUAL_PORT_ID)]


if __name__ == '__main__':
    for _info in QSerialPortInfo.availablePorts():
        _vid = f"0x{_info.vendorIdentifier():04x}" if _info.hasVendorIdentifier() else "-"
        _pid = f"0x{_info.productIdentifier():04x}" if _info.hasProductIdentifier() else "-"
        _hidden = " [hidden]" if is_placeholder(_info.portName()) else ""
        print(f"{_info.portName():14} vid={_vid:8} pid={_pid:8} "
              f"{_info.description()!r} {_info.manufacturer()!r}{_hidden}")
