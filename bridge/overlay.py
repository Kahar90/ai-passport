"""Dark, non-activating dictation pill and its pure display model.

The pipeline publishes an immutable progress snapshot from
``bridge.progress.DictationProgress``.  This module only reads that contract on
the Tk thread; it never receives or displays transcript text.
"""

from __future__ import annotations

import ctypes
import math
import sys
import time
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, List, Optional, Tuple

if TYPE_CHECKING:
    from .progress import DictationProgress

# A2 stage-timer design colors.
BACKGROUND = "#142036"
BORDER = "#3d4a61"
TEXT = "#ffffff"
PREVIOUS = "#cfdaea"
TIMER_TRANSCRIBE = "#a4d9ff"
TIMER_POLISH = "#d4c3ff"
OK = "#6be3b6"
WARN = "#ffd397"
SPIN_RING = "#637189"
SPIN_TRANSCRIBE = "#94d9ff"
SPIN_POLISH = "#cfadff"
SEPARATOR = "#5a687f"
BUTTON_FILL = "#243653"
BUTTON_HOVER = "#2f4568"
BUTTON_BORDER = "#4c607f"
TRANSPARENT = "#010203"

TYPED_MS = 2000
SPIN_MS = 90
PROGRESS_TICK_MS = 100

ORIGINAL_OUTCOMES = frozenset(("fallback", "skipped", "timeout"))
PHASES = frozenset(("idle", "transcribing", "polishing", "typed", "failed"))
OUTCOMES = frozenset(("empty", "polished", "skipped", "timeout", "fallback", "off"))

OUTCOME_LABELS = {
    "empty": "Empty",
    "polished": "Polished",
    "skipped": "Skipped",
    "timeout": "Timed out",
    "fallback": "Fallback",
    "off": "Off",
}

_IS_WINDOWS = sys.platform == "win32"

if _IS_WINDOWS:
    from ctypes import wintypes

    _user32 = ctypes.windll.user32
    _GWL_EXSTYLE = -20
    _GWLP_WNDPROC = -4
    _WS_EX_TOOLWINDOW = 0x00000080
    _WS_EX_TOPMOST = 0x00000008
    _WS_EX_NOACTIVATE = 0x08000000
    _WM_MOUSEACTIVATE = 0x0021
    _MA_NOACTIVATE = 3
    _SW_SHOWNOACTIVATE = 4
    _SPI_GETWORKAREA = 0x0030
    _LRESULT = ctypes.c_ssize_t
    _WNDPROC = ctypes.WINFUNCTYPE(
        _LRESULT,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    )

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    _user32.GetParent.argtypes = [wintypes.HWND]
    _user32.GetParent.restype = wintypes.HWND
    _user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    _user32.SetWindowLongPtrW.argtypes = [
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_ssize_t,
    ]
    _user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    _user32.CallWindowProcW.argtypes = [
        ctypes.c_void_p,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    _user32.CallWindowProcW.restype = _LRESULT
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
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
    _user32.SystemParametersInfoW.argtypes = [
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        wintypes.UINT,
    ]
    _user32.SystemParametersInfoW.restype = wintypes.BOOL


def enable_dpi_awareness() -> None:
    """Make text sharp before Tk creates its first window on Windows."""

    if not _IS_WINDOWS:
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


@dataclass(frozen=True)
class PillView:
    """What the pill shows for one snapshot.  It contains no transcript."""

    visible: bool
    stage: str
    previous: str = ""
    label: str = ""
    timer: str = ""
    warning: bool = False
    show_skip: bool = False
    job_id: int = 0
    outcome: str = ""


@dataclass(frozen=True)
class BreakdownView:
    """The live/last stage breakdown mirrored on the Passport window."""

    phase: str
    outcome: str
    heading: str
    total: str
    detail: str
    outcome_label: str
    transcription: str
    polishing: str
    transcription_icon: str
    polishing_icon: str
    live: bool


def _field(snapshot: Any, name: str, default: Any) -> Any:
    if snapshot is None:
        return default
    try:
        return getattr(snapshot, name, default)
    except Exception:
        return default


def _number(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number) or number < 0.0:
        return 0.0
    return number


def _seconds(value: Any) -> str:
    return f"{int(math.floor(_number(value)))}s"


def _phase(snapshot: Any) -> str:
    value = _field(snapshot, "phase", "idle")
    return value if isinstance(value, str) and value in PHASES else "idle"


def _outcome(snapshot: Any) -> str:
    value = _field(snapshot, "outcome", "")
    return value if isinstance(value, str) and value in OUTCOMES else ""


def _job_id(snapshot: Any) -> int:
    value = _field(snapshot, "job_id", 0)
    try:
        job_id = int(value)
    except (TypeError, ValueError):
        return 0
    return job_id if job_id >= 0 else 0


def pill_view(snapshot: Any) -> PillView:
    """Map a progress snapshot to the A2 pill without touching transcript text."""

    phase = _phase(snapshot)
    job_id = _job_id(snapshot)
    outcome = _outcome(snapshot)
    if phase == "transcribing":
        return PillView(
            visible=True,
            stage="transcribing",
            label="Transcribing",
            timer=_seconds(_field(snapshot, "transcription_s", 0.0)),
            job_id=job_id,
            outcome=outcome,
        )
    if phase == "polishing":
        return PillView(
            visible=True,
            stage="polishing",
            previous=f"Transcribed {_seconds(_field(snapshot, 'transcription_s', 0.0))}",
            label="Polishing",
            timer=_seconds(_field(snapshot, "polishing_s", 0.0)),
            show_skip=bool(_field(snapshot, "can_skip", False)),
            job_id=job_id,
            outcome=outcome,
        )
    if phase == "typed":
        original = outcome in ORIGINAL_OUTCOMES
        return PillView(
            visible=True,
            stage="typed",
            label="Typed original" if original else "Typed",
            timer=f"{_seconds(_field(snapshot, 'total_s', 0.0))} total",
            warning=original,
            job_id=job_id,
            outcome=outcome,
        )
    return PillView(visible=False, stage=phase, job_id=job_id, outcome=outcome)


def breakdown_view(snapshot: Any) -> Optional[BreakdownView]:
    """Map a snapshot to the home-window stage breakdown and outcome."""

    phase = _phase(snapshot)
    if snapshot is None or phase == "idle":
        return None
    outcome = _outcome(snapshot)
    total = f"{_seconds(_field(snapshot, 'total_s', 0.0))} total"
    transcribed = _seconds(_field(snapshot, "transcription_s", 0.0))
    polished = _seconds(_field(snapshot, "polishing_s", 0.0))

    if phase == "transcribing":
        return BreakdownView(
            phase=phase,
            outcome=outcome,
            heading="Transcribing",
            total=total,
            detail="Finishing the transcript on this PC.",
            outcome_label="In progress",
            transcription=transcribed,
            polishing="Pending",
            transcription_icon="spinner",
            polishing_icon="pending",
            live=True,
        )
    if phase == "polishing":
        return BreakdownView(
            phase=phase,
            outcome=outcome,
            heading="Polishing",
            total=total,
            detail="Waiting for DeepSeek to return the text.",
            outcome_label="In progress",
            transcription=transcribed,
            polishing=polished,
            transcription_icon="check",
            polishing_icon="spinner",
            live=True,
        )
    if phase == "failed":
        label = OUTCOME_LABELS.get(outcome, "Failed")
        if outcome == "empty":
            detail = "No speech was typed."
        else:
            detail = "Nothing was typed."
        polished_ran = _number(_field(snapshot, "polishing_s", 0.0)) > 0.0
        if outcome == "off":
            polishing_text, polishing_icon = "Off", "off"
        elif polished_ran:
            polishing_text, polishing_icon = polished, "warning"
        else:
            polishing_text, polishing_icon = "Not run", "off"
        return BreakdownView(
            phase=phase,
            outcome=outcome,
            heading="Last dictation",
            total=total,
            detail=detail,
            outcome_label=label,
            transcription=transcribed,
            polishing=polishing_text,
            transcription_icon="warning",
            polishing_icon=polishing_icon,
            live=False,
        )

    # phase == "typed"
    if outcome == "polished":
        detail = "Polished and typed at the cursor."
        polishing_icon = "check"
    elif outcome == "off":
        detail = "Typed without polishing."
        polishing_icon = "off"
    elif outcome == "timeout":
        detail = "Polishing timed out. Typed the original."
        polishing_icon = "warning"
    elif outcome == "skipped":
        detail = "Original used. Typed at the cursor."
        polishing_icon = "warning"
    elif outcome == "fallback":
        detail = "Polishing failed. Typed the original."
        polishing_icon = "warning"
    elif outcome == "empty":
        detail = "Nothing was typed."
        polishing_icon = "warning"
    else:
        detail = "Typed at the cursor."
        polishing_icon = "check"
    return BreakdownView(
        phase=phase,
        outcome=outcome,
        heading="Last dictation",
        total=total,
        detail=detail,
        outcome_label=OUTCOME_LABELS.get(outcome, outcome.capitalize() or "Typed"),
        transcription=transcribed,
        polishing="Off" if outcome == "off" else polished,
        transcription_icon="check",
        polishing_icon=polishing_icon,
        live=False,
    )


class _WindowGuard:
    """Keep a Tk toplevel passive on Windows and restore its WndProc on close."""

    def __init__(self) -> None:
        self._entries: List[Tuple[int, Any, int]] = []
        self._handles: List[int] = []
        self._wrapper: Optional[int] = None

    @property
    def wrapper(self) -> Optional[int]:
        return self._wrapper

    def attach(self, top: tk.Toplevel) -> None:
        if not _IS_WINDOWS:
            return
        try:
            client = int(top.winfo_id())
            parent = int(_user32.GetParent(client) or 0)
        except Exception:
            return
        handles = []
        if parent:
            handles.append(parent)
            self._wrapper = parent
        else:
            self._wrapper = client
        handles.append(client)
        self._handles = handles
        for hwnd in handles:
            try:
                exstyle = int(_user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE) or 0)
                _user32.SetWindowLongPtrW(
                    hwnd,
                    _GWL_EXSTYLE,
                    exstyle | _WS_EX_NOACTIVATE | _WS_EX_TOOLWINDOW | _WS_EX_TOPMOST,
                )
                previous = int(_user32.GetWindowLongPtrW(hwnd, _GWLP_WNDPROC) or 0)
                if not previous:
                    continue
                previous_ref = ctypes.c_void_p(previous)

                def proc(
                    hwnd_arg: Any,
                    message: int,
                    wparam: Any,
                    lparam: Any,
                    _previous: Any = previous_ref,
                ) -> Any:
                    if message == _WM_MOUSEACTIVATE:
                        return _MA_NOACTIVATE
                    return _user32.CallWindowProcW(
                        _previous, hwnd_arg, message, wparam, lparam
                    )

                callback = _WNDPROC(proc)
                self._entries.append((hwnd, callback, previous_ref))
                return_value = _user32.SetWindowLongPtrW(
                    hwnd, _GWLP_WNDPROC, ctypes.cast(callback, ctypes.c_void_p).value
                )
                if not return_value:
                    self._entries.pop()
            except Exception:
                continue

    def show_no_activate(self, top: tk.Toplevel) -> None:
        if not _IS_WINDOWS:
            try:
                top.deiconify()
            except Exception:
                pass
            return
        hwnd = self._wrapper
        if not hwnd:
            try:
                hwnd = int(_user32.GetParent(top.winfo_id()) or top.winfo_id())
            except Exception:
                hwnd = 0
        if hwnd:
            try:
                _user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)
                # Keep it topmost without moving, sizing, or activating it.
                _user32.SetWindowPos(
                    hwnd,
                    -1,  # HWND_TOPMOST
                    0,
                    0,
                    0,
                    0,
                    0x0002 | 0x0001 | 0x0010 | 0x0040,
                )
            except Exception:
                pass

    def restore(self) -> None:
        if not _IS_WINDOWS:
            return
        for hwnd, _callback, previous_ref in self._entries:
            try:
                _user32.SetWindowLongPtrW(
                    hwnd, _GWLP_WNDPROC, int(previous_ref.value or 0)
                )
            except Exception:
                pass
        self._entries = []
        self._handles = []


def _work_area(top: tk.Toplevel) -> Tuple[int, int, int, int]:
    """Return the desktop work area (left, top, right, bottom) in pixels."""

    if _IS_WINDOWS:
        try:
            rect = _RECT()
            if _user32.SystemParametersInfoW(
                _SPI_GETWORKAREA, 0, ctypes.byref(rect), 0
            ):
                if rect.right > rect.left and rect.bottom > rect.top:
                    return rect.left, rect.top, rect.right, rect.bottom
        except Exception:
            pass
    return 0, 0, top.winfo_screenwidth(), top.winfo_screenheight()


def _rounded_rect(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    radius: float,
    fill: str,
) -> List[int]:
    items: List[int] = []
    radius = max(0.0, min(radius, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    if radius <= 0:
        items.append(canvas.create_rectangle(x1, y1, x2, y2, fill=fill, outline=fill))
        return items
    items.append(
        canvas.create_rectangle(
            x1 + radius, y1, x2 - radius, y2, fill=fill, outline=fill
        )
    )
    items.append(
        canvas.create_rectangle(
            x1, y1 + radius, x2, y2 - radius, fill=fill, outline=fill
        )
    )
    for cx, cy in (
        (x1 + radius, y1 + radius),
        (x2 - radius, y1 + radius),
        (x1 + radius, y2 - radius),
        (x2 - radius, y2 - radius),
    ):
        items.append(
            canvas.create_oval(
                cx - radius,
                cy - radius,
                cx + radius,
                cy + radius,
                fill=fill,
                outline=fill,
            )
        )
    return items


class OverlayWindow:
    """A dark rounded pill above the taskbar that never takes focus."""

    def __init__(self, ui: Any, on_use_original: Callable[[int], bool]) -> None:
        self._ui = ui
        self._on_use_original = on_use_original
        self._top: Optional[tk.Toplevel] = None
        self._canvas: Optional[tk.Canvas] = None
        self._guard = _WindowGuard()
        self._view: Optional[PillView] = None
        self._spin_after: Optional[str] = None
        self._spin_angle = 0
        self._spin_item: Optional[int] = None
        self._button_box: Optional[Tuple[float, float, float, float]] = None
        self._button_items: List[int] = []
        self._button_job_id: Optional[int] = None
        self._button_hover = False
        self._width = 0
        self._height = 0
        self._font_stage: Optional[tkfont.Font] = None
        self._font_previous: Optional[tkfont.Font] = None
        self._font_timer: Optional[tkfont.Font] = None
        self._font_button: Optional[tkfont.Font] = None
        self._closed = False

    @property
    def visible(self) -> bool:
        return self._view is not None and self._top is not None

    @property
    def view(self) -> Optional[PillView]:
        return self._view

    @property
    def button_visible(self) -> bool:
        return bool(
            self.visible
            and self._view is not None
            and self._view.show_skip
            and self._button_box is not None
        )

    def _ensure_window(self) -> None:
        if self._top is not None or self._closed:
            return
        px = self._ui.px
        top = tk.Toplevel(self._ui.root)
        top.withdraw()
        top.configure(bg=TRANSPARENT)
        try:
            top.overrideredirect(True)
        except tk.TclError:
            pass
        try:
            top.wm_attributes("-topmost", True)
        except tk.TclError:
            pass
        try:
            top.wm_attributes("-transparentcolor", TRANSPARENT)
        except tk.TclError:
            pass
        try:
            top.wm_attributes("-toolwindow", True)
        except tk.TclError:
            pass
        canvas = tk.Canvas(
            top,
            bg=TRANSPARENT,
            highlightthickness=0,
            borderwidth=0,
            relief="flat",
        )
        canvas.pack(fill="both", expand=True)
        canvas.bind("<Button-1>", self._on_click)
        canvas.bind("<Motion>", self._on_motion)
        canvas.bind("<Leave>", self._on_leave)
        self._top = top
        self._canvas = canvas
        self._font_stage = tkfont.Font(
            root=top, family="Segoe UI", size=-px(14), weight="bold"
        )
        self._font_previous = tkfont.Font(
            root=top, family="Segoe UI", size=-px(12), weight="normal"
        )
        self._font_timer = tkfont.Font(
            root=top, family="Segoe UI", size=-px(14), weight="normal"
        )
        self._font_button = tkfont.Font(
            root=top, family="Segoe UI", size=-px(12), weight="bold"
        )
        top.update_idletasks()
        self._guard.attach(top)

    def _layout(self, view: PillView) -> Tuple[int, int, float]:
        px = self._ui.px
        assert self._font_stage is not None
        assert self._font_previous is not None
        assert self._font_timer is not None
        assert self._font_button is not None
        pad_x = px(18)
        pad_y = px(11)
        gap = px(9)
        icon = px(15)
        button_text = "Use original"
        button_width = self._font_button.measure(button_text) + px(20)
        button_height = px(25)

        line_height = max(
            self._font_stage.metrics("linespace"),
            self._font_timer.metrics("linespace"),
            self._font_previous.metrics("linespace"),
            button_height,
        )
        height = line_height + pad_y * 2
        width = pad_x * 2
        previous_width = 0
        stage_width = icon + px(8) + self._font_stage.measure(view.label)
        stage_width += px(8) + self._font_timer.measure(view.timer)
        if view.previous:
            previous_width = (
                icon + px(7) + self._font_previous.measure(view.previous)
            )
            width += previous_width + gap + px(1) + gap
        width += stage_width
        if view.show_skip:
            width += px(12) + button_width
        radius = height / 2.0
        return int(math.ceil(width)), int(math.ceil(height)), radius

    def _draw(self, view: PillView) -> None:
        assert self._canvas is not None
        assert self._font_stage is not None
        assert self._font_previous is not None
        assert self._font_timer is not None
        assert self._font_button is not None
        px = self._ui.px
        canvas = self._canvas
        canvas.delete("all")
        self._spin_item = None
        self._button_box = None
        self._button_items = []
        self._button_job_id = None

        width, height, radius = self._layout(view)
        self._width, self._height = width, height
        canvas.configure(width=width, height=height)
        border = max(1, px(1))
        _rounded_rect(canvas, 0, 0, width, height, radius, BORDER)
        _rounded_rect(
            canvas,
            border,
            border,
            width - border,
            height - border,
            max(0.0, radius - border),
            BACKGROUND,
        )

        pad_x = px(18)
        gap = px(9)
        icon = px(15)
        center_y = height / 2.0
        x = float(pad_x)

        if view.previous:
            self._draw_check(canvas, x, center_y, icon)
            x += icon + px(7)
            canvas.create_text(
                x,
                center_y,
                anchor="w",
                text=view.previous,
                fill=PREVIOUS,
                font=self._font_previous,
            )
            x += self._font_previous.measure(view.previous)
            x += gap
            canvas.create_line(
                x,
                center_y - px(8),
                x,
                center_y + px(8),
                fill=SEPARATOR,
                width=max(1, px(1)),
            )
            x += px(1) + gap

        if view.stage in ("transcribing", "polishing"):
            spin_color = (
                SPIN_TRANSCRIBE if view.stage == "transcribing" else SPIN_POLISH
            )
            self._draw_spinner(canvas, x, center_y, icon, spin_color)
        elif view.warning:
            canvas.create_text(
                x + icon / 2.0,
                center_y,
                anchor="center",
                text="!",
                fill=WARN,
                font=self._font_stage,
            )
        else:
            self._draw_check(canvas, x, center_y, icon)
        x += icon + px(8)

        canvas.create_text(
            x,
            center_y,
            anchor="w",
            text=view.label,
            fill=TEXT,
            font=self._font_stage,
        )
        x += self._font_stage.measure(view.label) + px(8)
        timer_color = TIMER_TRANSCRIBE
        if view.stage == "polishing":
            timer_color = TIMER_POLISH
        canvas.create_text(
            x,
            center_y,
            anchor="w",
            text=view.timer,
            fill=timer_color,
            font=self._font_timer,
        )
        x += self._font_timer.measure(view.timer)

        if view.show_skip:
            x += px(12)
            button_width = self._font_button.measure("Use original") + px(20)
            button_height = px(25)
            y1 = center_y - button_height / 2.0
            y2 = center_y + button_height / 2.0
            fill = BUTTON_HOVER if self._button_hover else BUTTON_FILL
            _rounded_rect(canvas, x, y1, x + button_width, y2, px(12), BUTTON_BORDER)
            inner = max(1, px(1))
            self._button_items = _rounded_rect(
                canvas,
                x + inner,
                y1 + inner,
                x + button_width - inner,
                y2 - inner,
                px(11),
                fill,
            )
            canvas.create_text(
                x + button_width / 2.0,
                center_y,
                anchor="center",
                text="Use original",
                fill=TEXT,
                font=self._font_button,
            )
            self._button_box = (x, y1, x + button_width, y2)
            self._button_job_id = view.job_id

    def _draw_check(
        self, canvas: tk.Canvas, x: float, center_y: float, size: float
    ) -> None:
        px = self._ui.px
        cx = x + size / 2.0
        canvas.create_line(
            cx - size * 0.32,
            center_y + size * 0.02,
            cx - size * 0.06,
            center_y + size * 0.28,
            cx + size * 0.38,
            center_y - size * 0.30,
            fill=OK,
            width=max(2, px(2)),
            capstyle=tk.ROUND,
            joinstyle=tk.ROUND,
        )

    def _draw_spinner(
        self,
        canvas: tk.Canvas,
        x: float,
        center_y: float,
        size: float,
        color: str,
    ) -> None:
        px = self._ui.px
        r = size / 2.0
        cx = x + r
        box = (cx - r + px(1), center_y - r + px(1), cx + r - px(1), center_y + r - px(1))
        width = max(2, px(2))
        canvas.create_oval(
            box[0],
            box[1],
            box[2],
            box[3],
            outline=SPIN_RING,
            width=width,
        )
        self._spin_item = canvas.create_arc(
            box[0],
            box[1],
            box[2],
            box[3],
            start=self._spin_angle,
            extent=255,
            style=tk.ARC,
            outline=color,
            width=width,
        )

    def _position(self) -> None:
        top = self._top
        if top is None:
            return
        px = self._ui.px
        left, top_y, right, bottom = _work_area(top)
        margin = px(14)
        x = left + max(0, (right - left - self._width) // 2)
        y = max(top_y, bottom - margin - self._height)
        top.geometry(f"{self._width}x{self._height}+{x}+{y}")

    def show(self, view: PillView) -> None:
        if self._closed:
            return
        if not view.visible:
            self.hide()
            return
        self._ensure_window()
        top = self._top
        assert top is not None
        was_mapped = False
        try:
            was_mapped = bool(top.winfo_ismapped())
        except tk.TclError:
            was_mapped = False
        if was_mapped and self._view == view:
            self._sync_spin()
            return
        if not view.show_skip or (
            self._view is not None and self._view.job_id != view.job_id
        ):
            self._button_hover = False
            if self._canvas is not None:
                try:
                    self._canvas.configure(cursor="")
                except tk.TclError:
                    pass
        self._view = view
        self._draw(view)
        self._position()
        if not was_mapped:
            try:
                top.deiconify()
            except tk.TclError:
                pass
            top.update_idletasks()
            self._guard.show_no_activate(top)
        self._sync_spin()

    def update(self, view: PillView) -> None:
        if not view.visible:
            self.hide()
            return
        self.show(view)

    def hide(self) -> None:
        self._cancel_spin()
        self._view = None
        self._button_box = None
        self._button_items = []
        self._button_job_id = None
        self._spin_item = None
        self._button_hover = False
        if self._top is not None:
            try:
                self._top.withdraw()
            except tk.TclError:
                pass
        if self._canvas is not None:
            try:
                self._canvas.configure(cursor="")
            except tk.TclError:
                pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.hide()
        self._guard.restore()
        top = self._top
        self._top = None
        self._canvas = None
        if top is not None:
            try:
                top.destroy()
            except tk.TclError:
                pass

    def _sync_spin(self) -> None:
        active = (
            self._view is not None
            and self._view.stage in ("transcribing", "polishing")
            and self._top is not None
        )
        if active and self._spin_after is None:
            self._spin_after = self._ui.root.after(SPIN_MS, self._spin_tick)
        elif not active:
            self._cancel_spin()

    def _cancel_spin(self) -> None:
        if self._spin_after is not None:
            try:
                self._ui.root.after_cancel(self._spin_after)
            except tk.TclError:
                pass
            self._spin_after = None

    def _spin_tick(self) -> None:
        self._spin_after = None
        if (
            self._closed
            or self._view is None
            or self._view.stage not in ("transcribing", "polishing")
            or self._canvas is None
        ):
            return
        self._spin_angle = (self._spin_angle - 45) % 360
        if self._spin_item is not None:
            try:
                self._canvas.itemconfigure(self._spin_item, start=self._spin_angle)
            except tk.TclError:
                return
        self._spin_after = self._ui.root.after(SPIN_MS, self._spin_tick)

    def _on_click(self, event: Any) -> None:
        box = self._button_box
        if box is None:
            return
        if box[0] <= event.x <= box[2] and box[1] <= event.y <= box[3]:
            self.activate_skip()

    def activate_skip(self) -> bool:
        """Activate the button for the job id bound to the current drawing."""

        view = self._view
        job_id = self._button_job_id
        if view is None or not view.show_skip or job_id is None:
            return False
        if job_id != view.job_id:
            return False
        result = bool(self._on_use_original(job_id))
        return result

    def _on_motion(self, event: Any) -> None:
        box = self._button_box
        inside = bool(
            box is not None
            and box[0] <= event.x <= box[2]
            and box[1] <= event.y <= box[3]
        )
        if inside != self._button_hover:
            self._button_hover = inside
            if self._button_items and self._canvas is not None:
                try:
                    for item in self._button_items:
                        self._canvas.itemconfigure(
                            item,
                            fill=BUTTON_HOVER if inside else BUTTON_FILL,
                        )
                except tk.TclError:
                    pass
        if self._canvas is not None:
            cursor = "hand2" if inside else ""
            try:
                self._canvas.configure(cursor=cursor)
            except tk.TclError:
                pass

    def _on_leave(self, _event: Any) -> None:
        if self._button_hover and self._button_items and self._canvas is not None:
            self._button_hover = False
            try:
                for item in self._button_items:
                    self._canvas.itemconfigure(item, fill=BUTTON_FILL)
            except tk.TclError:
                pass
        if self._canvas is not None:
            try:
                self._canvas.configure(cursor="")
            except tk.TclError:
                pass


@dataclass(frozen=True)
class _DemoSnapshot:
    phase: str
    job_id: int
    transcription_s: float
    polishing_s: float
    total_s: float
    outcome: str
    can_skip: bool


class _DemoProgress:
    """Fake progress used by ``python -m bridge.overlay`` to preview the real UI."""

    def __init__(self) -> None:
        self._started = time.monotonic()
        self._job = 1
        self._clicked_job: Optional[int] = None
        self._clicked_at: Optional[float] = None

    def snapshot(self) -> _DemoSnapshot:
        elapsed = time.monotonic() - self._started
        cycle = elapsed % 14.0
        job = self._job + int(elapsed // 14.0)
        if self._clicked_at is not None and job == self._clicked_job:
            clicked_for = time.monotonic() - self._clicked_at
            if clicked_for >= 0.6:
                return _DemoSnapshot(
                    "typed",
                    job,
                    3.0,
                    max(5.0, self._polishing_before_click(job)),
                    max(8.0, 3.0 + self._polishing_before_click(job)),
                    "skipped",
                    False,
                )
        if cycle < 3.0:
            return _DemoSnapshot(
                "transcribing", job, cycle, 0.0, cycle, "", False
            )
        polishing = cycle - 3.0
        if cycle < 10.0:
            return _DemoSnapshot(
                "polishing",
                job,
                3.0,
                polishing,
                3.0 + polishing,
                "",
                polishing >= 5.0,
            )
        return _DemoSnapshot("typed", job, 3.0, 7.0, 10.0, "polished", False)

    def _polishing_before_click(self, job: int) -> float:
        if self._clicked_job != job or self._clicked_at is None:
            return 5.0
        return max(0.0, self._clicked_at - self._started - (job - 1) * 14.0 - 3.0)

    def use_original(self, job_id: int) -> bool:
        elapsed = time.monotonic() - self._started
        current_job = self._job + int(elapsed // 14.0)
        cycle = elapsed % 14.0
        if job_id != current_job or not (8.0 <= cycle < 10.0):
            return False
        self._clicked_job = job_id
        self._clicked_at = time.monotonic()
        return True

    def reset(self) -> None:
        self._clicked_job = None
        self._clicked_at = None


def preview() -> None:
    """Open the real overlay and Passport window driven by fake progress."""

    enable_dpi_awareness()
    from .ui import HomeActions, HomeView, Ui

    progress = _DemoProgress()
    ui = Ui()
    ui.set_dictation_progress_source(lambda: progress)
    actions = HomeActions(
        set_up=lambda: None,
        retry=lambda: None,
        recover=lambda: None,
        set_start_at_signin=lambda _enabled: None,
    )

    def update() -> None:
        snapshot = progress.snapshot()
        if snapshot.phase == "transcribing":
            title = "Transcribing\u2026"
            detail = "Turning your speech into text\u2026"
            state = "transcribing"
        elif snapshot.phase == "polishing":
            title = "Polishing\u2026"
            detail = "Waiting for DeepSeek to return the text."
            state = "transcribing"
        elif snapshot.phase == "typed":
            title = (
                "Typed original"
                if snapshot.outcome in ORIGINAL_OUTCOMES
                else "Typed"
            )
            detail = "Typed at the cursor."
            state = "ready"
        else:
            title = "Ready"
            detail = "Hold \u25b2 on the Passport and talk."
            state = "ready"
        ui.status_changed(HomeView(state=state, title=title, detail=detail))
        ui.root.after(100, update)

    ui.show_home(
        HomeView(
            state="ready",
            title="Ready",
            detail="Hold \u25b2 on the Passport and talk.",
        ),
        actions,
    )
    update()
    ui.run()


if __name__ == "__main__":
    preview()
