import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from bridge import copy_selection as cs  # noqa: E402
from bridge import selection  # noqa: E402
from bridge.selection import SelectionSnapshot, _ClipboardBackup  # noqa: E402

CF_TEXT = selection._CF_UNICODETEXT


def _enc(text):
    return (text + "\x00").encode("utf-16-le")


class FakeApp:
    """A focused text field plus the system clipboard, driven by Ctrl+C / Ctrl+V."""

    def __init__(self, field="alpha target omega", selected=(6, 12), user_clip="USER"):
        self.field = field
        self.selected = selected
        self.formats = {CF_TEXT: _enc(user_clip)}
        self.seq = 1
        self.keys = []
        self.copy_writes = None  # override what Ctrl+C writes, e.g. a line-copy marker
        self.target = cs._Target(100, 200, "Chrome_WidgetWin_1")

    # clipboard (shape of selection._Clipboard)
    def sequence(self):
        return self.seq

    def snapshot(self):
        return _ClipboardBackup(tuple(sorted(self.formats.items())), True, self.seq)

    def set_text(self, text, *, backup=None, expected_sequence=None):
        if expected_sequence is not None and expected_sequence != self.seq:
            return None
        self._write({CF_TEXT: _enc(text)})
        return self.seq

    def restore(self, backup, expected_sequence):
        if expected_sequence != self.seq:
            return False
        self._write(dict(backup.formats))
        return True

    def _write(self, formats):
        self.formats = formats
        self.seq += 2

    # keyboard
    def send_ctrl(self, letter):
        self.keys.append(letter)
        if letter == "c":
            if self.copy_writes is not None:
                self._write(self.copy_writes)
            elif self.selected is not None:
                start, end = self.selected
                self._write({CF_TEXT: _enc(self.field[start:end])})
        elif letter == "v":
            pasted = self.formats[CF_TEXT].decode("utf-16-le").split("\x00", 1)[0]
            start, end = self.selected
            self.field = self.field[:start] + pasted + self.field[end:]
            self.selected = None

    def clipboard_text(self):
        return self.formats.get(CF_TEXT, b"").decode("utf-16-le").split("\x00", 1)[0]

    def adapter(self):
        return cs.CopySelection(
            clipboard=lambda: self,
            send_ctrl=self.send_ctrl,
            target=lambda: self.target,
            line_copy_formats=lambda: frozenset({4242}),
            sleep=lambda s: None,
            monotonic=_Clock(),
        )


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 0.05
        return self.now


class CopySelectionTests(unittest.TestCase):
    def test_capture_reads_selection_and_restores_user_clipboard(self):
        app = FakeApp()
        snapshot = app.adapter().capture()
        self.assertEqual(snapshot.text, "target")
        self.assertIsNone(snapshot.editable)
        self.assertEqual(app.clipboard_text(), "USER")

    def test_replace_refuses_non_editable_snapshot_without_touching_anything(self):
        app = FakeApp()
        snapshot = app.adapter().capture()
        read_only = cs.CopiedSelection(
            text=snapshot.text,
            editable=False,
            _foreground_hwnd=snapshot._foreground_hwnd,
            _focus_hwnd=snapshot._focus_hwnd,
        )
        calls = []
        adapter = cs.CopySelection(
            clipboard=lambda: calls.append("clipboard") or app,
            send_ctrl=lambda letter: calls.append(letter),
            target=lambda: calls.append("target") or app.target,
        )
        self.assertFalse(adapter.replace(read_only, "REPLACED"))
        self.assertEqual(calls, [])
        self.assertEqual(app.field, "alpha target omega")
        self.assertEqual(app.clipboard_text(), "USER")

    def test_capture_without_selection_finds_nothing_and_restores_clipboard(self):
        app = FakeApp(selected=None)
        self.assertIsNone(app.adapter().capture().text)
        self.assertEqual(app.clipboard_text(), "USER")

    def test_capture_never_sends_ctrl_c_to_a_terminal(self):
        app = FakeApp()
        app.target = cs._Target(100, 200, "CASCADIA_HOSTING_WINDOW_CLASS")
        self.assertIsNone(app.adapter().capture().text)
        self.assertEqual(app.keys, [])

    def test_capture_never_sends_ctrl_c_to_excel_worksheet_grid(self):
        for target in (
            cs._Target(100, 200, "XLMAIN", "EXCEL7"),
            cs._Target(100, 200, "XLMAIN", ""),
            cs._Target(100, 200, "XLMAIN", "NetUIHWND"),
        ):
            app = FakeApp()
            app.target = target
            self.assertIsNone(app.adapter().capture().text)
            self.assertEqual(app.keys, [])

    def test_capture_still_reads_text_selection_inside_excel_cell_or_formula_bar(self):
        for focus_class in ("EXCEL6", "EXCEL<"):
            app = FakeApp()
            app.target = cs._Target(100, 200, "XLMAIN", focus_class)
            snapshot = app.adapter().capture()
            self.assertEqual(snapshot.text, "target")
            self.assertEqual(app.keys, ["c"])

    def test_whole_line_copy_from_empty_selection_is_not_a_selection(self):
        app = FakeApp()
        app.copy_writes = {CF_TEXT: _enc("the whole line\r\n"), 4242: b"\x00"}
        self.assertIsNone(app.adapter().capture().text)
        self.assertEqual(app.clipboard_text(), "USER")

    def test_replace_pastes_over_selection_and_restores_clipboard(self):
        app = FakeApp()
        adapter = app.adapter()
        self.assertTrue(adapter.replace(adapter.capture(), "REPLACED"))
        self.assertEqual(app.field, "alpha REPLACED omega")
        self.assertEqual(app.clipboard_text(), "USER")

    def test_replace_refuses_when_selection_changed(self):
        app = FakeApp()
        adapter = app.adapter()
        snapshot = adapter.capture()
        app.selected = (0, 5)
        self.assertFalse(adapter.replace(snapshot, "REPLACED"))
        self.assertEqual(app.field, "alpha target omega")
        self.assertNotIn("v", app.keys)
        self.assertEqual(app.clipboard_text(), "USER")

    def test_replace_refuses_when_focus_moved(self):
        app = FakeApp()
        adapter = app.adapter()
        snapshot = adapter.capture()
        app.target = cs._Target(100, 201, "Chrome_WidgetWin_1")
        self.assertFalse(adapter.replace(snapshot, "REPLACED"))
        self.assertEqual(app.field, "alpha target omega")


class _Uia:
    def __init__(self, snapshot):
        self.snapshot = snapshot
        self.replaced = []

    def capture(self):
        return self.snapshot

    def replace(self, snapshot, text):
        self.replaced.append(text)
        return True


@unittest.skipUnless(sys.platform == "win32", "Windows only")
class AnySelectionTests(unittest.TestCase):
    def test_uia_selection_wins_and_no_ctrl_c_is_sent(self):
        app = FakeApp()
        uia = _Uia(SelectionSnapshot(text="from uia", _valid=True))
        any_selection = cs.AnySelection(uia, app.adapter())
        snapshot = any_selection.capture()
        self.assertEqual(snapshot.text, "from uia")
        self.assertEqual(app.keys, [])
        self.assertTrue(any_selection.replace(snapshot, "X"))
        self.assertEqual(uia.replaced, ["X"])

    def test_password_or_empty_readable_field_stops_without_ctrl_c(self):
        app = FakeApp()
        any_selection = cs.AnySelection(_Uia(SelectionSnapshot(_final=True)), app.adapter())
        self.assertIsNone(any_selection.capture().text)
        self.assertEqual(app.keys, [])

    def test_field_uia_cannot_read_falls_back_to_copy(self):
        app = FakeApp()
        any_selection = cs.AnySelection(_Uia(SelectionSnapshot()), app.adapter())
        snapshot = any_selection.capture()
        self.assertEqual(snapshot.text, "target")
        self.assertIsNone(snapshot.editable)
        self.assertTrue(any_selection.replace(snapshot, "REPLACED"))
        self.assertEqual(app.field, "alpha REPLACED omega")


_TK_FIELD = r'''
import ctypes, json, sys, threading, tkinter as tk
root = tk.Tk(); root.geometry("420x100+200+200")
text = tk.Text(root); text.pack(fill="both", expand=True)
text.insert("1.0", "alpha target omega target")
text.tag_add("sel", "1.6", "1.12"); text.mark_set("insert", "1.12")
def ready():
    root.attributes("-topmost", True); text.focus_force()
    hwnd = int(root.wm_frame(), 16)
    ctypes.windll.user32.SetForegroundWindow(hwnd)
    print(json.dumps({"hwnd": hwnd}), flush=True)
def serve():
    for line in sys.stdin:
        if json.loads(line)["cmd"] == "quit":
            root.after(0, root.destroy); return
        done = threading.Event(); out = {}
        root.after(0, lambda: (out.update(text=text.get("1.0", "end-1c")), done.set()))
        done.wait(5); print(json.dumps(out), flush=True)
root.after(300, ready)
threading.Thread(target=serve, daemon=True).start()
root.mainloop()
'''


@unittest.skipUnless(sys.platform == "win32", "Windows only")
class CopySelectionWindowsSmokeTests(unittest.TestCase):
    """A Tk text box exposes no UIA text pattern, like Electron apps with accessibility off."""

    def test_real_field_without_uia_is_captured_and_replaced(self):
        clipboard = selection._Clipboard()
        backup = clipboard.snapshot()
        if backup is None or not backup.complete:
            self.skipTest("clipboard cannot be backed up safely")
        clipboard.set_text("USER-CLIPBOARD")
        proc = subprocess.Popen(
            [sys.executable, "-c", _TK_FIELD],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1,
        )
        try:
            hwnd = json.loads(proc.stdout.readline())["hwnd"]
            time.sleep(0.8)
            if int(selection._USER32.GetForegroundWindow() or 0) != hwnd:
                self.skipTest("no interactive foreground desktop")

            def field():
                proc.stdin.write('{"cmd": "get"}\n')
                proc.stdin.flush()
                return json.loads(proc.stdout.readline())["text"]

            def clip():
                return cs._backup_text(clipboard.snapshot())

            adapter = cs.AnySelection()
            # The keys go to this test's own window, which was just checked to be in front.
            allowed = mock.patch.dict(os.environ)
            allowed.start()
            self.addCleanup(allowed.stop)
            os.environ.pop("PASSPORT_BLOCK_KEYS", None)
            snapshot = adapter.capture()
            self.assertIsInstance(snapshot, cs.CopiedSelection)
            self.assertEqual(snapshot.text, "target")
            self.assertEqual(clip(), "USER-CLIPBOARD")
            self.assertTrue(adapter.replace(snapshot, "REPLACED"))
            time.sleep(0.2)
            self.assertEqual(field(), "alpha REPLACED omega target")
            self.assertEqual(clip(), "USER-CLIPBOARD")
            self.assertFalse(adapter.replace(snapshot, "AGAIN"))
            self.assertEqual(field(), "alpha REPLACED omega target")
        finally:
            try:
                proc.stdin.write('{"cmd": "quit"}\n')
                proc.stdin.flush()
                proc.wait(5)
            except Exception:
                proc.kill()
            clipboard.restore(backup, clipboard.sequence())


if __name__ == "__main__":
    unittest.main()
