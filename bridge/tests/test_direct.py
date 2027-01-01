import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import bridge.direct as direct_mod
from bridge import engine, speech
from bridge.audio import write_wav
from bridge.direct import (
    MAX_TRANSCRIBE_TIMEOUT,
    DirectSink,
    TranscriptionError,
    _numeric_code,
)
from bridge.engine import EngineMissing
from bridge.transcribe import FileTranscriber
from bridge.worker import WorkerError
from bridge.voice_level import VoiceMeter


class FakeWorker:
    def __init__(self, error=None):
        self.error = error
        self.timeouts = []
        self.closed = 0

    def ensure_loaded(self, model_path, **_kwargs):
        pass

    def transcribe(self, pcm, *, vocabulary=(), timeout=None):
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        return "hello"

    def close(self):
        self.closed += 1


class FileTranscriberTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def wav(self, seconds):
        path = os.path.join(self.tmp, "%d.wav" % seconds)
        write_wav(path, b"\x00\x00" * 16000 * seconds)
        return path

    def transcriber(self, worker, timeout=30.0):
        settings = speech.SpeechSettings("C:/model.gguf")
        return FileTranscriber(
            "engine.exe", timeout=timeout, settings=lambda: settings, worker=lambda exe: worker
        )

    def test_returns_the_text_and_ends_the_engine(self):
        worker = FakeWorker()
        self.assertEqual(self.transcriber(worker).transcribe(self.wav(2)), "hello")
        self.assertEqual(worker.closed, 1)

    def test_timeout_carries_the_numeric_code(self):
        worker = FakeWorker(WorkerError("worker timed out"))
        with self.assertRaises(TranscriptionError) as caught:
            self.transcriber(worker).transcribe(self.wav(1))
        self.assertEqual(_numeric_code(caught.exception), 124)

    def test_timeout_grows_with_recording_length(self):
        waits = []
        for seconds in (2, 25):
            worker = FakeWorker()
            self.transcriber(worker).transcribe(self.wav(seconds))
            waits.append(worker.timeouts[0])
        self.assertGreaterEqual(waits[1], 30.0 + 25.0)
        self.assertLess(waits[0], waits[1])
        self.assertLessEqual(waits[1], MAX_TRANSCRIBE_TIMEOUT)

    def test_validation(self):
        with self.assertRaises(ValueError):
            FileTranscriber("engine.exe", timeout=0)
        with self.assertRaises(ValueError):
            FileTranscriber("engine.exe", timeout=9999)


class FindEngineTests(unittest.TestCase):
    def test_explicit_valid_and_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "engine.exe"
            exe.write_bytes(b"")
            self.assertEqual(engine.find(str(exe), env={}), str(exe))
            with self.assertRaises(EngineMissing):
                engine.find(str(Path(tmp) / "missing.exe"), env={})

    def test_env_var_comes_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "custom.exe"
            exe.write_bytes(b"")
            self.assertEqual(engine.find(env={"PASSPORT_ENGINE": str(exe)}), str(exe))

    def test_installed_app_prefers_engine_shipped_beside_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "Passport.exe"
            beside = Path(tmp) / engine.ENGINE_DIR / engine.ENGINE_EXE
            beside.parent.mkdir()
            beside.write_bytes(b"")
            local = Path(tmp) / "Local"
            installed = local / "Programs" / "Passport" / engine.ENGINE_DIR / engine.ENGINE_EXE
            installed.parent.mkdir(parents=True)
            installed.write_bytes(b"")
            env = {"LOCALAPPDATA": str(local)}
            with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
                sys, "executable", str(app)
            ):
                self.assertEqual(engine.find(env=env), str(beside))
                beside.unlink()
                self.assertEqual(engine.find(env=env), str(installed))


class _LevelClock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


class _LevelDecoder:
    def __init__(self, pcm=b"", error=None):
        self.pcm = pcm
        self.error = error
        self.calls = []

    def decode(self, payload):
        self.calls.append(payload)
        if self.error is not None:
            raise self.error
        return self.pcm


class _FakeLevelPipeline:
    def __init__(self, asker=object()):
        self._asker = asker
        self.events = []
        self.edits = []
        self.submissions = []

    def _companion_event(self, name, data):
        self.events.append((name, dict(data)))

    def submit(self, frames, token, hwnd, validator=None, **kwargs):
        self.submissions.append((tuple(frames), token, hwnd))
        return True

    def submit_edit(self, frames, token, snapshot, validator=None, **kwargs):
        self.edits.append((tuple(frames), token, snapshot))
        return True


_LOUD_PCM = b"\x00\x40" * 320
_SILENT_PCM = bytes(640)


def _patched_meter(pcm=_SILENT_PCM, error=None, clock=None):
    clock = clock if clock is not None else _LevelClock()
    decoder = _LevelDecoder(pcm, error)

    def make(emit):
        return VoiceMeter(emit, decoder_factory=lambda: decoder, clock=clock)

    return mock.patch.object(direct_mod, "VoiceMeter", make), decoder, clock


class DirectSinkLevelTests(unittest.TestCase):
    def test_edit_with_asker_feeds_meter_and_ends_at_zero(self):
        clock = _LevelClock()
        patch, decoder, _ = _patched_meter(_LOUD_PCM, clock=clock)
        with patch:
            pipeline = _FakeLevelPipeline()
            sink = DirectSink(pipeline)
            snapshot = SimpleNamespace(text="hello")
            sink.begin_edit(1, snapshot, lambda token: True)
            sink.write(b"\x01")
            clock.now = 0.01
            sink.write(b"\x02")
            self.assertEqual(len(pipeline.events), 1)
            self.assertEqual(pipeline.events[0][0], "level")
            self.assertEqual(pipeline.events[0][1]["level"], 1.0)
            sink.flush()
        self.assertEqual(decoder.calls, [b"\x01", b"\x02"])
        self.assertEqual(pipeline.edits, [((b"\x01", b"\x02"), 1, snapshot)])
        self.assertEqual(pipeline.events[1], ("level", {"level": 0.0}))
        self.assertEqual(len(pipeline.events), 2)

    def test_dictation_emits_no_level(self):
        feeds = []

        class FakeMeter:
            def __init__(self, emit, *args, **kwargs):
                feeds.append("created")

            def reset(self):
                feeds.append("reset")

            def feed(self, payload):
                feeds.append(payload)

        with mock.patch.object(direct_mod, "VoiceMeter", FakeMeter):
            pipeline = _FakeLevelPipeline()
            sink = DirectSink(pipeline)
            sink.begin(1, 7, lambda token: True)
            sink.write(b"\x01")
            sink.flush()
        self.assertEqual(feeds, [])
        self.assertEqual(pipeline.events, [])
        self.assertEqual(pipeline.submissions, [((b"\x01",), 1, 7)])

    def test_broken_meter_decoder_is_silent_and_frames_still_flush(self):
        clock = _LevelClock()
        patch, decoder, _ = _patched_meter(error=RuntimeError("broken"), clock=clock)
        with patch:
            pipeline = _FakeLevelPipeline()
            sink = DirectSink(pipeline)
            snapshot = SimpleNamespace(text="hello")
            sink.begin_edit(3, snapshot)
            sink.write(b"\x01")
            sink.write(b"\x02")
            self.assertEqual(pipeline.events, [])
            sink.flush()
        self.assertEqual(decoder.calls, [b"\x01"])
        self.assertEqual(pipeline.edits, [((b"\x01", b"\x02"), 3, snapshot)])
        self.assertEqual(pipeline.events, [("level", {"level": 0.0})])

    def test_overflowed_edit_still_ends_level(self):
        clock = _LevelClock()
        patch, _, _ = _patched_meter(_LOUD_PCM, clock=clock)
        with patch:
            pipeline = _FakeLevelPipeline()
            sink = DirectSink(pipeline, max_frames=1)
            sink.begin_edit(1, SimpleNamespace(text="x"))
            sink.write(b"\x01")
            sink.write(b"\x02")
            sink.flush()
        self.assertEqual(pipeline.edits, [])
        self.assertEqual(
            pipeline.events,
            [
                ("level", {"level": 1.0}),
                ("level", {"level": 0.0}),
                ("ended", {"reason": "cancelled"}),
            ],
        )

    def test_a_press_that_nothing_answers_ends_the_orb(self):
        ended = [("level", {"level": 0.0}), ("ended", {"reason": "cancelled"})]
        for name in ("flush", "abort"):
            pipeline = _FakeLevelPipeline()
            sink = DirectSink(pipeline)
            sink.begin_edit(1, SimpleNamespace(text="x"))
            getattr(sink, name)()
            self.assertEqual(pipeline.events, ended, name)
            sink.abort()
            self.assertEqual(pipeline.events, ended, "a later abort says nothing more")

    def test_second_edit_resets_meter(self):
        clock = _LevelClock()
        decoder = _LevelDecoder(_LOUD_PCM)

        def make(emit):
            return VoiceMeter(emit, decoder_factory=lambda: decoder, clock=clock)

        with mock.patch.object(direct_mod, "VoiceMeter", make):
            pipeline = _FakeLevelPipeline()
            sink = DirectSink(pipeline)
            sink.begin_edit(1, SimpleNamespace(text="a"))
            sink.write(b"\x01")
            sink.flush()
            self.assertEqual(
                [data["level"] for _, data in pipeline.events], [1.0, 0.0]
            )
            decoder.pcm = _SILENT_PCM
            sink.begin_edit(2, SimpleNamespace(text="b"))
            sink.write(b"\x02")
            self.assertEqual(
                [data["level"] for _, data in pipeline.events], [1.0, 0.0, 0.0]
            )
            sink.flush()
            self.assertEqual(
                [data["level"] for _, data in pipeline.events],
                [1.0, 0.0, 0.0, 0.0],
            )


if __name__ == "__main__":
    unittest.main()
