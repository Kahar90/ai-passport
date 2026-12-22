import time
import tkinter as tk
import unittest

from bridge.ask_box import MAX_LINES, PASTE_CHARS, AskBox, clean_paste, paste_marker


class PasteTests(unittest.TestCase):
    def test_line_ends_and_control_characters(self):
        self.assertEqual(clean_paste("a\r\nb\rc\x00\x07\td"), "a\nb\nc\td")

    def test_marker(self):
        self.assertEqual(paste_marker("a\nb"), "[Pasted text, 2 lines]")
        self.assertEqual(paste_marker("x" * 2000, 2), "[Pasted text 2, 2,000 characters]")


class AskBoxTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError:
            self.skipTest("no display for tkinter")
        self.root.geometry("300x300+-2000+0")
        self.changes = 0
        self.heights = []
        self.box = AskBox(self.root, self.changed, self.grew, "gray", width=1, font=("Segoe UI", 11))
        self.box.pack(fill="x")
        self.root.update()

    def tearDown(self):
        self.root.destroy()

    def changed(self):
        self.changes += 1

    def grew(self):
        self.heights.append(int(self.box.cget("height")))

    def test_grows_with_the_text_and_shrinks_again(self):
        self.box.paste_text("one\ntwo\nthree")
        self.root.update()
        self.assertEqual(self.heights, [3])
        self.box.paste_text("\nmore" * 9)
        self.root.update()
        self.assertEqual(self.heights[-1], MAX_LINES)
        self.box.clear()
        self.root.update()
        self.assertEqual((self.heights[-1], self.box.value), (1, ""))
        self.assertGreaterEqual(self.changes, 3)

    def test_a_long_line_wraps(self):
        self.box.paste_text("a few words again and again " * 5)
        self.root.update()
        self.assertGreater(self.heights[-1], 1)

    def test_big_pastes_show_as_markers_and_are_sent_in_full(self):
        big = "word \U0001f389 " * 4000
        other = "line\n" * 100
        started = time.monotonic()
        self.box.insert("insert", "Shorten ")
        self.box.paste_text(big)
        self.box.insert("insert", " and ")
        self.box.paste_text(other)
        self.box.paste_text(big)
        self.root.update()
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertLess(len(self.box.shown), 150)
        self.assertEqual(self.box.value, f"Shorten {big} and {other}{big}")

    def test_an_edited_marker_is_plain_text(self):
        self.box.paste_text("x" * (PASTE_CHARS + 1))
        self.box.delete("end-2c")
        self.assertEqual(self.box.value, "[Pasted text, 3,001 characters")

    def test_paste_replaces_the_selection(self):
        self.box.insert("insert", "one two")
        self.box.tag_add("sel", "1.0", "1.3")
        self.box.mark_set("insert", "1.3")
        self.box.paste_text("three")
        self.assertEqual(self.box.value, "three two")

    def test_nothing_goes_in_while_waiting(self):
        self.box.set_waiting(True)
        self.box.paste_text("late")
        self.assertEqual(self.box.value, "")
        self.box.clear()
        self.assertEqual(self.box.cget("state"), "disabled")

    def press(self, *names):
        self.box.focus_force()
        self.root.update()
        for name in names:
            self.box.event_generate("<KeyPress>", keysym=name)
            self.box.event_generate("<KeyRelease>", keysym=name)
        self.root.update()

    def test_up_and_down_walk_through_recent_requests(self):
        self.box.recent = lambda: ["newest", "older"]
        self.box.insert("insert", "my draft")
        seen = []
        for key in ("Up", "Up", "Up", "Down", "Down"):
            self.press(key)
            seen.append(self.box.value)
        self.assertEqual(seen, ["newest", "older", "older", "newest", "my draft"])

    def test_an_edited_request_becomes_the_draft(self):
        self.box.recent = lambda: ["newest", "older"]
        self.press("Up")
        self.box.insert("end", " again")
        self.press("Up")
        self.assertEqual(self.box.value, "newest")
        self.press("Down")
        self.assertEqual(self.box.value, "newest again")

    def test_up_moves_the_cursor_first_in_several_lines(self):
        self.box.recent = lambda: ["newest"]
        self.box.insert("insert", "one\ntwo")
        self.press("Up")
        self.assertEqual(self.box.value, "one\ntwo")
        self.press("Up")
        self.assertEqual(self.box.value, "newest")

    def test_backspace_in_an_empty_box_only_on_purpose(self):
        dropped = []
        self.box.on_backspace = lambda: dropped.append(1)
        self.press("BackSpace")
        self.assertEqual(dropped, [1])
        self.box.insert("insert", "ab")
        self.root.update()
        self.press("BackSpace", "BackSpace", "BackSpace")  # one too many
        self.assertEqual((self.box.value, dropped), ("", [1]))
        self.box._emptied -= 5
        self.box.event_generate("<KeyPress>", keysym="BackSpace")
        self.box.event_generate("<KeyPress>", keysym="BackSpace")  # held down
        self.assertEqual(dropped, [1, 1])


if __name__ == "__main__":
    unittest.main()
