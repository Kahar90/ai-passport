"""Capture the window the user works in for Ask Passport companion turns."""

from __future__ import annotations

import ctypes
import sys
from typing import Optional, Tuple

from PIL import ImageGrab

from .ask import AskImage
from .snip import encode_area

_IS_WINDOWS = sys.platform == "win32"

DWMWA_EXTENDED_FRAME_BOUNDS = 9

if _IS_WINDOWS:
    from ctypes import wintypes

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    try:
        _dwmapi = ctypes.windll.dwmapi
        _user32 = ctypes.windll.user32
    except Exception:
        _dwmapi = None
        _user32 = None
else:
    _RECT = None
    _dwmapi = None
    _user32 = None


def window_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    if not _IS_WINDOWS or _dwmapi is None or _user32 is None:
        return None
    try:
        if not isinstance(hwnd, int) or isinstance(hwnd, bool) or hwnd == 0:
            return None
        if not _user32.IsWindow(hwnd):
            return None
        if _user32.IsIconic(hwnd):
            return None
        rect = _RECT()
        result = _dwmapi.DwmGetWindowAttribute(
            hwnd,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if result != 0:
            return None
        left = int(rect.left)
        top = int(rect.top)
        right = int(rect.right)
        bottom = int(rect.bottom)
        if right <= left or bottom <= top:
            return None
        return left, top, right, bottom
    except Exception:
        return None


def capture_window(hwnd: int) -> Optional[AskImage]:
    if not _IS_WINDOWS:
        return None
    try:
        rect = window_rect(hwnd)
        if rect is None:
            return None
        image = ImageGrab.grab(bbox=rect, all_screens=True)
        return encode_area(image)
    except Exception:
        return None


__all__ = [
    "DWMWA_EXTENDED_FRAME_BOUNDS",
    "capture_window",
    "window_rect",
]
