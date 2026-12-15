from __future__ import annotations

import ctypes
import getpass
import sys

from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

from . import theme
from .main_window import MainWindow


SERVER_NAME = f"QResGUI-{getpass.getuser()}"


def ask_running_copy_to_show() -> bool:
    """Whether another QRes GUI is already running; if so, it has been asked to show its window.

    Two copies would each keep the whole config in memory and overwrite the
    other's changes when they save.
    """
    socket = QLocalSocket()
    socket.connectToServer(SERVER_NAME)
    if not socket.waitForConnected(500):
        return False
    socket.write(b"show")
    socket.waitForBytesWritten(500)
    socket.disconnectFromServer()
    return True


def listen_for_second_copy(window: MainWindow) -> QLocalServer:
    server = QLocalServer(window)
    QLocalServer.removeServer(SERVER_NAME)  # a crashed copy can leave its name behind
    server.listen(SERVER_NAME)
    server.newConnection.connect(lambda: (server.nextPendingConnection(), window.show_from_tray()))
    return server


def main() -> int:
    # Own taskbar identity, so Windows shows our icon rather than Python's.
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("QResGUI")
    app = QApplication(sys.argv)
    if ask_running_copy_to_show():
        return 0
    app.setApplicationName("QRes GUI")
    app.setWindowIcon(theme.app_icon())
    # We manage quitting ourselves, so hiding the window to the tray doesn't exit.
    app.setQuitOnLastWindowClosed(False)
    theme.apply(app)
    window = MainWindow()
    listen_for_second_copy(window)
    # Started with Windows: straight to the tray, if there is one to open it from.
    if "--tray" in sys.argv[1:] and window.tray is not None:
        window.started_in_tray = True
    else:
        window.show()
    return app.exec()
