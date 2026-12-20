import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tempfile
import unittest
import zipfile
from pathlib import Path

from bridge.doc_preview import DocumentPreviewer, unit_diff_lines
from bridge.tests.ooxml_fixtures import build_docx, build_pptx, build_pptx_table, build_xlsx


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

    def test_table_text_is_read(self):
        path = build_pptx_table(
            self.root / "table.pptx", "Numbers", [["A", "B"], ["1", "2"]]
        )
        preview = DocumentPreviewer(
            self.root / "cache", slide_renderer=lambda p, o: None
        ).preview(str(path))
        self.assertEqual(len(preview.units), 1)
        self.assertEqual(preview.units[0].ref.title, "Numbers")
        self.assertIn("A", preview.units[0].text)
        self.assertIn("2", preview.units[0].text)

    def test_partial_cache_is_retried(self):
        path = build_pptx(self.root / "deck.pptx", [("A", ["a"]), ("B", ["b"])])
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
        previewer.preview(str(path))
        self.assertEqual(len(calls), 1)
        cache = previewer.cache_dir
        digest_dirs = [d for d in cache.iterdir() if d.is_dir()]
        self.assertEqual(len(digest_dirs), 1)
        (digest_dirs[0] / "slide-2.png").unlink()
        previewer.preview(str(path))
        self.assertEqual(len(calls), 2)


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


class CompareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.previewer = DocumentPreviewer(self.root / "cache", slide_renderer=lambda p, o: None)

    def _changes(self, comparison):
        return {change.ref.key: change for change in comparison.changes}

    def test_changed_slide_text(self):
        left = build_pptx(self.root / "a.pptx", [("Intro", ["old words"])])
        right = build_pptx(self.root / "b.pptx", [("Intro", ["new words"])])
        comparison = self.previewer.compare(str(left), str(right))
        changes = self._changes(comparison)
        self.assertEqual(changes["slide:1"].change, "changed")
        self.assertIn("old words", changes["slide:1"].before)
        self.assertIn("new words", changes["slide:1"].after)

    def test_added_slide(self):
        left = build_pptx(self.root / "a.pptx", [("One", ["a"])])
        right = build_pptx(self.root / "b.pptx", [("One", ["a"]), ("Two", ["b"])])
        comparison = self.previewer.compare(str(left), str(right))
        changes = self._changes(comparison)
        self.assertEqual(changes["slide:1"].change, "same")
        self.assertEqual(changes["slide:2"].change, "added")

    def test_changed_cell(self):
        left = build_xlsx(self.root / "a.xlsx", [("Data", [["x", 10]])])
        right = build_xlsx(self.root / "b.xlsx", [("Data", [["x", 12]])])
        comparison = self.previewer.compare(str(left), str(right))
        changes = self._changes(comparison)
        self.assertEqual(changes["sheet:1"].change, "changed")
        self.assertIn("B1: 10 -> 12", changes["sheet:1"].before)

    def test_removed_section(self):
        left = build_docx(
            self.root / "a.docx",
            [("heading", "Keep"), ("para", "text"), ("heading", "Gone"), ("para", "bye")],
        )
        right = build_docx(self.root / "b.docx", [("heading", "Keep"), ("para", "text")])
        comparison = self.previewer.compare(str(left), str(right))
        changes = self._changes(comparison)
        self.assertEqual(changes["section:1"].change, "same")
        self.assertEqual(changes["section:2"].change, "removed")

    def test_identical_files_all_same(self):
        left = build_pptx(self.root / "a.pptx", [("One", ["a"]), ("Two", ["b"])])
        right = build_pptx(self.root / "b.pptx", [("One", ["a"]), ("Two", ["b"])])
        comparison = self.previewer.compare(str(left), str(right))
        self.assertTrue(comparison.changes)
        self.assertTrue(all(change.change == "same" for change in comparison.changes))

    def test_unit_diff_lines(self):
        lines = unit_diff_lines("a\nb\nc", "a\nx\nc")
        self.assertEqual(lines[0], ("same", "a"))
        self.assertIn(("del", "b"), lines)
        self.assertIn(("add", "x"), lines)
        self.assertEqual(lines[-1], ("same", "c"))

    def test_renamed_sheet_matches_by_index(self):
        left = build_xlsx(self.root / "a.xlsx", [("Old", [["x", 1]])])
        right = build_xlsx(self.root / "b.xlsx", [("New", [["x", 2]])])
        comparison = self.previewer.compare(str(left), str(right))
        changes = self._changes(comparison)
        self.assertEqual(len(comparison.changes), 1)
        self.assertEqual(changes["sheet:1"].change, "changed")

    def test_deleted_first_sheet_is_removed_not_rematched(self):
        left = build_xlsx(self.root / "a.xlsx", [("Q1", [["a", 1]]), ("Q2", [["b", 2]])])
        right = build_xlsx(self.root / "b.xlsx", [("Q2", [["b", 2]]), ("Q3", [["c", 3]])])
        comparison = self.previewer.compare(str(left), str(right))
        by_title = {(c.ref.title, c.change) for c in comparison.changes}
        self.assertIn(("Q1", "removed"), by_title)
        self.assertIn(("Q2", "same"), by_title)
        self.assertIn(("Q3", "added"), by_title)
        self.assertEqual(len(comparison.changes), 3)

    def test_sheet_diff_capped_at_400(self):
        left_rows = [[f"{'L' * 40}{r}{c}" for c in range(15)] for r in range(50)]
        right_rows = [[f"{'R' * 40}{r}{c}" for c in range(15)] for r in range(50)]
        left = build_xlsx(self.root / "a.xlsx", [("Data", left_rows)])
        right = build_xlsx(self.root / "b.xlsx", [("Data", right_rows)])
        comparison = self.previewer.compare(str(left), str(right))
        change = comparison.changes[0]
        self.assertEqual(change.change, "changed")
        self.assertLessEqual(len(change.before), 400)
        self.assertLessEqual(len(change.after), 400)


if __name__ == "__main__":
    unittest.main()