import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tempfile
import unittest
import zipfile
from pathlib import Path

from bridge.doc_preview import DocumentPreviewer
from bridge.tests.ooxml_fixtures import build_docx, build_pptx, build_xlsx


def _png(path: Path) -> None:
    path.write_bytes(b"\x89PNG\r\n\x1a\n")


class PreviewPptxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_slide_order_and_titles(self):
        path = build_pptx(
            self.root / "deck.pptx",
            [
                ("Welcome", ["First point", "Second point"]),
                ("Agenda", ["One", "Two"]),
                ("Close", ["Thanks"]),
            ],
        )
        preview = DocumentPreviewer(self.root / "cache", slide_renderer=lambda p, o: None).preview(str(path))
        self.assertEqual(preview.kind, "pptx")
        self.assertEqual(len(preview.units), 3)
        self.assertEqual([u.ref.index for u in preview.units], [1, 2, 3])
        self.assertEqual([u.ref.title for u in preview.units], ["Welcome", "Agenda", "Close"])
        self.assertIn("First point", preview.units[0].text)
        self.assertIn("Second point", preview.units[0].text)

    def test_renderer_injected_and_cache_reuse(self):
        path = build_pptx(
            self.root / "deck.pptx",
            [("A", ["a"]), ("B", ["b"])],
        )
        calls = []

        def fake_renderer(p, out_dir):
            calls.append(p)
            out = Path(out_dir)
            out.mkdir(parents=True, exist_ok=True)
            made = []
            for index in (1, 2):
                target = out / f"slide-{index}.png"
                _png(target)
                made.append(str(target))
            return made

        previewer = DocumentPreviewer(self.root / "cache", slide_renderer=fake_renderer)
        first = previewer.preview(str(path))
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(u.image_path for u in first.units))
        second = previewer.preview(str(path))
        self.assertEqual(len(calls), 1)
        self.assertEqual([u.image_path for u in first.units], [u.image_path for u in second.units])

    def test_renderer_failure_keeps_text_units(self):
        path = build_pptx(self.root / "deck.pptx", [("Only", ["text"])])
        preview = DocumentPreviewer(
            self.root / "cache", slide_renderer=lambda p, o: None
        ).preview(str(path))
        self.assertEqual(len(preview.units), 1)
        self.assertEqual(preview.units[0].ref.title, "Only")
        self.assertIsNone(preview.units[0].image_path)


class PreviewXlsxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_sheet_grid_positions_with_gap_and_shared_strings(self):
        path = build_xlsx(
            self.root / "book.xlsx",
            [
                (
                    "Data",
                    [
                        ["Name", None, "Score"],
                        ["Ann", None, 10],
                        [None, "gap", True],
                    ],
                ),
                ("Empty", []),
            ],
        )
        preview = DocumentPreviewer(self.root / "cache").preview(str(path))
        self.assertEqual(preview.kind, "xlsx")
        self.assertEqual(len(preview.units), 2)
        sheet = preview.units[0]
        self.assertEqual(sheet.ref.title, "Data")
        self.assertEqual(sheet.rows[0], ("Name", "", "Score"))
        self.assertEqual(sheet.rows[1], ("Ann", "", "10"))
        self.assertEqual(sheet.rows[2], ("", "gap", "TRUE"))
        self.assertIn("Name", sheet.text)
        self.assertEqual(preview.units[1].ref.title, "Empty")


class PreviewDocxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_heading_sections_and_table(self):
        path = build_docx(
            self.root / "doc.docx",
            [
                ("heading", "Intro"),
                ("para", "First paragraph."),
                ("heading", "Details"),
                ("para", "Second paragraph."),
                ("table", [["A", "B"], ["1", "2"]]),
            ],
        )
        preview = DocumentPreviewer(self.root / "cache").preview(str(path))
        self.assertEqual(preview.kind, "docx")
        self.assertEqual(len(preview.units), 2)
        self.assertEqual(preview.units[0].ref.title, "Intro")
        self.assertIn("First paragraph.", preview.units[0].text)
        self.assertEqual(preview.units[1].ref.title, "Details")
        self.assertIn("Second paragraph.", preview.units[1].text)
        self.assertIn("A\tB", preview.units[1].text)

    def test_no_headings_is_one_section(self):
        path = build_docx(
            self.root / "flat.docx",
            [("para", "Only line."), ("para", "More text.")],
        )
        preview = DocumentPreviewer(self.root / "cache").preview(str(path))
        self.assertEqual(len(preview.units), 1)
        self.assertEqual(preview.units[0].ref.title, "Only line.")


class PreviewFallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_missing_file(self):
        preview = DocumentPreviewer(self.root / "cache").preview(str(self.root / "gone.pptx"))
        self.assertEqual(preview.units, ())
        self.assertIn("moved or deleted", preview.fallback)

    def test_corrupt_zip(self):
        path = self.root / "bad.xlsx"
        path.write_bytes(b"not a zip at all")
        preview = DocumentPreviewer(self.root / "cache").preview(str(path))
        self.assertEqual(preview.units, ())
        self.assertIn("couldn't be read", preview.fallback)

    def test_pdf_fallback(self):
        path = self.root / "doc.pdf"
        path.write_bytes(b"%PDF-1.4")
        preview = DocumentPreviewer(self.root / "cache").preview(str(path))
        self.assertEqual(preview.kind, "pdf")
        self.assertEqual(preview.units, ())
        self.assertIn("PDF", preview.fallback)

    def test_source_bytes_and_mtime_unchanged(self):
        path = build_pptx(self.root / "deck.pptx", [("A", ["a"])])
        before = path.read_bytes()
        before_mtime = path.stat().st_mtime
        DocumentPreviewer(self.root / "cache", slide_renderer=lambda p, o: None).preview(str(path))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(path.stat().st_mtime, before_mtime)


if __name__ == "__main__":
    unittest.main()
