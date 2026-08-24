from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QWidget, QVBoxLayout

from interfaz.plotting.live_plot import LivePlotWidget


def title_for(signal_names, index: int) -> str:
    """A short window title describing what the window shows."""
    if len(signal_names) == 1:
        return signal_names[0]
    if signal_names:
        if all("current" in n.lower() for n in signal_names):
            return "Currents"
        if all("voltage" in n.lower() for n in signal_names):
            return "Voltages"
    return f"Plot {index}"


class PlotWindow(QWidget):
    """A standalone live plot showing a subset of the acquired signals.

    Deliberately a parentless top-level QWidget rather than a QDialog: several
    of these are open at once, so each one needs its own taskbar entry, its own
    OS close button, and the ability to sit behind the main window. Closing one
    does not stop the running acquisition -- STOP does that.

    The signal set is fixed at construction. Reshaping a window means closing it
    and generating a new one, which keeps what is on screen a direct reflection
    of the checkboxes.
    """

    #: Emitted with the window itself just before it is destroyed.
    closed = pyqtSignal(object)

    def __init__(self, signal_names, palette, index=1):
        super().__init__(None, Qt.WindowType.Window)
        # No WA_DeleteOnClose: PlotManager's list is the sole owner, and it
        # releases the window one event-loop turn after `closed`. Two teardown
        # paths would race.
        self.resize(820, 600)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.plot_widget = LivePlotWidget(signal_names, palette)
        layout.addWidget(self.plot_widget)

        self.setWindowTitle(title_for(self.signal_names, index))

    @property
    def signal_names(self) -> list:
        return self.plot_widget.signal_names

    def append(self, timestamp, values_dict):
        self.plot_widget.append(timestamp, values_dict)

    def clear(self):
        self.plot_widget.clear()

    def apply_theme(self, palette):
        self.plot_widget.apply_theme(palette)

    def stop(self):
        """Halt the redraw timer. Called by PlotManager as it releases us."""
        self.plot_widget.stop()

    def closeEvent(self, event):
        self.closed.emit(self)
        super().closeEvent(event)
