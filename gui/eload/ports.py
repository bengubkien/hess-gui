"""What goes in the load card's port combo.

The same devices the board's list offers -- the load arrives over USB-over-IP
exactly as the FPGA does, so there is one set of real ports and no way to tell
from the descriptor which of the two is on the other end -- with the synthetic
load on the end instead of the synthetic board.

Nothing stops the same port being picked in both cards. Nothing usefully could:
the two cards open different handles and the second open fails, which says the
port is taken rather clearly, and a list that hid whatever the other card had
selected would hide a port that is merely selected and not connected.
"""
from gui.eload.virtual_load import VIRTUAL_LOAD_ID, VIRTUAL_LOAD_LABEL
from gui.serial_protocol.ports import real_ports


def load_ports() -> list:
    """``(label, port_name)`` for every port the load could be on."""
    return real_ports() + [(VIRTUAL_LOAD_LABEL, VIRTUAL_LOAD_ID)]
