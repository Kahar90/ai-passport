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
LOGIN_NAME = "Minutes"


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

    An engine without a version file was put there by the user, so it is kept.
    """

    archive = archive if archive is not None else bundled_archive()
    if archive is None:
        return "none"
    folder = folder if folder is not None else engine_dir()
    if (folder / ENGINE_EXE).is_file() and _version(folder) is None:
        return "kept"
    fresh = folder.with_name(folder.name + ".new")
    # An engine that still runs keeps its old folder until a later start removes it.
    old = folder.with_name("%s.old-%d" % (folder.name, os.getpid()))
    for leftover in folder.parent.glob(folder.name + ".old-*"):
        shutil.rmtree(leftover, ignore_errors=True)
    with zipfile.ZipFile(archive) as bundle:
        if bundle.read(VERSION_NAME).decode("ascii").strip() == _version(folder):
            return "current"
        if fresh.exists():
            shutil.rmtree(fresh)
        bundle.extractall(fresh)
    if folder.exists():
        os.replace(folder, old)
    try:
        os.replace(fresh, folder)
    except OSError:
        if old.exists():
            os.replace(old, folder)
        raise
    shutil.rmtree(old, ignore_errors=True)
    return "unpacked"


def has_speech_model(path: Optional[Path] = None) -> bool:
    """Minutes saves a selected model only after that model is downloaded."""

    try:
        with open(path or settings_path(), "r", encoding="utf-8") as handle:
            return bool(json.load(handle)["settings"]["selected_model"])
    except (OSError, ValueError, KeyError, TypeError):
        return False


def open_settings(
    exe: str, *, popen: Callable[..., Any] = subprocess.Popen, registry: Any = None
) -> None:
    """Show Minutes' window and return once it is closed. Call this off the UI thread.

    Without a tray icon, closing the window also quits Minutes. Its start-at-login setting
    applies to whichever copy runs, so the entry goes back to what it was before.
    """

    registry = registry if registry is not None else install.Registry()
    before = registry.get_run(LOGIN_NAME)
    process = popen(
        [exe, "--no-tray"],
        cwd=str(Path.home()),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    process.wait()
    if registry.get_run(LOGIN_NAME) == before:
        return
    if before is None:
        registry.clear_run(LOGIN_NAME)
    else:
        registry.set_run(LOGIN_NAME, before)
