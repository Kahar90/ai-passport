import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import cells, dsh_engine, sums
from bridge.ask import makes_file, reads_cells


class CellsTest(unittest.TestCase):
    def test_long_range_goes_along_as_a_sample_and_still_adds_up(self):
        rows = [f"2026-11-01\t{('EC2', 'S3')[i % 2]}\titem {i}\t{i}" for i in range(9000)]
        whole = "\n".join(["Date\tService\tNote\tCost", *rows])
        sent = cells.Cells("Sheet1!A:D", whole).sent
        self.assertLess(len(sent), 5000)
        self.assertIn("9,000 rows", sent)
        self.assertIn("All values of Service, with how many rows have each: EC2 (4,500), S3 (4,500)", sent)
        self.assertNotIn("All values of Note", sent)
        self.assertEqual(sums.settle("[[sum(Cost; Service=S3)]]", whole), "20,250,000")

    def test_short_range_goes_along_whole(self):
        self.assertEqual(cells.Cells("A1:B2", "a\tb\n1\t2").sent, "a\tb\n1\t2")

    def test_other_windows_are_not_read(self):
        with mock.patch("subprocess.run") as run:
            self.assertIsNone(cells.start_reading(0))
            self.assertIsNone(cells.read_cells(0))
        run.assert_not_called()


class WordsTest(unittest.TestCase):
    def test_words_that_ask_for_a_file(self):
        for words in (
            "Turn this into slides", "Make a 5-slide deck from this for the CIO", "Put this in a Word document",
            "Create a BOQ workbook from these", "Draw an architecture diagram of this", "Please save this as a PDF",
            "Buatkan presentasi dari ini", "Export this to an Excel file",
        ):
            self.assertTrue(makes_file(words), words)
        for words in (
            "Make this a short slide title", "Make this fit on a PowerPoint slide", "Write an Excel formula for this",
            "What does this diagram show?", "Summarize the deck", "Make this more formal", "Create a table from this",
            "Write a presentation outline", "Translate this document",
        ):
            self.assertFalse(makes_file(words), words)

    def test_words_that_need_the_cell_values(self):
        for words in ("What is the total per service?", "Which rows look wrong?", "Create a summary of these costs", "Berapa totalnya?"):
            self.assertTrue(reads_cells(words, True), words)
        for words in ("Sort these by cost", "Please highlight costs above 300", "What does this chart show?", "Hapus baris ganda"):
            self.assertFalse(reads_cells(words, True), words)
        self.assertTrue(reads_cells("Sort these by cost", False))


class MaterialTest(unittest.TestCase):
    def test_material_is_kept_for_a_day(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(dsh_engine, "dsh_workspace", return_value=Path(folder)):
            first = dsh_engine.save_material("a\tb\n1\t2")
            self.assertEqual((first.suffix, first.read_text(encoding="utf-8")), (".tsv", "a\tb\n1\t2"))
            os.utime(first, (1, 1))
            second = dsh_engine.save_material("words", "answer")
            self.assertEqual(list(second.parent.iterdir()), [second])


if __name__ == "__main__":
    unittest.main()
