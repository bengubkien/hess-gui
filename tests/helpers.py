"""What the tests of the bench all need.

The bench keeps its state on one thread of its own. A test therefore reads it
through ``bench.loop.call`` -- or after a ``bench.command`` has returned, since
commands run on that thread and ``command`` waits for them -- and never calls a
method on the board's port itself while the bench might be polling it: two
transactions at once would eat each other's replies.
"""
import time

import pytest

from gui.serial_protocol.virtual_port import VIRTUAL_PORT_ID


def wait_until(predicate, timeout=5.0, interval=0.01):
    """Poll ``predicate`` until it is true, or fail the test."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            pytest.fail(f"condition not met within {timeout:g} s")
        time.sleep(interval)


def view(bench) -> dict:
    """What a browser would be drawing right now."""
    return bench.loop.call(bench.view)


def connect_virtual(bench):
    """Connect to the synthetic board, as the browser's CONNECT does.

    Connecting is asynchronous -- the bench finishes it on a later turn of its
    loop -- so this waits for the first answer from the board.
    """
    bench.command("connect", {"port": VIRTUAL_PORT_ID})
    wait_until(lambda: bench.loop.call(lambda: bench.board_status) is not None)


def refused(bench, name, args=None) -> str:
    """Send a command the bench must turn down, and return the reason it gave.

    A refusal is not an exception: it is an error in the status bar every
    browser shows. The status is cleared first, so a refusal left over from
    earlier in the test cannot satisfy the assertion.
    """
    bench.loop.call(setattr, bench, "status", ("", "info"))
    bench.command(name, args)
    text, level = bench.status
    assert level == "error" and text.startswith("Refused: "), (
        name, args, bench.status)
    return text


def samples(bench) -> list:
    """Every ``sample`` event published so far, in order."""
    return [payload for event, payload in list(bench.events)
            if event == "sample"]
