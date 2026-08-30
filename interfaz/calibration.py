"""Affine calibration of the board's five ADC channels.

Each channel is a 12-bit count and each conversion is affine, so a channel is
two numbers. They are recalibrated against reference instruments on the bench;
the comments say when, and against how many points.

These functions are the only place the coefficients live. The signal table in
:mod:`interfaz.serial_protocol.telemetry` wraps them, and recovers each
inverse by probing the forward function at two points rather than keeping a
second copy -- so recalibrating means editing one number here and nothing else.

There used to be a ``CALIBRATION_MAP`` keyed by KLV key, listing the
conversions of each fixed telemetry packet in payload order. It went with the
fixed packets: a chunk of a selected row carries whatever the mask asked for,
so which conversion applies is a property of the signal, not of the key it
happened to arrive on.
"""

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
COEFF_VBAT = 7755 / 2**20         # 7.3957e-3 V/count (recalibrated 2026-08-25, 6 pts 10.0-24.0 V)

# Offsets
OFFSET_ISC = 19994879 / 2**20     # +19.06860 A (recalibrated 2026-08-18)
OFFSET_IBAT = 20014668 / 2**20    # +19.08747 A (recalibrated 2026-08-24)
OFFSET_VBUS = 904320 / 2**20      # +0.86243 V (recalibrated 2026-08-18)
OFFSET_VSC = 473560 / 2**20       # +0.45162 V
OFFSET_VBAT = -86298 / 2**20      # -0.08230 V (recalibrated 2026-08-25)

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
