import pytest

from interfaz.acquisition.export_logic import (ordered_signal_subset,
                                               threshold_crossed)
from interfaz.serial_protocol import telemetry
from interfaz.serial_protocol.virtual_port import DEFAULT_REFS, waveforms


@pytest.mark.parametrize("name", [s.name for s in telemetry.CANONICAL])
def test_normal_values_survive_the_raw_round_trip(name):
    """Every signal the synthetic board produces has to survive encoding.

    The board encodes engineering units into raw words and the receive path
    decodes them back, so this is the loop a real capture runs in reverse. The
    tolerance is one raw count, which is what the format can represent.
    """
    signal = telemetry.BY_NAME[name]
    value = waveforms(0.75, DEFAULT_REFS)[name]

    raw = signal.encode(value)
    restored = signal.decode(raw)
    one_count = abs(signal.decode(1) - signal.decode(0))

    assert 0 <= raw < 1 << signal.bits
    assert restored == pytest.approx(value, abs=one_count + 1e-12)


def test_adc_signals_stay_inside_twelve_bits():
    """A synthetic value that overflowed the ADC would be rejected as a
    misframed row, and the test device would look like a broken link."""
    values = waveforms(0.75, DEFAULT_REFS)
    for name in telemetry.DISPLAY_ORDER[telemetry.HESS]:
        assert 0 <= telemetry.BY_NAME[name].encode(values[name]) <= 0x0FFF


def test_export_columns_keep_display_order_and_remove_duplicates():
    available = telemetry.display_order(["v_bus", "i_bat", "s_1"])

    assert ordered_signal_subset(
        available, ["v_bus", "i_bat", "v_bus"]) == ["i_bat", "v_bus"]


def test_export_rejects_unknown_columns():
    with pytest.raises(ValueError, match="unknown signal"):
        ordered_signal_subset(["v_bus"], ["motor_speed"])


@pytest.mark.parametrize(
    ("previous", "current", "edge", "expected"),
    [
        (23.9, 24.1, "rising", True),
        (24.1, 23.9, "rising", False),
        (24.1, 23.9, "falling", True),
        (23.9, 24.1, "falling", False),
    ],
)
def test_trigger_crossing_direction(previous, current, edge, expected):
    assert threshold_crossed(previous, current, 24.0, edge) is expected


def test_host_arrival_times_are_no_longer_a_time_source():
    """``interpolated_timestamps`` is gone on purpose.

    It spread a batch of samples across the wall-clock interval in which the
    host happened to read them, which measured the USB adapter's buffering and
    not the converter. The time axis now comes from the board's divider.
    """
    import interfaz.acquisition.export_logic as export_logic

    assert not hasattr(export_logic, "interpolated_timestamps")
