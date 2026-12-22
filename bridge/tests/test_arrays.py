"""numpy loads with one matrix thread, and the setting doesn't leak to other programs."""

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CODE = (
    "import os, bridge.arrays as a; "
    "print(a.np.array([1, 2]).sum(), os.environ.get('OPENBLAS_NUM_THREADS'))"
)


def run(**extra):
    env = {k: v for k, v in os.environ.items() if k.upper() != "OPENBLAS_NUM_THREADS"}
    env.update(extra)
    return subprocess.run(
        [sys.executable, "-c", CODE], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60
    ).stdout.split()


class ArraysTests(unittest.TestCase):
    def test_the_setting_is_taken_back(self):
        self.assertEqual(run(), ["3", "None"])

    def test_a_setting_of_the_user_stays(self):
        self.assertEqual(run(OPENBLAS_NUM_THREADS="4"), ["3", "4"])

    def test_nothing_else_loads_numpy_first(self):
        for path in [ROOT / "passport.py", *(ROOT / "bridge").glob("*.py")]:
            if path.name != "arrays.py":
                with self.subTest(path.name):
                    self.assertNotIn("import numpy", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
