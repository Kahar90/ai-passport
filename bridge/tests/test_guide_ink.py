"""Tests for read-only annotated guide cues."""

from __future__ import annotations

import unittest


from bridge import guide_ink
from bridge.guide_ink import GuideInk, guide_frame, layout_guide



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
        for name in ("_text_image", "_badge_image", "_vertical_gradient"):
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
        self.assertTrue(any("caption" in key or "guide-line" in key for key in keys))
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

if __name__ == "__main__":
    unittest.main()
