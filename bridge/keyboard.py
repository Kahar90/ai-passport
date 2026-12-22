"""Listens for the dictation key and the request keys, wherever the user is working.

Raw Input tells Passport about keys without standing between them and the app in
front, unlike a keyboard hook, so typing never gets slower. Ctrl+Alt+Space is a
registered hotkey because it must not reach that app.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from ctypes import wintypes

from .gestures import ESCAPE, SPACE, Actions, Gestures

TYPE_CHECKING = False  # typing would take longer to import than this module
if TYPE_CHECKING:
    from typing import Any, Callable, Dict, Optional, Set

VK_LCONTROL, VK_RCONTROL, VK_LWIN, VK_RWIN = 0xA2, 0xA3, 0x5B, 0x5C
VK_LALT, VK_RALT = 0xA4, 0xA5
MOUSE_BUTTONS = (0x01, 0x02, 0x04, 0x05, 0x06)
# A key without a meaning. After it, Windows doesn't open Start when the Windows key goes up.
VK_NOTHING = 0xE8
MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = 1, 2, 0x4000

ASK_ID, ESCAPE_ID, SPACE_ID = 10, 11, 12  # SPACE_ID to SPACE_ID + 2
ASK_CHORD = (MOD_ALT | MOD_CONTROL | MOD_NOREPEAT, SPACE)
# If Ctrl or Alt goes up first, a Space that is still down would type over the selection.
SPACE_CHORDS = ((0, SPACE), (MOD_CONTROL, SPACE), (MOD_ALT, SPACE))

# Every character that some layout has on AltGr, as far as Latin alphabets go.
ALTGR_CHARS = "@#[]{}|\\~\u20ac" + "".join(map(chr, range(0xA1, 0x180)))

TICK_MS = 15
LOCK_CHECK_SECONDS = 1.0

WM_INPUT, WM_HOTKEY, WM_TIMER, WM_QUIT = 0x00FF, 0x0312, 0x0113, 0x0012
WM_CALL = 0x8000  # WM_APP: run what was put in line with call()


class Keyboard:
    """``dictation`` is "ctrl_right", "ctrl_win" or None for no dictation key."""

    def __init__(
        self,
        actions: Actions,
        *,
        dictation: Optional[str] = "ctrl_right",
        ask: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self.gestures = Gestures(actions)
        self._dictation = dictation
        self._ask = ask
        self.ask_failed = False  # another program has Ctrl+Alt+Space
        self._down: Set[int] = set()
        self._gone: Dict[int, int] = {}  # key: ticks in a row that Windows said it is up
        self._hotkeys: Dict[int, bool] = {}
        self._mouse_was_down = False
        self._lock_checked = 0.0
        self._calls: list = []
        self._thread: Optional[threading.Thread] = None
        self._thread_id = 0
        self._ready = threading.Event()
        self._timer = 0
        self._window = 0

    # -- from other threads -------------------------------------------------------

    @property
    def listening(self) -> bool:
        """True while Windows tells Passport about the dictation key."""
        return self._thread is not None and bool(self._window)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="passport-keyboard", daemon=True)
        self._thread.start()
        self._ready.wait(2.0)

    def stop(self) -> None:
        thread, self._thread = self._thread, None
        if thread is None:
            return
        self._post(WM_QUIT)
        if thread is not threading.current_thread():
            thread.join(1.0)

    def call(self, work: Callable[[], None]) -> None:
        """Run ``work`` on the keyboard's thread."""
        self._calls.append(work)
        self._post(WM_CALL)

    def configure(self, *, dictation: Any = "", ask: Optional[bool] = None) -> None:
        """Change the dictation key, or turn the request keys on or off, at once."""

        done = threading.Event()

        def work() -> None:
            if dictation in ("", self._dictation) and ask in (None, self._ask):
                done.set()  # nothing new, so what the user is saying right now goes on
                return
            self.gestures.reset()
            if dictation != "":
                self._dictation = dictation
            if ask is not None and ask != self._ask:
                self._ask = ask
                self._claim_ask()
            done.set()

        if self._thread is None:
            work()
        else:
            self.call(work)
            done.wait(2.0)

    def _post(self, message: int) -> None:
        ctypes.windll.user32.PostThreadMessageW(self._thread_id, message, 0, 0)

    # -- what Windows says. The verify skill replaces these. ------------------------

    def _register(self, key_id: int, modifiers: int, vk: int) -> bool:
        return bool(ctypes.windll.user32.RegisterHotKey(None, key_id, modifiers, vk))

    def _unregister(self, key_id: int) -> None:
        ctypes.windll.user32.UnregisterHotKey(None, key_id)

    def _is_down(self, vk: int) -> bool:
        return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)

    def _pc_locked(self) -> bool:
        """True on the lock screen, where a hands-free dictation must not go on."""
        user32 = ctypes.WinDLL("user32")
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        desktop = user32.OpenInputDesktop(0, False, 0x0001)
        if not desktop:
            return True
        user32.CloseDesktop(desktop)
        return False

    def _layout_has_altgr(self) -> bool:
        """Whether Right Alt is AltGr in the app in front, which Windows reports as Ctrl+Alt."""
        user32 = ctypes.WinDLL("user32")
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
        user32.GetKeyboardLayout.restype = ctypes.c_void_p
        user32.VkKeyScanExW.argtypes = [wintypes.WCHAR, ctypes.c_void_p]
        user32.VkKeyScanExW.restype = ctypes.c_short
        thread = user32.GetWindowThreadProcessId(foreground(), None)
        layout = user32.GetKeyboardLayout(thread)
        found = (user32.VkKeyScanExW(char, layout) for char in ALTGR_CHARS)
        return any(code != -1 and (code >> 8) & 6 == 6 for code in found)

    def _type_space(self) -> None:
        from .keys import WindowsKeySink

        try:
            WindowsKeySink().character(" ")
        except Exception:
            pass

    def _press_nothing(self) -> None:
        from .keys import WindowsKeySink

        try:
            sink = WindowsKeySink()
            sink.down(VK_NOTHING)
            sink.up(VK_NOTHING)
        except Exception:
            pass

    # -- on the keyboard's thread ---------------------------------------------------

    def on_key(self, vk: int, down: bool) -> None:
        now = self._clock()
        if vk == VK_NOTHING:
            return
        repeated = down and vk in self._down
        self._down.add(vk) if down else self._down.discard(vk)
        if repeated:
            return
        if vk in self._dictation_keys():
            self._on_dictation_key(vk, down, now)
        elif vk == ESCAPE and down:
            self.gestures.escape(now)
        elif vk == SPACE and not down:
            self.gestures.ask_up(now)
        elif down:
            self.gestures.other_key(now)
        self._settle()

    def _dictation_keys(self) -> tuple:
        if self._dictation == "ctrl_right":
            return (VK_RCONTROL,)
        if self._dictation == "ctrl_win":
            return (VK_LCONTROL, VK_RCONTROL, VK_LWIN, VK_RWIN)
        return ()

    def _on_dictation_key(self, vk: int, down: bool, now: float) -> None:
        if self._dictation == "ctrl_right":
            self.gestures.key_down(now, self._alone({vk})) if down else self.gestures.key_up(now)
            return
        both = self._down & {VK_LCONTROL, VK_RCONTROL} and self._down & {VK_LWIN, VK_RWIN}
        if down and both:
            self.gestures.key_down(now, self._alone(set(self._dictation_keys())))
            self._press_nothing()
        elif not down and not both:
            self.gestures.key_up(now)

    def _alone(self, mine: Set[int]) -> bool:
        # A key-up can be lost, on the lock screen for one, so ask Windows again.
        others = {vk for vk in self._down - mine if self._is_down(vk)}
        self._down = (self._down & mine) | others
        return not others and not any(self._is_down(vk) for vk in MOUSE_BUTTONS)

    def on_hotkey(self, key_id: int) -> None:
        now = self._clock()
        if key_id == ASK_ID:
            if self._is_down(VK_RALT) and not self._is_down(VK_LALT) and self._layout_has_altgr():
                self._type_space()  # a space right after a character like @ or \u0105
                return
            self._down.add(SPACE)
            self.gestures.ask_down(now)
        elif key_id == ESCAPE_ID:
            self.gestures.escape(now)
        self._settle()

    def on_tick(self) -> None:
        now = self._clock()
        gestures = self.gestures
        pressed = any(self._is_down(vk) for vk in MOUSE_BUTTONS)
        if pressed and not self._mouse_was_down:
            gestures.other_key(now)
        self._mouse_was_down = pressed
        self._notice_lost_keys(now)
        if gestures.recording and now - self._lock_checked >= LOCK_CHECK_SECONDS:
            self._lock_checked = now
            if self._pc_locked():
                gestures.away()
        gestures.tick(now)
        self._settle()

    def _notice_lost_keys(self, now: float) -> None:
        """End what a key holds when Windows says it is up but no key-up came."""
        watched = {vk for vk in self._down if vk == SPACE or vk in self._dictation_keys()}
        self._gone = {vk: self._gone.get(vk, 0) + 1 for vk in watched if not self._is_down(vk)}
        for vk in [vk for vk, ticks in self._gone.items() if ticks >= 3]:
            self.on_key(vk, False)

    def _settle(self) -> None:
        """Ask Windows only for the hotkeys and the timer that this moment needs."""
        gestures = self.gestures
        self._claim(ESCAPE_ID, gestures.recording, MOD_NOREPEAT, ESCAPE)
        asking = SPACE in self._down and gestures.active
        for index, (modifiers, vk) in enumerate(SPACE_CHORDS):
            self._claim(SPACE_ID + index, asking, modifiers, vk)
        self._run_timer(gestures.active or asking)

    def _claim(self, key_id: int, wanted: bool, modifiers: int, vk: int) -> None:
        if wanted == self._hotkeys.get(key_id, False):
            return
        if wanted:
            # The open box may have Esc already. Then it closes and Raw Input ends the recording.
            self._register(key_id, modifiers, vk)
        else:
            self._unregister(key_id)
        self._hotkeys[key_id] = wanted

    def _claim_ask(self) -> None:
        if self._hotkeys.get(ASK_ID):
            self._unregister(ASK_ID)
        self._hotkeys[ASK_ID] = self._ask and self._register(ASK_ID, *ASK_CHORD)
        self.ask_failed = self._ask and not self._hotkeys[ASK_ID]

    def _run_timer(self, on: bool) -> None:
        user32 = ctypes.windll.user32
        if on and not self._timer:
            self._timer = user32.SetTimer(None, 0, TICK_MS, None)
        elif not on and self._timer:
            user32.KillTimer(None, self._timer)
            self._timer = 0

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        self._thread_id = int(ctypes.windll.kernel32.GetCurrentThreadId())
        message = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 0)  # makes the message queue
        if self._ask:
            self._claim_ask()
        try:
            self._window = _open_raw_keyboard()
        except OSError:
            self._window = 0
        self._ready.set()
        try:
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                try:
                    self._handle(message)
                except Exception as exc:
                    print(f"keyboard_error {type(exc).__name__}", flush=True)
                user32.DispatchMessageW(ctypes.byref(message))
        finally:
            self.gestures.reset()
            for key_id, on in list(self._hotkeys.items()):
                if on:
                    self._unregister(key_id)
            self._hotkeys.clear()
            self._run_timer(False)
            if self._window:
                user32.DestroyWindow(wintypes.HWND(self._window))
                self._window = 0

    def _handle(self, message: Any) -> None:
        if message.message == WM_INPUT:
            key = _read_raw_key(message.lParam)
            if key is not None:
                self.on_key(*key)
        elif message.message == WM_HOTKEY:
            self.on_hotkey(int(message.wParam))
        elif message.message == WM_TIMER:
            self.on_tick()
        elif message.message == WM_CALL:
            while self._calls:
                self._calls.pop(0)()
                self._settle()


# -- Raw Input ---------------------------------------------------------------------

_RIDEV_INPUTSINK = 0x00000100
_RID_INPUT = 0x10000003
_RIM_TYPEKEYBOARD = 1
_RI_KEY_BREAK, _RI_KEY_E0 = 1, 2
_HWND_MESSAGE = -3
_SHIFT_RIGHT_SCAN = 0x36


class _RawDevice(ctypes.Structure):
    _fields_ = [
        ("page", wintypes.USHORT), ("usage", wintypes.USHORT),
        ("flags", wintypes.DWORD), ("target", wintypes.HWND),
    ]


class _RawHeader(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD), ("size", wintypes.DWORD),
        ("device", wintypes.HANDLE), ("wparam", wintypes.WPARAM),
    ]


class _RawKeyboard(ctypes.Structure):
    _fields_ = [
        ("scan", wintypes.USHORT), ("flags", wintypes.USHORT), ("reserved", wintypes.USHORT),
        ("vk", wintypes.USHORT), ("message", wintypes.UINT), ("extra", wintypes.ULONG),
    ]


class _RawInput(ctypes.Structure):
    # The spare room makes it as large as Windows's own RAWINPUT, which also fits a mouse.
    _fields_ = [("header", _RawHeader), ("key", _RawKeyboard), ("spare", ctypes.c_byte * 32)]


def foreground() -> int:
    """The window in front, or 0."""
    if sys.platform != "win32":
        return 0
    user32 = ctypes.WinDLL("user32")
    user32.GetForegroundWindow.restype = ctypes.c_void_p
    return int(user32.GetForegroundWindow() or 0)


def _open_raw_keyboard() -> int:
    """A window nobody sees, which Windows tells about every key, also in other apps."""

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    window = user32.CreateWindowExW(
        0, "Static", "Passport keyboard", 0, 0, 0, 0, 0, _HWND_MESSAGE, None, None, None)
    if not window:
        raise ctypes.WinError(ctypes.get_last_error())
    device = _RawDevice(1, 6, _RIDEV_INPUTSINK, window)
    if not user32.RegisterRawInputDevices(ctypes.byref(device), 1, ctypes.sizeof(device)):
        error = ctypes.get_last_error()
        user32.DestroyWindow(window)
        raise ctypes.WinError(error)
    return int(window)


def _read_raw_key(handle: int) -> Optional[tuple]:
    user32 = ctypes.windll.user32
    data, size = _RawInput(), wintypes.UINT(ctypes.sizeof(_RawInput))
    read = user32.GetRawInputData(
        ctypes.c_void_p(handle), _RID_INPUT, ctypes.byref(data), ctypes.byref(size),
        ctypes.sizeof(_RawHeader))
    if read in (0, 0xFFFFFFFF, -1) or data.header.type != _RIM_TYPEKEYBOARD:
        return None
    return key_of(data.key.vk, data.key.scan, data.key.flags)


def key_of(vk: int, scan: int, flags: int) -> Optional[tuple]:
    """(virtual key, is down), with left and right told apart. None for half of a key."""

    if vk == 0xFF:  # the first half of Pause and other long codes
        return None
    right = bool(flags & _RI_KEY_E0)
    if vk == 0x11:
        vk = VK_RCONTROL if right else VK_LCONTROL
    elif vk == 0x12:
        vk = 0xA5 if right else 0xA4
    elif vk == 0x10:
        vk = 0xA1 if scan == _SHIFT_RIGHT_SCAN else 0xA0
    return vk, not flags & _RI_KEY_BREAK


__all__ = ["ASK_ID", "Keyboard", "key_of"]
