import os

import pytest


# Qt must choose its headless backend before PyQt6 is imported. This keeps the
# suite runnable from a terminal and in CI without changing normal GUI startup.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture
def virtual_port():
    from gui.serial_protocol.virtual_port import VirtualHessPort

    port = VirtualHessPort()
    yield port
    if port.is_open:
        port.close()


@pytest.fixture(params=["scpi", "binary"])
def load_port(request):
    """A synthetic ITECH load, once in each of the two dialects.

    Parametrised rather than defaulted: the whole point of the negotiation is
    that either language may turn up on the bench, so every test that goes
    through it runs twice and a dialect that drifts fails on its own.
    """
    from gui.eload.virtual_load import VirtualLoadPort

    port = VirtualLoadPort(request.param)
    yield port
    port.close()


@pytest.fixture
def load(load_port):
    """An :class:`ElectronicLoad` attached to the synthetic instrument."""
    from gui.eload.protocol import ElectronicLoad

    device = ElectronicLoad.attach(load_port, "test load")
    yield device
    if device.is_open:
        device.close()


@pytest.fixture
def main_window(qtbot, monkeypatch):
    from gui import main_window as main_window_module
    from gui.serial_protocol.virtual_port import (
        VIRTUAL_PORT_ID,
        VIRTUAL_PORT_LABEL,
    )

    from gui.eload import panel as load_panel_module
    from gui.eload.virtual_load import VIRTUAL_LOAD_ID, VIRTUAL_LOAD_LABEL

    monkeypatch.setattr(
        main_window_module,
        "available_ports",
        lambda: [(VIRTUAL_PORT_LABEL, VIRTUAL_PORT_ID)],
    )
    # The load card builds its own list from its own module, so the real ports
    # have to be kept out of that one too -- otherwise a machine with a serial
    # adapter plugged in runs these tests against a different device list.
    monkeypatch.setattr(
        load_panel_module,
        "load_ports",
        lambda: [(VIRTUAL_LOAD_LABEL, VIRTUAL_LOAD_ID)],
    )
    window = main_window_module.MainWindow()
    qtbot.addWidget(window)
    yield window

    # The architecture swap animates for SLIDE_MS and keeps firing at the
    # sub-cards afterwards. A test that flipped the switch can therefore end
    # with the animation still running, and tearing the window down under it
    # leaves a slot firing at a widget whose C++ half is gone -- which surfaces
    # as an exception attributed to whichever test happens to start next.
    window._group_anim.stop()
    # Same hazard from the other direction: the status poll keeps firing at a
    # port the teardown below is about to close, and a test that connected ends
    # with it running.
    window._status_timer.stop()
    # Same hazard once more, from the second instrument: the load's poll and
    # any running preset both fire at a port the teardown is about to close.
    window.load_controller.disconnect_load()

    if window._is_acquiring():
        window.stop_acquisition()
    port = window.serial_object
    if port is not None and getattr(port, "is_open", False):
        try:
            port.close()
        except Exception:
            pass
