"""Normal ends of Passport mark the run clean and never hang on a slow close."""

from __future__ import annotations

import io
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import passport
from bridge import cli, lifecycle


class _Forever:
    """A close step that blocks until the test releases it."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.entered = threading.Event()

    def __call__(self) -> None:
        self.entered.set()
        self.release.wait()

    def unblock(self) -> None:
        self.release.set()


class CloseWithDeadlineTests(unittest.TestCase):
    def test_a_blocking_step_is_named_and_the_call_returns_in_time(self):
        blocker = _Forever()
        started = time.monotonic()
        slow = passport._close_with_deadline(
            [("mcp_server", blocker)], time.monotonic() + 0.3
        )
        elapsed = time.monotonic() - started
        self.addCleanup(blocker.unblock)
        self.assertEqual(slow, ["mcp_server"])
        self.assertLess(elapsed, 1.0)
        self.assertTrue(blocker.entered.is_set())

    def test_fast_steps_are_not_named(self):
        seen = []
        slow = passport._close_with_deadline(
            [("icon", lambda: seen.append("icon"))], time.monotonic() + 1.0
        )
        self.assertEqual(slow, [])
        self.assertEqual(seen, ["icon"])

    def test_a_raising_step_does_not_escape(self):
        def boom() -> None:
            raise RuntimeError("close failed")

        slow = passport._close_with_deadline([("x", boom)], time.monotonic() + 1.0)
        self.assertEqual(slow, [])


class RunTrayShutdownTests(unittest.TestCase):
    def _run_with_blocking_launcher_stop(self):
        import checks.test_launcher as launcher_tests

        fake = launcher_tests.FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)
        blocker = _Forever()
        self.addCleanup(blocker.unblock)
        launcher.stop = blocker

        def play(icon, ui):
            ui.quit()

        started = time.monotonic()
        code, _pystray, _ui = launcher_tests.run_fake_tray(
            passport.parse_tray_args(cli, []),
            play,
            bridge_cli=fake,
            launcher=launcher,
        )
        return code, time.monotonic() - started, blocker

    def test_a_hanging_close_still_returns_and_logs_shutdown_slow(self):
        captured = io.StringIO()
        original = sys.stdout
        sys.stdout = captured
        try:
            code, elapsed, blocker = self._run_with_blocking_launcher_stop()
        finally:
            sys.stdout = original
        self.assertEqual(code, 0)
        self.assertLess(elapsed, passport.SHUTDOWN_DEADLINE_SECONDS + 2.0)
        self.assertIn("shutdown_slow launcher", captured.getvalue())
        self.assertTrue(blocker.entered.is_set())


class MainCleanExitTests(unittest.TestCase):
    def test_main_prints_tray_exit_and_marks_the_run_clean(self):
        logs = tempfile.TemporaryDirectory()
        self.addCleanup(logs.cleanup)
        log_file = Path(logs.name) / "bridge.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        captured = io.StringIO()

        class Log:
            def __init__(self, _path):
                pass

            def write(self, text):
                captured.write(text)
                return len(text)

            def flush(self):
                pass

            def fileno(self):
                raise OSError("no fd")

        patches = {
            "run_tray": lambda args, **kwargs: 0,
            "needs_setup": lambda: False,
            "_TimestampedLog": Log,
            "log_path": lambda: log_file,
        }
        originals = {name: getattr(passport, name) for name in patches}
        for name, value in patches.items():
            setattr(passport, name, value)
            self.addCleanup(setattr, passport, name, originals[name])
        claim = passport.single_instance.claim
        passport.single_instance.claim = lambda: None
        self.addCleanup(setattr, passport.single_instance, "claim", claim)
        update = passport.install.update_install
        passport.install.update_install = lambda *a, **k: False
        self.addCleanup(setattr, passport.install, "update_install", update)
        stdout, stderr = sys.stdout, sys.stderr
        self.addCleanup(setattr, sys, "stdout", stdout)
        self.addCleanup(setattr, sys, "stderr", stderr)

        code = passport.main([], bridge_cli=cli)
        self.assertEqual(code, 0)
        self.assertIn("tray_exit 0", captured.getvalue())
        run = lifecycle.read_run(lifecycle.state_path(log_file))
        self.assertIsNotNone(run)
        self.assertTrue(run.clean)


if __name__ == "__main__":
    unittest.main()
