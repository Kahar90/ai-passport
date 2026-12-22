"""What the user presses, in words. The Passport's buttons when it is here, else the keyboard.

A hint that names a button nobody has is worse than no hint, so every text that
tells the user what to press asks this module.
"""

from __future__ import annotations

from typing import Any

ASK_KEYS = "Ctrl+Alt+Space"
AREA_KEYS = "Ctrl+Alt+/"
DICTATION_KEYS = {"ctrl_right": "Right Ctrl", "ctrl_win": "Ctrl+Win"}
DEFAULT_DICTATION_KEY = "ctrl_right"

_state = {"device": False, "voice": False, "dictation": DEFAULT_DICTATION_KEY}


def update(*, device: Any = None, voice: Any = None, dictation: Any = None) -> bool:
    """Say what is here now. True when a hint can read differently from now on.

    ``device`` is the connected Passport, ``voice`` the keyboard with the PC's microphone.
    """

    before = dict(_state)
    if device is not None:
        _state["device"] = bool(device)
    if voice is not None:
        _state["voice"] = bool(voice)
    if dictation in DICTATION_KEYS:
        _state["dictation"] = dictation
    return _state != before


def has_device() -> bool:
    return _state["device"]


def has_voice() -> bool:
    """True when there is something to hold and speak into."""

    return _state["device"] or _state["voice"]


def dictate() -> str:
    """What to hold to dictate."""

    return "\u25b2" if _state["device"] else DICTATION_KEYS[_state["dictation"]]


def speak() -> str:
    """What to hold to speak a request."""

    return "\u25bc" if _state["device"] or not _state["voice"] else ASK_KEYS


def ask_hint() -> str:
    if not has_voice():
        return "Esc to close"
    return f"Hold {speak()} to speak \u00b7 Esc to close"


def unheard() -> str:
    return f"Passport heard no words. Hold {speak()} and say it again."


__all__ = [
    "AREA_KEYS",
    "ASK_KEYS",
    "DEFAULT_DICTATION_KEY",
    "DICTATION_KEYS",
    "ask_hint",
    "dictate",
    "has_device",
    "has_voice",
    "speak",
    "unheard",
    "update",
]
