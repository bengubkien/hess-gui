"""@brief Affine calibration of the board's five 12-bit ADC channels.
@ingroup serial_protocol

Each channel is a 12-bit ADC count and each conversion is affine, so a channel
is defined by a slope and offset calibrated against bench reference
instruments. Values match the `sfix32_En20` fixed-point constants used by the
FPGA scalers in `hess-regulation` (`adc_scaler.v`):
`COEFF = gain_int / 2**20` (per ADC count), `OFFSET = offset_int / 2**20`.

These functions are the single source of truth for the coefficients.
`gui.serial_protocol.telemetry` wraps them and recovers each inverse by
probing the forward function at two points rather than maintaining a second
copy, so recalibrating means editing one number here and nothing else.
"""

# Coefficients (matched to FPGA En20 fixed-point scalers)
COEFF_ISC = 16 * -591 / 2**20     # -9.0179e-3 A/count (recalibrated 2026-08-18)
COEFF_IBAT = -9512 / 2**20        # -9.0714e-3 A/count (recalibrated 2026-08-24, 8 pts 0.12-4.54 A)
COEFF_VBUS = 8 * 2682 / 2**20     #  2.0462e-2 V/count (recalibrated 2026-08-18, 6 pts 9.2-32.3 V)
COEFF_VSC = 2 * 3865 / 2**20      #  7.3719e-3 V/count
COEFF_VBAT = 7755 / 2**20         #  7.3957e-3 V/count (recalibrated 2026-08-25, 6 pts 10.0-24.0 V)

# Offsets
OFFSET_ISC = 19994879 / 2**20     # +19.06860 A (recalibrated 2026-08-18)
OFFSET_IBAT = 20014668 / 2**20    # +19.08747 A (recalibrated 2026-08-24)
OFFSET_VBUS = 904320 / 2**20      # +0.86243 V (recalibrated 2026-08-18)
OFFSET_VSC = 473560 / 2**20       # +0.45162 V
OFFSET_VBAT = -86298 / 2**20      # -0.08230 V (recalibrated 2026-08-25)


def conv_isc(dato: float) -> float:
    """Convert raw ADC count to supercapacitor current (`i_sc`) in amperes."""
    return COEFF_ISC * float(dato) + OFFSET_ISC


def conv_ibat(dato: float) -> float:
    """Convert raw ADC count to battery current (`i_bat`) in amperes."""
    return COEFF_IBAT * float(dato) + OFFSET_IBAT


def conv_vbus(dato: float) -> float:
    """Convert raw ADC count to DC bus voltage (`v_bus`) in volts."""
    return COEFF_VBUS * float(dato) + OFFSET_VBUS


def conv_vsc(dato: float) -> float:
    """Convert raw ADC count to supercapacitor voltage (`v_sc`) in volts."""
    return COEFF_VSC * float(dato) + OFFSET_VSC


def conv_vbat(dato: float) -> float:
    """Convert raw ADC count to battery voltage (`v_bat`) in volts."""
    return COEFF_VBAT * float(dato) + OFFSET_VBAT
