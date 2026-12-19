"""The files, skills and open document a task works with, and where its result goes.

``active_doc``, ``excel_backup`` and ``selected_skills`` are read through ``getattr``,
so this module does not depend on the classes that provide them.
"""

import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, List, Optional, Sequence, Tuple, Union

from .office_com import needs_excel_to_edit

WORKBENCH_EXTENSIONS = frozenset(
    {
        ".pptx",
        ".pptm",
        ".xlsx",
        ".xlsm",
        ".xls",
        ".drawio",
        ".pdf",
        ".docx",
        ".png",
        ".jpg",
        ".jpeg",
        ".csv",
        ".txt",
        ".md",
    }
)
_OUTPUT_SCAN_EXTENSIONS = frozenset({".pptx", ".xlsx", ".xlsm", ".drawio", ".pdf", ".docx"})
_SKIP_DIR_NAMES = frozenset({"_render", "backup"})


def _first_existing(paths: Sequence[Optional[str]]) -> Optional[str]:
    for path in paths:
        if not path:
            continue
        try:
            if os.path.isfile(path):
                return path
        except (OSError, ValueError):
            continue
    return None


def find_script_python(preferred: Optional[str] = None) -> Optional[str]:
    """Return the interpreter that has the Office libraries for task scripts."""
    candidates: List[Optional[str]] = [preferred, os.environ.get("PASSPORT_PYTHON")]
    localappdata = os.environ.get("LOCALAPPDATA")
    if localappdata:
        candidates.append(
            os.path.join(localappdata, "Passport", "venv", "Scripts", "python.exe")
        )
    if not getattr(sys, "frozen", False):
        candidates.append(sys.executable)
    found = _first_existing(candidates)
    if found:
        return found
    which = shutil.which("python") or shutil.which("py")
    return which


def find_drawio_exe(preferred: Optional[str] = None) -> Optional[str]:
    """Return the draw.io executable if one is installed."""
    candidates: List[Optional[str]] = [
        preferred,
        r"C:\Program Files\draw.io\draw.io.exe",
    ]
    localappdata = os.environ.get("LOCALAPPDATA")
    if localappdata:
        candidates.append(
            os.path.join(localappdata, "Programs", "draw.io", "draw.io.exe")
        )
    candidates.append(shutil.which("draw.io"))
    return _first_existing(candidates)


class TaskWorkbench:
    def __init__(
        self,
        *,
        work_dir: Union[str, Path],
        skills_dir: Union[str, Path],
        active_doc: Any = None,
        excel_backup: Any = None,
        selected_skills: Any = None,
        output_dir: Optional[Union[str, Path]] = None,
        python_exe: Optional[str] = None,
        drawio_exe: Optional[str] = None,
    ) -> None:
        self.work_dir = Path(work_dir)
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.skills_dir = Path(skills_dir)
        self.active_doc = active_doc
        self.excel_backup = excel_backup
        self.selected_skills = selected_skills
        if output_dir is not None:
            self.output_dir: Optional[Path] = Path(output_dir)
        elif active_doc is not None and getattr(active_doc, "path", ""):
            parent = Path(getattr(active_doc, "path", "")).parent
            self.output_dir = parent if parent.is_dir() else None
        else:
            self.output_dir = None
        self.python_exe = find_script_python(python_exe)
        self.drawio_exe = find_drawio_exe(drawio_exe)
        self._started_at = time.time()

    # -- context ----------------------------------------------------------

    def document_lines(self) -> List[str]:
        """Where files go, the open document, and how to leave the original alone."""
        lines: List[str] = []
        lines.append("Working folder: %s" % self.work_dir)
        lines.append("Skills folder: %s" % self.skills_dir)

        doc = self.active_doc
        if doc is not None:
            app = getattr(doc, "app", "") or ""
            path = getattr(doc, "path", "") or ""
            lines.append("Active document: %s (%s)" % (path, app) if app else "Active document: %s" % path)
            if self._is_excel(doc):
                backup = self.excel_backup
                backup_path = (
                    getattr(backup, "backup_path", "") or getattr(backup, "path", "")
                    if backup is not None
                    else ""
                )
                if backup_path:
                    lines.append("Excel backup: %s" % backup_path)
                    source = (
                        "The workbook may be open and locked in Excel, so start from the Excel "
                        "backup, which has its latest content, "
                    )
                else:
                    # Naming a backup that does not exist sends the agent searching the disk.
                    source = "Start from a copy of the active document, "
                lines.append(
                    "Keep original sheets unchanged; put changes on new sheets. "
                    + source + "and save the updated workbook as "
                    "a new file in the working folder (Passport will automatically "
                    "save it into the active folder)."
                )
                if needs_excel_to_edit(backup_path or path):
                    lines.append(
                        "This workbook has shapes, macros or other parts that openpyxl "
                        "drops. Edit a copy of the backup in a new hidden Excel "
                        "(win32com.client.DispatchEx('Excel.Application')), keep its file "
                        "format, and quit that Excel. Starting it takes about a minute, so do "
                        "the whole edit in one script. Add a sheet with "
                        "book.Worksheets.Add(None, last_sheet); the After= keyword puts it "
                        "first."
                    )
                else:
                    lines.append(
                        "Write it with openpyxl. Formulas get their results when the user "
                        "opens the file, so do not start Excel: it takes a minute here and "
                        "cannot see the open workbook."
                    )
            elif self._is_powerpoint(doc):
                lines.append(
                    "Never overwrite the original presentation; write a new styled .pptx "
                    "file with a clear filename in the working folder (Passport will "
                    "automatically save it into the active folder next to the original)."
                )
        if self.output_dir is not None:
            lines.append(
                "Destination folder after completion: %s (write into the working folder "
                "only; Passport publishes the final file there for you)." % self.output_dir
            )
        return lines

    def selected_skill(self) -> str:
        chosen = getattr(self.selected_skills, "primary", None)
        if chosen is None:
            explicit = getattr(self.selected_skills, "explicit", None)
            if isinstance(explicit, (list, tuple)):
                chosen = explicit[0] if explicit else None
            else:
                chosen = explicit
            if chosen is None:
                chosen = getattr(self.selected_skills, "default", None)
        return (getattr(chosen, "name", "") or str(chosen)) if chosen is not None else ""

    def skill_lines(self) -> List[str]:
        skills = self._available_skills()
        if not skills:
            return []
        return ["Available skills:", *("- %s: %s" % skill for skill in skills)]

    def _available_skills(self) -> List[Tuple[str, str]]:
        skills = getattr(self.selected_skills, "available", None)
        result: List[Tuple[str, str]] = []
        if isinstance(skills, (list, tuple)):
            for skill in skills:
                name = getattr(skill, "name", None)
                if not name:
                    continue
                description = getattr(skill, "description", "") or ""
                result.append((str(name), str(description)))
            return result
        try:
            for entry in sorted(self.skills_dir.iterdir()):
                if entry.is_dir():
                    result.append((entry.name, ""))
        except OSError:
            return []
        return result

    # -- document kind helpers -------------------------------------------

    @staticmethod
    def _doc_kind(doc: Any) -> str:
        for attr in ("kind", "app", "type"):
            value = getattr(doc, attr, None)
            if isinstance(value, str) and value:
                return value.lower()
        path = getattr(doc, "path", "") or ""
        return os.path.splitext(str(path))[1].lower()

    def _is_excel(self, doc: Any) -> bool:
        kind = self._doc_kind(doc)
        if "excel" in kind or "xls" in kind:
            return True
        path = getattr(doc, "path", "") or ""
        return os.path.splitext(str(path))[1].lower() in {".xlsx", ".xlsm", ".xls"}

    def _is_powerpoint(self, doc: Any) -> bool:
        kind = self._doc_kind(doc)
        if "powerpoint" in kind or "ppt" in kind:
            return True
        path = getattr(doc, "path", "") or ""
        return os.path.splitext(str(path))[1].lower() in {".pptx", ".pptm"}

    @staticmethod
    def _is_within(path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    # -- output detection -------------------------------------------------

    def publish_output(self, reply_text: str = "") -> Optional[Tuple[str, str]]:
        """Copy a newly produced output from the isolated work_dir into output_dir.

        Returns ``(source_path, published_path)``, or ``None`` if no output exists.
        Tasks can write only in ``work_dir``; this step puts the single finished file
        in ``output_dir`` without overwriting existing files.
        """
        source = self.best_output_file(reply_text)
        if not source:
            return None
        if self.output_dir is None:
            return source, source
        try:
            src_path = Path(source).resolve()
            work_root = self.work_dir.resolve()
        except OSError:
            return source, source
        if not self._is_within(src_path, work_root):
            return source, source
        dest_dir = Path(self.output_dir)
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            target = self._unique_dest(dest_dir, src_path)
            shutil.copy2(src_path, target)
        except OSError:
            return source, source
        return source, str(target)

    def _unique_dest(self, dest_dir: Path, src_path: Path) -> Path:
        doc = self.active_doc
        doc_path = getattr(doc, "path", "") if doc is not None else ""
        doc_resolved: Optional[Path] = None
        if doc_path:
            try:
                doc_resolved = Path(doc_path).resolve()
            except OSError:
                doc_resolved = None
        stem = src_path.stem
        suffix = src_path.suffix
        candidate = dest_dir / f"{stem}{suffix}"
        try:
            same_as_active = (
                doc_resolved is not None and candidate.resolve() == doc_resolved
            )
        except OSError:
            same_as_active = False
        if same_as_active:
            tag = "styled" if self._is_powerpoint(doc) else "updated"
            stem = f"{stem} - {tag}"
            candidate = dest_dir / f"{stem}{suffix}"
        if not candidate.exists():
            return candidate
        counter = 2
        while True:
            numbered = dest_dir / f"{stem} ({counter}){suffix}"
            if not numbered.exists():
                return numbered
            counter += 1

    def best_output_file(self, reply_text: str = "") -> Optional[str]:
        doc = self.active_doc
        doc_path = getattr(doc, "path", "") if doc is not None else ""
        try:
            work_root = self.work_dir.resolve()
        except OSError:
            work_root = self.work_dir

        original: Optional[str] = None
        for candidate in self._mentioned_paths(reply_text or ""):
            try:
                resolved = Path(candidate)
                if not resolved.is_absolute():
                    resolved = self.work_dir / resolved
                resolved = resolved.resolve()
            except OSError:
                continue
            if not resolved.is_file():
                continue
            if resolved.suffix.lower() not in WORKBENCH_EXTENSIONS:
                continue
            if self._is_excluded_output(resolved, work_root, doc_path):
                continue
            if self._is_within(resolved, work_root):
                return str(resolved)
            if doc_path and self._is_excel(doc):
                try:
                    if resolved == Path(doc_path).resolve():
                        original = str(resolved)
                except OSError:
                    pass

        newest: Optional[Tuple[float, Path]] = None
        try:
            entries = list(work_root.iterdir())
        except OSError:
            entries = []
        threshold = self._started_at - 2.0
        for entry in entries:
            try:
                if entry.is_dir():
                    continue
                if entry.suffix.lower() not in _OUTPUT_SCAN_EXTENSIONS:
                    continue
                if entry.name in _SKIP_DIR_NAMES:
                    continue
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if mtime < threshold:
                continue
            if newest is None or mtime > newest[0]:
                newest = (mtime, entry)
        if newest is not None:
            return str(newest[1])
        if original is not None:
            return original

        if doc_path and self._is_excel(doc):
            try:
                if Path(doc_path).stat().st_mtime >= threshold:
                    return doc_path
            except OSError:
                pass
        return None

    def _mentioned_paths(self, reply_text: str) -> List[str]:
        found: List[str] = []
        for match in re.finditer(r"[A-Za-z]:\\[^\n\r\"'<>|]+", reply_text):
            found.append(match.group(0).strip())
        for match in re.finditer(r"[\w./\\-]+\.(?:pptx|pptm|xlsx|xlsm|xls|drawio|pdf|docx|png|jpg|jpeg|csv|txt|md)", reply_text, re.IGNORECASE):
            found.append(match.group(0).strip())
        return found

    def _is_excluded_output(self, resolved: Path, work_root: Path, doc_path: str) -> bool:
        if resolved.suffix.lower() == ".py":
            return True
        try:
            parts = resolved.relative_to(work_root).parts
        except ValueError:
            return False
        if parts and parts[0] in _SKIP_DIR_NAMES:
            return True
        return False
