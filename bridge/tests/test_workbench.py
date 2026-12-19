import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tempfile
import time
import unittest
from pathlib import Path

from bridge.workbench import TaskWorkbench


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
        found = bench.best_output_file("")
        self.assertEqual(found, str(real.resolve()))

    def test_picks_mentioned_path(self):
        bench = TaskWorkbench(work_dir=self.work, skills_dir=self.skills)
        real = self.work / "result.drawio"
        real.write_text("<mxfile/>", encoding="utf-8")
        found = bench.best_output_file("Done: %s" % real)
        self.assertEqual(found, str(real.resolve()))

    def test_picks_the_new_file_when_the_reply_names_the_original_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = Path(tmp) / "sales.xlsx"
            original.write_bytes(b"original")
            bench = TaskWorkbench(
                work_dir=self.work, skills_dir=self.skills, active_doc=FakeDoc(original, app="excel")
            )
            made = self.work / "sales_totals.xlsx"
            made.write_bytes(b"new")
            found = bench.best_output_file("I left %s alone and saved %s" % (original, made))
            self.assertEqual(found, str(made.resolve()))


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
    def test_publish_copies_new_ppt_into_active_folder_without_overwriting_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_dir = Path(tmp) / "active"
            work = Path(tmp) / "work"
            skills = Path(tmp) / "skills"
            for d in (active_dir, work, skills):
                d.mkdir()
            orig = active_dir / "deck.pptx"
            orig.write_bytes(b"ORIGINAL_DECK")
            doc = FakeDoc(orig, app="powerpoint")
            bench = TaskWorkbench(work_dir=work, skills_dir=skills, active_doc=doc)
            # Script writes same filename in work_dir -> published as non-colliding styled copy
            built = work / "deck.pptx"
            built.write_bytes(b"STYLED_DECK")
            result = bench.publish_output(f"Saved {built}")
            self.assertIsNotNone(result)
            src, dst = result
            self.assertEqual(Path(dst).parent.resolve(), active_dir.resolve())
            self.assertNotEqual(Path(dst).resolve(), orig.resolve())
            self.assertEqual(Path(dst).name, "deck - styled.pptx")
            self.assertEqual(Path(dst).read_bytes(), b"STYLED_DECK")
            self.assertEqual(orig.read_bytes(), b"ORIGINAL_DECK")

    def test_publish_copies_drawio_into_output_dir_and_avoids_collisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            active_dir = Path(tmp) / "active"
            work = Path(tmp) / "work"
            skills = Path(tmp) / "skills"
            for d in (active_dir, work, skills):
                d.mkdir()
            (active_dir / "arch.drawio").write_text("existing", encoding="utf-8")
            bench = TaskWorkbench(work_dir=work, skills_dir=skills, output_dir=active_dir)
            built = work / "arch.drawio"
            built.write_text("<mxfile/>", encoding="utf-8")
            result = bench.publish_output(f"Saved {built}")
            self.assertIsNotNone(result)
            _src, dst = result
            self.assertEqual(Path(dst).name, "arch (2).drawio")
            self.assertEqual(Path(dst).read_text(encoding="utf-8"), "<mxfile/>")


if __name__ == "__main__":
    unittest.main()
