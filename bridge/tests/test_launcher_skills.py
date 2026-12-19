"""Tests for config persistence, the tray Skills submenu, and the Claude toggle."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import passport
from bridge import cli, config, skills
from checks.test_launcher import FakeBridge


# -- isolated config --------------------------------------------------------


class _ConfigSandbox:
    """Point config.config_path at a temp file for the duration of a test."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"

    def __enter__(self):
        self._patch = patch.object(config, "config_path", lambda: self.path)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()
        self.tmp.cleanup()

    def write(self, data):
        self.path.write_text(json.dumps(data), encoding="utf-8")

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))


# -- tray fakes -------------------------------------------------------------


class FakeMenuItem:
    def __init__(self, text, action=None, **kwargs):
        self.text = text
        self.action = action
        self.kwargs = kwargs

    def label(self):
        return self.text(None) if callable(self.text) else self.text

    def enabled(self):
        value = self.kwargs.get("enabled", True)
        return bool(value(None)) if callable(value) else bool(value)

    def checked(self):
        value = self.kwargs.get("checked", False)
        return bool(value(None)) if callable(value) else bool(value)

    def visible(self):
        value = self.kwargs.get("visible", True)
        return bool(value(None)) if callable(value) else bool(value)


class FakeMenu:
    def __init__(self, *items):
        self.items = list(items)

    def find(self, label):
        for item in self.items:
            if item.label() == label:
                return item
        raise AssertionError(f"menu item not found: {label}")


class FakeIcon:
    def __init__(self, module, name, image, title, menu):
        self.module = module
        self.name = name
        self.icon = image
        self.title = title
        self.menu = menu
        self.notifications = []
        self.update_count = 0
        self.stopped = False

    def notify(self, message, title=None):
        self.notifications.append((message, title))

    def update_menu(self):
        self.update_count += 1

    def run_detached(self):
        self.detached = True

    def stop(self):
        self.stopped = True


class FakePystray:
    def __init__(self):
        self.icons = []

    def MenuItem(self, text, action=None, **kwargs):
        return FakeMenuItem(text, action, **kwargs)

    def Menu(self, *items):
        return FakeMenu(*items)

    def Icon(self, name, image, title, menu):
        icon = FakeIcon(self, name, image, title, menu)
        icon.detached = False
        self.icons.append(icon)
        return icon


class FakeImage:
    def __init__(self, *args, **kwargs):
        pass

    @classmethod
    def new(cls, *args, **kwargs):
        return cls(*args, **kwargs)

    def __getattr__(self, name):
        return lambda *a, **k: None


class FakeImageDraw:
    def __init__(self, *args, **kwargs):
        pass

    @staticmethod
    def Draw(image):
        return FakeImageDraw()

    def __getattr__(self, name):
        return lambda *a, **k: None


FAKE_PIL = (FakeImage, FakeImageDraw)


class FakeUi:
    def __init__(self, play):
        self.play = play
        self.icon = None
        self.homes = []
        self.setups = []
        self.views = []
        self.quit_count = 0
        self.progress_source = None

    def post(self, work):
        work()

    def run(self):
        self.play(self.icon)

    def quit(self):
        self.quit_count += 1

    def show_home(self, view, actions):
        self.homes.append((view, actions))

    def show_setup(self, on_paired, on_closed):
        self.setups.append((on_paired, on_closed))

    def status_changed(self, view):
        self.views.append(view)

    def set_dictation_progress_source(self, source):
        self.progress_source = source


class FakeSignIn:
    def __init__(self, available=False):
        self._available = available
        self.on = False

    def available(self):
        return self._available

    def enabled(self):
        return self.on

    def set(self, enabled):
        self.on = enabled


class FakeLastWindow:
    def start(self):
        pass

    def stop(self):
        pass

    def bring_back(self, timeout=1.0):
        return True


def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def run_fake_tray(args, play, **kwargs):
    pystray = FakePystray()
    ui = FakeUi(None)
    ui.play = lambda _icon: play(pystray.icons[-1], ui)
    kwargs.setdefault("sign_in", FakeSignIn())
    kwargs.setdefault("save_mode", lambda mode: None)
    kwargs.setdefault("save_polish", lambda enabled: None)
    kwargs.setdefault("save_edit", lambda enabled: None)
    kwargs.setdefault("save_ask", lambda enabled: None)
    kwargs.setdefault("load_ask", lambda: True)
    kwargs.setdefault("save_ask_web", lambda enabled: None)
    kwargs.setdefault("load_ask_web", lambda: True)
    kwargs.setdefault("save_computer_use", lambda enabled: None)
    kwargs.setdefault("load_computer_use", lambda: None)
    kwargs.setdefault("last_window", FakeLastWindow())
    code = passport.run_tray(
        args, pystray_module=pystray, pil_module=FAKE_PIL, ui=ui, **kwargs
    )
    return code, pystray, ui


def make_skill_zip(directory, name, description="A skill"):
    """Write a .skill/.zip archive with a SKILL.md into directory."""
    path = Path(directory) / f"{name}.skill"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "SKILL.md",
            f"---\nname: {name}\ndescription: {description}\n---\n\nBody.\n",
        )
    return str(path)


# -- config persistence -----------------------------------------------------


class DocEnginePersistenceTests(unittest.TestCase):
    def test_default_doc_engine_is_deepseek(self):
        with _ConfigSandbox():
            self.assertEqual(passport.load_doc_engine(), "deepseek")

    def test_doc_engine_round_trip(self):
        with _ConfigSandbox() as sandbox:
            passport.save_doc_engine("claude")
            self.assertEqual(passport.load_doc_engine(), "claude")
            self.assertEqual(sandbox.read()["doc_engine"], "claude")
            passport.save_doc_engine("deepseek")
            self.assertEqual(passport.load_doc_engine(), "deepseek")

    def test_invalid_doc_engine_is_rejected(self):
        with _ConfigSandbox() as sandbox:
            sandbox.write({"name": "PC", "mode": "direct"})
            with self.assertRaises(ValueError):
                passport.save_doc_engine("gpt")
            self.assertEqual(sandbox.read().get("doc_engine"), None)

    def test_default_task_engine_is_builtin(self):
        with _ConfigSandbox():
            self.assertEqual(passport.load_task_engine(), "builtin")

    def test_task_engine_round_trip_keeps_doc_engine(self):
        with _ConfigSandbox() as sandbox:
            passport.save_doc_engine("claude")
            passport.save_task_engine("dsh")
            self.assertEqual(passport.load_task_engine(), "dsh")
            self.assertEqual(sandbox.read()["doc_engine"], "claude")
            passport.save_task_engine("builtin")
            self.assertEqual(passport.load_task_engine(), "builtin")

    def test_invalid_task_engine_is_rejected(self):
        with _ConfigSandbox() as sandbox:
            sandbox.write({"name": "PC", "mode": "direct"})
            with self.assertRaises(ValueError):
                passport.save_task_engine("claude")
            self.assertEqual(sandbox.read().get("task_engine"), None)

    def test_default_skills_default_powerpoint(self):
        with _ConfigSandbox():
            defaults = passport.load_default_skills()
            self.assertEqual(defaults["powerpoint"], "huawei-customer-deck")
            self.assertEqual(defaults["excel"], "")
            self.assertEqual(defaults["drawio"], "")

    def test_default_skill_round_trip_preserves_other_keys(self):
        with _ConfigSandbox() as sandbox:
            sandbox.write({"name": "PC", "mode": "direct", "ask": False})
            passport.save_default_skill("excel", "my-excel-skill")
            data = sandbox.read()
            self.assertEqual(data["default_skills"]["excel"], "my-excel-skill")
            self.assertEqual(data["name"], "PC")
            self.assertEqual(data["ask"], False)
            self.assertEqual(
                passport.load_default_skills()["excel"], "my-excel-skill"
            )

    def test_invalid_default_skill_app_is_rejected(self):
        with _ConfigSandbox():
            with self.assertRaises(ValueError):
                passport.save_default_skill("word", "x")

    def test_corrupt_config_fails_closed(self):
        with _ConfigSandbox() as sandbox:
            sandbox.path.write_text("not json", encoding="utf-8")
            self.assertEqual(passport.load_doc_engine(), "deepseek")
            defaults = passport.load_default_skills()
            self.assertEqual(defaults["powerpoint"], "huawei-customer-deck")


class SaveModePreservesNewKeysTests(unittest.TestCase):
    def test_save_mode_preserves_doc_engine_and_default_skills(self):
        with _ConfigSandbox() as sandbox:
            sandbox.write(
                {
                    "name": "PC",
                    "mode": "direct",
                    "doc_engine": "claude",
                    "default_skills": {"excel": "x"},
                }
            )
            passport.save_mode("cable")
            data = sandbox.read()
            self.assertEqual(data["doc_engine"], "claude")
            self.assertEqual(data["default_skills"], {"excel": "x"})

    def test_save_polish_and_edit_preserve_new_keys(self):
        with _ConfigSandbox() as sandbox:
            sandbox.write(
                {
                    "name": "PC",
                    "mode": "direct",
                    "doc_engine": "claude",
                    "default_skills": {"excel": "x"},
                }
            )
            passport.save_polish(True)
            data = sandbox.read()
            self.assertEqual(data["doc_engine"], "claude")
            self.assertEqual(data["default_skills"], {"excel": "x"})
            passport.save_edit(True)
            data = sandbox.read()
            self.assertEqual(data["doc_engine"], "claude")
            self.assertEqual(data["default_skills"], {"excel": "x"})


class SaveConfigKeepAskTests(unittest.TestCase):
    def test_save_config_keep_ask_preserves_new_keys(self):
        from bridge import ui as ui_module

        with _ConfigSandbox() as sandbox:
            sandbox.write(
                {
                    "name": "PC",
                    "mode": "direct",
                    "ask": False,
                    "ask_web": False,
                    "computer_use": True,
                    "doc_engine": "claude",
                    "default_skills": {"excel": "x"},
                }
            )
            cfg = config.Config(name="PC2", mode="cable")
            ui_module.save_config_keep_ask(cfg)
            data = sandbox.read()
            self.assertEqual(data["doc_engine"], "claude")
            self.assertEqual(data["default_skills"], {"excel": "x"})
            self.assertEqual(data["computer_use"], True)
            self.assertEqual(data["ask"], False)


# -- tray Skills submenu ----------------------------------------------------


class TraySkillsMenuTests(unittest.TestCase):
    def _launcher(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        return fake, launcher

    def test_add_skill_imports_and_updates_submenus(self):
        fake, launcher = self._launcher()
        with _ConfigSandbox():
            with tempfile.TemporaryDirectory() as skills_dir, \
                    tempfile.TemporaryDirectory() as archive_dir:
                archive = make_skill_zip(archive_dir, "my-deck")
                observed = {}

                def play(icon, ui):
                    self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
                    skills_menu = icon.menu.find("Skills").action
                    add_item = skills_menu.find("Add skill\u2026")
                    add_item.action(icon, add_item)
                    self.assertTrue(
                        wait_until(
                            lambda: any(
                                "Added skill my-deck" in msg
                                for msg, _ in icon.notifications
                            )
                        )
                    )
                    observed["notifications"] = list(icon.notifications)
                    powerpoint = icon.menu.find("Skills").action.find(
                        "PowerPoint default"
                    ).action
                    observed["powerpoint_labels"] = [
                        it.label() for it in powerpoint.items
                    ]

                code, _pystray, _ui = run_fake_tray(
                    passport.parse_tray_args(cli, []),
                    play,
                    bridge_cli=fake,
                    launcher=launcher,
                    skills_root=Path(skills_dir),
                    pick_skill_archive=lambda: archive,
                )
                self.assertEqual(code, 0)
                self.assertTrue(
                    any("Added skill my-deck" in msg for msg, _ in observed["notifications"])
                )
                self.assertIn("my-deck", observed["powerpoint_labels"])
                self.assertTrue((Path(skills_dir) / "my-deck" / "SKILL.md").is_file())

    def test_add_skill_error_notifies(self):
        fake, launcher = self._launcher()
        with _ConfigSandbox():
            with tempfile.TemporaryDirectory() as skills_dir:
                observed = {}

                def play(icon, ui):
                    self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
                    add_item = icon.menu.find("Skills").action.find("Add skill\u2026")
                    add_item.action(icon, add_item)
                    self.assertTrue(
                        wait_until(
                            lambda: any(
                                "Could not add skill" in msg
                                for msg, _ in icon.notifications
                            )
                        )
                    )
                    observed["notifications"] = list(icon.notifications)

                run_fake_tray(
                    passport.parse_tray_args(cli, []),
                    play,
                    bridge_cli=fake,
                    launcher=launcher,
                    skills_root=Path(skills_dir),
                    pick_skill_archive=lambda: "C:/does/not/exist.skill",
                )
                self.assertTrue(
                    any("Could not add skill" in msg for msg, _ in observed["notifications"])
                )

    def test_select_default_skill_persists_and_checks(self):
        fake, launcher = self._launcher()
        with _ConfigSandbox() as sandbox:
            with tempfile.TemporaryDirectory() as skills_dir:
                make_skill_zip(skills_dir, "excel-helper")
                skills.import_skill_archive(
                    make_skill_zip(skills_dir, "excel-helper"), root=Path(skills_dir)
                )
                observed = {}

                def play(icon, ui):
                    self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
                    excel_menu = icon.menu.find("Skills").action.find(
                        "Excel default"
                    ).action
                    item = excel_menu.find("excel-helper")
                    observed["checked_before"] = item.checked()
                    item.action(icon, item)
                    excel_menu_after = icon.menu.find("Skills").action.find(
                        "Excel default"
                    ).action
                    observed["checked_after"] = excel_menu_after.find(
                        "excel-helper"
                    ).checked()

                run_fake_tray(
                    passport.parse_tray_args(cli, []),
                    play,
                    bridge_cli=fake,
                    launcher=launcher,
                    skills_root=Path(skills_dir),
                )
                self.assertFalse(observed["checked_before"])
                self.assertTrue(observed["checked_after"])
                self.assertEqual(
                    sandbox.read()["default_skills"]["excel"], "excel-helper"
                )

    def test_none_resets_default_skill(self):
        fake, launcher = self._launcher()
        with _ConfigSandbox() as sandbox:
            sandbox.write({"default_skills": {"excel": "excel-helper"}})
            with tempfile.TemporaryDirectory() as skills_dir:
                skills.import_skill_archive(
                    make_skill_zip(skills_dir, "excel-helper"), root=Path(skills_dir)
                )
                observed = {}

                def play(icon, ui):
                    self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
                    excel_menu = icon.menu.find("Skills").action.find(
                        "Excel default"
                    ).action
                    none_item = excel_menu.find("None")
                    none_item.action(icon, none_item)
                    observed["after"] = icon.menu.find("Skills").action.find(
                        "Excel default"
                    ).action.find("None").checked()

                run_fake_tray(
                    passport.parse_tray_args(cli, []),
                    play,
                    bridge_cli=fake,
                    launcher=launcher,
                    skills_root=Path(skills_dir),
                )
                self.assertTrue(observed["after"])
                self.assertEqual(sandbox.read()["default_skills"]["excel"], "")


# -- Claude toggle ----------------------------------------------------------


class ClaudeToggleTests(unittest.TestCase):
    def _launcher(self):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        return fake, launcher

    def test_claude_item_hidden_when_cli_absent(self):
        fake, launcher = self._launcher()
        with _ConfigSandbox():
            observed = {}

            def play(icon, ui):
                self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
                observed["visible"] = icon.menu.find("Advanced").action.find(
                    "Use Claude Code for documents"
                ).visible()

            run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                find_claude=lambda: None,
            )
            self.assertFalse(observed["visible"])

    def test_claude_item_visible_unchecked_then_toggles_and_persists(self):
        fake, launcher = self._launcher()
        with _ConfigSandbox() as sandbox:
            observed = {}

            def play(icon, ui):
                self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
                item = icon.menu.find("Advanced").action.find(
                    "Use Claude Code for documents"
                )
                observed["visible"] = item.visible()
                observed["checked_initial"] = item.checked()
                item.action(icon, item)
                after = icon.menu.find("Advanced").action.find(
                    "Use Claude Code for documents"
                )
                observed["checked_on"] = after.checked()
                observed["saved_on"] = sandbox.read().get("doc_engine")
                after.action(icon, after)
                after2 = icon.menu.find("Advanced").action.find(
                    "Use Claude Code for documents"
                )
                observed["checked_off"] = after2.checked()
                observed["saved_off"] = sandbox.read().get("doc_engine")

            run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                find_claude=lambda: "C:\\claude\\claude.exe",
            )
            self.assertTrue(observed["visible"])
            self.assertFalse(observed["checked_initial"])
            self.assertTrue(observed["checked_on"])
            self.assertEqual(observed["saved_on"], "claude")
            self.assertFalse(observed["checked_off"])
            self.assertEqual(observed["saved_off"], "deepseek")


if __name__ == "__main__":
    unittest.main()


class DshToggleTests(unittest.TestCase):
    LABEL = "Use DeepSeek Harness for tasks"

    def _run(self, find_dsh, play_extra=None):
        fake = FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        observed = {}
        with _ConfigSandbox() as sandbox:

            def play(icon, ui):
                self.assertTrue(wait_until(lambda: launcher.status == "Ready"))
                find = lambda: icon.menu.find("Advanced").action.find(self.LABEL)
                observed["visible"] = find().visible()
                if play_extra is not None:
                    play_extra(icon, find, sandbox, observed)

            run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                find_claude=lambda: None,
                find_dsh=find_dsh,
            )
        return observed

    def test_dsh_item_hidden_when_runtime_absent(self):
        observed = self._run(lambda: None)
        self.assertFalse(observed["visible"])

    def test_dsh_item_toggles_and_persists(self):
        def extra(icon, find, sandbox, observed):
            item = find()
            observed["checked_initial"] = item.checked()
            item.action(icon, item)
            observed["checked_on"] = find().checked()
            observed["saved_on"] = sandbox.read().get("task_engine")
            item = find()
            item.action(icon, item)
            observed["checked_off"] = find().checked()
            observed["saved_off"] = sandbox.read().get("task_engine")

        observed = self._run(lambda: object(), extra)
        self.assertTrue(observed["visible"])
        self.assertFalse(observed["checked_initial"])
        self.assertTrue(observed["checked_on"])
        self.assertEqual(observed["saved_on"], "dsh")
        self.assertFalse(observed["checked_off"])
        self.assertEqual(observed["saved_off"], "builtin")
