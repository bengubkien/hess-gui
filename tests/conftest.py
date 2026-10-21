import pytest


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
def bench(tmp_path, monkeypatch):
    """A :class:`~gui.bench.Bench` writing its captures under ``tmp_path``.

    Everything the browser would be sent lands in ``bench.events`` as
    ``(event, payload)``. The bench's state lives on its own thread, so tests
    read it through ``bench.loop.call`` or after a ``bench.command`` returns;
    see ``helpers.py``.
    """
    from gui import bench as bench_module
    from gui.serial_protocol import protocol as protocol_module

    # The bench lists real ports once at start-up. Keeping them out means a
    # machine with an adapter plugged in sees the same list as one without.
    monkeypatch.setattr(bench_module, "real_ports", lambda: [])
    monkeypatch.setattr(bench_module, "usbtmc_devices", lambda: [])
    # Ten times faster than a human needs: the interlock tests spend their
    # time waiting for the poll to notice a switch, not testing anything about
    # how long that takes. The three stay distinct so a test can tell which
    # cadence the bench chose.
    monkeypatch.setattr(bench_module, "STATUS_POLL_S", 0.05)
    monkeypatch.setattr(bench_module, "STATUS_POLL_STREAM_S", 0.1)
    monkeypatch.setattr(bench_module, "STATUS_POLL_QUIET_S", 0.2)
    # An idle port releases a reply only after this much silence, because the
    # last packet of a burst has nothing after it to show it is complete. At
    # 50 ms that is the whole cost of every register transaction, so the poll
    # would keep the bench's thread busy at the cadence above and eat most of
    # the poll's 150 ms timeout. The synthetic board never splits a packet, so
    # a short wait loses nothing.
    monkeypatch.setattr(protocol_module, "IDLE_FLUSH_S", 0.005)

    events = []
    instance = bench_module.Bench(
        tmp_path / "captures",
        lambda event, payload: events.append((event, payload)))
    instance.events = events

    # A test may close the bench itself (that is what shutdown does). A second
    # close would queue work on a loop whose thread has gone and wait for it
    # forever, so the teardown has to know.
    close = instance.close
    closed = []

    def close_once():
        if not closed:
            closed.append(True)
            close()

    instance.close = close_once
    yield instance
    instance.close()
