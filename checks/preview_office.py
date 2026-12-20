"""Preview Office files with the real renderer: python checks/preview_office.py OUT_DIR

Writes a 3-slide .pptx, a 2-sheet .xlsx and a 2-section .docx into OUT_DIR, then
previews each with the default (real PowerPoint) renderer. Prints only counts:

    pptx units=3 images=N
    xlsx units=2
    docx units=2

Exits 0 even when PowerPoint is not installed, in which case images=0.
"""

import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[1]
if str(root) not in sys.path:
    sys.path.insert(0, str(root))

from bridge.doc_preview import DocumentPreviewer
from bridge.tests.ooxml_fixtures import build_docx, build_pptx, build_xlsx


def main(argv):
    if len(argv) < 2:
        print("usage: preview_office.py OUT_DIR")
        return 2
    out_dir = Path(argv[1])
    out_dir.mkdir(parents=True, exist_ok=True)

    pptx = build_pptx(
        out_dir / "deck.pptx",
        [
            ("Welcome", ["First point", "Second point"]),
            ("Agenda", ["One", "Two"]),
            ("Close", ["Thanks"]),
        ],
    )
    xlsx = build_xlsx(
        out_dir / "book.xlsx",
        [
            ("Data", [["Name", "Score"], ["Ann", 10]]),
            ("Notes", [["Note"], ["Hi"]]),
        ],
    )
    docx = build_docx(
        out_dir / "doc.docx",
        [
            ("heading", "Intro"),
            ("para", "First paragraph."),
            ("heading", "Details"),
            ("para", "Second paragraph."),
        ],
    )

    with tempfile.TemporaryDirectory() as cache_tmp:
        previewer = DocumentPreviewer(Path(cache_tmp))
        pptx_preview = previewer.preview(str(pptx))
        xlsx_preview = previewer.preview(str(xlsx))
        docx_preview = previewer.preview(str(docx))

    images = sum(1 for unit in pptx_preview.units if unit.image_path)
    print(f"pptx units={len(pptx_preview.units)} images={images}")
    print(f"xlsx units={len(xlsx_preview.units)}")
    print(f"docx units={len(docx_preview.units)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
