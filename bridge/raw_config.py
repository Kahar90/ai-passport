"""Reads config.json with as few imports as possible, because the keys wait for it at every start.

Everything else goes through ``bridge.config``.
"""

from __future__ import annotations

import json
import os


def path() -> str:
    return os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Passport", "config.json")


def backup(target: str) -> str:
    return target + ".bak"


def read_dict(target: str) -> "dict | None":
    try:
        # Notepad and PowerShell can put a byte order mark in front.
        with open(target, encoding="utf-8-sig") as reader:
            raw = json.load(reader)
    except (OSError, ValueError, RecursionError):
        return None
    return raw if isinstance(raw, dict) else None


def read(target: "str | None" = None) -> dict:
    """Every saved key, or an empty dict before setup has run.

    A damaged file falls back to the copy of the last good save, so a crash or
    a full disk does not send the user through setup again.
    """

    target = target or path()
    raw = read_dict(target)
    if raw is None and os.path.exists(target):
        raw = read_dict(backup(target))
    return raw or {}


def dictation_key(raw: dict) -> str:
    from .controls import DEFAULT_DICTATION_KEY, DICTATION_KEYS, NO_DICTATION_KEY

    saved = raw.get("dictation_key")
    return saved if saved in (*DICTATION_KEYS, NO_DICTATION_KEY) else DEFAULT_DICTATION_KEY


def ask_on(raw: dict) -> bool:
    return raw.get("ask") is not False


def types_directly(raw: dict) -> bool:
    return raw.get("mode") != "cable"
