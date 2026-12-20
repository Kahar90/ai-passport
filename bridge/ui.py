"""Windows of the tray app. Every Tk call happens on the thread that runs mainloop."""

from __future__ import annotations

import ctypes
import faulthandler
import json
import os
import queue
import sys
import time
import tkinter as tk
import webbrowser
from dataclasses import dataclass, replace
from pathlib import Path
from tkinter import ttk
from typing import Any, Callable, Dict, Optional, Tuple

from .overlay import (
    EDIT_ACTIVE_PHASES,
    PROGRESS_TICK_MS,
    RECORDING_PHASES,
    TYPED_MS,
    BreakdownView,
    OverlayWindow,
    PillView,
    breakdown_view,
    pill_view,
)
from .onboarding import (
    MINUTES_URL,
    CheckMinutesAgain,
    SetupController,
    SetupState,
    Step,
    SubmitCode,
    SubmitName,
    TryAgain,
)

POLL_MS = 30
UI_HANG_SECONDS = 30
UI_HANG_REARM_SECONDS = 5
GREEN = "#2ea043"
MUTED = "#5f6368"
ERROR = "#b3261e"
LINK = "#0b61a4"
FONT = "Segoe UI"
DOT = {
    "ready": GREEN,
    "transcribing": "#f59e0b",
    "recording": "#dc2626",
    "recording_edit": "#dc2626",
    "failed": "#dc2626",
    "edit_failed": "#dc2626",
    "select_text": "#dc2626",
    "elsewhere": "#185ea8",
    "pairing": "#185ea8",
}


def save_config_keep_ask(cfg: Any) -> None:
    from . import config as config_store

    target = Path(config_store.config_path())
    kept: dict = {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key in (
                "ask",
                "ask_web",
                "ask_speak",
                "computer_use",
                "task_access",
                "default_skills",
                "hermes_enabled",
                "active_scope",
            ):
                if key in raw:
                    kept[key] = raw[key]
    except Exception:
        kept = {}
    config_store.save(cfg, target)
    if not kept:
        return
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        data.update(kept)
        temp = target.with_name(target.name + ".tmp")
        temp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temp, target)
    except Exception:
        pass


def screens_dir() -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / "assets" / "screens"


def _enable_sharp_text() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass


@dataclass(frozen=True)
class HomeView:
    """What the main window shows. The tray rebuilds it on every status change."""

    state: str
    title: str
    detail: str
    can_retry: bool = False
    can_recover: bool = False
    start_at_signin: Optional[bool] = None  # None hides the setting
    breakdown: Optional[BreakdownView] = None


@dataclass(frozen=True)
class HomeActions:
    set_up: Callable[[], None]
    retry: Callable[[], None]
    recover: Callable[[], None]
    set_start_at_signin: Callable[[bool], None]


class Ui:
    """Owns the hidden root window and runs work posted from other threads."""

    INACTIVE_PROGRESS_STATES = frozenset(
        ("stopped", "disconnected", "elsewhere", "pairing", "not_paired")
    )

    def __init__(self, icon: Any = None) -> None:
        _enable_sharp_text()
        self.root = tk.Tk()
        self.root.withdraw()
        if icon is not None:
            from PIL import ImageTk

            self._icon = ImageTk.PhotoImage(icon, master=self.root)
            self.root.iconphoto(True, self._icon)
        self.scale = self.root.winfo_fpixels("1i") / 96.0
        self._queue: "queue.SimpleQueue[Callable[[], None]]" = queue.SimpleQueue()
        self._images: Dict[str, tk.PhotoImage] = {}
        self._home: Optional[HomeWindow] = None
        self._home_base: Optional[HomeView] = None
        self._setup: Optional[SetupWindow] = None
        self._progress_source: Optional[Callable[[], Any]] = None
        self._progress_obj: Any = None
        self._live_snapshot: Any = None
        self._last_snapshot: Any = None
        self._pill_job_id: Optional[int] = None
        self._pill_seen_key: Optional[Tuple[Any, ...]] = None
        self._skip_clicked_job: Optional[int] = None
        self._suppressed_job_id: Optional[int] = None
        self._overlay: Optional[OverlayWindow] = None
        self._progress_after: Optional[str] = None
        self._typed_hide_after: Optional[str] = None
        self._poll_after: Optional[str] = None
        self._hang_rearm_at = 0.0
        style = ttk.Style(self.root)
        style.configure("TButton", font=(FONT, 10), padding=(12, 4))
        style.configure("TCheckbutton", font=(FONT, 10))
        self._poll_after = self.root.after(POLL_MS, self._poll)

    def px(self, value: float) -> int:
        return round(value * self.scale)

    def post(self, work: Callable[[], None]) -> None:
        self._queue.put(work)

    def _poll(self) -> None:
        self._poll_after = self.root.after(POLL_MS, self._poll)
        self._watch_for_hang()
        while True:
            try:
                work = self._queue.get_nowait()
            except queue.Empty:
                return
            try:
                work()
            except Exception as exc:
                print(f"ui_error {type(exc).__name__}", flush=True)

    def _watch_for_hang(self) -> None:
        # Re-armed from the UI thread. If the thread stalls for UI_HANG_SECONDS,
        # faulthandler writes every thread's stack to stderr (the tray log).
        now = time.monotonic()
        if now < self._hang_rearm_at:
            return
        self._hang_rearm_at = now + UI_HANG_REARM_SECONDS
        try:
            faulthandler.dump_traceback_later(UI_HANG_SECONDS, file=sys.stderr)
        except Exception:
            pass

    def run(self) -> None:
        try:
            self.root.mainloop()
        finally:
            self._cleanup()
            faulthandler.cancel_dump_traceback_later()

    def quit(self) -> None:
        self.post(self._quit)

    def _quit(self) -> None:
        self._cleanup()
        self.root.quit()

    def _cleanup(self) -> None:
        if self._poll_after is not None:
            try:
                self.root.after_cancel(self._poll_after)
            except tk.TclError:
                pass
            self._poll_after = None
        self._cancel_progress_timer()
        self._cancel_typed_hide()
        if self._overlay is not None:
            try:
                self._overlay.close()
            except tk.TclError:
                pass
            self._overlay = None

    def screen_image(self, name: str) -> tk.PhotoImage:
        """A picture of the real Passport screen, rendered by checks/render_screens.py."""

        if name not in self._images:
            from PIL import Image, ImageTk

            image = Image.open(screens_dir() / f"{name}.png").convert("RGB")
            size = (self.px(168), self.px(224))
            self._images[name] = ImageTk.PhotoImage(
                image.resize(size, Image.LANCZOS), master=self.root
            )
        return self._images[name]

    def window(self, title: str, on_close: Callable[[], None]) -> Tuple[tk.Toplevel, ttk.Frame]:
        top = tk.Toplevel(self.root)
        top.withdraw()
        top.title(title)
        top.resizable(False, False)
        top.protocol("WM_DELETE_WINDOW", on_close)
        frame = ttk.Frame(top, padding=self.px(24))
        frame.pack(fill="both", expand=True)
        return top, frame

    def present(self, top: tk.Toplevel) -> None:
        top.update_idletasks()
        if top.state() == "withdrawn":
            x = (top.winfo_screenwidth() - top.winfo_reqwidth()) // 2
            y = (top.winfo_screenheight() - top.winfo_reqheight()) // 3
            top.geometry(f"+{x}+{y}")
        top.deiconify()
        top.lift()
        top.focus_force()

    def set_dictation_progress_source(
        self, source: Optional[Callable[[], Any]]
    ) -> None:
        """Attach the launcher's current session progress (None detaches it)."""

        self._progress_source = source
        self._progress_obj = None
        self._suppressed_job_id = None
        self._sync_progress(render=True)

    def show_home(self, view: HomeView, actions: HomeActions) -> None:
        self._home_base = view
        self._sync_progress(render=False)
        if self._setup is not None:
            self.present(self._setup.top)
            return
        if self._home is None:
            self._home = HomeWindow(self, actions, self._home_closed)
        self._update_home()
        self.present(self._home.top)

    def _home_closed(self) -> None:
        self._home = None

    def show_setup(
        self,
        on_paired: Callable[[], None],
        on_closed: Callable[[bool], None],
        make_controller: Callable[..., SetupController] = SetupController,
    ) -> None:
        if self._home is not None:
            self._home.close()
        if self._setup is None:

            def closed(paired: bool) -> None:
                self._setup = None
                on_closed(paired)

            self._setup = SetupWindow(self, on_paired, closed, make_controller)
        self.present(self._setup.top)

    def status_changed(self, view: HomeView) -> None:
        self._home_base = view
        if view.state in self.INACTIVE_PROGRESS_STATES:
            self._drop_for_disconnect()
        self._sync_progress(render=False)
        self._update_home()
        if self._setup is not None:
            self._setup.status_changed(view)

    def _current_breakdown(self) -> Optional[BreakdownView]:
        if self._live_snapshot is not None:
            return breakdown_view(self._live_snapshot)
        if self._last_snapshot is not None:
            return breakdown_view(self._last_snapshot)
        return None

    def _effective_home_view(self) -> Optional[HomeView]:
        base = self._home_base
        if base is None:
            return None
        if self._progress_source is None:
            return base
        return replace(base, breakdown=self._current_breakdown())

    def _update_home(self) -> None:
        if self._home is None:
            return
        view = self._effective_home_view()
        if view is not None:
            self._home.update(view)

    def _sync_progress(self, *, render: bool = True) -> None:
        source = self._progress_source
        if source is None:
            if self._live_snapshot is not None or (
                self._overlay is not None and self._overlay.visible
            ):
                self._drop_live_progress()
            if render:
                self._update_home()
            return

        progress: Any = None
        snapshot: Any = None
        try:
            progress = source()
        except Exception:
            progress = None
        if progress is not None:
            try:
                snapshot = progress.snapshot()
            except Exception:
                snapshot = None

        if progress is not self._progress_obj:
            self._progress_obj = progress
            self._suppressed_job_id = None
            self._drop_live_progress()

        if progress is None or snapshot is None:
            if self._live_snapshot is not None or (
                self._overlay is not None and self._overlay.visible
            ):
                self._drop_live_progress()
            if render:
                self._update_home()
            return

        pill = pill_view(snapshot)
        phase = pill.stage
        if phase == "idle":
            self._suppressed_job_id = None
            self._drop_live_progress()
            if render:
                self._update_home()
            return

        job_id = pill.job_id
        if self._suppressed_job_id is not None:
            if job_id == self._suppressed_job_id and job_id != 0:
                self._drop_live_progress(keep_seen=True)
                if render:
                    self._update_home()
                return
            self._suppressed_job_id = None

        if job_id != self._pill_job_id:
            self._pill_job_id = job_id
            self._pill_seen_key = None
            self._skip_clicked_job = None
            self._cancel_typed_hide()

        self._live_snapshot = snapshot
        if phase in ("typed", "failed"):
            self._last_snapshot = snapshot

        if phase in RECORDING_PHASES or phase in ("transcribing", "polishing"):
            self._cancel_typed_hide()
            if phase == "polishing" and self._skip_clicked_job == pill.job_id:
                pill = replace(pill, show_skip=False)
            self._show_overlay(pill)
            self._ensure_progress_timer()
        elif phase == "typed":
            self._cancel_progress_timer()
            key = (pill.job_id, pill.outcome, pill.label, pill.timer)
            if self._pill_seen_key != key:
                self._pill_seen_key = key
                self._show_overlay(pill)
                self._schedule_typed_hide(key, pill.hold_ms)
        elif phase == "failed":
            self._cancel_progress_timer()
            self._cancel_typed_hide()
            self._hide_overlay()

        if render:
            self._update_home()

    def _drop_for_disconnect(self) -> None:
        job_id: Optional[int] = None
        if self._live_snapshot is not None:
            try:
                job_id = int(getattr(self._live_snapshot, "job_id", 0))
            except (TypeError, ValueError):
                job_id = None
        self._drop_live_progress(keep_seen=True)
        if job_id:
            self._suppressed_job_id = job_id

    def _drop_live_progress(self, *, keep_seen: bool = False) -> None:
        self._cancel_progress_timer()
        self._cancel_typed_hide()
        self._hide_overlay()
        self._live_snapshot = None
        self._pill_job_id = None
        self._skip_clicked_job = None
        if not keep_seen:
            self._pill_seen_key = None

    def _show_overlay(self, view: PillView) -> None:
        if self._overlay is None:
            self._overlay = OverlayWindow(self, self._use_original)
        self._overlay.show(view)

    def _hide_overlay(self) -> None:
        if self._overlay is not None:
            self._overlay.hide()

    def _use_original(self, job_id: int) -> bool:
        progress = self._progress_obj
        if progress is None:
            return False
        accepted = False
        try:
            accepted = bool(progress.use_original(int(job_id)))
        except Exception:
            accepted = False
        if accepted:
            self._skip_clicked_job = int(job_id)
        self._sync_progress(render=True)
        return accepted

    def _ensure_progress_timer(self) -> None:
        if self._progress_after is None:
            self._progress_after = self.root.after(
                PROGRESS_TICK_MS, self._progress_tick
            )

    def _cancel_progress_timer(self) -> None:
        if self._progress_after is not None:
            try:
                self.root.after_cancel(self._progress_after)
            except tk.TclError:
                pass
            self._progress_after = None

    def _progress_tick(self) -> None:
        self._progress_after = None
        self._sync_progress(render=True)

    def _schedule_typed_hide(self, key: Tuple[Any, ...], hold_ms: int = 0) -> None:
        self._cancel_typed_hide()
        self._typed_hide_after = self.root.after(
            hold_ms or TYPED_MS, lambda: self._typed_hide_tick(key)
        )

    def _cancel_typed_hide(self) -> None:
        if self._typed_hide_after is not None:
            try:
                self.root.after_cancel(self._typed_hide_after)
            except tk.TclError:
                pass
            self._typed_hide_after = None

    def _typed_hide_tick(self, key: Tuple[Any, ...]) -> None:
        self._typed_hide_after = None
        if self._pill_seen_key == key:
            self._hide_overlay()


def _label(parent: Any, text: str = "", size: int = 10, **options: Any) -> ttk.Label:
    weight = options.pop("weight", "normal")
    return ttk.Label(parent, text=text, font=(FONT, size, weight), justify="left", **options)


class HomeWindow:
    """Status, what the buttons do, and the one setting people look for."""

    def __init__(self, ui: Ui, actions: HomeActions, on_closed: Callable[[], None]) -> None:
        self._ui = ui
        self._on_closed = on_closed
        px = ui.px
        self.top, frame = ui.window("Passport", self.close)
        self.top.bind("<Escape>", lambda event: self.close())
        wrap = px(380)

        head = ttk.Frame(frame)
        head.grid(row=0, column=0, sticky="w")
        self._dot = tk.Canvas(head, width=px(14), height=px(14), highlightthickness=0,
                              background=ttk.Style().lookup("TFrame", "background"))
        self._dot.grid(row=0, column=0, padx=(0, px(8)))
        self._dot_item = self._dot.create_oval(1, 1, px(13), px(13), outline="", fill=MUTED)
        self.title = _label(head, size=15, weight="bold")
        self.title.grid(row=0, column=1)
        self.detail = _label(frame, wraplength=wrap, foreground=MUTED)
        self.detail.grid(row=1, column=0, sticky="w", pady=(px(6), 0))

        self.breakdown = ttk.Frame(frame)
        self.breakdown.grid(row=2, column=0, sticky="ew", pady=(px(12), 0))
        self.breakdown.columnconfigure(1, weight=1)
        self._breakdown_heading = _label(self.breakdown, size=12, weight="bold")
        self._breakdown_heading.grid(row=0, column=0, sticky="w")
        self._breakdown_total = _label(self.breakdown, size=12, weight="bold")
        self._breakdown_total.grid(row=0, column=2, sticky="e")
        self._breakdown_detail = _label(
            self.breakdown, size=9, foreground=MUTED, wraplength=wrap
        )
        self._breakdown_detail.grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(px(2), px(6))
        )
        self._breakdown_icon = {
            "transcription": _label(self.breakdown, size=10, width=2),
            "polishing": _label(self.breakdown, size=10, width=2),
        }
        self._breakdown_time = {
            "transcription": _label(self.breakdown, size=9, weight="bold"),
            "polishing": _label(self.breakdown, size=9, weight="bold"),
        }
        self._breakdown_icon["transcription"].grid(row=2, column=0, sticky="w")
        self._breakdown_label_transcription = _label(
            self.breakdown, "Transcription \u00b7 Local", size=9
        )
        self._breakdown_label_transcription.grid(row=2, column=1, sticky="w")
        self._breakdown_time["transcription"].grid(row=2, column=2, sticky="e")
        self._breakdown_icon["polishing"].grid(row=3, column=0, sticky="w")
        self._breakdown_label_polishing = _label(
            self.breakdown, "Polishing \u00b7 DeepSeek", size=9
        )
        self._breakdown_label_polishing.grid(row=3, column=1, sticky="w")
        self._breakdown_time["polishing"].grid(row=3, column=2, sticky="e")
        self._breakdown_outcome_name = _label(
            self.breakdown, "Outcome", size=9, foreground=MUTED
        )
        self._breakdown_outcome_name.grid(row=4, column=1, sticky="w", pady=(px(4), 0))
        self._breakdown_outcome = _label(
            self.breakdown, size=9, foreground=MUTED
        )
        self._breakdown_outcome.grid(row=4, column=2, sticky="e", pady=(px(4), 0))

        self._buttons = ttk.Frame(frame)
        self._buttons.grid(row=3, column=0, sticky="w")
        self.retry = ttk.Button(self._buttons, text="Try again", command=actions.retry)
        self.recover = ttk.Button(
            self._buttons, text="Recover last dictation", command=actions.recover
        )

        ttk.Separator(frame).grid(row=4, column=0, sticky="ew", pady=px(16))
        _label(frame, "Buttons on the Passport", 11, weight="bold").grid(
            row=5, column=0, sticky="w"
        )
        keys = ttk.Frame(frame)
        keys.grid(row=6, column=0, sticky="w", pady=(px(8), 0))
        for row, (key, meaning) in enumerate((
            ("\u25b2", "Talk. Hold it while you speak, or press once to start and once to send."),
            ("\u25bc", "Cancel. Nothing is typed."),
            ("OK", "Menu. Switch computer, pair another one, or choose hold or press for \u25b2."),
        )):
            _label(keys, key, 11, weight="bold", width=4).grid(
                row=row, column=0, sticky="nw", pady=px(3)
            )
            _label(keys, meaning, wraplength=wrap - px(44)).grid(
                row=row, column=1, sticky="w", pady=px(3)
            )

        ttk.Separator(frame).grid(row=7, column=0, sticky="ew", pady=px(16))
        foot = ttk.Frame(frame)
        foot.grid(row=8, column=0, sticky="ew")
        foot.columnconfigure(0, weight=1)
        self._signin = tk.BooleanVar(self.top)
        self._signin_box = ttk.Checkbutton(
            foot,
            text="Start when I sign in",
            variable=self._signin,
            command=lambda: actions.set_start_at_signin(self._signin.get()),
        )
        self._signin_box.grid(row=0, column=0, sticky="w")
        self.set_up = ttk.Button(foot, text="Set up Passport\u2026", command=actions.set_up)
        self.set_up.grid(row=0, column=1, sticky="e")

    def update(self, view: HomeView) -> None:
        pad = (self._ui.px(12), 0)
        self._dot.itemconfigure(self._dot_item, fill=DOT.get(view.state, "#8a8f98"))
        live = bool(
            view.breakdown
            and view.breakdown.live
            and (
                view.state in ("transcribing", "recording", "recording_edit")
                or view.breakdown.phase in RECORDING_PHASES
                or view.breakdown.phase in EDIT_ACTIVE_PHASES
            )
        )
        self.title.configure(text="Connected" if live else view.title)
        if live:
            self.detail.grid_remove()
        else:
            self.detail.configure(text=view.detail)
            self.detail.grid()
        self._update_breakdown(view.breakdown)
        for column, (button, shown) in enumerate(
            ((self.retry, view.can_retry), (self.recover, view.can_recover))
        ):
            if shown:
                button.grid(row=0, column=column, padx=(0, self._ui.px(8)), pady=pad)
            else:
                button.grid_remove()
        if view.start_at_signin is None:
            self._signin_box.grid_remove()
        else:
            self._signin.set(view.start_at_signin)
            self._signin_box.grid()

    def _update_breakdown(self, breakdown: Optional[BreakdownView]) -> None:
        if breakdown is None:
            self.breakdown.grid_remove()
            return
        self.breakdown.grid()
        self._breakdown_heading.configure(text=breakdown.heading)
        self._breakdown_total.configure(text=breakdown.total)
        self._breakdown_detail.configure(text=breakdown.detail)
        self._breakdown_outcome.configure(text=breakdown.outcome_label)
        self._breakdown_label_transcription.configure(text=breakdown.transcription_label)
        self._breakdown_label_polishing.configure(text=breakdown.polishing_label)
        colors = {
            "check": GREEN,
            "spinner": LINK,
            "recording": DOT["recording"],
            "pending": MUTED,
            "off": MUTED,
            "warning": "#975000",
        }
        glyphs = {
            "check": "\u2713",
            "spinner": "\u25d0",
            "recording": "\u25cf",
            "pending": "\u25cb",
            "off": "\u25cb",
            "warning": "!",
        }
        for name, icon, time_text in (
            (
                "transcription",
                breakdown.transcription_icon,
                breakdown.transcription,
            ),
            ("polishing", breakdown.polishing_icon, breakdown.polishing),
        ):
            self._breakdown_icon[name].configure(
                text=glyphs.get(icon, ""), foreground=colors.get(icon, MUTED)
            )
            self._breakdown_time[name].configure(text=time_text)

    def close(self) -> None:
        self.top.destroy()
        self._on_closed()


FIND_STEPS = (
    "1.  Press any button on the Passport to wake it.\n"
    "2.  Press OK to open the menu.\n"
    "3.  Press \u25bc until \u201cPair a computer\u201d is green, then press OK.\n\n"
    "If the Passport says Welcome, it is already waiting."
)


@dataclass(frozen=True)
class Page:
    heading: str
    body: str
    button: str = ""
    image: str = ""
    entry: str = ""  # "name" or "code"
    link: bool = False
    busy: str = ""
    try_it: bool = False


def page_for(state: SetupState) -> Page:
    """Everything the setup window shows for a state."""

    step = state.step
    if step is Step.NAME:
        return Page(
            "Set up Passport",
            "Talk to the Passport and your words are typed on this computer. Setup takes "
            "about a minute.\n\nThe Passport shows this name when you switch computers:",
            button="Continue",
            entry="name",
        )
    if step is Step.MINUTES:
        if state.minutes_missing:
            return Page(
                "Install Minutes first",
                "Minutes is the free app that turns your speech into text, on this computer. "
                "Install it, then come back here.",
                button="I installed it",
                link=True,
            )
        if state.model_missing:
            return Page(
                "Choose a speech model",
                "Passport turns your speech into text on this computer, and needs a speech "
                "model for that.\n\nSelect the button below. In the window that opens, choose "
                "Qwen3-ASR 1.7B and wait for the download. Setup then continues by itself.",
                button="Choose a model\u2026",
                busy="Waiting for a speech model\u2026",
            )
        return Page("One moment", "", busy="Looking for Minutes\u2026")
    if step is Step.FIND:
        return Page(
            "Put the Passport in pairing mode",
            FIND_STEPS,
            image="menu-pair",
            busy="Looking for your Passport\u2026",
        )
    if step is Step.LINK:
        return Page("Found your Passport", "A code is about to appear on it.",
                    busy="Connecting\u2026")
    if step is Step.CODE:
        return Page(
            "Type the code from the Passport",
            "The Passport shows 6 digits. They last about 30 seconds.",
            button="Pair",
            entry="code",
        )
    if step is Step.FINISH:
        return Page("Almost there", "Keep the Passport close.", busy="Pairing\u2026")
    if step is Step.DONE:
        return Page(
            "You\u2019re all set. Try it",
            "Click in the box. Hold \u25b2 on the Passport, say something, and let go.",
            button="Finish",
            image="ready",
            try_it=True,
        )
    return Page("Pairing did not finish", state.error, button="Try again")


class SetupWindow:
    def __init__(
        self,
        ui: Ui,
        on_paired: Callable[[], None],
        on_closed: Callable[[bool], None],
        make_controller: Callable[..., SetupController],
    ) -> None:
        self._ui = ui
        self._on_closed = on_closed
        px = ui.px
        self.top, frame = ui.window("Set up Passport", self.close)
        frame.configure(width=px(600), height=px(340))
        frame.grid_propagate(False)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(0, weight=1)

        self._image = ttk.Label(frame)
        side = ttk.Frame(frame)
        side.grid(row=0, column=1, sticky="nsew")
        side.columnconfigure(0, weight=1)
        self.heading = _label(side, size=15, weight="bold")
        self.heading.grid(row=0, column=0, sticky="w")
        self.body = _label(side, wraplength=px(540))
        self.body.grid(row=1, column=0, sticky="w", pady=(px(10), 0))
        self._link = _label(side, MINUTES_URL, foreground=LINK, cursor="hand2")
        self._link.bind("<Button-1>", lambda event: webbrowser.open(MINUTES_URL))
        self.entry = ttk.Entry(side, font=(FONT, 11))
        self.box = tk.Text(side, height=4, width=10, wrap="word", font=(FONT, 11),
                           relief="solid", borderwidth=1, padx=px(8), pady=px(6))
        self.error = _label(side, foreground=ERROR, wraplength=px(540))
        self.status = _label(side, foreground=MUTED, wraplength=px(340))

        foot = ttk.Frame(frame)
        foot.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(px(16), 0))
        foot.columnconfigure(1, weight=1)
        self._bar = ttk.Progressbar(foot, mode="indeterminate", length=px(90))
        self._busy = _label(foot, foreground=MUTED)
        self.button = ttk.Button(foot, command=self._submit, default="active")
        self.top.bind("<Return>", self._on_return)

        self._step: Optional[Step] = None
        self._view: Optional[HomeView] = None
        self._controller = make_controller(
            post=ui.post,
            on_change=self._render,
            on_paired=on_paired,
            save_config=save_config_keep_ask,
        )
        self._render(self._controller.state)

    def _render(self, state: SetupState) -> None:
        page = page_for(state)
        px = self._ui.px
        self.heading.configure(text=page.heading)
        self.body.configure(text=page.body, wraplength=px(330 if page.image else 540))
        if page.image:
            self._image.configure(image=self._ui.screen_image(page.image))
            self._image.grid(row=0, column=0, sticky="nw", padx=(0, px(24)))
        else:
            self._image.grid_remove()
        self._show(self._link, page.link, 2, sticky="w")
        self._show(self.entry, bool(page.entry), 3, sticky="w")
        self._show(self.box, page.try_it, 4, sticky="ew")
        failed = state.step is Step.FAILED
        self.error.configure(text="" if failed else state.error)
        self._show(self.error, bool(state.error) and not failed, 5, sticky="w")
        self._show(self.status, page.try_it, 6, sticky="w")
        if page.busy:
            self._busy.configure(text=page.busy)
            self._bar.grid(row=0, column=0)
            self._busy.grid(row=0, column=1, sticky="w", padx=(px(10), 0))
            self._bar.start(12)
        else:
            self._bar.stop()
            self._bar.grid_remove()
            self._busy.grid_remove()
        if page.button:
            self.button.configure(text=page.button)
            self.button.grid(row=0, column=2, sticky="e")
        else:
            self.button.grid_remove()
        if state.step is not self._step:
            self._step = state.step
            self._enter(page, state)

    def _enter(self, page: Page, state: SetupState) -> None:
        self.entry.delete(0, "end")
        if page.entry == "name":
            self.entry.configure(width=26, font=(FONT, 11), justify="left")
            self.entry.insert(0, state.name)
            self.entry.select_range(0, "end")
            self.entry.focus_set()
        elif page.entry == "code":
            self.entry.configure(width=8, font=(FONT, 24), justify="center")
            # The user's hands are on the Passport, so bring the box to them.
            self._ui.present(self.top)
            self.entry.focus_set()
        elif page.try_it:
            self.box.focus_set()
            self._show_status()

    def _show(self, widget: Any, shown: bool, row: int, sticky: str) -> None:
        if shown:
            widget.grid(row=row, column=0, sticky=sticky, pady=(self._ui.px(12), 0))
        else:
            widget.grid_remove()

    def status_changed(self, view: HomeView) -> None:
        self._view = view
        self._show_status()

    def _show_status(self) -> None:
        ready = self._view is not None and self._view.state in ("ready", "transcribing", "failed")
        self.status.configure(
            text=self._view.title if ready else "Connecting to the Passport\u2026",
            foreground=GREEN if ready and self._view.state == "ready" else MUTED,
        )

    def _on_return(self, event: Any) -> Optional[str]:
        if event.widget is self.box:
            return None
        self._submit()
        return "break"

    def _submit(self) -> None:
        step = self._controller.state.step
        if step is Step.NAME:
            self._controller.dispatch(SubmitName(self.entry.get()))
        elif step is Step.MINUTES:
            if self._controller.state.model_missing:
                self._controller.choose_model()
            else:
                self._controller.dispatch(CheckMinutesAgain())
        elif step is Step.CODE:
            self._controller.dispatch(SubmitCode(self.entry.get().replace(" ", "")))
        elif step is Step.DONE:
            self.close()
        elif step is Step.FAILED:
            self._controller.dispatch(TryAgain())

    def close(self) -> None:
        paired = self._controller.state.step is Step.DONE
        self._controller.close()
        self.top.destroy()
        self._on_closed(paired)
