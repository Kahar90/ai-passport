"""Per-user settings for the tray app, stored in %LOCALAPPDATA%\\Passport\\config.json."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Optional

NAME_MAX_BYTES = 20
MODES = ("direct", "cable")
# Saving one setting reads the others first, and settings are saved from several threads.
_saving = threading.RLock()


@dataclass(frozen=True)
class Config:
    name: str
    mode: str = "direct"
    polish: bool = False
    edit: bool = False


def app_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Passport"


def config_path() -> Path:
    return app_dir() / "config.json"


def clean_name(raw: str) -> str:
    """Printable name of at most 20 UTF-8 bytes, cut on a character boundary."""

    text = "".join(ch for ch in str(raw) if ch.isprintable()).strip()
    while len(text.encode("utf-8")) > NAME_MAX_BYTES:
        text = text[:-1]
    return text.rstrip()


def default_name() -> str:
    return clean_name(os.environ.get("COMPUTERNAME") or "This computer") or "This computer"


def backup_path(path: Optional[Path] = None) -> Path:
    target = path or config_path()
    return target.with_name(target.name + ".bak")


def _read_dict(path: Path) -> Optional[dict]:
    try:
        # Notepad and PowerShell can put a byte order mark in front.
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return None
    return raw if isinstance(raw, dict) else None


def read_raw(path: Optional[Path] = None) -> dict:
    """Every saved key, or an empty dict before setup has run.

    A damaged file falls back to the copy of the last good save, so a crash or
    a full disk does not send the user through setup again.
    """

    target = Path(path or config_path())
    raw = _read_dict(target)
    if raw is None and target.exists():
        raw = _read_dict(backup_path(target))
    return raw or {}


def _replace_file(target: Path, text: str) -> None:
    temp = target.with_name(target.name + ".tmp")
    with open(temp, "w", encoding="utf-8") as writer:
        writer.write(text)
        writer.flush()
        os.fsync(writer.fileno())
    os.replace(temp, target)


def write_raw(data: dict, path: Optional[Path] = None) -> None:
    """Write through a temporary file and rename, so a crash never leaves half a file."""

    target = Path(path or config_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data)
    _replace_file(target, text)
    try:
        _replace_file(backup_path(target), text)
    except OSError:
        pass


def set_key(key: str, value: Any) -> None:
    """Save one setting and keep the others."""

    with _saving:
        write_raw({**asdict(Config(name=default_name())), **read_raw(), key: value})


def keep_backup(path: Optional[Path] = None) -> None:
    """Copy readable settings once, for files written before backups existed."""

    target = Path(path or config_path())
    raw = _read_dict(target)
    if raw is None or _read_dict(backup_path(target)) == raw:
        return
    try:
        _replace_file(backup_path(target), json.dumps(raw))
    except OSError:
        pass


def load(path: Optional[Path] = None) -> Optional[Config]:
    """The saved settings, or None before setup has run or when nothing is readable."""

    raw = read_raw(path)
    name = raw.get("name")
    name = clean_name(name) if isinstance(name, str) else ""
    if not name:
        return None
    mode = raw.get("mode", "direct")
    return Config(
        name=name,
        mode=mode if mode in MODES else "direct",
        polish=raw.get("polish") is True,
        edit=raw.get("edit") is True,
    )


def save(config: Config, path: Optional[Path] = None) -> None:
    """Save the main settings and keep every other key in the file."""

    with _saving:
        write_raw({**read_raw(path), **asdict(config)}, path)
