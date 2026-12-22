"""What the downloaded Passport.exe does: put the app in its place and start it.

The download is a small program with the whole app packed behind it. It unpacks the app once,
right where it belongs, with several files at a time, and starts it from there. Before the
first setup there is no such place, so the app runs from a temporary folder until setup
installs it.
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, List, Optional

from . import install, single_instance

COOKIE = struct.Struct("!8sIIII64s")  # the end of an exe that PyInstaller made
ENTRY = struct.Struct("!IIIIBc")
COOKIE_MAGIC = b"MEI\014\013\012\013\016"
PACKED_KIND = b"a"  # PyInstaller neither unpacks nor compresses this kind
FOLDER = "app/"  # where packaging/app_archive.py puts the files of the app's folder


class _Part:
    """A piece of a file, as a file."""

    def __init__(self, file: Any, start: int, size: int) -> None:
        self._file, self._start, self._size, self._at = file, start, size, 0

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = 0) -> int:
        self._at = offset + (0, self._at, self._size)[whence]
        return self._at

    def tell(self) -> int:
        return self._at

    def read(self, count: int = -1) -> bytes:
        left = max(0, self._size - self._at)
        count = left if count is None or count < 0 else min(count, left)
        self._file.seek(self._start + self._at)
        data = self._file.read(count)
        self._at += len(data)
        return data


def packed_app(file: Any) -> Any:
    """The packed app inside the download."""

    size = file.seek(-COOKIE.size, 2) + COOKIE.size
    magic, length, toc_at, toc_size, _python, _library = COOKIE.unpack(file.read(COOKIE.size))
    if magic != COOKIE_MAGIC:
        raise install.InstallError("this is not a Passport download")
    file.seek(size - length + toc_at)
    toc, at = file.read(toc_size), 0
    while at < len(toc):
        entry_size, start, packed, _unpacked, _flag, kind = ENTRY.unpack_from(toc, at)
        if kind == PACKED_KIND:
            return _Part(file, size - length + start, packed)
        at += entry_size
    raise install.InstallError("the download has no app in it")


def open_build(archive: zipfile.ZipFile) -> install.Build:
    return install.Build(
        archive.read(install.LIST_NAME).decode("utf-8"),
        lambda name: archive.read(name if name == install.EXE_NAME else FOLDER + name),
    )


def _note(line: str) -> None:
    """Add a line to the app's log. The app itself isn't running now."""
    folder = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Passport"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / "bridge.log", "a", encoding="utf-8") as log:
            log.write(time.strftime("%Y-%m-%d %H:%M:%S ") + line + "\n")
    except OSError:
        pass


def _start(exe: Path, argv: List[str]) -> "subprocess.Popen[bytes]":
    # PyInstaller tells its children where its own files are, and the app has others.
    env = {name: value for name, value in os.environ.items() if not name.startswith("_PYI_")}
    process = subprocess.Popen([str(exe), *argv], env=env, close_fds=False)
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.AllowSetForegroundWindow(process.pid)
    return process


def update(build: install.Build, target: Path) -> bool:
    """Make the installed app this build. False when there is none, or when that fails."""

    if not target.is_file():
        return False
    try:
        if install.put_in_place(build, target):
            _note("install_updated")
        return True
    except (install.InstallError, OSError) as exc:
        _note(f"install_update_error {type(exc.__cause__ or exc).__name__}")
        return False


def run(
    build: install.Build, argv: List[str], *,
    start: Callable[[Path, List[str]], Any] = _start, ready: Callable[[], None] = lambda: None,
) -> int:
    """``ready`` is called right before the app starts."""

    target = install.installed_exe()
    if not argv and update(build, target):
        ready()
        start(target, argv)
        install.remove_other_builds(target, build.folder)
        return 0
    folder = Path(tempfile.mkdtemp(prefix="Passport-"))
    try:
        install.put_in_place(build, folder / install.EXE_NAME)
        ready()
        return start(folder / install.EXE_NAME, argv).wait()
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.kernel32.SetDllDirectoryW(None)  # the app must not find this program's files
    instance = single_instance.claim() if argv in ([], ["--quit"]) else None
    if instance is not None and not instance.first:
        instance.ask_first_to_quit() if argv else instance.ask_first_to_show()
        return 0
    if argv == ["--quit"]:
        print("not_running", flush=True)
        return 1
    # Until the app starts, a second download that is opened sees that one is at work.
    with open(sys.executable, "rb") as file, zipfile.ZipFile(packed_app(file)) as archive:
        return run(open_build(archive), argv, ready=instance.close if instance else lambda: None)


__all__ = ["main", "open_build", "packed_app", "run", "update"]
