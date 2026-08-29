"""Telemetry keys and signal tables, shared with the FPGA firmware.

This module is about the board -> PC direction only. Data packets (KLV keys
1-7) stream raw 12-bit ADC counts and the host applies the calibration (see
calibration.py). That direction is unchanged and validated; nothing here moved
in the protocol rework.

The other direction -- commands, references, configuration -- lives in
framing.py. It used to live here too, as bare opcodes 0x00-0x0F plus a 0x1F
escape hatch, dispatched on the raw value of whatever byte arrived. Selecting a
stream is now a write to register 0x01, and loading a reference is a write to
0x10-0x13, both inside a framed and checksummed nine-byte frame.

The FPGA samples five channels in a fixed order, set by acquisition_subsystem:

    channel 1 -> i_sc      channel 2 -> v_bus     channel 3 -> i_bat
    channel 4 -> v_sc      channel 5 -> v_bat

So the paired commands carry one cascade each: ISC_VBUS is the
supercapacitor current with the bus voltage it regulates, and IBAT_VSC is
the battery current with the supercapacitor voltage it regulates. ALL sends
i_sc, i_bat, v_bus, v_sc, v_bat -- five signals, a 12-byte packet.

v_bat is reachable only through ALL: it has no key of its own, because the
4-bit KLV key field has no free code left below 8. v_bat is appended last, so
the first eight payload bytes of an ALL packet are unchanged from when it
carried four signals. The 4-bit length field also caps any packet at 15 payload
bytes, i.e. seven 16-bit signals; five are used.

Keep get_data_names() and calibration.CALIBRATION_MAP in the same order as
the payload: both are indexed by the signal's position within the packet.
"""
from enum import IntEnum, IntFlag


class Command(IntEnum):
    """Telemetry stream modes -- the values register 0x01 accepts.

    Writing STOP stops the stream. The board rejects anything above ALL with
    Status.RANGE rather than applying it, because a mode the packer has no case
    for would simply stop the telemetry with no indication why.
    """

    STOP = 0
    ISC = 1
    IBAT = 2
    VBUS = 3
    VSC = 4
    ISC_VBUS = 5
    IBAT_VSC = 6
    ALL = 7


VALID_DATA_COMMANDS = {1, 2, 3, 4, 5, 6, 7}


class ControlFlag(IntFlag):
    """Bits of register 0x00, the control configuration word.

    The values are the bit positions the board's control_config bus uses, not a
    compact packing: bit 6 is genuinely unused. Keeping the numbering means
    neither side has to reorder anything, so there is one fewer place to get it
    wrong.

    These replace what used to be physical switches. The board keeps only the
    two PWM enables, which energise the power stages and so must not depend on
    software.

    The board masks this register to sixteen bits (framing.CONFIG_MASK) and
    reports back what it kept, so a value that does not fit comes home visibly
    changed rather than silently truncated. Bits 8-15 are free and no flag
    claims one yet; the width went up before the first of them was needed, so
    that adding one later is a new name here and nothing at all on the wire.
    """

    #: The PI/STC selector: set picks the super-twisting architecture. Live on
    #: the board as it now ships (USE_STC = 1). The board does not report which
    #: architectures it contains, so on an older bitstream this bit still gets
    #: accepted and acknowledged while selecting a controller that was never
    #: built. Knowing which bitstream is loaded is the operator's job.
    #:
    #: Changing it while the power stages are switching is not bumpless: one
    #: architecture's integrator is reset and the other is released from zero
    #: without the PWM stopping. The interface refuses the change while either
    #: PWM enable is closed, which it learns from :class:`BoardStatus`.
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
    #: Firmware side these are the two adaptive_law enables. That module is now
    #: in boost.qsf and compiles, but it is not instantiated and has no
    #: testbench, so nothing acts on these bits yet. The interface greys both
    #: boxes out while framing.ADAPTIVE_LAW_BUILT is False, which is a constant
    #: kept in step with the firmware by hand.
    ADAPTIVE_SC = 1 << 4
    ADAPTIVE_BAT = 1 << 5

    #: Only the bus voltage PI has gain scheduling; the supercapacitor voltage
    #: PI is a fixed-gain module and ignores this bit. PI architecture only.
    GAIN_SCHEDULING = 1 << 7

    #: Which sliding surface each super-twisting controller rides, per
    #: converter. Clear -- the power-up state -- is the plain current surface
    #: ``s = i - i_ref``: the converter follows a current reference and nothing
    #: else, which is how each one is brought up on its own. Set picks the
    #: cross-coupled surface of the published work, which adds a term in the
    #: other converter's state and is what makes the pair regulate the bus.
    #:
    #: Bits 8 and 9, in the converter-1-then-converter-2 order the cascade and
    #: adaptive bits use. They are the first users of the high byte the
    #: configuration word was widened for.
    #:
    #: STC architecture only. Changing one while the power stages are switching
    #: is not bumpless: the surface changes value in a step and the
    #: controller's integrator carries on holding a state that belonged to the
    #: other one. The interface refuses the change while either PWM enable is
    #: closed, which it learns from :class:`BoardStatus`.
    CROSS_SURFACE_SC = 1 << 8
    CROSS_SURFACE_BAT = 1 << 9

    #: Diffeomorphic decoupling: the super-twisting output is read as the
    #: control action of the published work and turned into a duty cycle by
    #: inverting the plant's input matrix, instead of being used as a duty
    #: cycle directly. What it buys is a loop gain that no longer depends on
    #: the operating point.
    #:
    #: Only correct with both cross-coupled surfaces set. The inverse it
    #: applies is the one belonging to those surfaces -- its second channel
    #: divides by a term containing k2, which exists only in the cross surface.
    #: On the plain current surfaces the input gain is a different quantity
    #: entirely, so this would apply the wrong inverse. The interface will not
    #: let the two be selected together.
    #:
    #: It also needs its own gains. See :data:`RECOMMENDED_GAINS`.
    DECOUPLING = 1 << 10


class BoardStatus(IntFlag):
    """Bits of register 0x70, the board's read-only state word.

    Everything here is something the interface cannot decide and cannot infer:
    the board reports it or nobody knows it. Today that is the two PWM enables,
    which are physical switches precisely because energising a power stage must
    not depend on software.

    The interface uses them for one thing: to refuse a configuration change
    that would step the duty cycle while a converter is switching. That
    interlock lives here and not in the firmware, deliberately. A board that
    refused writes according to its own switch positions would be one more way
    to end up with hardware that cannot be talked out of a state, and it has to
    stay operable from a plain terminal.

    Not knowing is treated as switching. The word is polled, and a poll that
    fails leaves the last answer standing rather than swinging the interlock on
    a dropped frame; but a board that has never answered at all is assumed
    live, because the alternative is to unlock the dangerous controls on the
    strength of a question that got no reply.
    """

    #: Converter 1, the supercapacitor side. Firmware ``SW[0]``.
    PWM_SC = 1 << 0
    #: Converter 2, the battery side. Firmware ``SW[1]``.
    PWM_BAT = 1 << 1


#: Bits of :attr:`Register.STATUS` that exist. The rest read back zero and are
#: masked off here so that a future board reporting more does not make an
#: unknown bit look like a closed switch.
STATUS_MASK = 0x0003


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


#: Gain sets that are known to work, by whether the decoupling is engaged.
#:
#: Each is (lambda converter 1, alpha converter 1, lambda converter 2, alpha
#: converter 2), in engineering units.
#:
#: The two are not interchangeable and there is no single factor between them
#: -- the ratio came out 0.71 on one channel and 1.35 on the other -- so the
#: firmware cannot rescale one set into the other and somebody has to choose.
#: That is what the interface offers them for.
#:
#: Both come from simulation, and they are starting points rather than
#: tunings. The decoupled set is the published work's, divided by the 2^shift
#: the decoupling normalises with; it holds the bus to 47.94 V against a 48 V
#: reference. The other comes from a gain sweep against a single operating
#: point on a simplified plant -- it is the weaker of the two claims, and the
#: reason this is a button an operator presses rather than something that
#: happens on its own.
#: Held as the raw register words rather than as engineering units, so that
#: what gets written is bit-for-bit the constant the firmware documents. Going
#: through a float and back rounds some of them off by one count.
RECOMMENDED_GAINS = {
    False: (0x00000800, 0x0000A000, 0x00000800, 0x0000A000),
    True:  (0x0001FA4,  0x00278D0,  0x0000A60,  0x00067C2),
}
