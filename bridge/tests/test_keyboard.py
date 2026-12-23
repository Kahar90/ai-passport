"""The keys and the PC's microphone: from a key press to the recording it makes."""

import threading
import time
import unittest
from unittest import mock

from bridge import chord, controls, pc_mic, raw_config
from bridge.arrays import np
from bridge.gestures import ESCAPE, SPACE, Gestures, State
from bridge.keyboard import (
    ASK_ID, DICTATION_ID, VK_LCONTROL, VK_LWIN, VK_NOTHING, VK_RCONTROL, Keyboard, key_of,
)
from bridge.pc_voice import MUTED_TEXT, PcVoice

LETTER_C = 0x43
MOUSE = 0x01


class Recorder:
    """Writes down what the gestures asked for."""

    def __init__(self):
        self.did = []
        self.speech = False

    def heard(self):
        return self.speech

    def __getattr__(self, name):
        return lambda: self.did.append(name)


class FakeKeyboard(Keyboard):
    """The real rules, with a list instead of Windows."""

    def __init__(self, **settings):
        self.now = 100.0
        self.actions = Recorder()
        self.held = set()
        self.claimed = {}
        self.locked = False
        self.altgr = False
        self.timer = False
        self.taken = ()
        self.hooks = []
        super().__init__(self.actions, clock=lambda: self.now, **settings)

    def _register(self, key_id, modifiers, vk):
        if (modifiers & 0xF, vk) in self.taken:
            return False
        self.claimed[key_id] = (modifiers, vk)
        return True

    def _unregister(self, key_id):
        self.claimed.pop(key_id)

    def _set_hook(self, on):
        self.hooks.append(on)
        return on

    def call(self, work):
        work()
        self._settle()

    def _is_down(self, vk):
        return vk in self.held

    def _pc_locked(self):
        return self.locked

    def _layout_has_altgr(self):
        return self.altgr

    def _type_space(self):
        self.actions.did.append("space")

    def _press_nothing(self):
        self.actions.did.append("no start menu")

    def _run_timer(self, on):
        self.timer = on

    def down(self, vk):
        if self._hook and self.on_hooked(vk, True):
            return
        self.held.add(vk)
        self.on_key(vk, True)

    def up(self, vk):
        if self._hook and self.on_hooked(vk, False):
            return
        self.held.discard(vk)
        self.on_key(vk, False)

    def chord(self):
        self.held |= {VK_LCONTROL, 0xA4, SPACE}
        self.on_key(VK_LCONTROL, True)
        self.on_key(0xA4, True)
        self.on_hotkey(ASK_ID)

    def wait(self, seconds):
        end = self.now + seconds
        while self.now < end and self.timer:
            self.now += 0.015
            self.on_tick()
        self.now = max(self.now, end)

    def tap(self, vk=VK_RCONTROL, seconds=0.08):
        self.down(vk)
        self.wait(seconds)
        self.up(vk)

    @property
    def did(self):
        done, self.actions.did = self.actions.did, []
        return done


class DictationKey(unittest.TestCase):
    def setUp(self):
        self.keys = FakeKeyboard()

    def test_hold_talk_let_go(self):
        self.keys.down(VK_RCONTROL)
        self.assertEqual(self.keys.did, ["arm"])
        self.keys.wait(2.0)
        self.assertEqual(self.keys.did, ["dictate"])
        self.keys.up(VK_RCONTROL)
        self.assertEqual(self.keys.did, ["finish"])
        self.assertFalse(self.keys.timer)
        self.assertEqual(self.keys.claimed, {})

    def test_a_held_key_repeats_without_a_second_recording(self):
        self.keys.down(VK_RCONTROL)
        for _ in range(20):
            self.keys.wait(0.03)
            self.keys.down(VK_RCONTROL)
        self.assertEqual(self.keys.did, ["arm", "dictate"])

    def test_two_taps_listen_until_the_next_tap(self):
        self.keys.tap()
        self.keys.wait(0.1)
        self.keys.tap()
        self.assertEqual(self.keys.did, ["arm", "dictate"])
        self.keys.wait(60)
        self.keys.tap(LETTER_C)  # typing goes on meanwhile
        self.assertEqual(self.keys.did, [])
        self.keys.tap()
        self.assertEqual(self.keys.did, ["finish"])

    def test_one_tap_does_nothing(self):
        self.keys.tap()
        self.keys.wait(1)
        self.assertEqual(self.keys.did, ["arm", "disarm"])

    def test_a_shortcut_makes_no_recording(self):
        self.keys.down(VK_RCONTROL)
        self.keys.wait(0.05)
        self.keys.tap(LETTER_C)
        self.keys.wait(1)
        self.keys.up(VK_RCONTROL)
        self.assertEqual(self.keys.did, ["arm", "disarm"])

    def test_a_slow_shortcut_drops_the_recording(self):
        self.keys.down(VK_RCONTROL)
        self.keys.wait(0.8)
        self.keys.tap(LETTER_C)
        self.assertEqual(self.keys.did, ["arm", "dictate", "cancel"])
        self.keys.wait(1)
        self.keys.up(VK_RCONTROL)
        self.assertEqual(self.keys.did, [])

    def test_a_shortcut_after_a_pause_with_talk_nearby_types_nothing(self):
        self.keys.down(VK_RCONTROL)
        self.keys.actions.speech = True
        self.keys.wait(1.5)
        self.keys.tap(LETTER_C)
        self.keys.up(VK_RCONTROL)
        self.assertEqual(self.keys.did, ["arm", "dictate", "cancel"])

    def test_a_key_touched_while_talking_does_not_lose_the_words(self):
        self.keys.down(VK_RCONTROL)
        self.keys.wait(3)
        self.keys.actions.speech = True
        self.keys.tap(LETTER_C)
        self.keys.up(VK_RCONTROL)
        self.assertEqual(self.keys.did, ["arm", "dictate", "finish"])

    def test_ctrl_click_makes_no_recording(self):
        self.keys.down(VK_RCONTROL)
        self.keys.wait(0.05)
        self.keys.held.add(MOUSE)
        self.keys.wait(0.5)
        self.assertEqual(self.keys.did, ["arm", "disarm"])

    def test_ctrl_after_another_key_is_a_shortcut_too(self):
        self.keys.down(0xA0)  # Shift, then Ctrl
        self.keys.down(VK_RCONTROL)
        self.keys.wait(1)
        self.assertEqual(self.keys.did, [])

    def test_a_key_up_that_never_came_blocks_nothing(self):
        self.keys.down(LETTER_C)
        self.keys.held.clear()  # it went up on the lock screen
        self.keys.down(VK_RCONTROL)
        self.keys.wait(0.5)
        self.assertEqual(self.keys.did, ["arm", "dictate"])

    def test_a_lost_release_ends_the_recording(self):
        self.keys.down(VK_RCONTROL)
        self.keys.wait(2)
        self.keys.held.clear()
        self.keys.wait(0.2)
        self.assertEqual(self.keys.did, ["arm", "dictate", "finish"])

    def test_one_lost_key_of_two_ends_the_recording(self):
        keys = FakeKeyboard(dictation="ctrl_win")
        keys.down(VK_LCONTROL)
        keys.down(0x5B)
        keys.wait(2)
        keys.held.discard(0x5B)  # Ctrl is still down
        keys.wait(0.2)
        self.assertEqual(keys.did[-2:], ["dictate", "finish"])

    def test_altgr_and_space_types_a_space(self):
        self.keys.altgr = True
        self.keys.held |= {VK_LCONTROL, 0xA5}
        self.keys.on_hotkey(ASK_ID)
        self.assertEqual(self.keys.did, ["space"])
        self.keys.altgr = False  # Right Alt is a plain Alt on this layout
        self.keys.on_hotkey(ASK_ID)
        self.assertEqual(self.keys.did, ["look"])

    def test_escape_right_after_the_request_keys_opens_nothing(self):
        for seconds in (0.05, 0.2):
            keys = FakeKeyboard()
            keys.chord()
            keys.wait(seconds)
            keys.tap(ESCAPE)
            keys.wait(1)
            keys.up(SPACE)
            self.assertNotIn("open_box", keys.did)
            self.assertFalse(keys.timer)

    def test_locking_the_pc_drops_half_a_request(self):
        self.keys.chord()
        self.keys.wait(0.5)
        self.keys.locked = True
        self.keys.wait(1.5)
        self.assertEqual(self.keys.did, ["look", "arm", "speak", "cancel"])

    def test_escape_drops_it_and_reaches_no_other_app(self):
        self.keys.down(VK_RCONTROL)
        self.keys.wait(1)
        self.assertIn((0x4000, ESCAPE), self.keys.claimed.values())
        self.keys.tap(ESCAPE)
        self.assertEqual(self.keys.did, ["arm", "dictate", "cancel"])
        self.assertEqual(self.keys.claimed, {})
        self.keys.up(VK_RCONTROL)
        self.assertEqual(self.keys.did, [])

    def test_locking_the_pc_ends_a_hands_free_dictation(self):
        self.keys.tap()
        self.keys.tap()
        self.keys.locked = True
        self.keys.wait(1.5)
        self.assertEqual(self.keys.did, ["arm", "dictate", "finish"])

    def test_an_endless_recording_is_ended_and_kept(self):
        self.keys.tap()
        self.keys.tap()
        self.keys.wait(300)
        self.assertEqual(self.keys.did, ["arm", "dictate", "finish"])

    def test_left_ctrl_is_no_dictation_key(self):
        self.keys.down(VK_LCONTROL)
        self.keys.wait(1)
        self.assertEqual(self.keys.did, [])

    def test_settings_that_say_the_same_do_not_end_a_dictation(self):
        self.keys.down(VK_RCONTROL)
        self.keys.wait(400)
        self.keys.configure(dictation="ctrl_right", ask=True)
        self.keys.up(VK_RCONTROL)
        self.assertEqual(self.keys.did, ["arm", "dictate", "finish"])

    def test_no_key_at_all(self):
        self.keys.configure(dictation=None)
        self.keys.tap()
        self.assertEqual(self.keys.did, [])


class CtrlWin(unittest.TestCase):
    def setUp(self):
        self.keys = FakeKeyboard(dictation="ctrl_win")

    def test_hold_both(self):
        self.keys.down(VK_LCONTROL)
        self.keys.down(VK_LWIN)
        self.keys.wait(1)
        self.keys.up(VK_LWIN)
        self.assertEqual(self.keys.did, ["arm", "no start menu", "dictate", "finish"])
        self.keys.up(VK_LCONTROL)
        self.assertEqual(self.keys.did, [])

    def test_ctrl_alone_and_win_alone_do_nothing(self):
        for key in (VK_LCONTROL, VK_LWIN):
            self.keys.down(key)
            self.keys.wait(1)
            self.keys.up(key)
        self.assertEqual(self.keys.did, [])

    def test_a_windows_shortcut_makes_no_recording(self):
        self.keys.down(VK_LCONTROL)
        self.keys.down(VK_LWIN)
        self.keys.down(0x27)  # Ctrl+Win+Right: next desktop
        self.keys.wait(1)
        self.assertEqual(self.keys.did, ["arm", "no start menu", "disarm"])

    def test_the_key_without_a_meaning_ends_nothing(self):
        self.keys.down(VK_LCONTROL)
        self.keys.down(VK_LWIN)
        self.keys.on_key(VK_NOTHING, True)
        self.keys.on_key(VK_NOTHING, False)
        self.keys.wait(1)
        self.assertEqual(self.keys.did, ["arm", "no start menu", "dictate"])


def keyboard_with(key, taken=()):
    keys = FakeKeyboard(dictation=None)
    keys.taken = taken
    keys.configure(dictation=key)
    return keys


class OwnKey(unittest.TestCase):
    """A dictation key that the user picked."""

    F9, D, SHIFT, ALT, RIGHT_ALT, F23 = 0x78, 0x44, 0xA0, 0xA4, 0xA5, 0x86
    COPILOT = (12, 0x86)

    def test_a_single_key_dictates_and_reaches_no_other_app(self):
        keys = keyboard_with("120")
        self.assertIn((0x4000, self.F9), keys.claimed.values())
        self.assertEqual(keys.hooks, [])
        keys.down(self.F9)
        keys.wait(1)
        keys.up(self.F9)
        self.assertEqual(keys.did, ["arm", "dictate", "finish"])
        self.assertFalse(keys.timer)

    def test_two_taps_of_it_are_hands_free(self):
        keys = keyboard_with("120")
        keys.tap(self.F9)
        keys.tap(self.F9)
        keys.wait(5)
        self.assertEqual(keys.did, ["arm", "dictate"])
        keys.tap(self.F9)
        self.assertEqual(keys.did, ["finish"])

    def test_a_key_that_only_the_hotkey_told_about(self):
        keys = keyboard_with("17+16+68")
        keys.held |= {VK_LCONTROL, self.SHIFT, self.D}  # the news about Ctrl and Shift comes late
        keys.on_hotkey(DICTATION_ID)
        keys.on_key(VK_LCONTROL, True)
        keys.on_key(self.SHIFT, True)
        keys.on_key(self.D, True)
        keys.wait(1)
        self.assertEqual(keys.did, ["arm", "dictate"])
        keys.up(self.D)
        self.assertEqual(keys.did, ["finish"])

    def test_a_hotkey_that_comes_after_the_tap_starts_nothing(self):
        keys = keyboard_with("120")
        keys.tap(self.F9)
        keys.on_hotkey(DICTATION_ID)
        keys.wait(1)
        self.assertEqual(keys.did, ["arm", "disarm"])

    def test_letting_go_of_ctrl_first_types_no_letter(self):
        keys = keyboard_with("17+16+68")
        for key in (VK_LCONTROL, self.SHIFT, self.D):
            keys.down(key)
        keys.wait(1)
        keys.up(VK_LCONTROL)
        self.assertEqual(keys.did, ["arm", "dictate", "finish"])
        self.assertIn((4, self.D), keys.claimed.values())
        self.assertIn((0, self.D), keys.claimed.values())
        keys.up(self.SHIFT)
        keys.up(self.D)
        self.assertEqual(set(keys.claimed), {DICTATION_ID})
        self.assertFalse(keys.timer)

    def test_a_lost_release_gives_the_letter_back(self):
        keys = keyboard_with("17+16+68")
        for key in (VK_LCONTROL, self.SHIFT, self.D):
            keys.down(key)
        keys.wait(1)
        keys.held.clear()
        keys.wait(0.2)
        self.assertEqual(set(keys.claimed), {DICTATION_ID})
        self.assertEqual(keys.did[-1], "finish")

    def test_the_letter_alone_is_a_letter(self):
        keys = keyboard_with("17+16+68")
        keys.tap(self.D)
        keys.wait(1)
        self.assertEqual(keys.did, [])
        self.assertEqual(set(keys.claimed), {DICTATION_ID})

    def test_the_copilot_key_works_though_windows_has_it(self):
        keys = keyboard_with("91+16+134", taken=[self.COPILOT])
        self.assertEqual(keys.hooks, [True])
        for key in (VK_LWIN, self.SHIFT, self.F23):
            keys.down(key)
        self.assertNotIn(self.F23, keys.held)  # Windows never hears of it
        keys.wait(2)
        self.assertEqual(keys.did, ["arm", "no start menu", "dictate"])
        for key in (self.F23, self.SHIFT, VK_LWIN):
            keys.up(key)
        self.assertEqual(keys.did, ["finish"])

    def test_two_taps_of_the_copilot_key_are_hands_free(self):
        keys = keyboard_with("91+16+134", taken=[self.COPILOT])
        for _ in range(2):
            for key in (VK_LWIN, self.SHIFT, self.F23):
                keys.down(key)
            keys.wait(0.05)
            for key in (self.F23, self.SHIFT, VK_LWIN):
                keys.up(key)
            keys.wait(0.05)
        keys.wait(3)
        self.assertEqual([did for did in keys.did if did != "no start menu"], ["arm", "dictate"])

    def test_the_hook_leaves_every_other_key_alone(self):
        keys = keyboard_with("91+16+134", taken=[self.COPILOT])
        for key in (LETTER_C, VK_LWIN, self.SHIFT, ESCAPE):
            self.assertFalse(keys.on_hooked(key, True))
            self.assertFalse(keys.on_hooked(key, False))
        self.assertFalse(keys.on_hooked(self.F23, True))  # without Windows and Shift

    def test_a_hook_that_windows_took_away_comes_back_and_no_word_is_lost(self):
        keys = keyboard_with("91+16+134", taken=[self.COPILOT])
        for key in (VK_LWIN, self.SHIFT, self.F23):  # nothing asks the hook
            keys.held.add(key)
            keys.on_raw(key, True)
        keys.wait(2)
        for key in (self.F23, self.SHIFT, VK_LWIN):
            keys.held.discard(key)
            keys.on_raw(key, False)
        self.assertEqual(keys.did, ["arm", "no start menu", "dictate", "finish"])
        self.assertEqual(keys.hooks, [True, False, True])

    def test_raw_input_does_not_repeat_what_the_hook_told(self):
        keys = keyboard_with("91+16+134", taken=[self.COPILOT])
        for key in (VK_LWIN, self.SHIFT, self.F23):
            keys.down(key)
        keys.on_raw(self.F23, True)
        keys.wait(1)
        keys.up(self.F23)
        keys.on_raw(self.F23, True)  # late
        keys.on_raw(self.F23, False)
        keys.wait(1)
        self.assertEqual(keys.did, ["arm", "no start menu", "dictate", "finish"])
        self.assertEqual(keys.hooks, [True])

    def test_another_choice_takes_the_hook_away(self):
        keys = keyboard_with("91+16+134", taken=[self.COPILOT])
        keys.configure(dictation="ctrl_win")
        self.assertEqual(keys.hooks, [True, False])
        self.assertEqual(keys.claimed, {})

    def test_right_alt_works_where_it_is_altgr(self):
        keys = keyboard_with("165")
        for _ in range(2):
            keys.down(VK_LCONTROL)  # Windows presses this one
            keys.down(self.RIGHT_ALT)
            keys.wait(0.05)
            keys.up(VK_LCONTROL)
            keys.up(self.RIGHT_ALT)
        self.assertEqual([did for did in keys.did if did != "no start menu"], ["arm", "dictate"])

    def test_the_request_keys_still_work_with_space_in_the_dictation_key(self):
        keys = keyboard_with("17+32")
        keys.configure(ask=False)
        keys.configure(ask=True)
        keys.chord()
        keys.wait(0.05)
        keys.up(SPACE)
        self.assertEqual(keys.did, ["look", "open_box"])


class Record(unittest.TestCase):
    """The user presses the keys to pick them."""

    def setUp(self):
        self.keys = FakeKeyboard()
        self.heard = []
        self.keys.record(lambda pressed, up: self.heard.append((set(pressed), up)))

    def test_keys_together_come_as_one_and_reach_no_app(self):
        for key in (VK_LCONTROL, VK_LWIN, 0x78):
            self.keys.down(key)
        self.assertEqual(self.keys.held, set())
        for key in (0x78, VK_LCONTROL, VK_LWIN):
            self.keys.up(key)
        self.assertEqual(self.heard[2], ({VK_LCONTROL, VK_LWIN, 0x78}, False))
        self.assertEqual(self.heard[-1], ({VK_LCONTROL, VK_LWIN, 0x78}, True))
        self.assertEqual(self.keys.did, [])

    def test_the_next_press_starts_again(self):
        self.keys.tap(LETTER_C)
        self.keys.tap(0x78)
        self.assertEqual(self.heard[-1], ({0x78}, True))

    def test_the_old_key_does_not_dictate_meanwhile_and_does_afterwards(self):
        self.keys.tap(VK_RCONTROL, 1)
        self.assertEqual(self.keys.did, [])
        self.keys.record(None)
        self.assertEqual(self.keys.hooks, [True, False])
        self.keys.down(VK_RCONTROL)
        self.keys.wait(1)
        self.assertEqual(self.keys.did, ["arm", "dictate"])

    def test_it_ends_by_itself(self):
        self.keys.wait(31)
        self.assertEqual(self.heard, [(set(), True)])
        self.assertEqual(self.keys.hooks, [True, False])
        self.assertFalse(self.keys.timer)

    def test_a_key_that_windows_let_through_goes_up_there_too(self):
        self.keys.down(VK_LWIN)
        self.keys.held.add(VK_LWIN)
        self.assertFalse(self.keys.on_hooked(VK_LWIN, False))  # or Windows holds it for good
        self.assertEqual(self.heard[-1], ({VK_LWIN}, True))

    def test_a_key_that_was_down_before_goes_up_for_its_app(self):
        self.assertFalse(self.keys.on_hooked(0x0D, False))


class Chords(unittest.TestCase):
    def test_what_the_user_pressed_gets_the_name_on_the_key(self):
        for pressed, spec, name in (
            ({0xA3}, "ctrl_right", "Right Ctrl"),
            ({0xA3, 0x5B}, "ctrl_win", "Ctrl+Win"),
            ({0x5B, 0xA0, 0x86}, "91+16+134", "Copilot"),
            ({0xA5}, "165", "Right Alt"),
            ({0x78}, "120", "F9"),
            ({0xA2, 0xA1, 0x44}, "17+16+68", "Ctrl+Shift+D"),
        ):
            with self.subTest(name):
                self.assertEqual(chord.spec_of(pressed), spec)
                self.assertEqual(chord.name_of(spec), name)
                self.assertEqual(chord.problem(spec), "")
                self.assertTrue(chord.parse(spec).complete(pressed))

    def test_keys_that_would_get_in_the_way_are_refused(self):
        for pressed in ({0x44}, {0xA0, 0x44}, {0x20}, {0x14}, {ESCAPE}, {0xA2, 0x56}, {0xA4, 0x09},
                        {0xA2, 0xA4, 0x20}, {0x44, 0x46}):
            with self.subTest(pressed):
                self.assertTrue(chord.problem(chord.spec_of(pressed)))

    def test_a_setting_nobody_can_use_is_the_default(self):
        for saved in ("", "17+17", "0", "999", "x", "68", 5, None, ["120"]):
            with self.subTest(saved):
                self.assertEqual(raw_config.dictation_key({"dictation_key": saved}), "ctrl_right")
        self.assertEqual(raw_config.dictation_key({"dictation_key": "120"}), "120")


class RequestKeys(unittest.TestCase):
    def setUp(self):
        self.keys = FakeKeyboard()

    def test_a_tap_opens_the_box_and_the_microphone_stays_off(self):
        self.keys.chord()
        self.keys.wait(0.09)
        self.keys.up(SPACE)
        self.assertEqual(self.keys.did, ["look", "open_box"])

    def test_a_hold_listens(self):
        self.keys.chord()
        self.keys.wait(1)
        self.assertEqual(self.keys.did, ["look", "arm", "speak"])
        self.keys.up(SPACE)
        self.assertEqual(self.keys.did, ["finish"])

    def test_space_types_nothing_while_the_chord_comes_up(self):
        self.keys.chord()
        self.keys.wait(0.5)
        self.keys.up(VK_LCONTROL)
        self.keys.up(0xA4)
        self.assertIn((0, SPACE), self.keys.claimed.values())
        self.assertEqual(self.keys.did, ["look", "arm", "speak"])
        self.keys.up(SPACE)
        self.assertEqual(self.keys.did, ["finish"])
        self.assertEqual(self.keys.claimed, {})

    def test_right_ctrl_in_the_chord_is_a_request(self):
        self.keys.down(VK_RCONTROL)
        self.keys.down(0xA4)
        self.keys.held.add(SPACE)
        self.keys.on_hotkey(ASK_ID)
        self.keys.wait(0.5)
        self.keys.up(SPACE)
        self.keys.up(VK_RCONTROL)
        self.assertEqual(self.keys.did, ["arm", "disarm", "look", "arm", "speak", "finish"])

    def test_the_request_keys_do_not_break_a_hands_free_dictation(self):
        self.keys.tap()
        self.keys.tap()
        self.keys.chord()
        self.keys.up(SPACE)
        self.assertEqual(self.keys.did, ["arm", "dictate"])
        self.assertIs(self.keys.gestures.state, State.LOCKED)

    def test_turning_requests_off_gives_the_keys_back(self):
        self.keys.configure(ask=False)
        self.keys.configure(ask=True)
        self.assertIn(ASK_ID, self.keys.claimed)
        self.keys.configure(ask=False)
        self.assertEqual(self.keys.claimed, {})
        self.assertFalse(self.keys.ask_failed)


class RawKeys(unittest.TestCase):
    def test_left_and_right_are_told_apart(self):
        self.assertEqual(key_of(0x11, 0x1D, 2), (VK_RCONTROL, True))
        self.assertEqual(key_of(0x11, 0x1D, 3), (VK_RCONTROL, False))
        self.assertEqual(key_of(0x11, 0x1D, 0), (VK_LCONTROL, True))
        self.assertEqual(key_of(0x10, 0x36, 0), (0xA1, True))
        self.assertIsNone(key_of(0xFF, 0x1D, 4))


class FakeMic:
    made = []

    def __init__(self, on_sound):
        self.say = on_sound
        self.speech = True
        self.peak = 4000
        self.quiet_blocks = 0
        self.delay = 0.04
        self.stopped = False
        FakeMic.made.append(self)

    def start(self):
        if FakeMic.broken:
            raise pc_mic.MicError("no")

    def stop(self):
        self.stopped = True


class FakeSink:
    min_frames = 2

    def __init__(self):
        self.packets = []
        self.flushed = 0

    def write(self, packet):
        self.packets.append(packet)

    def ending(self):
        self.ended_after = len(self.packets)

    def flush(self):
        self.flushed += 1


class Overlap(RuntimeError):
    overlap = True


class FakeControl:
    def __init__(self):
        self.did = []
        self.busy = False

    def press(self, stops_task=True, window=None):
        if self.busy:
            raise Overlap()
        self.window = window
        self.did.append("press")

    def press_edit(self, look=None):
        self.did.append(("press_edit", look))
        return True

    def finish_look(self, look):
        self.did.append("finish_look")

    def release(self):
        self.did.append("release")

    def abort(self):
        self.did.append("abort")


class Frames:
    """Every block of sound is one packet."""

    def feed(self, sound):
        return [sound]

    def finish(self):
        return [b"end"]


class Look:
    own = False


class PcVoiceTests(unittest.TestCase):
    def setUp(self):
        FakeMic.made, FakeMic.broken = [], False
        self.sink, self.control = FakeSink(), FakeControl()
        self.notices, self.boxes, self.found, self.waits = [], [], [], []
        self.look = Look()
        self.coming = False
        self.voice = PcVoice(
            look=lambda: self.look, open_box=self.boxes.append, notify=self.notices.append,
            starting=lambda: self.waits.append(1), mic_found=self.found.append,
            coming=lambda: self.coming, mic=FakeMic, encoder=Frames, log=lambda *_: None)
        self.voice.attach(self.sink, self.control)
        self.addCleanup(self.voice.close)

    def settle(self):
        done = threading.Event()
        self.voice._put(done.set)
        self.assertTrue(done.wait(3))

    def record(self, start, *sounds):
        self.voice.arm()
        self.settle()
        FakeMic.made[-1].say(b"before")
        start()
        self.settle()
        for sound in sounds:
            FakeMic.made[-1].say(sound)

    def test_what_was_said_before_the_key_was_certain_is_kept(self):
        self.record(self.voice.dictate, b"one", b"two")
        self.voice.finish()
        self.settle()
        self.assertEqual(self.sink.packets, [b"before", b"one", b"two", b"end"])
        self.assertEqual(self.control.did, ["press", "release"])
        self.assertEqual(self.sink.flushed, 1)
        self.assertTrue(FakeMic.made[-1].stopped)

    def test_the_last_word_is_not_cut(self):
        self.record(self.voice.dictate, b"one")
        self.voice.finish()
        time.sleep(0.03)
        FakeMic.made[-1].say(b"tail")
        self.settle()
        self.assertIn(b"tail", self.sink.packets)
        self.assertEqual(self.sink.ended_after, 2)  # said as soon as the key was up

    def test_nobody_waits_for_a_last_word_after_a_pause(self):
        self.record(self.voice.dictate, b"one", b"two")
        FakeMic.made[-1].quiet_blocks = 8
        began = time.monotonic()
        self.voice.finish()
        self.settle()
        self.assertLess(time.monotonic() - began, 0.08)
        self.assertEqual(self.control.did, ["press", "release"])

    def test_a_word_that_windows_still_holds_after_a_pause_is_kept(self):
        self.record(self.voice.dictate, b"one", b"two")
        FakeMic.made[-1].quiet_blocks = 8
        self.voice.finish()
        time.sleep(0.02)
        FakeMic.made[-1].quiet_blocks = 0
        FakeMic.made[-1].say(b"late")
        time.sleep(0.04)
        FakeMic.made[-1].say(b"word")
        self.settle()
        self.assertEqual(self.sink.packets[-3:], [b"late", b"word", b"end"])

    def test_a_soft_last_syllable_after_a_pause_is_kept(self):
        # Two soft blocks and then louder ones, all below or near the limit for speech.
        def block(level):
            return (np.random.default_rng(1).normal(size=320) * level).astype("<i2").tobytes()

        class Mic(pc_mic.PcMic):
            def __init__(self, on_sound):
                super().__init__(on_sound, open_stream=lambda callback: None)
                FakeMic.made.append(self)
                self.say = lambda sound: self._block(sound, 320, None, None)

        self.voice._new_mic = Mic
        self.record(self.voice.dictate, *([block(2000)] * 20 + [block(8)] * 8))
        self.settle()
        mic = FakeMic.made[-1]
        self.assertGreaterEqual(mic.quiet_blocks, 8)
        mic.delay = 0.04
        self.voice.finish()
        late = [block(level) for level in (90, 90, 230, 230, 230)]
        for sound in late:
            time.sleep(0.015)
            mic.say(sound)
        self.settle()
        self.assertEqual(self.sink.packets[-6:-1], late)

    def test_a_press_that_comes_while_the_last_one_ends_is_not_lost(self):
        self.record(self.voice.dictate, b"one", b"two")
        self.voice.finish()
        time.sleep(0.03)
        self.voice.arm()
        self.voice.dictate()
        self.settle()
        time.sleep(0.2)
        self.settle()
        self.assertEqual(self.control.did, ["press", "release", "press"])
        self.assertEqual(len(FakeMic.made), 2)

    def test_cancel_sends_nothing(self):
        self.record(self.voice.dictate, b"one")
        self.voice.cancel()
        self.settle()
        self.assertEqual(self.control.did, ["press", "abort"])
        self.assertEqual(self.sink.flushed, 0)

    def test_a_short_silent_hold_ends_without_a_word(self):
        self.record(self.voice.dictate, b"one", b"two")
        FakeMic.made[-1].speech = False
        self.voice.finish()
        self.settle()
        self.assertEqual(self.control.did, ["press", "abort"])
        self.assertEqual(self.notices, [])

    def test_a_muted_microphone_is_named(self):
        self.record(self.voice.dictate, b"one", b"two")
        FakeMic.made[-1].peak = 0
        self.voice.finish()
        self.settle()
        self.assertEqual(self.notices, [MUTED_TEXT])
        self.assertEqual(self.control.did, ["press", "abort"])

    def test_no_microphone_is_said_once_for_each_press(self):
        FakeMic.broken = True
        self.voice.arm()
        self.voice.dictate()
        self.voice.finish()
        self.settle()
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(self.found, [False])
        self.assertEqual(self.control.did, [])

    def test_an_arm_that_leads_nowhere_says_nothing(self):
        FakeMic.broken = True
        self.voice.arm()
        self.voice.disarm()
        self.settle()
        self.assertEqual(self.notices, [])

    def test_a_refused_press_closes_the_microphone(self):
        self.control.busy = True
        self.record(self.voice.dictate, b"one")
        self.voice.finish()
        self.settle()
        self.assertTrue(FakeMic.made[-1].stopped)
        self.assertEqual((self.sink.packets, self.sink.flushed), ([], 0))

    def test_before_the_session_is_there_it_says_so(self):
        self.voice.attach(None, None)
        self.voice.arm()
        self.voice.dictate()
        self.settle()
        self.assertEqual(self.waits, [1])

    def while_passport_loads(self):
        self.coming = True
        self.voice.attach(None, None)
        self.record(self.voice.dictate, b"one", b"two")
        self.settle()
        self.assertEqual((self.waits, self.control.did), ([], []))

    def test_a_dictation_goes_on_once_passport_is_loaded(self):
        self.while_passport_loads()
        self.voice.attach(self.sink, self.control)
        self.settle()
        FakeMic.made[-1].say(b"three")
        self.voice.finish()
        self.settle()
        self.assertEqual(self.sink.packets, [b"before", b"one", b"two", b"three", b"end"])
        self.assertEqual(self.control.did, ["press", "release"])

    def test_the_words_belong_to_the_window_where_the_key_was_pressed(self):
        with mock.patch("bridge.pc_voice.foreground", lambda: 7):
            self.while_passport_loads()
        with mock.patch("bridge.pc_voice.foreground", lambda: 9):
            self.voice.finish()
            self.voice.attach(self.sink, self.control)
            self.settle()
        self.assertEqual((self.control.did, self.control.window), (["press", "release"], 7))

    def test_words_that_ended_before_passport_was_loaded_are_kept(self):
        self.while_passport_loads()
        self.voice.finish()
        self.settle()
        self.assertTrue(FakeMic.made[-1].stopped)
        self.voice.arm()  # Right Ctrl in a shortcut must not cost them
        self.voice.cancel()
        self.voice.disarm()
        self.voice.attach(self.sink, self.control)
        self.settle()
        self.assertEqual(self.sink.packets, [b"before", b"one", b"two", b"end"])
        self.assertEqual((self.control.did, self.sink.flushed), (["press", "release"], 1))
        self.record(self.voice.dictate, b"next")
        self.settle()
        self.assertEqual(self.sink.packets[-2:], [b"before", b"next"])

    def test_words_that_nobody_comes_for_are_dropped_and_said(self):
        with mock.patch("bridge.pc_voice.WAIT_SECONDS", 0.05):
            self.while_passport_loads()
            self.voice.finish()
            self.settle()
            time.sleep(0.2)
            self.settle()
        self.assertEqual(self.waits, [1])
        self.voice.attach(self.sink, self.control)
        self.settle()
        self.assertEqual(self.control.did, [])

    def test_a_dictation_that_was_dropped_before_passport_was_loaded_stays_dropped(self):
        self.while_passport_loads()
        self.voice.cancel()
        self.voice.attach(self.sink, self.control)
        self.settle()
        self.assertEqual((self.control.did, self.sink.packets), ([], []))

    def test_a_spoken_request_is_about_what_was_in_front(self):
        self.voice.look()
        self.record(self.voice.speak, b"one", b"two")
        self.voice.finish()
        self.settle()
        self.assertEqual(self.control.did, [("press_edit", self.look), "finish_look", "release"])

    def test_a_tap_opens_the_box_about_what_was_in_front(self):
        self.voice.look()
        self.voice.open_box()
        end = time.monotonic() + 3
        while not self.boxes and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(self.boxes, [self.look])
        self.assertEqual(FakeMic.made, [])


class Microphone(unittest.TestCase):
    def tone(self, seconds, loudness=8000):
        steps = np.arange(int(16000 * seconds))
        return (np.sin(steps * 0.1) * loudness).astype("<i2").tobytes()

    def test_packets_are_like_the_passports(self):
        from bridge.protocol import MAX_AUDIO_BYTES

        frames = pc_mic.OpusFrames()
        sound, packets = self.tone(1.0), []
        for at in range(0, len(sound), 640):
            packets += frames.feed(sound[at:at + 640])
        packets += frames.finish()
        self.assertIn(len(packets), (17, 18))
        self.assertTrue(all(0 < len(packet) <= MAX_AUDIO_BYTES for packet in packets))

    def test_the_receiver_hears_what_was_said(self):
        from bridge.audio import create_opus_decoder

        frames = pc_mic.OpusFrames()
        packets = frames.feed(self.tone(1.0)) + frames.finish()
        decoder = create_opus_decoder()
        heard = np.frombuffer(b"".join(decoder.decode(packet) for packet in packets), dtype="<i2")
        self.assertGreater(int(np.abs(heard[4000:12000]).max()), 5000)

    def test_it_says_where_the_sound_ends(self):
        from bridge.audio import create_opus_decoder

        frames, decoder = pc_mic.OpusFrames(), create_opus_decoder()
        rng = np.random.default_rng(1)
        packets = frames.feed((rng.normal(size=20000) * 3000).astype("<i2").tobytes())
        ends = frames.samples
        packets += frames.finish()
        heard = np.frombuffer(b"".join(map(decoder.decode, packets)), "<i2").astype("f4")
        self.assertGreater(np.abs(heard[ends - 320 : ends]).mean(), 500)
        self.assertLess(np.abs(heard[ends + 80 :]).mean(), 100)

    def test_a_silent_room_is_no_speech_and_a_voice_is(self):
        mic = pc_mic.PcMic(lambda sound: None, open_stream=lambda callback: None)
        room = (np.random.default_rng(1).normal(0, 25, 320)).astype("<i2").tobytes()
        for _ in range(20):
            mic._block(room, 320, None, None)
        self.assertFalse(mic.speech)
        self.assertGreater(mic.peak, pc_mic.SILENT_PEAK)
        for _ in range(3):
            mic._block(self.tone(0.02, 3000), 320, None, None)
        self.assertTrue(mic.speech)

    def test_nothing_arrives_after_stop(self):
        heard = []
        mic = pc_mic.PcMic(heard.append, open_stream=lambda callback: None)
        mic.start()
        mic.stop()
        mic._block(b"\0" * 640, 320, None, None)
        self.assertEqual(heard, [])


class Texts(unittest.TestCase):
    def setUp(self):
        before = dict(controls._state)
        self.addCleanup(lambda: controls._state.update(before))
        controls.update(device=False, voice=False, typing=False, dictation="ctrl_right")

    def test_the_ready_line_names_only_what_works(self):
        self.assertEqual(controls.ready_text(), "")
        self.assertFalse(controls.usable())
        controls.update(typing=True)
        self.assertIn("Press Ctrl+Alt+Space and type", controls.ready_text())
        controls.update(voice=True)
        self.assertTrue(controls.ready_text().startswith("Hold Right Ctrl and talk."))
        controls.update(dictation="off")
        self.assertTrue(controls.ready_text().startswith("Hold Ctrl+Alt+Space and ask"))
        controls.update(dictation="ctrl_win", device=True)
        self.assertTrue(controls.ready_text().startswith("Hold \u25b2 on the Passport, or Ctrl+Win, and"))

    def test_the_table_has_every_way_in_and_only_those(self):
        def keys():
            return [names for names, _meaning in controls.help_rows()]

        self.assertEqual(keys(), [])
        controls.update(typing=True)
        self.assertEqual(keys(), [("Ctrl+Alt+Space",), ("Ctrl+Alt+/",)])
        self.assertNotIn("say", controls.help_rows()[0][1])
        controls.update(voice=True)
        self.assertEqual(keys(), [("Right Ctrl",), ("Ctrl+Alt+Space",), ("Ctrl+Alt+/",), ("Esc",)])
        controls.update(device=True)
        self.assertEqual(keys(), [("up", "Right Ctrl"), ("down", "Ctrl+Alt+Space"), ("Ctrl+Alt+/",),
                                  ("Esc",), ("OK",)])
        controls.update(voice=False)  # no microphone on the PC
        self.assertIn("Hold ▼ to say", controls.help_rows()[1][1])
        controls.update(typing=False, dictation="off")
        self.assertEqual(keys(), [])  # only the Passport is left, and the window has its buttons

    def test_texts_for_the_buttons_name_the_keys_instead(self):
        text = "Hold \u25bc and say it again."
        self.assertEqual(controls.in_words(text), text)
        controls.update(voice=True, typing=True)
        self.assertEqual(controls.in_words(text), "Hold Ctrl+Alt+Space and say it again.")
        controls.update(device=True)
        self.assertEqual(controls.in_words(text), text)


if __name__ == "__main__":
    unittest.main()
