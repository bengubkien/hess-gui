"""Writing the board's configuration flash with openFPGALoader.

The DE10-Lite's MAX 10 loads its internal flash at power-up, so a ``.pof``
written there is the firmware the board boots from until the next write. That
is what makes this a button in the bench and not a Quartus session: a board
with no firmware never answers on the serial port, and the only way to give it
some is through the blaster, which works whatever the FPGA holds.

The loader runs as a child process on a thread of its own -- a write takes a
minute or more, which the bench's thread cannot sit out -- and everything it
prints is handed back a line at a time. The bench decides what any of it
means; nothing here knows about interlocks.
"""
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

#: openFPGALoader's name for the board, which also picks the cable.
BOARD = "de10lite"

#: A write that has not finished by then is not going to: the blaster has gone
#: or the loader is waiting for something that will not come. Several times
#: the minute or two a MAX 10 normally takes.
TIMEOUT_S = 600.0

#: What the bench keeps of the output for an error message.
TAIL_LINES = 6

#: The progress bar openFPGALoader redraws with carriage returns, e.g.
#: ``Write CFM0: [=========>          ] 47.50%``.
_PROGRESS = re.compile(r"^(?P<phase>[^\[]*?)[\s:]*\[[^\]]*\]\s*"
                       r"(?P<percent>\d+(?:\.\d+)?)\s*%")


def parse_line(line: str):
    """``(phase, percent)`` for a progress line, or None for any other."""
    match = _PROGRESS.search(line)
    if not match:
        return None
    return match["phase"].strip() or None, float(match["percent"])


class Flasher:
    """One loader and one image, and at most one write at a time.

    loader -- the loader's command line up to its arguments, e.g.
              ``["openFPGALoader"]``; a list so a test can put an
              interpreter in front of a stub script
    image  -- the ``.pof`` to write
    """

    def __init__(self, loader, image):
        self.loader = list(loader)
        self.image = Path(image).expanduser()
        self._process = None
        self._info_key = None
        self._info = None

    # -- what there is -------------------------------------------------
    def problem(self):
        """Why a write cannot start, or None if it can."""
        program = self.loader[0]
        if shutil.which(program) is None and not Path(program).is_file():
            return (f"{program} is not installed on the server, so the board "
                    "cannot be flashed from here.")
        if not self.image.is_file():
            return f"No firmware image at {self.image}."
        return None

    def image_info(self):
        """Name, date and commit of the image, or None if there is none.

        The commit is asked of git only when the file changes, since this is
        read for every redraw and a pull is what changes it.
        """
        try:
            stat = self.image.stat()
        except OSError:
            return None
        key = (stat.st_mtime_ns, stat.st_size)
        if key != self._info_key:
            self._info_key = key
            self._info = {
                "name": self.image.name,
                "path": str(self.image),
                "time": time.strftime("%Y-%m-%d %H:%M",
                                      time.localtime(stat.st_mtime)),
                "commit": _commit_of(self.image),
            }
        return self._info

    @property
    def running(self) -> bool:
        return self._process is not None

    # -- writing -------------------------------------------------------
    def start(self, on_line, on_done):
        """Write the image. Returns at once; the work happens on a thread.

        on_line -- ``on_line(text)`` for every line the loader prints,
                   progress redraws included
        on_done -- ``on_done(returncode, tail)`` once it has exited, with the
                   last lines it printed; called exactly once

        Both are called from the loader's thread.
        """
        if self._process is not None:
            raise RuntimeError("a write is already running")
        command = self.loader + ["-b", BOARD, str(self.image)]
        self._process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT)
        threading.Thread(target=self._run, args=(self._process, on_line,
                                                 on_done),
                         name="flash", daemon=True).start()

    def stop(self):
        """Kill a running write. For shutdown: the flash is left half written,
        which a blank board survives -- the next write starts over."""
        process = self._process
        if process is not None:
            process.kill()

    def _run(self, process, on_line, on_done):
        timed_out = threading.Event()

        def expire():
            timed_out.set()
            process.kill()

        watchdog = threading.Timer(TIMEOUT_S, expire)
        watchdog.daemon = True
        watchdog.start()
        tail = []
        pending = b""

        def emit(raw):
            nonlocal tail
            text = raw.decode("utf-8", "replace").strip()
            # A redraw already passed on before its line ended comes round
            # again when it does.
            if text and (not tail or text != tail[-1]):
                tail = (tail + [text])[-TAIL_LINES:]
                on_line(text)

        try:
            # Raw reads, not lines: the progress bar redraws behind a carriage
            # return and ends no line until the next redraw, which may be a
            # long write away.
            while chunk := process.stdout.read1(256):
                pending += chunk
                *lines, pending = re.split(rb"[\r\n]", pending)
                for raw in lines:
                    emit(raw)
                if parse_line(pending.decode("utf-8", "replace")):
                    emit(pending)
            emit(pending)
            code = process.wait()
        finally:
            watchdog.cancel()
            self._process = None
        if timed_out.is_set():
            tail = (tail + [f"Stopped after {TIMEOUT_S:g} s without "
                            "finishing"])[-TAIL_LINES:]
        on_done(code, tail)


def _commit_of(path):
    """The short hash of the last commit that touched ``path``, if git knows."""
    try:
        result = subprocess.run(
            ["git", "-C", str(path.parent), "log", "-1", "--format=%h",
             "--", path.name],
            capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None
