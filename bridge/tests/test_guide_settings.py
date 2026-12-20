"""Tests that pairing keeps Ask flags in an isolated config file."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from bridge import config
from bridge import ui as ui_module


class _ConfigSandbox:
    def __init__(self):
        base = Path(tempfile.gettempdir())
        base.mkdir(parents=True, exist_ok=True)
        self.directory = base / f"passport-guide-settings-{uuid.uuid4().hex}"
        self.directory.mkdir()
        self.path = self.directory / "config.json"

    def __enter__(self):
        self.patch = mock.patch.object(config, "config_path", lambda: self.path)
        self.patch.start()
        return self

    def __exit__(self, *exc):
        self.patch.stop()
        shutil.rmtree(self.directory, ignore_errors=True)

    def write(self, data):
        self.path.write_text(json.dumps(data), encoding="utf-8")

    def read(self):
        return json.loads(self.path.read_text(encoding="utf-8"))


class SaveConfigKeepAskTests(unittest.TestCase):
    def test_pairing_preserves_ask_speak_and_other_flags(self):
        with _ConfigSandbox() as sandbox:
            sandbox.write(
                {
                    "name": "Old PC",
                    "mode": "direct",
                    "polish": False,
                    "edit": False,
                    "ask": False,
                    "ask_web": False,
                    "ask_speak": True,
                    "computer_use": True,
                    "task_access": True,
                    "default_skills": {"excel": "x"},
                }
            )
            cfg = config.Config(name="New PC", mode="cable")
            ui_module.save_config_keep_ask(cfg)
            data = sandbox.read()
            self.assertEqual(data["name"], "New PC")
            self.assertEqual(data["mode"], "cable")
            self.assertIs(data["ask"], False)
            self.assertIs(data["ask_web"], False)
            self.assertIs(data["ask_speak"], True)
            self.assertIs(data["computer_use"], True)
            self.assertIs(data["task_access"], True)
            self.assertEqual(data["default_skills"], {"excel": "x"})

    def test_pairing_preserves_explicit_false_ask_speak(self):
        with _ConfigSandbox() as sandbox:
            sandbox.write(
                {
                    "name": "Old PC",
                    "mode": "direct",
                    "ask_speak": False,
                }
            )
            ui_module.save_config_keep_ask(
                config.Config(name="New PC", mode="cable")
            )
            data = sandbox.read()
            self.assertIs(data["ask_speak"], False)


if __name__ == "__main__":
    unittest.main()
