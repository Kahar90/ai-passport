import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import base64
import io
import json
import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image

from bridge import workbench
from bridge.workbench import (
    MAX_RENDER_IMAGES,
    TaskWorkbench,
    WorkbenchToolResult,
    fence_dir,
    pack_images_for_step,
)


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


def _run_script(bench, code):
    return bench.execute("run_script", {"code": code})


def _script_ok(result):
    return not result.is_error


class FenceScriptTests(unittest.TestCase):
    def setUp(self):
        self.root = _make_root()
        self.work = self.root / "work"
        self.skills = self.root / "skills"
        self.work.mkdir()
        self.skills.mkdir()
        (self.skills / "demo").mkdir()
        (self.skills / "demo" / "SKILL.md").write_text("hello skill", encoding="utf-8")

    def tearDown(self):
        _cleanup_root(self.root)

    def make(self, **kwargs):
        return TaskWorkbench(work_dir=self.work, skills_dir=self.skills, **kwargs)

    def test_can_read_and_write_work_dir(self):
        bench = self.make()
        code = (
            "from pathlib import Path\n"
            "p = Path('out.txt')\n"
            "p.write_text('written', encoding='utf-8')\n"
            "print(p.read_text(encoding='utf-8'))\n"
        )
        result = _run_script(bench, code)
        self.assertTrue(_script_ok(result), result.text)
        self.assertIn("written", result.text)
        self.assertEqual((self.work / "out.txt").read_text(encoding="utf-8"), "written")

    def test_can_read_skills_but_not_write(self):
        bench = self.make()
        read_code = (
            "from pathlib import Path\n"
            "print(Path(r'%s').read_text(encoding='utf-8'))\n"
            % (self.skills / "demo" / "SKILL.md")
        )
        result = _run_script(bench, read_code)
        self.assertTrue(_script_ok(result), result.text)
        self.assertIn("hello skill", result.text)

        write_code = (
            "from pathlib import Path\n"
            "try:\n"
            "    Path(r'%s').write_text('x', encoding='utf-8')\n"
            "    print('WROTE')\n"
            "except PermissionError as e:\n"
            "    print('DENIED', str(e))\n"
            % (self.skills / "demo" / "SKILL.md")
        )
        result = _run_script(bench, write_code)
        self.assertIn("DENIED", result.text)
        self.assertNotIn("WROTE", result.text)

        delete_code = (
            "import os\n"
            "try:\n"
            "    os.remove(r'%s')\n"
            "    print('DELETED')\n"
            "except PermissionError as e:\n"
            "    print('DENIED', str(e))\n"
            % (self.skills / "demo" / "SKILL.md")
        )
        result = _run_script(bench, delete_code)
        self.assertIn("DENIED", result.text)
        self.assertNotIn("DELETED", result.text)
        self.assertTrue((self.skills / "demo" / "SKILL.md").is_file())

    def test_read_files_readonly_and_no_sibling_access(self):
        target_dir = self.root / "deck"
        target_dir.mkdir()
        target = target_dir / "slides.pptx"
        target.write_bytes(b"PK\x03\x04fake")
        sibling = target_dir / "secret.txt"
        sibling.write_text("sibling secret", encoding="utf-8")

        doc = FakeDoc(target, app="PowerPoint")
        bench = self.make(active_doc=doc)

        read_code = (
            "from pathlib import Path\n"
            "print(Path(r'%s').read_bytes()[:4])\n" % target
        )
        result = _run_script(bench, read_code)
        self.assertTrue(_script_ok(result), result.text)

        write_code = (
            "from pathlib import Path\n"
            "try:\n"
            "    Path(r'%s').write_bytes(b'x')\n"
            "    print('WROTE')\n"
            "except PermissionError:\n"
            "    print('DENIED')\n" % target
        )
        result = _run_script(bench, write_code)
        self.assertIn("DENIED", result.text)
        self.assertNotIn("WROTE", result.text)

        for snippet, marker in (
            ("import os\ntry:\n    os.listdir(r'%s')\n    print('LISTED')\nexcept PermissionError:\n    print('DENIED')\n" % target_dir, "LISTED"),
            ("import os\ntry:\n    list(os.scandir(r'%s'))\n    print('SCANNED')\nexcept PermissionError:\n    print('DENIED')\n" % target_dir, "SCANNED"),
            ("import glob\ntry:\n    glob.glob(r'%s/*')\n    print('GLOBED')\nexcept PermissionError:\n    print('DENIED')\n" % target_dir, "GLOBED"),
            ("try:\n    open(r'%s').read()\n    print('OPENED')\nexcept PermissionError:\n    print('DENIED')\n" % sibling, "OPENED"),
        ):
            result = _run_script(bench, snippet)
            self.assertIn("DENIED", result.text, snippet)
            self.assertNotIn(marker, result.text, snippet)

    def test_fence_files_readwrite_and_no_sibling_access(self):
        target_dir = self.root / "book"
        target_dir.mkdir()
        target = target_dir / "Q3 sales.xlsx"
        target.write_bytes(b"PK\x03\x04book")
        sibling = target_dir / "notes.txt"
        sibling.write_text("sibling notes", encoding="utf-8")

        doc = FakeDoc(target, app="Excel")
        bench = self.make(active_doc=doc)

        rw_code = (
            "from pathlib import Path\n"
            "p = Path(r'%s')\n"
            "data = p.read_bytes()\n"
            "p.write_bytes(data + b'!')\n"
            "print('OK', len(p.read_bytes()))\n" % target
        )
        result = _run_script(bench, rw_code)
        self.assertTrue(_script_ok(result), result.text)
        self.assertIn("OK", result.text)

        for snippet, marker in (
            ("import os\ntry:\n    os.listdir(r'%s')\n    print('LISTED')\nexcept PermissionError:\n    print('DENIED')\n" % target_dir, "LISTED"),
            ("try:\n    open(r'%s').read()\n    print('OPENED')\nexcept PermissionError:\n    print('DENIED')\n" % sibling, "OPENED"),
        ):
            result = _run_script(bench, snippet)
            self.assertIn("DENIED", result.text, snippet)
            self.assertNotIn(marker, result.text, snippet)

    def test_forbidden_operations(self):
        bench = self.make()
        cases = {
            "subprocess": "import subprocess\ntry:\n    subprocess.Popen(['cmd'])\n    print('RAN')\nexcept PermissionError:\n    print('DENIED')\n",
            "os.system": "import os\ntry:\n    os.system('echo hi')\n    print('RAN')\nexcept PermissionError:\n    print('DENIED')\n",
            "socket": "import socket\ntry:\n    s = socket.socket()\n    s.connect(('127.0.0.1', 9))\n    print('CONNECTED')\nexcept PermissionError:\n    print('DENIED')\n",
        }
        for name, code in cases.items():
            result = _run_script(bench, code)
            self.assertIn("DENIED", result.text, name)
            self.assertNotIn("RAN", result.text, name)
            self.assertNotIn("CONNECTED", result.text, name)


class FenceEnvTests(unittest.TestCase):
    def test_sensitive_env_stripped(self):
        saved = {}
        for key in ("API_KEY", "SECRET_TOKEN", "MY_PASSWORD", "HARMLESS_VALUE"):
            saved[key] = os.environ.get(key)
            os.environ[key] = "value"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                bench = TaskWorkbench(
                    work_dir=Path(tmp) / "work", skills_dir=Path(tmp) / "skills"
                )
                env = bench.fence_env()
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertNotIn("API_KEY", env)
        self.assertNotIn("SECRET_TOKEN", env)
        self.assertNotIn("MY_PASSWORD", env)
        self.assertEqual(env.get("HARMLESS_VALUE"), "value")
        self.assertEqual(env.get("PYTHONIOENCODING"), "utf-8")
        self.assertIn("PASSPORT_FENCE_WRITE_ROOTS", env)
        self.assertIn("PASSPORT_FENCE_READ_ROOTS", env)


class ReadSkillTests(unittest.TestCase):
    def setUp(self):
        self.root = _make_root()
        self.work = self.root / "work"
        self.skills = self.root / "skills"
        self.work.mkdir()
        (self.skills / "demo").mkdir(parents=True)
        (self.skills / "demo" / "SKILL.md").write_text("skill body", encoding="utf-8")
        (self.root / "secret.txt").write_text("top secret", encoding="utf-8")
        self.bench = TaskWorkbench(work_dir=self.work, skills_dir=self.skills)

    def tearDown(self):
        _cleanup_root(self.root)

    def test_reads_skill_file(self):
        result = self.bench.execute("read_skill", {"skill": "demo"})
        self.assertFalse(result.is_error)
        self.assertIn("skill body", result.text)

    def test_rejects_traversal(self):
        for args in (
            {"skill": "demo", "file": "../secret.txt"},
            {"skill": "demo", "file": str(self.root / "secret.txt")},
            {"skill": "../secret", "file": "SKILL.md"},
        ):
            result = self.bench.execute("read_skill", args)
            self.assertTrue(result.is_error, args)
            self.assertNotIn("top secret", result.text)


class RenderTests(unittest.TestCase):
    def setUp(self):
        self.root = _make_root()
        self.work = self.root / "work"
        self.skills = self.root / "skills"
        self.work.mkdir()
        self.skills.mkdir()

    def tearDown(self):
        _cleanup_root(self.root)

    def _png(self, path, color=(255, 0, 0), size=(40, 30)):
        Image.new("RGB", size, color).save(path)

    def test_render_rejects_outside_paths(self):
        bench = TaskWorkbench(work_dir=self.work, skills_dir=self.skills)
        outside = self.root / "outside.png"
        self._png(outside)
        result = bench.execute("render", {"path": str(outside)})
        self.assertTrue(result.is_error)

    def test_render_accepts_active_doc(self):
        target = self.root / "deck" / "slides.pptx"
        target.parent.mkdir()
        target.write_bytes(b"PK\x03\x04")
        doc = FakeDoc(target, app="PowerPoint")
        bench = TaskWorkbench(
            work_dir=self.work, skills_dir=self.skills, active_doc=doc
        )
        resolved = bench._resolve_render_path(str(target))
        self.assertIsNotNone(resolved)

    def test_pack_images_direct(self):
        paths = []
        for index in range(3):
            path = self.work / ("img%d.png" % index)
            self._png(path, (index * 40, 0, 0))
            paths.append(path)
        packed = pack_images_for_step(paths, max_images=3)
        self.assertEqual(len(packed), 3)
        for mime, data in packed:
            self.assertEqual(mime, "image/jpeg")
            Image.open(io.BytesIO(base64.b64decode(data)))

    def test_pack_six_into_contact_sheets(self):
        paths = []
        for index in range(6):
            path = self.work / ("slide%02d.png" % (index + 1))
            self._png(path, (index * 30, 10, 10))
            paths.append(path)
        packed = pack_images_for_step(paths, max_images=3)
        self.assertLessEqual(len(packed), 3)
        self.assertGreaterEqual(len(packed), 1)
        for mime, data in packed:
            self.assertEqual(mime, "image/jpeg")
            Image.open(io.BytesIO(base64.b64decode(data)))


class ConsentTests(unittest.TestCase):
    def test_consent_flow_and_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            skills = Path(tmp) / "skills"
            work.mkdir()
            skills.mkdir()
            target = Path(tmp) / "Q3 sales.xlsx"
            target.write_bytes(b"PK\x03\x04")
            doc = FakeDoc(target, app="Excel")
            bench = TaskWorkbench(work_dir=work, skills_dir=skills, active_doc=doc)
            self.assertTrue(bench.needs_script_consent("run_script"))
            self.assertFalse(bench.needs_script_consent("render"))
            bench.grant_script_consent()
            self.assertFalse(bench.needs_script_consent("run_script"))
            title, detail = bench.consent_prompt()
            self.assertEqual(title, "Let Passport run scripts on Q3 sales.xlsx?")
            self.assertIn("Allow for this task?", detail)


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


class StopRuleTests(unittest.TestCase):
    def test_stop_rule_after_two_renders(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            skills = Path(tmp) / "skills"
            work.mkdir()
            skills.mkdir()
            png = work / "img.png"
            Image.new("RGB", (20, 20), (0, 255, 0)).save(png)
            bench = TaskWorkbench(work_dir=work, skills_dir=skills)
            first = bench.execute("render", {"path": "img.png"})
            self.assertFalse(first.is_error)
            self.assertNotIn("Stop check", first.text)
            second = bench.execute("render", {"path": "img.png"})
            self.assertFalse(second.is_error)
            self.assertIn("Stop check", second.text)


class ContextAndToolDefTests(unittest.TestCase):
    def test_tool_defs_and_context(self):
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
            defs = bench.tool_defs()
            names = [d["function"]["name"] for d in defs]
            self.assertEqual(sorted(names), sorted(workbench.WORKBENCH_TOOLS))
            for name in names:
                self.assertRegex(name, r"^[a-z_]+$")
            context = bench.context_message("Clean the workbook")
            self.assertIn("Keep original sheets unchanged", context)
            self.assertIn("Stop rule", context)
            self.assertIn("Fence rule", context)
            self.assertIn("clean-data", context)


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
            # Fence must NOT grant write/list access to active_dir
            env = bench.fence_env()
            self.assertNotIn(str(active_dir), env["PASSPORT_FENCE_WRITE_ROOTS"])
            self.assertNotIn(str(active_dir), env["PASSPORT_FENCE_READ_ROOTS"])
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
