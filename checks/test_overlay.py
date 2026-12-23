"""Focused tests for the A2 dictation pill, home breakdown, and UI timers."""

from __future__ import annotations

import ctypes
import math
import re
import sys
import threading
import time
import unittest
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bridge import overlay
from bridge import ui as ui_module
from bridge.ui import HomeActions, HomeView, Ui


@dataclass(frozen=True)
class Snap:
    phase: str = "idle"
    job_id: int = 0
    transcription_s: float = 0.0
    polishing_s: float = 0.0
    total_s: float = 0.0
    outcome: str = ""
    can_skip: bool = False


class FakeProgress:
    def __init__(self, snapshot=None):
        self._snapshot = snapshot or Snap()
        self.calls = []
        self.reset_count = 0

    def snapshot(self):
        return self._snapshot

    def set(self, **fields):
        self._snapshot = replace(self._snapshot, **fields)
        return self._snapshot

    def use_original(self, job_id):
        self.calls.append(job_id)
        if job_id != self._snapshot.job_id or not self._snapshot.can_skip:
            return False
        return True

    def reset(self):
        self.reset_count += 1
        self._snapshot = Snap()


def snap(**fields):
    return Snap(**fields)


class PostTests(unittest.TestCase):
    def test_posted_work_does_not_wait_for_the_next_look(self):
        ui, waits = Ui(), []

        def post():
            time.sleep(0.1)
            for _ in range(9):
                began, done = time.perf_counter(), threading.Event()
                ui.post(done.set)
                done.wait(3)
                waits.append(time.perf_counter() - began)
                time.sleep(0.02)
            ui.post(ui.quit)

        worker = threading.Thread(target=post)
        worker.start()
        ui.run()
        worker.join(3)
        self.assertLess(sorted(waits)[4], 0.06)


class PresenterTests(unittest.TestCase):
    def test_pill_transcribing_and_polishing_stage_timers(self):
        view = overlay.pill_view(
            snap(phase="transcribing", job_id=4, transcription_s=2.9)
        )
        self.assertTrue(view.visible)
        self.assertEqual(view.stage, "transcribing")
        self.assertEqual(view.label, "Transcribing")
        self.assertEqual(view.timer, "2s")
        self.assertEqual(view.previous, "")
        self.assertFalse(view.show_skip)
        self.assertEqual(view.job_id, 4)

        polishing = overlay.pill_view(
            snap(
                phase="polishing",
                job_id=4,
                transcription_s=3.0,
                polishing_s=1.2,
                can_skip=False,
            )
        )
        self.assertEqual(polishing.previous, "Transcribed 3s")
        self.assertEqual(polishing.label, "Polishing")
        self.assertEqual(polishing.timer, "1s")
        self.assertFalse(polishing.show_skip)
        ready = overlay.pill_view(
            snap(
                phase="polishing",
                job_id=4,
                transcription_s=3.0,
                polishing_s=5.0,
                can_skip=True,
            )
        )
        self.assertTrue(ready.show_skip)

    def test_pill_typed_labels_name_the_original_only_for_original_outcomes(self):
        for outcome in ("fallback", "skipped", "timeout"):
            view = overlay.pill_view(
                snap(
                    phase="typed",
                    job_id=8,
                    transcription_s=3.0,
                    polishing_s=5.0,
                    total_s=8.0,
                    outcome=outcome,
                )
            )
            self.assertEqual(view.label, "Typed original", outcome)
            self.assertTrue(view.warning, outcome)
            self.assertEqual(view.timer, "8s total")
            self.assertFalse(view.show_skip)
        for outcome in ("polished", "off", ""):
            view = overlay.pill_view(
                snap(
                    phase="typed",
                    job_id=8,
                    transcription_s=3.0,
                    polishing_s=5.0,
                    total_s=8.0,
                    outcome=outcome,
                )
            )
            self.assertEqual(view.label, "Typed")
            self.assertFalse(view.warning)

    def test_failed_and_idle_pills_hide_and_bad_times_are_safe(self):
        self.assertFalse(overlay.pill_view(snap(phase="failed", outcome="empty")).visible)
        self.assertFalse(overlay.pill_view(snap(phase="idle")).visible)
        view = overlay.pill_view(
            SimpleNamespace(
                phase="polishing",
                job_id="bad",
                transcription_s=float("nan"),
                polishing_s=-4,
                can_skip=1,
            )
        )
        self.assertEqual(view.previous, "Transcribed 0s")
        self.assertEqual(view.timer, "0s")
        self.assertEqual(view.job_id, 0)
        self.assertTrue(view.show_skip)

    def test_pill_and_home_reflect_recording_and_recording_edit(self):
        self.assertIn("recording", overlay.PHASES)
        self.assertIn("recording_edit", overlay.PHASES)
        for phase, label in (
            ("recording", "Recording"),
            ("recording_edit", "Listening"),
        ):
            with self.subTest(phase=phase):
                pill = overlay.pill_view(
                    snap(phase=phase, job_id=17, total_s=4.6)
                )
                self.assertTrue(pill.visible)
                self.assertEqual(pill.stage, phase)
                self.assertEqual(pill.label, label)
                self.assertEqual(pill.timer, "4s")
                self.assertEqual(pill.previous, "")
                self.assertFalse(pill.show_skip)
                self.assertFalse(pill.warning)
                self.assertEqual(pill.job_id, 17)

                home = overlay.breakdown_view(
                    snap(phase=phase, job_id=17, total_s=4.6)
                )
                self.assertIsNotNone(home)
                self.assertEqual(home.phase, phase)
                self.assertEqual(home.heading, label)
                self.assertEqual(home.total, "4s total")
                self.assertEqual(home.outcome_label, "In progress")
                self.assertEqual(home.transcription, "4s")
                self.assertEqual(home.transcription_icon, "recording")
                if phase == "recording":
                    self.assertNotEqual(home.polishing, "Pending")
                    self.assertEqual(home.polishing_icon, "off")
                else:
                    self.assertEqual(home.polishing, "Pending")
                    self.assertEqual(home.polishing_label, "Request \u00b7 Hermes")
                self.assertTrue(home.live)
                self.assertFalse(hasattr(home, "text"))

        bad = overlay.pill_view(
            SimpleNamespace(phase="recording_edit", job_id="bad", total_s=-3)
        )
        self.assertEqual(bad.timer, "0s")
        self.assertEqual(bad.job_id, 0)
        bad_home = overlay.breakdown_view(
            SimpleNamespace(phase="recording", job_id="bad", total_s=float("nan"))
        )
        self.assertEqual(bad_home.total, "0s total")
        self.assertEqual(bad_home.transcription, "0s")

    def test_edit_command_states_reuse_pill_stages_with_edit_words(self):
        command = overlay.pill_view(
            snap(phase="edit_transcribing", job_id=9, transcription_s=1.6)
        )
        self.assertEqual(
            (command.stage, command.label, command.timer),
            ("transcribing", "Transcribing command", "1s"),
        )
        applying = overlay.pill_view(
            snap(
                phase="applying",
                job_id=9,
                transcription_s=1.6,
                polishing_s=6.2,
                can_skip=True,
            )
        )
        self.assertEqual(
            (applying.stage, applying.previous, applying.label, applying.timer),
            ("polishing", "Command 1s", "Applying edit", "6s"),
        )
        self.assertFalse(applying.show_skip)
        thinking = overlay.pill_view(snap(phase="thinking", job_id=9, transcription_s=1.6, polishing_s=2.2))
        self.assertEqual(
            (thinking.stage, thinking.previous, thinking.label, thinking.timer),
            ("polishing", "Command 1s", "Thinking", "2s"),
        )
        updated = overlay.pill_view(
            snap(phase="edited", job_id=9, total_s=7.8, outcome="updated")
        )
        self.assertEqual(
            (updated.stage, updated.label, updated.timer, updated.warning),
            ("typed", "Updated", "7s total", False),
        )
        self.assertEqual(updated.hold_ms, 0)
        for phase, outcome, label, hint in (
            ("edit_failed", "select_text", "Select text first", "then hold \u25bc"),
            ("edit_failed", "error", "Edit failed", "Press \u25bc to retry"),
            ("edited", "copied", "Edit ready", "Copy it from the tray"),
        ):
            with self.subTest(outcome=outcome):
                pill = overlay.pill_view(
                    snap(phase=phase, job_id=9, total_s=3.0, outcome=outcome)
                )
                self.assertEqual(
                    (pill.stage, pill.label, pill.timer, pill.warning),
                    ("typed", label, hint, True),
                )
                self.assertEqual(pill.hold_ms, overlay.RECOVERY_MS)
                home = overlay.breakdown_view(
                    snap(phase=phase, job_id=9, total_s=3.0, outcome=outcome)
                )
                self.assertEqual(home.heading, "Last request")
                self.assertFalse(home.live)
                self.assertEqual(home.transcription_label, "Command \u00b7 Local")
        no_selection = overlay.breakdown_view(
            snap(phase="edit_failed", job_id=9, outcome="select_text")
        )
        self.assertEqual(
            (no_selection.transcription, no_selection.polishing), ("Not run", "Not run")
        )
        live = overlay.breakdown_view(
            snap(phase="applying", job_id=9, transcription_s=1.0, polishing_s=2.0, total_s=3.0)
        )
        self.assertEqual(
            (live.heading, live.transcription, live.polishing, live.live),
            ("Applying edit", "1s", "2s", True),
        )

    def test_home_breakdown_mirrors_live_times_total_and_outcome(self):
        live = overlay.breakdown_view(
            snap(
                phase="transcribing",
                job_id=1,
                transcription_s=1.7,
                total_s=1.7,
            )
        )
        self.assertIsNotNone(live)
        self.assertEqual(live.heading, "Transcribing")
        self.assertEqual(live.total, "1s total")
        self.assertEqual(live.transcription, "1s")
        self.assertEqual(live.polishing, "Pending")
        self.assertEqual(live.transcription_icon, "spinner")
        self.assertEqual(live.polishing_icon, "pending")
        self.assertTrue(live.live)

        polishing = overlay.breakdown_view(
            snap(
                phase="polishing",
                job_id=1,
                transcription_s=3.0,
                polishing_s=2.4,
                total_s=5.4,
            )
        )
        self.assertEqual(polishing.heading, "Polishing")
        self.assertEqual(polishing.total, "5s total")
        self.assertEqual(polishing.transcription, "3s")
        self.assertEqual(polishing.polishing, "2s")
        self.assertEqual(polishing.transcription_icon, "check")
        self.assertEqual(polishing.polishing_icon, "spinner")

        expected = {
            "polished": ("Polished and typed at the cursor.", "Polished", "check"),
            "off": ("Typed without polishing.", "Off", "off"),
            "timeout": ("Polishing timed out. Typed the original.", "Timed out", "warning"),
            "skipped": ("Original used. Typed at the cursor.", "Skipped", "warning"),
            "fallback": ("Polishing failed. Typed the original.", "Fallback", "warning"),
        }
        for outcome, (detail, label, icon) in expected.items():
            last = overlay.breakdown_view(
                snap(
                    phase="typed",
                    job_id=2,
                    transcription_s=3.0,
                    polishing_s=5.0,
                    total_s=8.0,
                    outcome=outcome,
                )
            )
            self.assertEqual(last.heading, "Last dictation", outcome)
            self.assertEqual(last.total, "8s total", outcome)
            self.assertEqual(last.detail, detail, outcome)
            self.assertEqual(last.outcome_label, label, outcome)
            self.assertEqual(last.outcome, outcome)
            self.assertEqual(last.transcription, "3s", outcome)
            self.assertEqual(
                last.polishing, "Off" if outcome == "off" else "5s", outcome
            )
            self.assertEqual(last.polishing_icon, icon, outcome)
            self.assertFalse(last.live)
            self.assertFalse(hasattr(last, "text"))

        failed = overlay.breakdown_view(
            snap(phase="failed", job_id=3, outcome="empty", total_s=0.4)
        )
        self.assertEqual(failed.detail, "No speech was typed.")
        self.assertEqual(failed.outcome_label, "Empty")
        self.assertIsNone(overlay.breakdown_view(snap(phase="idle")))

    def test_failed_breakdown_shows_not_run_only_when_polish_never_ran(self):
        for outcome in ("", "empty"):
            failed = overlay.breakdown_view(
                snap(
                    phase="failed",
                    job_id=3,
                    transcription_s=2.0,
                    polishing_s=0.0,
                    total_s=2.0,
                    outcome=outcome,
                )
            )
            self.assertEqual(failed.polishing, "Not run", outcome)
            self.assertEqual(failed.polishing_icon, "off", outcome)
            self.assertEqual(failed.transcription, "2s", outcome)

        ran = overlay.breakdown_view(
            snap(
                phase="failed",
                job_id=4,
                transcription_s=3.0,
                polishing_s=2.4,
                total_s=5.4,
                outcome="",
            )
        )
        self.assertEqual(ran.polishing, "2s")
        self.assertEqual(ran.polishing_icon, "warning")
        self.assertEqual(ran.transcription, "3s")


class UiOverlayTests(unittest.TestCase):
    def setUp(self):
        self.ui = Ui()
        self.progress = FakeProgress()
        self.ui.set_dictation_progress_source(lambda: self.progress)
        self.actions = HomeActions(
            set_up=lambda: None,
            retry=lambda: None,
            recover=lambda: None,
            set_start_at_signin=lambda _enabled: None,
            choose_key=lambda: None,
        )
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        try:
            self.ui._cleanup()
        finally:
            try:
                self.ui.root.destroy()
            except Exception:
                pass

    def _status(self, state="transcribing", title="Transcribing\u2026"):
        self.ui.status_changed(
            HomeView(state=state, title=title, detail="Status detail")
        )
        self.ui.root.update_idletasks()

    def test_overlay_shows_timers_and_use_original_is_bound_to_job_id(self):
        self.progress.set(
            phase="transcribing",
            job_id=7,
            transcription_s=2.2,
            total_s=2.2,
        )
        self._status()
        overlay_window = self.ui._overlay
        self.assertIsNotNone(overlay_window)
        self.assertTrue(overlay_window.visible)
        self.assertFalse(overlay_window.button_visible)
        self.assertEqual(overlay_window._view.label, "Transcribing")
        self.assertEqual(overlay_window._view.timer, "2s")
        self.assertFalse(overlay_window.activate_skip())
        self.assertEqual(self.progress.calls, [])

        self.progress.set(
            phase="polishing",
            transcription_s=3.0,
            polishing_s=5.1,
            total_s=8.1,
            can_skip=True,
        )
        self.ui._sync_progress()
        self.ui.root.update_idletasks()
        self.assertTrue(overlay_window.button_visible)
        self.assertEqual(overlay_window._view.previous, "Transcribed 3s")
        self.assertEqual(overlay_window._view.timer, "5s")
        texts = [
            overlay_window._canvas.itemcget(item, "text")
            for item in overlay_window._canvas.find_all()
            if overlay_window._canvas.type(item) == "text"
        ]
        self.assertIn("Transcribed 3s", texts)
        self.assertIn("Polishing", texts)
        self.assertIn("Use original", texts)
        self.assertTrue(overlay_window.activate_skip())
        self.assertEqual(self.progress.calls, [7])
        self.assertFalse(overlay_window.button_visible)
        self.assertFalse(overlay_window.activate_skip())
        self.assertEqual(self.progress.calls, [7])

        # Even if the progress has already moved to a new job, a stale button
        # click still carries the job id bound when it was drawn.
        self.progress.set(
            job_id=8,
            transcription_s=3.0,
            polishing_s=5.0,
            total_s=8.0,
            can_skip=True,
            phase="polishing",
        )
        self.ui._sync_progress()
        self.ui.root.update_idletasks()
        self.assertTrue(overlay_window.button_visible)
        self.assertEqual(overlay_window._button_job_id, 8)
        self.progress.calls.clear()
        self.progress.set(job_id=9, can_skip=True, phase="polishing")
        self.assertFalse(overlay_window.activate_skip())
        self.assertEqual(self.progress.calls, [8])
        self.ui._sync_progress()
        self.ui.root.update_idletasks()
        self.assertEqual(overlay_window._button_job_id, 9)

    def test_typed_pill_hides_after_two_seconds_and_does_not_reappear(self):
        self.ui.show_home(
            HomeView(state="ready", title="Ready", detail="Ready detail"),
            self.actions,
        )
        self.progress.set(
            phase="polishing",
            job_id=5,
            transcription_s=3.0,
            polishing_s=5.0,
            total_s=8.0,
            can_skip=True,
        )
        self._status()
        self.assertIsNotNone(self.ui._progress_after)
        self.progress.set(
            phase="typed",
            job_id=5,
            transcription_s=3.0,
            polishing_s=5.0,
            total_s=8.0,
            outcome="skipped",
        )
        with patch.object(ui_module, "TYPED_MS", 150):
            self.ui._sync_progress()
            self.ui.root.update_idletasks()
            self.assertTrue(self.ui._overlay.visible)
            self.assertEqual(self.ui._overlay._view.label, "Typed original")
            self.assertIsNone(self.ui._progress_after)
            self.assertIsNotNone(self.ui._typed_hide_after)
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and self.ui._overlay.visible:
                self.ui.root.update()
                time.sleep(0.01)
            self.assertFalse(self.ui._overlay.visible)
            self.assertIsNone(self.ui._typed_hide_after)
            self.ui._sync_progress()
            self.ui.root.update_idletasks()
            self.assertFalse(self.ui._overlay.visible)
        home = self.ui._home
        self.assertEqual(home._breakdown_heading.cget("text"), "Last dictation")
        self.assertEqual(home._breakdown_total.cget("text"), "8s total")
        self.assertEqual(home._breakdown_outcome.cget("text"), "Skipped")
        self.assertIn("Original used", home._breakdown_detail.cget("text"))

    def test_recording_overlay_persists_ticks_and_mirrors_home(self):
        self.ui.show_home(
            HomeView(state="ready", title="Ready", detail="Ready detail"),
            self.actions,
        )
        self.progress.set(
            phase="recording",
            job_id=21,
            transcription_s=0.0,
            polishing_s=0.0,
            total_s=1.2,
            outcome="",
            can_skip=False,
        )
        self._status(state="ready", title="Ready")
        window = self.ui._overlay
        self.assertIsNotNone(window)
        self.assertTrue(window.visible)
        self.assertEqual(window._view.stage, "recording")
        self.assertEqual(window._view.label, "Recording")
        self.assertEqual(window._view.timer, "1s")
        self.assertFalse(window.button_visible)
        self.assertFalse(window.activate_skip())
        self.assertEqual(self.progress.calls, [])
        self.assertIsNotNone(self.ui._progress_after)
        self.assertIsNone(self.ui._typed_hide_after)
        kinds = {key[0] for key in window._images}
        self.assertIn("recording", kinds)
        self.assertIn(
            overlay.RECORDING,
            {key[2] for key in window._images if key[0] == "recording"},
        )
        canvas = window._canvas
        timer_item = window._timer_item
        items_before = tuple(canvas.find_all())
        home = self.ui._home
        self.assertEqual(home._breakdown_heading.cget("text"), "Recording")
        self.assertEqual(home._breakdown_total.cget("text"), "1s total")
        self.assertEqual(home._breakdown_time["transcription"].cget("text"), "1s")
        self.assertNotEqual(
            home._breakdown_time["polishing"].cget("text"), "Pending"
        )
        self.assertEqual(
            str(home._breakdown_icon["transcription"].cget("foreground")),
            ui_module.DOT["recording"],
        )
        self.assertEqual(home.title.cget("text"), "Ready")
        self.assertFalse(home.detail.winfo_manager())

        self.progress.set(total_s=3.4)
        deadline = time.monotonic() + 1.5
        while (
            time.monotonic() < deadline
            and window._view.timer != "3s"
        ):
            self.ui.root.update()
            time.sleep(0.01)
        self.assertTrue(window.visible)
        self.assertEqual(window._view.timer, "3s")
        self.assertEqual(canvas.itemcget(timer_item, "text"), "3s")
        self.assertEqual(window._timer_item, timer_item)
        self.assertEqual(tuple(canvas.find_all()), items_before)
        self.assertEqual(home._breakdown_total.cget("text"), "3s total")
        self.assertEqual(
            home._breakdown_time["transcription"].cget("text"), "3s"
        )

        self.progress.set(phase="recording_edit", total_s=5.2)
        self.ui._sync_progress()
        self.ui.root.update_idletasks()
        self.assertTrue(window.visible)
        self.assertEqual(window._view.label, "Listening")
        self.assertEqual(window._view.timer, "5s")
        self.assertFalse(window.button_visible)
        self.assertEqual(home._breakdown_heading.cget("text"), "Listening")
        self.assertEqual(home._breakdown_total.cget("text"), "5s total")
        self.assertIsNotNone(self.ui._progress_after)
        self.assertIsNone(self.ui._typed_hide_after)

        with patch.object(ui_module, "TYPED_MS", 60):
            deadline = time.monotonic() + 0.15
            while time.monotonic() < deadline:
                self.ui.root.update()
                time.sleep(0.01)
        self._status(state="ready", title="Ready")
        self.assertTrue(window.visible)
        self.assertEqual(window._view.stage, "recording_edit")
        self.assertIsNotNone(self.ui._progress_after)

    def test_idle_disconnect_and_restart_clear_timers_and_stale_overlay(self):
        self.progress.set(
            phase="transcribing",
            job_id=11,
            transcription_s=1.0,
            total_s=1.0,
        )
        self._status()
        self.assertIsNotNone(self.ui._progress_after)
        self.assertTrue(self.ui._overlay.visible)
        self.assertIsNotNone(self.ui._overlay._spin_after)

        self.progress.reset()
        self.ui._sync_progress()
        self.assertFalse(self.ui._overlay.visible)
        self.assertIsNone(self.ui._progress_after)
        self.assertIsNone(self.ui._typed_hide_after)
        self.assertIsNone(self.ui._overlay._spin_after)

        self.progress.set(
            phase="polishing",
            job_id=12,
            transcription_s=3.0,
            polishing_s=1.0,
            total_s=4.0,
            can_skip=True,
        )
        self._status()
        self.assertTrue(self.ui._overlay.visible)
        before = self.progress.snapshot()
        self._status(state="disconnected", title="Waiting for Passport")
        self.assertFalse(self.ui._overlay.visible)
        self.assertIsNone(self.ui._progress_after)
        # Stale data from the disconnected job must not resurrect the pill.
        self.ui._sync_progress()
        self.assertFalse(self.ui._overlay.visible)
        self.assertEqual(self.progress.snapshot(), before)

        # A new job id from the same session is allowed through again.
        self.progress.set(
            phase="transcribing",
            job_id=13,
            transcription_s=0.4,
            total_s=0.4,
            polishing_s=0.0,
            can_skip=False,
        )
        self._status()
        self.assertTrue(self.ui._overlay.visible)
        self.assertEqual(self.ui._overlay._view.job_id, 13)

        # A restarted session with a fresh progress object also starts clean.
        fresh = FakeProgress()
        self.ui.set_dictation_progress_source(lambda: fresh)
        self.assertFalse(self.ui._overlay.visible)
        self.assertIsNone(self.ui._progress_after)

    def test_idle_snapshot_after_abort_hides_pill_via_timer_and_keeps_last_breakdown(self):
        self.ui.show_home(
            HomeView(state="ready", title="Ready", detail="Ready detail"),
            self.actions,
        )
        self.progress.set(
            phase="typed",
            job_id=1,
            transcription_s=3.0,
            polishing_s=5.0,
            total_s=8.0,
            outcome="timeout",
        )
        self._status(state="ready", title="Typed 42 characters")
        self.progress.set(
            phase="polishing",
            job_id=2,
            transcription_s=2.0,
            polishing_s=5.1,
            total_s=7.1,
            can_skip=True,
        )
        self._status()
        self.assertTrue(self.ui._overlay.visible)
        self.assertTrue(self.ui._overlay.button_visible)
        self.assertIsNotNone(self.ui._progress_after)
        self.progress.set(
            phase="idle",
            job_id=0,
            transcription_s=0.0,
            polishing_s=0.0,
            total_s=0.0,
            outcome="",
            can_skip=False,
        )
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and self.ui._progress_after is not None:
            self.ui.root.update()
            time.sleep(0.01)
        self.assertFalse(self.ui._overlay.visible)
        self.assertFalse(self.ui._overlay.button_visible)
        self.assertIsNone(self.ui._progress_after)
        home = self.ui._home
        self.assertEqual(home._breakdown_heading.cget("text"), "Last dictation")
        self.assertEqual(home._breakdown_total.cget("text"), "8s total")
        self.assertEqual(home._breakdown_outcome.cget("text"), "Timed out")

    def test_home_window_mirrors_live_and_last_breakdown(self):
        self.ui.show_home(
            HomeView(state="transcribing", title="Transcribing\u2026", detail="detail"),
            self.actions,
        )
        self.progress.set(
            phase="transcribing",
            job_id=3,
            transcription_s=1.1,
            total_s=1.1,
        )
        self._status()
        home = self.ui._home
        self.assertEqual(home._breakdown_heading.cget("text"), "Transcribing")
        self.assertEqual(home._breakdown_total.cget("text"), "1s total")
        self.assertEqual(home._breakdown_time["transcription"].cget("text"), "1s")
        self.assertEqual(home._breakdown_time["polishing"].cget("text"), "Pending")
        self.assertEqual(home._breakdown_outcome.cget("text"), "In progress")

        self.progress.set(
            phase="polishing",
            transcription_s=3.0,
            polishing_s=2.6,
            total_s=5.6,
        )
        self._status()
        self.assertEqual(home._breakdown_heading.cget("text"), "Polishing")
        self.assertEqual(home.title.cget("text"), "Ready")
        self.assertFalse(home.detail.winfo_manager())
        self.assertEqual(home._breakdown_total.cget("text"), "5s total")
        self.assertEqual(home._breakdown_time["transcription"].cget("text"), "3s")
        self.assertEqual(home._breakdown_time["polishing"].cget("text"), "2s")

        self.progress.set(
            phase="typed",
            transcription_s=3.0,
            polishing_s=5.0,
            total_s=8.0,
            outcome="timeout",
        )
        self._status(state="ready", title="Typed 120 characters")
        self.assertEqual(home.detail.winfo_manager(), "grid")
        self.assertEqual(home._breakdown_heading.cget("text"), "Last dictation")
        self.assertEqual(home._breakdown_total.cget("text"), "8s total")
        self.assertEqual(home._breakdown_outcome.cget("text"), "Timed out")
        self.assertIn("timed out", home._breakdown_detail.cget("text"))

        self.progress.reset()
        self._status(state="ready", title="Ready")
        self.assertEqual(home._breakdown_heading.cget("text"), "Last dictation")
        self.assertEqual(home._breakdown_total.cget("text"), "8s total")
        self.assertEqual(home._breakdown_outcome.cget("text"), "Timed out")

    def test_pill_timer_slot_is_stable_from_9_to_10_without_canvas_rebuild(self):
        self.progress.set(
            phase="transcribing",
            job_id=30,
            transcription_s=9.2,
            total_s=9.2,
        )
        self._status()
        window = self.ui._overlay
        canvas = window._canvas
        timer_item = window._timer_item
        items_before = tuple(canvas.find_all())
        geometry_before = window._top.geometry()
        width_before = window._width
        view = window._view
        self.assertIsNotNone(view)
        self.assertEqual(
            window._layout(replace(view, timer="9s"))[:2],
            window._layout(replace(view, timer="10s"))[:2],
        )
        self.assertEqual(
            window._layout(replace(view, timer="9s total"))[:2],
            window._layout(replace(view, timer="10s total"))[:2],
        )

        self.progress.set(transcription_s=10.2, total_s=10.2)
        self.ui._sync_progress()
        self.ui.root.update_idletasks()
        self.assertEqual(window._view.timer, "10s")
        self.assertEqual(window._timer_item, timer_item)
        self.assertEqual(canvas.itemcget(timer_item, "text"), "10s")
        self.assertEqual(tuple(canvas.find_all()), items_before)
        self.assertEqual(window._width, width_before)
        self.assertEqual(window._top.geometry(), geometry_before)

        for stage, suffix in (("transcribing", ""), ("polishing", ""), ("typed", " total")):
            with self.subTest(stage=stage):
                short = replace(view, stage=stage, timer="99s" + suffix,
                                show_skip=stage == "polishing")
                window.show(short)
                old_width = window._width
                window.show(replace(short, timer="100s" + suffix))
                self.assertGreater(window._width, old_width)
                if short.show_skip:
                    self.assertLess(canvas.bbox(window._timer_item)[2], window._button_box[0])

    def test_pill_uses_semibold_fonts_cached_antialiased_icons_and_button(self):
        self.progress.set(
            phase="polishing",
            job_id=31,
            transcription_s=3.0,
            polishing_s=5.2,
            total_s=8.2,
            can_skip=True,
        )
        self._status()
        window = self.ui._overlay
        canvas = window._canvas
        families = overlay.tkfont.families(self.ui.root)
        expected = ("Segoe UI Semibold", "normal") if "Segoe UI Semibold" in families else ("Segoe UI", "bold")
        for font in (window._font_stage, window._font_button):
            self.assertEqual((font.cget("family"), font.cget("weight")), expected)
        types = {canvas.type(item) for item in canvas.find_all()}
        self.assertNotIn("oval", types)
        self.assertNotIn("arc", types)
        self.assertIn("image", types)
        self.assertGreaterEqual(
            sum(1 for item in canvas.find_all() if canvas.type(item) == "image"), 4
        )
        kinds = {key[0] for key in window._images}
        self.assertTrue({"pill", "check", "spinner", "button"} <= kinds)

        def pixel(photo, x, y):
            value = self.ui.root.tk.call(str(photo), "get", x, y)
            return tuple(int(channel) for channel in value)

        pill_photo = window._pill_photo(window._width, window._height, window._height / 2)
        self.assertIs(
            window._pill_photo(window._width, window._height, window._height / 2),
            pill_photo,
        )
        self.assertEqual(pixel(pill_photo, 0, 0), overlay._rgb(overlay.TRANSPARENT))
        self.assertEqual(
            pixel(pill_photo, window._width // 2, window._height // 2),
            overlay._rgb(overlay.BACKGROUND),
        )
        check = window._check_photo(self.ui.px(15), overlay.OK)
        self.assertIs(window._check_photo(self.ui.px(15), overlay.OK), check)
        colors = {
            pixel(check, x, y)
            for x in range(check.width())
            for y in range(check.height())
        }
        self.assertGreater(len(colors), 2)

        button_before = canvas.itemcget(window._button_bg_item, "image")
        items_before = tuple(canvas.find_all())
        box = window._button_box
        inside = SimpleNamespace(
            x=(box[0] + box[2]) / 2.0, y=(box[1] + box[3]) / 2.0
        )
        window._on_motion(inside)
        self.assertTrue(window._button_hover)
        self.assertNotEqual(
            canvas.itemcget(window._button_bg_item, "image"), button_before
        )
        self.assertEqual(tuple(canvas.find_all()), items_before)
        self.assertTrue(
            any(key[0] == "button" and key[-1] is True for key in window._images)
        )
        window._on_leave(inside)
        self.assertFalse(window._button_hover)
        self.assertEqual(
            canvas.itemcget(window._button_bg_item, "image"), button_before
        )

    def test_spinner_rotation_is_time_based_smooth_and_stops_on_hide(self):
        self.assertEqual(overlay.SPIN_FPS, 60)
        self.assertAlmostEqual(overlay.SPIN_MS, 1000.0 / 60.0, places=6)
        self.assertAlmostEqual(overlay.SPIN_PERIOD_S, 1.0)
        self.assertEqual(overlay.SPIN_FRAMES, 60)
        self.assertAlmostEqual(overlay.SPIN_FRAME_STEP_DEG, 6.0)
        self.assertAlmostEqual(overlay._spin_angle(0.0), 0.0)
        self.assertAlmostEqual(overlay._spin_angle(overlay.SPIN_PERIOD_S), 0.0, places=6)
        self.assertAlmostEqual(
            overlay._spin_angle(overlay.SPIN_PERIOD_S / 4.0), 90.0
        )
        angles = [
            overlay._spin_angle(i / overlay.SPIN_FPS) for i in range(overlay.SPIN_FRAMES)
        ]
        self.assertEqual(len(set(angles)), 60)
        self.assertEqual(
            angles,
            [i * overlay.SPIN_FRAME_STEP_DEG for i in range(overlay.SPIN_FRAMES)],
        )
        frame_s = overlay.SPIN_PERIOD_S / overlay.SPIN_FRAMES
        for i in range(overlay.SPIN_FRAMES):
            self.assertEqual(overlay._spin_frame_index(i * frame_s - 0.004), i)
            self.assertEqual(overlay._spin_frame_index(i * frame_s + 0.004), i)
        start = 100.0
        elapsed = 5 * frame_s + 0.001
        self.assertEqual(overlay._spin_frame_index(elapsed), 5)
        delay = overlay._next_spin_delay_ms(start, start + elapsed)
        self.assertGreaterEqual(delay, 1)
        self.assertLessEqual(delay, math.ceil(overlay.SPIN_MS))

        self.progress.set(
            phase="transcribing",
            job_id=32,
            transcription_s=1.0,
            total_s=1.0,
        )
        self._status()
        window = self.ui._overlay
        canvas = window._canvas
        self.assertIsNotNone(window._spin_item)
        self.assertIsNotNone(window._spin_after)
        window._spin_start = 100.0
        window._refresh_spinner(100.0)
        first = canvas.itemcget(window._spin_item, "image")
        window._refresh_spinner(100.0 + overlay.SPIN_PERIOD_S / 8.0)
        second = canvas.itemcget(window._spin_item, "image")
        self.assertNotEqual(first, second)
        window._refresh_spinner(100.001)
        self.assertEqual(canvas.itemcget(window._spin_item, "image"), first)

        window.hide()
        self.assertIsNone(window._spin_after)
        self.assertIsNone(window._fade_after)
        self.assertIsNone(window._spin_item)
        self.assertIsNone(window._spin_start)

    def test_spinner_cache_is_bounded_to_60_distinct_frames(self):
        self.progress.set(
            phase="transcribing",
            job_id=34,
            transcription_s=1.0,
            total_s=1.0,
        )
        self._status()
        window = self.ui._overlay
        size = window._spin_size
        color = window._spin_color
        photos = []
        for i in range(overlay.SPIN_FRAMES):
            angle = overlay._spin_angle(i / overlay.SPIN_FPS)
            photos.append(window._spinner_photo(size, color, angle))
        self.assertEqual(len({str(photo) for photo in photos}), 60)
        spinner_keys = [key for key in window._images if key[0] == "spinner"]
        self.assertEqual(len(spinner_keys), 60)
        for i in range(overlay.SPIN_FRAMES):
            angle = overlay._spin_angle(i / overlay.SPIN_FPS)
            self.assertIs(window._spinner_photo(size, color, angle), photos[i])
            self.assertIs(
                window._spinner_photo(size, color, angle + 360.0),
                photos[i],
            )
        spinner_keys = [key for key in window._images if key[0] == "spinner"]
        self.assertEqual(len(spinner_keys), 60)

    def test_active_spin_timer_period_balances_on_hide_close_and_error(self):
        started = []
        ended = []

        def begin():
            started.append(1)
            return True

        def end():
            ended.append(1)

        with patch.object(overlay, "_begin_timer_period", side_effect=begin), patch.object(
            overlay, "_end_timer_period", side_effect=end
        ):
            self.progress.set(
                phase="transcribing",
                job_id=40,
                transcription_s=1.0,
                total_s=1.0,
            )
            self._status()
            window = self.ui._overlay
            self.assertTrue(window._timer_period_active)
            self.assertEqual((len(started), len(ended)), (1, 0))
            window._sync_spin()
            self.assertEqual((len(started), len(ended)), (1, 0))

            window.hide()
            self.assertFalse(window._timer_period_active)
            self.assertEqual((len(started), len(ended)), (1, 1))

            self.progress.set(job_id=41, transcription_s=0.5, total_s=0.5)
            self._status()
            self.assertTrue(window._timer_period_active)
            self.assertEqual((len(started), len(ended)), (2, 1))
            if window._spin_after is not None:
                self.ui.root.after_cancel(window._spin_after)
                window._spin_after = None
            with patch.object(
                window, "_refresh_spinner", side_effect=RuntimeError("boom")
            ):
                window._spin_tick()
            self.assertFalse(window._timer_period_active)
            self.assertIsNone(window._spin_after)
            self.assertEqual((len(started), len(ended)), (2, 2))

            self.progress.set(job_id=42, transcription_s=0.4, total_s=0.4)
            self._status()
            self.assertTrue(window._timer_period_active)
            self.assertEqual((len(started), len(ended)), (3, 2))
            window.close()
            self.assertFalse(window._timer_period_active)
            self.assertEqual((len(started), len(ended)), (3, 3))

    def test_transcribing_to_polishing_reveals_eased_centered_without_redraw(self):
        self.progress.set(
            phase="transcribing",
            job_id=50,
            transcription_s=2.0,
            total_s=2.0,
        )
        self._status()
        window = self.ui._overlay
        self.assertTrue(window.visible)
        self.assertEqual(window._view.stage, "transcribing")
        old_width, old_height = window._width, window._height

        self.progress.set(
            phase="polishing",
            job_id=50,
            transcription_s=3.0,
            polishing_s=0.1,
            total_s=3.1,
            can_skip=False,
        )
        self.ui._sync_progress()
        self.ui.root.update_idletasks()
        self.assertEqual(window._view.stage, "polishing")
        self.assertTrue(window._transition_active)
        self.assertIsNotNone(window._transition_after)
        self.assertGreater(window._width, old_width)
        self.assertEqual(overlay.TRANSITION_MS, 150)
        self.assertEqual(overlay.REVEAL_MS, 150)
        self.assertAlmostEqual(
            overlay.TRANSITION_FRAME_MS, 1000.0 / 60.0, places=6
        )
        self.assertEqual(overlay._ease_out_cubic(0.0), 0.0)
        self.assertEqual(overlay._ease_out_cubic(1.0), 1.0)
        self.assertGreater(overlay._ease_out_cubic(0.5), 0.5)
        self.assertGreater(overlay._ease_out_cubic(0.25), 0.25)

        canvas = window._canvas
        pill_item = window._pill_item
        items_before = tuple(canvas.find_all())
        self.assertIsNotNone(pill_item)
        left, top_y, right, bottom = overlay._work_area(window._top)

        def geometry_now():
            match = re.match(
                r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", window._top.geometry()
            )
            self.assertIsNotNone(match, window._top.geometry())
            return tuple(int(match.group(i)) for i in range(1, 5))

        start_w, start_h, start_x, start_y = geometry_now()
        self.assertEqual((start_w, start_h), (old_width, old_height))
        self.assertLessEqual(
            abs((start_x + start_w / 2) - ((left + right) / 2)), 2
        )
        self.assertLessEqual(
            abs(bottom - (start_y + start_h) - self.ui.px(14)), 2
        )

        window._apply_transition(0.5)
        self.ui.root.update_idletasks()
        mid_w, mid_h, mid_x, mid_y = geometry_now()
        self.assertGreater(mid_w, old_width)
        self.assertLess(mid_w, window._width)
        self.assertEqual(mid_h, old_height)
        self.assertLessEqual(
            abs((mid_x + mid_w / 2) - ((left + right) / 2)), 2
        )
        self.assertLessEqual(
            abs(bottom - (mid_y + mid_h) - self.ui.px(14)), 2
        )
        self.assertEqual(tuple(canvas.find_all()), items_before)
        self.assertEqual(window._pill_item, pill_item)

        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and window._transition_active:
            self.ui.root.update()
            time.sleep(0.01)
        self.assertFalse(window._transition_active)
        self.assertIsNone(window._transition_after)
        self.assertEqual(tuple(canvas.find_all()), items_before)
        final_w, final_h, final_x, final_y = geometry_now()
        self.assertEqual((final_w, final_h), (window._width, window._height))
        self.assertLessEqual(
            abs((final_x + final_w / 2) - ((left + right) / 2)), 2
        )
        self.assertLessEqual(
            abs(bottom - (final_y + final_h) - self.ui.px(14)), 2
        )
        self.assertEqual(int(float(canvas.place_info()["x"])), 0)
        self.assertEqual(int(float(canvas.place_info()["y"])), 0)
        self.assertIsNotNone(window._spin_after)
        intermediate = [
            key
            for key in window._images
            if key[0] == "pill"
            and key[1] not in (window._width, old_width)
        ]
        self.assertEqual(intermediate, [])

    def test_transition_cancels_safely_on_skip_quick_finish_and_hide(self):
        self.progress.set(
            phase="transcribing",
            job_id=60,
            transcription_s=1.0,
            total_s=1.0,
        )
        self._status()
        window = self.ui._overlay
        self.progress.set(
            phase="polishing",
            job_id=60,
            transcription_s=3.0,
            polishing_s=5.1,
            total_s=8.1,
            can_skip=True,
        )
        self.ui._sync_progress()
        self.assertTrue(window._transition_active)
        self.assertTrue(window.button_visible)
        self.assertTrue(window.activate_skip())
        self.assertEqual(self.progress.calls, [60])
        self.assertFalse(window._transition_active)
        self.assertIsNone(window._transition_after)
        self.assertFalse(window.button_visible)
        self.assertTrue(window.visible)

        self.progress.set(
            phase="transcribing",
            job_id=61,
            transcription_s=1.0,
            polishing_s=0.0,
            total_s=1.0,
            can_skip=False,
        )
        self._status()
        self.progress.set(
            phase="polishing",
            job_id=61,
            transcription_s=3.0,
            polishing_s=0.1,
            total_s=3.1,
            can_skip=False,
        )
        self.ui._sync_progress()
        self.assertTrue(window._transition_active)
        self.assertIsNotNone(window._transition_after)
        self.progress.set(
            phase="typed",
            job_id=61,
            transcription_s=3.0,
            polishing_s=0.1,
            total_s=3.1,
            outcome="polished",
        )
        self.ui._sync_progress()
        self.ui.root.update_idletasks()
        self.assertFalse(window._transition_active)
        self.assertIsNone(window._transition_after)
        self.assertTrue(window.visible)
        self.assertEqual(window._view.stage, "typed")
        self.assertEqual(window._view.label, "Typed")
        canvas = window._canvas
        self.assertEqual(int(float(canvas.place_info()["x"])), 0)
        deadline = time.monotonic() + 0.2
        while time.monotonic() < deadline:
            self.ui.root.update()
            time.sleep(0.01)
        self.assertFalse(window._transition_active)
        self.assertIsNone(window._transition_after)

        self.progress.set(
            phase="transcribing",
            job_id=62,
            transcription_s=1.0,
            polishing_s=0.0,
            total_s=1.0,
            can_skip=False,
        )
        self._status()
        self.progress.set(
            phase="polishing",
            job_id=62,
            transcription_s=3.0,
            polishing_s=0.1,
            total_s=3.1,
            can_skip=False,
        )
        self.ui._sync_progress()
        self.assertTrue(window._transition_active)
        self.assertIsNotNone(window._transition_after)
        self.ui._cancel_progress_timer()
        window.hide()
        self.assertFalse(window._transition_active)
        self.assertIsNone(window._transition_after)
        self.assertFalse(window.visible)
        self.assertIsNone(window._pill_item)
        deadline = time.monotonic() + 0.2
        while time.monotonic() < deadline:
            self.ui.root.update()
            time.sleep(0.01)
        self.assertFalse(window._transition_active)
        self.assertIsNone(window._transition_after)
        self.assertFalse(window.visible)

    def test_transition_early_frames_keep_active_group_visible_inside_pill(self):
        self.progress.set(
            phase="transcribing",
            job_id=51,
            transcription_s=2.0,
            total_s=2.0,
        )
        self._status()
        window = self.ui._overlay
        self.progress.set(
            phase="polishing",
            job_id=51,
            transcription_s=3.0,
            polishing_s=0.1,
            total_s=3.1,
            can_skip=False,
        )
        self.ui._sync_progress()
        self.ui.root.update_idletasks()
        self.assertTrue(window._transition_active)
        canvas = window._canvas
        pill_item = window._pill_item
        items_before = tuple(canvas.find_all())
        active = (
            window._stage_icon_item,
            window._label_item,
            window._timer_item,
        )
        self.assertTrue(all(item is not None for item in active))
        previous = tuple(window._previous_items)
        self.assertEqual(len(previous), 3)
        pad = self.ui.px(18)

        lefts = []
        for progress in (0.0, 0.12, 0.25):
            window._apply_transition(progress)
            self.ui.root.update_idletasks()
            self.assertEqual(tuple(canvas.find_all()), items_before)
            match = re.match(
                r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", window._top.geometry()
            )
            self.assertIsNotNone(match, window._top.geometry())
            width = int(match.group(1))
            height = int(match.group(2))
            offset_x = int(float(canvas.place_info()["x"]))
            offset_y = int(float(canvas.place_info()["y"]))
            for item in previous:
                self.assertTrue(
                    canvas.bbox(item) is None
                    or str(canvas.itemcget(item, "state")) == "hidden",
                    progress,
                )
            boxes = []
            for item in active:
                bbox = canvas.bbox(item)
                self.assertIsNotNone(bbox, progress)
                boxes.append(
                    (
                        bbox[0] + offset_x,
                        bbox[1] + offset_y,
                        bbox[2] + offset_x,
                        bbox[3] + offset_y,
                    )
                )
            left = min(box[0] for box in boxes)
            right = max(box[2] for box in boxes)
            top = min(box[1] for box in boxes)
            bottom = max(box[3] for box in boxes)
            self.assertGreaterEqual(left, pad, progress)
            self.assertLessEqual(right, width - pad, progress)
            self.assertGreaterEqual(top, 0, progress)
            self.assertLessEqual(bottom, height, progress)
            lefts.append(left)
        self.assertEqual(lefts, sorted(lefts))
        self.assertGreater(lefts[-1], lefts[0])
        self.assertEqual(window._pill_item, pill_item)

    def test_transition_cancel_restores_final_content_and_geometry(self):
        self.progress.set(
            phase="transcribing",
            job_id=52,
            transcription_s=1.0,
            total_s=1.0,
        )
        self._status()
        window = self.ui._overlay
        self.progress.set(
            phase="polishing",
            job_id=52,
            transcription_s=3.0,
            polishing_s=0.1,
            total_s=3.1,
            can_skip=False,
        )
        self.ui._sync_progress()
        self.ui.root.update_idletasks()
        window._apply_transition(0.12)
        self.ui.root.update_idletasks()
        window._cancel_transition(restore=True)
        self.ui.root.update_idletasks()
        self.assertFalse(window._transition_active)
        self.assertIsNone(window._transition_after)
        canvas = window._canvas
        self.assertEqual(int(float(canvas.place_info()["x"])), 0)
        self.assertEqual(int(float(canvas.place_info()["y"])), 0)
        match = re.match(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", window._top.geometry())
        self.assertIsNotNone(match, window._top.geometry())
        self.assertEqual(
            (int(match.group(1)), int(match.group(2))),
            (window._width, window._height),
        )
        for item, coords in window._final_item_coords.items():
            self.assertEqual(tuple(canvas.coords(item)), coords)
        for item, (kind, value) in window._previous_original.items():
            self.assertNotEqual(str(canvas.itemcget(item, "state")), "hidden")
            if kind == "image":
                self.assertEqual(str(canvas.itemcget(item, "image")), value)
            else:
                self.assertEqual(str(canvas.itemcget(item, "fill")), value)
        self.assertEqual(window._button_box, window._final_button_box)

    def test_pill_fade_in_is_async_and_state_changes_do_not_flash(self):
        self.progress.set(
            phase="transcribing",
            job_id=33,
            transcription_s=0.5,
            total_s=0.5,
        )
        self._status()
        window = self.ui._overlay
        self.assertTrue(window.visible)
        self.assertIsNotNone(window._fade_after)
        self.assertAlmostEqual(
            float(window._top.wm_attributes("-alpha")), overlay.FADE_FROM, places=2
        )
        self.assertEqual(
            str(window._top.wm_attributes("-transparentcolor")), overlay.TRANSPARENT
        )
        if window._fade_after is not None:
            self.ui.root.after_cancel(window._fade_after)
            window._fade_after = None
        window._fade_started = time.perf_counter() - (overlay.FADE_MS + 50) / 1000.0
        window._fade_tick()
        self.assertIsNone(window._fade_after)
        self.assertAlmostEqual(
            float(window._top.wm_attributes("-alpha")), 1.0, places=2
        )

        top = window._top
        self.progress.set(
            phase="polishing",
            job_id=33,
            transcription_s=3.0,
            polishing_s=0.2,
            total_s=3.2,
            can_skip=False,
        )
        self.ui._sync_progress()
        self.ui.root.update_idletasks()
        self.assertIs(window._top, top)
        self.assertEqual(window._view.stage, "polishing")
        self.assertIsNone(window._fade_after)
        self.assertAlmostEqual(
            float(window._top.wm_attributes("-alpha")), 1.0, places=2
        )

    @unittest.skipUnless(sys.platform == "win32", "Windows native window behavior")
    def test_windows_overlay_is_topmost_nonactivating_and_above_taskbar(self):
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        user32.SendMessageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        ]
        user32.SendMessageW.restype = ctypes.c_ssize_t
        self.progress.set(
            phase="polishing",
            job_id=21,
            transcription_s=3.0,
            polishing_s=5.2,
            total_s=8.2,
            can_skip=True,
        )
        foreground_before = user32.GetForegroundWindow()
        self._status()
        self.ui.root.update()
        window = self.ui._overlay
        self.assertTrue(window.visible)
        hwnd = window._guard.wrapper or window._top.winfo_id()
        exstyle = overlay._user32.GetWindowLongPtrW(hwnd, -20) or 0
        self.assertTrue(exstyle & 0x08000000)  # WS_EX_NOACTIVATE
        self.assertTrue(exstyle & 0x00000008)  # WS_EX_TOPMOST
        self.assertTrue(exstyle & 0x00000080)  # WS_EX_TOOLWINDOW
        result = user32.SendMessageW(hwnd, 0x0021, 0, 0)
        self.assertEqual(result, 3)  # MA_NOACTIVATE
        self.assertEqual(user32.GetForegroundWindow(), foreground_before)
        self.assertTrue(window.activate_skip())
        self.ui.root.update()
        self.assertEqual(user32.GetForegroundWindow(), foreground_before)

        left, top, right, bottom = overlay._work_area(window._top)
        x = window._top.winfo_x()
        y = window._top.winfo_y()
        width = window._top.winfo_width()
        height = window._top.winfo_height()
        self.assertLessEqual(abs((x + width / 2) - ((left + right) / 2)), 2)
        self.assertLessEqual(abs(bottom - (y + height) - self.ui.px(14)), 2)
        geometry = window._top.geometry()
        match = re.match(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", geometry)
        self.assertIsNotNone(match, geometry)
        self.assertEqual((int(match.group(1)), int(match.group(2))), (width, height))


if __name__ == "__main__":
    unittest.main()
