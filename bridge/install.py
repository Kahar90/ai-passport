"""Idempotent per-user installation of Passport without administrator rights.

The installed app is a small Passport.exe and the ``app-<build>`` folder whose name is
written inside it. The download carries both, packed (see bridge/download.py). A new build
brings a new folder, and replacing the small exe switches to it in one step. The app that is
there keeps working until that step, whatever goes wrong before it.

Each folder has a list of its files, with a checksum for each. The list says which files are
damaged or lost, and which files are Passport's to remove. Everything else is the user's.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Tuple

EXE_NAME = "Passport.exe"
SHORTCUT_NAME = "Passport.lnk"
RUN_VALUE_NAME = "Passport"
RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_FOLDERS = "app-*"
OUR_FOLDER = re.compile(r"app-\d+(\.\d+)*-[0-9a-f]+(\.old)*")
LIST_NAME = "passport.files"
COPY_CHUNK_BYTES = 1024 * 1024
AT_ONCE = min(12, (os.cpu_count() or 4) + 2)
# A virus scanner can hold a file that was just written, and an app that ends holds its own.
BUSY_SECONDS = 4.0
BUSY_PAUSE = 0.1
SHORTCUT_TIMEOUT = 30.0
CREATE_NO_WINDOW = 0x08000000

_SHORTCUT_SCRIPT = (
    "$ErrorActionPreference='Stop';"
    "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:PASSPORT_LNK_PATH);"
    "$s.TargetPath=$env:PASSPORT_LNK_TARGET;"
    "$s.WorkingDirectory=$env:PASSPORT_LNK_WORKDIR;"
    "$s.IconLocation=$env:PASSPORT_LNK_ICON;"
    "$s.Description='Passport dictation';"
    "$s.Save()"
)


class InstallError(RuntimeError):
    """Per-user installation, shortcut, or registry operation failed."""


def _env_map(env: Optional[Mapping[str, str]]) -> Mapping[str, str]:
    return os.environ if env is None else env


def _local_app_data(env: Optional[Mapping[str, str]] = None) -> Path:
    base = _env_map(env).get("LOCALAPPDATA")
    if base:
        return Path(base)
    return Path.home() / "AppData" / "Local"


def _app_data(env: Optional[Mapping[str, str]] = None) -> Path:
    base = _env_map(env).get("APPDATA")
    if base:
        return Path(base)
    return Path.home() / "AppData" / "Roaming"


def install_dir(env: Optional[Mapping[str, str]] = None) -> Path:
    return _local_app_data(env) / "Programs" / "Passport"


def installed_exe(env: Optional[Mapping[str, str]] = None) -> Path:
    return install_dir(env) / EXE_NAME


def start_menu_shortcut(env: Optional[Mapping[str, str]] = None) -> Path:
    return (
        _app_data(env)
        / "Microsoft"
        / "Windows"
        / "Start Menu"
        / "Programs"
        / SHORTCUT_NAME
    )


def run_command(exe: Path) -> str:
    text = str(exe)
    if not text:
        raise InstallError("missing executable path")
    return f'"{text}"'


def running_exe() -> Optional[Path]:
    if not getattr(sys, "frozen", False):
        return None
    executable = getattr(sys, "executable", None)
    if not isinstance(executable, str) or not executable:
        return None
    return Path(executable)


def _validated_source(source: Path) -> Path:
    path = Path(source)
    try:
        info = path.stat()
    except OSError as exc:
        raise InstallError("Passport executable is missing") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
        raise InstallError("Passport executable is invalid")
    return path


def _same_file(first: Path, second: Path) -> bool:
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _files_identical(first: Path, second: Path) -> bool:
    if _same_file(first, second):
        return True
    try:
        first_info = first.stat()
        second_info = second.stat()
    except OSError:
        return False
    if not stat.S_ISREG(first_info.st_mode) or not stat.S_ISREG(second_info.st_mode):
        return False
    if first_info.st_size != second_info.st_size:
        return False
    try:
        with first.open("rb") as left, second.open("rb") as right:
            while True:
                left_chunk = left.read(COPY_CHUNK_BYTES)
                right_chunk = right.read(COPY_CHUNK_BYTES)
                if left_chunk != right_chunk:
                    return False
                if not left_chunk:
                    return True
    except OSError:
        return False


def _remove_if_exists(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise InstallError("cannot remove temporary file") from exc


def copy_exe(source: Path, target: Path) -> bool:
    """Copy source to target atomically; return False when already identical."""

    source_path = _validated_source(source)
    target_path = Path(target)
    temp = target_path.with_name(target_path.name + ".tmp")
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        _remove_if_exists(temp)
        if _files_identical(source_path, target_path):
            return False
        with source_path.open("rb") as reader, temp.open("wb") as writer:
            while True:
                chunk = reader.read(COPY_CHUNK_BYTES)
                if not chunk:
                    break
                writer.write(chunk)
            writer.flush()
            try:
                os.fsync(writer.fileno())
            except OSError:
                pass
        os.replace(temp, target_path)
        return True
    except InstallError:
        raise
    except OSError as exc:
        raise InstallError("cannot copy Passport executable") from exc
    finally:
        try:
            temp.unlink()
        except OSError:
            pass


class Check(NamedTuple):
    size: int
    crc: int


def check_of(data: bytes) -> Check:
    return Check(len(data), zlib.crc32(data))


def _is_undamaged(path: Path, check: Check) -> bool:
    try:
        return path.stat().st_size == check.size and check_of(path.read_bytes()) == check
    except OSError:
        return False


class Build:
    """One build of the app: its folder's name, a check for each file, and a way to read them."""

    def __init__(self, listing: str, read: Callable[[str], bytes]) -> None:
        """``read`` gets a name inside the app folder, or EXE_NAME for the small exe."""

        self.listing = listing
        self.folder, self.exe, self.files = _parse(listing)
        self._read = read

    def read(self, name: str) -> bytes:
        check = self.exe if name == EXE_NAME else self.files[name]
        try:
            data = self._read(name)
        except Exception as exc:  # a zip has errors of its own
            raise InstallError("cannot read the Passport files") from exc
        if check_of(data) != check:
            raise InstallError("the Passport files are damaged")
        return data


def write_listing(folder: str, exe: Check, files: Mapping[str, Check]) -> str:
    return json.dumps({"folder": folder, "exe": exe, "files": files})


def _parse(listing: str) -> Tuple[str, Check, Dict[str, Check]]:
    try:
        data = json.loads(listing)
        folder, files = data["folder"], {str(name): Check(*data["files"][name]) for name in data["files"]}
        exe = Check(*data["exe"])
        if not OUR_FOLDER.fullmatch(folder):
            raise ValueError(folder)
        for name in files:  # each has to stay inside the folder
            if re.search(r"[:\\]|(^|/)(\.\.?)?(/|$)", name):
                raise ValueError(name)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise InstallError("the list of Passport files is damaged") from exc
    return folder, exe, files


def running_build() -> Optional[Build]:
    """The build that runs now, from the folder that it runs in."""

    root = getattr(sys, "_MEIPASS", None)
    exe = running_exe()
    if not root or exe is None:
        return None
    folder = Path(root)
    try:
        listing = _patiently(lambda: (folder / LIST_NAME).read_text("utf-8"))
    except (OSError, ValueError) as exc:  # without its files the exe alone would not start
        raise InstallError("cannot read the list of Passport files") from exc
    return Build(listing, lambda name: (exe if name == EXE_NAME else folder / name).read_bytes())


def _patiently(work: Callable[[], Any]) -> Any:
    """Do it, and try again for a while when another program has the file open."""

    end = time.monotonic() + BUSY_SECONDS
    while True:
        try:
            return work()
        except PermissionError:
            if time.monotonic() >= end:
                raise
            time.sleep(BUSY_PAUSE)


def _write_whole(path: Path, data: bytes) -> None:
    """Write a file. One that is there already stays as it is until the new one is complete."""

    temp = path.with_name(path.name + ".tmp") if path.exists() else path
    try:
        with open(temp, "wb") as writer:
            writer.write(data)
            writer.flush()
            os.fsync(writer.fileno())  # the exe must not reach the disk before these files
        if temp is not path:
            _patiently(lambda: os.replace(temp, path))
    finally:
        if temp is not path:
            try:
                temp.unlink()
            except OSError:
                pass


def put_in_place(build: Build, target: Path) -> bool:
    """Make the app at ``target`` this build; False when it is that already, down to the last byte.

    Only files that are lost or damaged are written, each in one step, and the small exe comes
    last. So a stop at any moment leaves an app that is no worse than before.
    """

    folder = target.with_name(build.folder)
    is_new = not folder.exists()
    exe_is_right = _is_undamaged(target, build.exe)
    names = sorted(build.files, key=lambda name: -build.files[name].size)
    with ThreadPoolExecutor(AT_ONCE) as pool:
        if folder.is_dir():
            right = pool.map(lambda name: _is_undamaged(folder / name, build.files[name]), names)
            names = [name for name, is_right in zip(names, right) if not is_right]
        if exe_is_right and not names and _listing_in(folder) == build.listing:
            return False
        try:
            for place in {folder} | {(folder / name).parent for name in names}:
                place.mkdir(parents=True, exist_ok=True)
            if _listing_in(folder) != build.listing:
                _write_whole(folder / LIST_NAME, build.listing.encode("utf-8"))
            work = [pool.submit(lambda name=name: _write_whole(folder / name, build.read(name)))
                    for name in names]
            for one in work:  # all are tried, also after one that fails
                one.exception()
            for one in work:
                one.result()
            if not exe_is_right:
                _write_whole(target, build.read(EXE_NAME))
        except (OSError, InstallError) as exc:
            if is_new:  # no app uses it, and the disk may be full
                _remove_folder(folder, list(build.files))
            if isinstance(exc, InstallError):
                raise
            raise InstallError("cannot write the Passport files") from exc
    return True


def _listing_in(folder: Path) -> Optional[str]:
    try:
        return (folder / LIST_NAME).read_text("utf-8")
    except (OSError, ValueError):
        return None


def _app_folders(target: Path) -> Dict[Path, List[str]]:
    """The folders beside ``target`` that a build of Passport put there, with their files."""

    found = {}
    for path in target.parent.glob(APP_FOLDERS):
        listing = _listing_in(path) if OUR_FOLDER.fullmatch(path.name) else None
        try:
            name, _exe, files = _parse(listing or "")
        except InstallError:
            continue
        if path.name.replace(".old", "") == name:
            found[path] = list(files)
    return found


def _remove_folder(folder: Path, files: List[str]) -> None:
    """Remove Passport's files from a folder, or nothing: one that is in use can't be renamed."""

    doomed = folder.with_name(folder.name + ".old")
    try:
        os.replace(folder, doomed)
    except OSError:
        return
    places = {doomed}
    for name in files:
        try:
            (doomed / name).unlink(missing_ok=True)
        except OSError:
            pass
        places.update((doomed / name).parents[: name.count("/") + 1])
    if not any((doomed / name).exists() for name in files):
        try:
            (doomed / LIST_NAME).unlink(missing_ok=True)
        except OSError:
            pass
    for place in sorted(places, key=lambda path: -len(path.parts)):
        try:
            place.rmdir()
        except OSError:
            pass  # something of the user's is in it
    if doomed.exists():
        try:
            os.replace(doomed, folder)
        except OSError:
            pass


def remove_other_builds(target: Path, folder: str) -> None:
    for path, files in _app_folders(target).items():
        if path.name != folder:
            _remove_folder(path, files)


def _copy(source: Path, target: Path) -> None:
    build = None if _same_file(source, target) else running_build()
    if build is None:
        copy_exe(source, target)
        return
    put_in_place(build, target)
    remove_other_builds(target, build.folder)


class Registry:
    """HKCU Run key access with an injectable winreg module."""

    def __init__(self, winreg_module: Any = None) -> None:
        if winreg_module is None:
            if os.name != "nt":
                raise InstallError("the Windows registry is unavailable")
            try:
                import winreg as winreg_module  # type: ignore
            except Exception as exc:
                raise InstallError("the Windows registry is unavailable") from exc
        self._winreg = winreg_module

    def get_run(self, name: str = RUN_VALUE_NAME) -> Optional[str]:
        module = self._winreg
        try:
            with module.OpenKey(
                module.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, module.KEY_READ
            ) as key:
                value, _kind = module.QueryValueEx(key, name)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if getattr(exc, "winerror", None) == 2:
                return None
            raise InstallError("cannot read start-at-sign-in setting") from exc
        if not isinstance(value, str):
            return None
        return value

    def set_run(self, name: str, value: str) -> None:
        if not isinstance(value, str) or not value:
            raise InstallError("invalid start-at-sign-in value")
        module = self._winreg
        try:
            with module.CreateKeyEx(
                module.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, module.KEY_SET_VALUE
            ) as key:
                module.SetValueEx(key, name, 0, module.REG_SZ, value)
        except OSError as exc:
            raise InstallError("cannot set start-at-sign-in") from exc

    def clear_run(self, name: str = RUN_VALUE_NAME) -> bool:
        module = self._winreg
        try:
            with module.OpenKey(
                module.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, module.KEY_SET_VALUE
            ) as key:
                module.DeleteValue(key, name)
        except FileNotFoundError:
            return False
        except OSError as exc:
            if getattr(exc, "winerror", None) == 2:
                return False
            raise InstallError("cannot clear start-at-sign-in") from exc
        return True


def _default_registry() -> Any:
    return Registry()


def _registry_get(registry: Any, name: str) -> Optional[str]:
    try:
        value = registry.get_run(name)
    except InstallError:
        raise
    except Exception as exc:
        raise InstallError("cannot read start-at-sign-in setting") from exc
    return value if isinstance(value, str) else None


def _registry_set(registry: Any, name: str, value: str) -> None:
    try:
        registry.set_run(name, value)
    except InstallError:
        raise
    except Exception as exc:
        raise InstallError("cannot set start-at-sign-in") from exc


def _registry_clear(registry: Any, name: str) -> bool:
    try:
        removed = registry.clear_run(name)
    except InstallError:
        raise
    except Exception as exc:
        raise InstallError("cannot clear start-at-sign-in") from exc
    return bool(removed)


def set_start_at_signin(
    exe: Optional[Path] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    registry: Any = None,
) -> None:
    target = Path(exe) if exe is not None else installed_exe(env)
    if not target.is_file():
        raise InstallError("Passport executable is missing")
    reg = registry if registry is not None else _default_registry()
    _registry_set(reg, RUN_VALUE_NAME, run_command(target))


def clear_start_at_signin(*, registry: Any = None) -> bool:
    reg = registry if registry is not None else _default_registry()
    return _registry_clear(reg, RUN_VALUE_NAME)


def _powershell_path() -> str:
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = (
        Path(root)
        / "System32"
        / "WindowsPowerShell"
        / "v1.0"
        / "powershell.exe"
    )
    try:
        if candidate.is_file():
            return str(candidate)
    except OSError:
        pass
    found = shutil.which("powershell.exe")
    if found:
        return found
    return "powershell.exe"


def _shortcut_temp(shortcut: Path) -> Path:
    final = Path(shortcut)
    name = final.name
    if name.lower().endswith(".lnk"):
        name = name[:-4]
    return final.with_name(name + ".tmp.lnk")


def create_shortcut(
    exe: Path,
    shortcut: Path,
    *,
    run: Optional[Callable[..., Any]] = None,
) -> None:
    """Create a .lnk through WScript.Shell without interpolating paths into script text."""

    target = Path(exe)
    link = Path(shortcut)
    if link.suffix.lower() != ".lnk" or len(link.name) <= 4:
        raise InstallError("shortcut path must end with .lnk")
    try:
        link.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InstallError("cannot create Start menu folder") from exc
    child_env: Dict[str, str] = dict(os.environ)
    child_env["PASSPORT_LNK_PATH"] = str(link)
    child_env["PASSPORT_LNK_TARGET"] = str(target)
    child_env["PASSPORT_LNK_WORKDIR"] = str(target.parent)
    child_env["PASSPORT_LNK_ICON"] = f"{target},0"
    command = [
        _powershell_path(),
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        _SHORTCUT_SCRIPT,
    ]
    kwargs: Dict[str, Any] = {
        "env": child_env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.PIPE,
        "timeout": SHORTCUT_TIMEOUT,
        "shell": False,
        "check": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    runner = run if run is not None else subprocess.run
    try:
        result = runner(command, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise InstallError("shortcut creation timed out") from exc
    except OSError as exc:
        raise InstallError("shortcut creation failed") from exc
    except Exception as exc:
        raise InstallError("shortcut creation failed") from exc
    returncode = getattr(result, "returncode", 0)
    if returncode != 0:
        raise InstallError("shortcut creation failed")


def _write_shortcut(
    exe: Path,
    shortcut: Path,
    creator: Callable[[Path, Path], None],
) -> None:
    final = Path(shortcut)
    temp = _shortcut_temp(final)
    try:
        final.parent.mkdir(parents=True, exist_ok=True)
        _remove_if_exists(temp)
        creator(Path(exe), temp)
        if not temp.is_file():
            raise InstallError("shortcut was not created")
        os.replace(temp, final)
    except InstallError:
        raise
    except Exception as exc:
        raise InstallError("cannot write Start menu shortcut") from exc
    finally:
        try:
            temp.unlink()
        except OSError:
            pass


def install(
    source_exe: Optional[Path] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    registry: Any = None,
    shortcut_creator: Optional[Callable[[Path, Path], None]] = None,
) -> Path:
    """Install or repair the per-user copy, Start menu shortcut, and Run entry."""

    source = Path(source_exe) if source_exe is not None else running_exe()
    if source is None:
        raise InstallError("Passport is not running as a packaged executable")
    source = _validated_source(source)
    target = installed_exe(env)
    shortcut = start_menu_shortcut(env)
    reg = registry if registry is not None else _default_registry()
    creator = shortcut_creator if shortcut_creator is not None else create_shortcut

    _copy(source, target)
    _write_shortcut(target, shortcut, creator)
    _registry_set(reg, RUN_VALUE_NAME, run_command(target))
    return target


def is_installed(
    *,
    env: Optional[Mapping[str, str]] = None,
    registry: Any = None,
) -> bool:
    target = installed_exe(env)
    try:
        if not target.is_file():
            return False
        if not start_menu_shortcut(env).is_file():
            return False
    except OSError:
        return False
    try:
        reg = registry if registry is not None else _default_registry()
        return _registry_get(reg, RUN_VALUE_NAME) == run_command(target)
    except Exception:
        return False


def uninstall(
    *,
    env: Optional[Mapping[str, str]] = None,
    registry: Any = None,
) -> None:
    """Remove the executable, shortcut, and Run entry while keeping settings."""

    target = installed_exe(env)
    shortcut = start_menu_shortcut(env)
    reg = registry if registry is not None else _default_registry()
    errors: list[InstallError] = []

    try:
        _registry_clear(reg, RUN_VALUE_NAME)
    except InstallError as exc:
        errors.append(exc)

    for path in (
        target,
        target.with_name(target.name + ".tmp"),
        shortcut,
        _shortcut_temp(shortcut),
    ):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            errors.append(InstallError("cannot remove installed file"))

    if not target.exists():  # an exe that is left needs its files
        for folder, files in _app_folders(target).items():
            _remove_folder(folder, files)

    try:
        target.parent.rmdir()
    except OSError:
        pass

    if errors:
        raise errors[0]


__all__ = [
    "Build",
    "EXE_NAME",
    "InstallError",
    "Registry",
    "RUN_KEY_PATH",
    "RUN_VALUE_NAME",
    "SHORTCUT_NAME",
    "clear_start_at_signin",
    "copy_exe",
    "create_shortcut",
    "install",
    "install_dir",
    "installed_exe",
    "is_installed",
    "put_in_place",
    "remove_other_builds",
    "run_command",
    "running_build",
    "running_exe",
    "set_start_at_signin",
    "start_menu_shortcut",
    "uninstall",
]
