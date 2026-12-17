"""One tray app per Windows session. A second start shows the window of the first."""

from __future__ import annotations

import ctypes
import os
import threading
from ctypes import wintypes
from typing import Any, Callable, Optional

NAME = r"Local\PassportTray"
ERROR_ALREADY_EXISTS = 183
INFINITE = 0xFFFFFFFF
ASFW_ANY = -1


class SingleInstance:
    """Holds a named event for as long as this process lives."""

    def __init__(self, name: str = NAME) -> None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateEventW.restype = wintypes.HANDLE
        kernel32.CreateEventW.argtypes = (
            ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR,
        )
        kernel32.SetEvent.argtypes = (wintypes.HANDLE,)
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        self._kernel32: Any = kernel32
        self._event = kernel32.CreateEventW(None, False, False, name)
        if not self._event:
            raise ctypes.WinError(ctypes.get_last_error())
        self.first = ctypes.get_last_error() != ERROR_ALREADY_EXISTS

    def ask_first_to_show(self) -> None:
        # Windows only lets the process the user just started give away the foreground.
        ctypes.WinDLL("user32").AllowSetForegroundWindow(ASFW_ANY)
        self._kernel32.SetEvent(self._event)

    def on_show_request(self, callback: Callable[[], None]) -> None:
        def wait() -> None:
            while self._kernel32.WaitForSingleObject(self._event, INFINITE) == 0:
                callback()

        threading.Thread(target=wait, name="passport-show", daemon=True).start()


def claim() -> Optional[SingleInstance]:
    """None where the Windows API is missing, so tests and tools still run."""

    return SingleInstance() if os.name == "nt" else None
