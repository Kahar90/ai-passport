import ctypes
import os
import re
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import tempfile
import unittest
import wave
from pathlib import Path
from unittest import mock

from bridge import direct as direct_module
from bridge.audio import write_wav
from bridge.direct import (
    CF_UNICODETEXT,
    DirectPipeline,
    FailedWavError,
    MAX_TEXT_CHARS,
    MinutesNotFoundError,
    PasteError,
    TranscriptionError,
    WindowsClipboard,
    failed_wav_dir,
    latest_failed_wav,
    list_failed_wavs,
    retry_latest_failed_wav,
    save_failed_wav,
)


STAMP_RE = re.compile(r"^\d{8}T\d{6}\d{9}\.wav$")


def make_wav(path, sample=1000):
    write_wav(str(path), struct.pack("<h", sample))
    return Path(path)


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
    def __init__(self, text="result", error=None, on_transcribe=None):
        self.text = text
        self.error = error
        self.on_transcribe = on_transcribe
        self.paths = []
        self.existed = []

    def transcribe(self, path):
        self.paths.append(path)
        self.existed.append(os.path.isfile(path))
        if self.on_transcribe is not None:
            self.on_transcribe(path)
        if self.error is not None:
            raise self.error
        return self.text


class FakeClipboard:
    def __init__(self, error=None):
        self.error = error
        self.texts = []

    def set_text(self, text):
        if self.error is not None:
            raise self.error
        self.texts.append(text)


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


class FailedWavStoreTests(unittest.TestCase):
    def test_failed_dir_uses_config_app_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": tmp}):
                self.assertEqual(failed_wav_dir(), Path(tmp) / "Passport" / "failed")

    def test_save_copies_timestamped_wav_and_creates_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_wav(Path(tmp) / "source.wav")
            target = Path(tmp) / "failed"
            dest = save_failed_wav(source, directory=target, now_ns=1_700_000_000_000_000_000)
            self.assertEqual(dest.parent, target)
            self.assertRegex(dest.name, STAMP_RE)
            self.assertEqual(dest.read_bytes(), source.read_bytes())
            self.assertTrue(source.is_file())
            self.assertEqual(list(target.iterdir()), [dest])

    def test_keep_newest_five(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.wav"
            target = Path(tmp) / "failed"
            saved = []
            for index in range(7):
                make_wav(source, sample=index + 1)
                saved.append(
                    save_failed_wav(
                        source,
                        directory=target,
                        now_ns=1_700_000_000_000_000_000 + index * 1_000_000,
                    )
                )
            remaining = list_failed_wavs(target)
            self.assertEqual(remaining, list(reversed(saved[-5:])))
            self.assertEqual(set(target.iterdir()), set(saved[-5:]))

    def test_same_timestamp_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.wav"
            target = Path(tmp) / "failed"
            make_wav(source, sample=1)
            first = save_failed_wav(source, directory=target, now_ns=123)
            make_wav(source, sample=2)
            second = save_failed_wav(source, directory=target, now_ns=123)
            self.assertNotEqual(first, second)
            self.assertTrue(first.is_file())
            self.assertTrue(second.is_file())
            self.assertEqual(len(list_failed_wavs(target)), 2)

    def test_missing_source_raises_and_leaves_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "failed"
            with self.assertRaises(FailedWavError):
                save_failed_wav(Path(tmp) / "missing.wav", directory=target)
            self.assertFalse(target.exists())

    def test_invalid_arguments_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = make_wav(Path(tmp) / "source.wav")
            for keep in (0, -1, True, "2"):
                with self.subTest(keep=keep):
                    with self.assertRaises(ValueError):
                        save_failed_wav(source, directory=Path(tmp) / "failed", keep=keep)
            for now_ns in (-1, True, "1"):
                with self.subTest(now_ns=now_ns):
                    with self.assertRaises(ValueError):
                        save_failed_wav(
                            source, directory=Path(tmp) / "failed", now_ns=now_ns
                        )

    def test_list_ignores_non_wav_and_missing_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "failed"
            target.mkdir()
            wav = make_wav(target / "a.wav")
            (target / "notes.txt").write_text("x", encoding="utf-8")
            (target / "sub.wav").mkdir()
            self.assertEqual(list_failed_wavs(target), [wav])
            self.assertEqual(latest_failed_wav(target), wav)
            self.assertIsNone(latest_failed_wav(Path(tmp) / "none"))


class RetryTests(unittest.TestCase):
    def test_retry_without_saved_wav_returns_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            transcriber = FakeTranscriber()
            clipboard = FakeClipboard()
            self.assertFalse(
                retry_latest_failed_wav(
                    transcriber, clipboard, directory=Path(tmp) / "none"
                )
            )
            self.assertEqual(transcriber.paths, [])
            self.assertEqual(clipboard.texts, [])

    def test_retry_success_copies_text_and_deletes_newest(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.wav"
            target = Path(tmp) / "failed"
            make_wav(source, sample=1)
            older = save_failed_wav(source, directory=target, now_ns=1000)
            make_wav(source, sample=2)
            newest = save_failed_wav(source, directory=target, now_ns=2000)
            transcriber = FakeTranscriber(text="hello world")
            clipboard = FakeClipboard()
            self.assertTrue(
                retry_latest_failed_wav(transcriber, clipboard, directory=target)
            )
            self.assertEqual(transcriber.paths, [str(newest)])
            self.assertEqual(transcriber.existed, [True])
            self.assertEqual(clipboard.texts, ["hello world"])
            self.assertFalse(newest.exists())
            self.assertTrue(older.exists())
            self.assertEqual(list_failed_wavs(target), [older])

    def test_transcription_failure_keeps_wav(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "failed"
            saved = save_failed_wav(
                make_wav(Path(tmp) / "source.wav"), directory=target, now_ns=1000
            )
            transcriber = FakeTranscriber(error=TranscriptionError("timed out", 124))
            clipboard = FakeClipboard()
            with self.assertRaises(TranscriptionError):
                retry_latest_failed_wav(transcriber, clipboard, directory=target)
            self.assertEqual(transcriber.existed, [True])
            self.assertTrue(saved.is_file())
            self.assertEqual(clipboard.texts, [])

    def test_clipboard_failure_keeps_wav(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "failed"
            saved = save_failed_wav(
                make_wav(Path(tmp) / "source.wav"), directory=target, now_ns=1000
            )
            transcriber = FakeTranscriber(text="hello")
            clipboard = FakeClipboard(error=PasteError("clipboard open failed"))
            with self.assertRaises(PasteError):
                retry_latest_failed_wav(transcriber, clipboard, directory=target)
            self.assertEqual(transcriber.paths, [str(saved)])
            self.assertTrue(saved.is_file())

    def test_a_silent_recording_never_hides_one_with_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "failed"
            source = make_wav(Path(tmp) / "source.wav")
            spoken = save_failed_wav(source, directory=target, now_ns=1000)
            for stamp in range(2000, 9000, 1000):
                silent = save_failed_wav(
                    source, directory=target, now_ns=stamp, silent=True
                )
            self.assertEqual(list_failed_wavs(target), [spoken, silent])
            clipboard = FakeClipboard()
            transcriber = FakeTranscriber(text="hello")
            self.assertTrue(
                retry_latest_failed_wav(transcriber, clipboard, directory=target)
            )
            self.assertEqual(transcriber.paths, [str(spoken)])
            self.assertEqual(list_failed_wavs(target), [silent])

    def test_a_recording_found_empty_is_set_aside_for_the_one_before_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "failed"
            source = make_wav(Path(tmp) / "source.wav")
            older = save_failed_wav(source, directory=target, now_ns=1000)
            newest = save_failed_wav(source, directory=target, now_ns=2000)
            transcriber = FakeTranscriber()
            transcriber.on_transcribe = lambda path: setattr(
                transcriber, "text", "" if path == str(newest) else "older words"
            )
            clipboard = FakeClipboard()
            self.assertTrue(
                retry_latest_failed_wav(transcriber, clipboard, directory=target)
            )
            self.assertEqual(clipboard.texts, ["older words"])
            self.assertEqual(transcriber.paths, [str(newest), str(older)])
            self.assertEqual(len(list_failed_wavs(target)), 1)
            transcriber.on_transcribe, transcriber.text = None, ""
            with self.assertRaises(TranscriptionError) as caught:
                retry_latest_failed_wav(transcriber, clipboard, directory=target)
            self.assertTrue(caught.exception.no_speech)
            self.assertEqual(len(list_failed_wavs(target)), 1)

    def test_invalid_text_keeps_wav(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "failed"
            saved = save_failed_wav(
                make_wav(Path(tmp) / "source.wav"), directory=target, now_ns=1000
            )
            for text in ("x" * (MAX_TEXT_CHARS + 1), None, 42):
                with self.subTest(text_type=type(text).__name__):
                    transcriber = FakeTranscriber(text=text)
                    clipboard = FakeClipboard()
                    with self.assertRaises(TranscriptionError):
                        retry_latest_failed_wav(transcriber, clipboard, directory=target)
                    self.assertTrue(saved.is_file())
                    self.assertEqual(clipboard.texts, [])


class PipelineFailedWavTests(unittest.TestCase):
    def make(self, root, transcriber=None, paster=None, focus=None, decoder=None, failed_dir=True, statuses=None):
        temp_dir = Path(root) / "tmp"
        temp_dir.mkdir(exist_ok=True)
        failed = Path(root) / "failed"
        if statuses is None:
            statuses = []
        target_failed = str(failed) if failed_dir is True else failed_dir
        pipeline = DirectPipeline(
            decoder or FakeDecoder(),
            transcriber or FakeTranscriber(),
            paster or FakePaster(),
            focus or FakeFocus(),
            on_status=lambda name, number: statuses.append((name, number)),
            temp_dir=str(temp_dir),
            failed_dir=target_failed,
        )
        return pipeline, statuses, temp_dir, failed

    def run_job(self, pipeline, validator=None, hwnd=7):
        if validator is None:
            validator = lambda token: True
        self.assertTrue(pipeline.submit([b"\x01"], 1, hwnd, validator))
        self.assertTrue(pipeline.wait_idle(5.0))

    def test_transcribe_error_keeps_wav_and_removes_temp(self):
        with tempfile.TemporaryDirectory() as tmp:
            seen = []

            def status(name, number):
                seen.append((name, number))
                if name == "transcribe_error":
                    saved = list_failed_wavs(Path(tmp) / "failed")
                    seen.append(("saved_visible", len(saved)))

            pipeline, statuses, temp_dir, failed = self.make(
                tmp,
                transcriber=FakeTranscriber(error=TranscriptionError("t", 124)),
                statuses=[],
            )
            pipeline._on_status = status
            self.run_job(pipeline)
            saved = list_failed_wavs(failed)
            self.assertEqual(len(saved), 1)
            with wave.open(str(saved[0]), "rb") as wav:
                self.assertGreaterEqual(wav.getnframes(), 1)
            self.assertEqual(list(temp_dir.iterdir()), [])
            self.assertIn(("transcribe_error", 124), seen)
            self.assertIn(("saved_visible", 1), seen)
            pipeline.close()

    def test_failed_events_keep_wav_but_cancel_and_success_do_not(self):
        cases = [
            ("minutes_not_found", {"transcriber": FakeTranscriber(error=MinutesNotFoundError("m"))}, 1),
            ("empty_text", {"transcriber": FakeTranscriber(text="")}, 1),
            ("invalid_text", {"transcriber": FakeTranscriber(text="x" * (MAX_TEXT_CHARS + 1))}, 1),
            ("paste_error", {"paster": FakePaster(error=RuntimeError("no"))}, 1),
            ("decode_error", {"decoder": FakeDecoder(fail=True)}, 1),
            ("empty_audio", {"decoder": FakeDecoder(chunk=b"")}, 1),
        ]
        for event, kwargs, expected in cases:
            with self.subTest(event=event):
                with tempfile.TemporaryDirectory() as tmp:
                    pipeline, statuses, temp_dir, failed = self.make(tmp, **kwargs)
                    self.run_job(pipeline)
                    self.assertIn(event, [name for name, _ in statuses])
                    self.assertEqual(len(list_failed_wavs(failed)), expected)
                    pipeline.close()

        with tempfile.TemporaryDirectory() as tmp:
            pipeline, statuses, temp_dir, failed = self.make(
                tmp, transcriber=FakeTranscriber(text="hello")
            )
            self.run_job(pipeline)
            self.assertIn(("pasted", 5), statuses)
            self.assertEqual(list_failed_wavs(failed), [])
            pipeline.close()

        with tempfile.TemporaryDirectory() as tmp:
            valid = [True]

            def cancel_during(path):
                valid[0] = False

            pipeline, statuses, temp_dir, failed = self.make(
                tmp,
                transcriber=FakeTranscriber(text="hello", on_transcribe=cancel_during),
            )
            self.run_job(pipeline, validator=lambda token: valid[0])
            self.assertIn(("cancelled", 0), statuses)
            self.assertEqual(list_failed_wavs(failed), [])
            pipeline.close()

    def test_focus_change_before_wav_keeps_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipeline, statuses, temp_dir, failed = self.make(
                tmp, focus=FakeFocus(8), paster=FakePaster()
            )
            self.run_job(pipeline, hwnd=7)
            self.assertIn(("focus_changed", 0), statuses)
            self.assertEqual(len(list_failed_wavs(failed)), 1)
            self.assertEqual(list(temp_dir.iterdir()), [])
            pipeline.close()

    def test_focus_change_after_wav_keeps_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            focus = FakeFocus(7)

            def move_focus(path):
                focus.hwnd = 8

            pipeline, statuses, temp_dir, failed = self.make(
                tmp,
                transcriber=FakeTranscriber(text="hello", on_transcribe=move_focus),
                focus=focus,
                paster=FakePaster(),
            )
            self.run_job(pipeline)
            self.assertIn(("focus_changed", 0), statuses)
            self.assertEqual(len(list_failed_wavs(failed)), 1)
            pipeline.close()

    def test_keeps_only_newest_five(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipeline, statuses, temp_dir, failed = self.make(
                tmp, transcriber=FakeTranscriber(error=TranscriptionError("t", 5))
            )
            for _ in range(7):
                self.run_job(pipeline)
            saved = list_failed_wavs(failed)
            self.assertEqual(len(saved), 5)
            self.assertEqual(list(temp_dir.iterdir()), [])
            pipeline.close()

    def test_without_failed_dir_nothing_is_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                direct_module, "failed_wav_dir", lambda: Path(tmp) / "default"
            ):
                pipeline, statuses, temp_dir, failed = self.make(
                    tmp,
                    transcriber=FakeTranscriber(error=TranscriptionError("t", 5)),
                    failed_dir=None,
                )
                self.run_job(pipeline)
                self.assertFalse((Path(tmp) / "default").exists())
                self.assertEqual(list_failed_wavs(failed), [])
                pipeline.close()

    def test_invalid_failed_dir_rejected(self):
        for value in ("", "   ", 12):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    DirectPipeline(
                        FakeDecoder(),
                        FakeTranscriber(),
                        FakePaster(),
                        FakeFocus(),
                        failed_dir=value,
                    )


class FakeKernel32:
    def __init__(self, fail_alloc=False, fail_lock=False):
        self.fail_alloc = fail_alloc
        self.fail_lock = fail_lock
        self.next_handle = 100
        self.buffers = {}
        self.freed = []

    def GlobalAlloc(self, flags, size):
        if self.fail_alloc:
            return None
        handle = self.next_handle
        self.next_handle += 1
        self.buffers[handle] = ctypes.create_string_buffer(size)
        return handle

    def GlobalLock(self, handle):
        if self.fail_lock:
            return None
        return ctypes.addressof(self.buffers[handle])

    def GlobalUnlock(self, handle):
        return 1

    def GlobalFree(self, handle):
        self.freed.append(handle)
        self.buffers.pop(handle, None)
        return None


class FakeUser32:
    def __init__(self, fail_open=False, fail_empty=False, fail_set=False):
        self.fail_open = fail_open
        self.fail_empty = fail_empty
        self.fail_set = fail_set
        self.opened = 0
        self.closed = 0
        self.emptied = 0
        self.formats = []
        self.text = None
        self.kernel32 = None

    def OpenClipboard(self, owner):
        if self.fail_open:
            return 0
        self.opened += 1
        return 1

    def EmptyClipboard(self):
        if self.fail_empty:
            return 0
        self.emptied += 1
        return 1

    def CloseClipboard(self):
        self.closed += 1
        return 1

    def SetClipboardData(self, fmt, handle):
        if self.fail_set:
            return None
        self.formats.append(fmt)
        buffer = self.kernel32.buffers.pop(handle)
        self.text = buffer.raw.decode("utf-16-le")
        return handle


class WindowsClipboardTests(unittest.TestCase):
    def make(self, user32=None, kernel32=None):
        user32 = FakeUser32() if user32 is None else user32
        kernel32 = FakeKernel32() if kernel32 is None else kernel32
        user32.kernel32 = kernel32
        patcher = mock.patch.object(
            direct_module, "_clipboard_libs", return_value=(user32, kernel32)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return WindowsClipboard(), user32, kernel32

    def test_set_text_uses_win32_clipboard_once(self):
        clipboard, user32, kernel32 = self.make()
        clipboard.set_text("héllo")
        self.assertEqual(user32.opened, 1)
        self.assertEqual(user32.emptied, 1)
        self.assertEqual(user32.closed, 1)
        self.assertEqual(user32.formats, [CF_UNICODETEXT])
        self.assertEqual(user32.text, "héllo\x00")
        self.assertEqual(kernel32.buffers, {})
        self.assertEqual(kernel32.freed, [])

    def test_empty_or_non_text_is_noop(self):
        clipboard, user32, kernel32 = self.make()
        clipboard.set_text("")
        clipboard.set_text(None)
        clipboard.set_text(42)
        self.assertEqual(user32.opened, 0)
        self.assertEqual(user32.closed, 0)
        self.assertEqual(kernel32.buffers, {})

    def test_a_clipboard_that_is_in_use_for_a_moment_is_tried_again(self):
        clipboard, user32, _kernel32 = self.make()
        opens, tries = user32.OpenClipboard, []

        def in_use_twice(owner):
            tries.append(owner)
            return opens(owner) if len(tries) > 2 else 0

        user32.OpenClipboard = in_use_twice
        clipboard.set_text("hello")
        self.assertEqual(user32.text, "hello\x00")
        self.assertEqual(user32.closed, 1)

    def test_open_failure_frees_handle(self):
        clipboard, user32, kernel32 = self.make(user32=FakeUser32(fail_open=True))
        with self.assertRaises(PasteError):
            clipboard.set_text("hello")
        self.assertEqual(len(kernel32.freed), 1)
        self.assertEqual(kernel32.buffers, {})
        self.assertEqual(user32.closed, 0)

    def test_set_failure_closes_and_frees_handle(self):
        clipboard, user32, kernel32 = self.make(user32=FakeUser32(fail_set=True))
        with self.assertRaises(PasteError):
            clipboard.set_text("hello")
        self.assertEqual(user32.closed, 1)
        self.assertEqual(len(kernel32.freed), 1)
        self.assertEqual(kernel32.buffers, {})

    def test_alloc_lock_and_clear_failures_reported(self):
        clipboard, user32, kernel32 = self.make(
            kernel32=FakeKernel32(fail_alloc=True)
        )
        with self.assertRaises(PasteError):
            clipboard.set_text("hello")
        self.assertEqual(user32.opened, 0)

        clipboard, user32, kernel32 = self.make(
            kernel32=FakeKernel32(fail_lock=True)
        )
        with self.assertRaises(PasteError):
            clipboard.set_text("hello")
        self.assertEqual(len(kernel32.freed), 1)

        clipboard, user32, kernel32 = self.make(
            user32=FakeUser32(fail_empty=True)
        )
        with self.assertRaises(PasteError):
            clipboard.set_text("hello")
        self.assertEqual(user32.closed, 1)
        self.assertEqual(len(kernel32.freed), 1)

    def test_requires_windows(self):
        with mock.patch.object(direct_module.sys, "platform", "linux"):
            with self.assertRaises(PasteError):
                WindowsClipboard()


if __name__ == "__main__":
    unittest.main()
