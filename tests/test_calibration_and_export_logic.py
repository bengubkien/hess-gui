import pytest

from interfaz.acquisition.export_logic import (
    interpolated_timestamps,
    ordered_signal_subset,
    threshold_crossed,
)
from interfaz.calibration import CalibrationError, calibrate, to_counts
from interfaz.serial_protocol.commands import Command, get_data_names
from interfaz.serial_protocol.virtual_port import CHANNELS, DEFAULT_REFS, waveforms


@pytest.mark.parametrize("command", list(CHANNELS))
def test_normal_values_survive_adc_conversion(command):
    values = waveforms(0.75, DEFAULT_REFS)

    for index, channel in enumerate(CHANNELS[command]):
        counts = to_counts(command, index, values[channel])
        restored = calibrate(command, index, counts)
        one_count = abs(calibrate(command, index, 1) - calibrate(command, index, 0))

        assert 0 <= counts <= 0x0FFF
        assert restored == pytest.approx(values[channel], abs=one_count / 2 + 1e-12)


def test_all_command_signal_order_matches_the_five_channel_packet():
    assert get_data_names(Command.ALL) == [
        "Supercapacitor current",
        "Battery current",
        "Bus voltage",
        "Supercapacitor voltage",
        "Battery voltage",
    ]


def test_unknown_calibration_input_fails_loudly():
    with pytest.raises(CalibrationError, match="no calibration"):
        calibrate(15, 0, 100)
    with pytest.raises(CalibrationError, match="out of range"):
        calibrate(Command.ALL, 5, 100)


def test_export_columns_keep_packet_order_and_remove_duplicates():
    available = get_data_names(Command.ALL)

    assert ordered_signal_subset(
        available,
        ["Bus voltage", "Battery current", "Bus voltage"],
    ) == ["Battery current", "Bus voltage"]


def test_export_rejects_unknown_columns():
    with pytest.raises(ValueError, match="unknown signal"):
        ordered_signal_subset(get_data_names(Command.ALL), ["Motor speed"])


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


def test_batch_timestamps_are_evenly_interpolated():
    assert interpolated_timestamps(1.0, 1.3, 3) == pytest.approx([1.1, 1.2, 1.3])
