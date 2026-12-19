"""Reads and raises windows on the desktop."""

import os
from typing import Any, Dict, Optional, Tuple


def front_window() -> Optional[Dict[str, int]]:
    """The window the user is typing in, as the arguments that bring it forward."""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32")
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        window, pid = user32.GetForegroundWindow(), wintypes.DWORD()
        user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
    except (ImportError, AttributeError, OSError):
        return None
    return {"pid": pid.value, "window_id": window} if window and pid.value else None


def _user32() -> Any:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    return user32


def window_program(window: int) -> str:
    """The lower-case file stem of the program that owns the window, such as "notepad"."""
    try:
        import ctypes
        from ctypes import wintypes

        pid = wintypes.DWORD()
        _user32().GetWindowThreadProcessId(window, ctypes.byref(pid))
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(0x1000, False, pid.value)
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buffer = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return ""
        finally:
            kernel32.CloseHandle(handle)
    except (ImportError, AttributeError, OSError):
        return ""
    return os.path.splitext(os.path.basename(buffer.value))[0].lower()


def top_windows() -> Dict[int, Tuple[int, str]]:
    """Visible windows with a title, as window id to (pid, title)."""
    found: Dict[int, Tuple[int, str]] = {}
    try:
        import ctypes
        from ctypes import wintypes

        user32 = _user32()
        user32.IsWindowVisible.argtypes = [wintypes.HWND]

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def each(window: int, _: int) -> bool:
            if window and user32.IsWindowVisible(window):
                size = user32.GetWindowTextLengthW(window)
                if size:
                    buffer = ctypes.create_unicode_buffer(size + 1)
                    user32.GetWindowTextW(window, buffer, size + 1)
                    pid = wintypes.DWORD()
                    user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
                    found[int(window)] = (pid.value, buffer.value)
            return True

        user32.EnumWindows(each, 0)
    except (ImportError, AttributeError, OSError):
        return {}
    return found


def show_window(window: int) -> bool:
    """Bring a window to the front, restoring it when it is minimised."""
    try:
        user32 = _user32()
        if not user32.IsWindow(window):
            return False
        if user32.IsIconic(window):
            user32.ShowWindow(window, 9)
        return bool(user32.SetForegroundWindow(window))
    except (ImportError, AttributeError, OSError):
        return False
