"""Render artifact versions for the Passport workspace window.

The previewer splits a document into selectable units (slides, sheets, sections,
images, text) so the user can point at one and direct an edit. It reads Office
files with the standard library only; PowerPoint is used, when available, to
export slide pictures. It never modifies, locks or saves the source file and
never prints file contents or paths.

See ``bridge/workspace_contract.py`` for the types this module returns.
"""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple
from xml.etree import ElementTree as ET

from .workspace_contract import (
    Comparison,
    Preview,
    PreviewUnit,
    UnitChange,
    UnitRef,
)

CREATE_NO_WINDOW = 0x08000000

_NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_NS_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS_S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

_KIND_BY_EXT = {
    ".pptx": "pptx",
    ".pptm": "pptx",
    ".xlsx": "xlsx",
    ".xlsm": "xlsx",
    ".docx": "docx",
    ".pdf": "pdf",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".gif": "image",
    ".bmp": "image",
    ".txt": "text",
    ".md": "text",
    ".csv": "text",
    ".json": "text",
    ".html": "text",
    ".log": "text",
}

_XLSX_MAX_ROWS = 50
_XLSX_MAX_COLS = 15
_TEXT_MAX_CHARS = 20000
_RENDER_TIMEOUT = 90.0
_DIFF_TEXT_MAX = 400
_SHEET_DIFF_MAX = 20

_PS_RENDER_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$path = $env:PASSPORT_PPTX
$out = $env:PASSPORT_OUT
$started = $false
$app = $null
try {
    try {
        $app = [Runtime.InteropServices.Marshal]::GetActiveObject('PowerPoint.Application')
    } catch {
        $app = New-Object -ComObject PowerPoint.Application
        $started = $true
    }
    $pres = $app.Presentations.Open($path, -1, 0, 0)
    try {
        $count = $pres.Slides.Count
        for ($i = 1; $i -le $count; $i++) {
            $target = Join-Path $out ("slide-{0}.png" -f $i)
            $pres.Slides($i).Export($target, "PNG", 1280, 720)
        }
    } finally {
        $pres.Close()
    }
} finally {
    if ($started -and $app -ne $null) {
        $app.Quit()
    }
}
"""


def _kind_for(path: str) -> str:
    return _KIND_BY_EXT.get(os.path.splitext(path)[1].lower(), "other")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _read_bytes(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return None


def _file_sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def render_slides_with_powerpoint(path: str, out_dir: str) -> Optional[List[str]]:
    """Export every slide to a PNG in ``out_dir`` via PowerPoint COM.

    Returns the list of PNG paths, or None when PowerPoint is missing or the
    export fails. The presentation is closed without saving; PowerPoint is
    quit only when this call started it.
    """
    if os.name != "nt":
        return None
    from .office_com import _encoded_powershell

    out = Path(out_dir)
    try:
        out.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    env = dict(os.environ, PASSPORT_PPTX=str(path), PASSPORT_OUT=str(out))
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand",
             _encoded_powershell(_PS_RENDER_SCRIPT)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_RENDER_TIMEOUT,
            creationflags=CREATE_NO_WINDOW,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    images: List[str] = []
    for entry in sorted(out.glob("slide-*.png")):
        images.append(str(entry))
    return images or None


def _parse_rels(data: bytes) -> Dict[str, str]:
    """Map relationship id -> target for a .rels part."""
    mapping: Dict[str, str] = {}
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return mapping
    for rel in root:
        if _local(rel.tag) != "Relationship":
            continue
        rid = rel.get("Id")
        target = rel.get("Target")
        if rid and target:
            mapping[rid] = target
    return mapping


def _resolve(base_dir: str, target: str) -> str:
    if target.startswith("/"):
        return target.lstrip("/")
    parts = (base_dir.rstrip("/") + "/" + target).split("/")
    stack: List[str] = []
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            if stack:
                stack.pop()
            continue
        stack.append(part)
    return "/".join(stack)


class DocumentPreviewer:
    def __init__(
        self,
        cache_dir: Path,
        *,
        slide_renderer: Optional[Callable[[str, str], Optional[List[str]]]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self._slide_renderer = slide_renderer or render_slides_with_powerpoint
        self._clock = clock

    # -- public -----------------------------------------------------------

    def preview(self, path: str, *, max_units: int = 60) -> Preview:
        kind = _kind_for(path)
        try:
            if not os.path.isfile(path):
                return Preview(path=path, kind=kind,
                               fallback="This file was moved or deleted.")
        except (OSError, ValueError):
            return Preview(path=path, kind=kind,
                           fallback="This file was moved or deleted.")
        data = _read_bytes(path)
        if data is None:
            return Preview(path=path, kind=kind,
                           fallback="This file couldn't be read.")
        try:
            if kind == "pptx":
                return self._preview_pptx(path, data, max_units)
            if kind == "xlsx":
                return self._preview_xlsx(path, data, max_units)
            if kind == "docx":
                return self._preview_docx(path, data, max_units)
            if kind == "image":
                return self._preview_image(path)
            if kind == "text":
                return self._preview_text(path, data)
            if kind == "pdf":
                return Preview(
                    path=path, kind=kind,
                    fallback="Preview isn't available for PDF files here. "
                             "Open it in your PDF app.",
                )
            return Preview(
                path=path, kind=kind,
                fallback="Preview isn't available for this file here. "
                         "Open it in its app.",
            )
        except (zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, OSError,
                NotImplementedError):
            return Preview(path=path, kind=kind,
                           fallback="This file couldn't be read.")

    # -- pptx -------------------------------------------------------------

    def _slide_order(self, archive: zipfile.ZipFile) -> List[str]:
        pres = ET.fromstring(archive.read("ppt/presentation.xml"))
        rels = _parse_rels(archive.read("ppt/_rels/presentation.xml.rels"))
        order: List[str] = []
        for node in pres.iter():
            if _local(node.tag) != "sldId":
                continue
            rid = node.get(f"{{{_NS_R}}}id")
            if not rid or rid not in rels:
                continue
            order.append(_resolve("ppt", rels[rid]))
        return order

    def _slide_text(self, archive: zipfile.ZipFile, part: str) -> Tuple[str, str]:
        root = ET.fromstring(archive.read(part))
        title = ""
        paragraphs: List[str] = []
        for shape in root.iter():
            tag = _local(shape.tag)
            if tag not in ("sp", "graphicFrame", "pic", "cxnSp"):
                continue
            is_title = False
            for ph in shape.iter():
                if _local(ph.tag) == "ph" and (ph.get("type") or "") in ("title", "ctrTitle"):
                    is_title = True
                    break
            for para in shape.iter():
                if _local(para.tag) != "p":
                    continue
                runs = [node.text or "" for node in para.iter() if _local(node.tag) == "t"]
                line = "".join(runs).strip()
                if not line:
                    continue
                paragraphs.append(line)
                if is_title and not title:
                    title = line
        if not title and paragraphs:
            title = paragraphs[0]
        return title, "\n".join(paragraphs)

    def _preview_pptx(self, path: str, data: bytes, max_units: int) -> Preview:
        with zipfile.ZipFile(_BytesReader(data)) as archive:
            order = self._slide_order(archive)
            units: List[PreviewUnit] = []
            truncated = False
            for index, part in enumerate(order, start=1):
                if len(units) >= max_units:
                    truncated = True
                    break
                title, text = self._slide_text(archive, part)
                units.append(PreviewUnit(UnitRef("slide", index, title), text))
        if units:
            images = self._slide_images(path, data, len(units))
            if images:
                updated: List[PreviewUnit] = []
                for unit in units:
                    image = images.get(unit.ref.index)
                    if image:
                        updated.append(PreviewUnit(unit.ref, unit.text, image_path=image))
                    else:
                        updated.append(unit)
                units = updated
        return Preview(path=path, kind="pptx", units=tuple(units), truncated=truncated)

    def _slide_images(self, path: str, data: bytes, count: int) -> Dict[int, str]:
        digest = _file_sha(data)[:16]
        cache = self.cache_dir / digest
        try:
            cache.mkdir(parents=True, exist_ok=True)
        except OSError:
            return {}
        existing = self._cached_images(cache, count)
        if len(existing) == count:
            return existing
        try:
            produced = self._slide_renderer(path, str(cache))
        except Exception:
            return {}
        if not produced:
            return {}
        mapping: Dict[int, str] = {}
        for image in produced:
            name = os.path.basename(str(image))
            match = re.match(r"slide-(\d+)\.png$", name)
            if not match:
                continue
            index = int(match.group(1))
            if 1 <= index <= count and os.path.isfile(str(image)):
                mapping[index] = str(image)
        return mapping

    def _cached_images(self, cache: Path, count: int) -> Dict[int, str]:
        mapping: Dict[int, str] = {}
        for index in range(1, count + 1):
            candidate = cache / f"slide-{index}.png"
            if candidate.is_file():
                mapping[index] = str(candidate)
        return mapping

    # -- xlsx -------------------------------------------------------------

    def _sheet_order(self, archive: zipfile.ZipFile) -> List[Tuple[str, str]]:
        wb = ET.fromstring(archive.read("xl/workbook.xml"))
        rels = _parse_rels(archive.read("xl/_rels/workbook.xml.rels"))
        order: List[Tuple[str, str]] = []
        for node in wb.iter():
            if _local(node.tag) != "sheet":
                continue
            name = node.get("name") or ""
            rid = node.get(f"{{{_NS_R}}}id")
            if not rid or rid not in rels:
                continue
            order.append((name, _resolve("xl", rels[rid])))
        return order

    def _shared_strings(self, archive: zipfile.ZipFile) -> List[str]:
        try:
            data = archive.read("xl/sharedStrings.xml")
        except KeyError:
            return []
        root = ET.fromstring(data)
        strings: List[str] = []
        for si in root:
            if _local(si.tag) != "si":
                continue
            pieces = [node.text or "" for node in si.iter() if _local(node.tag) == "t"]
            strings.append("".join(pieces))
        return strings

    def _col_index(self, ref: str) -> Optional[int]:
        letters = ""
        for char in ref:
            if char.isalpha():
                letters += char
            else:
                break
        if not letters:
            return None
        index = 0
        for char in letters.upper():
            index = index * 26 + (ord(char) - 64)
        return index - 1

    def _row_index(self, ref: str) -> Optional[int]:
        digits = re.sub(r"[^0-9]", "", ref)
        if not digits:
            return None
        return int(digits) - 1

    def _preview_xlsx(self, path: str, data: bytes, max_units: int) -> Preview:
        with zipfile.ZipFile(_BytesReader(data)) as archive:
            shared = self._shared_strings(archive)
            order = self._sheet_order(archive)
            units: List[PreviewUnit] = []
            truncated = False
            for index, (name, part) in enumerate(order, start=1):
                if len(units) >= max_units:
                    truncated = True
                    break
                rows, cut = self._sheet_grid(archive, part, shared)
                truncated = truncated or cut
                text = "\n".join(
                    "\t".join(cell for cell in row if cell) for row in rows
                    if any(row)
                )
                units.append(PreviewUnit(UnitRef("sheet", index, name), text, rows=tuple(rows)))
        return Preview(path=path, kind="xlsx", units=tuple(units), truncated=truncated)

    def _sheet_grid(
        self, archive: zipfile.ZipFile, part: str, shared: Sequence[str]
    ) -> Tuple[List[Tuple[str, ...]], bool]:
        root = ET.fromstring(archive.read(part))
        raw: Dict[Tuple[int, int], str] = {}
        max_row = -1
        max_col = -1
        cut = False
        for cell in root.iter():
            if _local(cell.tag) != "c":
                continue
            ref = cell.get("r") or ""
            col = self._col_index(ref)
            row = self._row_index(ref)
            if col is None or row is None:
                continue
            if row >= _XLSX_MAX_ROWS or col >= _XLSX_MAX_COLS:
                if self._cell_value(cell, shared):
                    cut = True
                continue
            value = self._cell_value(cell, shared)
            if value:
                raw[(row, col)] = value
            max_row = max(max_row, row)
            max_col = max(max_col, col)
        height = min(max_row + 1, _XLSX_MAX_ROWS) if max_row >= 0 else 0
        width = min(max_col + 1, _XLSX_MAX_COLS) if max_col >= 0 else 0
        grid: List[Tuple[str, ...]] = []
        for r in range(height):
            grid.append(tuple(raw.get((r, c), "") for c in range(width)))
        return grid, cut

    def _cell_value(self, cell: ET.Element, shared: Sequence[str]) -> str:
        cell_type = cell.get("t") or ""
        value_node = None
        inline_node = None
        for node in cell:
            tag = _local(node.tag)
            if tag == "v":
                value_node = node
            elif tag == "is":
                inline_node = node
        if cell_type == "s":
            if value_node is None or value_node.text is None:
                return ""
            try:
                idx = int(value_node.text)
            except ValueError:
                return ""
            if 0 <= idx < len(shared):
                return shared[idx]
            return ""
        if cell_type == "inlineStr":
            if inline_node is None:
                return ""
            return "".join(n.text or "" for n in inline_node.iter() if _local(n.tag) == "t")
        if cell_type == "b":
            if value_node is None or value_node.text is None:
                return ""
            return "TRUE" if value_node.text.strip() == "1" else "FALSE"
        if value_node is not None and value_node.text is not None:
            return value_node.text
        return ""

    # -- docx -------------------------------------------------------------

    def _preview_docx(self, path: str, data: bytes, max_units: int) -> Preview:
        with zipfile.ZipFile(_BytesReader(data)) as archive:
            root = ET.fromstring(archive.read("word/document.xml"))
        body = None
        for node in root:
            if _local(node.tag) == "body":
                body = node
                break
        if body is None:
            return Preview(path=path, kind="docx", units=())
        sections: List[Tuple[str, List[str]]] = []
        current_title: Optional[str] = None
        current_lines: List[str] = []
        first_line = ""

        def flush() -> None:
            if current_title is not None or current_lines:
                sections.append((current_title or "", list(current_lines)))

        for child in body:
            tag = _local(child.tag)
            if tag == "p":
                style = self._para_style(child)
                text = self._para_text(child)
                if not first_line and text:
                    first_line = text
                if style.startswith("Heading") or style == "Title":
                    flush()
                    current_title = text
                    current_lines = []
                else:
                    if text:
                        current_lines.append(text)
            elif tag == "tbl":
                for line in self._table_lines(child):
                    current_lines.append(line)
        flush()
        if not sections:
            sections = [("", [])]
        if sections[0][0] == "" and first_line:
            sections[0] = (first_line, sections[0][1])
        units: List[PreviewUnit] = []
        truncated = False
        for index, (title, lines) in enumerate(sections, start=1):
            if len(units) >= max_units:
                truncated = True
                break
            units.append(PreviewUnit(UnitRef("section", index, title), "\n".join(lines)))
        return Preview(path=path, kind="docx", units=tuple(units), truncated=truncated)

    def _para_style(self, para: ET.Element) -> str:
        for node in para.iter():
            if _local(node.tag) == "pStyle":
                return node.get(f"{{{_NS_W}}}val") or ""
        return ""

    def _para_text(self, para: ET.Element) -> str:
        return "".join(node.text or "" for node in para.iter() if _local(node.tag) == "t").strip()

    def _table_lines(self, table: ET.Element) -> List[str]:
        lines: List[str] = []
        for row in table:
            if _local(row.tag) != "tr":
                continue
            cells: List[str] = []
            for cell in row:
                if _local(cell.tag) != "tc":
                    continue
                text = "".join(
                    node.text or "" for node in cell.iter() if _local(node.tag) == "t"
                ).strip()
                cells.append(text)
            lines.append("\t".join(cells))
        return lines

    # -- image / text -----------------------------------------------------

    def _preview_image(self, path: str) -> Preview:
        name = os.path.basename(path)
        unit = PreviewUnit(UnitRef("image", 1, name), image_path=path)
        return Preview(path=path, kind="image", units=(unit,))

    def _preview_text(self, path: str, data: bytes) -> Preview:
        text = data.decode("utf-8", "replace")
        truncated = len(text) > _TEXT_MAX_CHARS
        if truncated:
            text = text[:_TEXT_MAX_CHARS]
        unit = PreviewUnit(UnitRef("text", 1, os.path.basename(path)), text)
        return Preview(path=path, kind="text", units=(unit,), truncated=truncated)

    # -- compare ----------------------------------------------------------

    def compare(self, left_path: str, right_path: str) -> Comparison:
        left = self.preview(left_path)
        right = self.preview(right_path)
        changes = self._compare_units(left, right)
        return Comparison(left=left, right=right, changes=tuple(changes))

    def _compare_units(self, left: Preview, right: Preview) -> List[UnitChange]:
        left_units = list(left.units)
        right_units = list(right.units)
        changes: List[UnitChange] = []
        if left.kind == "xlsx" and right.kind == "xlsx":
            return self._compare_sheets(left_units, right_units)
        right_by_key = {unit.ref.key: unit for unit in right_units}
        left_keys = set()
        for unit in left_units:
            left_keys.add(unit.ref.key)
            other = right_by_key.get(unit.ref.key)
            if other is None:
                changes.append(UnitChange(
                    unit.ref, "removed", _short(unit.text), ""))
            elif _unit_text(unit) == _unit_text(other):
                changes.append(UnitChange(
                    unit.ref, "same", _short(unit.text), _short(other.text)))
            else:
                changes.append(UnitChange(
                    unit.ref, "changed", _short(unit.text), _short(other.text)))
        for unit in right_units:
            if unit.ref.key not in left_keys:
                changes.append(UnitChange(
                    unit.ref, "added", "", _short(unit.text)))
        return changes

    def _compare_sheets(
        self, left_units: Sequence[PreviewUnit], right_units: Sequence[PreviewUnit]
    ) -> List[UnitChange]:
        changes: List[UnitChange] = []
        right_by_name = {unit.ref.title: unit for unit in right_units}
        right_by_index = {unit.ref.index: unit for unit in right_units}
        matched_right = set()
        left_names = {unit.ref.title for unit in left_units}
        for unit in left_units:
            other = right_by_name.get(unit.ref.title)
            if other is None:
                candidate = right_by_index.get(unit.ref.index)
                if (
                    candidate is not None
                    and candidate.ref.title not in left_names
                    and id(candidate) not in matched_right
                ):
                    other = candidate
            if other is None:
                changes.append(UnitChange(
                    unit.ref, "removed", _short(unit.text), ""))
                continue
            matched_right.add(id(other))
            if unit.rows == other.rows:
                changes.append(UnitChange(
                    unit.ref, "same", _short(unit.text), _short(other.text)))
            else:
                changes.append(UnitChange(
                    unit.ref, "changed",
                    _short(_sheet_diff(unit.rows, other.rows)),
                    _short(_sheet_diff(other.rows, unit.rows))))
        for unit in right_units:
            if id(unit) in matched_right:
                continue
            changes.append(UnitChange(
                unit.ref, "added", "", _short(unit.text)))
        return changes


def _unit_text(unit: PreviewUnit) -> str:
    return unit.text


def _short(text: str) -> str:
    if len(text) <= _DIFF_TEXT_MAX:
        return text
    return text[:_DIFF_TEXT_MAX]


def _col_letter(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _sheet_diff(primary: Sequence[Sequence[str]], other: Sequence[Sequence[str]]) -> str:
    """List cells that differ from ``other`` as 'B3: 10 -> 12', up to the cap."""
    lines: List[str] = []
    rows = max(len(primary), len(other))
    for r in range(rows):
        left_row = primary[r] if r < len(primary) else ()
        right_row = other[r] if r < len(other) else ()
        cols = max(len(left_row), len(right_row))
        for c in range(cols):
            before = left_row[c] if c < len(left_row) else ""
            after = right_row[c] if c < len(right_row) else ""
            if before == after:
                continue
            ref = f"{_col_letter(c)}{r + 1}"
            lines.append(f"{ref}: {before} -> {after}")
            if len(lines) >= _SHEET_DIFF_MAX:
                return "\n".join(lines)
    return "\n".join(lines)


def unit_diff_lines(before: str, after: str) -> List[Tuple[str, str]]:
    """Return ('same'|'add'|'del', line) pairs so the window can color a diff."""
    before_lines = before.splitlines()
    after_lines = after.splitlines()
    matcher = difflib.SequenceMatcher(a=before_lines, b=after_lines)
    result: List[Tuple[str, str]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for line in before_lines[i1:i2]:
                result.append(("same", line))
        elif tag == "delete":
            for line in before_lines[i1:i2]:
                result.append(("del", line))
        elif tag == "insert":
            for line in after_lines[j1:j2]:
                result.append(("add", line))
        elif tag == "replace":
            for line in before_lines[i1:i2]:
                result.append(("del", line))
            for line in after_lines[j1:j2]:
                result.append(("add", line))
    return result


class _BytesReader:
    """Minimal file-like wrapper so zipfile can read from bytes."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk = self._data[self._pos:]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            self._pos = offset
        elif whence == 1:
            self._pos += offset
        elif whence == 2:
            self._pos = len(self._data) + offset
        return self._pos

    def tell(self) -> int:
        return self._pos

    def seekable(self) -> bool:
        return True
