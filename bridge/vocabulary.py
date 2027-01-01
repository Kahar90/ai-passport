"""Save a spelling the user selected in another app to Minutes' Custom Words."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import unicodedata
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .direct import CREATE_NO_WINDOW, minutes_supports

MAX_TERM_CHARS = 60
ADD_FLAG = "--add-custom-word"
ADD_TIMEOUT = 10.0
CONFIRM_TIMEOUT = 3.0
CONFIRM_INTERVAL = 0.1
FOREGROUND_TIMEOUT = 1.0
SETTLE_SECONDS = 0.05

# Windows the tray menu itself puts in front. The user's app is the one before.
SHELL_CLASSES = frozenset(
    {
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "NotifyIconOverflowWindow",
        "TopLevelWindowForOverflowXamlIsland",
        "XamlExplorerHostIslandWindow",
        "#32768",
        "Windows.UI.Core.CoreWindow",
        "",
    }
)

EVENT_SYSTEM_FOREGROUND = 0x0003
WINEVENT_OUTOFCONTEXT = 0x0000
WM_QUIT = 0x0012


class Outcome(Enum):
    SAVED = "saved"
    NO_SELECTION = "no selection"
    NOT_A_TERM = "not a term"
    MINUTES_MISSING = "minutes missing"
    MINUTES_TOO_OLD = "minutes too old"
    NOT_SAVED = "not saved"


MESSAGES: Dict[Outcome, str] = {
    Outcome.SAVED: 'Remembered "{term}". Dictation and AI polishing will use this spelling.',
    Outcome.NO_SELECTION: "Select a word or name in an app first, then choose Remember spelling.",
    Outcome.NOT_A_TERM: "Select one word or a short name, up to 60 characters.",
    Outcome.MINUTES_MISSING: "Download Passport again. Its speech engine is missing.",
    Outcome.MINUTES_TOO_OLD: "Update Minutes to remember spellings.",
    Outcome.NOT_SAVED: "Minutes did not save the spelling. Add it in Minutes under Custom Words.",
}


def message_for(outcome: Outcome, term: Optional[str] = None) -> str:
    return MESSAGES[outcome].format(term=term or "")


def parse_term(text: Any) -> Optional[str]:
    """Return the trimmed term, or None when it is not a short single-line term."""

    if not isinstance(text, str):
        return None
    term = text.strip()
    if not term or len(term) > MAX_TERM_CHARS:
        return None
    for ch in term:
        if ch == "|" or unicodedata.category(ch) in ("Cc", "Zl", "Zp"):
            return None
    return term


def settings_path() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(base) / "com.local.minutes" / "settings_store.json"


def read_custom_words(path: Optional[Path] = None) -> List[str]:
    """Return Minutes' Custom Words. Any problem reading them gives an empty list."""

    try:
        with open(path or settings_path(), "r", encoding="utf-8") as handle:
            words = json.load(handle)["settings"]["custom_words"]
    except Exception:
        return []
    if not isinstance(words, list):
        return []
    return [word for word in words if isinstance(word, str)]


def _run_add(argv: List[str]) -> Any:
    kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "shell": False,
        "timeout": ADD_TIMEOUT,
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    return subprocess.run(argv, **kwargs)


def remember_spelling(
    tracker: Any,
    selection: Any,
    minutes_exe: Optional[str],
    *,
    run: Callable[[List[str]], Any] = _run_add,
    read_words: Callable[[], List[str]] = read_custom_words,
    supports: Callable[[str, str], bool] = minutes_supports,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> Tuple[Outcome, Optional[str]]:
    if not tracker.bring_back():
        return Outcome.NO_SELECTION, None
    try:
        snapshot = selection.capture()
    except Exception:
        snapshot = None
    raw = getattr(snapshot, "text", None)
    if not raw or not raw.strip():
        return Outcome.NO_SELECTION, None
    term = parse_term(raw)
    if term is None:
        return Outcome.NOT_A_TERM, None
    if not minutes_exe:
        return Outcome.MINUTES_MISSING, term
    if not supports(minutes_exe, ADD_FLAG):
        return Outcome.MINUTES_TOO_OLD, term
    try:
        run([minutes_exe, ADD_FLAG, term])
    except Exception:
        return Outcome.NOT_SAVED, term
    # The running Minutes app saves asynchronously, so poll the file.
    deadline = monotonic() + CONFIRM_TIMEOUT
    while True:
        if term in read_words():
            return Outcome.SAVED, term
        if monotonic() >= deadline:
            return Outcome.NOT_SAVED, term
        sleep(CONFIRM_INTERVAL)


class LastAppWindow:
    """Remembers the last foreground window that is not ours or the shell's.

    The tray menu steals focus before its callback runs, so the selection
    must be read after focus goes back to the app the user came from.
    """

    def __init__(self) -> None:
        self._hwnd = 0
        self._thread: Optional[threading.Thread] = None
        self._thread_id = 0
        self._ready = threading.Event()

    def start(self) -> None:
        if sys.platform != "win32" or self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._loop, name="passport-last-window", daemon=True
        )
        self._thread.start()
        self._ready.wait(2.0)

    def stop(self) -> None:
        thread, self._thread = self._thread, None
        if thread is None or not self._thread_id:
            return
        import ctypes

        ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        thread.join(1.0)

    def bring_back(self, timeout: float = FOREGROUND_TIMEOUT) -> bool:
        if sys.platform != "win32" or not self._hwnd:
            return False
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32")
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = self._hwnd
        if not user32.IsWindow(hwnd):
            return False
        user32.SetForegroundWindow(hwnd)
        deadline = time.monotonic() + timeout
        while user32.GetForegroundWindow() != hwnd:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)
        time.sleep(SETTLE_SECONDS)
        return True

    def _loop(self) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32")
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.SetWinEventHook.restype = wintypes.HANDLE
        user32.SetWinEventHook.argtypes = [
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HMODULE,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        my_pid = os.getpid()

        def consider(hwnd: Any) -> None:
            if not hwnd:
                return
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            buffer = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, buffer, 256)
            if pid.value != my_pid and buffer.value not in SHELL_CLASSES:
                self._hwnd = int(hwnd)

        proc_type = ctypes.WINFUNCTYPE(
            None,
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.HWND,
            wintypes.LONG,
            wintypes.LONG,
            wintypes.DWORD,
            wintypes.DWORD,
        )
        callback = proc_type(lambda hook, event, hwnd, *_: consider(hwnd))
        self._thread_id = kernel32.GetCurrentThreadId()
        hook = user32.SetWinEventHook(
            EVENT_SYSTEM_FOREGROUND,
            EVENT_SYSTEM_FOREGROUND,
            None,
            callback,
            0,
            0,
            WINEVENT_OUTOFCONTEXT,
        )
        consider(user32.GetForegroundWindow())
        self._ready.set()
        try:
            message = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
        finally:
            if hook:
                user32.UnhookWinEvent(hook)


__all__ = [
    "LastAppWindow",
    "MESSAGES",
    "Outcome",
    "message_for",
    "parse_term",
    "read_custom_words",
    "remember_spelling",
]
