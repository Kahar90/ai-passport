import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge.spotlight import (
    Spotlight,
    clip,
    covers_monitor,
    hole_for,
    ring_inner_rect,
    ring_rect,
    union_rect,
)


LEFT = (-1920, 0, 0, 1080)
PRIMARY = (0, 0, 1920, 1080)


class SpotlightGeometryTests(unittest.TestCase):
    def test_clip_inside_one_monitor(self):
        self.assertEqual(clip((10, 20, 110, 120), PRIMARY), (10, 20, 110, 120))

    def test_clip_across_two_monitors(self):
        rect = (-100, 50, 100, 150)
        self.assertEqual(clip(rect, LEFT), (-100, 50, 0, 150))
        self.assertEqual(clip(rect, PRIMARY), (0, 50, 100, 150))

    def test_clip_off_every_monitor(self):
        self.assertIsNone(clip((3000, 3000, 3100, 3100), PRIMARY))
        self.assertIsNone(clip((0, 0, 0, 100), PRIMARY))
        self.assertIsNone(clip((100, 100, 50, 50), PRIMARY))
        self.assertIsNone(clip(None, PRIMARY))

    def test_hole_for_inside_monitor(self):
        self.assertEqual(hole_for((-1910, 30, -100, 200), LEFT), (10, 30, 1820, 200))
        self.assertEqual(hole_for((10, 20, 110, 120), PRIMARY), (10, 20, 110, 120))

    def test_hole_for_across_two_monitors(self):
        rect = (-100, 50, 100, 150)
        self.assertEqual(hole_for(rect, LEFT), (1820, 50, 1920, 150))
        self.assertEqual(hole_for(rect, PRIMARY), (0, 50, 100, 150))

    def test_hole_for_off_every_monitor(self):
        self.assertIsNone(hole_for((3000, 3000, 3100, 3100), LEFT))
        self.assertIsNone(hole_for((3000, 3000, 3100, 3100), PRIMARY))

    def test_covers_monitor(self):
        self.assertTrue(covers_monitor(PRIMARY, PRIMARY))
        self.assertTrue(covers_monitor((-5, -5, 1925, 1085), PRIMARY))
        self.assertTrue(covers_monitor((1, 1, 1919, 1079), PRIMARY))
        self.assertFalse(covers_monitor((1, 1, 1919, 1079), PRIMARY, slack=0))
        self.assertFalse(covers_monitor((10, 10, 100, 100), PRIMARY))
        self.assertFalse(covers_monitor(None, PRIMARY))

    def test_ring_rect_inside_one_monitor(self):
        rect = (100, 100, 300, 200)
        self.assertEqual(ring_rect(rect, [LEFT, PRIMARY]), (97, 97, 303, 203))

    def test_ring_rect_across_two_monitors(self):
        rect = (-100, 100, 100, 200)
        self.assertEqual(ring_rect(rect, [LEFT, PRIMARY]), (-103, 97, 103, 203))

    def test_ring_rect_off_every_monitor(self):
        rect = (3000, 3000, 3100, 3100)
        self.assertEqual(ring_rect(rect, [LEFT, PRIMARY]), (2997, 2997, 3103, 3103))

    def test_ring_rect_maximized_window(self):
        self.assertEqual(ring_rect(PRIMARY, [LEFT, PRIMARY]), PRIMARY)
        self.assertEqual(ring_rect(LEFT, [LEFT, PRIMARY]), LEFT)

    def test_ring_rect_clamps_only_sides_on_monitor_edge(self):
        self.assertEqual(ring_rect((0, 100, 500, 400), [PRIMARY]), (0, 97, 503, 403))

    def test_union_rect_three_line_boxes(self):
        lines = [(10, 10, 100, 30), (12, 35, 120, 55), (5, 60, 80, 80)]
        self.assertEqual(union_rect(lines), (5, 10, 120, 80))

    def test_union_rect_empty_list(self):
        self.assertIsNone(union_rect([]))

    def test_union_rect_ignores_invalid_boxes(self):
        self.assertIsNone(union_rect([(0, 0, 0, 10), (10, 10, 5, 20)]))
        self.assertEqual(union_rect([None, (1, 2, 3, 4)]), (1, 2, 3, 4))

    def test_ring_inner_rect_inside_one_monitor(self):
        rect = (100, 100, 300, 200)
        self.assertEqual(ring_inner_rect(rect, [LEFT, PRIMARY]), rect)

    def test_ring_inner_rect_insets_on_monitor_edge(self):
        self.assertEqual(
            ring_inner_rect((0, 100, 500, 400), [PRIMARY]), (3, 100, 500, 400)
        )

    def test_ring_inner_rect_maximized_window(self):
        self.assertEqual(
            ring_inner_rect(PRIMARY, [LEFT, PRIMARY]), (3, 3, 1917, 1077)
        )

    def test_ring_inner_rect_off_every_monitor(self):
        rect = (3000, 3000, 3100, 3100)
        self.assertEqual(ring_inner_rect(rect, [LEFT, PRIMARY]), rect)


class _StubWindow:
    def __init__(self, root, rect, color):
        self.rect = rect
        self.shown = False
        self.alpha = None
        self.region = "unset"
        self.destroyed = False

    def set_region(self, hole):
        self.region = hole

    def set_ring_region(self, outer, inner):
        self.region = (outer, inner)

    def set_alpha(self, alpha):
        self.alpha = alpha

    def show(self):
        self.shown = True

    def hide(self):
        self.shown = False

    def destroy(self):
        self.destroyed = True


class SpotlightStateTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk

        import bridge.spotlight as spotlight_mod

        self.spotlight_mod = spotlight_mod
        self._orig_window = spotlight_mod._SpotWindow
        spotlight_mod._SpotWindow = _StubWindow
        self._orig_monotonic = spotlight_mod.time.monotonic
        self.addCleanup(
            setattr, spotlight_mod.time, "monotonic", self._orig_monotonic
        )
        self._now = 100.0
        spotlight_mod.time.monotonic = lambda: self._now
        self.root = tk.Tk()
        self.root.withdraw()
        self.monitors = [LEFT, PRIMARY]

    def tearDown(self):
        self.spotlight_mod._SpotWindow = self._orig_window
        try:
            self.root.destroy()
        except Exception:
            pass

    def _make(self, monitors=None):
        return Spotlight(self.root, monitors=lambda: list(monitors or self.monitors))

    def test_initial_state_hidden(self):
        spot = self._make()
        self.assertEqual(spot.state, "hidden")

    def test_dim_sets_state(self):
        spot = self._make()
        spot.dim()
        self.assertEqual(spot.state, "dim")
        self.assertEqual(len(spot._dims), 2)
        self.assertTrue(all(w.shown for w in spot._dims))

    def test_light_sets_state(self):
        spot = self._make()
        spot.light((100, 100, 300, 200))
        self.assertEqual(spot.state, "lit")
        self.assertIsNotNone(spot._ring)
        self.assertTrue(spot._ring.shown)
        self.assertEqual(spot._ring.alpha, 0.0)
        spot._cancel_fade()
        spot._fade_start = self.spotlight_mod.time.monotonic() - 1.0
        spot._fade_step()
        self.assertEqual(spot._ring.alpha, 1.0)

    def test_ring_region_uses_inset_inner(self):
        spot = self._make()
        spot.light(PRIMARY)
        self.assertIsNotNone(spot._ring)
        outer, inner = spot._ring.region
        self.assertEqual(outer, PRIMARY)
        self.assertEqual(inner, (3, 3, 1917, 1077))

    def test_light_off_every_monitor_still_lit(self):
        spot = self._make()
        spot.light((3000, 3000, 3100, 3100))
        self.assertEqual(spot.state, "lit")
        self.assertIsNotNone(spot._ring)
        self.assertFalse(spot._ring.shown)

    def test_clear_returns_to_hidden(self):
        spot = self._make()
        spot.dim()
        spot.clear()
        self.assertEqual(spot.state, "hidden")

    def test_close_twice_is_safe(self):
        spot = self._make()
        spot.dim()
        spot.close()
        spot.close()
        self.assertEqual(spot.state, "hidden")

    def test_calls_after_close_are_noops(self):
        spot = self._make()
        spot.close()
        spot.dim()
        spot.light((100, 100, 300, 200))
        spot.clear()
        spot.prepare()
        spot.close()
        self.assertEqual(spot.state, "hidden")

    def test_prepare_builds_windows_without_showing(self):
        spot = self._make()
        spot.prepare()
        self.assertEqual(spot.state, "hidden")
        self.assertEqual(len(spot._dims), 2)
        self.assertIsNotNone(spot._ring)
        self.assertTrue(all(not w.shown for w in spot._dims))
        self.assertFalse(spot._ring.shown)

    def test_prepare_is_idempotent(self):
        spot = self._make()
        spot.prepare()
        first = list(spot._dims)
        spot.prepare()
        self.assertEqual([id(w) for w in spot._dims], [id(w) for w in first])
        self.assertTrue(all(not w.destroyed for w in first))

    def test_dim_after_prepare_reuses_windows(self):
        spot = self._make()
        spot.prepare()
        first = list(spot._dims)
        spot.dim()
        self.assertEqual([id(w) for w in spot._dims], [id(w) for w in first])
        self.assertTrue(all(not w.destroyed for w in first))
        self.assertTrue(all(w.shown for w in spot._dims))

    def test_rebuilds_when_monitors_change(self):
        spot = self._make()
        spot.dim()
        first = list(spot._dims)
        spot._monitors_fn = lambda: [PRIMARY]
        spot.dim()
        self.assertEqual(len(spot._dims), 1)
        self.assertTrue(all(w.destroyed for w in first))


class _FakeRoot:
    def __init__(self):
        self.seq = 0
        self.pending = {}

    def after(self, delay, work):
        self.seq += 1
        ident = "after%d" % self.seq
        self.pending[ident] = work
        return ident

    def after_cancel(self, ident):
        self.pending.pop(ident, None)

    def drain(self):
        """Run what is due now. A fade that is not over schedules itself again."""
        due, self.pending = self.pending, {}
        for work in due.values():
            work()


class SpotlightFadeTests(unittest.TestCase):
    def setUp(self):
        import bridge.spotlight as spotlight_mod

        self.spotlight_mod = spotlight_mod
        self._orig_window = spotlight_mod._SpotWindow
        spotlight_mod._SpotWindow = _StubWindow
        self.root = _FakeRoot()
        self.now = {"t": 100.0}
        self._orig_monotonic = spotlight_mod.time.monotonic
        spotlight_mod.time.monotonic = lambda: self.now["t"]

    def tearDown(self):
        self.spotlight_mod.time.monotonic = self._orig_monotonic
        self.spotlight_mod._SpotWindow = self._orig_window

    def _make(self, monitors=None):
        return Spotlight(
            self.root,
            monitors=lambda: list(monitors or [LEFT, PRIMARY]),
        )

    def test_ring_fades_in_with_dim_from_zero(self):
        spot = self._make()
        spot.light((100, 100, 300, 200))
        self.assertAlmostEqual(spot._dims[0].alpha, 0.0)
        self.now["t"] += 0.07
        self.root.drain()
        mid_dim = spot._dims[0].alpha
        mid_ring = spot._ring.alpha
        self.assertGreater(mid_dim, 0.0)
        self.assertLess(mid_dim, self.spotlight_mod._DIM_ALPHA)
        self.assertGreater(mid_ring, 0.0)
        self.assertLess(mid_ring, 1.0)
        self.assertAlmostEqual(
            mid_ring / 1.0, mid_dim / self.spotlight_mod._DIM_ALPHA, places=6
        )
        self.now["t"] += 0.2
        self.root.drain()
        self.assertAlmostEqual(spot._dims[0].alpha, self.spotlight_mod._DIM_ALPHA)
        self.assertAlmostEqual(spot._ring.alpha, 1.0)

    def test_light_after_dim_at_full_strength_fades_only_ring(self):
        spot = self._make()
        spot.dim()
        self.now["t"] += 1.0
        self.root.drain()
        self.assertEqual(self.root.pending, {})
        spot.light((100, 100, 300, 200))
        self.assertEqual(spot._ring.alpha, 0.0)
        self.assertAlmostEqual(spot._dims[0].alpha, self.spotlight_mod._DIM_ALPHA)
        self.assertEqual(len(self.root.pending), 1)
        self.now["t"] += 0.07
        self.root.drain()
        self.assertGreater(spot._ring.alpha, 0.0)
        self.assertLess(spot._ring.alpha, 1.0)
        self.assertAlmostEqual(spot._dims[0].alpha, self.spotlight_mod._DIM_ALPHA)
        self.now["t"] += 0.2
        self.root.drain()
        self.assertEqual(spot._ring.alpha, 1.0)
        self.assertAlmostEqual(spot._dims[0].alpha, self.spotlight_mod._DIM_ALPHA)

    def test_clear_fades_the_ring_out_with_the_dim(self):
        spot = self._make()
        spot.light((100, 100, 300, 200))
        self.now["t"] += 1.0
        self.root.drain()
        spot.clear()
        self.now["t"] += 0.07
        self.root.drain()
        self.assertTrue(0.0 < spot._ring.alpha < 1.0)
        self.now["t"] += 1.0
        self.root.drain()
        self.assertFalse(spot._ring.shown)

    def test_light_off_every_monitor_does_not_fade_ring(self):
        spot = self._make()
        spot.light((3000, 3000, 3100, 3100))
        self.assertFalse(spot._ring.shown)
        self.now["t"] += 1.0
        self.root.drain()
        self.assertFalse(spot._ring.shown)
        self.assertAlmostEqual(spot._dims[0].alpha, self.spotlight_mod._DIM_ALPHA)

    def test_dim_after_ring_fade_hides_ring_and_stops(self):
        spot = self._make()
        spot.light((100, 100, 300, 200))
        self.now["t"] += 1.0
        self.root.drain()
        self.assertEqual(spot._ring.alpha, 1.0)
        spot.dim()
        self.assertFalse(spot._ring.shown)
        self.now["t"] += 1.0
        self.root.drain()
        self.assertEqual(self.root.pending, {})
        self.assertFalse(spot._ring.shown)


if __name__ == "__main__":
    unittest.main()
