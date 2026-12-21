"""The Passport workspace window: Studio + Signal, built on the workspace contract.

The window is a real interactive tkinter window. It reads only the types in
``workspace_contract`` and never blocks the UI: preview and compare work runs
on a worker thread and posts results back with ``root.after``.

Design language: restrained, premium, Linear-like. A 264px white sidebar with
threads, a cool grey main surface with a live artifact preview and a
conversation column, an anchored composer, a compare view, a full-surface
Signal listening mode, and a small always-on-top compact status window.
"""

from __future__ import annotations

import queue
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageTk

from .doc_preview import unit_diff_lines
from .workspace_contract import (
    ComposerRequest,
    Preview,
    PreviewUnit,
    SearchHit,
    TaskRecord,
    Thread,
    Turn,
    UnitRef,
)

# -- palette -----------------------------------------------------------------

COBALT = "#1738ff"
COBALT_SOFT = "#eef1ff"
INK = "#0e0f12"
INK_2 = "#2f3440"  # control labels: quieter than INK, clearly not a caption
MUTED = "#5b6070"
MUTED_2 = "#687083"  # 4.6:1 on SURFACE, so small captions stay readable
SECTION = "#6b7080"
DIVIDER = "#e6e8ee"
SIDEBAR_BG = "#ffffff"
SURFACE = "#f6f7f9"
CARD = "#ffffff"
HOVER = "#f3f5f9"
MINT = "#56ffc0"
SIGNAL_BG = "#0b0c0f"
ADDED_BG = "#e7f8ef"
ADDED_FG = "#0a7a4b"
REMOVED_BG = "#fdecec"
REMOVED_FG = "#b42318"
FOCUS = COBALT

FONT_TEXT = "Segoe UI Variable Text"
FONT_DISPLAY = "Segoe UI Variable Display"
FONT_FALLBACK = "Segoe UI"

SIDEBAR_W = 264
CONV_W = 340
NARROW_W = 1100
TITLE = "Passport"


def _families(root: tk.Misc) -> set:
    try:
        return set(tkfont.families(root=root))
    except tk.TclError:
        return set()


def _pick(families: set, preferred: str) -> str:
    return preferred if preferred in families else FONT_FALLBACK


@dataclass
class WorkspaceActions:
    """Every button in the window calls one of these, or is not created."""

    on_submit: Optional[Callable[[ComposerRequest], None]] = None
    on_new_thread: Optional[Callable[[], None]] = None
    on_select_thread: Optional[Callable[[str], None]] = None
    on_search: Optional[Callable[[str], Sequence[SearchHit]]] = None
    on_delete_thread: Optional[Callable[[str], None]] = None
    on_restore_thread: Optional[Callable[[str], None]] = None
    on_purge_thread: Optional[Callable[[str], None]] = None
    on_add_file: Optional[Callable[[str], None]] = None
    on_open_file: Optional[Callable[[str], None]] = None
    on_show_in_folder: Optional[Callable[[str], None]] = None
    on_stop: Optional[Callable[[str], None]] = None
    on_approve: Optional[Callable[[str, bool], None]] = None
    on_continue: Optional[Callable[[str], None]] = None
    on_mic: Optional[Callable[[str, Optional[str], Optional[str]], None]] = None
    on_stop_listening: Optional[Callable[[], None]] = None
    on_retry: Optional[Callable[[], None]] = None
    on_setup: Optional[Callable[[], None]] = None
    on_close: Optional[Callable[[], None]] = None


def _relative_time(ts: float) -> str:
    if ts <= 0:
        return ""
    delta = max(0.0, time.time() - ts)
    if delta < 60:
        return "now"
    if delta < 3600:
        return f"{int(delta // 60)}m"
    if delta < 86400:
        return f"{int(delta // 3600)}h"
    if delta < 86400 * 7:
        return f"{int(delta // 86400)}d"
    return time.strftime("%b %d", time.localtime(ts))


def _ellipsize(text: str, font: tkfont.Font, max_px: int) -> str:
    if max_px <= 0:
        return ""
    if font.measure(text) <= max_px:
        return text
    ell = "\u2026"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.measure(text[:mid] + ell) <= max_px:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo] + ell


class WorkspaceWindow:
    """The main Studio + Signal window."""

    def __init__(
        self,
        root: tk.Tk,
        *,
        store: Any,
        previewer: Any,
        actions: WorkspaceActions,
        scale: Optional[float] = None,
    ) -> None:
        self.root = root
        self.store = store
        self.previewer = previewer
        self.actions = actions
        self.scale = self._compute_scale(scale)

        self._top: Optional[tk.Toplevel] = None
        self._visible = False
        self._thread_id: Optional[str] = None
        self._thread: Optional[Thread] = None
        self._turns: List[Turn] = []
        self._tasks: List[TaskRecord] = []
        self._artifacts: List[Any] = []
        self._versions: List[Any] = []
        self._artifact: Any = None
        self._version: Any = None
        self._preview: Optional[Preview] = None
        self._selected_unit: Optional[UnitRef] = None
        self._status_kind = "ready"
        self._status_message = ""
        self._compare = False
        self._comparison: Any = None
        self._compare_left_id: Optional[str] = None
        self._compare_right_id: Optional[str] = None
        self._compare_selected_key: Optional[str] = None
        self._listening = False
        self._search_hits: List[SearchHit] = []
        self._search_gen = 0
        self._show_deleted = False
        self._confirm_delete_id: Optional[str] = None
        self._stream_text: Dict[str, str] = {}
        self._stream_job: Optional[str] = None
        self._preview_gen = 0
        self._results: "queue.SimpleQueue[Callable[[], None]]" = queue.SimpleQueue()
        self._poll_job: Optional[str] = None
        self._signal_level = 0.0
        self._signal_target = 0.0
        self._signal_words = ""
        self._signal_phase = 0.0
        self._signal_job: Optional[str] = None
        self._photos: Dict[str, Any] = {}
        self._fonts: Dict[str, tkfont.Font] = {}
        self._widgets: Dict[str, Any] = {}

    # -- scale -----------------------------------------------------------
    def _compute_scale(self, scale: Optional[float]) -> float:
        if scale is not None and scale > 0:
            return float(scale)
        try:
            dpi = self.root.winfo_fpixels("1i")
        except Exception:
            dpi = 96.0
        if not dpi or dpi <= 0:
            dpi = 96.0
        return max(0.5, min(4.0, dpi / 96.0))

    def px(self, value: float) -> int:
        return int(round(float(value) * self.scale))

    def _font(self, name: str, size: int, *, bold: bool = False, display: bool = False) -> tkfont.Font:
        key = f"{name}:{size}:{bold}:{display}"
        if key in self._fonts:
            return self._fonts[key]
        fam = self._display_family if display else self._text_family
        weight = "bold" if bold else "normal"
        font = tkfont.Font(root=self._top, family=fam, size=-self.px(size), weight=weight)
        self._fonts[key] = font
        return font

    # -- lifecycle -------------------------------------------------------
    def _ensure_window(self) -> None:
        if self._top is not None:
            return
        families = _families(self.root)
        self._text_family = _pick(families, FONT_TEXT)
        self._display_family = _pick(families, FONT_DISPLAY)
        top = tk.Toplevel(self.root)
        top.withdraw()
        top.title(TITLE)
        top.configure(bg=SURFACE)
        top.minsize(self.px(720), self.px(520))
        # A fixed starting size that fits the screen: without one the window
        # takes its content's size and grows when a large preview loads.
        try:
            sw, sh = top.winfo_screenwidth(), top.winfo_screenheight()
            w = max(self.px(720), min(self.px(1280), sw - self.px(80)))
            h = max(self.px(520), min(self.px(820), sh - self.px(120)))
            top.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 3)}")
        except tk.TclError:
            pass
        top.protocol("WM_DELETE_WINDOW", self._on_close)
        self._top = top
        self._build()
        self._bind_keys()

    def show(self, thread_id: Optional[str] = None) -> None:
        self._ensure_window()
        self._visible = True
        if thread_id is not None:
            self.open_thread(thread_id)
        elif self._thread_id is None:
            recent = self._safe_recent()
            if recent:
                self.open_thread(recent[0].id)
            else:
                self._render_all()
        self._top.deiconify()
        self._top.lift()
        try:
            self._top.focus_force()
        except tk.TclError:
            pass
        self._start_poll()

    def hide(self) -> None:
        self._visible = False
        if self._poll_job is not None:
            try:
                self.root.after_cancel(self._poll_job)
            except Exception:
                pass
            self._poll_job = None
        if self._top is not None:
            self._top.withdraw()

    def is_visible(self) -> bool:
        return self._visible

    def _on_close(self) -> None:
        if self.actions.on_close is not None:
            try:
                self.actions.on_close()
            except Exception:
                pass
        self.hide()

    # -- data access (never block the UI) --------------------------------
    def _safe_recent(self, include_deleted: bool = False) -> List[Thread]:
        try:
            return list(self.store.recent_threads(include_deleted=include_deleted))
        except Exception:
            return []

    def refresh_threads(self) -> None:
        if self._top is None:
            return
        self._render_sidebar()

    def open_thread(self, thread_id: str) -> None:
        self._ensure_window()
        self._thread_id = thread_id
        self._confirm_delete_id = None
        self._compare = False
        self._comparison = None
        self._compare_left_id = None
        self._compare_right_id = None
        self._compare_selected_key = None
        self._selected_unit = None
        self._stream_text.clear()
        try:
            self._thread = self.store.get_thread(thread_id)
            self._turns = list(self.store.turns(thread_id))
            self._tasks = list(self.store.tasks(thread_id))
            self._artifacts = list(self.store.artifacts(thread_id))
        except Exception:
            self._thread = None
            self._turns = []
            self._tasks = []
            self._artifacts = []
        # The newest file is the one the conversation is working on.
        self._artifact = self._artifacts[-1] if self._artifacts else None
        self._versions = []
        self._version = None
        self._preview = None
        if self._artifact is not None:
            try:
                self._versions = list(self.store.versions(self._artifact.id))
            except Exception:
                self._versions = []
            if self._versions:
                self._version = self._versions[-1]
        self._render_all()
        self._load_preview_async()

    def refresh_turns(self, thread_id: str, done: bool = False) -> None:
        """Reload the open thread's turns; done=True drops the live stream."""
        if self._top is None or thread_id != self._thread_id:
            return
        try:
            self._turns = list(self.store.turns(thread_id))
            self._tasks = list(self.store.tasks(thread_id))
        except Exception:
            return
        if done:
            self._stream_text.pop(thread_id, None)
        if self._artifact is None and not self._compare and self._status_kind not in ("loading", "error", "offline"):
            self._render_transcript()
        self._render_conversation()
        self._apply_activity_visibility()

    def append_stream(self, thread_id: str, text: str) -> None:
        if self._thread_id != thread_id:
            return
        self._stream_text[thread_id] = text
        if self._stream_job is None:
            self._stream_job = self.root.after(80, self._flush_stream)

    def _flush_stream(self) -> None:
        self._stream_job = None
        if self._top is None:
            return
        if self._artifact is None:
            self._update_stream_transcript()
        else:
            self._render_conversation()

    def _update_stream_transcript(self) -> None:
        text = self._stream_text.get(self._thread_id or "", "")
        label = getattr(self, "_stream_label", None)
        if label is not None and self._stream_label_thread == self._thread_id:
            try:
                if label.winfo_exists():
                    label.configure(text=text)
                    return
            except tk.TclError:
                pass
        self._render_transcript()

    def set_task(self, task: TaskRecord) -> None:
        if task.thread_id != self._thread_id:
            return
        for i, existing in enumerate(self._tasks):
            if existing.id == task.id:
                self._tasks[i] = task
                break
        else:
            self._tasks.append(task)
        if self._top is not None:
            self._render_conversation()
            self._apply_activity_visibility()

    def set_status(self, kind: str, message: str = "") -> None:
        self._status_kind = kind
        self._status_message = message
        if self._top is not None:
            self._render_center()

    # -- preview worker --------------------------------------------------
    def _load_preview_async(self) -> None:
        self._preview_gen += 1
        gen = self._preview_gen
        if self._version is None or self._artifact is None:
            self._preview = None
            if self._top is not None:
                self._render_center()
            return
        path = self._version.path
        previewer = self.previewer

        def work() -> None:
            try:
                preview = previewer.preview(path)
            except Exception:
                preview = Preview(path=path, kind=self._artifact.kind, fallback="Open in app")
            self._results.put(lambda: self._apply_preview(preview, gen))

        threading.Thread(target=work, daemon=True).start()

    def _apply_preview(self, preview: Preview, gen: int) -> None:
        if gen != self._preview_gen:
            return
        self._preview = preview
        if self._top is not None:
            self._render_center()

    def _load_compare_async(self) -> None:
        self._preview_gen += 1
        gen = self._preview_gen
        if len(self._versions) < 2:
            self._comparison = None
            if self._top is not None:
                self._render_center()
            return
        left = self._compare_left_version()
        right = self._compare_right_version()
        if left is None or right is None or left.id == right.id:
            self._comparison = None
            if self._top is not None:
                self._render_center()
            return
        self._compare_left_id = left.id
        self._compare_right_id = right.id
        previewer = self.previewer

        def work() -> None:
            try:
                comp = previewer.compare(left.path, right.path)
            except Exception:
                comp = None
            self._results.put(lambda: self._apply_compare(comp, gen))

        threading.Thread(target=work, daemon=True).start()

    def _compare_left_version(self) -> Any:
        if self._compare_left_id is not None:
            for v in self._versions:
                if v.id == self._compare_left_id:
                    return v
        return self._versions[-2] if len(self._versions) >= 2 else None

    def _compare_right_version(self) -> Any:
        if self._compare_right_id is not None:
            for v in self._versions:
                if v.id == self._compare_right_id:
                    return v
        return self._versions[-1] if self._versions else None

    def _set_compare_version(self, side: str, version_id: str) -> None:
        if side == "left":
            if version_id == self._compare_right_id:
                return
            self._compare_left_id = version_id
        else:
            if version_id == self._compare_left_id:
                return
            self._compare_right_id = version_id
        self._load_compare_async()

    def _apply_compare(self, comp: Any, gen: int) -> None:
        if gen != self._preview_gen:
            return
        self._comparison = comp
        if self._top is not None:
            self._render_center()

    def _start_poll(self) -> None:
        if self._poll_job is not None:
            return
        self._poll_job = self.root.after(40, self._poll)

    def _poll(self) -> None:
        self._poll_job = None
        drained = False
        while True:
            try:
                job = self._results.get_nowait()
            except queue.Empty:
                break
            try:
                job()
            except Exception:
                pass
            drained = True
        if self._visible:
            self._poll_job = self.root.after(40, self._poll)

    # -- unit selection --------------------------------------------------
    def select_unit(self, unit_ref: Any) -> None:
        if isinstance(unit_ref, str):
            unit_ref = self._unit_from_key(unit_ref)
        self._selected_unit = unit_ref
        if self._top is not None:
            self._render_center()
            self._render_composer_chip()

    def _unit_from_key(self, key: str) -> Optional[UnitRef]:
        if self._preview is None:
            return None
        for unit in self._preview.units:
            if unit.ref.key == key:
                return unit.ref
        return None

    # -- listening -------------------------------------------------------
    def listen(self, level: Optional[float] = None, words: Optional[str] = None) -> None:
        self._ensure_window()
        self._listening = True
        if level is not None:
            self._signal_target = max(0.0, min(1.0, float(level)))
        if words is not None:
            self._signal_words = words
        self._render_signal()
        self._start_signal_loop()

    def stop_listening(self) -> None:
        self._listening = False
        if self._signal_job is not None:
            try:
                self.root.after_cancel(self._signal_job)
            except Exception:
                pass
            self._signal_job = None
        if self._top is not None:
            self._render_signal()

    def _start_signal_loop(self) -> None:
        if self._signal_job is not None:
            return
        self._signal_job = self.root.after(33, self._signal_tick)

    def _signal_tick(self) -> None:
        self._signal_job = None
        if not self._listening:
            return
        self._signal_level += (self._signal_target - self._signal_level) * 0.25
        self._signal_phase += 0.28
        self._draw_signal_wave()
        self._signal_job = self.root.after(33, self._signal_tick)

    # -- build -----------------------------------------------------------
    def _build(self) -> None:
        top = self._top
        self._shell = tk.Frame(top, bg=SURFACE)
        self._shell.pack(fill="both", expand=True)

        self._sidebar = tk.Frame(self._shell, bg=SIDEBAR_BG, width=self.px(SIDEBAR_W))
        self._sidebar.pack(side="left", fill="y")
        self._sidebar.pack_propagate(False)
        self._divider = tk.Frame(self._shell, bg=DIVIDER, width=1)
        self._divider.pack(side="left", fill="y")

        self._main = tk.Frame(self._shell, bg=SURFACE)
        self._main.pack(side="left", fill="both", expand=True)

        self._build_sidebar()
        self._build_main()
        self._build_signal()
        self._render_all()

    # -- sidebar ---------------------------------------------------------
    def _build_sidebar(self) -> None:
        sb = self._sidebar
        pad = self.px(16)

        brand = tk.Frame(sb, bg=SIDEBAR_BG)
        brand.pack(fill="x", padx=pad, pady=(self.px(18), self.px(14)))
        self._mark = tk.Canvas(
            brand, width=self.px(26), height=self.px(26), bg=SIDEBAR_BG,
            highlightthickness=0, bd=0,
        )
        self._mark.pack(side="left")
        self._draw_mark()
        tk.Label(
            brand, text="Passport", bg=SIDEBAR_BG, fg=INK,
            font=self._font("brand", 14, bold=True, display=True),
        ).pack(side="left", padx=(self.px(9), 0))

        search_wrap = tk.Frame(sb, bg=SIDEBAR_BG)
        search_wrap.pack(fill="x", padx=pad, pady=(0, self.px(8)))
        self._search_canvas = tk.Canvas(
            search_wrap, height=self.px(34), bg=HOVER, highlightthickness=0, bd=0,
        )
        self._search_canvas.pack(fill="x")
        self._search_canvas.bind("<Configure>", lambda e: self._draw_search_field())
        self._search_canvas.bind("<Button-1>", lambda e: self._focus_search())
        self._search_var = tk.StringVar()
        self._search_entry = tk.Entry(
            search_wrap, textvariable=self._search_var, bd=0, relief="flat",
            bg=HOVER, fg=INK, insertbackground=COBALT,
            font=self._font("search", 13),
        )
        self._search_entry.place(x=self.px(30), y=self.px(8), relwidth=1.0, width=-self.px(76), height=self.px(18))
        self._search_entry.bind("<KeyRelease>", lambda e: self._on_search_key())
        self._search_entry.bind("<Escape>", lambda e: self._clear_search())
        self._search_entry.bind("<FocusIn>", lambda e: self._update_search_placeholder())
        self._search_entry.bind("<FocusOut>", lambda e: self._update_search_placeholder())
        self._search_placeholder = tk.Label(
            search_wrap, text="Search", bg=HOVER, fg=MUTED_2,
            font=self._font("search", 13), anchor="w",
        )
        self._search_placeholder.place(x=self.px(30), y=self.px(8), height=self.px(18))
        self._search_placeholder.bind("<Button-1>", lambda e: self._focus_search())
        self._search_hint = tk.Label(
            search_wrap, text="Ctrl+F", bg=HOVER, fg=MUTED_2,
            font=self._font("searchhint", 11), anchor="e",
        )
        self._search_hint.place(relx=1.0, x=-self.px(10), y=self.px(9), height=self.px(16), anchor="ne")

        new_row = tk.Frame(sb, bg=SIDEBAR_BG)
        new_row.pack(fill="x", padx=pad, pady=(0, self.px(10)))
        self._new_btn = None
        if self.actions.on_new_thread is not None:
            self._new_btn = self._icon_button(
                new_row, "plus", "New", command=self._on_new_thread,
            )
            self._new_btn.pack(fill="x")

        self._recent_label = tk.Label(
            sb, text="Recent", bg=SIDEBAR_BG, fg=SECTION,
            font=self._font("section", 11, bold=True),
            anchor="w",
        )
        self._recent_label.pack(fill="x", padx=pad, pady=(self.px(6), self.px(4)))

        list_wrap = tk.Frame(sb, bg=SIDEBAR_BG)
        list_wrap.pack(fill="both", expand=True, padx=(self.px(8), self.px(4)))
        self._thread_canvas = tk.Canvas(
            list_wrap, bg=SIDEBAR_BG, highlightthickness=0, bd=0,
        )
        self._thread_canvas.pack(side="left", fill="both", expand=True)
        self._thread_scroll = tk.Scrollbar(list_wrap, orient="vertical", command=self._thread_canvas.yview)
        self._thread_canvas.configure(yscrollcommand=self._thread_scroll.set)
        self._thread_inner = tk.Frame(self._thread_canvas, bg=SIDEBAR_BG)
        self._thread_window = self._thread_canvas.create_window(
            (0, 0), window=self._thread_inner, anchor="nw",
        )
        self._thread_inner.bind(
            "<Configure>",
            lambda e: self._thread_canvas.configure(scrollregion=self._thread_canvas.bbox("all")),
        )
        self._thread_canvas.bind(
            "<Configure>",
            lambda e: self._thread_canvas.itemconfigure(self._thread_window, width=e.width),
        )

        self._deleted_toggle = tk.Label(
            sb, text="Recently deleted", bg=SIDEBAR_BG, fg=MUTED_2,
            font=self._font("deleted", 12), anchor="w", cursor="hand2",
        )
        self._deleted_toggle.pack(fill="x", padx=pad, pady=(self.px(4), self.px(10)))
        self._deleted_toggle.bind("<Button-1>", lambda e: self._toggle_deleted())

    def _draw_mark(self) -> None:
        c = self._mark
        c.delete("all")
        s = self.px(26)
        r = self.px(7)
        self._round_rect(c, 0, 0, s, s, r, fill=COBALT, outline="")
        bars = 5
        bw = max(1, self.px(2))
        gap = self.px(2)
        total = bars * bw + (bars - 1) * gap
        x0 = (s - total) // 2
        heights = (0.35, 0.7, 1.0, 0.7, 0.35)
        for i, h in enumerate(heights):
            bh = int((s - self.px(12)) * h)
            y0 = (s - bh) // 2
            x = x0 + i * (bw + gap)
            c.create_rectangle(x, y0, x + bw, y0 + bh, fill="#ffffff", outline="")

    def _round_rect(self, canvas: tk.Canvas, x0: int, y0: int, x1: int, y1: int, r: int, **kw: Any) -> int:
        pts = [
            x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
            x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0,
        ]
        return canvas.create_polygon(pts, smooth=True, **kw)

    def _draw_search_field(self) -> None:
        c = self._search_canvas
        c.delete("all")
        h = self.px(34)
        w = c.winfo_width() or self.px(220)
        focused = False
        try:
            focused = c.focus_get() is self._search_entry
        except (tk.TclError, KeyError):
            focused = False
        outline = COBALT if focused else ""
        width = self.px(2) if focused else 0
        self._round_rect(c, 0, 0, w, h, self.px(9), fill=HOVER, outline=outline, width=width)
        cx, cy = self.px(15), h // 2
        rr = self.px(5)
        c.create_oval(cx - rr, cy - rr, cx + rr, cy + rr, outline=MUTED_2, width=max(1, self.px(1.4)))
        c.create_line(cx + rr - 1, cy + rr - 1, cx + rr + self.px(3), cy + rr + self.px(3), fill=MUTED_2, width=max(1, self.px(1.4)))

    def _update_search_placeholder(self) -> None:
        if not hasattr(self, "_search_placeholder"):
            return
        has_text = bool(self._search_var.get().strip())
        if has_text:
            self._search_placeholder.place_forget()
        else:
            self._search_placeholder.place(x=self.px(30), y=self.px(8), height=self.px(18))
        self._draw_search_field()

    def _icon_button(self, parent: tk.Misc, icon: str, label: str, *, command: Callable[[], None]) -> tk.Frame:
        frame = tk.Frame(parent, bg=SIDEBAR_BG, cursor="hand2")
        canvas = tk.Canvas(frame, height=self.px(34), bg=HOVER, highlightthickness=0, bd=0)
        canvas.pack(fill="x")
        canvas._icon = icon
        canvas._label = label
        canvas.bind("<Configure>", lambda e: self._draw_icon_button(canvas))
        canvas.bind("<Button-1>", lambda e: command())
        frame._canvas = canvas
        frame._command = command
        return frame

    def _draw_icon_button(self, canvas: tk.Canvas) -> None:
        canvas.delete("all")
        h = self.px(34)
        w = canvas.winfo_width() or self.px(220)
        self._round_rect(canvas, 0, 0, w, h, self.px(9), fill=HOVER, outline="")
        ix, iy = self.px(13), h // 2
        icon = getattr(canvas, "_icon", "plus")
        col = COBALT
        lw = max(1, self.px(1.5))
        if icon == "plus":
            canvas.create_line(ix - self.px(5), iy, ix + self.px(5), iy, fill=col, width=lw)
            canvas.create_line(ix, iy - self.px(5), ix, iy + self.px(5), fill=col, width=lw)
        canvas.create_text(
            ix + self.px(14), iy, text=getattr(canvas, "_label", ""), anchor="w",
            fill=INK, font=self._font("newbtn", 11, bold=True),
        )

    def _render_sidebar(self) -> None:
        if not hasattr(self, "_thread_inner"):
            return
        for child in self._thread_inner.winfo_children():
            child.destroy()
        if self._show_deleted:
            self._render_deleted()
            return
        threads = self._safe_recent()
        if not threads:
            tk.Label(
                self._thread_inner, text="No conversations yet", bg=SIDEBAR_BG,
                fg=MUTED_2, font=self._font("empty", 12), anchor="w",
            ).pack(fill="x", padx=self.px(8), pady=self.px(6))
            return
        running = self._running_thread_ids()
        for thread in threads:
            self._render_thread_row(thread, running.get(thread.id))

    def _running_thread_ids(self) -> Dict[str, TaskRecord]:
        out: Dict[str, TaskRecord] = {}
        try:
            for thread in self._safe_recent():
                tasks = list(self.store.tasks(thread.id))
                for task in tasks:
                    if task.state in ("starting", "working", "waiting", "confirm"):
                        out[thread.id] = task
        except Exception:
            pass
        return out

    def _render_thread_row(self, thread: Thread, task: Optional[TaskRecord]) -> None:
        selected = thread.id == self._thread_id
        bg = COBALT_SOFT if selected else SIDEBAR_BG
        row_h = self.px(36)
        row = tk.Frame(self._thread_inner, bg=bg, cursor="hand2", height=row_h)
        row.pack(fill="x", padx=self.px(4), pady=self.px(1))
        row.pack_propagate(False)

        dot_w = self.px(12)
        dot = tk.Canvas(row, width=dot_w, height=row_h, bg=bg, highlightthickness=0, bd=0)
        dot.pack(side="left")
        if task is not None:
            cx, cy = dot_w // 2, row_h // 2
            r = self.px(3)
            dot.create_oval(cx - r, cy - r, cx + r, cy + r, fill=COBALT, outline="")

        right = tk.Frame(row, bg=bg)
        right.pack(side="left", fill="both", expand=True, padx=(self.px(2), self.px(8)))
        title_row = tk.Frame(right, bg=bg)
        title_row.pack(fill="x", expand=True)
        title_font = self._font("row", 13, bold=selected)
        avail = self.px(SIDEBAR_W - 90)
        tk.Label(
            title_row, text=_ellipsize(thread.title, title_font, avail),
            bg=bg, fg=(COBALT if selected else INK), font=title_font, anchor="w",
        ).pack(side="left")
        tk.Label(
            title_row, text=_relative_time(thread.updated_at), bg=bg,
            fg=MUTED_2, font=self._font("time", 11), anchor="e",
        ).pack(side="right")
        if thread.off_record:
            tk.Label(
                right, text="Off the record", bg=bg, fg=MUTED_2,
                font=self._font("offrec", 11), anchor="w",
            ).pack(fill="x")

        for widget in (row, right, title_row):
            widget.bind("<Button-1>", lambda e, t=thread.id: self._on_select_thread(t))
        self._bind_recursive(row, "<Button-1>", lambda e, t=thread.id: self._on_select_thread(t))
        self._bind_recursive(row, "<Button-3>", lambda e, t=thread.id: self._thread_menu(e, t))
        row.bind("<Enter>", lambda e, r=row, b=bg: self._hover_row(r, b, True, selected))
        row.bind("<Leave>", lambda e, r=row, b=bg: self._hover_row(r, b, False, selected))

    def _bind_recursive(self, widget: tk.Misc, sequence: str, callback: Callable[[tk.Event], None]) -> None:
        try:
            widget.bind(sequence, callback)
        except tk.TclError:
            pass
        for child in widget.winfo_children():
            self._bind_recursive(child, sequence, callback)

    def _hover_row(self, row: tk.Frame, base: str, entering: bool, selected: bool) -> None:
        if selected:
            return
        col = HOVER if entering else SIDEBAR_BG
        self._recolor(row, col)

    def _recolor(self, widget: tk.Misc, color: str) -> None:
        try:
            widget.configure(bg=color)
        except tk.TclError:
            return
        for child in widget.winfo_children():
            self._recolor(child, color)

    def _render_deleted(self) -> None:
        deleted = self._safe_recent(include_deleted=True)
        deleted = [t for t in deleted if t.deleted]
        if not deleted:
            tk.Label(
                self._thread_inner, text="Nothing deleted", bg=SIDEBAR_BG,
                fg=MUTED_2, font=self._font("empty", 12), anchor="w",
            ).pack(fill="x", padx=self.px(8), pady=self.px(6))
            return
        for thread in deleted:
            row = tk.Frame(self._thread_inner, bg=SIDEBAR_BG)
            row.pack(fill="x", padx=self.px(4), pady=self.px(2))
            title_font = self._font("row", 11)
            tk.Label(
                row, text=_ellipsize(thread.title, title_font, self.px(SIDEBAR_W - 60)),
                bg=SIDEBAR_BG, fg=MUTED, font=title_font, anchor="w",
            ).pack(fill="x", padx=self.px(8))
            btns = tk.Frame(row, bg=SIDEBAR_BG)
            btns.pack(fill="x", padx=self.px(8), pady=(0, self.px(4)))
            restore = tk.Label(
                btns, text="Restore", bg=SIDEBAR_BG, fg=COBALT,
                font=self._font("link", 9), cursor="hand2",
            )
            restore.pack(side="left")
            restore.bind("<Button-1>", lambda e, t=thread.id: self._on_restore_thread(t))
            purge = tk.Label(
                btns, text="Delete forever", bg=SIDEBAR_BG, fg=REMOVED_FG,
                font=self._font("link", 9), cursor="hand2",
            )
            purge.pack(side="left", padx=(self.px(12), 0))
            purge.bind("<Button-1>", lambda e, t=thread.id: self._on_purge_thread(t))

    def _toggle_deleted(self) -> None:
        self._show_deleted = not self._show_deleted
        self._render_sidebar()

    def _thread_menu(self, event: tk.Event, thread_id: str) -> None:
        menu = tk.Menu(self._top, tearoff=0)
        if self.actions.on_delete_thread is not None:
            menu.add_command(label="Delete", command=lambda: self._ask_delete(thread_id))
        if menu.index("end") is None:
            return
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _ask_delete(self, thread_id: str) -> None:
        self._confirm_delete_id = thread_id
        self._render_threads_with_confirm()

    def _render_threads_with_confirm(self) -> None:
        self._clear_confirm_bars()
        self._render_sidebar()
        if self._confirm_delete_id is None:
            return
        bar = tk.Frame(self._sidebar, bg=COBALT_SOFT)
        bar._is_confirm_bar = True
        bar.pack(side="bottom", fill="x", padx=self.px(8), pady=self.px(8))
        tk.Label(
            bar, text="Delete this conversation? Your files stay where they are.",
            bg=COBALT_SOFT, fg=INK, font=self._font("confirm", 9), wraplength=self.px(SIDEBAR_W - 40),
            justify="left", anchor="w",
        ).pack(fill="x", padx=self.px(8), pady=(self.px(8), self.px(4)))
        btns = tk.Frame(bar, bg=COBALT_SOFT)
        btns.pack(fill="x", padx=self.px(8), pady=(0, self.px(8)))
        tid = self._confirm_delete_id
        delete_lbl = tk.Label(
            btns, text="Delete", bg=COBALT, fg="#ffffff",
            font=self._font("confirmbtn", 9, bold=True), cursor="hand2",
            padx=self.px(10), pady=self.px(4),
        )
        delete_lbl.pack(side="left")
        delete_lbl.bind("<Button-1>", lambda e: self._do_delete(tid))
        cancel_lbl = tk.Label(
            btns, text="Cancel", bg=COBALT_SOFT, fg=MUTED,
            font=self._font("confirmbtn", 9), cursor="hand2",
            padx=self.px(10), pady=self.px(4),
        )
        cancel_lbl.pack(side="left", padx=(self.px(8), 0))
        cancel_lbl.bind("<Button-1>", lambda e: self._cancel_delete())

    def _do_delete(self, thread_id: str) -> None:
        self._confirm_delete_id = None
        if self.actions.on_delete_thread is not None:
            try:
                self.actions.on_delete_thread(thread_id)
            except Exception:
                pass
        if self._thread_id == thread_id:
            self._thread_id = None
            self._thread = None
            self._turns = []
            self._preview = None
        self._clear_confirm_bars()
        self._render_all()

    def _cancel_delete(self) -> None:
        self._confirm_delete_id = None
        self._clear_confirm_bars()
        self._render_sidebar()

    def _clear_confirm_bars(self) -> None:
        for child in list(self._sidebar.winfo_children()):
            if getattr(child, "_is_confirm_bar", False):
                child.destroy()

    def _on_restore_thread(self, thread_id: str) -> None:
        if self.actions.on_restore_thread is not None:
            try:
                self.actions.on_restore_thread(thread_id)
            except Exception:
                pass
        self._render_sidebar()

    def _on_purge_thread(self, thread_id: str) -> None:
        if self.actions.on_purge_thread is not None:
            try:
                self.actions.on_purge_thread(thread_id)
            except Exception:
                pass
        self._render_sidebar()

    # -- main surface ----------------------------------------------------
    def _build_main(self) -> None:
        main = self._main
        self._header = tk.Frame(main, bg=SURFACE)
        self._header.pack(fill="x", padx=self.px(24), pady=(self.px(16), self.px(8)))
        self._build_header()

        # The composer is packed first, at the bottom, so it keeps its space
        # however much the body asks for.
        self._composer = tk.Frame(main, bg=SURFACE)
        self._composer.pack(side="bottom", fill="x", padx=self.px(24), pady=(0, self.px(16)))

        self._body = tk.Frame(main, bg=SURFACE)
        self._body.pack(fill="both", expand=True, padx=self.px(24), pady=(0, self.px(8)))

        self._preview_col = tk.Frame(self._body, bg=SURFACE)
        self._conv_divider = tk.Frame(self._body, bg=DIVIDER, width=1)
        self._conv_col = tk.Frame(self._body, bg=SURFACE, width=self.px(CONV_W))
        self._narrow = None
        self._layout_body(False)
        self._body.bind("<Configure>", self._on_body_configure)
        self._build_composer()

    def _on_body_configure(self, event: tk.Event) -> None:
        narrow = event.width < self.px(NARROW_W)
        if narrow != self._narrow:
            self._layout_body(narrow)
        if self._narrow:
            self._fit_band(event.height)
        # Pictures are sized to the column: re-fit them once a resize settles.
        size = (event.width // self.px(24), event.height // self.px(24))
        if size == getattr(self, "_fitted_size", None):
            return
        self._fitted_size = size
        job = getattr(self, "_refit_job", None)
        if job is not None:
            try:
                self.root.after_cancel(job)
            except tk.TclError:
                pass
        self._refit_job = self.root.after(180, self._refit)

    def _fit_band(self, body_height: Optional[int] = None) -> None:
        """Size the narrow Activity band so a pinned task card is never clipped.

        The normal band is a quarter of the body, bounded to px(96)..px(180).
        When a task is pinned, the band grows to fit the head label plus the
        card plus px(24), capped at 60% of the body height. Without a pinned
        task the band returns to the normal height.
        """
        if not self._narrow:
            return
        try:
            if body_height is None:
                body_height = self._body.winfo_height()
        except tk.TclError:
            return
        try:
            normal = max(self.px(96), min(self.px(180), int(body_height) // 4))
        except (tk.TclError, ValueError):
            return
        band = normal
        task = self._active_task()
        if task is not None and task.state in ("starting", "working", "waiting", "confirm"):
            try:
                self._conv_col.update_idletasks()
                head_h = 0
                for child in self._conv_col.winfo_children():
                    if isinstance(child, tk.Label):
                        head_h = max(head_h, child.winfo_reqheight())
                # Measure the pinned card frame itself, not the wrapper that
                # also holds the scroll canvas (whose fixed default requested
                # height would make the band overshoot to the cap).
                card = getattr(self, "_task_card", None)
                card_h = 0
                if card is not None and card.winfo_exists():
                    card_h = card.winfo_reqheight()
                wanted = head_h + card_h + self.px(24)
                cap = int(int(body_height) * 0.6)
                band = max(normal, min(wanted, cap))
            except tk.TclError:
                band = normal
        try:
            if int(self._conv_col.cget("height")) != band:
                self._conv_col.configure(height=band)
        except (tk.TclError, ValueError):
            pass

    def _refit(self) -> None:
        self._refit_job = None
        if self._top is None or (self._preview is None and not self._compare):
            return
        try:
            self._render_center()
        except tk.TclError:
            pass

    def _layout_body(self, narrow: bool) -> None:
        self._narrow = narrow
        self._preview_col.pack_forget()
        self._conv_divider.pack_forget()
        self._conv_col.pack_forget()
        if self._activity_hidden():
            self._preview_col.pack(side="top", fill="both", expand=True)
            return
        if narrow:
            # Activity is packed first so it keeps its band; the preview takes
            # what is left and fits its picture to that.
            self._conv_col.configure(width=self.px(CONV_W), height=self.px(180))
            self._conv_col.pack(side="bottom", fill="x", pady=(self.px(8), 0))
            self._conv_col.pack_propagate(False)
            self._preview_col.pack(side="top", fill="both", expand=True)
            # Re-grow the band for a pinned card; the base height above would
            # otherwise re-clip it on every relayout (set_task, refresh_turns).
            self._fit_band()
        else:
            self._conv_col.configure(width=self.px(CONV_W))
            self._preview_col.pack(side="left", fill="both", expand=True)
            self._conv_divider.pack(side="left", fill="y", padx=(self.px(16), self.px(16)))
            self._conv_col.pack(side="right", fill="y")
            self._conv_col.pack_propagate(False)

    def _build_header(self) -> None:
        for child in self._header.winfo_children():
            child.destroy()
        left = tk.Frame(self._header, bg=SURFACE)
        left.pack(side="left", fill="x", expand=True)
        self._crumb = tk.Label(
            left, text="", bg=SURFACE, fg=MUTED, font=self._font("crumb", 12), anchor="w",
        )
        self._crumb.pack(fill="x")
        self._title_lbl = tk.Label(
            left, text="", bg=SURFACE, fg=INK,
            font=self._font("title", 18, bold=True, display=True), anchor="w",
        )
        self._title_lbl.pack(fill="x", pady=(self.px(2), 0))

        right = tk.Frame(self._header, bg=SURFACE)
        right.pack(side="right")
        # Both are real controls, so they look like buttons: a card face with
        # a fine border, ink on hover, cobalt when compare is on.
        self._version_sel = tk.Label(
            right, text="", bg=CARD, fg=INK_2, font=self._font("version", 12),
            cursor="hand2", padx=self.px(10), pady=self.px(5),
            highlightthickness=1, highlightbackground=DIVIDER,
        )
        self._version_sel.pack(side="left")
        self._version_sel.bind("<Button-1>", lambda e: self._version_menu(e))
        self._compare_toggle = tk.Label(
            right, text="Compare", bg=CARD, fg=INK_2, font=self._font("compare", 12),
            cursor="hand2", padx=self.px(12), pady=self.px(5),
            highlightthickness=1, highlightbackground=DIVIDER,
        )
        self._compare_toggle.pack(side="left", padx=(self.px(8), 0))
        self._compare_toggle.bind("<Button-1>", lambda e: self._toggle_compare())
        for control in (self._version_sel, self._compare_toggle):
            control.bind("<Enter>", lambda e, c=control: self._header_hover(c, True))
            control.bind("<Leave>", lambda e, c=control: self._header_hover(c, False))

    def _header_hover(self, control: tk.Label, inside: bool) -> None:
        if self._compare:
            return  # the pressed state wins while comparing
        try:
            control.configure(
                fg=(INK if inside else INK_2),
                highlightbackground=(MUTED_2 if inside else DIVIDER),
            )
        except tk.TclError:
            pass

    def _render_header(self) -> None:
        if not hasattr(self, "_crumb"):
            return
        artifact = self._artifact
        if artifact is not None and self._selected_unit is not None:
            self._crumb.configure(text=f"{artifact.name}  /  {self._unit_label(self._selected_unit)}")
        elif artifact is not None:
            self._crumb.configure(text=artifact.name)
        else:
            self._crumb.configure(text="")
        title = self._thread.title if self._thread is not None else "New conversation"
        self._title_lbl.configure(text=title)
        has_artifact = self._artifact is not None
        if has_artifact and self._versions:
            self._version_sel.configure(
                text=f"v{self._version.number}  {self._version.note or ''}".rstrip(),
                fg=(COBALT if self._compare else INK_2),
                bg=(COBALT_SOFT if self._compare else CARD),
                highlightbackground=(COBALT_SOFT if self._compare else DIVIDER),
            )
            if not self._version_sel.winfo_ismapped():
                self._version_sel.pack(side="left")
        else:
            self._version_sel.configure(text="")
            self._version_sel.pack_forget()
        show_compare = has_artifact and len(self._versions) >= 2
        if show_compare:
            self._compare_toggle.configure(
                text="Compare",
                fg=(COBALT if self._compare else INK_2),
                bg=(COBALT_SOFT if self._compare else CARD),
                highlightbackground=(COBALT if self._compare else DIVIDER),
            )
            if not self._compare_toggle.winfo_ismapped():
                self._compare_toggle.pack(side="left", padx=(self.px(8), 0))
        else:
            self._compare_toggle.pack_forget()

    def _unit_label(self, unit: UnitRef) -> str:
        base = f"{unit.kind.capitalize()} {unit.index}"
        return base

    def _version_menu(self, event: tk.Event) -> None:
        if not self._versions:
            return
        menu = tk.Menu(self._top, tearoff=0)
        for version in reversed(self._versions):
            label = f"v{version.number}"
            if version.note:
                label += f"  {version.note}"
            label += f"  {_relative_time(version.created_at)}"
            menu.add_command(
                label=label,
                command=lambda v=version: self._select_version(v),
            )
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _select_version(self, version: Any) -> None:
        self._version = version
        self._selected_unit = None
        self._load_preview_async()
        self._render_header()
        self._render_composer_chip()

    def _cycle_version(self) -> None:
        if len(self._versions) < 2:
            return
        idx = self._versions.index(self._version) if self._version in self._versions else len(self._versions) - 1
        idx = (idx - 1) % len(self._versions)
        self._version = self._versions[idx]
        self._selected_unit = None
        self._load_preview_async()
        self._render_header()
        self._render_composer_chip()

    def _toggle_compare(self) -> None:
        self._compare = not self._compare
        if self._compare:
            self._compare_left_id = None
            self._compare_right_id = None
            self._compare_selected_key = None
            self._load_compare_async()
        self._render_center()
        self._render_header()

    def _render_center(self) -> None:
        for child in self._preview_col.winfo_children():
            child.destroy()
        if self._status_kind == "loading":
            self._render_loading()
            return
        if self._status_kind == "error":
            self._render_error()
            return
        if self._status_kind == "offline":
            self._render_offline()
            return
        if self._compare:
            self._render_compare()
            return
        if self._artifact is None:
            if self._is_empty():
                self._render_empty_center()
            else:
                self._render_transcript()
            return
        if self._preview is None:
            self._render_loading()
            return
        if self._preview.fallback:
            self._render_fallback()
            return
        self._render_preview()

    def _render_loading(self) -> None:
        card = self._white_card()
        card.pack(fill="both", expand=True)
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="both", expand=True, padx=self.px(24), pady=self.px(24))
        for w, h in ((0.4, 22), (0.9, 14), (0.85, 14), (0.7, 14)):
            row = tk.Frame(inner, bg=CARD)
            row.pack(fill="x", pady=self.px(6))
            block = tk.Frame(row, bg=HOVER, height=self.px(h))
            block.pack(side="left")
            block.pack_propagate(False)
            row._fraction = w
            row._block = block
            row.bind("<Configure>", lambda e, r=row: self._size_skeleton(r))
        inner.update_idletasks()
        for row in inner.winfo_children():
            self._size_skeleton(row)

    def _size_skeleton(self, row: tk.Frame) -> None:
        block = getattr(row, "_block", None)
        if block is None:
            return
        width = int(row.winfo_width() * getattr(row, "_fraction", 1.0))
        if width > 0:
            block.configure(width=width)

    def _render_error(self) -> None:
        card = self._white_card()
        card.pack(fill="both", expand=True)
        inner = tk.Frame(card, bg=CARD)
        inner.place(relx=0.5, rely=0.45, anchor="center")
        tk.Label(
            inner, text=self._status_message or "Something went wrong.", bg=CARD,
            fg=INK, font=self._font("errmsg", 13), wraplength=self.px(360), justify="center",
        ).pack()
        if self.actions.on_retry is not None:
            btn = self._pill(inner, "Try again", primary=True, command=self._call_retry)
            btn.pack(pady=(self.px(14), 0))

    def _render_offline(self) -> None:
        card = self._white_card()
        card.pack(fill="both", expand=True)
        inner = tk.Frame(card, bg=CARD)
        inner.place(relx=0.5, rely=0.45, anchor="center")
        tk.Label(
            inner, text="Computer use isn't set up", bg=CARD, fg=INK,
            font=self._font("offlinetitle", 14, bold=True),
        ).pack()
        tk.Label(
            inner, text=self._status_message or "Set it up to let Passport work with your files.",
            bg=CARD, fg=MUTED, font=self._font("offlinemsg", 12),
            wraplength=self.px(360), justify="center",
        ).pack(pady=(self.px(6), 0))
        if self.actions.on_setup is not None:
            btn = self._pill(inner, "Set up", primary=True, command=self._call_setup)
            btn.pack(pady=(self.px(14), 0))

    def _render_fallback(self) -> None:
        card = self._white_card()
        card.pack(fill="both", expand=True)
        inner = tk.Frame(card, bg=CARD)
        inner.place(relx=0.5, rely=0.45, anchor="center")
        tk.Label(
            inner, text="Preview isn't available for this file", bg=CARD, fg=INK,
            font=self._font("fbtitle", 13, bold=True),
        ).pack()
        tk.Label(
            inner, text=self._preview.fallback, bg=CARD, fg=MUTED,
            font=self._font("fbmsg", 12),
        ).pack(pady=(self.px(6), 0))
        if self.actions.on_open_file is not None and self._artifact is not None:
            btn = self._pill(
                inner, "Open in app", primary=True,
                command=lambda: self._open_file(self._artifact.source_path),
            )
            btn.pack(pady=(self.px(14), 0))

    def _white_card(self) -> tk.Frame:
        wrap = tk.Frame(self._preview_col, bg=DIVIDER)
        wrap.pack(fill="both", expand=True)
        card = tk.Frame(wrap, bg=CARD)
        card.pack(fill="both", expand=True, padx=1, pady=1)
        return card

    def _pill(self, parent: tk.Misc, text: str, *, primary: bool, command: Callable[[], None]) -> tk.Label:
        bg = COBALT if primary else CARD
        fg = "#ffffff" if primary else COBALT
        lbl = tk.Label(
            parent, text=text, bg=bg, fg=fg, font=self._font("pill", 12, bold=True),
            padx=self.px(16), pady=self.px(7), cursor="hand2",
            highlightthickness=(0 if primary else 1),
            highlightbackground=(COBALT if not primary else bg),
        )
        lbl.bind("<Button-1>", lambda e: command())
        return lbl

    def _render_preview(self) -> None:
        preview = self._preview
        kind = preview.kind
        if kind in ("pptx", "image"):
            self._render_slides(preview)
        elif kind in ("xlsx", "csv"):
            self._render_sheet(preview)
        elif kind in ("docx", "text", "pdf"):
            self._render_doc(preview)
        else:
            self._render_fallback()

    def _render_slides(self, preview: Preview) -> None:
        outer = tk.Frame(self._preview_col, bg=SURFACE)
        outer.pack(fill="both", expand=True)
        current = self._current_unit(preview)

        stage_shell = self._shadow_card(outer)
        stage_shell.pack(fill="x", pady=(0, self.px(16)))
        stage = tk.Frame(stage_shell._card, bg=CARD)
        stage.pack(fill="x", padx=self.px(24), pady=self.px(24))
        image_lbl = tk.Label(stage, bg=CARD)
        image_lbl.pack(fill="x")
        self._show_unit_image(image_lbl, current)

        strip_wrap = tk.Frame(outer, bg=SURFACE)
        strip_wrap.pack(fill="x")
        self._render_filmstrip(strip_wrap, preview, current)

    def _shadow_card(self, parent: tk.Misc) -> tk.Frame:
        # Soft shadow imitation: a 2px #eef0f4 bottom line behind a 1px
        # #e6e8ee bordered white card. The shell is what gets packed.
        shell = tk.Frame(parent, bg="#eef0f4")
        card = tk.Frame(shell, bg=CARD, highlightthickness=1, highlightbackground=DIVIDER)
        card.pack(fill="both", expand=True, padx=(0, 0), pady=(0, self.px(2)))
        shell._card = card
        return shell

    def _render_filmstrip(self, parent: tk.Misc, preview: Preview,
                          current: Optional[PreviewUnit]) -> None:
        canvas = tk.Canvas(parent, bg=SURFACE, highlightthickness=0, bd=0,
                           height=self.px(96))
        scroll = tk.Scrollbar(parent, orient="horizontal", command=canvas.xview)
        canvas.configure(xscrollcommand=scroll.set)
        canvas.pack(fill="x", expand=True)
        inner = tk.Frame(canvas, bg=SURFACE)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        for unit in preview.units:
            self._make_thumb(inner, unit, current)

        def _sync_scroll(_event=None) -> None:
            try:
                cw = canvas.winfo_width()
                if cw <= 1:
                    cw = parent.winfo_width()
                need = cw > 1 and inner.winfo_reqwidth() > cw
            except tk.TclError:
                return
            if need and not scroll.winfo_ismapped():
                scroll.pack(fill="x")
            elif not need and scroll.winfo_ismapped():
                scroll.pack_forget()

        inner.bind("<Configure>", lambda e: (canvas.configure(scrollregion=canvas.bbox("all")), _sync_scroll()))
        canvas.bind("<Configure>", lambda e: _sync_scroll())
        parent.bind("<Configure>", lambda e: _sync_scroll())
        self._top.after_idle(_sync_scroll)
        canvas.bind("<Shift-MouseWheel>",
                    lambda e: canvas.xview_scroll(-1 if e.delta > 0 else 1, "units"))
        canvas.bind("<MouseWheel>",
                    lambda e: canvas.xview_scroll(-1 if e.delta > 0 else 1, "units"))

    def _current_unit(self, preview: Preview) -> Optional[PreviewUnit]:
        if self._selected_unit is not None:
            for unit in preview.units:
                if unit.ref.key == self._selected_unit.key:
                    return unit
        return preview.units[0] if preview.units else None

    def _show_unit_image(self, label: tk.Label, unit: Optional[PreviewUnit]) -> None:
        if unit is None or not unit.image_path:
            label.configure(text="No preview", fg=MUTED, font=self._font("noprev", 12))
            return
        try:
            img = Image.open(unit.image_path)
        except Exception:
            label.configure(text="No preview", fg=MUTED, font=self._font("noprev", 12))
            return
        # Fit the slide inside the column, by width and by height, keeping its
        # aspect ratio. The height leaves room for the thumbnail strip, so the
        # stage never pushes the strip, the activity or the composer out of
        # the window, and the window never grows to hold it.
        pad = self.px(24) * 2 + 2
        avail_w = max(self.px(160), self._preview_col.winfo_width() - pad)
        col_h = self._preview_col.winfo_height()
        if col_h <= 1 and self._top is not None:
            col_h = self._top.winfo_height() - self.px(260)
        units = len(self._preview.units) if self._preview is not None else 1
        strip = self.px(150) if units > 1 else 0
        avail_h = max(self.px(80), col_h - strip - pad)
        if not img.width or not img.height:
            ratio = 1.0
        else:
            ratio = min(avail_w / img.width, avail_h / img.height)
        size = (max(1, int(img.width * ratio)), max(1, int(img.height * ratio)))
        photo = ImageTk.PhotoImage(img.resize(size, Image.LANCZOS), master=self._top)
        self._photos["stage"] = photo
        label.configure(image=photo, text="")

    def _make_thumb(self, parent: tk.Misc, unit: PreviewUnit, current: Optional[PreviewUnit]) -> None:
        selected = current is not None and unit.ref.key == current.ref.key
        col = tk.Frame(parent, bg=SURFACE, cursor="hand2")
        col.pack(side="left", padx=(0, self.px(10)))
        holder = tk.Frame(
            col, bg=(COBALT if selected else DIVIDER),
            padx=(2 if selected else 1), pady=(2 if selected else 1),
        )
        holder.pack()
        thumb = tk.Label(holder, bg=CARD)
        thumb.pack()
        tw = self.px(120)
        if unit.image_path:
            try:
                img = Image.open(unit.image_path)
                th = max(1, int(tw * img.height / img.width))
                photo = ImageTk.PhotoImage(img.resize((tw, th), Image.LANCZOS), master=self._top)
                self._photos[f"thumb-{unit.ref.key}"] = photo
                thumb.configure(image=photo)
            except Exception:
                thumb.configure(text=f"{unit.ref.index}", width=14, height=5)
        else:
            thumb.configure(text=f"{unit.ref.index}", width=14, height=5, fg=MUTED)
        num = tk.Label(
            col, text=str(unit.ref.index), bg=SURFACE,
            fg=(COBALT if selected else MUTED_2),
            font=self._font("thumbnum", 11), anchor="center",
        )
        num.pack(pady=(self.px(4), 0))
        for w in (col, holder, thumb, num):
            w.bind("<Button-1>", lambda e, u=unit.ref: self.select_unit(u))

    def _render_sheet(self, preview: Preview) -> None:
        card = self._white_card()
        card.pack(fill="both", expand=True)
        grid_holder = tk.Frame(card, bg=CARD)
        grid_holder.pack(fill="both", expand=True, padx=self.px(16), pady=(self.px(16), 0))
        canvas = tk.Canvas(grid_holder, bg=CARD, highlightthickness=0, bd=0)
        canvas.pack(fill="both", expand=True)
        current = self._current_unit(preview)
        canvas.bind("<Configure>", lambda e, u=current: self._draw_sheet_grid(canvas, u))

        tabs = tk.Frame(card, bg=CARD)
        tabs.pack(fill="x", padx=self.px(16), pady=(self.px(8), self.px(12)))
        for unit in preview.units:
            selected = current is not None and unit.ref.key == current.ref.key
            tab = tk.Label(
                tabs, text=unit.ref.title or f"Sheet {unit.ref.index}",
                bg=(COBALT_SOFT if selected else CARD),
                fg=(COBALT if selected else MUTED),
                font=self._font("tab", 12, bold=selected),
                padx=self.px(14), pady=self.px(6), cursor="hand2",
                highlightthickness=1,
                highlightbackground=(COBALT if selected else DIVIDER),
            )
            tab.pack(side="left", padx=(0, self.px(6)))
            tab.bind("<Button-1>", lambda e, u=unit.ref: self.select_unit(u))

    def _draw_sheet_grid(self, canvas: tk.Canvas, unit: Optional[PreviewUnit]) -> None:
        canvas.delete("all")
        if unit is None or not unit.rows:
            return
        rows = unit.rows
        cols = max(len(r) for r in rows)
        row_h = self.px(28)
        head_w = self.px(120)
        col_w = self.px(110)
        x0 = self.px(8)
        y0 = self.px(8)
        line = DIVIDER
        font = self._font("cell", 12)
        head_font = self._font("cellhead", 12, bold=True)
        total_w = head_w + cols * col_w
        total_h = len(rows) * row_h
        canvas.create_rectangle(x0, y0, x0 + total_w, y0 + row_h, fill=HOVER, outline="")
        for r, row in enumerate(rows):
            y = y0 + r * row_h
            canvas.create_line(x0, y + row_h, x0 + total_w, y + row_h, fill=line)
            canvas.create_text(x0 + self.px(8), y + row_h // 2, text=str(r + 1),
                               anchor="w", fill=MUTED_2, font=self._font("rownum", 11))
            for c in range(cols):
                x = x0 + head_w + c * col_w
                canvas.create_line(x, y, x, y + row_h, fill=line)
                val = row[c] if c < len(row) else ""
                is_head = (r == 0)
                first_col = (c == 0)
                f = head_font if is_head else font
                fg = INK if is_head else MUTED
                if is_head or first_col:
                    canvas.create_text(x + self.px(8), y + row_h // 2, text=str(val),
                                       anchor="w", fill=fg, font=f)
                else:
                    canvas.create_text(x + col_w - self.px(8), y + row_h // 2, text=str(val),
                                       anchor="e", fill=fg, font=f)
        for c in range(cols + 1):
            x = x0 + head_w + c * col_w
            canvas.create_line(x, y0, x, y0 + total_h, fill=line)
        canvas.create_line(x0, y0, x0, y0 + total_h, fill=line)
        canvas.create_line(x0, y0, x0 + total_w, y0, fill=line)
        canvas.create_line(x0, y0 + row_h, x0 + total_w, y0 + row_h, fill=line)

    def _render_doc(self, preview: Preview) -> None:
        outer = tk.Frame(self._preview_col, bg=SURFACE)
        outer.pack(fill="both", expand=True)
        canvas = tk.Canvas(outer, bg=SURFACE, highlightthickness=0, bd=0)
        scroll = tk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        inner = tk.Frame(canvas, bg=SURFACE)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(win, width=min(e.width, self.px(760))))
        current = self._current_unit(preview)
        for unit in preview.units:
            selected = current is not None and unit.ref.key == current.ref.key
            card = tk.Frame(
                inner, bg=CARD, highlightthickness=1,
                highlightbackground=(COBALT if selected else DIVIDER),
            )
            card.pack(fill="x", padx=self.px(24), pady=(0, self.px(12)))
            body = tk.Frame(card, bg=CARD)
            body.pack(fill="x", padx=self.px(20), pady=self.px(16))
            tk.Label(
                body, text=unit.ref.title, bg=CARD, fg=INK,
                font=self._font("dochead", 13, bold=True), anchor="w",
            ).pack(fill="x")
            txt = tk.Text(
                body, bg=CARD, fg=MUTED, bd=0, relief="flat", wrap="word",
                font=self._font("doc", 14), height=1, highlightthickness=0,
                cursor="arrow", padx=0, pady=self.px(6),
            )
            txt.insert("1.0", unit.text)
            txt.configure(state="disabled")
            self._fit_text_height(txt, unit.text, self.px(700))
            txt.pack(fill="x")
            for w in (card, body, txt):
                w.bind("<Button-1>", lambda e, u=unit.ref: self.select_unit(u))

    def _fit_text_height(self, txt: tk.Text, text: str, wrap_px: int) -> None:
        font = txt.cget("font")
        try:
            f = tkfont.Font(root=self._top, font=font)
        except tk.TclError:
            return
        chars_per_line = max(1, int(wrap_px / max(1, f.measure("m"))))
        lines = 0
        for para in (text or "").split("\n"):
            lines += max(1, (len(para) + chars_per_line - 1) // chars_per_line)
        txt.configure(height=max(1, lines))

    # -- transcript ------------------------------------------------------
    def _render_transcript(self) -> None:
        for child in self._preview_col.winfo_children():
            child.destroy()
        self._stream_label = None
        self._stream_label_thread = None
        holder = tk.Frame(self._preview_col, bg=SURFACE)
        holder.pack(fill="both", expand=True)
        self._transcript_holder = holder
        canvas = tk.Canvas(holder, bg=SURFACE, highlightthickness=0, bd=0)
        scroll = tk.Scrollbar(holder, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        inner = tk.Frame(canvas, bg=SURFACE)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        def on_inner(_e: Any) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))
            canvas.yview_moveto(1.0)  # open on the newest turn

        inner.bind("<Configure>", on_inner)
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(win, width=e.width))
        self._transcript_inner = inner
        self._fill_transcript(inner)

        def wheel(e: tk.Event) -> str:
            canvas.yview_scroll(-1 if e.delta > 0 else 1, "units")
            return "break"

        stack: List[tk.Misc] = [canvas, inner]
        while stack:
            widget = stack.pop()
            widget.bind("<MouseWheel>", wheel)
            stack.extend(widget.winfo_children())

    def _fill_transcript(self, inner: tk.Frame) -> None:
        turns = self._turns
        if not turns and self._thread is None:
            self._render_empty(inner)
            return
        if not turns and not self._stream_text:
            tk.Label(
                inner, text="Ask or give Passport a task", bg=SURFACE, fg=MUTED,
                font=self._font("emptyconv", 13),
            ).pack(pady=self.px(40))
            return
        for turn in turns:
            if turn.role == "assistant" and not (turn.text or "").strip():
                continue  # an answer still streaming, or one that failed
            self._render_turn(inner, turn)
        stream = self._stream_text.get(self._thread_id or "", "")
        if stream:
            self._stream_label = self._render_turn(inner, Turn(
                id="stream", thread_id=self._thread_id or "", seq=0,
                role="assistant", kind="ask", text=stream, created_at=0,
            ))
            self._stream_label_thread = self._thread_id

    def _render_turn(self, parent: tk.Frame, turn: Turn) -> Optional[tk.Label]:
        if turn.role == "user":
            row = tk.Frame(parent, bg=SURFACE)
            row.pack(fill="x", pady=self.px(6))
            bubble = tk.Label(
                row, text=turn.text, bg=COBALT_SOFT, fg=INK,
                font=self._font("user", 13), wraplength=self.px(420),
                justify="left", anchor="w", padx=self.px(12), pady=self.px(8),
            )
            bubble.pack(side="right")
            return None
        else:
            lbl = tk.Label(
                parent, text=turn.text, bg=SURFACE, fg=INK,
                font=self._font("assistant", 13), wraplength=self.px(520),
                justify="left", anchor="w",
            )
            lbl.pack(fill="x", pady=self.px(6))
            return lbl

    def _render_empty_center(self) -> None:
        holder = tk.Frame(self._preview_col, bg=SURFACE)
        holder.pack(fill="both", expand=True)
        box = tk.Frame(holder, bg=SURFACE)
        box.place(relx=0.5, rely=0.42, anchor="center")
        self._render_empty(box)

    def _render_empty(self, parent: tk.Frame) -> None:
        box = tk.Frame(parent, bg=SURFACE)
        box.pack(expand=True, pady=self.px(40))
        mark = tk.Canvas(box, width=self.px(40), height=self.px(40), bg=SURFACE, highlightthickness=0, bd=0)
        mark.pack()
        self._round_rect(mark, 0, 0, self.px(40), self.px(40), self.px(10), fill=COBALT, outline="")
        for i, h in enumerate((0.35, 0.7, 1.0, 0.7, 0.35)):
            bw = self.px(3)
            bh = int(self.px(24) * h)
            x = self.px(9) + i * self.px(5)
            y = (self.px(40) - bh) // 2
            mark.create_rectangle(x, y, x + bw, y + bh, fill="#ffffff", outline="")
        tk.Label(
            box, text="Ask or give Passport a task", bg=SURFACE, fg=INK,
            font=self._font("emptytitle", 15, bold=True, display=True),
        ).pack(pady=(self.px(14), self.px(14)))
        examples = (
            "Summarize this deck",
            "Make a chart of Q3 revenue",
            "Fix the typos in my report",
        )
        for prompt in examples:
            btn = tk.Label(
                box, text=prompt, bg=CARD, fg=INK, font=self._font("example", 13),
                padx=self.px(16), pady=self.px(9), cursor="hand2",
                highlightthickness=1, highlightbackground=DIVIDER,
            )
            btn.pack(fill="x", pady=self.px(4))
            btn.bind("<Button-1>", lambda e, p=prompt: self._fill_composer(p))
            btn.bind("<Enter>", lambda e, b=btn: b.configure(bg=HOVER))
            btn.bind("<Leave>", lambda e, b=btn: b.configure(bg=CARD))

    # -- conversation column --------------------------------------------
    def _render_conversation(self) -> None:
        for child in self._conv_col.winfo_children():
            child.destroy()
        self._task_card = None
        if self._is_empty():
            return
        head = tk.Label(
            self._conv_col, text="Activity", bg=SURFACE, fg=SECTION,
            font=self._font("convhead", 11, bold=True), anchor="w",
        )
        head.pack(fill="x", pady=(self.px(4), self.px(8)))
        body = tk.Frame(self._conv_col, bg=SURFACE)
        body.pack(fill="both", expand=True)
        active = self._active_task()
        if active is not None:
            # Pinned above the scroll, so Allow and Stop are always in reach.
            self._render_task_card(body, active)
        body = self._conv_scroll_area(body)
        # Without a file the transcript fills the centre, so the turns are not
        # repeated here; with a file this column is the conversation.
        turns = self._turns if self._artifact is not None else []
        for turn in turns:
            if turn.role == "assistant" and not (turn.text or "").strip():
                continue
            if turn.role == "user":
                tk.Label(
                    body, text=turn.text, bg=COBALT_SOFT, fg=INK,
                    font=self._font("convuser", 13), wraplength=self.px(CONV_W - 40),
                    justify="left", anchor="w", padx=self.px(10), pady=self.px(7),
                ).pack(fill="x", pady=self.px(4))
            else:
                tk.Label(
                    body, text=turn.text, bg=SURFACE, fg=INK,
                    font=self._font("convassist", 13), wraplength=self.px(CONV_W - 20),
                    justify="left", anchor="w",
                ).pack(fill="x", pady=self.px(4))
        stream = self._stream_text.get(self._thread_id or "", "") if self._artifact is not None else ""
        if stream:
            tk.Label(
                body, text=stream, bg=SURFACE, fg=INK,
                font=self._font("convassist", 13), wraplength=self.px(CONV_W - 20),
                justify="left", anchor="w",
            ).pack(fill="x", pady=self.px(4))
        self._render_result_files(body)
        self._bind_conv_wheel(body)
        self._fit_band()

    def _conv_scroll_area(self, parent: tk.Frame) -> tk.Frame:
        """A vertically scrolling area that opens on its newest line."""
        canvas = tk.Canvas(parent, bg=SURFACE, highlightthickness=0, bd=0)
        canvas.pack(fill="both", expand=True)
        inner = tk.Frame(canvas, bg=SURFACE)
        item = canvas.create_window((0, 0), window=inner, anchor="nw")

        def on_inner(_e: Any) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))
            canvas.yview_moveto(1.0)

        inner.bind("<Configure>", on_inner)
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(item, width=e.width))
        self._conv_canvas = canvas
        return inner

    def _bind_conv_wheel(self, inner: tk.Frame) -> None:
        canvas = getattr(self, "_conv_canvas", None)
        if canvas is None:
            return

        def wheel(e: tk.Event) -> str:
            canvas.yview_scroll(-1 if e.delta > 0 else 1, "units")
            return "break"

        stack: List[tk.Misc] = [canvas, inner]
        while stack:
            widget = stack.pop()
            widget.bind("<MouseWheel>", wheel)
            stack.extend(widget.winfo_children())

    def _active_task(self) -> Optional[TaskRecord]:
        for task in reversed(self._tasks):
            if task.state in ("starting", "working", "waiting", "confirm"):
                return task
        return self._tasks[-1] if self._tasks else None

    def _render_task_card(self, parent: tk.Frame, task: TaskRecord) -> None:
        card = tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=DIVIDER)
        card.pack(fill="x", pady=(0, self.px(8)))
        self._task_card = card
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="x", padx=self.px(14), pady=self.px(12))
        # The title and the action buttons share one row at the top, so the
        # buttons can never be pushed below the band and clipped. The title
        # takes the space left of the buttons and wraps inside it.
        top = tk.Frame(inner, bg=CARD)
        top.pack(fill="x")
        btns = tk.Frame(top, bg=CARD)
        btns.pack(side="right", anchor="n")
        title = tk.Label(
            top, text=task.title or task.goal, bg=CARD, fg=INK,
            font=self._font("tasktitle", 13, bold=True), anchor="w",
            wraplength=self.px(CONV_W - 60), justify="left",
        )
        title.pack(side="left", fill="x", expand=True)
        if task.state == "confirm":
            if self.actions.on_approve is not None:
                allow = self._pill(btns, "Allow", primary=True, command=lambda: self._approve(task.thread_id, True))
                allow.pack(side="left")
            if self.actions.on_stop is not None:
                stop = self._pill(btns, "Stop", primary=False, command=lambda: self._stop(task.thread_id))
                stop.pack(side="left", padx=(self.px(8), 0))
        elif task.state == "waiting":
            if self.actions.on_continue is not None:
                cont = self._pill(btns, "Continue", primary=True, command=lambda: self._continue(task.thread_id))
                cont.pack(side="left")
            if self.actions.on_stop is not None:
                stop = self._pill(btns, "Stop", primary=False, command=lambda: self._stop(task.thread_id))
                stop.pack(side="left", padx=(self.px(8), 0))
        elif task.state in ("starting", "working"):
            if self.actions.on_stop is not None:
                stop = self._pill(btns, "Stop", primary=False, command=lambda: self._stop(task.thread_id))
                stop.pack(side="left")
        # Keep the title wrap inside the width left by the buttons, never
        # narrower than px(160), so a long title wraps instead of shoving the
        # buttons off the card.
        def _fit_title(_e: Any = None) -> None:
            try:
                avail = top.winfo_width() - btns.winfo_reqwidth() - self.px(8)
            except tk.TclError:
                return
            wrap = max(self.px(160), avail)
            try:
                if int(title.cget("wraplength")) != wrap:
                    title.configure(wraplength=wrap)
            except (tk.TclError, ValueError):
                pass
        top.bind("<Configure>", _fit_title)
        for step in task.steps:
            row = tk.Frame(inner, bg=CARD)
            row.pack(fill="x", pady=self.px(2))
            mark = tk.Canvas(row, width=self.px(16), height=self.px(16), bg=CARD, highlightthickness=0, bd=0)
            mark.pack(side="left")
            if step.done:
                mark.create_line(self.px(3), self.px(8), self.px(7), self.px(12), fill=ADDED_FG, width=max(1, self.px(1.6)))
                mark.create_line(self.px(7), self.px(12), self.px(13), self.px(4), fill=ADDED_FG, width=max(1, self.px(1.6)))
            else:
                mark.create_oval(self.px(4), self.px(4), self.px(12), self.px(12), outline=MUTED_2)
            tk.Label(
                row, text=step.label, bg=CARD, fg=(MUTED if step.done else INK),
                font=self._font("step", 12), anchor="w",
            ).pack(side="left", padx=(self.px(6), 0))

    def _render_result_files(self, parent: tk.Frame) -> None:
        if not self._artifacts:
            return
        for artifact in self._artifacts:
            row = tk.Frame(parent, bg=SURFACE)
            row.pack(fill="x", pady=self.px(3))
            icon = tk.Canvas(row, width=self.px(20), height=self.px(20), bg=SURFACE, highlightthickness=0, bd=0)
            icon.pack(side="left")
            self._draw_file_icon(icon, artifact.kind)
            tk.Label(
                row, text=_ellipsize(artifact.name, self._font("file", 12), self.px(CONV_W - 160)),
                bg=SURFACE, fg=INK, font=self._font("file", 12), anchor="w",
            ).pack(side="left", padx=(self.px(6), 0))
            if self.actions.on_open_file is not None:
                op = tk.Label(row, text="Open", bg=SURFACE, fg=COBALT, font=self._font("filelink", 11), cursor="hand2")
                op.pack(side="right")
                op.bind("<Button-1>", lambda e, p=artifact.source_path: self._open_file(p))
            if len(self._versions) > 1:
                sv = tk.Label(row, text="Show versions", bg=SURFACE, fg=MUTED, font=self._font("filelink", 11), cursor="hand2")
                sv.pack(side="right", padx=(0, self.px(10)))
                sv.bind("<Button-1>", lambda e: self._toggle_compare())

    def _draw_file_icon(self, canvas: tk.Canvas, kind: str) -> None:
        colors = {
            "pptx": "#d24726", "xlsx": "#1d6f42", "docx": "#2b579a",
            "pdf": "#b42318", "image": "#7c3aed", "text": MUTED, "other": MUTED_2,
        }
        col = colors.get(kind, MUTED_2)
        canvas.create_rectangle(self.px(3), self.px(2), self.px(17), self.px(18), fill=col, outline="")
        canvas.create_rectangle(self.px(6), self.px(7), self.px(14), self.px(8), fill="#ffffff", outline="")
        canvas.create_rectangle(self.px(6), self.px(10), self.px(14), self.px(11), fill="#ffffff", outline="")
        canvas.create_rectangle(self.px(6), self.px(13), self.px(11), self.px(14), fill="#ffffff", outline="")

    # -- compare ---------------------------------------------------------
    def _render_compare(self) -> None:
        if self._comparison is None:
            self._render_loading()
            return
        comp = self._comparison
        holder = tk.Frame(self._preview_col, bg=SURFACE)
        holder.pack(fill="both", expand=True)
        cols = tk.Frame(holder, bg=SURFACE)
        cols.pack(fill="x")
        left = tk.Frame(cols, bg=SURFACE)
        left.pack(side="left", fill="both", expand=True, padx=(0, self.px(8)))
        right = tk.Frame(cols, bg=SURFACE)
        right.pack(side="left", fill="both", expand=True, padx=(self.px(8), 0))
        left_ver = self._compare_left_version()
        right_ver = self._compare_right_version()
        changed_keys = {c.ref.key for c in comp.changes if c.change != "same"}
        # Pick the unit before drawing the sides, so both show the selected change.
        changed = [c for c in comp.changes if c.change != "same"]
        if changed and self._compare_selected_key not in changed_keys:
            self._compare_selected_key = changed[0].ref.key
        self._render_compare_side(left, comp.left, "Before", left_ver, changed_keys, "left")
        self._render_compare_side(right, comp.right, "After", right_ver, changed_keys, "right")
        self._render_unit_chips(holder, comp)
        self._render_diff(holder, comp)

    def _render_compare_side(self, parent: tk.Frame, preview: Preview, label: str,
                             version: Any, changed_keys: set, side: str) -> None:
        head = tk.Frame(parent, bg=SURFACE)
        head.pack(fill="x", pady=(0, self.px(6)))
        text = label
        if version is not None:
            text = f"{label}: v{version.number}"
        tk.Label(head, text=text, bg=SURFACE, fg=MUTED,
                 font=self._font("cmplabel", 11, bold=True)).pack(side="left")
        if version is not None:
            picker = tk.Label(
                head, text="\u25be", bg=SURFACE, fg=MUTED,
                font=self._font("cmpver", 10), padx=self.px(6), pady=self.px(2),
                cursor="hand2",
            )
            picker.pack(side="right")
            picker.bind("<Button-1>", lambda e, s=side: self._compare_version_menu(e, s))
        card = tk.Frame(parent, bg=DIVIDER)
        card.pack(fill="x")
        inner = tk.Frame(card, bg=CARD)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        unit = self._compare_side_unit(preview)
        img_lbl = tk.Label(inner, bg=CARD)
        img_lbl.pack(fill="x", padx=self.px(10), pady=self.px(10))
        if unit is None:
            img_lbl.configure(
                text="Not in this version", fg=MUTED_2,
                font=self._font("cmpmissing", 12), pady=self.px(40),
            )
        elif unit.image_path:
            try:
                img = Image.open(unit.image_path)
                # Both sides get the same width: half the column less the gap
                # between them, less the card padding, so nothing is cropped.
                side_w = (self._preview_col.winfo_width() - 2 * self.px(8)) // 2
                w = max(self.px(100), side_w - 2 * self.px(10) - 4)
                h = int(w * img.height / img.width)
                photo = ImageTk.PhotoImage(img.resize((w, h), Image.LANCZOS), master=self._top)
                self._photos[f"cmp-{label}"] = photo
                img_lbl.configure(image=photo)
            except Exception:
                pass
        if unit is not None and unit.ref.key in changed_keys:
            dot = tk.Canvas(inner, width=self.px(12), height=self.px(12), bg=CARD, highlightthickness=0, bd=0)
            dot.place(relx=1.0, rely=0.0, anchor="ne", x=-self.px(6), y=self.px(6))
            r = self.px(4)
            dot.create_oval(self.px(2), self.px(2), self.px(2) + 2 * r, self.px(2) + 2 * r, fill=COBALT, outline="")

    def _compare_side_unit(self, preview: Preview) -> Optional[PreviewUnit]:
        key = self._compare_selected_key
        if key is not None:
            for unit in preview.units:
                if unit.ref.key == key:
                    return unit
            # The selected unit is not present on this side (for example the
            # "added" slide on the before side): show nothing rather than a
            # misleading first slide.
            return None
        return preview.units[0] if preview.units else None

    def _render_unit_chips(self, parent: tk.Frame, comp: Any) -> None:
        changed = [c for c in comp.changes if c.change != "same"]
        if not changed:
            return
        if self._compare_selected_key not in {c.ref.key for c in changed}:
            self._compare_selected_key = changed[0].ref.key
        row = tk.Frame(parent, bg=SURFACE)
        row.pack(fill="x", pady=(self.px(12), 0))
        for change in changed:
            selected = change.ref.key == self._compare_selected_key
            chip = tk.Frame(
                row, bg=(COBALT_SOFT if selected else CARD),
                highlightthickness=1,
                highlightbackground=(COBALT if selected else DIVIDER),
            )
            chip.pack(side="left", padx=(0, self.px(8)))
            dot = tk.Canvas(chip, width=self.px(8), height=self.px(8), bg=(COBALT_SOFT if selected else CARD),
                            highlightthickness=0, bd=0)
            dot.pack(side="left", padx=(self.px(8), self.px(4)), pady=self.px(6))
            dot.create_oval(0, 0, self.px(6), self.px(6), fill=COBALT, outline="")
            tk.Label(
                chip, text=self._unit_label(change.ref), bg=(COBALT_SOFT if selected else CARD),
                fg=(COBALT if selected else INK), font=self._font("chipunit", 11),
                padx=self.px(2), pady=self.px(5),
            ).pack(side="left", padx=(0, self.px(8)))
            for w in (chip, dot):
                w.bind("<Button-1>", lambda e, k=change.ref.key: self._select_compare_unit(k))

    def _select_compare_unit(self, key: str) -> None:
        self._compare_selected_key = key
        if self._top is not None:
            self._render_center()

    def _compare_version_menu(self, event: tk.Event, side: str) -> None:
        menu = tk.Menu(self._top, tearoff=0)
        for version in self._versions:
            label = f"v{version.number}"
            if version.note:
                label += f"  {version.note}"
            menu.add_command(
                label=label,
                command=lambda vid=version.id, s=side: self._set_compare_version(s, vid),
            )
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _render_diff(self, parent: tk.Frame, comp: Any) -> None:
        changed = [c for c in comp.changes if c.change != "same"]
        if not changed:
            tk.Label(parent, text="No changes between these versions", bg=SURFACE,
                     fg=MUTED, font=self._font("nodiff", 11)).pack(pady=self.px(8))
            return
        selected = None
        for change in changed:
            if change.ref.key == self._compare_selected_key:
                selected = change
                break
        if selected is None:
            selected = changed[0]
        box = tk.Frame(parent, bg=CARD, highlightthickness=1, highlightbackground=DIVIDER)
        box.pack(fill="x", pady=(self.px(10), 0))
        inner = tk.Frame(box, bg=CARD)
        inner.pack(fill="x", padx=self.px(14), pady=self.px(12))
        head = f"{self._unit_label(selected.ref)}  \u00b7  {selected.change}"
        tk.Label(inner, text=head, bg=CARD, fg=MUTED,
                 font=self._font("diffhead", 11, bold=True), anchor="w").pack(fill="x")
        for kind, line in unit_diff_lines(selected.before, selected.after):
            if kind == "same":
                self._diff_line(inner, "  " + line, CARD, MUTED)
            elif kind == "del":
                self._diff_line(inner, "- " + line, REMOVED_BG, REMOVED_FG)
            else:
                self._diff_line(inner, "+ " + line, ADDED_BG, ADDED_FG)

    def _diff_line(self, parent: tk.Frame, text: str, bg: str, fg: str) -> None:
        lbl = tk.Label(
            parent, text=text, bg=bg, fg=fg, font=self._font("diffline", 12),
            anchor="w", justify="left", wraplength=self.px(560), padx=self.px(8), pady=self.px(3),
        )
        lbl.pack(fill="x", pady=1)

    # -- composer --------------------------------------------------------
    COMPOSER_PLACEHOLDER = "Ask anything, or tell Passport what to change"

    def _build_composer(self) -> None:
        self._chip_row = tk.Frame(self._composer, bg=SURFACE)
        self._chip_row.pack(fill="x")
        self._composer_card = tk.Frame(self._composer, bg=DIVIDER)
        self._composer_card.pack(fill="x")
        self._composer_inner = tk.Frame(self._composer_card, bg=CARD)
        self._composer_inner.pack(fill="both", expand=True, padx=self.px(2), pady=self.px(2))

        self._file_chip = tk.Frame(self._composer_inner, bg=CARD)
        self._file_chip.pack(fill="x", padx=self.px(12), pady=(self.px(8), 0))

        text_row = tk.Frame(self._composer_inner, bg=CARD)
        text_row.pack(fill="x", padx=self.px(12), pady=(self.px(6), self.px(6)))
        # Buttons first, so a narrow window squeezes the text, not the buttons.
        actions = tk.Frame(text_row, bg=CARD)
        actions.pack(side="right", padx=(self.px(8), 0))
        self._composer_text = tk.Text(
            text_row, height=1, width=1, bg=CARD, fg=INK, bd=0, relief="flat",
            font=self._font("composer", 14), wrap="word", insertbackground=COBALT,
            highlightthickness=0, padx=0, pady=self.px(4),
        )
        self._composer_text.pack(side="left", fill="both", expand=True)
        self._composer_text.bind("<Return>", self._on_return)
        self._composer_text.bind("<Shift-Return>", lambda e: None)
        self._composer_text.bind("<KeyRelease>", self._on_composer_key)
        self._composer_text.bind("<FocusIn>", self._on_composer_focus_in)
        self._composer_text.bind("<FocusOut>", self._on_composer_focus_out)
        self._composer_placeholder_on = False
        self._show_composer_placeholder()

        self._mic_btn = None
        self._send_btn = None
        self._attach_btn = None
        if self.actions.on_add_file is not None:
            self._attach_btn = tk.Canvas(actions, width=self.px(30), height=self.px(30), bg=CARD, highlightthickness=0, bd=0, cursor="hand2")
            self._attach_btn.pack(side="left", padx=(0, self.px(6)))
            self._draw_attach_button()
            self._attach_btn.bind("<Button-1>", lambda e: self._add_file())
            self._composer_text.bind("<Control-o>", lambda e: (self._add_file(), "break")[1])
        if self.actions.on_mic is not None:
            self._mic_btn = tk.Canvas(actions, width=self.px(30), height=self.px(30), bg=CARD, highlightthickness=0, bd=0, cursor="hand2")
            self._mic_btn.pack(side="left", padx=(0, self.px(6)))
            self._draw_mic_button()
            self._mic_btn.bind("<Button-1>", lambda e: self._on_mic())
        if self.actions.on_submit is not None:
            self._send_btn = tk.Canvas(actions, width=self.px(30), height=self.px(30), bg=CARD, highlightthickness=0, bd=0, cursor="hand2")
            self._send_btn.pack(side="left")
            self._draw_send_button()
            self._send_btn.bind("<Button-1>", lambda e: self._send())

    def _show_composer_placeholder(self) -> None:
        if self._composer_text.get("1.0", "end-1c"):
            return
        self._composer_placeholder_on = True
        self._composer_text.configure(fg=MUTED_2)
        self._composer_text.insert("1.0", self.COMPOSER_PLACEHOLDER)

    def _clear_composer_placeholder(self) -> None:
        if self._composer_placeholder_on:
            self._composer_placeholder_on = False
            self._composer_text.delete("1.0", "end")
            self._composer_text.configure(fg=INK)

    def _on_composer_focus_in(self, event: tk.Event) -> None:
        self._composer_card.configure(bg=COBALT)
        self._clear_composer_placeholder()

    def _on_composer_focus_out(self, event: tk.Event) -> None:
        self._composer_card.configure(bg=DIVIDER)
        self._show_composer_placeholder()

    def _add_file(self) -> None:
        callback = self.actions.on_add_file
        if callback is None:
            return
        try:
            callback(self._thread_id or "")
        except Exception:
            pass

    def _draw_attach_button(self) -> None:
        # A page with a plus: "Add a file to this conversation".
        c = self._attach_btn
        c.delete("all")
        s = self.px(30)
        c.create_oval(0, 0, s, s, fill=HOVER, outline="")
        cx, cy = s // 2, s // 2
        w = max(1, self.px(1.4))
        left, top = cx - self.px(5), cy - self.px(7)
        right, bottom = cx + self.px(5), cy + self.px(7)
        fold = self.px(3)
        c.create_line(left, top, right - fold, top, right, top + fold, right, bottom,
                      left, bottom, left, top, fill=MUTED, width=w, joinstyle="round")
        c.create_line(cx - self.px(3), cy + self.px(1), cx + self.px(3), cy + self.px(1), fill=MUTED, width=w)
        c.create_line(cx, cy - self.px(2), cx, cy + self.px(4), fill=MUTED, width=w)

    def _draw_mic_button(self) -> None:
        c = self._mic_btn
        c.delete("all")
        s = self.px(30)
        c.create_oval(0, 0, s, s, fill=HOVER, outline="")
        cx, cy = s // 2, s // 2
        c.create_oval(cx - self.px(3), cy - self.px(7), cx + self.px(3), cy + self.px(2), outline=MUTED, width=max(1, self.px(1.4)))
        c.create_arc(cx - self.px(6), cy - self.px(4), cx + self.px(6), cy + self.px(7), start=200, extent=140, style="arc", outline=MUTED, width=max(1, self.px(1.4)))
        c.create_line(cx, cy + self.px(7), cx, cy + self.px(10), fill=MUTED, width=max(1, self.px(1.4)))

    def _draw_send_button(self) -> None:
        c = self._send_btn
        c.delete("all")
        s = self.px(30)
        c.create_oval(0, 0, s, s, fill=COBALT, outline="")
        cx, cy = s // 2, s // 2
        c.create_line(cx - self.px(5), cy, cx + self.px(5), cy, fill="#ffffff", width=max(1, self.px(1.6)))
        c.create_line(cx + self.px(1), cy - self.px(4), cx + self.px(5), cy, fill="#ffffff", width=max(1, self.px(1.6)))
        c.create_line(cx + self.px(1), cy + self.px(4), cx + self.px(5), cy, fill="#ffffff", width=max(1, self.px(1.6)))

    def _render_composer_chip(self) -> None:
        if not hasattr(self, "_file_chip"):
            return
        for child in self._file_chip.winfo_children():
            child.destroy()
        if self._artifact is None:
            return
        chip = tk.Frame(self._file_chip, bg=COBALT_SOFT)
        chip.pack(side="left")
        label = self._artifact.name
        if self._selected_unit is not None:
            label = f"{self._artifact.name}  /  {self._unit_label(self._selected_unit)}"
        tk.Label(
            chip, text=label, bg=COBALT_SOFT, fg=COBALT, font=self._font("chip", 12),
            padx=self.px(10), pady=self.px(4),
        ).pack(side="left")
        if self._selected_unit is None:
            return  # the file itself stays attached; only a slide/section clears
        size = self.px(22)
        x = tk.Canvas(chip, width=size, height=size, bg=COBALT_SOFT, highlightthickness=0, bd=0, cursor="hand2")
        x.pack(side="left", padx=(0, self.px(4)))
        a, b = self.px(8), size - self.px(8)
        for coords in ((a, a, b, b), (a, b, b, a)):
            x.create_line(*coords, fill=COBALT, width=max(1, self.px(1.5)), capstyle="round")
        x.bind("<Button-1>", lambda e: self._clear_unit())

    def _clear_unit(self) -> None:
        self._selected_unit = None
        self._render_composer_chip()
        self._render_header()

    def _on_composer_key(self, event: tk.Event) -> None:
        if self._composer_placeholder_on:
            return
        text = self._composer_text.get("1.0", "end-1c")
        lines = text.count("\n") + 1
        self._composer_text.configure(height=min(5, max(1, lines)))

    def _on_return(self, event: tk.Event) -> str:
        if event.state & 0x0001:
            return ""
        self._send()
        return "break"

    def _composer_has_placeholder(self) -> bool:
        if not self._composer_placeholder_on:
            return False
        return self._composer_text.get("1.0", "end-1c") == self.COMPOSER_PLACEHOLDER

    def _composer_text_value(self) -> str:
        raw = self._composer_text.get("1.0", "end-1c")
        if self._composer_placeholder_on:
            raw = raw.replace(self.COMPOSER_PLACEHOLDER, "")
        return raw.strip()

    def _send(self) -> None:
        if self._composer_has_placeholder():
            return
        text = self._composer_text_value()
        if not text:
            return
        if self.actions.on_submit is None:
            return
        request = ComposerRequest(
            thread_id=self._thread_id,
            text=text,
            input="keyboard",
            artifact_id=self._artifact.id if self._artifact is not None else None,
            target_unit=self._selected_unit,
        )
        try:
            self.actions.on_submit(request)
        except Exception:
            pass
        self._composer_text.delete("1.0", "end")
        self._composer_text.configure(height=1)
        self._composer_placeholder_on = False
        self._show_composer_placeholder()

    def _fill_composer(self, text: str) -> None:
        self._clear_composer_placeholder()
        self._composer_text.delete("1.0", "end")
        self._composer_text.insert("1.0", text)
        self._composer_text.configure(fg=INK)
        self._composer_text.focus_set()

    # -- signal ----------------------------------------------------------
    def _build_signal(self) -> None:
        self._signal = tk.Frame(self._top, bg=SIGNAL_BG)
        self._signal_ctx = tk.Label(
            self._signal, text="", bg=SIGNAL_BG, fg="#9aa0ae",
            font=self._font("signalctx", 12), anchor="w",
        )
        self._signal_ctx.place(x=self.px(40), y=self.px(28), anchor="nw")
        self._signal_wave = tk.Canvas(self._signal, bg=SIGNAL_BG, highlightthickness=0, bd=0)
        self._signal_words_label = tk.Label(
            self._signal, text="", bg=SIGNAL_BG, fg="#ffffff",
            font=self._font("signalwords", 30, bold=True, display=True),
            wraplength=self.px(760), justify="center",
        )
        self._signal_stop = tk.Label(
            self._signal, text="", bg=SIGNAL_BG, fg=MINT,
            font=self._font("signalstop", 13, bold=True),
            padx=self.px(24), pady=self.px(10), cursor="hand2",
            highlightthickness=max(1, self.px(1.5)), highlightbackground=MINT,
        )
        self._signal_stop.bind("<Button-1>", lambda e: self._stop_listening_action())
        self._signal.bind("<Configure>", lambda e: self._layout_signal())

    def _layout_signal(self) -> None:
        if not hasattr(self, "_signal"):
            return
        w = self._signal.winfo_width() or self.px(1200)
        h = self._signal.winfo_height() or self.px(800)
        wave_w = min(self.px(760), max(self.px(320), w - self.px(160)))
        wave_h = self.px(140)
        cx = w // 2
        # Waveform centered a little above the middle.
        wave_cy = int(h * 0.42)
        self._signal_wave.place(x=cx, y=wave_cy, anchor="center", width=wave_w, height=wave_h)
        # Live words directly under the waveform.
        self._signal_words_label.place(
            x=cx, y=wave_cy + wave_h // 2 + self.px(28), anchor="n",
        )
        # Stop pill centered, 48px from the bottom.
        self._signal_stop.place(x=cx, y=h - self.px(48), anchor="s")
        self._draw_signal_wave()

    def _render_signal(self) -> None:
        if not hasattr(self, "_signal"):
            return
        if self._listening:
            ctx = ""
            if self._artifact is not None:
                ctx = f"Editing {self._artifact.name}"
                if self._selected_unit is not None:
                    ctx += f"  /  {self._unit_label(self._selected_unit)}"
            self._signal_ctx.configure(text=ctx)
            self._signal_words_label.configure(text=self._signal_words_text())
            self._signal_stop.configure(text="Stop    Esc")
            self._signal.place(relx=0, rely=0, relwidth=1, relheight=1)
            self._signal.lift()
            self._layout_signal()
        else:
            self._signal.place_forget()

    def _signal_words_text(self) -> str:
        words = self._signal_words
        if not words:
            return "Listening\u2026"
        lines = words.split("\n")
        if len(lines) > 2:
            words = "\n".join(lines[-2:])
        return words

    def _draw_signal_wave(self) -> None:
        if not hasattr(self, "_signal_wave"):
            return
        c = self._signal_wave
        c.delete("all")
        w = c.winfo_width() or self.px(760)
        h = c.winfo_height() or self.px(140)
        bars = 32
        gap = self.px(6)
        bw = max(2, (w - gap * (bars - 1)) // bars)
        import math
        level = self._signal_level
        for i in range(bars):
            phase = self._signal_phase + i * 0.35
            # Gentle per-bar variation so neighbouring bars differ a little.
            variation = 0.85 + 0.15 * math.sin(phase * 1.7 + i)
            env = math.sin((i / (bars - 1)) * math.pi)
            if level <= 0.001:
                # Idle breathing at level 0: a slow, small swell.
                breath = 0.06 + 0.04 * (0.5 + 0.5 * math.sin(self._signal_phase * 0.6 + i * 0.4))
                value = breath * env
            else:
                amp = 0.15 + 0.85 * level
                value = abs(math.sin(phase)) * env * amp * variation
            bh = max(self.px(4), int(h * 0.85 * value))
            x = i * (bw + gap)
            y0 = (h - bh) // 2
            self._round_rect(c, x, y0, x + bw, y0 + bh, bw // 2, fill=MINT, outline="")

    def _stop_listening_action(self) -> None:
        if self.actions.on_stop_listening is not None:
            try:
                self.actions.on_stop_listening()
            except Exception:
                pass
        self.stop_listening()

    # -- render orchestration -------------------------------------------
    def _is_empty(self) -> bool:
        if self._thread is not None:
            return False
        if self._turns:
            return False
        if self._stream_text.get(self._thread_id or "", ""):
            return False
        if self._artifact is not None:
            return False
        return True

    def _render_all(self) -> None:
        if self._top is None:
            return
        self._render_sidebar()
        self._render_header()
        self._apply_activity_visibility()
        self._render_center()
        self._render_conversation()
        self._render_composer_chip()
        self._render_signal()

    def _activity_hidden(self) -> bool:
        # A plain conversation (no file, no task) lives in the centre alone.
        return self._is_empty() or (
            self._artifact is None and not self._artifacts and not self._tasks
        )

    def _apply_activity_visibility(self) -> None:
        empty = self._activity_hidden()
        if empty:
            self._conv_col.pack_forget()
            self._conv_divider.pack_forget()
        else:
            self._layout_body(self._narrow)

    # -- action wrappers -------------------------------------------------
    def _call_retry(self) -> None:
        if self.actions.on_retry is not None:
            try:
                self.actions.on_retry()
            except Exception:
                pass

    def _call_setup(self) -> None:
        if self.actions.on_setup is not None:
            try:
                self.actions.on_setup()
            except Exception:
                pass

    def _open_file(self, path: str) -> None:
        if self.actions.on_open_file is not None:
            try:
                self.actions.on_open_file(path)
            except Exception:
                pass

    def _approve(self, thread_id: str, allow: bool) -> None:
        if self.actions.on_approve is not None:
            try:
                self.actions.on_approve(thread_id, allow)
            except Exception:
                pass

    def _stop(self, thread_id: str) -> None:
        if self.actions.on_stop is not None:
            try:
                self.actions.on_stop(thread_id)
            except Exception:
                pass

    def _continue(self, thread_id: str) -> None:
        if self.actions.on_continue is not None:
            try:
                self.actions.on_continue(thread_id)
            except Exception:
                pass

    def _on_mic(self) -> None:
        if self._listening:
            self._stop_listening_action()
            return
        if self.actions.on_mic is not None:
            try:
                self.actions.on_mic(
                    self._thread_id,
                    self._artifact.id if self._artifact is not None else None,
                    self._selected_unit.key if self._selected_unit is not None else None,
                )
            except Exception:
                pass

    def _on_new_thread(self) -> None:
        if self.actions.on_new_thread is not None:
            try:
                self.actions.on_new_thread()
            except Exception:
                pass
        self.start_new()

    def start_new(self) -> None:
        """Show an empty conversation; the first send or added file creates it."""
        self._ensure_window()
        self._thread_id = None
        self._thread = None
        self._turns = []
        self._tasks = []
        self._artifacts = []
        self._artifact = None
        self._versions = []
        self._version = None
        self._preview = None
        self._compare = False
        self._comparison = None
        self._selected_unit = None
        self._stream_text.clear()
        self._render_all()
        try:
            self._composer_text.focus_set()
        except Exception:
            pass

    def _on_select_thread(self, thread_id: str) -> None:
        if self.actions.on_select_thread is not None:
            try:
                self.actions.on_select_thread(thread_id)
            except Exception:
                pass
        self.open_thread(thread_id)

    def _on_search_key(self) -> None:
        self._update_search_placeholder()
        query = self._search_var.get().strip()
        if not query:
            self._search_gen += 1
            self._search_hits = []
            self._render_sidebar()
            return
        if self.actions.on_search is None:
            return
        self._search_gen += 1
        gen = self._search_gen
        on_search = self.actions.on_search

        def work() -> None:
            try:
                hits = list(on_search(query))
            except Exception:
                hits = []
            self._results.put(lambda: self._apply_search(hits, gen))

        threading.Thread(target=work, daemon=True).start()

    def _apply_search(self, hits: List[SearchHit], gen: int) -> None:
        if gen != self._search_gen:
            return
        self._search_hits = hits
        self._render_search_results()

    def _render_search_results(self) -> None:
        for child in self._thread_inner.winfo_children():
            child.destroy()
        if not self._search_hits:
            tk.Label(
                self._thread_inner, text="No results", bg=SIDEBAR_BG, fg=MUTED_2,
                font=self._font("empty", 12), anchor="w",
            ).pack(fill="x", padx=self.px(8), pady=self.px(6))
            return
        for hit in self._search_hits:
            row = tk.Frame(self._thread_inner, bg=SIDEBAR_BG, cursor="hand2")
            row.pack(fill="x", padx=self.px(4), pady=self.px(2))
            tk.Label(
                row, text=_ellipsize(hit.thread_title, self._font("row", 13), self.px(SIDEBAR_W - 40)),
                bg=SIDEBAR_BG, fg=INK, font=self._font("row", 13), anchor="w",
            ).pack(fill="x", padx=self.px(8))
            tk.Label(
                row, text=_ellipsize(hit.snippet, self._font("snippet", 11), self.px(SIDEBAR_W - 40)),
                bg=SIDEBAR_BG, fg=MUTED_2, font=self._font("snippet", 11), anchor="w",
            ).pack(fill="x", padx=self.px(8))
            self._bind_recursive(row, "<Button-1>", lambda e, t=hit.thread_id: self._on_select_thread(t))

    def _clear_search(self) -> None:
        self._search_var.set("")
        self._search_hits = []
        self._update_search_placeholder()
        self._render_sidebar()

    def _focus_search(self) -> None:
        self._search_entry.focus_set()
        self._update_search_placeholder()

    # -- keys ------------------------------------------------------------
    def _bind_keys(self) -> None:
        top = self._top
        top.bind("<Control-n>", lambda e: (self._on_new_thread(), "break")[1])
        top.bind("<Control-f>", lambda e: (self._focus_search(), "break")[1])
        top.bind("<Control-Shift-M>", lambda e: (self._on_mic(), "break")[1])
        top.bind("<Escape>", self._on_escape)

    def _on_escape(self, event: tk.Event) -> str:
        if self._listening:
            self._stop_listening_action()
            return "break"
        if self._selected_unit is not None:
            self._clear_unit()
            return "break"
        return ""

    # -- test helpers ----------------------------------------------------
    def _composer_request(self) -> Optional[ComposerRequest]:
        return None


class CompactStatus:
    """A small borderless always-on-top window for when the workspace is hidden."""

    def __init__(
        self,
        root: tk.Tk,
        scale: float,
        on_open: Callable[[], None],
        on_stop: Callable[[], None],
    ) -> None:
        self.root = root
        self.scale = scale if scale and scale > 0 else 1.0
        self.on_open = on_open
        self.on_stop = on_stop
        self._top: Optional[tk.Toplevel] = None
        self._task: Optional[TaskRecord] = None
        self._listening = False
        self._level = 0.0
        self._target = 0.0
        self._phase = 0.0
        self._words = ""
        self._job: Optional[str] = None
        self._fonts: Dict[str, tkfont.Font] = {}
        self._text_family = FONT_FALLBACK

    def px(self, value: float) -> int:
        return int(round(float(value) * self.scale))

    def _round_rect(self, canvas: tk.Canvas, x0: int, y0: int, x1: int, y1: int, r: int, **kw: Any) -> int:
        r = max(0, min(r, (x1 - x0) // 2, (y1 - y0) // 2))
        pts = [
            x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
            x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0,
        ]
        return canvas.create_polygon(pts, smooth=True, **kw)

    def _ensure(self) -> None:
        if self._top is not None:
            return
        families = _families(self.root)
        self._text_family = _pick(families, FONT_TEXT)
        top = tk.Toplevel(self.root)
        top.withdraw()
        top.overrideredirect(True)
        top.configure(bg=SIGNAL_BG)
        try:
            top.wm_attributes("-topmost", True)
        except tk.TclError:
            pass
        self._top = top
        self._canvas = tk.Canvas(top, bg=SIGNAL_BG, highlightthickness=0, bd=0, cursor="hand2")
        self._canvas.pack(fill="both", expand=True)
        self._canvas.bind("<Button-1>", lambda e: self._open())
        self._canvas.bind("<Configure>", lambda e: self._draw())

    def _font(self, name: str, size: int, *, bold: bool = False) -> tkfont.Font:
        key = f"{name}:{size}:{bold}"
        if key in self._fonts:
            return self._fonts[key]
        font = tkfont.Font(root=self._top, family=self._text_family, size=-self.px(size), weight=("bold" if bold else "normal"))
        self._fonts[key] = font
        return font

    def _place(self) -> None:
        top = self._top
        w, h = self.px(340), self.px(64)
        top.geometry(f"{w}x{h}")
        try:
            sw = top.winfo_screenwidth()
            sh = top.winfo_screenheight()
            x = sw - w - self.px(24)
            y = sh - h - self.px(64)
            top.geometry(f"{w}x{h}+{x}+{y}")
        except tk.TclError:
            pass
        top.deiconify()
        top.lift()

    def show_task(self, task: TaskRecord) -> None:
        self._ensure()
        self._task = task
        self._listening = False
        self._place()
        self._draw()

    def show_listening(self, level: float, words: str) -> None:
        self._ensure()
        self._listening = True
        self._target = max(0.0, min(1.0, float(level)))
        self._words = words or ""
        self._place()
        self._start_loop()

    def hide(self) -> None:
        if self._job is not None:
            try:
                self.root.after_cancel(self._job)
            except Exception:
                pass
            self._job = None
        if self._top is not None:
            self._top.withdraw()

    def _start_loop(self) -> None:
        if self._job is not None:
            return
        self._job = self.root.after(33, self._tick)

    def _tick(self) -> None:
        self._job = None
        if not self._listening:
            return
        self._level += (self._target - self._level) * 0.25
        self._phase += 0.28
        self._draw()
        self._job = self.root.after(33, self._tick)

    def _open(self) -> None:
        try:
            self.on_open()
        except Exception:
            pass

    def _stop(self) -> None:
        try:
            self.on_stop()
        except Exception:
            pass

    def _draw(self) -> None:
        if self._top is None:
            return
        c = self._canvas
        c.delete("all")
        w = c.winfo_width() or self.px(340)
        h = c.winfo_height() or self.px(64)
        # Rounded near-black card.
        self._round_rect(c, 0, 0, w, h, self.px(14), fill=SIGNAL_BG, outline="")
        # Small Stop pill on the right.
        stop_w = self.px(52)
        stop_h = self.px(26)
        sx = w - stop_w - self.px(14)
        sy = (h - stop_h) // 2
        self._round_rect(c, sx, sy, sx + stop_w, sy + stop_h, stop_h // 2,
                         outline=MINT, width=max(1, self.px(1.4)))
        c.create_text(sx + stop_w // 2, h // 2, text="Stop", fill=MINT,
                      font=self._font("cstop", 10, bold=True))
        content_right = sx - self.px(10)
        if self._listening:
            wave_w = self.px(120)
            self._draw_wave(c, self.px(16), self.px(16), wave_w, h)
            words = self._words or "Listening\u2026"
            c.create_text(self.px(16) + wave_w + self.px(12), h // 2, text=words,
                          anchor="w", fill="#ffffff", font=self._font("cw", 11, bold=True))
        elif self._task is not None:
            done = sum(1 for s in self._task.steps if s.done)
            total = len(self._task.steps)
            title = self._task.title or self._task.goal
            c.create_text(self.px(20), self.px(22), text=title, anchor="w",
                          fill="#ffffff", font=self._font("ct", 11, bold=True))
            c.create_text(self.px(20), self.px(42), text=f"{done} of {total} steps",
                          anchor="w", fill="#9aa0ae", font=self._font("cs", 9))
        c.bind("<Button-1>", self._on_click)

    def _on_click(self, event: tk.Event) -> None:
        if event.x >= (self._canvas.winfo_width() - self.px(70)):
            self._stop()
        else:
            self._open()

    def _draw_wave(self, c: tk.Canvas, x0: int, y0: int, w: int, h: int) -> None:
        import math
        bars = 12
        gap = self.px(2)
        bw = max(2, (w - gap * (bars - 1)) // bars)
        cy = h // 2
        for i in range(bars):
            phase = self._phase + i * 0.5
            value = abs(math.sin(phase)) * (0.2 + 0.8 * self._level)
            bh = max(self.px(3), int((h - self.px(24)) * value))
            x = x0 + i * (bw + gap)
            self._round_rect(c, x, cy - bh // 2, x + bw, cy + bh // 2,
                             bw // 2, fill=MINT, outline="")
