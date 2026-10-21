"""The power supply: the driver, its controller, and the bench around it.

Everything runs against the synthetic UDP5080-60 in
:mod:`gui.psu.virtual_supply`, which reads each command the way the manual
spells it, so these tests hold the driver to the manual rather than to itself.
It also refuses a setpoint above 95 % of its protection value, which is what
makes the write order something a test can get wrong.
"""
import time

import pytest

from gui import bench as bench_module
from gui.bench import EventLoop
from gui.psu import controller as controller_module
from gui.psu import virtual_supply
from gui.psu.controller import SupplyController
from gui.psu.protocol import PowerSupply, SupplyError, devices
from gui.psu.virtual_supply import VIRTUAL_SUPPLY_ID, VirtualSupplyLink
from tools import probe_psu

from helpers import refused, view, wait_until

#: A full SET, as the page sends it.
SETTINGS = {"voltage": 24.0, "current": 5.0, "ovp": 26.0, "ovp_on": True,
            "ocp": 6.0, "ocp_on": False}


@pytest.fixture
def link():
    return VirtualSupplyLink()


@pytest.fixture
def supply(link):
    device = PowerSupply.attach(link, "test supply")
    yield device
    if device.is_open:
        device.close()


def sent(link, since=0) -> list:
    """The commands written since ``since``, leaving out the questions."""
    return [line for line in link.history[since:] if not line.endswith("?")]


# ----------------------------------------------------------------------
# the instrument
# ----------------------------------------------------------------------
def test_attaching_takes_the_panel_and_reads_what_the_supply_holds(supply,
                                                                   link):
    assert link.remote
    assert supply.rating.model == "UDP5080-60"
    assert supply.settings == {"voltage": 12.0, "current": 2.0, "ovp": 84.0,
                               "ovp_on": True, "ocp": 63.0, "ocp_on": False}
    assert sent(link) == [":SYST:REM"], "connecting must change nothing"


def test_another_model_is_refused_rather_than_driven_on_these_numbers(
        monkeypatch):
    """A UDP5040-40 on the UDP5080-60's ratings could be sent twice its
    voltage."""
    monkeypatch.setattr(virtual_supply, "IDENTITY",
                        "Unitrend,UDP5040-40,0000000000000,1.02.0822")
    with pytest.raises(SupplyError, match="UDP5040-40"):
        PowerSupply.attach(VirtualSupplyLink(), "test")


def test_a_device_that_answers_nothing_is_refused():
    link = VirtualSupplyLink()
    link.read = lambda: b""
    with pytest.raises(SupplyError):
        PowerSupply.attach(link, "test")


def test_protection_goes_up_before_its_setpoint_and_down_after_it(supply,
                                                                  link):
    """The supply refuses a setpoint above 95 % of its protection value, so
    the wrong order fails on the way to a pair it would accept."""
    supply.apply(SETTINGS)                          # OVP 84 -> 26: comes down
    assert [line for line in sent(link) if line.startswith(":VOLT")] == [
        ":VOLT 24.000", ":VOLT:PROT 26.000"]

    start = len(link.history)
    supply.apply({**SETTINGS, "voltage": 30.0, "ovp": 32.0})      # goes up
    assert sent(link, start) == [":VOLT:PROT 32.000", ":VOLT 30.000"]

    start = len(link.history)
    supply.apply({**SETTINGS, "voltage": 10.0, "ovp": 12.0})      # down again
    assert sent(link, start) == [":VOLT 10.000", ":VOLT:PROT 12.000"]
    assert not link.errors
    assert link.values["VOLT"] == 10.0 and link.values["VOLT:PROT"] == 12.0


def test_set_writes_only_what_changed(supply, link):
    supply.apply(SETTINGS)
    start = len(link.history)
    supply.apply(SETTINGS)
    assert sent(link, start) == []

    supply.apply({**SETTINGS, "ocp_on": True})
    assert sent(link, start) == [":CURR:PROT:STAT ON"]


def test_a_value_past_the_rating_is_refused_before_anything_is_sent(supply,
                                                                    link):
    start = len(link.history)
    with pytest.raises(SupplyError, match="range"):
        supply.apply({**SETTINGS, "current": 5.0, "voltage": 90.0})
    with pytest.raises(SupplyError, match="on or off"):
        supply.apply({**SETTINGS, "ovp_on": "yes"})
    with pytest.raises(SupplyError):
        supply.apply({"voltage": 24.0})
    assert link.history[start:] == []


def test_a_refusal_part_way_shows_what_stuck(supply, link):
    """25.5 V is above 95 % of a 26 V OVP. The setpoint goes first (the OVP
    is coming down from 84 V) and is taken; the OVP after it is refused."""
    with pytest.raises(SupplyError, match="refused :VOLT:PROT 26.000"):
        supply.apply({**SETTINGS, "voltage": 25.5})
    assert supply.settings["voltage"] == 25.5
    assert supply.settings["ovp"] == 84.0


def test_a_setting_the_supply_dropped_silently_is_caught(supply, link):
    """Back in local mode, the supply takes commands and ignores them. Only
    reading the settings back shows it."""
    link.remote = False
    with pytest.raises(SupplyError, match="holds :VOLT 12.000 after "
                                          ":VOLT 24.000"):
        supply.apply(SETTINGS)
    assert supply.settings["voltage"] == 12.0


def test_four_significant_figures_in_a_reply_still_match(supply, link):
    """The manual's reply format turns 24.002 into 2.400e+001."""
    supply.apply({**SETTINGS, "voltage": 24.002})
    assert supply.settings["voltage"] == 24.002


def test_set_never_turns_the_output_on(supply, link):
    supply.apply(SETTINGS)
    assert link.output is False
    supply.set_output(True)
    assert link.output is True


def test_closing_turns_the_output_off_and_hands_the_panel_back(supply, link):
    supply.set_output(True)
    supply.close()
    assert link.output is False
    assert link.remote is False
    assert not link.is_open


def test_the_poll_tells_cv_from_cc(supply, link):
    supply.apply(SETTINGS)                    # 24 V into 8 ohm wants 3 A
    supply.set_output(True)
    state = supply.poll()
    assert state["output"] is True
    assert state["regulation"] == "CV"
    assert state["reading"]["current"] == pytest.approx(3.0)

    supply.apply({**SETTINGS, "current": 2.0})
    state = supply.poll()
    assert state["regulation"] == "CC"
    assert state["reading"]["voltage"] == pytest.approx(16.0)
    assert state["trips"] == []


def test_a_trip_is_reported_and_clearing_it_leaves_the_output_off(supply,
                                                                  link):
    supply.set_output(True)
    link.trip("VOLT:PROT")
    state = supply.poll()
    assert state["trips"] == ["OVP"]
    assert state["output"] is False
    with pytest.raises(SupplyError):
        supply.set_output(True)               # still latched

    supply.clear_trips()
    state = supply.poll()
    assert state["trips"] == []
    assert state["output"] is False


def test_other_faults_come_from_the_status_register(supply, link):
    link.faults = 1 << 4
    assert supply.poll()["trips"] == ["OTP"]


def test_devices_are_named_from_their_usb_descriptor(tmp_path):
    dev, sysfs = tmp_path / "dev", tmp_path / "sys"
    dev.mkdir()
    (dev / "usbtmc0").touch()
    (dev / "usbtmc1").touch()
    (dev / "ttyUSB0").touch()
    usb = sysfs / "usbtmc0"
    (usb / "device").mkdir(parents=True)
    (usb / "manufacturer").write_text("UNI-T\n")
    (usb / "product").write_text("UDP5080-60\n")

    assert devices(dev, sysfs) == [
        ("usbtmc0 · UNI-T UDP5080-60", str(dev / "usbtmc0")),
        ("usbtmc1", str(dev / "usbtmc1")),
    ]


# ----------------------------------------------------------------------
# the controller
# ----------------------------------------------------------------------
class Driven:
    """A :class:`SupplyController` driven from the test thread. See the
    load's ``Driven`` in test_eload.py, which this mirrors."""

    def __init__(self, loop):
        self._loop = loop
        self.messages = []
        self.controller = SupplyController(
            loop, lambda: None,
            lambda text, level: self.messages.append((text, level)))

    def __getattr__(self, name):
        attribute = getattr(self.controller, name)
        if not callable(attribute):
            return attribute
        return lambda *args: self._loop.call(attribute, *args)


@pytest.fixture
def driven(monkeypatch):
    """A controller with its poll pushed out of reach: these tests poll by
    hand, and a real one in between would be a poll nobody counted."""
    monkeypatch.setattr(controller_module, "POLL_S", 3600)
    loop = EventLoop()
    controller = Driven(loop)
    yield controller
    controller.disconnect_supply()
    loop.close()


def test_connecting_reports_the_supply_it_found(driven):
    assert driven.connect_to(VIRTUAL_SUPPLY_ID)
    assert "UDP5080-60" in driven.messages[0][0]
    assert driven.state is not None, "the output is asked about at once"


def test_connecting_to_a_device_that_is_not_there_says_so(driven):
    assert driven.connect_to("/dev/usbtmc-nothing-here") is False
    assert driven.messages[-1][1] == "error"
    assert driven.connected is False


def test_the_link_drops_after_three_silent_polls(driven):
    driven.connect_to(VIRTUAL_SUPPLY_ID)
    driven.supply._link.read = lambda: b""
    driven._tick()
    driven._tick()
    assert driven.connected, "two misses are a hiccup"
    driven._tick()
    assert not driven.connected
    assert "stopped answering" in driven.messages[-2][0]


def test_a_trip_is_announced_in_the_status_bar(driven):
    driven.connect_to(VIRTUAL_SUPPLY_ID)
    driven.set_output(True)
    driven.supply._link.trip("CURR:PROT")
    driven._tick()
    text, level = driven.messages[-1]
    assert level == "error"
    assert "tripped: OCP" in text and "output is off" in text


def test_an_output_nobody_has_reported_counts_as_on(driven):
    """For the interlocks, not knowing is not the same as off."""
    driven.connect_to(VIRTUAL_SUPPLY_ID)
    assert driven.output_live is False
    driven._loop.call(setattr, driven.controller, "state", None)
    assert driven.output_live is True
    assert driven.output_on is False, "but the button does not claim it is on"


# ----------------------------------------------------------------------
# the supply, through the bench
# ----------------------------------------------------------------------
def connect_supply(bench):
    bench.command("supply_connect", {"port": VIRTUAL_SUPPLY_ID})
    return bench.supply.supply._link


def test_the_supply_refuses_everything_until_one_answers(bench):
    for name, args in (("supply_apply", {"values": SETTINGS}),
                       ("supply_output", {"on": True}),
                       ("supply_clear", {})):
        bench.loop.call(setattr, bench, "status", ("", "info"))
        bench.command(name, args)
        assert bench.status[1] == "error", name
        assert "No power supply connected" in bench.status[0], name
    refused(bench, "supply_connect", {"port": ""})


def test_only_the_output_button_turns_the_output_on(bench):
    link = connect_supply(bench)
    bench.command("supply_apply", {"values": SETTINGS})
    assert bench.status[1] == "success"
    assert link.output is False

    bench.command("supply_output", {"on": True})
    assert link.output is True
    assert view(bench)["supply"]["output_on"] is True
    refused(bench, "supply_output", {"on": "off"})
    assert link.output is True, "a string is not an answer"


def test_the_view_shows_settings_readings_and_regulation(bench):
    connect_supply(bench)
    bench.command("supply_apply", {"values": SETTINGS})
    bench.command("supply_output", {"on": True})

    state = view(bench)["supply"]
    assert state["settings"]["voltage"] == 24.0
    assert state["settings"]["ovp_on"] is True
    assert state["reading"]["voltage"] == pytest.approx(24.0)
    assert state["regulation"] == "CV"
    assert state["trips"] == []

    bench.command("supply_disconnect")
    state = view(bench)["supply"]
    assert state["settings"] is None and state["reading"] is None


def test_a_set_the_supply_refuses_says_so_and_redraws(bench):
    connect_supply(bench)
    bench.command("supply_apply", {"values": {**SETTINGS, "voltage": 25.5}})
    assert bench.status[1] == "error"
    assert "refused" in bench.status[0]
    assert view(bench)["supply"]["settings"]["voltage"] == 25.5


def test_disconnecting_turns_the_output_off(bench):
    link = connect_supply(bench)
    bench.command("supply_output", {"on": True})
    bench.command("supply_disconnect")
    assert link.output is False
    assert not bench.supply.connected


def test_closing_the_bench_turns_the_output_off(bench):
    link = connect_supply(bench)
    bench.command("supply_output", {"on": True})
    bench.close()
    assert link.output is False


def test_a_bench_nobody_is_watching_turns_the_output_off(bench, monkeypatch):
    monkeypatch.setattr(bench_module, "VIEWER_GRACE_S", 0.2)
    link = connect_supply(bench)
    bench.command("supply_output", {"on": True})

    bench.viewer_joined()
    bench.viewer_left()

    wait_until(lambda: "supply output turned off" in bench.status[0])
    assert link.output is False
    assert bench.supply.connected, "only the power stops, not the link"


def test_a_reload_within_the_grace_period_leaves_the_output_on(bench,
                                                              monkeypatch):
    monkeypatch.setattr(bench_module, "VIEWER_GRACE_S", 0.2)
    link = connect_supply(bench)
    bench.command("supply_output", {"on": True})

    bench.viewer_joined()
    bench.viewer_left()
    bench.viewer_joined()
    time.sleep(0.5)
    bench.loop.call(lambda: None)
    assert link.output is True


def test_the_meta_bounds_the_boxes_by_the_rating():
    spans = bench_module.meta()["supply"]["spans"]
    assert spans["voltage"] == (0.0, 80.0)
    assert spans["ocp"] == (0.0, 63.0)


# ----------------------------------------------------------------------
# the probe
# ----------------------------------------------------------------------
def test_the_probe_only_asks_and_passes_the_virtual_supply(monkeypatch,
                                                          capsys):
    """Run on the bench before the GUI ever writes to a real supply, so it
    must stay in step with the driver -- and must never write anything."""
    links = []

    class Recorded(VirtualSupplyLink):
        def __init__(self):
            super().__init__()
            links.append(self)

    monkeypatch.setattr(probe_psu, "VirtualSupplyLink", Recorded)
    monkeypatch.setattr("sys.argv", ["probe_psu", "virtual"])
    assert probe_psu.main() == 0
    assert "All 13 questions" in capsys.readouterr().out
    assert all(line.endswith("?") for line in links[0].history)


def test_the_probe_names_a_question_the_supply_does_not_understand(
        monkeypatch, capsys):
    class Misspelt(VirtualSupplyLink):
        def _answer(self, line):
            if line.startswith(":OUTP:CVCC"):
                self._fault(-113, "Undefined header")
                return
            super()._answer(line)

    monkeypatch.setattr(probe_psu, "VirtualSupplyLink", Misspelt)
    monkeypatch.setattr("sys.argv", ["probe_psu", "virtual"])
    assert probe_psu.main() == 1
    assert ':OUTP:CVCC?: no reply; -113,"Undefined header"' in \
        capsys.readouterr().out
