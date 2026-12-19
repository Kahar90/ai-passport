"""The speech engine that ships inside Passport.exe.

Passport.exe carries Minutes' program files as one archive, so there is one app to
install. The files are unpacked next to the installed Passport.exe, once per version.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, Callable, Optional

from . import install
from .worker import settings_path

ENGINE_DIR = "DictationEngine"
ENGINE_EXE = "minutes.exe"
ARCHIVE_NAME = "engine.zip"
VERSION_NAME = "engine.version"


def bundled_archive() -> Optional[Path]:
    root = getattr(sys, "_MEIPASS", None)
    if not root:
        return None
    path = Path(root) / ARCHIVE_NAME
    return path if path.is_file() else None


def engine_dir() -> Path:
    return install.install_dir() / ENGINE_DIR


def _version(folder: Path) -> Optional[str]:
    try:
        return (folder / VERSION_NAME).read_text("ascii").strip()
    except (OSError, ValueError):
        return None


def unpack(archive: Optional[Path] = None, folder: Optional[Path] = None) -> str:
    """Put the bundled engine in place. Returns "none", "kept", "current" or "unpacked".

    A folder without a version file was put there by the user, so it is kept.
    """

    archive = archive if archive is not None else bundled_archive()
    if archive is None:
        return "none"
    folder = folder if folder is not None else engine_dir()
    if folder.exists() and _version(folder) is None:
        return "kept"
    fresh = folder.with_name(folder.name + ".new")
    old = folder.with_name(folder.name + ".old")
    with zipfile.ZipFile(archive) as bundle:
        if bundle.read(VERSION_NAME).decode("ascii").strip() == _version(folder):
            return "current"
        for leftover in (fresh, old):
            if leftover.exists():
                shutil.rmtree(leftover)
        bundle.extractall(fresh)
    if folder.exists():
        os.replace(folder, old)
    os.replace(fresh, folder)
    shutil.rmtree(old, ignore_errors=True)
    return "unpacked"


def has_speech_model(path: Optional[Path] = None) -> bool:
    """Minutes saves a selected model only after that model is downloaded."""

    try:
        with open(path or settings_path(), "r", encoding="utf-8") as handle:
            return bool(json.load(handle)["settings"]["selected_model"])
    except (OSError, ValueError, KeyError, TypeError):
        return False


def open_settings(exe: str, *, popen: Callable[..., Any] = subprocess.Popen) -> None:
    """Show Minutes' window. Without a tray icon, closing the window also quits it."""

    popen(
        [exe, "--no-tray"],
        cwd=str(Path.home()),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
