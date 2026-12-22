"""Copy-and-paste fallback for selections that UI Automation cannot read.

Some apps expose no usable UIA text control: Electron apps with accessibility
off, Word and classic Outlook (text but no value pattern), Scintilla editors.
There the selection is read with Ctrl+C and replaced with Ctrl+V. The user's
clipboard is restored after each step when it can be backed up.

``AnySelection`` tries UIA first and falls back only when UIA could not see
the field. It never sends Ctrl+C to a terminal, where it would interrupt.
"""

from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Callable, Optional

from . import selection as _uia

_COPY_MARKER = "\u2063passport-copy-probe\u2063"
_COPY_WAIT_SECONDS = 0.8
# With somebody waiting for the Ask box to open, an app that copies nothing must not hold it up.
QUICK_COPY_SECONDS = 0.35
_COPY_POLL_SECONDS = 0.01
# Time for the target to read the clipboard after Ctrl+V before it is restored.
_PASTE_SETTLE_SECONDS = 0.5

_TERMINAL_CLASSES = frozenset(
    {
        "ConsoleWindowClass",
        "CASCADIA_HOSTING_WINDOW_CLASS",
        "mintty",
        "PuTTY",
        "VirtualConsoleClass",
    }
)
# Editors that copy the whole line when nothing is selected mark the clipboard,
# and Excel marks copied worksheet cells with spreadsheet formats.
_LINE_COPY_FORMATS = (
    "MSDEVLineSelect",
    "VisualStudioEditorOperationsLineCutCopyClipboardTag",
    "Biff12",
    "Biff8",
    "XML Spreadsheet",
)
_EXCEL_WINDOW_CLASS = "XLMAIN"
_EXCEL_TEXT_CLASSES = frozenset({"EXCEL6", "EXCEL<", "Edit", "RichEdit20W"})
_SPREADSHEET_GRID_CLASSES = frozenset({"EXCEL7"})


@dataclass(frozen=True, slots=True)
class CopiedSelection:
    text: Optional[str] = None
    editable: Optional[bool] = None
    _foreground_hwnd: int = 0
    _focus_hwnd: int = 0
    # There is a selection, but it is longer than one question can hold.
    too_long: bool = False

    def __repr__(self) -> str:
        state = "present" if self.text is not None else "none"
        return f"CopiedSelection(text={state})"


@dataclass(frozen=True, slots=True)
class _Target:
    foreground_hwnd: int
    focus_hwnd: int
    window_class: str
    focus_class: str = ""


class _GuiThreadInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


def _focused_target() -> Optional[_Target]:
    user32 = _uia._USER32
    foreground = int(user32.GetForegroundWindow() or 0)
    if not foreground:
        return None
    thread = user32.GetWindowThreadProcessId(wintypes.HWND(foreground), None)
    info = _GuiThreadInfo(cbSize=ctypes.sizeof(_GuiThreadInfo))
    if not thread or not user32.GetGUIThreadInfo(thread, ctypes.byref(info)):
        return None
    name = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(wintypes.HWND(foreground), name, 256)
    focus_hwnd = int(info.hwndFocus or 0)
    focus_class = ""
    if focus_hwnd:
        focus_name = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(wintypes.HWND(focus_hwnd), focus_name, 256)
        focus_class = focus_name.value
    return _Target(foreground, focus_hwnd, name.value, focus_class)


def is_terminal(window: int) -> bool:
    if sys.platform != "win32" or not window:
        return False
    name = ctypes.create_unicode_buffer(256)
    ctypes.windll.user32.GetClassNameW(wintypes.HWND(window), name, 256)
    return name.value in _TERMINAL_CLASSES


def _line_copy_format_ids() -> frozenset:
    register = _uia._USER32.RegisterClipboardFormatW
    return frozenset(int(register(name)) for name in _LINE_COPY_FORMATS)


def _backup_text(backup: Any) -> Optional[str]:
    for fmt, data in backup.formats:
        if fmt == _uia._CF_UNICODETEXT:
            return data.decode("utf-16-le", "replace").split("\x00", 1)[0]
    return None


class CopySelection:
    """Read and replace the selection of the focused window through the clipboard."""

    def __init__(
        self,
        *,
        clipboard: Callable[[], Any] = _uia._Clipboard,
        send_ctrl: Callable[[str], None] = _uia._send_ctrl,
        target: Callable[[], Optional[_Target]] = _focused_target,
        line_copy_formats: Callable[[], frozenset] = _line_copy_format_ids,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clipboard = clipboard
        self._send_ctrl = send_ctrl
        self._target = target
        self._line_copy_formats = line_copy_formats
        self._sleep = sleep
        self._monotonic = monotonic
        self._wait = _COPY_WAIT_SECONDS

    def capture(self, wait: float = _COPY_WAIT_SECONDS) -> CopiedSelection:
        self._wait = wait
        try:
            return self._capture()
        except Exception:
            return CopiedSelection()

    def replace(self, snapshot: Any, text: str) -> bool:
        self._wait = _COPY_WAIT_SECONDS
        try:
            return self._replace(snapshot, text)
        except Exception:
            return False

    @staticmethod
    def _skip_copy(target: _Target) -> bool:
        if target.window_class in _TERMINAL_CLASSES:
            return True
        if target.focus_class in _SPREADSHEET_GRID_CLASSES:
            return True
        if (
            target.window_class == _EXCEL_WINDOW_CLASS
            and target.focus_class not in _EXCEL_TEXT_CLASSES
        ):
            return True
        return False

    def _capture(self) -> CopiedSelection:
        target = self._target()
        if target is None or not target.focus_hwnd or self._skip_copy(target):
            return CopiedSelection()
        clipboard = self._clipboard()
        copied = self._copy(clipboard)
        if copied is None:
            return CopiedSelection()
        original, after = copied
        self._restore(clipboard, original, after.sequence)
        if self._line_copy_formats() & {fmt for fmt, _ in after.formats}:
            return CopiedSelection()
        text = _backup_text(after)
        if not text or len(text) > _uia.MAX_TEXT_CHARS:
            return CopiedSelection(too_long=bool(text))
        return CopiedSelection(
            text=text,
            _foreground_hwnd=target.foreground_hwnd,
            _focus_hwnd=target.focus_hwnd,
        )

    def _replace(self, snapshot: Any, text: Any) -> bool:
        if getattr(snapshot, "editable", None) is False:
            return False
        if not isinstance(snapshot, CopiedSelection) or not snapshot.text:
            return False
        if not isinstance(text, str) or not text or "\x00" in text or len(text) > _uia.MAX_TEXT_CHARS:
            return False
        if not self._same_target(snapshot):
            return False
        clipboard = self._clipboard()
        copied = self._copy(clipboard)
        if copied is None:
            return False
        original, after = copied
        # The second copy proves the same text is still selected right now.
        if _backup_text(after) != snapshot.text:
            self._restore(clipboard, original, after.sequence)
            return False
        sequence = clipboard.set_text(text, backup=after, expected_sequence=after.sequence)
        if sequence is None:
            return False
        if not self._same_target(snapshot) or clipboard.sequence() != sequence:
            self._restore(clipboard, original, sequence)
            return False
        self._send_ctrl("v")
        self._sleep(_PASTE_SETTLE_SECONDS)
        self._restore(clipboard, original, sequence)
        return True

    def _same_target(self, snapshot: CopiedSelection) -> bool:
        target = self._target()
        return (
            target is not None
            and target.foreground_hwnd == snapshot._foreground_hwnd
            and target.focus_hwnd == snapshot._focus_hwnd
        )

    def _copy(self, clipboard: Any) -> Optional[tuple]:
        """Send Ctrl+C. Return (backup before, contents after), or None when nothing was copied.

        The clipboard holds a marker while Ctrl+C runs. The sequence number
        alone cannot prove a copy happened: clipboard history and other
        listeners advance it too, and an unchanged selection copy would look
        like the user's old clipboard.
        """
        original = clipboard.snapshot()
        if original is None:
            return None
        seen = clipboard.set_text(_COPY_MARKER, backup=original, expected_sequence=original.sequence)
        if seen is None:
            return None
        self._send_ctrl("c")
        deadline = self._monotonic() + self._wait
        while self._monotonic() < deadline:
            self._sleep(_COPY_POLL_SECONDS)
            sequence = clipboard.sequence()
            if sequence == seen:
                continue
            seen = sequence
            after = clipboard.snapshot()
            if after is not None and _backup_text(after) != _COPY_MARKER:
                return original, after
        self._restore(clipboard, original, clipboard.sequence())
        return None

    @staticmethod
    def _restore(clipboard: Any, original: Any, expected_sequence: Any) -> None:
        # An incomplete backup (bitmaps, delayed rendering) cannot be put back;
        # the clipboard then keeps the copied or edited text.
        if original.complete and expected_sequence is not None:
            clipboard.restore(original, expected_sequence)


class AnySelection:
    """UIA first; the clipboard fallback only where UIA cannot see the field."""

    def __init__(self, uia: Any = None, copy: Any = None) -> None:
        self._uia = uia if uia is not None else _uia.WindowsSelection()
        self._copy = copy if copy is not None else CopySelection()

    def capture(self) -> Any:
        snapshot = self.look()
        return self.copy() if self.needs_copy(snapshot) else snapshot

    def look(self) -> Any:
        """What UI Automation sees. It sends no keys, so any key may be down."""

        return self._uia.capture()

    @staticmethod
    def needs_copy(snapshot: Any) -> bool:
        """True when only Ctrl+C can tell whether something is selected."""

        return not (
            snapshot.text or getattr(snapshot, "_final", False) or sys.platform != "win32"
        )

    def copy(self, wait: float = _COPY_WAIT_SECONDS) -> Any:
        """Ask the app with Ctrl+C. Only once the user has let go of the shortcut's keys."""

        return self._copy.capture() if wait == _COPY_WAIT_SECONDS else self._copy.capture(wait)

    def replace(self, snapshot: Any, text: str) -> bool:
        if isinstance(snapshot, CopiedSelection):
            return self._copy.replace(snapshot, text)
        return self._uia.replace(snapshot, text)


__all__ = ["AnySelection", "CopiedSelection", "CopySelection"]
