"""FLASH: writing the board's flash, and the interlocks around it.

openFPGALoader is replaced by a stub script that prints what it prints -- a
progress bar redrawn with carriage returns -- and exits as told. A stub that is
*gated* holds at 50 % until the test opens the gate, so the bench can be looked
at while a write is in progress.

The board on a "real" port is the synthetic one, opened under a device name
that is not the virtual one's, because flashing is refused while the virtual
device is what is connected.
"""
import json
import sys
import textwrap

import pytest

from gui import bench as bench_module
from gui import flasher as flasher_module
from gui.eload.virtual_load import VIRTUAL_LOAD_ID
from gui.flasher import BOARD, Flasher, parse_line
from gui.psu.virtual_supply import VIRTUAL_SUPPLY_ID
from gui.serial_protocol.commands import BoardStatus
from gui.serial_protocol.virtual_port import VirtualHessPort

from helpers import connect_virtual, refused, view, wait_until

REAL_PORT = "/dev/ttyUSB0"

_STUB = """\
import json, sys, time
from pathlib import Path

here = Path(__file__).parent
(here / "argv.json").write_text(json.dumps(sys.argv[1:]))
print("Open file DONE", flush=True)
for index in range({passes}):
    for percent in (0, 25, 50, 75, 100):
        bar = "=" * (percent // 10)
        sys.stdout.write(f"\\rWrite CFM0: [{{bar:10}}] {{percent:.2f}}%")
        sys.stdout.flush()
        if percent == 50 and index == {passes} - 1:
            while {gated} and not (here / "gate").exists():
                time.sleep(0.01)
    print()
print({message!r}, flush=True)
sys.exit({code})
"""


class Loader:
    """A stub loader in its own folder, and what it was asked to do."""

    def __init__(self, folder, code=0, message="Done", gated=False, passes=1):
        folder.mkdir()
        self.folder = folder
        self.script = folder / "openFPGALoader.py"
        self.script.write_text(textwrap.dedent(_STUB.format(
            code=code, message=message, gated=gated, passes=passes)))
        self.image = folder / "boost.pof"
        self.image.write_bytes(b"\x00" * 64)

    def flasher(self) -> Flasher:
        return Flasher([sys.executable, str(self.script)], self.image)

    def open_gate(self):
        (self.folder / "gate").touch()

    @property
    def argv(self):
        return json.loads((self.folder / "argv.json").read_text())


def install(bench, loader):
    bench.loop.call(setattr, bench, "flasher", loader.flasher())


def flash_view(bench) -> dict:
    return view(bench)["flash"]


def status(bench):
    return bench.loop.call(lambda: bench.status)


def flash(bench):
    bench.command("flash", {"confirmed": True})


def finished(bench):
    wait_until(lambda: not bench.loop.call(lambda: bench.flashing), timeout=15)


@pytest.fixture
def real_board(bench, monkeypatch):
    """CONNECT on a device name opens the synthetic board, without the settle."""
    monkeypatch.setattr(bench_module, "HessSerialPort",
                        lambda *args, **kwargs: VirtualHessPort())
    monkeypatch.setattr(bench_module, "SETTLE_S", 0)

    def connect():
        bench.command("connect", {"port": REAL_PORT, "baud": "921600"})
        wait_until(lambda: bench.loop.call(lambda: bench.board_status)
                   is not None)
    return connect


# ----------------------------------------------------------------------
# the loader's output
# ----------------------------------------------------------------------
def test_progress_lines_give_a_phase_and_a_percent():
    assert parse_line("Write CFM0: [=====>    ] 47.50%") == ("Write CFM0", 47.5)
    assert parse_line("[==========] 100.00%") == (None, 100.0)
    assert parse_line("Erase flash DONE") is None
    assert parse_line("Error: no device found") is None


def test_the_image_is_named_with_its_date(tmp_path):
    loader = Loader(tmp_path / "fw")
    info = loader.flasher().image_info()

    assert info["name"] == "boost.pof"
    assert info["path"] == str(loader.image)
    # Not in a repository, so there is no commit to name -- and that is not
    # an error.
    assert info["commit"] is None
    assert Flasher(["x"], tmp_path / "missing.pof").image_info() is None


# ----------------------------------------------------------------------
# when FLASH is there at all
# ----------------------------------------------------------------------
def test_without_a_flasher_flash_is_dead_and_refused(bench):
    assert not flash_view(bench)["enabled"]
    assert flash_view(bench)["image"] is None
    assert "without a firmware image" in refused(bench, "flash",
                                                 {"confirmed": True})


def test_a_missing_loader_or_image_says_which(bench, tmp_path):
    loader = Loader(tmp_path / "fw")
    bench.loop.call(setattr, bench, "flasher",
                    Flasher(["no-such-loader-here"], loader.image))
    assert "not installed" in flash_view(bench)["tip"]
    assert "not installed" in refused(bench, "flash", {"confirmed": True})

    bench.loop.call(setattr, bench, "flasher",
                    Flasher([sys.executable], tmp_path / "missing.pof"))
    assert "No firmware image" in refused(bench, "flash", {"confirmed": True})


def test_flash_needs_the_operators_confirmation(bench, tmp_path):
    """The dialog's answer is checked here too: a script posting by hand has
    to say the power stage is down, the same as the operator clicking OK."""
    loader = Loader(tmp_path / "fw")
    install(bench, loader)
    assert flash_view(bench)["enabled"]

    assert "de-energized" in refused(bench, "flash")
    assert "de-energized" in refused(bench, "flash", {"confirmed": "yes"})
    assert not bench.loop.call(lambda: bench.flashing)


# ----------------------------------------------------------------------
# a write
# ----------------------------------------------------------------------
def test_a_board_that_is_not_connected_can_be_flashed(bench, tmp_path):
    """The case FLASH exists for: a board with no firmware never answers, so
    there is nothing to connect to first."""
    loader = Loader(tmp_path / "fw", gated=True)
    install(bench, loader)
    flash(bench)

    wait_until(lambda: flash_view(bench)["percent"] == 50)
    state = flash_view(bench)
    assert state["running"] and not state["enabled"]
    assert state["phase"] == "Write CFM0"
    # Nothing else may take the board while it is being written, and a second
    # write may not start over the first.
    assert "being flashed" in refused(bench, "connect",
                                      {"port": REAL_PORT, "baud": "921600"})
    assert "being flashed" in refused(bench, "flash", {"confirmed": True})

    loader.open_gate()
    finished(bench)
    text, level = status(bench)
    assert level == "success" and "Connect to check it" in text
    assert loader.argv == ["-b", BOARD, str(loader.image)]
    state = flash_view(bench)
    assert not state["running"] and state["percent"] is None
    assert not view(bench)["board"]["connected"]


def test_a_connected_board_is_released_and_reconnected(bench, tmp_path,
                                                        real_board):
    """The serial link is dropped for the write and taken up again after it,
    on the same port. Reconnecting runs the presence check, which is what
    checks the new image speaks this GUI's protocol."""
    real_board()
    loader = Loader(tmp_path / "fw", gated=True)
    install(bench, loader)
    flash(bench)

    wait_until(lambda: flash_view(bench)["percent"] == 50)
    assert not view(bench)["board"]["connected"]

    loader.open_gate()
    finished(bench)
    wait_until(lambda: bench.loop.call(lambda: bench.board_status)
               is not None)
    assert view(bench)["board"]["port"] == REAL_PORT


def test_a_failed_write_says_why_and_leaves_the_board_alone(bench, tmp_path,
                                                            real_board):
    real_board()
    install(bench, Loader(tmp_path / "fw", code=1,
                          message="Error: no device found"))
    flash(bench)
    finished(bench)

    text, level = status(bench)
    assert level == "error"
    assert "exit 1" in text and "no device found" in text
    # Not reconnected: "did not answer" would write over the reason.
    assert not bench.loop.call(lambda: bench.connecting)
    assert not view(bench)["board"]["connected"]


def test_a_write_that_never_ends_is_stopped(bench, tmp_path, monkeypatch):
    monkeypatch.setattr(flasher_module, "TIMEOUT_S", 0.5)
    install(bench, Loader(tmp_path / "fw", gated=True))
    flash(bench)
    finished(bench)

    text, level = status(bench)
    assert level == "error" and "Stopped after" in text


def test_each_bar_the_loader_draws_is_a_pass(bench, tmp_path):
    loader = Loader(tmp_path / "fw", gated=True, passes=3)
    install(bench, loader)
    flash(bench)
    wait_until(lambda: flash_view(bench)["pass"] == 3
               and flash_view(bench)["percent"] == 50)

    assert flash_view(bench)["passes"] == flasher_module.PASSES
    loader.open_gate()
    finished(bench)
    assert flash_view(bench)["pass"] == 0


def test_a_write_that_goes_quiet_is_stopped(bench, tmp_path, monkeypatch):
    monkeypatch.setattr(flasher_module, "STALL_S", 0.5)
    install(bench, Loader(tmp_path / "fw", gated=True))
    flash(bench)
    finished(bench)

    text, level = status(bench)
    assert level == "error" and "no output for" in text


def test_shutting_down_stops_a_write(bench, tmp_path):
    install(bench, Loader(tmp_path / "fw", gated=True))
    flash(bench)
    wait_until(lambda: flash_view(bench)["percent"] == 50)
    flasher = bench.flasher

    bench.close()
    wait_until(lambda: not flasher.running)


# ----------------------------------------------------------------------
# the interlocks
# ----------------------------------------------------------------------
def test_a_switching_converter_blocks_the_write(bench, tmp_path, real_board):
    """While the FPGA reconfigures its logic is not running and the gate
    drive floats, so a board that reports a PWM switch closed is not
    flashed. The refusal names the switch."""
    real_board()
    install(bench, Loader(tmp_path / "fw"))
    bench.port.pwm_enable = BoardStatus.PWM_SC
    wait_until(lambda: bench.loop.call(lambda: bench.board_status)
               == BoardStatus.PWM_SC)

    assert not flash_view(bench)["enabled"]
    assert "converter 2" in refused(bench, "flash", {"confirmed": True})
    assert view(bench)["board"]["connected"]

    bench.port.pwm_enable = BoardStatus(0)
    wait_until(lambda: flash_view(bench)["enabled"])


def test_the_virtual_device_is_not_flashed_through(bench, tmp_path):
    connect_virtual(bench)
    install(bench, Loader(tmp_path / "fw"))
    assert "virtual device" in refused(bench, "flash", {"confirmed": True})


def test_a_running_export_blocks_the_write(bench, tmp_path, real_board):
    real_board()
    install(bench, Loader(tmp_path / "fw"))
    bench.command("set_mode", {"mode": "export"})
    bench.command("select", {"kind": "export", "name": "v_bus", "on": True})
    bench.command("export_settings", {"duration": 5.0})
    bench.command("play")

    assert "Stop the export" in refused(bench, "flash", {"confirmed": True})
    bench.command("pause")


def test_a_load_drawing_current_blocks_the_write(bench, tmp_path):
    install(bench, Loader(tmp_path / "fw"))
    bench.command("load_connect", {"port": VIRTUAL_LOAD_ID})
    bench.command("load_input", {"on": True})

    assert "load's input" in refused(bench, "flash", {"confirmed": True})
    bench.command("load_input", {"on": False})
    assert flash_view(bench)["enabled"]


def test_a_supply_with_its_output_on_blocks_the_write(bench, tmp_path):
    """While the FPGA reconfigures the gate drives float, so nothing should be
    powering the converters."""
    install(bench, Loader(tmp_path / "fw"))
    bench.command("supply_connect", {"port": VIRTUAL_SUPPLY_ID})
    bench.command("supply_output", {"on": True})

    assert "supply's output" in refused(bench, "flash", {"confirmed": True})
    bench.command("supply_output", {"on": False})
    assert flash_view(bench)["enabled"]


def test_default_firmware_path_prefers_hess_regulation_with_legacy_fallback(tmp_path):
    from gui.__main__ import default_firmware_path

    # Neither checkout present -> points at hess-regulation.
    assert default_firmware_path(tmp_path) == tmp_path / "hess-regulation" / "boost.pof"

    # Existing legacy boost-fw checkout -> falls back seamlessly.
    legacy = tmp_path / "boost-fw" / "boost.pof"
    legacy.parent.mkdir()
    legacy.write_bytes(b"pof")
    assert default_firmware_path(tmp_path) == legacy

    # hess-regulation takes precedence once present.
    primary = tmp_path / "hess-regulation" / "boost.pof"
    primary.parent.mkdir()
    primary.write_bytes(b"pof")
    assert default_firmware_path(tmp_path) == primary
