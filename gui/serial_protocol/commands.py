"""@brief Control configuration bitmask, board status flags, and STC gain sets.
@ingroup serial_protocol

Defines register `0x00` (`ControlFlag`), read-only status register `0x70`
(`BoardStatus`), and validated STC gain sets (`RECOMMENDED_GAINS`). Command
framing and register addresses live in `framing.py`; telemetry layouts live in
`telemetry.py`.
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

    ## PI/STC selector: set picks super-twisting (`USE_STC = 1`). Changing it
    ## while a stage is switching is not bumpless; the bench refuses it while
    ## either `BoardStatus` PWM switch is closed.
    CONTROLLER_STC = 1 << 0

    ## Converter 2 (SC) outer bus-voltage cascade enable (PI mode only).
    CASCADE_VBUS = 1 << 1

    ## Converter 1 (battery) outer supercapacitor-voltage cascade enable (PI mode only).
    CASCADE_VSC = 1 << 2

    ## Voltage feedforward summed into duty cycle after the PI/STC mux
    ## (`duty_cycle_calculator.v`); applies in both PI and STC modes.
    FEEDFORWARD = 1 << 3

    ## Adaptive super-twisting gain law enables (STC mode only; requires
    ## `DECOUPLING` and `framing.ADAPTIVE_LAW_BUILT`).
    ADAPTIVE_SC = 1 << 4
    ADAPTIVE_BAT = 1 << 5

    ## Gain scheduling on the bus-voltage PI (converter 2, PI mode only).
    GAIN_SCHEDULING = 1 << 7

    ## STC sliding-surface selectors: clear = plain current `s = i - i_ref`,
    ## set = cross-coupled surface regulating the bus/SC pair.
    CROSS_SURFACE_SC = 1 << 8
    CROSS_SURFACE_BAT = 1 << 9

    ## Diffeomorphic decoupling (STC mode only): inverts the 2x2 plant input
    ## matrix. Requires both cross-coupled surfaces and decoupled gains in
    ## `RECOMMENDED_GAINS`.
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

    ## Converter 2 (supercapacitor) PWM enable (`SW[1]`).
    PWM_SC = 1 << 1
    ## Converter 1 (battery) PWM enable (`SW[0]`).
    PWM_BAT = 1 << 0


## Valid bits of `Register.STATUS`; higher bits are masked off so future
## status extensions cannot masquerade as closed PWM switches.
STATUS_MASK = 0x0003


## Validated STC gain sets keyed by decoupling state:
## `(lambda_sc, alpha_sc, lambda_bat, alpha_bat)` as raw `sfix32_En12` words.
##
## Gains are not interchangeable between decoupled and undecoupled modes (the
## per-channel scaling ratios differ). The undecoupled values match the
## firmware power-up defaults (`GAIN_LAMBDA_RST` / `GAIN_ALPHA_RST` in
## `uart_rx_decoder.v`), and the decoupled values are model gains scaled by
## `2^-W_SHIFT` (see `decoupling.v`). Stored as raw integers so writes are
## bit-exact without float rounding drift.
RECOMMENDED_GAINS = {
    False: (0x00000029, 0x00002000, 0x00000029, 0x00002000),
    True:  (0x0001FA4,  0x00278D0,  0x0000A60,  0x00067C2),
}
