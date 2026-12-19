import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import companion
from bridge.companion import (
    CompanionVisuals,
    LOOKING_MAX_CHARS,
    _looking_label,
)
from bridge.orb import OrbView


class StubSpotlight:
    def __init__(self):
        self.calls = []
        self.state = "hidden"
        self.prepared = False
        self.closed = False

    def prepare(self):
        self.prepared = True

    def dim(self):
        self.state = "dim"
        self.calls.append(("dim",))

    def light(self, rect):
        self.state = "lit"
        self.calls.append(("light", rect))

    def clear(self):
        self.state = "hidden"
        self.calls.append(("clear",))

    def close(self):
        self.closed = True


class StubOrb:
    def __init__(self):
        self.calls = []
        self.view = OrbView(state="hidden")
        self.prepared = False
        self.closed = False
        self.levels = []
        self.origin = None
        self.origin_error = None

    def prepare(self):
        self.prepared = True

    def show(self, view, work_area):
        self.view = view
        self.calls.append(("show", view, work_area))

    def update(self, view):
        self.view = view
        self.calls.append(("update", view))

    def hide(self):
        self.calls.append(("hide",))

    def hear(self, level):
        self.levels.append(level)
        self.calls.append(("hear", level))

    def wave_origin(self):
        if self.origin_error is not None:
            raise self.origin_error
        return self.origin

    def close(self):
        self.closed = True


class FakeClock:
    def __init__(self):
        self._seq = 0
        self._pending = {}

    def after(self, ms, fn):
        self._seq += 1
        ident = "t%d" % self._seq
        self._pending[ident] = fn
        return ident

    def after_cancel(self, ident):
        self._pending.pop(ident, None)

    def pending(self):
        return len(self._pending)

    def fire(self):
        items = list(self._pending.items())
        self._pending.clear()
        for _ident, fn in items:
            fn()


def build(foreground=None, title=None, work_area=None, allowed=None):
    clock = FakeClock()
    spot = StubSpotlight()
    orb = StubOrb()
    visuals = CompanionVisuals(
        clock,
        1.0,
        spotlight_factory=lambda root: spot,
        orb_factory=lambda root, scale: orb,
        foreground=foreground or (lambda: 100),
        title=title or (lambda hwnd: "Terminal"),
        work_area=work_area or (lambda rect: (0, 0, 1920, 1080)),
        allowed=allowed,
        poll_ms=250,
    )
    return visuals, spot, orb, clock


class PressTests(unittest.TestCase):
    def test_press_without_selection_dims_and_listens(self):
        visuals, spot, orb, clock = build()
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        self.assertEqual(spot.state, "dim")
        self.assertEqual(orb.view.state, "listening")
        self.assertEqual(clock.pending(), 1)

    def test_press_with_selection_lights_union(self):
        visuals, spot, orb, clock = build()
        visuals.handle(
            "press",
            {
                "window": 100,
                "bounds": ((10, 20, 110, 120), (200, 20, 300, 120)),
                "kind": "selection",
            },
        )
        self.assertEqual(spot.state, "lit")
        self.assertEqual(spot.calls[-1], ("light", (10, 20, 300, 120)))
        self.assertEqual(orb.view.state, "listening")

    def test_press_companion_with_empty_bounds_dims_even_with_window(self):
        visuals, spot, orb, clock = build()
        orig = companion.window_rect
        companion.window_rect = lambda hwnd: (5, 6, 200, 300)
        try:
            visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        finally:
            companion.window_rect = orig
        self.assertEqual(spot.state, "dim")

    def test_press_selection_invalid_bounds_dims_without_window_rect(self):
        visuals, spot, orb, clock = build()
        orig = companion.window_rect
        companion.window_rect = lambda hwnd: None
        try:
            visuals.handle(
                "press", {"window": 100, "bounds": ((10, 20, 5, 5),), "kind": "selection"}
            )
        finally:
            companion.window_rect = orig
        self.assertEqual(spot.state, "dim")

    def test_press_selection_without_bounds_lights_window(self):
        visuals, spot, orb, clock = build()
        orig = companion.window_rect
        companion.window_rect = lambda hwnd: (5, 6, 200, 300)
        try:
            visuals.handle("press", {"window": 100, "bounds": (), "kind": "selection"})
        finally:
            companion.window_rect = orig
        self.assertEqual(spot.state, "lit")
        self.assertEqual(spot.calls[-1], ("light", (5, 6, 200, 300)))


class TranscriptTests(unittest.TestCase):
    def test_live_transcript_updates_orb(self):
        visuals, spot, orb, clock = build()
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        visuals.handle("transcript", {"text": "hello there", "live": True})
        self.assertEqual(orb.view.transcript, "hello there")
        self.assertTrue(orb.view.live)
        self.assertEqual(orb.view.state, "listening")

    def test_final_transcript_replaces_live_and_thinks(self):
        visuals, spot, orb, clock = build()
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        visuals.handle("transcript", {"text": "hello there", "live": True})
        visuals.handle("transcript", {"text": "hello there friend", "live": False})
        self.assertEqual(orb.view.transcript, "hello there friend")
        self.assertFalse(orb.view.live)
        self.assertEqual(orb.view.state, "thinking")

    def test_transcript_before_press_ignored(self):
        visuals, spot, orb, clock = build()
        visuals.handle("transcript", {"text": "ignored", "live": True})
        self.assertEqual(orb.view.state, "hidden")


class ScreenTests(unittest.TestCase):
    def test_screen_used_lights_target_and_labels(self):
        visuals, spot, orb, clock = build(title=lambda hwnd: "Notepad")
        orig = companion.window_rect
        companion.window_rect = lambda hwnd: (5, 6, 200, 300)
        try:
            visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        finally:
            companion.window_rect = orig
        visuals.handle("screen", {"used": True})
        self.assertEqual(spot.calls[-1], ("light", (5, 6, 200, 300)))
        self.assertEqual(orb.view.state, "looking")
        self.assertIn("Notepad", orb.view.label)

    def test_screen_not_used_keeps_dim(self):
        visuals, spot, orb, clock = build()
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        visuals.handle("screen", {"used": False})
        self.assertEqual(spot.state, "dim")
        self.assertEqual(orb.view.state, "thinking")

    def test_screen_preserves_transcript(self):
        visuals, spot, orb, clock = build()
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        visuals.handle("transcript", {"text": "what is this", "live": False})
        visuals.handle("screen", {"used": False})
        self.assertEqual(orb.view.transcript, "what is this")


class AnsweredTests(unittest.TestCase):
    def test_answered_answer_hides_orb_keeps_dim(self):
        visuals, spot, orb, clock = build()
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        visuals.handle("answered", {"mode": "answer", "used_screen": False})
        self.assertEqual(orb.calls[-1], ("hide",))
        self.assertEqual(spot.state, "dim")

    def test_answered_replace_clears_at_once(self):
        visuals, spot, orb, clock = build()
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        visuals.handle("answered", {"mode": "edit", "used_screen": False})
        self.assertEqual(spot.state, "hidden")
        self.assertEqual(orb.calls[-1], ("hide",))
        self.assertEqual(clock.pending(), 0)


class EndedTests(unittest.TestCase):
    def test_ended_clears_everything(self):
        visuals, spot, orb, clock = build()
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        visuals.handle("ended", {"reason": "failed"})
        self.assertEqual(spot.state, "hidden")
        self.assertEqual(orb.calls[-1], ("hide",))
        self.assertEqual(clock.pending(), 0)


class ForegroundPollTests(unittest.TestCase):
    def test_poll_clears_when_foreground_changes(self):
        fg = {"hwnd": 100}
        visuals, spot, orb, clock = build(foreground=lambda: fg["hwnd"])
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        self.assertEqual(clock.pending(), 1)
        fg["hwnd"] = 999
        clock.fire()
        self.assertEqual(spot.state, "hidden")
        self.assertEqual(orb.calls[-1], ("hide",))
        self.assertEqual(clock.pending(), 0)

    def test_poll_keeps_running_while_foreground_is_target(self):
        visuals, spot, orb, clock = build(foreground=lambda: 100)
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        clock.fire()
        self.assertEqual(clock.pending(), 1)
        self.assertEqual(spot.state, "dim")

    def test_poll_keeps_running_while_foreground_is_allowed(self):
        fg = {"hwnd": 100}
        visuals, spot, orb, clock = build(
            foreground=lambda: fg["hwnd"], allowed=lambda: (555,)
        )
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        fg["hwnd"] = 555
        clock.fire()
        self.assertEqual(spot.state, "dim")
        self.assertEqual(clock.pending(), 1)

    def test_panel_closed_clears(self):
        visuals, spot, orb, clock = build()
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        visuals.panel_closed()
        self.assertEqual(spot.state, "hidden")
        self.assertEqual(clock.pending(), 0)


class ReplaceClearsTests(unittest.TestCase):
    def test_second_press_replaces_previous(self):
        visuals, spot, orb, clock = build()
        visuals.handle(
            "press",
            {"window": 100, "bounds": ((10, 20, 110, 120),), "kind": "selection"},
        )
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        self.assertEqual(spot.state, "dim")
        self.assertEqual(clock.pending(), 1)


class LabelTests(unittest.TestCase):
    def test_label_empty(self):
        self.assertEqual(_looking_label(""), "Looking at your screen\u2026")

    def test_label_truncates(self):
        long = "A" * (LOOKING_MAX_CHARS + 10)
        label = _looking_label(long)
        self.assertTrue(label.startswith("Looking at "))
        self.assertTrue(label.endswith("\u2026"))
        self.assertLessEqual(len(label), len("Looking at ") + LOOKING_MAX_CHARS + 1)

    def test_label_collapses_whitespace(self):
        self.assertEqual(_looking_label("  My   Doc "), "Looking at My Doc\u2026")


class LevelTests(unittest.TestCase):
    def test_level_while_shown_reaches_orb(self):
        visuals, spot, orb, clock = build()
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        visuals.handle("level", {"level": 0.75})
        self.assertEqual(orb.levels, [0.75])

    def test_level_before_press_ignored(self):
        visuals, spot, orb, clock = build()
        visuals.handle("level", {"level": 0.5})
        self.assertEqual(orb.levels, [])

    def test_level_after_ended_ignored(self):
        visuals, spot, orb, clock = build()
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        visuals.handle("ended", {"reason": "failed"})
        visuals.handle("level", {"level": 0.5})
        self.assertEqual(orb.levels, [])

    def test_level_after_panel_closed_ignored(self):
        visuals, spot, orb, clock = build()
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        visuals.panel_closed()
        visuals.handle("level", {"level": 0.5})
        self.assertEqual(orb.levels, [])

    def test_invalid_level_ignored(self):
        visuals, spot, orb, clock = build()
        visuals.handle("press", {"window": 100, "bounds": (), "kind": "companion"})
        for data in ({}, {"level": None}, {"level": "loud"}, {"level": True}):
            visuals.handle("level", data)
        self.assertEqual(orb.levels, [])

    def test_wave_origin_passes_through(self):
        visuals, spot, orb, clock = build()
        origin = object()
        orb.origin = origin
        self.assertIs(visuals.wave_origin(), origin)

    def test_wave_origin_none_when_orb_raises(self):
        visuals, spot, orb, clock = build()
        orb.origin_error = RuntimeError("hidden")
        self.assertIsNone(visuals.wave_origin())

    def test_wave_origin_none_without_method(self):
        clock = FakeClock()
        spot = StubSpotlight()
        visuals = CompanionVisuals(
            clock,
            1.0,
            spotlight_factory=lambda root: spot,
            orb_factory=lambda root, scale: object(),
            foreground=lambda: 100,
            title=lambda hwnd: "Terminal",
            work_area=lambda rect: (0, 0, 1920, 1080),
        )
        self.assertIsNone(visuals.wave_origin())


class PrepareCloseTests(unittest.TestCase):
    def test_prepare_prepares_both(self):
        visuals, spot, orb, clock = build()
        visuals.prepare()
        self.assertTrue(spot.prepared)
        self.assertTrue(orb.prepared)

    def test_close_closes_both(self):
        visuals, spot, orb, clock = build()
        visuals.close()
        self.assertTrue(spot.closed)
        self.assertTrue(orb.closed)


if __name__ == "__main__":
    unittest.main()
