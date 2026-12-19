import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from bridge.workbench import TaskWorkbench, find_script_python


class FakeDoc:
    def __init__(self, path, app="", name=None):
        self.path = str(path)
        self.app = app
        self.name = name if name is not None else os.path.basename(str(path))

    def __getattr__(self, item):
        raise AttributeError(item)


class FakeBackup:
    def __init__(self, path):
        self.path = str(path)


class FakeSkill:
    def __init__(self, name, description=""):
        self.name = name
        self.description = description


class FakeSelection:
    def __init__(self, explicit=None, default=None, available=None):
        self.explicit = explicit
        self.default = default
        self.available = available or []


_BASE = Path(os.getcwd()) / "_wb_test_tmp"


def _make_root():
    _BASE.mkdir(exist_ok=True)
    return Path(tempfile.mkdtemp(dir=str(_BASE)))


def _cleanup_root(root):
    import shutil

    shutil.rmtree(root, ignore_errors=True)


def tearDownModule():
    import shutil

    shutil.rmtree(_BASE, ignore_errors=True)


class OutputFileTests(unittest.TestCase):
    def setUp(self):
        self.root = _make_root()
        self.work = self.root / "work"
        self.skills = self.root / "skills"
        self.work.mkdir()
        self.skills.mkdir()

    def tearDown(self):
        _cleanup_root(self.root)

    def test_ignores_render_backup_and_py(self):
        bench = TaskWorkbench(work_dir=self.work, skills_dir=self.skills)
        (self.work / "_render").mkdir()
        (self.work / "_render" / "slide01.png").write_bytes(b"x")
        (self.work / "backup").mkdir()
        (self.work / "backup" / "old.xlsx").write_bytes(b"x")
        (self.work / "step01.py").write_text("print(1)", encoding="utf-8")
        time.sleep(0.05)
        real = self.work / "final.pptx"
        real.write_bytes(b"PK\x03\x04real")
        [found] = bench.finished_files("")
        self.assertEqual(found, real.resolve())

    def test_picks_mentioned_path(self):
        bench = TaskWorkbench(work_dir=self.work, skills_dir=self.skills)
        real = self.work / "result.drawio"
        real.write_text("<mxfile/>", encoding="utf-8")
        [found] = bench.finished_files("Done: %s" % real)
        self.assertEqual(found, real.resolve())

    def test_picks_the_new_file_when_the_reply_names_the_original_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = Path(tmp) / "sales.xlsx"
            original.write_bytes(b"original")
            bench = TaskWorkbench(
                work_dir=self.work, skills_dir=self.skills, active_doc=FakeDoc(original, app="excel")
            )
            made = self.work / "sales_totals.xlsx"
            made.write_bytes(b"new")
            [found] = bench.finished_files("I left %s alone and saved %s" % (original, made))
            self.assertEqual(found, made.resolve())


class ContextTests(unittest.TestCase):
    def test_the_task_is_told_about_the_document_and_skills(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            skills = Path(tmp) / "skills"
            work.mkdir()
            skills.mkdir()
            target = Path(tmp) / "Q3 sales.xlsx"
            target.write_bytes(b"PK\x03\x04")
            backup = FakeBackup(Path(tmp) / "backup.xlsx")
            doc = FakeDoc(target, app="Excel")
            selection = FakeSelection(
                explicit=FakeSkill("clean-data", "Clean the data"),
                available=[FakeSkill("clean-data", "Clean the data")],
            )
            bench = TaskWorkbench(
                work_dir=work,
                skills_dir=skills,
                active_doc=doc,
                excel_backup=backup,
                selected_skills=selection,
            )
            document = "\n".join(bench.document_lines())
            self.assertIn(str(target), document)
            self.assertIn(backup.path, document)
            self.assertIn("Keep original sheets unchanged", document)
            self.assertEqual(bench.selected_skill(), "clean-data")
            self.assertIn("- clean-data: Clean the data", bench.skill_lines())


class PublishOutputTests(unittest.TestCase):
    def setUp(self):
        self.root = _make_root()
        self.addCleanup(_cleanup_root, self.root)
        self.work = self.root / "work"
        self.results = self.root / "Documents" / "Passport"

    def _bench(self, **kwargs):
        return TaskWorkbench(
            work_dir=self.work,
            skills_dir=self.root / "skills",
            output_dir=self.results,
            **kwargs,
        )

    def _make(self, name, text="made"):
        path = self.work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_a_result_goes_to_the_results_folder_and_not_next_to_the_document(self):
        original = self.root / "mine" / "deck.pptx"
        original.parent.mkdir()
        original.write_text("original", encoding="utf-8")
        bench = self._bench(active_doc=FakeDoc(original, app="powerpoint"))
        made = self._make("deck new.pptx")
        reply, path = bench.publish_output(f"Saved {made}")
        self.assertEqual(Path(path), self.results / "deck new.pptx")
        self.assertEqual(reply, f"Saved {path}")
        self.assertEqual(os.listdir(original.parent), ["deck.pptx"])
        self.assertEqual(original.read_text(encoding="utf-8"), "original")

    def test_an_open_document_in_the_results_folder_is_not_overwritten(self):
        self.results.mkdir(parents=True)
        original = self.results / "deck.pptx"
        original.write_text("original", encoding="utf-8")
        bench = self._bench(active_doc=FakeDoc(original, app="powerpoint"))
        _, path = bench.publish_output(f"Saved {self._make('deck.pptx')}")
        self.assertEqual(Path(path).name, "deck - styled.pptx")
        self.assertEqual(original.read_text(encoding="utf-8"), "original")

    def test_an_earlier_result_is_not_overwritten(self):
        self.results.mkdir(parents=True)
        (self.results / "arch.drawio").write_text("existing", encoding="utf-8")
        _, path = self._bench().publish_output(f"Saved {self._make('arch.drawio')}")
        self.assertEqual(Path(path).name, "arch (2).drawio")

    def test_every_file_the_reply_names_is_delivered_and_the_first_is_offered(self):
        bench = self._bench()
        made = [self._make(name) for name in ("Prices (19 Dec).md", "prices.csv", "draft.txt")]
        self._make("scratch/prices.csv")
        reply, path = bench.publish_output(f"The report is {made[0]}. The data is in prices.csv.")
        self.assertEqual(Path(path), self.results / "Prices (19 Dec).md")
        self.assertEqual(sorted(os.listdir(self.results)), ["Prices (19 Dec).md", "prices.csv"])
        self.assertNotIn(str(self.work), reply)

    def test_a_document_the_reply_does_not_name_is_still_delivered(self):
        bench = self._bench()
        self._make("notes.md")
        self._make("screen.png")
        reply, path = bench.publish_output("All done.")
        self.assertEqual(Path(path), self.results / "notes.md")
        self.assertEqual(reply, "All done.")

    def test_the_tasks_own_copy_of_the_open_workbook_is_not_delivered(self):
        original = self.root / "sales.xlsx"
        original.write_text("original", encoding="utf-8")
        os.utime(original, (1, 1))
        bench = self._bench(active_doc=FakeDoc(original, app="excel"))
        self._make("sales.xlsx")
        made = self._make("sales totals.xlsx")
        _, path = bench.publish_output(f"I left sales.xlsx alone and saved {made}.")
        self.assertEqual(os.listdir(self.results), ["sales totals.xlsx"])
        self.assertEqual(Path(path).name, "sales totals.xlsx")

    def test_a_workbook_that_was_changed_in_place_is_offered_where_it_is(self):
        original = self.root / "sales.xlsx"
        bench = self._bench(active_doc=FakeDoc(original, app="excel"))
        original.write_text("changed", encoding="utf-8")
        self.assertEqual(bench.publish_output("Done."), ("Done.", str(original)))
        self.assertFalse(self.results.exists())

    def test_nothing_is_offered_when_the_task_made_no_file(self):
        self.assertEqual(self._bench().publish_output("It is 4."), ("It is 4.", None))


class ScriptPythonTests(unittest.TestCase):
    def test_without_office_libraries_the_one_from_deepseek_harness_is_used(self):
        root = _make_root()
        self.addCleanup(_cleanup_root, root)
        bundled = root / (
            "Programs/DeepSeek Harness/resources/runtime/primary-runtime/"
            "dependencies/python/python.exe"
        )
        bundled.parent.mkdir(parents=True)
        bundled.write_bytes(b"x")
        bare = root / "bare" / "python.exe"
        bare.parent.mkdir()
        bare.write_bytes(b"x")
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": str(root)}), mock.patch.object(
            sys, "frozen", True, create=True
        ), mock.patch("bridge.workbench.shutil.which", return_value=str(bare)):
            os.environ.pop("PASSPORT_PYTHON", None)
            self.assertEqual(Path(find_script_python()), bundled)
            (bare.parent / "Lib/site-packages/openpyxl").mkdir(parents=True)
            self.assertEqual(Path(find_script_python()), bare)
            for pkg in ("openpyxl", "docx", "pptx"):
                (bundled.parent / "Lib/site-packages" / pkg).mkdir(parents=True, exist_ok=True)
            self.assertEqual(Path(find_script_python()), bundled)


if __name__ == "__main__":
    unittest.main()
