import os
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.direct import (
    DirectControl,
    DirectPipeline,
    DirectSink,
    list_failed_wavs,
)
from bridge.status import status_from_direct_event


class FakeDecoder:
    def __init__(self, fail=False, chunk=None):
        self.fail = fail
        self.chunk = struct.pack("<h", 1000) if chunk is None else chunk

    def reset(self):
        pass

    def decode(self, payload):
        if self.fail:
            from bridge.audio import AudioError

            raise AudioError("bad frame")
        return self.chunk


class FakeTranscriber:
    def __init__(self, text="result", error=None):
        self.text = text
        self.error = error
        self.paths = []

    def transcribe(self, path):
        self.paths.append(path)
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


class FakeFastSession:
    def __init__(self, text="fast text", segment_count=1, failure=0):
        self.text = text
        self.segment_count = segment_count
        self.failure = failure
        self.cancelled = 0

    def wait_result(self, timeout=None):
        return self.text

    def is_cancelled(self):
        return False

    def cancel(self):
        self.cancelled += 1


class RecoveryBase(unittest.TestCase):
    def make(self, root, *, transcriber=None, paster=None, focus=None, decoder=None):
        temp_dir = Path(root) / "tmp"
        temp_dir.mkdir(exist_ok=True)
        failed = Path(root) / "failed"
        statuses = []
        pipeline = DirectPipeline(
            decoder or FakeDecoder(),
            transcriber or FakeTranscriber(),
            paster or FakePaster(),
            focus or FakeFocus(),
            on_status=lambda name, number: statuses.append((name, number)),
            temp_dir=str(temp_dir),
            failed_dir=str(failed),
        )
        self.addCleanup(pipeline.close)
        return pipeline, statuses, temp_dir, failed

    def run_standard(self, pipeline, hwnd=7):
        self.assertTrue(pipeline.submit([b"\x01"], 1, hwnd, lambda token: True))
        self.assertTrue(pipeline.wait_idle(5.0))


class FailedWavRecoveryTests(RecoveryBase):
    def test_fast_path_paste_error_saves_one_wav(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipeline, statuses, temp_dir, failed = self.make(
                tmp, paster=FakePaster(error=RuntimeError("no"))
            )
            session = FakeFastSession(text="hello")
            self.assertTrue(
                pipeline.submit([b"\x01"], 1, 7, lambda token: True, session=session)
            )
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertIn("paste_error", [name for name, _ in statuses])
            self.assertEqual(len(list_failed_wavs(failed)), 1)
            self.assertEqual(list(temp_dir.iterdir()), [])

    def test_fast_path_window_changed_saves_one_wav(self):
        with tempfile.TemporaryDirectory() as tmp:
            focus = FakeFocus(7)
            pipeline, statuses, temp_dir, failed = self.make(tmp, focus=focus)

            class MovingSession(FakeFastSession):
                def wait_result(self, timeout=None):
                    focus.hwnd = 8
                    return self.text

            session = MovingSession(text="hello")
            self.assertTrue(
                pipeline.submit([b"\x01"], 1, 7, lambda token: True, session=session)
            )
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertIn("focus_changed", [name for name, _ in statuses])
            self.assertEqual(len(list_failed_wavs(failed)), 1)
            self.assertEqual(list(temp_dir.iterdir()), [])

    def test_standard_path_paste_error_saves_one_wav(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipeline, statuses, temp_dir, failed = self.make(
                tmp,
                transcriber=FakeTranscriber(text="hello"),
                paster=FakePaster(error=RuntimeError("no")),
            )
            self.run_standard(pipeline)
            self.assertIn("paste_error", [name for name, _ in statuses])
            self.assertEqual(len(list_failed_wavs(failed)), 1)
            self.assertEqual(list(temp_dir.iterdir()), [])

    def test_success_saves_no_wav(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipeline, statuses, temp_dir, failed = self.make(
                tmp, transcriber=FakeTranscriber(text="hello")
            )
            self.run_standard(pipeline)
            self.assertIn(("pasted", 5), statuses)
            self.assertEqual(list_failed_wavs(failed), [])


class LinkLossTests(RecoveryBase):
    def test_link_lost_after_submit_still_pastes(self):
        with tempfile.TemporaryDirectory() as tmp:
            started = threading.Event()
            release = threading.Event()
            transcriber = FakeTranscriber(text="hello")

            def transcribe(path):
                transcriber.paths.append(path)
                started.set()
                release.wait(5.0)
                return "hello"

            transcriber.transcribe = transcribe
            paster = FakePaster()
            pipeline, statuses, temp_dir, failed = self.make(
                tmp, transcriber=transcriber, paster=paster
            )
            sink = DirectSink(pipeline)
            control = DirectControl(sink, FakeFocus(), _NullOutbound(), pipeline=pipeline)
            sink.begin(1, 7, lambda token: True)
            sink.write(b"\x01")
            sink.flush()
            self.assertTrue(started.wait(5.0))
            # The recording was submitted; a link loss must not cancel it.
            control.link_lost()
            release.set()
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(paster.texts, ["hello"])
            self.assertNotIn("cancelled", [name for name, _ in statuses])


class _NullOutbound:
    def send(self, packet):
        pass


if __name__ == "__main__":
    unittest.main()
