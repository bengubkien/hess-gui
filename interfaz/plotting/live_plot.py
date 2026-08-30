import collections

from interfaz.serial_protocol import telemetry

from PyQt6.QtCore import QTimer
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure

REDRAW_HZ = 25.0    # canvas repaints per second, independent of the sample rate
WINDOW_S = 10.0     # width of the scrolling time window


def unit_label(signal_names) -> str:
    """Y-axis label for a plot holding ``signal_names``.

    Windows are usually split by unit (that is the point of having several), so
    a window showing only currents or only voltages can name its axis properly.

    The unit comes from the signal table rather than from the name, because the
    controller signals do not have one: a sliding surface, a gain and a duty
    cycle are all dimensionless, and a window mixing them gets a bare label.
    """
    units = {telemetry.BY_NAME[n].unit for n in signal_names
             if n in telemetry.BY_NAME}
    if len(units) == 1:
        unit = units.pop()
        return {"A": "Current (A)", "V": "Voltage (V)"}.get(unit, "Value")
    if signal_names:
        if all("current" in n.lower() for n in signal_names):
            return "Current (A)"
        if all("voltage" in n.lower() for n in signal_names):
            return "Voltage (V)"
    return "Signals"


class LivePlotWidget(FigureCanvas):
    """A scrolling plot of a fixed subset of the acquired signals.

    Appending a sample only touches deques; the canvas repaints on a timer. With
    several windows open that bounds the cost at REDRAW_HZ redraws per window
    per second instead of one redraw per sample per window.
    """

    def __init__(self, signal_names, palette, max_points=2000, parent=None):
        self.signal_names = list(signal_names)
        self.max_points = max_points
        self.palette = palette

        # One x deque per signal rather than a shared one: a window may hold
        # signals the running command does not carry, and those have to stay
        # empty instead of borrowing another signal's timestamps.
        self.x_data = {}
        self.y_data = {}
        self.lines = {}

        fig = Figure(facecolor=palette.plot_bg)
        self.ax = fig.add_subplot(111)

        super().__init__(fig)
        self.setParent(parent)

        for name in self.signal_names:
            self.x_data[name] = collections.deque(maxlen=max_points)
            self.y_data[name] = collections.deque(maxlen=max_points)
            line, = self.ax.plot([], [], label=name, linewidth=1.5)
            self.lines[name] = line

        self._dirty = False
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._redraw)
        self._timer.start(int(1000 / REDRAW_HZ))

        # Apply theme-dependent styling to axes, spines, grid and legend.
        self.apply_theme(palette)

    # ------------------------------------------------------------------
    # theming
    # ------------------------------------------------------------------
    def apply_theme(self, palette):
        """Recolor the figure, axes, grid, lines and legend for ``palette``."""
        self.palette = palette
        fig = self.figure

        fig.set_facecolor(palette.plot_bg)
        self.ax.set_facecolor(palette.plot_bg)

        for spine in self.ax.spines.values():
            spine.set_color(palette.plot_grid)

        self.ax.xaxis.label.set_color(palette.plot_text)
        self.ax.yaxis.label.set_color(palette.plot_text)
        self.ax.tick_params(colors=palette.plot_axis, which='both')
        self.ax.grid(True, color=palette.plot_grid, linestyle='--')

        self.ax.set_xlabel("Time (s)")
        self.ax.set_ylabel(unit_label(self.signal_names))

        # Recolor existing lines from the theme series palette.
        for i, name in enumerate(self.signal_names):
            self.lines[name].set_color(palette.plot_series[i % len(palette.plot_series)])

        if self.signal_names:
            legend = self.ax.legend(facecolor=palette.surface,
                                    edgecolor=palette.border, loc="upper left")
            for text in legend.get_texts():
                text.set_color(palette.plot_text)

        self.draw_idle()

    # ------------------------------------------------------------------
    # data
    # ------------------------------------------------------------------
    def append(self, timestamp: float, values_dict: dict[str, float]):
        """Record one sample. Signals absent from ``values_dict`` are skipped.

        Skipping rather than substituting 0.0 matters: a window may show signals
        that the running command does not send, and a flat line at zero would
        read as a real measurement.
        """
        for name in self.signal_names:
            if name in values_dict:
                self.x_data[name].append(timestamp)
                self.y_data[name].append(values_dict[name])
                self._dirty = True

    def _redraw(self):
        if not self._dirty:
            return
        self._dirty = False

        x_max = None
        for xs in self.x_data.values():
            if xs and (x_max is None or xs[-1] > x_max):
                x_max = xs[-1]
        if x_max is None:
            return

        # Drop points that have scrolled off the left edge, so each deque holds
        # exactly the visible window. Autoscaling Y is then a C-level min/max
        # over a few hundred points and tracks what is actually on screen.
        cutoff = x_max - WINDOW_S
        for name in self.signal_names:
            xs, ys = self.x_data[name], self.y_data[name]
            while xs and xs[0] < cutoff:
                xs.popleft()
                ys.popleft()
            self.lines[name].set_data(xs, ys)

        x_min = min((xs[0] for xs in self.x_data.values() if xs), default=x_max)
        self.ax.set_xlim(x_min, x_max + 0.1)

        filled = [ys for ys in self.y_data.values() if ys]
        if filled:
            ymin = min(min(ys) for ys in filled)
            ymax = max(max(ys) for ys in filled)
            padding = max(0.1, (ymax - ymin) * 0.1)
            self.ax.set_ylim(ymin - padding, ymax + padding)

        self.draw_idle()

    def stop(self):
        """Stop repainting; called when the owning window goes away."""
        self._timer.stop()

    def clear(self):
        for name in self.signal_names:
            self.x_data[name].clear()
            self.y_data[name].clear()
            self.lines[name].set_data([], [])
        self._dirty = False
        self.draw_idle()
