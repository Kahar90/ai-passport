import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.vocabulary import (
    Outcome,
    message_for,
    parse_term,
    read_custom_words,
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


class Clock:
    """Fake time so polling never really sleeps."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class RememberSpellingTests(unittest.TestCase):
    def go(
        self,
        *,
        tracker=None,
        selection=None,
        exe="C:/M/minutes.exe",
        supported=True,
        words=lambda polls: [],
        run_error=None,
    ):
        clock = Clock()
        calls = []
        polls = [0]

        def run(argv):
            calls.append(argv)
            if run_error:
                raise run_error

        def read_words():
            polls[0] += 1
            return words(polls[0])

        result = remember_spelling(
            tracker or FakeTracker(),
            selection or FakeSelection("KPro"),
            exe,
            run=run,
            read_words=read_words,
            supports=lambda path, flag: supported and flag == "--add-custom-word",
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )
        return result, calls, polls[0]

    def test_saved_when_word_appears(self):
        result, calls, _ = self.go(words=lambda n: ["KPro"])
        self.assertEqual(result, (Outcome.SAVED, "KPro"))
        self.assertEqual(calls, [["C:/M/minutes.exe", "--add-custom-word", "KPro"]])

    def test_saved_on_third_poll(self):
        result, _, polls = self.go(words=lambda n: ["KPro"] if n >= 3 else ["Other"])
        self.assertEqual(result, (Outcome.SAVED, "KPro"))
        self.assertEqual(polls, 3)

    def test_not_saved_when_word_never_appears(self):
        result, calls, polls = self.go(words=lambda n: ["kpro", "KPro2"])
        self.assertEqual(result, (Outcome.NOT_SAVED, "KPro"))
        self.assertEqual(len(calls), 1)
        self.assertGreater(polls, 2)

    def test_not_saved_when_command_fails_to_run(self):
        result, _, _ = self.go(run_error=OSError("gone"))
        self.assertEqual(result, (Outcome.NOT_SAVED, "KPro"))

    def test_no_selection_cases(self):
        for kwargs in (
            {"tracker": FakeTracker(False)},
            {"selection": FakeSelection(None)},
            {"selection": FakeSelection("   ")},
            {"selection": FakeSelection(fail=True)},
        ):
            with self.subTest(kwargs=kwargs):
                result, calls, _ = self.go(**kwargs)
                self.assertEqual(result, (Outcome.NO_SELECTION, None))
                self.assertEqual(calls, [])

    def test_not_a_term(self):
        for text in ("a" * 61, "line one\nline two"):
            with self.subTest(text=text):
                result, calls, _ = self.go(selection=FakeSelection(text))
                self.assertEqual(result, (Outcome.NOT_A_TERM, None))
                self.assertEqual(calls, [])

    def test_minutes_missing_and_too_old_do_not_run_anything(self):
        result, calls, _ = self.go(exe=None)
        self.assertEqual(result[0], Outcome.MINUTES_MISSING)
        result, calls, _ = self.go(supported=False)
        self.assertEqual(result[0], Outcome.MINUTES_TOO_OLD)
        self.assertEqual(calls, [])

    def test_every_outcome_has_a_message(self):
        for outcome in Outcome:
            self.assertTrue(message_for(outcome, "KPro"))
        self.assertIn('"KPro"', message_for(Outcome.SAVED, "KPro"))


class ReadCustomWordsTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "settings_store.json"

    def test_reads_words(self):
        self.path.write_text(json.dumps({"settings": {"custom_words": ["KPro", "Kahar"]}}))
        self.assertEqual(read_custom_words(self.path), ["KPro", "Kahar"])

    def test_missing_file_gives_empty_list(self):
        self.assertEqual(read_custom_words(self.path), [])

    def test_malformed_content_gives_empty_list(self):
        for text in (
            "{not json",
            "[]",
            json.dumps({"settings": {}}),
            json.dumps({"settings": {"custom_words": "KPro"}}),
        ):
            with self.subTest(text=text):
                self.path.write_text(text)
                self.assertEqual(read_custom_words(self.path), [])

    def test_non_string_entries_are_dropped(self):
        self.path.write_text(json.dumps({"settings": {"custom_words": ["KPro", 3, None]}}))
        self.assertEqual(read_custom_words(self.path), ["KPro"])


if __name__ == "__main__":
    unittest.main()
