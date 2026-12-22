"""Dictation and requests share one Passport without cancelling each other."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from bridge.direct import MIN_KEPT_FRAMES, DirectControl, DirectPipeline, DirectSink
from bridge.overlay import EDIT_RESULTS, pill_view
from bridge.progress import DictationProgress


class Decoder:
    def reset(self):
        pass

    def decode(self, _frame):
        return b"\x01\x00" * 960


class Pipeline:
    busy = dictation_busy = ask_busy = any_busy = False

    def __init__(self):
        self.edits, self.cancels = [], 0

    def submit_edit(self, frames, token, snapshot, validator, **_extra):
        self.edits.append(lambda: validator(token))
        return True

    def submit(self, *_args, **_kwargs):
        return True

    def cancel_fast(self):
        self.cancels += 1


def make_control(pipeline):
    selection = SimpleNamespace(capture=lambda: SimpleNamespace(text="hello"))
    focus = SimpleNamespace(current=lambda: 7)
    outbound = SimpleNamespace(send=lambda packet: None)
    sink = DirectSink(pipeline)
    return DirectControl(sink, focus, outbound, pipeline=pipeline, selection=selection), sink


class SideBySideTests(unittest.TestCase):
    def ask(self, control, sink):
        self.assertTrue(control.press_edit())
        sink.write(b"\x01")
        sink.flush()
        return control._pipeline.edits[-1]

    def test_dictating_keeps_a_request_that_is_being_answered(self):
        pipeline = Pipeline()
        control, sink = make_control(pipeline)
        alive = self.ask(control, sink)
        pipeline.ask_busy = pipeline.any_busy = True
        control.press()
        self.assertTrue(alive())
        control.abort()  # the user cancels the dictation, not the request
        self.assertTrue(alive())
        self.assertEqual(pipeline.cancels, 0)

    def test_a_new_request_replaces_an_older_one(self):
        control, sink = make_control(Pipeline())
        first = self.ask(control, sink)
        second = self.ask(control, sink)
        self.assertFalse(first())
        self.assertTrue(second())
        control.shutdown()
        self.assertFalse(second())


class LostRecordingTests(unittest.TestCase):
    def lose(self, frames, edit):
        with tempfile.TemporaryDirectory() as folder:
            events = []
            pipeline = DirectPipeline(
                Decoder(), None, None, None, failed_dir=Path(folder),
                on_status=lambda name, number: events.append((name, number)),
            )
            pipeline.keep_interrupted((b"\x01",) * frames, edit)
            pipeline.close()
            return events, len(list(Path(folder).glob("*.wav")))

    def test_a_dictation_is_kept_and_a_request_is_only_reported(self):
        self.assertEqual(self.lose(20, False), ([("recording_lost", 1)], 1))
        self.assertEqual(self.lose(20, True), ([("recording_lost", 0)], 0))

    def test_a_tap_is_not_worth_a_message(self):
        self.assertEqual(self.lose(MIN_KEPT_FRAMES - 1, False), ([], 0))


class EveryEndingShowsTests(unittest.TestCase):
    def test_the_pill_accepts_every_result_it_can_show(self):
        for outcome, words in EDIT_RESULTS.items():
            with self.subTest(outcome=outcome):
                progress = DictationProgress(clock=time.monotonic)
                job = progress._begin_transcription(edit=True)
                progress._enter_thinking(job)
                done = "edited" if outcome in ("updated", "answered", "copied") else "edit_failed"
                progress._finish(job, done, outcome)
                self.assertEqual(pill_view(progress.snapshot()).label, words[0])


if __name__ == "__main__":
    unittest.main()
