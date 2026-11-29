import sys
from PySide6.QtWidgets import QApplication
from ui import VideoCompressorApp


def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    window = VideoCompressorApp()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()