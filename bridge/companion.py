"""Companion-mode visuals: the dim spotlight plus the listening orb.

The visuals react to the companion events the direct pipeline emits.  All work
runs on the Tk thread; :class:`CompanionVisuals` never touches a widget from a
worker thread.  It keeps the target window from ``press`` so it can light the
right rectangle and read the window title for the looking label.  Transcript,
question and answer text are only ever drawn, never logged.
"""

from __future__ import annotations

import sys
from typing import Any, Callable, Dict, List, Optional, Tuple

from .orb import Orb, OrbView
from .screen import window_rect
from .spotlight import Spotlight, union_rect

Rect = Tuple[int, int, int, int]

_IS_WINDOWS = sys.platform == "win32"

FOREGROUND_POLL_MS = 250
LOOKING_MAX_CHARS = 30

if _IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.windll.user32
    try:
        _user32.GetForegroundWindow.restype = wintypes.HWND
        _user32.GetWindowTextW.argtypes = [
            wintypes.HWND,
            wintypes.LPWSTR,
            ctypes.c_int,
        ]
        _user32.GetWindowTextW.restype = ctypes.c_int
        _user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        _user32.MonitorFromWindow.restype = wintypes.HMONITOR
        _user32.MonitorFromRect.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        _user32.MonitorFromRect.restype = wintypes.HMONITOR
        _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
        _user32.GetMonitorInfoW.restype = wintypes.BOOL
    except Exception:
        pass

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_ulong),
            ("rcMonitor", _RECT),
            ("rcWork", _RECT),
            ("dwFlags", ctypes.c_ulong),
        ]

    _MONITOR_DEFAULTTONEAREST = 2
    _MONITOR_DEFAULTTOPRIMARY = 1
else:
    _user32 = None


def _foreground_window() -> int:
    if not _IS_WINDOWS or _user32 is None:
        return 0
    try:
        return int(_user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def _window_title(hwnd: int) -> str:
    if not _IS_WINDOWS or _user32 is None or not hwnd:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(512)
        length = _user32.GetWindowTextW(hwnd, buffer, 512)
        if length <= 0:
            return ""
        return buffer.value
    except Exception:
        return ""


def _looking_label(title: str) -> str:
    collapsed = " ".join(str(title or "").split())
    if not collapsed:
        return "Looking at your screen\u2026"
    if len(collapsed) > LOOKING_MAX_CHARS:
        collapsed = collapsed[:LOOKING_MAX_CHARS].rstrip()
    return "Looking at " + collapsed + "\u2026"


def _work_area_for(rect: Optional[Rect]) -> Rect:
    """Work area of the monitor holding ``rect``; primary when unknown."""

    if not _IS_WINDOWS or _user32 is None:
        return (0, 0, 1920, 1080)
    try:
        if rect is not None and rect[2] > rect[0] and rect[3] > rect[1]:
            r = _RECT(rect[0], rect[1], rect[2], rect[3])
            hmon = _user32.MonitorFromRect(ctypes.byref(r), _MONITOR_DEFAULTTONEAREST)
        else:
            hmon = _user32.MonitorFromWindow(0, _MONITOR_DEFAULTTOPRIMARY)
        if hmon:
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if _user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                work = info.rcWork
                if work.right > work.left and work.bottom > work.top:
                    return (work.left, work.top, work.right, work.bottom)
    except Exception:
        pass
    return (0, 0, 1920, 1080)


class CompanionVisuals:
    """Owns one Spotlight and one Orb and applies the companion design rules."""

    def __init__(
        self,
        root: Any,
        scale: float = 1.0,
        *,
        spotlight_factory: Optional[Callable[[Any], Any]] = None,
        orb_factory: Optional[Callable[[Any, float], Any]] = None,
        foreground: Optional[Callable[[], int]] = None,
        title: Optional[Callable[[int], str]] = None,
        work_area: Optional[Callable[[Optional[Rect]], Rect]] = None,
        allowed: Optional[Callable[[], Any]] = None,
        poll_ms: int = FOREGROUND_POLL_MS,
    ) -> None:
        self._root = root
        self._scale = scale
        self._spotlight = (
            spotlight_factory(root) if spotlight_factory is not None else Spotlight(root)
        )
        self._orb = (
            orb_factory(root, scale) if orb_factory is not None else Orb(root, scale)
        )
        self._foreground = foreground or _foreground_window
        self._title = title or _window_title
        self._work_area = work_area or _work_area_for
        self._allowed = allowed
        self._poll_ms = max(1, int(poll_ms))
        self._target: Optional[int] = None
        self._target_rect: Optional[Rect] = None
        self._selection: Optional[Rect] = None
        self._transcript = ""
        self._shown = False
        self._poll_id: Optional[str] = None
        self._prepared = False

    def prepare(self) -> None:
        if self._prepared:
            return
        self._prepared = True
        try:
            self._spotlight.prepare()
        except Exception:
            pass
        try:
            self._orb.prepare()
        except Exception:
            pass

    def _cancel_poll(self) -> None:
        if self._poll_id is not None:
            try:
                self._root.after_cancel(self._poll_id)
            except Exception:
                pass
            self._poll_id = None

    def _start_poll(self) -> None:
        if self._poll_id is not None:
            return
        try:
            self._poll_id = self._root.after(self._poll_ms, self._poll_foreground)
        except Exception:
            self._poll_id = None

    def _allowed_windows(self) -> set:
        if self._allowed is None:
            return set()
        try:
            values = self._allowed()
        except Exception:
            return set()
        allowed = set()
        try:
            for value in values or ():
                if isinstance(value, int) and not isinstance(value, bool) and value:
                    allowed.add(value)
        except TypeError:
            return set()
        return allowed

    def _poll_foreground(self) -> None:
        self._poll_id = None
        if not self._shown:
            return
        fg = self._foreground()
        if fg and fg != self._target and fg not in self._allowed_windows():
            self._clear_now()
            return
        self._start_poll()

    def _orb_work_area(self) -> Rect:
        return self._work_area(self._target_rect)

    def _show_orb(self, view: OrbView) -> None:
        try:
            self._orb.show(view, self._orb_work_area())
        except Exception:
            pass

    def _update_orb(self, view: OrbView) -> None:
        try:
            if getattr(self._orb, "view", None) is not None and self._shown:
                self._orb.update(view)
            else:
                self._orb.show(view, self._orb_work_area())
        except Exception:
            pass

    def _clear_now(self) -> None:
        self._cancel_poll()
        self._shown = False
        self._target = None
        self._target_rect = None
        self._selection = None
        self._transcript = ""
        try:
            self._spotlight.clear()
        except Exception:
            pass
        try:
            self._orb.hide()
        except Exception:
            pass

    def handle(self, name: str, data: Any) -> None:
        if not isinstance(data, dict):
            data = {}
        if name == "press":
            self._on_press(data)
        elif name == "transcript":
            self._on_transcript(data)
        elif name == "stream":
            self._on_stream(data)
        elif name == "screen":
            self._on_screen(data)
        elif name == "answered":
            self._on_answered(data)
        elif name == "level":
            self._on_level(data)
        elif name == "ended":
            self._clear_now()

    def _on_press(self, data: Dict[str, Any]) -> None:
        window = data.get("window")
        self._target = int(window) if isinstance(window, int) and window else None
        kind = data.get("kind")
        self._selection = self._selection_rect(data.get("bounds"))
        self._target_rect = window_rect(self._target) if self._target else None
        self._transcript = ""
        self._shown = True
        lit = (self._selection or self._target_rect) if kind == "selection" else None
        if lit is not None:
            try:
                self._spotlight.light(lit)
            except Exception:
                pass
        else:
            try:
                self._spotlight.dim()
            except Exception:
                pass
        self._show_orb(OrbView(state="listening"))
        self._start_poll()

    def _on_transcript(self, data: Dict[str, Any]) -> None:
        if not self._shown:
            return
        text = data.get("text")
        if not isinstance(text, str):
            text = ""
        live = bool(data.get("live"))
        self._transcript = text
        if live:
            self._update_orb(OrbView(state="listening", transcript=text, live=True))
        else:
            self._update_orb(OrbView(state="thinking", transcript=text, live=False))

    def _on_stream(self, data: Dict[str, Any]) -> None:
        if not self._shown:
            return
        text = data.get("text")
        if not isinstance(text, str):
            return
        self._transcript = text
        self._update_orb(OrbView(state="thinking", transcript=text, live=False))

    def _on_screen(self, data: Dict[str, Any]) -> None:
        if not self._shown:
            return
        used = bool(data.get("used"))
        if used:
            rect = self._target_rect or self._selection
            if rect is not None:
                try:
                    self._spotlight.light(rect)
                except Exception:
                    pass
            label = _looking_label(self._title(self._target) if self._target else "")
            self._update_orb(
                OrbView(state="looking", transcript=self._transcript, label=label)
            )
        else:
            try:
                self._spotlight.dim()
            except Exception:
                pass
            self._update_orb(
                OrbView(state="thinking", transcript=self._transcript)
            )

    def _on_answered(self, data: Dict[str, Any]) -> None:
        if not self._shown:
            return
        mode = data.get("mode")
        if mode is not None and mode != "answer":
            self._clear_now()
            return
        try:
            self._orb.hide()
        except Exception:
            pass

    def _on_level(self, data: Dict[str, Any]) -> None:
        if not self._shown:
            return
        level = data.get("level")
        if isinstance(level, bool) or not isinstance(level, (int, float)):
            return
        hear = getattr(self._orb, "hear", None)
        if not callable(hear):
            return
        try:
            hear(level)
        except Exception:
            pass

    def wave_origin(self) -> Any:
        try:
            return self._orb.wave_origin()
        except Exception:
            return None

    @staticmethod
    def _selection_rect(bounds: Any) -> Optional[Rect]:
        if not isinstance(bounds, (tuple, list)) or not bounds:
            return None
        rects = []
        for item in bounds:
            rect = CompanionVisuals._valid(item)
            if rect is not None:
                rects.append(rect)
        if not rects:
            return None
        return union_rect(rects)

    @staticmethod
    def _valid(rect: Any) -> Optional[Rect]:
        try:
            left, top, right, bottom = rect
            left, top, right, bottom = int(left), int(top), int(right), int(bottom)
        except (TypeError, ValueError):
            return None
        if right <= left or bottom <= top:
            return None
        return (left, top, right, bottom)

    def panel_closed(self) -> None:
        self._clear_now()

    def close(self) -> None:
        self._cancel_poll()
        self._shown = False
        try:
            self._spotlight.close()
        except Exception:
            pass
        try:
            self._orb.close()
        except Exception:
            pass


__all__ = ["CompanionVisuals", "FOREGROUND_POLL_MS", "LOOKING_MAX_CHARS"]
