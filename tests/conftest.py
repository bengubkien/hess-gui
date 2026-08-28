import os

import pytest


# Qt must choose its headless backend before PyQt6 is imported. This keeps the
# suite runnable from a terminal and in CI without changing normal GUI startup.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture
def virtual_port():
    from interfaz.serial_protocol.virtual_port import VirtualHessPort

    port = VirtualHessPort()
    yield port
    if port.is_open:
        port.close()


@pytest.fixture
def main_window(qtbot, monkeypatch):
    from interfaz import main_window as main_window_module
    from interfaz.serial_protocol.virtual_port import (
        VIRTUAL_PORT_ID,
        VIRTUAL_PORT_LABEL,
    )

    monkeypatch.setattr(
        main_window_module,
        "available_ports",
        lambda: [(VIRTUAL_PORT_LABEL, VIRTUAL_PORT_ID)],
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

    if window._is_acquiring():
        window.stop_acquisition()
    port = window.serial_object
    if port is not None and getattr(port, "is_open", False):
        try:
            port.close()
        except Exception:
            pass
