"""Idempotent per-user installation of Passport without administrator rights.

The download is one file, which unpacks about 180 MB into a temporary folder at every
start. So the installed copy is that folder, unpacked once: a small Passport.exe and
the ``app-<build>`` folder whose name is written inside it. A new build brings a new
folder, and replacing the small exe switches to it in one step.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

EXE_NAME = "Passport.exe"
SHORTCUT_NAME = "Passport.lnk"
RUN_VALUE_NAME = "Passport"
RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
APP_FOLDERS = "app-*"
OUR_FOLDER = re.compile(r"app-\d+(\.\d+)*-[0-9a-f]+(\.new|\.old)*")
BUNDLED_APP = "installed"
COPY_CHUNK_BYTES = 1024 * 1024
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


def bundled_app() -> Optional[Path]:
    """The small Passport.exe that the download carries, in a folder named as its build."""

    root = getattr(sys, "_MEIPASS", None)
    found = sorted(Path(root, BUNDLED_APP).glob(f"{APP_FOLDERS}/{EXE_NAME}")) if root else []
    return found[0] if found else None


def _remove_folder(folder: Path) -> None:
    """Remove all of a folder or nothing: one that is in use can't be renamed."""

    doomed = folder.with_name(folder.name + ".old")
    try:
        os.replace(folder, doomed)
    except OSError:
        return
    shutil.rmtree(doomed, ignore_errors=True)


def _app_folders(target: Path) -> list[Path]:
    return [path for path in target.parent.glob(APP_FOLDERS)
            if OUR_FOLDER.fullmatch(path.name) and path.is_dir()]


def _is_whole(folder: Path, root: Path) -> bool:
    """Whether the folder still has every file of the download. A virus scanner may take some."""

    for path in root.rglob("*"):
        part = path.relative_to(root)
        if part.parts[0] == BUNDLED_APP or path.is_dir():
            continue
        try:
            if (folder / part).stat().st_size != path.stat().st_size:
                return False
        except OSError:
            return False
    return True


def copy_app(app: Path, target: Path) -> bool:
    """Install the unpacked files of this run as the app; False when it is there already."""

    folder = target.with_name(app.parent.name)
    root = app.parents[2]
    whole = _is_whole(folder, root)
    if whole and _files_identical(app, target):
        return False
    fresh = folder.with_name(folder.name + ".new")
    try:
        shutil.rmtree(fresh, ignore_errors=True)
        if not whole:
            shutil.copytree(
                root, fresh,
                ignore=lambda where, _names: [BUNDLED_APP] if Path(where) == root else [],
            )
            if folder.is_dir():
                _remove_folder(folder)
            os.replace(fresh, folder)
    except (OSError, shutil.Error) as exc:
        shutil.rmtree(fresh, ignore_errors=True)
        raise InstallError("cannot copy the Passport files") from exc
    copy_exe(app, target)
    for other in _app_folders(target):
        if other != folder:
            _remove_folder(other)
    return True


def _copy(source: Path, target: Path) -> bool:
    app = bundled_app()
    return copy_exe(source, target) if app is None else copy_app(app, target)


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


def update_install(
    source_exe: Optional[Path] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Replace the installed copy with the one running now, when they differ.

    A downloaded release started after quitting Passport updates the installed
    app this way. Only the program files change: the shortcut points at the same
    path, and the start-at-sign-in choice stays as the user left it. Returns
    True when the installed file changed. Before the first setup there is no
    installed copy, and nothing happens.
    """

    source = Path(source_exe) if source_exe is not None else running_exe()
    if source is None:
        return False
    target = installed_exe(env)
    try:
        if not target.is_file() or source.resolve() == target.resolve():
            return False
    except OSError:
        return False
    return _copy(source, target)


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
        for folder in _app_folders(target):
            _remove_folder(folder)

    try:
        target.parent.rmdir()
    except OSError:
        pass

    if errors:
        raise errors[0]


__all__ = [
    "EXE_NAME",
    "InstallError",
    "Registry",
    "RUN_KEY_PATH",
    "RUN_VALUE_NAME",
    "SHORTCUT_NAME",
    "bundled_app",
    "clear_start_at_signin",
    "copy_app",
    "copy_exe",
    "create_shortcut",
    "install",
    "install_dir",
    "installed_exe",
    "is_installed",
    "update_install",
    "run_command",
    "running_exe",
    "set_start_at_signin",
    "start_menu_shortcut",
    "uninstall",
]
