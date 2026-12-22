"""The words of an answer while it comes in."""

import os
import sys
import time
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import direct


class AnswerWordsTests(unittest.TestCase):
    def setUp(self):
        self.shown = []
        self.pipeline = direct.DirectPipeline.__new__(direct.DirectPipeline)
        self.pipeline._last_words = None
        self.pipeline._on_conversation = SimpleNamespace(
            on_companion_event=lambda name, data: self.shown.append((name, data.get("text"))))
        self.on_chunk, _ = self.pipeline._desktop_streamers("question")

    def wait(self):
        time.sleep(direct.STREAM_SECONDS * 3)

    def test_the_last_words_before_a_pause_are_shown(self):
        for piece in ("One ", "two ", "three"):
            self.on_chunk(piece)
        self.assertEqual(self.shown, [("stream", "One ")])
        self.wait()
        self.assertEqual(self.shown, [("stream", "One "), ("stream", "One two three")])
        self.on_chunk(" four")
        self.on_chunk(" five")
        self.wait()
        self.assertEqual(self.shown[-1], ("stream", "One two three four five"))

    def test_nothing_comes_after_the_finished_answer(self):
        self.on_chunk("One ")
        self.on_chunk("two")
        self.pipeline._companion_event("answer", {"text": "One two"})
        self.wait()
        self.assertEqual(self.shown[-1], ("answer", "One two"))


if __name__ == "__main__":
    unittest.main()
