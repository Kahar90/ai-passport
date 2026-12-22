import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import asyncio
import contextlib
import io
import json
import subprocess
import unittest
from types import SimpleNamespace
from unittest import mock

from bridge import cli
from bridge.ask import AskResult
from bridge.audio import AudioError
from bridge.config import Config, default_name
from bridge.direct import (
    DirectControl,
    DirectPipeline,
    DirectSink,
    EDIT_MAX_TIMEOUT,
    EDIT_MIN_TIMEOUT,
    EditError,
    MAX_EDIT_STDOUT_BYTES,
    MAX_TEXT_CHARS,
    OverlapError,
    minutes_supports,
)
from bridge.protocol import (
    DictationStatus,
    Packet,
    STATUS_CODES,
    STATUS_EDITING,
    STATUS_EDIT_FAILED,
    STATUS_READY_TO_COPY,
    STATUS_SELECT_TEXT_FIRST,
    STATUS_UPDATED,
    TYPE_DONE,
    TYPE_EDIT_ENABLE,
    TYPE_EDIT_START,
    TYPE_END,
    TYPE_START,
    TYPE_STATUS,
    decode_packet,
    edit_enable_packet,
    encode_packet,
    hello_packet,
    status_packet,
)
from bridge.runner import BridgeRunner
from bridge.session import Receiver
from bridge.status import status_from_direct_event


class FakeStdin:
    def __init__(self):
        self.data = b""
        self.closed = False
        self.error = None

    def write(self, chunk):
        if self.error is not None:
            raise self.error
        self.data += chunk

    def close(self):
        self.closed = True


class FakeStdout:
    def __init__(self, data=b""):
        self._stream = io.BytesIO(data)

    def read(self, size=-1):
        return self._stream.read(size)


class FakeProcess:
    def __init__(self, stdout=b"", returncode=0, wait_exc=None, write_error=None):
        self.stdin = FakeStdin()
        if write_error is not None:
            self.stdin.error = write_error
        self.stdout = FakeStdout(stdout)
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


class ProtocolEditTests(unittest.TestCase):
    def test_edit_start_and_edit_enable_round_trip_without_payload(self):
        start = Packet(TYPE_EDIT_START, 0x1234, 0)
        self.assertEqual(encode_packet(start).hex(), "09341200000000")
        self.assertEqual(decode_packet(encode_packet(start)), start)
        enable = edit_enable_packet()
        self.assertEqual(enable, Packet(TYPE_EDIT_ENABLE, 1, 0))
        self.assertEqual(encode_packet(enable).hex(), "0a010000000000")
        self.assertEqual(decode_packet(encode_packet(enable)), enable)
        for ptype in (TYPE_EDIT_START, TYPE_EDIT_ENABLE):
            with self.assertRaises(ValueError):
                Packet(ptype, 1, 0, b"x")
            raw = bytes([ptype, 1, 0, 0, 0, 0, 0]) + b"x"
            with self.assertRaises(ValueError):
                decode_packet(raw)

    def test_edit_status_codes_and_names(self):
        expected = {
            STATUS_EDITING: ("EDITING", 6, 0),
            STATUS_UPDATED: ("UPDATED", 7, 5),
            STATUS_SELECT_TEXT_FIRST: ("SELECT_TEXT_FIRST", 8, 0),
            STATUS_EDIT_FAILED: ("EDIT_FAILED", 9, 0),
            STATUS_READY_TO_COPY: ("READY_TO_COPY", 10, 0),
        }
        self.assertTrue(set(expected).issubset(STATUS_CODES))
        for code, (name, number, value) in expected.items():
            with self.subTest(code=code):
                self.assertEqual(code, number)
                factory = getattr(DictationStatus, name)
                status = factory(value) if callable(factory) else factory
                self.assertEqual(status, DictationStatus(code, value))
                self.assertEqual(status.sequence, (code << 24) | value)
        for code in (STATUS_EDITING, STATUS_SELECT_TEXT_FIRST, STATUS_READY_TO_COPY):
            with self.assertRaises(ValueError):
                DictationStatus(code, 1)
        with self.assertRaises(ValueError):
            DictationStatus.UPDATED(-1)
        with self.assertRaises(ValueError):
            DictationStatus.EDIT_FAILED(99)
        self.assertEqual(DictationStatus.EDIT_FAILED(), DictationStatus.EDIT_FAILED(0))
        for event, number, status in (
            ("editing", 5, DictationStatus.EDITING),
            ("updated", 5, DictationStatus.UPDATED(5)),
            ("select_text", 5, DictationStatus.SELECT_TEXT_FIRST),
            ("edit_failed", 0, DictationStatus.EDIT_FAILED(0)),
            ("ready_to_copy", 5, DictationStatus.READY_TO_COPY),
        ):
            self.assertEqual(status_from_direct_event(event, number), status)
        self.assertEqual(status_from_direct_event("edit_failed", 7), DictationStatus.EDIT_FAILED(7))
        self.assertEqual(status_from_direct_event("edit_failed", 99), DictationStatus.EDIT_FAILED(0))
        self.assertIsNone(status_from_direct_event("edit_cancelled"))


class SupportsEditTests(unittest.TestCase):
    def test_detects_edit_selection_in_help(self):
        process = FakeProcess(stdout=b"usage: Minutes.exe --edit-selection --json")
        fake = FakePopen(process)
        self.assertTrue(minutes_supports("C:/Minutes/Minutes.exe", "--edit-selection", popen=fake))
        argv, kwargs = fake.calls[0]
        self.assertEqual(argv, ["C:/Minutes/Minutes.exe", "--help"])
        self.assertIs(kwargs["shell"], False)

    def test_missing_flag_errors_and_timeout_fail_closed(self):
        for process in (
            FakeProcess(stdout=b"usage: Minutes.exe --post-process"),
            FakeProcess(stdout=b"--edit-selection", returncode=2),
            FakeProcess(wait_exc=subprocess.TimeoutExpired(["Minutes.exe"], 1.0)),
            FakeProcess(stdout=b"x" * 100000),
        ):
            with self.subTest(process=process):
                fake = FakePopen(process)
                self.assertFalse(
                    minutes_supports("C:/Minutes/Minutes.exe", "--edit-selection", timeout=1.0, popen=fake)
                )
        self.assertFalse(minutes_supports("", "--edit-selection", popen=FakePopen()))
        self.assertFalse(
            minutes_supports(
                "C:/missing.exe", "--edit-selection", popen=FakePopen(launch_exc=OSError(2, "missing"))
            )
        )


class SupportsFlagTests(unittest.TestCase):
    def test_each_flag_is_found_only_when_help_lists_it(self):
        help_text = b"usage: Minutes.exe --add-custom-word WORD"
        for flag, expected in (("--add-custom-word", True), ("--edit-selection", False)):
            with self.subTest(flag=flag):
                fake = FakePopen(FakeProcess(stdout=help_text))
                self.assertEqual(
                    minutes_supports("C:/Minutes/Minutes.exe", flag, popen=fake), expected
                )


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
        return b"\x00\x00"


class FakeTranscriber:
    def __init__(self, text="make it formal", error=None):
        self.text = text
        self.error = error
        self.paths = []
        self.existed = []

    def transcribe(self, path):
        self.paths.append(path)
        self.existed.append(os.path.isfile(path))
        if self.error is not None:
            raise self.error
        return self.text


class FakeEditor:
    def __init__(self, result="Hello.", error=None):
        self.result = result
        self.error = error
        self.calls = []

    def edit(self, selected, instruction):
        self.calls.append((selected, instruction))
        if self.error is not None:
            raise self.error
        return self.result


class EditController:
    """A controller that serves a Hermes asker for the edit path."""

    def __init__(self, asker=None, target="hermes-target"):
        self._asker = asker
        self._target = target
        self.pipeline = None

    def attach_pipeline(self, pipeline):
        self.pipeline = pipeline

    def detach_pipeline(self, pipeline):
        if self.pipeline is pipeline:
            self.pipeline = None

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


def edit_asker(result="Hello.", error=None):
    """A FakeHermesAsker that answers every edit with a replace result."""
    from bridge.tests.hermes_fakes import FakeHermesAsker

    if error is not None:
        return FakeHermesAsker(error=error)
    return FakeHermesAsker(result=AskResult("replace", result))


class FakeSelection:
    def __init__(self, text="hello", replace_result=True, capture_error=None, replace_error=None):
        self.snapshot = SimpleNamespace(text=text)
        self.replace_result = replace_result
        self.capture_error = capture_error
        self.replace_error = replace_error
        self.captures = 0
        self.replaces = []

    def capture(self):
        self.captures += 1
        if self.capture_error is not None:
            raise self.capture_error
        return self.snapshot

    def replace(self, snapshot, text):
        self.replaces.append((snapshot, text))
        if self.replace_error is not None:
            raise self.replace_error
        return self.replace_result


class FakeFocus:
    def __init__(self, hwnd=7):
        self.hwnd = hwnd

    def current(self):
        return self.hwnd


class FakePaster:
    def __init__(self):
        self.texts = []

    def paste(self, text):
        self.texts.append(text)


class FakePolisher:
    def polish(self, text):
        raise AssertionError("polish must not run for edits")


class PipelineEditTests(unittest.TestCase):
    def make(
        self,
        snapshot=None,
        transcriber=None,
        editor=None,
        selection=None,
        decoder=None,
        decoder_factory=None,
        recovery=None,
        dictation_statuses=None,
        events=None,
    ):
        self.transcriber = transcriber or FakeTranscriber()
        if editor is not None and hasattr(editor, "error") and editor.error is not None:
            self.asker = edit_asker(error=editor.error)
        elif editor is not None and hasattr(editor, "result"):
            self.asker = edit_asker(result=editor.result)
        else:
            self.asker = edit_asker()
        self.controller = EditController(asker=self.asker)
        self.selection = selection or FakeSelection()
        self.events = events if events is not None else []
        self.statuses = dictation_statuses if dictation_statuses is not None else []
        pipeline = DirectPipeline(
            decoder or FakeDecoder(),
            self.transcriber,
            FakePaster(),
            FakeFocus(),
            on_status=lambda name, number: self.events.append((name, number)),
            on_dictation_status=self.statuses.append,
            polisher=FakePolisher(),
            polish_enabled=lambda: True,
            selection=self.selection,
            on_edit_recovery=recovery,
            on_conversation=self.controller,
            decoder_factory=decoder_factory,
        )
        return pipeline

    def run_edit(self, pipeline, snapshot, validator=None):
        if validator is None:
            validator = lambda token: True
        self.assertTrue(pipeline.submit_edit([b"\x01"], 1, snapshot, validator))
        self.assertTrue(pipeline.wait_idle(5.0))

    def test_success_transcribes_instruction_edits_and_updates(self):
        recovery = []
        snapshot = SimpleNamespace(text="hello")
        pipeline = self.make(snapshot=snapshot, recovery=lambda original, result: recovery.append((original, result)))
        try:
            self.run_edit(pipeline, snapshot)
        finally:
            pipeline.close()
        self.assertEqual(self.transcriber.existed, [True])
        self.assertFalse(os.path.exists(self.transcriber.paths[0]))
        self.assertEqual(len(self.asker.calls), 1)
        self.assertIn("make it formal", self.asker.calls[0]["prompt"])
        self.assertEqual(self.selection.replaces, [(snapshot, "Hello.")])
        self.assertEqual(
            self.statuses,
            [DictationStatus.EDITING, DictationStatus.UPDATED(len("Hello."))],
        )
        self.assertNotIn(("polishing", 0), self.events)
        self.assertEqual(recovery, [("hello", None), ("hello", "Hello.")])
        self.assertEqual(pipeline.last_edit_original, "hello")
        self.assertEqual(pipeline.last_edit_result, "Hello.")

    def test_missing_selection_reports_select_text_first_without_minutes(self):
        for snapshot in (None, SimpleNamespace(text=None), SimpleNamespace(text="")):
            with self.subTest(snapshot=snapshot):
                pipeline = self.make()
                try:
                    self.run_edit(pipeline, snapshot)
                finally:
                    pipeline.close()
                self.assertEqual(self.statuses, [DictationStatus.SELECT_TEXT_FIRST])
                self.assertEqual(self.transcriber.paths, [])
                self.assertEqual(self.asker.calls, [])
                self.assertEqual(self.selection.replaces, [])

    def test_replace_false_keeps_result_ready_to_copy(self):
        recovery = []
        snapshot = SimpleNamespace(text="hello")
        selection = FakeSelection(replace_result=False)
        pipeline = self.make(selection=selection, recovery=lambda o, r: recovery.append((o, r)))
        try:
            self.run_edit(pipeline, snapshot)
        finally:
            pipeline.close()
        self.assertEqual(
            self.statuses, [DictationStatus.EDITING, DictationStatus.READY_TO_COPY]
        )
        self.assertEqual(selection.replaces, [(snapshot, "Hello.")])
        self.assertEqual(pipeline.last_edit_original, "hello")
        self.assertEqual(pipeline.last_edit_result, "Hello.")
        self.assertIn(("hello", "Hello."), recovery)

    def test_failures_report_edit_failed_and_never_save_audio(self):
        snapshot = SimpleNamespace(text="hello")
        cases = (
            {"transcriber": FakeTranscriber(error=RuntimeError("no"))},
            {"editor": FakeEditor(error=RuntimeError("no"))},
            {"editor": FakeEditor(result="   ")},
            {"decoder_factory": lambda: FakeDecoder(fail=True)},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs.keys()):
                transcriber = kwargs.get("transcriber") or FakeTranscriber()
                pipeline = self.make(transcriber=transcriber, **{k: v for k, v in kwargs.items() if k != "transcriber"})
                with mock.patch(
                    "bridge.direct.save_failed_wav",
                    side_effect=AssertionError("edit audio must not be saved"),
                ):
                    try:
                        self.run_edit(pipeline, snapshot)
                    finally:
                        pipeline.close()
                self.assertEqual(
                    self.statuses,
                    [DictationStatus.EDITING, DictationStatus.EDIT_FAILED(0)],
                )
                self.assertTrue(
                    all(not os.path.exists(path) for path in transcriber.paths)
                )
                self.assertFalse(pipeline.last_edit_result)

    def test_replace_exception_fails_closed_to_ready_to_copy(self):
        recovery = []
        snapshot = SimpleNamespace(text="hello")
        selection = FakeSelection(replace_error=RuntimeError("selection changed"))
        pipeline = self.make(
            selection=selection,
            recovery=lambda original, result: recovery.append((original, result)),
        )
        try:
            self.run_edit(pipeline, snapshot)
        finally:
            pipeline.close()
        self.assertEqual(
            self.statuses, [DictationStatus.EDITING, DictationStatus.READY_TO_COPY]
        )
        self.assertEqual(pipeline.last_edit_original, "hello")
        self.assertEqual(pipeline.last_edit_result, "Hello.")
        self.assertIn(("hello", "Hello."), recovery)

    def test_invalid_selection_text_does_not_call_minutes(self):
        pipeline = self.make()
        try:
            self.run_edit(pipeline, SimpleNamespace(text="bad\x00text"))
        finally:
            pipeline.close()
        self.assertEqual(self.statuses, [DictationStatus.EDIT_FAILED(0)])
        self.assertEqual(self.transcriber.paths, [])
        self.assertEqual(self.asker.calls, [])

    def test_cancelled_edit_skips_transcription_and_has_no_status(self):
        pipeline = self.make()
        try:
            self.run_edit(pipeline, SimpleNamespace(text="hello"), validator=lambda token: False)
        finally:
            pipeline.close()
        self.assertEqual(self.statuses, [])
        self.assertEqual(self.transcriber.paths, [])
        self.assertEqual(self.asker.calls, [])
        self.assertEqual(self.selection.replaces, [])
        self.assertIn(("cancelled", 0), self.events)

    def test_edit_events_print_no_private_content(self):
        selected = "private selected 12345"
        instruction = "private instruction 67890"
        result = "private result 999"
        snapshot = SimpleNamespace(text=selected)
        selection = FakeSelection(text=selected)
        transcriber = FakeTranscriber(instruction)
        controller = EditController(asker=edit_asker(result=result))
        output = io.StringIO()
        pipeline = DirectPipeline(
            FakeDecoder(),
            transcriber,
            FakePaster(),
            FakeFocus(),
            on_status=cli._event_printer,
            on_dictation_status=lambda status: None,
            selection=selection,
            on_conversation=controller,
        )
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            try:
                self.run_edit(pipeline, snapshot)
            finally:
                pipeline.close()
        logged = output.getvalue()
        self.assertIn("event editing 0", logged)
        self.assertIn(f"event updated {len(result)}", logged)
        for private in (selected, instruction, result):
            self.assertNotIn(private, logged)

    def test_cancel_after_transcription_skips_editor_and_replace(self):
        valid = [True]
        transcriber = FakeTranscriber()
        original_transcribe = transcriber.transcribe

        def transcribe(path):
            result = original_transcribe(path)
            valid[0] = False
            return result

        transcriber.transcribe = transcribe
        pipeline = self.make(transcriber=transcriber)
        try:
            self.run_edit(
                pipeline,
                SimpleNamespace(text="hello"),
                validator=lambda token: valid[0],
            )
        finally:
            pipeline.close()
        self.assertEqual(self.asker.calls, [])
        self.assertEqual(self.selection.replaces, [])
        self.assertEqual(self.statuses, [DictationStatus.EDITING])

    def test_edit_opt_out_before_editor_cancels_without_remote_call_or_replace(self):
        allowed = [True]
        selection = FakeSelection()
        snapshot = selection.snapshot
        transcriber = FakeTranscriber()
        original_transcribe = transcriber.transcribe

        def transcribe(path):
            result = original_transcribe(path)
            allowed[0] = False
            return result

        transcriber.transcribe = transcribe
        asker = edit_asker(result="Hello.")
        controller = EditController(asker=asker)
        events = []
        statuses = []
        recovery = []
        pipeline = DirectPipeline(
            FakeDecoder(),
            transcriber,
            FakePaster(),
            FakeFocus(),
            on_status=lambda name, number: events.append((name, number)),
            on_dictation_status=statuses.append,
            selection=selection,
            on_conversation=controller,
            on_edit_recovery=lambda original, result: recovery.append(
                (original, result)
            ),
        )
        sink = DirectSink(pipeline)
        control = DirectControl(
            sink,
            FakeFocus(),
            SimpleNamespace(send=lambda packet: None),
            pipeline=pipeline,
            selection=selection,
            edit_enabled=lambda: allowed[0],
        )
        receiver = Receiver(sink, control)
        try:
            receiver.feed(encode_packet(Packet(TYPE_EDIT_START, 14, 0)), 1.0)
            for sequence in range(5):
                receiver.feed(
                    encode_packet(Packet(2, 14, sequence, b"\x01")), 1.01
                )
            receiver.feed(encode_packet(Packet(TYPE_END, 14, 5)), 1.02)
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(asker.calls, [])
        self.assertEqual(selection.replaces, [])
        self.assertEqual(statuses, [DictationStatus.EDITING])
        self.assertEqual(recovery, [(snapshot.text, None)])
        self.assertIn(("cancelled", 0), events)

    def test_edit_opt_out_after_editor_cancels_before_replace(self):
        allowed = [True]
        selection = FakeSelection()
        snapshot = selection.snapshot
        from bridge.tests.hermes_fakes import FakeHermesAsker

        class _FlipAsker(FakeHermesAsker):
            def ask(self, *args, **kwargs):
                result = super().ask(*args, **kwargs)
                allowed[0] = False
                return result

        asker = _FlipAsker(result=AskResult("replace", "Hello."))
        controller = EditController(asker=asker)
        events = []
        statuses = []
        recovery = []
        pipeline = DirectPipeline(
            FakeDecoder(),
            FakeTranscriber(),
            FakePaster(),
            FakeFocus(),
            on_status=lambda name, number: events.append((name, number)),
            on_dictation_status=statuses.append,
            selection=selection,
            on_conversation=controller,
            on_edit_recovery=lambda original, result: recovery.append(
                (original, result)
            ),
        )
        sink = DirectSink(pipeline)
        control = DirectControl(
            sink,
            FakeFocus(),
            SimpleNamespace(send=lambda packet: None),
            pipeline=pipeline,
            selection=selection,
            edit_enabled=lambda: allowed[0],
        )
        receiver = Receiver(sink, control)
        try:
            receiver.feed(encode_packet(Packet(TYPE_EDIT_START, 15, 0)), 1.0)
            for sequence in range(5):
                receiver.feed(
                    encode_packet(Packet(2, 15, sequence, b"\x01")), 1.01
                )
            receiver.feed(encode_packet(Packet(TYPE_END, 15, 5)), 1.02)
            self.assertTrue(pipeline.wait_idle(5.0))
        finally:
            pipeline.close()
        self.assertEqual(len(asker.calls), 1)
        self.assertIn("make it formal", asker.calls[0]["prompt"])
        self.assertEqual(selection.replaces, [])
        self.assertEqual(statuses, [DictationStatus.EDITING])
        self.assertEqual(recovery, [(snapshot.text, None)])
        self.assertIsNone(pipeline.last_edit_result)
        self.assertIn(("cancelled", 0), events)


class SinkControlTests(unittest.TestCase):
    def test_sink_routes_edit_to_submit_edit_only(self):
        class FakePipeline:
            def __init__(self):
                self.submitted = []
                self.edited = []

            def submit(self, *args):
                self.submitted.append(args)
                return True

            def submit_edit(self, *args, window=0):
                self.edited.append(args)
                return True

        pipeline = FakePipeline()
        sink = DirectSink(pipeline)
        snapshot = SimpleNamespace(text="hello")
        sink.begin_edit(4, snapshot, lambda t: True)
        sink.write(b"\x01")
        sink.flush()
        self.assertEqual(pipeline.submitted, [])
        self.assertEqual(len(pipeline.edited), 1)
        frames, token, snap, validator = pipeline.edited[0]
        self.assertEqual((frames, token, snap), ((b"\x01",), 4, snapshot))
        self.assertTrue(validator(4))
        self.assertEqual(sink.buffered_frames, 0)

        sink.begin_edit(5, snapshot)
        sink.write(b"\x02")
        sink.abort()
        sink.flush()
        self.assertEqual(len(pipeline.edited), 1)

    def test_control_captures_at_press_edit_and_respects_opt_in(self):
        class FakeSink:
            def __init__(self):
                self.dictation = []
                self.edits = []
                self.aborts = 0

            def begin(self, token, hwnd, validator):
                self.dictation.append((token, hwnd))

            def begin_edit(self, token, snapshot, validator, window=0):
                self.edits.append((token, snapshot, validator))

            def abort(self):
                self.aborts += 1

        sink = FakeSink()
        selection = FakeSelection()
        allowed = [True]
        control = DirectControl(
            sink,
            FakeFocus(9),
            SimpleNamespace(send=lambda packet: None),
            selection=selection,
            edit_enabled=lambda: allowed[0],
        )
        self.assertTrue(control.press_edit())
        self.assertEqual(selection.captures, 1)
        token, snapshot, validator = sink.edits[0]
        self.assertIs(snapshot, selection.snapshot)
        self.assertTrue(validator(token))
        self.assertEqual(control.presses, 1)
        control.abort()
        self.assertFalse(validator(token))

        allowed[0] = False
        self.assertFalse(control.press_edit())
        self.assertEqual(selection.captures, 1)
        self.assertEqual(len(sink.edits), 1)

        no_selection = DirectControl(
            FakeSink(), FakeFocus(), SimpleNamespace(send=lambda packet: None)
        )
        self.assertFalse(no_selection.press_edit())

    def test_control_overlap_rejected(self):
        class Busy:
            busy = True

        selection = FakeSelection()
        control = DirectControl(
            DirectSink(DirectPipeline(FakeDecoder(), FakeTranscriber(), FakePaster(), FakeFocus())),
            FakeFocus(),
            SimpleNamespace(send=lambda packet: None),
            pipeline=Busy(),
            selection=selection,
        )
        with self.assertRaises(OverlapError):
            control.press_edit()
        self.assertEqual(selection.captures, 0)

    def test_edit_validator_includes_edit_available_and_normal_dictation_stays_valid(self):
        class Sink:
            def __init__(self):
                self.dictation = []
                self.edits = []
                self.aborts = 0

            def begin(self, token, hwnd, validator):
                self.dictation.append((token, hwnd, validator))

            def begin_edit(self, token, snapshot, validator, window=0):
                self.edits.append((token, snapshot, validator))

            def abort(self):
                self.aborts += 1

        allowed = [True]
        sink = Sink()
        control = DirectControl(
            sink,
            FakeFocus(),
            SimpleNamespace(send=lambda packet: None),
            selection=FakeSelection(),
            edit_enabled=lambda: allowed[0],
        )
        self.assertTrue(control.press_edit())
        edit_token, _, edit_validator = sink.edits[0]
        self.assertTrue(edit_validator(edit_token))
        allowed[0] = False
        self.assertFalse(edit_validator(edit_token))

        control.press()
        dictation_token, _, dictation_validator = sink.dictation[0]
        self.assertTrue(dictation_validator(dictation_token))
        self.assertEqual(control.presses, 2)


class FakeAudio:
    def __init__(self):
        self.frames = []
        self.flushes = 0
        self.aborts = 0

    def write(self, payload):
        self.frames.append(payload)

    def flush(self):
        self.flushes += 1

    def abort(self):
        self.aborts += 1


class FakeControl:
    def __init__(self, edit=True, start_edit=True):
        self.presses = 0
        self.releases = 0
        self.aborts = 0
        self.edit_calls = 0
        self.sent = []
        self.start_edit = start_edit
        if edit:
            self.press_edit = self._press_edit

    def _press_edit(self):
        self.edit_calls += 1
        return self.start_edit

    def press(self):
        self.presses += 1

    def release(self):
        self.releases += 1

    def abort(self):
        self.aborts += 1

    def send(self, packet):
        self.sent.append(packet)


class ReceiverEditTests(unittest.TestCase):
    def make(self, control):
        audio = FakeAudio()
        receiver = Receiver(audio, control)
        return receiver, audio, control

    def edit_start(self, session=5):
        return Packet(TYPE_EDIT_START, session, 0)

    def test_edit_start_duplicates_and_end_resent_done(self):
        control = FakeControl(edit=True)
        rx, audio, control = self.make(control)
        rx.receive(self.edit_start(5), 1.0)
        self.assertEqual(control.edit_calls, 1)
        self.assertEqual(control.presses, 0)
        self.assertTrue(rx.is_active)
        rx.receive(self.edit_start(5), 1.01)
        self.assertEqual(control.edit_calls, 1)
        rx.receive(Packet(TYPE_START, 5, 0), 1.02)
        self.assertEqual(control.presses, 0)
        rx.receive(Packet(2, 5, 0, b"\x01"), 1.03)
        rx.receive(Packet(2, 5, 0, b"\x02"), 1.04)
        rx.receive(Packet(TYPE_END, 5, 1), 1.05)
        self.assertEqual(audio.frames, [b"\x01"])
        self.assertEqual(control.presses, 0)
        self.assertEqual(control.releases, 1)
        self.assertEqual([p.type for p in control.sent], [TYPE_DONE])
        rx.receive(Packet(TYPE_END, 5, 1), 1.06)
        self.assertEqual([p.type for p in control.sent], [TYPE_DONE, TYPE_DONE])
        rx.receive(self.edit_start(5), 1.07)
        self.assertEqual(control.edit_calls, 1)

    def test_edit_cancel_aborts_and_releases_once(self):
        control = FakeControl(edit=True)
        rx, audio, control = self.make(control)
        rx.receive(self.edit_start(6), 1.0)
        rx.receive(Packet(2, 6, 0, b"\x01"), 1.01)
        rx.receive(Packet(4, 6, 0), 1.02)
        self.assertFalse(rx.is_active)
        self.assertEqual(audio.aborts, 1)
        self.assertEqual(control.aborts, 1)
        self.assertEqual(control.releases, 0)
        self.assertEqual(control.sent, [])
        rx.receive(Packet(TYPE_END, 6, 1), 1.03)
        self.assertEqual(control.sent, [])

    def test_control_without_edit_support_ignores_edit_without_press(self):
        control = FakeControl(edit=False)
        rx, audio, control = self.make(control)
        rx.receive(self.edit_start(7), 1.0)
        rx.receive(Packet(2, 7, 0, b"\x01"), 1.01)
        rx.receive(Packet(TYPE_END, 7, 1), 1.02)
        self.assertFalse(rx.is_active)
        self.assertEqual(control.presses, 0)
        self.assertEqual(control.releases, 0)
        self.assertEqual(control.sent, [])
        self.assertEqual(audio.frames, [])
        self.assertEqual(audio.flushes, 0)

    def test_press_edit_false_ignored_and_audio_not_routed(self):
        control = FakeControl(edit=True, start_edit=False)
        rx, audio, control = self.make(control)
        rx.receive(self.edit_start(8), 1.0)
        self.assertFalse(rx.is_active)
        self.assertEqual(control.edit_calls, 1)
        rx.receive(Packet(2, 8, 0, b"\x01"), 1.01)
        self.assertEqual(audio.frames, [])
        self.assertEqual(control.presses, 0)


class FakeTransport:
    def __init__(self):
        self.connects = 0
        self.disconnects = 0
        self.on_packet = None
        self.on_disconnect = None

    async def connect(self, address, on_packet, on_disconnect):
        self.connects += 1
        self.on_packet = on_packet
        self.on_disconnect = on_disconnect
        return 131

    async def disconnect(self):
        self.disconnects += 1


class FakeSender:
    def __init__(self):
        self.failed = False
        self.errors = 0
        self.packets = []
        self.unbinds = 0

    def bind(self, loop, transport):
        pass

    def unbind(self):
        self.unbinds += 1

    def send(self, packet):
        self.packets.append(packet)

    async def writer(self):
        await asyncio.Event().wait()


class EditEnableRunnerTests(unittest.IsolatedAsyncioTestCase):
    async def wait_for(self, predicate, timeout=2.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while not predicate():
            if loop.time() > deadline:
                self.fail("timed out")
            await asyncio.sleep(0.005)

    async def test_edit_enable_sent_after_hello_only_when_enabled(self):
        for enabled, expected in (
            (False, [hello_packet(default_name())]),
            (
                True,
                [
                    hello_packet(default_name()),
                    Packet(TYPE_EDIT_ENABLE, 1, 0),
                ],
            ),
        ):
            with self.subTest(enabled=enabled):
                transport = FakeTransport()
                sender = FakeSender()
                control = FakeControl(edit=False)
                receiver = Receiver(FakeAudio(), control)
                runner = BridgeRunner(
                    transport,
                    "AA:BB:CC:DD:EE:01",
                    receiver,
                    control,
                    sender,
                    tick_interval=0.01,
                    edit_enabled=enabled,
                )
                stop = asyncio.Event()
                task = asyncio.create_task(runner.run(stop))
                await self.wait_for(lambda: len(sender.packets) >= len(expected))
                self.assertEqual(sender.packets, expected)
                stop.set()
                await asyncio.wait_for(task, 2.0)

    async def test_late_live_edit_opt_in_sends_once(self):
        transport = FakeTransport()
        sender = FakeSender()
        control = FakeControl(edit=False)
        receiver = Receiver(FakeAudio(), control)
        allowed = [False]
        runner = BridgeRunner(
            transport,
            "AA:BB:CC:DD:EE:01",
            receiver,
            control,
            sender,
            tick_interval=0.01,
            edit_enabled=lambda: allowed[0],
        )
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        await self.wait_for(lambda: len(sender.packets) == 1)
        allowed[0] = True
        await self.wait_for(lambda: len(sender.packets) == 2)
        self.assertEqual(
            sender.packets,
            [hello_packet(default_name()), Packet(TYPE_EDIT_ENABLE, 1, 0)],
        )
        await asyncio.sleep(0.03)
        self.assertEqual(len(sender.packets), 2)
        stop.set()
        await asyncio.wait_for(task, 2.0)

    async def test_edit_opt_out_returns_once_when_idle(self):
        transport = FakeTransport()
        sender = FakeSender()
        control = FakeControl(edit=False)
        receiver = Receiver(FakeAudio(), control)
        allowed = [True]
        runner = BridgeRunner(
            transport,
            "AA:BB:CC:DD:EE:01",
            receiver,
            control,
            sender,
            tick_interval=0.01,
            edit_enabled=lambda: allowed[0],
        )
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        await self.wait_for(lambda: len(sender.packets) == 2)
        allowed[0] = False
        await asyncio.wait_for(task, 2.0)
        self.assertFalse(task.cancelled())
        self.assertEqual(
            sender.packets,
            [hello_packet(default_name()), Packet(TYPE_EDIT_ENABLE, 1, 0)],
        )
        self.assertEqual(transport.connects, 1)
        self.assertEqual(transport.disconnects, 1)

    async def test_edit_opt_out_defers_until_normal_dictation_and_pipeline_idle(self):
        transport = FakeTransport()
        sender = FakeSender()
        audio = FakeAudio()
        control = FakeControl(edit=False)
        receiver = Receiver(audio, control)
        allowed = [True]
        runner = BridgeRunner(
            transport,
            "AA:BB:CC:DD:EE:01",
            receiver,
            control,
            sender,
            tick_interval=0.01,
            edit_enabled=lambda: allowed[0],
        )
        stop = asyncio.Event()
        task = asyncio.create_task(runner.run(stop))
        await self.wait_for(lambda: len(sender.packets) == 2)

        transport.on_packet(encode_packet(Packet(TYPE_START, 21, 0)))
        await self.wait_for(lambda: receiver.is_active)
        transport.on_packet(encode_packet(Packet(2, 21, 0, b"\x01")))
        allowed[0] = False
        await asyncio.sleep(0.03)
        self.assertFalse(task.done())
        self.assertEqual(control.aborts, 0)

        control.busy = True
        transport.on_packet(encode_packet(Packet(TYPE_END, 21, 1)))
        await self.wait_for(lambda: not receiver.is_active)
        await asyncio.sleep(0.03)
        self.assertFalse(task.done())
        self.assertEqual(control.aborts, 0)

        control.busy = False
        await asyncio.wait_for(task, 2.0)
        self.assertEqual(audio.frames, [b"\x01"])
        self.assertEqual(audio.flushes, 1)
        self.assertEqual(control.aborts, 0)
        self.assertIn(Packet(TYPE_DONE, 21, 1), control.sent)


class EndToEndEditTests(unittest.TestCase):
    def test_edit_start_capture_to_updated_status(self):
        selected = "draft text"
        selection = FakeSelection(text=selected)
        snapshot = selection.snapshot
        transcriber = FakeTranscriber("make it shorter")
        asker = edit_asker(result="final text")
        controller = EditController(asker=asker)
        pipeline = DirectPipeline(
            FakeDecoder(),
            transcriber,
            FakePaster(),
            FakeFocus(),
            selection=selection,
            on_conversation=controller,
            on_dictation_status=lambda status: control.send_status(status),
        )
        sink = DirectSink(pipeline)

        class Outbound:
            def __init__(self):
                self.sent = []

            def send(self, packet):
                self.sent.append(packet)

        outbound = Outbound()
        control = DirectControl(
            sink,
            FakeFocus(),
            outbound,
            pipeline=pipeline,
            selection=selection,
            edit_enabled=lambda: True,
        )
        receiver = Receiver(sink, control)
        receiver.feed(encode_packet(Packet(TYPE_EDIT_START, 12, 0)), 1.0)
        self.assertEqual(selection.captures, 1)
        self.assertIs(selection.snapshot, snapshot)
        for sequence in range(5):
            receiver.feed(
                encode_packet(Packet(2, 12, sequence, b"\x01")), 1.01
            )
        receiver.feed(encode_packet(Packet(TYPE_END, 12, 5)), 1.02)
        self.assertTrue(pipeline.wait_idle(5.0))
        try:
            status_packets = [p for p in outbound.sent if p.type == TYPE_STATUS]
            self.assertEqual(
                [p.sequence for p in status_packets],
                [
                    DictationStatus.EDITING.sequence,
                    DictationStatus.UPDATED(len("final text")).sequence,
                ],
            )
            self.assertTrue(all(p.session == 12 for p in status_packets))
            self.assertEqual(selection.replaces, [(snapshot, "final text")])
            self.assertEqual(len(asker.calls), 1)
            self.assertIn("make it shorter", asker.calls[0]["prompt"])
            self.assertEqual(transcriber.existed, [True])
            self.assertFalse(os.path.exists(transcriber.paths[0]))
            self.assertEqual(pipeline.last_edit_original, selected)
            self.assertEqual(pipeline.last_edit_result, "final text")
        finally:
            pipeline.close()


if __name__ == "__main__":
    unittest.main()
