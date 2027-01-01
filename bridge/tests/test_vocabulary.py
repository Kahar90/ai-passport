import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import speech
from bridge.vocabulary import (
    Outcome,
    message_for,
    parse_term,
    remember_spelling,
)


class ParseTermTests(unittest.TestCase):
    def test_accepts_and_trims_short_single_line_terms(self):
        self.assertEqual(parse_term("  KPro  "), "KPro")
        self.assertEqual(parse_term("a" * 60), "a" * 60)
        self.assertEqual(parse_term("Kahar Ali"), "Kahar Ali")

    def test_rejects_blank_long_and_multiline(self):
        for text in ("", "   ", "a" * 61, "two\nlines", "tab\there", "x\ry", None):
            with self.subTest(text=text):
                self.assertIsNone(parse_term(text))

    def test_surrounding_newline_is_trimmed_not_rejected(self):
        self.assertEqual(parse_term("KPro\n"), "KPro")

    def test_rejects_control_separator_and_pipe_characters(self):
        for text in (
            "KPro\u2028Ali",
            "KPro\u2029Ali",
            "KPro\x85Ali",
            "KPro\x9fAli",
            "a|b",
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_term(text))

    def test_accepts_unicode_words_and_zero_width_joiner(self):
        for text in ("Straße", "café", "NRT Datamart", "Ali\u200dBaba"):
            with self.subTest(text=text):
                self.assertEqual(parse_term(text), text)


class FakeTracker:
    def __init__(self, ok=True):
        self.ok = ok

    def bring_back(self, timeout=1.0):
        return self.ok


class FakeSelection:
    def __init__(self, text=None, fail=False):
        self.text = text
        self.fail = fail

    def capture(self):
        if self.fail:
            raise RuntimeError("boom")
        if self.text is None:
            return None
        return type("Snap", (), {"text": self.text})()


class RememberSpellingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patch = mock.patch.dict(os.environ, LOCALAPPDATA=folder.name)
        patch.start()
        self.addCleanup(patch.stop)

    def go(self, tracker=None, selection=None):
        return remember_spelling(tracker or FakeTracker(), selection or FakeSelection("KPro"))

    def test_the_word_is_saved_once(self):
        speech.save_words(["Ali"])
        for _ in range(2):
            self.assertEqual(self.go(), (Outcome.SAVED, "KPro"))
            self.assertEqual(speech.words(), ["Ali", "KPro"])

    def test_a_word_that_could_not_be_saved(self):
        with mock.patch.object(speech, "save_words", side_effect=PermissionError):
            self.assertEqual(self.go(), (Outcome.NOT_SAVED, "KPro"))

    def test_no_selection_cases(self):
        for kwargs in (
            {"tracker": FakeTracker(False)},
            {"selection": FakeSelection(None)},
            {"selection": FakeSelection("   ")},
            {"selection": FakeSelection(fail=True)},
        ):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.go(**kwargs), (Outcome.NO_SELECTION, None))
                self.assertEqual(speech.words(), [])

    def test_not_a_term(self):
        for text in ("a" * 61, "line one\nline two"):
            with self.subTest(text=text):
                self.assertEqual(self.go(selection=FakeSelection(text)), (Outcome.NOT_A_TERM, None))
                self.assertEqual(speech.words(), [])

    def test_every_outcome_has_a_message(self):
        for outcome in Outcome:
            self.assertTrue(message_for(outcome, "KPro"))
        self.assertIn('"KPro"', message_for(Outcome.SAVED, "KPro"))


if __name__ == "__main__":
    unittest.main()
