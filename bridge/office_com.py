"""Discover the active Office document over COM and back up Excel workbooks."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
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


def _probe_powershell(app: str) -> Optional[str]:
    if os.name != "nt":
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
    env = dict(os.environ, PASSPORT_BOOK=str(source), PASSPORT_COPY=str(target))
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS_UNSAVED_COPY_SCRIPT],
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
