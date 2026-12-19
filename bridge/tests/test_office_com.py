import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.office_com import (
    ActiveDocument,
    backup_excel_workbook,
    discover_active_document,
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

    def test_rejects_non_excel(self):
        src = self.make_file("deck.pptx")
        doc = ActiveDocument(app="powerpoint", path=str(src), name="deck.pptx")
        with self.assertRaises(ValueError):
            backup_excel_workbook(doc, self.root / "work")

    def test_rejects_missing_source(self):
        doc = ActiveDocument(app="excel", path=str(self.root / "gone.xlsx"), name="gone.xlsx")
        with self.assertRaises(FileNotFoundError):
            backup_excel_workbook(doc, self.root / "work")


if __name__ == "__main__":
    unittest.main()
