"""Control-configuration bits and board status, shared with the FPGA firmware.

How the board is *configured*: the control configuration word (register 0x00),
the read-only state word (0x70), and the gain sets that are known to work.
Commands, references and framing live in framing.py; what a telemetry packet
contains is a property of the selection and lives in telemetry.py.
"""
from enum import IntFlag


class ControlFlag(IntFlag):
    """Bits of register 0x00, the control configuration word.

    The values are the bit positions of the board's control_config bus, not a
    compact packing -- bit 6 is genuinely unused -- so neither side has to
    reorder anything.

    The board masks the register to sixteen bits (framing.CONFIG_MASK) and
    reports back what it kept, so a value that does not fit comes home visibly
    changed rather than silently truncated. Bits 8-15 are free.
    """

    #: The PI/STC selector: set picks the super-twisting architecture. Live on
    #: the board as it ships (USE_STC = 1). The board does not report which
    #: architectures it contains, so on an older bitstream this bit is still
    #: accepted while selecting a controller that was never built -- knowing
    #: which bitstream is loaded is the operator's job.
    #:
    #: Changing it while the power stages are switching is not bumpless: one
    #: architecture's integrator is reset and the other released from zero
    #: without the PWM stopping. The interface refuses the change while either
    #: PWM enable is closed, which it learns from :class:`BoardStatus`.
    CONTROLLER_STC = 1 << 0

    #: Converter 2: cascade closed, i.e. the bus voltage PI generates the
    #: supercapacitor current reference. Cleared, the current loop follows the
    #: reference written from here instead.
    #:
    #: PI architecture only. The super-twisting surfaces take the external
    #: references directly and never pass through the cascade mux.
    CASCADE_VBUS = 1 << 1

    #: Converter 1: same, for the supercapacitor voltage PI and the battery
    #: current loop. PI architecture only, for the same reason.
    CASCADE_VSC = 1 << 2

    #: Architecture independent: the feedforward term is summed into the duty
    #: cycle after the PI/STC mux, in duty_cycle_calculator, so it applies to
    #: whichever law produced the feedback term.
    FEEDFORWARD = 1 << 3

    #: Adaptive gain law, per converter: the super-twisting gains follow the
    #: adaptation law instead of staying at their tuned values. STC only.
    #:
    #: Firmware side these are the two adaptive_law enables. The interface
    #: greys both boxes out unless framing.ADAPTIVE_LAW_BUILT says the module
    #: is instantiated.
    ADAPTIVE_SC = 1 << 4
    ADAPTIVE_BAT = 1 << 5

    #: Only the bus voltage PI has gain scheduling; the supercapacitor voltage
    #: PI is a fixed-gain module and ignores this bit. PI architecture only.
    GAIN_SCHEDULING = 1 << 7

    #: Which sliding surface each super-twisting controller rides. Clear -- the
    #: power-up state -- is the plain current surface ``s = i - i_ref``, which
    #: is how each converter is brought up on its own. Set picks the
    #: cross-coupled surface of the published work, which adds a term in the
    #: other converter's state and is what makes the pair regulate the bus.
    #:
    #: STC architecture only. Changing one while the power stages are switching
    #: is not bumpless: the surface steps in value and the integrator carries
    #: on holding a state that belonged to the other one.
    CROSS_SURFACE_SC = 1 << 8
    CROSS_SURFACE_BAT = 1 << 9

    #: Diffeomorphic decoupling: the super-twisting output is read as the
    #: published work's control action and turned into a duty cycle by
    #: inverting the plant's input matrix, rather than used as a duty cycle
    #: directly. It buys a loop gain that does not follow the operating point.
    #:
    #: Only correct with both cross-coupled surfaces set: the inverse it
    #: applies belongs to those surfaces, and its second channel divides by a
    #: term containing k2, which exists only in the cross surface. On the plain
    #: current surfaces it would apply the wrong inverse, so the interface will
    #: not let the two be selected together.
    #:
    #: It also needs its own gains. See :data:`RECOMMENDED_GAINS`.
    DECOUPLING = 1 << 10


class BoardStatus(IntFlag):
    """Bits of register 0x70, the board's read-only state word.

    The board reports these or nobody knows them. Today that is the two PWM
    enables, which are physical switches precisely because energising a power
    stage must not depend on software.

    The interface uses them to refuse a configuration change that would step
    the duty cycle while a converter is switching. That interlock lives here
    and not in the firmware on purpose: a board that refused writes according
    to its own switch positions would be one more way to strand hardware in a
    state it cannot be talked out of, and it has to stay operable from a plain
    terminal.

    Not knowing is treated as switching. A failed poll leaves the last answer
    standing rather than swinging the interlock on a dropped frame, but a board
    that has never answered is assumed live -- the alternative is unlocking the
    dangerous controls on the strength of a question that got no reply.
    """

    #: Converter 2, the supercapacitor side. Firmware ``SW[1]``.
    PWM_SC = 1 << 1
    #: Converter 1, the battery side. Firmware ``SW[0]``.
    PWM_BAT = 1 << 0


#: Bits of :attr:`Register.STATUS` that exist. The rest read back zero and are
#: masked off, so a future board reporting more cannot make an unknown bit look
#: like a closed switch.
STATUS_MASK = 0x0003


#: Gain sets that are known to work, by whether the decoupling is engaged.
#: Each is (lambda_sc, alpha_sc, lambda_bat, alpha_bat), in register order.
#:
#: Not interchangeable, and there is no single factor between them -- the ratio
#: came out 0.71 on one channel and 1.35 on the other -- so the firmware cannot
#: rescale one into the other and somebody has to choose.
#:
#: The decoupled set is the published work's, divided by the 2^shift the
#: decoupling normalises with. Still simulation, and it predates the firmware
#: fix that made the super-twisting integrator integrate, so its alpha was
#: chosen with only lambda in play: treat it as a starting point until
#: tb_control_subsystem is run again.
#:
#: The undecoupled set comes from the gain sweep of 2026-09-15: four pairs
#: inside one 30 s capture, so the comparison is at one bitstream and one
#: operating point. It is also the firmware's power-up default,
#: GAIN_LAMBDA_RST / GAIN_ALPHA_RST in uart_rx_decoder.v -- keep the two in
#: step, or every fresh connection looks like it has unsaved edits.
#:
#: That sweep found ripple linear in alpha, with three quarters of it at
#: alpha = 100 made by the integral term itself: 0.2226 A of standard deviation
#: on a 0.5 A reference, against 0.0112 A at alpha = 1. Alpha is in duty per
#: second and the operating point drifts by roughly 1e-3 per second as the
#: supercapacitor discharges, so 100 was over by four orders of magnitude. What
#: alpha buys is startup -- the integrator climbs to the operating duty in
#: d_eq/alpha seconds, 180 ms at alpha = 2 -- and below 2 the ripple stops
#: improving while startup keeps getting worse. See
#: docs/stc-gain-sweep-2026-09-15.md in boost-fw.
#:
#: Held as raw register words so what gets written is bit-for-bit the constant
#: the firmware documents; a float round trip rounds some off by one count.
RECOMMENDED_GAINS = {
    False: (0x00000029, 0x00002000, 0x00000029, 0x00002000),
    True:  (0x0001FA4,  0x00278D0,  0x0000A60,  0x00067C2),
}
