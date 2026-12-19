"""Discover the active Office document over COM and back up Excel workbooks."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple, Union

from .direct import CREATE_NO_WINDOW

EXCEL_EXTENSIONS = frozenset({".xlsx", ".xlsm", ".xls"})
POWERPOINT_EXTENSIONS = frozenset({".pptx", ".pptm", ".ppt"})
OFFICE_APPS = ("excel", "powerpoint")

_PROG_IDS = {
    "excel": "Excel.Application",
    "powerpoint": "PowerPoint.Application",
}
_ACTIVE_ATTRS = {
    "excel": "ActiveWorkbook",
    "powerpoint": "ActivePresentation",
}
_EXTENSIONS = {
    "excel": EXCEL_EXTENSIONS,
    "powerpoint": POWERPOINT_EXTENSIONS,
}
_PROBE_TIMEOUT = 4.0


@dataclass(frozen=True)
class ActiveDocument:
    app: str
    path: str
    name: str
    saved: bool = True


@dataclass(frozen=True)
class ExcelBackup:
    source: str
    backup_path: str


def _probe_in_process(app: str) -> Optional[str]:
    prog_id = _PROG_IDS[app]
    attr = _ACTIVE_ATTRS[app]
    import pythoncom  # type: ignore
    import win32com.client  # type: ignore

    pythoncom.CoInitialize()
    try:
        try:
            obj = win32com.client.GetActiveObject(prog_id)
        except Exception:
            return None
        try:
            active = getattr(obj, attr)
            full_name = active.FullName
        except Exception:
            return None
        if isinstance(full_name, str) and full_name:
            return full_name
        return None
    finally:
        pythoncom.CoUninitialize()


def _probe_powershell(app: str) -> Optional[str]:
    if os.name != "nt":
        return None
    prog_id = _PROG_IDS[app]
    attr = _ACTIVE_ATTRS[app]
    script = (
        "$ErrorActionPreference='Stop';"
        f"$o=[Runtime.InteropServices.Marshal]::GetActiveObject('{prog_id}');"
        f"$o.{attr}.FullName"
    )
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "shell": False,
        "timeout": _PROBE_TIMEOUT,
        "creationflags": CREATE_NO_WINDOW,
    }
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        text = result.stdout.decode("utf-8", "replace").strip()
    except Exception:
        return None
    return text or None


def _probe_office_com(app: str, python_exe: Optional[str] = None) -> Optional[str]:
    try:
        return _probe_in_process(app)
    except ImportError:
        return _probe_powershell(app)
    except Exception:
        return None


def _probe_order(foreground_program: Optional[str]) -> Tuple[str, str]:
    stem = ""
    if foreground_program:
        stem = Path(str(foreground_program)).stem.lower()
    if stem == "excel":
        return ("excel", "powerpoint")
    return ("powerpoint", "excel")


def discover_active_document(
    foreground_program: Optional[str] = None,
    *,
    python_exe: Optional[str] = None,
    com_probe: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[ActiveDocument]:
    probe = com_probe or (lambda app: _probe_office_com(app, python_exe=python_exe))
    for app in _probe_order(foreground_program):
        try:
            path = probe(app)
        except Exception:
            continue
        if not isinstance(path, str):
            continue
        path = path.strip()
        if not path:
            continue
        if not os.path.isfile(path):
            continue
        ext = os.path.splitext(path)[1].lower()
        if ext not in _EXTENSIONS[app]:
            continue
        abspath = os.path.abspath(path)
        return ActiveDocument(
            app=app,
            path=abspath,
            name=os.path.basename(abspath),
            saved=True,
        )
    return None


def backup_excel_workbook(
    doc: ActiveDocument,
    work_dir: Union[str, Path],
    *,
    timestamp: Optional[str] = None,
) -> ExcelBackup:
    if doc.app != "excel":
        raise ValueError(f"not an Excel document: {doc.app}")
    if not os.path.isfile(doc.path):
        raise FileNotFoundError(doc.path)
    ts = timestamp or time.strftime("%Y%m%d-%H%M%S")
    source = Path(doc.path)
    stem = source.stem
    ext = source.suffix
    backup_dir = Path(work_dir) / "backup"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"{stem} - backup {ts}{ext}"
    shutil.copy2(source, backup_path)
    return ExcelBackup(source=doc.path, backup_path=str(backup_path))


def _explorer_windows_in_process() -> List[Tuple[int, str]]:
    import pythoncom  # type: ignore
    import win32com.client  # type: ignore

    pythoncom.CoInitialize()
    try:
        shell = win32com.client.Dispatch("Shell.Application")
        found: List[Tuple[int, str]] = []
        for win in shell.Windows():
            try:
                hwnd = int(win.HWND)
                path = str(win.Document.Folder.Self.Path)
            except Exception:
                continue
            if hwnd and path and os.path.isdir(path):
                found.append((hwnd, os.path.abspath(path)))
        return found
    finally:
        pythoncom.CoUninitialize()


def _explorer_windows_powershell() -> List[Tuple[int, str]]:
    if os.name != "nt":
        return []
    script = (
        "$shell = New-Object -ComObject Shell.Application;"
        "foreach ($w in $shell.Windows()) {"
        "  try {"
        "    $p = $w.Document.Folder.Self.Path;"
        "    if ($p) { Write-Output ($w.HWND.ToString() + '|' + $p) }"
        "  } catch {}"
        "}"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            shell=False,
            timeout=_PROBE_TIMEOUT,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    found: List[Tuple[int, str]] = []
    for line in result.stdout.decode("utf-8", "replace").splitlines():
        if "|" not in line:
            continue
        raw_hwnd, raw_path = line.split("|", 1)
        try:
            hwnd = int(raw_hwnd.strip())
        except ValueError:
            continue
        path = raw_path.strip()
        if hwnd and path and os.path.isdir(path):
            found.append((hwnd, os.path.abspath(path)))
    return found


def _probe_explorer_windows() -> List[Tuple[int, str]]:
    try:
        return _explorer_windows_in_process()
    except ImportError:
        return _explorer_windows_powershell()
    except Exception:
        return []


def _pick_explorer_tab(paths: List[str], title: str) -> str:
    if len(paths) == 1 or not title:
        return paths[0]
    cleaned = title.split(" - ", 1)[0].strip().lower()
    for path in paths:
        name = Path(path).name.strip().lower()
        if name and (cleaned == name or title.lower().startswith(name)):
            return path
    return paths[-1]


def discover_active_explorer_dir(
    *,
    shell_probe: Optional[Callable[[], List[Tuple[int, str]]]] = None,
    top_windows_fn: Optional[Callable[[], Dict[int, Tuple[int, str]]]] = None,
) -> Optional[str]:
    """Return the folder of the topmost visible File Explorer window, if any."""
    probe = shell_probe or _probe_explorer_windows
    try:
        entries = probe()
    except Exception:
        return None
    by_hwnd: Dict[int, List[str]] = {}
    for hwnd, path in entries:
        if isinstance(path, str) and path and os.path.isdir(path):
            by_hwnd.setdefault(int(hwnd), []).append(str(Path(path).resolve()))
    if not by_hwnd:
        return None
    if top_windows_fn is None:
        from .task_cua import top_windows as top_windows_fn
    try:
        visible = top_windows_fn()
    except Exception:
        visible = {}
    for hwnd, (_pid, title) in visible.items():
        if hwnd in by_hwnd:
            return _pick_explorer_tab(by_hwnd[hwnd], title)
    first_paths = next(iter(by_hwnd.values()))
    return first_paths[-1]


def resolve_output_dir(
    active_doc: Optional[ActiveDocument] = None,
    explorer_dir: Optional[str] = None,
    fallback_dir: Optional[Union[str, Path]] = None,
) -> Path:
    """Choose the user-facing folder where a finished document or diagram is saved."""
    if active_doc is not None and active_doc.path:
        parent = Path(active_doc.path).parent
        if parent.is_dir():
            return parent
    if isinstance(explorer_dir, str) and explorer_dir.strip() and os.path.isdir(explorer_dir):
        return Path(explorer_dir).resolve()
    if fallback_dir is not None:
        return Path(fallback_dir)
    return Path.home() / "Documents" / "Passport"


__all__ = [
    "EXCEL_EXTENSIONS",
    "OFFICE_APPS",
    "POWERPOINT_EXTENSIONS",
    "ActiveDocument",
    "ExcelBackup",
    "backup_excel_workbook",
    "discover_active_document",
    "discover_active_explorer_dir",
    "resolve_output_dir",
]
