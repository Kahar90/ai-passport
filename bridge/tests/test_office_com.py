import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.office_com import (
    ActiveDocument,
    backup_excel_workbook,
    discover_active_document,
    discover_active_explorer_dir,
    needs_excel_to_edit,
    resolve_output_dir,
)


class TempDirMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def make_file(self, name, data=b"data"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path


class DiscoverOrderingTests(TempDirMixin, unittest.TestCase):
    def test_excel_foreground_probes_excel_first(self):
        excel = self.make_file("book.xlsx")
        calls = []

        def probe(app):
            calls.append(app)
            return str(excel) if app == "excel" else None

        doc = discover_active_document("EXCEL.EXE", com_probe=probe)
        self.assertEqual(calls[0], "excel")
        self.assertEqual(doc.app, "excel")
        self.assertEqual(doc.name, "book.xlsx")

    def test_powerpoint_foreground_probes_powerpoint_first(self):
        ppt = self.make_file("deck.pptx")
        calls = []

        def probe(app):
            calls.append(app)
            return str(ppt) if app == "powerpoint" else None

        doc = discover_active_document("POWERPNT.EXE", com_probe=probe)
        self.assertEqual(calls[0], "powerpoint")
        self.assertEqual(doc.app, "powerpoint")

    def test_unrelated_foreground_probes_powerpoint_first(self):
        calls = []

        def probe(app):
            calls.append(app)
            return None

        discover_active_document("notepad.exe", com_probe=probe)
        self.assertEqual(calls, ["powerpoint", "excel"])

    def test_falls_through_to_second_app(self):
        excel = self.make_file("book.xlsx")

        def probe(app):
            return str(excel) if app == "excel" else None

        doc = discover_active_document("POWERPNT.EXE", com_probe=probe)
        self.assertEqual(doc.app, "excel")


class DiscoverValidationTests(TempDirMixin, unittest.TestCase):
    def test_nonexistent_file_rejected(self):
        missing = str(self.root / "nope.xlsx")
        doc = discover_active_document(com_probe=lambda app: missing if app == "excel" else None)
        self.assertIsNone(doc)

    def test_unsaved_name_without_path_rejected(self):
        doc = discover_active_document(com_probe=lambda app: "Book1" if app == "excel" else None)
        self.assertIsNone(doc)

    def test_wrong_extension_for_app(self):
        ppt = self.make_file("deck.pptx")
        doc = discover_active_document(com_probe=lambda app: str(ppt) if app == "excel" else None)
        self.assertIsNone(doc)

    def test_probe_exception_returns_none(self):
        def probe(app):
            raise RuntimeError("boom")

        self.assertIsNone(discover_active_document(com_probe=probe))

    def test_empty_string_rejected(self):
        self.assertIsNone(discover_active_document(com_probe=lambda app: ""))

    def test_none_rejected(self):
        self.assertIsNone(discover_active_document(com_probe=lambda app: None))


class BackupTests(TempDirMixin, unittest.TestCase):
    def test_creates_byte_identical_backup(self):
        src = self.make_file("report.xlsx", b"hello bytes")
        doc = ActiveDocument(app="excel", path=str(src), name="report.xlsx")
        backup = backup_excel_workbook(doc, self.root / "work", timestamp="20260101-120000")
        expected = self.root / "work" / "backup" / "report - backup 20260101-120000.xlsx"
        self.assertEqual(backup.backup_path, str(expected))
        self.assertEqual(backup.source, str(src))
        self.assertTrue(expected.is_file())
        self.assertEqual(expected.read_bytes(), b"hello bytes")

    def test_workbooks_openpyxl_would_damage_are_edited_in_excel(self):
        def book(name, parts):
            path = self.root / name
            with zipfile.ZipFile(path, "w") as out:
                for part, body in parts.items():
                    out.writestr(part, body)
            return path

        chart = b"<xdr:wsDr><xdr:graphicFrame/><xdr:spPr/></xdr:wsDr>"
        shape = b"<xdr:wsDr><xdr:sp macro=''/></xdr:wsDr>"
        cases = (
            (book("plain.xlsx", {"xl/workbook.xml": b"<x/>"}), False),
            (book("chart.xlsx", {"xl/drawings/drawing1.xml": chart}), False),
            (book("shape.xlsx", {"xl/drawings/drawing1.xml": shape}), True),
            (book("macro.xlsm", {"xl/vbaProject.bin": b"x"}), True),
            (self.make_file("old.xls", b"not a zip"), True),
        )
        for path, expected in cases:
            with self.subTest(path.name):
                self.assertEqual(needs_excel_to_edit(path), expected)

    def test_unsaved_edits_are_in_the_copy_and_the_file_stays_as_it_was(self):
        src = self.make_file("report.xlsx", b"on disk")
        doc = ActiveDocument(app="excel", path=str(src), name="report.xlsx")

        def copy_unsaved(source, target):
            self.assertEqual(source, str(src))
            target.write_bytes(b"with edits")
            return True

        backup = backup_excel_workbook(doc, self.root / "work", copy_unsaved=copy_unsaved)
        self.assertEqual(Path(backup.backup_path).read_bytes(), b"with edits")
        self.assertEqual(src.read_bytes(), b"on disk")

    def test_rejects_non_excel(self):
        src = self.make_file("deck.pptx")
        doc = ActiveDocument(app="powerpoint", path=str(src), name="deck.pptx")
        with self.assertRaises(ValueError):
            backup_excel_workbook(doc, self.root / "work")

    def test_rejects_missing_source(self):
        doc = ActiveDocument(app="excel", path=str(self.root / "gone.xlsx"), name="gone.xlsx")
        with self.assertRaises(FileNotFoundError):
            backup_excel_workbook(doc, self.root / "work")


class ActiveExplorerAndOutputDirTests(TempDirMixin, unittest.TestCase):
    def test_discover_active_explorer_prefers_topmost_window_and_matching_tab(self):
        folder_a = self.root / "ProjectA"
        folder_b = self.root / "Passport-Office-Test"
        folder_c = self.root / "Other"
        for d in (folder_a, folder_b, folder_c):
            d.mkdir()

        entries = [
            (10, str(folder_a)),
            (10, str(folder_b)),
            (20, str(folder_c)),
        ]
        visible = {
            99: (500, "Notepad"),
            10: (1000, "Passport-Office-Test - File Explorer"),
            20: (1000, "Other - File Explorer"),
        }
        found = discover_active_explorer_dir(
            shell_probe=lambda: entries,
            top_windows_fn=lambda: visible,
        )
        self.assertEqual(found, str(folder_b.resolve()))

    def test_resolve_output_dir_prefers_active_doc_then_explorer_then_fallback(self):
        doc_dir = self.root / "docs"
        exp_dir = self.root / "explorer"
        fb_dir = self.root / "fallback"
        doc_dir.mkdir()
        exp_dir.mkdir()
        doc_file = doc_dir / "deck.pptx"
        doc_file.write_bytes(b"pptx")
        doc = ActiveDocument(app="powerpoint", path=str(doc_file), name="deck.pptx")

        self.assertEqual(
            resolve_output_dir(active_doc=doc, explorer_dir=str(exp_dir), fallback_dir=fb_dir),
            doc_dir,
        )
        self.assertEqual(
            resolve_output_dir(active_doc=None, explorer_dir=str(exp_dir), fallback_dir=fb_dir),
            exp_dir.resolve(),
        )
        self.assertEqual(
            resolve_output_dir(active_doc=None, explorer_dir=None, fallback_dir=fb_dir),
            fb_dir,
        )


if __name__ == "__main__":
    unittest.main()
