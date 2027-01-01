"""The speech engine that ships inside Passport.exe.

Passport.exe carries the program files of ``engine/`` as one archive, so there is one app to
install. The files are unpacked next to the installed Passport.exe, once per version.
"""

from __future__ import annotations

import os
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Mapping, Optional

from . import install

ENGINE_DIR = "DictationEngine"
ENGINE_EXE = "passport-engine.exe"
ARCHIVE_NAME = "engine.zip"
VERSION_NAME = "engine.version"


class EngineMissing(RuntimeError):
    """There is no speech engine, or no speech model for it."""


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


def find(explicit: Optional[str] = None, env: Optional[Mapping[str, str]] = None) -> str:
    """The engine to start: the named one, or the installed Passport's own.

    A copy that runs from another folder, or from source, uses the installed engine too.
    """

    env = os.environ if env is None else env
    if explicit is not None:
        places = [Path(explicit)]
    else:
        places = [install.install_dir(env) / ENGINE_DIR / ENGINE_EXE]
        if getattr(sys, "frozen", False):
            places.insert(0, Path(sys.executable).parent / ENGINE_DIR / ENGINE_EXE)
        else:
            places.insert(0, Path(__file__).resolve().parents[1] / "engine" / "dist" / ENGINE_EXE)
        if env.get("PASSPORT_ENGINE"):
            places.insert(0, Path(env["PASSPORT_ENGINE"]))
    for place in places:
        if place.is_file():
            return str(place)
    raise EngineMissing("no speech engine")
