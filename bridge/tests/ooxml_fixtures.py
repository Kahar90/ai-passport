"""Build tiny synthetic OOXML files for the document preview tests.

Each builder writes the minimal parts a reader needs, so the tests do not need
PowerPoint, Excel or Word installed. Only the standard library is used.
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Iterable, List, Sequence, Tuple

_XML_DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'

_NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_NS_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS_S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _write_zip(path: Path, parts: Iterable[Tuple[str, str]]) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in parts:
            archive.writestr(name, data)


def _slide_xml(title: str, body: Sequence[str]) -> str:
    def run(text: str) -> str:
        return f'<a:r><a:t>{_esc(text)}</a:t></a:r>'

    title_para = f"<a:p>{run(title)}</a:p>"
    body_paras = "".join(f"<a:p>{run(line)}</a:p>" for line in body)
    return (
        f"{_XML_DECL}"
        f'<p:sld xmlns:a="{_NS_A}" xmlns:p="{_NS_P}" xmlns:r="{_NS_R}">'
        "<p:cSld><p:spTree>"
        "<p:sp><p:nvSpPr><p:nvPr><p:ph type=\"title\"/></p:nvPr></p:nvSpPr>"
        f"<p:txBody><a:bodyPr/>{title_para}</p:txBody></p:sp>"
        "<p:sp><p:nvSpPr><p:nvPr><p:ph type=\"body\"/></p:nvPr></p:nvSpPr>"
        f"<p:txBody><a:bodyPr/>{body_paras}</p:txBody></p:sp>"
        "</p:spTree></p:cSld></p:sld>"
    )


def _esc(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def build_pptx(path, slides: Sequence[Tuple[str, Sequence[str]]]) -> Path:
    """Write a .pptx with one title+body slide per (title, body lines) pair."""
    path = Path(path)
    parts: List[Tuple[str, str]] = []
    parts.append(
        (
            "[Content_Types].xml",
            f"{_XML_DECL}"
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/ppt/presentation.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
            "</Types>",
        )
    )
    parts.append(
        (
            "_rels/.rels",
            f"{_XML_DECL}"
            f'<Relationships xmlns="{_NS_REL}">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="ppt/presentation.xml"/>'
            "</Relationships>",
        )
    )
    sld_ids = []
    pres_rels = []
    for index, (title, body) in enumerate(slides, start=1):
        sld_ids.append(
            f'<p:sldId id="{255 + index}" r:id="rId{index}"/>'
        )
        pres_rels.append(
            f'<Relationship Id="rId{index}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
            f'Target="slides/slide{index}.xml"/>'
        )
        parts.append((f"ppt/slides/slide{index}.xml", _slide_xml(title, body)))
    parts.append(
        (
            "ppt/presentation.xml",
            f"{_XML_DECL}"
            f'<p:presentation xmlns:a="{_NS_A}" xmlns:p="{_NS_P}" xmlns:r="{_NS_R}">'
            f"<p:sldIdLst>{''.join(sld_ids)}</p:sldIdLst>"
            "</p:presentation>",
        )
    )
    parts.append(
        (
            "ppt/_rels/presentation.xml.rels",
            f"{_XML_DECL}"
            f'<Relationships xmlns="{_NS_REL}">{''.join(pres_rels)}</Relationships>',
        )
    )
    _write_zip(path, parts)
    return path


def _col_letter(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _table_slide_xml(title: str, rows: Sequence[Sequence[str]]) -> str:
    def cell(text: str) -> str:
        return (
            "<a:tc><a:txBody><a:bodyPr/><a:p>"
            f"<a:r><a:t>{_esc(text)}</a:t></a:r></a:p></a:txBody></a:tc>"
        )

    table_rows = "".join(
        f"<a:tr>{''.join(cell(value) for value in row)}</a:tr>" for row in rows
    )
    return (
        f"{_XML_DECL}"
        f'<p:sld xmlns:a="{_NS_A}" xmlns:p="{_NS_P}" xmlns:r="{_NS_R}">'
        "<p:cSld><p:spTree>"
        "<p:sp><p:nvSpPr><p:nvPr><p:ph type=\"title\"/></p:nvPr></p:nvSpPr>"
        f"<p:txBody><a:bodyPr/><a:p><a:r><a:t>{_esc(title)}</a:t></a:r></a:p></p:txBody></p:sp>"
        "<p:graphicFrame><a:graphic><a:graphicData>"
        f"<a:tbl>{table_rows}</a:tbl>"
        "</a:graphicData></a:graphic></p:graphicFrame>"
        "</p:spTree></p:cSld></p:sld>"
    )


def build_pptx_table(path, title: str, rows: Sequence[Sequence[str]]) -> Path:
    """Write a one-slide .pptx whose body is a table (graphicFrame) of a:t runs."""
    path = Path(path)
    parts: List[Tuple[str, str]] = [
        (
            "[Content_Types].xml",
            f"{_XML_DECL}"
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/ppt/presentation.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>'
            "</Types>",
        ),
        (
            "_rels/.rels",
            f"{_XML_DECL}"
            f'<Relationships xmlns="{_NS_REL}">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="ppt/presentation.xml"/>'
            "</Relationships>",
        ),
        ("ppt/slides/slide1.xml", _table_slide_xml(title, rows)),
        (
            "ppt/presentation.xml",
            f"{_XML_DECL}"
            f'<p:presentation xmlns:a="{_NS_A}" xmlns:p="{_NS_P}" xmlns:r="{_NS_R}">'
            '<p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst>'
            "</p:presentation>",
        ),
        (
            "ppt/_rels/presentation.xml.rels",
            f"{_XML_DECL}"
            f'<Relationships xmlns="{_NS_REL}">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" '
            'Target="slides/slide1.xml"/>'
            "</Relationships>",
        ),
    ]
    _write_zip(path, parts)
    return path


def build_xlsx(path, sheets: Sequence[Tuple[str, Sequence[Sequence[object]]]]) -> Path:
    """Write an .xlsx. Each sheet is (name, rows); a cell of None is left empty."""
    path = Path(path)
    parts: List[Tuple[str, str]] = []
    parts.append(
        (
            "[Content_Types].xml",
            f"{_XML_DECL}"
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            "</Types>",
        )
    )
    parts.append(
        (
            "_rels/.rels",
            f"{_XML_DECL}"
            f'<Relationships xmlns="{_NS_REL}">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
    )
    shared: List[str] = []
    shared_index = {}

    def shared_for(text: str) -> int:
        if text not in shared_index:
            shared_index[text] = len(shared)
            shared.append(text)
        return shared_index[text]

    sheet_entries = []
    wb_rels = []
    for sheet_index, (name, rows) in enumerate(sheets, start=1):
        sheet_entries.append(
            f'<sheet name="{_esc(name)}" sheetId="{sheet_index}" r:id="rId{sheet_index}"/>'
        )
        wb_rels.append(
            f'<Relationship Id="rId{sheet_index}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{sheet_index}.xml"/>'
        )
        row_xml = []
        for r, row in enumerate(rows, start=1):
            cells = []
            for c, value in enumerate(row):
                if value is None:
                    continue
                ref = f"{_col_letter(c)}{r}"
                if isinstance(value, bool):
                    cells.append(f'<c r="{ref}" t="b"><v>{1 if value else 0}</v></c>')
                elif isinstance(value, (int, float)):
                    cells.append(f'<c r="{ref}"><v>{value}</v></c>')
                else:
                    idx = shared_for(str(value))
                    cells.append(f'<c r="{ref}" t="s"><v>{idx}</v></c>')
            row_xml.append(f'<row r="{r}">{"".join(cells)}</row>')
        parts.append(
            (
                f"xl/worksheets/sheet{sheet_index}.xml",
                f"{_XML_DECL}"
                f'<worksheet xmlns="{_NS_S}"><sheetData>{"".join(row_xml)}</sheetData></worksheet>',
            )
        )
    parts.append(
        (
            "xl/workbook.xml",
            f"{_XML_DECL}"
            f'<workbook xmlns="{_NS_S}" xmlns:r="{_NS_R}">'
            f"<sheets>{''.join(sheet_entries)}</sheets></workbook>",
        )
    )
    parts.append(
        (
            "xl/_rels/workbook.xml.rels",
            f"{_XML_DECL}"
            f'<Relationships xmlns="{_NS_REL}">{''.join(wb_rels)}</Relationships>',
        )
    )
    shared_xml = "".join(f"<si><t>{_esc(text)}</t></si>" for text in shared)
    parts.append(
        (
            "xl/sharedStrings.xml",
            f"{_XML_DECL}"
            f'<sst xmlns="{_NS_S}" count="{len(shared)}" uniqueCount="{len(shared)}">'
            f"{shared_xml}</sst>",
        )
    )
    _write_zip(path, parts)
    return path


def build_docx(path, blocks: Sequence[Tuple[str, object]]) -> Path:
    """Write a .docx.

    ``blocks`` is a list of ("heading", text), ("para", text) or
    ("table", rows) where rows is a list of lists of cell strings.
    """
    path = Path(path)
    body = []
    for kind, value in blocks:
        if kind == "heading":
            body.append(
                "<w:p><w:pPr><w:pStyle w:val=\"Heading1\"/></w:pPr>"
                f"<w:r><w:t>{_esc(value)}</w:t></w:r></w:p>"
            )
        elif kind == "title":
            body.append(
                "<w:p><w:pPr><w:pStyle w:val=\"Title\"/></w:pPr>"
                f"<w:r><w:t>{_esc(value)}</w:t></w:r></w:p>"
            )
        elif kind == "para":
            body.append(f"<w:p><w:r><w:t>{_esc(value)}</w:t></w:r></w:p>")
        elif kind == "table":
            rows = []
            for row in value:  # type: ignore[union-attr]
                cells = "".join(
                    f"<w:tc><w:p><w:r><w:t>{_esc(cell)}</w:t></w:r></w:p></w:tc>"
                    for cell in row
                )
                rows.append(f"<w:tr>{cells}</w:tr>")
            body.append(f"<w:tbl>{''.join(rows)}</w:tbl>")
    parts = [
        (
            "[Content_Types].xml",
            f"{_XML_DECL}"
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        ),
        (
            "_rels/.rels",
            f"{_XML_DECL}"
            f'<Relationships xmlns="{_NS_REL}">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/>'
            "</Relationships>",
        ),
        (
            "word/document.xml",
            f"{_XML_DECL}"
            f'<w:document xmlns:w="{_NS_W}"><w:body>{"".join(body)}</w:body></w:document>',
        ),
    ]
    _write_zip(path, parts)
    return path
