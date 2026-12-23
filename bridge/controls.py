"""What the user presses, in words. The Passport's buttons when it is here, else the keyboard.

A hint that names a button nobody has is worse than no hint, so every text that
tells the user what to press asks this module.
"""

from __future__ import annotations

from . import chord

TYPE_CHECKING = False  # typing would take longer to import than this module
if TYPE_CHECKING:
    from typing import Any, Tuple

ASK_KEYS = "Ctrl+Alt+Space"
AREA_KEYS = "Ctrl+Alt+/"
DICTATION_KEYS = {key: chord.name_of(key) for key in ("ctrl_right", "ctrl_win")}  # in the menu
DEFAULT_DICTATION_KEY = "ctrl_right"
NO_DICTATION_KEY = "off"

# device: the Passport is connected. voice: this PC has a microphone, and Passport types
# directly. typing: the request keys work. dictation: a setting for bridge.chord, or "off".
_state = {"device": False, "voice": False, "typing": False, "dictation": DEFAULT_DICTATION_KEY}


def is_dictation_key(saved: object) -> bool:
    return saved == NO_DICTATION_KEY or not chord.problem(saved)


def update(*, device: Any = None, voice: Any = None, typing: Any = None, dictation: Any = None) -> bool:
    """Say what is here now. True when a text can read differently from now on."""

    before = dict(_state)
    for name, value in (("device", device), ("voice", voice), ("typing", typing)):
        if value is not None:
            _state[name] = bool(value)
    if dictation is not None and is_dictation_key(dictation):
        _state["dictation"] = dictation
    return _state != before


def has_device() -> bool:
    return _state["device"]


def has_voice() -> bool:
    """True when there is something to hold and speak a request into."""

    return _state["device"] or (_state["voice"] and _state["typing"])


def usable() -> bool:
    """True when Passport can do something for the user right now."""

    return _state["device"] or _state["typing"] or bool(_dictation_key())


def _dictation_key() -> str:
    return chord.name_of(_state["dictation"]) if _state["voice"] else ""


def dictate() -> str:
    """What to hold to dictate, or nothing when dictation has no key."""

    return "\u25b2" if _state["device"] else _dictation_key()


def speak() -> str:
    """What to hold to speak a request."""

    return ASK_KEYS if _state["voice"] and _state["typing"] and not _state["device"] else "\u25bc"


def in_words(text: str) -> str:
    """A text written for the Passport's buttons, with the keys that are here instead."""

    return text.replace("\u25bc", speak()).replace("\u25b2", dictate() or "\u25b2")


def ready_text() -> str:
    """The one sentence under "Ready"."""

    key = _dictation_key()
    if _state["device"]:
        hold = "\u25b2 on the Passport" + (f", or {key}," if key else "")
        return f"Hold {hold} and talk. Your words are typed at the cursor."
    if key:
        return f"Hold {key} and talk. Your words are typed at the cursor."
    if has_voice():
        return f"Hold {ASK_KEYS} and ask, or tap it and type."
    if _state["typing"]:
        return f"Press {ASK_KEYS} and type what you need. To talk, connect a microphone."
    return ""


def help_rows() -> Tuple[Tuple[Tuple[str, ...], str], ...]:
    """What to press, for the main window: (keys that do the same, meaning).

    "up", "down" and "OK" are the Passport's buttons. Without any key it is empty.
    """

    key, device = _dictation_key(), _state["device"]
    up, down = (("up",), ("down",)) if device else ((), ())
    rows = []
    if key:
        rows.append(((*up, key), f"Hold it and talk to type. Press {key} "
                                 "twice for hands-free, once to finish."))
    elif device and _state["typing"]:
        rows.append((up, "Hold it and talk to type."))
    if _state["typing"]:
        if not device and not _state["voice"]:
            meaning = "Press it to type a request."
        elif not _state["voice"]:  # no microphone on the PC, so only the button hears a request
            meaning = f"Hold \u25bc to say a request. Tap {ASK_KEYS} to type one."
        else:
            meaning = f"Hold it to say a request. Tap {ASK_KEYS if device else 'it'} to type one."
        rows.append(((*down, ASK_KEYS), meaning))
        rows.append(((AREA_KEYS,), "Ask about a part of the screen."))
    if rows and _state["voice"]:
        rows.append((("Esc",), "Drop what you are saying."))
    if rows and device:
        rows.append((("OK",), "Open the Passport's menu."))
    return tuple(rows)


def ask_hint() -> str:
    if not has_voice():
        return "Esc to close"
    return f"Hold {speak()} to speak \u00b7 Esc to close"


def say_again() -> str:
    """The end of a "nothing was typed" text."""

    key = dictate()
    return f"Hold {key} and say it again." if key else "Say it again."


def unheard() -> str:
    return f"Passport heard no words. Hold {speak()} and say it again."


__all__ = [
    "AREA_KEYS",
    "ASK_KEYS",
    "DEFAULT_DICTATION_KEY",
    "DICTATION_KEYS",
    "NO_DICTATION_KEY",
    "ask_hint",
    "dictate",
    "has_device",
    "has_voice",
    "in_words",
    "is_dictation_key",
    "help_rows",
    "ready_text",
    "say_again",
    "speak",
    "unheard",
    "update",
    "usable",
]
