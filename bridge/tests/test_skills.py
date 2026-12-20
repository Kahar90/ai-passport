import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.skills import (
    DEFAULT_APP_SKILLS,
    MAX_ARCHIVE_BYTES,
    MAX_ARCHIVE_FILES,
    SkillImportError,
    SkillInfo,
    import_skill_archive,
    infer_target_app,
    list_skills,
    parse_frontmatter,
    read_skill_file,
    resolve_skills,
    sanitize_skill_name,
    share_with_tasks,
)


def write_zip(path, entries):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)


SKILL_MD = """---
name: my-skill
description: A helpful skill
---

# My Skill
"""


class TempDirMixin:
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)


class ParseFrontmatterTests(unittest.TestCase):
    def test_parses_name_and_description(self):
        name, desc = parse_frontmatter(SKILL_MD)
        self.assertEqual(name, "my-skill")
        self.assertEqual(desc, "A helpful skill")

    def test_strips_quotes(self):
        text = '---\nname: "quoted"\ndescription: \'single\'\n---\n'
        self.assertEqual(parse_frontmatter(text), ("quoted", "single"))

    def test_no_frontmatter(self):
        self.assertEqual(parse_frontmatter("# just a title"), (None, ""))

    def test_missing_description(self):
        self.assertEqual(parse_frontmatter("---\nname: x\n---\n"), ("x", ""))


class SanitizeTests(unittest.TestCase):
    def test_lowercases_and_trims(self):
        self.assertEqual(sanitize_skill_name("  My-Skill "), "my-skill")

    def test_rejects_empty_and_dots(self):
        for raw in ("", "   ", ".", ".."):
            with self.subTest(raw=raw):
                with self.assertRaises(SkillImportError):
                    sanitize_skill_name(raw)

    def test_rejects_bad_chars(self):
        with self.assertRaises(SkillImportError):
            sanitize_skill_name("bad/name")


class ImportArchiveTests(TempDirMixin, unittest.TestCase):
    def test_flat_zip(self):
        archive = self.root / "flat.zip"
        write_zip(archive, {"SKILL.md": SKILL_MD, "ref.md": "ref"})
        info = import_skill_archive(archive, self.root / "skills")
        self.assertEqual(info.name, "my-skill")
        self.assertEqual(info.description, "A helpful skill")
        self.assertTrue((self.root / "skills" / "my-skill" / "SKILL.md").is_file())
        self.assertTrue((self.root / "skills" / "my-skill" / "ref.md").is_file())

    @unittest.skipUnless(os.name == "nt", "Windows permissions")
    def test_tasks_can_read_a_skill(self):
        root = self.root / "skills"
        archive = self.root / "flat.zip"
        write_zip(archive, {"SKILL.md": SKILL_MD})
        info = import_skill_archive(archive, root)
        older = Path(tempfile.mkdtemp(dir=str(root)))
        share_with_tasks(root)
        for folder in (info.path, older):
            listed = subprocess.run(
                ["icacls", str(folder)], capture_output=True, text=True
            ).stdout
            self.assertIn("(I)", listed)
        self.assertTrue((root / ".shared").is_file(), "the repair runs once")
        self.assertEqual([skill.name for skill in list_skills(root)], ["my-skill"])

    def test_nested_skill_with_macosx(self):
        archive = self.root / "nested.skill"
        write_zip(
            archive,
            {
                "wrapper/SKILL.md": "---\ndescription: nested\n---\n",
                "wrapper/data.txt": "x",
                "__MACOSX/wrapper/._SKILL.md": "junk",
            },
        )
        info = import_skill_archive(archive, self.root / "skills")
        self.assertEqual(info.name, "wrapper")
        self.assertEqual(info.description, "nested")
        self.assertFalse((self.root / "skills" / "wrapper" / "__MACOSX").exists())

    def test_reimport_overwrites_cleanly(self):
        archive = self.root / "v1.zip"
        write_zip(archive, {"SKILL.md": SKILL_MD, "old.txt": "old"})
        import_skill_archive(archive, self.root / "skills")
        archive2 = self.root / "v2.zip"
        write_zip(archive2, {"SKILL.md": SKILL_MD, "new.txt": "new"})
        import_skill_archive(archive2, self.root / "skills")
        skill = self.root / "skills" / "my-skill"
        self.assertTrue((skill / "new.txt").is_file())
        self.assertFalse((skill / "old.txt").exists())

    def test_missing_skill_md(self):
        archive = self.root / "bad.zip"
        write_zip(archive, {"readme.txt": "no skill"})
        with self.assertRaises(SkillImportError):
            import_skill_archive(archive, self.root / "skills")

    def test_zip_slip(self):
        archive = self.root / "slip.zip"
        write_zip(archive, {"SKILL.md": SKILL_MD, "../evil.txt": "evil"})
        with self.assertRaises(SkillImportError):
            import_skill_archive(archive, self.root / "skills")
        self.assertFalse((self.root / "evil.txt").exists())

    def test_absolute_path(self):
        archive = self.root / "abs.zip"
        write_zip(archive, {"SKILL.md": SKILL_MD, "/etc/evil.txt": "evil"})
        with self.assertRaises(SkillImportError):
            import_skill_archive(archive, self.root / "skills")

    def test_symlink_entry(self):
        archive = self.root / "link.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("SKILL.md", SKILL_MD)
            info = zipfile.ZipInfo("link")
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, "target")
        with self.assertRaises(SkillImportError):
            import_skill_archive(archive, self.root / "skills")

    def test_invalid_zip(self):
        archive = self.root / "notzip.zip"
        archive.write_bytes(b"not a zip file")
        with self.assertRaises(SkillImportError):
            import_skill_archive(archive, self.root / "skills")

    def test_wrong_extension(self):
        archive = self.root / "thing.tar"
        write_zip(archive, {"SKILL.md": SKILL_MD})
        with self.assertRaises(SkillImportError):
            import_skill_archive(archive, self.root / "skills")

    def test_missing_file(self):
        with self.assertRaises(SkillImportError):
            import_skill_archive(self.root / "nope.zip", self.root / "skills")

    def test_too_many_files(self):
        archive = self.root / "many.zip"
        entries = {f"f{i}.txt": "x" for i in range(MAX_ARCHIVE_FILES)}
        entries["SKILL.md"] = SKILL_MD
        write_zip(archive, entries)
        with self.assertRaises(SkillImportError):
            import_skill_archive(archive, self.root / "skills")

    def test_oversized_bytes(self):
        archive = self.root / "huge.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("SKILL.md", SKILL_MD)
            zf.writestr("big.bin", b"\0" * (MAX_ARCHIVE_BYTES + 1))
        with self.assertRaises(SkillImportError):
            import_skill_archive(archive, self.root / "skills")

    def test_alternate_data_stream_rejected(self):
        archive = self.root / "ads.zip"
        write_zip(archive, {"SKILL.md": SKILL_MD, "SKILL.md:evil": "hidden"})
        with self.assertRaises(SkillImportError):
            import_skill_archive(archive, self.root / "skills")


class ListSkillsTests(TempDirMixin, unittest.TestCase):
    def _make(self, name, desc):
        d = self.root / name
        d.mkdir()
        (d / "SKILL.md").write_text(f"---\ndescription: {desc}\n---\n", encoding="utf-8")

    def test_orders_and_parses(self):
        self._make("Zeta", "z")
        self._make("alpha", "a")
        (self.root / "empty").mkdir()
        skills = list_skills(self.root)
        self.assertEqual([s.name for s in skills], ["alpha", "Zeta"])
        self.assertEqual(skills[0].description, "a")

    def test_missing_root(self):
        self.assertEqual(list_skills(self.root / "none"), ())


class ReadSkillFileTests(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.skill = self.root / "skills" / "demo"
        self.skill.mkdir(parents=True)
        (self.skill / "SKILL.md").write_text("hello world", encoding="utf-8")
        (self.skill / "refs").mkdir()
        (self.skill / "refs" / "more.md").write_text("more", encoding="utf-8")

    def test_normal_read(self):
        self.assertEqual(read_skill_file("demo", root=self.root / "skills"), "hello world")

    def test_nested_read(self):
        self.assertEqual(
            read_skill_file("demo", "refs/more.md", root=self.root / "skills"), "more"
        )

    def test_truncation(self):
        text = read_skill_file("demo", root=self.root / "skills", max_chars=5)
        self.assertTrue(text.startswith("hello"))
        self.assertIn("truncated", text)

    def test_traversal(self):
        (self.root / "skills" / "other").mkdir()
        (self.root / "skills" / "other" / "SKILL.md").write_text("secret", encoding="utf-8")
        with self.assertRaises(PermissionError):
            read_skill_file("demo", "../other/SKILL.md", root=self.root / "skills")

    def test_absolute_rejected(self):
        outside = self.root / "secret.md"
        outside.write_text("secret", encoding="utf-8")
        with self.assertRaises(PermissionError):
            read_skill_file("demo", str(outside), root=self.root / "skills")

    def test_missing_file(self):
        with self.assertRaises(FileNotFoundError):
            read_skill_file("demo", "nope.md", root=self.root / "skills")

    def test_drive_letter_skill_name_rejected(self):
        for name in ("C:", "D:", "c:/x", "..", "."):
            with self.subTest(name=name):
                with self.assertRaises(PermissionError):
                    read_skill_file(name, root=self.root / "skills")


class InferTargetAppTests(unittest.TestCase):
    def test_active_app_kept(self):
        self.assertEqual(infer_target_app("make a deck", "powerpoint"), "powerpoint")

    def test_goal_overrides_active(self):
        self.assertEqual(infer_target_app("build a spreadsheet", "powerpoint"), "excel")

    def test_none_active_infers(self):
        self.assertEqual(infer_target_app("draw an architecture diagram"), "drawio")
        self.assertIsNone(infer_target_app("write some prose"))


def _skill(name):
    return SkillInfo(name=name, description="", path=Path("/x") / name)


class ResolveSkillsTests(unittest.TestCase):
    def test_explicit_hyphenated(self):
        installed = (_skill("huawei-customer-deck"),)
        sel = resolve_skills("use huawei-customer-deck", None, installed)
        self.assertEqual([s.name for s in sel.explicit], ["huawei-customer-deck"])
        self.assertEqual(sel.primary.name, "huawei-customer-deck")

    def test_explicit_spaced(self):
        installed = (_skill("huawei-customer-deck"),)
        sel = resolve_skills("use huawei customer deck please", None, installed)
        self.assertEqual([s.name for s in sel.explicit], ["huawei-customer-deck"])

    def test_powerpoint_default_installed(self):
        installed = (_skill("huawei-customer-deck"),)
        sel = resolve_skills("make a deck", "powerpoint", installed)
        self.assertIsNotNone(sel.default)
        self.assertEqual(sel.default.name, "huawei-customer-deck")
        self.assertEqual(sel.primary.name, "huawei-customer-deck")

    def test_powerpoint_default_not_installed(self):
        sel = resolve_skills("make a deck", "powerpoint", ())
        self.assertIsNone(sel.default)
        self.assertIsNone(sel.primary)

    def test_explicit_empty_override_disables_default(self):
        installed = (_skill("huawei-customer-deck"),)
        sel = resolve_skills("make a deck", "powerpoint", installed, defaults={"powerpoint": ""})
        self.assertIsNone(sel.default)

    def test_explicit_takes_primary_precedence(self):
        installed = (_skill("huawei-customer-deck"), _skill("custom-deck"))
        sel = resolve_skills("use custom-deck", "powerpoint", installed)
        self.assertEqual(sel.primary.name, "custom-deck")
        self.assertEqual(sel.default.name, "huawei-customer-deck")

    def test_defaults_none_uses_builtin(self):
        installed = (_skill("huawei-customer-deck"),)
        sel = resolve_skills("make a deck", "powerpoint", installed, defaults=None)
        self.assertEqual(sel.default.name, DEFAULT_APP_SKILLS["powerpoint"])


if __name__ == "__main__":
    unittest.main()
