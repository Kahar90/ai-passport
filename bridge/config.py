"""Per-user settings for the tray app, stored in %LOCALAPPDATA%\\Passport\\config.json."""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from . import raw_config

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
    return Path(raw_config.path()).parent


def config_path() -> Path:
    return Path(raw_config.path())


def clean_name(raw: str) -> str:
    """Printable name of at most 20 UTF-8 bytes, cut on a character boundary."""

    text = "".join(ch for ch in str(raw) if ch.isprintable()).strip()
    while len(text.encode("utf-8")) > NAME_MAX_BYTES:
        text = text[:-1]
    return text.rstrip()


def default_name() -> str:
    return clean_name(os.environ.get("COMPUTERNAME") or "This computer") or "This computer"


def backup_path(path: Optional[Path] = None) -> Path:
    return Path(raw_config.backup(str(path or config_path())))


def read_raw(path: Optional[Path] = None) -> dict:
    """Every saved key, or an empty dict before setup has run."""

    return raw_config.read(str(path or config_path()))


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

    change_key(key, lambda _old: value)


def change_key(key: str, change: Callable[[Any], Any]) -> None:
    """Save what ``change`` makes of one setting, and keep the others."""

    with _saving:
        raw = read_raw()
        write_raw({**asdict(Config(name=default_name())), **raw, key: change(raw.get(key))})


def keep_backup(path: Optional[Path] = None) -> None:
    """Copy readable settings once, for files written before backups existed."""

    target = Path(path or config_path())
    raw = raw_config.read_dict(str(target))
    if raw is None or raw_config.read_dict(str(backup_path(target))) == raw:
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
