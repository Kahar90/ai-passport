"""Colours, type and drawn controls shared by the Passport and Set up windows.

The windows use the same navy ground as the Ask panel and the dictation pill,
so every Passport surface reads as one product. Controls are drawn with Pillow
at 4x and scaled down, so edges stay smooth at any display scale. Every image
is cached, so redrawing a window costs nothing after the first paint.
"""

from __future__ import annotations

import ctypes
import sys
import tkinter as tk
import tkinter.font as tkfont
from typing import Any, Callable, Dict, Optional, Tuple

GROUND = "#142036"
SURFACE = "#1b2a45"
SURFACE_BORDER = "#2b3c5a"
HAIRLINE = "#263652"
TEXT = "#ffffff"
BODY = "#dde6f3"
MUTED = "#a9b9d0"
FAINT = "#8494ad"
PRIMARY_BG = "#e0edff"
PRIMARY_HOVER = "#ffffff"
PRIMARY_PRESSED = "#c8dcf7"
PRIMARY_TEXT = "#142036"
SECONDARY_BG = "#263856"
SECONDARY_HOVER = "#30466a"
SECONDARY_PRESSED = "#203049"
SECONDARY_BORDER = "#3a4f72"
SECONDARY_TEXT = "#e8f0ff"
DISABLED_BG = "#1f2d47"
DISABLED_TEXT = "#6f7f99"
FOCUS = "#7aa2ff"
INPUT_BG = "#0f192b"
INPUT_BORDER = "#3a4c6b"
INPUT_TEXT = "#ffffff"
SELECT_BG = "#31538a"
LINK = "#94d9ff"
LINK_HOVER = "#c4ebff"
OK = "#6be3b6"
LIVE = "#94d9ff"
POLISH = "#cfadff"
RECORDING = "#ff6b6b"
WARN = "#ffd397"
ERROR = "#ffc688"
KEYCAP = "#22324f"
KEYCAP_EDGE = "#3d5174"
BEZEL = "#05080e"
BEZEL_EDGE = "#2b3c5a"

SUPERSAMPLE = 4
SPIN_FRAMES = 36
SPIN_MS = 28

_IS_WINDOWS = sys.platform == "win32"

# Each role names its preferred face first. Windows 10 lacks the Variable
# faces, so every role falls back to plain Segoe UI.
_ROLES: Dict[str, Tuple[Tuple[str, ...], float, str]] = {
    "title": (("Segoe UI Variable Display Semib", "Segoe UI Semibold"), 21, "normal"),
    "heading": (("Segoe UI Variable Text Semibold", "Segoe UI Semibold"), 14, "normal"),
    "body": (("Segoe UI Variable Text", "Segoe UI"), 14, "normal"),
    "small": (("Segoe UI Variable Small", "Segoe UI"), 12.5, "normal"),
    "small_strong": (("Segoe UI Variable Small Semibol", "Segoe UI Semibold"), 12.5, "normal"),
    "button": (("Segoe UI Variable Text Semibold", "Segoe UI Semibold"), 13, "normal"),
    "key": (("Segoe UI Variable Small Semibol", "Segoe UI Semibold"), 10.5, "normal"),
    # Plain Segoe UI: without Arabic letters, Variable puts Arabic words in the wrong order.
    "input": (("Segoe UI",), 14, "normal"),
    "code": (("Segoe UI Variable Display Semib", "Segoe UI Semibold"), 30, "normal"),
}


def rgb(color: str) -> Tuple[int, int, int]:
    value = color.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def _colorref(color: str) -> int:
    red, green, blue = rgb(color)
    return red | (green << 8) | (blue << 16)


def dress_window(top: tk.Misc) -> None:
    """Give the native title bar and border the window's navy.

    Windows 11 takes the caption colour. Windows 10 takes only the dark mode
    hint, and older builds ignore all of it. Every failure is harmless.
    """

    if not _IS_WINDOWS:
        return
    try:
        top.update_idletasks()
        client = int(top.winfo_id())
        hwnd = int(ctypes.windll.user32.GetParent(client) or 0) or client
        dwm = ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        for attribute, value in (
            (20, 1),  # immersive dark mode
            (35, _colorref(GROUND)),  # caption colour
            (34, _colorref(SURFACE_BORDER)),  # border colour
            (36, _colorref(BODY)),  # caption text colour
        ):
            data = ctypes.c_int(value)
            dwm.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(data), ctypes.sizeof(data))
    except Exception:
        pass


class Kit:
    """Fonts and cached drawings for one Tk root."""

    def __init__(self, root: tk.Misc, px: Callable[[float], int]) -> None:
        self.root = root
        self.px = px
        self._images: Dict[Tuple[Any, ...], Any] = {}
        families = set(tkfont.families(root=root))
        self.fonts: Dict[str, tkfont.Font] = {}
        for role, (choices, size, weight) in _ROLES.items():
            family = next((name for name in choices if name in families), "Segoe UI")
            if family == "Segoe UI" and "Semib" in choices[0]:
                weight = "bold"
            self.fonts[role] = tkfont.Font(
                root=root, family=family, size=-max(1, px(size)), weight=weight
            )
        link = self.fonts["body"].actual()
        self.fonts["link"] = tkfont.Font(
            root=root, family=link["family"], size=link["size"], underline=True
        )

    # Drawing -----------------------------------------------------------

    def _photo(self, key: Tuple[Any, ...], draw: Callable[[], Any]) -> Any:
        photo = self._images.get(key)
        if photo is None:
            from PIL import ImageTk

            photo = ImageTk.PhotoImage(draw(), master=self.root)
            self._images[key] = photo
        return photo

    def rounded(
        self,
        width: int,
        height: int,
        radius: int,
        fill: str,
        outline: Optional[str] = None,
        stroke: int = 1,
    ) -> Any:
        """A smooth rounded rectangle with transparent corners."""

        width, height = max(1, int(width)), max(1, int(height))

        def draw() -> Any:
            from PIL import Image, ImageDraw

            ss = SUPERSAMPLE
            big = Image.new("RGBA", (width * ss, height * ss), (0, 0, 0, 0))
            corner = max(0, min(radius, min(width, height) // 2)) * ss
            ImageDraw.Draw(big).rounded_rectangle(
                (0, 0, width * ss - 1, height * ss - 1),
                radius=corner,
                fill=fill,
                outline=outline,
                width=stroke * ss if outline else 0,
            )
            return big.resize((width, height), Image.LANCZOS)

        return self._photo(("rounded", width, height, radius, fill, outline, stroke), draw)

    def icon(self, kind: str, size: int, color: str) -> Any:
        """A small status mark: check, recording, live, pending, off, warning, dot."""

        size = max(4, int(size))

        def draw() -> Any:
            from PIL import Image, ImageDraw

            ss = SUPERSAMPLE
            s = size * ss
            image = Image.new("RGBA", (s, s), (0, 0, 0, 0))
            pen = ImageDraw.Draw(image)
            line = max(ss, round(s * 0.13))
            inset = line / 2 + ss * 0.5
            if kind == "check":
                points = [(s * 0.2, s * 0.53), (s * 0.42, s * 0.74), (s * 0.8, s * 0.3)]
                pen.line(points, fill=color, width=line, joint="curve")
                for x, y in (points[0], points[-1]):
                    pen.ellipse((x - line / 2, y - line / 2, x + line / 2, y + line / 2), fill=color)
            elif kind in ("recording", "dot"):
                r = s * (0.3 if kind == "recording" else 0.5)
                c = s / 2
                pen.ellipse((c - r, c - r, c + r, c + r), fill=color)
            elif kind == "live":
                pen.ellipse((inset, inset, s - inset, s - inset), outline=_fade(color, 0.3), width=line)
                pen.arc((inset, inset, s - inset, s - inset), -90, 90, fill=color, width=line)
            elif kind == "pending":
                pen.ellipse((inset, inset, s - inset, s - inset), outline=color, width=line)
            elif kind == "off":
                y = s / 2
                pen.line([(s * 0.25, y), (s * 0.75, y)], fill=color, width=line)
            elif kind == "warning":
                pen.ellipse((inset, inset, s - inset, s - inset), outline=color, width=line)
                pen.line([(s / 2, s * 0.28), (s / 2, s * 0.56)], fill=color, width=line)
                r = line * 0.65
                pen.ellipse((s / 2 - r, s * 0.7 - r, s / 2 + r, s * 0.7 + r), fill=color)
            return image.resize((size, size), Image.LANCZOS)

        return self._photo(("icon", kind, size, color), draw)

    def triangle(self, size: int, color: str, up: bool) -> Any:
        size = max(4, int(size))

        def draw() -> Any:
            from PIL import Image, ImageDraw

            ss = SUPERSAMPLE
            s = size * ss
            image = Image.new("RGBA", (s, s), (0, 0, 0, 0))
            top, bottom = s * 0.2, s * 0.8
            if up:
                points = [(s / 2, top), (s * 0.88, bottom), (s * 0.12, bottom)]
            else:
                points = [(s * 0.12, top), (s * 0.88, top), (s / 2, bottom)]
            ImageDraw.Draw(image).polygon(points, fill=color)
            return image.resize((size, size), Image.LANCZOS)

        return self._photo(("triangle", size, color, up), draw)

    def spin_frame(self, size: int, index: int) -> Any:
        size = max(6, int(size))
        index %= SPIN_FRAMES

        def draw() -> Any:
            from PIL import Image, ImageDraw

            ss = SUPERSAMPLE
            s = size * ss
            image = Image.new("RGBA", (s, s), (0, 0, 0, 0))
            pen = ImageDraw.Draw(image)
            line = max(ss, round(s * 0.12))
            box = (line / 2, line / 2, s - line / 2, s - line / 2)
            pen.ellipse(box, outline=_fade(LIVE, 0.22), width=line)
            start = index * 360.0 / SPIN_FRAMES - 90
            pen.arc(box, start, start + 100, fill=LIVE, width=line)
            return image.resize((size, size), Image.LANCZOS)

        return self._photo(("spin", size, index), draw)

    def screen(self, source: Any, width: int, height: int) -> Any:
        """The Passport screen picture with the display's rounded corners."""

        def draw() -> Any:
            from PIL import Image, ImageDraw

            ss = SUPERSAMPLE
            big = source.convert("RGBA").resize((width * ss, height * ss), Image.LANCZOS)
            mask = Image.new("L", big.size, 0)
            ImageDraw.Draw(mask).rounded_rectangle(
                (0, 0, big.size[0] - 1, big.size[1] - 1), radius=self.px(5) * ss, fill=255
            )
            out = Image.new("RGBA", big.size, (0, 0, 0, 0))
            out.paste(big, (0, 0), mask)
            return out.resize((width, height), Image.LANCZOS)

        return self._photo(("screen", id(source), width, height), draw)

    # Plain widgets -------------------------------------------------------

    def label(self, parent: tk.Misc, text: str = "", role: str = "body",
              color: str = BODY, **options: Any) -> tk.Label:
        settings: Dict[str, Any] = {
            "justify": "left", "anchor": "w", "bd": 0, "padx": 0, "pady": 0,
        }
        settings.update(options)
        settings["bg"] = settings.pop("bg", None) or _background(parent)
        return tk.Label(parent, text=text, font=self.fonts[role], fg=color, **settings)

    def frame(self, parent: tk.Misc, **options: Any) -> tk.Frame:
        background = options.pop("bg", None) or _background(parent)
        return tk.Frame(parent, bg=background, bd=0, highlightthickness=0, **options)

    def hairline(self, parent: tk.Misc) -> tk.Frame:
        return tk.Frame(parent, bg=HAIRLINE, height=max(1, self.px(1)), bd=0)

    def field(self, parent: tk.Misc, widget_factory: Callable[[tk.Misc], tk.Widget],
              pad: Tuple[int, int], stretch: bool = False) -> Tuple["Well", tk.Widget]:
        """An input on a rounded dark well whose border lights up on focus."""

        well = Well(parent, self, widget_factory, pad, stretch)
        return well, well.widget


def _fade(color: str, amount: float) -> str:
    """Mix a colour toward the window ground."""

    a, b = rgb(color), rgb(GROUND)
    mixed = tuple(round(b[i] + (a[i] - b[i]) * amount) for i in range(3))
    return "#%02x%02x%02x" % mixed


def _background(widget: tk.Misc) -> str:
    try:
        return str(widget.cget("bg"))
    except tk.TclError:
        return GROUND


class Button(tk.Canvas):
    """A rounded push button. Mouse, Space and Enter all press it."""

    STYLES = {
        "primary": (PRIMARY_BG, PRIMARY_HOVER, PRIMARY_PRESSED, None, PRIMARY_TEXT),
        "secondary": (SECONDARY_BG, SECONDARY_HOVER, SECONDARY_PRESSED, SECONDARY_BORDER, SECONDARY_TEXT),
    }

    def __init__(self, parent: tk.Misc, kit: Kit, text: str,
                 command: Callable[[], None], kind: str = "secondary") -> None:
        super().__init__(parent, bg=_background(parent), highlightthickness=0, bd=0,
                         takefocus=1)
        self._kit = kit
        self._command = command
        self._kind = kind
        self._text = ""
        self._enabled = True
        self._hover = False
        self._pressed = False
        self._focused = False
        self._bg_item = self.create_image(0, 0, anchor="nw")
        self._text_item = self.create_text(0, 0, font=kit.fonts["button"])
        self.bind("<Enter>", lambda _e: self._set(hover=True))
        self.bind("<Leave>", lambda _e: self._set(hover=False, pressed=False))
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<FocusIn>", lambda _e: self._set(focused=True))
        self.bind("<FocusOut>", lambda _e: self._set(focused=False))
        self.bind("<KeyPress-space>", lambda _e: self.invoke())
        self.bind("<KeyPress-Return>", lambda _e: self._key_invoke())
        self.set_text(text)

    @property
    def text(self) -> str:
        return self._text

    def set_text(self, text: str) -> None:
        if text == self._text and self.winfo_reqwidth() > 1:
            return
        self._text = text
        px = self._kit.px
        font = self._kit.fonts["button"]
        width = max(px(88), font.measure(text) + 2 * px(18))
        height = font.metrics("linespace") + 2 * px(8)
        self.configure(width=width, height=height)
        self.coords(self._text_item, width / 2.0, height / 2.0)
        self.itemconfigure(self._text_item, text=text)
        self._paint()

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        self.configure(takefocus=1 if enabled else 0)
        self._paint()

    def invoke(self) -> Optional[str]:
        if self._enabled:
            self._command()
        return "break"

    def _key_invoke(self) -> str:
        self.invoke()
        return "break"

    def _on_press(self, _event: Any) -> None:
        if self._enabled:
            self._set(pressed=True)

    def _on_release(self, event: Any) -> None:
        was = self._pressed
        self._set(pressed=False)
        inside = 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height()
        if was and inside:
            self.invoke()

    def _set(self, **state: bool) -> None:
        for name, value in state.items():
            setattr(self, "_" + name, value)
        self._paint()

    def _paint(self) -> None:
        try:
            width, height = int(self.cget("width")), int(self.cget("height"))
        except (tk.TclError, ValueError):
            return
        base, hover, pressed, border, text = self.STYLES[self._kind]
        fill = pressed if self._pressed else hover if self._hover else base
        if not self._enabled:
            fill, border, text = DISABLED_BG, None, DISABLED_TEXT
        stroke = 1
        if self._focused and self._enabled:
            border, stroke = FOCUS, 2
        image = self._kit.rounded(width, height, self._kit.px(7), fill, border,
                                  max(1, self._kit.px(stroke)))
        self.itemconfigure(self._bg_item, image=image)
        self.itemconfigure(self._text_item, fill=text)


class Switch(tk.Frame):
    """An on/off switch with its label. Clicking either toggles it."""

    def __init__(self, parent: tk.Misc, kit: Kit, text: str, variable: tk.BooleanVar,
                 command: Callable[[], None]) -> None:
        super().__init__(parent, bg=_background(parent), bd=0, highlightthickness=0)
        self._kit = kit
        self._variable = variable
        self._command = command
        self._hover = False
        self._focused = False
        px = kit.px
        self._track_w, self._track_h = px(40), px(20)
        pad = px(2)
        self._track = tk.Canvas(self, width=self._track_w + 2 * pad, height=self._track_h + 2 * pad,
                                bg=_background(parent), highlightthickness=0, bd=0,
                                takefocus=1)
        self._track.grid(row=0, column=0)
        self._pad = pad
        self._bg = self._track.create_image(pad, pad, anchor="nw")
        self._knob = self._track.create_image(0, 0, anchor="center")
        self.label = kit.label(self, text, "body", BODY)
        self.label.grid(row=0, column=1, padx=(px(10), 0))
        for widget in (self._track, self.label):
            widget.bind("<Button-1>", lambda _e: self.toggle())
            widget.bind("<Enter>", lambda _e: self._set_hover(True))
            widget.bind("<Leave>", lambda _e: self._set_hover(False))
        self._track.bind("<KeyPress-space>", lambda _e: self._key_toggle())
        self._track.bind("<FocusIn>", lambda _e: self._set_focus(True))
        self._track.bind("<FocusOut>", lambda _e: self._set_focus(False))
        self._trace = variable.trace_add("write", lambda *_a: self._paint())
        self._paint()

    def toggle(self) -> None:
        self._variable.set(not self._variable.get())
        self._command()

    def _key_toggle(self) -> str:
        self.toggle()
        return "break"

    def _set_hover(self, on: bool) -> None:
        self._hover = on
        self._paint()

    def _set_focus(self, on: bool) -> None:
        self._focused = on
        self._paint()

    def _paint(self) -> None:
        kit, w, h = self._kit, self._track_w, self._track_h
        try:
            on = bool(self._variable.get())
        except tk.TclError:
            return
        if on:
            fill, edge = (PRIMARY_HOVER if self._hover else PRIMARY_BG), None
            knob_color = GROUND
        else:
            fill, edge = (SECONDARY_HOVER if self._hover else SECONDARY_BG), FAINT
            knob_color = MUTED
        if self._focused:
            edge = FOCUS
        stroke = max(1, kit.px(2 if self._focused else 1))
        self._track.itemconfigure(self._bg, image=kit.rounded(w, h, h // 2, fill, edge, stroke))
        knob = h - kit.px(8)
        x = self._pad + (w - h / 2.0 if on else h / 2.0)
        self._track.coords(self._knob, x, self._pad + h / 2.0)
        self._track.itemconfigure(self._knob, image=kit.icon("dot", knob, knob_color))

    def destroy(self) -> None:
        try:
            self._variable.trace_remove("write", self._trace)
        except (tk.TclError, ValueError):
            pass
        super().destroy()


class Spinner(tk.Canvas):
    """A small turning ring. It only runs while it is shown."""

    def __init__(self, parent: tk.Misc, kit: Kit, size: float = 16) -> None:
        self._size = kit.px(size)
        super().__init__(parent, width=self._size, height=self._size,
                         bg=_background(parent), highlightthickness=0, bd=0)
        self._kit = kit
        self._index = 0
        self._job: Optional[str] = None
        self._item = self.create_image(0, 0, anchor="nw",
                                       image=kit.spin_frame(self._size, 0))

    @property
    def running(self) -> bool:
        return self._job is not None

    def start(self) -> None:
        if self._job is None:
            self._job = self.after(SPIN_MS, self._tick)

    def stop(self) -> None:
        if self._job is not None:
            try:
                self.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None

    def _tick(self) -> None:
        self._job = None
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        self._index = (self._index + 1) % SPIN_FRAMES
        self.itemconfigure(self._item, image=self._kit.spin_frame(self._size, self._index))
        self._job = self.after(SPIN_MS, self._tick)

    def destroy(self) -> None:
        self.stop()
        super().destroy()


class Card(tk.Canvas):
    """A raised rounded surface of fixed width whose height follows its content."""

    def __init__(self, parent: tk.Misc, kit: Kit, width: int, pad: Tuple[int, int]) -> None:
        super().__init__(parent, width=width, height=1, bg=_background(parent),
                         highlightthickness=0, bd=0)
        self._kit = kit
        self._width = width
        self._pad = pad
        self._bg = self.create_image(0, 0, anchor="nw")
        self.body = tk.Frame(self, bg=SURFACE, bd=0, highlightthickness=0)
        self.create_window(pad[0], pad[1], window=self.body, anchor="nw",
                           width=width - 2 * pad[0])
        self._fit_job: Optional[str] = None
        self.body.bind("<Configure>", self._fit)
        self.refit()

    @property
    def inner_width(self) -> int:
        return self._width - 2 * self._pad[0]

    def refit(self) -> None:
        """Size the card to its content once pending layout has run.

        The body's own Configure event does not fire while the card is too
        short to show it, so content changes call this instead.
        """

        if self._fit_job is None:
            self._fit_job = self.after_idle(self._fit_idle)

    def _fit_idle(self) -> None:
        self._fit_job = None
        try:
            self.body.update_idletasks()
            self._fit()
        except tk.TclError:
            pass

    def destroy(self) -> None:
        if self._fit_job is not None:
            try:
                self.after_cancel(self._fit_job)
            except tk.TclError:
                pass
            self._fit_job = None
        super().destroy()

    def _fit(self, _event: Any = None) -> None:
        height = self.body.winfo_reqheight() + 2 * self._pad[1]
        if int(self.cget("height")) != height:
            self.configure(height=height)
        border = max(1, self._kit.px(1))
        self.itemconfigure(self._bg, image=self._kit.rounded(
            self._width, height, self._kit.px(10), SURFACE, SURFACE_BORDER, border))


class Well(tk.Canvas):
    """A rounded input well around an Entry or Text.

    Its size follows the input's own size, or the grid cell's width when it
    stretches. Call refit() after changing the input's font or width.
    """

    def __init__(self, parent: tk.Misc, kit: Kit,
                 widget_factory: Callable[[tk.Misc], tk.Widget],
                 pad: Tuple[int, int], stretch: bool) -> None:
        super().__init__(parent, width=1, height=1, bg=_background(parent),
                         highlightthickness=0, bd=0)
        self._kit = kit
        self._pad = pad
        self._stretch = stretch
        self._focused = False
        self._fit_job: Optional[str] = None
        self._bg = self.create_image(0, 0, anchor="nw")
        self.widget = widget_factory(self)
        self.widget.configure(
            bg=INPUT_BG,
            fg=INPUT_TEXT,
            insertbackground=INPUT_TEXT,
            selectbackground=SELECT_BG,
            selectforeground=INPUT_TEXT,
            relief="flat",
            bd=0,
            highlightthickness=0,
        )
        self._item = self.create_window(pad[0], pad[1], window=self.widget, anchor="nw")
        self.widget.bind("<FocusIn>", lambda _e: self._light(True), add="+")
        self.widget.bind("<FocusOut>", lambda _e: self._light(False), add="+")
        self.bind("<Button-1>", lambda _e: self.widget.focus_set())
        self.bind("<Configure>", self._on_configure)
        self.refit()

    def refit(self) -> None:
        if self._fit_job is None:
            self._fit_job = self.after_idle(self._fit)

    def _fit(self) -> None:
        self._fit_job = None
        try:
            self.widget.update_idletasks()
            height = self.widget.winfo_reqheight() + 2 * self._pad[1]
            if self._stretch:
                self.configure(height=height)
            else:
                width = self.widget.winfo_reqwidth() + 2 * self._pad[0]
                self.configure(width=width, height=height)
            self._paint()
        except tk.TclError:
            pass

    def _on_configure(self, event: Any) -> None:
        if self._stretch:
            self.itemconfigure(self._item, width=max(1, event.width - 2 * self._pad[0]))
        self._paint(event.width, event.height)

    def _light(self, on: bool) -> None:
        self._focused = on
        self._paint()

    def _paint(self, width: int = 0, height: int = 0) -> None:
        try:
            width = width or max(int(self.cget("width")), self.winfo_width())
            height = height or int(self.cget("height"))
        except (tk.TclError, ValueError):
            return
        if width < 4 or height < 4:
            return
        edge, stroke = (FOCUS, 2) if self._focused else (INPUT_BORDER, 1)
        self.itemconfigure(self._bg, image=self._kit.rounded(
            width, height, self._kit.px(7), INPUT_BG, edge, max(1, self._kit.px(stroke))))

    def destroy(self) -> None:
        if self._fit_job is not None:
            try:
                self.after_cancel(self._fit_job)
            except tk.TclError:
                pass
            self._fit_job = None
        super().destroy()


class Keycap(tk.Canvas):
    """A key or a button, drawn the way it looks. A long name makes it wider."""

    def __init__(self, parent: tk.Misc, kit: Kit, key: str) -> None:
        px = kit.px
        width, height = px(34), px(26)
        if key not in ("up", "down"):
            width = max(width, kit.fonts["key"].measure(key) + px(16))
        super().__init__(parent, width=width, height=height, bg=_background(parent),
                         highlightthickness=0, bd=0)
        self.key = key
        self.create_image(0, 0, anchor="nw", image=kit.rounded(
            width, height, px(6), KEYCAP, KEYCAP_EDGE, max(1, px(1))))
        if key in ("up", "down"):
            self.create_image(width / 2.0, height / 2.0, anchor="center",
                              image=kit.triangle(px(11), TEXT, key == "up"))
        else:
            self.create_text(width / 2.0, height / 2.0, text=key, fill=TEXT,
                             font=kit.fonts["key"])


class Device(tk.Canvas):
    """The Passport's body around a picture of its screen."""

    def __init__(self, parent: tk.Misc, kit: Kit, screen_size: Tuple[int, int]) -> None:
        px = kit.px
        sw, sh = screen_size
        self._margin = (px(14), px(16))
        width, height = sw + 2 * self._margin[0], sh + 2 * self._margin[1]
        super().__init__(parent, width=width, height=height, bg=_background(parent),
                         highlightthickness=0, bd=0)
        self.create_image(0, 0, anchor="nw", image=kit.rounded(
            width, height, px(18), BEZEL, BEZEL_EDGE, max(1, px(1))))
        self._screen = self.create_image(self._margin[0], self._margin[1], anchor="nw")

    def show(self, image: Any) -> None:
        self.itemconfigure(self._screen, image=image)

