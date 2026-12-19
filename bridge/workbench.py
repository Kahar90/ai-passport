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

from .office_com import needs_excel_to_edit, results_dir

# What a task can hand over, with the documents it is usually asked for.
DOCUMENT_EXTENSIONS = frozenset(
    {
        ".pptx", ".pptm", ".xlsx", ".xlsm", ".xls", ".drawio", ".pdf", ".docx",
        ".csv", ".txt", ".md", ".html",
    }
)
OUTPUT_EXTENSIONS = DOCUMENT_EXTENSIONS | {".png", ".jpg", ".jpeg", ".svg"}
_SKIP_DIR_NAMES = frozenset({"_render", "backup", "scratch"})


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


_OFFICE_PACKAGES = ("openpyxl", "docx", "pptx")


def _office_package_count(python_exe: str) -> int:
    root = Path(python_exe).parent
    if root.name.lower() == "scripts":
        root = root.parent
    site = root / "Lib" / "site-packages"
    return sum(1 for pkg in _OFFICE_PACKAGES if (site / pkg).is_dir())


def find_script_python(preferred: Optional[str] = None) -> Optional[str]:
    """Return the interpreter that has the Office libraries for task scripts."""
    explicit = _first_existing([preferred, os.environ.get("PASSPORT_PYTHON")])
    if explicit:
        return os.path.normpath(explicit)
    candidates: List[Optional[str]] = []
    localappdata = os.environ.get("LOCALAPPDATA")
    if localappdata:
        candidates.append(
            os.path.join(localappdata, "Passport", "venv", "Scripts", "python.exe")
        )
    if not getattr(sys, "frozen", False):
        candidates.append(sys.executable)
    installed = shutil.which("python")
    if installed and _office_package_count(installed) > 0:
        candidates.append(installed)
    if localappdata:
        # DeepSeek Harness brings a Python with the Office libraries.
        candidates.append(
            os.path.join(
                localappdata,
                "Programs/DeepSeek Harness/resources/runtime/primary-runtime",
                "dependencies/python/python.exe",
            )
        )
    existing: List[str] = []
    for path in candidates:
        if not path:
            continue
        try:
            if os.path.isfile(path):
                existing.append(os.path.normpath(path))
        except (OSError, ValueError):
            continue
    if existing:
        best = max(existing, key=_office_package_count)
        if _office_package_count(best) > 0:
            return best
        return existing[0]
    return os.path.normpath(installed) if installed else shutil.which("py")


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
        self.output_dir = Path(output_dir) if output_dir is not None else results_dir()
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
                    "a new file in the working folder."
                )
                if needs_excel_to_edit(backup_path or path):
                    lines.append(
                        "This workbook has shapes, macros or other parts that openpyxl "
                        "drops. Edit a copy of the backup in a new hidden Excel "
                        "(win32com.client.DispatchEx('Excel.Application'), or New-Object "
                        "-ComObject Excel.Application in PowerShell), keep its file "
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
                    "file with a clear filename in the working folder."
                )
        lines.append(
            "Write into the working folder only. When you finish, Passport copies every file "
            "that your reply names to %s for the user." % self.output_dir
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

    # -- finished files ---------------------------------------------------

    def publish_output(self, reply: str = "") -> Tuple[str, Optional[str]]:
        """Copy the finished files to the user's folder, without overwriting anything.

        Returns the reply with the new paths in it, and the file to offer to the user.
        """
        first: Optional[str] = None
        for source in self.finished_files(reply):
            path = str(source)
            try:
                self.output_dir.mkdir(parents=True, exist_ok=True)
                target = self._unique_dest(self.output_dir, source)
                shutil.copy2(source, target)
                reply = reply.replace(path, str(target))
                path = str(target)
            except OSError:
                pass
            first = first or path
        return reply, first or self._edited_original()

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

    def finished_files(self, reply: str = "") -> List[Path]:
        """The files that the reply names, in that order, or else the newest document."""
        made: List[Tuple[float, Path]] = []
        for folder, names, files in os.walk(self.work_dir.resolve()):
            names[:] = [name for name in names if name.lower() not in _SKIP_DIR_NAMES]
            for name in files:
                path = Path(folder) / name
                if path.suffix.lower() in OUTPUT_EXTENSIONS:
                    try:
                        made.append((path.stat().st_mtime, path))
                    except OSError:
                        pass
        # A reply often names the user's own document, which the task may have copied.
        own = os.path.basename(getattr(self.active_doc, "path", "") or "").lower()
        named: List[Tuple[int, Path]] = []
        for _, path in made:
            text = str(path) if path.name.lower() == own else path.name
            found = re.search(r"(?<![\w-])" + re.escape(text), reply, re.IGNORECASE)
            if found:
                named.append((found.start(), path))
        if named:
            return [path for _, path in sorted(named)]
        documents = [item for item in made if item[1].suffix.lower() in DOCUMENT_EXTENSIONS]
        return [max(documents)[1]] if documents else []

    def _edited_original(self) -> Optional[str]:
        """The open workbook, when the task changed that instead of making a file."""
        path = getattr(self.active_doc, "path", "") or ""
        try:
            if path and self._is_excel(self.active_doc):
                if Path(path).stat().st_mtime >= self._started_at - 2.0:
                    return path
        except OSError:
            pass
        return None
