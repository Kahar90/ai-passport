"""Which window has the keyboard, and giving it back after somebody typed in Passport.

Windows lets a program hand the keyboard to another window only while one of
its own windows is in front. Passport uses that right after a typed request,
because a paste goes to whichever window is in front.
"""

from __future__ import annotations

import ctypes
import re
import sys
import time
from ctypes import wintypes
from typing import Callable, Iterable

_IS_WINDOWS = sys.platform == "win32"
FOCUS_WAIT_SECONDS = 0.8
# An app gets its cursor back a moment after its window comes to the front.
SETTLE_SECONDS = 0.06

_NAMES = {
    "winword": "Word",
    "excel": "Excel",
    "powerpnt": "PowerPoint",
    "outlook": "Outlook",
    "olk": "Outlook",
    "onenote": "OneNote",
    "chrome": "Chrome",
    "msedge": "Edge",
    "firefox": "Firefox",
    "code": "VS Code",
    "notepad": "Notepad",
    "explorer": "File Explorer",
    "windowsterminal": "Terminal",
    "ms-teams": "Teams",
    "acrobat": "Acrobat",
}
# Windows Store apps all run inside this one, so its name says nothing.
_HOSTS = frozenset({"applicationframehost"})


def foreground() -> int:
    if not _IS_WINDOWS:
        return 0
    user32 = ctypes.WinDLL("user32")
    user32.GetForegroundWindow.restype = ctypes.c_void_p
    return int(user32.GetForegroundWindow() or 0)


def _has_keyboard(hwnd: int) -> bool:
    """True once a control in the front window takes keys."""

    from .copy_selection import _focused_target

    target = _focused_target()
    return target is not None and target.foreground_hwnd == hwnd and bool(target.focus_hwnd)


def bring_forward(hwnd: int) -> bool:
    user32 = ctypes.WinDLL("user32")
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    return bool(user32.SetForegroundWindow(hwnd))


def give_focus(
    hwnd: int,
    own: Iterable[int],
    *,
    front: Callable[[], int] = foreground,
    bring_forward: Callable[[int], bool] = bring_forward,
    has_keyboard: Callable[[int], bool] = _has_keyboard,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Hand the keyboard from one of ``own`` windows to ``hwnd``, and wait until it is there.

    When another window is in front, the user chose that one, so nothing moves.
    """

    if front() not in set(own):
        return True
    if not hwnd:
        return False
    bring_forward(hwnd)
    deadline = clock() + FOCUS_WAIT_SECONDS
    while clock() < deadline:
        if front() == hwnd and has_keyboard(hwnd):
            sleep(SETTLE_SECONDS)
            return True
        sleep(0.01)
    return front() == hwnd


def _program(hwnd: int) -> str:
    user32, kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    handle = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        path = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
            return ""
        return path.value
    finally:
        kernel32.CloseHandle(handle)


def _description(path: str) -> str:
    """The name a program gives itself, such as "Slack"."""

    version = ctypes.WinDLL("version")
    size = version.GetFileVersionInfoSizeW(path, None)
    if not size:
        return ""
    data = ctypes.create_string_buffer(size)
    if not version.GetFileVersionInfoW(path, 0, size, data):
        return ""
    found, length = ctypes.c_void_p(), wintypes.UINT()
    if not version.VerQueryValueW(
        data, "\\VarFileInfo\\Translation", ctypes.byref(found), ctypes.byref(length)
    ) or length.value < 4:
        return ""
    language, codepage = (ctypes.c_uint16 * 2).from_address(found.value)
    if not version.VerQueryValueW(
        data, f"\\StringFileInfo\\{language:04x}{codepage:04x}\\FileDescription",
        ctypes.byref(found), ctypes.byref(length),
    ) or not length.value:
        return ""
    return ctypes.wstring_at(found.value, length.value).split("\0", 1)[0].strip()


def app_name(hwnd: int) -> str:
    """A short name for the program that owns a window, or an empty string."""

    if not _IS_WINDOWS or not hwnd:
        return ""
    try:
        path = _program(hwnd)
        stem = re.split(r"[\\/]", path)[-1].rsplit(".", 1)[0]
        if not stem:
            return ""
        if stem.lower() in _NAMES:
            return _NAMES[stem.lower()]
        if stem.lower() in _HOSTS:
            from .screen import window_title

            return window_title(hwnd)[:24]
        return (_description(path) or stem[:1].upper() + stem[1:])[:24]
    except Exception:
        return ""


__all__ = ["app_name", "bring_forward", "foreground", "give_focus"]
