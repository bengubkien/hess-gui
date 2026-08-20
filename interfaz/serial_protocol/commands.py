"""KLV command codes shared with the FPGA firmware.

Data commands (1-7) stream raw 12-bit ADC counts; the host applies the
calibration (see calibration.py). Reference commands (8-11) write a
reference, and refresh commands (12-15) read one back.

The FPGA samples five channels in a fixed order, set by acquisition_subsystem:

    channel 1 -> i_sc      channel 2 -> v_bus     channel 3 -> i_bat
    channel 4 -> v_sc      channel 5 -> v_bat     (v_bat is not telemetered)

So the paired commands carry one cascade each: ISC_VBUS is the
supercapacitor current with the bus voltage it regulates, and IBAT_VSC is
the battery current with the supercapacitor voltage it regulates. ALL sends
them in channel order: i_sc, i_bat, v_bus, v_sc.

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

def get_data_names(command: int) -> list[str]:
    if command == Command.ISC:
        return ["Supercapacitor current"]
    elif command == Command.IBAT:
        return ["Battery current"]
    elif command == Command.VBUS:
        return ["Bus voltage"]
    elif command == Command.VSC:
        return ["Supercapacitor voltage"]
    elif command == Command.ISC_VBUS:
        return ["Supercapacitor current", "Bus voltage"]
    elif command == Command.IBAT_VSC:
        return ["Battery current", "Supercapacitor voltage"]
    elif command == Command.ALL:
        return ["Supercapacitor current", "Battery current", "Bus voltage", "Supercapacitor voltage"]
    return []
