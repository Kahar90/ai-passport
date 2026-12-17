import contextlib
import ctypes
import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bridge import selection


def make_live(**overrides):
    base = dict(
        foreground_hwnd=0x1111,
        foreground_pid=4242,
        runtime_id=(42, 7),
        process_id=4242,
        window_handle=0x2222,
        control_type=selection._UIA_EDIT_CONTROL_TYPE,
        is_password=False,
        is_enabled=True,
        is_keyboard_focusable=True,
        has_keyboard_focus=True,
        has_value_pattern=True,
        is_read_only=False,
        has_text_pattern=True,
        supported_selection=selection._SUPPORTED_TEXT_SELECTION_SINGLE,
        range_count=1,
        text="target",
        prefix="before ",
        suffix=" middle target after",
        start_offset=7,
        context_ok=True,
    )
    base.update(overrides)
    return selection._LiveSelection(**base)


class FakeSession:
    def __init__(self, reads, enter_error=None):
        self._reads = list(reads)
        self._last = None
        self.enter_error = enter_error
        self.calls = 0
        self.entered = 0
        self.exited = 0

    def __enter__(self):
        if self.enter_error is not None:
            raise self.enter_error
        self.entered += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        self.exited += 1
        return False

    def read_focused(self):
        self.calls += 1
        if self._reads:
            item = self._reads.pop(0)
        else:
            item = self._last
        self._last = item
        if isinstance(item, BaseException):
            raise item
        return item


class FakeClipboard:
    def __init__(self, backup=None, complete=True, fail_set=False, backup_available=True):
        self.current = "original clipboard"
        self.sequence_number = 10
        self.backup = (
            selection._ClipboardBackup(formats=((13, b"o\x00r\x00i\x00g\x00i\x00n\x00a\x00l\x00\x00\x00"),), complete=complete)
            if backup is None
            else backup
        )
        self.complete = complete
        self.backup_available = backup_available
        self.fail_set = fail_set
        self.change_after_set = None
        self.snapshot_calls = 0
        self.set_calls = []
        self.restore_calls = []
        self.sequence_calls = 0

    def snapshot(self):
        self.snapshot_calls += 1
        return self.backup if self.backup_available else None

    def sequence(self):
        self.sequence_calls += 1
        return self.sequence_number

    def set_text(self, text):
        self.set_calls.append(text)
        if self.fail_set:
            return None
        self.current = text
        self.sequence_number += 1
        expected = self.sequence_number
        if self.change_after_set is not None:
            self.external_copy(self.change_after_set)
        return expected

    def external_copy(self, text):
        self.current = text
        self.sequence_number += 1

    def restore(self, backup, expected_sequence):
        self.restore_calls.append((backup, expected_sequence))
        if backup is None or not backup.complete:
            return False
        if self.sequence_number != expected_sequence:
            return False
        self.current = "original clipboard"
        self.sequence_number += 1
        return True


class PatchEnv:
    def __init__(self, reads, clipboard=None, paste_wait=1.0):
        self.session = FakeSession(reads)
        self.clipboard = clipboard if clipboard is not None else FakeClipboard()
        self.paste_wait = paste_wait
        self.session_patch = mock.patch.object(selection, "_uia_session", return_value=self.session)
        self.clipboard_patch = mock.patch.object(selection, "_Clipboard", return_value=self.clipboard)
        self.sender_patch = mock.patch.object(selection, "_send_ctrl_v")
        self.sleep_patch = mock.patch.object(selection, "_sleep")
        self.wait_patch = mock.patch.object(selection, "_PASTE_WAIT_SECONDS", paste_wait)
        self._patches = []
        self.sender = None
        self.clipboard_class = None

    def __enter__(self):
        for patcher in (
            self.session_patch,
            self.clipboard_patch,
            self.sender_patch,
            self.sleep_patch,
            self.wait_patch,
        ):
            started = patcher.start()
            self._patches.append(patcher)
            if patcher is self.sender_patch:
                self.sender = started
            elif patcher is self.clipboard_patch:
                self.clipboard_class = started
        return self

    def __exit__(self, exc_type, exc, tb):
        for patcher in reversed(self._patches):
            patcher.stop()
        return False


class SelectionCaptureTests(unittest.TestCase):
    def test_capture_accepts_edit_and_document(self):
        for control_type in (
            selection._UIA_EDIT_CONTROL_TYPE,
            selection._UIA_DOCUMENT_CONTROL_TYPE,
        ):
            with self.subTest(control_type=control_type):
                live = make_live(control_type=control_type)
                with mock.patch.object(selection, "_uia_session", return_value=FakeSession([live])):
                    snapshot = selection.WindowsSelection().capture()
                self.assertEqual(snapshot.text, "target")

    def test_capture_rejects_invalid_live_states(self):
        invalid = [
            make_live(is_password=True),
            make_live(is_read_only=True),
            make_live(is_read_only=None),
            make_live(has_value_pattern=False),
            make_live(has_text_pattern=False),
            make_live(control_type=50000),
            make_live(is_enabled=False),
            make_live(is_keyboard_focusable=False),
            make_live(has_keyboard_focus=False),
            make_live(process_id=9999),
            make_live(foreground_hwnd=0),
            make_live(foreground_pid=0),
            make_live(supported_selection=0),
            make_live(supported_selection=2),
            make_live(range_count=0),
            make_live(range_count=2),
            make_live(text=""),
            make_live(text=None),
            make_live(prefix=None),
            make_live(suffix=None),
            make_live(start_offset=None),
            make_live(start_offset=-1),
            make_live(start_offset=True),
            make_live(start_offset=selection._MAX_START_OFFSET_CHARS),
            make_live(context_ok=False),
            make_live(runtime_id=()),
            None,
        ]
        for live in invalid:
            with self.subTest(live=live):
                with mock.patch.object(selection, "_uia_session", return_value=FakeSession([live])):
                    snapshot = selection.WindowsSelection().capture()
                self.assertIsNone(snapshot.text)

    def test_capture_fails_closed_on_session_error(self):
        session = FakeSession([], enter_error=RuntimeError("boom"))
        with mock.patch.object(selection, "_uia_session", return_value=session):
            snapshot = selection.WindowsSelection().capture()
        self.assertIsNone(snapshot.text)
        self.assertEqual(session.exited, 0)

        with mock.patch.object(
            selection, "_uia_session", return_value=FakeSession([RuntimeError("uia failed")])
        ):
            snapshot = selection.WindowsSelection().capture()
        self.assertIsNone(snapshot.text)

    def test_capture_does_not_log_or_reveal_text_in_repr(self):
        live = make_live(text="secret private words", prefix="secret prefix", suffix="secret suffix")
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(selection, "_uia_session", return_value=FakeSession([live])):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                snapshot = selection.WindowsSelection().capture()
        self.assertEqual(snapshot.text, "secret private words")
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("secret", repr(snapshot))


class SelectionOffsetTests(unittest.TestCase):
    def _offset(self, moved_value, move_hr=0, move_out_of_range=None):
        calls = []

        def fake_com_call(ptr, index, restype, argtypes, *args):
            calls.append((ptr, index, args))
            if index == 3:  # Clone
                args[0]._obj.value = 0x1234
                return 0
            if index == 15:  # MoveEndpointByRange
                return 0
            if index == 14:  # MoveEndpointByUnit
                if move_hr < 0:
                    return move_hr
                args[3]._obj.value = moved_value
                return 0
            return 0

        with mock.patch.object(selection, "_com_call", side_effect=fake_com_call), mock.patch.object(
            selection, "_com_release"
        ):
            if move_out_of_range is not None:
                with self.assertRaises(selection._UiaError):
                    selection._UiaSession._range_start_offset(0x9999)
                return calls, None
            return calls, selection._UiaSession._range_start_offset(0x9999)

    def test_start_offset_probes_toward_start_with_bounded_negative_count(self):
        calls, offset = self._offset(-7)
        self.assertEqual(offset, 7)
        move_calls = [call for call in calls if call[1] == 14]
        self.assertEqual(len(move_calls), 1)
        args = move_calls[0][2]
        self.assertEqual(args[0].value, 0)  # Start endpoint
        self.assertEqual(args[1].value, 0)  # TextUnit_Character
        self.assertEqual(args[2].value, -selection._MAX_START_OFFSET_CHARS)
        self.assertEqual(move_calls[0][0], 0x1234)  # cloned range

    def test_start_offset_accepts_zero_and_rejects_saturation(self):
        _, offset = self._offset(0)
        self.assertEqual(offset, 0)
        for moved, fail in (
            (-selection._MAX_START_OFFSET_CHARS, None),
            (1, None),
            (-selection._MAX_START_OFFSET_CHARS - 1, None),
            (0, -1),
        ):
            with self.subTest(moved=moved, fail=fail):
                if fail is not None:
                    self._offset(0, move_hr=fail, move_out_of_range=True)
                else:
                    self._offset(moved, move_out_of_range=True)


class _FakeClipboardApi:
    def __init__(self):
        self.sequence_number = 10
        self.formats = {selection._CF_UNICODETEXT: self._encode("original")}
        self._memory = {}
        self._sizes = {}
        self._next_handle = 0x1000
        self.open = False
        self.open_calls = 0
        self.empty_calls = 0
        self.set_calls = []
        self.fail_set_remaining = 0
        self.freed = []
        self.sequence_checks_while_open = []

    @staticmethod
    def _encode(text):
        return (text + "\x00").encode("utf-16-le")

    def _allocate(self, data):
        handle = self._next_handle
        self._next_handle += 1
        buffer = (ctypes.c_char * len(data)).from_buffer_copy(data)
        self._memory[handle] = buffer
        self._sizes[handle] = len(data)
        return handle

    def OpenClipboard(self, owner):
        self.open = True
        self.open_calls += 1
        return 1

    def CloseClipboard(self):
        self.open = False
        return 1

    def GetClipboardSequenceNumber(self):
        if self.open:
            self.sequence_checks_while_open.append(self.sequence_number)
        return self.sequence_number

    def EnumClipboardFormats(self, previous):
        for fmt in sorted(self.formats):
            if fmt > previous:
                return fmt
        return 0

    def GetClipboardData(self, fmt):
        if fmt not in self.formats:
            return 0
        return self._allocate(self.formats[fmt])

    def EmptyClipboard(self):
        if not self.open:
            raise AssertionError("EmptyClipboard called without clipboard lock")
        self.empty_calls += 1
        self.formats.clear()
        self.sequence_number += 1
        return 1

    def SetClipboardData(self, fmt, handle):
        if not self.open:
            raise AssertionError("SetClipboardData called without clipboard lock")
        self.set_calls.append((fmt, handle))
        if self.fail_set_remaining:
            self.fail_set_remaining -= 1
            return 0
        size = self._sizes[handle]
        data = ctypes.string_at(ctypes.addressof(self._memory[handle]), size)
        self.formats[fmt] = data
        self._memory.pop(handle, None)
        self._sizes.pop(handle, None)
        self.sequence_number += 1
        return handle


class _FakeClipboardKernel:
    def __init__(self, api):
        self.api = api

    def GlobalAlloc(self, flags, size):
        return self.api._allocate(b"\x00" * size)

    def GlobalLock(self, handle):
        buffer = self.api._memory.get(handle)
        if buffer is None:
            return 0
        return ctypes.addressof(buffer)

    def GlobalUnlock(self, handle):
        return 1

    def GlobalFree(self, handle):
        self.api._memory.pop(handle, None)
        self.api._sizes.pop(handle, None)
        self.api.freed.append(handle)
        return 0

    def GlobalSize(self, handle):
        return self.api._sizes.get(handle, 0)


class SelectionClipboardGuardTests(unittest.TestCase):
    def _snapshot(self):
        live = make_live()
        with mock.patch.object(selection, "_uia_session", return_value=FakeSession([live])):
            snapshot = selection.WindowsSelection().capture()
        self.assertEqual(snapshot.text, live.text)
        return snapshot

    def _patched_api(self):
        api = _FakeClipboardApi()
        return api, _FakeClipboardKernel(api)

    def test_set_text_refuses_when_sequence_changes_between_backup_and_set(self):
        if sys.platform != "win32":
            self.skipTest("Windows only")
        api, kernel = self._patched_api()
        with mock.patch.object(selection, "_USER32", api), mock.patch.object(
            selection, "_KERNEL32", kernel
        ):
            clipboard = selection._Clipboard()
            backup = clipboard.snapshot()
            self.assertIsNotNone(backup)
            self.assertTrue(backup.complete)
            self.assertEqual(backup.sequence, 10)
            external = _FakeClipboardApi._encode("external")
            api.sequence_number += 1
            api.formats[selection._CF_UNICODETEXT] = external
            result = clipboard.set_text("new")
        self.assertIsNone(result)
        self.assertEqual(api.empty_calls, 0)
        self.assertEqual(api.set_calls, [])
        self.assertEqual(api.formats[selection._CF_UNICODETEXT], external)
        self.assertEqual(api.sequence_checks_while_open[-1], 11)

    def test_set_text_returns_sequence_advanced_by_close(self):
        # Real Windows advances the sequence again on CloseClipboard, so the
        # value replace() later compares against is the post-close one.
        if sys.platform != "win32":
            self.skipTest("Windows only")
        api, kernel = self._patched_api()
        with mock.patch.object(selection, "_USER32", api), mock.patch.object(
            selection, "_KERNEL32", kernel
        ):
            clipboard = selection._Clipboard()
            self.assertIsNotNone(clipboard.snapshot())
            original_close = api.CloseClipboard
            dirty = {"value": False}
            original_empty = api.EmptyClipboard

            def empty():
                dirty["value"] = True
                return original_empty()

            def close_advances_after_write():
                closed = original_close()
                if dirty["value"]:
                    dirty["value"] = False
                    api.sequence_number += 1
                return closed

            api.EmptyClipboard = empty
            api.CloseClipboard = close_advances_after_write
            result = clipboard.set_text("new")
            self.assertEqual(result, api.sequence_number)
            self.assertEqual(clipboard.sequence(), result)
        self.assertFalse(api.open)

    def test_set_text_refuses_foreign_write_after_close(self):
        if sys.platform != "win32":
            self.skipTest("Windows only")
        api, kernel = self._patched_api()
        foreign = _FakeClipboardApi._encode("foreign")
        with mock.patch.object(selection, "_USER32", api), mock.patch.object(
            selection, "_KERNEL32", kernel
        ):
            clipboard = selection._Clipboard()
            self.assertIsNotNone(clipboard.snapshot())
            original_close = api.CloseClipboard
            writes = {"count": 0}

            def close_then_foreign_write():
                closed = original_close()
                writes["count"] += 1
                if writes["count"] == 1:
                    api.formats = {selection._CF_UNICODETEXT: foreign}
                    api.sequence_number += 1
                return closed

            api.CloseClipboard = close_then_foreign_write
            result = clipboard.set_text("new")
        self.assertIsNone(result)
        self.assertEqual(api.formats[selection._CF_UNICODETEXT], foreign)
        self.assertFalse(api.open)

    def test_set_text_recovers_backup_when_set_clipboard_data_fails_after_empty(self):
        if sys.platform != "win32":
            self.skipTest("Windows only")
        api, kernel = self._patched_api()
        original = api.formats[selection._CF_UNICODETEXT]
        with mock.patch.object(selection, "_USER32", api), mock.patch.object(
            selection, "_KERNEL32", kernel
        ):
            clipboard = selection._Clipboard()
            clipboard.snapshot()
            api.fail_set_remaining = 1
            result = clipboard.set_text("new")
        self.assertIsNone(result)
        self.assertEqual(api.empty_calls, 1)
        self.assertEqual(len(api.set_calls), 2)
        self.assertIn(api.set_calls[0][1], api.freed)
        self.assertEqual(api.formats[selection._CF_UNICODETEXT], original)
        self.assertFalse(api.open)

    def test_replace_refuses_to_overwrite_clipboard_changed_after_backup(self):
        if sys.platform != "win32":
            self.skipTest("Windows only")
        snapshot = self._snapshot()
        api, kernel = self._patched_api()
        external = _FakeClipboardApi._encode("external")
        with mock.patch.object(selection, "_USER32", api), mock.patch.object(
            selection, "_KERNEL32", kernel
        ):
            clipboard = selection._Clipboard()
            original_snapshot = clipboard.snapshot

            def snapshot_then_external_change():
                backup = original_snapshot()
                api.sequence_number += 1
                api.formats[selection._CF_UNICODETEXT] = external
                return backup

            clipboard.snapshot = snapshot_then_external_change
            with PatchEnv([make_live()], clipboard=clipboard) as runtime:
                result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        runtime.sender.assert_not_called()
        self.assertEqual(api.empty_calls, 0)
        self.assertEqual(api.set_calls, [])
        self.assertEqual(api.formats[selection._CF_UNICODETEXT], external)

    def test_replace_recovers_backup_when_clipboard_set_fails_after_empty(self):
        if sys.platform != "win32":
            self.skipTest("Windows only")
        snapshot = self._snapshot()
        api, kernel = self._patched_api()
        original = api.formats[selection._CF_UNICODETEXT]
        with mock.patch.object(selection, "_USER32", api), mock.patch.object(
            selection, "_KERNEL32", kernel
        ):
            clipboard = selection._Clipboard()
            api.fail_set_remaining = 1
            with PatchEnv([make_live()], clipboard=clipboard) as runtime:
                result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        runtime.sender.assert_not_called()
        self.assertEqual(api.empty_calls, 1)
        self.assertEqual(len(api.set_calls), 2)
        self.assertEqual(api.formats[selection._CF_UNICODETEXT], original)


class SelectionReplaceTests(unittest.TestCase):
    def _snapshot(self, live=None):
        live = make_live() if live is None else live
        with mock.patch.object(selection, "_uia_session", return_value=FakeSession([live])):
            snapshot = selection.WindowsSelection().capture()
        self.assertEqual(snapshot.text, live.text)
        return snapshot

    def test_replace_rejects_bad_inputs_without_touching_uia_or_clipboard(self):
        snapshot = self._snapshot()
        failed = selection.WindowsSelection().capture()
        bad_cases = [
            (snapshot, None),
            (snapshot, ""),
            (snapshot, 42),
            (snapshot, "x" * (selection.MAX_TEXT_CHARS + 1)),
            (snapshot, "a\x00b"),
            (failed, "new"),
            (object(), "new"),
            (None, "new"),
        ]
        for snap, text in bad_cases:
            with self.subTest(text=text, snap=snap):
                with mock.patch.object(selection, "_uia_session") as uia_mock:
                    result = selection.WindowsSelection().replace(snap, text)
                self.assertFalse(result)
                uia_mock.assert_not_called()

    def test_replace_success_pastes_once_and_restores_clipboard(self):
        snapshot = self._snapshot()
        changed = make_live(text="REPLACED", prefix="before ", suffix=" middle target after")
        env = PatchEnv([make_live(), make_live(), changed])
        with env as runtime:
            result = selection.WindowsSelection().replace(snapshot, "REPLACED")
        self.assertTrue(result)
        self.assertEqual(runtime.clipboard.set_calls, ["REPLACED"])
        runtime.sender.assert_called_once_with()
        self.assertEqual(runtime.session.calls, 3)
        self.assertEqual(runtime.session.entered, 1)
        self.assertEqual(runtime.session.exited, 1)
        self.assertEqual(len(runtime.clipboard.restore_calls), 1)
        self.assertEqual(runtime.clipboard.restore_calls[0], (runtime.clipboard.backup, 11))
        self.assertEqual(runtime.clipboard.current, "original clipboard")

    def test_replace_rejects_stale_selection_before_clipboard(self):
        snapshot = self._snapshot()
        stale = make_live(text="something else")
        with PatchEnv([stale]) as runtime:
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        self.assertEqual(runtime.clipboard.set_calls, [])
        self.assertEqual(runtime.clipboard.snapshot_calls, 0)
        runtime.sender.assert_not_called()

    def test_replace_rejects_same_text_and_context_at_different_start_offset(self):
        snapshot = self._snapshot()
        self.assertEqual(snapshot._start_offset, 7)
        # Identical selected text and identical 256-char context, but the
        # selection moved to a different position in the document.
        elsewhere = make_live(start_offset=21)
        with PatchEnv([elsewhere]) as runtime:
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        self.assertEqual(runtime.clipboard.set_calls, [])
        self.assertEqual(runtime.clipboard.snapshot_calls, 0)
        runtime.sender.assert_not_called()

    def test_replace_rejects_changed_identity_and_range(self):
        snapshot = self._snapshot()
        variations = [
            ("runtime_id", (42, 8)),
            ("process_id", 9999),
            ("window_handle", 0x3333),
            ("foreground_hwnd", 0x4444),
            ("control_type", selection._UIA_DOCUMENT_CONTROL_TYPE),
            ("text", "other"),
            ("prefix", "other prefix"),
            ("suffix", " other suffix"),
            ("start_offset", 8),
            ("is_read_only", True),
            ("is_password", True),
        ]
        for field, value in variations:
            with self.subTest(field=field):
                with PatchEnv([make_live(**{field: value})]) as runtime:
                    result = selection.WindowsSelection().replace(snapshot, "new")
                self.assertFalse(result)
                self.assertEqual(runtime.clipboard.set_calls, [])
                self.assertEqual(runtime.clipboard.snapshot_calls, 0)
                runtime.sender.assert_not_called()

    def test_replace_rechecks_immediately_before_ctrl_v(self):
        snapshot = self._snapshot()
        changed = make_live(text="other")
        with PatchEnv([make_live(), changed]) as runtime:
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        self.assertEqual(runtime.clipboard.set_calls, ["new"])
        runtime.sender.assert_not_called()
        self.assertEqual(len(runtime.clipboard.restore_calls), 1)
        self.assertEqual(runtime.clipboard.current, "original clipboard")

    def test_replace_clipboard_set_failure_does_not_send_keys(self):
        snapshot = self._snapshot()
        clipboard = FakeClipboard(fail_set=True)
        with PatchEnv([make_live()], clipboard=clipboard) as runtime:
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        runtime.sender.assert_not_called()
        self.assertEqual(clipboard.restore_calls, [])

    def test_replace_does_not_paste_if_clipboard_changed_after_write(self):
        snapshot = self._snapshot()
        clipboard = FakeClipboard()
        clipboard.change_after_set = "someone else copied"
        with PatchEnv([make_live(), make_live()], clipboard=clipboard) as runtime:
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        runtime.sender.assert_not_called()
        self.assertEqual(clipboard.current, "someone else copied")
        self.assertEqual(clipboard.restore_calls, [])

    def test_replace_does_not_overwrite_intervening_clipboard_change(self):
        snapshot = self._snapshot()
        changed = make_live(text="new")
        env = PatchEnv([make_live(), make_live(), changed])
        with env as runtime:
            runtime.sender.side_effect = lambda: runtime.clipboard.external_copy("someone else copied")
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertTrue(result)
        self.assertEqual(runtime.clipboard.current, "someone else copied")
        self.assertEqual(len(runtime.clipboard.restore_calls), 1)

    def test_replace_keyboard_failure_restores_clipboard(self):
        snapshot = self._snapshot()
        with PatchEnv([make_live(), make_live()]) as runtime:
            runtime.sender.side_effect = RuntimeError("SendInput failed")
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        self.assertEqual(runtime.clipboard.current, "original clipboard")
        self.assertEqual(len(runtime.clipboard.restore_calls), 1)

    def test_replace_incomplete_clipboard_backup_refuses_paste(self):
        snapshot = self._snapshot()
        clipboard = FakeClipboard(complete=False)
        with PatchEnv([make_live(), make_live()], clipboard=clipboard) as runtime:
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        self.assertEqual(clipboard.current, "original clipboard")
        self.assertEqual(clipboard.set_calls, [])
        runtime.sender.assert_not_called()
        self.assertEqual(clipboard.restore_calls, [])

    def test_replace_clipboard_backup_unavailable_refuses_paste(self):
        snapshot = self._snapshot()
        clipboard = FakeClipboard(backup_available=False)
        with PatchEnv([make_live(), make_live()], clipboard=clipboard) as runtime:
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        self.assertEqual(clipboard.current, "original clipboard")
        self.assertEqual(clipboard.set_calls, [])
        runtime.sender.assert_not_called()
        self.assertEqual(clipboard.restore_calls, [])

    def test_replace_revalidation_exception_restores_clipboard(self):
        snapshot = self._snapshot()
        errors = RuntimeError("revalidation failed")
        with PatchEnv([make_live(), errors]) as runtime:
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        self.assertEqual(runtime.clipboard.set_calls, ["new"])
        runtime.sender.assert_not_called()
        self.assertEqual(len(runtime.clipboard.restore_calls), 1)
        self.assertEqual(runtime.clipboard.current, "original clipboard")

    def test_replace_revalidation_sequence_error_restores_clipboard(self):
        snapshot = self._snapshot()
        clipboard = FakeClipboard()
        original_sequence = clipboard.sequence

        def sequence():
            if clipboard.set_calls:
                raise RuntimeError("clipboard sequence failed")
            return original_sequence()

        clipboard.sequence = sequence
        with PatchEnv([make_live(), make_live()], clipboard=clipboard) as runtime:
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        self.assertEqual(clipboard.set_calls, ["new"])
        runtime.sender.assert_not_called()
        self.assertEqual(len(clipboard.restore_calls), 1)
        self.assertEqual(clipboard.current, "original clipboard")

    def test_paste_wait_retries_transient_none_until_range_changes(self):
        snapshot = self._snapshot()
        changed = make_live(text="new")
        with PatchEnv(
            [make_live(), make_live(), None, changed],
            paste_wait=1.0,
        ) as runtime:
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertTrue(result)
        self.assertEqual(runtime.session.calls, 4)
        self.assertEqual(runtime.clipboard.current, "original clipboard")

    def test_paste_wait_retries_errors_until_range_changes(self):
        snapshot = self._snapshot()
        changed = make_live(text="new")
        with PatchEnv(
            [make_live(), make_live(), RuntimeError("busy"), changed],
            paste_wait=1.0,
        ) as runtime:
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertTrue(result)
        self.assertEqual(runtime.session.calls, 4)
        self.assertEqual(runtime.clipboard.current, "original clipboard")

    def test_paste_wait_rejects_focus_or_target_loss_as_unconfirmed(self):
        snapshot = self._snapshot()
        variations = [
            ("focus_lost", dict(has_keyboard_focus=False, text="new")),
            ("foreground_window", dict(foreground_hwnd=0x9999, text="new")),
            ("foreground_process", dict(foreground_pid=9999, text="new")),
            (
                "process",
                dict(process_id=9999, foreground_pid=9999, text="new"),
            ),
            ("runtime_id", dict(runtime_id=(42, 9), text="new")),
            ("window_handle", dict(window_handle=0x9999, text="new")),
            (
                "control_type",
                dict(
                    control_type=selection._UIA_DOCUMENT_CONTROL_TYPE,
                    text="new",
                ),
            ),
        ]
        for name, overrides in variations:
            with self.subTest(name=name):
                with PatchEnv(
                    [make_live(), make_live(), make_live(**overrides)],
                    paste_wait=0.0,
                ) as runtime:
                    result = selection.WindowsSelection().replace(snapshot, "new")
                self.assertFalse(result)
                runtime.sender.assert_called_once_with()
                self.assertEqual(runtime.clipboard.current, "new")
                self.assertEqual(runtime.clipboard.restore_calls, [])

    def test_paste_wait_accepts_collapsed_caret_on_same_target(self):
        snapshot = self._snapshot()
        collapsed = make_live(
            text="",
            prefix=None,
            suffix=None,
            start_offset=None,
            context_ok=False,
        )
        with PatchEnv([make_live(), make_live(), collapsed]) as runtime:
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertTrue(result)
        self.assertEqual(runtime.session.calls, 3)
        self.assertEqual(len(runtime.clipboard.restore_calls), 1)
        self.assertEqual(runtime.clipboard.restore_calls[0], (runtime.clipboard.backup, 11))
        self.assertEqual(runtime.clipboard.current, "original clipboard")

    def test_paste_wait_timeout_returns_false_and_keeps_replacement_ready(self):
        snapshot = self._snapshot()
        with PatchEnv(
            [make_live(), make_live(), make_live()],
            paste_wait=0.0,
        ) as runtime:
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        self.assertGreaterEqual(runtime.session.calls, 3)
        runtime.sender.assert_called_once_with()
        self.assertEqual(runtime.clipboard.current, "new")
        self.assertEqual(runtime.clipboard.restore_calls, [])

    def test_paste_wait_read_errors_return_false_and_keep_replacement_ready(self):
        snapshot = self._snapshot()
        with PatchEnv(
            [make_live(), make_live(), RuntimeError("busy")],
            paste_wait=0.0,
        ) as runtime:
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        self.assertGreaterEqual(runtime.session.calls, 3)
        runtime.sender.assert_called_once_with()
        self.assertEqual(runtime.clipboard.current, "new")
        self.assertEqual(runtime.clipboard.restore_calls, [])

    def test_replace_fails_closed_on_session_error(self):
        snapshot = self._snapshot()
        session = FakeSession([], enter_error=RuntimeError("no COM"))
        clipboard = FakeClipboard()
        with mock.patch.object(selection, "_uia_session", return_value=session), mock.patch.object(
            selection, "_Clipboard", return_value=clipboard
        ):
            result = selection.WindowsSelection().replace(snapshot, "new")
        self.assertFalse(result)
        self.assertEqual(clipboard.set_calls, [])

    def test_capture_and_replace_on_different_worker_threads(self):
        live = make_live()
        selection_instance = selection.WindowsSelection()
        capture_session = FakeSession([live])
        replace_session = FakeSession([live, live, make_live(text="new")])
        clipboard = FakeClipboard()
        by_thread = {
            "capture-worker": capture_session,
            "replace-worker": replace_session,
        }

        def session_factory():
            return by_thread[threading.current_thread().name]

        def run(name, fn, *args):
            result = {}
            error = {}

            def target():
                try:
                    result["value"] = fn(*args)
                except BaseException as exc:  # pragma: no cover - test helper
                    error["value"] = exc

            thread = threading.Thread(target=target, name=name)
            thread.start()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            if "value" in error:
                raise error["value"]
            return result.get("value")

        with mock.patch.object(selection, "_uia_session", side_effect=session_factory), mock.patch.object(
            selection, "_Clipboard", return_value=clipboard
        ), mock.patch.object(selection, "_send_ctrl_v") as sender, mock.patch.object(selection, "_sleep"):
            snapshot = run("capture-worker", selection_instance.capture)
            self.assertEqual(snapshot.text, "target")
            self.assertEqual(capture_session.calls, 1)
            result = run("replace-worker", selection_instance.replace, snapshot, "new")
        self.assertTrue(result)
        self.assertEqual(replace_session.calls, 3)
        sender.assert_called_once_with()
        self.assertEqual(clipboard.current, "original clipboard")

    def test_send_ctrl_v_uses_only_ctrl_and_v_never_enter(self):
        events = []

        class FakeSink:
            def down(self, vk):
                events.append(("down", vk))

            def up(self, vk):
                events.append(("up", vk))

        with mock.patch("bridge.keys.WindowsKeySink", return_value=FakeSink()):
            selection._send_ctrl_v()
        self.assertEqual(events, [("down", 0xA2), ("down", 0x56), ("up", 0x56), ("up", 0xA2)])
        self.assertNotIn(0x0D, [vk for _, vk in events])


# A synthetic local Win32 Edit window. It is launched, focused, used and closed
# by the test itself; it never attaches to any user application.
_SMOKE_HARNESS = r"""
import ctypes
import json
import sys
import threading
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]

class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]

user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.SendMessageW.restype = LRESULT
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = ctypes.c_int
user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.PeekMessageW.argtypes = [
    ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT,
]
user32.PeekMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UpdateWindow.argtypes = [wintypes.HWND]
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetFocus.argtypes = [wintypes.HWND]
user32.SwitchToThisWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
user32.SwitchToThisWindow.restype = None
user32.GetForegroundWindow.restype = wintypes.HWND
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, ctypes.c_int]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.SetActiveWindow.argtypes = [wintypes.HWND]
user32.SetActiveWindow.restype = wintypes.HWND
user32.SetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPCWSTR]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.LoadLibraryW.argtypes = [wintypes.LPCWSTR]
kernel32.LoadLibraryW.restype = wintypes.HMODULE
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.GetCurrentProcessId.restype = wintypes.DWORD
user32.PostQuitMessage.argtypes = [ctypes.c_int]

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_GETTEXT = 0x000D
WM_GETTEXTLENGTH = 0x000E
EM_SETSEL = 0x00B1
EM_GETSEL = 0x00B0
EM_UNDO = 0x00C7

INITIAL = "a" * 300 + "target" + "a" * 300 + "target" + "a" * 300

def get_text(edit):
    length = int(user32.SendMessageW(edit, WM_GETTEXTLENGTH, 0, 0))
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.SendMessageW(edit, WM_GETTEXT, length + 1, ctypes.cast(buf, ctypes.c_void_p).value)
    return buf.value

def get_sel(edit):
    start = wintypes.DWORD(0)
    end = wintypes.DWORD(0)
    user32.SendMessageW(edit, EM_GETSEL, ctypes.cast(ctypes.byref(start), ctypes.c_void_p).value,
                        ctypes.cast(ctypes.byref(end), ctypes.c_void_p).value)
    return int(start.value), int(end.value)

out_lock = threading.Lock()
def emit(obj):
    with out_lock:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()

state = {"hwnd": None, "edit": None}

def wndproc(hwnd, msg, wparam, lparam):
    if msg == WM_DESTROY:
        user32.PostQuitMessage(0)
        return 0
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

def stdin_loop():
    for raw in sys.stdin:
        try:
            cmd = json.loads(raw)
            action = cmd.get("cmd")
            edit = state["edit"]
            if action == "get":
                start, end = get_sel(edit)
                emit({"type": "state", "text": get_text(edit), "start": start, "end": end})
            elif action == "select":
                user32.SendMessageW(edit, EM_SETSEL, int(cmd["start"]), int(cmd["end"]))
                start, end = get_sel(edit)
                emit({"type": "ok", "start": start, "end": end})
            elif action == "undo":
                user32.SendMessageW(edit, EM_UNDO, 0, 0)
                emit({"type": "ok"})
            elif action == "quit":
                emit({"type": "ok"})
                user32.PostMessageW(state["hwnd"], WM_CLOSE, 0, 0)
                return
            else:
                emit({"type": "error", "error": "unknown"})
        except Exception as exc:
            emit({"type": "error", "error": type(exc).__name__})

proc_ref = WNDPROC(wndproc)
hinstance = kernel32.GetModuleHandleW(None)
wc = WNDCLASSEXW()
wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
wc.lpfnWndProc = proc_ref
wc.hInstance = hinstance
wc.lpszClassName = "PassportSelectionSmokeWnd"
user32.RegisterClassExW(ctypes.byref(wc))

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_VISIBLE = 0x10000000
WS_CHILD = 0x40000000
WS_TABSTOP = 0x00010000
WS_BORDER = 0x00800000
ES_MULTILINE = 0x0004
ES_AUTOVSCROLL = 0x0040
SW_SHOW = 5

rich_edit_class = "RICHEDIT50W" if kernel32.LoadLibraryW("msftedit.dll") else "EDIT"
hwnd = user32.CreateWindowExW(
    0, "PassportSelectionSmokeWnd", "Passport selection smoke", WS_OVERLAPPEDWINDOW | WS_VISIBLE,
    100, 100, 520, 140, None, None, hinstance, None
)
edit = user32.CreateWindowExW(
    0, rich_edit_class, INITIAL, WS_CHILD | WS_VISIBLE | WS_TABSTOP | WS_BORDER | ES_MULTILINE | ES_AUTOVSCROLL,
    10, 10, 490, 80, hwnd, None, hinstance, None
)
state["hwnd"] = hwnd
state["edit"] = edit
user32.SendMessageW(edit, EM_SETSEL, 300, 306)
user32.ShowWindow(hwnd, SW_SHOW)
user32.UpdateWindow(hwnd)

def pump_messages():
    pending = MSG()
    while user32.PeekMessageW(ctypes.byref(pending), None, 0, 0, 1):
        user32.TranslateMessage(ctypes.byref(pending))
        user32.DispatchMessageW(ctypes.byref(pending))

def activate(hwnd, edit):
    tid_cur = kernel32.GetCurrentThreadId()
    for _ in range(40):
        if int(user32.GetForegroundWindow() or 0) == int(hwnd):
            user32.SetFocus(edit)
            return True
        fg = user32.GetForegroundWindow()
        fg_pid = wintypes.DWORD(0)
        tid_fg = user32.GetWindowThreadProcessId(fg, ctypes.byref(fg_pid)) if fg else 0
        attached = bool(tid_fg and tid_fg != tid_cur and user32.AttachThreadInput(tid_cur, tid_fg, True))
        ok = False
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
            user32.SetForegroundWindow(hwnd)
            user32.SetActiveWindow(hwnd)
            user32.SetFocus(edit)
            user32.SwitchToThisWindow(hwnd, True)
            pump_messages()
            ok = int(user32.GetForegroundWindow() or 0) == int(hwnd)
            if ok:
                user32.SetFocus(edit)
        finally:
            if attached:
                user32.AttachThreadInput(tid_cur, tid_fg, False)
        if ok:
            return True
        pump_messages()
        time.sleep(0.05)
    return int(user32.GetForegroundWindow() or 0) == int(hwnd)

foreground = activate(hwnd, edit)
emit({"type": "ready", "hwnd": int(hwnd), "foreground": foreground, "pid": int(kernel32.GetCurrentProcessId())})

reader = threading.Thread(target=stdin_loop, daemon=True)
reader.start()
msg = MSG()
while True:
    if user32.GetMessageW(ctypes.byref(msg), None, 0, 0) <= 0:
        break
    user32.TranslateMessage(ctypes.byref(msg))
    user32.DispatchMessageW(ctypes.byref(msg))
"""


_SMOKE_A = "a" * 300
_SMOKE_INITIAL = _SMOKE_A + "target" + _SMOKE_A + "target" + _SMOKE_A


def _clipboard_backup_text(backup):
    if backup is None:
        return None
    for fmt, data in backup.formats:
        if fmt == selection._CF_UNICODETEXT:
            try:
                return data.decode("utf-16-le").split("\x00", 1)[0]
            except Exception:
                return None
    return None


class WindowsSelectionSmokeTests(unittest.TestCase):
    def test_synthetic_edit_smoke_capture_replace_undo_and_clipboard(self):
        if sys.platform != "win32":
            self.skipTest("Windows only")

        clipboard_backup = None
        clipboard = None
        sentinel = "passport-selection-smoke-sentinel"
        try:
            clipboard = selection._Clipboard()
            clipboard_backup = clipboard.snapshot()
            if clipboard_backup is None or not clipboard_backup.complete:
                self.skipTest("clipboard cannot be backed up safely for the smoke test")
            sentinel_seq = clipboard.set_text(sentinel)
            if sentinel_seq is None:
                self.skipTest("clipboard could not be set for the smoke test")

            proc = subprocess.Popen(
                [sys.executable, "-c", _SMOKE_HARNESS],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            if clipboard is not None and clipboard_backup is not None and clipboard_backup.complete:
                try:
                    clipboard.restore(clipboard_backup, clipboard.sequence())
                except Exception:
                    pass
            raise

        lines = queue.Queue()

        def read_stdout():
            try:
                for line in proc.stdout:
                    lines.put(line)
            except Exception:
                pass

        reader = threading.Thread(target=read_stdout, daemon=True)
        reader.start()

        def next_message(timeout=10.0):
            raw = lines.get(timeout=timeout)
            return json.loads(raw)

        def command(obj):
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()
            return next_message()

        def run_in_thread(fn, *args):
            result = {}
            error = {}

            def target():
                try:
                    result["value"] = fn(*args)
                except BaseException as exc:  # pragma: no cover - smoke helper
                    error["value"] = exc

            thread = threading.Thread(target=target, name="selection-smoke-worker")
            thread.start()
            thread.join(10)
            self.assertFalse(thread.is_alive(), "selection call hung")
            if "value" in error:
                raise error["value"]
            return result.get("value")

        def wait_text(expected, timeout=5.0):
            deadline = time.monotonic() + timeout
            last = None
            while True:
                last = command({"cmd": "get"})
                if last.get("text") == expected:
                    return last
                if time.monotonic() >= deadline:
                    self.fail(
                        "text did not settle: expected %r, last %r"
                        % (expected, last.get("text"))
                    )
                time.sleep(0.02)

        adapter = selection.WindowsSelection()
        try:
            ready = next_message()
            self.assertEqual(ready.get("type"), "ready", ready)
            if not ready.get("foreground"):
                # Give the freshly launched test window one more chance to
                # become foreground; skip only when no foreground desktop is
                # available at all.
                hwnd = int(ready["hwnd"])
                user32 = selection._USER32
                kernel32 = selection._KERNEL32
                user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
                user32.SetForegroundWindow.restype = ctypes.c_int
                user32.AttachThreadInput.argtypes = [
                    ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int
                ]
                user32.AttachThreadInput.restype = ctypes.c_int
                kernel32.GetCurrentThreadId.restype = ctypes.c_ulong
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline:
                    if int(user32.GetForegroundWindow() or 0) == hwnd:
                        break
                    fg = user32.GetForegroundWindow()
                    tid_cur = kernel32.GetCurrentThreadId()
                    fg_pid = ctypes.c_ulong(0)
                    tid_fg = (
                        user32.GetWindowThreadProcessId(fg, ctypes.byref(fg_pid))
                        if fg
                        else 0
                    )
                    attached = bool(
                        tid_fg
                        and tid_fg != tid_cur
                        and user32.AttachThreadInput(tid_cur, tid_fg, 1)
                    )
                    try:
                        user32.SetForegroundWindow(hwnd)
                    finally:
                        if attached:
                            user32.AttachThreadInput(tid_cur, tid_fg, 0)
                    time.sleep(0.05)
                if int(user32.GetForegroundWindow() or 0) != hwnd:
                    self.skipTest("no interactive foreground desktop for smoke test")

            smoke_initial = _SMOKE_INITIAL
            first_expected = smoke_initial[:300] + "REPLACED" + smoke_initial[306:]
            second_expected = smoke_initial[:606] + "SECOND" + smoke_initial[612:]

            snapshot = run_in_thread(adapter.capture)
            self.assertEqual(snapshot.text, "target")
            self.assertEqual(snapshot._start_offset, 300)

            ok = run_in_thread(adapter.replace, snapshot, "REPLACED")
            self.assertTrue(ok)
            wait_text(first_expected)

            # Clipboard must contain the sentinel restored by replace.
            current_backup = clipboard.snapshot()
            self.assertIsNotNone(current_backup)
            self.assertEqual(_clipboard_backup_text(current_backup), sentinel)

            # Stale snapshot must not replace the collapsed selection.
            self.assertFalse(run_in_thread(adapter.replace, snapshot, "STALE"))
            self.assertEqual(wait_text(first_expected)["text"], first_expected)

            # Native undo restores the original text.
            command({"cmd": "undo"})
            wait_text(smoke_initial)

            # Same text and identical 256-char context elsewhere: select the
            # first occurrence, capture, then move to the second occurrence.
            # The stale snapshot must be rejected by the start offset; a fresh
            # snapshot must replace only the second occurrence.
            command({"cmd": "select", "start": 300, "end": 306})
            first_snapshot = run_in_thread(adapter.capture)
            self.assertEqual(first_snapshot.text, "target")
            self.assertEqual(first_snapshot._start_offset, 300)
            self.assertEqual(first_snapshot._prefix, "a" * 256)
            self.assertEqual(first_snapshot._suffix, "a" * 256)
            command({"cmd": "select", "start": 606, "end": 612})
            self.assertFalse(run_in_thread(adapter.replace, first_snapshot, "STALE"))
            self.assertEqual(wait_text(smoke_initial)["text"], smoke_initial)

            second_snapshot = run_in_thread(adapter.capture)
            self.assertEqual(second_snapshot.text, "target")
            self.assertEqual(second_snapshot._start_offset, 606)
            self.assertEqual(second_snapshot._prefix, first_snapshot._prefix)
            self.assertEqual(second_snapshot._suffix, first_snapshot._suffix)
            self.assertTrue(run_in_thread(adapter.replace, second_snapshot, "SECOND"))
            wait_text(second_expected)
            command({"cmd": "undo"})
            wait_text(smoke_initial)
        finally:
            try:
                if proc.poll() is None:
                    try:
                        command({"cmd": "quit"})
                    except Exception:
                        pass
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        proc.terminate()
                        try:
                            proc.wait(timeout=2)
                        except Exception:
                            proc.kill()
                            proc.wait(timeout=2)
            except Exception:
                pass
            if clipboard is not None and clipboard_backup is not None and clipboard_backup.complete:
                try:
                    # Only restore the user's original clipboard if the current
                    # clipboard is still our smoke sentinel.
                    current_seq = clipboard.sequence()
                    current_backup = clipboard.snapshot()
                    smoke_texts = {sentinel, "REPLACED", "SECOND"}
                    if _clipboard_backup_text(current_backup) in smoke_texts:
                        clipboard.restore(clipboard_backup, current_seq)
                except Exception:
                    pass
            try:
                for stream in (proc.stdin, proc.stdout):
                    if stream is not None:
                        stream.close()
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
