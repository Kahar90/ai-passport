import unittest
from types import SimpleNamespace

from bridge.task_session import _split_result


class ReplyLayoutTests(unittest.TestCase):
    def final(self, text):
        title, detail = _split_result(text)
        return SimpleNamespace(title=title, detail=detail)

    def test_the_result_follows_the_first_sentence(self):
        final = self.final("I compared both models.\n\nA is faster.\nB is cheaper.")
        self.assertEqual(final.title, "I compared both models.")
        self.assertEqual(final.detail, "A is faster.\nB is cheaper.")

    def test_a_long_first_paragraph_keeps_every_word(self):
        text = "I opened the page. " + "It says a lot about prices. " * 12
        final = self.final(text)
        self.assertEqual(final.title, "I opened the page.")
        self.assertEqual(final.title + " " + final.detail, text.strip())

    def test_tables_and_headings_become_plain_lines(self):
        final = self.final(
            "Done.\n\n## Scores\n| Test | A | B |\n|---|:-:|---|\n| Speed | 5 | **7** |\n- [one](https://a.example/b)\n* two"
        )
        self.assertEqual(
            final.detail,
            "Scores\nTest: A, B\nSpeed: 5, 7\n\u2022 one (https://a.example/b)\n\u2022 two",
        )

    def test_an_empty_table_cell_keeps_its_place(self):
        self.assertEqual(self.final("Done.\n| Rome | | 9 |").detail, "Rome: -, 9")

    def test_links_and_code_survive(self):
        for text in (
            "Edit __init__.py and my__var",
            "2**10 is 1024 and 3**2 is 9",
            "Look in src/**/*.py and test/**/*.py",
            "See https://a.example/x__y__z",
        ):
            self.assertEqual(self.final(text).title, text)
        self.assertEqual(
            self.final("See [Foo](https://en.wikipedia.org/wiki/Foo_(bar)).").title,
            "See Foo (https://en.wikipedia.org/wiki/Foo_(bar)).",
        )

    def test_long_text_splits_after_a_sentence_in_any_language(self):
        chinese = "\u6211\u6bd4\u8f83\u4e86\u4e24\u6b3e\u624b\u673a\u3002" * 20
        final = self.final(chinese)
        self.assertEqual(final.title, chinese[:9])
        self.assertEqual(final.title + final.detail, chinese)
        price = "Harga laptop itu Rp. 12.500.000 di toko resmi. " + "Toko lain lebih murah. " * 5
        self.assertEqual(self.final(price).title, "Harga laptop itu Rp. 12.500.000 di toko resmi.")

    def test_one_very_long_sentence_is_whole_under_a_short_title(self):
        text = "word " * 60 + "end"
        final = self.final(text)
        self.assertLessEqual(len(final.title), 141)
        self.assertEqual(final.detail, text)

    def test_final_text_drops_markdown_marks(self):
        self.assertEqual(
            self.final("It shows **5,888** in `Calculator`.").title,
            "It shows 5,888 in Calculator.",
        )


if __name__ == "__main__":
    unittest.main()
