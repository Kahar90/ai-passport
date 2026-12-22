import io
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import unittest
from unittest.mock import patch

from PIL import Image

from bridge.ask import AskImage, MAX_IMAGE_BYTES
from bridge.snip import (
    MAX_AREA_BYTES,
    MAX_AREA_EDGE,
    DIM_FACTOR,
    _DIM_LUT,
    SnipOverlay,
    clamp_rect,
    encode_area,
    normalize_drag,
)


class NormalizeDragTests(unittest.TestCase):
    def test_all_drag_directions(self):
        self.assertEqual(normalize_drag((10, 20), (40, 70)), (10, 20, 30, 50))
        self.assertEqual(normalize_drag((40, 70), (10, 20)), (10, 20, 30, 50))
        self.assertEqual(normalize_drag((10, 70), (40, 20)), (10, 20, 30, 50))
        self.assertEqual(normalize_drag((40, 20), (10, 70)), (10, 20, 30, 50))

    def test_zero_and_negative_coordinates(self):
        self.assertEqual(normalize_drag((5, 5), (5, 5)), (5, 5, 0, 0))
        self.assertEqual(
            normalize_drag((-20, -10), (-5, -30)),
            (-20, -30, 15, 20),
        )

    def test_invalid_point_raises(self):
        with self.assertRaises((TypeError, IndexError, ValueError)):
            normalize_drag((1,), (2, 3))
        with self.assertRaises((TypeError, ValueError)):
            normalize_drag(("x", 1), (2, 3))


class ClampRectTests(unittest.TestCase):
    def test_inside_rect_is_unchanged(self):
        self.assertEqual(
            clamp_rect((10, 20, 30, 40), (0, 0, 100, 100)),
            (10, 20, 30, 40),
        )

    def test_overhang_is_trimmed(self):
        self.assertEqual(
            clamp_rect((-20, -10, 100, 100), (0, 0, 100, 100)),
            (0, 0, 80, 90),
        )
        self.assertEqual(
            clamp_rect((50, 60, 100, 100), (0, 0, 100, 100)),
            (50, 60, 50, 40),
        )

    def test_outside_rect_becomes_empty_at_edge(self):
        self.assertEqual(
            clamp_rect((200, 200, 20, 20), (0, 0, 100, 100)),
            (100, 100, 0, 0),
        )
        self.assertEqual(
            clamp_rect((-50, -50, 20, 20), (0, 0, 100, 100)),
            (0, 0, 0, 0),
        )

    def test_negative_virtual_screen_origin(self):
        self.assertEqual(
            clamp_rect((-1950, -10, 100, 100), (-1920, 0, 1920, 1080)),
            (-1920, 0, 70, 90),
        )

    def test_negative_size_is_empty(self):
        self.assertEqual(
            clamp_rect((10, 10, -5, -5), (0, 0, 100, 100)),
            (10, 10, 0, 0),
        )


class EncodeAreaTests(unittest.TestCase):
    def _open(self, image):
        return Image.open(io.BytesIO(image.data))

    def test_small_image_keeps_size_and_jpeg_mime(self):
        source = Image.new("RGB", (120, 80), (30, 90, 160))
        encoded = encode_area(source)
        self.assertIsInstance(encoded, AskImage)
        self.assertEqual(encoded.mime, "image/jpeg")
        self.assertTrue(encoded.data.startswith(b"\xff\xd8"))
        self.assertLessEqual(len(encoded.data), MAX_IMAGE_BYTES)
        with self._open(encoded) as decoded:
            self.assertEqual(decoded.format, "JPEG")
            self.assertEqual(decoded.size, (120, 80))

    def test_large_wide_image_downscales_long_edge(self):
        source = Image.new("RGB", (3200, 1600), (200, 40, 60))
        encoded = encode_area(source)
        with self._open(encoded) as decoded:
            self.assertEqual(decoded.size, (MAX_AREA_EDGE, MAX_AREA_EDGE // 2))
            self.assertEqual(max(decoded.size), MAX_AREA_EDGE)

    def test_large_tall_image_downscales_long_edge(self):
        source = Image.new("RGB", (1000, 4000), (60, 180, 120))
        encoded = encode_area(source)
        with self._open(encoded) as decoded:
            self.assertEqual(decoded.size, (392, MAX_AREA_EDGE))
            self.assertEqual(max(decoded.size), MAX_AREA_EDGE)

    def test_rgba_and_tiny_images_are_encoded(self):
        source = Image.new("RGBA", (1, 1), (255, 0, 0, 128))
        encoded = encode_area(source)
        with self._open(encoded) as decoded:
            self.assertEqual(decoded.format, "JPEG")
            self.assertEqual(decoded.size, (1, 1))

    def test_size_cap_lowers_quality_and_then_size(self):
        source = Image.effect_noise((800, 600), 120).convert("RGB")
        with patch("bridge.snip.MAX_AREA_BYTES", 4000):
            encoded = encode_area(source)
        self.assertLessEqual(len(encoded.data), 4000)
        with self._open(encoded) as decoded:
            self.assertEqual(decoded.format, "JPEG")
            self.assertLess(decoded.size[0], 800)
            self.assertLess(decoded.size[1], 600)

    def test_default_cap_and_invalid_input(self):
        source = Image.new("RGB", (64, 64), (10, 20, 30))
        encoded = encode_area(source)
        self.assertLessEqual(len(encoded.data), MAX_AREA_BYTES)
        with self.assertRaises(ValueError):
            encode_area(None)
        with self.assertRaises(ValueError):
            encode_area("not an image")


class DimLutTests(unittest.TestCase):
    def test_lut_matches_brightness_factor(self):
        from PIL import ImageEnhance

        source = Image.new("RGB", (256, 1))
        source.putdata([(value, value, value) for value in range(256)])
        expected = ImageEnhance.Brightness(source).enhance(DIM_FACTOR)
        actual = source.point(_DIM_LUT)
        self.assertEqual(actual.tobytes(), expected.tobytes())

    def test_lut_is_flat_rgb_in_range(self):
        self.assertEqual(len(_DIM_LUT), 768)
        for value in _DIM_LUT:
            self.assertGreaterEqual(value, 0)
            self.assertLessEqual(value, 255)


class _FakeCanvas:
    def __init__(self, log=None, name="canvas"):
        self.coords_calls = []
        self.configure_calls = []
        self.place_calls = []
        self._log = log
        self._name = name

    def coords(self, item, *args):
        self.coords_calls.append((item, args))

    def itemconfigure(self, item, **kwargs):
        self.configure_calls.append((item, kwargs))

    def place(self, **kwargs):
        self.place_calls.append(kwargs)

    def place_forget(self):
        self.place_calls.append({"forget": True})

    def lift(self):
        if self._log is not None:
            self._log.append(self._name)

    def tag_raise(self, *args):
        pass


class _FakeFrame:
    def __init__(self, log=None, name="frame"):
        self.place_calls = []
        self._log = log
        self._name = name

    def place(self, **kwargs):
        self.place_calls.append(kwargs)

    def place_forget(self):
        self.place_calls.append({"forget": True})

    def lift(self):
        if self._log is not None:
            self._log.append(self._name)


class _FakeFont:
    def measure(self, text):
        return len(text) * 7

    def metrics(self, _name):
        return 14


class UpdateSelectionTests(unittest.TestCase):
    def _overlay(self):
        lifts = []
        overlay = SnipOverlay.__new__(SnipOverlay)
        overlay._scale = 1.0
        overlay._selection = (0, 0, 0, 0)
        overlay._canvas = _FakeCanvas(lifts, "main")
        overlay._screenshot = Image.new("RGB", (200, 200), (10, 20, 30))
        overlay._window = object()
        overlay._screen_width = 200
        overlay._screen_height = 200
        overlay._highlight_frame = _FakeFrame(lifts, "highlight")
        overlay._highlight_canvas = _FakeCanvas(lifts, "highlight_canvas")
        overlay._size_canvas = _FakeCanvas(lifts, "size")
        overlay._hint_canvas = _FakeCanvas(lifts, "hint")
        overlay._selection_image_item = 1
        overlay._selection_rect_item = 2
        overlay._size_rect_item = 3
        overlay._size_text_item = 4
        overlay._label_font = _FakeFont()
        overlay._selection_photo = None
        overlay._lifts = lifts
        return overlay

    def test_drag_does_no_crop_or_photo_allocations(self):
        overlay = self._overlay()
        with patch.object(Image.Image, "crop") as crop, patch(
            "bridge.snip.ImageTk.PhotoImage"
        ) as photo:
            for step in range(1, 20):
                overlay._update_selection((5, 5, step * 4, step * 3))
        crop.assert_not_called()
        photo.assert_not_called()

    def test_drag_updates_geometry_only(self):
        overlay = self._overlay()
        overlay._update_selection((10, 50, 30, 40))
        self.assertEqual(
            overlay._highlight_frame.place_calls[-1],
            {"x": 10, "y": 50, "width": 30, "height": 40},
        )
        self.assertIn(
            (1, (-10, -50)),
            overlay._highlight_canvas.coords_calls,
        )
        self.assertIn(
            (2, (0, 0, 29, 39)),
            overlay._highlight_canvas.coords_calls,
        )
        # Size label sits above selection in overlay-absolute coords, never clipped inside highlight_frame.
        size_place = overlay._size_canvas.place_calls[-1]
        self.assertEqual(size_place["x"], 10)
        self.assertLess(size_place["y"], 50)
        self.assertEqual(overlay._lifts, ["highlight", "size", "hint"])

    def test_the_bright_picture_is_there_for_the_first_drag_and_made_once(self):
        overlay = self._overlay()
        overlay._display = Image.new("RGB", (40, 30), "white")
        overlay._selection_image_item = 1
        with patch("bridge.snip.ImageTk.PhotoImage") as photo:
            overlay._update_selection((10, 20, 30, 40))
            overlay._update_selection((10, 20, 32, 40))
        photo.assert_called_once()

    def test_empty_selection_hides_frame(self):
        overlay = self._overlay()
        overlay._update_selection((10, 20, 30, 40))
        overlay._update_selection((10, 20, 0, 0))
        self.assertIn({"forget": True}, overlay._highlight_frame.place_calls)
        self.assertIn({"forget": True}, overlay._size_canvas.place_calls)


if __name__ == "__main__":
    unittest.main()
