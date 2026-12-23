"""The keys that start a dictation: one modifier key, several, or one other key with or without them.

Settings hold a chord as text, for example "17+16+68" for Ctrl+Shift+D: the virtual key codes of
Windows, where 16, 17, 18 and 91 mean either side of the keyboard. Two chords have a name instead.
"""

from __future__ import annotations

TYPE_CHECKING = False  # typing would take longer to import than this module
if TYPE_CHECKING:
    from typing import FrozenSet, Iterable, Optional, Tuple

MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN = 1, 2, 4, 8
# In the order in which Windows names them: (code for either side, left, right, bit, name).
MODIFIERS = (
    (0x11, 0xA2, 0xA3, MOD_CONTROL, "Ctrl"),
    (0x5B, 0x5B, 0x5C, MOD_WIN, "Win"),
    (0x12, 0xA4, 0xA5, MOD_ALT, "Alt"),
    (0x10, 0xA0, 0xA1, MOD_SHIFT, "Shift"),
)
EITHER_SIDE = {both: frozenset((left, right)) for both, left, right, _bit, _name in MODIFIERS}
SIDES = frozenset().union(*EITHER_SIDE.values())
LEFT_CTRL, RIGHT_ALT = 0xA2, 0xA5

ALIASES = {"ctrl_right": "163", "ctrl_win": "17+91"}

ESCAPE, F23 = 0x1B, 0x86
LOCKS = frozenset((0x14, 0x90, 0x91))
TYPING = frozenset((
    0x08, 0x09, 0x0D, *range(0x20, 0x29), 0x2E, *range(0x30, 0x3A), *range(0x41, 0x5B),
    *range(0x60, 0x70), *range(0xBA, 0xC1), *range(0xDB, 0xE0), 0xE2,
))
# Passport's own keys, and the ones that every other app or Passport's own typing needs.
TAKEN = frozenset((
    (MOD_CONTROL | MOD_ALT, 0x20), (MOD_CONTROL | MOD_ALT, 0xBF),
    *((MOD_CONTROL, ord(letter)) for letter in "ACSVXZ"),
    (MOD_ALT, 0x09), (MOD_ALT, 0x73), (MOD_WIN, ord("L")),
))
NAMES = {
    0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x13: "Pause", 0x14: "Caps Lock", 0x1B: "Esc",
    0x20: "Space", 0x21: "Page Up", 0x22: "Page Down", 0x23: "End", 0x24: "Home", 0x25: "Left",
    0x26: "Up", 0x27: "Right", 0x28: "Down", 0x2C: "Print Screen", 0x2D: "Insert", 0x2E: "Delete",
    0x5D: "Menu", 0x90: "Num Lock", 0x91: "Scroll Lock", 0xA6: "Browser Back",
    0xA7: "Browser Forward", 0xAC: "Browser Home", 0xAD: "Mute", 0xAE: "Volume Down",
    0xAF: "Volume Up", 0xB0: "Next Track", 0xB1: "Previous Track", 0xB2: "Stop", 0xB3: "Play",
    **{0x70 + index: f"F{index + 1}" for index in range(24)},
    **{0x60 + digit: f"Num {digit}" for digit in range(10)},
    **{left: f"Left {name}" for _both, left, _right, _bit, name in MODIFIERS[:1] + MODIFIERS[2:]},
    **{right: f"Right {name}" for _both, _left, right, _bit, name in MODIFIERS},
}


class Chord:
    """``parts``: a set of keys for each part, any one of which will do."""

    def __init__(self, codes: Tuple[int, ...] = ()) -> None:
        self.parts = tuple(EITHER_SIDE.get(code, frozenset((code,))) for code in codes)
        self.keys: FrozenSet[int] = frozenset().union(*self.parts)
        self.mains = tuple(code for code in codes if code not in EITHER_SIDE and code not in SIDES)
        self.main: Optional[int] = self.mains[0] if self.mains else None
        self.modifiers = sum(
            bit for _both, left, right, bit, _name in MODIFIERS if self.keys & {left, right})
        # Where Right Alt is AltGr, Windows presses Left Ctrl along with it.
        self.along = frozenset((LEFT_CTRL,)) if RIGHT_ALT in self.keys else frozenset()
        # Alt or Windows on its own opens a menu when it goes up.
        self.opens_menu = bool(self.modifiers & (MOD_ALT | MOD_WIN))

    def complete(self, down: "set[int]") -> bool:
        return bool(self.parts) and all(part & down for part in self.parts)


def _codes(spec: object) -> Optional[Tuple[int, ...]]:
    text = ALIASES.get(spec, spec) if isinstance(spec, str) else ""
    words = text.split("+")
    if not all(word.isascii() and word.isdigit() and len(word) <= 3 for word in words):
        return None
    codes = tuple(map(int, words))
    return codes if len(set(codes)) == len(codes) and all(7 < code < 0xFF for code in codes) else None


def parse(spec: object) -> Chord:
    """The chord that a setting means. One without keys when it means none."""

    return Chord(_codes(spec) or ())


def spec_of(pressed: Iterable[int]) -> str:
    """The setting for the keys that somebody pressed together."""

    keys = set(pressed)
    if len(keys) == 1:
        codes = list(keys)
    else:
        codes = [both for both, left, right, _bit, _name in MODIFIERS if keys & {left, right}]
        codes += sorted(keys - SIDES)
    spec = "+".join(map(str, codes))
    return next((name for name, same in ALIASES.items() if same == spec), spec)


def name_of(spec: object) -> str:
    codes = _codes(spec) or ()
    chord = Chord(codes)
    if chord.mains == (F23,) and chord.modifiers == MOD_WIN | MOD_SHIFT:
        return "Copilot"
    if len(codes) == 1 and codes[0] in SIDES - {0x5B}:
        return NAMES[codes[0]]
    names = [name for _both, left, right, _bit, name in MODIFIERS if chord.keys & {left, right}]
    return "+".join(names + [_key_name(main) for main in chord.mains])


def _key_name(vk: int) -> str:
    if vk in NAMES:
        return NAMES[vk]
    try:
        import ctypes

        char = chr(ctypes.windll.user32.MapVirtualKeyW(vk, 2) & 0x7FFF)
    except (AttributeError, OSError):
        char = chr(vk)
    return char.upper() if char.isprintable() and not char.isspace() else f"Key {vk}"


def problem(spec: object) -> str:
    """Why these keys can't start a dictation, for the user. Empty when they can."""

    chord, name = parse(spec), name_of(spec)
    if not chord.parts:
        return "Passport doesn't know that key. Choose another one."
    if len(chord.mains) > 1:
        return "Use one key, alone or together with Ctrl, Alt, Shift or Windows."
    if chord.main is None:
        return ""
    if chord.main == ESCAPE:
        return "Esc drops what you are saying, so it can't start a dictation."
    if chord.main in LOCKS:
        return f"{_key_name(chord.main)} switches something on or off with each press. Choose another key."
    if chord.main in TYPING and not chord.modifiers & ~MOD_SHIFT:
        return f"You need {name} for typing. Hold Ctrl, Alt or Windows with it, or choose another key."
    if (chord.modifiers, chord.main) in TAKEN:
        return f"{name} already does something else. Choose other keys."
    return ""


__all__ = ["ALIASES", "Chord", "name_of", "parse", "problem", "spec_of"]
