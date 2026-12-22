"""The words of an answer while it comes in."""

import os
import sys
import threading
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
        self.pipeline._words_lock = threading.RLock()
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

    def hold(self):
        """Keep the waiting words back. Call what comes back to let them go on."""
        timer, may_run = self.pipeline._last_words, threading.Event()
        show = timer.function
        timer.function = lambda: (may_run.wait(5), show())
        return lambda: (may_run.set(), timer.join(5))

    def test_words_of_the_answer_before_do_not_come_under_the_next_question(self):
        self.on_chunk("Old ")
        self.on_chunk("words ")
        first = self.hold()
        self.pipeline._companion_event("screen", {})
        self.on_chunk("again")
        second = self.hold()
        first()
        self.pipeline._companion_event("answer", {"text": "Old words again"})
        on_chunk, _ = self.pipeline._desktop_streamers("next question")
        second()
        on_chunk("New ")
        on_chunk("answer")
        self.wait()
        self.assertEqual([text for _, text in self.shown],
                         ["Old ", None, "Old words again", "New ", "New answer"])


if __name__ == "__main__":
    unittest.main()
