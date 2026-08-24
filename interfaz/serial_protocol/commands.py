"""KLV command codes shared with the FPGA firmware.

Data commands (1-7) stream raw 12-bit ADC counts; the host applies the
calibration (see calibration.py). Reference commands (8-11) write a
reference, and refresh commands (12-15) read one back.

The FPGA samples five channels in a fixed order, set by acquisition_subsystem:

    channel 1 -> i_sc      channel 2 -> v_bus     channel 3 -> i_bat
    channel 4 -> v_sc      channel 5 -> v_bat

So the paired commands carry one cascade each: ISC_VBUS is the
supercapacitor current with the bus voltage it regulates, and IBAT_VSC is
the battery current with the supercapacitor voltage it regulates. ALL sends
i_sc, i_bat, v_bus, v_sc, v_bat -- five signals, a 12-byte packet.

v_bat is reachable only through ALL: it has no command of its own, because
the 4-bit KLV key field has no free code left. v_bat is appended last, so the
first eight payload bytes of an ALL packet are unchanged from when it carried
four signals. The 4-bit length field also caps any packet at 15 payload
bytes, i.e. seven 16-bit signals; five are used.

Keep get_data_names() and calibration.CALIBRATION_MAP in the same order as
the payload: both are indexed by the signal's position within the packet.
"""
from enum import IntEnum

class Command(IntEnum):
    STOP = 0
    ISC = 1
    IBAT = 2
    VBUS = 3
    VSC = 4
    ISC_VBUS = 5
    IBAT_VSC = 6
    ALL = 7
    
    # Reference commands
    REF_ISC = 8
    REF_IBAT = 9
    REF_VSC = 10
    REF_VBUS = 11
    
    # Refresh commands
    REFRESH_ISC = 12
    REFRESH_IBAT = 13
    REFRESH_VSC = 14
    REFRESH_VBUS = 15

VALID_DATA_COMMANDS = {1, 2, 3, 4, 5, 6, 7}

def is_valid_command(cmd_val: int) -> bool:
    return cmd_val in VALID_DATA_COMMANDS

#: What each data command carries, in payload order: (display name, short
#: label). One table, so the GUI and the command-line tools in tools/ cannot
#: drift apart -- they used to keep private copies, and a packet gaining a
#: signal silently broke the ones that were not updated.
_SIGNALS = {
    Command.ISC:      [("Supercapacitor current",  "I_sc")],
    Command.IBAT:     [("Battery current",         "I_bat")],
    Command.VBUS:     [("Bus voltage",             "V_bus")],
    Command.VSC:      [("Supercapacitor voltage",  "V_sc")],
    Command.ISC_VBUS: [("Supercapacitor current",  "I_sc"),
                       ("Bus voltage",             "V_bus")],
    Command.IBAT_VSC: [("Battery current",         "I_bat"),
                       ("Supercapacitor voltage",  "V_sc")],
    Command.ALL:      [("Supercapacitor current",  "I_sc"),
                       ("Battery current",         "I_bat"),
                       ("Bus voltage",             "V_bus"),
                       ("Supercapacitor voltage",  "V_sc"),
                       ("Battery voltage",         "V_bat")],
}


def get_data_names(command: int) -> list[str]:
    """Display names of the signals in a data packet, in payload order."""
    return [name for name, _ in _SIGNALS.get(command, ())]


def get_short_names(command: int) -> list[str]:
    """Short column labels for the same signals, for tabular output."""
    return [short for _, short in _SIGNALS.get(command, ())]
