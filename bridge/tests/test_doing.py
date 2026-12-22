import unittest

from bridge.doing import doing, for_how_long


class DoingTests(unittest.TestCase):
    def test_names_the_step(self):
        for name, args, words in (
            ("web_search", {"query": "train  Sofia\nIstanbul"}, "Searching the web: train Sofia Istanbul"),
            ("web_search", {}, "Searching the web\u2026"),
            ("web_extract", {"urls": ["https://www.seat61.com/turkey?x=1"]}, "Reading seat61.com"),
            ("web_extract", {"urls": "http://[bad"}, "Reading a web page\u2026"),
            ("read_file", {"path": "C:\\Users\\a\\plan.xlsx"}, "Reading plan.xlsx"),
            ("write_file", {"path": "out/notes.md"}, "Writing notes.md"),
            ("browser_exec", {"code": "secret()"}, "Looking at a web page\u2026"),
            ("mcp_passport_draw_to_explain", {}, ""),
            (None, None, ""),
        ):
            with self.subTest(name=name, args=args):
                self.assertEqual(doing(name, args), words)
        self.assertLessEqual(len(doing("web_search", {"query": "x" * 5000})), 120)

    def test_time_is_said_after_a_minute(self):
        self.assertEqual([for_how_long(s) for s in (0, 59, 60, 330)], ["", "", "1 min", "5 min"])


if __name__ == "__main__":
    unittest.main()
