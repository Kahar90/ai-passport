"""What was in front of the user when they pressed a shortcut, and how to name it."""

from __future__ import annotations

import ctypes
import re
import sys
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable, Optional

from . import focus
from .copy_selection import QUICK_COPY_SECONDS

# The desktop and the taskbar. There is nothing in them to ask about or to type into.
_SHELL_CLASSES = frozenset(
    {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "NotifyIconOverflowWindow"}
)


def _window_class(hwnd: int) -> str:
    if sys.platform != "win32":
        return ""
    name = ctypes.create_unicode_buffer(256)
    ctypes.windll.user32.GetClassNameW(ctypes.c_void_p(hwnd), name, 256)
    return name.value


@dataclass
class Look:
    """``own`` is true when the Ask panel itself was in front."""

    window: int = 0
    snapshot: Any = None
    app: str = ""
    own: bool = False
    adapter: Any = None

    @property
    def text(self) -> str:
        text = getattr(self.snapshot, "text", None)
        return text if isinstance(text, str) and text.strip() else ""

    @property
    def too_long(self) -> bool:
        return getattr(self.snapshot, "too_long", False) is True

    def elsewhere(self) -> "Look":
        return replace(self, window=0, snapshot=None, app="", own=False, adapter=None)

    def finish(self, quick: bool = False, clipboard: Any = None) -> None:
        """Ask the app with Ctrl+C where that is the only way. Waits for the keys to be up.

        ``clipboard`` is the lock of whoever else may be using it to type a dictation.
        """

        adapter, self.adapter = self.adapter, None
        needs = getattr(adapter, "needs_copy", None)
        if self.own or not callable(needs) or self.snapshot is None or not needs(self.snapshot):
            return
        held = clipboard is not None and clipboard.acquire(timeout=1.0)
        try:
            self.snapshot = adapter.copy(QUICK_COPY_SECONDS) if quick else adapter.copy()
        except Exception:
            pass
        finally:
            if held:
                clipboard.release()


def look(
    load_adapter: Callable[[], Any], own: Iterable[int] = (), *, front: Optional[Callable[[], int]] = None
) -> Look:
    try:
        window = (front or focus.foreground)()
    except Exception:
        window = 0
    if window and window in set(own):
        return Look(own=True)
    if window and _window_class(window) in _SHELL_CLASSES:
        return Look()
    seen = Look(window=window, app=focus.app_name(window))
    try:
        seen.adapter = load_adapter()
        if seen.adapter is not None:
            see = getattr(seen.adapter, "look", None)
            seen.snapshot = see() if callable(see) else seen.adapter.capture()
    except Exception:
        seen.snapshot = None
    return seen


def _amount(text: str) -> str:
    words = len(text.split())
    if words * 15 < len(text):  # written without spaces, or one long address
        return f"{len(text):,} characters"
    return f"{words:,} word{'' if words == 1 else 's'}"


def _cells(where: str) -> str:
    """"'Q3 plan'!B4:F28" as "B4:F28"."""

    return re.sub(r"^.*!", "", where)


def context_words(app: str, talk: Any, cells: Any = None) -> str:
    """What a typed question will use, such as "Word \\u00b7 126 words". Empty for nothing."""

    parts = []
    text = getattr(talk, "original_text", "")
    if getattr(talk, "too_long", False):
        parts = [app or "Selected text", "selection too long"]
    elif text:
        parts = [app or "Selected text", _amount(text)]
    elif cells is not None:
        parts = [app or "Excel", _cells(cells.where)]
    elif getattr(talk, "window", 0) and getattr(talk, "image", None) is None:
        parts = [app or "This window"]
    if getattr(talk, "image", None) is not None:
        parts.append("Screen area")
    return " \u00b7 ".join(part for part in parts if part)


__all__ = ["Look", "context_words", "look"]
