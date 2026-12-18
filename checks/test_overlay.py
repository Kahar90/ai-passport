"""Focused tests for the A2 dictation pill, home breakdown, and UI timers."""

from __future__ import annotations

import ctypes
import re
import sys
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
        self.assertEqual(home.title.cget("text"), "Connected")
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
