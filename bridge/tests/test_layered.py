import ctypes
import sys
import time
import tkinter as tk
import unittest
from types import SimpleNamespace

from bridge.layered import SceneWindow
from bridge.stage import Plate

OFF_SCREEN = (-9000, 3000, -8800, 3100)


class PlaceTests(unittest.TestCase):
    def test_a_monitor_left_of_or_above_the_main_one_keeps_its_place(self):
        """Tk reads "-1050" as a distance from the right edge, and "+-1050" as a place."""
        asked = []
        window = SceneWindow(None)
        window._top = SimpleNamespace(geometry=asked.append)
        window._sink = SimpleNamespace(place=lambda **_: None)
        window._place((-1050, -278, -750, -78), True)
        self.assertEqual(asked, ["300x200+-1050+-278"])


@unittest.skipUnless(sys.platform == "win32", "needs Windows hit testing")
class MouseTests(unittest.TestCase):
    """Real windows, parked off the desktop. Windows itself says who gets the mouse."""

    def under_the_mouse(self, on_pointer):
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32")
        user32.WindowFromPoint.argtypes = [wintypes.POINT]
        user32.WindowFromPoint.restype = wintypes.HWND
        root = tk.Tk()
        root.withdraw()
        window = SceneWindow(root, on_pointer=on_pointer)
        try:
            window.present([Plate("card", OFF_SCREEN, 10)], [])
            end = time.monotonic() + 0.8
            while time.monotonic() < end:
                root.update()
                time.sleep(0.005)
            found = user32.WindowFromPoint(wintypes.POINT(-8900, 3050))
            return found, window._sink.winfo_id(), window.wrapper
        finally:
            window.close()
            root.destroy()

    def test_a_card_with_buttons_gets_the_mouse(self):
        found, sink, _ = self.under_the_mouse(lambda *_: None)
        self.assertEqual(found, sink)

    def test_a_passive_window_lets_the_mouse_through(self):
        found, sink, wrapper = self.under_the_mouse(None)
        self.assertNotIn(found, (sink, wrapper))


if __name__ == "__main__":
    unittest.main()
