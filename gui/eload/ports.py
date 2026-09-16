"""What goes in the load card's port combo.

The same real devices the board's list offers -- the load arrives over
USB-over-IP exactly as the FPGA does, and nothing in a descriptor says which of
the two is on the other end -- with the synthetic load on the end.

Nothing stops the same port being picked in both cards, and nothing usefully
could: the second open fails, which says the port is taken, while a list that
hid the other card's selection would hide a port that is merely selected.
"""
from gui.eload.virtual_load import VIRTUAL_LOAD_ID, VIRTUAL_LOAD_LABEL
from gui.serial_protocol.ports import real_ports


def load_ports() -> list:
    """``(label, port_name)`` for every port the load could be on."""
    return real_ports() + [(VIRTUAL_LOAD_LABEL, VIRTUAL_LOAD_ID)]
