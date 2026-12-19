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


if __name__ == "__main__":
    unittest.main()
