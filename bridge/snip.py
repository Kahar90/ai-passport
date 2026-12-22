"""Screen area capture overlay for Ask Passport."""

from __future__ import annotations

import ctypes
import io
import sys
import tkinter as tk
import tkinter.font as tkfont
from typing import Any, Callable, Optional, Tuple

from PIL import Image, ImageDraw, ImageEnhance, ImageGrab, ImageTk

from .ask import AskImage
from .overlay import SUPERSAMPLE, _rgb

_IS_WINDOWS = sys.platform == "win32"

MAX_AREA_EDGE = 1568
MAX_AREA_BYTES = int(2.5 * 1024 * 1024)
JPEG_QUALITY = 85
MIN_JPEG_QUALITY = 40
QUALITY_STEP = 15
SHRINK_FACTOR = 0.8
MIN_DRAG = 8
DIM_FACTOR = 0.45
BRIGHT_MS = 40  # after the overlay is up
_DIM_LUT = [int(value * DIM_FACTOR) for value in range(256)] * 3

CARD_BG = "#142036"
CARD_BORDER = "#2a3a55"
MUTED_TEXT = "#b5c6dd"
TITLE_TEXT = "#ffffff"
INPUT_FOCUS = "#638cfb"
HINT_TEXT = "Drag to capture an area \u00b7 Esc to cancel"

if _IS_WINDOWS:
    from ctypes import wintypes

    class _POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", _RECT),
            ("rcWork", _RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    try:
        _user32 = ctypes.windll.user32
        _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        _user32.GetSystemMetrics.restype = ctypes.c_int
        _user32.GetCursorPos.argtypes = [ctypes.c_void_p]
        _user32.GetCursorPos.restype = wintypes.BOOL
        _user32.MonitorFromPoint.argtypes = [_POINT, wintypes.DWORD]
        _user32.MonitorFromPoint.restype = wintypes.HMONITOR
        _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
        _user32.GetMonitorInfoW.restype = wintypes.BOOL
        _user32.GetParent.argtypes = [wintypes.HWND]
        _user32.GetParent.restype = wintypes.HWND
        _user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        _user32.SetWindowPos.restype = wintypes.BOOL
        _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        _user32.ShowWindow.restype = wintypes.BOOL
        _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        _user32.SetForegroundWindow.restype = wintypes.BOOL
    except Exception:
        _user32 = None


def normalize_drag(
    start: Tuple[int, int], end: Tuple[int, int]
) -> Tuple[int, int, int, int]:
    x1, y1 = int(start[0]), int(start[1])
    x2, y2 = int(end[0]), int(end[1])
    return min(x1, x2), min(y1, y2), abs(x2 - x1), abs(y2 - y1)


def clamp_rect(
    rect: Tuple[int, int, int, int],
    virtual_screen: Tuple[int, int, int, int],
) -> Tuple[int, int, int, int]:
    x, y, width, height = (int(value) for value in rect)
    left, top, right, bottom = (int(value) for value in virtual_screen)
    if right < left:
        right = left
    if bottom < top:
        bottom = top
    width = max(0, width)
    height = max(0, height)
    x1 = min(max(x, left), right)
    y1 = min(max(y, top), bottom)
    x2 = min(max(x + width, left), right)
    y2 = min(max(y + height, top), bottom)
    return x1, y1, x2 - x1, y2 - y1


def _fit_long_edge(image: Image.Image) -> Image.Image:
    width, height = image.size
    if width < 1 or height < 1:
        raise ValueError("area image must not be empty")
    if max(width, height) <= MAX_AREA_EDGE:
        return image
    if width >= height:
        new_width = MAX_AREA_EDGE
        new_height = max(1, int(round(height * new_width / width)))
    else:
        new_height = MAX_AREA_EDGE
        new_width = max(1, int(round(width * new_height / height)))
    return image.resize((new_width, new_height), Image.LANCZOS)


def _jpeg_bytes(image: Image.Image, quality: int) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=int(quality))
    return buffer.getvalue()


def encode_area(image: Image.Image) -> AskImage:
    if not isinstance(image, Image.Image):
        raise ValueError("area must be a PIL image")
    rgb = image if image.mode == "RGB" else image.convert("RGB")
    resized = _fit_long_edge(rgb)
    quality = JPEG_QUALITY
    while True:
        data = _jpeg_bytes(resized, quality)
        if len(data) <= MAX_AREA_BYTES:
            return AskImage("image/jpeg", data)
        if quality > MIN_JPEG_QUALITY:
            quality = max(MIN_JPEG_QUALITY, quality - QUALITY_STEP)
            continue
        width, height = resized.size
        if width <= 1 and height <= 1:
            return AskImage("image/jpeg", data)
        new_width = max(1, int(round(width * SHRINK_FACTOR)))
        new_height = max(1, int(round(height * SHRINK_FACTOR)))
        if new_width == width and new_height == height:
            new_width = max(1, width - 1)
            new_height = max(1, height - 1)
        resized = resized.resize((new_width, new_height), Image.LANCZOS)


def _virtual_screen(root: tk.Misc) -> Tuple[int, int, int, int]:
    if _IS_WINDOWS and _user32 is not None:
        try:
            left = int(_user32.GetSystemMetrics(76))
            top = int(_user32.GetSystemMetrics(77))
            width = int(_user32.GetSystemMetrics(78))
            height = int(_user32.GetSystemMetrics(79))
            if width > 0 and height > 0:
                return left, top, left + width, top + height
        except Exception:
            pass
    return 0, 0, int(root.winfo_screenwidth()), int(root.winfo_screenheight())


def _cursor_point(root: tk.Misc) -> Tuple[int, int]:
    if _IS_WINDOWS and _user32 is not None:
        try:
            point = _POINT()
            if _user32.GetCursorPos(ctypes.byref(point)):
                return int(point.x), int(point.y)
        except Exception:
            pass
    try:
        return int(root.winfo_pointerx()), int(root.winfo_pointery())
    except Exception:
        return 0, 0


def _monitor_bounds(
    x: int,
    y: int,
    fallback: Tuple[int, int, int, int],
) -> Tuple[int, int, int, int]:
    if _IS_WINDOWS and _user32 is not None:
        try:
            monitor = _user32.MonitorFromPoint(_POINT(int(x), int(y)), 1)
            if monitor:
                info = _MONITORINFO()
                info.cbSize = ctypes.sizeof(_MONITORINFO)
                if _user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                    rect = info.rcMonitor
                    if rect.right > rect.left and rect.bottom > rect.top:
                        return (
                            int(rect.left),
                            int(rect.top),
                            int(rect.right),
                            int(rect.bottom),
                        )
        except Exception:
            pass
    return fallback


def _pill_photo(
    width: int,
    height: int,
    radius: int,
    border: int,
    master: tk.Misc,
) -> Any:
    width = max(1, int(width))
    height = max(1, int(height))
    scale = SUPERSAMPLE
    big = Image.new("RGBA", (width * scale, height * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(big)
    draw.rounded_rectangle(
        (0, 0, width * scale - 1, height * scale - 1),
        radius=max(0, int(radius)) * scale,
        fill=_rgb(CARD_BG) + (255,),
        outline=_rgb(CARD_BORDER) + (255,),
        width=max(1, int(border)) * scale,
    )
    small = big.resize((width, height), Image.LANCZOS)
    return ImageTk.PhotoImage(small, master=master)


class SnipOverlay:
    _bright_photo: Any = None
    _display: Optional[Image.Image] = None  # what the bright picture is made of

    def __init__(self, root: tk.Misc, scale: Optional[float] = None) -> None:
        self._root = root
        if scale is None:
            try:
                scale = float(root.winfo_fpixels("1i")) / 96.0
            except Exception:
                scale = 1.0
        self._scale = max(0.75, float(scale))
        self._window: Optional[tk.Toplevel] = None
        self._canvas: Optional[tk.Canvas] = None
        self._done: Optional[Callable[[Optional[AskImage]], None]] = None
        self._screenshot: Optional[Image.Image] = None
        self._screen_left = 0
        self._screen_top = 0
        self._screen_width = 0
        self._screen_height = 0
        self._start: Optional[Tuple[int, int]] = None
        self._dragging = False
        self._finished = False
        self._selection: Tuple[int, int, int, int] = (0, 0, 0, 0)
        self._background_photo: Any = None
        self._selection_photo: Any = None
        self._hint_photo: Any = None
        self._hint_bg_photo: Any = None
        self._highlight_frame: Optional[tk.Frame] = None
        self._highlight_canvas: Optional[tk.Canvas] = None
        self._hint_canvas: Optional[tk.Canvas] = None
        self._size_canvas: Optional[tk.Canvas] = None
        self._selection_image_item: Optional[int] = None
        self._selection_rect_item: Optional[int] = None
        self._size_rect_item: Optional[int] = None
        self._size_text_item: Optional[int] = None
        self._hint_font: Optional[tkfont.Font] = None
        self._label_font: Optional[tkfont.Font] = None

    def px(self, value: float) -> int:
        return int(round(float(value) * self._scale))

    def capture(self, on_done: Callable[[Optional[AskImage]], None]) -> None:
        if not callable(on_done):
            raise TypeError("on_done must be callable")
        if self._window is not None:
            self.close()
        self._done = on_done
        self._finished = False
        try:
            left, top, right, bottom = _virtual_screen(self._root)
            width = right - left
            height = bottom - top
            if width <= 0 or height <= 0:
                raise ValueError("virtual screen is empty")
            screenshot = ImageGrab.grab(all_screens=True)
            if not isinstance(screenshot, Image.Image):
                raise ValueError("screenshot failed")
            if screenshot.mode != "RGB":
                screenshot = screenshot.convert("RGB")
            self._screenshot = screenshot
            self._screen_left = left
            self._screen_top = top
            self._screen_width = width
            self._screen_height = height
            self._build()
        except Exception:
            done = self._done
            self._done = None
            self._finished = True
            self._teardown()
            if done is not None:
                done(None)

    def close(self) -> None:
        self._finished = True
        self._done = None
        self._teardown()

    def _build(self) -> None:
        top = tk.Toplevel(self._root)
        top.withdraw()
        top.overrideredirect(True)
        top.configure(bg="#000000")
        try:
            top.wm_attributes("-topmost", True)
        except tk.TclError:
            pass
        try:
            top.wm_attributes("-toolwindow", True)
        except tk.TclError:
            pass
        canvas = tk.Canvas(
            top,
            bg="#000000",
            highlightthickness=0,
            borderwidth=0,
            relief="flat",
            cursor="crosshair",
        )
        canvas.place(
            x=0,
            y=0,
            width=self._screen_width,
            height=self._screen_height,
        )
        self._window = top
        self._canvas = canvas
        self._hint_font = tkfont.Font(
            root=top,
            family="Segoe UI",
            size=-max(1, self.px(12)),
            weight="normal",
        )
        self._label_font = tkfont.Font(
            root=top,
            family="Segoe UI",
            size=-max(1, self.px(11)),
            weight="normal",
        )
        screenshot = self._screenshot
        if screenshot is None:
            raise ValueError("screenshot missing")
        display = screenshot
        if screenshot.size != (self._screen_width, self._screen_height):
            display = screenshot.resize(
                (self._screen_width, self._screen_height), Image.LANCZOS
            )
        dimmed = display.point(_DIM_LUT)
        self._background_photo = ImageTk.PhotoImage(dimmed, master=top)
        self._display = display
        canvas.create_image(
            0,
            0,
            anchor="nw",
            image=self._background_photo,
            tags=("background",),
        )
        highlight = tk.Frame(
            top,
            borderwidth=0,
            highlightthickness=0,
            bd=0,
            bg="#000000",
        )
        highlight_canvas = tk.Canvas(
            highlight,
            borderwidth=0,
            highlightthickness=0,
            bd=0,
            relief="flat",
            width=self._screen_width,
            height=self._screen_height,
        )
        highlight_canvas.place(x=0, y=0)
        self._selection_image_item = highlight_canvas.create_image(
            0,
            0,
            anchor="nw",
        )
        self._selection_rect_item = highlight_canvas.create_rectangle(
            0,
            0,
            1,
            1,
            outline=INPUT_FOCUS,
            width=1,
        )
        self._highlight_frame = highlight
        self._highlight_canvas = highlight_canvas
        size_canvas = tk.Canvas(
            top,
            borderwidth=0,
            highlightthickness=0,
            bd=0,
            relief="flat",
            bg=CARD_BG,
        )
        self._size_canvas = size_canvas
        self._size_rect_item = size_canvas.create_rectangle(
            0,
            0,
            1,
            1,
            fill=CARD_BG,
            outline=CARD_BORDER,
            width=1,
        )
        self._size_text_item = size_canvas.create_text(
            0,
            0,
            anchor="nw",
            text="",
            font=self._label_font,
            fill=TITLE_TEXT,
        )
        self._create_hint(top, dimmed)
        canvas.bind("<ButtonPress-1>", self._on_press)
        canvas.bind("<B1-Motion>", self._on_drag)
        canvas.bind("<ButtonRelease-1>", self._on_release)
        canvas.bind("<Button-3>", self._on_cancel)
        canvas.bind("<Escape>", self._on_cancel)
        top.bind("<Escape>", self._on_cancel)
        top.bind("<Button-3>", self._on_cancel)
        top.geometry(
            f"{self._screen_width}x{self._screen_height}+0+0"
        )
        top.update_idletasks()
        self._show_window(top)
        try:
            canvas.focus_set()
        except tk.TclError:
            pass
        self._root.after(BRIGHT_MS, lambda: self._window is top and self._brighten())

    def _brighten(self) -> None:
        """Make the picture that shows inside the selection. Nobody waits for it to open."""
        if self._bright_photo is None and self._display is not None and self._highlight_canvas is not None:
            self._bright_photo = ImageTk.PhotoImage(self._display, master=self._window)
            self._highlight_canvas.itemconfigure(self._selection_image_item, image=self._bright_photo)

    def _create_hint(
        self, top: tk.Toplevel, dimmed: Optional[Image.Image] = None
    ) -> None:
        font = self._hint_font
        if font is None:
            return
        text_width = font.measure(HINT_TEXT)
        text_height = font.metrics("linespace")
        pad_x = self.px(14)
        pad_y = self.px(7)
        width = text_width + 2 * pad_x
        height = text_height + 2 * pad_y
        pointer_x, pointer_y = _cursor_point(self._root)
        fallback = (
            self._screen_left,
            self._screen_top,
            self._screen_left + self._screen_width,
            self._screen_top + self._screen_height,
        )
        left, top_y, right, bottom = _monitor_bounds(
            pointer_x, pointer_y, fallback
        )
        x = left + max(0, (right - left - width) // 2)
        y = top_y + self.px(18)
        if y + height > bottom:
            y = max(top_y, bottom - height)
        local_x = x - self._screen_left
        local_y = y - self._screen_top
        photo = _pill_photo(
            width,
            height,
            self.px(10),
            max(1, self.px(1)),
            top,
        )
        self._hint_photo = photo
        hint_canvas = tk.Canvas(
            top,
            width=width,
            height=height,
            borderwidth=0,
            highlightthickness=0,
            bd=0,
            relief="flat",
            bg=CARD_BG,
        )
        if dimmed is not None:
            try:
                bg_crop = dimmed.crop(
                    (local_x, local_y, local_x + width, local_y + height)
                )
                self._hint_bg_photo = ImageTk.PhotoImage(bg_crop, master=top)
                hint_canvas.create_image(0, 0, anchor="nw", image=self._hint_bg_photo)
            except Exception:
                pass
        hint_canvas.create_image(0, 0, anchor="nw", image=photo)
        hint_canvas.create_text(
            width / 2.0,
            height / 2.0,
            text=HINT_TEXT,
            font=font,
            fill=MUTED_TEXT,
        )
        hint_canvas.place(x=local_x, y=local_y, width=width, height=height)
        try:
            hint_canvas.lift()
        except tk.TclError:
            pass
        self._hint_canvas = hint_canvas

    def _show_window(self, top: tk.Toplevel) -> None:
        if _IS_WINDOWS and _user32 is not None:
            try:
                client = int(top.winfo_id())
                hwnd = int(_user32.GetParent(client) or client)
                if hwnd:
                    shown = _user32.SetWindowPos(
                        hwnd,
                        -1,
                        int(self._screen_left),
                        int(self._screen_top),
                        int(self._screen_width),
                        int(self._screen_height),
                        0x0040,
                    )
                    if shown:
                        _user32.ShowWindow(hwnd, 5)
                        _user32.SetForegroundWindow(hwnd)
                        try:
                            top.focus_force()
                        except Exception:
                            pass
                        return
            except Exception:
                pass
        try:
            left = self._screen_left if self._screen_left >= 0 else 0
            top_y = self._screen_top if self._screen_top >= 0 else 0
            top.geometry(
                f"{self._screen_width}x{self._screen_height}+{left}+{top_y}"
            )
            top.deiconify()
            top.lift()
            top.focus_force()
        except Exception:
            pass

    def _teardown(self) -> None:
        window = self._window
        self._window = None
        self._canvas = None
        self._screenshot = None
        self._done = None
        self._start = None
        self._dragging = False
        self._selection = (0, 0, 0, 0)
        self._background_photo = None
        self._bright_photo = None
        self._display = None
        self._selection_photo = None
        self._hint_photo = None
        self._hint_bg_photo = None
        self._highlight_frame = None
        self._highlight_canvas = None
        self._hint_canvas = None
        self._size_canvas = None
        self._selection_image_item = None
        self._selection_rect_item = None
        self._size_rect_item = None
        self._size_text_item = None
        self._hint_font = None
        self._label_font = None
        if window is not None:
            try:
                window.destroy()
            except Exception:
                pass

    def _local_point(self, event: Any) -> Tuple[int, int]:
        try:
            x = int(event.x_root) - self._screen_left
            y = int(event.y_root) - self._screen_top
        except Exception:
            x = int(event.x)
            y = int(event.y)
        return self._clamped_point(x, y)

    def _clamped_point(self, x: int, y: int) -> Tuple[int, int]:
        return (
            min(max(int(x), 0), self._screen_width),
            min(max(int(y), 0), self._screen_height),
        )

    def _image_box(
        self, rect: Tuple[int, int, int, int]
    ) -> Tuple[int, int, int, int]:
        screenshot = self._screenshot
        if screenshot is None:
            return 0, 0, 0, 0
        x, y, width, height = rect
        scale_x = screenshot.width / max(1, self._screen_width)
        scale_y = screenshot.height / max(1, self._screen_height)
        left = max(
            0,
            min(screenshot.width, int(round(x * scale_x))),
        )
        top = max(
            0,
            min(screenshot.height, int(round(y * scale_y))),
        )
        right = max(
            left,
            min(
                screenshot.width,
                int(round((x + width) * scale_x)),
            ),
        )
        bottom = max(
            top,
            min(
                screenshot.height,
                int(round((y + height) * scale_y)),
            ),
        )
        if right <= left:
            right = min(screenshot.width, left + 1)
        if bottom <= top:
            bottom = min(screenshot.height, top + 1)
        return left, top, right, bottom

    def _on_press(self, event: Any) -> str:
        if self._finished:
            return "break"
        self._start = self._local_point(event)
        self._dragging = True
        self._selection = (0, 0, 0, 0)
        self._hide_selection()
        return "break"

    def _on_drag(self, event: Any) -> str:
        if self._finished or not self._dragging or self._start is None:
            return "break"
        point = self._local_point(event)
        rect = normalize_drag(self._start, point)
        rect = clamp_rect(
            rect,
            (0, 0, self._screen_width, self._screen_height),
        )
        self._update_selection(rect)
        return "break"

    def _on_release(self, event: Any) -> str:
        if self._finished or not self._dragging or self._start is None:
            return "break"
        point = self._local_point(event)
        rect = normalize_drag(self._start, point)
        rect = clamp_rect(
            rect,
            (0, 0, self._screen_width, self._screen_height),
        )
        self._dragging = False
        self._start = None
        x, y, width, height = rect
        if width < MIN_DRAG or height < MIN_DRAG:
            self._selection = (0, 0, 0, 0)
            self._hide_selection()
            return "break"
        self._finish(rect)
        return "break"

    def _on_cancel(self, _event: Any = None) -> str:
        if self._finished:
            return "break"
        self._finished = True
        done = self._done
        self._done = None
        self._teardown()
        if done is not None:
            done(None)
        return "break"

    def _hide_selection(self) -> None:
        for widget in (self._highlight_frame, self._size_canvas):
            if widget is not None:
                try:
                    widget.place_forget()
                except tk.TclError:
                    pass
        self._selection_photo = None

    def _update_selection(self, rect: Tuple[int, int, int, int]) -> None:
        if rect == self._selection:
            return
        self._selection = rect
        canvas = self._canvas
        screenshot = self._screenshot
        window = self._window
        if canvas is None or screenshot is None or window is None:
            return
        x, y, width, height = rect
        if width <= 0 or height <= 0:
            self._hide_selection()
            return
        frame = self._highlight_frame
        highlight_canvas = self._highlight_canvas
        if frame is None or highlight_canvas is None:
            return
        self._brighten()
        frame.place(x=x, y=y, width=width, height=height)
        try:
            frame.lift()
        except tk.TclError:
            pass
        if self._selection_image_item is not None:
            highlight_canvas.coords(self._selection_image_item, -x, -y)
        if self._selection_rect_item is not None:
            highlight_canvas.coords(
                self._selection_rect_item,
                0,
                0,
                max(0, width - 1),
                max(0, height - 1),
            )
        self._update_size_label(rect)
        for widget in (self._size_canvas, self._hint_canvas):
            if widget is not None:
                try:
                    widget.lift()
                except tk.TclError:
                    pass

    def _update_size_label(
        self, rect: Tuple[int, int, int, int]
    ) -> None:
        size_canvas = self._size_canvas
        font = self._label_font
        if size_canvas is None or font is None:
            return
        x, y, width, height = rect
        text = f"{width} \u00d7 {height}"
        text_width = font.measure(text)
        text_height = font.metrics("linespace")
        pad_x = self.px(6)
        pad_y = self.px(3)
        label_width = text_width + 2 * pad_x
        label_height = text_height + 2 * pad_y
        margin = self.px(4)
        label_x = x
        label_y = y - label_height - margin
        if label_y < margin:
            label_y = y + margin
        max_x = max(margin, self._screen_width - label_width - margin)
        max_y = max(margin, self._screen_height - label_height - margin)
        label_x = min(max(margin, label_x), max_x)
        label_y = min(max(margin, label_y), max_y)
        size_canvas.place(
            x=label_x,
            y=label_y,
            width=label_width,
            height=label_height,
        )
        if self._size_rect_item is not None:
            size_canvas.coords(
                self._size_rect_item,
                0,
                0,
                max(0, label_width - 1),
                max(0, label_height - 1),
            )
        if self._size_text_item is not None:
            size_canvas.coords(
                self._size_text_item,
                pad_x,
                pad_y,
            )
            size_canvas.itemconfigure(self._size_text_item, text=text)

    def _finish(self, rect: Tuple[int, int, int, int]) -> None:
        if self._finished:
            return
        self._finished = True
        screenshot = self._screenshot
        done = self._done
        self._done = None
        crop = None
        if screenshot is not None:
            crop = screenshot.crop(self._image_box(rect))
        self._teardown()
        image: Optional[AskImage] = None
        if crop is not None:
            try:
                image = encode_area(crop)
            except Exception:
                image = None
        if done is not None:
            done(image)


__all__ = [
    "SnipOverlay",
    "clamp_rect",
    "encode_area",
    "normalize_drag",
]
