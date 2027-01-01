import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import passport
from bridge import config
from bridge.ask import AskConversation


class _ConfigSandbox:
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


class _FakePipeline:
    def __init__(self):
        self.conversation = None
        self.typed = []
        self.companion_calls = []
        self.start_typed_ok = True

    def start_companion_conversation(self, window=0, *, allow_without_asker=False, too_long=False):
        self.companion_calls.append((window, allow_without_asker))
        self.conversation = AskConversation.companion(window)
        return True

    def submit_typed(self, text):
        self.typed.append(text)
        return self.start_typed_ok

    def end_conversation(self):
        self.conversation = None


def setUpModule():
    # Never reach this machine's Hermes; Hermes tests patch it back.
    unittest.enterModuleContext(
        patch.object(passport, "hermes_desktop_installed", return_value=False)
    )


def _controller(**kwargs):
    kwargs.setdefault("load_selection", lambda: None)
    return passport.AskPanelController(post=lambda work: work(), **kwargs)


class TriggerCompanionTests(unittest.TestCase):
    def test_opens_without_ble_or_selection(self):
        pipeline = _FakePipeline()
        controller = _controller(local_pipeline_factory=lambda: pipeline)
        snip_calls = []
        controller._snip_factory = lambda *a, **k: snip_calls.append(1)
        try:
            with patch.object(passport, "hermes_desktop_installed", return_value=False):
                controller.open_typed(controller.look())
            self.assertEqual(len(pipeline.companion_calls), 1)
            self.assertFalse(pipeline.companion_calls[0][1])
            self.assertEqual(snip_calls, [])
            self.assertIsNotNone(controller._current_pipeline())
            self.assertIsNotNone(controller._view_state().conversation)
        finally:
            controller.close()


if __name__ == "__main__":
    unittest.main()
