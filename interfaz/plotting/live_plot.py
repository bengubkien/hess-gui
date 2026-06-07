import collections
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.figure import Figure

class LivePlotWidget(FigureCanvas):
    def __init__(self, signal_names, palette, max_points=2000, parent=None):
        self.signal_names = signal_names
        self.max_points = max_points
        self.palette = palette

        # Initialize data structures
        self.x_data = collections.deque(maxlen=max_points)
        self.y_data = {name: collections.deque(maxlen=max_points) for name in signal_names}

        # Create figure and axis
        fig = Figure(facecolor=palette.plot_bg)
        self.ax = fig.add_subplot(111)

        # Set up one line per signal, colored from the theme's series palette
        self.lines = {}
        for i, name in enumerate(signal_names):
            color = palette.plot_series[i % len(palette.plot_series)]
            line, = self.ax.plot([], [], label=name, color=color, linewidth=1.5)
            self.lines[name] = line

        super().__init__(fig)
        self.setParent(parent)

        # Apply theme-dependent styling to axes, spines, grid and legend.
        self.apply_theme(palette)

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
        self.ax.set_ylabel("Signals")

        # Recolor existing lines from the theme series palette.
        for i, name in enumerate(self.signal_names):
            self.lines[name].set_color(palette.plot_series[i % len(palette.plot_series)])

        if self.signal_names:
            legend = self.ax.legend(facecolor=palette.surface,
                                    edgecolor=palette.border, loc="upper left")
            for text in legend.get_texts():
                text.set_color(palette.plot_text)

        self.draw_idle()

    def update_data(self, timestamp: float, values_dict: dict[str, float]):
        self.x_data.append(timestamp)
        for name in self.signal_names:
            val = values_dict.get(name, 0.0)
            self.y_data[name].append(val)
            self.lines[name].set_data(self.x_data, self.y_data[name])

        if self.x_data:
            # Set X axis range to show scrolling effect
            x_min = self.x_data[0]
            x_max = self.x_data[-1]
            if x_max - x_min > 10.0:  # Keep 10 second window once it grows
                x_min = x_max - 10.0
            self.ax.set_xlim(x_min, x_max + 0.1)

            # Recalculate Y limits dynamically based on current window data
            all_y_vals = []
            for name in self.signal_names:
                all_y_vals.extend(list(self.y_data[name]))

            if all_y_vals:
                ymin, ymax = min(all_y_vals), max(all_y_vals)
                padding = max(0.1, (ymax - ymin) * 0.1)
                self.ax.set_ylim(ymin - padding, ymax + padding)

        self.draw_idle()

    def clear(self):
        self.x_data.clear()
        for name in self.signal_names:
            self.y_data[name].clear()
            self.lines[name].set_data([], [])
        self.draw_idle()
