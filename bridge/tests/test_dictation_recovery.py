import os
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.ask import AskResult
from bridge.direct import (
    DirectControl,
    DirectPipeline,
    DirectSink,
    OverlapError,
    list_failed_wavs,
)
from bridge.status import status_from_direct_event


def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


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
    def test_dictations_in_line_are_kept_when_passport_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            started, release = threading.Event(), threading.Event()
            transcriber = FakeTranscriber(text="hello")

            def transcribe(path):
                started.set()
                release.wait(5.0)
                return "hello"

            transcriber.transcribe = transcribe
            pipeline, statuses, _temp, failed = self.make(tmp, transcriber=transcriber)
            control = DirectControl(DirectSink(pipeline), FakeFocus(), _NullOutbound(), pipeline=pipeline)
            for token in (1, 2):
                control._epoch = token
                self.assertTrue(pipeline.submit([b"\x01"], token, 7, control.is_valid))
            self.assertTrue(started.wait(5.0))
            control.shutdown()
            release.set()
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(len(list(failed.glob("*.wav"))), 2)
            self.assertEqual([name for name, _ in statuses].count("typing_stopped"), 1)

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


class FakeEditAsker:
    """A Hermes-style asker that can block and answers with a replace result."""

    def __init__(self, result="Edited.", block=None, release=None):
        self.result = result
        self.block = block
        self.release = release
        self.calls = []
        self.last_walkthrough = None

    def ask(self, target, prompt, *, images=(), allowed=(), on_chunk=None,
            on_state=None, new_chat=False, selected="", rewrite=False):
        self.calls.append((target, prompt))
        if self.block is not None:
            self.block.set()
            if self.release is not None:
                self.release.wait(5.0)
        return AskResult("replace", self.result)

    def cancel(self):
        pass


class EditController:
    """The on_conversation object that serves the fake Hermes asker."""

    def __init__(self, asker=None, target="hermes-target"):
        self._asker = asker
        self._target = target

    def hermes_asker(self):
        return self._asker

    def resolve_desktop_target(self, snapshot=None):
        return self._target

    def web_enabled(self):
        return False

    def task_enabled(self):
        return False

    def on_ask_state(self, state, question=None):
        pass

    def on_companion_event(self, name, data=None):
        pass

    def __call__(self, conversation, result=None):
        pass


class FakeSelection:
    def __init__(self, text="hello"):
        self.snapshot = SimpleNamespace(text=text)
        self.replaces = []

    def capture(self):
        return self.snapshot

    def replace(self, snapshot, text):
        self.replaces.append((snapshot, text))
        return True


class LaneTests(unittest.TestCase):
    def make(self, root, *, transcriber=None, paster=None, editor=None, selection=None):
        temp_dir = Path(root) / "tmp"
        temp_dir.mkdir(exist_ok=True)
        statuses = []
        pipeline = DirectPipeline(
            FakeDecoder(),
            transcriber or FakeTranscriber(),
            paster or FakePaster(),
            FakeFocus(),
            on_status=lambda name, number: statuses.append((name, number)),
            temp_dir=str(temp_dir),
            selection=selection,
            on_conversation=EditController(editor),
        )
        self.addCleanup(pipeline.close)
        return pipeline, statuses

    def test_ten_dictations_paste_while_edit_job_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            block = threading.Event()
            release = threading.Event()
            editor = FakeEditAsker(block=block, release=release)
            selection = FakeSelection()
            paster = FakePaster()
            pipeline, statuses = self.make(
                tmp,
                transcriber=FakeTranscriber(text="hello"),
                paster=paster,
                editor=editor,
                selection=selection,
            )
            self.assertTrue(
                pipeline.submit_edit([b"\x01"], 1, selection.snapshot, lambda t: True)
            )
            self.assertTrue(block.wait(5.0))
            for index in range(10):
                self.assertTrue(
                    pipeline.submit([b"\x01"], 100 + index, 7, lambda t: True)
                )
                self.assertTrue(
                    _wait_until(lambda count=index + 1: len(paster.texts) >= count)
                )
            self.assertEqual(paster.texts, ["hello"] * 10)
            release.set()
            self.assertTrue(pipeline.wait_idle(5.0))

    def test_a_request_may_start_while_words_are_being_typed(self):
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
            selection = FakeSelection()
            pipeline, statuses = self.make(
                tmp, transcriber=transcriber, selection=selection
            )
            sink = DirectSink(pipeline)
            control = DirectControl(
                sink,
                FakeFocus(),
                _NullOutbound(),
                pipeline=pipeline,
                selection=selection,
                edit_enabled=lambda: True,
            )
            self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda t: True))
            self.assertTrue(started.wait(5.0))
            self.assertTrue(control.press_edit())
            with pipeline._lock:
                pipeline._busy = True
            self.assertTrue(control.press_edit())  # one request may wait
            with pipeline._lock:
                pipeline._next_request = {"dropped": False}
            with self.assertRaises(OverlapError):
                control.press_edit()
            self.assertIn(("press_refused", 0), statuses)
            with pipeline._lock:
                pipeline._busy = False
                pipeline._next_request = None
            release.set()
            self.assertTrue(pipeline.wait_idle(5.0))


class SeparateDecoderTests(unittest.TestCase):
    def test_edit_and_dictation_decode_on_separate_decoders(self):
        class TrackingDecoder:
            def __init__(self):
                self.decodes = 0
                self.chunk = struct.pack("<h", 1000)

            def reset(self):
                pass

            def decode(self, payload):
                self.decodes += 1
                return self.chunk

        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp) / "tmp"
            temp_dir.mkdir(exist_ok=True)
            dictation_decoder = TrackingDecoder()
            selection = FakeSelection()
            editor = FakeEditAsker(result="Edited.")
            pipeline = DirectPipeline(
                dictation_decoder,
                FakeTranscriber(text="hello"),
                FakePaster(),
                FakeFocus(),
                temp_dir=str(temp_dir),
                selection=selection,
                on_conversation=EditController(editor),
            )
            self.addCleanup(pipeline.close)
            edit_decoder = pipeline._edit_decoder
            self.assertIsNot(edit_decoder, dictation_decoder)
            frames = [b"\x01", b"\x02", b"\x03"]
            self.assertTrue(
                pipeline.submit_edit(frames, 1, selection.snapshot, lambda t: True)
            )
            self.assertTrue(pipeline.wait_idle(5.0))
            self.assertEqual(edit_decoder.decodes, len(frames))
            self.assertEqual(dictation_decoder.decodes, 0)
            self.assertEqual(len(editor.calls), 1)
            self.assertIn("hello", editor.calls[0][1])


class EditDecoderFallbackTests(unittest.TestCase):
    def test_unusable_fresh_decoder_falls_back_to_usable_factory(self):
        from bridge import direct as direct_module

        class FactorylessDecoder:
            def __init__(self, backend_factory=None):
                self.backend_factory = backend_factory
                self.chunk = struct.pack("<h", 1000)

            @property
            def available(self):
                return self.backend_factory is not None

            def reset(self):
                pass

            def decode(self, payload):
                if self.backend_factory is None:
                    raise RuntimeError("no decoder backend configured")
                return self.chunk

        production = FactorylessDecoder(backend_factory=lambda: object())
        original = direct_module.create_opus_decoder
        direct_module.create_opus_decoder = lambda: FactorylessDecoder(
            backend_factory=lambda: object()
        )
        try:
            edit_decoder = DirectPipeline._build_edit_decoder(production, None)
        finally:
            direct_module.create_opus_decoder = original
        self.assertIsNot(edit_decoder, production)
        self.assertTrue(edit_decoder.available)
        self.assertEqual(edit_decoder.decode(b"\x01"), struct.pack("<h", 1000))

    def test_usable_fresh_decoder_is_used(self):
        class SimpleDecoder:
            def __init__(self):
                self.chunk = struct.pack("<h", 1000)

            def reset(self):
                pass

            def decode(self, payload):
                return self.chunk

        original = SimpleDecoder()
        edit_decoder = DirectPipeline._build_edit_decoder(original, None)
        self.assertIsNot(edit_decoder, original)
        self.assertEqual(edit_decoder.decode(b"\x01"), struct.pack("<h", 1000))


class TimingTests(unittest.TestCase):
    def test_polish_skip_reports_zero_polish_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp) / "tmp"
            temp_dir.mkdir(exist_ok=True)
            statuses = []
            pipeline = DirectPipeline(
                FakeDecoder(),
                FakeTranscriber(text="hello"),
                FakePaster(),
                FakeFocus(),
                on_status=lambda name, number: statuses.append((name, number)),
                temp_dir=str(temp_dir),
            )
            self.addCleanup(pipeline.close)
            pipeline._should_polish = lambda: True
            pipeline._polish_text = lambda text, skip_event, progress: (
                text,
                "skipped",
            )
            self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda t: True))
            self.assertTrue(pipeline.wait_idle(5.0))
            values = {name: number for name, number in statuses if name == "ms_polish"}
            self.assertEqual(values["ms_polish"], 0)

    def test_dictation_emits_four_timing_events_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp) / "tmp"
            temp_dir.mkdir(exist_ok=True)
            statuses = []
            pipeline = DirectPipeline(
                FakeDecoder(),
                FakeTranscriber(text="hello"),
                FakePaster(),
                FakeFocus(),
                on_status=lambda name, number: statuses.append((name, number)),
                temp_dir=str(temp_dir),
            )
            self.addCleanup(pipeline.close)
            self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda t: True))
            self.assertTrue(pipeline.wait_idle(5.0))
            names = [name for name, _ in statuses]
            timing = [
                name
                for name in names
                if name in ("ms_transcribe", "ms_polish", "ms_paste", "ms_total")
            ]
            self.assertEqual(
                timing, ["ms_transcribe", "ms_polish", "ms_paste", "ms_total"]
            )
            values = {name: number for name, number in statuses if name in timing}
            for name in timing:
                self.assertGreaterEqual(values[name], 0)
            self.assertGreaterEqual(values["ms_total"], values["ms_transcribe"])

    def test_timing_events_do_not_change_status(self):
        for name in (
            "ms_transcribe",
            "ms_polish",
            "ms_paste",
            "ms_total",
            "ms_answer",
        ):
            with self.subTest(name=name):
                self.assertIsNone(status_from_direct_event(name, 5))


if __name__ == "__main__":
    unittest.main()
