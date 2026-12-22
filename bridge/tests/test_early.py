"""The keys listen before the rest of Passport is loaded, and nothing pressed meanwhile is lost."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge import early, pc_voice

SLOW_TO_LOAD = {"typing", "dataclasses", "pathlib", "asyncio", "inspect", "numpy", "tkinter", "PIL"}


class Doer:
    def __init__(self):
        self.did = []

    def __getattr__(self, name):
        return lambda *args: self.did.append((name, *args) if args else name)

    def heard(self):
        return True


class LineTests(unittest.TestCase):
    def test_what_waited_is_done_first_and_in_order(self):
        line, doer = early.Line(), Doer()
        line.arm()
        with mock.patch.object(early, "foreground", lambda: 7):
            line.dictate()
        self.assertFalse(line.heard())
        with mock.patch.object(early, "foreground", lambda: 9):  # the user went on to another app
            line.give_to(doer)
        line.finish()
        self.assertEqual(doer.did, ["arm", ("dictate", 7), "finish"])
        self.assertTrue(line.heard())


class FakeInstance:
    def __init__(self, first):
        self.first, self.shown, self.closed = first, 0, False

    def ask_first_to_show(self):
        self.shown += 1

    def close(self):
        self.closed = True


class FakeKeyboard:
    made: list = []
    broken = False

    def __init__(self, actions, *, dictation, ask):
        self.actions, self.dictation, self.ask = actions, dictation, ask
        FakeKeyboard.made.append(self)

    def start(self):
        if FakeKeyboard.broken:
            raise OSError("no window")


@unittest.skipUnless(sys.platform == "win32", "Windows only")
class BeginTests(unittest.TestCase):
    def setUp(self):
        FakeKeyboard.made, FakeKeyboard.broken = [], False
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        (self.home / "Passport").mkdir()
        self.instance = FakeInstance(True)
        for patch in (
            mock.patch.dict(os.environ, {"LOCALAPPDATA": folder.name}),
            mock.patch.object(early, "Keyboard", FakeKeyboard),
            mock.patch.object(early, "BESIDE", ()),
            mock.patch.object(early, "_enable_sharp_text"),
            mock.patch.object(early.single_instance, "claim", lambda: self.instance),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def settings(self, **saved):
        (self.home / "Passport" / "config.json").write_text(json.dumps(saved), "utf-8")

    def keys(self):
        started = early.begin([])
        return started.keyboard.dictation, started.keyboard.ask

    def test_the_keys_are_the_ones_from_the_settings(self):
        self.assertEqual(self.keys(), ("ctrl_right", True))
        self.settings(dictation_key="ctrl_win", ask=False)
        self.assertEqual(self.keys(), ("ctrl_win", False))
        self.settings(dictation_key="off")
        self.assertEqual(self.keys(), (None, True))
        self.settings(mode="cable")
        self.assertEqual(self.keys(), (None, True))

    def test_a_second_start_shows_the_first_and_ends(self):
        self.instance = FakeInstance(False)
        with self.assertRaises(SystemExit) as end:
            early.begin([])
        self.assertEqual((end.exception.code, self.instance.shown), (0, 1))
        self.assertEqual(FakeKeyboard.made, [])

    def test_a_start_with_arguments_is_left_to_main(self):
        with mock.patch.object(early.single_instance, "claim", side_effect=AssertionError):
            self.assertIsNone(early.begin(["--version"]))

    def test_without_the_keys_passport_still_starts(self):
        FakeKeyboard.broken = True
        self.assertIsNone(early.begin([]))
        self.assertTrue(self.instance.closed)  # so that main can claim it

    def test_a_request_from_before_waits_for_the_rest(self):
        started, boxes, opened = early.begin([]), [], threading.Event()
        started.line.look()
        started.line.open_box()
        self.assertFalse(opened.wait(0.1))
        voice = started.connect(
            look=lambda: "what was in front", open_box=lambda look: (boxes.append(look), opened.set()),
            notify=print, starting=print, mic_found=print, coming=lambda: True)
        self.addCleanup(voice.close)
        self.assertTrue(opened.wait(3))
        self.assertEqual(boxes, ["what was in front"])
        self.assertEqual(voice.look_seconds, pc_voice.LOOK_SECONDS)


class LoadingTests(unittest.TestCase):
    def test_the_keys_wait_for_nothing_slow(self):
        code = ("import sys; before = set(sys.modules); import bridge.early;"
                "print(*sorted(set(sys.modules) - before))")
        shown = subprocess.run(
            [sys.executable, "-S", "-c", code], cwd=ROOT, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, check=True).stdout.split()
        self.assertIn("bridge.keyboard", shown)
        self.assertEqual(SLOW_TO_LOAD & set(shown), set())


if __name__ == "__main__":
    unittest.main()
