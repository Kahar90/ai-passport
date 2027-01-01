import os
import time
import unittest
from unittest.mock import patch

from bridge.silk import (
    SilkVoice,
    silk_image,
    text_font,
)


class SilkImageTests(unittest.TestCase):
    def test_transparent_corners(self):
        image = silk_image(180, 82, 0.8, 2.0)
        for point in ((0, 0), (179, 0), (0, 81), (179, 81)):
            self.assertEqual(image.getpixel(point)[3], 0)

    def test_level_one_spreads_more_than_level_zero(self):
        low = silk_image(180, 82, 0.0, 1.0)
        high = silk_image(180, 82, 1.0, 1.0)

        def away_from_centre(image):
            count = 0
            pixels = image.load()
            for y in range(image.height):
                if abs(y - 41) <= 12:
                    continue
                for x in range(image.width):
                    if pixels[x, y][3] > 80:
                        count += 1
            return count

        self.assertGreater(away_from_centre(high), away_from_centre(low))

class FakeClock:
    now = 0.0

    def __call__(self):
        return self.now


class SilkVoiceTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.voice = SilkVoice(self.clock)

    def settle(self, seconds):
        path = []
        for _ in range(int(seconds * 60)):
            self.clock.now += 1 / 60
            path.append(self.voice.level())
        return path

    def test_speech_lifts_the_wave_and_silence_settles_it(self):
        self.voice.hear(0.8)
        self.assertGreater(self.settle(0.4)[-1], 0.7)
        self.voice.hear(0.0)
        self.assertLess(self.settle(1.5)[-1], 0.1)

    def test_level_never_jumps_when_listening_turns_into_working(self):
        self.voice.hear(0.8)
        path = self.settle(0.6)[-1:]
        self.voice.work(True)
        path += self.settle(2.0)
        self.assertLess(max(abs(b - a) for a, b in zip(path, path[1:])), 0.1)
        self.assertTrue(0.1 <= path[-1] <= 0.45)

    def test_two_calls_in_one_frame_share_a_picture(self):
        first = self.voice.picture(60, 28)
        self.assertIs(self.voice.picture(60, 28), first)
        self.clock.now += 0.04
        self.assertIsNot(self.voice.picture(60, 28), first)


class SilkPerformanceTests(unittest.TestCase):
    def test_warm_render_is_fast(self):
        silk_image(360, 164, 0.5, 0.5)
        best = None
        for _ in range(5):
            start = time.perf_counter()
            silk_image(360, 164, 0.5, 0.5)
            elapsed = time.perf_counter() - start
            if best is None or elapsed < best:
                best = elapsed
        self.assertLess(best, 0.005)

    def test_reduced_motion_caches_static_frame(self):
        clock = FakeClock()
        voice = SilkVoice(clock)
        with patch("bridge.silk.reduced_motion", return_value=True):
            first = voice.picture(60, 28)
            clock.now += 0.5
            second = voice.picture(60, 28)
        self.assertIs(first, second)


class TextFontTests(unittest.TestCase):
    def test_chinese_is_not_drawn_with_the_latin_font(self):
        latin = text_font("Open Notepad", 18)
        chinese = text_font("打开记事本", 18)
        if os.path.isfile(r"C:\Windows\Fonts\msyh.ttc"):
            self.assertNotEqual(latin.getname(), chinese.getname())


if __name__ == "__main__":
    unittest.main()
