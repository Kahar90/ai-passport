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


if __name__ == "__main__":
    unittest.main()
