import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import io
import json
import subprocess
import tempfile
import threading
import time
import unittest

from bridge.direct import (
    DirectControl,
    DirectPipeline,
    DirectSink,
    MAX_POLISH_STDOUT_BYTES,
    MAX_TEXT_CHARS,
    MinutesNotFoundError,
    MinutesPolisher,
    POLISH_MAX_TIMEOUT,
    POLISH_MIN_TIMEOUT,
)
from bridge.protocol import DictationStatus
from bridge.status import status_from_direct_event


class FakeStdin:
    def __init__(self):
        self.data = b""
        self.closed = False

    def write(self, chunk):
        self.data += chunk

    def close(self):
        self.closed = True


class FakeStdout:
    def __init__(self, data=b""):
        self._buffer = io.BytesIO(data)

    def read(self, size=-1):
        return self._buffer.read(size)


class FakeProcess:
    def __init__(self, stdout=b"", returncode=0, wait_exc=None):
        self.stdin = FakeStdin()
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


class RunningProcess(FakeProcess):
    """Has said all it has to say, but takes long to close."""

    def __init__(self, stdout):
        super().__init__(stdout, returncode=None)

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            time.sleep(0.05)
            self.returncode = 0
        return self.returncode


def wait_until(check, seconds=3.0):
    end = time.monotonic() + seconds
    while not check() and time.monotonic() < end:
        time.sleep(0.005)
    return check()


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


class MinutesPolisherTests(unittest.TestCase):
    def make(self, process, exe="C:/Apps/Minutes.exe"):
        fake = FakePopen(process)
        return fake, MinutesPolisher(exe, popen=fake)

    def test_success_returns_polished_text(self):
        fake, polisher = self.make(FakeProcess(stdout=b'{"text": "Hello there."}'))
        self.assertEqual(polisher.polish("hello there"), "Hello there.")
        argv, kwargs = fake.calls[0]
        self.assertEqual(argv, ["C:/Apps/Minutes.exe", "--post-process", "--json"])
        self.assertIs(kwargs["shell"], False)
        self.assertIs(kwargs["stdin"], subprocess.PIPE)
        self.assertIs(kwargs["stdout"], subprocess.PIPE)
        self.assertIs(kwargs["stderr"], subprocess.DEVNULL)

    def test_the_program_that_started_during_the_talk_gets_the_text(self):
        process = RunningProcess(b'{"text": "Hello."}\n')
        fake, polisher = self.make(process)
        polisher.get_ready()
        self.assertTrue(wait_until(lambda: polisher._waiting is process))
        self.assertEqual(polisher.polish("hello"), "Hello.")
        self.assertEqual(process.stdin.data, b"hello")
        self.assertEqual(len(fake.calls), 1)

    def test_the_answer_counts_before_the_program_has_closed(self):
        process = RunningProcess(b'{"text": "Hello."}\n')
        _, polisher = self.make(process)
        self.assertEqual(polisher.polish_outcome("hello"), ("Hello.", "polished"))
        self.assertFalse(process.killed)

    def test_a_waiting_program_that_has_ended_is_replaced(self):
        gone = RunningProcess(b"")
        fake, polisher = self.make(gone)
        polisher.get_ready()
        self.assertTrue(wait_until(lambda: polisher._waiting is gone))
        gone.returncode = 1
        fake.process = RunningProcess(b'{"text": "Hello."}\n')
        self.assertEqual(polisher.polish("hello"), "Hello.")

    def test_a_program_that_was_never_needed_is_ended(self):
        first, second, late = (RunningProcess(b"") for _ in range(3))
        fake, polisher = self.make(first)
        polisher.get_ready()
        self.assertTrue(wait_until(lambda: polisher._waiting is first))
        fake.process = second
        polisher.get_ready()
        self.assertTrue(wait_until(lambda: first.killed))
        self.assertTrue(wait_until(lambda: polisher._waiting is second))
        polisher.let_go()
        self.assertTrue(second.killed)
        fake.process = late
        with polisher._lock:  # let go while it is still starting
            threading.Thread(target=polisher.get_ready).start()
            time.sleep(0.05)
        polisher.let_go()
        self.assertTrue(wait_until(lambda: late.killed or polisher._waiting is None))

    def _ahead(self, answer=b'{"text": "Hello."}\n'):
        """A polisher that has sent "hello" at a pause, and the next program it starts."""
        first, second = RunningProcess(answer), RunningProcess(b'{"text": "Hello you."}\n')
        fake, polisher = self.make(first)
        polisher.get_ready()
        self.assertTrue(wait_until(lambda: polisher._waiting is first))
        fake.process = second
        polisher.polish_ahead("hello")
        return fake, polisher, first, second

    def test_a_text_polished_at_the_last_pause_is_not_sent_again(self):
        fake, polisher, first, second = self._ahead()
        self.assertTrue(wait_until(lambda: polisher._waiting is second))
        polisher.polish_ahead("hello")  # the same pause, told twice
        self.assertEqual(polisher.polish_outcome("hello"), ("Hello.", "polished"))
        self.assertEqual((first.stdin.data, second.stdin.data), (b"hello", b""))

    def test_more_words_after_the_pause_are_polished_as_a_whole(self):
        _, polisher, first, second = self._ahead()
        self.assertTrue(wait_until(lambda: polisher._waiting is second))
        self.assertEqual(polisher.polish_outcome("hello you"), ("Hello you.", "polished"))
        self.assertEqual(second.stdin.data, b"hello you")

    def test_a_failure_at_the_pause_is_tried_again(self):
        _, polisher, first, second = self._ahead(answer=b"")
        self.assertTrue(wait_until(lambda: first.stdin.closed))
        first.returncode = 1
        self.assertTrue(wait_until(lambda: polisher._waiting is second))
        self.assertEqual(polisher.polish_outcome("hello"), ("Hello you.", "polished"))

    def test_nothing_is_sent_at_a_pause_without_a_dictation(self):
        fake, polisher = self.make(RunningProcess(b""))
        polisher.polish_ahead("hello")
        _, let_go, _, _ = self._ahead()
        guess = let_go._guess
        let_go.let_go()
        self.assertTrue(guess.cancel.is_set())
        let_go.polish_ahead("hello")
        self.assertIsNone(let_go._guess)
        self.assertEqual(fake.calls, [])

    def test_raw_utf8_written_to_stdin(self):
        process = FakeProcess(stdout=b'{"text": "caf\\u00e9"}')
        _, polisher = self.make(process)
        self.assertEqual(polisher.polish("caf\u00e9 na\u00efve"), "caf\u00e9")
        self.assertEqual(process.stdin.data, "caf\u00e9 na\u00efve".encode("utf-8"))
        self.assertTrue(process.stdin.closed)

    def test_bilingual_and_technical_terms_round_trip_as_exact_utf8(self):
        source = "使用 Kubernetes 的 café — \u03b1\u03b2\u03b3"
        polished = source + "."
        process = FakeProcess(
            stdout=json.dumps({"text": polished}, ensure_ascii=False).encode("utf-8")
        )
        _, polisher = self.make(process)
        self.assertEqual(polisher.polish(source), polished)
        self.assertEqual(process.stdin.data, source.encode("utf-8"))

    def test_nonzero_exit_returns_original(self):
        _, polisher = self.make(FakeProcess(stdout=b'{"text": "x"}', returncode=3))
        self.assertEqual(polisher.polish("original"), "original")

    def test_malformed_json_returns_original(self):
        for stdout in (b"", b"not json", b"[]", b'{"other": "x"}', b'{"text": 5}'):
            _, polisher = self.make(FakeProcess(stdout=stdout))
            self.assertEqual(polisher.polish("original"), "original")

    def test_invalid_utf8_nul_and_surrogate_output_fall_back_exactly(self):
        outputs = (
            b'{"text": "\xff"}',
            b'{"text": "a\\u0000b"}',
            b'{"text": "\\ud800"}',
        )
        source = "Exact \u539f\u6587 Kubernetes"
        for stdout in outputs:
            with self.subTest(stdout=stdout):
                _, polisher = self.make(FakeProcess(stdout=stdout))
                self.assertEqual(polisher.polish(source), source)
        self.assertEqual(
            polisher.polish(source + "\x00"), source + "\x00"
        )
        surrogate = source + "\ud800"
        self.assertEqual(polisher.polish(surrogate), surrogate)

    def test_blank_result_returns_original(self):
        for output in (b'{"text": ""}', b'{"text": "   "}'):
            _, polisher = self.make(FakeProcess(stdout=output))
            self.assertEqual(polisher.polish("original"), "original")

    def test_oversized_stdout_returns_original(self):
        big = b"x" * (MAX_POLISH_STDOUT_BYTES + 100)
        _, polisher = self.make(FakeProcess(stdout=big))
        self.assertEqual(polisher.polish("original"), "original")

    def test_timeout_returns_original_and_kills(self):
        process = FakeProcess(wait_exc=subprocess.TimeoutExpired(["Minutes.exe"], 1.0))
        _, polisher = self.make(process)
        self.assertEqual(polisher.polish("original"), "original")
        self.assertTrue(process.killed)

    def test_launch_error_returns_original(self):
        fake = FakePopen(launch_exc=OSError(2, "missing"))
        polisher = MinutesPolisher("C:/missing.exe", popen=fake)
        self.assertEqual(polisher.polish("original"), "original")

    def test_unsupported_text_skips_call(self):
        fake, polisher = self.make(FakeProcess(stdout=b'{"text": "x"}'))
        self.assertEqual(polisher.polish("bad\x00text"), "bad\x00text")
        self.assertEqual(polisher.polish("bad\ud800text"), "bad\ud800text")
        self.assertEqual(fake.calls, [])

    def test_empty_and_oversized_input_skipped(self):
        fake, polisher = self.make(FakeProcess(stdout=b'{"text": "x"}'))
        self.assertEqual(polisher.polish(""), "")
        huge = "a" * (MAX_TEXT_CHARS + 1)
        self.assertEqual(polisher.polish(huge), huge)
        self.assertEqual(fake.calls, [])

    def test_timeout_scales_and_caps(self):
        self.assertEqual(MinutesPolisher._timeout_for(""), POLISH_MIN_TIMEOUT)
        self.assertEqual(MinutesPolisher._timeout_for("a" * 400), 10.0)
        self.assertAlmostEqual(MinutesPolisher._timeout_for("a" * 401), 10.005)
        self.assertEqual(MinutesPolisher._timeout_for("a" * 4400), POLISH_MAX_TIMEOUT)
        self.assertEqual(MinutesPolisher._timeout_for("a" * 100000), POLISH_MAX_TIMEOUT)

    def test_validation(self):
        with self.assertRaises(MinutesNotFoundError):
            MinutesPolisher("")


class PolishingTranscriberTests(unittest.TestCase):
    def test_polishes_after_transcription(self):
        from passport import _PolishingTranscriber

        class T:
            def transcribe(self, path):
                return "hello"

        class P:
            def polish(self, text):
                return "Hello."

        self.assertEqual(_PolishingTranscriber(T(), P()).transcribe("a.wav"), "Hello.")

    def test_polish_error_keeps_text(self):
        from passport import _PolishingTranscriber

        class T:
            def transcribe(self, path):
                return "hello"

        class P:
            def polish(self, text):
                raise RuntimeError("boom")

        self.assertEqual(_PolishingTranscriber(T(), P()).transcribe("a.wav"), "hello")

    def test_blank_polish_keeps_text(self):
        from passport import _PolishingTranscriber

        class T:
            def transcribe(self, path):
                return "hello"

        class P:
            def polish(self, text):
                return ""

        self.assertEqual(_PolishingTranscriber(T(), P()).transcribe("a.wav"), "hello")

    def test_invalid_polish_keeps_exact_original(self):
        from passport import _PolishingTranscriber

        class T:
            def transcribe(self, path):
                return "Exact \u539f\u6587"

        for result in ("bad\x00", "bad\ud800", None, 3):
            class P:
                def polish(self, text, result=result):
                    return result

            self.assertEqual(
                _PolishingTranscriber(T(), P()).transcribe("a.wav"),
                "Exact \u539f\u6587",
            )


class FakeDecoder:
    def reset(self):
        pass

    def decode(self, payload):
        return b"\x00\x00"


class FakeTranscriber:
    def __init__(self, text="hello", on_transcribe=None):
        self.text = text
        self.on_transcribe = on_transcribe

    def transcribe(self, path):
        if self.on_transcribe is not None:
            self.on_transcribe()
        return self.text


class FakePaster:
    def __init__(self):
        self.texts = []

    def paste(self, text):
        self.texts.append(text)


class FakeFocus:
    def __init__(self, hwnd=7):
        self.hwnd = hwnd

    def current(self):
        return self.hwnd


class FakePolisher:
    def __init__(self, result="Polished.", error=None, on_polish=None):
        self.result = result
        self.error = error
        self.on_polish = on_polish
        self.inputs = []

    def polish(self, text):
        self.inputs.append(text)
        if self.on_polish is not None:
            self.on_polish()
        if self.error is not None:
            raise self.error
        return self.result


class PipelinePolishTests(unittest.TestCase):
    def make(
        self,
        transcriber=None,
        polisher=None,
        enabled=True,
        focus=None,
        paster=None,
    ):
        events = []
        statuses = []
        pipeline = DirectPipeline(
            FakeDecoder(),
            transcriber or FakeTranscriber("bonjour Kubernetes"),
            paster or FakePaster(),
            focus or FakeFocus(7),
            on_status=lambda name, number: events.append((name, number)),
            on_dictation_status=statuses.append,
            polisher=polisher or FakePolisher("Bonjour, Kubernetes."),
            polish_enabled=lambda: enabled,
        )
        return pipeline, events, statuses

    def run_job(self, pipeline, validator=None):
        if validator is None:
            validator = lambda token: True
        self.assertTrue(pipeline.submit([b"\x01"], 1, 7, validator))
        self.assertTrue(pipeline.wait_idle(5.0))

    def test_polishes_valid_text_and_reports_polishing_status(self):
        paster = FakePaster()
        polisher = FakePolisher("Bonjour, Kubernetes.")
        pipeline, events, statuses = self.make(polisher=polisher, paster=paster)
        try:
            self.run_job(pipeline)
        finally:
            pipeline.close()
        self.assertEqual(polisher.inputs, ["bonjour Kubernetes"])
        self.assertEqual(paster.texts, ["Bonjour, Kubernetes."])
        self.assertIn(("polishing", 0), events)
        self.assertIn(("pasted", len("Bonjour, Kubernetes.")), events)
        self.assertIn(DictationStatus.TRANSCRIBING, statuses)
        self.assertIn(DictationStatus.TYPED(len("Bonjour, Kubernetes.")), statuses)

    def test_disabled_polish_skips_polisher(self):
        paster = FakePaster()
        polisher = FakePolisher()
        pipeline, events, _statuses = self.make(
            transcriber=FakeTranscriber("raw text"),
            polisher=polisher,
            enabled=False,
            paster=paster,
        )
        try:
            self.run_job(pipeline)
        finally:
            pipeline.close()
        self.assertEqual(polisher.inputs, [])
        self.assertEqual(paster.texts, ["raw text"])
        self.assertNotIn(("polishing", 0), events)

    def test_a_program_started_ahead_is_let_go_however_the_recording_ends(self):
        def talk(sink, control):
            control.press()
            for _ in range(8):
                sink.write(b"\x01")

        def turned_off(sink, control, state):
            state["on"] = False
            sink.flush()

        def cancelled(sink, control, state):
            control.abort()

        def link_lost(sink, control, state):
            control.link_lost()

        def too_long(sink, control, state):
            sink._max_frames = 8
            sink.write(b"\x01")

        def another_window(sink, control, state):
            state["focus"].hwnd = 9
            sink.flush()

        def no_words(sink, control, state):
            state["transcriber"].text = ""
            sink.flush()

        for end in (turned_off, cancelled, link_lost, too_long, another_window, no_words):
            with self.subTest(end=end.__name__):
                waiting = RunningProcess(b"")
                polisher = MinutesPolisher("C:/Apps/Minutes.exe", popen=FakePopen(waiting))
                state = {"on": True, "focus": FakeFocus(7), "transcriber": FakeTranscriber("raw")}
                paster = FakePaster()
                pipeline = DirectPipeline(
                    FakeDecoder(), state["transcriber"], paster, state["focus"],
                    polisher=polisher, polish_enabled=lambda: state["on"])
                sink = DirectSink(pipeline)
                control = DirectControl(sink, state["focus"], None, pipeline=pipeline)
                try:
                    talk(sink, control)
                    self.assertTrue(wait_until(lambda: polisher._waiting is waiting))
                    end(sink, control, state)
                    self.assertTrue(pipeline.wait_idle(5))
                    self.assertTrue(wait_until(lambda: waiting.killed))
                    self.assertEqual(paster.texts, ["raw"] if end is turned_off else [])
                finally:
                    pipeline.close()

    def test_a_program_that_the_next_dictation_waits_for_stays(self):
        waiting = RunningProcess(b"")
        polisher = MinutesPolisher("C:/Apps/Minutes.exe", popen=FakePopen(waiting))
        on = [False]
        pipeline = DirectPipeline(
            FakeDecoder(), FakeTranscriber("raw"), FakePaster(), FakeFocus(7),
            polisher=polisher, polish_enabled=lambda: on[0])
        self.addCleanup(pipeline.close)

        def next_one_begins(_text):
            on[0] = True
            pipeline.expect_dictation()
            self.assertTrue(wait_until(lambda: polisher._waiting is waiting))
            on[0] = False

        pipeline._paster.paste = next_one_begins
        self.run_job(pipeline)
        time.sleep(0.05)
        self.assertFalse(waiting.killed)

    def test_polish_error_or_invalid_result_falls_back_to_exact_original(self):
        for polisher in (
            FakePolisher(error=RuntimeError("boom")),
            FakePolisher(""),
            FakePolisher("bad\x00result"),
            FakePolisher("bad\ud800"),
            FakePolisher("x" * (MAX_TEXT_CHARS + 1)),
        ):
            with self.subTest(polisher=polisher.result):
                paster = FakePaster()
                source = "Exact \u539f\u6587 Kubernetes"
                pipeline, _events, _statuses = self.make(
                    transcriber=FakeTranscriber(source),
                    polisher=polisher,
                    paster=paster,
                )
                try:
                    self.run_job(pipeline)
                finally:
                    pipeline.close()
                self.assertEqual(paster.texts, [source])

    def test_cancel_after_transcription_skips_polishing(self):
        valid = [True]

        def cancel():
            valid[0] = False

        paster = FakePaster()
        polisher = FakePolisher()
        pipeline, events, _statuses = self.make(
            transcriber=FakeTranscriber("hello", on_transcribe=cancel),
            polisher=polisher,
            paster=paster,
        )
        try:
            self.run_job(pipeline, validator=lambda token: valid[0])
        finally:
            pipeline.close()
        self.assertEqual(polisher.inputs, [])
        self.assertEqual(paster.texts, [])
        self.assertIn(("cancelled", 0), events)

    def test_cancel_during_polishing_skips_paste(self):
        valid = [True]
        paster = FakePaster()

        def cancel():
            valid[0] = False

        polisher = FakePolisher("changed", on_polish=cancel)
        pipeline, events, _statuses = self.make(
            polisher=polisher,
            paster=paster,
        )
        try:
            self.run_job(pipeline, validator=lambda token: valid[0])
        finally:
            pipeline.close()
        self.assertEqual(len(polisher.inputs), 1)
        self.assertEqual(paster.texts, [])
        self.assertIn(("cancelled", 0), events)

    def test_focus_change_during_polishing_skips_paste(self):
        focus = FakeFocus(7)
        paster = FakePaster()

        def move_focus():
            focus.hwnd = 8

        polisher = FakePolisher("changed", on_polish=move_focus)
        pipeline, events, _statuses = self.make(
            polisher=polisher,
            focus=focus,
            paster=paster,
        )
        try:
            self.run_job(pipeline)
        finally:
            pipeline.close()
        self.assertEqual(len(polisher.inputs), 1)
        self.assertEqual(paster.texts, [])
        self.assertIn(("focus_changed", 0), events)

    def test_polishing_event_maps_to_transcribing_for_the_device(self):
        self.assertEqual(
            status_from_direct_event("polishing", 0), DictationStatus.TRANSCRIBING
        )


if __name__ == "__main__":
    unittest.main()
