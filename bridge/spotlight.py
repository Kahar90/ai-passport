"""Screen-wide dim with a lit, ringed hole marking what Ask sends to the AI.

The spotlight never takes focus and is excluded from screen capture.  All
geometry lives in module-level pure functions so it can be unit tested without
a display; the windows are built lazily on the first ``dim()`` or ``light()``.
"""

from __future__ import annotations

import ctypes
import sys
import time
import tkinter as tk
from typing import Callable, Iterable, List, Optional, Tuple

from .overlay import (
    FADE_MS,
    _WindowGuard,
    _ease_out_cubic,
    enable_dpi_awareness,
)

Rect = Tuple[int, int, int, int]

_EDGE_SLACK = 2

_IS_WINDOWS = sys.platform == "win32"

# Dim colour and its fully transparent mix partner.  Alpha is applied per
# window with ``-alpha``; the fill colour stays constant.
_DIM_COLOR = "#000000"
_RING_COLOR = "#94d9ff"
_RING_WIDTH = 3
_DIM_ALPHA = 0.6
_HOLE_RADIUS = 16
_RING_RADIUS = 16

if _IS_WINDOWS:
    from ctypes import wintypes

    _user32 = ctypes.windll.user32
    _gdi32 = ctypes.windll.gdi32
    _dwmapi = ctypes.windll.dwmapi

    _GWL_EXSTYLE = -20
    _WS_EX_NOACTIVATE = 0x08000000
    _WS_EX_TOOLWINDOW = 0x00000080
    _WS_EX_TOPMOST = 0x00000008
    _WS_EX_TRANSPARENT = 0x00000020
    _WM_MOUSEACTIVATE = 0x0021
    _MA_NOACTIVATE = 3
    _SW_SHOWNOACTIVATE = 4
    _HWND_TOPMOST = -1
    _SWP_NOSIZE = 0x0001
    _SWP_NOMOVE = 0x0002
    _SWP_NOACTIVATE = 0x0010
    _SWP_SHOWWINDOW = 0x0040
    _WDA_EXCLUDEFROMCAPTURE = 0x00000011
    _RGN_DIFF = 4
    _MONITOR_DEFAULTTONEAREST = 2
    _MONITOR_DEFAULTTOPRIMARY = 1

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    _user32.GetParent.argtypes = [wintypes.HWND]
    _user32.GetParent.restype = wintypes.HWND
    _user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    _user32.SetWindowLongPtrW.argtypes = [
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_ssize_t,
    ]
    _user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
    _user32.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HRGN, wintypes.BOOL]
    _user32.SetWindowRgn.restype = ctypes.c_int

    _gdi32.CreateRectRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    _gdi32.CreateRectRgn.restype = wintypes.HRGN
    _gdi32.CreateRoundRectRgn.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
    ]
    _gdi32.CreateRoundRectRgn.restype = wintypes.HRGN
    _gdi32.CombineRgn.argtypes = [
        wintypes.HRGN,
        wintypes.HRGN,
        wintypes.HRGN,
        ctypes.c_int,
    ]
    _gdi32.CombineRgn.restype = ctypes.c_int
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.DeleteObject.restype = wintypes.BOOL

    _dwmapi.DwmFlush.argtypes = []
    _dwmapi.DwmFlush.restype = ctypes.c_long

    _MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(_RECT),
        wintypes.LPARAM,
    )
    _user32.EnumDisplayMonitors.argtypes = [
        wintypes.HDC,
        ctypes.c_void_p,
        _MONITORENUMPROC,
        wintypes.LPARAM,
    ]
    _user32.EnumDisplayMonitors.restype = wintypes.BOOL
    _user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    _user32.MonitorFromPoint.restype = wintypes.HMONITOR
    _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL

    class _MonitorInfo(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_ulong),
            ("rcMonitor", _RECT),
            ("rcWork", _RECT),
            ("dwFlags", ctypes.c_ulong),
        ]

    _MONITORINFO = _MonitorInfo


def _valid_rect(rect: object) -> bool:
    try:
        left, top, right, bottom = rect
    except (TypeError, ValueError):
        return False
    try:
        return left < right and top < bottom
    except TypeError:
        return False


def clip(rect: Rect, monitor: Rect) -> Optional[Rect]:
    if not _valid_rect(rect) or not _valid_rect(monitor):
        return None
    left = max(rect[0], monitor[0])
    top = max(rect[1], monitor[1])
    right = min(rect[2], monitor[2])
    bottom = min(rect[3], monitor[3])
    if left >= right or top >= bottom:
        return None
    return (left, top, right, bottom)


def hole_for(rect: Rect, monitor: Rect) -> Optional[Rect]:
    clipped = clip(rect, monitor)
    if clipped is None:
        return None
    return (
        clipped[0] - monitor[0],
        clipped[1] - monitor[1],
        clipped[2] - monitor[0],
        clipped[3] - monitor[1],
    )


def covers_monitor(rect: Rect, monitor: Rect, slack: int = 2) -> bool:
    if not _valid_rect(rect) or not _valid_rect(monitor):
        return False
    try:
        tolerance = max(0, slack)
    except TypeError:
        return False
    return (
        rect[0] <= monitor[0] + tolerance
        and rect[1] <= monitor[1] + tolerance
        and rect[2] >= monitor[2] - tolerance
        and rect[3] >= monitor[3] - tolerance
    )


def ring_rect(rect: Rect, monitors: Iterable[Rect], width: int = 3) -> Rect:
    if not _valid_rect(rect):
        return rect
    try:
        thickness = max(0, width)
    except TypeError:
        thickness = 0
    left, top, right, bottom = rect
    grow_left = grow_top = grow_right = grow_bottom = True
    for monitor in monitors or ():
        if not _valid_rect(monitor):
            continue
        if abs(left - monitor[0]) <= _EDGE_SLACK:
            grow_left = False
        if abs(top - monitor[1]) <= _EDGE_SLACK:
            grow_top = False
        if abs(right - monitor[2]) <= _EDGE_SLACK:
            grow_right = False
        if abs(bottom - monitor[3]) <= _EDGE_SLACK:
            grow_bottom = False
    return (
        left - (thickness if grow_left else 0),
        top - (thickness if grow_top else 0),
        right + (thickness if grow_right else 0),
        bottom + (thickness if grow_bottom else 0),
    )


def ring_inner_rect(rect: Rect, monitors: Iterable[Rect], width: int = 3) -> Rect:
    if not _valid_rect(rect):
        return rect
    try:
        thickness = max(0, width)
    except TypeError:
        thickness = 0
    left, top, right, bottom = rect
    on_left = on_top = on_right = on_bottom = False
    for monitor in monitors or ():
        if not _valid_rect(monitor):
            continue
        if abs(left - monitor[0]) <= _EDGE_SLACK:
            on_left = True
        if abs(top - monitor[1]) <= _EDGE_SLACK:
            on_top = True
        if abs(right - monitor[2]) <= _EDGE_SLACK:
            on_right = True
        if abs(bottom - monitor[3]) <= _EDGE_SLACK:
            on_bottom = True
    inner_left = left + (thickness if on_left else 0)
    inner_top = top + (thickness if on_top else 0)
    inner_right = right - (thickness if on_right else 0)
    inner_bottom = bottom - (thickness if on_bottom else 0)
    if inner_left >= inner_right or inner_top >= inner_bottom:
        return rect
    return (inner_left, inner_top, inner_right, inner_bottom)


def union_rect(rects: Iterable[Rect]) -> Optional[Rect]:
    try:
        iterator = iter(rects)
    except TypeError:
        return None
    left = top = right = bottom = None
    for rect in iterator:
        if not _valid_rect(rect):
            continue
        if left is None:
            left, top, right, bottom = rect
            continue
        left = min(left, rect[0])
        top = min(top, rect[1])
        right = max(right, rect[2])
        bottom = max(bottom, rect[3])
    if left is None or top is None or right is None or bottom is None:
        return None
    return (left, top, right, bottom)


def _enumerate_monitors() -> List[Rect]:
    """Return every monitor rectangle in physical virtual-screen pixels."""

    if not _IS_WINDOWS:
        return []
    monitors: List[Rect] = []

    def _callback(hmonitor, _hdc, _lprect, _lparam):
        try:
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if _user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                rect = info.rcMonitor
                if rect.right > rect.left and rect.bottom > rect.top:
                    monitors.append((rect.left, rect.top, rect.right, rect.bottom))
        except Exception:
            pass
        return True

    try:
        _user32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(_callback), 0)
    except Exception:
        return []
    return monitors


class _SpotWindow:
    """One passive, click-through, capture-excluded Toplevel."""

    def __init__(self, root: tk.Tk, rect: Rect, color: str) -> None:
        self._rect: Rect = rect
        self._guard = _WindowGuard()
        self._top = tk.Toplevel(root)
        self._top.withdraw()
        self._top.overrideredirect(True)
        try:
            self._top.configure(bg=color, highlightthickness=0, bd=0)
        except Exception:
            pass
        left, top, right, bottom = rect
        width = max(1, right - left)
        height = max(1, bottom - top)
        try:
            self._top.wm_maxsize(20000, 20000)
        except Exception:
            pass
        self._top.geometry(f"{width}x{height}+{left}+{top}")
        self._top.update_idletasks()
        self._guard.attach(self._top)
        self._wrapper = self._guard.wrapper
        self._apply_styles()
        self._exclude_from_capture()
        self._top.attributes("-alpha", 0.0)
        self._alpha = 0.0
        self._shown = False

    def _handles(self) -> List[int]:
        handles: List[int] = []
        try:
            client = int(self._top.winfo_id())
        except Exception:
            return handles
        try:
            parent = int(_user32.GetParent(client) or 0)
        except Exception:
            parent = 0
        if parent:
            handles.append(parent)
        handles.append(client)
        return handles

    def _apply_styles(self) -> None:
        if not _IS_WINDOWS:
            return
        styles = (
            _WS_EX_NOACTIVATE
            | _WS_EX_TOOLWINDOW
            | _WS_EX_TOPMOST
            | _WS_EX_TRANSPARENT
        )
        for hwnd in self._handles():
            try:
                exstyle = int(_user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE) or 0)
                _user32.SetWindowLongPtrW(hwnd, _GWL_EXSTYLE, exstyle | styles)
            except Exception:
                continue

    def _exclude_from_capture(self) -> None:
        if not _IS_WINDOWS:
            return
        hwnd = self._wrapper
        if not hwnd:
            return
        try:
            _user32.SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            pass

    def set_region(self, hole: Optional[Rect]) -> None:
        if not _IS_WINDOWS:
            return
        hwnd = self._wrapper
        if not hwnd:
            return
        try:
            left, top, right, bottom = self._rect
        except Exception:
            return
        width = max(1, right - left)
        height = max(1, bottom - top)
        full = _gdi32.CreateRectRgn(0, 0, width, height)
        if not full:
            return
        try:
            if hole is None:
                region = full
                full = None
            else:
                inner = _gdi32.CreateRoundRectRgn(
                    hole[0],
                    hole[1],
                    hole[2],
                    hole[3],
                    _HOLE_RADIUS,
                    _HOLE_RADIUS,
                )
                if not inner:
                    return
                try:
                    region = _gdi32.CreateRectRgn(0, 0, 0, 0)
                    if not region:
                        return
                    _gdi32.CombineRgn(region, full, inner, _RGN_DIFF)
                finally:
                    _gdi32.DeleteObject(inner)
            try:
                _user32.SetWindowRgn(hwnd, region, True)
            except Exception:
                _gdi32.DeleteObject(region)
        finally:
            if full:
                _gdi32.DeleteObject(full)

    def set_ring_region(self, outer: Rect, inner: Rect) -> None:
        if not _IS_WINDOWS:
            return
        hwnd = self._wrapper
        if not hwnd:
            return
        try:
            left, top, right, bottom = self._rect
        except Exception:
            return
        width = max(1, right - left)
        height = max(1, bottom - top)

        def _local(rect: Rect) -> Rect:
            return (
                rect[0] - left,
                rect[1] - top,
                rect[2] - left,
                rect[3] - top,
            )

        o = _local(outer)
        i = _local(inner)
        outer_rgn = _gdi32.CreateRoundRectRgn(
            o[0], o[1], o[2], o[3], _RING_RADIUS, _RING_RADIUS
        )
        if not outer_rgn:
            return
        try:
            inner_rgn = _gdi32.CreateRoundRectRgn(
                i[0], i[1], i[2], i[3], _RING_RADIUS, _RING_RADIUS
            )
            if not inner_rgn:
                return
            try:
                region = _gdi32.CreateRectRgn(0, 0, 0, 0)
                if not region:
                    return
                _gdi32.CombineRgn(region, outer_rgn, inner_rgn, _RGN_DIFF)
            finally:
                _gdi32.DeleteObject(inner_rgn)
            try:
                _user32.SetWindowRgn(hwnd, region, True)
            except Exception:
                _gdi32.DeleteObject(region)
        finally:
            _gdi32.DeleteObject(outer_rgn)

    def set_alpha(self, alpha: float) -> None:
        try:
            self._top.attributes("-alpha", max(0.0, min(1.0, float(alpha))))
            self._alpha = max(0.0, min(1.0, float(alpha)))
        except Exception:
            pass

    @property
    def alpha(self) -> Optional[float]:
        return getattr(self, "_alpha", None)

    def show(self) -> None:
        if self._shown:
            return
        self._shown = True
        self._guard.show_no_activate(self._top)

    def hide(self) -> None:
        if not self._shown:
            return
        self._shown = False
        try:
            self._top.withdraw()
        except Exception:
            pass

    @property
    def rect(self) -> Rect:
        return self._rect

    @rect.setter
    def rect(self, value: Rect) -> None:
        self._rect = value
        if not _valid_rect(value):
            return
        left, top, right, bottom = value
        width = max(1, right - left)
        height = max(1, bottom - top)
        try:
            self._top.geometry(f"{width}x{height}+{left}+{top}")
            self._top.update_idletasks()
        except Exception:
            pass

    def destroy(self) -> None:
        self._guard.restore()
        try:
            self._top.destroy()
        except Exception:
            pass


class Spotlight:
    """A dimmed screen with a lit, ringed hole that never takes focus."""

    def __init__(
        self,
        root: tk.Tk,
        monitors: Optional[Callable[[], List[Rect]]] = None,
    ) -> None:
        self._root = root
        self._monitors_fn = monitors or _enumerate_monitors
        self._dims: List[_SpotWindow] = []
        self._ring: Optional[_SpotWindow] = None
        self._monitor_key: Optional[Tuple[Rect, ...]] = None
        self._state = "hidden"
        self._closed = False
        self._fade_after: Optional[str] = None
        self._fade_start = 0.0
        self._fade_from = 0.0
        self._fade_to = 0.0
        self._fade_done: Optional[Callable[[], None]] = None
        self._ring_fade: Optional[Tuple[float, float]] = None
        self._ring_alpha = 0.0

    @property
    def state(self) -> str:
        return self._state

    def _monitors(self) -> List[Rect]:
        try:
            result = self._monitors_fn()
        except Exception:
            return []
        if not result:
            return []
        valid = [rect for rect in result if _valid_rect(rect)]
        return valid

    def _build(self, monitors: List[Rect]) -> None:
        self._destroy_windows()
        self._dims = []
        for rect in monitors:
            window = _SpotWindow(self._root, rect, _DIM_COLOR)
            window.rect = rect
            self._dims.append(window)
        if monitors:
            ring_rect_area = monitors[0]
            self._ring = _SpotWindow(self._root, ring_rect_area, _RING_COLOR)
            self._ring.rect = ring_rect_area
        else:
            self._ring = None
        self._monitor_key = tuple(monitors)

    def _destroy_windows(self) -> None:
        for window in self._dims:
            window.destroy()
        self._dims = []
        if self._ring is not None:
            self._ring.destroy()
            self._ring = None

    def _ensure_windows(self) -> bool:
        monitors = self._monitors()
        if not monitors:
            return False
        key = tuple(monitors)
        if key != self._monitor_key or not self._dims:
            self._build(monitors)
        return bool(self._dims)

    def prepare(self) -> None:
        """Build the hidden windows ahead of the first show.

        Idempotent and a no-op after ``close()``.  The state stays ``"hidden"``
        because the windows are created withdrawn at alpha 0.0.
        """

        if self._closed or not _IS_WINDOWS:
            return
        self._ensure_windows()

    def _cancel_fade(self) -> None:
        if self._fade_after is not None:
            try:
                self._root.after_cancel(self._fade_after)
            except Exception:
                pass
            self._fade_after = None

    def _fade(
        self,
        start: float,
        end: float,
        done: Optional[Callable[[], None]] = None,
        ring: Optional[Tuple[float, float]] = None,
    ) -> None:
        self._cancel_fade()
        self._fade_from = start
        self._fade_to = end
        self._fade_start = time.monotonic()
        self._fade_done = done
        self._ring_fade = ring
        self._fade_step()

    def _fade_step(self) -> None:
        self._fade_after = None
        if self._closed:
            return
        elapsed_ms = (time.monotonic() - self._fade_start) * 1000.0
        progress = min(1.0, max(0.0, elapsed_ms / FADE_MS)) if FADE_MS > 0 else 1.0
        eased = _ease_out_cubic(progress)
        alpha = self._fade_from + (self._fade_to - self._fade_from) * eased
        self._apply_alpha(alpha)
        if self._ring_fade is not None:
            ring_from, ring_to = self._ring_fade
            self._apply_ring_alpha(ring_from + (ring_to - ring_from) * eased)
        if progress >= 1.0:
            done = self._fade_done
            self._fade_done = None
            self._ring_fade = None
            if done is not None:
                done()
            return
        try:
            self._fade_after = self._root.after(16, self._fade_step)
        except Exception:
            self._fade_after = None

    def _apply_alpha(self, alpha: float) -> None:
        for window in self._dims:
            window.set_alpha(alpha)

    def _apply_ring_alpha(self, alpha: float) -> None:
        if self._ring is not None:
            self._ring.set_alpha(alpha)
            self._ring_alpha = alpha

    def dim(self) -> None:
        if self._closed or not _IS_WINDOWS:
            return
        if not self._ensure_windows():
            return
        for window in self._dims:
            window.set_region(None)
            window.show()
        if self._ring is not None:
            self._ring.hide()
        self._state = "dim"
        self._fade_to_dim()

    def light(self, rect: Rect) -> None:
        if self._closed or not _IS_WINDOWS:
            return
        if not _valid_rect(rect):
            return
        if not self._ensure_windows():
            return
        monitors = list(self._monitor_key or ())
        any_hole = False
        for window in self._dims:
            hole = hole_for(rect, window.rect)
            if hole is not None:
                any_hole = True
            window.set_region(hole)
            window.show()
        ring_visible = False
        if self._ring is not None:
            if any_hole:
                outer = ring_rect(rect, monitors, _RING_WIDTH)
                inner = ring_inner_rect(rect, monitors, _RING_WIDTH)
                self._ring.rect = outer
                self._ring.set_ring_region(outer, inner)
                self._apply_ring_alpha(0.0)
                self._ring.show()
                ring_visible = True
            else:
                self._ring.hide()
        self._state = "lit"
        self._fade_to_dim(ring=ring_visible)

    def _fade_to_dim(self, ring: bool = False) -> None:
        ring_fade = (0.0, 1.0) if ring else None
        current = self._current_alpha()
        if current >= _DIM_ALPHA - 1e-6:
            self._cancel_fade()
            self._ring_fade = None
            self._apply_alpha(_DIM_ALPHA)
            if ring_fade is not None:
                self._fade(_DIM_ALPHA, _DIM_ALPHA, ring=ring_fade)
            return
        self._fade(current, _DIM_ALPHA, ring=ring_fade)

    def _current_alpha(self) -> float:
        if self._fade_after is not None:
            return self._fade_from
        for window in self._dims:
            if window.alpha is not None:
                return window.alpha
        return 0.0

    def clear(self) -> None:
        if self._closed or not _IS_WINDOWS:
            return
        if not self._dims:
            self._state = "hidden"
            return
        self._state = "hidden"

        def _finish() -> None:
            for window in self._dims:
                window.hide()
            if self._ring is not None:
                self._ring.hide()

        self._fade(self._current_alpha(), 0.0, _finish, ring=(self._ring_alpha, 0.0))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel_fade()
        self._destroy_windows()
        self._monitor_key = None
        self._state = "hidden"


def _primary_monitor() -> Rect:
    monitors = _enumerate_monitors()
    if monitors:
        return monitors[0]
    return (0, 0, 1920, 1080)


def _primary_work_area() -> Rect:
    """Return the primary monitor's work area (``rcWork``) in physical pixels."""

    if not _IS_WINDOWS:
        return (0, 0, 1920, 1080)
    try:
        hmon = _user32.MonitorFromPoint(
            wintypes.POINT(0, 0), _MONITOR_DEFAULTTOPRIMARY
        )
        if hmon:
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if _user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                rect = info.rcWork
                if rect.right > rect.left and rect.bottom > rect.top:
                    return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        pass
    return _primary_monitor()


def _demo() -> None:
    enable_dpi_awareness()
    root = tk.Tk()
    root.withdraw()
    spot = Spotlight(root)

    def _light_center() -> None:
        primary = _primary_monitor()
        cx = (primary[0] + primary[2]) // 2
        cy = (primary[1] + primary[3]) // 2
        rect = (cx - 400, cy - 45, cx + 400, cy + 45)
        spot.light(rect)
        root.after(1500, _light_work_area)

    def _light_work_area() -> None:
        area = _primary_work_area()
        spot.light(area)
        root.after(1500, _finish)

    def _finish() -> None:
        spot.clear()
        root.after(int(FADE_MS) + 200, _quit)

    def _quit() -> None:
        spot.close()
        root.destroy()

    spot.dim()
    root.after(1500, _light_center)
    root.mainloop()


def _measure() -> None:
    import json

    enable_dpi_awareness()
    root = tk.Tk()
    root.withdraw()
    cold_ms: List[float] = []
    warm_ms: List[float] = []
    focus_changes = 0

    def _timed(spot: "Spotlight") -> float:
        nonlocal focus_changes
        before = _user32.GetForegroundWindow() if _IS_WINDOWS else 0
        start = time.perf_counter()
        spot.dim()
        try:
            _dwmapi.DwmFlush()
        except Exception:
            pass
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        after = _user32.GetForegroundWindow() if _IS_WINDOWS else 0
        if before != after:
            focus_changes += 1
        return round(elapsed_ms, 2)

    for _ in range(10):
        spot = Spotlight(root)
        cold_ms.append(_timed(spot))
        spot.close()

    for _ in range(10):
        spot = Spotlight(root)
        spot.prepare()
        warm_ms.append(_timed(spot))
        spot.close()

    root.destroy()
    print(json.dumps({
        "cold_ms": cold_ms,
        "warm_ms": warm_ms,
        "focus_changes": focus_changes,
    }))


if __name__ == "__main__":
    import sys as _sys

    if "--demo" in _sys.argv:
        _demo()
    elif "--measure" in _sys.argv:
        _measure()
