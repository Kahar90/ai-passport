"""SingleInstance signals and the --quit path, all with a fake kernel32."""

from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import passport
from bridge import single_instance


class FakeKernel32:
    """Records event calls; WaitForSingleObject returns 0 once per SetEvent."""

    def __init__(self, last_error: int = 0) -> None:
        self.created: list[str] = []
        self.set_events: list[object] = []
        self.closed: list[object] = []
        self._pending: dict[object, int] = {}
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._next = 1
        self._last_error = last_error

    def CreateEventW(self, _attrs, _manual, _initial, name):
        handle = self._next
        self._next += 1
        self.created.append(name)
        return handle

    def SetEvent(self, handle):
        with self._changed:
            self.set_events.append(handle)
            self._pending[handle] = self._pending.get(handle, 0) + 1
            self._changed.notify_all()

    def WaitForSingleObject(self, handle, _timeout):
        with self._changed:
            while self._pending.get(handle, 0) <= 0:
                self._changed.wait(timeout=2.0)
                if self._pending.get(handle, 0) <= 0:
                    return 0x102
            self._pending[handle] -= 1
            return 0

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return True


def _make(last_error: int = 0):
    fake = FakeKernel32(last_error)
    with patch.object(single_instance.ctypes, "get_last_error", return_value=last_error):
        inst = single_instance.SingleInstance(kernel32=fake)
    return inst, fake


class SignalTests(unittest.TestCase):
    def _await(self, flag: threading.Event) -> None:
        self.assertTrue(flag.wait(timeout=2.0))

    def test_show_signal_reaches_callback_once(self):
        inst, fake = _make()
        self.addCleanup(inst.close)
        seen = []
        fired = threading.Event()
        thread_ids = []

        def callback():
            thread_ids.append(threading.get_ident())
            seen.append(1)
            fired.set()

        inst.on_show_request(callback)
        inst.ask_first_to_show()
        self._await(fired)
        self.assertEqual(len(seen), 1)
        self.assertNotEqual(thread_ids[0], threading.get_ident())

    def test_quit_signal_reaches_callback_once(self):
        inst, fake = _make()
        self.addCleanup(inst.close)
        seen = []
        fired = threading.Event()
        thread_ids = []

        def callback():
            thread_ids.append(threading.get_ident())
            seen.append(1)
            fired.set()

        inst.on_quit_request(callback)
        inst.ask_first_to_quit()
        self._await(fired)
        self.assertEqual(len(seen), 1)
        self.assertNotEqual(thread_ids[0], threading.get_ident())

    def test_first_true_when_no_previous_event(self):
        inst, _fake = _make(last_error=0)
        self.addCleanup(inst.close)
        self.assertTrue(inst.first)

    def test_first_false_when_event_already_existed(self):
        inst, _fake = _make(last_error=single_instance.ERROR_ALREADY_EXISTS)
        self.addCleanup(inst.close)
        self.assertFalse(inst.first)

    def test_close_closes_both_handles(self):
        inst, fake = _make()
        inst.close()
        self.assertEqual(len(fake.closed), 2)
        self.assertIn(single_instance.NAME, fake.created)
        self.assertIn(single_instance.QUIT_NAME, fake.created)


class MainQuitTests(unittest.TestCase):
    def _run(self, claim_value):
        claim = passport.single_instance.claim
        passport.single_instance.claim = lambda: claim_value
        self.addCleanup(setattr, passport.single_instance, "claim", claim)
        run_tray = passport.run_tray
        passport.run_tray = lambda *a, **k: self.fail("run_tray started on --quit")
        self.addCleanup(setattr, passport, "run_tray", run_tray)
        import io

        captured = io.StringIO()
        stdout = sys.stdout
        sys.stdout = captured
        self.addCleanup(setattr, sys, "stdout", stdout)
        code = passport.main(["--quit"])
        return code, captured.getvalue()

    def test_quit_with_running_copy_asks_first_and_returns_zero(self):
        class Taken:
            first = False
            asked = 0
            closed = 0

            def ask_first_to_quit(self):
                self.asked += 1

            def close(self):
                self.closed += 1

        taken = Taken()
        code, out = self._run(taken)
        self.assertEqual(code, 0)
        self.assertEqual(taken.asked, 1)
        self.assertEqual(taken.closed, 1)
        self.assertNotIn("tray_start", out)
        self.assertNotIn("not_running", out)

    def test_quit_with_first_instance_prints_not_running(self):
        class First:
            first = True
            closed = 0

            def close(self):
                self.closed += 1

        first = First()
        code, out = self._run(first)
        self.assertEqual(code, 1)
        self.assertEqual(first.closed, 1)
        self.assertIn("not_running", out)
        self.assertNotIn("tray_start", out)

    def test_quit_with_no_instance_prints_not_running(self):
        code, out = self._run(None)
        self.assertEqual(code, 1)
        self.assertIn("not_running", out)
        self.assertNotIn("tray_start", out)


if __name__ == "__main__":
    unittest.main()
