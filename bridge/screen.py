"""Capture the window the user works in for Ask Passport companion turns."""

from __future__ import annotations

import ctypes
import io
import re
import sys
from typing import Optional, Tuple

from PIL import Image, ImageChops, ImageGrab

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


def window_title(hwnd: int) -> str:
    """The title of a window, without the mail address of a signed-in account."""
    if not _IS_WINDOWS or _user32 is None or not hwnd:
        return ""
    text = ctypes.create_unicode_buffer(200)
    try:
        _user32.GetWindowTextW(ctypes.c_void_p(hwnd), text, 200)
    except Exception:
        return ""
    return re.sub(r"[^\s@]+@[^\s@]+\.[^\s@]+", "…", text.value)[:120]


def belongs_to(front: int, hwnd: int) -> bool:
    """True for the window itself and for a dialog it opened."""

    if front == hwnd:
        return True
    if not _IS_WINDOWS or _user32 is None or not front or not hwnd:
        return False
    try:
        handle = ctypes.c_void_p
        get_window, visible = _user32.GetWindow, _user32.IsWindowVisible
        get_process = _user32.GetWindowThreadProcessId
        get_window.argtypes, get_window.restype = [handle, ctypes.c_uint], handle
        visible.argtypes = [handle]
        get_process.argtypes = [handle, ctypes.POINTER(ctypes.c_ulong)]

        def process(window: int) -> int:
            found = ctypes.c_ulong()
            get_process(window, ctypes.byref(found))
            return found.value

        owner = front
        for _ in range(8):
            above = get_window(owner, 4)
            if not above:
                break
            if above == hwnd:
                return True
            owner = above
        # Excel gives some dialogs a hidden owner that lies exactly over the workbook.
        app, bounds = process(hwnd), window_rect(hwnd)
        if owner == front or not app or process(owner) != app or visible(owner):
            return False
        if bounds is None or window_rect(owner) != bounds:
            return False
        # Two maximized workbooks lie in one place. The dialog's own is the nearer one.
        below = get_window(front, 2)
        for _ in range(500):
            if not below or below == hwnd:
                return below == hwnd
            if visible(below) and process(below) == app and window_rect(below) == bounds:
                return False
            below = get_window(below, 2)
        return False
    except Exception:
        return False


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
    "belongs_to",
    "capture_window",
    "window_rect",
]


FIELD_CHANGED_PIXELS = 12


def unchanged_at(
    one: bytes, other: bytes, bounds: Tuple[int, int, int, int], rect: Tuple[int, int, int, int]
) -> bool:
    """True when two pictures of the window at ``bounds`` agree around ``rect``."""

    crops = []
    for data in (one, other):
        image = Image.open(io.BytesIO(data)).convert("L")
        across = image.width / (bounds[2] - bounds[0])
        down = image.height / (bounds[3] - bounds[1])
        left, top, right, bottom = rect
        box = (
            max(0, int((left - bounds[0] - 6) * across)),
            max(0, int((top - bounds[1] - 6) * down)),
            min(image.width, int((right - bounds[0] + 6) * across) + 1),
            min(image.height, int((bottom - bounds[1] + 6) * down) + 1),
        )
        crops.append(image.crop(box))
    if crops[0].size != crops[1].size:
        return False
    levels = ImageChops.difference(*crops).histogram()
    return sum(levels[40:]) <= crops[0].width * crops[0].height * 0.04


def field_changed(
    one: bytes, other: bytes, bounds: Tuple[int, int, int, int], rect: Tuple[int, int, int, int]
) -> bool:
    """True when the inside of a field at ``rect`` shows something new, such as typed text.

    A focus border around the field is left out, and two short digits are enough."""

    crops = []
    for data in (one, other):
        image = Image.open(io.BytesIO(data)).convert("L")
        across = image.width / (bounds[2] - bounds[0])
        down = image.height / (bounds[3] - bounds[1])
        left, top, right, bottom = rect
        box = (
            int((left - bounds[0] + 4) * across), int((top - bounds[1] + 4) * down),
            int((right - bounds[0] - 4) * across), int((bottom - bounds[1] - 4) * down),
        )
        if box[2] <= box[0] or box[3] <= box[1]:
            return True
        crops.append(image.crop(box))
    if crops[0].size != crops[1].size:
        return True
    return sum(ImageChops.difference(*crops).histogram()[40:]) >= FIELD_CHANGED_PIXELS


def nearly_same(one: AskImage, other: AskImage) -> bool:
    """True when two pictures differ by no more than noise, such as a blinking caret."""

    small = [
        Image.open(io.BytesIO(picture.data)).convert("L").resize((160, 100))
        for picture in (one, other)
    ]
    return sum(ImageChops.difference(*small).histogram()[16:]) <= 40


def looks_different(
    one: AskImage,
    other: AskImage,
    bounds: Optional[Tuple[int, int, int, int]] = None,
    beside: Optional[Tuple[int, int, int, int]] = None,
) -> bool:
    """True when more than a caret or a focus ring differs between two pictures.

    ``beside`` leaves out a control at that place on the screen, for pictures of the window
    at ``bounds``. A pressed button changes its own look before anything else happens."""

    small = []
    for picture in (one, other):
        image = Image.open(io.BytesIO(picture.data)).convert("L")
        if bounds is not None and beside is not None:
            across = image.width / (bounds[2] - bounds[0])
            down = image.height / (bounds[3] - bounds[1])
            image.paste(0, (
                max(0, int((beside[0] - bounds[0] - 6) * across)),
                max(0, int((beside[1] - bounds[1] - 6) * down)),
                max(0, min(image.width, int((beside[2] - bounds[0] + 6) * across) + 1)),
                max(0, min(image.height, int((beside[3] - bounds[1] + 6) * down) + 1)),
            ))
        small.append(image.resize((160, 100)))
    levels = ImageChops.difference(*small).histogram()
    return sum(levels[16:]) > 250
