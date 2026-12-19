"""A passive borderless window that plays a :class:`Scene` with per-pixel alpha."""

from __future__ import annotations

import ctypes
import sys
import time
import tkinter as tk
from typing import Any, Callable, Hashable, Iterable, Mapping, Optional, Tuple

from PIL import Image

from .motion import ACTIVE_FPS, FADE, MOVE, Spring, Ticker
from .overlay import _WindowGuard
from .silk import reduced_motion
from .stage import Element, Plate, Rect, Scene

LIFT = 14
SINK = 8

_IS_WINDOWS = sys.platform == "win32"
_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_NOACTIVATE = 0x08000000
_WDA_EXCLUDEFROMCAPTURE = 0x00000011
_ULW_ALPHA = 2
_AC_SRC_OVER = 0
_AC_SRC_ALPHA = 1

if _IS_WINDOWS:
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32")
    _gdi32 = ctypes.WinDLL("gdi32")

    class _BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", ctypes.c_ubyte),
            ("BlendFlags", ctypes.c_ubyte),
            ("SourceConstantAlpha", ctypes.c_ubyte),
            ("AlphaFormat", ctypes.c_ubyte),
        ]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    for _name, _result, _arguments in (
        ("GetParent", wintypes.HWND, [wintypes.HWND]),
        ("GetWindowLongPtrW", ctypes.c_ssize_t, [wintypes.HWND, ctypes.c_int]),
        ("SetWindowLongPtrW", ctypes.c_ssize_t, [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]),
        ("SetWindowDisplayAffinity", wintypes.BOOL, [wintypes.HWND, wintypes.DWORD]),
        ("GetDC", wintypes.HDC, [wintypes.HWND]),
        ("ReleaseDC", ctypes.c_int, [wintypes.HWND, wintypes.HDC]),
        (
            "UpdateLayeredWindow",
            wintypes.BOOL,
            [
                wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT),
                ctypes.POINTER(wintypes.SIZE), wintypes.HDC, ctypes.POINTER(wintypes.POINT),
                wintypes.DWORD, ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD,
            ],
        ),
    ):
        getattr(_user32, _name).restype = _result
        getattr(_user32, _name).argtypes = _arguments
    for _name, _result, _arguments in (
        ("CreateCompatibleDC", wintypes.HDC, [wintypes.HDC]),
        ("DeleteDC", wintypes.BOOL, [wintypes.HDC]),
        (
            "CreateDIBSection",
            wintypes.HANDLE,
            [
                wintypes.HDC, ctypes.POINTER(_BITMAPINFOHEADER), wintypes.UINT,
                ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
            ],
        ),
        ("SelectObject", wintypes.HANDLE, [wintypes.HDC, wintypes.HANDLE]),
        ("DeleteObject", wintypes.BOOL, [wintypes.HANDLE]),
    ):
        getattr(_gdi32, _name).restype = _result
        getattr(_gdi32, _name).argtypes = _arguments
else:
    _user32 = None
    _gdi32 = None


class _Surface:
    """One reusable bitmap, so a steady animation allocates nothing in GDI."""

    def __init__(self) -> None:
        self._size: Optional[Tuple[int, int]] = None
        self._dc: Any = None
        self._bitmap: Any = None
        self._previous: Any = None
        self._bits: Optional[int] = None

    def push(self, hwnd: int, image: Image.Image, x: int, y: int, alpha: float) -> None:
        if _user32 is None or not hwnd:
            return
        screen = _user32.GetDC(None)
        if not screen:
            return
        try:
            if image.size != self._size and not self._allocate(screen, image.size):
                return
            pixels = image.convert("RGBa").tobytes("raw", "BGRa")
            ctypes.memmove(self._bits, pixels, len(pixels))
            blend = _BLENDFUNCTION(
                _AC_SRC_OVER, 0, int(round(min(1.0, max(0.0, alpha)) * 255)), _AC_SRC_ALPHA
            )
            _user32.UpdateLayeredWindow(
                hwnd, screen,
                ctypes.byref(wintypes.POINT(x, y)), ctypes.byref(wintypes.SIZE(*image.size)),
                self._dc, ctypes.byref(wintypes.POINT(0, 0)), 0, ctypes.byref(blend), _ULW_ALPHA,
            )
        finally:
            _user32.ReleaseDC(None, screen)

    def _allocate(self, screen: Any, size: Tuple[int, int]) -> bool:
        self.release()
        self._dc = _gdi32.CreateCompatibleDC(screen)
        if not self._dc:
            return False
        header = _BITMAPINFOHEADER()
        header.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        header.biWidth, header.biHeight = size[0], -size[1]
        header.biPlanes, header.biBitCount = 1, 32
        bits = ctypes.c_void_p()
        self._bitmap = _gdi32.CreateDIBSection(
            self._dc, ctypes.byref(header), 0, ctypes.byref(bits), None, 0
        )
        if not self._bitmap or not bits.value:
            self.release()
            return False
        self._bits = bits.value
        self._previous = _gdi32.SelectObject(self._dc, self._bitmap)
        self._size = size
        return True

    def release(self) -> None:
        if self._dc:
            if self._previous:
                _gdi32.SelectObject(self._dc, self._previous)
            if self._bitmap:
                _gdi32.DeleteObject(self._bitmap)
            _gdi32.DeleteDC(self._dc)
        self._size = self._dc = self._bitmap = self._previous = self._bits = None


class SceneWindow:
    """Shows a scene, fades it in and out, and reports the pointer.

    ``on_pointer(kind, x, y)`` gets screen pixels. ``kind`` is ``move``,
    ``leave``, ``press`` or ``release``. A window without it ignores the mouse.
    """

    def __init__(
        self,
        root: Any,
        scale: float = 1.0,
        on_pointer: Optional[Callable[[str, int, int], None]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._root = root
        self._scale = scale
        self._on_pointer = on_pointer
        self._clock = clock
        self.scene = Scene()
        self._ticker = Ticker(root, self._step, clock)
        self._guard = _WindowGuard()
        self._surface = _Surface()
        self._top: Optional[tk.Toplevel] = None
        self._sink: Optional[tk.Frame] = None
        self._placed: Optional[Rect] = None
        self._opacity = Spring(0.0)
        self._lift = Spring(0.0)
        self._visible = False
        self._closed = False

    @property
    def visible(self) -> bool:
        """True until a dismissed window has faded out completely."""
        return self._visible

    @property
    def wrapper(self) -> Optional[int]:
        return self._guard.wrapper

    def prepare(self) -> None:
        if self._top is not None or self._closed:
            return
        top = tk.Toplevel(self._root)
        top.withdraw()
        top.configure(bg="#000000")
        top.overrideredirect(True)
        for name in ("-topmost", "-toolwindow"):
            try:
                top.wm_attributes(name, True)
            except tk.TclError:
                pass
        sink = tk.Frame(top, bg="#000000", highlightthickness=0, borderwidth=0)
        sink.place(x=0, y=0, width=1, height=1)
        report = self._on_pointer
        if report is not None:
            for event, kind in (
                ("<Enter>", "move"), ("<Motion>", "move"), ("<Leave>", "leave"),
                ("<ButtonPress-1>", "press"), ("<ButtonRelease-1>", "release"),
            ):
                sink.bind(event, lambda e, kind=kind: report(kind, e.x_root, e.y_root))
        self._top, self._sink = top, sink
        top.update_idletasks()
        self._guard.attach(top)
        self._style()

    def _style(self) -> None:
        if _user32 is None or self._top is None:
            return
        client = int(self._top.winfo_id())
        wrapper = self._guard.wrapper or _user32.GetParent(client) or client
        extra = _WS_EX_TRANSPARENT | _WS_EX_NOACTIVATE if self._on_pointer is None else 0
        # Only the outer window is layered. The mouse skips a layered child, so no button would work.
        for hwnd, more in ((client, extra), (wrapper, extra | _WS_EX_LAYERED)):
            style = int(_user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE) or 0)
            _user32.SetWindowLongPtrW(hwnd, _GWL_EXSTYLE, style | more)
        _user32.SetWindowDisplayAffinity(wrapper, _WDA_EXCLUDEFROMCAPTURE)

    def set_cursor(self, name: str) -> None:
        if self._sink is not None:
            self._sink.configure(cursor=name)

    def present(
        self,
        plates: Iterable[Plate],
        elements: Iterable[Element],
        starts: Optional[Mapping[Hashable, Rect]] = None,
    ) -> None:
        """Move to this picture. The first one fades in, or grows from ``starts``."""
        if self._closed:
            return
        self.prepare()
        now = self._clock()
        if not self._visible:
            self.scene.reset()
            self.scene.still = reduced_motion()
            handed = starts is not None and not self.scene.still
            self._opacity.jump(1.0 if handed or self.scene.still else 0.0)
            self._lift.jump(0.0 if handed or self.scene.still else LIFT * self._scale)
        self.scene.set(plates, elements, now, starts)
        self._opacity.to(1.0, now, FADE)
        self._lift.to(0.0, now, MOVE)
        first = not self._visible
        self._visible = True
        self._ticker.wake()
        if first and self._top is not None:
            self._guard.show_no_activate(self._top)

    def dismiss(self) -> None:
        if self._closed or not self._visible:
            return
        now = self._clock()
        if self.scene.still:
            self._hide()
            return
        self._opacity.to(0.0, now, FADE)
        self._lift.to(SINK * self._scale, now, MOVE)
        self._ticker.wake()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._visible = False
        self._ticker.stop()
        self._guard.restore()
        self._surface.release()
        top, self._top, self._sink = self._top, None, None
        if top is not None:
            try:
                top.destroy()
            except tk.TclError:
                pass

    def _hide(self) -> None:
        self._visible = False
        self._placed = None
        self._ticker.stop()
        self.scene.reset()
        if self._top is not None:
            try:
                self._top.withdraw()
            except tk.TclError:
                pass

    def _step(self, now: float) -> int:
        if self._closed or not self._visible or self._top is None:
            return 0
        opacity = self._opacity.at(now)
        if self._opacity.target <= 0.0 and opacity < 0.01:
            self._hide()
            return 0
        drawn = self.scene.frame(now)
        if drawn is None:
            return 0
        image, x, y = drawn
        y += int(round(self._lift.at(now)))
        self._surface.push(self._guard.wrapper or 0, image, x, y, opacity)
        resting = self._opacity.settled(now, 0.004) and self._lift.settled(now, 0.5)
        self._place((x, y, x + image.width, y + image.height), resting)
        return self.scene.fps(now) if resting else ACTIVE_FPS

    def _place(self, rect: Rect, resting: bool) -> None:
        """Tell Tk after the bitmap moved. While the window lifts, only size matters."""
        old = self._placed
        if rect == old or self._top is None or self._sink is None:
            return
        if old is not None and not resting and (
            (old[2] - old[0], old[3] - old[1]) == (rect[2] - rect[0], rect[3] - rect[1])
        ):
            return
        self._placed = rect
        left, top, right, bottom = rect
        try:
            self._top.geometry(f"{right - left}x{bottom - top}+{left}+{top}")
            self._sink.place(x=0, y=0, width=right - left, height=bottom - top)
        except tk.TclError:
            pass

