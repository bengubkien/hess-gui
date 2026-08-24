# Calibration constants and functions for HESS signals

# Coefficients
# ISC, VBUS and VSC recalibrated 2026-07-02 against reference measurements
# (see boost-fw/"Measurement errors.txt"). Values match the fixed-point
# constants used by the FPGA scalers exactly:
#   COEFF  = gain_int / 2**20  (per ADC count)
#   OFFSET = offset_int / 2**20
COEFF_ISC = 16 * -591 / 2**20     # -9.0179e-3 A/count (recalibrated 2026-08-18)
COEFF_IBAT = -9512 / 2**20        # -9.0714e-3 A/count (recalibrated 2026-08-24, 8 pts 0.12-4.54 A)
COEFF_VBUS = 8 * 2682 / 2**20     # 2.0462e-2 V/count (recalibrated 2026-08-18, 6 pts 9.2-32.3 V)
COEFF_VSC = 2 * 3865 / 2**20      # 7.3719e-3 V/count
# WARNING: v_bat has never been calibrated against a reference on this board.
# These are the hss-vehicular values, carried over unchanged, and they are the
# only channel still in that state. Treat readings as provisional until they
# are checked with tools/raw_counts.py against a known battery voltage.
COEFF_VBAT = 7938 / 2**20         # 7.5703e-3 V/count (inherited, unverified)

# Offsets
OFFSET_ISC = 19994879 / 2**20     # +19.06860 A (recalibrated 2026-08-18)
OFFSET_IBAT = 20014668 / 2**20    # +19.08747 A (recalibrated 2026-08-24)
OFFSET_VBUS = 904320 / 2**20      # +0.86243 V (recalibrated 2026-08-18)
OFFSET_VSC = 473560 / 2**20       # +0.45162 V
OFFSET_VBAT = -59165 / 2**20      # -0.05642 V (inherited, unverified)

def conv_isc(dato: float) -> float:
    """Convert raw value to Short Circuit current (Isc) in Amperes."""
    return COEFF_ISC * float(dato) + OFFSET_ISC

def conv_ibat(dato: float) -> float:
    """Convert raw value to Battery current (Ibat) in Amperes."""
    return COEFF_IBAT * float(dato) + OFFSET_IBAT

def conv_vbus(dato: float) -> float:
    """Convert raw value to Bus voltage (Vbus) in Volts."""
    return COEFF_VBUS * float(dato) + OFFSET_VBUS

def conv_vsc(dato: float) -> float:
    """Convert raw value to Supercapacitor voltage (Vsc) in Volts."""
    return COEFF_VSC * float(dato) + OFFSET_VSC

def conv_vbat(dato: float) -> float:
    """Convert raw value to Battery voltage (Vbat) in Volts."""
    return COEFF_VBAT * float(dato) + OFFSET_VBAT

# Centralized calibration mapping: key -> list of conversion functions
CALIBRATION_MAP = {
    1: [conv_isc],
    2: [conv_ibat],
    3: [conv_vbus],
    4: [conv_vsc],
    5: [conv_isc, conv_vbus],
    6: [conv_ibat, conv_vsc],
    7: [conv_isc, conv_ibat, conv_vbus, conv_vsc, conv_vbat]
}

class CalibrationError(ValueError):
    """A packet could not be calibrated: unknown key or signal index.

    Raised instead of silently returning the uncalibrated ADC count, which
    looks like a plausible reading and hides framing errors.
    """


def calibrate(key: int, index: int, raw_val: float) -> float:
    """Convert a raw ADC count to engineering units.

    key   -- KLV key of the packet the sample came from
    index -- position of the signal within that packet
    """
    funcs = CALIBRATION_MAP.get(key)
    if funcs is None:
        raise CalibrationError(f"no calibration defined for KLV key {key}")
    if not 0 <= index < len(funcs):
        raise CalibrationError(
            f"signal index {index} out of range for key {key} "
            f"({len(funcs)} signal(s))")
    return funcs[index](raw_val)


def to_counts(key: int, index: int, value: float) -> int:
    """Inverse of :func:`calibrate`: engineering units -> raw ADC count.

    Used by the virtual test device to synthesise packets the normal receive
    path can decode. Every conversion is affine, so probing the forward
    function at two points recovers it exactly -- there is no second copy of
    the coefficients to fall out of step the next time they are recalibrated.

    The result is clamped to the ADC's 12-bit range, which is also what the
    framing layer accepts (see protocol.MAX_ADC_COUNT).
    """
    funcs = CALIBRATION_MAP.get(key)
    if funcs is None:
        raise CalibrationError(f"no calibration defined for KLV key {key}")
    if not 0 <= index < len(funcs):
        raise CalibrationError(
            f"signal index {index} out of range for key {key} "
            f"({len(funcs)} signal(s))")
    f = funcs[index]
    zero = f(0.0)
    slope = f(1.0) - zero
    return max(0, min(round((value - zero) / slope), 0x0FFF))
