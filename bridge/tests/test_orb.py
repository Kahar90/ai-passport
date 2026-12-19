import math
import unittest

from PIL import Image

import bridge.orb as orb_mod
from bridge.orb import (
    BUBBLE_LIVE,
    ELLIPSIS,
    ORB_STATES,
    SILK_HEIGHT,
    SILK_WIDTH,
    Orb,
    OrbView,
    fit_transcript,
    orb_frame,
    orb_picture,
    orb_position,
    status_text,
)
from bridge.overlay import _rgb
from bridge.silk import (
    FIXED_FRAME,
    silk_image,
    text_font,
)
from bridge.stage import FOREVER, Scene

WORK_AREA = (0, 0, 1000, 800)


def _wave(width, height):
    return Image.new("RGBA", (width, height), (0, 0, 0, 0))


def _by_key(elements):
    return {element.key: element for element in elements}


def _word_elements(elements):
    return [
        element
        for element in elements
        if isinstance(element.key, tuple) and element.key[0] == "word"
    ]


class _Clock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class _FakeWindow:
    def __init__(self, root, scale, on_pointer, clock):
        self.root = root
        self.scale = scale
        self.on_pointer = on_pointer
        self.clock = clock
        self.scene = Scene()
        self.prepared = False
        self.prepare_calls = 0
        self.plates = []
        self.elements = []
        self.present_calls = 0
        self.dismiss_calls = 0
        self.closed = False
        self._visible = False

    @property
    def visible(self):
        return self._visible

    def prepare(self):
        if self.closed or self.prepared:
            return
        self.prepared = True
        self.prepare_calls += 1

    def present(self, plates, elements, starts=None):
        if self.closed:
            return
        self.prepare()
        self.plates = list(plates)
        self.elements = list(elements)
        self.present_calls += 1
        self._visible = True
        self.scene.still = False
        self.scene.set(self.plates, self.elements, self.clock(), starts)

    def dismiss(self):
        if self.closed or not self._visible:
            return
        self.dismiss_calls += 1

    def finish_fade(self):
        self._visible = False
        self.scene.reset()

    def close(self):
        self.closed = True
        self._visible = False
        self.scene.reset()


class _WindowFactory:
    def __init__(self):
        self.windows = []
        self.calls = []

    def __call__(self, root, scale, on_pointer, clock):
        self.calls.append((root, scale, on_pointer, clock))
        window = _FakeWindow(root, scale, on_pointer, clock)
        self.windows.append(window)
        return window


class _StubVoice:
    instances = []

    def __init__(self, clock):
        self.clock = clock
        self.heard = []
        self.work_calls = []
        self.picture_calls = []
        _StubVoice.instances.append(self)

    def hear(self, level):
        self.heard.append(level)

    def work(self, working):
        self.work_calls.append(working)

    def picture(self, width, height):
        self.picture_calls.append((width, height))
        return Image.new("RGBA", (width, height), (0, 0, 0, 0))


def _make_orb(scale=1.0, clock=None):
    if clock is None:
        clock = _Clock()
    factory = _WindowFactory()
    orb = Orb(object(), scale=scale, window_factory=factory, clock=clock)
    return orb, factory.windows[0], factory, clock


class OrbWindowTests(unittest.TestCase):
    def setUp(self):
        self._orig_voice = orb_mod.SilkVoice
        _StubVoice.instances = []
        orb_mod.SilkVoice = _StubVoice

    def tearDown(self):
        orb_mod.SilkVoice = self._orig_voice

    def test_constructor_builds_window_without_pointer(self):
        clock = _Clock(2.0)
        orb, window, factory, _ = _make_orb(scale=1.5, clock=clock)
        self.assertEqual(len(factory.windows), 1)
        self.assertEqual(len(factory.calls), 1)
        self.assertEqual(factory.calls[0][1], 1.5)
        self.assertIsNone(factory.calls[0][2])
        self.assertIs(factory.calls[0][3], clock)
        self.assertIsNone(window.on_pointer)
        self.assertFalse(window.visible)
        self.assertEqual(orb.view.state, "hidden")

    def test_prepare_prepares_window_and_warms_listening_picture_once(self):
        orb, window, _, _ = _make_orb()
        orb.prepare()
        orb.prepare()
        self.assertEqual(window.prepare_calls, 1)
        self.assertEqual(window.present_calls, 0)
        self.assertFalse(window.visible)
        voice = _StubVoice.instances[0]
        self.assertEqual(voice.picture_calls, [(SILK_WIDTH, SILK_HEIGHT)])
        self.assertEqual(voice.work_calls, [])

    def test_show_and_update_present_orb_picture(self):
        orb, window, _, _ = _make_orb()
        view = OrbView(state="listening", transcript="hello", live=True)
        orb.show(view, WORK_AREA)
        self.assertTrue(window.visible)
        self.assertEqual(window.present_calls, 1)
        self.assertEqual(orb.view, view)
        self.assertEqual({plate.key for plate in window.plates}, {"bubble", "chip"})
        keys = {element.key for element in window.elements}
        self.assertIn("wave", keys)
        self.assertIn(("chip", "Listening\u2026"), keys)
        self.assertIn(("word", 0, "hello", True), keys)
        self.assertIn("caret", keys)
        updated = OrbView(state="thinking", transcript="hello", live=False)
        orb.update(updated)
        self.assertEqual(window.present_calls, 2)
        self.assertEqual(orb.view, updated)

    def test_working_state_follows_view_state(self):
        orb, window, _, _ = _make_orb()
        orb.show(OrbView(state="listening"), WORK_AREA)
        voice = _StubVoice.instances[-1]
        self.assertEqual(voice.work_calls, [False])
        orb.update(OrbView(state="thinking"))
        self.assertEqual(voice.work_calls, [False, True])
        orb.update(OrbView(state="looking", label="Looking at Terminal\u2026"))
        self.assertEqual(voice.work_calls, [False, True, True])
        orb.update(OrbView(state="listening"))
        self.assertEqual(voice.work_calls, [False, True, True, False])

    def test_new_show_starts_new_voice_and_update_keeps_it(self):
        orb, window, _, _ = _make_orb()
        self.assertEqual(len(_StubVoice.instances), 1)
        orb.show(
            OrbView(state="listening", transcript="one", live=True), WORK_AREA
        )
        self.assertEqual(len(_StubVoice.instances), 2)
        voice = _StubVoice.instances[-1]
        orb.update(OrbView(state="listening", transcript="one two", live=True))
        self.assertEqual(len(_StubVoice.instances), 2)
        self.assertEqual(voice.work_calls, [False, False])
        orb.show(
            OrbView(state="listening", transcript="fresh", live=True), WORK_AREA
        )
        self.assertEqual(len(_StubVoice.instances), 3)
        self.assertIsNot(voice, _StubVoice.instances[-1])
        self.assertEqual(_StubVoice.instances[-1].work_calls, [False])

    def test_hear_passes_to_voice_and_draws_nothing(self):
        orb, window, _, _ = _make_orb()
        orb.prepare()
        orb.show(OrbView(state="listening"), WORK_AREA)
        voice = _StubVoice.instances[-1]
        before = window.present_calls
        orb.hear(0.75)
        orb.hear(0.2)
        self.assertEqual(voice.heard, [0.75, 0.2])
        self.assertEqual(window.present_calls, before)
        self.assertEqual(window.prepare_calls, 1)

    def test_update_before_show_does_nothing(self):
        orb, window, _, _ = _make_orb()
        orb.update(OrbView(state="thinking", transcript="x"))
        self.assertEqual(window.present_calls, 0)
        self.assertFalse(window.visible)
        self.assertEqual(orb.view.state, "hidden")

    def test_final_text_replaces_live_text(self):
        orb, window, _, _ = _make_orb()
        orb.show(
            OrbView(state="listening", transcript="hello world", live=True),
            WORK_AREA,
        )
        live_hello = _by_key(window.elements)[("word", 0, "hello", True)]
        live_bytes = live_hello.picture.tobytes()
        self.assertIn("caret", _by_key(window.elements))
        orb.update(
            OrbView(state="thinking", transcript="hello world", live=False)
        )
        keys = {element.key for element in window.elements}
        self.assertIn(("word", 0, "hello", False), keys)
        self.assertIn(("word", 1, "world", False), keys)
        self.assertNotIn(("word", 0, "hello", True), keys)
        self.assertNotIn(("word", 1, "world", True), keys)
        self.assertNotIn("caret", keys)
        final_hello = _by_key(window.elements)[("word", 0, "hello", False)]
        self.assertNotEqual(final_hello.picture.tobytes(), live_bytes)

    def test_hide_dismisses_and_close_makes_calls_noops(self):
        orb, window, _, _ = _make_orb()
        orb.show(OrbView(state="listening"), WORK_AREA)
        orb.hide()
        self.assertEqual(window.dismiss_calls, 1)
        window.finish_fade()
        orb.update(OrbView(state="thinking"))
        self.assertEqual(window.present_calls, 1)
        orb.close()
        self.assertTrue(window.closed)
        orb.show(OrbView(state="thinking"), WORK_AREA)
        orb.update(OrbView(state="looking"))
        orb.hide()
        orb.close()
        orb.prepare()
        self.assertEqual(window.present_calls, 1)
        self.assertEqual(window.prepare_calls, 1)


class WaveOriginTests(unittest.TestCase):
    def setUp(self):
        self._orig_voice = orb_mod.SilkVoice
        _StubVoice.instances = []
        orb_mod.SilkVoice = _StubVoice

    def tearDown(self):
        orb_mod.SilkVoice = self._orig_voice

    def test_none_before_show(self):
        orb, _, _, _ = _make_orb()
        self.assertIsNone(orb.wave_origin())

    def test_origin_gives_rect_voice_and_release_drops_wave(self):
        orb, window, _, clock = _make_orb()
        orb.show(
            OrbView(state="listening", transcript="hi", live=True), WORK_AREA
        )
        origin = orb.wave_origin()
        self.assertIsNotNone(origin)
        wave = _by_key(window.elements)["wave"]
        self.assertEqual(
            origin.rect,
            (wave.x, wave.y, wave.x + wave.width, wave.y + wave.height),
        )
        self.assertIs(origin.voice, orb._voice)
        self.assertIsNotNone(window.scene.place("wave", clock()))
        origin.release()
        self.assertIsNone(window.scene.place("wave", clock()))
        self.assertIsNone(orb.wave_origin())

    def test_origin_works_during_fade_after_hide(self):
        orb, window, _, clock = _make_orb()
        orb.show(
            OrbView(state="listening", transcript="hi", live=True), WORK_AREA
        )
        before = orb.wave_origin().rect
        orb.hide()
        self.assertTrue(window.visible)
        origin = orb.wave_origin()
        self.assertIsNotNone(origin)
        self.assertEqual(origin.rect, before)
        origin.release()
        self.assertIsNone(window.scene.place("wave", clock()))
        window.finish_fade()
        self.assertIsNone(orb.wave_origin())

    def test_origin_none_after_fade_or_without_wave(self):
        orb, window, _, _ = _make_orb()
        orb.show(OrbView(state="listening"), WORK_AREA)
        self.assertIsNotNone(orb.wave_origin())
        orb.hide()
        window.finish_fade()
        self.assertIsNone(orb.wave_origin())
        orb.show(OrbView(state="listening"), WORK_AREA)
        window.scene.reset()
        self.assertIsNone(orb.wave_origin())


class OrbPictureTests(unittest.TestCase):
    def test_no_bubble_without_transcript(self):
        plates, elements = orb_picture(
            OrbView(state="listening"), 1.0, WORK_AREA, _wave
        )
        self.assertEqual({plate.key for plate in plates}, {"chip"})
        keys = {element.key for element in elements}
        self.assertIn("wave", keys)
        self.assertEqual(_word_elements(elements), [])
        self.assertNotIn("ellipsis", keys)
        self.assertNotIn("caret", keys)

    def test_plate_keys_radii_and_shadow(self):
        view = OrbView(state="listening", transcript="hello world", live=True)
        plates, _ = orb_picture(view, 1.0, WORK_AREA, _wave)
        by_key = {plate.key: plate for plate in plates}
        self.assertEqual(set(by_key), {"bubble", "chip"})
        bubble = by_key["bubble"]
        self.assertEqual(bubble.radius, 14)
        self.assertEqual((bubble.margin, bubble.shadow_y, bubble.blur), (18, 5, 7))
        chip = by_key["chip"]
        self.assertEqual(chip.radius, (13 + 2 * 4) // 2)
        self.assertEqual((chip.margin, chip.shadow_y, chip.blur), (18, 5, 7))

        plates2, _ = orb_picture(view, 2.0, WORK_AREA, _wave)
        by_key2 = {plate.key: plate for plate in plates2}
        self.assertEqual(by_key2["bubble"].radius, 28)
        self.assertEqual(
            (by_key2["bubble"].margin, by_key2["bubble"].shadow_y, by_key2["bubble"].blur),
            (36, 10, 14),
        )
        self.assertEqual(by_key2["chip"].radius, (26 + 2 * 8) // 2)

    def test_element_keys_and_properties(self):
        view = OrbView(state="listening", transcript="hello world", live=True)
        _, elements = orb_picture(view, 1.0, WORK_AREA, _wave)
        by_key = _by_key(elements)
        wave = by_key["wave"]
        self.assertEqual(wave.life, FOREVER)
        self.assertIsNone(wave.clip)
        self.assertTrue(callable(wave.picture))
        self.assertEqual((wave.width, wave.height), (SILK_WIDTH, SILK_HEIGHT))
        self.assertEqual((wave.x, wave.y), (410, 591))
        self.assertEqual(
            wave.picture(0.0).size, (SILK_WIDTH, SILK_HEIGHT)
        )
        chip = by_key[("chip", "Listening\u2026")]
        self.assertEqual(chip.clip, "chip")
        self.assertIsInstance(chip.picture, Image.Image)
        words = _word_elements(elements)
        self.assertEqual(
            [element.key for element in words],
            [("word", 0, "hello", True), ("word", 1, "world", True)],
        )
        for element in words:
            self.assertEqual(element.clip, "bubble")
            self.assertEqual(element.rise, 5)
            self.assertEqual(element.height, 25)
        caret = by_key["caret"]
        self.assertEqual(caret.life, FOREVER)
        self.assertTrue(callable(caret.picture))
        self.assertEqual((caret.width, caret.height), (2, 17))

    def test_word_positions_measure_prefix(self):
        view = OrbView(state="listening", transcript="hello brave world", live=True)
        plates, elements = orb_picture(view, 1.0, WORK_AREA, _wave)
        bubble = {plate.key: plate for plate in plates}["bubble"]
        by_word = {element.key[2]: element for element in _word_elements(elements)}
        self.assertEqual(by_word["hello"].x, bubble.rect[0] + 18)
        font = text_font("hello brave world", 18)
        expected_delta = int(round(font.getlength("hello brave ")))
        self.assertEqual(
            by_word["world"].x - by_word["hello"].x, expected_delta
        )
        self.assertEqual(by_word["hello"].y, bubble.rect[1] + 10)
        self.assertEqual(by_word["world"].y, by_word["hello"].y)

    def test_known_words_keep_keys_when_word_added(self):
        first = OrbView(state="listening", transcript="the quick brown", live=True)
        second = OrbView(
            state="listening", transcript="the quick brown fox", live=True
        )
        _, first_els = orb_picture(first, 1.0, WORK_AREA, _wave)
        _, second_els = orb_picture(second, 1.0, WORK_AREA, _wave)
        first_words = {element.key: element for element in _word_elements(first_els)}
        second_words = {element.key: element for element in _word_elements(second_els)}
        self.assertEqual(
            list(first_words), list(second_words)[: len(first_words)]
        )
        self.assertTrue(set(first_words).issubset(set(second_words)))
        self.assertIn(("word", 3, "fox", True), second_words)

    def test_reflow_keeps_word_numbers(self):
        words = ["w%02d" % i for i in range(28)]
        short = " ".join(words[:21])
        long = " ".join(words)
        _, short_els = orb_picture(
            OrbView(state="listening", transcript=short, live=True),
            1.0,
            WORK_AREA,
            _wave,
        )
        _, long_els = orb_picture(
            OrbView(state="listening", transcript=long, live=True),
            1.0,
            WORK_AREA,
            _wave,
        )
        self.assertNotIn("ellipsis", _by_key(short_els))
        self.assertIn("ellipsis", _by_key(long_els))
        short_words = {element.key: element for element in _word_elements(short_els)}
        long_words = {element.key: element for element in _word_elements(long_els)}
        for index in range(9, 21):
            key = ("word", index, "w%02d" % index, True)
            self.assertIn(key, short_words)
            self.assertIn(key, long_words)
        first_shared = ("word", 9, "w09", True)
        self.assertEqual(
            long_words[first_shared].y, short_words[first_shared].y - 25
        )

    def test_long_transcript_ellipsis_counts_dropped_words(self):
        words = ["w%02d" % i for i in range(28)]
        view = OrbView(state="listening", transcript=" ".join(words), live=True)
        plates, elements = orb_picture(view, 1.0, WORK_AREA, _wave)
        bubble = {plate.key: plate for plate in plates}["bubble"]
        by_key = _by_key(elements)
        ellipsis = by_key["ellipsis"]
        self.assertEqual(ellipsis.x, bubble.rect[0] + 18)
        self.assertEqual(ellipsis.y, bubble.rect[1] + 10)
        self.assertEqual(ellipsis.clip, "bubble")
        self.assertEqual(ellipsis.rise, 5)
        self.assertIsInstance(ellipsis.picture, Image.Image)
        words_out = _word_elements(elements)
        self.assertEqual([element.key[1] for element in words_out], list(range(9, 28)))
        self.assertEqual(words_out[0].key, ("word", 9, "w09", True))
        self.assertGreater(words_out[0].x, ellipsis.x)

    def test_caret_pulses_and_only_shows_when_live(self):
        view = OrbView(state="listening", transcript="hi", live=True)
        _, elements = orb_picture(view, 1.0, WORK_AREA, _wave)
        caret = _by_key(elements)["caret"]
        color = tuple(_rgb(BUBBLE_LIVE))

        def expected(age):
            opacity = 0.35 + 0.65 * (
                0.5 + 0.5 * math.cos(2.0 * math.pi * age / 1.1)
            )
            return color + (int(round(opacity * 255)),)

        self.assertEqual(caret.picture(0.0).getpixel((0, 0)), expected(0.0))
        self.assertEqual(caret.picture(0.55).getpixel((0, 0)), expected(0.55))
        self.assertEqual(caret.picture(1.1).getpixel((0, 0)), expected(1.1))
        self.assertLess(
            caret.picture(0.55).getpixel((0, 0))[3],
            caret.picture(0.0).getpixel((0, 0))[3],
        )
        _, not_live = orb_picture(
            OrbView(state="thinking", transcript="hi", live=False),
            1.0,
            WORK_AREA,
            _wave,
        )
        self.assertNotIn("caret", _by_key(not_live))

    def test_wave_and_chip_do_not_move_when_bubble_grows(self):
        short = OrbView(state="listening", transcript="hi", live=True)
        long = OrbView(
            state="listening",
            transcript="hello world this is a longer line",
            live=True,
        )
        short_plates, short_els = orb_picture(short, 1.0, WORK_AREA, _wave)
        long_plates, long_els = orb_picture(long, 1.0, WORK_AREA, _wave)
        short_by = _by_key(short_els)
        long_by = _by_key(long_els)
        wave = short_by["wave"]
        wave_after = long_by["wave"]
        self.assertEqual(
            (wave.x, wave.y, wave.width, wave.height),
            (wave_after.x, wave_after.y, wave_after.width, wave_after.height),
        )
        chip = short_by[("chip", "Listening\u2026")]
        chip_after = long_by[("chip", "Listening\u2026")]
        self.assertEqual(
            (chip.x, chip.y, chip.width, chip.height),
            (chip_after.x, chip_after.y, chip_after.width, chip_after.height),
        )
        short_plate = {plate.key: plate for plate in short_plates}
        long_plate = {plate.key: plate for plate in long_plates}
        self.assertEqual(short_plate["chip"].rect, long_plate["chip"].rect)
        before = short_plate["bubble"]
        after = long_plate["bubble"]
        before_center = before.rect[0] + (before.rect[2] - before.rect[0]) / 2.0
        after_center = after.rect[0] + (after.rect[2] - after.rect[0]) / 2.0
        self.assertAlmostEqual(before_center, after_center, delta=0.5)
        self.assertEqual(before.rect[3], after.rect[3])
        self.assertGreater(
            after.rect[2] - after.rect[0], before.rect[2] - before.rect[0]
        )

    def test_scale_scales_rise_and_invalid_scale_falls_back(self):
        view = OrbView(state="listening", transcript="hello", live=True)
        _, normal = orb_picture(view, 1.0, WORK_AREA, _wave)
        _, doubled = orb_picture(view, 2.0, WORK_AREA, _wave)
        self.assertEqual(_word_elements(normal)[0].rise, 5)
        self.assertEqual(_word_elements(doubled)[0].rise, 10)
        self.assertEqual(
            (_by_key(doubled)["wave"].width, _by_key(doubled)["wave"].height),
            (SILK_WIDTH * 2, SILK_HEIGHT * 2),
        )
        _, odd = orb_picture(view, 0.0, WORK_AREA, _wave)
        self.assertEqual(_by_key(odd)["wave"].width, SILK_WIDTH)
        self.assertEqual(_by_key(odd)["wave"].height, SILK_HEIGHT)

    def test_chinese_transcript_draws(self):
        view = OrbView(
            state="looking",
            transcript="\u4f60\u597d\u4e16\u754c",
            live=True,
            label="\u6b63\u5728\u67e5\u770b\u2026",
        )
        plates, elements = orb_picture(view, 1.0, WORK_AREA, _wave)
        self.assertEqual({plate.key for plate in plates}, {"bubble", "chip"})
        by_key = _by_key(elements)
        word = by_key[("word", 0, "\u4f60", True)]
        self.assertIsNotNone(word.picture.getbbox())
        chip = by_key[("chip", "\u6b63\u5728\u67e5\u770b\u2026")]
        self.assertIsNotNone(chip.picture.getbbox())


class OrbViewTests(unittest.TestCase):
    def test_states_tuple(self):
        self.assertEqual(
            ORB_STATES, ("hidden", "listening", "thinking", "looking")
        )

    def test_valid_state(self):
        view = OrbView(state="listening")
        self.assertEqual(view.state, "listening")
        self.assertEqual(view.transcript, "")
        self.assertFalse(view.live)
        self.assertEqual(view.label, "")
        self.assertEqual(view.level, 0.0)

    def test_invalid_state_rejected(self):
        with self.assertRaises(ValueError):
            OrbView(state="dancing")

    def test_level_clamped_high(self):
        self.assertEqual(OrbView(state="listening", level=5.0).level, 1.0)

    def test_level_clamped_low(self):
        self.assertEqual(OrbView(state="listening", level=-3.0).level, 0.0)

    def test_level_mid(self):
        self.assertEqual(OrbView(state="listening", level=0.42).level, 0.42)

    def test_frozen(self):
        view = OrbView(state="thinking")
        with self.assertRaises(Exception):
            view.state = "looking"


class StatusTextTests(unittest.TestCase):
    def test_listening(self):
        self.assertEqual(status_text(OrbView(state="listening")), "Listening\u2026")

    def test_thinking(self):
        self.assertEqual(status_text(OrbView(state="thinking")), "Thinking\u2026")

    def test_looking_with_label(self):
        view = OrbView(state="looking", label="Looking at Terminal\u2026")
        self.assertEqual(status_text(view), "Looking at Terminal\u2026")

    def test_looking_without_label(self):
        self.assertEqual(status_text(OrbView(state="looking")), "Looking\u2026")

    def test_hidden_empty(self):
        self.assertEqual(status_text(OrbView(state="hidden")), "")


class FitTranscriptTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(fit_transcript("", 20, 3), [])
        self.assertEqual(fit_transcript("   \n\t ", 20, 3), [])

    def test_short_single_line(self):
        self.assertEqual(fit_transcript("hello world", 20, 3), ["hello world"])

    def test_collapses_whitespace(self):
        self.assertEqual(
            fit_transcript("  hello \n\n  world  ", 20, 3), ["hello world"]
        )

    def test_wraps_to_max_chars(self):
        lines = fit_transcript("aaa bbb ccc ddd", 7, 5)
        for line in lines:
            self.assertLessEqual(len(line), 7)
        self.assertEqual(lines, ["aaa bbb", "ccc ddd"])

    def test_keeps_end_when_too_long(self):
        text = "one two three four five six seven eight nine ten"
        lines = fit_transcript(text, 10, 2)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith(ELLIPSIS))
        for line in lines:
            self.assertLessEqual(len(line), 10)
        self.assertIn("ten", lines[-1])

    def test_600_char_live_transcript(self):
        text = " ".join(["word"] * 120)
        self.assertGreaterEqual(len(text), 590)
        lines = fit_transcript(text, 36, 3)
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith(ELLIPSIS))
        for line in lines:
            self.assertLessEqual(len(line), 36)
        self.assertTrue(lines[-1].endswith("word"))

    def test_single_long_word_hard_split(self):
        word = "x" * 80
        lines = fit_transcript(word, 10, 10)
        for line in lines:
            self.assertLessEqual(len(line), 10)
        self.assertEqual("".join(lines), word)

    def test_single_long_word_truncated_keeps_end(self):
        word = "a" * 50 + "b" * 30
        lines = fit_transcript(word, 10, 2)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith(ELLIPSIS))
        for line in lines:
            self.assertLessEqual(len(line), 10)
        self.assertTrue(lines[-1].endswith("b"))

    def test_no_em_dash(self):
        lines = fit_transcript(" ".join(["word"] * 50), 10, 2)
        joined = "".join(lines)
        self.assertNotIn("\u2014", joined)
        self.assertIn(ELLIPSIS, joined)

    def test_zero_limits(self):
        self.assertEqual(fit_transcript("hello", 0, 3), [])
        self.assertEqual(fit_transcript("hello", 10, 0), [])


class OrbPositionTests(unittest.TestCase):
    def test_centred_and_bottom_margin(self):
        work_area = (0, 0, 1000, 800)
        x, y = orb_position(work_area, 200, 300, 1.0)
        self.assertEqual(x, (1000 - 200) // 2)
        self.assertEqual(y, 800 - int(round(800 * 0.12)) - 300)

    def test_negative_monitor_coordinates(self):
        work_area = (-1920, -200, 0, 880)
        x, y = orb_position(work_area, 200, 300, 1.0)
        area_width = 0 - (-1920)
        area_height = 880 - (-200)
        self.assertEqual(x, -1920 + (area_width - 200) // 2)
        self.assertEqual(y, 880 - int(round(area_height * 0.12)) - 300)

    def test_returns_ints(self):
        x, y = orb_position((0, 0, 999, 777), 101, 55, 1.5)
        self.assertIsInstance(x, int)
        self.assertIsInstance(y, int)


class OrbFrameTests(unittest.TestCase):
    def setUp(self):
        self._orig_reduced = orb_mod.reduced_motion
        orb_mod.reduced_motion = lambda: False

    def tearDown(self):
        orb_mod.reduced_motion = self._orig_reduced

    def test_frame_size_at_scale_one(self):
        image = orb_frame(OrbView(state="listening"))
        self.assertEqual(image.mode, "RGBA")
        self.assertEqual(image.size, (SILK_WIDTH, SILK_HEIGHT))

    def test_frame_scales_with_scale(self):
        image = orb_frame(OrbView(state="thinking"), scale=2.0, t=0.4)
        self.assertEqual(image.size, (SILK_WIDTH * 2, SILK_HEIGHT * 2))

    def test_same_time_gives_same_frame(self):
        view = OrbView(state="listening", level=0.6)
        first = orb_frame(view, 1.0, 0.25)
        second = orb_frame(view, 1.0, 0.25)
        self.assertEqual(first.tobytes(), second.tobytes())

    def test_thinking_animates_with_time(self):
        view = OrbView(state="thinking")
        first = orb_frame(view, 1.0, 0.0)
        second = orb_frame(view, 1.0, 0.5)
        self.assertNotEqual(first.tobytes(), second.tobytes())

    def test_listening_level_changes_frame(self):
        quiet = orb_frame(OrbView(state="listening", level=0.0), 1.0, 0.3)
        loud = orb_frame(OrbView(state="listening", level=1.0), 1.0, 0.3)
        self.assertNotEqual(quiet.tobytes(), loud.tobytes())

    def test_reduced_motion_uses_fixed_frame(self):
        orb_mod.reduced_motion = lambda: True
        image = orb_frame(OrbView(state="listening", level=1.0), 1.0, 0.7)
        expected = silk_image(SILK_WIDTH, SILK_HEIGHT, *FIXED_FRAME)
        self.assertEqual(image.tobytes(), expected.tobytes())

    def test_invalid_scale_and_time_fall_back(self):
        view = OrbView(state="looking")
        fallback = orb_frame(view, 1.0, 0.0)
        odd = orb_frame(view, 0.0, float("nan"))
        self.assertEqual(odd.size, (SILK_WIDTH, SILK_HEIGHT))
        self.assertEqual(odd.tobytes(), fallback.tobytes())


class ChineseTranscriptTests(unittest.TestCase):
    def words(self, text):
        _, elements = orb_picture(
            OrbView("listening", transcript=text, live=True), 1.0, WORK_AREA, _wave
        )
        return [element for element in elements if element.key[0] == "word"]

    def test_text_already_shown_stays_when_more_is_said(self):
        before, after = (
            [word.key for word in self.words(text)]
            for text in ("请帮我打开记事本", "请帮我打开记事本然后")
        )
        self.assertEqual(before, after[: len(before)])
        self.assertEqual(len(after), len(before) + 2)

    def test_words_keep_their_key_when_the_start_scrolls_away(self):
        for unit, gap in (("\u597d", ""), ("word", " ")):
            for count in range(20, 130):
                before, after = (
                    {word.key[1] for word in self.words(gap.join([unit] * size))}
                    for size in (count, count + 1)
                )
                self.assertEqual(max(after), count, (unit, count))
                self.assertEqual(max(before), count - 1, (unit, count))

    def test_characters_run_from_left_to_right(self):
        places = [word.x for word in self.words("打开 Notepad 记事本")]
        self.assertEqual(len(places), 6)
        self.assertEqual(places, sorted(set(places)))


if __name__ == "__main__":
    unittest.main()
