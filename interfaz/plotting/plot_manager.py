from PyQt6.QtCore import QObject, QTimer

from interfaz.plotting.plot_window import PlotWindow


class PlotManager(QObject):
    """Owns the open plot windows and fans acquisition samples out to them.

    Acquisition workers know nothing about windows: they emit one sample per
    tick and this object routes it to every open window, each of which keeps
    only the signals it subscribed to. Windows can therefore be opened, closed
    or re-populated without touching the workers.

    Splitting signals across windows is purely a host-side concern -- it has to
    be, since the board's command set has no "both currents" combination (see
    serial_protocol/commands.py). Getting currents and voltages apart means
    streaming ALL and separating them here.

    Windows are views onto a running stream, not the reason it runs: opening
    and closing them never disturbs the acquisition, which is started and
    stopped from the transport controls.
    """

    def __init__(self, theme, parent=None):
        super().__init__(parent)
        self._theme = theme
        self._windows = []
        # Windows that have been closed but not yet destroyed; see _forget.
        self._closing = []
        self._next_index = 1
        # Plot time is acquisition time, not wall time. Each worker restarts its
        # clock at zero, so resuming after a pause adds the elapsed total back
        # to keep the axis monotonic -- appending points that went backwards in
        # x would corrupt the scrolling window.
        self._t_offset = 0.0
        self._last_t = 0.0

    # ------------------------------------------------------------------
    # window bookkeeping
    # ------------------------------------------------------------------
    def windows(self) -> list:
        return list(self._windows)

    def new_window(self, signal_names) -> PlotWindow:
        win = PlotWindow(signal_names, self._theme.current(), self._next_index)
        self._next_index += 1
        win.closed.connect(self._forget)
        # This list is also what keeps the window alive: a parentless QWidget
        # with no Python reference is garbage collected out from under Qt.
        self._windows.append(win)
        win.show()
        return win

    def _forget(self, win):
        """Handle a window the user just closed.

        Bookkeeping happens now so the window list is accurate immediately,
        including during application shutdown. Destruction is deferred, and
        `_closing` holds the reference until then: this runs inside the
        window's own closeEvent, and dropping the last reference there would
        have Python destroy the C++ widget while Qt is still unwinding
        through it.
        """
        if win not in self._windows:
            return
        self._windows.remove(win)
        self._closing.append(win)
        win.stop()
        QTimer.singleShot(0, lambda: self._release(win))

    def _release(self, win):
        if win in self._closing:
            self._closing.remove(win)
            win.deleteLater()

    def close_all(self):
        for win in list(self._windows):
            win.close()

    # ------------------------------------------------------------------
    # routing
    # ------------------------------------------------------------------
    def begin(self, signal_names, open_default=True):
        """Start a fresh run: drop stale traces and restart the time axis.

        ``open_default`` opens a window showing everything when none are up. A
        one-shot CSV capture wants that -- miss it and the data is gone -- while
        streaming does not: it runs continuously, so a window generated later
        fills in from the live stream just the same.
        """
        if open_default and not self._windows:
            self.new_window(signal_names)
        for win in self._windows:
            win.clear()
        self._t_offset = 0.0
        self._last_t = 0.0

    def resume(self):
        """Continue after a pause: keep the traces, carry on the time axis."""
        self._t_offset = self._last_t

    def dispatch(self, timestamp, values_dict):
        self._last_t = timestamp + self._t_offset
        for win in self._windows:
            win.append(self._last_t, values_dict)

    def apply_theme(self, palette):
        for win in self._windows:
            win.apply_theme(palette)
