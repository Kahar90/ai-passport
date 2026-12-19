"""Focused tests for the recording capture lifecycle in direct mode."""

import os
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import passport
from bridge import cli
from bridge import direct as direct_module
from bridge import keys as keys_module
from bridge.direct import DirectControl, DirectPipeline, DirectSink
from bridge.progress import DictationProgress, ProgressSnapshot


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


class FakePipeline:
    def __init__(self, accepted=True, error=None):
        self.accepted = accepted
        self.error = error
        self.busy = False
        self.submissions = []
        self.edits = []

    def submit(self, *args, **kwargs):
        if self.error is not None:
            raise self.error
        self.submissions.append((args, kwargs))
        return self.accepted

    def submit_edit(self, *args, window=0):
        if self.error is not None:
            raise self.error
        self.edits.append(args)
        return self.accepted


class RecordingProgressTests(unittest.TestCase):
    def test_recording_snapshot_tracks_elapsed_without_existing_timers(self):
        clock = FakeClock(10.0)
        progress = DictationProgress(clock=clock)
        job = progress._begin_recording()
        self.assertEqual(job, 1)
        clock.advance(2.5)
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "recording")
        self.assertEqual(snap.job_id, job)
        self.assertAlmostEqual(snap.total_s, 2.5)
        self.assertEqual(snap.transcription_s, 0.0)
        self.assertEqual(snap.polishing_s, 0.0)
        self.assertEqual(snap.outcome, "")
        self.assertFalse(snap.can_skip)
        self.assertFalse(progress.use_original(job))

        edit_job = progress._begin_recording(edit=True)
        self.assertEqual(edit_job, job + 1)
        clock.advance(1.25)
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "recording_edit")
        self.assertEqual(snap.job_id, edit_job)
        self.assertAlmostEqual(snap.total_s, 1.25)
        self.assertEqual(snap.transcription_s, 0.0)
        self.assertEqual(snap.polishing_s, 0.0)
        self.assertEqual(snap.outcome, "")
        self.assertFalse(snap.can_skip)

        self.assertTrue(progress._end_recording(edit_job))
        self.assertEqual(
            progress.snapshot(),
            ProgressSnapshot("idle", 0, 0.0, 0.0, 0.0, "", False),
        )
        next_job = progress._begin_recording()
        self.assertEqual(next_job, edit_job + 1)

    def test_handoff_stops_recording_and_does_not_count_it_in_transcription(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        job = progress._begin_recording()
        clock.advance(3.0)
        self.assertTrue(progress._end_recording(job, handoff=True))
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "transcribing")
        self.assertEqual(snap.job_id, job)
        self.assertEqual(snap.total_s, 0.0)
        self.assertEqual(snap.transcription_s, 0.0)
        self.assertEqual(snap.polishing_s, 0.0)

        clock.advance(1.0)
        pending = progress.snapshot()
        self.assertEqual(pending.total_s, 0.0)

        self.assertEqual(progress._begin_transcription(), job)
        clock.advance(1.5)
        progress._enter_polishing(job)
        clock.advance(0.5)
        progress._finish(job, "typed", "polished")
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "typed")
        self.assertEqual(snap.job_id, job)
        self.assertAlmostEqual(snap.transcription_s, 1.5)
        self.assertAlmostEqual(snap.polishing_s, 0.5)
        self.assertAlmostEqual(snap.total_s, 2.0)

    def test_cancel_active_clears_recording_phase(self):
        progress = DictationProgress(clock=FakeClock())
        progress._begin_recording(edit=True)
        self.assertTrue(progress._cancel_active())
        self.assertEqual(progress.snapshot().phase, "idle")


class DirectSinkRecordingTests(unittest.TestCase):
    def make(self, *, accepted=True, error=None, max_frames=10, max_bytes=100):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        pipeline = FakePipeline(accepted=accepted, error=error)
        events = []
        sink = DirectSink(
            pipeline,
            max_frames=max_frames,
            max_bytes=max_bytes,
            progress=progress,
            on_event=lambda name, number: events.append((name, number)),
        )
        return clock, progress, pipeline, events, sink

    def test_begin_records_and_flush_hands_off_without_idle_gap(self):
        clock, progress, pipeline, events, sink = self.make()
        sink.begin(3, 7, lambda token: token == 3)
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "recording")
        self.assertGreater(snap.job_id, 0)
        job = snap.job_id
        self.assertEqual(events[-1], ("recording", 0))
        clock.advance(2.4)
        sink.write(b"\x01")
        snap = progress.snapshot()
        self.assertAlmostEqual(snap.total_s, 2.4)
        self.assertEqual(snap.transcription_s, 0.0)
        self.assertEqual(snap.polishing_s, 0.0)

        sink.flush()
        self.assertEqual(len(pipeline.submissions), 1)
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "transcribing")
        self.assertEqual(snap.job_id, job)
        self.assertEqual(snap.total_s, 0.0)
        self.assertEqual(events[-1], ("recording_stopped", 0))
        self.assertEqual(progress._begin_transcription(), job)
        clock.advance(1.2)
        self.assertAlmostEqual(progress.snapshot().transcription_s, 1.2)

    def test_begin_edit_records_then_flush_hands_off_to_command_stage(self):
        clock, progress, pipeline, events, sink = self.make()
        snapshot = SimpleNamespace(text="hello")
        sink.begin_edit(4, snapshot, lambda token: token == 4)
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "recording_edit")
        job = snap.job_id
        self.assertGreater(job, 0)
        self.assertEqual(events[-1], ("recording_edit", 0))
        sink.write(b"\x01")
        clock.advance(1.7)
        self.assertAlmostEqual(progress.snapshot().total_s, 1.7)
        self.assertEqual(progress.snapshot().transcription_s, 0.0)
        self.assertEqual(progress.snapshot().polishing_s, 0.0)

        sink.flush()
        self.assertEqual(len(pipeline.edits), 1)
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "edit_transcribing")
        self.assertEqual(snap.job_id, job)
        self.assertEqual(snap.total_s, 0.0)
        self.assertEqual(events[-1], ("recording_stopped", 0))
        self.assertEqual(progress._begin_transcription(edit=True), job)
        clock.advance(0.8)
        self.assertAlmostEqual(progress.snapshot().transcription_s, 0.8)

    def test_rejected_edit_flush_clears_the_handoff(self):
        for accepted, error in ((False, None), (True, RuntimeError("boom"))):
            with self.subTest(accepted=accepted, error=error):
                _clock, progress, _pipeline, _events, sink = self.make(
                    accepted=accepted, error=error
                )
                sink.begin_edit(4, SimpleNamespace(text="hello"), lambda token: True)
                sink.write(b"\x01")
                if error is None:
                    sink.flush()
                else:
                    with self.assertRaises(RuntimeError):
                        sink.flush()
                self.assertEqual(progress.snapshot().phase, "idle")

    def test_cancel_disconnect_and_empty_flush_clear_recording(self):
        clock, progress, pipeline, _events, sink = self.make()
        sink.begin(1, 7, lambda token: True)
        clock.advance(1.0)
        sink.abort()
        self.assertEqual(progress.snapshot().phase, "idle")
        sink.flush()
        self.assertEqual(pipeline.submissions, [])

        sink.begin_edit(2, SimpleNamespace(text="x"), lambda token: True)
        clock.advance(1.0)
        control = DirectControl(
            sink,
            SimpleNamespace(current=lambda: 7),
            SimpleNamespace(send=lambda packet: None),
            pipeline=pipeline,
        )
        control.link_lost()
        self.assertEqual(progress.snapshot().phase, "idle")

        sink.begin(3, 7, lambda token: True)
        clock.advance(0.5)
        sink.flush()
        self.assertEqual(progress.snapshot().phase, "idle")
        self.assertEqual(pipeline.submissions, [])

    def test_overflow_and_failed_submission_leave_no_stale_recording(self):
        _clock, progress, pipeline, events, sink = self.make(max_frames=1)
        sink.begin(1, 7, lambda token: True)
        sink.write(b"\x01")
        sink.write(b"\x02")
        self.assertEqual(progress.snapshot().phase, "idle")
        self.assertEqual(events[-1], ("recording_stopped", 0))
        sink.flush()
        self.assertEqual(pipeline.submissions, [])

        for accepted, error in ((False, None), (True, RuntimeError("boom"))):
            with self.subTest(accepted=accepted, error=error):
                _clock, progress, pipeline, _events, sink = self.make(
                    accepted=accepted, error=error
                )
                sink.begin(4, 7, lambda token: True)
                sink.write(b"\x01")
                if error is not None:
                    with self.assertRaises(RuntimeError):
                        sink.flush()
                else:
                    sink.flush()
                self.assertEqual(progress.snapshot().phase, "idle")

    def test_pipeline_continues_recording_job_without_counting_capture_time(self):
        clock = FakeClock()
        progress = DictationProgress(clock=clock)
        paster = SimpleNamespace(texts=[], paste=lambda text: paster.texts.append(text))
        decoder = SimpleNamespace(
            reset=lambda: None, decode=lambda payload: b"\x00\x00"
        )
        transcriber = SimpleNamespace(
            transcribe=lambda path: (clock.advance(1.5), "hello")[1]
        )
        pipeline = DirectPipeline(
            decoder,
            transcriber,
            paster,
            SimpleNamespace(current=lambda: 7),
            progress=progress,
        )
        self.addCleanup(pipeline.close)
        sink = DirectSink(pipeline, progress=progress)
        sink.begin(1, 7, lambda token: True)
        job = progress.snapshot().job_id
        clock.advance(2.0)
        sink.write(b"\x01")
        sink.flush()
        self.assertTrue(pipeline.wait_idle(5.0))
        snap = progress.snapshot()
        self.assertEqual(snap.phase, "typed")
        self.assertEqual(snap.job_id, job)
        self.assertEqual(snap.outcome, "off")
        self.assertAlmostEqual(snap.transcription_s, 1.5)
        self.assertAlmostEqual(snap.total_s, 1.5)
        self.assertEqual(paster.texts, ["hello"])

    def test_idle_abort_keeps_completed_breakdown(self):
        clock, progress, pipeline, _events, sink = self.make()
        job = progress._begin_recording()
        progress._end_recording(job, handoff=True)
        progress._begin_transcription()
        clock.advance(1.5)
        progress._finish(job, "typed", "off")
        completed = progress.snapshot()
        sink.abort()
        self.assertEqual(progress.snapshot(), completed)


class RecordingWiringTests(unittest.TestCase):
    def test_build_direct_runtime_wires_recording_progress_and_event(self):
        events = []
        args = cli.build_parser().parse_args(["--mode", "direct"])
        with mock.patch.object(
            cli, "create_opus_decoder", lambda: SimpleNamespace(available=True)
        ), mock.patch.object(cli, "_event_printer", lambda name, number: None), \
                mock.patch.object(cli, "_load_selection_adapter", lambda: None), \
                mock.patch.object(
                    direct_module,
                    "find_minutes_exe",
                    lambda explicit: "C:/Minutes/Minutes.exe",
                ), mock.patch.object(
                    direct_module,
                    "MinutesTranscriber",
                    lambda exe, timeout: SimpleNamespace(),
                ), mock.patch.object(
                    direct_module, "MinutesEditor", lambda exe: SimpleNamespace()
                ), mock.patch.object(
                    direct_module, "MinutesPolisher", lambda exe: SimpleNamespace()
                ), mock.patch.object(
                    direct_module,
                    "WindowsClipboardPaster",
                    lambda sink: SimpleNamespace(),
                ), mock.patch.object(
                    direct_module,
                    "WindowsForegroundTracker",
                    lambda: SimpleNamespace(current=lambda: 7),
                ), mock.patch.object(
                    keys_module, "WindowsKeySink", lambda: object()
                ):
            progress = DictationProgress(clock=FakeClock())
            sink, control, close = cli._build_direct_runtime(
                args,
                SimpleNamespace(send=lambda packet: None),
                on_dictation_event=lambda name, number: events.append((name, number)),
                progress=progress,
            )
            try:
                self.assertIs(sink._progress, progress)
                control.press()
                self.assertEqual(progress.snapshot().phase, "recording")
                self.assertIn(("recording", 0), events)
            finally:
                close()
            self.assertEqual(progress.snapshot().phase, "idle")

    def test_launcher_recording_events_wake_ui_without_overwriting_edit_status(self):
        launcher = passport.TrayLauncher(bridge_cli=cli)
        launcher._generation = 5
        changes = []
        launcher.set_on_change(lambda: changes.append(1))
        handler = launcher._make_dictation_event_handler(5)
        launcher._state = "transcribing"
        launcher._status = "Editing\u2026"
        handler("recording_edit", 0)
        self.assertEqual(len(changes), 1)
        self.assertEqual(launcher.status, "Editing\u2026")
        handler("recording", 0)
        self.assertEqual(len(changes), 2)
        stale = launcher._make_dictation_event_handler(4)
        stale("recording", 0)
        self.assertEqual(len(changes), 2)

        launcher._status = "Transcribing\u2026"
        handler("polishing", 0)
        self.assertEqual(launcher.status, "Polishing\u2026")
        self.assertEqual(len(changes), 3)


if __name__ == "__main__":
    unittest.main()
