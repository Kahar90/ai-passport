"""Dictation and requests share one Passport without cancelling each other."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import passport
from bridge import config
from bridge.ask import AskResult
from bridge.ask_panel import MAX_TALK_PX, AskPanel
from bridge.direct import (
    MIN_KEPT_FRAMES,
    MIN_SPOKEN_FRAMES,
    DirectControl,
    DirectPipeline,
    DirectSink,
)
from bridge.overlay import EDIT_RESULTS, pill_view
from bridge.progress import DictationProgress
from bridge.protocol import (
    FAILED_NO_SPEECH,
    TYPE_AUDIO,
    TYPE_CANCEL,
    TYPE_DONE,
    TYPE_END,
    TYPE_START,
    DictationStatus,
    Packet,
)
from bridge.session import Receiver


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

    def test_a_new_request_leaves_the_older_one_alone(self):
        control, sink = make_control(Pipeline())
        first = self.ask(control, sink)
        second = self.ask(control, sink)
        self.assertTrue(first())
        self.assertTrue(second())
        control.press_edit()
        control.abort()  # only the one that is being recorded
        self.assertTrue(first() and second())
        control.shutdown()
        self.assertFalse(first() or second())


class FailedRequestTests(unittest.TestCase):
    def notices(self, shown, reason=0):
        told = []
        launcher = passport.TrayLauncher(ask_controller=SimpleNamespace(failure_shown=True))
        launcher.set_on_notify(lambda message, _title: told.append(message))
        launcher.handle_dictation_status(DictationStatus.EDITING)
        launcher._ask_controller.failure_shown |= shown
        launcher.handle_dictation_status(DictationStatus.EDIT_FAILED(reason))
        return len(told)

    def test_a_failure_is_told_once(self):
        self.assertEqual(self.notices(shown=False), 1)
        self.assertEqual(self.notices(shown=True), 0)  # the panel has it
        self.assertEqual(self.notices(False, FAILED_NO_SPEECH), 0)  # the pill has it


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


class TapTests(unittest.TestCase):
    def press(self, frames):
        submitted, sent = [], []
        pipeline = Pipeline()
        pipeline.submit = lambda *args, **_kwargs: submitted.append(args) or True
        sink = DirectSink(pipeline)
        focus = SimpleNamespace(current=lambda: 7)
        control = DirectControl(
            sink, focus, SimpleNamespace(send=sent.append), pipeline=pipeline
        )
        receiver = Receiver(sink, control)
        receiver.receive(Packet(TYPE_START, 9, 0), 1.0)
        for sequence in range(frames):
            receiver.receive(Packet(TYPE_AUDIO, 9, sequence, b"\x01"), 1.0)
        receiver.receive(Packet(TYPE_END, 9, frames), 1.1)
        return len(submitted), [packet.type for packet in sent]

    def test_an_accidental_tap_is_dropped_and_frees_the_passport_at_once(self):
        submitted, sent = self.press(MIN_SPOKEN_FRAMES - 1)
        self.assertEqual(submitted, 0)
        self.assertEqual(sent[-1], TYPE_CANCEL)
        submitted, sent = self.press(MIN_SPOKEN_FRAMES)
        self.assertEqual(submitted, 1)
        self.assertIn(TYPE_DONE, sent)


class NewPipelineTests(unittest.TestCase):
    """Switching the mode replaces the pipeline while the Ask panel is open."""

    def make(self):
        shown = []
        panel = SimpleNamespace(
            show=lambda view, activate=False: shown.append(view), close=lambda: None
        )
        controller = passport.AskPanelController(
            None, 1.0, panel_factory=lambda _act: panel, post=lambda work: work()
        )
        pipelines = [
            DirectPipeline(Decoder(), None, None, None, on_conversation=controller, companion=True)
            for _ in range(2)
        ]
        for pipeline in pipelines:
            self.addCleanup(pipeline.close)
            pipeline._has_brain = lambda: True
        controller.attach_pipeline(pipelines[0])
        pipelines[0].start_companion_conversation(0)
        controller._apply(("open", pipelines[0].conversation), True)
        controller._apply(("typed_submit", "Why?"), False)
        return controller, pipelines, shown

    def test_a_stopped_answer_gives_the_box_back_and_the_chat_goes_on(self):
        controller, (old, new), shown = self.make()
        self.assertTrue(shown[-1].busy)
        old.close()
        self.assertFalse(shown[-1].busy)
        self.assertEqual(shown[-1].error, passport.INTERRUPTED_TEXT)
        controller.attach_pipeline(new)
        self.assertIs(new.conversation, shown[-1].conversation)

    def test_an_answer_that_outlives_its_pipeline_is_shown(self):
        controller, (old, new), shown = self.make()
        controller.attach_pipeline(new)
        result = AskResult("answer", "Because.")
        done = old.conversation.after("Why?", result)
        controller.on_conversation(done, result)
        self.assertFalse(shown[-1].busy)
        self.assertEqual(shown[-1].latest_turn.answer, "Because.")
        self.assertIs(new.conversation, done)

    def test_an_answer_to_an_older_chat_stays_hidden(self):
        controller, (old, new), shown = self.make()
        controller.attach_pipeline(new)
        new.end_conversation()
        new.start_companion_conversation(0)
        controller._apply(("open", new.conversation), True)
        result = AskResult("answer", "Late.")
        controller.on_conversation(old.conversation.after("Why?", result), result)
        self.assertIsNone(shown[-1].latest_turn)


class SavedSettingsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "config.json"

    def test_a_damaged_file_falls_back_to_the_last_good_save(self):
        config.save(config.Config("Desk", "cable", True, True), self.path)
        good = config.load(self.path)
        for damage in (b"", b'{"name": "De', b"[1, 2]", bytes(range(256)), b"\0" * 64):
            with self.subTest(damage=damage[:8]):
                self.path.write_bytes(damage)
                self.assertEqual(config.load(self.path), good)
        self.path.unlink()
        self.assertIsNone(config.load(self.path), "a removed file means a fresh start")

    def test_one_wrong_value_does_not_ask_for_setup_again(self):
        self.path.write_text('{"name": "Desk", "mode": "banana", "polish": 3}')
        self.assertEqual(config.load(self.path), config.Config("Desk"))

    def test_a_byte_order_mark_from_notepad_is_fine(self):
        self.path.write_bytes(b'\xef\xbb\xbf{"name": "Desk"}')
        self.assertEqual(config.load(self.path), config.Config("Desk"))

    def test_settings_that_cannot_be_read_ask_for_setup(self):
        for text in ('{"name": 5}', '{"name": null}', '{"name": ' + "[" * 100000):
            with self.subTest(text=text[:12]):
                self.path.write_text(text)
                self.assertIsNone(config.load(self.path))

    def test_settings_from_an_older_version_get_a_backup(self):
        self.path.write_text('{"name": "Desk", "ask": false}')
        config.keep_backup(self.path)
        self.path.write_text("{")
        config.keep_backup(self.path)
        self.assertEqual(config.read_raw(self.path), {"name": "Desk", "ask": False})

    def test_saving_keeps_the_other_keys(self):
        self.path.write_text('{"name": "Desk", "ask": false}')
        config.save(config.Config("Lap"), self.path)
        self.assertIs(config.read_raw(self.path)["ask"], False)


class LongTalkTests(unittest.TestCase):
    def test_a_long_talk_stays_below_the_tallest_window_windows_can_draw(self):
        heights = [9000, 200, 40000, 12000]
        placed = []
        panel = AskPanel.__new__(AskPanel)
        panel._docked = False
        panel._show_all = None
        panel._answers = {}
        panel.px = int
        panel._answer_line_px = lambda: 20
        panel._talk_view_px = lambda: 900
        panel._answer_height = lambda _widget, answer: heights[int(answer)]
        widget = SimpleNamespace(
            bind=lambda *_: None, unbind=lambda *_: None, yview_moveto=lambda *_: None
        )
        holder = SimpleNamespace(configure=lambda height: placed.append(height))
        panel._texts = [(widget, holder, str(n), None) for n in range(4)]
        panel._fit_texts()
        self.assertEqual(placed, [900, 200, 900, 900])
        self.assertLess(sum(placed), MAX_TALK_PX)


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
