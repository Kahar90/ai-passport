import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import struct
import tempfile
import threading
import unittest

from bridge.audio import AudioError
from bridge.direct import (
    DirectControl,
    DirectError,
    DirectPipeline,
    DirectSink,
    MinutesNotFoundError,
    OverlapError,
    TranscriptionError,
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
    status_packet,
)
from bridge.status import status_from_direct_event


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

    def test_overlap_skipped(self):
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
        self.assertFalse(pipeline.submit([b"\x02"], 2, 7, lambda t: True))
        self.assertIn(("overlap_skipped", 0), statuses)
        release.set()
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(len(paster.texts), 1)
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
            "unknown",
            "",
        ):
            self.assertEqual(
                status_from_direct_event(name), DictationStatus.FAILED(FAILED_OTHER)
            )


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


if __name__ == "__main__":
    unittest.main()
