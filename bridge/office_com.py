"""Discover the active Office document over COM and back up Excel workbooks."""

from __future__ import annotations

import functools
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple, Union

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
_PROBE_TIMEOUT = 8.0
_OBJID_NATIVEOM = 0xFFFFFFF0

_PS_EXCEL_SCRIPT = r"""
$ErrorActionPreference='Stop'
try {
    $o = [Runtime.InteropServices.Marshal]::GetActiveObject('Excel.Application')
    if ($o.ActiveWorkbook -and $o.ActiveWorkbook.FullName) {
        Write-Output $o.ActiveWorkbook.FullName
        exit 0
    }
    if ($o.ActiveProtectedViewWindow) {
        $pv = $o.ActiveProtectedViewWindow
        if ($pv.SourcePath -and $pv.SourceName) {
            Write-Output (Join-Path $pv.SourcePath $pv.SourceName)
            exit 0
        }
    }
} catch {}
try {
    Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
using System.Text;
public static class PassportExcelRot {
    private delegate bool EnumProc(IntPtr hwnd, IntPtr lParam);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    private static extern IntPtr FindWindow(string cls, string title);
    [DllImport("user32.dll")]
    private static extern bool EnumChildWindows(IntPtr parent, EnumProc cb, IntPtr lParam);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    private static extern int GetClassName(IntPtr hwnd, StringBuilder sb, int max);
    [DllImport("oleacc.dll")]
    private static extern int AccessibleObjectFromWindow(
        IntPtr hwnd, uint id, ref Guid iid,
        [MarshalAs(UnmanagedType.IDispatch)] out object obj
    );
    public static object GetWindowObject() {
        IntPtr xl = FindWindow("XLMAIN", null);
        if (xl == IntPtr.Zero) return null;
        IntPtr child = IntPtr.Zero;
        EnumChildWindows(xl, (h, l) => {
            var sb = new StringBuilder(64);
            GetClassName(h, sb, 64);
            if (sb.ToString() == "EXCEL7") { child = h; return false; }
            return true;
        }, IntPtr.Zero);
        if (child == IntPtr.Zero) return null;
        Guid iid = new Guid("00020400-0000-0000-C000-000000000046");
        object obj;
        int hr = AccessibleObjectFromWindow(child, 0xFFFFFFF0u, ref iid, out obj);
        return hr == 0 ? obj : null;
    }
}
"@
    $win = [PassportExcelRot]::GetWindowObject()
    if ($win -ne $null -and $win.Parent -ne $null -and $win.Parent.FullName) {
        Write-Output $win.Parent.FullName
    }
} catch {}
"""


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


def _probe_excel_from_window(pythoncom, win32com_client) -> Optional[str]:
    """Bypass Excel's ROT registration delay (KB238610) via AccessibleObjectFromWindow."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    oleacc = ctypes.oledll.oleacc
    xlmain = user32.FindWindowW("XLMAIN", None)
    if not xlmain:
        return None
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, _):
        buf = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, buf, 64)
        if buf.value == "EXCEL7":
            found.append(int(hwnd))
            return False
        return True

    user32.EnumChildWindows(xlmain, _cb, 0)
    if not found:
        return None
    ptr = ctypes.c_void_p()
    hr = oleacc.AccessibleObjectFromWindow(
        found[0], _OBJID_NATIVEOM, bytes(pythoncom.IID_IDispatch), ctypes.byref(ptr)
    )
    if hr != 0 or not ptr.value:
        return None
    disp = pythoncom.ObjectFromAddress(ptr.value, pythoncom.IID_IDispatch)
    win = win32com_client.Dispatch(disp)
    try:
        full_name = win.Parent.FullName
    except Exception:
        return None
    return full_name if isinstance(full_name, str) and full_name else None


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
            obj = None
        if obj is not None:
            try:
                active = getattr(obj, attr)
                full_name = active.FullName
                if isinstance(full_name, str) and full_name:
                    return full_name
            except Exception:
                pass
            if app == "excel":
                try:
                    pv = obj.ActiveProtectedViewWindow
                    if pv and pv.SourcePath and pv.SourceName:
                        return os.path.join(str(pv.SourcePath), str(pv.SourceName))
                except Exception:
                    pass
        if app == "excel":
            try:
                return _probe_excel_from_window(pythoncom, win32com.client)
            except Exception:
                return None
        return None
    finally:
        pythoncom.CoUninitialize()


_WINDOW_CLASSES = {
    "powerpoint": "PPTFrameClass",
    "excel": "XLMAIN",
}


def _office_window_present(app: str) -> bool:
    """True when an Office window of this app exists, so COM has something to talk to."""
    if os.name != "nt":
        return False
    class_name = _WINDOW_CLASSES.get(app)
    if not class_name:
        return False
    try:
        import ctypes

        return bool(ctypes.windll.user32.FindWindowW(class_name, None))
    except (AttributeError, OSError):
        return False


def _encoded_powershell(script: str) -> str:
    """Encode a PowerShell script so -EncodedCommand parses it without quote corruption."""
    import base64

    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def _probe_powershell(app: str) -> Optional[str]:
    if os.name != "nt":
        return None
    if not _office_window_present(app):
        return None
    if app == "excel":
        script = _PS_EXCEL_SCRIPT
    else:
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
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand",
             _encoded_powershell(script)],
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


_PS_UNSAVED_COPY_SCRIPT = r"""
$excel = [Runtime.InteropServices.Marshal]::GetActiveObject('Excel.Application')
foreach ($book in $excel.Workbooks) {
    if ($book.FullName -eq $env:PASSPORT_BOOK -and -not $book.Saved) {
        $book.SaveCopyAs($env:PASSPORT_COPY)
    }
}
"""


def _copy_unsaved_workbook(source: str, target: Path) -> bool:
    """Let Excel write a copy when the open workbook has edits that are not on disk yet."""
    if os.name != "nt":
        return False
    if not _office_window_present("excel"):
        return False
    env = dict(os.environ, PASSPORT_BOOK=str(source), PASSPORT_COPY=str(target))
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand",
             _encoded_powershell(_PS_UNSAVED_COPY_SCRIPT)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_PROBE_TIMEOUT,
            creationflags=CREATE_NO_WINDOW,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return target.is_file() and target.stat().st_size > 0


_LOST_PARTS = ("vbaproject", "slicer", "timeline", "ctrlprops", "activex", "diagrams/")
_LOST_SHAPE = re.compile(rb"<(?:\w+:)?(?:sp|grpSp|cxnSp)\b")


def needs_excel_to_edit(path: Union[str, Path]) -> bool:
    """True when openpyxl would drop part of this workbook, such as shapes or macros."""
    try:
        with zipfile.ZipFile(path) as book:
            for name in book.namelist():
                part = name.lower()
                if any(lost in part for lost in _LOST_PARTS):
                    return True
                if part.startswith("xl/drawings/drawing") and _LOST_SHAPE.search(book.read(name)):
                    return True
    except (OSError, zipfile.BadZipFile):
        return True
    return False


def backup_excel_workbook(
    doc: ActiveDocument,
    work_dir: Union[str, Path],
    *,
    timestamp: Optional[str] = None,
    copy_unsaved: Callable[[str, Path], bool] = _copy_unsaved_workbook,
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
    if not copy_unsaved(doc.path, backup_path):
        shutil.copy2(source, backup_path)
    return ExcelBackup(source=doc.path, backup_path=str(backup_path))


def _can_write(folder: Path) -> bool:
    try:
        with tempfile.TemporaryFile(dir=folder):
            return True
    except OSError:
        return False


@functools.lru_cache(maxsize=1)
def results_dir() -> Path:
    """Where finished files go: the Passport folder in the user's Documents.

    Windows can keep apps out of Documents ("Controlled folder access"). Then the
    folder is in the user's own folder. Tried once, because Windows shows a
    warning each time.
    """
    documents = Path.home() / "Documents"
    if os.name == "nt":
        import ctypes

        # OneDrive or a company policy can move Documents, so ask Windows.
        found = ctypes.create_unicode_buffer(260)
        csidl_personal = 5
        if ctypes.windll.shell32.SHGetFolderPathW(None, csidl_personal, None, 0, found) == 0:
            documents = Path(found.value)
    return (documents if _can_write(documents) else Path.home()) / "Passport"


__all__ = [
    "EXCEL_EXTENSIONS",
    "OFFICE_APPS",
    "POWERPOINT_EXTENSIONS",
    "ActiveDocument",
    "ExcelBackup",
    "backup_excel_workbook",
    "discover_active_document",
    "results_dir",
]
