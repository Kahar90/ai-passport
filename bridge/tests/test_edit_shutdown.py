import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import io
import struct
import subprocess
import threading
import time
import unittest
from types import SimpleNamespace

from bridge.direct import DirectPipeline, EditError, MinutesEditor
from bridge.protocol import DictationStatus


class FakeStdin:
    def __init__(self):
        self.data = bytearray()
        self.closed = False

    def write(self, chunk):
        self.data.extend(chunk)

    def close(self):
        self.closed = True


class FakeStdout:
    def __init__(self, data=b""):
        self._stream = io.BytesIO(data)

    def read(self, size=-1):
        return self._stream.read(size)


class BlockingProcess:
    def __init__(self, stdout=b"", returncode_on_kill=-9):
        self.stdin = FakeStdin()
        self.stdout = FakeStdout(stdout)
        self.returncode = None
        self.returncode_on_kill = returncode_on_kill
        self.wait_started = threading.Event()
        self.kill_event = threading.Event()
        self.kill_calls = 0
        self.terminate_calls = 0
        self.killed = False
        self.terminated = False
        self.reaped = False
        self.wait_calls = 0

    def wait(self, timeout=None):
        self.wait_calls += 1
        self.wait_started.set()
        if not self.kill_event.wait(timeout):
            raise subprocess.TimeoutExpired(["Minutes.exe"], timeout)
        self.reaped = True
        return self.returncode

    def kill(self):
        self.kill_calls += 1
        self.killed = True
        if self.returncode is None:
            self.returncode = self.returncode_on_kill
        self.kill_event.set()

    def terminate(self):
        self.terminate_calls += 1
        self.terminated = True
        if self.returncode is None:
            self.returncode = self.returncode_on_kill
        self.kill_event.set()


class FakePopen:
    def __init__(self, process, block_launch=False):
        self.process = process
        self.block_launch = block_launch
        self.launch_started = threading.Event()
        self.allow_launch = threading.Event()
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        self.launch_started.set()
        if self.block_launch and not self.allow_launch.wait(5.0):
            raise RuntimeError("launch was not released")
        return self.process


class FakeDecoder:
    def reset(self):
        pass

    def decode(self, payload):
        return struct.pack("<h", 1000)


class FakeTranscriber:
    def __init__(self, text="make it formal"):
        self.text = text
        self.paths = []

    def transcribe(self, path):
        self.paths.append(path)
        return self.text


class BlockingTranscriber(FakeTranscriber):
    def __init__(self):
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def transcribe(self, path):
        self.paths.append(path)
        self.started.set()
        if not self.release.wait(5.0):
            raise RuntimeError("transcriber was not released")
        return self.text


class FakeSelection:
    def __init__(self, text="hello"):
        self.snapshot = SimpleNamespace(text=text)
        self.replaces = []

    def replace(self, snapshot, text):
        self.replaces.append((snapshot, text))
        return True


class FakePaster:
    def __init__(self):
        self.texts = []

    def paste(self, text):
        self.texts.append(text)


class FakeFocus:
    def current(self):
        return 7


class EditShutdownTests(unittest.TestCase):
    def make_pipeline(self, editor, transcriber=None):
        self.events = []
        self.statuses = []
        self.selection = FakeSelection()
        self.paster = FakePaster()
        pipeline = DirectPipeline(
            FakeDecoder(),
            transcriber or FakeTranscriber(),
            self.paster,
            FakeFocus(),
            on_status=lambda name, number: self.events.append((name, number)),
            on_dictation_status=self.statuses.append,
            editor=editor,
            selection=self.selection,
        )
        return pipeline

    def submit_edit(self, pipeline):
        self.assertTrue(
            pipeline.submit_edit(
                [b"\x01"],
                1,
                self.selection.snapshot,
                lambda token: True,
            )
        )

    def test_close_terminates_and_reaps_active_editor_promptly(self):
        process = BlockingProcess(stdout=b'{"text": "edited"}')
        popen = FakePopen(process)
        editor = MinutesEditor("C:/Minutes/Minutes.exe", popen=popen)
        pipeline = self.make_pipeline(editor)
        self.submit_edit(pipeline)
        self.assertTrue(popen.launch_started.wait(5.0))
        self.assertTrue(process.wait_started.wait(5.0))

        started = time.monotonic()
        pipeline.close()
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 2.0)
        self.assertTrue(process.killed)
        self.assertTrue(process.reaped)
        self.assertFalse(pipeline.busy)
        self.assertEqual(self.selection.replaces, [])
        self.assertEqual(self.paster.texts, [])
        self.assertIsNone(pipeline.last_edit_result)
        self.assertEqual(self.statuses, [DictationStatus.EDITING])
        self.assertEqual(self.events[-1], ("cancelled", 0))

    def test_close_during_launch_race_terminates_and_reaps_returned_process(self):
        process = BlockingProcess(stdout=b'{"text": "edited"}')
        popen = FakePopen(process, block_launch=True)
        editor = MinutesEditor("C:/Minutes/Minutes.exe", popen=popen)
        cancel_called = threading.Event()
        original_cancel = editor.cancel

        def cancel():
            original_cancel()
            cancel_called.set()

        editor.cancel = cancel
        pipeline = self.make_pipeline(editor)
        self.submit_edit(pipeline)
        self.assertTrue(popen.launch_started.wait(5.0))

        close_thread = threading.Thread(target=pipeline.close)
        close_thread.start()
        self.assertTrue(cancel_called.wait(5.0))
        popen.allow_launch.set()
        close_thread.join(5.0)

        self.assertFalse(close_thread.is_alive())
        self.assertTrue(process.killed)
        self.assertTrue(process.reaped)
        self.assertFalse(pipeline.busy)
        self.assertEqual(self.selection.replaces, [])
        self.assertEqual(self.paster.texts, [])
        self.assertIsNone(pipeline.last_edit_result)

    def test_cancelled_editor_cannot_apply_or_paste_valid_output(self):
        process = BlockingProcess(
            stdout=b'{"text": "edited"}', returncode_on_kill=0
        )
        popen = FakePopen(process)
        editor = MinutesEditor("C:/Minutes/Minutes.exe", popen=popen)
        pipeline = self.make_pipeline(editor)
        self.submit_edit(pipeline)
        self.assertTrue(popen.launch_started.wait(5.0))
        self.assertTrue(process.wait_started.wait(5.0))

        pipeline.close()

        self.assertTrue(process.killed)
        self.assertTrue(process.reaped)
        self.assertEqual(process.returncode, 0)
        self.assertEqual(self.selection.replaces, [])
        self.assertEqual(self.paster.texts, [])
        self.assertIsNone(pipeline.last_edit_result)
        self.assertNotIn(DictationStatus.UPDATED(6), self.statuses)
        self.assertEqual(self.events[-1], ("cancelled", 0))

    def test_close_before_editor_launch_cancels_without_starting_subprocess(self):
        process = BlockingProcess(stdout=b'{"text": "edited"}')
        popen = FakePopen(process)
        editor = MinutesEditor("C:/Minutes/Minutes.exe", popen=popen)
        cancel_called = threading.Event()
        original_cancel = editor.cancel

        def cancel():
            original_cancel()
            cancel_called.set()

        editor.cancel = cancel
        transcriber = BlockingTranscriber()
        pipeline = self.make_pipeline(editor, transcriber=transcriber)
        self.submit_edit(pipeline)
        self.assertTrue(transcriber.started.wait(5.0))

        close_thread = threading.Thread(target=pipeline.close)
        close_thread.start()
        self.assertTrue(cancel_called.wait(5.0))
        transcriber.release.set()
        close_thread.join(5.0)

        self.assertFalse(close_thread.is_alive())
        self.assertEqual(popen.calls, [])
        self.assertEqual(process.kill_calls, 0)
        self.assertFalse(pipeline.busy)
        self.assertEqual(self.selection.replaces, [])
        self.assertEqual(self.paster.texts, [])
        self.assertEqual(self.events[-1], ("cancelled", 0))

    def test_cancelled_editor_refuses_later_edit_without_launch(self):
        process = BlockingProcess(stdout=b'{"text": "edited"}')
        popen = FakePopen(process)
        editor = MinutesEditor("C:/Minutes/Minutes.exe", popen=popen)
        editor.cancel()
        editor.cancel()
        with self.assertRaises(EditError):
            editor.edit("original", "instruction")
        self.assertEqual(popen.calls, [])


if __name__ == "__main__":
    unittest.main()
