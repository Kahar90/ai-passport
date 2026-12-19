import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from bridge import engine
from bridge.direct import find_minutes_exe


def archive(path, version, content=b"engine"):
    with zipfile.ZipFile(path, "w") as bundle:
        bundle.writestr("minutes.exe", content)
        bundle.writestr("resources/default.json", b"{}")
        bundle.writestr(engine.VERSION_NAME, version)
    return path


class UnpackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "Passport" / engine.ENGINE_DIR

    def exe(self):
        return (self.folder / "minutes.exe").read_bytes()

    def test_unpacks_once_and_again_only_for_a_new_version(self):
        first = archive(self.root / "a.zip", "one", b"first")
        self.assertEqual(engine.unpack(first, self.folder), "unpacked")
        self.assertEqual(self.exe(), b"first")
        self.assertTrue((self.folder / "resources" / "default.json").is_file())
        self.assertEqual(engine.unpack(first, self.folder), "current")
        second = archive(self.root / "b.zip", "two", b"second")
        self.assertEqual(engine.unpack(second, self.folder), "unpacked")
        self.assertEqual(self.exe(), b"second")
        self.assertEqual([p.name for p in self.folder.parent.iterdir()], [engine.ENGINE_DIR])

    def test_a_folder_the_user_made_is_never_replaced(self):
        self.folder.mkdir(parents=True)
        (self.folder / "minutes.exe").write_bytes(b"custom")
        self.assertEqual(engine.unpack(archive(self.root / "a.zip", "one"), self.folder), "kept")
        self.assertEqual(self.exe(), b"custom")

    def test_a_failed_update_leaves_the_working_engine(self):
        engine.unpack(archive(self.root / "a.zip", "one", b"first"), self.folder)
        newer = archive(self.root / "b.zip", "two", b"second")
        with mock.patch.object(engine.os, "replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                engine.unpack(newer, self.folder)
        self.assertEqual(self.exe(), b"first")
        self.assertEqual(engine.unpack(newer, self.folder), "unpacked")
        self.assertEqual(self.exe(), b"second")

    def test_a_build_without_an_engine_does_nothing(self):
        self.assertEqual(engine.unpack(None, self.folder), "none")
        self.assertFalse(self.folder.exists())

    def test_passport_run_from_downloads_uses_the_unpacked_engine(self):
        env = {"LOCALAPPDATA": str(self.root)}
        folder = self.root / "Programs" / "Passport" / engine.ENGINE_DIR
        engine.unpack(archive(self.root / "a.zip", "one"), folder)
        with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
            sys, "executable", str(self.root / "Downloads" / "Passport.exe")
        ):
            self.assertEqual(find_minutes_exe(env=env), str(folder / "minutes.exe"))


class SettingsTests(unittest.TestCase):
    def test_speech_model_is_there_once_one_is_selected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings_store.json"
            self.assertFalse(engine.has_speech_model(path))
            for content, expected in (
                ({}, False),
                ({"settings": {"selected_model": ""}}, False),
                ({"settings": {"selected_model": "qwen"}}, True),
            ):
                path.write_text(json.dumps(content), encoding="utf-8")
                self.assertEqual(engine.has_speech_model(path), expected)

    def test_settings_window_quits_when_it_is_closed(self):
        calls = []
        engine.open_settings("C:/E/minutes.exe", popen=lambda argv, **kw: calls.append(argv))
        self.assertEqual(calls, [["C:/E/minutes.exe", "--no-tray"]])


if __name__ == "__main__":
    unittest.main()
