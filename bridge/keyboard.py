"""Listens for the dictation key and the request keys, wherever the user is working.

Raw Input tells Passport about keys without standing between them and the app in
front, unlike a keyboard hook, so typing never gets slower. Ctrl+Alt+Space, and a
dictation key that is more than Ctrl, Alt, Shift or Windows, is a registered hotkey
because it must not reach that app. A hook is there only while the user picks a key, and
for a dictation key that Windows has given away already, such as the Copilot key.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from ctypes import wintypes

from . import chord as chords
from .gestures import ESCAPE, SPACE, Actions, Gestures

TYPE_CHECKING = False  # typing would take longer to import than this module
if TYPE_CHECKING:
    from typing import Any, Callable, Dict, FrozenSet, Optional, Set

VK_LCONTROL, VK_RCONTROL, VK_LWIN, VK_RWIN = 0xA2, 0xA3, 0x5B, 0x5C
VK_LALT, VK_RALT = 0xA4, 0xA5
MOUSE_BUTTONS = (0x01, 0x02, 0x04, 0x05, 0x06)
# A key without a meaning. After it, Windows doesn't open Start when the Windows key goes up.
VK_NOTHING = 0xE8
MOD_ALT, MOD_CONTROL, MOD_NOREPEAT = chords.MOD_ALT, chords.MOD_CONTROL, 0x4000

ASK_ID, ESCAPE_ID, SPACE_ID = 10, 11, 12  # SPACE_ID to SPACE_ID + 2
DICTATION_ID, REST_ID = 20, 21  # REST_ID to REST_ID + 14
ASK_MODIFIERS = MOD_ALT | MOD_CONTROL


def fewer(modifiers: int) -> list:
    """What is left of these modifiers when some have gone up.

    If Ctrl or Alt goes up first, a Space that is still down would type over the selection.
    """
    return [some for some in range(modifiers) if some & modifiers == some]


# Every character that some layout has on AltGr, as far as Latin alphabets go.
ALTGR_CHARS = "@#[]{}|\\~\u20ac" + "".join(map(chr, range(0xA1, 0x180)))

TICK_MS = 15
LOCK_CHECK_SECONDS = 1.0
# While somebody picks a key, no app gets one. It must end, whatever becomes of the window.
RECORD_SECONDS = 30.0

WM_INPUT, WM_HOTKEY, WM_TIMER, WM_QUIT = 0x00FF, 0x0312, 0x0113, 0x0012
WM_CALL = 0x8000  # WM_APP: run what was put in line with call()


class Keyboard:
    """``dictation`` is the setting that bridge.chord reads, or None for no dictation key."""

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
        self._chord = chords.parse(dictation)
        self._holding = False  # the dictation key is down, and other apps must not see it
        self._hooked = False  # only a hook can keep it from them
        self._hook: Any = None
        self._eaten: Set[int] = set()  # keys down that the hook kept
        self._recorder: Optional[Callable[[FrozenSet[int], bool], None]] = None
        self._recorded: Set[int] = set()
        self._recorded_down: Set[int] = set()
        self._recorded_at = 0.0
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
                self._claim_dictation()
            if ask is not None and ask != self._ask:
                self._ask = ask
                self._claim_ask()
            done.set()

        if self._thread is None:
            work()
        else:
            self.call(work)
            done.wait(2.0)

    def record(self, heard: Optional[Callable[[FrozenSet[int], bool], None]]) -> None:
        """Tell ``heard`` which keys the user presses together, and keep them from every app.

        Its second argument is true once they are all up again. None ends it. After a long time
        without a key it ends by itself, with no keys.
        """

        def work() -> None:
            self.gestures.reset()
            self._recorder = heard
            self._recorded_at = self._clock()
            self._recorded.clear()
            self._recorded_down.clear()
            self._down.clear()
            self._eaten.clear()
            self._run_hook()

        self.call(work)

    def _post(self, message: int) -> None:
        ctypes.windll.user32.PostThreadMessageW(self._thread_id, message, 0, 0)

    # -- what Windows says. The verify skill replaces these. ------------------------

    def _register(self, key_id: int, modifiers: int, vk: int) -> bool:
        return bool(ctypes.windll.user32.RegisterHotKey(None, key_id, modifiers, vk))

    def _unregister(self, key_id: int) -> None:
        ctypes.windll.user32.UnregisterHotKey(None, key_id)

    def _set_hook(self, on: bool) -> Any:
        """Put on_hooked() before every other program, or take it away."""
        if on:
            return _open_hook(self.on_hooked)
        ctypes.WinDLL("user32").UnhookWindowsHookEx(ctypes.c_void_p(self._hook[0]))
        return None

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
        if vk == SPACE and not down:
            self.gestures.ask_up(now)
        if vk in self._chord.keys:
            self._on_dictation_key(vk, down, now)
        elif vk == ESCAPE and down:
            self.gestures.escape(now)
        elif down and vk not in self._chord.along:
            self.gestures.other_key(now)
        self._settle()

    def _on_dictation_key(self, vk: int, down: bool, now: float) -> None:
        chord = self._chord
        complete = chord.complete(self._down)
        if vk == chord.main:
            self._holding = down and complete and not self._hooked
        if down and complete:
            self.gestures.key_down(now, self._alone(chord.keys | chord.along))
            if chord.opens_menu:
                self._press_nothing()
        elif not down and not complete:
            self.gestures.key_up(now)

    def _on_main_key(self) -> None:
        """The dictation key went down, says Windows before it has told about Ctrl and the like."""
        self._down |= {vk for vk in chords.SIDES if self._is_down(vk)}
        self.on_key(self._chord.main, True)

    def on_hooked(self, vk: int, down: bool) -> bool:
        """A key on its way to the app in front. True keeps it from there.

        That app waits for the answer, so the work is done afterwards. Sometimes Windows doesn't
        wait, and the app gets the key all the same. Then it must hear that the key went up too.
        """

        if vk == VK_NOTHING:
            return False
        if self._recorder is None and vk != self._chord.main:
            return False
        if not down and vk not in self._eaten:
            return False
        got_through = not down and self._is_down(vk)
        if self._recorder is not None:
            self._eaten.add(vk) if down else self._eaten.discard(vk)
            self.call(lambda: self._record(vk, down))
        elif not down:
            self._eaten.discard(vk)
            self.call(lambda: self.on_key(vk, False))
        elif vk not in self._eaten:
            if self._held_modifiers() != self._chord.modifiers:
                return False
            self._eaten.add(vk)
            self.call(self._on_main_key)
        return not got_through

    def _held_modifiers(self) -> int:
        return sum(bit for _both, left, right, bit, _name in chords.MODIFIERS
                   if self._is_down(left) or self._is_down(right))

    def on_raw(self, vk: int, down: bool) -> None:
        """Raw Input has news about a key. The hook tells about those that it keeps."""

        if self._recorder is not None:
            if not self._hook:
                self._record(vk, down)
            return
        if self._hook and vk == self._chord.main:
            # Windows takes a hook away without a word when the PC was too busy to answer in time.
            missed = vk not in self._eaten and (self._is_down(vk) if down else vk in self._down)
            if not missed:
                return
            if down and self._held_modifiers() == self._chord.modifiers:
                print("keyboard_hook again", flush=True)
                self._hook = self._set_hook(False)
                self._run_hook()
        self.on_key(vk, down)

    def _record(self, vk: int, down: bool) -> None:
        heard = self._recorder
        if heard is None or down and vk in self._recorded_down:
            return
        self._recorded_at = self._clock()
        if down:
            if not self._recorded_down:
                self._recorded.clear()
            self._recorded_down.add(vk)
            self._recorded.add(vk)
        else:
            self._recorded_down.discard(vk)
        if self._recorded:
            heard(frozenset(self._recorded), not self._recorded_down)

    def _alone(self, mine: FrozenSet[int]) -> bool:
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
        elif key_id == DICTATION_ID:
            # A quick tap can be over by now, and then its two halves came another way.
            if self._chord.main not in self._down and self._is_down(self._chord.main):
                self._on_main_key()
        elif key_id == ESCAPE_ID:
            self.gestures.escape(now)
        self._settle()

    def on_tick(self) -> None:
        now = self._clock()
        if self._recorder is not None:
            if now - self._recorded_at >= RECORD_SECONDS:
                heard, self._recorder = self._recorder, None
                self._run_hook()
                heard(frozenset(), True)
            self._settle()
            return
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
        # Windows never heard of a key that the hook kept.
        watched = {vk for vk in self._down - self._eaten if vk == SPACE or vk in self._chord.keys}
        self._gone = {vk: self._gone.get(vk, 0) + 1 for vk in watched if not self._is_down(vk)}
        for vk in [vk for vk, ticks in self._gone.items() if ticks >= 3]:
            self.on_key(vk, False)

    def _settle(self) -> None:
        """Ask Windows only for the hotkeys and the timer that this moment needs."""
        gestures = self.gestures
        self._claim(ESCAPE_ID, gestures.recording, MOD_NOREPEAT, ESCAPE)
        asking = SPACE in self._down and gestures.active
        for index, modifiers in enumerate(fewer(ASK_MODIFIERS)):
            self._claim(SPACE_ID + index, asking, modifiers, SPACE)
        if self._chord.main is not None:
            for index, modifiers in enumerate(fewer(self._chord.modifiers)):
                self._claim(REST_ID + index, self._holding, modifiers, self._chord.main)
        self._run_timer(
            gestures.active or asking or self._holding or self._recorder is not None)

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
        self._hotkeys[ASK_ID] = self._ask and self._register(
            ASK_ID, ASK_MODIFIERS | MOD_NOREPEAT, SPACE)
        self.ask_failed = self._ask and not self._hotkeys[ASK_ID]

    def _claim_dictation(self) -> None:
        """Keep the dictation key from other apps. Ctrl, Alt, Shift and Windows do no harm there."""
        for key_id in [key_id for key_id in self._hotkeys if key_id >= DICTATION_ID]:
            if self._hotkeys.pop(key_id):
                self._unregister(key_id)
        self._chord = chord = chords.parse(self._dictation)
        self._holding = self._hooked = False
        if chord.main is not None:
            mine = self._register(DICTATION_ID, chord.modifiers | MOD_NOREPEAT, chord.main)
            self._hotkeys[DICTATION_ID] = mine
            self._hooked = not mine
        self._run_hook()

    def _run_hook(self) -> None:
        wanted = self._hooked or self._recorder is not None
        if wanted == bool(self._hook):
            return
        try:
            self._hook = self._set_hook(wanted)
        except OSError as exc:  # the keys still work, and other apps see them too
            print(f"keyboard_error {type(exc).__name__} hook", flush=True)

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
        self._claim_dictation()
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
            self._recorder, self._hooked = None, False
            self._run_hook()
            self._run_timer(False)
            if self._window:
                user32.DestroyWindow(wintypes.HWND(self._window))
                self._window = 0

    def _handle(self, message: Any) -> None:
        if message.message == WM_INPUT:
            key = _read_raw_key(message.lParam)
            if key is not None:
                self.on_raw(*key)
        elif self._recorder is not None and message.message == WM_HOTKEY:
            pass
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


# -- the hook ----------------------------------------------------------------------

_WH_KEYBOARD_LL = 13
_WM_KEYDOWN, _WM_SYSKEYDOWN = 0x0100, 0x0104
_ALTGR_CTRL_SCAN = 0x21D  # the Left Ctrl that nobody pressed


class _HookKey(ctypes.Structure):
    _fields_ = [
        ("vk", wintypes.DWORD), ("scan", wintypes.DWORD), ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("extra", ctypes.c_size_t),
    ]


def _open_hook(on_key: Callable[[int, bool], bool]) -> tuple:
    """(handle, callback). The callback must live as long as the hook. Windows calls it on this
    thread, and every key on the PC waits for it."""

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32")
    result = ctypes.c_ssize_t
    kind = ctypes.WINFUNCTYPE(result, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
    user32.CallNextHookEx.restype = result
    user32.CallNextHookEx.argtypes = [
        ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
    user32.SetWindowsHookExW.restype = ctypes.c_void_p
    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, kind, ctypes.c_void_p, wintypes.DWORD]
    kernel32.GetModuleHandleW.restype = ctypes.c_void_p

    def on_event(code: int, message: int, data: int) -> int:
        if code == 0:
            key = _HookKey.from_address(data)
            try:
                if key.scan != _ALTGR_CTRL_SCAN and on_key(
                        int(key.vk), message in (_WM_KEYDOWN, _WM_SYSKEYDOWN)):
                    return 1
            except Exception as exc:
                print(f"keyboard_error {type(exc).__name__}", flush=True)
        return user32.CallNextHookEx(None, code, message, data)

    callback = kind(on_event)
    handle = user32.SetWindowsHookExW(
        _WH_KEYBOARD_LL, callback, kernel32.GetModuleHandleW(None), 0)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle, callback


__all__ = ["ASK_ID", "DICTATION_ID", "Keyboard", "key_of"]
