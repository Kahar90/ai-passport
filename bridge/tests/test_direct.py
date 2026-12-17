import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import io
import subprocess
import tempfile
import unittest
from pathlib import Path

from bridge.audio import write_wav
from bridge.direct import (
    MAX_TRANSCRIBE_TIMEOUT,
    MAX_WORKER_STDOUT_BYTES,
    MinutesNotFoundError,
    MinutesTranscriber,
    TranscriptionError,
    _numeric_code,
    find_minutes_exe,
)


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


if __name__ == "__main__":
    unittest.main()
