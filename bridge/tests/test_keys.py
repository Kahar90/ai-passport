import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import unittest

from bridge.keys import (
    HoldKeyController,
    KeySendError,
    KeySpecError,
    VK_ESCAPE,
    parse_key_spec,
    send_key_chord,
)


class FakeSink:
    def __init__(self, fail_on=None):
        self.events = []
        self.fail_on = fail_on
        self.tracked_calls = 0

    def down(self, vk):
        if self.fail_on == ("down", vk):
            raise KeySendError("down failed")
        self.events.append(("down", vk))

    def up(self, vk):
        if self.fail_on == ("up", vk):
            raise KeySendError("up failed")
        self.events.append(("up", vk))

    def release_tracked(self):
        self.tracked_calls += 1
        return []


class ParseKeySpecTests(unittest.TestCase):
    def test_default_f8(self):
        spec = parse_key_spec("f8")
        self.assertEqual(spec.key, "f8")
        self.assertEqual(spec.modifiers, ())
        self.assertEqual(spec.vks, (0x77,))
        self.assertEqual(spec.display, "f8")

    def test_ctrl_left_space(self):
        spec = parse_key_spec("ctrl_left+space")
        self.assertEqual(spec.modifiers, ("ctrl_left",))
        self.assertEqual(spec.vks, (0xA2, 0x20))
        self.assertEqual(spec.display, "ctrl_left+space")

    def test_alias_and_case_normalization(self):
        spec = parse_key_spec("  CTRL + Space ")
        self.assertEqual(spec.vks, (0xA2, 0x20))
        self.assertEqual(spec.display, "ctrl_left+space")
        self.assertEqual(parse_key_spec("lctrl+shift+a").vks, (0xA2, 0xA0, 0x41))

    def test_enter_rejected(self):
        for text in ("enter", "return", "ctrl_left+enter", "RETURN"):
            with self.assertRaises(KeySpecError):
                parse_key_spec(text)

    def test_invalid_specs(self):
        for text in ("", "   ", "ctrl_left+", "+space", "ctrl_left+ctrl", "ctrl_left+ctrl_right+ctrl", "ctrl_left+escape", "bogus", "ctrl_left", "f25", "a+b", None):
            with self.assertRaises(KeySpecError):
                parse_key_spec(text)

    def test_escape_alone_allowed(self):
        spec = parse_key_spec("escape")
        self.assertEqual(spec.vks, (VK_ESCAPE,))


class HoldKeyControllerTests(unittest.TestCase):
    def test_press_and_release_reverse_order(self):
        sink = FakeSink()
        controller = HoldKeyController(parse_key_spec("ctrl_left+space"), sink)
        controller.press()
        self.assertTrue(controller.held)
        controller.press()
        self.assertEqual(sink.events, [("down", 0xA2), ("down", 0x20)])
        controller.release()
        self.assertFalse(controller.held)
        self.assertEqual(
            sink.events,
            [("down", 0xA2), ("down", 0x20), ("up", 0x20), ("up", 0xA2)],
        )
        controller.release()
        self.assertEqual(len(sink.events), 4)

    def test_partial_press_failure_releases_down_keys(self):
        sink = FakeSink(fail_on=("down", 0x20))
        controller = HoldKeyController(parse_key_spec("ctrl_left+space"), sink)
        with self.assertRaises(KeySendError):
            controller.press()
        self.assertFalse(controller.held)
        self.assertEqual(sink.events, [("down", 0xA2), ("up", 0xA2)])

    def test_abort_taps_escape_then_releases(self):
        sink = FakeSink()
        controller = HoldKeyController(parse_key_spec("ctrl_left+space"), sink)
        controller.press()
        sink.events.clear()
        controller.abort()
        self.assertFalse(controller.held)
        self.assertEqual(
            sink.events,
            [
                ("down", VK_ESCAPE),
                ("up", VK_ESCAPE),
                ("up", 0x20),
                ("up", 0xA2),
            ],
        )
        self.assertNotIn(("down", 0x0D), sink.events)

    def test_abort_when_idle_does_nothing(self):
        sink = FakeSink()
        controller = HoldKeyController(parse_key_spec("f8"), sink)
        controller.abort()
        self.assertEqual(sink.events, [])

    def test_force_release_calls_release_tracked(self):
        sink = FakeSink()
        controller = HoldKeyController(parse_key_spec("f8"), sink)
        controller.press()
        controller.force_release()
        self.assertFalse(controller.held)
        self.assertEqual(sink.tracked_calls, 1)
        self.assertEqual(sink.events, [("down", 0x77), ("up", 0x77)])

    def test_send_key_chord_returns_release(self):
        sink = FakeSink()
        release = send_key_chord("ctrl_left+space", sink)
        self.assertEqual(sink.events, [("down", 0xA2), ("down", 0x20)])
        release()
        self.assertEqual(sink.events[-1], ("up", 0xA2))

    def test_spec_type_validation(self):
        with self.assertRaises(KeySpecError):
            HoldKeyController("f8", FakeSink())


if __name__ == "__main__":
    unittest.main()
