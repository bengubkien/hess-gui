# Calibration constants and functions for HESS signals

# Coefficients
COEFF_ISC = -0.009107293454962
COEFF_IBAT = -0.008971907544623
COEFF_VBUS = 0.021136390543381
COEFF_VSC = 0.007465131795654

# Offsets
OFFSET_ISC = 18.983079680355484 + 0.2
OFFSET_IBAT = 18.733570241497013 + 0.275
OFFSET_VBUS = 0.078517163987334
OFFSET_VSC = -0.254899031191860

# Scaling factor for VBUS streaming
SCALE_VBUS = 46.5 / 48.0

def conv_isc(dato: float) -> float:
    """Convert raw value to Short Circuit current (Isc) in Amperes."""
    return COEFF_ISC * float(dato) + OFFSET_ISC

def conv_ibat(dato: float) -> float:
    """Convert raw value to Battery current (Ibat) in Amperes."""
    return COEFF_IBAT * float(dato) + OFFSET_IBAT

def conv_vbus(dato: float) -> float:
    """Convert raw value to Bus voltage (Vbus) in Volts (with scaling factor)."""
    return COEFF_VBUS * float(dato) * SCALE_VBUS + OFFSET_VBUS

def conv_vsc(dato: float) -> float:
    """Convert raw value to Supercapacitor voltage (Vsc) in Volts."""
    return COEFF_VSC * float(dato) + OFFSET_VSC

# Centralized calibration mapping: key -> list of conversion functions
CALIBRATION_MAP = {
    1: [conv_isc],
    2: [conv_ibat],
    3: [conv_vbus],
    4: [conv_vsc],
    5: [conv_isc, conv_vbus],
    6: [conv_ibat, conv_vsc],
    7: [conv_isc, conv_ibat, conv_vbus, conv_vsc]
}

def calibrate(key: int, index: int, raw_val: float) -> float:
    """
    Calibrate a raw value based on the command key and the signal index.
    If the key or index is not found, returns the raw value unchanged.
    """
    funcs = CALIBRATION_MAP.get(key)
    if funcs and 0 <= index < len(funcs):
        return funcs[index](raw_val)
    return float(raw_val)
