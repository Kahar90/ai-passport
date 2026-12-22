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
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import passport
from bridge import cli, lifecycle


def setUpModule():
    # Keep run_tray off this machine's Hermes and tools port: with Hermes seen
    # as absent it never starts the MCP server, so no real socket is opened.
    app_data = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    unittest.addModuleCleanup(app_data.cleanup)
    unittest.enterModuleContext(patch.dict(os.environ, {"LOCALAPPDATA": app_data.name}))
    unittest.enterModuleContext(
        patch.object(passport, "hermes_desktop_installed", return_value=False)
    )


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
        self.assertEqual(slow, "mcp_server")
        self.assertLess(elapsed, 1.0)
        self.assertTrue(blocker.entered.is_set())

    def test_a_later_step_waits_for_an_earlier_one_in_order(self):
        order = []
        slow = passport._close_with_deadline(
            [
                ("first", lambda: order.append("first")),
                ("second", lambda: order.append("second")),
            ],
            time.monotonic() + 1.0,
        )
        self.assertIsNone(slow)
        self.assertEqual(order, ["first", "second"])

    def test_fast_steps_are_not_named(self):
        seen = []
        slow = passport._close_with_deadline(
            [("icon", lambda: seen.append("icon"))], time.monotonic() + 1.0
        )
        self.assertIsNone(slow)
        self.assertEqual(seen, ["icon"])

    def test_a_raising_step_does_not_escape(self):
        def boom() -> None:
            raise RuntimeError("close failed")

        slow = passport._close_with_deadline([("x", boom)], time.monotonic() + 1.0)
        self.assertIsNone(slow)


class McpCloseDuringRetryTests(unittest.TestCase):
    def test_close_during_a_retrying_start_aborts_promptly(self):
        import socket

        from bridge import passport_mcp as pm

        held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        held.bind(("127.0.0.1", 0))
        held.listen(1)
        self.addCleanup(held.close)
        port = held.getsockname()[1]

        server = pm.PassportMcpServer(pm.Hands(), port=port)
        finished = threading.Event()

        def run_start():
            try:
                server.start(retry_interval=0.05, retry_seconds=10.0)
            except OSError:
                pass
            finished.set()

        worker = threading.Thread(target=run_start, daemon=True)
        worker.start()
        time.sleep(0.2)
        started = time.monotonic()
        server.close()
        self.assertTrue(finished.wait(timeout=2.0))
        self.assertLess(time.monotonic() - started, 2.0)

    def test_a_blocking_mcp_close_is_named_by_the_deadline(self):
        blocker = _Forever()
        self.addCleanup(blocker.unblock)
        slow = passport._close_with_deadline(
            [("mcp_server", blocker)], time.monotonic() + 0.3
        )
        self.assertEqual(slow, "mcp_server")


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


class AskWindowsCloseTests(unittest.TestCase):
    def test_windows_close_on_the_tk_thread_and_the_rest_under_the_deadline(self):
        import checks.test_launcher as launcher_tests

        threads = {}

        class Window:
            def __init__(self, name):
                self.name = name

            def close(self):
                threads.setdefault(self.name, []).append(threading.current_thread())

        controller = passport.AskPanelController(None, 1.0)
        controller._panel = Window("panel")
        controller._visuals = Window("visuals")
        controller._guide = Window("presenter")
        controller._desktop_gateway = Window("gateway")

        code, _pystray, _ui = launcher_tests.run_fake_tray(
            passport.parse_tray_args(cli, []),
            lambda icon, ui: ui.quit(),
            bridge_cli=launcher_tests.FakeBridge(),
            ask_controller=controller,
        )
        self.assertEqual(code, 0)
        here = threading.current_thread()
        for name in ("panel", "visuals", "presenter"):
            self.assertEqual(threads[name], [here], name)
        self.assertEqual([t.name for t in threads["gateway"]], ["passport-close"])


class RunTrayQuitRequestTests(unittest.TestCase):
    def test_quit_request_goes_through_ui_post_and_shuts_down(self):
        import checks.test_launcher as launcher_tests

        class RecordingUi(launcher_tests.FakeUi):
            def __init__(self, play):
                super().__init__(play)
                self.posted = []
                self.quit_threads = []

            def post(self, work):
                self.posted.append(work)

            def quit(self):
                self.quit_threads.append(threading.get_ident())
                super().quit()

        class FakeInstance:
            def __init__(self):
                self.quit_callback = None

            def on_show_request(self, callback):
                self.show_callback = callback

            def on_quit_request(self, callback):
                self.quit_callback = callback

        instance = FakeInstance()
        fake = launcher_tests.FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)

        observed = {}

        def play(icon, ui):
            observed["ui"] = ui
            self.assertIsNotNone(instance.quit_callback)
            fired = threading.Event()

            def fire():
                instance.quit_callback()
                fired.set()

            worker = threading.Thread(target=fire)
            worker.start()
            self.assertTrue(fired.wait(timeout=2.0))
            worker.join(timeout=2.0)
            observed["fire_thread"] = worker.ident
            self.assertTrue(ui.posted)
            # Drain the posted work here, on the Tk/main side, not the firing thread.
            for work in list(ui.posted):
                work()

        original = launcher_tests.FakeUi
        launcher_tests.FakeUi = RecordingUi
        try:
            code, _pystray, ui = launcher_tests.run_fake_tray(
                passport.parse_tray_args(cli, []),
                play,
                bridge_cli=fake,
                launcher=launcher,
                instance=instance,
            )
        finally:
            launcher_tests.FakeUi = original

        self.assertEqual(code, 0)
        self.assertTrue(ui.posted)
        self.assertEqual(ui.quit_count, 1)
        self.assertNotIn(observed["fire_thread"], ui.quit_threads)


class SessionEndTests(unittest.TestCase):
    def setUp(self):
        passport._session_end_done = False
        self.addCleanup(setattr, passport, "_session_end_done", False)

    def _lifecycle(self, directory):
        path = Path(directory) / "run.json"
        run = lifecycle.Lifecycle(
            path,
            pid=4242,
            clock=lambda: 1_000_000.0,
            log=lambda line: None,
            boot=lambda: 0.0,
            parents=lambda _: "Passport.exe<explorer.exe",
            crash_folders=lambda: [],
            health=lambda: "health stub",
        )
        run.begin()
        return run, path

    def test_the_handler_prints_session_end_and_marks_the_run_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            run, path = self._lifecycle(tmp)
            lines = []
            passport.handle_session_end(run, log=lines.append)
            self.assertIn("tray_exit session_end", lines)
            saved = lifecycle.read_run(path)
            self.assertIsNotNone(saved)
            self.assertTrue(saved.clean)

    def test_the_handler_does_not_raise_when_finish_fails(self):
        class Broken:
            def finish(self):
                raise RuntimeError("disk gone")

        lines = []
        passport.handle_session_end(Broken(), log=lines.append)
        self.assertIn("tray_exit session_end", lines)
        self.assertTrue(any(line.startswith("lifecycle_error") for line in lines))

    def test_only_session_end_events_are_handled(self):
        self.assertFalse(passport._session_event_handles(0))
        self.assertFalse(passport._session_event_handles(1))
        self.assertTrue(passport._session_event_handles(2))
        self.assertTrue(passport._session_event_handles(5))
        self.assertTrue(passport._session_event_handles(6))

    def test_the_handler_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            run, path = self._lifecycle(tmp)
            lines = []
            passport.handle_session_end(run, log=lines.append)
            passport.handle_session_end(run, log=lines.append)
            self.assertEqual(lines.count("tray_exit session_end"), 1)

    def test_the_tk_protocol_marks_the_run_clean_once(self):
        import checks.test_launcher as launcher_tests

        class FakeRoot:
            def __init__(self):
                self.protocols = {}

            def protocol(self, name, callback):
                self.protocols[name] = callback

        root = FakeRoot()

        class RootedUi(launcher_tests.FakeUi):
            def __init__(self, play):
                super().__init__(play)
                self.root = root

        fake = launcher_tests.FakeBridge()
        launcher = passport.TrayLauncher(fake, stop_timeout=3.0)
        self.addCleanup(launcher.stop)

        with tempfile.TemporaryDirectory() as tmp:
            run, path = self._lifecycle(tmp)
            lines = []

            def play(icon, _ui):
                _ui.quit()

            original = launcher_tests.FakeUi
            launcher_tests.FakeUi = RootedUi
            try:
                launcher_tests.run_fake_tray(
                    passport.parse_tray_args(cli, []),
                    play,
                    bridge_cli=fake,
                    launcher=launcher,
                    on_session_end=lambda: passport.handle_session_end(run, log=lines.append),
                )
            finally:
                launcher_tests.FakeUi = original

            callback = root.protocols.get("WM_SAVE_YOURSELF")
            self.assertIsNotNone(callback)
            callback()
            callback()
            self.assertEqual(lines.count("tray_exit session_end"), 1)
            saved = lifecycle.read_run(path)
            self.assertIsNotNone(saved)
            self.assertTrue(saved.clean)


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
