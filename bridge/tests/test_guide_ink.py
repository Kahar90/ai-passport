"""Tests for read-only annotated guide cues."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

from PIL import Image

from bridge import guide_ink
from bridge.guide_ink import GuideInk, guide_frame, layout_guide

ROOT = Path(__file__).resolve().parents[2]


def intersects(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def inside(inner, outer):
    return (
        outer[0] <= inner[0]
        and outer[1] <= inner[1]
        and inner[2] <= outer[2]
        and inner[3] <= outer[3]
    )


class FakeWindow:
    def __init__(self, root, scale=1.0, on_pointer=None, clock=None):
        self.root = root
        self.scale = scale
        self.on_pointer = on_pointer
        self.clock = clock
        self.plates = ()
        self.elements = ()
        self.present_calls = 0
        self.dismiss_calls = 0
        self.close_calls = 0
        self.visible = False

    def present(self, plates, elements, starts=None):
        self.plates = tuple(plates)
        self.elements = tuple(elements)
        self.present_calls += 1
        self.visible = True

    def dismiss(self):
        self.dismiss_calls += 1
        self.visible = False

    def close(self):
        self.close_calls += 1
        self.visible = False


class LayoutTests(unittest.TestCase):
    def test_caption_stays_in_work_and_avoids_target_at_every_corner(self):
        work = (-1920, -240, 0, 840)
        left, top, right, bottom = work
        targets = (
            (left, top, left + 120, top + 40),
            (right - 120, top, right, top + 40),
            (left, bottom - 40, left + 120, bottom),
            (right - 120, bottom - 40, right, bottom),
            (left + 600, top + 400, left + 760, top + 444),
        )
        for scale in (1.0, 1.5, 2.0):
            for style in ("ring", "underline", "arrow"):
                for target in targets:
                    layout = layout_guide(
                        target,
                        "Select the text, then hold the button and ask.",
                        work,
                        style=style,
                        step=2,
                        scale=scale,
                    )
                    self.assertTrue(
                        inside(layout.caption_rect, work),
                        (scale, style, target, layout.caption_rect),
                    )
                    self.assertFalse(
                        intersects(layout.caption_rect, target),
                        (scale, style, target, layout.caption_rect),
                    )
                    self.assertNotEqual(layout.caption_rect[2] - layout.caption_rect[0], 0)
                    self.assertNotEqual(layout.caption_rect[3] - layout.caption_rect[1], 0)

    def test_scale_grows_caption_and_keeps_placement_valid(self):
        work = (100, 80, 2020, 1160)
        target = (900, 500, 1120, 560)
        small = layout_guide(target, "Open Dictation settings.", work, scale=1.0)
        large = layout_guide(target, "Open Dictation settings.", work, scale=2.0)
        small_area = (small.caption_rect[2] - small.caption_rect[0]) * (
            small.caption_rect[3] - small.caption_rect[1]
        )
        large_area = (large.caption_rect[2] - large.caption_rect[0]) * (
            large.caption_rect[3] - large.caption_rect[1]
        )
        self.assertGreater(large_area, small_area * 2)
        self.assertFalse(intersects(large.caption_rect, target))
        self.assertTrue(inside(large.caption_rect, work))
        self.assertGreater(large.caption_font_px, small.caption_font_px)

    def test_layout_falls_back_gracefully_when_target_fills_work(self):
        work = (0, 0, 640, 360)
        layout = layout_guide(work, "Look here.", work, style="ring", scale=1.0)
        self.assertTrue(inside(layout.caption_rect, work))

    def test_invalid_style_or_rect_is_rejected(self):
        with self.assertRaises(ValueError):
            layout_guide((0, 0, 100, 40), "Hi", (0, 0, 800, 600), style="spotlight")
        with self.assertRaises(ValueError):
            layout_guide((100, 40, 0, 0), "Hi", (0, 0, 800, 600))
        with self.assertRaises(ValueError):
            layout_guide((0, 0, 100, 40), "Hi", (0, 0, 0, 600))

    def test_positive_step_shows_number_and_non_positive_hides_it(self):
        work = (0, 0, 1280, 800)
        target = (520, 360, 760, 420)
        zero = layout_guide(target, "Click Save.", work, step=0)
        negative = layout_guide(target, "Click Save.", work, step=-3)
        first = layout_guide(target, "Click Save.", work, step=1)
        twelfth = layout_guide(target, "Click Save.", work, step=12)
        self.assertEqual(zero.badge_text, "")
        self.assertEqual(negative.badge_text, "")
        self.assertEqual(first.badge_text, "1")
        self.assertEqual(twelfth.badge_text, "12")
        self.assertEqual(zero.step, 0)
        self.assertEqual(negative.step, 0)

    def test_pointer_points_near_target_and_starts_clear_of_caption(self):
        work = (0, 0, 1600, 900)
        target = (700, 380, 940, 440)
        for style in ("ring", "underline", "arrow"):
            layout = layout_guide(target, "Press Save to keep your changes.", work, style=style)
            cx, cy = layout.pointer_click
            self.assertGreaterEqual(cx, target[0] - 8)
            self.assertLessEqual(cx, target[2] + 8)
            self.assertGreaterEqual(cy, target[1] - 8)
            self.assertLessEqual(cy, target[3] + 8)
            self.assertGreaterEqual(layout.pointer_rect[0], work[0] - 1)
            self.assertGreaterEqual(layout.pointer_rect[1], work[1] - 1)
            self.assertLessEqual(layout.pointer_rect[2], work[2] + 1)
            self.assertLessEqual(layout.pointer_rect[3], work[3] + 1)
            self.assertNotEqual(layout.pointer_start, layout.pointer_click)
            start_point = (round(layout.pointer_start[0]), round(layout.pointer_start[1]))
            self.assertFalse(
                layout.caption_rect[0] <= start_point[0] < layout.caption_rect[2]
                and layout.caption_rect[1] <= start_point[1] < layout.caption_rect[3],
                (style, layout.pointer_start, layout.caption_rect),
            )

    def test_pointer_tip_sits_lower_right_and_cursor_clears_caption(self):
        work, target = (0, 0, 900, 600), (320, 210, 460, 250)
        for scale in (1.0, 1.5, 2.0):
            for style in ("ring", "underline", "arrow"):
                layout = layout_guide(
                    target, "Click Save, then continue with the next step.",
                    work, style=style, scale=scale,
                )
                cx, cy = layout.pointer_click
                self.assertTrue(target[0] <= cx <= target[2])
                self.assertTrue(target[1] <= cy <= target[3])
                self.assertGreaterEqual(cx, target[2] - 10 * scale)
                self.assertGreaterEqual(cy, target[3] - 10 * scale)
                for tip in (layout.pointer_start, layout.pointer_click):
                    xs = [tip[0] + px * 1.05 * scale for px, _ in guide_ink.CURSOR_SHAPE]
                    ys = [tip[1] + py * 1.05 * scale for _, py in guide_ink.CURSOR_SHAPE]
                    self.assertFalse(
                        intersects((min(xs), min(ys), max(xs), max(ys)), layout.caption_rect)
                    )

    def test_frame_bounds_are_tight_not_full_screen(self):
        work = (0, 0, 1920, 1080)
        target = (860, 520, 1040, 580)
        for style in ("ring", "underline", "arrow"):
            layout = layout_guide(target, "Click Save to keep your changes.", work, style=style)
            image, left, top = guide_frame(layout, 2.0, motion=True)
            self.assertLess(image.width, 760)
            self.assertLess(image.height, 320)
            self.assertLess(image.width * image.height, work[2] * work[3] * 0.12)
            self.assertTrue(inside((left, top, left + image.width, top + image.height), work))


class RenderTests(unittest.TestCase):
    def test_same_step_renders_identically_after_different_step_at_same_dpi(self):
        work = (0, 0, 1280, 800)
        target = (500, 300, 760, 360)
        caption = "Click Save to keep your changes."
        for name in ("_text_image", "_badge_image", "_accent_image", "_vertical_gradient"):
            cached = getattr(guide_ink, name, None)
            clear = getattr(cached, "cache_clear", None)
            if callable(clear):
                clear()
        first_layout = layout_guide(
            target, caption, work, style="ring", step=2, scale=1.0
        )
        other_layout = layout_guide(
            target, caption, work, style="ring", step=8, scale=1.0
        )
        self.assertEqual(first_layout.caption_rect, other_layout.caption_rect)
        first = guide_frame(first_layout, 2.0, motion=False)
        other = guide_frame(other_layout, 2.0, motion=False)
        again = guide_frame(first_layout, 2.0, motion=False)
        self.assertEqual(first[1:], again[1:])
        self.assertEqual(first[0].tobytes(), again[0].tobytes())
        self.assertNotEqual(first[0].tobytes(), other[0].tobytes())

    def test_animation_is_deterministic_and_rests_static(self):
        work = (0, 0, 1280, 800)
        target = (500, 300, 760, 360)
        for style in ("ring", "underline", "arrow"):
            layout = layout_guide(target, "Click Save to keep your changes.", work, style=style, step=1)
            first = guide_frame(layout, 0.22, motion=True)
            again = guide_frame(layout, 0.22, motion=True)
            self.assertEqual(first[1:], again[1:])
            self.assertEqual(first[0].tobytes(), again[0].tobytes())

            start = guide_frame(layout, 0.02, motion=True)
            middle = guide_frame(layout, 0.34, motion=True)
            settled = guide_frame(layout, 1.2, motion=True)
            later = guide_frame(layout, 3.0, motion=True)
            self.assertNotEqual(start[0].tobytes(), middle[0].tobytes())
            self.assertNotEqual(middle[0].tobytes(), settled[0].tobytes())
            self.assertEqual(settled[1:], later[1:])
            self.assertEqual(settled[0].tobytes(), later[0].tobytes())

            still = guide_frame(layout, 0.02, motion=False)
            self.assertEqual(still[1:], settled[1:])
            self.assertEqual(still[0].tobytes(), settled[0].tobytes())

    def test_rendered_caption_is_dark_with_crisp_bright_text_and_accent(self):
        work = (0, 0, 1280, 800)
        target = (480, 300, 780, 360)
        layout = layout_guide(
            target,
            "Hold the button and ask your question.",
            work,
            style="ring",
            step=1,
            scale=1.0,
        )
        image, left, top = guide_frame(layout, 2.0, motion=True)
        cap = layout.caption_rect
        crop = image.crop((cap[0] - left, cap[1] - top, cap[2] - left, cap[3] - top))
        raw = crop.tobytes()
        pixels = [tuple(raw[i : i + 4]) for i in range(0, len(raw), 4)]
        opaque = [p for p in pixels if p[3] > 200]
        self.assertTrue(opaque)
        dark = sum(1 for r, g, b, a in opaque if r < 80 and g < 80 and b < 90)
        bright = sum(1 for r, g, b, a in opaque if r > 180 and g > 180 and b > 180)
        accent = sum(1 for r, g, b, a in opaque if b > 170 and b > r + 25)
        self.assertGreater(dark / len(opaque), 0.35)
        self.assertGreater(bright, 20)
        self.assertGreater(accent, 20)

    def test_render_guide_cli_writes_deterministic_sheet(self):
        suffix = f"{os.getpid()}"
        out_a = ROOT / f".render-guide-test-{suffix}-a.png"
        out_b = ROOT / f".render-guide-test-{suffix}-b.png"
        try:
            for out in (out_a, out_b):
                result = subprocess.run(
                    [sys.executable, "-m", "checks.render_guide", str(out)],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(out.is_file())
            self.assertEqual(out_a.read_bytes(), out_b.read_bytes())
            image = Image.open(out_a)
            self.assertGreater(image.width, 1200)
            self.assertGreater(image.height, 600)
            extrema = image.convert("RGB").getextrema()
            self.assertTrue(any(high - low > 40 for low, high in extrema))
        finally:
            out_a.unlink(missing_ok=True)
            out_b.unlink(missing_ok=True)


class LifecycleTests(unittest.TestCase):
    def test_show_clear_close_on_passive_window(self):
        created = []

        class RecordingWindow(FakeWindow):
            def __init__(self, root, scale=1.0, on_pointer=None, clock=None):
                super().__init__(root, scale, on_pointer, clock)
                created.append(self)

        guide = GuideInk(
            None,
            1.25,
            window_factory=RecordingWindow,
            clock=lambda: 0.0,
            reduced=lambda: False,
        )
        self.assertEqual(len(created), 1)
        window = created[0]
        self.assertIsNone(window.on_pointer)
        self.assertEqual(window.scale, 1.25)

        target = (400, 300, 620, 350)
        work = (-1920, 0, 0, 1080)
        guide.show(target, "Click Save.", work, style="ring", step=1)
        self.assertEqual(window.present_calls, 1)
        self.assertTrue(guide.visible)
        self.assertEqual(guide.layout.caption_rect, layout_guide(
            target, "Click Save.", work, style="ring", step=1, scale=1.25
        ).caption_rect)
        keys = {str(element.key) for element in window.elements}
        self.assertTrue(any("caption" in key or "accent" in key for key in keys))
        self.assertTrue(any("cue" in key for key in keys))
        self.assertTrue(any("pointer" in key for key in keys))

        guide.clear()
        self.assertEqual(window.dismiss_calls, 1)
        self.assertFalse(guide.visible)
        guide.clear()
        self.assertEqual(window.dismiss_calls, 1)

        guide.show(target, "Click Save.", work, style="underline", step=2)
        self.assertEqual(window.present_calls, 2)
        self.assertTrue(guide.visible)

        guide.close()
        self.assertEqual(window.close_calls, 1)
        self.assertFalse(guide.visible)
        guide.clear()
        guide.close()
        guide.show(target, "Ignored after close.", work, style="arrow")
        self.assertEqual(window.present_calls, 2)
        self.assertEqual(window.dismiss_calls, 1)
        self.assertEqual(window.close_calls, 1)

    def test_default_factory_is_scene_window_with_no_pointer_callback(self):
        created = []
        original = guide_ink.SceneWindow
        guide_ink.SceneWindow = lambda root, scale, on_pointer, clock: (
            created.append((root, scale, on_pointer, clock)) or FakeWindow(root, scale, on_pointer, clock)
        )
        try:
            guide = GuideInk(None, 1.5, clock=lambda: 0.0, reduced=lambda: False)
        finally:
            guide_ink.SceneWindow = original
        self.assertEqual(len(created), 1)
        root, scale, on_pointer, _clock = created[0]
        self.assertIsNone(root)
        self.assertEqual(scale, 1.5)
        self.assertIsNone(on_pointer)
        guide.close()

    def test_reduced_motion_makes_cue_and_pointer_still(self):
        created = []

        class Capture(FakeWindow):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)

        guide = GuideInk(
            None,
            1.0,
            window_factory=Capture,
            clock=lambda: 0.0,
            reduced=lambda: True,
        )
        guide.show((500, 300, 700, 350), "Click Save.", (0, 0, 1280, 800), style="ring", step=1)
        window = created[0]
        animated = [e for e in window.elements if callable(e.picture)]
        self.assertGreaterEqual(len(animated), 2)
        for element in animated:
            age_zero = element.picture(0.0)
            age_later = element.picture(1.2)
            self.assertEqual(age_zero.tobytes(), age_later.tobytes())
        guide.close()

    def test_show_updates_in_place_without_creating_new_windows(self):
        created = []

        class Capture(FakeWindow):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)

        guide = GuideInk(None, 1.0, window_factory=Capture, clock=lambda: 0.0, reduced=lambda: False)
        work = (0, 0, 1280, 800)
        guide.show((100, 100, 260, 150), "First clue.", work, style="ring", step=1)
        first = set(id(e) for e in created[0].elements)
        guide.show((800, 500, 980, 560), "Second clue.", work, style="arrow", step=2)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].present_calls, 2)
        self.assertNotEqual(first, set(id(e) for e in created[0].elements))
        guide.close()


if __name__ == "__main__":
    unittest.main()
