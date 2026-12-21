import asyncio
import os
import struct
import subprocess
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import cli
from bridge import direct as direct_module
from bridge import keys as keys_module
from bridge.direct import (
    DirectControl,
    DirectPipeline,
    DirectSink,
    MinutesPolisher,
    TranscriptionError,
)
from bridge.progress import (
    DictationProgress,
    ProgressSnapshot,
    SKIP_AFTER_SECONDS,
)


class FakeClock:
    def __init__(self, now=0.0):
        self.now = float(now)
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            return self.now

    def advance(self, seconds):
        with self.lock:
            self.now += float(seconds)


class FakeDecoder:
    def reset(self):
        pass

    def decode(self, payload):
        return struct.pack("<h", 1000)


class FakeFocus:
    def __init__(self, hwnd=7):
        self.hwnd = hwnd

    def current(self):
        return self.hwnd


class FakePaster:
    def __init__(self):
        self.texts = []
        self.lock = threading.Lock()

    def paste(self, text):
        with self.lock:
            self.texts.append(text)


class FakeTranscriber:
    def __init__(self, text="Exact \u539f\u6587", error=None, on_transcribe=None):
        self.text = text
        self.error = error
        self.on_transcribe = on_transcribe

    def transcribe(self, path):
        if self.on_transcribe is not None:
            self.on_transcribe()
        if self.error is not None:
            raise self.error
        return self.text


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


class SlowPolisher:
    """Old-style polisher that ignores cancellation and must not block skip."""

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.inputs = []

    def polish(self, text):
        self.inputs.append(text)
        self.started.set()
        self.release.wait(5.0)
        return "LATE POLISHED RESULT"


class FakeFastSession:
    def __init__(self, text, clock=None, advance=0.0, segment_count=2):
        self.text = text
        self.clock = clock
        self.advance = advance
        self.segment_count = segment_count
        self.cancelled = False

    def wait_result(self, timeout=None):
        if self.clock is not None and self.advance:
            self.clock.advance(self.advance)
        return self.text

    def is_cancelled(self):
        return self.cancelled

    def cancel(self):
        self.cancelled = True


class BlockingTranscriber:
    def __init__(self, text="late text"):
        self.text = text
        self.started = threading.Event()
        self.release = threading.Event()
        self.paths = []

    def transcribe(self, path):
        self.paths.append(path)
        self.started.set()
        self.release.wait(5.0)
        return self.text


class FakeEditor:
    def edit(self, selected, instruction):
        return "edited text"


class FakeSelection:
    def replace(self, snapshot, result):
        return True


def wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class DictationProgressTests(unittest.TestCase):
    def test_initial_snapshot_is_idle_and_immutable(self):
        progress = DictationProgress(clock=FakeClock())
        snap = progress.snapshot()
        self.assertIsInstance(snap, ProgressSnapshot)
        self.assertEqual(
            snap,
            ProgressSnapshot("idle", 0, 0.0, 0.0, 0.0, "", False),
        )
        with self.assertRaises(AttributeError):
            snap.phase = "typed"

    def test_timing_and_skip_are_job_scoped_and_frozen_after_completion(self):
        clock = FakeClock(10.0)
        progress = DictationProgress(clock=clock)
        job = progress._begin_transcription()
        self.assertEqual(job, 1)
        clock.advance(1.25)
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "transcribing")
        self.assertEqual(snap.job_id, job)
        self.assertAlmostEqual(snap.transcription_s, 1.25)
        self.assertEqual(snap.polishing_s, 0.0)
        self.assertAlmostEqual(snap.total_s, 1.25)
        self.assertEqual(snap.outcome, "")
        self.assertFalse(snap.can_skip)
        self.assertFalse(progress.use_original(job))

        progress._enter_polishing(job)
        clock.advance(SKIP_AFTER_SECONDS - 0.1)
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "polishing")
        self.assertAlmostEqual(snap.transcription_s, 1.25)
        self.assertAlmostEqual(snap.polishing_s, 4.9)
        self.assertAlmostEqual(snap.total_s, 6.15)
        self.assertFalse(snap.can_skip)
        self.assertFalse(progress.use_original(job))

        clock.advance(0.1)
        snap = progress.snapshot()
        self.assertTrue(snap.can_skip)
        self.assertFalse(progress.use_original(job + 1))
        self.assertFalse(progress.use_original("1"))
        self.assertFalse(progress.use_original(True))
        self.assertTrue(progress.use_original(job))
        self.assertFalse(progress.use_original(job))
        self.assertFalse(progress.snapshot().can_skip)

        clock.advance(2.0)
        progress._finish(job, "typed", "skipped")
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "typed")
        self.assertEqual(snap.outcome, "skipped")
        self.assertAlmostEqual(snap.transcription_s, 1.25)
        self.assertAlmostEqual(snap.polishing_s, 7.0)
        self.assertAlmostEqual(snap.total_s, 8.25)
        self.assertFalse(snap.can_skip)

        clock.advance(100.0)
        frozen = progress.snapshot()
        self.assertEqual(frozen, snap)
        self.assertFalse(progress.use_original(job))

        job2 = progress._begin_transcription()
        self.assertEqual(job2, 2)
        fresh = progress.snapshot()
        self.assertEqual(fresh.phase, "transcribing")
        self.assertEqual(fresh.job_id, 2)
        self.assertAlmostEqual(fresh.transcription_s, 0.0)
        self.assertAlmostEqual(fresh.polishing_s, 0.0)
        self.assertEqual(fresh.outcome, "")
        self.assertFalse(fresh.can_skip)

    def test_reset_clears_snapshot_without_reusing_job_ids(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        job = progress._begin_transcription()
        clock.advance(1.0)
        progress._enter_polishing(job)
        clock.advance(6.0)
        self.assertTrue(progress.snapshot().can_skip)
        progress.reset()
        snap = progress.snapshot()
        self.assertEqual(
            snap,
            ProgressSnapshot("idle", 0, 0.0, 0.0, 0.0, "", False),
        )
        self.assertFalse(progress.use_original(job))

        next_job = progress._begin_transcription()
        self.assertNotEqual(next_job, job)
        self.assertEqual(next_job, 2)
        progress._enter_polishing(next_job)
        clock.advance(6.0)
        self.assertFalse(progress.use_original(job))
        self.assertTrue(progress.use_original(next_job))

    def test_skip_accepts_only_once_under_concurrency(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        job = progress._begin_transcription()
        progress._enter_polishing(job)
        clock.advance(SKIP_AFTER_SECONDS)
        results = []
        results_lock = threading.Lock()
        barrier = threading.Barrier(8)

        def click():
            barrier.wait()
            result = progress.use_original(job)
            with results_lock:
                results.append(result)

        threads = [threading.Thread(target=click) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(2.0)
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 7)

    def test_cancel_clears_and_stale_clicks_fail(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        job = progress._begin_transcription()
        progress._enter_polishing(job)
        clock.advance(6.0)
        progress._cancel(job)
        self.assertEqual(
            progress.snapshot(),
            ProgressSnapshot("idle", 0, 0.0, 0.0, 0.0, "", False),
        )
        self.assertFalse(progress.use_original(job))

    def test_clearing_active_job_signals_old_event_and_idle_clear_keeps_completed(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        job = progress._begin_transcription()
        progress._enter_polishing(job)
        event = progress._skip_event_for(job)
        self.assertIsNotNone(event)
        self.assertFalse(event.is_set())
        self.assertTrue(progress._cancel_active())
        self.assertTrue(event.is_set())
        self.assertEqual(
            progress.snapshot(),
            ProgressSnapshot("idle", 0, 0.0, 0.0, 0.0, "", False),
        )
        self.assertFalse(progress._cancel_active())

        reset_job = progress._begin_transcription()
        progress._enter_polishing(reset_job)
        reset_event = progress._skip_event_for(reset_job)
        progress.reset()
        self.assertTrue(reset_event.is_set())
        self.assertEqual(progress.snapshot().phase, "idle")

        completed_job = progress._begin_transcription()
        progress._finish(completed_job, "typed", "off")
        before = progress.snapshot()
        self.assertFalse(progress._cancel_active())
        self.assertEqual(progress.snapshot(), before)


class PipelineProgressTests(unittest.TestCase):
    def make(
        self,
        progress,
        *,
        transcriber=None,
        polisher=None,
        polish_enabled=None,
        paster=None,
        focus=None,
        editor=None,
        selection=None,
    ):
        events = []
        statuses = []
        pipeline = DirectPipeline(
            FakeDecoder(),
            transcriber or FakeTranscriber(),
            paster or FakePaster(),
            focus or FakeFocus(7),
            on_status=lambda name, number: events.append((name, number)),
            on_dictation_status=statuses.append,
            polisher=polisher,
            polish_enabled=polish_enabled,
            editor=editor,
            selection=selection,
            progress=progress,
        )
        self.addCleanup(pipeline.close)
        return pipeline, events, statuses

    def run_job(self, pipeline, token=1, validator=None):
        if validator is None:
            validator = lambda value: True
        self.assertTrue(pipeline.submit([b"\x01"], token, 7, validator))
        self.assertTrue(pipeline.wait_idle(5.0))

    def test_polish_off_times_final_transcription_only(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        paster = FakePaster()
        transcriber = FakeTranscriber(
            "Exact \u539f\u6587", on_transcribe=lambda: clock.advance(1.5)
        )
        pipeline, events, _ = self.make(
            progress, transcriber=transcriber, paster=paster
        )
        self.run_job(pipeline)
        self.assertEqual(paster.texts, ["Exact \u539f\u6587"])
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "typed")
        self.assertEqual(snap.outcome, "off")
        self.assertAlmostEqual(snap.transcription_s, 1.5)
        self.assertAlmostEqual(snap.polishing_s, 0.0)
        self.assertAlmostEqual(snap.total_s, 1.5)
        self.assertFalse(snap.can_skip)
        clock.advance(10.0)
        self.assertEqual(progress.snapshot(), snap)
        self.assertIn(("pasted", len("Exact \u539f\u6587")), events)

    def test_polished_result_freezes_transcription_and_counts_polish(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        paster = FakePaster()
        transcriber = FakeTranscriber(
            "bonjour", on_transcribe=lambda: clock.advance(1.2)
        )
        polisher = FakePolisher(
            "Bonjour.", on_polish=lambda: clock.advance(2.3)
        )
        pipeline, _, _ = self.make(
            progress,
            transcriber=transcriber,
            polisher=polisher,
            polish_enabled=lambda: True,
            paster=paster,
        )
        self.run_job(pipeline)
        self.assertEqual(paster.texts, ["Bonjour."])
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "typed")
        self.assertEqual(snap.outcome, "polished")
        self.assertAlmostEqual(snap.transcription_s, 1.2)
        self.assertAlmostEqual(snap.polishing_s, 2.3)
        self.assertAlmostEqual(snap.total_s, 3.5)
        self.assertFalse(snap.can_skip)

    def test_polish_error_and_invalid_result_are_fallback_with_original_once(self):
        cases = (
            ("error", lambda clock: FakePolisher(error=RuntimeError("boom"), on_polish=lambda: clock.advance(0.5))),
            ("blank", lambda clock: FakePolisher("", on_polish=lambda: clock.advance(0.5))),
            ("nul", lambda clock: FakePolisher("bad\x00result", on_polish=lambda: clock.advance(0.5))),
            ("oversized", lambda clock: FakePolisher("x" * (direct_module.MAX_TEXT_CHARS + 1), on_polish=lambda: clock.advance(0.5))),
        )
        for name, make_polisher in cases:
            with self.subTest(polisher=name):
                clock = FakeClock()
                progress = DictationProgress(clock=clock)
                source = "Exact \u539f\u6587 Kubernetes"
                paster = FakePaster()
                transcriber = FakeTranscriber(
                    source, on_transcribe=lambda: clock.advance(1.0)
                )
                pipeline, _, _ = self.make(
                    progress,
                    transcriber=transcriber,
                    polisher=make_polisher(clock),
                    polish_enabled=lambda: True,
                    paster=paster,
                )
                self.run_job(pipeline)
                self.assertEqual(paster.texts, [source])
                snap = progress.snapshot()
                self.assertEqual(snap.phase, "typed")
                self.assertEqual(snap.outcome, "fallback")
                self.assertAlmostEqual(snap.transcription_s, 1.0)
                self.assertAlmostEqual(snap.polishing_s, 0.5)
                self.assertAlmostEqual(snap.total_s, 1.5)

    def test_polish_timeout_is_distinguished_from_fallback(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        paster = FakePaster()
        source = "Exact \u539f\u6587"
        transcriber = FakeTranscriber(
            source, on_transcribe=lambda: clock.advance(1.0)
        )
        polisher = FakePolisher(
            error=subprocess.TimeoutExpired(["Minutes.exe"], 8.0),
            on_polish=lambda: clock.advance(8.0),
        )
        pipeline, _, _ = self.make(
            progress,
            transcriber=transcriber,
            polisher=polisher,
            polish_enabled=lambda: True,
            paster=paster,
        )
        self.run_job(pipeline)
        self.assertEqual(paster.texts, [source])
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "typed")
        self.assertEqual(snap.outcome, "timeout")
        self.assertAlmostEqual(snap.transcription_s, 1.0)
        self.assertAlmostEqual(snap.polishing_s, 8.0)
        self.assertAlmostEqual(snap.total_s, 9.0)

    def test_empty_transcription_marks_failed_empty(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        paster = FakePaster()
        pipeline, _, _ = self.make(
            progress,
            transcriber=FakeTranscriber("", on_transcribe=lambda: clock.advance(0.5)),
            paster=paster,
        )
        self.run_job(pipeline)
        self.assertEqual(paster.texts, [])
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "failed")
        self.assertEqual(snap.outcome, "empty")
        self.assertFalse(snap.can_skip)
        self.assertAlmostEqual(snap.transcription_s, 0.5)

    def test_cancellation_clears_progress(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        paster = FakePaster()
        valid = [True]

        def cancel():
            clock.advance(1.0)
            valid[0] = False

        pipeline, events, _ = self.make(
            progress,
            transcriber=FakeTranscriber(on_transcribe=cancel),
            paster=paster,
        )
        self.run_job(pipeline, validator=lambda token: valid[0])
        self.assertEqual(paster.texts, [])
        self.assertIn(("cancelled", 0), events)
        self.assertEqual(
            progress.snapshot(),
            ProgressSnapshot("idle", 0, 0.0, 0.0, 0.0, "", False),
        )

    def test_transcription_failure_marks_failed_and_clears_skip(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        pipeline, events, _ = self.make(
            progress,
            transcriber=FakeTranscriber(
                error=TranscriptionError("failed", 5),
                on_transcribe=lambda: clock.advance(0.7),
            ),
            paster=FakePaster(),
        )
        self.run_job(pipeline)
        self.assertIn(("transcribe_error", 5), events)
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "failed")
        self.assertEqual(snap.outcome, "")
        self.assertFalse(snap.can_skip)
        self.assertAlmostEqual(snap.transcription_s, 0.7)

    def test_slow_fake_polisher_skip_wakes_promptly_and_ignores_late_result(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        paster = FakePaster()
        source = "Exact \u539f\u6587"
        transcriber = FakeTranscriber(
            source, on_transcribe=lambda: clock.advance(1.0)
        )
        polisher = SlowPolisher()
        self.addCleanup(polisher.release.set)
        pipeline, events, _ = self.make(
            progress,
            transcriber=transcriber,
            polisher=polisher,
            polish_enabled=lambda: True,
            paster=paster,
        )
        self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda token: True))
        self.assertTrue(polisher.started.wait(2.0))
        self.assertTrue(
            wait_until(lambda: progress.snapshot().phase == "polishing", 2.0)
        )
        job = progress.snapshot().job_id
        clock.advance(4.9)
        self.assertFalse(progress.use_original(job))
        clock.advance(0.1)
        self.assertTrue(progress.use_original(job))
        started = time.monotonic()
        self.assertTrue(pipeline.wait_idle(1.0))
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(paster.texts, [source])
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "typed")
        self.assertEqual(snap.outcome, "skipped")
        self.assertAlmostEqual(snap.transcription_s, 1.0)
        self.assertAlmostEqual(snap.polishing_s, 5.0)
        self.assertAlmostEqual(snap.total_s, 6.0)
        self.assertFalse(snap.can_skip)
        self.assertFalse(progress.use_original(job))
        polisher.release.set()
        time.sleep(0.05)
        self.assertEqual(paster.texts, [source])
        self.assertEqual(progress.snapshot(), snap)
        self.assertIn(("pasted", len(source)), events)

    def test_skip_retains_focus_safeguard(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        paster = FakePaster()
        focus = FakeFocus(7)
        polisher = SlowPolisher()
        self.addCleanup(polisher.release.set)
        pipeline, events, _ = self.make(
            progress,
            transcriber=FakeTranscriber(on_transcribe=lambda: clock.advance(1.0)),
            polisher=polisher,
            polish_enabled=lambda: True,
            paster=paster,
            focus=focus,
        )
        self.assertTrue(pipeline.submit([b"\x01"], 1, 7, lambda token: True))
        self.assertTrue(polisher.started.wait(2.0))
        self.assertTrue(
            wait_until(lambda: progress.snapshot().phase == "polishing", 2.0)
        )
        job = progress.snapshot().job_id
        clock.advance(5.0)
        focus.hwnd = 8
        self.assertTrue(progress.use_original(job))
        self.assertTrue(pipeline.wait_idle(2.0))
        self.assertEqual(paster.texts, [])
        self.assertIn(("focus_changed", 0), events)
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "failed")
        self.assertFalse(snap.can_skip)

    def test_skip_retains_generation_safeguard(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        paster = FakePaster()
        valid = [True]
        polisher = SlowPolisher()
        self.addCleanup(polisher.release.set)
        pipeline, events, _ = self.make(
            progress,
            transcriber=FakeTranscriber(on_transcribe=lambda: clock.advance(1.0)),
            polisher=polisher,
            polish_enabled=lambda: True,
            paster=paster,
        )
        self.assertTrue(
            pipeline.submit([b"\x01"], 1, 7, lambda token: valid[0])
        )
        self.assertTrue(polisher.started.wait(2.0))
        self.assertTrue(
            wait_until(lambda: progress.snapshot().phase == "polishing", 2.0)
        )
        job = progress.snapshot().job_id
        clock.advance(5.0)
        valid[0] = False
        self.assertTrue(progress.use_original(job))
        self.assertTrue(pipeline.wait_idle(2.0))
        self.assertEqual(paster.texts, [])
        self.assertIn(("cancelled", 0), events)
        self.assertEqual(progress.snapshot().phase, "idle")
        self.assertFalse(progress.snapshot().can_skip)

    def test_fast_path_records_timing_and_polish_outcome(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        paster = FakePaster()
        session = FakeFastSession("fast text", clock=clock, advance=1.4)
        polisher = FakePolisher(
            "Fast polished.", on_polish=lambda: clock.advance(0.6)
        )
        pipeline, events, _ = self.make(
            progress,
            polisher=polisher,
            polish_enabled=lambda: True,
            paster=paster,
        )
        self.assertTrue(
            pipeline.submit([b"\x01"], 1, 7, lambda token: True, session=session)
        )
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(polisher.inputs, ["fast text"])
        self.assertEqual(paster.texts, ["Fast polished."])
        self.assertIn(("fast_segments", 2), events)
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "typed")
        self.assertEqual(snap.outcome, "polished")
        self.assertAlmostEqual(snap.transcription_s, 1.4)
        self.assertAlmostEqual(snap.polishing_s, 0.6)
        self.assertAlmostEqual(snap.total_s, 2.0)

    def test_edit_job_times_command_then_edit_as_a_new_job(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        seen = []

        class SlowEditor:
            def edit(self, selected, instruction):
                seen.append(progress.snapshot())
                clock.advance(2.0)
                return "edited text"

        pipeline, events, _ = self.make(
            progress,
            transcriber=FakeTranscriber(
                "hello", on_transcribe=lambda: clock.advance(1.0)
            ),
            editor=SlowEditor(),
            selection=FakeSelection(),
        )
        self.run_job(pipeline)
        dictation_job = progress.snapshot().job_id
        self.assertTrue(
            pipeline.submit_edit(
                [b"\x01"], 2, SimpleNamespace(text="hello"), lambda token: True
            )
        )
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(seen[0].phase, "applying")
        self.assertAlmostEqual(seen[0].transcription_s, 1.0)
        self.assertFalse(seen[0].can_skip)
        snap = progress.snapshot()
        self.assertEqual((snap.phase, snap.outcome), ("edited", "updated"))
        self.assertNotEqual(snap.job_id, dictation_job)
        self.assertAlmostEqual(snap.transcription_s, 1.0)
        self.assertAlmostEqual(snap.polishing_s, 2.0)
        self.assertAlmostEqual(snap.total_s, 3.0)
        self.assertEqual(events[-1][0], "updated")

    def test_edit_job_finishes_with_the_outcome_the_user_must_act_on(self):
        class RaisingEditor:
            def edit(self, selected, instruction):
                raise RuntimeError("network")

        class NoReplace:
            def replace(self, snapshot, result):
                return False

        cases = (
            ("select_text", "", FakeEditor(), FakeSelection(), True, ("edit_failed", "select_text")),
            ("error", "hello", RaisingEditor(), FakeSelection(), True, ("edit_failed", "error")),
            ("copied", "hello", FakeEditor(), NoReplace(), True, ("edited", "copied")),
            ("cancelled", "hello", FakeEditor(), FakeSelection(), False, ("idle", "")),
        )
        for name, selected, editor, selection, valid, expected in cases:
            with self.subTest(name):
                progress = DictationProgress(clock=FakeClock())
                pipeline, _, _ = self.make(
                    progress, editor=editor, selection=selection
                )
                self.assertTrue(
                    pipeline.submit_edit(
                        [b"\x01"],
                        2,
                        SimpleNamespace(text=selected),
                        lambda token, valid=valid: valid,
                    )
                )
                self.assertTrue(pipeline.wait_idle(5.0))
                snap = progress.snapshot()
                self.assertEqual((snap.phase, snap.outcome), expected)
                self.assertFalse(snap.can_skip)

    def test_abort_during_transcription_clears_live_progress_without_paste_or_revival(self):
        progress = DictationProgress(clock=FakeClock())
        paster = FakePaster()
        transcriber = BlockingTranscriber()
        self.addCleanup(transcriber.release.set)
        pipeline, _events, _ = self.make(
            progress, transcriber=transcriber, paster=paster
        )
        sink = DirectSink(pipeline)
        control = DirectControl(
            sink,
            FakeFocus(7),
            SimpleNamespace(send=lambda packet: None),
            pipeline=pipeline,
        )
        control.press()
        sink.write(b"\x01")
        sink.flush()
        self.assertTrue(transcriber.started.wait(2.0))
        self.assertEqual(progress.snapshot().phase, "transcribing")
        control.abort()
        self.assertEqual(progress.snapshot().phase, "idle")
        self.assertFalse(progress.snapshot().can_skip)
        transcriber.release.set()
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(paster.texts, [])
        self.assertEqual(progress.snapshot().phase, "idle")

    def test_link_lost_after_submit_finishes_and_pastes_once(self):
        progress = DictationProgress(clock=FakeClock())
        paster = FakePaster()
        transcriber = BlockingTranscriber()
        self.addCleanup(transcriber.release.set)
        pipeline, _events, _ = self.make(
            progress, transcriber=transcriber, paster=paster
        )
        sink = DirectSink(pipeline)
        control = DirectControl(
            sink,
            FakeFocus(7),
            SimpleNamespace(send=lambda packet: None),
            pipeline=pipeline,
        )
        control.press()
        sink.write(b"\x01")
        sink.flush()
        self.assertTrue(transcriber.started.wait(2.0))
        self.assertEqual(progress.snapshot().phase, "transcribing")
        control.link_lost()
        transcriber.release.set()
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(paster.texts, ["late text"])
        self.assertEqual(progress.snapshot().phase, "typed")

    def test_abort_during_polishing_clears_live_progress_and_interrupts_promptly(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        paster = FakePaster()
        polisher = SlowPolisher()
        self.addCleanup(polisher.release.set)
        pipeline, _events, _ = self.make(
            progress,
            transcriber=FakeTranscriber(
                "source", on_transcribe=lambda: clock.advance(1.0)
            ),
            polisher=polisher,
            polish_enabled=lambda: True,
            paster=paster,
        )
        sink = DirectSink(pipeline)
        control = DirectControl(
            sink,
            FakeFocus(7),
            SimpleNamespace(send=lambda packet: None),
            pipeline=pipeline,
        )
        control.press()
        sink.write(b"\x01")
        sink.flush()
        self.assertTrue(polisher.started.wait(2.0))
        self.assertTrue(
            wait_until(lambda: progress.snapshot().phase == "polishing", 2.0)
        )
        job = progress.snapshot().job_id
        started = time.monotonic()
        control.abort()
        self.assertEqual(progress.snapshot().phase, "idle")
        self.assertFalse(progress.snapshot().can_skip)
        self.assertTrue(pipeline.wait_idle(1.0))
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(paster.texts, [])
        polisher.release.set()
        time.sleep(0.05)
        self.assertEqual(progress.snapshot().phase, "idle")
        self.assertEqual(paster.texts, [])
        self.assertFalse(progress.use_original(job))

    def test_abort_racing_progress_begin_does_not_revive_or_transcribe(self):
        progress = DictationProgress(clock=FakeClock())
        paster = FakePaster()
        called = threading.Event()
        transcriber = FakeTranscriber("late", on_transcribe=called.set)
        pipeline, events, _ = self.make(
            progress, transcriber=transcriber, paster=paster
        )
        sink = DirectSink(pipeline)
        control = DirectControl(
            sink,
            FakeFocus(7),
            SimpleNamespace(send=lambda packet: None),
            pipeline=pipeline,
        )
        original_begin = progress._begin_transcription
        control_holder = {"control": control}

        def racing_begin():
            control_holder["control"].abort()
            return original_begin()

        progress._begin_transcription = racing_begin
        control.press()
        sink.write(b"\x01")
        sink.flush()
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertFalse(called.is_set())
        self.assertNotIn(("transcribing", 0), events)
        self.assertIn(("cancelled", 0), events)
        self.assertEqual(paster.texts, [])
        self.assertEqual(progress.snapshot().phase, "idle")

    def test_abort_racing_polishing_entry_does_not_emit_polishing_or_paste(self):
        progress = DictationProgress(clock=FakeClock())
        paster = FakePaster()
        polisher = FakePolisher("changed")
        pipeline, events, _ = self.make(
            progress,
            transcriber=FakeTranscriber("source"),
            polisher=polisher,
            polish_enabled=lambda: True,
            paster=paster,
        )
        sink = DirectSink(pipeline)
        control = DirectControl(
            sink,
            FakeFocus(7),
            SimpleNamespace(send=lambda packet: None),
            pipeline=pipeline,
        )
        original_enter = progress._enter_polishing

        def racing_enter(job_id):
            control.abort()
            return original_enter(job_id)

        progress._enter_polishing = racing_enter
        control.press()
        sink.write(b"\x01")
        sink.flush()
        self.assertTrue(pipeline.wait_idle(5.0))
        self.assertEqual(polisher.inputs, [])
        self.assertNotIn(("polishing", 0), events)
        self.assertIn(("cancelled", 0), events)
        self.assertEqual(paster.texts, [])
        self.assertEqual(progress.snapshot().phase, "idle")

    def test_idle_abort_preserves_completed_breakdown(self):
        progress = DictationProgress(clock=FakeClock())
        pipeline, _events, _ = self.make(
            progress,
            transcriber=FakeTranscriber("source"),
            paster=FakePaster(),
        )
        self.run_job(pipeline)
        completed = progress.snapshot()
        self.assertEqual(completed.phase, "typed")
        control = DirectControl(
            DirectSink(pipeline),
            FakeFocus(7),
            SimpleNamespace(send=lambda packet: None),
            pipeline=pipeline,
        )
        for action in ("abort", "link_lost"):
            getattr(control, action)()
            self.assertEqual(progress.snapshot(), completed, action)


class MinutesPolisherOutcomeTests(unittest.TestCase):
    class _Stdin:
        def write(self, chunk):
            pass

        def close(self):
            pass

    class _Stdout:
        def __init__(self, data=b""):
            self.data = data

        def read(self, size=-1):
            chunk = self.data[:size] if size >= 0 else self.data
            self.data = self.data[len(chunk):]
            return chunk

    def make_process(self, stdout=b"", returncode=0, wait_exc=None, poll_fn=None, kill_event=None):
        process = SimpleNamespace()
        process.stdin = self._Stdin()
        process.stdout = self._Stdout(stdout)
        process.returncode = returncode
        process.killed = False
        process.kill_event = kill_event
        process.wait_calls = 0

        def wait(timeout=None):
            process.wait_calls += 1
            if process.poll_fn is not None:
                if process.killed:
                    return process.returncode
                if process.kill_event is not None:
                    process.kill_event.wait(timeout)
                if process.killed:
                    return process.returncode
                raise subprocess.TimeoutExpired(["Minutes.exe"], timeout)
            if process.wait_exc is not None:
                exc = process.wait_exc
                process.wait_exc = None
                raise exc
            return process.returncode

        def kill():
            process.killed = True
            process.returncode = -9
            if process.kill_event is not None:
                process.kill_event.set()

        process.poll_fn = poll_fn
        process.wait_exc = wait_exc
        process.wait = wait
        process.kill = kill
        if poll_fn is not None:
            process.poll = lambda: process.returncode if process.killed else poll_fn()
        return process

    class _Popen:
        def __init__(self, process, launched=None):
            self.process = process
            self.launched = launched

        def __call__(self, argv, **kwargs):
            if self.launched is not None:
                self.launched.set()
            return self.process

    def test_outcomes_for_success_fallback_and_timeout(self):
        success = self.make_process(stdout=b'{"text": "Hello."}')
        polisher = MinutesPolisher("C:/Minutes.exe", popen=self._Popen(success))
        self.assertEqual(polisher.polish_outcome("hello"), ("Hello.", "polished"))

        failed = self.make_process(stdout=b'{"text": "x"}', returncode=3)
        polisher = MinutesPolisher("C:/Minutes.exe", popen=self._Popen(failed))
        self.assertEqual(polisher.polish_outcome("hello"), ("hello", "fallback"))

        timeout = self.make_process(
            wait_exc=subprocess.TimeoutExpired(["Minutes.exe"], 1.0)
        )
        polisher = MinutesPolisher("C:/Minutes.exe", popen=self._Popen(timeout))
        self.assertEqual(polisher.polish_outcome("original"), ("original", "timeout"))
        self.assertTrue(timeout.killed)

    def test_cancellation_kills_slow_subprocess_promptly(self):
        launched = threading.Event()
        release = threading.Event()
        process = self.make_process(
            stdout=b'{"text": "late"}',
            returncode=None,
            poll_fn=lambda: None,
            kill_event=release,
        )
        polisher = MinutesPolisher(
            "C:/Minutes.exe", popen=self._Popen(process, launched)
        )
        cancel = threading.Event()
        result = []

        def run():
            result.append(polisher.polish_outcome("original", cancel_event=cancel))

        thread = threading.Thread(target=run)
        thread.start()
        self.assertTrue(launched.wait(2.0))
        started = time.monotonic()
        cancel.set()
        thread.join(1.0)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(result, [("original", "skipped")])
        self.assertTrue(process.killed)


class CliProgressWiringTests(unittest.TestCase):
    def test_build_direct_runtime_passes_progress_to_pipeline(self):
        args = cli.build_parser().parse_args(["--mode", "direct"])
        with mock.patch.object(cli, "create_opus_decoder", lambda: SimpleNamespace(available=True)), \
                mock.patch.object(cli, "_event_printer", lambda name, number: None), \
                mock.patch.object(cli, "_load_selection_adapter", lambda: None), \
                mock.patch.object(direct_module, "find_minutes_exe", lambda explicit: "C:/Minutes/Minutes.exe"), \
                mock.patch.object(direct_module, "MinutesTranscriber", lambda exe, timeout: SimpleNamespace()), \
                mock.patch.object(direct_module, "MinutesEditor", lambda exe: SimpleNamespace()), \
                mock.patch.object(direct_module, "MinutesPolisher", lambda exe: SimpleNamespace()), \
                mock.patch.object(direct_module, "WindowsClipboardPaster", lambda sink: SimpleNamespace()), \
                mock.patch.object(direct_module, "WindowsForegroundTracker", lambda: SimpleNamespace(current=lambda: 7)), \
                mock.patch.object(keys_module, "WindowsKeySink", lambda: object()):
            progress = DictationProgress()
            sink, control, close = cli._build_direct_runtime(
                args, SimpleNamespace(send=lambda packet: None), progress=progress
            )
            try:
                self.assertIs(control._pipeline._progress, progress)
            finally:
                close()

    class _Transport:
        def __init__(self):
            self.on_packet = None
            self.on_disconnect = None

        async def connect(self, address, on_packet, on_disconnect):
            self.on_packet = on_packet
            self.on_disconnect = on_disconnect
            return 131

        async def pair(self, address):
            raise AssertionError("pairing not expected")

        async def send(self, data):
            pass

        async def disconnect(self):
            pass

    class _Sender:
        def __init__(self):
            self.packets = []

        def bind(self, loop, transport):
            pass

        def unbind(self):
            pass

        def send(self, packet):
            self.packets.append(packet)

        async def writer(self):
            await asyncio.Event().wait()

    class _Sink:
        def write(self, payload):
            pass

        def flush(self):
            pass

        def abort(self):
            pass

    class _Control:
        presses = 0
        releases = 0
        aborts = 0

        def press(self):
            pass

        def release(self):
            pass

        def abort(self):
            pass

        def force_release(self):
            pass

        def send(self, packet):
            pass

    def test_run_bridge_forwards_progress_to_direct_builder(self):
        captured = {}
        args = cli.build_parser().parse_args(
            ["--mode", "direct", "--device", "AA:BB:CC:DD:EE:FF"]
        )
        progress = DictationProgress()
        stop = asyncio.Event()

        def builder(a, s, progress=None):
            captured["progress"] = progress
            return self._Sink(), self._Control(), lambda: None

        def on_event(name, number):
            if name == "connected":
                stop.set()

        with mock.patch.object(cli, "_build_direct_runtime", builder):
            code = asyncio.run(
                cli._run_bridge(
                    args,
                    transport=self._Transport(),
                    sender=self._Sender(),
                    on_event=on_event,
                    progress=progress,
                    stop_event=stop,
                )
            )
        self.assertEqual(code, 0)
        self.assertIs(captured.get("progress"), progress)


if __name__ == "__main__":
    unittest.main()
