import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import io
import json
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import bridge.direct as direct_mod
from bridge.audio import write_wav
from bridge.direct import (
    MAX_TRANSCRIBE_TIMEOUT,
    MAX_WORKER_STDOUT_BYTES,
    DirectSink,
    MinutesNotFoundError,
    MinutesAsker,
    MinutesTranscriber,
    TranscriptionError,
    _numeric_code,
    find_minutes_exe,
)
from bridge.voice_level import VoiceMeter


class FakeProcess:
    def __init__(self, stdout=b"", stderr=b"", returncode=0, wait_exc=None):
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.returncode = returncode
        self.wait_exc = wait_exc
        self.killed = False
        self.waits = []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        if self.wait_exc is not None:
            exc = self.wait_exc
            self.wait_exc = None
            raise exc
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


class FakePopen:
    def __init__(self, process=None, launch_exc=None):
        self.process = process
        self.launch_exc = launch_exc
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.launch_exc is not None:
            raise self.launch_exc
        return self.process


class MinutesTranscriberTests(unittest.TestCase):
    def transcribe(self, process, timeout=5.0):
        fake = FakePopen(process)
        transcriber = MinutesTranscriber("C:/Apps/Minutes.exe", timeout=timeout, popen=fake)
        return fake, transcriber

    def test_success_json_and_no_shell(self):
        fake, transcriber = self.transcribe(FakeProcess(stdout=b'{"text": "hello"}'))
        self.assertEqual(transcriber.transcribe("C:/tmp/a.wav"), "hello")
        argv, kwargs = fake.calls[0]
        self.assertEqual(argv, ["C:/Apps/Minutes.exe", "--transcribe-file", "C:/tmp/a.wav", "--json"])
        self.assertIs(kwargs["shell"], False)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIs(kwargs["stdout"], subprocess.PIPE)
        self.assertIs(kwargs["stderr"], subprocess.PIPE)

    def test_nonzero_exit_carries_numeric_code(self):
        _, transcriber = self.transcribe(FakeProcess(returncode=5))
        with self.assertRaises(TranscriptionError) as caught:
            transcriber.transcribe("a.wav")
        self.assertEqual(caught.exception.args[-1], 5)
        self.assertEqual(_numeric_code(caught.exception), 5)

    def test_invalid_outputs_rejected(self):
        cases = [
            (b"", "no JSON"),
            (b"not json", "invalid JSON"),
            (b"[]", "missing text"),
            (b'{"other": "x"}', "missing text"),
            (b'{"text": 5}', "not a string"),
        ]
        for stdout, marker in cases:
            fake, transcriber = self.transcribe(FakeProcess(stdout=stdout))
            with self.assertRaises(TranscriptionError) as caught:
                transcriber.transcribe("a.wav")
            self.assertIn(marker, str(caught.exception))

    def test_stdout_overflow_rejected(self):
        big = b"x" * (MAX_WORKER_STDOUT_BYTES + 100)
        _, transcriber = self.transcribe(FakeProcess(stdout=big))
        with self.assertRaises(TranscriptionError) as caught:
            transcriber.transcribe("a.wav")
        self.assertIn("exceeded limit", str(caught.exception))

    def test_large_stderr_capped_but_not_fatal(self):
        big = b"e" * 100000
        _, transcriber = self.transcribe(FakeProcess(stdout=b'{"text": "ok"}', stderr=big))
        self.assertEqual(transcriber.transcribe("a.wav"), "ok")

    def test_timeout_kills_process(self):
        process = FakeProcess(
            wait_exc=subprocess.TimeoutExpired(["Minutes.exe"], 1.0)
        )
        _, transcriber = self.transcribe(process, timeout=1.0)
        with self.assertRaises(TranscriptionError) as caught:
            transcriber.transcribe("a.wav")
        self.assertTrue(process.killed)
        self.assertEqual(caught.exception.args[-1], 124)
        self.assertEqual(process.waits, [1.0, 1.0])

    def test_timeout_grows_with_recording_length(self):
        with tempfile.TemporaryDirectory() as tmp:
            short_wav = os.path.join(tmp, "short.wav")
            long_wav = os.path.join(tmp, "long.wav")
            huge_wav = os.path.join(tmp, "huge.wav")
            write_wav(short_wav, b"\x00\x00" * 16000 * 2)
            write_wav(long_wav, b"\x00\x00" * 16000 * 120)
            write_wav(huge_wav, b"\x00\x00" * 16000 * 300)
            waits = []
            for path in (short_wav, long_wav, huge_wav):
                process = FakeProcess(stdout=b'{"text": "ok"}')
                _, transcriber = self.transcribe(process, timeout=30.0)
                transcriber.transcribe(path)
                waits.append(process.waits[0])
        self.assertLess(waits[0], 40.0)
        self.assertGreaterEqual(waits[1], 30.0 + 120.0)
        self.assertEqual(waits[2], MAX_TRANSCRIBE_TIMEOUT)

    def test_launch_oserror_numeric(self):
        fake = FakePopen(launch_exc=OSError(2, "missing"))
        transcriber = MinutesTranscriber("C:/missing.exe", popen=fake)
        with self.assertRaises(TranscriptionError) as caught:
            transcriber.transcribe("a.wav")
        self.assertEqual(caught.exception.args[-1], 2)

    def test_validation(self):
        with self.assertRaises(MinutesNotFoundError):
            MinutesTranscriber("")
        with self.assertRaises(ValueError):
            MinutesTranscriber("x.exe", timeout=0)
        with self.assertRaises(ValueError):
            MinutesTranscriber("x.exe", timeout=9999)


class FindMinutesExeTests(unittest.TestCase):
    def test_explicit_valid_and_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "Minutes.exe"
            exe.write_bytes(b"")
            self.assertEqual(find_minutes_exe(str(exe), env={}), str(exe))
            other = Path(tmp) / "Minutes.txt"
            other.write_bytes(b"")
            with self.assertRaises(MinutesNotFoundError):
                find_minutes_exe(str(other), env={})
            with self.assertRaises(MinutesNotFoundError):
                find_minutes_exe(str(Path(tmp) / "missing.exe"), env={})

    def test_env_var_and_install_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = Path(tmp) / "custom.exe"
            exe.write_bytes(b"")
            self.assertEqual(find_minutes_exe(env={"MINUTES_EXE": str(exe)}), str(exe))
            local = Path(tmp) / "Local"
            installed = local / "Programs" / "Minutes" / "Minutes.exe"
            installed.parent.mkdir(parents=True)
            installed.write_bytes(b"")
            self.assertEqual(find_minutes_exe(env={"LOCALAPPDATA": str(local)}), str(installed))
        with self.assertRaises(MinutesNotFoundError):
            find_minutes_exe(env={})

    def test_installed_app_prefers_engine_shipped_beside_it(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "Passport.exe"
            engine = Path(tmp) / "DictationEngine" / "minutes.exe"
            engine.parent.mkdir()
            engine.write_bytes(b"")
            local = Path(tmp) / "Local"
            minutes_app = local / "Minutes" / "Minutes.exe"
            minutes_app.parent.mkdir(parents=True)
            minutes_app.write_bytes(b"")
            env = {"LOCALAPPDATA": str(local)}
            with mock.patch.object(sys, "frozen", True, create=True), mock.patch.object(
                sys, "executable", str(app)
            ):
                self.assertEqual(find_minutes_exe(env=env), str(engine))
            self.assertEqual(find_minutes_exe(env=env), str(minutes_app))


class _ProgressStdin:
    def __init__(self):
        self.data = b""
        self.closed = False

    def write(self, chunk):
        self.data += chunk

    def close(self):
        self.closed = True


class _ProgressStdout:
    def __init__(self, data=b""):
        self._stream = io.BytesIO(data)

    def read(self, size=-1):
        return self._stream.read(size)


class _StreamingStdout:
    def __init__(self, first, rest, seen):
        self._parts = [first, rest]
        self._index = 0
        self._seen = seen

    def read(self, size=-1):
        if self._index == 1:
            if not self._seen.wait(5.0):
                raise AssertionError("on_progress was not called before the result")
        if self._index >= len(self._parts):
            return b""
        part = self._parts[self._index]
        self._index += 1
        return part


class _ProgressProcess:
    def __init__(self, stdout=b"", returncode=0):
        self.stdin = _ProgressStdin()
        self.stdout = _ProgressStdout(stdout)
        self.returncode = returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


class _ProgressPopen:
    def __init__(self, process):
        self.process = process
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        return self.process


def _companion_payload():
    return {
        "text": "",
        "instruction": "what is this error",
        "editable": False,
        "history": [],
        "web": False,
        "screen": {"mime": "image/png", "data": "aGVsbG8="},
    }


class MinutesAskerProgressTests(unittest.TestCase):
    def _asker(self, process, progress=True):
        fake = _ProgressPopen(process)
        return fake, MinutesAsker("C:/Apps/Minutes.exe", progress=progress, popen=fake)

    def test_progress_line_then_result(self):
        process = _ProgressProcess(
            stdout=b'{"progress": "screen"}\n{"mode": "answer", "text": "hi"}\n'
        )
        fake, asker = self._asker(process)
        seen = []
        result = asker.ask(_companion_payload(), on_progress=seen.append)
        self.assertEqual(seen, ["screen"])
        self.assertEqual(result.mode, "answer")
        self.assertEqual(result.text, "hi")
        body = json.loads(process.stdin.data.decode("utf-8"))
        self.assertIs(body.get("progress"), True)

    def test_no_progress_line(self):
        process = _ProgressProcess(stdout=b'{"mode": "answer", "text": "hi"}')
        fake, asker = self._asker(process)
        seen = []
        result = asker.ask(_companion_payload(), on_progress=seen.append)
        self.assertEqual(seen, [])
        self.assertEqual(result.text, "hi")

    def test_progress_requested_but_old_minutes_sends_no_field(self):
        process = _ProgressProcess(stdout=b'{"mode": "answer", "text": "hi"}')
        fake, asker = self._asker(process, progress=False)
        result = asker.ask(_companion_payload(), on_progress=lambda w: None)
        self.assertEqual(result.text, "hi")
        body = json.loads(process.stdin.data.decode("utf-8"))
        self.assertNotIn("progress", body)

    def test_malformed_progress_line_ignored(self):
        process = _ProgressProcess(
            stdout=b'not json\n{"progress": "weird"}\n{"mode": "answer", "text": "hi"}\n'
        )
        fake, asker = self._asker(process)
        seen = []
        result = asker.ask(_companion_payload(), on_progress=seen.append)
        self.assertEqual(seen, [])
        self.assertEqual(result.text, "hi")

    def test_two_lines_final_result_parses(self):
        process = _ProgressProcess(
            stdout=b'{"progress": "no_screen"}\n{"mode": "answer", "text": "ok"}\n'
        )
        fake, asker = self._asker(process)
        seen = []
        result = asker.ask(_companion_payload(), on_progress=seen.append)
        self.assertEqual(seen, ["no_screen"])
        self.assertEqual(result.text, "ok")

    def test_progress_fires_before_result_streams(self):
        seen_event = threading.Event()
        seen = []

        def on_progress(word):
            seen.append(word)
            seen_event.set()

        process = _ProgressProcess()
        process.stdout = _StreamingStdout(
            b'{"progress": "screen"}\n',
            b'{"mode": "answer", "text": "hi"}\n',
            seen_event,
        )
        fake, asker = self._asker(process)
        result = asker.ask(_companion_payload(), on_progress=on_progress)
        self.assertEqual(seen, ["screen"])
        self.assertEqual(result.text, "hi")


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

    def test_edit_without_asker_emits_no_level(self):
        feeds = []

        class FakeMeter:
            def __init__(self, emit, *args, **kwargs):
                feeds.append("created")

            def reset(self):
                feeds.append("reset")

            def feed(self, payload):
                feeds.append(payload)

        with mock.patch.object(direct_mod, "VoiceMeter", FakeMeter):
            pipeline = _FakeLevelPipeline(asker=None)
            sink = DirectSink(pipeline)
            snapshot = SimpleNamespace(text="hello")
            sink.begin_edit(2, snapshot)
            sink.write(b"\x01")
            sink.flush()
        self.assertEqual(feeds, [])
        self.assertEqual(pipeline.events, [])
        self.assertEqual(pipeline.edits, [((b"\x01",), 2, snapshot)])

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


class MinutesSupportsCacheTests(unittest.TestCase):
    def setUp(self):
        direct_mod._HELP_OUTPUT_CACHE.clear()
        self.addCleanup(direct_mod._HELP_OUTPUT_CACHE.clear)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.exe = os.path.join(self.tmp.name, "Minutes.exe")
        with open(self.exe, "wb") as handle:
            handle.write(b"MZ")

    def _popen(self, output):
        calls = []

        def launcher(argv, **kwargs):
            calls.append(list(argv))
            return FakeProcess(stdout=output)

        return launcher, calls

    def test_default_runner_spawns_help_once_for_many_flags(self):
        launcher, calls = self._popen(b"--edit-selection --ask-selection task-router")
        with mock.patch.object(direct_mod.subprocess, "Popen", launcher):
            self.assertTrue(direct_mod.minutes_supports(self.exe, "--edit-selection"))
            self.assertTrue(direct_mod.minutes_supports(self.exe, "--ask-selection"))
            self.assertTrue(direct_mod.minutes_supports(self.exe, "task-router"))
            self.assertFalse(direct_mod.minutes_supports(self.exe, "screen-router"))
        self.assertEqual(len(calls), 1)

    def test_failure_is_not_cached(self):
        calls = []
        responses = [FakeProcess(stdout=b"", returncode=1), FakeProcess(stdout=b"--edit-selection")]

        def launcher(argv, **kwargs):
            calls.append(list(argv))
            return responses[len(calls) - 1]

        with mock.patch.object(direct_mod.subprocess, "Popen", launcher):
            self.assertFalse(direct_mod.minutes_supports(self.exe, "--edit-selection"))
            self.assertTrue(direct_mod.minutes_supports(self.exe, "--edit-selection"))
        self.assertEqual(len(calls), 2)

    def test_custom_runner_is_never_cached(self):
        launcher, calls = self._popen(b"--edit-selection --ask-selection")
        self.assertTrue(direct_mod.minutes_supports(self.exe, "--edit-selection", popen=launcher))
        self.assertTrue(direct_mod.minutes_supports(self.exe, "--ask-selection", popen=launcher))
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
