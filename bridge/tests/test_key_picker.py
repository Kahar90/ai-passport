"""The window where the user presses the keys for dictation."""

import unittest

from bridge.key_picker import AWAY, SAVED
from bridge.ui import Ui

F9, LETTER_D, ESCAPE = 0x78, 0x44, 0x1B


class KeyPickerTests(unittest.TestCase):
    def setUp(self):
        self.ui = Ui()
        self.ui.post = lambda work: work()
        self.addCleanup(self.ui.root.destroy)
        self.listener = None
        self.chosen = []
        self.ui.show_key_picker("ctrl_right", self.record, self.chosen.append)
        self.window = self.ui._key_picker

    def record(self, heard):
        self.listener = heard

    def press(self, *keys):
        self.listener(frozenset(keys), False)
        if self.listener is not None:
            self.listener(frozenset(keys), True)

    def test_it_shows_the_key_of_now_and_listens(self):
        self.assertEqual(self.window.shown.cget("text"), "Right Ctrl")
        self.assertIsNotNone(self.listener)

    def test_a_key_is_saved_once_it_is_up(self):
        self.listener(frozenset((F9,)), False)
        self.assertEqual((self.window.shown.cget("text"), self.chosen), ("F9", []))
        self.listener(frozenset((F9,)), True)
        self.assertEqual(self.chosen, ["120"])
        self.assertIsNone(self.listener)  # the keys belong to the apps again
        self.assertEqual(self.window.note.cget("text"), SAVED)
        self.assertEqual(self.window.finish.text, "Done")

    def test_a_key_for_typing_is_refused_and_the_next_one_counts(self):
        self.press(LETTER_D)
        self.assertEqual(self.chosen, [])
        self.assertIn("for typing", self.window.note.cget("text"))
        self.press(F9)
        self.assertEqual(self.chosen, ["120"])

    def test_choose_another(self):
        self.press(F9)
        self.window.again.invoke()
        self.press(0x79)
        self.assertEqual(self.chosen, ["120", "121"])

    def test_escape_and_a_long_wait_close_it_and_change_nothing(self):
        for keys in ((ESCAPE,), ()):
            self.ui.show_key_picker("ctrl_right", self.record, self.chosen.append)
            self.press(*keys)
            self.assertIsNone(self.ui._key_picker)
            self.assertIsNone(self.listener)
        self.assertEqual(self.chosen, [])

    def test_another_window_in_front_gets_its_keys(self):
        self.window.top.focus_displayof = lambda: None
        self.window._follow_focus()
        self.assertIsNone(self.listener)
        self.assertEqual(self.window.note.cget("text"), AWAY)
        self.window.top.focus_displayof = lambda: self.window.finish
        self.window._follow_focus()
        self.assertIsNotNone(self.listener)

    def test_a_press_counts_when_the_key_opens_a_window_of_its_own(self):
        copilot = frozenset((0x5B, 0xA0, 0x86))
        self.listener(copilot, False)
        self.window.top.focus_displayof = lambda: None  # Search is in front now
        self.window._follow_focus()
        self.listener(copilot, True)
        self.assertEqual(self.chosen, ["91+16+134"])
        self.assertIsNone(self.listener)
        self.assertEqual(self.window.note.cget("text"), SAVED)

    def test_the_other_window_gets_its_keys_after_a_press_that_was_refused(self):
        self.listener(frozenset((LETTER_D,)), False)
        self.window.top.focus_displayof = lambda: None
        self.window._follow_focus()
        self.listener(frozenset((LETTER_D,)), True)
        self.window.top.update_idletasks()
        self.assertIsNone(self.listener)


if __name__ == "__main__":
    unittest.main()
