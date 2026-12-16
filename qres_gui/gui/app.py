from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from . import theme
from .main_window import MainWindow


# A named Windows event, one per signed-in session. Not QLocalServer: that lives in
# QtNetwork, which the built app leaves out (see QResGUI.spec).
EVENT_NAME = "Local\\QResGUI-show"
ERROR_ALREADY_EXISTS = 183
ASFW_ANY = -1

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
_k32.CreateEventW.restype = wintypes.HANDLE
_k32.SetEvent.argtypes = [wintypes.HANDLE]
_k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]


def claim_or_ask_to_show() -> int | None:
    """The event this copy now owns, or None if another QRes GUI is running and has been asked to show.

    Two copies would each keep the whole config in memory and overwrite the
    other's changes when they save.
    """
    handle = _k32.CreateEventW(None, False, False, EVENT_NAME)
    if ctypes.get_last_error() != ERROR_ALREADY_EXISTS:
        return handle
    ctypes.windll.user32.AllowSetForegroundWindow(ASFW_ANY)  # or its window only flashes in the taskbar
    _k32.SetEvent(handle)
    _k32.CloseHandle(handle)
    return None


def listen_for_second_copy(window: MainWindow, event: int) -> QTimer:
    def check() -> None:
        if _k32.WaitForSingleObject(event, 0) == 0:
            window.show_from_tray()

    timer = QTimer(window, interval=300, timeout=check)
    timer.start()
    return timer


def main() -> int:
    # Own taskbar identity, so Windows shows our icon rather than Python's.
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("QResGUI")
    app = QApplication(sys.argv)
    event = claim_or_ask_to_show()
    if event is None:
        return 0
    app.setApplicationName("QRes GUI")
    app.setWindowIcon(theme.app_icon())
    # We manage quitting ourselves, so hiding the window to the tray doesn't exit.
    app.setQuitOnLastWindowClosed(False)
    theme.apply(app)
    window = MainWindow()
    listen_for_second_copy(window, event)
    # Started with Windows: straight to the tray, if there is one to open it from.
    if "--tray" in sys.argv[1:] and window.tray is not None:
        window.started_in_tray = True
    else:
        window.show()
    return app.exec()
