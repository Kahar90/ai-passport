"""Per-user settings for the tray app, stored in %LOCALAPPDATA%\\Passport\\config.json."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

NAME_MAX_BYTES = 20
MODES = ("direct", "cable")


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


def load(path: Optional[Path] = None) -> Optional[Config]:
    """The saved settings, or None before setup has run or when the file is unreadable."""

    try:
        raw = json.loads((path or config_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    name = clean_name(raw.get("name", ""))
    mode = raw.get("mode", "direct")
    if not name or mode not in MODES:
        return None
    polish = raw.get("polish", False)
    if not isinstance(polish, bool):
        polish = False
    edit = raw.get("edit", False)
    if not isinstance(edit, bool):
        edit = False
    return Config(name=name, mode=mode, polish=polish, edit=edit)


def save(config: Config, path: Optional[Path] = None) -> None:
    """Write through a temporary file and rename, so a crash never leaves half a file."""

    target = path or config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(asdict(config)), encoding="utf-8")
    os.replace(temp, target)
