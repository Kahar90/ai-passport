"""Runs the drawing page's own tests, which need Node. Nothing is downloaded."""

import shutil
import subprocess
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent / "drawing"
NODE = shutil.which("node")


@unittest.skipUnless(NODE, "Node is not installed")
class DrawingPageTests(unittest.TestCase):
    def test_page(self):
        files = sorted(str(path) for path in HERE.glob("*.test.mjs"))
        done = subprocess.run(
            [NODE, "--test", *files], capture_output=True, text=True, encoding="utf-8", timeout=110
        )
        self.assertEqual(done.returncode, 0, done.stdout[-6000:] + done.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()
