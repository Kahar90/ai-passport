"""A sheet in the card's color that dissolves, so that new content fades in.

Tk can't draw anything half transparent inside a window, and recoloring every word,
cell and picture of an answer drops frames. One sheet over them costs one call a frame."""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
from typing import Any, Optional, Tuple

Rect = Tuple[int, int, int, int]
_EXSTYLE = -20
# Layered, click-through, a tool window that never takes the focus.
_STYLE = 0x00080000 | 0x00000020 | 0x00000080 | 0x08000000
_EXCLUDE_FROM_CAPTURE = 0x11


class Veil:
    def __init__(self, root: tk.Misc, color: str) -> None:
        self._top = tk.Toplevel(root, bg=color)
        self._top.withdraw()
        self._top.overrideredirect(True)
        self._top.wm_attributes("-alpha", 1.0, "-topmost", True)
        self._shown: Optional[Rect] = None
        self._hwnd = 0
        if sys.platform == "win32":
            user32: Any = ctypes.windll.user32
            self._top.update_idletasks()
            self._hwnd = int(user32.GetParent(self._top.winfo_id()) or 0)
            handle = ctypes.c_void_p(self._hwnd)
            user32.SetWindowDisplayAffinity(handle, _EXCLUDE_FROM_CAPTURE)
            user32.SetWindowLongW(handle, _EXSTYLE, user32.GetWindowLongW(handle, _EXSTYLE) | _STYLE)

    @property
    def shown(self) -> bool:
        return self._shown is not None

    def cover(self, rect: Rect, alpha: float) -> None:
        """Cover left, top, width and height. The first call also brings the sheet up."""

        left, top, width, height = rect
        if width < 1 or height < 1:
            return self.lift()
        self._top.wm_attributes("-alpha", max(0.0, min(1.0, alpha)))
        if rect == self._shown:
            return None
        if not self._hwnd:
            self._top.geometry(f"{width}x{height}+{left}+{top}")
            if not self.shown:
                self._top.deiconify()
        else:
            # Show without activating, above the panel.
            ctypes.windll.user32.SetWindowPos(
                ctypes.c_void_p(self._hwnd), ctypes.c_void_p(-1), left, top, width, height, 0x0010 | 0x0040
            )
        self._shown = rect
        return None

    def lift(self) -> None:
        if self._shown is None:
            return
        self._shown = None
        if self._hwnd:
            ctypes.windll.user32.ShowWindow(ctypes.c_void_p(self._hwnd), 0)
        else:
            self._top.withdraw()

    def close(self) -> None:
        self._shown = None
        try:
            self._top.destroy()
        except tk.TclError:
            pass
