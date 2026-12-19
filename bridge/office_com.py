"""Discover the active Office document over COM and back up Excel workbooks."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Tuple, Union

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


__all__ = [
    "EXCEL_EXTENSIONS",
    "OFFICE_APPS",
    "POWERPOINT_EXTENSIONS",
    "ActiveDocument",
    "ExcelBackup",
    "backup_excel_workbook",
    "discover_active_document",
]
