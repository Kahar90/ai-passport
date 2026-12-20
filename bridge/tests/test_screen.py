import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import unittest
from unittest import mock

from PIL import Image

from bridge import screen
from bridge.ask import AskImage


class FakeRect:
    def __init__(self, left=0, top=0, right=0, bottom=0):
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom


class FakeDwm:
    def __init__(self, result=0, rect=None):
        self.result = result
        self.rect = rect
        self.calls = []

    def DwmGetWindowAttribute(self, hwnd, attr, ref, size):
        self.calls.append((hwnd, attr, size))
        if self.rect is not None:
            target = ref._obj
            target.left = self.rect.left
            target.top = self.rect.top
            target.right = self.rect.right
            target.bottom = self.rect.bottom
        return self.result


class FakeUser32:
    def __init__(self, is_window=True, is_iconic=False):
        self._is_window = is_window
        self._is_iconic = is_iconic

    def IsWindow(self, hwnd):
        return self._is_window

    def IsIconic(self, hwnd):
        return self._is_iconic


class WindowRectTests(unittest.TestCase):
    def run_rect(self, hwnd, dwm, user32):
        with mock.patch.object(screen, "_IS_WINDOWS", True), mock.patch.object(
            screen, "_dwmapi", dwm
        ), mock.patch.object(screen, "_user32", user32):
            return screen.window_rect(hwnd)

    def test_returns_rect_from_dwm(self):
        dwm = FakeDwm(rect=FakeRect(10, 20, 110, 220))
        self.assertEqual(
            self.run_rect(42, dwm, FakeUser32()), (10, 20, 110, 220)
        )
        self.assertEqual(len(dwm.calls), 1)
        self.assertEqual(dwm.calls[0][0], 42)
        self.assertEqual(dwm.calls[0][1], screen.DWMWA_EXTENDED_FRAME_BOUNDS)

    def test_none_cases(self):
        good = FakeRect(0, 0, 10, 10)
        self.assertIsNone(self.run_rect(0, FakeDwm(rect=good), FakeUser32()))
        self.assertIsNone(
            self.run_rect(42, FakeDwm(rect=good), FakeUser32(is_window=False))
        )
        self.assertIsNone(
            self.run_rect(42, FakeDwm(rect=good), FakeUser32(is_iconic=True))
        )
        self.assertIsNone(
            self.run_rect(42, FakeDwm(result=5, rect=good), FakeUser32())
        )
        self.assertIsNone(
            self.run_rect(42, FakeDwm(rect=FakeRect(10, 10, 10, 10)), FakeUser32())
        )
        self.assertIsNone(
            self.run_rect(42, FakeDwm(rect=FakeRect(10, 10, 5, 20)), FakeUser32())
        )

    def test_never_raises(self):
        class Boom:
            def IsWindow(self, hwnd):
                raise RuntimeError("boom")

        self.assertIsNone(self.run_rect(42, FakeDwm(), Boom()))

    def test_off_windows_returns_none(self):
        with mock.patch.object(screen, "_IS_WINDOWS", False):
            self.assertIsNone(screen.window_rect(42))


class CaptureWindowTests(unittest.TestCase):
    def test_grabs_bbox_and_encodes(self):
        image = Image.new("RGB", (100, 200), "white")
        encoded = AskImage("image/jpeg", b"jpeg")
        with mock.patch.object(screen, "_IS_WINDOWS", True), mock.patch.object(
            screen, "window_rect", return_value=(10, 20, 110, 220)
        ), mock.patch.object(screen, "ImageGrab") as grab, mock.patch.object(
            screen, "encode_area", return_value=encoded
        ) as enc:
            grab.grab.return_value = image
            self.assertIs(screen.capture_window(42), encoded)
            grab.grab.assert_called_once_with(bbox=(10, 20, 110, 220), all_screens=True)
            enc.assert_called_once_with(image)

    def test_none_when_rect_none(self):
        with mock.patch.object(screen, "_IS_WINDOWS", True), mock.patch.object(
            screen, "window_rect", return_value=None
        ), mock.patch.object(screen, "ImageGrab") as grab:
            self.assertIsNone(screen.capture_window(42))
            grab.grab.assert_not_called()

    def test_none_on_grab_exception(self):
        with mock.patch.object(screen, "_IS_WINDOWS", True), mock.patch.object(
            screen, "window_rect", return_value=(0, 0, 10, 10)
        ), mock.patch.object(screen, "ImageGrab") as grab:
            grab.grab.side_effect = OSError("no screen")
            self.assertIsNone(screen.capture_window(42))

    def test_none_on_encode_exception(self):
        with mock.patch.object(screen, "_IS_WINDOWS", True), mock.patch.object(
            screen, "window_rect", return_value=(0, 0, 10, 10)
        ), mock.patch.object(screen, "ImageGrab") as grab, mock.patch.object(
            screen, "encode_area", side_effect=ValueError("bad")
        ):
            grab.grab.return_value = Image.new("RGB", (10, 10))
            self.assertIsNone(screen.capture_window(42))

    def test_off_windows_returns_none(self):
        with mock.patch.object(screen, "_IS_WINDOWS", False), mock.patch.object(
            screen, "ImageGrab"
        ) as grab:
            self.assertIsNone(screen.capture_window(42))
            grab.grab.assert_not_called()


class DialogTests(unittest.TestCase):
    """Window 1 is the app, 9 another app, and the rest are its dialogs."""

    OWNERS = {2: 1, 3: 4, 5: 6, 7: 2}
    HIDDEN = (4, 6)
    PROCESS = {9: 90}
    RECTS = {1: (0, 0, 10, 10), 4: (0, 0, 10, 10), 6: (5, 5, 20, 20), 8: (0, 0, 10, 10), 9: (0, 0, 10, 10)}
    FRONT_TO_BACK = (3, 4, 9, 1, 8)

    def belongs(self, front, hwnd=1):
        user32 = mock.Mock()

        def get_window(window, which):
            if which == 4:
                return self.OWNERS.get(window)
            order = self.FRONT_TO_BACK + (None,)
            return order[order.index(window) + 1] if window in order else None

        user32.GetWindow = get_window
        user32.IsWindowVisible = lambda window: window not in self.HIDDEN

        def process(window, ref):
            ref._obj.value = self.PROCESS.get(window, 10)

        user32.GetWindowThreadProcessId = process
        with mock.patch.object(screen, "_IS_WINDOWS", True), mock.patch.object(
            screen, "_user32", _Functions(user32)
        ), mock.patch.object(screen, "window_rect", self.RECTS.get):
            return screen.belongs_to(front, hwnd)

    def test_dialogs_of_the_app_belong_to_it(self):
        self.assertTrue(self.belongs(1))
        self.assertTrue(self.belongs(2))
        self.assertTrue(self.belongs(7), "a dialog of a dialog")
        self.assertTrue(self.belongs(7, 2), "guidance that began in a dialog")
        self.assertFalse(self.belongs(1, 2), "back in the app behind that dialog")
        self.assertTrue(self.belongs(3), "a hidden owner over the workbook")
        self.assertFalse(self.belongs(3, 8), "the dialog of the workbook in front of this one")
        self.assertFalse(self.belongs(5), "a hidden owner over another workbook")
        self.assertFalse(self.belongs(9))


class _Functions:
    """Functions that accept argtypes, as ctypes ones do."""

    def __init__(self, source):
        for name in ("GetWindow", "IsWindowVisible", "GetWindowThreadProcessId"):
            setattr(self, name, mock.Mock(side_effect=getattr(source, name)))


class DifferenceTests(unittest.TestCase):
    def test_only_the_place_of_the_control_matters(self):
        bounds, control = (100, 100, 2900, 1900), (300, 300, 500, 360)
        plain, elsewhere, there = (
            self.picture(*boxes).data for boxes in ((), ((700, 600, 1300, 850),), ((90, 90, 400, 300),))
        )
        self.assertTrue(screen.unchanged_at(plain, elsewhere, bounds, control))
        self.assertFalse(screen.unchanged_at(plain, there, bounds, control))

    def picture(self, *boxes):
        image = Image.new("RGB", (1400, 900), "white")
        for box in boxes:
            image.paste("black", box)
        return screen.encode_area(image)

    def test_a_menu_counts_and_a_caret_does_not(self):
        plain = self.picture()
        self.assertFalse(screen.looks_different(plain, plain))
        self.assertFalse(screen.looks_different(plain, self.picture((100, 100, 102, 120))))
        self.assertTrue(screen.looks_different(plain, self.picture((100, 100, 300, 400))))

    def test_a_pressed_button_alone_is_no_answer(self):
        bounds, button = (100, 100, 2900, 1900), (300, 300, 700, 900)
        plain, pressed, dialog = self.picture(), self.picture((100, 100, 300, 400)), self.picture((600, 400, 1000, 700))
        self.assertFalse(screen.looks_different(plain, pressed, bounds, button))
        self.assertTrue(screen.looks_different(plain, dialog, bounds, button))


if __name__ == "__main__":
    unittest.main()
