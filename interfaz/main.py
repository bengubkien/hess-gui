import sys
from PyQt6.QtWidgets import QApplication
from interfaz.main_window import MainWindow

def main():
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    
    try:
        sys.exit(app.exec())
    except SystemExit:
        if hasattr(window, 'serial_object') and window.serial_object is not None:
            try:
                window.serial_object.close()
            except Exception:
                pass
        print("Closing window...")

if __name__ == "__main__":
    main()
