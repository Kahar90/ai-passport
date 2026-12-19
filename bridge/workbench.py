"""Passport's documented workbench for task scripts.

A :class:`TaskWorkbench` gives a task agent three tools:

``run_script``
    Run a Python script in a fenced subprocess that may touch only the working
    folder, the skills folder and the active document.
``read_skill``
    Read a file from a named skill folder.
``render``
    Render a document to one to three JPEG images so the agent can inspect the
    result.

The workbench is deliberately duck-typed: ``active_doc``, ``excel_backup`` and
``selected_skills`` are read through ``getattr`` so this module works on its
own and integrates directly with ``SkillInfo`` / ``SkillSelection`` /
``ActiveDocument`` / ``ExcelBackup`` once those land.
"""

import base64
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from .office_com import needs_excel_to_edit

WORKBENCH_TOOLS = ("run_script", "read_skill", "render")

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

MAX_SCRIPT_OUTPUT_CHARS = 6000
MAX_SKILL_FILE_CHARS = 30000
MAX_RENDER_TEXT_CHARS = 4000
MAX_RENDER_IMAGES = 3
SCRIPT_TIMEOUT_SECONDS = 240.0
RENDER_TIMEOUT_SECONDS = 180.0
SENSITIVE_ENV_PARTS = ("KEY", "TOKEN", "SECRET", "PASSWORD")

CREATE_NO_WINDOW = 0x08000000

_OUTPUT_SCAN_EXTENSIONS = frozenset({".pptx", ".xlsx", ".xlsm", ".drawio", ".pdf", ".docx"})
_SKIP_DIR_NAMES = frozenset({"_render", "backup", "_fence"})


@dataclass(frozen=True)
class WorkbenchToolResult:
    text: str
    images: Tuple[Tuple[str, str], ...] = ()
    is_error: bool = False
    produced_files: Tuple[str, ...] = ()


def fence_dir(work_dir: Optional[Path] = None) -> Path:
    """Return the directory that holds ``sitecustomize.py`` for the fence."""
    candidates: List[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "bridge" / "fence")
        candidates.append(Path(meipass) / "fence")
    here = Path(__file__).resolve().parent
    candidates.append(here / "fence")
    if work_dir is not None:
        candidates.append(Path(work_dir) / "_fence")
    for candidate in candidates:
        if (candidate / "sitecustomize.py").is_file():
            return candidate
    raise FileNotFoundError("Passport fence sitecustomize.py was not found")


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
    """Return the interpreter used to run fenced task scripts."""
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


def _load_rgb(path: Union[str, Path]):
    from PIL import Image

    image = Image.open(path)
    image.load()
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.split()[3])
        return background
    return image.convert("RGB")


def _scale_to_edge(image, max_edge: int):
    width, height = image.size
    longest = max(width, height)
    if longest <= max_edge or longest == 0:
        return image
    ratio = max_edge / float(longest)
    new_size = (max(1, int(width * ratio)), max(1, int(height * ratio)))
    return image.resize(new_size)


def _encode_jpeg(image, quality: int) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _contact_sheet(tiles, max_edge: int, quality: int) -> str:
    from PIL import Image, ImageDraw

    header_h = 22
    padding = 6
    cols = 2
    rows = (len(tiles) + cols - 1) // cols

    cell_w = 0
    cell_h = 0
    for _name, image in tiles:
        cell_w = max(cell_w, image.size[0])
        cell_h = max(cell_h, image.size[1])
    if cell_w == 0 or cell_h == 0:
        cell_w, cell_h = 1, 1

    sheet_w = cols * cell_w + (cols + 1) * padding
    sheet_h = rows * (cell_h + header_h) + (rows + 1) * padding
    sheet = Image.new("RGB", (sheet_w, sheet_h), (255, 255, 255))
    draw = ImageDraw.Draw(sheet)

    for index, (name, image) in enumerate(tiles):
        row = index // cols
        col = index % cols
        x = padding + col * (cell_w + padding)
        y = padding + row * (cell_h + header_h + padding)
        draw.rectangle([x, y, x + cell_w, y + header_h], fill=(230, 230, 230))
        draw.text((x + 4, y + 5), name, fill=(20, 20, 20))
        sheet.paste(image, (x, y + header_h))

    sheet = _scale_to_edge(sheet, max_edge)
    return _encode_jpeg(sheet, quality)


def pack_images_for_step(
    paths: Sequence[Union[str, Path]],
    max_images: int = MAX_RENDER_IMAGES,
    max_edge: int = 1600,
    quality: int = 82,
) -> Tuple[Tuple[str, str], ...]:
    """Pack rendered images into at most ``max_images`` JPEG tuples."""
    if max_images < 1:
        max_images = 1
    images = []
    for path in paths:
        try:
            images.append((Path(path).stem or "page", _load_rgb(path)))
        except Exception:
            continue
    if not images:
        return ()
    if len(images) <= max_images:
        result = []
        for _stem, image in images:
            scaled = _scale_to_edge(image, max_edge)
            result.append(("image/jpeg", _encode_jpeg(scaled, quality)))
        return tuple(result)

    per_sheet = 4
    sheets_needed = (len(images) + per_sheet - 1) // per_sheet
    sheets_needed = min(sheets_needed, max_images)
    per_sheet = (len(images) + sheets_needed - 1) // sheets_needed

    result = []
    for sheet_index in range(sheets_needed):
        start = sheet_index * per_sheet
        chunk = images[start : start + per_sheet]
        if not chunk:
            continue
        tiles = [(stem, image) for stem, image in chunk]
        result.append(("image/jpeg", _contact_sheet(tiles, max_edge, quality)))
    return tuple(result)


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "\u2026"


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
        script_timeout: float = SCRIPT_TIMEOUT_SECONDS,
        render_timeout: float = RENDER_TIMEOUT_SECONDS,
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
        self.script_timeout = script_timeout
        self.render_timeout = render_timeout
        self.script_consented = False
        self.render_count = 0
        self.script_count = 0
        self._running_proc = None
        self._lock = threading.Lock()
        self._started_at = time.time()

    # -- tool definitions -------------------------------------------------

    def tool_defs(self) -> List[Dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "run_script",
                    "description": (
                        "Run a Python script in a sandboxed subprocess. The script can only "
                        "read and write the working folder, read the skills folder, and touch "
                        "the active document. It cannot start other programs or use the "
                        "network. To reuse a skill script, load it with "
                        "runpy.run_path(path) inside your script instead of a subprocess. "
                        "Stop rule: once the required output is built, render it once, fix only "
                        "real defects, then reply with the output file path."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "code": {
                                "type": "string",
                                "description": "The full Python source of the script to run.",
                            },
                            "description": {
                                "type": "string",
                                "description": "A short label for what the script does.",
                            },
                        },
                        "required": ["code"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_skill",
                    "description": (
                        "Read a file from a named skill folder, for example SKILL.md or a "
                        "helper script. Use it to learn how to perform the task before you "
                        "write a script."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "skill": {
                                "type": "string",
                                "description": "The skill folder name.",
                            },
                            "file": {
                                "type": "string",
                                "description": "The file to read. Defaults to SKILL.md.",
                            },
                        },
                        "required": ["skill"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "render",
                    "description": (
                        "Render a document to one to three images so you can inspect the "
                        "result. Supports .drawio, .pptx and .xlsx. Stop rule: render once to "
                        "check your work, fix only real defects, re-render once to verify, "
                        "then finish and return the output file path."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": (
                                    "The document to render, relative to the working folder "
                                    "or the active document path."
                                ),
                            }
                        },
                        "required": ["path"],
                    },
                },
            },
        ]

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
                lines.append(
                    "Keep original sheets unchanged; put changes on new sheets. "
                    "The workbook may be open and locked in Excel, so start from the Excel "
                    "backup, which has its latest content, and save the updated workbook as "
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

    def context_message(self, goal: str) -> str:
        lines = ["Goal: %s" % goal, *self.document_lines()]
        name = self.selected_skill()
        if name:
            lines.append("Selected skill: %s (call read_skill first and follow it)" % name)
        lines.extend(self.skill_lines())

        lines.append(
            "Workbench tools: use read_skill, run_script (run skill scripts in-process "
            "via sys.argv + runpy.run_path(script, run_name='__main__') using their "
            "documented commands instead of inspecting their source code line by line), "
            "and render (renders .pptx, .xlsx, and .drawio directly to images without "
            "needing cairosvg or subprocesses)."
        )
        lines.append(
            "Fence rule: Only access the target document, the working folder, and the "
            "skills folder. Never search Documents, Desktop, or Downloads for templates."
        )
        lines.append(
            "Stop rule: Once the required output is built, call render once to visually "
            "inspect it. Fix only real defects you see, re-render once to verify the fix, "
            "then reply immediately with a short summary and the exact full path to the "
            "output file. Do not keep polishing details the user did not ask for."
        )
        return "\n".join(lines)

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

    # -- consent ----------------------------------------------------------

    def needs_script_consent(self, tool_name: str) -> bool:
        return tool_name == "run_script" and not self.script_consented

    def grant_script_consent(self) -> None:
        self.script_consented = True

    def consent_prompt(self) -> Tuple[str, str]:
        doc = self.active_doc
        name = getattr(doc, "name", "") if doc is not None else ""
        if name:
            title = "Let Passport run scripts on %s?" % name
        else:
            title = "Let Passport run scripts for this task?"
        detail = (
            "Scripts can access only this file, a temporary folder, and your skills. "
            "Office automation can reach open Office apps. Allow for this task?"
        )
        return title, detail

    # -- labels -----------------------------------------------------------

    def label(self, tool_name: str, arguments: Dict[str, Any]) -> str:
        arguments = arguments if isinstance(arguments, dict) else {}
        if tool_name == "read_skill":
            skill = arguments.get("skill") or ""
            return "Reading %s" % skill if skill else "Reading skill"
        if tool_name == "run_script":
            description = arguments.get("description")
            if isinstance(description, str) and description.strip():
                return _clip(description.strip(), 60)
            return "Running script"
        if tool_name == "render":
            path = arguments.get("path") or ""
            filename = os.path.basename(str(path)) if path else ""
            return "Rendering %s" % filename if filename else "Rendering"
        return tool_name

    # -- environment ------------------------------------------------------

    def fence_env(self) -> Dict[str, str]:
        env: Dict[str, str] = {}
        for name, value in os.environ.items():
            upper = name.upper()
            if any(part in upper for part in SENSITIVE_ENV_PARTS):
                continue
            env[name] = value
        env["PYTHONIOENCODING"] = "utf-8"
        if self.python_exe:
            py_dir = os.path.dirname(self.python_exe)
            if py_dir:
                existing_path = env.get("PATH", "")
                env["PATH"] = py_dir + (os.pathsep + existing_path if existing_path else "")
        fence = str(fence_dir(self.work_dir))
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = fence + (os.pathsep + existing if existing else "")
        env["PASSPORT_FENCE_WRITE_ROOTS"] = str(self.work_dir)
        env["PASSPORT_FENCE_READ_ROOTS"] = str(self.skills_dir)

        doc = self.active_doc
        doc_path = getattr(doc, "path", "") if doc is not None else ""
        if doc is not None and self._is_excel(doc) and doc_path:
            env["PASSPORT_FENCE_FILES"] = str(doc_path)
            env["PASSPORT_FENCE_READ_FILES"] = ""
        elif doc is not None and doc_path:
            env["PASSPORT_FENCE_FILES"] = ""
            env["PASSPORT_FENCE_READ_FILES"] = str(doc_path)
        else:
            env["PASSPORT_FENCE_FILES"] = ""
            env["PASSPORT_FENCE_READ_FILES"] = ""
        return env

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

    # -- execution --------------------------------------------------------

    def execute(self, tool_name: str, arguments: Dict[str, Any]) -> WorkbenchToolResult:
        arguments = arguments if isinstance(arguments, dict) else {}
        if tool_name == "read_skill":
            return self._execute_read_skill(arguments)
        if tool_name == "run_script":
            return self._execute_run_script(arguments)
        if tool_name == "render":
            return self._execute_render(arguments)
        return WorkbenchToolResult(
            text="Unknown workbench tool: %s" % tool_name, is_error=True
        )

    def _execute_read_skill(self, arguments: Dict[str, Any]) -> WorkbenchToolResult:
        skill = arguments.get("skill")
        filename = arguments.get("file") or "SKILL.md"
        if not isinstance(skill, str) or not skill.strip():
            return WorkbenchToolResult(text="read_skill needs a skill name", is_error=True)
        if not isinstance(filename, str) or not filename.strip():
            filename = "SKILL.md"
        skill = skill.strip()
        filename = filename.strip()
        if os.path.isabs(filename) or ".." in Path(filename).parts:
            return WorkbenchToolResult(
                text="read_skill refuses a path outside the skill folder", is_error=True
            )
        if os.path.isabs(skill) or ".." in Path(skill).parts or "/" in skill or "\\" in skill:
            return WorkbenchToolResult(
                text="read_skill refuses a path outside the skill folder", is_error=True
            )
        skill_root = (self.skills_dir / skill).resolve()
        try:
            skills_root = self.skills_dir.resolve()
        except OSError:
            skills_root = self.skills_dir
        if not self._is_within(skill_root, skills_root):
            return WorkbenchToolResult(
                text="read_skill refuses a path outside the skill folder", is_error=True
            )
        target = (skill_root / filename).resolve()
        if not self._is_within(target, skill_root):
            return WorkbenchToolResult(
                text="read_skill refuses a path outside the skill folder", is_error=True
            )
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return WorkbenchToolResult(
                text="read_skill could not read %s: %s" % (filename, exc), is_error=True
            )
        return WorkbenchToolResult(text=_clip(text, MAX_SKILL_FILE_CHARS))

    def _execute_run_script(self, arguments: Dict[str, Any]) -> WorkbenchToolResult:
        code = arguments.get("code")
        if not isinstance(code, str) or not code.strip():
            return WorkbenchToolResult(text="run_script needs code", is_error=True)
        if not self.python_exe:
            return WorkbenchToolResult(
                text="No Python interpreter is available to run scripts.", is_error=True
            )
        with self._lock:
            self.script_count += 1
            index = self.script_count
        script_path = self.work_dir / ("step%02d.py" % index)
        try:
            script_path.write_text(code, encoding="utf-8")
        except OSError as exc:
            return WorkbenchToolResult(
                text="Could not write the script: %s" % exc, is_error=True
            )

        env = self.fence_env()
        kwargs: Dict[str, Any] = {
            "cwd": str(self.work_dir),
            "env": env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "stdin": subprocess.DEVNULL,
        }
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
        try:
            proc = subprocess.Popen([self.python_exe, str(script_path)], **kwargs)
        except OSError as exc:
            return WorkbenchToolResult(
                text="Could not start Python: %s" % exc, is_error=True
            )
        with self._lock:
            self._running_proc = proc
        try:
            try:
                stdout, stderr = proc.communicate(timeout=self.script_timeout)
            except subprocess.TimeoutExpired:
                self._terminate(proc)
                return WorkbenchToolResult(
                    text="Script timed out after %.0f seconds." % self.script_timeout,
                    is_error=True,
                )
        finally:
            with self._lock:
                self._running_proc = None

        out = (stdout or b"").decode("utf-8", "replace")
        err = (stderr or b"").decode("utf-8", "replace")
        combined = out
        if err:
            combined = (combined + "\n" + err) if combined else err
        combined = _clip(combined, MAX_SCRIPT_OUTPUT_CHARS)
        is_error = proc.returncode != 0
        if is_error and not combined.strip():
            combined = "Script exited with code %s." % proc.returncode
        return WorkbenchToolResult(text=combined, is_error=is_error)

    def _execute_render(self, arguments: Dict[str, Any]) -> WorkbenchToolResult:
        raw_path = arguments.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return WorkbenchToolResult(text="render needs a path", is_error=True)
        resolved = self._resolve_render_path(raw_path.strip())
        if resolved is None:
            return WorkbenchToolResult(
                text="render refuses a path outside the working folder and the active document.",
                is_error=True,
            )
        if not resolved.is_file():
            return WorkbenchToolResult(
                text="render could not find %s" % resolved.name, is_error=True
            )

        suffix = resolved.suffix.lower()
        render_dir = self.work_dir / "_render"
        try:
            render_dir.mkdir(parents=True, exist_ok=True)
            for old in render_dir.glob("*.png"):
                try:
                    old.unlink()
                except OSError:
                    pass
        except OSError as exc:
            return WorkbenchToolResult(
                text="Could not create the render folder: %s" % exc, is_error=True
            )

        try:
            if suffix == ".drawio":
                pngs, note = self._render_drawio(resolved, render_dir)
            elif suffix in (".pptx", ".pptm", ".xlsx", ".xlsm", ".xls"):
                pngs, note = self._render_office(resolved, render_dir)
            elif suffix in (".png", ".jpg", ".jpeg"):
                pngs, note = [resolved], ""
            else:
                return WorkbenchToolResult(
                    text="render does not support %s files." % suffix, is_error=True
                )
        except Exception as exc:
            return WorkbenchToolResult(
                text="render failed: %s" % exc, is_error=True
            )

        is_excel = suffix in (".xlsx", ".xlsm", ".xls")
        if not pngs and not (is_excel and note.strip()):
            return WorkbenchToolResult(
                text=note or "render produced no images.", is_error=True
            )

        images = pack_images_for_step(pngs, max_images=MAX_RENDER_IMAGES) if pngs else ()
        self.render_count += 1
        text = note or ("Rendered %d image(s) of %s." % (len(images), resolved.name))
        text = _clip(text, MAX_RENDER_TEXT_CHARS)
        if self.render_count >= 2:
            text = (
                text
                + "\nStop check: you have inspected the rendered output. If the required "
                "checks pass, finish now and return the output file path instead of "
                "polishing further."
            )
        return WorkbenchToolResult(text=text, images=images)

    def _resolve_render_path(self, raw_path: str) -> Optional[Path]:
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = self.work_dir / candidate
        try:
            resolved = candidate.resolve()
        except OSError:
            return None
        try:
            work_root = self.work_dir.resolve()
        except OSError:
            work_root = self.work_dir
        if self._is_within(resolved, work_root):
            return resolved
        doc = self.active_doc
        doc_path = getattr(doc, "path", "") if doc is not None else ""
        if doc_path:
            try:
                if resolved == Path(doc_path).resolve():
                    return resolved
            except OSError:
                pass
        return None

    def _render_drawio(self, path: Path, render_dir: Path) -> Tuple[List[Path], str]:
        png_out = render_dir / (path.stem + ".png")
        if self.drawio_exe:
            try:
                proc = subprocess.run(
                    [
                        self.drawio_exe,
                        "-x",
                        "-f",
                        "png",
                        "-a",
                        "-o",
                        str(png_out),
                        str(path),
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=self.render_timeout,
                    creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
                )
                if png_out.is_file():
                    return [png_out], ""
                detail = (proc.stderr or b"").decode("utf-8", "replace")
                return [], "draw.io produced no image. %s" % detail
            except Exception as exc:
                return [], "draw.io failed: %s" % exc
        sibling = path.with_suffix(".png")
        if sibling.is_file():
            return [sibling], ""
        return [], "draw.io is not installed and no matching PNG exists."

    def _render_office(self, path: Path, render_dir: Path) -> Tuple[List[Path], str]:
        if not self.python_exe:
            return [], "No Python interpreter is available to render Office files."
        helper = render_dir / "_render_office.py"
        try:
            helper.write_text(_RENDER_OFFICE_SCRIPT, encoding="utf-8")
        except OSError as exc:
            return [], "Could not write the render helper: %s" % exc
        try:
            proc = subprocess.run(
                [self.python_exe, str(helper), str(path), str(render_dir)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=self.render_timeout,
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except subprocess.TimeoutExpired:
            return [], "Rendering timed out after %.0f seconds." % self.render_timeout
        except OSError as exc:
            return [], "Could not start the render helper: %s" % exc
        out = (proc.stdout or b"").decode("utf-8", "replace")
        err = (proc.stderr or b"").decode("utf-8", "replace")
        pngs: List[Path] = []
        notes: List[str] = []
        for line in out.splitlines():
            stripped = line.strip()
            if stripped.startswith("IMAGE:"):
                candidate = stripped[len("IMAGE:") :].strip()
                if candidate.lower().endswith(".png") and os.path.isfile(candidate):
                    pngs.append(Path(candidate))
            elif stripped.lower().endswith(".png") and os.path.isfile(stripped):
                pngs.append(Path(stripped))
            elif stripped:
                notes.append(stripped)
        if proc.returncode != 0 and not pngs:
            return [], err or "\n".join(notes) or "The render helper failed."
        summary = "\n".join(notes)
        if not pngs and not summary:
            return [], err or "The render helper produced no images."
        return pngs, summary

    # -- lifecycle --------------------------------------------------------

    def kill_running(self) -> None:
        with self._lock:
            proc = self._running_proc
        if proc is not None:
            self._terminate(proc)

    @staticmethod
    def _terminate(proc) -> None:
        try:
            if proc.poll() is None:
                proc.kill()
        except Exception:
            pass
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass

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
        Fenced scripts never receive write access to ``output_dir``; only this host
        step publishes the single finished file there without overwriting existing
        files.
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


_RENDER_OFFICE_SCRIPT = r'''
import os
import sys


def main():
    src = os.path.abspath(sys.argv[1])
    out_dir = os.path.abspath(sys.argv[2])
    ext = os.path.splitext(src)[1].lower()
    try:
        import win32com.client  # noqa: F401
    except Exception as exc:
        sys.stderr.write("win32com is not available: %s\n" % exc)
        return 1
    import win32com.client as win32

    if ext in (".pptx", ".pptm"):
        return render_powerpoint(win32, src, out_dir)
    return render_excel(win32, src, out_dir)


def render_powerpoint(win32, src, out_dir):
    app = win32.DispatchEx("PowerPoint.Application")
    presentation = None
    try:
        presentation = app.Presentations.Open(src, True, False, False)
        count = presentation.Slides.Count
        print("powerpoint: %d slides" % count)
        for index in range(1, count + 1):
            target = os.path.join(out_dir, "slide%02d.png" % index)
            presentation.Slides(index).Export(target, "PNG", 1333, 750)
            if os.path.isfile(target):
                print("IMAGE:" + target)
    finally:
        if presentation is not None:
            try:
                presentation.Close()
            except Exception:
                pass
        try:
            app.Quit()
        except Exception:
            pass
    return 0


def render_excel(win32, src, out_dir):
    app = win32.DispatchEx("Excel.Application")
    app.Visible = False
    app.DisplayAlerts = False
    workbook = None
    try:
        workbook = app.Workbooks.Open(src, 0, True)
        chart_num = 0
        for sheet in workbook.Worksheets:
            for co in sheet.ChartObjects():
                chart_num += 1
                safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(sheet.Name))[:20]
                target = os.path.join(out_dir, "chart%02d-%s.png" % (chart_num, safe))
                try:
                    co.Chart.Export(target)
                except Exception:
                    continue
                if os.path.isfile(target):
                    print("IMAGE:" + target)
            used = sheet.UsedRange
            rows_count = int(used.Rows.Count)
            cols_count = int(used.Columns.Count)
            pivots_count = int(sheet.PivotTables().Count)
            charts_count = int(sheet.ChartObjects().Count)
            print(
                "sheet %r: %d rows x %d cols, pivots=%d, charts=%d"
                % (sheet.Name, rows_count, cols_count, pivots_count, charts_count)
            )
            max_r = min(rows_count, 12)
            max_c = min(cols_count, 10)
            for r in range(1, max_r + 1):
                vals = [used.Cells(r, c).Text for c in range(1, max_c + 1)]
                print("  ", vals)
    finally:
        if workbook is not None:
            try:
                workbook.Close(False)
            except Exception:
                pass
        try:
            app.Quit()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''
