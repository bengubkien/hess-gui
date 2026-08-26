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
from enum import IntEnum, IntFlag
from struct import pack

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

#: Configuration writes, host -> board only.
#:
#: This direction of the link has never been KLV: it carries bare bytes with no
#: sync, key or length. A configuration write is the reference-write pattern
#: with a register address in front:
#:
#:     0x1F | address | value[31:24] | value[23:16] | value[15:8] | value[7:0]
#:
#: 0x1F sits above the 0-15 range of every existing command, so it cannot be
#: mistaken for one. Send the whole thing in a single write(): split across two
#: USB transactions the adapter inserts 1-16 ms between them, and the board
#: gives up on an unfinished sequence after 100 ms.
CONFIG_CMD = 0x1F

#: Only register 0 exists so far. The rest of the address space is reserved for
#: controller gains, so adding them later needs no protocol change.
CONFIG_ADDR_FLAGS = 0x00


class ControlFlag(IntFlag):
    """Bits of configuration register 0, the control configuration word.

    The values are the bit positions the board's control_config bus uses, not a
    compact packing: bits 4-6 are genuinely unused. Keeping the numbering means
    neither side has to reorder anything, so there is one fewer place to get it
    wrong.

    These replace what used to be physical switches. The board keeps only the
    two PWM enables, which energise the power stages and so must not depend on
    software.
    """

    #: The PI/STC selector: set picks the super-twisting architecture. The
    #: firmware ignores it while its USE_STC parameter is 0, which is how the
    #: board ships today -- the super-twisting branch is inside a generate that
    #: does not elaborate, so nothing downstream of this bit exists yet.
    CONTROLLER_STC = 1 << 0

    #: Converter 1: cascade closed, i.e. the bus voltage PI generates the
    #: supercapacitor current reference. Cleared, the current loop follows the
    #: reference written from here instead.
    #:
    #: PI architecture only. The super-twisting surfaces take the external
    #: references directly and never pass through the cascade mux, so this bit
    #: means nothing once CONTROLLER_STC is set.
    CASCADE_VBUS = 1 << 1

    #: Converter 2: same, for the supercapacitor voltage PI and the battery
    #: current loop. PI architecture only, for the same reason.
    CASCADE_VSC = 1 << 2

    #: Architecture independent: the feedforward term is summed into the duty
    #: cycle after the PI/STC mux, in duty_cycle_calculator, so it applies to
    #: whichever law produced the feedback term.
    FEEDFORWARD = 1 << 3

    #: Adaptive gain law, per converter: the super-twisting gains follow the
    #: adaptation law instead of staying at their fixed tuned values. Bits 4
    #: and 5 keep the converter-1-then-converter-2 order the cascade bits use.
    #: STC architecture only.
    #:
    #: Firmware side these are the two adaptive_law enables. That module is in
    #: the repository but is not instantiated, is not in boost.qsf and has no
    #: testbench, so nothing acts on these bits yet either.
    ADAPTIVE_SC = 1 << 4
    ADAPTIVE_BAT = 1 << 5

    #: Only the bus voltage PI has gain scheduling; the supercapacitor voltage
    #: PI is a fixed-gain module and ignores this bit. PI architecture only.
    GAIN_SCHEDULING = 1 << 7


def config_write(address: int, value: int) -> bytes:
    """Bytes of one configuration register write, ready for a single write()."""
    return (pack('B', CONFIG_CMD) + pack('B', address & 0xFF)
            + pack('>I', value & 0xFFFFFFFF))


def control_config_write(flags: int) -> bytes:
    """Bytes that write the control configuration word (register 0)."""
    return config_write(CONFIG_ADDR_FLAGS, int(flags))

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
