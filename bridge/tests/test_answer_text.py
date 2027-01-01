"""How an answer looks in the panel, and what Copy gives."""

from __future__ import annotations

import time
import tkinter as tk
import unittest
from types import SimpleNamespace

from bridge.ask import AnswerBlock, AskConversation, AskResult, AskTurn, answer_blocks, answer_spans, plain_answer
from bridge.ask_panel import (
    AskPanel,
    PanelView,
    reads_right_to_left,
    reduce,
    right_to_left,
    shown_block,
    shown_question,
    table_widths,
    wrap_points,
    wrap_words,
)
from bridge.onboarding import SetupController
from bridge.ui import Ui


class PlainAnswerTests(unittest.TestCase):
    def check(self, *pairs):
        for text, plain in pairs:
            with self.subTest(text=text):
                self.assertEqual(plain_answer(text), plain)

    def test_markers_that_models_use(self):
        self.check(
            ("It is *very* good", "It is very good"),
            ("> Dear all,\n> thanks", "Dear all,\nthanks"),
            ("One\n\n---\n\nTwo", "One\n\nTwo"),
            ("+ a\n- b\n* c", "\u2022 a\n\u2022 b\n\u2022 c"),
            ("- [ ] open\n- [x] done", "\u2610 open\n\u2611 done"),
            ("a<br>b<br/>c", "a\nb\nc"),
            ("a\n\n\n\nb  ", "a\n\nb"),
            ("See [the docs](https://a.b/c_d).", "See the docs (https://a.b/c_d)."),
            ("[a.b](https://a.b)", "a.b (https://a.b)"),
            ("[https://a.b](https://a.b)", "https://a.b"),
            ("**[Docs](https://a.b)** now", "Docs (https://a.b) now"),
        )
        self.assertIn(("Docs (https://a.b)", True), answer_spans("**[Docs](https://a.b)** now"))

    def test_words_that_only_look_like_markers_stay(self):
        for text in (
            "5 * 3 * 2 = 30", "a*b*c", "2**3**4", "a > b", ">5 users", "__init__ my_file_name",
            "It costs $5 to $10", "$5_000 or $10_000", "Price: 5*", "C:\\pi\\times",
        ):
            self.check((text, text))
        self.check(("Run `a*b*c > d`", "Run a*b*c > d"))

    def test_formulas_read_like_typed_text(self):
        self.check(
            (r"\(x = \frac{1}{2}\)", "x = 1/2"),
            (r"$$\frac{a+b}{\sqrt{2}} \times 10^{-3}$$", "(a+b)/(\u221a2) \u00d7 10\u207b\u00b3"),
            (r"$E = mc^2$ and $x_1 \leq 5$", "E = mc\u00b2 and x\u2081 \u2264 5"),
            (r"\[ 15\% \cdot 200 = 30 \]", "15% \u00b7 200 = 30"),
        )

    def test_a_tilde_fence_is_code(self):
        blocks = answer_blocks("Run:\n~~~\necho ```\n~~~\nDone")
        self.assertEqual([block.kind for block in blocks], ["text", "code", "text"])
        self.assertEqual(blocks[1].text, "echo ```")

    def test_a_cell_keeps_its_comparison(self):
        table = answer_blocks("| a | b |\n|---|---|\n| > 100 | - |")[0]
        self.assertEqual(table.rows[1], ("> 100", "-"))


class TableRoomTests(unittest.TestCase):
    def test_an_amount_never_breaks(self):
        cells = [[60, 70, 300]] * 2
        self.assertGreaterEqual(table_widths(cells, 250, 20, [60, 70, 40])[1], 70)
        self.assertIsNone(table_widths([[80] * 7], 400, 48, [80] * 7))

    def test_one_long_link_does_not_take_the_whole_table(self):
        self.assertEqual(sum(table_widths([[60, 900]], 400, 48, [60, 900])), 400)


class PanelTextTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError:
            self.skipTest("no display for tkinter")
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        self.panel = AskPanel(self.root, lambda *_: None, scale=1.0)
        self.panel._ensure_window()

    def labels(self, answer):
        parent = tk.Frame(self.root)
        text = self.panel._add_turn(parent, AskTurn("?", answer), 440, None)
        found = []

        def walk(widget):
            for child in widget.winfo_children():
                if child.winfo_class() == "Label":
                    found.append(child)
                walk(child)

        walk(text)
        return text, found

    def test_arabic_is_drawn_as_whole_lines_in_a_font_that_has_it(self):
        sentence = "\u0647\u0630\u0627 \u0646\u0635 \u0637\u0648\u064a\u0644 " * 12
        text, labels = self.labels(sentence.strip() + "\n\nEnglish")
        self.assertGreater(len(labels), 1)
        self.assertEqual(text.get("1.0", "end").strip(), "English")
        joined = " ".join(label.cget("text").strip("\u202b\u202c") for label in labels)
        self.assertEqual(joined, sentence.strip())
        for label in labels:
            family = tk.font.Font(root=self.root, font=label.cget("font")).actual("family")
            self.assertEqual(family, "Segoe UI")
            self.assertLessEqual(label.winfo_reqwidth(), 440)

    def test_a_table_too_wide_for_the_panel_becomes_one_card_a_row(self):
        head = "| Region | " + " | ".join(f"Quarter{n}" for n in range(10)) + " |"
        rows = "|" + "---|" * 11
        answer = "\n".join([head, rows, "| Riyadh |" + " 1,200,000 |" * 10, "| Jeddah |" + " 800,000 |" * 10])
        _text, labels = self.labels(answer)
        words = [label.cget("text") for label in labels]
        self.assertEqual(words.count("Quarter3"), 2)
        self.assertEqual(words.count("1,200,000"), 10)
        self.assertNotIn("Region", words)


class LongQuestionTests(unittest.TestCase):
    def test_a_pasted_page_shows_only_its_start(self):
        page = "a line of words\n" * 600
        self.assertEqual(shown_question(page).count("\n"), 3)
        self.assertTrue(shown_question(page).endswith("\u2026"))
        self.assertLessEqual(len(shown_question("word " * 900)), 281)
        self.assertGreater(len(shown_question("word " * 900, True)), 1000)
        self.assertEqual(shown_question("Why?\n"), "Why?\n")
        self.assertEqual(len(shown_question("x" * 5000)), 281)


class DirectionTests(unittest.TestCase):
    def test_the_first_letter_decides(self):
        self.assertTrue(reads_right_to_left("1. \u0645\u0631\u062d\u0628\u0627 hello"))
        self.assertFalse(reads_right_to_left("Hello \u0645\u0631\u062d\u0628\u0627"))
        self.assertFalse(reads_right_to_left("123 ..."))
        self.assertEqual(right_to_left("x"), "\u202bx\u202c")

    def test_wrapping_loses_no_words(self):
        text = "one two three four  five"
        rows = wrap_words(text, len, 9)
        self.assertEqual(" ".join(rows), text)
        self.assertTrue(all(len(row) <= 10 for row in rows))


class SetupEndsTests(unittest.TestCase):
    def test_quitting_releases_a_pairing_that_waits_for_its_code(self):
        controller = SetupController(
            post=lambda work: None, on_change=lambda state: None, on_paired=lambda: None,
            load_config=lambda: None, default_name=lambda: "PC", spawn=lambda work: None,
        )
        ended = []
        setup = SimpleNamespace(stop=lambda: (controller.close(), ended.append(True)))
        ui = Ui.__new__(Ui)
        ui._setup = setup
        ui._key_picker = None
        ui._dictation = None
        ui._cleanup = lambda: None
        ui.root = SimpleNamespace(quit=lambda: ended.append("quit"))
        ui._quit()
        self.assertEqual(ended, [True, "quit"])
        self.assertIsNone(controller._wait_for_code())



class LongAnswerTests(unittest.TestCase):
    def test_rows_start_where_the_words_no_longer_fit(self):
        text = "one two three four"
        self.assertEqual(wrap_points(text, len, 9), [8, 14])
        self.assertEqual(wrap_points("short", len, 9), [])

    def test_a_word_wider_than_a_row_is_cut(self):
        self.assertEqual(wrap_points("x" * 25, len, 10), [10, 20])
        self.assertEqual(wrap_points("ab " + "x" * 12, len, 10), [3, 13])
        self.assertEqual(wrap_points("xx", lambda text: 99, 10), [1])

    def test_a_long_block_says_how_much_more_there_is(self):
        code = AnswerBlock("code", "\n".join(map(str, range(501))))
        shown, more = shown_block(code)
        self.assertEqual(shown.text.count("\n"), 499)
        self.assertEqual(more, "1 more line. Copy has them all.")
        self.assertEqual(shown_block(AnswerBlock("code", "a\nb")), (AnswerBlock("code", "a\nb"), ""))
        self.assertEqual(len(shown_block(AnswerBlock("code", "x" * 90000))[0].text), 20001)

    def test_a_big_table_is_cut_by_its_cells(self):
        def table(rows, columns, cell="a"):
            return AnswerBlock("table", rows=((cell,) * columns,) * (rows + 1))

        shown, more = shown_block(table(1500, 2))
        self.assertEqual((len(shown.rows), more), (201, "1,300 more rows. Copy has them all."))
        self.assertEqual(len(shown_block(table(300, 14))[0].rows), 29)
        self.assertEqual(shown_block(table(5, 2))[1], "")
        self.assertEqual(len(shown_block(table(300, 2, "x" * 900))[0].rows), 6)

    def test_a_long_paragraph_is_quick_and_copies_without_the_row_breaks(self):
        try:
            root = tk.Tk()
        except tk.TclError:
            self.skipTest("no display for tkinter")
        root.withdraw()
        self.addCleanup(root.destroy)
        panel = AskPanel(root, lambda *_args: None)
        self.addCleanup(panel.close)
        words = " ".join(f"word{number}" for number in range(3000))
        view = reduce(PanelView(), ("open", AskConversation.companion(0, web=False)))
        talk = view.conversation.after("q", AskResult("answer", f"Start **{words}**\nend"), typed=True)
        started = time.process_time()
        panel.show(reduce(view, ("answered", talk)))
        root.update()
        self.assertLess(time.process_time() - started, 3)  # it took 15 seconds
        answer = panel._latest_answer_widget
        self.assertGreater(int(answer.index("end-1c").split(".")[0]), 100)
        answer.tag_add("sel", "1.0", "end-1c")
        copied = []
        panel._root = SimpleNamespace(clipboard_clear=copied.clear, clipboard_append=copied.append)
        panel._copy_selection(answer)
        panel._root = root
        self.assertEqual(copied, [f"Start {words}\nend"])


if __name__ == "__main__":
    unittest.main()
