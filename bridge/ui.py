"""Windows of the tray app. Every Tk call happens on the thread that runs mainloop."""

from __future__ import annotations

import os
import ctypes
import faulthandler
import queue
import sys
import threading
import time
import tkinter as tk
import webbrowser
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from . import config, controls, kit as k
from .kit import Button, Card, Device, Keycap, Kit, Spinner, Switch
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
    DOWNLOAD_URL,
    CheckEngineAgain,
    SetupController,
    SetupState,
    Step,
    SubmitCode,
    SubmitName,
    TryAgain,
    UseKeyboard,
)

# post() wakes the window thread at once. This looks for work that a wake-up missed.
POLL_MS = 1000
WAKE_RETRY_SECONDS = 0.25
WAKE = "<<PassportWork>>"
UI_HANG_SECONDS = 30
UI_HANG_REARM_SECONDS = 5
DOT = {
    "ready": k.OK,
    "transcribing": k.LIVE,
    "recording": k.RECORDING,
    "recording_edit": k.RECORDING,
    "failed": k.RECORDING,
    "edit_failed": k.RECORDING,
    "select_text": k.WARN,
    "elsewhere": k.MUTED,
    "pairing": k.LIVE,
}
SCREEN_SIZE = (168, 224)
HOME_WIDTH = 396
SETUP_SIZE = (680, 380)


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
    # What to press: (keys, meaning). Empty shows the Passport's buttons.
    keys: Tuple[Tuple[Tuple[str, ...], str], ...] = ()
    can_choose_key: bool = False


@dataclass(frozen=True)
class HomeActions:
    set_up: Callable[[], None]
    retry: Callable[[], None]
    recover: Callable[[], None]
    set_start_at_signin: Callable[[bool], None]
    choose_key: Callable[[], None]


class Ui:
    """Owns the hidden root window and runs work posted from other threads."""

    INACTIVE_PROGRESS_STATES = frozenset(
        ("stopped", "disconnected", "elsewhere", "pairing", "not_paired", "bluetooth_off")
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
        self._home: Optional[HomeWindow] = None
        self._home_base: Optional[HomeView] = None
        self._setup: Optional[SetupWindow] = None
        self._key_picker: Any = None
        self._dictation: Any = None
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
        self._screens: Dict[str, Any] = {}
        self.kit = Kit(self.root, self.px)
        self._poll_after = self.root.after(1, self._poll)
        self.root.bind(WAKE, lambda _event: self._work())
        self._posted = threading.Event()

    def px(self, value: float) -> int:
        return round(value * self.scale)

    def post(self, work: Callable[[], None]) -> None:
        self._queue.put(work)
        self._posted.set()

    def _wake(self) -> None:
        """Tell the window thread about new work.

        A Tk call from another thread waits until the window thread has time, so one
        thread does the waiting for all who post.
        """

        while True:
            self._posted.wait()
            self._posted.clear()
            if self._poll_after is None:
                return
            try:
                self.root.event_generate(WAKE)
            except Exception:  # the window loop has not started, or has ended
                time.sleep(WAKE_RETRY_SECONDS)
                self._posted.set()

    def _poll(self) -> None:
        self._poll_after = self.root.after(POLL_MS, self._poll)
        self._watch_for_hang()
        self._work()

    def _work(self) -> None:
        while True:
            try:
                work = self._queue.get_nowait()
            except queue.Empty:
                return
            try:
                work()
            except Exception as exc:
                places = []
                step = exc.__traceback__
                while step is not None:
                    name = os.path.basename(step.tb_frame.f_code.co_filename)
                    places.append(f"{name}:{step.tb_lineno}")
                    step = step.tb_next
                print(f"ui_error {type(exc).__name__} {'<'.join(places[:-7:-1])}", flush=True)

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
        waker = threading.Thread(target=self._wake, name="passport-wake", daemon=True)
        waker.start()
        try:
            self.root.mainloop()
        finally:
            self._cleanup()
            self._posted.set()
            waker.join(1.0)
            faulthandler.cancel_dump_traceback_later()

    def quit(self) -> None:
        self.post(self._quit)

    def _quit(self) -> None:
        if self._setup is not None:
            # A pairing that waits for its code would keep the process alive.
            self._setup.stop()
        if self._key_picker is not None:
            self._key_picker.close()
        if self._dictation is not None:
            self._dictation.close()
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

        if name not in self._screens:
            from PIL import Image

            with Image.open(screens_dir() / f"{name}.png") as image:
                self._screens[name] = image.convert("RGB")
        width, height = SCREEN_SIZE
        return self.kit.screen(self._screens[name], self.px(width), self.px(height))

    def window(self, title: str, on_close: Callable[[], None]) -> Tuple[tk.Toplevel, tk.Frame]:
        top = tk.Toplevel(self.root, bg=k.GROUND)
        top.withdraw()
        top.title(title)
        top.resizable(False, False)
        top.protocol("WM_DELETE_WINDOW", on_close)
        frame = tk.Frame(top, bg=k.GROUND, bd=0, highlightthickness=0,
                         padx=self.px(32), pady=self.px(28))
        frame.pack(fill="both", expand=True)
        return top, frame

    def present(self, top: tk.Toplevel) -> None:
        top.update_idletasks()
        if top.state() == "withdrawn":
            if not getattr(top, "_passport_dressed", False):
                k.dress_window(top)
                top._passport_dressed = True  # type: ignore[attr-defined]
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
        *,
        choose_key: Callable[[], None],
    ) -> None:
        if self._home is not None:
            self._home.close()
        if self._setup is None:

            def closed(paired: bool) -> None:
                self._setup = None
                on_closed(paired)

            self._setup = SetupWindow(
                self, on_paired, closed, make_controller, choose_key)
        self.present(self._setup.top)

    def show_key_picker(self, current: str, record: Any, choose: Callable[[str], None]) -> None:
        """Let the user press the keys for dictation. ``record`` is Keyboard.record."""

        from .key_picker import KeyPicker

        if self._key_picker is None:

            def closed() -> None:
                self._key_picker = None

            self._key_picker = KeyPicker(self, current, record, choose, closed)
        self.present(self._key_picker.top)

    def show_dictation(self, polish: bool, set_polish: Callable[[bool], None]) -> None:
        """The speech model, the user's spellings and AI polishing."""

        from .dictation_window import DictationWindow
        from .polish import Polisher

        if self._dictation is None:

            def closed() -> None:
                self._dictation = None

            self._dictation = DictationWindow(self, polish, set_polish, closed, Polisher().check)
        self.present(self._dictation.top)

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


BREAKDOWN_ICONS = {
    # breakdown icon name -> (drawn mark, colour)
    "check": ("check", k.OK),
    "spinner": ("live", k.LIVE),
    "recording": ("recording", k.RECORDING),
    "pending": ("pending", k.FAINT),
    "off": ("off", k.FAINT),
    "warning": ("warning", k.WARN),
}
# The text a screen reader or test sees for each mark.
PASSPORT_KEYS = (
    (("up",), "Talk. Hold it while you speak, or press once to start and once to send."),
    (("down",), "Ask a question or change selected text. Use it like \u25b2. "
             "While you talk with \u25b2, it cancels."),
    (("OK",), "Menu. Switch computer, pair another one, or choose hold or press for \u25b2."),
)


class HomeWindow:
    """Status, what the buttons do, and the one setting people look for."""

    def __init__(self, ui: Ui, actions: HomeActions, on_closed: Callable[[], None]) -> None:
        self._ui = ui
        self._on_closed = on_closed
        kit = ui.kit
        px = ui.px
        self.top, frame = ui.window("Passport", self.close)
        self.top.bind("<Escape>", lambda event: self.close())
        width = px(HOME_WIDTH)
        frame.columnconfigure(0, minsize=width)

        head = kit.frame(frame)
        head.grid(row=0, column=0, sticky="w")
        dot = px(10)
        self._dot = tk.Label(head, bg=k.GROUND, bd=0, image=kit.icon("dot", dot, k.FAINT))
        self._dot.grid(row=0, column=0, padx=(px(2), px(12)))
        self.title = kit.label(head, role="title", color=k.TEXT)
        self.title.grid(row=0, column=1, sticky="w")
        self.detail = kit.label(frame, role="body", color=k.MUTED, wraplength=width)
        self.detail.grid(row=1, column=0, sticky="w", pady=(px(4), 0))

        self.breakdown = Card(frame, kit, width, (px(18), px(16)))
        self.breakdown.grid(row=2, column=0, sticky="w", pady=(px(20), 0))
        body = self.breakdown.body
        inner = self.breakdown.inner_width
        body.columnconfigure(1, weight=1)
        self._breakdown_heading = kit.label(body, role="heading", color=k.TEXT)
        self._breakdown_heading.grid(row=0, column=0, columnspan=2, sticky="w")
        self._breakdown_total = kit.label(body, role="heading", color=k.TEXT, anchor="e")
        self._breakdown_total.grid(row=0, column=2, sticky="e")
        self._breakdown_detail = kit.label(body, role="small", color=k.MUTED, wraplength=inner)
        self._breakdown_detail.grid(row=1, column=0, columnspan=3, sticky="w",
                                    pady=(px(2), px(14)))
        icon = px(16)
        self._breakdown_icon: Dict[str, tk.Label] = {}
        self._breakdown_time: Dict[str, tk.Label] = {}
        for row, name in ((2, "transcription"), (3, "polishing")):
            mark = tk.Label(body, bg=k.SURFACE, bd=0, image=kit.icon("pending", icon, k.FAINT))
            mark.grid(row=row, column=0, sticky="w", padx=(0, px(10)), pady=px(3))
            self._breakdown_icon[name] = mark
            time_label = kit.label(body, role="small_strong", color=k.TEXT, anchor="e")
            time_label.grid(row=row, column=2, sticky="e", pady=px(3))
            self._breakdown_time[name] = time_label
        self._breakdown_label_transcription = kit.label(
            body, "Transcription \u00b7 Local", "small", k.BODY
        )
        self._breakdown_label_transcription.grid(row=2, column=1, sticky="w")
        self._breakdown_label_polishing = kit.label(
            body, "Polishing \u00b7 DeepSeek", "small", k.BODY
        )
        self._breakdown_label_polishing.grid(row=3, column=1, sticky="w")
        rule = tk.Frame(body, bg=k.SURFACE_BORDER, height=max(1, px(1)), bd=0)
        rule.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(px(10), px(10)))
        self._breakdown_outcome_name = kit.label(body, "Outcome", "small", k.MUTED)
        self._breakdown_outcome_name.grid(row=5, column=0, columnspan=2, sticky="w")
        self._breakdown_outcome = kit.label(body, role="small", color=k.MUTED, anchor="e")
        self._breakdown_outcome.grid(row=5, column=2, sticky="e")

        self._buttons = kit.frame(frame)
        self._buttons.grid(row=3, column=0, sticky="w")
        self.retry = Button(self._buttons, kit, "Try again", actions.retry, "primary")
        self.recover = Button(self._buttons, kit, "Recover last dictation", actions.recover)

        self._keys = kit.frame(frame)
        self._keys.grid(row=4, column=0, sticky="w")
        self._keys_shown: Any = None
        self.choose_key = Button(frame, kit, "Change dictation key\u2026", actions.choose_key)

        kit.hairline(frame).grid(row=6, column=0, sticky="ew", pady=(px(24), px(18)))
        foot = kit.frame(frame)
        foot.grid(row=7, column=0, sticky="ew")
        foot.columnconfigure(0, weight=1)
        self._signin = tk.BooleanVar(self.top)
        self._signin_box = Switch(
            foot,
            kit,
            "Start when I sign in",
            self._signin,
            lambda: actions.set_start_at_signin(self._signin.get()),
        )
        self._signin_box.grid(row=0, column=0, sticky="w")
        self.set_up = Button(foot, kit, "Set up Passport\u2026", actions.set_up)
        self.set_up.grid(row=0, column=1, sticky="e")

    def update(self, view: HomeView) -> None:
        px = self._ui.px
        self._dot.configure(
            image=self._ui.kit.icon("dot", px(10), DOT.get(view.state, k.FAINT))
        )
        live = bool(
            view.breakdown
            and view.breakdown.live
            and (
                view.state in ("transcribing", "recording", "recording_edit")
                or view.breakdown.phase in RECORDING_PHASES
                or view.breakdown.phase in EDIT_ACTIVE_PHASES
            )
        )
        self.title.configure(text="Ready" if live else view.title)
        if live:
            self.detail.grid_remove()
        else:
            self.detail.configure(text=view.detail)
            self.detail.grid()
        self._show_keys(view.keys)
        if view.can_choose_key:
            self.choose_key.grid(row=5, column=0, sticky="w", pady=(px(18), 0))
        else:
            self.choose_key.grid_remove()
        self._update_breakdown(view.breakdown)
        shown_any = False
        for column, (button, shown) in enumerate(
            ((self.retry, view.can_retry), (self.recover, view.can_recover))
        ):
            if shown:
                button.grid(row=0, column=column, padx=(0, px(8)), pady=(px(16), 0))
                shown_any = True
            else:
                button.grid_remove()
        if not shown_any:
            self._buttons.configure(height=1)
        if view.start_at_signin is None:
            self._signin_box.grid_remove()
        else:
            self._signin.set(view.start_at_signin)
            self._signin_box.grid()

    def _show_keys(self, rows: Tuple[Tuple[Tuple[str, ...], str], ...]) -> None:
        rows = rows or PASSPORT_KEYS
        if self._keys_shown == rows:
            return
        self._keys_shown = rows
        kit, px, width = self._ui.kit, self._ui.px, self._ui.px(HOME_WIDTH)
        for old in self._keys.winfo_children():
            old.destroy()
        kit.label(self._keys, "Buttons on the Passport" if rows is PASSPORT_KEYS else "What to press",
                  "heading", k.TEXT).grid(row=0, column=0, columnspan=2, sticky="w", pady=(px(28), px(4)))
        groups = []
        for keys, _meaning in rows:
            group = kit.frame(self._keys)
            for column, key in enumerate(keys):
                Keycap(group, kit, key).grid(row=0, column=column, padx=(px(6) if column else 0, 0))
            groups.append(group)
        self._keys.update_idletasks()
        room = max(group.winfo_reqwidth() for group in groups)
        for row, (group, (_keys, meaning)) in enumerate(zip(groups, rows), start=1):
            group.grid(row=row, column=0, sticky="nw", pady=(px(8), 0))
            kit.label(self._keys, meaning, "body", k.BODY, wraplength=width - room - px(14)).grid(
                row=row, column=1, sticky="nw", padx=(px(14), 0), pady=(px(9), 0))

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
        size = self._ui.px(16)
        for name, icon, time_text in (
            ("transcription", breakdown.transcription_icon, breakdown.transcription),
            ("polishing", breakdown.polishing_icon, breakdown.polishing),
        ):
            mark, color = BREAKDOWN_ICONS.get(icon, ("pending", k.FAINT))
            if icon == "spinner" and name == "polishing":
                color = k.POLISH
            self._breakdown_icon[name].configure(
                foreground=color,
                image=self._ui.kit.icon(mark, size, color),
            )
            self._breakdown_time[name].configure(text=time_text)
        self.breakdown.refit()

    def close(self) -> None:
        self.top.destroy()
        self._on_closed()


FIND_STEPS = (
    "No? Then this PC's keyboard and microphone do everything.\n\n"
    "Yes? Connect it now:\n"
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
    choose_key: bool = False
    models: bool = False


def page_for(state: SetupState) -> Page:
    """Everything the setup window shows for a state."""

    step = state.step
    if step is Step.NAME:
        return Page(
            "Set up Passport",
            "Talk, and your words are typed wherever the cursor is. Setup takes about a "
            "minute.\n\nThe name of this computer, as a FoloToy Passport shows it:",
            button="Continue",
            entry="name",
        )
    if step is Step.ENGINE:
        if state.engine_missing:
            return Page(
                "Download Passport again",
                "This Passport.exe came without the part that turns your speech into text. "
                "Get the full download from this page and start that one.",
                button="Try again",
                link=True,
            )
        if state.model_missing:
            return Page(
                "Choose a speech model",
                "Passport turns your speech into text on this computer, and needs a speech "
                "model for that. It downloads the model once. Setup then continues by itself.",
                models=True,
            )
        return Page("One moment", "", busy="Looking for the speech engine\u2026")
    if step is Step.FIND:
        return Page(
            "Do you have a FoloToy Passport?",
            FIND_STEPS,
            button="No, use my keyboard",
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
    if step is Step.DONE and not state.address:
        if not controls.dictate():
            return Page("You\u2019re all set", controls.ready_text(), button="Finish")
        return Page(
            "You\u2019re all set. Try it",
            f"Click in the box. Hold {controls.dictate()}, say something, and let go."
            + (f"\n\nFor anything more than typing, tap {controls.ASK_KEYS} and write what you "
               "need, or hold it and say it." if controls.has_voice() else ""),
            button="Finish",
            try_it=True,
            choose_key=not controls.has_device(),
        )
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
        choose_key: Callable[[], None],
    ) -> None:
        self._ui = ui
        self._on_closed = on_closed
        kit = ui.kit
        px = ui.px
        self.top, frame = ui.window("Set up Passport", self.close)
        frame.configure(width=px(SETUP_SIZE[0]), height=px(SETUP_SIZE[1]))
        frame.grid_propagate(False)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(0, weight=1)

        self._device = Device(frame, kit, (px(SCREEN_SIZE[0]), px(SCREEN_SIZE[1])))
        side = kit.frame(frame)
        side.grid(row=0, column=1, sticky="nsew")
        side.columnconfigure(0, weight=1)
        self._side = side
        self._models: Any = None  # made when the computer has no speech model yet
        self.heading = kit.label(side, role="title", color=k.TEXT)
        self.heading.grid(row=0, column=0, sticky="w")
        self.body = kit.label(side, role="body", color=k.BODY)
        self.body.grid(row=1, column=0, sticky="w", pady=(px(10), 0))
        self._link = kit.label(side, DOWNLOAD_URL, "link", k.LINK, cursor="hand2")
        self._link.bind("<Button-1>", lambda event: webbrowser.open(DOWNLOAD_URL))
        self._link.bind("<Enter>", lambda event: self._link.configure(fg=k.LINK_HOVER))
        self._link.bind("<Leave>", lambda event: self._link.configure(fg=k.LINK))
        self._entry_well, self.entry = kit.field(
            side, lambda parent: tk.Entry(parent, font=kit.fonts["input"], width=26),
            (px(12), px(9)),
        )
        self._box_well, self.box = kit.field(
            side,
            lambda parent: tk.Text(parent, height=4, width=10, wrap="word",
                                   font=kit.fonts["input"], padx=0, pady=0),
            (px(12), px(10)),
            stretch=True,
        )
        icon = px(16)
        self.error = kit.label(
            side, role="small", color=k.ERROR, wraplength=px(520), compound="left",
            image=kit.icon("warning", icon, k.ERROR),
        )
        self.status = kit.label(side, role="small", color=k.MUTED, compound="left",
                                wraplength=px(340))

        foot = kit.frame(frame)
        foot.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(px(20), 0))
        foot.columnconfigure(1, weight=1)
        self._bar = Spinner(foot, kit, 16)
        self._busy = kit.label(foot, role="body", color=k.MUTED)
        self.choose_key = Button(foot, kit, "Use another key\u2026", choose_key)
        self.button = Button(foot, kit, "Continue", self._submit, "primary")
        self.top.bind("<Return>", self._on_return)
        typed = tk.StringVar(self.top)
        typed.trace_add("write", lambda *_: self.top.after_idle(self._keep_name_short))
        self.entry.configure(textvariable=typed)
        self._typed = typed

        self._step: Optional[Step] = None
        self._view: Optional[HomeView] = None
        self._controller = make_controller(
            post=ui.post,
            on_change=self._render,
            on_paired=on_paired,
            save_config=config.save,
        )
        self._render(self._controller.state)

    def _render(self, state: SetupState) -> None:
        page = page_for(state)
        px = self._ui.px
        text_width = px(SETUP_SIZE[0] - 64)
        if page.image:
            text_width -= self._device.winfo_reqwidth() + px(32)
        # Keep prose near 75 characters a line, even with the full width free.
        text_width = min(text_width, px(560))
        self.heading.configure(text=page.heading, wraplength=text_width)
        self.body.configure(text=page.body, wraplength=text_width)
        self.error.configure(wraplength=text_width - px(24))
        if page.image:
            self._device.show(self._ui.screen_image(page.image))
            self._device.grid(row=0, column=0, sticky="nw", padx=(0, px(32)))
        else:
            self._device.grid_remove()
        self._show(self._link, page.link, 2, sticky="w")
        if page.models and self._models is None:
            from .dictation_window import ModelList

            self._models = ModelList(self._side, self._ui, text_width)
        if self._models is not None:
            self._show(self._models, page.models, 2, sticky="w", top=24)
        self._show(self._entry_well, bool(page.entry), 3, sticky="w", top=20)
        self._show(self._box_well, page.try_it, 4, sticky="ew", top=18)
        failed = state.step is Step.FAILED
        self.error.configure(text="" if failed or not state.error else "  " + state.error)
        self._show(self.error, bool(state.error) and not failed, 5, sticky="w")
        self._show(self.status, page.try_it, 6, sticky="w")
        if page.busy:
            self._busy.configure(text=page.busy)
            self._bar.grid(row=0, column=0)
            self._busy.grid(row=0, column=1, sticky="w", padx=(px(10), 0))
            self._bar.start()
        else:
            self._bar.stop()
            self._bar.grid_remove()
            self._busy.grid_remove()
        if page.choose_key:
            self.choose_key.grid(row=0, column=0, sticky="w")
        else:
            self.choose_key.grid_remove()
        if page.button:
            self.button.set_text(page.button)
            self.button.grid(row=0, column=2, sticky="e")
        else:
            self.button.grid_remove()
        if state.step is not self._step:
            self._step = state.step
            self._enter(page, state)

    def _enter(self, page: Page, state: SetupState) -> None:
        kit = self._ui.kit
        self.entry.delete(0, "end")
        if page.entry == "name":
            self.entry.configure(width=26, font=kit.fonts["input"], justify="left")
            self._entry_well.refit()
            self.entry.insert(0, state.name)
            self.entry.select_range(0, "end")
            self.entry.focus_set()
        elif page.entry == "code":
            self.entry.configure(width=7, font=kit.fonts["code"], justify="center")
            self._entry_well.refit()
            # The user's hands are on the Passport, so bring the box to them.
            self._ui.present(self.top)
            self.entry.focus_set()
        elif page.try_it:
            self.box.focus_set()
            self._show_status()

    def _show(self, widget: Any, shown: bool, row: int, sticky: str, top: int = 12) -> None:
        if shown:
            widget.grid(row=row, column=0, sticky=sticky, pady=(self._ui.px(top), 0))
        else:
            widget.grid_remove()

    def status_changed(self, view: HomeView) -> None:
        self._view = view
        if self._step is Step.DONE:
            self._render(self._controller.state)  # the page names the key, and that can change
        self._show_status()

    def _show_status(self) -> None:
        ready = self._view is not None and self._view.state in ("ready", "transcribing", "failed")
        color = DOT.get(self._view.state, k.FAINT) if ready and self._view else k.FAINT
        self.status.configure(
            text="  " + (self._view.title if ready else "Connecting to the Passport\u2026"
                        if self._controller.state.address else "One moment\u2026"),
            foreground=k.OK if ready and self._view.state == "ready" else k.MUTED,
            image=self._ui.kit.icon("dot", self._ui.px(8), color),
        )

    def _keep_name_short(self) -> None:
        """The Passport has room for a short name, so stop at what it can show."""
        if self._controller.state.step is not Step.NAME:
            return
        typed = self.entry.get()
        name = config.clean_name(typed)
        if len(name) < len(typed.strip()):
            self.entry.delete(len(name), "end")

    def _on_return(self, event: Any) -> Optional[str]:
        if event.widget is self.box:
            return None
        self._submit()
        return "break"

    def _submit(self) -> None:
        step = self._controller.state.step
        if step is Step.NAME:
            self._controller.dispatch(SubmitName(self.entry.get()))
        elif step is Step.ENGINE:
            self._controller.dispatch(CheckEngineAgain())
        elif step is Step.CODE:
            self._controller.dispatch(SubmitCode(self.entry.get().replace(" ", "")))
        elif step is Step.FIND:
            self._controller.dispatch(UseKeyboard())
        elif step is Step.DONE:
            self.close()
        elif step is Step.FAILED:
            self._controller.dispatch(TryAgain())

    def stop(self) -> None:
        self._bar.stop()
        self._controller.close()

    def close(self) -> None:
        paired = self._controller.state.step is Step.DONE
        self.stop()
        self.top.destroy()
        self._on_closed(paired)
