import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import struct
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from bridge.ask import AskConversation, AskImage, AskResult
from bridge.audio import AudioError
from bridge.direct import (
    MAX_DICTATIONS,
    DirectControl,
    DirectError,
    DirectPipeline,
    DirectSink,
    MinutesNotFoundError,
    OverlapError,
    TranscriptionError,
    needs_space,
)
from bridge.protocol import (
    DictationStatus,
    FAILED_AUDIO_ERROR,
    FAILED_FOCUS_CHANGED,
    FAILED_MINUTES_NOT_FOUND,
    FAILED_NO_SPEECH,
    FAILED_OTHER,
    FAILED_PASTE_ERROR,
    FAILED_TIMEOUT,
    Packet,
    TYPE_DONE,
    TYPE_STATUS,
    TASK_DONE,
    TASK_FAILED,
    TASK_PARTIAL,
    TASK_STOPPED,
    status_packet,
)
from bridge.status import status_from_direct_event, status_from_task_event
from bridge.tests.hermes_fakes import FakeHermesAsker


class FakeDecoder:
    def __init__(self, fail=False):
        self.fail = fail
        self.resets = 0
        self.decodes = 0

    def reset(self):
        self.resets += 1

    def decode(self, payload):
        if self.fail:
            raise AudioError("bad frame")
        self.decodes += 1
        return struct.pack("<h", 1000)


class FakeTranscriber:
    def __init__(self, text="result", error=None, block=None):
        self.text = text
        self.error = error
        self.block = block
        self.paths = []
        self.existed = []

    def transcribe(self, path):
        self.paths.append(path)
        self.existed.append(os.path.isfile(path))
        if self.block is not None:
            self.block()
        if self.error is not None:
            raise self.error
        return self.text


class FakePaster:
    def __init__(self, error=None):
        self.error = error
        self.texts = []

    def paste(self, text):
        if self.error is not None:
            raise self.error
        self.texts.append(text)


class FakeFocus:
    def __init__(self, hwnd=7):
        self.hwnd = hwnd

    def current(self):
        return self.hwnd


class TouchedFocus(FakeFocus):
    def __init__(self, touched):
        super().__init__()
        self.touched = touched

    def clock(self):
        return 1000

    def untouched_since(self, moment):
        assert moment == 1000
        return not self.touched


class PipelineTests(unittest.TestCase):
    def make(
        self,
        temp_dir=None,
        transcriber=None,
        paster=None,
        focus=None,
        decoder=None,
        max_frames=None,
        dictation_statuses=None,
    ):
        statuses = []
        kwargs = {}
        if max_frames is not None:
            kwargs["max_frames"] = max_frames
        if dictation_statuses is not None:
            kwargs["on_dictation_status"] = dictation_statuses.append
        pipeline = DirectPipeline(
            decoder or FakeDecoder(),
            transcriber or FakeTranscriber(),
            paster or FakePaster(),
            focus or FakeFocus(),
            on_status=lambda name, number: statuses.append((name, number)),
            temp_dir=temp_dir,
            **kwargs,
        )
        return pipeline, statuses

    def test_success_pastes_and_removes_temp_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            transcriber = FakeTranscriber(text="hello")
            paster = FakePaster()
            pipeline, statuses = self.make(temp_dir=tmp, transcriber=transcriber, paster=paster)
            self.assertTrue(pipeline.submit([b"\x01", b"\x02"], 1, 7, lambda t: True))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(paster.texts, ["hello"])
            self.assertIn(("pasted", 5), statuses)
            self.assertEqual(transcriber.existed, [True])
            self.assertFalse(os.path.exists(transcriber.paths[0]))
            self.assertEqual(os.listdir(tmp), [])
            self.assertFalse(pipeline.busy)
            pipeline.close()

    def test_fast_session_success_skips_decode_and_wav_write(self):
        class FakeSession:
            failure = 0
            segment_count = 3

            def is_cancelled(self):
                return False

            def cancel(self):
                pass

            def wait_result(self, timeout=None):
                return "fast text"

        with tempfile.TemporaryDirectory() as tmp:
            decoder = FakeDecoder()
            transcriber = FakeTranscriber(text="file text")
            paster = FakePaster()
            pipeline, statuses = self.make(
                temp_dir=tmp, decoder=decoder, transcriber=transcriber, paster=paster
            )
            self.assertTrue(
                pipeline.submit([b"\x01", b"\x02"], 1, 7, lambda t: True, session=FakeSession())
            )
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(paster.texts, ["fast text"])
            self.assertEqual(decoder.decodes, 0)
            self.assertEqual(transcriber.paths, [])
            self.assertEqual(os.listdir(tmp), [])
            self.assertIn(("fast_segments", 3), statuses)
            pipeline.close()

    def test_fast_session_fallback_decodes_and_writes_wav(self):
        class FakeSession:
            failure = 2
            segment_count = 0

            def is_cancelled(self):
                return False

            def cancel(self):
                pass

            def wait_result(self, timeout=None):
                return None

        with tempfile.TemporaryDirectory() as tmp:
            decoder = FakeDecoder()
            transcriber = FakeTranscriber(text="file text")
            paster = FakePaster()
            pipeline, statuses = self.make(
                temp_dir=tmp, decoder=decoder, transcriber=transcriber, paster=paster
            )
            self.assertTrue(
                pipeline.submit([b"\x01"], 1, 7, lambda t: True, session=FakeSession())
            )
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(paster.texts, ["file text"])
            self.assertEqual(decoder.decodes, 1)
            self.assertEqual(len(transcriber.paths), 1)
            self.assertIn(("fast_fallback", 2), statuses)
            pipeline.close()

    def test_silent_fast_session_is_not_heard_a_second_time(self):
        class FakeSession:
            failure = 2
            segment_count = 0
            silent = True

            def is_cancelled(self):
                return False

            def cancel(self):
                pass

            def wait_result(self, timeout=None):
                return None

        transcriber = FakeTranscriber(text="file text")
        paster = FakePaster()
        pipeline, statuses = self.make(transcriber=transcriber, paster=paster)
        self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda t: True, session=FakeSession()))
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual((transcriber.paths, paster.texts), ([], []))
        self.assertIn("empty_text", [name for name, _ in statuses])
        pipeline.close()

    def dictate_twice(self, focus, texts=("One.", "Two."), window=7):
        paster = FakePaster()
        transcriber = FakeTranscriber(text=texts[0])
        pipeline, _ = self.make(transcriber=transcriber, paster=paster, focus=focus)
        self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda t: True))
        self.assertTrue(pipeline.wait_idle(5.0))
        focus.hwnd, transcriber.text = window, texts[1]
        self.assertTrue(pipeline.submit([b"\x01"], 2, window, lambda t: True))
        self.assertTrue(pipeline.wait_idle(5.0))
        pipeline.close()
        return paster.texts

    def test_a_dictation_right_behind_another_starts_with_a_space(self):
        self.assertEqual(self.dictate_twice(TouchedFocus(False)), ["One.", " Two."])

    def test_no_space_once_the_user_typed_or_clicked(self):
        self.assertEqual(self.dictate_twice(TouchedFocus(True)), ["One.", "Two."])

    def test_no_space_in_another_window(self):
        self.assertEqual(self.dictate_twice(TouchedFocus(False), window=9), ["One.", "Two."])

    def test_no_space_when_the_focus_cannot_tell(self):
        self.assertEqual(self.dictate_twice(FakeFocus()), ["One.", "Two."])

    def test_which_texts_need_a_space(self):
        for before, text, expected in (
            (".", "Next", True),
            ("d", "and", True),
            (".", "\"Quoted", True),
            ("\u0629", "\u0648", True),  # Arabic
            ("", "First", False),
            ("\n", "Next", False),
            ("d", ", and", False),
            ("d", ".", False),
            ("(", "inside", False),
            ("\u3002", "\u4f60", False),  # Chinese
            ("\u0e01", "\u0e02", False),  # Thai
        ):
            with self.subTest(before=before, text=text):
                self.assertEqual(needs_space(before, text), expected)

    def test_focus_change_skips_paste(self):
        transcriber = FakeTranscriber()
        paster = FakePaster()
        pipeline, statuses = self.make(transcriber=transcriber, paster=paster, focus=FakeFocus(8))
        self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda t: True))
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(transcriber.paths, [])
        self.assertEqual(paster.texts, [])
        self.assertIn(("focus_changed", 0), statuses)
        pipeline.close()

    def test_no_paste_in_a_window_that_came_up_during_the_wait_for_alt_tab(self):
        paster, focus = FakePaster(), FakeFocus(7)
        paster.ready = lambda: setattr(focus, "hwnd", 9)
        pipeline, statuses = self.make(paster=paster, focus=focus)
        self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda t: True))
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(paster.texts, [])
        self.assertIn(("focus_changed", 0), statuses)
        pipeline.close()

    def test_zero_hwnd_skips_paste(self):
        pipeline, statuses = self.make(focus=FakeFocus(0))
        self.assertTrue(pipeline.submit([b"\x01"], 1, 0, lambda t: True))
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertIn(("focus_changed", 0), statuses)
        pipeline.close()

    def test_cancelled_validator_skips_paste(self):
        transcriber = FakeTranscriber()
        pipeline, statuses = self.make(transcriber=transcriber)
        self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda t: False))
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(transcriber.paths, [])
        self.assertIn(("cancelled", 0), statuses)
        pipeline.close()

    def test_dictations_wait_in_line_up_to_a_limit(self):
        started = threading.Event()
        release = threading.Event()

        def block():
            started.set()
            release.wait(5.0)

        transcriber = FakeTranscriber(block=block)
        paster = FakePaster()
        pipeline, statuses = self.make(transcriber=transcriber, paster=paster)
        self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda t: True))
        self.assertTrue(started.wait(5.0))
        self.assertTrue(pipeline.busy)
        for token in range(2, MAX_DICTATIONS + 1):
            self.assertFalse(pipeline.dictation_full)
            self.assertTrue(pipeline.submit([b"\x02"], token, 7, lambda t: True))
        self.assertTrue(pipeline.dictation_full)
        self.assertFalse(pipeline.submit([b"\x02"], 9, 7, lambda t: True))
        self.assertIn(("overlap_skipped", 0), statuses)
        release.set()
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertFalse(pipeline.busy)
        self.assertEqual(len(paster.texts), MAX_DICTATIONS)
        pipeline.close()

    def test_submit_validation(self):
        pipeline, _ = self.make()
        self.assertFalse(pipeline.submit([], 1, 7))
        self.assertFalse(pipeline.submit([b""], 1, 7))
        self.assertFalse(pipeline.submit([b"x" * 121], 1, 7))
        pipeline.close()
        bounded, _ = self.make(max_frames=2)
        self.assertFalse(bounded.submit([b"\x01"] * 3, 1, 7))
        bounded.close()

    def test_transcribe_error_reports_numeric_code(self):
        error = TranscriptionError("Minutes exited with code 5", 5)
        pipeline, statuses = self.make(transcriber=FakeTranscriber(error=error))
        self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda t: True))
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertIn(("transcribe_error", 5), statuses)
        pipeline.close()

    def test_decode_error_empty_text_and_paste_error(self):
        pipeline, statuses = self.make(decoder=FakeDecoder(fail=True))
        pipeline.submit([b"\x01"], 1, 7, lambda t: True)
        pipeline.wait_idle(5.0)
        self.assertIn(("decode_error", 0), statuses)

        pipeline, statuses = self.make(transcriber=FakeTranscriber(text=""))
        pipeline.submit([b"\x01"], 1, 7, lambda t: True)
        pipeline.wait_idle(5.0)
        self.assertIn(("empty_text", 0), statuses)

        pipeline, statuses = self.make(paster=FakePaster(error=RuntimeError("no")))
        pipeline.submit([b"\x01"], 1, 7, lambda t: True)
        pipeline.wait_idle(5.0)
        self.assertIn(("paste_error", 0), statuses)

    def test_close_rejects_new_jobs(self):
        pipeline, _ = self.make()
        pipeline.close()
        self.assertFalse(pipeline.submit([b"\x01"], 1, 7, lambda t: True))


class StatusMappingTests(unittest.TestCase):
    def test_a_task_shows_on_the_device_from_start_to_end(self):
        self.assertEqual(status_from_direct_event("task", 0), DictationStatus.TASK_WORKING)
        expected = {
            "task_started": DictationStatus.TASK_WORKING,
            "task_note": DictationStatus.TASK_WORKING,
            "task_resumed": DictationStatus.TASK_WORKING,
            "task_confirm": DictationStatus.TASK_WAITING,
            "task_waiting": DictationStatus.TASK_WAITING,
            "task_done": DictationStatus.TASK_ENDED(TASK_DONE),
            "task_partial": DictationStatus.TASK_ENDED(TASK_PARTIAL),
            "task_stopped": DictationStatus.TASK_ENDED(TASK_STOPPED),
            "task_failed": DictationStatus.TASK_ENDED(TASK_FAILED),
        }
        for name, status in expected.items():
            self.assertEqual(status_from_task_event(name), status, name)
        for name in ("task_seconds", "task_calls", "task_opened", "task_stop_press"):
            self.assertIsNone(status_from_task_event(name))
        self.assertEqual(DictationStatus.TASK_ENDED(TASK_STOPPED).sequence, (14 << 24) | 2)
        with self.assertRaises(ValueError):
            DictationStatus.TASK_ENDED(4)
        with self.assertRaises(ValueError):
            DictationStatus(12, 1)

    def test_maps_every_direct_event(self):
        self.assertEqual(
            status_from_direct_event("transcribing", 0), DictationStatus.TRANSCRIBING
        )
        self.assertIsNone(status_from_direct_event("cancelled", 0))
        self.assertEqual(status_from_direct_event("pasted", 12), DictationStatus.TYPED(12))
        self.assertEqual(
            status_from_direct_event("minutes_not_found"),
            DictationStatus.FAILED(FAILED_MINUTES_NOT_FOUND),
        )
        self.assertEqual(
            status_from_direct_event("transcribe_error", 124),
            DictationStatus.FAILED(FAILED_TIMEOUT),
        )
        for code in (0, 5, 999):
            self.assertEqual(
                status_from_direct_event("transcribe_error", code),
                DictationStatus.FAILED(FAILED_OTHER),
            )
        self.assertEqual(
            status_from_direct_event("focus_changed"),
            DictationStatus.FAILED(FAILED_FOCUS_CHANGED),
        )
        for name in ("empty_audio", "empty_text"):
            self.assertEqual(
                status_from_direct_event(name), DictationStatus.FAILED(FAILED_NO_SPEECH)
            )
        for name in ("decode_error", "audio_error"):
            self.assertEqual(
                status_from_direct_event(name),
                DictationStatus.FAILED(FAILED_AUDIO_ERROR),
            )
        self.assertEqual(
            status_from_direct_event("paste_error"),
            DictationStatus.FAILED(FAILED_PASTE_ERROR),
        )
        for name in (
            "temp_error",
            "invalid_text",
            "internal_error",
            "overlap_skipped",
        ):
            self.assertEqual(
                status_from_direct_event(name), DictationStatus.FAILED(FAILED_OTHER)
            )

    def test_timing_events_are_not_failures(self):
        # A ▼ request reports how long the screenshot took; that is not a result.
        for name in ("screen_ms", "used_screen", "fast_segments", "unknown", ""):
            self.assertIsNone(status_from_direct_event(name, 77), name)


class DictationStatusFlowTests(unittest.TestCase):
    def make(
        self,
        temp_dir=None,
        transcriber=None,
        paster=None,
        focus=None,
        decoder=None,
        dictation_statuses=None,
    ):
        statuses = []
        kwargs = {}
        if dictation_statuses is not None:
            kwargs["on_dictation_status"] = dictation_statuses.append
        pipeline = DirectPipeline(
            decoder or FakeDecoder(),
            transcriber or FakeTranscriber(),
            paster or FakePaster(),
            focus or FakeFocus(),
            on_status=lambda name, number: statuses.append((name, number)),
            temp_dir=temp_dir,
            **kwargs,
        )
        return pipeline, statuses

    def test_success_emits_transcribing_then_typed_length(self):
        with tempfile.TemporaryDirectory() as tmp:
            statuses = []
            pipeline, _ = self.make(
                temp_dir=tmp,
                transcriber=FakeTranscriber(text="hello"),
                dictation_statuses=statuses,
            )
            self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda t: True))
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(
                statuses, [DictationStatus.TRANSCRIBING, DictationStatus.TYPED(5)]
            )
            pipeline.close()

    def test_cancelled_sends_no_dictation_status(self):
        statuses = []
        pipeline, _ = self.make(
            transcriber=FakeTranscriber(), dictation_statuses=statuses
        )
        self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda t: False))
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(statuses, [])
        pipeline.close()

    def test_failure_events_emit_failed_statuses(self):
        cases = [
            (
                {"transcriber": FakeTranscriber(error=MinutesNotFoundError("missing"))},
                [DictationStatus.TRANSCRIBING, DictationStatus.FAILED(FAILED_MINUTES_NOT_FOUND)],
            ),
            (
                {"transcriber": FakeTranscriber(error=TranscriptionError("t", 124))},
                [DictationStatus.TRANSCRIBING, DictationStatus.FAILED(FAILED_TIMEOUT)],
            ),
            (
                {"transcriber": FakeTranscriber(text="")},
                [DictationStatus.TRANSCRIBING, DictationStatus.FAILED(FAILED_NO_SPEECH)],
            ),
            (
                {"paster": FakePaster(error=RuntimeError("no"))},
                [DictationStatus.TRANSCRIBING, DictationStatus.FAILED(FAILED_PASTE_ERROR)],
            ),
            (
                {"decoder": FakeDecoder(fail=True)},
                [DictationStatus.FAILED(FAILED_AUDIO_ERROR)],
            ),
            (
                {"focus": FakeFocus(8)},
                [DictationStatus.FAILED(FAILED_FOCUS_CHANGED)],
            ),
        ]
        for kwargs, expected in cases:
            with self.subTest(expected=expected):
                statuses = []
                pipeline, _ = self.make(dictation_statuses=statuses, **kwargs)
                self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda t: True))
                self.assertTrue(pipeline.wait_idle(5.0))
                self.assertEqual(statuses, expected)
                pipeline.close()


class FakePipeline:
    def __init__(self, busy=False):
        self.busy = busy
        self.submissions = []

    def submit(self, frames, token, expected_hwnd, validator=None):
        self.submissions.append((tuple(frames), token, expected_hwnd, validator))
        return True


class DirectSinkTests(unittest.TestCase):
    def test_flush_submits_only_complete_snapshot(self):
        pipeline = FakePipeline()
        sink = DirectSink(pipeline)
        sink.write(b"\x01")
        sink.flush()
        self.assertEqual(pipeline.submissions, [])
        sink.begin(3, 9, lambda t: True)
        sink.write(b"\x01")
        sink.write(b"\x02")
        self.assertEqual(sink.buffered_frames, 2)
        self.assertEqual(pipeline.submissions, [])
        sink.flush()
        self.assertEqual(len(pipeline.submissions), 1)
        frames, token, hwnd, _ = pipeline.submissions[0]
        self.assertEqual(frames, (b"\x01", b"\x02"))
        self.assertEqual((token, hwnd), (3, 9))
        sink.flush()
        self.assertEqual(len(pipeline.submissions), 1)

    def test_overflow_drops_entire_dictation(self):
        pipeline = FakePipeline()
        sink = DirectSink(pipeline, max_frames=2)
        sink.begin(1, 7)
        sink.write(b"\x01")
        sink.write(b"\x02")
        sink.write(b"\x03")
        self.assertEqual(sink.buffered_frames, 0)
        sink.flush()
        self.assertEqual(pipeline.submissions, [])

    def test_byte_overflow_drops(self):
        pipeline = FakePipeline()
        sink = DirectSink(pipeline, max_bytes=3)
        sink.begin(1, 7)
        sink.write(b"\x01\x02")
        sink.write(b"\x03\x04")
        sink.flush()
        self.assertEqual(pipeline.submissions, [])

    def test_abort_clears_without_submit(self):
        pipeline = FakePipeline()
        sink = DirectSink(pipeline)
        sink.begin(1, 7)
        sink.write(b"\x01")
        sink.abort()
        sink.write(b"\x02")
        sink.flush()
        self.assertEqual(pipeline.submissions, [])


class FakeTaskConversation:
    def __init__(self, active=True, fail_active=False, fail_stop=False, finished_card=False):
        self.active = active
        self.finished_card = finished_card
        self.fail_active = fail_active
        self.fail_stop = fail_stop
        self.calls = []

    def task_active(self):
        if self.fail_active:
            raise RuntimeError("task state unavailable")
        return self.active

    def task_takes_notes(self):
        if self.fail_active:
            raise RuntimeError("task state unavailable")
        return self.active or self.finished_card

    def put_away_task_result(self):
        self.calls.append("put_away")
        self.finished_card = False

    def stop_task(self):
        self.calls.append("stop_task")
        if self.fail_stop:
            raise RuntimeError("stop failed")
        self.active = False


class FakeTaskPipeline:
    def __init__(self, conversation):
        self._on_conversation = conversation
        self.submissions = []
        self.edits = []

    def submit(self, frames, token, expected_hwnd, validator=None):
        self.submissions.append((tuple(frames), token, expected_hwnd))
        return True

    def submit_edit(
        self, frames, token, snapshot, validator=None, *, session=None, window=0, task_note=False
    ):
        self.edits.append((tuple(frames), token, snapshot, window, task_note))
        return True


class DirectSinkTaskTests(unittest.TestCase):
    def test_stop_press_stops_a_running_task_once(self):
        conversation = FakeTaskConversation(active=True)
        pipeline = FakeTaskPipeline(conversation)
        events = []
        sink = DirectSink(pipeline, on_event=lambda name, number: events.append((name, number)))
        self.assertTrue(sink.stop_task_press())
        self.assertEqual(conversation.calls, ["stop_task"])
        self.assertIn(("task_stop_press", 0), events)
        self.assertNotIn(("recording", 0), events)
        self.assertFalse(sink.stop_task_press())
        sink.begin(4, 9, lambda token: True)
        sink.write(b"\x03")
        sink.flush()
        self.assertEqual(conversation.calls, ["stop_task"])
        self.assertEqual(pipeline.submissions, [((b"\x03",), 4, 9)])
        self.assertEqual(events.count(("task_stop_press", 0)), 1)

    def test_press_without_active_task_keeps_dictation(self):
        conversation = FakeTaskConversation(active=False)
        pipeline = FakeTaskPipeline(conversation)
        events = []
        sink = DirectSink(pipeline, on_event=lambda name, number: events.append((name, number)))
        sink.begin(3, 9)
        sink.write(b"\x01")
        sink.flush()
        self.assertEqual(conversation.calls, [])
        self.assertNotIn(("task_stop_press", 0), events)
        self.assertEqual(pipeline.submissions, [((b"\x01",), 3, 9)])

    def test_edit_press_during_a_task_talks_to_it(self):
        conversation = FakeTaskConversation(active=True)
        pipeline = FakeTaskPipeline(conversation)
        events = []
        sink = DirectSink(pipeline, on_event=lambda name, number: events.append((name, number)))
        snapshot = SimpleNamespace(text="hello", editable=True)
        sink.begin_edit(5, snapshot, lambda token: True, window=11)
        self.assertEqual(conversation.calls, [])
        self.assertTrue(conversation.active)
        self.assertIn(("recording_edit", 0), events)
        sink.write(b"\x01")
        sink.flush()
        self.assertEqual(pipeline.submissions, [])
        self.assertEqual(pipeline.edits, [((b"\x01",), 5, snapshot, 11, True)])

    def test_edit_press_on_a_finished_task_card_follows_up(self):
        conversation = FakeTaskConversation(active=False, finished_card=True)
        pipeline = FakeTaskPipeline(conversation)
        sink = DirectSink(pipeline)
        snapshot = SimpleNamespace(text="", editable=False)
        sink.begin_edit(5, snapshot, lambda token: True, window=11)
        sink.write(b"\x01")
        sink.flush()
        self.assertEqual(pipeline.edits, [((b"\x01",), 5, snapshot, 11, True)])

    def test_selected_text_with_a_finished_card_is_a_new_request(self):
        conversation = FakeTaskConversation(active=False, finished_card=True)
        pipeline = FakeTaskPipeline(conversation)
        sink = DirectSink(pipeline)
        snapshot = SimpleNamespace(text="Tokyo forecast", editable=True)
        sink.begin_edit(5, snapshot, lambda token: True, window=11)
        sink.write(b"\x01")
        sink.flush()
        self.assertEqual(pipeline.edits, [((b"\x01",), 5, snapshot, 11, False)])
        self.assertEqual(conversation.calls, ["put_away"])

    def test_selected_text_still_steers_a_running_task(self):
        conversation = FakeTaskConversation(active=True)
        pipeline = FakeTaskPipeline(conversation)
        sink = DirectSink(pipeline)
        snapshot = SimpleNamespace(text="Tokyo forecast", editable=True)
        sink.begin_edit(5, snapshot, lambda token: True, window=11)
        sink.write(b"\x01")
        sink.flush()
        self.assertEqual(pipeline.edits, [((b"\x01",), 5, snapshot, 11, True)])
        self.assertEqual(conversation.calls, [])

    def test_up_press_on_a_finished_task_card_is_dictation(self):
        conversation = FakeTaskConversation(active=False, finished_card=True)
        pipeline = FakeTaskPipeline(conversation)
        sink = DirectSink(pipeline)
        sink.begin(3, 9)
        sink.write(b"\x01")
        sink.flush()
        self.assertEqual(conversation.calls, [])
        self.assertEqual(pipeline.submissions, [((b"\x01",), 3, 9)])

    def test_edit_press_without_a_task_is_an_edit(self):
        conversation = FakeTaskConversation(active=False)
        pipeline = FakeTaskPipeline(conversation)
        sink = DirectSink(pipeline)
        snapshot = SimpleNamespace(text="hello", editable=True)
        sink.begin_edit(5, snapshot, lambda token: True, window=11)
        sink.write(b"\x01")
        sink.flush()
        self.assertEqual(pipeline.edits, [((b"\x01",), 5, snapshot, 11, False)])

    def test_task_hook_errors_do_not_break_voice_input(self):
        conversation = FakeTaskConversation(active=True, fail_active=True)
        pipeline = FakeTaskPipeline(conversation)
        events = []
        sink = DirectSink(pipeline, on_event=lambda name, number: events.append((name, number)))
        self.assertFalse(sink.stop_task_press())
        sink.begin(1, 7)
        sink.write(b"\x01")
        sink.flush()
        self.assertNotIn(("task_stop_press", 0), events)
        self.assertEqual(pipeline.submissions, [((b"\x01",), 1, 7)])
        conversation = FakeTaskConversation(active=True, fail_stop=True)
        pipeline = FakeTaskPipeline(conversation)
        events = []
        sink = DirectSink(pipeline, on_event=lambda name, number: events.append((name, number)))
        self.assertTrue(sink.stop_task_press())
        self.assertEqual(conversation.calls, ["stop_task"])
        self.assertIn(("task_stop_press", 0), events)

    def test_edit_without_task_support_still_submits(self):
        pipeline = FakePipeline()
        sink = DirectSink(pipeline)
        snapshot = SimpleNamespace(text="hello", editable=True)
        calls = []

        def submit_edit(frames, token, snap, validator=None, *, session=None, window=0):
            calls.append((tuple(frames), token, snap, window))
            return True

        pipeline.submit_edit = submit_edit
        sink.begin_edit(6, snapshot, None, window=1)
        sink.write(b"\x02")
        sink.flush()
        self.assertEqual(calls, [((b"\x02",), 6, snapshot, 1)])


class FakeSink:
    def __init__(self):
        self.begins = []
        self.aborts = 0

    def begin(self, token, hwnd, validator):
        self.begins.append((token, hwnd, validator))

    def abort(self):
        self.aborts += 1


class FakeOutbound:
    def __init__(self):
        self.sent = []

    def send(self, packet):
        self.sent.append(packet)


class DirectControlTests(unittest.TestCase):
    def test_press_release_abort_and_validator(self):
        sink = FakeSink()
        focus = FakeFocus(9)
        control = DirectControl(sink, focus, FakeOutbound())
        control.press()
        self.assertEqual(control.presses, 1)
        token, hwnd, validator = sink.begins[0]
        self.assertEqual((token, hwnd), (1, 9))
        self.assertTrue(validator(token))
        self.assertFalse(validator(token + 1))
        control.release()
        self.assertEqual(control.releases, 1)
        control.abort()
        self.assertEqual(sink.aborts, 1)
        self.assertEqual(control.aborts, 1)
        self.assertFalse(validator(token))
        control.send("pkt")
        self.assertEqual(control._outbound.sent, ["pkt"])

    def test_overlap_rejected_before_begin(self):
        sink = FakeSink()
        pipeline = FakePipeline(busy=True)
        control = DirectControl(sink, FakeFocus(), FakeOutbound(), pipeline=pipeline)
        with self.assertRaises(OverlapError):
            control.press()
        self.assertEqual(control.presses, 0)
        self.assertEqual(sink.begins, [])
        pipeline.busy = False
        control.press()
        self.assertEqual(control.presses, 1)

    def test_a_new_press_keeps_the_earlier_dictation(self):
        control = DirectControl(FakeSink(), FakeFocus(), FakeOutbound())
        control.press()
        control.press()
        self.assertTrue(control.is_valid(1))
        control.abort()
        self.assertTrue(control.is_valid(1))
        self.assertFalse(control.is_valid(2))
        control.press()
        self.assertTrue(control.is_valid(3))
        self.assertFalse(control.is_valid(2))

    def test_shutdown_and_closed_press(self):
        sink = FakeSink()
        control = DirectControl(sink, FakeFocus(), FakeOutbound())
        control.press()
        control.link_lost()
        self.assertEqual(sink.aborts, 1)
        control.force_release()
        self.assertEqual(sink.aborts, 2)
        control.shutdown()
        self.assertEqual(sink.aborts, 3)
        with self.assertRaises(DirectError):
            control.press()
        self.assertFalse(control.is_valid(1))

    def test_send_status_uses_session_from_done(self):
        outbound = FakeOutbound()
        control = DirectControl(FakeSink(), FakeFocus(), outbound)
        control.send_status(DictationStatus.TYPED(3))
        self.assertEqual(outbound.sent, [])
        control.send(Packet(TYPE_DONE, 5, 2))
        control.send_status(DictationStatus.TYPED(3))
        self.assertEqual(outbound.sent[0], Packet(TYPE_DONE, 5, 2))
        self.assertEqual(outbound.sent[1], status_packet(5, DictationStatus.TYPED(3)))
        self.assertEqual(outbound.sent[1].type, TYPE_STATUS)
        self.assertEqual(outbound.sent[1].session, 5)

    def test_abort_and_loss_clear_session_before_status(self):
        for action in ("abort", "link_lost", "force_release", "shutdown"):
            with self.subTest(action=action):
                outbound = FakeOutbound()
                control = DirectControl(FakeSink(), FakeFocus(), outbound)
                control.send(Packet(TYPE_DONE, 5, 2))
                getattr(control, action)()
                control.send_status(DictationStatus.TYPED(1))
                self.assertEqual(len(outbound.sent), 1)


class _FakeDecoder:
    def reset(self):
        pass

    def decode(self, frame):
        return b"\x00\x00"


class _FakeTranscriber:
    def __init__(self, text="make it formal"):
        self.text = text
        self.paths = []

    def transcribe(self, path):
        self.paths.append(path)
        return self.text


class _FakeSelection:
    def __init__(self, text="hello", editable=True):
        self.snapshot = SimpleNamespace(text=text, editable=editable)
        self.replaces = []

    def replace(self, snapshot, text):
        self.replaces.append((snapshot, text))
        return True


class _FakeFocus:
    def __init__(self, hwnd=7):
        self.hwnd = hwnd

    def current(self):
        return self.hwnd


class _FakePaster:
    def paste(self, text):
        raise AssertionError("paste must not run for asks")


class _FakeAsker:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.payloads = []

    def ask(self, payload, on_progress=None):
        self.payloads.append(payload)
        if not self.results:
            raise AssertionError("missing fake result")
        return self.results.pop(0)

    def cancel(self):
        pass


class _RecordingConversation:
    """A controller that records events and serves the Hermes asker."""

    def __init__(self, asker=None, target="hermes-target"):
        self.companion_events = []
        self.ask_states = []
        self.pipeline = None
        self._asker = asker
        self._target = target

    def attach_pipeline(self, pipeline):
        self.pipeline = pipeline

    def detach_pipeline(self, pipeline):
        if self.pipeline is pipeline:
            self.pipeline = None

    def hermes_asker(self):
        return self._asker

    def resolve_desktop_target(self, snapshot=None):
        return self._target

    def on_companion_event(self, name, data):
        self.companion_events.append((name, dict(data)))

    def on_ask_state(self, state, question):
        self.ask_states.append((state, question))

    def web_enabled(self):
        return False

    def task_enabled(self):
        return False

    def names(self):
        return [name for name, _ in self.companion_events]


class CompanionPipelineTests(unittest.TestCase):
    def make(self, asker, *, companion=False, screen_enabled=None, selection=None, conversation=None):
        self.transcriber = _FakeTranscriber()
        self.events = []
        self.statuses = []
        controller = conversation if conversation is not None else _RecordingConversation()
        controller._asker = asker
        return DirectPipeline(
            _FakeDecoder(),
            self.transcriber,
            _FakePaster(),
            _FakeFocus(),
            on_status=lambda name, number: self.events.append((name, number)),
            on_dictation_status=self.statuses.append,
            selection=selection if selection is not None else _FakeSelection(),
            companion=companion,
            screen_enabled=screen_enabled,
            on_conversation=controller,
        )

    def run_edit(self, pipeline, snapshot, window=0):
        self.assertTrue(
            pipeline.submit_edit([b"\x01"], 1, snapshot, lambda token: True, window=window)
        )
        self.assertTrue(pipeline.wait_idle(5.0))

    def test_companion_starts_conversation_and_passes_screen(self):
        asker = FakeHermesAsker(result=AskResult("answer", "ok", used_screen=True))
        pipeline = self.make(asker, companion=True)
        captured = AskImage("image/jpeg", b"\xff\xd8jpeg")
        try:
            with mock.patch(
                "bridge.direct.capture_window", return_value=captured
            ) as grab:
                self.run_edit(pipeline, SimpleNamespace(text=""), window=1234)
        finally:
            pipeline.close()
        grab.assert_called_once_with(1234)
        self.assertEqual(len(asker.calls), 1)
        self.assertEqual(len(asker.calls[0]["images"]), 1)
        self.assertEqual(asker.calls[0]["images"][0].data, b"\xff\xd8jpeg")
        self.assertNotIn(("select_text", 0), self.events)
        self.assertTrue(any(name == "screen_ms" for name, _ in self.events))
        self.assertIn(("used_screen", 1), self.events)
        self.assertTrue(pipeline.conversation.is_companion)
        self.assertEqual(pipeline.conversation.window, 1234)

    def test_no_companion_still_emits_select_text(self):
        asker = FakeHermesAsker(results=[])
        pipeline = self.make(asker, companion=False)
        try:
            with mock.patch("bridge.direct.capture_window") as grab:
                self.run_edit(pipeline, SimpleNamespace(text=""), window=1234)
        finally:
            pipeline.close()
        grab.assert_not_called()
        self.assertIn(("select_text", 0), self.events)
        self.assertEqual(asker.calls, [])

    def test_companion_with_zero_window_answers_without_screen(self):
        asker = FakeHermesAsker(result=AskResult("answer", "ok"))
        pipeline = self.make(asker, companion=True)
        try:
            with mock.patch("bridge.direct.capture_window") as grab:
                self.run_edit(pipeline, SimpleNamespace(text=""), window=0)
        finally:
            pipeline.close()
        grab.assert_not_called()
        self.assertNotIn(("select_text", 0), self.events)
        self.assertEqual(len(asker.calls), 1)
        self.assertEqual(asker.calls[0]["images"], ())
        self.assertIn(("used_screen", 0), self.events)
        self.assertTrue(pipeline.conversation.is_companion)
        self.assertEqual(pipeline.conversation.window, 0)

    def test_screen_disabled_sends_no_screen(self):
        asker = FakeHermesAsker(result=AskResult("answer", "ok"))
        pipeline = self.make(
            asker, companion=True, screen_enabled=lambda: False
        )
        try:
            with mock.patch("bridge.direct.capture_window") as grab:
                self.run_edit(pipeline, SimpleNamespace(text=""), window=55)
        finally:
            pipeline.close()
        grab.assert_not_called()
        self.assertEqual(len(asker.calls), 1)
        self.assertEqual(asker.calls[0]["images"], ())
        self.assertNotIn(("screen_ms", 0), self.events)
        self.assertIn(("used_screen", 0), self.events)

    def test_screen_enabled_exception_means_disabled(self):
        def boom():
            raise RuntimeError("no")

        asker = FakeHermesAsker(result=AskResult("answer", "ok"))
        pipeline = self.make(asker, companion=True, screen_enabled=boom)
        try:
            with mock.patch("bridge.direct.capture_window") as grab:
                self.run_edit(pipeline, SimpleNamespace(text=""), window=55)
        finally:
            pipeline.close()
        grab.assert_not_called()
        self.assertEqual(asker.calls[0]["images"], ())

    def test_capture_none_sends_no_screen_and_still_answers(self):
        asker = FakeHermesAsker(result=AskResult("answer", "ok"))
        pipeline = self.make(asker, companion=True)
        try:
            with mock.patch("bridge.direct.capture_window", return_value=None):
                self.run_edit(pipeline, SimpleNamespace(text=""), window=55)
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 1)
        self.assertEqual(asker.calls[0]["images"], ())
        self.assertIn(("answered", 2), self.events)
        self.assertTrue(any(name == "screen_ms" for name, _ in self.events))

    def test_typed_follow_up_in_companion_captures_again(self):
        asker = FakeHermesAsker(
            results=[AskResult("answer", "one"), AskResult("answer", "two")]
        )
        pipeline = self.make(asker, companion=True)
        captured = AskImage("image/jpeg", b"\xff\xd8jpeg")
        try:
            with mock.patch(
                "bridge.direct.capture_window", return_value=captured
            ) as grab:
                self.run_edit(pipeline, SimpleNamespace(text=""), window=99)
                self.assertTrue(pipeline.submit_typed("what is on this screen"))
                self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(grab.call_count, 2)
        self.assertEqual(len(asker.calls), 2)
        self.assertEqual(asker.calls[1]["images"][0].data, b"\xff\xd8jpeg")
        self.assertIn("what is on this screen", asker.calls[1]["prompt"])

    def test_selection_conversation_never_sends_screen(self):
        selection = _FakeSelection(text="hello", editable=True)
        asker = FakeHermesAsker(result=AskResult("answer", "ok"))
        pipeline = self.make(asker, companion=True, selection=selection)
        try:
            with mock.patch("bridge.direct.capture_window") as grab:
                self.run_edit(pipeline, selection.snapshot, window=99)
        finally:
            pipeline.close()
        grab.assert_not_called()
        self.assertEqual(asker.calls[0]["images"], ())
        self.assertFalse(pipeline.conversation.is_companion)

    def test_image_conversation_never_sends_screen(self):
        asker = FakeHermesAsker(result=AskResult("answer", "ok"))
        pipeline = self.make(asker, companion=True)
        image = AskImage("image/jpeg", b"\xff\xd8\xff")
        sink = DirectSink(pipeline)
        try:
            with mock.patch("bridge.direct.capture_window") as grab:
                self.assertTrue(pipeline.start_image_conversation(image))
                sink.begin_edit(1, SimpleNamespace(text=""), window=99)
                sink.write(b"\x01")
                sink.flush()
                self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        grab.assert_not_called()
        self.assertEqual(len(asker.calls[0]["images"]), 1)
        self.assertEqual(asker.calls[0]["images"][0].data, b"\xff\xd8\xff")


class CompanionEventTests(unittest.TestCase):
    def make(self, asker, *, companion=True, selection=None, conversation=None):
        self.transcriber = _FakeTranscriber()
        self.events = []
        controller = conversation if conversation is not None else _RecordingConversation()
        controller._asker = asker
        return DirectPipeline(
            _FakeDecoder(),
            self.transcriber,
            _FakePaster(),
            _FakeFocus(),
            on_status=lambda name, number: self.events.append((name, number)),
            selection=selection if selection is not None else _FakeSelection(),
            companion=companion,
            on_conversation=controller,
        )

    def run_via_sink(self, pipeline, snapshot, window=0):
        sink = DirectSink(pipeline)
        sink.begin_edit(1, snapshot, window=window)
        sink.write(b"\x01")
        sink.flush()
        self.assertTrue(pipeline.wait_idle(5.0))

    def test_companion_turn_with_screen_event_order(self):
        conversation = _RecordingConversation()
        asker = FakeHermesAsker(result=AskResult("answer", "ok", used_screen=True))
        pipeline = self.make(asker, conversation=conversation)
        captured = AskImage("image/jpeg", b"\xff\xd8jpeg")
        try:
            with mock.patch("bridge.direct.capture_window", return_value=captured):
                self.run_via_sink(pipeline, SimpleNamespace(text="", bounds=()), window=1234)
        finally:
            pipeline.close()
        names = conversation.names()
        self.assertEqual(names[0], "press")
        press = conversation.companion_events[0][1]
        self.assertEqual(press["kind"], "companion")
        self.assertEqual(press["window"], 1234)
        self.assertEqual(press["bounds"], ())
        self.assertIn("transcript", names)
        final = [d for n, d in conversation.companion_events if n == "transcript" and d["live"] is False]
        self.assertEqual(final[0]["text"], "make it formal")
        self.assertIn("answered", names)
        answered = [d for n, d in conversation.companion_events if n == "answered"][0]
        self.assertEqual(answered["mode"], "answer")
        self.assertIs(answered["used_screen"], True)
        self.assertNotIn("ended", names)

    def test_companion_turn_without_screen(self):
        conversation = _RecordingConversation()
        asker = FakeHermesAsker(result=AskResult("answer", "ok"))
        pipeline = self.make(asker, conversation=conversation)
        try:
            with mock.patch("bridge.direct.capture_window") as grab:
                self.run_via_sink(pipeline, SimpleNamespace(text="", bounds=()), window=0)
        finally:
            pipeline.close()
        grab.assert_not_called()
        answered = [d for n, d in conversation.companion_events if n == "answered"][0]
        self.assertIs(answered["used_screen"], False)

    def test_selection_edit_replace_event_order(self):
        conversation = _RecordingConversation()
        selection = _FakeSelection(text="hello", editable=True)
        asker = FakeHermesAsker(result=AskResult("replace", "formal hello"))
        pipeline = self.make(asker, selection=selection, conversation=conversation)
        try:
            self.run_via_sink(pipeline, selection.snapshot, window=0)
        finally:
            pipeline.close()
        press = conversation.companion_events[0][1]
        self.assertEqual(press["kind"], "selection")
        answered = [d for n, d in conversation.companion_events if n == "answered"][0]
        self.assertEqual(answered["mode"], "replace")
        self.assertNotIn("ended", conversation.names())

    def test_selection_answer(self):
        conversation = _RecordingConversation()
        selection = _FakeSelection(text="hello", editable=True)
        asker = FakeHermesAsker(result=AskResult("answer", "it is a greeting"))
        pipeline = self.make(asker, selection=selection, conversation=conversation)
        try:
            self.run_via_sink(pipeline, selection.snapshot, window=0)
        finally:
            pipeline.close()
        press = conversation.companion_events[0][1]
        self.assertEqual(press["kind"], "selection")
        answered = [d for n, d in conversation.companion_events if n == "answered"][0]
        self.assertEqual(answered["mode"], "answer")

    def test_follow_up_press_kind(self):
        conversation = _RecordingConversation()
        asker = FakeHermesAsker(
            results=[AskResult("answer", "one"), AskResult("answer", "two")]
        )
        pipeline = self.make(asker, conversation=conversation)
        try:
            with mock.patch("bridge.direct.capture_window", return_value=None):
                self.run_via_sink(pipeline, SimpleNamespace(text="", bounds=()), window=5)
                self.run_via_sink(pipeline, SimpleNamespace(text="", bounds=()), window=5)
        finally:
            pipeline.close()
        presses = [d for n, d in conversation.companion_events if n == "press"]
        self.assertEqual(presses[0]["kind"], "companion")
        self.assertEqual(presses[1]["kind"], "follow_up")

    def test_failure_emits_ended_failed(self):
        conversation = _RecordingConversation()
        asker = FakeHermesAsker(results=[RuntimeError("boom")])
        pipeline = self.make(asker, conversation=conversation)
        try:
            with mock.patch("bridge.direct.capture_window", return_value=None):
                self.run_via_sink(pipeline, SimpleNamespace(text="", bounds=()), window=5)
        finally:
            pipeline.close()
        ended = [d for n, d in conversation.companion_events if n == "ended"]
        self.assertEqual(ended, [{"reason": "failed"}])

    def test_cancel_emits_ended_cancelled(self):
        conversation = _RecordingConversation()
        entered = threading.Event()
        release = threading.Event()

        class _BlockingAsker:
            def ask(self, target, prompt, **kwargs):
                entered.set()
                release.wait(5.0)
                return AskResult("answer", "ok")

            def cancel(self):
                pass

        pipeline = self.make(_BlockingAsker(), conversation=conversation)
        try:
            with mock.patch("bridge.direct.capture_window", return_value=None):
                sink = DirectSink(pipeline)
                sink.begin_edit(1, SimpleNamespace(text="", bounds=()), window=5)
                sink.write(b"\x01")
                sink.flush()
                self.assertTrue(entered.wait(5.0))
                pipeline.end_conversation()
                release.set()
                self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        ended = [d for n, d in conversation.companion_events if n == "ended"]
        self.assertEqual(ended, [{"reason": "cancelled"}])

    def test_live_transcript_throttled(self):
        conversation = _RecordingConversation()
        asker = FakeHermesAsker(result=AskResult("answer", "ok"))
        pipeline = self.make(asker, conversation=conversation)
        try:
            pipeline._transcript_last = 0.0
            with mock.patch("bridge.direct.time.monotonic", return_value=100.0):
                pipeline._live_transcript("a")
                pipeline._live_transcript("ab")
                pipeline._live_transcript("abc")
        finally:
            pipeline.close()
        live = [d for n, d in conversation.companion_events if n == "transcript" and d["live"]]
        self.assertEqual(len(live), 1)
        self.assertEqual(live[0]["text"], "a")


class _DrawingTurn:
    """Stands in for passport._DrawingTurn."""

    up = False

    def __init__(self, lines=("It turns.", "It stops.")):
        self.said, self.fed = lines, []

    def guide(self):
        return "how to draw"

    def feed(self, program, done):
        self.fed.append((program, done))

    def lines(self):
        return None if self.said is None else list(self.said)


class DrawnAnswerTests(unittest.TestCase):
    make = CompanionEventTests.make
    run_via_sink = CompanionEventTests.run_via_sink
    PROGRAM = 'step(1)\nsay("It turns.")\nsay("It stops.")\n'

    def ask(self, reply, turn, chunks=()):
        test = self

        class Asker(FakeHermesAsker):
            def ask(self, target, prompt, *, drawing_guide=None, drawing_up=None, draw=None, redraw=None, **kwargs):
                test.guide = drawing_guide
                for chunk in chunks:
                    kwargs["on_chunk"](chunk)
                return super().ask(target, prompt, **kwargs)

        self.talk = _RecordingConversation()
        if turn is not None:
            self.talk.drawing_turn = lambda picture, follow_up: turn
        pipeline = self.make(Asker(result=AskResult("answer", reply)), conversation=self.talk)
        try:
            with mock.patch("bridge.direct.capture_window", return_value=None):
                self.run_via_sink(pipeline, SimpleNamespace(text="", bounds=()), window=1)
        finally:
            pipeline.close()
        return pipeline.conversation.turns[-1].answer

    def test_the_answer_is_what_the_drawing_says(self):
        turn = _DrawingTurn()
        reply = f"```js\n{self.PROGRAM}```"
        answer = self.ask(reply, turn, chunks=[reply[:20], reply[20:]])
        self.assertEqual(answer, "It turns. It stops.")
        self.assertEqual(turn.fed[-1], (self.PROGRAM, True))
        self.assertTrue(all(not done for _program, done in turn.fed[:-1]))
        streamed = [data["text"] for name, data in self.talk.companion_events if name == "stream"]
        self.assertFalse([text for text in streamed if "step" in text or "`" in text])
        self.assertIn(("drawing_ran", 2), self.events)

    def test_words_when_the_drawing_cannot_be_shown(self):
        answer = self.ask(f"```js\n{self.PROGRAM}```", _DrawingTurn(lines=None))
        self.assertIn("It turns. It stops.", answer)
        self.assertNotIn("```", answer)

    def test_code_and_words_stay_as_they_are(self):
        for reply in ("Plain words.", "```js\nconsole.log(1)\n```"):
            turn = _DrawingTurn()
            self.assertEqual(self.ask(reply, turn), reply)
            self.assertEqual(turn.fed, [])

    def test_no_drawing_is_offered_without_a_screen_for_it(self):
        self.ask("Plain words.", None)
        self.assertIsNone(self.guide)


class BoundedLineReaderTests(unittest.TestCase):
    def test_progress_after_long_unbroken_output(self):
        from bridge import direct

        chunks = [b"x" * 200 for _ in range(50)] + [b'\n{"progress":"screen"}\n', b""]

        class Stream:
            def read(self, size):
                return chunks.pop(0)

        words = []
        buffer = bytearray()
        overflow = [False]
        direct._read_bounded_lines(Stream(), 256, buffer, overflow, 0, words.append)
        self.assertEqual(words, ["screen"])
        self.assertEqual(len(buffer), 256)
        self.assertTrue(overflow[0])


if __name__ == "__main__":
    unittest.main()