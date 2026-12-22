"""Configurable held shortcut via the Windows API.

Only whitelisted keys are accepted. Enter/Return is deliberately rejected so
the bridge can never send Enter. Modifiers are always released in reverse
order, and aborting a held shortcut taps Escape before releasing the keys.
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Protocol, Tuple


class KeyErrorBase(RuntimeError):
    """Base error for shortcut problems."""


class KeySpecError(KeyErrorBase):
    """Invalid configured shortcut."""


class KeySendError(KeyErrorBase):
    """The Windows key injection API failed."""


MODIFIER_VKS = {
    "ctrl_left": 0xA2,
    "ctrl_right": 0xA3,
    "shift_left": 0xA0,
    "shift_right": 0xA1,
    "alt_left": 0xA4,
    "alt_right": 0xA5,
    "win_left": 0x5B,
    "win_right": 0x5C,
}
MODIFIER_ALIASES = {
    "ctrl": "ctrl_left",
    "control": "ctrl_left",
    "lctrl": "ctrl_left",
    "left_ctrl": "ctrl_left",
    "ctrl_left": "ctrl_left",
    "rctrl": "ctrl_right",
    "right_ctrl": "ctrl_right",
    "ctrl_right": "ctrl_right",
    "shift": "shift_left",
    "lshift": "shift_left",
    "shift_left": "shift_left",
    "rshift": "shift_right",
    "shift_right": "shift_right",
    "alt": "alt_left",
    "lalt": "alt_left",
    "alt_left": "alt_left",
    "ralt": "alt_right",
    "alt_right": "alt_right",
    "win": "win_left",
    "lwin": "win_left",
    "win_left": "win_left",
    "rwin": "win_right",
    "win_right": "win_right",
}

VK_ESCAPE = 0x1B
VK_SPACE = 0x20
FORBIDDEN_KEYS = {
    "enter",
    "return",
    "numpad_enter",
    "kp_enter",
    "numpadenter",
    "accept",
}
NAMED_KEYS = {
    "space": VK_SPACE,
    "escape": VK_ESCAPE,
    "esc": VK_ESCAPE,
}
for _i in range(1, 25):
    NAMED_KEYS[f"f{_i}"] = 0x6F + _i
for _letter in "abcdefghijklmnopqrstuvwxyz":
    NAMED_KEYS[_letter] = ord(_letter.upper())
for _digit in "0123456789":
    NAMED_KEYS[_digit] = ord(_digit)


@dataclass(frozen=True)
class KeySpec:
    name: str
    modifiers: Tuple[str, ...]
    key: str
    vks: Tuple[int, ...]

    @property
    def display(self) -> str:
        return self.name


def parse_key_spec(spec: str) -> KeySpec:
    if not isinstance(spec, str) or not spec.strip():
        raise KeySpecError("key specification is empty")
    raw = spec.strip()
    tokens = [part.strip().lower() for part in raw.split("+")]
    if any(not token for token in tokens):
        raise KeySpecError("key specification has an empty token")
    if len(tokens) > 4:
        raise KeySpecError("key specification has too many parts")
    normalized: List[str] = []
    for token in tokens:
        if token in FORBIDDEN_KEYS:
            raise KeySpecError("Enter is not allowed in a shortcut")
    *mod_tokens, key_token = tokens
    if key_token in FORBIDDEN_KEYS:
        raise KeySpecError("Enter is not allowed in a shortcut")
    if key_token in MODIFIER_ALIASES:
        raise KeySpecError("shortcut must include a non-modifier key")
    if key_token not in NAMED_KEYS:
        raise KeySpecError("unsupported key name")
    if NAMED_KEYS[key_token] == VK_ESCAPE and mod_tokens:
        raise KeySpecError("Escape cannot be combined with modifiers")
    modifiers: List[str] = []
    for token in mod_tokens:
        if token not in MODIFIER_ALIASES:
            raise KeySpecError("unsupported modifier")
        canonical = MODIFIER_ALIASES[token]
        if canonical in modifiers:
            raise KeySpecError("duplicate modifier")
        modifiers.append(canonical)
    vks = tuple(MODIFIER_VKS[m] for m in modifiers) + (NAMED_KEYS[key_token],)
    display = "+".join(modifiers + [key_token]) if modifiers else key_token
    return KeySpec(name=display, modifiers=tuple(modifiers), key=key_token, vks=vks)


class KeySink(Protocol):
    def down(self, vk: int) -> None: ...

    def up(self, vk: int) -> None: ...


# SendInput structures for the Windows API.
if sys.platform == "win32":
    from ctypes import wintypes

    ULONG_PTR = ctypes.c_size_t

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]

    _INPUT_KEYBOARD = 1
    _KEYEVENTF_KEYUP = 0x0002
    _KEYEVENTF_UNICODE = 0x0004
else:  # pragma: no cover - non-Windows fallback
    _KEYBDINPUT = _MOUSEINPUT = _INPUTUNION = _INPUT = None
    _INPUT_KEYBOARD = 1
    _KEYEVENTF_KEYUP = 0x0002


# Set while tests run, so none of them can press a key in the user's own windows.
BLOCK_KEYS = "PASSPORT_BLOCK_KEYS"


class WindowsKeySink:
    """Inject keyboard events through user32.SendInput."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise KeySendError("Windows key injection requires Windows")
        if os.environ.get(BLOCK_KEYS):
            raise KeySendError("key injection is off in this process")
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._user32.SendInput.argtypes = [
            ctypes.c_uint,
            ctypes.POINTER(_INPUT),
            ctypes.c_int,
        ]
        self._user32.SendInput.restype = ctypes.c_uint
        self._down_vks: List[int] = []

    def _send(self, vk: int, *, key_up: bool) -> None:
        if not isinstance(vk, int) or not (1 <= vk <= 0xFE):
            raise KeySendError("invalid virtual key")
        flags = _KEYEVENTF_KEYUP if key_up else 0
        event = _INPUT()
        event.type = _INPUT_KEYBOARD
        event.u.ki.wVk = vk
        event.u.ki.wScan = 0
        event.u.ki.dwFlags = flags
        event.u.ki.time = 0
        event.u.ki.dwExtraInfo = 0
        sent = self._user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT))
        if sent != 1:
            error_code = ctypes.get_last_error()
            raise KeySendError(f"SendInput failed with error {int(error_code)}")

    def character(self, char: str) -> None:
        """Type one character, whatever the layout is and whichever keys are down."""
        for flags in (_KEYEVENTF_UNICODE, _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP):
            event = _INPUT()
            event.type = _INPUT_KEYBOARD
            event.u.ki.wScan = ord(char)
            event.u.ki.dwFlags = flags
            self._user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_INPUT))

    def down(self, vk: int) -> None:
        self._send(vk, key_up=False)
        if vk not in self._down_vks:
            self._down_vks.append(vk)

    def up(self, vk: int) -> None:
        self._send(vk, key_up=True)
        if vk in self._down_vks:
            self._down_vks.remove(vk)

    def release_tracked(self) -> List[int]:
        failed: List[int] = []
        for vk in list(reversed(self._down_vks)):
            try:
                self.up(vk)
            except KeySendError:
                failed.append(vk)
        return failed


class HoldKeyController:
    """Hold one configured shortcut; release modifiers safely in reverse."""

    def __init__(self, spec: KeySpec, sink: KeySink) -> None:
        if not isinstance(spec, KeySpec):
            raise KeySpecError("spec must be a KeySpec")
        self.spec = spec
        self._sink = sink
        self._held = False
        self._down: List[int] = []
        self._press_count = 0
        self._release_count = 0

    @property
    def held(self) -> bool:
        return self._held

    def press(self) -> None:
        if self._held:
            return
        self._held = True
        self._down = []
        try:
            for vk in self.spec.vks:
                self._sink.down(vk)
                self._down.append(vk)
        except BaseException:
            self._release_down_keys()
            self._held = False
            raise
        self._press_count += 1

    def _release_down_keys(self) -> None:
        errors: List[BaseException] = []
        for vk in reversed(self._down):
            try:
                self._sink.up(vk)
            except BaseException as exc:  # keep releasing remaining keys
                errors.append(exc)
        self._down = []
        if errors:
            raise KeySendError("failed to release held shortcut modifiers") from errors[0]

    def release(self) -> None:
        if not self._held and not self._down:
            return
        self._held = False
        self._release_count += 1
        try:
            self._release_down_keys()
        finally:
            self._held = False

    def abort(self) -> None:
        """Tap Escape before releasing a held shortcut (cancel, not paste)."""

        if not self._held and not self._down:
            return
        try:
            try:
                self._sink.down(VK_ESCAPE)
                self._sink.up(VK_ESCAPE)
            except BaseException:
                pass
        finally:
            self.release()

    def force_release(self) -> None:
        try:
            self.release()
        except BaseException:
            pass
        tracked = getattr(self._sink, "release_tracked", None)
        if tracked is not None:
            try:
                tracked()
            except BaseException:
                pass


MODIFIER_WAIT_SECONDS = 2.0
_ANY_MODIFIER_VKS = tuple(MODIFIER_VKS.values())


def modifiers_held() -> Tuple[int, ...]:
    """The Ctrl, Shift, Alt and Windows keys that are down right now."""

    if sys.platform != "win32":
        return ()
    state = ctypes.windll.user32.GetAsyncKeyState
    return tuple(vk for vk in _ANY_MODIFIER_VKS if state(vk) & 0x8000)


def wait_for_modifiers(
    seconds: float = MODIFIER_WAIT_SECONDS,
    *,
    held: Optional[Callable[[], Tuple[int, ...]]] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Wait until the user lets go of every modifier key. False when they don't.

    A key that Passport sends joins the ones the user still holds: Ctrl+C becomes
    Ctrl+Alt+C, which types a copyright sign over the selection in Word.
    """

    held = held or modifiers_held
    deadline = clock() + seconds
    while held():
        if clock() >= deadline:
            return False
        sleep(0.01)
    return True


def send_key_chord(spec_text: str, sink: KeySink) -> Callable[[], None]:
    spec = parse_key_spec(spec_text)
    controller = HoldKeyController(spec, sink)
    controller.press()
    return controller.release


__all__ = [
    "HoldKeyController",
    "KeySendError",
    "KeySpec",
    "KeySpecError",
    "WindowsKeySink",
    "VK_ESCAPE",
    "modifiers_held",
    "parse_key_spec",
    "wait_for_modifiers",
]
