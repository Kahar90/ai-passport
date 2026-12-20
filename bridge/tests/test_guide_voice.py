import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import guide_voice
from bridge.guide_voice import (
    MAX_SPEECH_CHARS,
    MAX_SPEECH_SECONDS,
    GuideVoice,
    clean_text,
    synthesize_wav,
)


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class FakeStdin:
    def __init__(self):
        self.data = bytearray()
        self.closed = False
        self.error = None

    def write(self, chunk):
        if self.error is not None:
            raise self.error
        self.data.extend(chunk)

    def close(self):
        self.closed = True


class FakeProcess:
    def __init__(self, auto_release=True):
        self.stdin = FakeStdin()
        self.returncode = None
        self.killed = False
        self.terminated = False
        self.wait_entered = threading.Event()
        self.wait_release = threading.Event()
        self.auto_release = auto_release

    def wait(self, timeout=None):
        self.wait_entered.set()
        self.wait_release.wait(5.0)
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9
        if self.auto_release:
            self.wait_release.set()

    def terminate(self):
        self.terminated = True
        self.returncode = -15
        if self.auto_release:
            self.wait_release.set()

    def poll(self):
        return self.returncode

    def finish(self, code=0):
        self.returncode = code
        self.wait_release.set()


class FakePopen:
    def __init__(self, factory=None, launch_gates=None):
        self.lock = threading.Lock()
        self.calls = []
        self.processes = []
        self.launch_entered = threading.Event()
        self.factory = factory or (lambda _index: FakeProcess())
        self.gates = list(launch_gates or [])

    def __call__(self, argv, **kwargs):
        with self.lock:
            index = len(self.calls)
            self.calls.append((list(argv), dict(kwargs)))
        self.launch_entered.set()
        if index < len(self.gates):
            gate = self.gates[index]
            if gate is not None:
                gate.wait(5.0)
        process = self.factory(index)
        with self.lock:
            self.processes.append(process)
        return process

    def call(self, index):
        with self.lock:
            return self.calls[index]

    def process(self, index):
        with self.lock:
            return self.processes[index]


def make_voice(popen, **kwargs):
    return GuideVoice(executable="powershell.exe", popen=popen, **kwargs)


class CleanTextTests(unittest.TestCase):
    def test_short_caption_is_unchanged(self):
        self.assertEqual(clean_text("Click Save."), "Click Save.")
        self.assertEqual(clean_text("Press \u2193 to ask."), "Press \u2193 to ask.")

    def test_empty_and_whitespace_become_empty(self):
        self.assertEqual(clean_text(""), "")
        self.assertEqual(clean_text(" \t\n\r\n "), "")

    def test_markdown_markers_are_removed_without_losing_words(self):
        source = (
            "# Step one\n\n"
            "Read the **selected text** and _note_ the `code`.\n"
            "- First item\n"
            "* Second item\n"
            "1. Numbered item\n"
            "> Quoted line\n\n"
            "[Guide](https://example.com/page) and ![diagram](image.png)\n"
            "```python\nprint('hi')\n```\n"
            "---\n"
        )
        cleaned = clean_text(source)
        for marker in ("#", "**", "`", "```", "https://example.com", "!["):
            self.assertNotIn(marker, cleaned)
        for word in (
            "Step one",
            "selected text",
            "note",
            "code",
            "First item",
            "Second item",
            "1. Numbered item",
            "Quoted line",
            "Guide",
            "diagram",
            "print('hi')",
        ):
            self.assertIn(word, cleaned)

    def test_internal_underscores_are_preserved(self):
        self.assertEqual(clean_text("Use my_file_name here."), "Use my_file_name here.")

    def test_angle_brackets_are_literal_not_ssml(self):
        source = 'Say <speak><break time="1s"/></speak> literally.'
        self.assertEqual(clean_text(source), source)

    def test_long_text_is_bounded_on_a_word_boundary(self):
        cleaned = clean_text(("alpha bravo charlie " * 1000).strip())
        self.assertLessEqual(len(cleaned), MAX_SPEECH_CHARS)
        self.assertTrue(cleaned.startswith("alpha bravo charlie"))
        self.assertTrue(cleaned.endswith("\u2026"))
        self.assertNotIn("  ", cleaned)


class GuideVoiceTests(unittest.TestCase):
    def test_speak_is_async_and_passes_cleaned_text_only_on_stdin(self):
        gate = threading.Event()
        popen = FakePopen(launch_gates=[gate])
        voice = make_voice(popen)
        try:
            started = time.monotonic()
            voice.speak("Hello **guide**.")
            self.assertLess(time.monotonic() - started, 0.3)
            self.assertTrue(voice.is_speaking())
            self.assertTrue(popen.launch_entered.wait(2.0))

            gate.set()
            self.assertTrue(wait_for(lambda: len(popen.processes) == 1))
            process = popen.process(0)
            self.assertTrue(process.wait_entered.wait(2.0))
            self.assertTrue(wait_for(lambda: process.stdin.closed))
            self.assertEqual(bytes(process.stdin.data), b"Hello guide.")

            argv, kwargs = popen.call(0)
            joined = " ".join(argv)
            self.assertIn("powershell", argv[0].lower())
            self.assertIn("-NoProfile", argv)
            self.assertIn("-NonInteractive", argv)
            self.assertIn("-WindowStyle", argv)
            self.assertIn("Hidden", argv)
            self.assertIn("-EncodedCommand", argv)
            self.assertNotIn("-ExecutionPolicy", argv)
            self.assertNotIn("Bypass", argv)
            self.assertNotIn("Hello guide", joined)
            self.assertEqual(kwargs["stdin"], subprocess.PIPE)
            self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            self.assertTrue(kwargs["creationflags"] & 0x08000000)
            self.assertNotIn("cwd", kwargs)

            encoded = argv[argv.index("-EncodedCommand") + 1]
            script = base64.b64decode(encoded).decode("utf-16le")
            self.assertIn("Speak($text)", script)
            self.assertNotIn("SpeakSsml", script)
            self.assertIn("OpenStandardInput", script)

            process.finish()
            self.assertTrue(wait_for(lambda: not voice.is_speaking()))
        finally:
            gate.set()
            voice.close()

    def test_replacement_kills_old_voice_and_old_finish_keeps_new_state(self):
        first = FakeProcess(auto_release=False)
        second = FakeProcess(auto_release=False)
        popen = FakePopen(factory=lambda index: (first, second)[index])
        voice = make_voice(popen)
        try:
            voice.speak("first")
            self.assertTrue(first.wait_entered.wait(2.0))
            self.assertTrue(wait_for(lambda: first.stdin.closed))
            self.assertEqual(bytes(first.stdin.data), b"first")

            voice.speak("second")
            self.assertTrue(first.killed or first.terminated)
            self.assertTrue(wait_for(lambda: len(popen.processes) == 2))
            self.assertTrue(second.wait_entered.wait(2.0))
            self.assertTrue(wait_for(lambda: second.stdin.closed))
            self.assertEqual(bytes(second.stdin.data), b"second")
            self.assertTrue(voice.is_speaking())

            first.finish()
            time.sleep(0.05)
            self.assertTrue(voice.is_speaking())
            self.assertFalse(second.killed or second.terminated)

            second.finish()
            self.assertTrue(wait_for(lambda: not voice.is_speaking()))
        finally:
            first.finish()
            second.finish()
            voice.close()

    def test_stop_and_close_are_idempotent_and_close_blocks_new_speech(self):
        popen = FakePopen()
        voice = make_voice(popen)
        voice.stop()
        voice.stop()
        self.assertFalse(voice.is_speaking())

        voice.speak("one")
        self.assertTrue(wait_for(lambda: len(popen.processes) == 1))
        one = popen.process(0)
        self.assertTrue(one.wait_entered.wait(2.0))
        voice.stop()
        self.assertTrue(one.killed or one.terminated)
        self.assertFalse(voice.is_speaking())
        voice.stop()
        self.assertTrue(wait_for(lambda: one.wait_release.is_set()))

        voice.speak("two")
        self.assertTrue(wait_for(lambda: len(popen.processes) == 2))
        two = popen.process(1)
        self.assertTrue(two.wait_entered.wait(2.0))
        voice.close()
        voice.close()
        voice.stop()
        self.assertTrue(two.killed or two.terminated)
        self.assertFalse(voice.is_speaking())

        calls_before = len(popen.calls)
        voice.speak("ignored")
        time.sleep(0.05)
        self.assertEqual(len(popen.calls), calls_before)
        self.assertFalse(voice.is_speaking())

    def test_empty_speak_stops_current_voice_without_launching_another(self):
        popen = FakePopen()
        voice = make_voice(popen)
        try:
            voice.speak("caption")
            self.assertTrue(wait_for(lambda: len(popen.processes) == 1))
            process = popen.process(0)
            self.assertTrue(process.wait_entered.wait(2.0))
            voice.speak("   ")
            self.assertTrue(process.killed or process.terminated)
            self.assertEqual(len(popen.calls), 1)
            self.assertFalse(voice.is_speaking())
        finally:
            voice.close()

    def test_unavailable_helper_is_graceful_and_idempotent(self):
        popen = FakePopen()
        voice = GuideVoice(which=lambda _name: None, popen=popen)
        voice.speak("nothing to play")
        self.assertFalse(voice.is_speaking())
        self.assertEqual(popen.calls, [])
        voice.stop()
        voice.close()
        voice.close()
        voice.speak("still nothing")
        self.assertFalse(voice.is_speaking())

    def test_launch_failure_is_graceful(self):
        calls = []

        def broken_popen(argv, **kwargs):
            calls.append((argv, kwargs))
            raise OSError("powershell is unavailable")

        voice = GuideVoice(executable="powershell.exe", popen=broken_popen)
        voice.speak("synthetic")
        self.assertTrue(wait_for(lambda: not voice.is_speaking()))
        self.assertEqual(len(calls), 1)
        voice.speak("synthetic again")
        self.assertTrue(wait_for(lambda: not voice.is_speaking()))
        self.assertEqual(len(calls), 2)
        voice.close()

    def test_wait_uses_timeout_and_does_not_retry_without_one(self):
        class WaitRaises(FakeProcess):
            def __init__(self):
                super().__init__()
                self.timeouts = []

            def wait(self, timeout=None):
                self.timeouts.append(timeout)
                self.wait_entered.set()
                raise TypeError("timeout is required")

        process = WaitRaises()
        popen = FakePopen(factory=lambda _index: process)
        voice = make_voice(popen)
        try:
            voice.speak("synthetic")
            self.assertTrue(process.wait_entered.wait(2.0))
            self.assertTrue(wait_for(lambda: not voice.is_speaking()))
            self.assertEqual(process.timeouts, [MAX_SPEECH_SECONDS])
        finally:
            voice.close()

    def test_find_powershell_prefers_fully_qualified_system_path(self):
        root = r"C:\Windows"
        candidate = os.path.join(
            root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
        )
        with (
            mock.patch.object(guide_voice.os, "name", "nt"),
            mock.patch.dict(guide_voice.os.environ, {"SystemRoot": root}),
            mock.patch.object(guide_voice.os.path, "isfile", return_value=True) as isfile,
            mock.patch.object(guide_voice.shutil, "which") as which,
        ):
            self.assertEqual(guide_voice._find_powershell(), candidate)
        isfile.assert_called_once_with(candidate)
        which.assert_not_called()

    def test_find_powershell_falls_back_and_preserves_injected_which(self):
        fallback = r"C:\fallback\powershell.exe"
        with (
            mock.patch.object(guide_voice.os, "name", "nt"),
            mock.patch.dict(guide_voice.os.environ, {"SystemRoot": r"C:\Windows"}),
            mock.patch.object(guide_voice.os.path, "isfile", return_value=False),
            mock.patch.object(
                guide_voice.shutil,
                "which",
                side_effect=lambda name: fallback if name == "powershell.exe" else None,
            ) as which,
        ):
            self.assertEqual(guide_voice._find_powershell(), fallback)
        which.assert_called_once_with("powershell.exe")

        calls = []
        injected = r"C:\custom\powershell.exe"

        def finder(name):
            calls.append(name)
            return injected if name == "powershell.exe" else None

        with mock.patch.object(guide_voice.os, "name", "posix"):
            self.assertEqual(guide_voice._find_powershell(finder), injected)
            self.assertIsNone(guide_voice._find_powershell())
        self.assertEqual(calls, ["powershell.exe"])

    def test_synthesize_wav_uses_hidden_helper_and_cleans_failed_output(self):
        executable = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
        directory = os.path.dirname(os.path.abspath(__file__))
        path = os.path.join(directory, f".guide-voice-mock-{os.getpid()}.wav")
        failed = os.path.join(directory, f".guide-voice-failed-{os.getpid()}.wav")
        try:
            calls = []

            def fake_run(argv, **kwargs):
                calls.append((argv, kwargs))
                with open(path, "wb") as output:
                    output.write(b"RIFF" + b"\0" * 64)
                return subprocess.CompletedProcess(argv, 0)

            with (
                mock.patch.object(
                    guide_voice, "_find_powershell", return_value=executable
                ),
                mock.patch.object(guide_voice.subprocess, "run", side_effect=fake_run),
            ):
                self.assertTrue(synthesize_wav("Hello **guide**.", path))

            self.assertEqual(len(calls), 1)
            argv, kwargs = calls[0]
            self.assertEqual(argv[0], executable)
            self.assertIn("-EncodedCommand", argv)
            self.assertNotIn("-ExecutionPolicy", argv)
            self.assertNotIn("Bypass", argv)
            self.assertNotIn("cwd", kwargs)
            self.assertEqual(kwargs["timeout"], 30)
            self.assertFalse(kwargs["check"])
            self.assertTrue(kwargs["creationflags"] & 0x08000000)
            self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            sent = json.loads(kwargs["input"].decode("utf-8"))
            self.assertEqual(sent, {"text": "Hello guide.", "path": path})

            with (
                mock.patch.object(
                    guide_voice, "_find_powershell", return_value=executable
                ),
                mock.patch.object(
                    guide_voice.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 1),
                ),
            ):
                self.assertFalse(synthesize_wav("Synthetic failure.", failed))
            self.assertFalse(os.path.exists(failed))
        finally:
            for temporary in (path, failed):
                try:
                    os.remove(temporary)
                except OSError:
                    pass

    def test_stop_during_pending_launch_kills_late_process_and_writes_nothing(self):
        gate = threading.Event()
        popen = FakePopen(launch_gates=[gate])
        voice = make_voice(popen)
        try:
            voice.speak("first")
            self.assertTrue(popen.launch_entered.wait(2.0))
            voice.stop()
            self.assertFalse(voice.is_speaking())
            gate.set()
            self.assertTrue(wait_for(lambda: len(popen.processes) == 1))
            process = popen.process(0)
            self.assertTrue(wait_for(lambda: process.killed or process.terminated))
            self.assertEqual(bytes(process.stdin.data), b"")
            self.assertFalse(voice.is_speaking())
        finally:
            gate.set()
            voice.close()

    def test_replacement_during_pending_launch_discards_old_process(self):
        gate = threading.Event()
        first = FakeProcess(auto_release=False)
        second = FakeProcess(auto_release=False)
        popen = FakePopen(
            factory=lambda index: (first, second)[index],
            launch_gates=[gate, None],
        )
        voice = make_voice(popen)
        try:
            voice.speak("old")
            self.assertTrue(popen.launch_entered.wait(2.0))
            voice.speak("new")
            gate.set()
            self.assertTrue(wait_for(lambda: len(popen.processes) == 2))
            self.assertTrue(wait_for(lambda: first.killed or first.terminated))
            self.assertEqual(bytes(first.stdin.data), b"")
            self.assertTrue(second.wait_entered.wait(2.0))
            self.assertTrue(wait_for(lambda: second.stdin.closed))
            self.assertEqual(bytes(second.stdin.data), b"new")
            self.assertTrue(voice.is_speaking())
            self.assertFalse(second.killed or second.terminated)
            second.finish()
            self.assertTrue(wait_for(lambda: not voice.is_speaking()))
            first.finish()
        finally:
            gate.set()
            first.finish()
            second.finish()
            voice.close()


@unittest.skipUnless(os.name == "nt", "Windows SAPI synthesis only")
class WindowsSynthesisTests(unittest.TestCase):
    def test_sapi_synthesizes_synthetic_text_to_wav_without_playback(self):
        fd, path = tempfile.mkstemp(
            prefix=".guide-voice-self-test-",
            suffix=".wav",
            dir=os.path.dirname(os.path.abspath(__file__)),
        )
        os.close(fd)
        os.remove(path)
        try:
            ok = synthesize_wav(
                "Passport guide synthetic voice test. Keep <not-ssml> literal.",
                path,
            )
            if not ok:
                self.skipTest("Windows SAPI WAV synthesis is unavailable")
            self.assertTrue(ok)
            self.assertTrue(os.path.isfile(path))
            self.assertGreater(os.path.getsize(path), 44)
            with wave.open(path, "rb") as wav:
                self.assertGreater(wav.getnframes(), 0)
                self.assertGreater(wav.getframerate(), 0)
                frames = wav.readframes(wav.getnframes())
            self.assertTrue(any(frames))
        finally:
            try:
                os.remove(path)
            except OSError:
                pass


if __name__ == "__main__":
    unittest.main()
