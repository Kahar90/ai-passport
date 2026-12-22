"""Run every test, several files at a time.

    python checks/run_all.py            all of them
    python checks/run_all.py fast pc    only files with one of these words in the name

Each file runs in a process of its own. Tests that need the keyboard focus can fail while
others run, so a file that fails runs once more alone, and only that result counts.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Tuple

ROOT = Path(__file__).resolve().parents[1]
AT_ONCE = max(2, (os.cpu_count() or 4) // 2)
FIRST = "test_guide_find.py"  # by far the longest: it starts PowerShell for most tests
LIMIT_SECONDS = 180


def run(path: Path) -> Tuple[Path, bool, int, float, str]:
    began = time.monotonic()
    command = [sys.executable, "-m", "unittest", "discover", "-s", str(path.parent), "-p", path.name]
    if (path.parent / "__init__.py").exists():
        command += ["-t", str(ROOT)]
    try:
        done = subprocess.run(
            command, cwd=ROOT, env={**os.environ, "PASSPORT_BLOCK_KEYS": "1"}, timeout=LIMIT_SECONDS,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
        )
        output, good = done.stdout, done.returncode == 0
    except subprocess.TimeoutExpired as exc:
        output, good = f"{exc.stdout or ''}\nstopped after {LIMIT_SECONDS} seconds", False
    count = re.search(r"^Ran (\d+) tests?", output, re.M)
    return path, good, int(count[1]) if count else 0, time.monotonic() - began, output


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    words = sys.argv[1:]
    files = [path for folder in ("bridge/tests", "checks") for path in (ROOT / folder).glob("test_*.py")
             if not words or any(word in path.name for word in words)]
    # Long files first, so that none is left over at the end.
    files.sort(key=lambda path: (path.name == FIRST, path.stat().st_size), reverse=True)
    began = time.monotonic()
    with ThreadPoolExecutor(AT_ONCE) as pool:
        results = list(pool.map(run, files))
    again = [result[0] for result in results if not result[1]]
    failed = [result for result in map(run, again) if not result[1]]
    for path, _good, _count, _seconds, output in failed:
        print(f"\n=== {path.relative_to(ROOT)}\n{output.strip()}")
    slow = sorted(results, key=lambda result: result[3], reverse=True)[:3]
    print(f"\n{sum(result[2] for result in results)} tests in {len(files)} files, "
          f"{time.monotonic() - began:.0f} seconds. "
          f"Ran again alone: {', '.join(path.name for path in again) or 'none'}. "
          f"Slowest: {', '.join(f'{result[0].name} {result[3]:.0f} s' for result in slow)}.")
    print("FAILED: " + ", ".join(result[0].name for result in failed) if failed else "All passed.")
    return 1 if failed or not files else 0


if __name__ == "__main__":
    sys.exit(main())
