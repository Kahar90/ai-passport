import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import office_com, task_cua
from bridge.office_com import (
    ActiveDocument,
    backup_excel_workbook,
    discover_active_document,
    needs_excel_to_edit,
    results_dir,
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
    def test_results_go_to_a_passport_folder_in_documents(self):
        folder = results_dir()
        self.assertEqual(folder.name, "Passport")
        self.assertTrue(folder.is_absolute())
        self.assertTrue(folder.parent.is_dir())

    def test_a_closed_documents_folder_moves_the_results_to_the_user_folder(self):
        self.addCleanup(results_dir.cache_clear)
        for open_, same in ((True, False), (False, True)):
            results_dir.cache_clear()
            with mock.patch.object(office_com, "_can_write", return_value=open_) as tried:
                folder = results_dir()
                self.assertEqual(results_dir(), folder)
            self.assertEqual(folder.parent == Path.home(), same)
            tried.assert_called_once()
        self.assertTrue(office_com._can_write(self.root))
        self.assertFalse(office_com._can_write(self.root / "missing"))


class WindowProgramTests(unittest.TestCase):
    def test_window_program_does_not_raise_name_error(self):
        self.assertIsInstance(task_cua.window_program(0), str)


class ProbePowershellTests(unittest.TestCase):
    def test_skips_subprocess_without_office_window(self):
        with mock.patch.object(office_com.os, "name", "nt"), \
                mock.patch.object(office_com, "_office_window_present", return_value=False), \
                mock.patch.object(office_com.subprocess, "run") as run:
            self.assertIsNone(office_com._probe_powershell("excel"))
            run.assert_not_called()

    def test_uses_encoded_command_with_office_window(self):
        completed = mock.Mock(returncode=1, stdout=b"")
        with mock.patch.object(office_com.os, "name", "nt"), \
                mock.patch.object(office_com, "_office_window_present", return_value=True), \
                mock.patch.object(office_com.subprocess, "run", return_value=completed) as run:
            office_com._probe_powershell("excel")
            run.assert_called_once()
            argv = run.call_args[0][0]
            self.assertIn("-EncodedCommand", argv)
            self.assertNotIn("-Command", argv)


if __name__ == "__main__":
    unittest.main()
