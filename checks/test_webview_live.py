"""Opens the real drawing page off the screen. Needs Windows with the WebView2 runtime."""

import gc
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from bridge.explain import FOLDER
from bridge.webview import WebPage


@unittest.skipUnless(sys.platform == "win32", "Windows only")
class LivePageTests(unittest.TestCase):
    def test_draw_take_pictures_and_close(self):
        said, failed = [], []
        ready, finished, over = threading.Event(), threading.Event(), threading.Event()

        def hear(message):
            said.append(message)
            {"ready": ready, "finished": finished}.get(message.get("type"), threading.Event()).set()

        def fail(reason):
            failed.append(reason)
            over.set()
            ready.set()
            finished.set()

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as data:
            page = WebPage(
                FOLDER / "page", Path(data), hear, fail,
                loader=FOLDER / "WebView2Loader.dll", workers=("stage-worker.js",),
            )
            page.start()
            try:
                self.assertTrue(ready.wait(30))
                if failed and "runtime" in failed[0].lower():
                    self.skipTest(failed[0])
                self.assertEqual(failed, [])
                page.show((-4000, -4000, -3200, -3500), 1.0)
                page.post({"type": "beginStream", "w": 1280, "h": 800, "pace": "estimate"})
                page.post({
                    "type": "feed", "done": True,
                    "code": 'step(1); say("Hi."); card(50, 50, 600, 400); takeaway("done")',
                })
                self.assertTrue(finished.wait(20))
                # A callback freed too early ends the page some time later, not at once.
                for _ in range(12):
                    self.assertTrue(page.picture().result(10).startswith(b"\x89PNG"))
                    gc.collect()
                self.assertFalse(over.wait(1.0), failed)
                # A follow-up goes on with the finished drawing.
                finished.clear()
                page.post({"type": "continueStream", "pace": "estimate"})
                page.post({"type": "feed", "done": True, "code": 'keep(); step(2); say("Go.")'})
                self.assertTrue(finished.wait(10))
                self.assertEqual([m for m in said if m.get("type") == "error"], [])
            finally:
                page.close()
        self.assertEqual(failed, [])


if __name__ == "__main__":
    unittest.main()
